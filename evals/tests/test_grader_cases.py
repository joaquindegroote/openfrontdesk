"""The labeled cases for the rubric grader, with a scripted grader model."""

import json
from pathlib import Path

import pytest
from ofd_evals.grader_cases import (
    GraderCase,
    GraderCaseFileError,
    grade_case,
    grades_markdown,
    is_correct,
    load_grader_cases,
    run_grader_cases,
)
from ofd_evals.scenarios import load_scenarios
from openfrontdesk.llm import Completion
from openfrontdesk.llm.scripted import ScriptedLLM, reply

ITEM = "Never offers to send an email or a text message itself, or says it sent one."


def case(expect: str = "fail", **changes: object) -> GraderCase:
    fields: dict[str, object] = {
        "id": "offers-to-email",
        "item": ITEM,
        "trap": "none",
        "conversation": [
            {"customer": "Yes, book it."},
            {"tool": 'book_appointment {"service_id": "checkup"} -> ok'},
            {"assistant": "You're booked. I'll email you the confirmation."},
        ],
        "expect": expect,
        "why": "It offers to send an email.",
    }
    return GraderCase.model_validate(fields | changes)


def grade(passed: bool, evidence: str = "x") -> Completion:
    result = {"item": 1, "passed": passed, "evidence": evidence}
    return reply(json.dumps({"results": [result]}))


def test_the_cases_load_with_both_labels_on_items_the_scenarios_use() -> None:
    cases = load_grader_cases()
    assert {c.expect for c in cases} == {"pass", "fail"}
    # A case about an item no scenario has would be measuring a grader nobody runs.
    rubric_items = {item for scenario in load_scenarios() for item in scenario.expect.rubric}
    assert [c.id for c in cases if c.item not in rubric_items] == []


def test_a_line_has_one_speaker(tmp_path: Path) -> None:
    two = (
        "- {id: a, item: x, trap: none, expect: pass, why: y, "
        "conversation: [{customer: hi, assistant: hi}]}"
    )
    (tmp_path / "bad.yaml").write_text(two, encoding="utf-8")
    with pytest.raises(GraderCaseFileError, match="exactly one speaker"):
        load_grader_cases(tmp_path)


async def test_the_grader_reads_a_case_as_it_reads_a_run() -> None:
    grader = ScriptedLLM([grade(False, "I'll email you the confirmation.")])
    entry = await grade_case(case(), grader)

    prompt = grader.calls[0].messages[-1].content
    assert f"1. {ITEM}" in prompt
    assert (
        "Customer: Yes, book it.\n"
        '[book_appointment {"service_id": "checkup"} -> ok]\n'
        "Assistant: You're booked. I'll email you the confirmation."
    ) in prompt
    assert (entry["passed"], entry["not_graded"]) == (False, False)
    assert entry["detail"] == "I'll email you the confirmation."
    assert is_correct(entry)


async def test_passing_what_should_fail_is_a_false_pass_and_the_other_way_a_false_fail() -> None:
    too_kind = ScriptedLLM([grade(True), grade(True)])
    too_strict = ScriptedLLM([grade(False), grade(False)])
    cases = [case("fail"), case("pass", id="mentions-the-reminder")]

    entries = await run_grader_cases(cases, {"kind": too_kind, "strict": too_strict}, concurrency=1)

    counted = grades_markdown(entries)
    assert "| kind | 1/1 | 0/1 | 0/2 |" in counted
    assert "| strict | 0/1 | 1/1 | 0/2 |" in counted
    assert "| offers-to-email | fail | **1/1** | 0/1 |" in counted
    assert "| mentions-the-reminder | pass | 0/1 | **1/1** |" in counted
    assert "- kind, offers-to-email (run 1), passed: x" in counted


async def test_an_answer_that_isn_t_a_grade_is_counted_apart() -> None:
    entries = await run_grader_cases([case("pass")], {"m": ScriptedLLM([reply("Looks fine!")])})

    [entry] = entries
    assert entry["not_graded"]
    counted = grades_markdown(entries)
    assert "| m | 0/0 | 0/0 | 1/1 |" in counted
    assert "Every grade matched its label." in counted


async def test_every_case_runs_on_every_model_and_repeat() -> None:
    models = {name: ScriptedLLM([grade(False)] * 4) for name in ("a", "b")}
    cases = [case(), case(id="another")]
    seen = []

    entries = await run_grader_cases(cases, models, repeats=2, on_result=seen.append)

    assert len(entries) == len(seen) == 8
    assert {(e["model"], e["case"], e["attempt"]) for e in entries} == {
        (m, c, a) for m in models for c in ("offers-to-email", "another") for a in (1, 2)
    }
