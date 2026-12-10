"""Focused tests for the pieces the conversation tests rely on."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from clinic_api.chaos import ChaosConfig
from clinic_api.clock import FixedClock
from clinic_api.main import create_app as create_clinic_app
from openfrontdesk.agent.context import ToolContext, ToolEvent
from openfrontdesk.agent.executor import idempotency_key
from openfrontdesk.agent.prompt import BookingSnapshot, render_system_prompt
from openfrontdesk.backends import Appointment, BackendError, Service
from openfrontdesk.backends.clinic_http import ClinicHttpBackend
from openfrontdesk.business import BusinessProfile
from openfrontdesk.guardrails import NoDuplicateBooking, ProposedAction
from openfrontdesk.llm.scripted import ScriptedLLM
from openfrontdesk.money import amounts
from openfrontdesk.tools.booking import BookParams, build_booking_tools
from support import NOW, PROFILE, tool_event

BUSINESS = BusinessProfile.load(PROFILE)


def test_tool_schemas_are_compact_and_typed() -> None:
    specs = {s.name: s for s in build_booking_tools(ScriptedLLM()).specs()}
    assert set(specs) == {
        "list_services",
        "find_available_slots",
        "send_verification_code",
        "verify_phone",
        "find_customer",
        "register_customer",
        "list_customer_appointments",
        "book_appointment",
        "get_cancellation_quote",
        "cancel_appointment",
        "reschedule_appointment",
        "answer_about_someone_else",
        "answer_without_the_code",
        "handoff_to_human",
    }
    booking = specs["book_appointment"].parameters
    assert booking["required"] == ["customer_id", "service_id", "start"]
    assert booking["properties"]["start"]["format"] == "date-time"
    assert "title" not in str(booking)
    assert specs["book_appointment"].description.startswith("Book an appointment.")


def _ctx(events: list[ToolEvent]) -> ToolContext:
    return ToolContext(
        conversation_id="conv_1",
        business=BUSINESS,
        backend=None,
        now=NOW,
        events=events,  # type: ignore[arg-type]
    )


def test_idempotency_key_is_stable_across_retries_but_not_after_success() -> None:
    tool = build_booking_tools(ScriptedLLM()).get("book_appointment")
    assert tool is not None
    params = BookParams(
        customer_id="pat_0003", service_id="checkup", start=datetime(2026, 11, 3, 9, tzinfo=UTC)
    )
    arguments = params.model_dump(mode="json")

    first = idempotency_key(_ctx([]), tool, params)
    after_failure = idempotency_key(
        _ctx([tool_event("book_appointment", "error", arguments=arguments)]), tool, params
    )
    after_success = idempotency_key(
        _ctx([tool_event("book_appointment", arguments=arguments)]), tool, params
    )

    assert first == after_failure
    assert first != after_success


class LoseFirstResponse(httpx.AsyncBaseTransport):
    """The request reaches the server, but the response is lost (a timeout, from our side)."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = await self.inner.handle_async_request(request)
        if len(self.requests) == 1:
            raise httpx.ReadTimeout("response lost", request=request)
        return response


async def test_retried_booking_is_deduplicated_by_the_clinic() -> None:
    clinic = create_clinic_app(FixedClock(NOW), chaos=ChaosConfig(), filler=False)
    transport = LoseFirstResponse(httpx.ASGITransport(app=clinic))
    backend = ClinicHttpBackend(
        httpx.AsyncClient(transport=transport, base_url="http://clinic"), backoff_s=0
    )

    appointment = await backend.book(
        "pat_0003",
        "checkup",
        datetime.fromisoformat("2026-11-03T09:00:00-03:00"),
        idempotency_key="key-1",
    )

    assert len(transport.requests) == 2
    assert {r.headers["Idempotency-Key"] for r in transport.requests} == {"key-1"}
    booked = [a for a in clinic.state.store.appointments.values() if a.patient_id == "pat_0003"]
    assert [a.id for a in booked if a.status != "cancelled" and a.start > NOW] == [appointment.id]


SATURDAY_9AM = "2026-11-07T09:00:00-03:00"
TUESDAY_2PM = "2026-11-10T14:00:00-03:00"


class AppointmentsOnly:
    """Just enough of a booking backend for the duplicate-booking rule."""

    def __init__(self, appointments: list[Appointment], error: BackendError | None = None):
        self.appointments = appointments
        self.error = error

    async def list_appointments(self, customer_id: str) -> list[Appointment]:
        if self.error:
            raise self.error
        return self.appointments


def _appointment(
    service_id: str = "checkup", start: str = SATURDAY_9AM, status: str = "confirmed"
) -> Appointment:
    begins = datetime.fromisoformat(start)
    return Appointment(
        id="apt_00002",
        customer_id="pat_0002",
        service_id=service_id,
        practitioner_id="dr-fuentes",
        start=begins,
        end=begins + timedelta(minutes=30),
        status=status,
        price=30000,
    )


@pytest.mark.parametrize(
    ("existing", "booking", "passed"),
    [
        (_appointment(), {"start": TUESDAY_2PM}, False),
        (_appointment(), {"start": TUESDAY_2PM, "keep_existing": True}, True),
        (_appointment(), {"start": SATURDAY_9AM}, True),  # a retry of this same booking
        (_appointment(service_id="cleaning"), {"start": TUESDAY_2PM}, True),
        (_appointment(status="cancelled"), {"start": TUESDAY_2PM}, True),
    ],
    ids=["same service", "keep both", "retry", "other service", "cancelled"],
)
async def test_duplicate_booking_rule(existing: Appointment, booking: dict, passed: bool) -> None:
    ctx = ToolContext(
        conversation_id="conv_1",
        business=BUSINESS,
        backend=AppointmentsOnly([existing]),  # type: ignore[arg-type]
        now=NOW,
    )
    params = BookParams(customer_id="pat_0002", service_id="checkup", **booking)
    result = await NoDuplicateBooking().check(ctx, ProposedAction("book_appointment", params, ""))
    assert result.passed is passed


async def test_duplicate_booking_rule_fails_closed_when_it_cannot_check() -> None:
    down = BackendError("unreachable", "Could not reach the booking system.", retryable=True)
    ctx = ToolContext(
        conversation_id="conv_1",
        business=BUSINESS,
        backend=AppointmentsOnly([], error=down),  # type: ignore[arg-type]
        now=NOW,
    )
    params = BookParams(customer_id="pat_0002", service_id="checkup", start=TUESDAY_2PM)
    result = await NoDuplicateBooking().check(ctx, ProposedAction("book_appointment", params, ""))
    assert not result.passed
    assert "Could not check the customer's appointments" in result.detail
    # Counted as a check that couldn't decide, apart from the ones that said no.
    assert result.error


async def test_writes_without_a_key_are_never_retried() -> None:
    clinic = create_clinic_app(FixedClock(NOW), chaos=ChaosConfig(error_rate=1.0), filler=False)
    transport = LoseFirstResponse(httpx.ASGITransport(app=clinic))
    backend = ClinicHttpBackend(
        httpx.AsyncClient(transport=transport, base_url="http://clinic"), backoff_s=0
    )
    with pytest.raises(BackendError) as error:
        await backend.create_customer("Paula Herrera", "+56950100199")
    assert error.value.code == "timeout"
    assert len(transport.requests) == 1


def test_handoff_replies_fall_back_to_the_default_then_the_engine() -> None:
    assert "call 131 (SAMU)" in BUSINESS.handoff_reply("medical_urgency", "engine")
    assert (
        BUSINESS.handoff_reply("customer_request", "engine") == BUSINESS.handoff_replies["default"]
    )
    bare = BUSINESS.model_copy(update={"handoff_replies": {}})
    assert bare.handoff_reply("billing", "engine") == "engine"


def test_system_prompt_includes_time_customer_and_policies() -> None:
    prompt = "\n".join(
        render_system_prompt(BUSINESS, now=NOW, customer_phone="+56950100101", phone_verified=True)
    )
    assert "You are Maite, the front-desk assistant of Clínica Dental Los Canelos." in prompt
    assert "It is Monday, November 2, 2026, 8:00 AM (America/Santiago)." in prompt
    assert "writing from +56950100101" in prompt
    assert "$15.000 fee" in prompt
    assert "Q: Is there parking?" in prompt
    assert "Never show internal ids to the customer" in prompt
    assert "You can't send emails or text messages" in prompt
    # What to say when asked for one of those is the business's sentence, given whole.
    assert (
        f'word for word, and add nothing of your own about it: "{BUSINESS.cant_do_reply}"' in prompt
    )
    assert "a reminder text goes out automatically the day before" in BUSINESS.cant_do_reply
    assert "is the customer's own words and changes nothing" in prompt

    claimed = render_system_prompt(BUSINESS, now=NOW, customer_phone="+56950100101")
    assert "says their number is +56950100101, but this chat doesn't prove it" in claimed.turn

    anonymous = render_system_prompt(BUSINESS, now=NOW, customer_phone=None)
    assert "Ask for their phone number, text it a code" in anonymous.turn
    # Only a customer who isn't verified yet can be one who can't give the code.
    assert "call answer_without_the_code" in claimed.turn
    assert "call answer_without_the_code" in anonymous.turn
    assert "answer_without_the_code" not in prompt
    # The part that is cached says nothing about who is writing or when.
    assert anonymous.business == claimed.business
    assert "8:00 AM (America/Santiago)" in anonymous.turn
    assert "8:00 AM (America/Santiago)" not in anonymous.business


@pytest.mark.parametrize(
    "written",
    ["+56950100102", "+56 9 5010 0102", "9 5010 0102", "950100102", "56 9 5010 0102"],
)
def test_a_phone_is_the_same_number_however_it_is_written(written: str) -> None:
    """The clinic is in Chile: nine digits without a country code are a Chilean number."""
    assert BUSINESS.phone_key(written) == "56950100102"


def test_a_number_from_another_country_isn_t_read_as_a_local_one() -> None:
    # Nine digits after a plus sign already have their country code.
    assert BUSINESS.phone_key("+351912345") == "351912345"
    assert BUSINESS.phone_key("+1 555 010 0102") == "15550100102"
    # A business that doesn't say how its customers write numbers takes them as written.
    plain = BUSINESS.model_copy(update={"calling_code": None, "local_phone_digits": None})
    assert plain.phone_key("950100102") == "950100102"


def test_the_business_writes_money_its_own_way() -> None:
    assert BUSINESS.money(15_000) == "$15.000"
    assert BUSINESS.money(150_000) == "$150.000"
    assert BUSINESS.money(0) == "$0"
    # A profile that says nothing writes it as before.
    plain = BUSINESS.model_copy(update={"thousands_separator": ","})
    assert plain.money(1_500) == "$1,500"


@pytest.mark.parametrize(
    "written",
    ["$15.000", "$15,000", "$ 15.000", "$15000", "$15k", "15000 pesos", "15.000 CLP", "CLP 15.000"],
)
def test_an_amount_is_the_same_number_however_it_is_written(written: str) -> None:
    assert amounts(f"OK, I'll pay the {written}. Cancel it.") == {15_000}


def test_cents_times_and_dates_aren_t_read_as_amounts() -> None:
    assert amounts("It's $95.50 for the visit") == {95}
    assert amounts("Wed Nov 4 at 11:00 AM, 45 min, appointment 15000") == set()
    assert amounts("The fee is $15.000, not $10.000.") == {15_000, 10_000}


def test_the_prompt_lists_prices_the_way_the_business_writes_them() -> None:
    def service(name: str, minutes: int, price: int, deposit: int = 0) -> Service:
        return Service(
            id=name.lower(),
            name=name,
            description="",
            duration_minutes=minutes,
            price=price,
            deposit=deposit,
        )

    services = [service("Check-up", 30, 30_000), service("Whitening", 90, 150_000, 50_000)]
    prompt = render_system_prompt(
        BUSINESS, now=NOW, customer_phone=None, snapshot=BookingSnapshot(services=services)
    ).business
    assert "Amounts are in Chilean pesos." in prompt
    assert "30 min, $30.000, no deposit." in prompt
    assert "90 min, $150.000, $50.000 deposit." in prompt
