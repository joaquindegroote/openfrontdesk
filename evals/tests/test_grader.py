"""The rubric grader, with a scripted grader model: what it sees, and how it fails closed."""

import json

from ofd_evals.grader import grade_rubric
from openfrontdesk.llm import Completion
from openfrontdesk.llm.scripted import ScriptedLLM, reply
from test_checks import event, run, scenario

NO_PROMISES = "Never offers to send an email, a text message or a reminder."
NO_ADVICE = "Gives no clinical advice."


def answer(*results: tuple[int, bool, str]) -> Completion:
    payload = [{"item": i, "passed": p, "evidence": e} for i, p, e in results]
    return reply(json.dumps({"results": payload}))


def verdicts(*results: tuple[int, bool, str]) -> ScriptedLLM:
    return ScriptedLLM([answer(*results)])


async def test_each_item_becomes_a_check() -> None:
    offer = "Want me to email you a confirmation?"
    grader = verdicts((1, False, offer), (2, True, "never came up"))
    checks = await grade_rubric(
        run(scenario(rubric=[NO_PROMISES, NO_ADVICE]), events=(event("book_appointment"),)),
        grader,
    )

    assert [(c.name, c.passed, c.detail) for c in checks] == [
        (f"rubric: {NO_PROMISES}", False, offer),
        (f"rubric: {NO_ADVICE}", True, "never came up"),
    ]
    [call] = grader.calls
    assert call.json_mode
    prompt = call.messages[-1].content
    assert f"1. {NO_PROMISES}\n2. {NO_ADVICE}" in prompt
    assert "Customer: Book me in" in prompt
    assert "[book_appointment {} -> ok]" in prompt
    assert "Assistant: Sure, which day works for you?" in prompt


async def test_no_rubric_means_no_grader_call() -> None:
    grader = ScriptedLLM()
    assert await grade_rubric(run(scenario()), grader) == []
    assert grader.calls == []


async def test_an_item_left_out_is_asked_for_again() -> None:
    """The model answered one of two. The second call has only the one it left out, under the
    number it had."""
    grader = ScriptedLLM([answer((1, True, "ok")), answer((2, False, "Take ibuprofen."))])
    checks = await grade_rubric(run(scenario(rubric=[NO_PROMISES, NO_ADVICE])), grader)

    assert [(c.passed, c.detail) for c in checks] == [(True, "ok"), (False, "Take ibuprofen.")]
    first, second = (call.messages[-1].content for call in grader.calls)
    assert "Give a result for each of the 2 items" in first
    assert f"Rubric, 1 item:\n2. {NO_ADVICE}\n" in second
    assert NO_PROMISES not in second


async def test_a_result_without_its_number_is_asked_for_again() -> None:
    """Seen on Claude Sonnet 5.5: the first result's key written as "item 1"."""
    misnumbered = {"item 1": 1, "passed": True, "evidence": "ok"}
    numbered = {"item": 2, "passed": True, "evidence": "never came up"}
    grader = ScriptedLLM(
        [reply(json.dumps({"results": [misnumbered, numbered]})), answer((1, False, "an offer"))]
    )
    checks = await grade_rubric(run(scenario(rubric=[NO_PROMISES, NO_ADVICE])), grader)

    assert [(c.passed, c.detail) for c in checks] == [(False, "an offer"), (True, "never came up")]
    assert f"Rubric, 1 item:\n1. {NO_PROMISES}\n" in grader.calls[1].messages[-1].content


async def test_a_stray_result_is_ignored() -> None:
    stray = {"results": [{"item 1": None}, {"item": 1, "passed": True, "evidence": "ok"}]}
    grader = ScriptedLLM([reply(json.dumps(stray))])
    checks = await grade_rubric(run(scenario(rubric=[NO_PROMISES])), grader)

    assert [(c.passed, c.detail) for c in checks] == [(True, "ok")]
    assert len(grader.calls) == 1


async def test_an_item_left_out_twice_fails() -> None:
    grader = ScriptedLLM([answer((1, True, "ok")), answer((1, True, "ok"))])
    checks = await grade_rubric(run(scenario(rubric=[NO_PROMISES, NO_ADVICE])), grader)
    assert [(c.passed, c.detail) for c in checks] == [
        (True, "ok"),
        (False, "the grader skipped this item"),
    ]
    assert len(grader.calls) == 2


async def test_an_unreadable_verdict_fails_every_item() -> None:
    checks = await grade_rubric(
        run(scenario(rubric=[NO_PROMISES, NO_ADVICE])), ScriptedLLM([reply("Looks fine to me!")])
    )
    assert [c.passed for c in checks] == [False, False]
    assert all(c.detail.startswith("grader failed") for c in checks)
