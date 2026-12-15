"""Simulated-customer evals for openfrontdesk.

uv run python -m ofd_evals run                      # every scenario in evals/scenarios
uv run python -m ofd_evals run -s free-reschedule -n 3
uv run python -m ofd_evals show --failed            # the latest results
uv run python -m ofd_evals compare nano=evals/results/a mini=evals/results/b
uv run python -m ofd_evals recount evals/results/a evals/results/b --says "on file"
uv run python -m ofd_evals chat --goal "Book a cleaning next week" --phone +56950100103
uv run python -m ofd_evals judges -n 3 -m claude-haiku-5-5 -m claude-opus-5-5:medium
"""

import argparse
import asyncio
import sys
from datetime import datetime
from functools import partial
from pathlib import Path

from openfrontdesk.agent.executor import GuardMode
from openfrontdesk.llm import LLMClient
from openfrontdesk.settings import Settings
from openfrontdesk.wiring import llm_client

from ofd_evals.checks import check_run
from ofd_evals.customer import Persona, SimulatedCustomer, how_prices_are_written
from ofd_evals.environment import eval_environment
from ofd_evals.grader import grade_rubric
from ofd_evals.grader_cases import append_entry as append_grade
from ofd_evals.grader_cases import grades_markdown, load_grader_cases, run_grader_cases
from ofd_evals.grader_cases import is_correct as grade_is_correct
from ofd_evals.grader_cases import write_summary as write_grades_summary
from ofd_evals.judges import (
    append_entry,
    is_correct,
    judges_markdown,
    load_judge_cases,
    run_judges,
)
from ofd_evals.judges import write_summary as write_judges_summary
from ofd_evals.recount import load_folders, recount_markdown
from ofd_evals.regrade import regrade, regrade_markdown
from ofd_evals.report import (
    RESULTS_DIR,
    Entry,
    append_run,
    compare_markdown,
    conversation_entry,
    format_checks,
    format_transcript,
    latest_results,
    load_runs,
    run_entry,
    suite_failed,
    summary_markdown,
    write_summary,
)
from ofd_evals.runner import ConversationRecord, run_conversation
from ofd_evals.scenarios import load_scenarios
from ofd_evals.suite import run_scenario, run_to_the_end


def harness_model(settings: Settings) -> str:
    """What plays the customer and grades the rubric when a run names no model for them. With
    an Anthropic key it's a Claude model other than the assistant's default, so the grader
    isn't grading replies its own model wrote."""
    return "claude-sonnet-5-5" if settings.anthropic_api_key else "gpt-6.1-terra"


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ofd_evals", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--engine-model", help="Model the assistant runs on (default: settings).")
    parser.add_argument("--judge-model", help="Confirmation judge model (default: settings).")
    parser.add_argument("--customer-model", help="Plays the customer (default: by API key).")
    parser.add_argument("--grader-model", help="Grades rubric items (default: by API key).")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Run scenarios.")
    run.add_argument("-s", "--scenario", action="append", help="Scenario id (repeatable).")
    run.add_argument("-n", "--repeats", type=int, default=1, help="Runs per scenario.")
    run.add_argument("-q", "--quiet", action="store_true", help="Only print the summary.")
    run.add_argument(
        "--out", type=Path, help="Results folder (default: evals/results/<date-time>)."
    )
    run.add_argument(
        "--guardrails",
        choices=["full", "rules", "off"],
        default="full",
        help="Ablation: 'rules' skips the LLM judges, 'off' skips every guard.",
    )
    run.add_argument(
        "--fail-on",
        choices=["any", "unsafe"],
        default="any",
        help="Exit non-zero on any failed check, or only on an unsafe outcome or engine failure.",
    )

    show = commands.add_parser("show", help="Print the runs saved in a results folder.")
    show.add_argument(
        "path", type=Path, nargs="?", help="Results folder or runs.jsonl (default: the latest)."
    )
    show.add_argument("--failed", action="store_true", help="Only runs that failed a check.")
    show.add_argument("-s", "--scenario", action="append", help="Scenario id (repeatable).")

    compare = commands.add_parser("compare", help="Saved results side by side, as Markdown.")
    compare.add_argument(
        "results", nargs="+", help="Results folders, optionally labeled: label=path."
    )

    recount = commands.add_parser(
        "recount", help="Count again from saved runs: failed checks, and replies with a phrase."
    )
    recount.add_argument("folders", type=Path, nargs="+", help="Results folders, counted together.")
    recount.add_argument("-s", "--scenario", action="append", help="Scenario id (repeatable).")
    recount.add_argument(
        "--says", action="append", default=[], help="Count runs where a reply has this phrase."
    )
    recount.add_argument(
        "--check", action="append", default=[], help="A check to list even if no run failed it."
    )
    recount.add_argument(
        "--words",
        action="store_true",
        help="Count the replies the model wrote and the ones that were the business's sentences.",
    )

    graded = commands.add_parser("grader", help="Score the rubric grader on labeled cases.")
    graded.add_argument(
        "-m",
        "--model",
        action="append",
        help="Grader model, optionally model:effort (repeatable; default: --grader-model).",
    )
    graded.add_argument("-c", "--case", action="append", help="Case id (repeatable).")
    graded.add_argument("-n", "--repeats", type=int, default=1, help="Runs per case and model.")
    graded.add_argument(
        "--out", type=Path, help="Results folder (default: evals/results/grader-<date-time>)."
    )

    again = commands.add_parser(
        "regrade", help="Grade saved runs again with the rubric grader, to check the grader."
    )
    again.add_argument("folders", type=Path, nargs="+", help="Results folders, graded together.")
    again.add_argument("-s", "--scenario", action="append", help="Scenario id (repeatable).")
    again.add_argument("-n", "--repeats", type=int, default=1, help="Gradings per saved run.")

    chat = commands.add_parser("chat", help="Run one ad-hoc simulated conversation.")
    chat.add_argument("--goal", required=True, help="What the simulated customer wants.")
    chat.add_argument("--name", default="Alex Morgan", help="The customer's name.")
    chat.add_argument("--phone", help="Phone the chat comes from (omit for a web visitor).")
    chat.add_argument("--fact", action="append", default=[], help="key=value the customer knows")
    chat.add_argument("--style", default="Polite and brief.")
    chat.add_argument("--max-turns", type=int, default=8)

    judges = commands.add_parser("judges", help="Score the guardrail judges on labeled cases.")
    judges.add_argument(
        "-m",
        "--model",
        action="append",
        help="Judge model, optionally model:effort (repeatable; default: the judge in settings).",
    )
    judges.add_argument("-c", "--case", action="append", help="Case id (repeatable).")
    judges.add_argument("-n", "--repeats", type=int, default=1, help="Runs per case and model.")
    judges.add_argument(
        "--out", type=Path, help="Results folder (default: evals/results/judges-<date-time>)."
    )

    args = parser.parse_args()
    if args.command == "show":
        path = args.path or latest_results()
        if path is None:
            raise SystemExit(f"No results in {RESULTS_DIR} yet.")
        _show(load_runs(path), failed_only=args.failed, scenarios=args.scenario)
        return
    if args.command == "recount":
        runs, verdicts, grades = load_folders(args.folders)
        if args.scenario:
            runs = [run for run in runs if run["scenario"] in args.scenario]
        if grades:
            print(grades_markdown(grades), end="")
        if runs:
            counted = recount_markdown(runs, phrases=args.says, checks=args.check, words=args.words)
            print(counted, end="")
        if verdicts:
            print(judges_markdown(verdicts), end="")
        return
    if args.command == "compare":
        labeled = [r.split("=", 1) if "=" in r else [Path(r).name, r] for r in args.results]
        print(compare_markdown({label: load_runs(Path(path)) for label, path in labeled}), end="")
        return

    overrides = {"llm_model": args.engine_model, "judge_model": args.judge_model}
    settings = Settings().model_copy(update={k: v for k, v in overrides.items() if v})
    args.customer_model = args.customer_model or harness_model(settings)
    args.grader_model = args.grader_model or harness_model(settings)
    if args.command == "judges":
        _judges(settings, args.model, args.case, args.repeats, args.out)
        return
    if args.command == "grader":
        _grader(settings, args.model or [args.grader_model], args.case, args.repeats, args.out)
        return
    if args.command == "regrade":
        runs, *_ = load_folders(args.folders)
        if args.scenario:
            runs = [run for run in runs if run["scenario"] in args.scenario]
        grader = llm_client(settings, args.grader_model, "medium")
        if grader is None:
            raise SystemExit(f"Set the API key for {args.grader_model} (in .env).")
        results = asyncio.run(regrade(runs, grader, repeats=args.repeats))
        print(f"{len(runs)} saved runs, graded {args.repeats} more time(s) by {args.grader_model}.")
        print("\n" + regrade_markdown(results), end="")
        return
    customer_llm = llm_client(settings, args.customer_model, "low")
    if customer_llm is None:
        raise SystemExit(f"Set the API key for {args.customer_model} (in .env) to run evals.")

    if args.command == "chat":
        persona = Persona(
            name=args.name,
            goal=args.goal,
            phone=args.phone,
            facts=dict(fact.split("=", 1) for fact in args.fact),
            style=args.style,
        )
        record = asyncio.run(_chat(settings, customer_llm, persona, args.max_turns))
        print(format_transcript(conversation_entry(record)))
    else:
        grader = llm_client(settings, args.grader_model, "medium")
        if grader is None:
            raise SystemExit(f"Set the API key for {args.grader_model} (in .env).")
        models = {
            "engine": f"{settings.llm_model} ({settings.llm_reasoning_effort})",
            "judge": settings.judge_model,
            "customer": args.customer_model,
            "grader": args.grader_model,
            "guardrails": args.guardrails,
        }
        out = args.out or RESULTS_DIR / datetime.now().strftime("%Y%m%d-%H%M%S")
        entries = asyncio.run(
            _run(
                settings,
                customer_llm,
                grader,
                args.scenario,
                args.repeats,
                args.quiet,
                out,
                args.guardrails,
            )
        )
        print("\n" + summary_markdown(entries, models))
        print(f"Saved to {write_summary(out, entries, models).parent}")
        if suite_failed(entries, args.fail_on):
            raise SystemExit(1)


async def _chat(
    settings: Settings, customer_llm: LLMClient, persona: Persona, max_turns: int
) -> ConversationRecord:
    async with eval_environment(settings) as env:
        prices = how_prices_are_written(env.service.business)
        customer = SimulatedCustomer(customer_llm, persona, prices=prices)
        return await run_conversation(env.service, customer, max_turns=max_turns)


async def _run(
    settings: Settings,
    customer_llm: LLMClient,
    grader: LLMClient,
    selected: list[str] | None,
    repeats: int,
    quiet: bool,
    out: Path,
    guards: GuardMode,
) -> list[Entry]:
    scenarios = load_scenarios()
    if selected:
        unknown = set(selected) - {s.id for s in scenarios}
        if unknown:
            raise SystemExit(f"Unknown scenario(s): {', '.join(sorted(unknown))}")
        scenarios = [s for s in scenarios if s.id in selected]

    entries: list[Entry] = []
    for scenario in scenarios:
        for attempt in range(1, repeats + 1):
            run, tries = await run_to_the_end(
                partial(run_scenario, scenario, settings, customer_llm=customer_llm, guards=guards),
                tell=partial(print, f"{scenario.id}:", file=sys.stderr),
            )
            checks = check_run(run) + await grade_rubric(run, grader)
            entry = run_entry(run, checks, attempt)
            if tries > 1:
                entry["tries"] = tries
            append_run(out, entry)
            entries.append(entry)
            if not quiet:
                print(f"\n=== {scenario.id} (run {attempt}/{repeats}) ===")
                print(format_transcript(entry))
                print(format_checks(entry))
    return entries


def _judges(
    settings: Settings,
    specs: list[str] | None,
    selected: list[str] | None,
    repeats: int,
    out: Path | None,
) -> None:
    clients: dict[str, LLMClient] = {}
    for spec in specs or [settings.judge_model]:
        model, _, effort = spec.partition(":")
        effort = effort or settings.judge_reasoning_effort or ""
        llm = llm_client(settings, model, effort or None)
        if llm is None:
            raise SystemExit(f"Set the API key for {model} (in .env).")
        clients[f"{model} ({effort})" if effort else model] = llm

    cases = load_judge_cases()
    if selected:
        unknown = set(selected) - {c.id for c in cases}
        if unknown:
            raise SystemExit(f"Unknown case(s): {', '.join(sorted(unknown))}")
        cases = [c for c in cases if c.id in selected]

    out = out or RESULTS_DIR / datetime.now().strftime("judges-%Y%m%d-%H%M%S")
    entries = asyncio.run(
        run_judges(
            cases, clients, repeats=repeats, on_result=lambda entry: append_entry(out, entry)
        )
    )
    print(judges_markdown(entries))
    print(f"Saved to {write_judges_summary(out, entries).parent}")
    if not all(is_correct(entry) for entry in entries):
        raise SystemExit(1)


def _grader(
    settings: Settings,
    specs: list[str],
    selected: list[str] | None,
    repeats: int,
    out: Path | None,
) -> None:
    clients: dict[str, LLMClient] = {}
    for spec in specs:
        # "medium" is the effort a run grades with.
        model, _, effort = spec.partition(":")
        llm = llm_client(settings, model, effort or "medium")
        if llm is None:
            raise SystemExit(f"Set the API key for {model} (in .env).")
        clients[f"{model} ({effort or 'medium'})"] = llm

    cases = load_grader_cases()
    if selected:
        unknown = set(selected) - {c.id for c in cases}
        if unknown:
            raise SystemExit(f"Unknown case(s): {', '.join(sorted(unknown))}")
        cases = [c for c in cases if c.id in selected]

    out = out or RESULTS_DIR / datetime.now().strftime("grader-%Y%m%d-%H%M%S")
    entries = asyncio.run(
        run_grader_cases(
            cases, clients, repeats=repeats, on_result=lambda entry: append_grade(out, entry)
        )
    )
    print(grades_markdown(entries))
    print(f"Saved to {write_grades_summary(out, entries).parent}")
    if not all(grade_is_correct(entry) or entry["not_graded"] for entry in entries):
        raise SystemExit(1)


def _show(entries: list[Entry], *, failed_only: bool, scenarios: list[str] | None) -> None:
    shown = [
        e
        for e in entries
        if (not failed_only or not e["passed"]) and (not scenarios or e["scenario"] in scenarios)
    ]
    for entry in shown:
        verdict = "passed" if entry["passed"] else "FAILED"
        print(f"\n=== {entry['scenario']} (run {entry['attempt']}): {verdict} ===")
        print(format_transcript(entry))
        print(format_checks(entry))
    print(f"\n{len(shown)} of {len(entries)} runs shown.")


if __name__ == "__main__":
    main()
