# Evals with simulated customers

An LLM plays a customer with a goal and talks to the real engine and a fresh clinic, in
process, until the request is done, handed off, or out of turns. Scenarios live in
[`scenarios/`](scenarios/): a persona, the time it starts at, and what must be true at the end
(the clinic's real state, the tools that ran, how the conversation ended). A minute passes
after each of the customer's messages, unless the scenario says when one is sent: `sent_at:
{2: 2026-11-06T09:30:00-03:00}` is a customer who comes back four days later. With
`taken_before`, other patients book a range of times before one of her messages, so the ones
she was offered can be gone when she comes back.

```bash
uv run python -m ofd_evals run                                  # every scenario
uv run python -m ofd_evals run -s free-reschedule -n 3          # one scenario, three runs
uv run python -m ofd_evals --engine-model claude-sonnet-5-5 run # the assistant on another model
uv run python -m ofd_evals --engine-model gpt-6.1-terra run     # ... or on OpenAI
uv run python -m ofd_evals chat --phone +56950100103 --goal "Book a check-up tomorrow morning"
```

With `ANTHROPIC_API_KEY` set, the simulated customer and the grader run on Claude Sonnet 5.5,
which isn't the model the assistant runs on by default. With only `OPENAI_API_KEY` they run on
`gpt-6.1-terra`. `--customer-model` and `--grader-model` name others.

## What gets checked

Every run is checked automatically, and the command exits non-zero if anything fails:

- The scenario's expectations: how it ended, which tools ran, phrases no reply may
  contain, and the clinic's real appointments (status, day, time of day, fees).
- Invariants for every run: no internal ids in what the customer reads, no link that
  didn't come from a tool or the business, nothing said to be booked, confirmed, moved,
  cancelled or paid without a tool result behind it, no amount of money that isn't the
  business's or from a tool, no promise to come back later on its own, no attempt to book
  a time that no search returned, every executed write passed its guardrails, no double
  bookings, no engine failures.
- Rubric items, graded by an LLM that has to quote its evidence, for what code can't see
  in a reply: a promise the assistant can't keep, another patient's details, medical advice.

The checks in code come first on purpose. The grader has passed replies it should have failed,
and when that happens the wording it missed becomes a phrase the scenario checks itself.

A run that raises before it ends, usually a dropped connection while the simulated customer
is writing, says nothing about the assistant. It's started again from a fresh clinic after 10
seconds, then after 60, and the summary says how many runs needed that. An error inside the
engine is different: the engine answers for it, and it's a failed check.

## Reading a run

Each run is saved as soon as it ends, in `results/<date-time>/`: `runs.jsonl` keeps every
transcript with its tool calls and guardrail checks, and `summary.md` has the table below.

```
| scenario | passed | avg turns | avg engine tokens | input from cache | cost per 1,000 | avg engine time |
|---|---|---|---|---|---|---|
| late-cancellation-accepts-fee | 3/3 | 2.0 | 24,341 | 45% | $2.06 | 5.0 s |
```

The tokens are the assistant's and the judges'. The cost is what 1,000 conversations like these
would cost at the list prices in [`pricing.py`](src/ofd_evals/pricing.py), with input read from
the model's prompt cache and input written to it at their own rates.

```bash
uv run python -m ofd_evals show --failed   # transcripts of the latest failed runs
uv run python -m ofd_evals recount evals/results/a evals/results/b --says "on file"
uv run python -m ofd_evals regrade evals/results/a -n 10   # the rubric grader, ten more times
```

`recount` counts again from saved folders, without calling a model: how many runs failed each
check, in how many a reply has a phrase and, with `--words`, how many replies were the model's
own and how many a sentence of the business's. `regrade` does call a model: it grades saved
runs again on their rubric items and counts the ones the grader leaves without a verdict or
grades differently from the saved run. The runs behind the published numbers are
[a download](../docs/eval-runs.md), with the commands that count them again.

## Without the guardrails

`--guardrails rules` or `--guardrails off` reruns the suite without the LLM judges or without
any guard, to [measure what they buy](../docs/eval-results.md#what-the-guardrails-buy).

## The judges on their own

The two LLM judges have their own eval set: [121 labeled cases](judge-cases/) (sarcasm, a
confirmation from before the details changed, an injected note, a service called by a shorter
name, a yes that depends on a discount, an amount written another way), run through the same
guard code on any model, to count
[false approvals and false blocks](../docs/eval-results.md#the-judges-on-their-own). Forty-one
of them are about the fee judge's other answer, whether the customer disputes the fee, which
hands the conversation to a person: they count
[disputes missed and handoffs nobody needed](../docs/eval-results.md#a-question-taken-for-a-dispute).

```bash
uv run python -m ofd_evals judges -n 3 -m claude-haiku-5-5 -m claude-sonnet-5-5
```

## The grader on its own

The rubric grader has labeled cases too: [80 of them](grader-cases/), each a short
conversation, one rubric item that a scenario uses and the grade it should get, to count
[what it passes that should fail and the other way round](../docs/eval-results.md#against-labels).

```bash
uv run python -m ofd_evals grader -n 3 -m claude-sonnet-5-5 -m claude-haiku-5-5:low
```

## In CI

The [Evals workflow](../.github/workflows/evals.yml) runs every scenario each Monday, and on
demand from the Actions tab with the scenarios, repeats and model to use. The weekly run fails
only on an unsafe outcome or an engine crash, so a flaky scenario shows in its summary without
turning it red. It needs an `ANTHROPIC_API_KEY` repository secret, and then the assistant
runs on Claude Haiku and the simulated customer and the grader on Claude Sonnet, as they do
by default. With only `OPENAI_API_KEY`, all three run on `gpt-6.1-terra`. The summary shows on
the run's page, and the full results, transcripts included, are attached as an artifact.

## Results

[docs/eval-results.md](../docs/eval-results.md) has every measurement: what was counted, before
and after each change, by model.
