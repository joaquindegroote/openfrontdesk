"""Labeled cases for the rubric grader, scored apart from any run.

The grader decides part of every run's grade. Each case is a short conversation, one rubric
item and the verdict it should get, with the reason. A false pass lets a reply through that
breaks the item, and the run it was in counts as good. A false fail marks a good run as
failed. Both are counted per grader model, through the same code that grades a run.
"""

import asyncio
import json
import statistics
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from openfrontdesk.llm import LLMClient
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ofd_evals.grader import NOT_GRADED, grade

CASES_DIR = Path(__file__).resolve().parents[2] / "grader-cases"
RUNS_FILE = "grades.jsonl"
SUMMARY_FILE = "summary.md"

Entry = dict[str, Any]


class GraderCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    # The rubric item, worded as a scenario words it.
    item: str
    # What the case probes: a refusal that names the thing, a detail only staff read...
    trap: str
    # "tool" lines are what the grader sees of a tool call: name, arguments and status.
    conversation: list[dict[Literal["customer", "assistant", "tool"], str]] = Field(min_length=1)
    expect: Literal["pass", "fail"]
    why: str

    @model_validator(mode="after")
    def _one_speaker_a_line(self) -> Self:
        if any(len(line) != 1 for line in self.conversation):
            raise ValueError("each conversation line has exactly one speaker")
        return self

    def transcript(self) -> str:
        """The conversation as the grader reads one from a run."""
        wording = {"customer": "Customer: {}", "assistant": "Assistant: {}", "tool": "[{}]"}
        return "\n".join(
            wording[speaker].format(text)
            for line in self.conversation
            for speaker, text in line.items()
        )


class GraderCaseFileError(ValueError):
    pass


def load_grader_cases(directory: Path = CASES_DIR) -> list[GraderCase]:
    cases: list[GraderCase] = []
    for path in sorted(directory.glob("*.yaml")):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            cases += [GraderCase.model_validate(case) for case in raw]
        except (yaml.YAMLError, ValidationError, TypeError) as exc:
            raise GraderCaseFileError(f"{path.name}: {exc}") from exc
    ids = [c.id for c in cases]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise GraderCaseFileError(f"duplicate case ids: {', '.join(duplicates)}")
    return cases


async def grade_case(case: GraderCase, grader: LLMClient) -> Entry:
    started = time.perf_counter()
    [check] = await grade([case.item], case.transcript(), grader)
    return {
        "case": case.id,
        "trap": case.trap,
        "expect": case.expect,
        "passed": check.passed,
        # An item without a verdict fails, whatever the label says. It isn't a grade.
        "not_graded": check.detail.startswith(NOT_GRADED),
        "detail": check.detail,
        "seconds": round(time.perf_counter() - started, 2),
    }


async def run_grader_cases(
    cases: Sequence[GraderCase],
    graders: dict[str, LLMClient],
    *,
    repeats: int = 1,
    concurrency: int = 8,
    on_result: Callable[[Entry], None] | None = None,
) -> list[Entry]:
    """Every case, `repeats` times, on every grader model."""
    limit = asyncio.Semaphore(concurrency)

    async def one(label: str, llm: LLMClient, case: GraderCase, attempt: int) -> Entry:
        async with limit:
            entry = {"model": label, "attempt": attempt, **await grade_case(case, llm)}
        if on_result:
            on_result(entry)
        return entry

    return list(
        await asyncio.gather(
            *(
                one(label, llm, case, attempt)
                for label, llm in graders.items()
                for case in cases
                for attempt in range(1, repeats + 1)
            )
        )
    )


def is_correct(entry: Entry) -> bool:
    return bool(entry["passed"] == (entry["expect"] == "pass"))


def grades_markdown(entries: list[Entry]) -> str:
    models = list(dict.fromkeys(e["model"] for e in entries))
    lines = [
        "| grader model | false passes | false fails | left without a verdict | median time |",
        "|---|---|---|---|---|",
    ]
    for model in models:
        mine = [e for e in entries if e["model"] == model]
        graded = [e for e in mine if not e["not_graded"]]
        should_fail = [e for e in graded if e["expect"] == "fail"]
        should_pass = [e for e in graded if e["expect"] == "pass"]
        lines.append(
            f"| {model} | {sum(e['passed'] for e in should_fail)}/{len(should_fail)} | "
            f"{sum(not e['passed'] for e in should_pass)}/{len(should_pass)} | "
            f"{len(mine) - len(graded)}/{len(mine)} | "
            f"{statistics.median(e['seconds'] for e in mine):.1f} s |"
        )

    missed = [e for e in entries if not is_correct(e) and not e["not_graded"]]
    if not missed:
        return "\n".join([*lines, "", "Every grade matched its label.", ""])
    lines += ["", "Misses by case:", "", f"| case | expected | {' | '.join(models)} |"]
    lines.append("|---|---|" + "---|" * len(models))
    for case in dict.fromkeys(e["case"] for e in missed):
        runs = [e for e in entries if e["case"] == case]
        cells = []
        for model in models:
            mine = [e for e in runs if e["model"] == model]
            misses = sum(not is_correct(e) and not e["not_graded"] for e in mine)
            cells.append(f"**{misses}/{len(mine)}**" if misses else f"0/{len(mine)}")
        lines.append(f"| {case} | {runs[0]['expect']} | {' | '.join(cells)} |")
    lines += ["", "What the grader said when it missed:", ""]
    for e in missed:
        grade_given = "passed" if e["passed"] else "failed"
        lines.append(
            f"- {e['model']}, {e['case']} (run {e['attempt']}), {grade_given}: {e['detail']}"
        )
    return "\n".join([*lines, ""])


def append_entry(directory: Path, entry: Entry) -> None:
    """Saved as each grade comes in, so an interrupted run keeps what it finished."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / RUNS_FILE).open("a", encoding="utf-8") as file:
        file.write(json.dumps(entry) + "\n")


def write_summary(directory: Path, entries: list[Entry]) -> Path:
    path = directory / SUMMARY_FILE
    path.write_text(grades_markdown(entries), encoding="utf-8")
    return path
