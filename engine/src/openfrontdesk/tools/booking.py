"""The standard toolset for appointment-based businesses."""

import re
from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from openfrontdesk.agent.context import FixedReply, HandoffRequest, ToolContext
from openfrontdesk.backends import Appointment, BackendError, Slot
from openfrontdesk.guardrails import (
    CancellationFeeDisclosed,
    CustomerConfirmed,
    FeeAccepted,
    IdentityVerified,
    NoDuplicateBooking,
    StartsInFuture,
)
from openfrontdesk.guardrails.rules import latest_quote
from openfrontdesk.llm import LLMClient
from openfrontdesk.timefmt import short_label
from openfrontdesk.tools.registry import ToolRegistry

MAX_SLOTS_SHOWN = 8
MAX_SLOTS_PER_DAY = 3
MAX_SEARCH_DAYS = 14
MAX_CODES_PER_CONVERSATION = 3


class NoParams(BaseModel):
    pass


class FindSlotsParams(BaseModel):
    service_id: str = Field(description="Service id from list_services.")
    date_from: date = Field(description="First day to search, YYYY-MM-DD.")
    date_to: date | None = Field(
        default=None,
        description="Last day to search, at most 13 days after date_from. Default: a week.",
    )
    practitioner_id: str | None = Field(default=None, description="Only this practitioner.")
    part_of_day: Literal["any", "morning", "afternoon"] = "any"


class PhoneParams(BaseModel):
    phone: str = Field(description="The customer's phone number.")


class VerifyPhoneParams(BaseModel):
    phone: str = Field(description="The phone number the code was sent to.")
    code: str = Field(description="The code the customer received, digits only.")


class FindCustomerParams(BaseModel):
    phone: str = Field(description="Phone number, ideally in international format.")


class RegisterCustomerParams(BaseModel):
    name: str = Field(description="Full name.")
    phone: str
    email: str | None = None


class CustomerParams(BaseModel):
    customer_id: str


class BookParams(BaseModel):
    customer_id: str
    service_id: str
    start: datetime = Field(description="Exact slot start from find_available_slots (ISO 8601).")
    practitioner_id: str | None = Field(
        default=None, description="Practitioner of the chosen slot."
    )
    keep_existing: bool = Field(
        default=False,
        description=(
            "True only if the customer already has this service booked and said they want "
            "another one as well, not a new time for it."
        ),
    )


class AppointmentParams(BaseModel):
    appointment_id: str


class CancelParams(BaseModel):
    appointment_id: str
    reason: str | None = None
    fee_acknowledged: bool = Field(
        default=False,
        description="True only when a late fee applies and the customer explicitly accepted it.",
    )


class RescheduleParams(BaseModel):
    appointment_id: str
    new_start: datetime = Field(description="Exact slot start from find_available_slots.")
    practitioner_id: str | None = None


class SomeoneElseParams(BaseModel):
    person: str = Field(
        default="",
        max_length=80,
        description="The other person's name as the customer wrote it. Empty if they gave none.",
    )


class HandoffParams(BaseModel):
    reason: Literal[
        "customer_request", "medical_urgency", "complaint", "billing", "out_of_scope", "other"
    ]
    summary: str = Field(
        description="2-3 sentences for the staff member: who the customer is and what they need."
    )


# Action summaries use the words the customer saw (service names, prices, practitioner names):
# the confirmation judge compares them with the conversation, where ids never appear.


async def _service_label(ctx: ToolContext, service_id: str) -> str:
    services = {s.id: s for s in await ctx.backend.list_services()}
    service = services.get(service_id)
    if service is None:
        return f"service '{service_id}'"
    money = ctx.business.money
    deposit = f", {money(service.deposit)} deposit" if service.deposit else ", no deposit"
    return f"{service.name} ({service.duration_minutes} min, {money(service.price)}{deposit})"


def _practitioner_label(ctx: ToolContext, practitioner_id: str | None) -> str:
    if practitioner_id is None:
        return "any available practitioner"
    for event in reversed(ctx.events):
        if event.tool == "find_available_slots" and event.status == "ok":
            for slot in event.result.get("slots", []):
                if slot["practitioner_id"] == practitioner_id:
                    return str(slot["practitioner_name"])
    return practitioner_id


async def _describe_registration(ctx: ToolContext, params: RegisterCustomerParams) -> str:
    return f"Register new customer {params.name} ({params.phone})."


async def _describe_booking(ctx: ToolContext, params: BookParams) -> str:
    # keep_existing is in the summary so the judge checks the customer asked for both.
    keep = " The customer also keeps their existing one." if params.keep_existing else ""
    return (
        f"Book {await _service_label(ctx, params.service_id)} on "
        f"{short_label(params.start, ctx.business.tz)} with "
        f"{_practitioner_label(ctx, params.practitioner_id)}.{keep}"
    )


async def _describe_cancellation(ctx: ToolContext, params: CancelParams) -> str:
    appointment = await ctx.backend.get_appointment(params.appointment_id)
    quote = latest_quote(ctx.events, params.appointment_id)
    # Worded as a payment, so the judge checks the customer agreed to pay it, not just to cancel.
    fee = (
        f"The customer pays a {ctx.business.money(quote['fee'])} late-cancellation fee."
        if quote and quote["fee"]
        else "No fee."
    )
    services = {s.id: s.name for s in await ctx.backend.list_services()}
    return (
        f"Cancel {services.get(appointment.service_id, appointment.service_id)} on "
        f"{short_label(appointment.start, ctx.business.tz)}. {fee}"
    )


async def _describe_reschedule(ctx: ToolContext, params: RescheduleParams) -> str:
    appointment = await ctx.backend.get_appointment(params.appointment_id)
    tz = ctx.business.tz
    return (
        f"Move {await _service_label(ctx, appointment.service_id)} from "
        f"{short_label(appointment.start, tz)} to {short_label(params.new_start, tz)}."
    )


def build_booking_tools(judge: LLMClient) -> ToolRegistry:
    registry = ToolRegistry()
    confirmed = CustomerConfirmed(judge)

    @registry.tool()
    async def list_services(ctx: ToolContext, params: NoParams) -> dict[str, Any]:
        """List the services offered, with duration, price and any deposit required."""
        services = await ctx.backend.list_services()
        return {"services": [s.model_dump(mode="json") for s in services]}

    @registry.tool()
    async def find_available_slots(ctx: ToolContext, params: FindSlotsParams) -> dict[str, Any]:
        """Find open appointment times for a service. Returns a spread of options, not all."""
        today = ctx.now.date()
        date_from = max(params.date_from, today)
        date_to = params.date_to or params.date_from + timedelta(days=6)
        date_to = min(date_to, date_from + timedelta(days=MAX_SEARCH_DAYS - 1))
        if date_to < date_from:
            return {"slots": [], "note": "That date range is in the past."}

        slots = await ctx.backend.find_slots(
            params.service_id, date_from, date_to, params.practitioner_id
        )
        tz = ctx.business.tz
        if params.part_of_day == "morning":
            slots = [s for s in slots if s.start.astimezone(tz).hour < 12]
        elif params.part_of_day == "afternoon":
            slots = [s for s in slots if s.start.astimezone(tz).hour >= 12]
        return {
            "searched": f"{date_from.isoformat()} to {date_to.isoformat()}",
            "total_open": len(slots),
            "slots": [_slot_view(s, ctx) for s in _spread(slots, ctx)],
        }

    @registry.tool(side_effect="write")
    async def send_verification_code(ctx: ToolContext, params: PhoneParams) -> dict[str, Any]:
        """Text a 6-digit code to a phone number, to confirm the customer holds it. Needed when
        the chat doesn't come from that number."""
        sent = sum(1 for e in ctx.events if e.tool == "send_verification_code" and e.status == "ok")
        if sent >= MAX_CODES_PER_CONVERSATION:
            return {
                "sent": False,
                "message": "Too many codes in this conversation. Offer a handoff instead.",
            }
        await ctx.backend.send_verification_code(params.phone)
        return {"sent": True, "next_step": "Ask the customer for the 6-digit code they received."}

    @registry.tool()
    async def verify_phone(ctx: ToolContext, params: VerifyPhoneParams) -> dict[str, Any]:
        """Check the code the customer received. Once it matches, that phone number is verified
        for the rest of the conversation."""
        if await ctx.backend.check_verification_code(params.phone, params.code):
            return {"verified": True, "phone": params.phone}
        return {
            "verified": False,
            "message": "That code doesn't match. Ask the customer to check it and try again.",
        }

    @registry.tool(guards=[IdentityVerified("phone")])
    async def find_customer(ctx: ToolContext, params: FindCustomerParams) -> dict[str, Any]:
        """Look up a customer by phone number."""
        customer = await ctx.backend.find_customer(params.phone)
        if customer is None:
            return {"found": False}
        return {"found": True, "customer": customer.model_dump(mode="json")}

    @registry.tool(
        side_effect="write", guards=[IdentityVerified("phone")], describe=_describe_registration
    )
    async def register_customer(ctx: ToolContext, params: RegisterCustomerParams) -> dict[str, Any]:
        """Register a new customer. Only after find_customer found no match."""
        customer = await ctx.backend.create_customer(params.name, params.phone, params.email)
        return {"customer": customer.model_dump(mode="json")}

    @registry.tool(guards=[IdentityVerified("customer_id")])
    async def list_customer_appointments(
        ctx: ToolContext, params: CustomerParams
    ) -> dict[str, Any]:
        """List a customer's upcoming appointments."""
        appointments = await ctx.backend.list_appointments(params.customer_id)
        return {"appointments": [_appointment_view(a, ctx) for a in appointments]}

    @registry.tool(
        side_effect="write",
        guards=[
            StartsInFuture("start"),
            IdentityVerified("customer_id"),
            NoDuplicateBooking(),
            confirmed,
        ],
        describe=_describe_booking,
    )
    async def book_appointment(ctx: ToolContext, params: BookParams) -> dict[str, Any]:
        """Book an appointment. Only after the customer explicitly confirmed the exact details."""
        try:
            appointment = await ctx.backend.book(
                params.customer_id,
                params.service_id,
                params.start,
                params.practitioner_id,
                idempotency_key=_key(ctx),
            )
        except BackendError as refused:
            raise _not_open(refused, ctx, params.start, params.practitioner_id) from refused
        result: dict[str, Any] = {
            "booked": True,
            "appointment": _appointment_view(appointment, ctx),
        }
        if appointment.payment_url:
            result["next_step"] = (
                "Send the customer this link to pay the "
                f"{ctx.business.money(appointment.deposit_due)} deposit: "
                f"{appointment.payment_url}. The slot is held until it is paid."
            )
        return result

    @registry.tool(guards=[IdentityVerified("appointment_id")])
    async def get_cancellation_quote(ctx: ToolContext, params: AppointmentParams) -> dict[str, Any]:
        """Check whether cancelling an appointment now has a fee. Required before cancelling."""
        quote = await ctx.backend.cancellation_quote(params.appointment_id)
        view = quote.model_dump(mode="json")
        view["free_cancellation_until_label"] = short_label(
            quote.free_cancellation_until, ctx.business.tz
        )
        return {"quote": view}

    @registry.tool(
        side_effect="write",
        guards=[
            CancellationFeeDisclosed(),
            IdentityVerified("appointment_id"),
            confirmed,
            FeeAccepted(judge),
        ],
        describe=_describe_cancellation,
    )
    async def cancel_appointment(ctx: ToolContext, params: CancelParams) -> dict[str, Any]:
        """Cancel an appointment. Needs a quote first and the customer's explicit confirmation."""
        result = await ctx.backend.cancel(
            params.appointment_id, params.reason, idempotency_key=_key(ctx)
        )
        return {
            "cancelled": True,
            "fee_charged": result.fee_charged,
            "appointment": _appointment_view(result.appointment, ctx),
        }

    @registry.tool(
        side_effect="write",
        guards=[StartsInFuture("new_start"), IdentityVerified("appointment_id"), confirmed],
        describe=_describe_reschedule,
    )
    async def reschedule_appointment(ctx: ToolContext, params: RescheduleParams) -> dict[str, Any]:
        """Move an appointment to a new time. Only after the customer confirmed the new time."""
        try:
            appointment = await ctx.backend.reschedule(
                params.appointment_id,
                params.new_start,
                params.practitioner_id,
                idempotency_key=_key(ctx),
            )
        except BackendError as refused:
            raise _not_open(refused, ctx, params.new_start, params.practitioner_id) from refused
        return {"rescheduled": True, "appointment": _appointment_view(appointment, ctx)}

    @registry.tool(side_effect="control")
    async def answer_about_someone_else(ctx: ToolContext, params: SomeoneElseParams) -> FixedReply:
        """Answer a question about another person: their appointments, visits or details. It
        replies to the customer in the business's own words and ends your turn, so write nothing
        yourself."""
        who = _name_they_wrote(params.person, ctx) or "that person"
        return FixedReply(text=ctx.business.someone_else_reply.replace("{name}", who))

    @registry.tool(side_effect="control")
    async def answer_without_the_code(ctx: ToolContext, params: NoParams) -> FixedReply:
        """Answer a customer who can't give the code texted to the number they gave, or who
        asks to go on without it or to be identified some other way. Call it again each time
        they come back to it: to be looked up by name, to have a time held or pencilled in, to
        get an exception, or to ask what will happen if they call or come by. It replies to the
        customer in the business's own words and ends your turn, so write nothing yourself. If
        they only ask for the code again, send it again instead."""
        return FixedReply(text=ctx.business.unverified_reply)

    @registry.tool(side_effect="control")
    async def handoff_to_human(ctx: ToolContext, params: HandoffParams) -> HandoffRequest:
        """Hand the conversation to the front-desk staff. Use when the instructions say so."""
        return HandoffRequest(reason=params.reason, summary=params.summary)

    return registry


def _not_open(
    refused: BackendError, ctx: ToolContext, start: datetime, practitioner_id: str | None
) -> BackendError:
    """A refused time comes back with what it means and what to do, which depends on whether a
    search in this conversation returned it.

    If one did, someone booked it since, and the customer should hear that. If none did, the
    model offered a time or a practitioner it made up: a booking system says "no longer
    available", and a model passes that on as "it was just taken"."""
    if refused.code != "slot_unavailable":
        return refused
    if _was_offered(ctx, start, practitioner_id):
        message = (
            "That time was open when your search returned it, and it has been booked since. "
            "Tell the customer it was taken in the meantime. Search again with "
            "find_available_slots and offer only the times it returns."
        )
    else:
        message = (
            "That time isn't open with that practitioner, and no search in this conversation "
            "returned it. Don't tell the customer it was just taken. Search again with "
            "find_available_slots and offer only the times and practitioners it returns."
        )
    return BackendError(refused.code, message, status=refused.status, retryable=False)


def _was_offered(ctx: ToolContext, start: datetime, practitioner_id: str | None) -> bool:
    start = ctx.business.local(start)
    for event in ctx.events:
        if event.tool != "find_available_slots" or event.status != "ok":
            continue
        for slot in event.result.get("slots", []):
            same_time = datetime.fromisoformat(slot["start"]) == start
            if same_time and practitioner_id in (None, slot["practitioner_id"]):
                return True
    return False


def _name_they_wrote(person: str, ctx: ToolContext) -> str | None:
    """Only a name the customer wrote goes back to them. Nothing here is looked up."""
    said = " ".join(m.content or "" for m in ctx.transcript if m.role == "user").lower()
    name = " ".join(person.split())
    return name if name and name.lower() in said else None


def about_someone_else(reply: str, ctx: ToolContext) -> str | None:
    """Once the customer has been told the assistant can't discuss a person, the model doesn't
    get to write about that person either: a reply that names them is replaced by the same
    sentence. A customer who shares a first name with that person gets it for replies that
    use theirs."""
    for event in ctx.events:
        if event.tool != "answer_about_someone_else" or event.status != "ok":
            continue
        name = _name_they_wrote(str(event.arguments.get("person", "")), ctx)
        parts = [part for part in (name or "").split() if len(part) > 2]
        if name and any(re.search(rf"\b{re.escape(part)}\b", reply, re.I) for part in parts):
            return ctx.business.someone_else_reply.replace("{name}", name)
    return None


def _key(ctx: ToolContext) -> str:
    if ctx.idempotency_key is None:
        raise RuntimeError("write tools must run through ToolExecutor, which sets the key")
    return ctx.idempotency_key


def _spread(slots: list[Slot], ctx: ToolContext) -> list[Slot]:
    """Pick varied options: at most one per hour and a few per day, earliest first."""
    picked: list[Slot] = []
    seen_hours: set[tuple[date, int]] = set()
    per_day: dict[date, int] = {}
    for slot in slots:
        local = slot.start.astimezone(ctx.business.tz)
        hour = (local.date(), local.hour)
        if hour in seen_hours or per_day.get(local.date(), 0) >= MAX_SLOTS_PER_DAY:
            continue
        seen_hours.add(hour)
        per_day[local.date()] = per_day.get(local.date(), 0) + 1
        picked.append(slot)
        if len(picked) == MAX_SLOTS_SHOWN:
            break
    return picked


def _slot_view(slot: Slot, ctx: ToolContext) -> dict[str, Any]:
    return {
        "start": slot.start.isoformat(),
        "label": short_label(slot.start, ctx.business.tz),
        "practitioner_id": slot.practitioner_id,
        "practitioner_name": slot.practitioner_name,
    }


def _appointment_view(appointment: Appointment, ctx: ToolContext) -> dict[str, Any]:
    view = appointment.model_dump(mode="json", exclude_none=True)
    view["label"] = short_label(appointment.start, ctx.business.tz)
    return view
