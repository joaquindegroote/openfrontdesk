"""Grade saved runs again.

The rubric grader is a model too, and nothing checked it. This runs it once more over
conversations that are already saved, with the rubric items they were graded on, and counts
two things: the items it left without a verdict, and the ones it graded differently from the
grade the run was saved with.
"""

import asyncio
import json
from collections import Counter

from openfrontdesk.llm import LLMClient

from ofd_evals.grader import NOT_GRADED, RUBRIC, grade
from ofd_evals.report import Entry


def saved_transcript(entry: Entry) -> str:
    """A saved run as the grader read it the first time."""
    lines = []
    for turn in entry["transcript"]:
        lines.append(f"Customer: {turn['customer']}")
        for event in turn["events"]:
            lines.append(f"[{event['tool']} {json.dumps(event['arguments'])} -> {event['status']}]")
        lines += [f"Assistant: {reply}" for reply in turn["replies"]]
    return "\n".join(lines)


async def regrade(
    entries: list[Entry], grader: LLMClient, *, repeats: int = 1, concurrency: int = 8
) -> list[Entry]:
    """One result per rubric item and grading: what the run was saved with, and what the
    grader says now."""
    limit = asyncio.Semaphore(concurrency)

    async def one(entry: Entry) -> list[Entry]:
        saved = [c for c in entry["checks"] if c["name"].startswith(RUBRIC)]
        if not saved:
            return []
        async with limit:
            now = await grade(
                [c["name"].removeprefix(RUBRIC) for c in saved], saved_transcript(entry), grader
            )
        return [
            {
                "scenario": entry["scenario"],
                "item": before["name"].removeprefix(RUBRIC),
                # None when the saved run had no verdict for it either.
                "saved": None if before["detail"].startswith(NOT_GRADED) else before["passed"],
                "passed": after.passed,
                "not_graded": after.detail.startswith(NOT_GRADED),
            }
            for before, after in zip(saved, now, strict=True)
        ]

    batches = await asyncio.gather(*(one(e) for e in entries for _ in range(repeats)))
    return [result for batch in batches for result in batch]


def regrade_markdown(results: list[Entry]) -> str:
    graded = [r for r in results if not r["not_graded"]]
    comparable = [r for r in graded if r["saved"] is not None]
    changed = [r for r in comparable if r["passed"] != r["saved"]]
    lines = [
        "| rubric items | |",
        "|---|---|",
        f"| left without a verdict | {len(results) - len(graded)}/{len(results)} |",
        f"| graded differently from the saved run | {len(changed)}/{len(comparable)} |",
    ]
    if changed:
        lines += ["", "| graded differently | saved as | times |", "|---|---|---|"]
        by_item = Counter((r["scenario"], r["item"], r["saved"]) for r in changed)
        for (scenario, item, saved), times in by_item.most_common():
            lines.append(f"| {scenario}: {item} | {'passed' if saved else 'failed'} | {times} |")
    return "\n".join(lines) + "\n"
