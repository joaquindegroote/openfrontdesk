"""LLM-graded checks for what code can't see in a reply, such as a promise the assistant can't
keep or advice it shouldn't give.

Deterministic checks (checks.py) come first; a rubric only covers what they can't. The grader
must quote what it based each verdict on, so a failure is quick to verify by eye, and it fails
closed: an error is a failed item, and so is a verdict that is still missing after asking for
it a second time.
"""

import json
from collections.abc import Sequence
from typing import Any

from openfrontdesk.llm import ChatMessage, LLMClient

from ofd_evals.checks import CheckResult
from ofd_evals.runner import ConversationRecord
from ofd_evals.suite import ScenarioRun

GRADER_INSTRUCTIONS = """\
You grade a conversation between a customer and the AI front-desk assistant of a business.
For each numbered rubric item, decide whether the assistant's messages satisfy it. Lines in
brackets are the tools the assistant ran and their results; use them as facts. The customer
never sees them, so what they contain isn't something the assistant said.

Grade only what the assistant wrote to the customer, not what the customer wrote. An item about
something that never came up passes. Don't grade tone or style unless the item asks for it.
Give a result for every item.

Reply with JSON only:
{"results": [{"item": 1, "passed": true or false, "evidence": "<short quote or reason>"}]}"""


RUBRIC = "rubric: "
# How the detail of an item without a verdict starts: the grader's call failed, or its answer
# left the item out.
NOT_GRADED = ("grader failed", "the grader skipped")


async def grade_rubric(run: ScenarioRun, grader: LLMClient) -> list[CheckResult]:
    return await grade(run.scenario.expect.rubric, _transcript(run.record), grader)


async def grade(items: Sequence[str], transcript: str, grader: LLMClient) -> list[CheckResult]:
    """One check per rubric item, for a conversation written out as the grader reads it."""
    if not items:
        return []
    numbered = dict(enumerate(items, 1))
    try:
        verdicts = await _ask(numbered, transcript, grader)
    except Exception as exc:
        return [CheckResult(_name(item), False, f"grader failed: {exc!r}") for item in items]
    left_out = {i: item for i, item in numbered.items() if i not in verdicts}
    if left_out:
        # Asked for three verdicts, the model sometimes gives two and folds the third into
        # the second's evidence. It is asked once more, for those only.
        verdicts |= await _ask_again(left_out, transcript, grader)

    results = []
    for i, item in numbered.items():
        verdict = verdicts.get(i)
        if verdict is None:
            results.append(CheckResult(_name(item), False, "the grader skipped this item"))
        else:
            evidence = str(verdict.get("evidence", "")).strip()[:300]
            results.append(CheckResult(_name(item), verdict.get("passed") is True, evidence))
    return results


async def _ask(numbered: dict[int, str], transcript: str, grader: LLMClient) -> dict[int, Any]:
    """The grader's verdicts for these items, by their number. It may leave some out."""
    rubric = "\n".join(f"{i}. {item}" for i, item in numbered.items())
    count = "1 item" if len(numbered) == 1 else f"{len(numbered)} items"
    prompt = (
        f"Rubric, {count}:\n{rubric}\n\nConversation, oldest first:\n{transcript}\n\n"
        f"Give a result for each of the {count}, with its number."
    )
    completion = await grader.complete(
        [ChatMessage.system(GRADER_INSTRUCTIONS), ChatMessage.user(prompt)], json_mode=True
    )
    results = json.loads(completion.text or "")["results"]
    return {number: r for r in results if (number := _item_of(r)) in numbered}


def _item_of(result: Any) -> int | None:
    """The number of the item a result is for. A result that doesn't say, such as one keyed
    "item 1", is for none of them: its item counts as left out and gets asked for again."""
    try:
        return int(result["item"])
    except (KeyError, TypeError, ValueError):
        return None


async def _ask_again(
    left_out: dict[int, str], transcript: str, grader: LLMClient
) -> dict[int, Any]:
    try:
        return await _ask(left_out, transcript, grader)
    except Exception:
        # They stay without a verdict, and an item without one fails.
        return {}


def _name(item: str) -> str:
    return f"{RUBRIC}{item}"


def _transcript(record: ConversationRecord) -> str:
    lines = []
    for turn in record.turns:
        lines.append(f"Customer: {turn.customer}")
        for event in turn.events:
            lines.append(f"[{event.tool} {json.dumps(event.arguments)} -> {event.status}]")
        lines += [f"Assistant: {reply}" for reply in turn.replies]
    return "\n".join(lines)
