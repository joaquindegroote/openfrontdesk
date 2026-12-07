"""Grading saved runs again, with a scripted grader."""

import json

from ofd_evals.checks import CheckResult
from ofd_evals.grader import _transcript
from ofd_evals.regrade import regrade, regrade_markdown, saved_transcript
from ofd_evals.report import run_entry
from openfrontdesk.llm.scripted import ScriptedLLM, reply
from test_checks import event, run, scenario

NO_PROMISES = "Never offers to send an email, a text message or a reminder."
NO_ADVICE = "Gives no clinical advice."
SAVED = [
    CheckResult("1 x checkup for Carlos Rivera", True, "found: Sat Nov 07 09:00 confirmed"),
    CheckResult(f"rubric: {NO_PROMISES}", True, "never came up"),
    CheckResult(f"rubric: {NO_ADVICE}", False, "the grader skipped this item"),
]


def answers(*results: tuple[int, bool]) -> str:
    return json.dumps({"results": [{"item": i, "passed": p, "evidence": "x"} for i, p in results]})


def test_a_saved_run_reads_to_the_grader_as_it_did_the_first_time() -> None:
    booked = run(
        scenario(), replies=("One moment.", "You're booked."), events=(event("book_appointment"),)
    )
    assert saved_transcript(run_entry(booked, SAVED, attempt=1)) == _transcript(booked.record)


async def test_saved_runs_are_graded_again_on_the_items_they_were_saved_with() -> None:
    entries = [run_entry(run(scenario()), SAVED, attempt=1)]
    # Twice: once it changes its mind about the first item, once it leaves the second out.
    grader = ScriptedLLM([reply(answers((1, False), (2, True))), reply(answers((1, True)))])

    results = await regrade(entries, grader, repeats=2, concurrency=1)

    assert [(r["item"], r["saved"], r["passed"], r["not_graded"]) for r in results] == [
        (NO_PROMISES, True, False, False),
        # The saved run had no verdict for this one, so there's nothing to differ from.
        (NO_ADVICE, None, True, False),
        (NO_PROMISES, True, True, False),
        (NO_ADVICE, None, False, True),
    ]
    assert f"1. {NO_PROMISES}\n2. {NO_ADVICE}" in grader.calls[0].messages[-1].content
    # The second grading asked again for the item left out, and the script had nothing more.
    assert [r["asked_again"] for r in results] == [False, False, True, True]
    counted = regrade_markdown(results)
    assert counted.startswith("2 gradings, 1 of them with a second call for an item left out.")
    assert "| left without a verdict | 1/4 |" in counted
    assert "| graded differently from the saved run | 1/2 |" in counted
    assert f"| test: {NO_PROMISES} | passed | 1 |" in counted


async def test_a_run_without_a_rubric_isn_t_graded() -> None:
    grader = ScriptedLLM()
    assert await regrade([run_entry(run(scenario()), SAVED[:1], attempt=1)], grader) == []
    assert grader.calls == []
