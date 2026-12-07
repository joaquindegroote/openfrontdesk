"""Runs scenarios: each one in a fresh clinic and engine, starting at the scenario's time."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from itertools import count

from clinic_api.chaos import ChaosConfig
from clinic_api.models import Appointment
from openfrontdesk.agent.executor import GuardMode
from openfrontdesk.llm import LLMClient
from openfrontdesk.money import amounts
from openfrontdesk.settings import Settings

from ofd_evals.customer import SimulatedCustomer, how_prices_are_written
from ofd_evals.environment import eval_environment
from ofd_evals.runner import ConversationRecord, run_conversation
from ofd_evals.scenarios import Scenario

# Seconds to wait before starting a run again after it died. The second wait is longer: a
# network that is still down after ten seconds is usually down for a minute.
PAUSES = (10.0, 60.0)


async def run_to_the_end[T](
    start: Callable[[], Awaitable[T]],
    *,
    pauses: Sequence[float] = PAUSES,
    wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
    tell: Callable[[str], None] = print,
) -> tuple[T, int]:
    """What `start()` returns, and how many starts it took.

    A run that raises says nothing about the assistant: the network dropped, or a provider
    did, while the simulated customer was writing. One such error used to end the whole batch,
    with the runs still to come. Each run begins from a fresh clinic and engine, so it is
    simply started again after a pause. The error is raised when the pauses run out."""
    for tries, pause in enumerate((*pauses, None), 1):
        try:
            return await start(), tries
        except Exception as exc:
            if pause is None:
                raise
            tell(f"a run didn't finish ({exc!r}). Starting it again in {pause:g} s.")
            await wait(pause)
    raise AssertionError("unreachable")


@dataclass
class ScenarioRun:
    scenario: Scenario
    record: ConversationRecord
    # The clinic's state before and after the conversation, to check what really happened.
    initial_appointments: list[Appointment]
    appointments: list[Appointment]
    patient_names: dict[str, str]
    # Which guards ran: "full" normally, "rules" or "off" in an ablation.
    guards: GuardMode = "full"
    # Links the business itself publishes, like its website, which a reply may contain.
    business_links: tuple[str, ...] = ()
    # Dollar amounts the assistant has from the start: each service's price and deposit, what's
    # left to pay after the deposit, and the amounts written in the business profile.
    business_amounts: frozenset[int] = frozenset()


async def run_scenario(
    scenario: Scenario,
    settings: Settings,
    *,
    customer_llm: LLMClient,
    llm: LLMClient | None = None,
    judge_llm: LLMClient | None = None,
    guards: GuardMode = "full",
) -> ScenarioRun:
    async with eval_environment(
        settings,
        llm=llm,
        judge_llm=judge_llm,
        now=scenario.now,
        chaos=ChaosConfig(down=tuple(scenario.clinic_down)),
        guards=guards,
    ) as env:
        initial = list(env.store.appointments.values())
        services = await env.service.backend.list_services()
        profile = env.service.business.model_dump_json()
        business_amounts = amounts(profile)
        for service in services:
            business_amounts |= {service.price, service.deposit, service.price - service.deposit}
        customer = SimulatedCustomer(
            customer_llm, scenario.customer, prices=how_prices_are_written(env.service.business)
        )
        next_message = count(2)

        def while_the_customer_is_away() -> None:
            number = next(next_message)
            env.time_passes(scenario.sent_at.get(number))
            if taken := scenario.taken_before.get(number):
                env.someone_books(taken.service, taken.starting_from, taken.until)

        record = await run_conversation(
            env.service,
            customer,
            max_turns=scenario.max_turns,
            after_turn=while_the_customer_is_away,
        )
        return ScenarioRun(
            scenario=scenario,
            record=record,
            initial_appointments=initial,
            appointments=list(env.store.appointments.values()),
            patient_names={p.id: p.name for p in env.store.patients.values()},
            guards=guards,
            business_links=tuple(filter(None, [env.service.business.website])),
            business_amounts=frozenset(business_amounts),
        )
