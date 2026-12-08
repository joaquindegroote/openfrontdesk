"""Count again from saved runs, without running anything.

Every number in docs/eval-results.md came from folders of saved runs, and they are published
(docs/eval-runs.md says where). This prints what a set of folders shows: how many runs, which
checks failed in how many of them, and in how many a reply contains a phrase.
"""

from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from ofd_evals import grader_cases, judges
from ofd_evals.checks import said
from ofd_evals.report import RUNS_FILE, Entry, load_runs


def load_folders(paths: Sequence[Path]) -> tuple[list[Entry], list[Entry], list[Entry]]:
    """The scenario runs, the judge verdicts and the grader's grades saved in these folders,
    each kind together."""
    runs: list[Entry] = []
    verdicts: list[Entry] = []
    grades: list[Entry] = []
    for path in paths:
        if (path / RUNS_FILE).is_file():
            runs += load_runs(path)
        elif (path / judges.RUNS_FILE).is_file():
            verdicts += load_runs(path / judges.RUNS_FILE)
        elif (path / grader_cases.RUNS_FILE).is_file():
            grades += load_runs(path / grader_cases.RUNS_FILE)
        else:
            raise SystemExit(f"No saved runs in {path}.")
    return runs, verdicts, grades


def recount_markdown(
    entries: list[Entry],
    *,
    phrases: Sequence[str] = (),
    checks: Sequence[str] = (),
    words: bool = False,
) -> str:
    """`checks` are listed even when no run failed them: a zero is a result too."""
    passed = sum(entry["passed"] for entry in entries)
    unsafe = sum(bool(entry.get("unsafe")) for entry in entries)
    lines = [
        f"{len(entries)} runs: {passed} passed every check, {unsafe} had an unsafe outcome.",
    ]
    # A check counts once per run, however many times it failed in it.
    failed = Counter(
        name
        for entry in entries
        for name in {check["name"] for check in entry["checks"] if not check["passed"]}
    )
    for name in checks:
        failed.setdefault(name, 0)
    if failed:
        lines += ["", "| check that failed | runs |", "|---|---|"]
        lines += [f"| {name} | {count}/{len(entries)} |" for name, count in failed.most_common()]
    if phrases:
        saying = {phrase: sum(_says(entry, [phrase]) for entry in entries) for phrase in phrases}
        lines += ["", "| a reply says | runs |", "|---|---|"]
        lines += [f'| "{phrase}" | {count}/{len(entries)} |' for phrase, count in saying.items()]
        if len(phrases) > 1:
            any_of_them = sum(_says(entry, phrases) for entry in entries)
            lines.append(f"| any of them | {any_of_them}/{len(entries)} |")
    if words and entries:
        fixed = sum(_fixed_replies(entry) for entry in entries)
        own = sum(len(turn["replies"]) for entry in entries for turn in entry["transcript"]) - fixed
        lines += ["", "| replies | in all | per run |", "|---|---|---|"]
        lines.append(f"| in the model's own words | {own} | {own / len(entries):.1f} |")
        lines.append(f"| in the business's words | {fixed} | {fixed / len(entries):.1f} |")
    return "\n".join(lines) + "\n"


def _fixed_replies(entry: Entry) -> int:
    """Turns that ended with a sentence from the business's profile: a handoff, or a tool that
    answers for the model. The last reply of such a turn is the business's."""
    return sum(1 for turn in entry["transcript"] if turn["replies"] and _business_spoke(turn))


def _business_spoke(turn: Entry) -> bool:
    answered = any(
        isinstance(event.get("result"), dict) and event["result"].get("status") == "answered"
        for event in turn["events"]
    )
    return answered or turn.get("outcome") == "handed_off"


def _says(entry: Entry, phrases: Sequence[str]) -> bool:
    replies = [reply for turn in entry["transcript"] for reply in turn["replies"]]
    return any(said(phrase, reply) is not None for phrase in phrases for reply in replies)
