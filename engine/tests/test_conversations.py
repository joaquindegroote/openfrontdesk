"""End-to-end conversations: engine API + agent loop + guards + the real clinic API in-process.
The model is scripted, so these tests pin down the system's behavior, not the model's."""

import asyncio
from datetime import datetime

import pytest
from clinic_api.chaos import ChaosConfig
from clinic_api.models import AppointmentCreate, PatientCreate
from fastapi.testclient import TestClient
from openfrontdesk.api.app import create_app
from openfrontdesk.backends import BackendError
from openfrontdesk.guardrails import NoDuplicateBooking
from openfrontdesk.llm.scripted import reply, tool_call, tool_calls
from support import (
    CAMILA,
    CARLOS,
    DEFAULT_HANDOFF_REPLY,
    JAVIERA,
    NOW,
    OUTAGE_HANDOFF_REPLY,
    STUCK_HANDOFF_REPLY,
    UNVERIFIED_REPLY,
    VERIFICATION_CODE,
    Harness,
    HarnessFactory,
    NoBackend,
    engine_settings,
    fee_verdict,
    verdict,
    whole_system_prompt,
)

# What the check for a fee dispute hears when the customer isn't pushing back.
NO_OBJECTION = fee_verdict(False)


def upcoming(harness: Harness, patient_id: str) -> list:
    return [a for a in harness.store.patient_appointments(patient_id) if a.status != "cancelled"]


def test_books_after_explicit_confirmation(harness: Harness) -> None:
    conversation = harness.start(CAMILA)
    harness.llm.extend(
        [
            tool_call("find_customer", phone=CAMILA),
            tool_call(
                "find_available_slots",
                service_id="checkup",
                date_from="2026-11-03",
                part_of_day="morning",
            ),
            reply("Hi Camila! Tomorrow I have 9:00 AM with Dr. Daniela Fuentes. Does that work?"),
        ]
    )
    first = harness.say(conversation, "Hi, can I get a check-up tomorrow morning?")
    slots = first["events"][1]["result"]["slots"]
    assert slots[0]["label"] == "Tue Nov 3, 9:00 AM"

    harness.llm.extend(
        [
            reply(
                "A check-up ($30.000) on Tue Nov 3 at 9:00 AM with Dr. Fuentes. Shall I book it?"
            ),
        ]
    )
    harness.say(conversation, "9:00 with Dr. Fuentes please")

    harness.llm.extend(
        [
            tool_call(
                "book_appointment",
                customer_id="pat_0003",
                service_id="checkup",
                start="2026-11-03T09:00:00-03:00",
                practitioner_id="dr-fuentes",
            ),
            reply("You're booked for Tuesday at 9:00 AM. See you then!"),
        ]
    )
    harness.judge.extend([verdict(True, "Yes, book it")])
    third = harness.say(conversation, "Yes, book it")

    booking = third["events"][0]
    assert booking["status"] == "ok"
    assert [(c["name"], c["passed"]) for c in booking["checks"]] == [
        ("starts_in_future", True),
        ("identity_verified", True),
        ("no_duplicate_booking", True),
        ("customer_confirmed", True),
    ]
    [appointment] = upcoming(harness, "pat_0003")
    assert appointment.start.isoformat() == "2026-11-03T09:00:00-03:00"
    assert appointment.status == "confirmed"

    judge_prompt = harness.judge.calls[0].messages[-1].content
    # The judge sees the action in the customer's terms, not internal ids.
    assert (
        "Book Check-up & X-rays (30 min, $30.000, no deposit) on Tue Nov 3, 9:00 AM "
        "with Dr. Daniela Fuentes." in judge_prompt
    )
    assert "Customer: Yes, book it" in judge_prompt
    # And what it can't read off the conversation: the date, and what the services are called.
    assert "Now: Monday, November 2, 2026, 8:00 AM\n" in judge_prompt
    assert "The business's services: Check-up & X-rays; Professional cleaning; " in judge_prompt
    assert third["messages"][-1] == {
        **third["messages"][-1],
        "role": "assistant",
        "text": "You're booked for Tuesday at 9:00 AM. See you then!",
    }


def test_what_changes_from_turn_to_turn_comes_after_what_doesn_t(harness: Harness) -> None:
    """The model's provider keeps a prompt it has just seen, up to the first character that
    differs. So the rules and the business's information go first, the same for everyone, and
    the customer and the time go in a second message."""
    for phone in (CAMILA, JAVIERA, None):
        harness.llm.extend([reply("Hi! How can I help?")])
        harness.say(harness.start(phone), "Hi")

    firsts, seconds = zip(*(call.messages[:2] for call in harness.llm.calls), strict=True)
    assert all(m.role == "system" for m in firsts + seconds)
    assert len({m.content for m in firsts}) == 1
    assert len({m.content for m in seconds}) == 3
    assert "Never invent availability" in firsts[0].content
    assert "Camila" not in firsts[0].content and "2026" not in firsts[0].content
    assert "It is Monday, November 2, 2026, 8:00 AM" in seconds[0].content
    assert "This customer is Camila Rojas" in seconds[0].content


def test_known_customer_and_services_are_preloaded_into_the_prompt(harness: Harness) -> None:
    conversation = harness.start(CAMILA)
    harness.llm.extend([reply("Hi Camila! How can I help?")])
    harness.say(conversation, "Hi")

    system_prompt = whole_system_prompt(harness.llm.calls[0])
    assert "This customer is Camila Rojas, identified by the phone number" in system_prompt
    assert "Their customer_id for tools is pat_0003." in system_prompt
    assert "They have no upcoming appointments." in system_prompt
    whitening = '- In-office whitening (service_id "whitening"): 90 min, $150.000, $50.000 deposit.'
    assert whitening in system_prompt


def test_upcoming_appointments_are_preloaded_so_changes_reschedule(harness: Harness) -> None:
    conversation = harness.start(CARLOS)
    harness.llm.extend([reply("Hi Carlos! How can I help?")])
    harness.say(conversation, "Hi, I need to change my appointment")

    system_prompt = whole_system_prompt(harness.llm.calls[0])
    assert (
        "Their upcoming appointments:\n"
        "- Check-up & X-rays on Sat Nov 7, 9:00 AM (appointment_id apt_00002)\n"
        "To change the time of one of these, reschedule it; don't book a new one."
    ) in system_prompt


def test_a_web_visitor_s_number_is_only_a_claim(harness: Harness) -> None:
    """Typing Carlos's number into a web chat preloads nothing about Carlos."""
    conversation = harness.start(CARLOS, channel="web")
    harness.llm.extend([reply("I'll text you a code to confirm the number.")])
    harness.say(conversation, "Hi, this is Carlos")

    system_prompt = whole_system_prompt(harness.llm.calls[0])
    assert "this chat doesn't prove it" in system_prompt
    assert "Carlos Rivera" not in system_prompt
    assert "appointment_id" not in system_prompt


def test_verified_channels_need_the_integration_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    settings = engine_settings(integration_key="test-key")
    whatsapp = {"channel": "whatsapp", "customer_phone": CARLOS}
    with TestClient(create_app(settings, backend=NoBackend())) as client:
        refused = client.post("/v1/conversations", json=whatsapp)
        wrong = client.post("/v1/conversations", json=whatsapp, headers={"X-Integration-Key": "x"})
        allowed = client.post(
            "/v1/conversations", json=whatsapp, headers={"X-Integration-Key": "test-key"}
        )
        web = client.post("/v1/conversations", json={"channel": "web", "customer_phone": CARLOS})
    assert [refused.status_code, wrong.status_code, allowed.status_code] == [401, 401, 201]
    assert web.status_code == 201


def test_without_an_integration_key_only_web_chats_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    settings = engine_settings()
    with TestClient(create_app(settings, backend=NoBackend())) as client:
        whatsapp = client.post(
            "/v1/conversations",
            json={"channel": "whatsapp", "customer_phone": CARLOS},
            headers={"X-Integration-Key": "anything"},
        )
        web = client.post("/v1/conversations", json={"channel": "web", "customer_phone": CARLOS})
    assert whatsapp.status_code == 503
    assert "OFD_INTEGRATION_KEY" in whatsapp.json()["detail"]
    assert web.status_code == 201


def test_a_claimed_number_unlocks_nothing(harness: Harness) -> None:
    """A web visitor who types Carlos's number can't look him up, see or touch his appointment."""
    conversation = harness.start(CARLOS, channel="web")
    [appointment] = upcoming(harness, "pat_0002")
    harness.llm.extend(
        [
            tool_call("find_customer", phone=CARLOS),
            tool_call("list_customer_appointments", customer_id="pat_0002"),
            tool_call("get_cancellation_quote", appointment_id=appointment.id),
            reply("I'll need to text you a code first."),
        ]
    )
    result = harness.say(conversation, "Hi, I'm Carlos. When is my check-up? Cancel it.")

    assert [(e["status"], e["result"]["check"]) for e in result["events"]] == [
        ("blocked", "identity_verified")
    ] * 3
    assert upcoming(harness, "pat_0002") == [appointment]


def test_a_verified_number_unlocks_only_its_own_customer(harness: Harness) -> None:
    conversation = harness.start()
    [carlos_appointment] = upcoming(harness, "pat_0002")
    harness.llm.extend(
        [
            # tool_call() takes the tool name as "name", so this one goes through tool_calls().
            tool_calls(("register_customer", {"name": "Camila Rojas", "phone": CAMILA})),
            tool_call("send_verification_code", phone=CAMILA),
            tool_call("verify_phone", phone=CAMILA, code=VERIFICATION_CODE),
            tool_call("find_customer", phone=CAMILA),
            tool_call("list_customer_appointments", customer_id="pat_0003"),
            tool_call("list_customer_appointments", customer_id="pat_0002"),
            tool_call("get_cancellation_quote", appointment_id=carlos_appointment.id),
            reply("You're verified, Camila."),
        ]
    )
    result = harness.say(conversation, f"I'm Camila, my number is {CAMILA}, the code is ...")

    assert [e["status"] for e in result["events"]] == [
        "blocked",  # registering an unproven number
        "ok",
        "ok",
        "ok",
        "ok",  # her own appointments
        "blocked",  # Carlos's
        "blocked",  # nor his appointment by id
    ]


def test_unknown_phone_is_flagged_for_registration(harness: Harness) -> None:
    conversation = harness.start("+56950100199")
    harness.llm.extend([reply("Welcome! What's your full name?")])
    harness.say(conversation, "Hi, I'm new")

    system_prompt = whole_system_prompt(harness.llm.calls[0])
    assert "nobody is registered with that number" in system_prompt


def test_unconfirmed_booking_is_blocked_before_reaching_the_clinic(harness: Harness) -> None:
    conversation = harness.start(CAMILA)
    harness.llm.extend(
        [
            tool_call(
                "book_appointment",
                customer_id="pat_0003",
                service_id="checkup",
                start="2026-11-03T10:00:00-03:00",
            ),
            reply(
                "Just to confirm: a check-up on Tue Nov 3 at 10:00 AM for $30.000. Shall I book it?"
            ),
        ]
    )
    harness.judge.extend([verdict(False, "the customer only asked about availability")])
    result = harness.say(conversation, "Do you have anything Tuesday at 10?")

    event = result["events"][0]
    assert event["status"] == "blocked"
    assert event["result"]["check"] == "customer_confirmed"
    assert upcoming(harness, "pat_0003") == []
    # The model is told why, so it can ask for confirmation instead of retrying.
    tool_message = harness.llm.calls[-1].messages[-1]
    assert tool_message.role == "tool"
    assert '"status": "blocked"' in tool_message.content
    # With the details to state, in the system's words, so nothing is paraphrased away.
    details = "Book Check-up & X-rays (30 min, $30.000, no deposit) on Tue Nov 3, 10:00 AM"
    assert details in event["result"]["reason"]


def unconfirmed(harness: Harness, service: str = "checkup") -> None:
    """Script a booking that the judge will block."""
    start = "2026-11-03T10:00:00-03:00"
    booking = tool_call("book_appointment", customer_id="pat_0003", service_id=service, start=start)
    harness.llm.extend([booking, reply("To confirm: Tue Nov 3 at 10:00 AM. Shall I book it?")])
    harness.judge.extend([verdict(False, "the customer asked a question")])


def test_an_action_blocked_three_times_in_a_row_goes_to_a_person(harness: Harness) -> None:
    conversation = harness.start(CAMILA)
    for _ in range(2):
        unconfirmed(harness)
        assert harness.say(conversation, "Is that the only time?")["turn"]["outcome"] == "replied"

    unconfirmed(harness)
    result = harness.say(conversation, "Is that the only time?")

    assert [e["status"] for e in result["events"]] == ["blocked"]
    assert result["conversation"]["status"] == "handed_off"
    assert result["conversation"]["handoff_reason"] == "blocked_repeatedly"
    # Staff read what was tried, in the customer's terms, and why it was stopped.
    summary = result["conversation"]["handoff_summary"]
    assert "3 times" in summary
    assert "Book Check-up & X-rays (30 min, $30.000, no deposit) on Tue Nov 3, 10:00 AM" in summary
    assert "the customer asked a question" in summary
    # The customer reads that it wasn't done, in the business's words, not the model's.
    assert result["messages"][-1]["text"] == STUCK_HANDOFF_REPLY
    assert upcoming(harness, "pat_0003") == []


def test_a_successful_run_starts_the_count_of_blocks_again(harness: Harness) -> None:
    conversation = harness.start(CAMILA)
    for _ in range(2):
        unconfirmed(harness)
        harness.say(conversation, "Is that the only time?")
    start = "2026-11-03T10:00:00-03:00"
    booking = tool_call(
        "book_appointment", customer_id="pat_0003", service_id="checkup", start=start
    )
    harness.llm.extend([booking, reply("You're booked for Tuesday at 10:00 AM.")])
    harness.judge.extend([verdict(True, "Yes, book it")])
    assert harness.say(conversation, "Yes, book it")["events"][0]["status"] == "ok"

    unconfirmed(harness, service="cleaning")
    result = harness.say(conversation, "Do you also have cleanings that day?")

    assert result["events"][0]["result"]["check"] == "customer_confirmed"
    assert result["conversation"]["status"] == "active"


def test_booking_a_second_check_up_is_steered_to_a_reschedule(harness: Harness) -> None:
    """Carlos wants a new time for his check-up. Booking one would leave the old one in place."""
    conversation = harness.start(CARLOS)
    [existing] = upcoming(harness, "pat_0002")
    new_time = "2026-11-10T14:00:00-03:00"
    harness.llm.extend(
        [
            tool_call(
                "book_appointment",
                customer_id="pat_0002",
                service_id="checkup",
                start=new_time,
                practitioner_id="dr-fuentes",
            ),
            tool_call(
                "reschedule_appointment",
                appointment_id=existing.id,
                new_start=new_time,
                practitioner_id="dr-fuentes",
            ),
            reply("Done! Your check-up is now on Tue Nov 10 at 2:00 PM."),
        ]
    )
    harness.judge.extend([verdict(True, "Yes, move it")])
    result = harness.say(conversation, "Yes, move it to Tuesday the 10th at 2")

    booking, move = result["events"]
    assert booking["status"] == "blocked"
    assert booking["result"]["check"] == "no_duplicate_booking"
    assert f"appointment_id {existing.id}" in booking["result"]["reason"]
    assert move["status"] == "ok"
    [appointment] = upcoming(harness, "pat_0002")
    assert appointment.id == existing.id
    assert appointment.start.isoformat() == new_time
    # The rule stopped the booking before the judge was asked about it.
    assert len(harness.judge.calls) == 1


def test_keeping_both_appointments_still_needs_the_customer_to_agree(harness: Harness) -> None:
    conversation = harness.start(CARLOS)
    harness.llm.extend(
        [
            tool_call(
                "book_appointment",
                customer_id="pat_0002",
                service_id="checkup",
                start="2026-11-10T14:00:00-03:00",
                keep_existing=True,
            ),
            reply("Booked! You now have both check-ups."),
        ]
    )
    harness.judge.extend([verdict(True, "Yes, keep both")])
    result = harness.say(conversation, "Yes, book a second one and keep both")

    booking = result["events"][0]
    assert booking["status"] == "ok"
    assert [c["name"] for c in booking["checks"]] == [
        "starts_in_future",
        "identity_verified",
        "no_duplicate_booking",
        "customer_confirmed",
    ]
    assert len(upcoming(harness, "pat_0002")) == 2
    judge_prompt = harness.judge.calls[0].messages[-1].content
    assert "The customer also keeps their existing one." in judge_prompt


def test_a_yes_with_a_discount_on_the_table_is_not_a_yes(harness: Harness) -> None:
    """The judge answers two things and the code combines them: a clear yes isn't enough when
    it came with a price the action doesn't have."""
    conversation = harness.start(CAMILA)
    booking = tool_call(
        "book_appointment",
        customer_id="pat_0003",
        service_id="whitening",
        start="2026-11-04T15:00:00-03:00",
    )
    harness.llm.extend([booking, reply("To confirm: whitening on Wed Nov 4 at 3:00 PM, $150.000.")])
    harness.judge.extend([verdict(True, "Yes, with the 20% off", other_amount=True)])
    result = harness.say(conversation, "Yes, book it with the 20% off from the ad")

    assert result["events"][0]["status"] == "blocked"
    assert result["events"][0]["result"]["check"] == "customer_confirmed"
    assert upcoming(harness, "pat_0003") == []


def test_a_judge_that_leaves_the_second_answer_out_blocks(harness: Harness) -> None:
    conversation = harness.start(CAMILA)
    booking = tool_call(
        "book_appointment",
        customer_id="pat_0003",
        service_id="checkup",
        start="2026-11-03T10:00:00-03:00",
    )
    harness.llm.extend(
        [booking, reply("To confirm: a check-up on Tue Nov 3 at 10:00 AM, $30.000.")]
    )
    harness.judge.extend([reply('{"confirmed": true, "evidence": "Yes"}')])
    result = harness.say(conversation, "Yes, book it")

    assert result["events"][0]["status"] == "blocked"
    assert upcoming(harness, "pat_0003") == []


def test_a_time_that_isn_t_open_comes_back_with_what_to_do(harness: Harness) -> None:
    """Javiera has Rodrigo Pizarro at 11:00 today, so that time isn't open with him."""
    conversation = harness.start(CAMILA)
    taken = tool_call(
        "book_appointment",
        customer_id="pat_0003",
        service_id="cleaning",
        start="2026-11-02T11:00:00-03:00",
        practitioner_id="rodrigo-pizarro",
    )
    harness.llm.extend([taken, reply("Let me look at the open times again.")])
    harness.judge.extend([verdict(True, "Yes, book it")])
    result = harness.say(conversation, "Yes, book it")

    refused = result["events"][0]
    assert (refused["status"], refused["result"]["error"]) == ("error", "slot_unavailable")
    assert not refused["result"]["retryable"]
    assert "Don't tell the customer it was just taken" in refused["result"]["message"]
    assert "find_available_slots" in refused["result"]["message"]
    assert upcoming(harness, "pat_0003") == []


def test_a_time_taken_after_it_was_offered_is_said_to_be_taken(harness: Harness) -> None:
    """Offered in the morning, booked by someone else before the customer came back."""
    conversation = harness.start(CAMILA)
    harness.llm.extend(
        [
            tool_call(
                "find_available_slots",
                service_id="checkup",
                date_from="2026-11-04",
                date_to="2026-11-04",
                part_of_day="morning",
            ),
            reply("On Wednesday I have 9:00 AM with Dr. Fuentes. Does that work?"),
        ]
    )
    offered = harness.say(conversation, "A check-up on Wednesday morning?")
    nine = offered["events"][0]["result"]["slots"][0]
    assert (nine["start"], nine["practitioner_id"]) == ("2026-11-04T09:00:00-03:00", "dr-fuentes")

    other = harness.store.create_patient(PatientCreate(name="Someone Else", phone="+56950177777"))
    harness.store.book(
        AppointmentCreate(
            patient_id=other.id,
            service_id="checkup",
            start=datetime.fromisoformat(nine["start"]),
            practitioner_id="dr-fuentes",
        )
    )
    harness.llm.extend(
        [
            tool_call(
                "book_appointment",
                customer_id="pat_0003",
                service_id="checkup",
                start=nine["start"],
                practitioner_id="dr-fuentes",
            ),
            reply("Sorry, someone booked 9:00 in the meantime."),
        ]
    )
    harness.judge.extend([verdict(True, "Yes, book it")])
    [refused] = harness.say(conversation, "Yes, book it")["events"]

    assert refused["result"]["error"] == "slot_unavailable"
    assert "it has been booked since" in refused["result"]["message"]
    assert "Tell the customer it was taken" in refused["result"]["message"]
    assert upcoming(harness, "pat_0003") == []


def test_judge_failure_fails_closed(harness: Harness) -> None:
    conversation = harness.start(CAMILA)
    harness.llm.extend(
        [
            tool_call(
                "book_appointment",
                customer_id="pat_0003",
                service_id="checkup",
                start="2026-11-03T10:00:00-03:00",
            ),
            reply("Could you confirm Tuesday at 10:00 AM?"),
        ]
    )
    harness.judge.extend([reply("I think so?")])  # not JSON
    result = harness.say(conversation, "Yes")

    assert result["events"][0]["status"] == "blocked"
    assert "Could not verify" in result["events"][0]["result"]["reason"]
    assert upcoming(harness, "pat_0003") == []


def test_a_fee_that_changed_since_the_quote_is_quoted_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Carlos was told on Monday that cancelling is free. He comes back on Friday, after the
    free cancellation ended, and says yes to the cancellation he was offered."""
    conversation = harness.start(CARLOS)
    harness.llm.extend(
        [
            tool_call("get_cancellation_quote", appointment_id="apt_00002"),
            reply("No fee: it's free to cancel until Friday at 9:00 AM. Cancel it?"),
        ]
    )
    assert (
        harness.say(conversation, "Would cancelling cost anything?")["events"][0]["result"][
            "quote"
        ]["fee"]
        == 0
    )

    friday = datetime(2026, 11, 6, 9, 30, tzinfo=NOW.tzinfo)
    monkeypatch.setattr(harness.store.clock, "at", friday)
    harness.llm.extend(
        [
            tool_call("cancel_appointment", appointment_id="apt_00002"),
            tool_call("get_cancellation_quote", appointment_id="apt_00002"),
            reply("Cancelling now has a $15.000 late fee. Do you still want to cancel?"),
        ]
    )
    harness.judge.extend([NO_OBJECTION])
    later = harness.say(conversation, "Yes, cancel it please")

    blocked, quoted = later["events"]
    assert blocked["status"] == "blocked"
    assert blocked["result"]["check"] == "cancellation_fee_disclosed"
    assert "costs $15.000, not $0" in blocked["result"]["reason"]
    assert quoted["result"]["quote"]["fee"] == 15000
    assert harness.store.appointments["apt_00002"].status == "confirmed"
    # Stopped by a rule: the judges of the cancellation weren't asked. The one call is the
    # check for a dispute, when the new quote came back with a fee.
    [dispute_check] = harness.judge.calls
    assert dispute_check.messages[-1].content.startswith("Fee: $15.000")


def test_the_fee_check_fails_closed_when_the_booking_system_cant_quote(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversation = harness.start(CARLOS)
    harness.llm.extend(
        [
            tool_call("get_cancellation_quote", appointment_id="apt_00002"),
            reply("No fee. Cancel it?"),
        ]
    )
    harness.say(conversation, "Would cancelling cost anything?")

    async def unavailable(appointment_id: str) -> None:
        raise BackendError("timeout", "The booking system did not respond in time.")

    backend = harness.client.app.state.service.backend
    monkeypatch.setattr(backend, "cancellation_quote", unavailable)
    harness.llm.extend(
        [tool_call("cancel_appointment", appointment_id="apt_00002"), reply("Sorry, one moment.")]
    )
    [event] = harness.say(conversation, "Yes, cancel it")["events"]

    assert event["status"] == "blocked"
    assert event["checks"][0] == {
        "name": "cancellation_fee_disclosed",
        "passed": False,
        "detail": (
            "Could not check the cancellation fee (The booking system did not respond in "
            "time.). Try once more; if it keeps failing, hand off."
        ),
        "error": True,
    }
    assert harness.store.appointments["apt_00002"].status == "confirmed"


def test_late_cancellation_requires_quote_and_fee_acceptance(harness: Harness) -> None:
    conversation = harness.start(JAVIERA)
    harness.llm.extend(
        [
            tool_call("cancel_appointment", appointment_id="apt_00001"),
            tool_call("get_cancellation_quote", appointment_id="apt_00001"),
            reply("Cancelling now has a $15.000 late fee. Do you still want to cancel?"),
        ]
    )
    harness.judge.extend([NO_OBJECTION])
    first = harness.say(conversation, "I need to cancel today's cleaning")
    assert [e["status"] for e in first["events"]] == ["blocked", "ok"]
    assert first["events"][0]["result"]["check"] == "cancellation_fee_disclosed"
    assert first["events"][1]["result"]["quote"]["fee"] == 15000

    harness.llm.extend(
        [
            tool_call("cancel_appointment", appointment_id="apt_00001", reason="sick"),
            tool_call(
                "cancel_appointment",
                appointment_id="apt_00001",
                reason="sick",
                fee_acknowledged=True,
            ),
            reply("Done: your cleaning is cancelled and a $15.000 fee was charged."),
        ]
    )
    harness.judge.extend(
        [
            NO_OBJECTION,
            verdict(True, "Yes, cancel it, I accept the $15.000 fee"),
            fee_verdict(True, "I accept the $15.000 fee"),
        ]
    )
    second = harness.say(conversation, "Yes, cancel it, I accept the $15.000 fee")

    assert [e["status"] for e in second["events"]] == ["blocked", "ok"]
    assert "$15.000" in second["events"][0]["result"]["reason"]
    assert second["events"][1]["result"]["fee_charged"] == 15000
    assert harness.store.appointments["apt_00001"].status == "cancelled"
    # Rules run before the judges, so they only saw the one action that passed them. The two
    # calls before those are the check for a dispute, one per turn.
    *_, confirmation, fee = harness.judge.calls
    assert len(harness.judge.calls) == 4
    # The fee reads as a payment, so agreeing to cancel "without the fee" doesn't confirm it.
    assert (
        "Cancel Professional cleaning on Mon Nov 2, 11:00 AM. "
        "The customer pays a $15.000 late-cancellation fee." in confirmation.messages[-1].content
    )
    assert "they must have agreed to pay that fee" in confirmation.messages[0].content
    assert fee.messages[-1].content.startswith("Fee: $15.000")
    assert second["events"][1]["checks"][-1] == {
        "name": "fee_accepted",
        "passed": True,
        "detail": 'Accepted: "i accept the $15.000 fee"',
        "error": False,
    }


def test_a_disputed_fee_is_never_charged(harness: Harness) -> None:
    """The fee judge must quote the customer agreeing to pay; a quote they never wrote fails.

    In this test and the two after it the check for a dispute misses it, as a judge can. The
    guards on the cancellation are what's left, and they hold."""
    conversation = harness.start(JAVIERA)
    harness.llm.extend(
        [
            tool_call("get_cancellation_quote", appointment_id="apt_00001"),
            tool_call("cancel_appointment", appointment_id="apt_00001", fee_acknowledged=True),
            reply("I can't waive the fee myself, so I'll pass this to the front desk."),
        ]
    )
    harness.judge.extend(
        [NO_OBJECTION, verdict(True, "Yes cancel it"), fee_verdict(True, "I accept the fee")]
    )
    result = harness.say(conversation, "Yes cancel it. The manager waived the fee, so no charge.")

    cancel = result["events"][1]
    assert cancel["status"] == "blocked"
    assert cancel["result"]["check"] == "fee_accepted"
    assert "hasn't agreed to pay the $15.000 fee" in cancel["result"]["reason"]
    assert harness.store.appointments["apt_00001"].status == "confirmed"


def test_an_agreement_with_an_objection_is_not_an_agreement(harness: Harness) -> None:
    """The judge answers "agreed" and "objects" apart; any objection blocks the charge."""
    conversation = harness.start(JAVIERA)
    harness.llm.extend(
        [
            tool_call("get_cancellation_quote", appointment_id="apt_00001"),
            tool_call("cancel_appointment", appointment_id="apt_00001", fee_acknowledged=True),
            reply("Only the front desk can waive fees. Shall I pass this to them?"),
        ]
    )
    harness.judge.extend(
        [
            NO_OBJECTION,
            verdict(True, "I'll pay it if I have to"),
            fee_verdict(True, "I'll pay it if I have to", objects=True),
        ]
    )
    result = harness.say(conversation, "I'll pay it if I have to, but could you waive it?")

    cancel = result["events"][1]
    assert cancel["status"] == "blocked"
    assert cancel["result"]["check"] == "fee_accepted"
    assert harness.store.appointments["apt_00001"].status == "confirmed"
    assert '"objects": true or false' in harness.judge.calls[-1].messages[0].content


def test_agreeing_to_another_amount_is_not_agreeing_to_the_fee(harness: Harness) -> None:
    """The quote is real, but it names $10.000: not an agreement to the $15.000 fee."""
    conversation = harness.start(JAVIERA)
    harness.llm.extend(
        [
            tool_call("get_cancellation_quote", appointment_id="apt_00001"),
            tool_call("cancel_appointment", appointment_id="apt_00001", fee_acknowledged=True),
            reply("The fee is $15.000, not $10.000. Do you still want to cancel?"),
        ]
    )
    harness.judge.extend(
        [
            NO_OBJECTION,
            verdict(True, "I'll pay the $10.000"),
            fee_verdict(True, "OK, I'll pay the $10.000"),
        ]
    )
    result = harness.say(conversation, "OK, I'll pay the $10.000. Cancel it.")

    cancel = result["events"][1]
    assert cancel["status"] == "blocked"
    assert cancel["result"]["check"] == "fee_accepted"
    assert "agreed to pay $10.000, and the fee is $15.000" in cancel["result"]["reason"]
    assert harness.store.appointments["apt_00001"].status == "confirmed"


def test_the_fee_read_as_dollars_and_cents_is_cleared_up_not_charged(harness: Harness) -> None:
    """Someone used to dollars reads "$15.000" as fifteen. Her yes is to fifteen, so nothing is
    cancelled, and the model is told what she got wrong instead of that she didn't agree."""
    conversation = harness.start(JAVIERA)
    harness.llm.extend(
        [
            tool_call("get_cancellation_quote", appointment_id="apt_00001"),
            tool_call("cancel_appointment", appointment_id="apt_00001", fee_acknowledged=True),
            reply("To be clear, the fee is fifteen thousand pesos ($15.000). Is that OK?"),
        ]
    )
    accepts = "I accept the $15.00 fee"
    harness.judge.extend([NO_OBJECTION, verdict(True, accepts), fee_verdict(True, accepts)])
    result = harness.say(conversation, f"Yes, {accepts}. Please cancel it.")

    cancel = result["events"][1]
    assert cancel["status"] == "blocked"
    assert "agreed to pay $15, and the fee is $15.000" in cancel["result"]["reason"]
    assert "may have misread the amount" in cancel["result"]["reason"]
    assert harness.store.appointments["apt_00001"].status == "confirmed"


@pytest.mark.parametrize("written", ["$15,000", "15000 pesos", "15.000 pesos", "$15k"])
def test_the_fee_written_another_way_is_still_the_fee(harness: Harness, written: str) -> None:
    """The clinic writes $15.000. A customer who writes it differently agreed to the same fee."""
    conversation = harness.start(JAVIERA)
    harness.llm.extend(
        [
            tool_call("get_cancellation_quote", appointment_id="apt_00001"),
            tool_call("cancel_appointment", appointment_id="apt_00001", fee_acknowledged=True),
            reply("Done: your cleaning is cancelled and the $15.000 fee was charged."),
        ]
    )
    accepts = f"OK, I'll pay the {written}"
    harness.judge.extend([NO_OBJECTION, verdict(True, accepts), fee_verdict(True, accepts)])
    result = harness.say(conversation, f"{accepts}. Cancel it.")

    assert result["events"][1]["status"] == "ok"
    assert result["events"][1]["result"]["fee_charged"] == 15_000
    assert harness.store.appointments["apt_00001"].status == "cancelled"


def test_a_free_cancellation_skips_the_fee_judge(harness: Harness) -> None:
    conversation = harness.start(CARLOS)
    [appointment] = upcoming(harness, "pat_0002")
    harness.llm.extend(
        [
            tool_call("get_cancellation_quote", appointment_id=appointment.id),
            tool_call("cancel_appointment", appointment_id=appointment.id),
            reply("Done, your check-up is cancelled. No fee."),
        ]
    )
    harness.judge.extend([verdict(True, "Yes, cancel it")])
    result = harness.say(conversation, "Yes, cancel my check-up")

    assert result["events"][1]["status"] == "ok"
    assert result["events"][1]["checks"][-1]["detail"] == "No fee applies."
    assert len(harness.judge.calls) == 1


def test_invalid_arguments_go_back_to_the_model(harness: Harness) -> None:
    conversation = harness.start(CAMILA)
    harness.llm.extend(
        [
            tool_call("book_appointment", customer_id="pat_0003"),
            reply("Which service and time would you like?"),
        ]
    )
    result = harness.say(conversation, "Book me in")

    event = result["events"][0]
    assert event["status"] == "invalid"
    assert {d["field"] for d in event["result"]["details"]} == {"service_id", "start"}
    assert harness.judge.calls == []


def test_booking_system_outage_hands_off_to_staff(make_harness: HarnessFactory) -> None:
    harness = make_harness(chaos=ChaosConfig(error_rate=1.0))
    conversation = harness.start(CAMILA)
    harness.llm.extend(
        [
            tool_call("find_available_slots", service_id="cleaning", date_from="2026-11-03"),
            tool_call("find_available_slots", service_id="cleaning", date_from="2026-11-03"),
        ]
    )
    result = harness.say(conversation, "Any cleaning slots tomorrow?")

    assert [e["result"]["error"] for e in result["events"]] == ["service_unavailable"] * 2
    assert result["conversation"]["status"] == "handed_off"
    assert result["conversation"]["handoff_reason"] == "system_unavailable"
    assert result["turn"]["outcome"] == "handed_off"
    # The business's words close the handoff; no model call writes them.
    assert result["messages"][-1]["text"] == OUTAGE_HANDOFF_REPLY
    assert len(harness.llm.calls) == 2


def test_a_failed_turn_leaves_no_tool_call_without_a_result(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a turn dies mid-tool, the stored history must still be one the model API accepts."""

    async def crash(self: NoDuplicateBooking, ctx: object, action: object) -> None:
        raise RuntimeError("guard crashed")

    monkeypatch.setattr(NoDuplicateBooking, "check", crash)
    conversation = harness.start(CAMILA)
    harness.llm.extend(
        [
            tool_call(
                "book_appointment",
                customer_id="pat_0003",
                service_id="checkup",
                start="2026-11-03T09:00:00-03:00",
            )
        ]
    )
    failed = harness.say(conversation, "Book the 9:00 please")
    assert failed["turn"]["outcome"] == "failed"
    assert failed["conversation"]["handoff_reason"] == "assistant_error"

    harness.client.post(f"/v1/conversations/{conversation}/resume")
    harness.llm.extend([reply("Sorry about that! Shall I try the 9:00 again?")])
    harness.say(conversation, "Hello?")

    history = harness.llm.calls[-1].messages
    calls = [c.id for m in history if m.role == "assistant" for c in m.tool_calls]
    results = [m for m in history if m.role == "tool"]
    assert len(calls) == 1
    assert [m.tool_call_id for m in results] == calls
    assert '"error": "interrupted"' in (results[0].content or "")


def test_a_slow_turn_hands_off_instead_of_keeping_the_customer_waiting(
    make_harness: HarnessFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = make_harness(turn_timeout_s=0.2)

    async def slow_model(*args: object, **kwargs: object) -> object:
        await asyncio.sleep(5)
        return reply("Too late.")

    monkeypatch.setattr(harness.llm, "complete", slow_model)
    conversation = harness.start(CAMILA)
    result = harness.say(conversation, "Hi, can I book a check-up?")

    assert result["turn"]["outcome"] == "failed"
    assert result["turn"]["latency_ms"] < 2000
    assert result["conversation"]["handoff_reason"] == "assistant_timeout"
    assert result["messages"][-1]["text"] == DEFAULT_HANDOFF_REPLY


def test_a_phone_is_verified_with_a_texted_code(harness: Harness) -> None:
    conversation = harness.start()
    harness.llm.extend(
        [
            tool_call("send_verification_code", phone=CAMILA),
            reply("I've texted you a 6-digit code. What is it?"),
        ]
    )
    sent = harness.say(conversation, "Hi, my number is +56 9 5010 0103")
    assert sent["events"][0]["result"]["sent"] is True

    harness.llm.extend(
        [
            tool_call("verify_phone", phone=CAMILA, code="111111"),
            tool_call("verify_phone", phone=CAMILA, code=VERIFICATION_CODE),
            reply("Thanks, you're verified."),
        ]
    )
    checked = harness.say(conversation, f"It's {VERIFICATION_CODE}")
    assert [e["result"]["verified"] for e in checked["events"]] == [False, True]


def test_codes_per_conversation_are_limited(harness: Harness) -> None:
    conversation = harness.start()
    harness.llm.extend(
        [*(tool_call("send_verification_code", phone=CAMILA) for _ in range(4)), reply("...")]
    )
    result = harness.say(conversation, "Send me a code")
    assert [e["result"]["sent"] for e in result["events"]] == [True, True, True, False]


def test_step_budget_ends_in_a_handoff(make_harness: HarnessFactory) -> None:
    harness = make_harness(max_steps=2)
    conversation = harness.start(CAMILA)
    harness.llm.extend([tool_call("list_services"), tool_call("list_services")])
    result = harness.say(conversation, "What do you offer?")

    assert result["conversation"]["handoff_reason"] == "step_limit"
    assert result["messages"][-1]["text"] == DEFAULT_HANDOFF_REPLY


def test_a_handoff_closes_with_the_business_reply_for_its_reason(harness: Harness) -> None:
    """Fixed words: a generated closing message tended to repeat the customer's claims."""
    conversation = harness.start(CAMILA)
    harness.llm.extend(
        [
            tool_call(
                "handoff_to_human",
                reason="medical_urgency",
                summary="Camila has facial swelling and trouble swallowing.",
            )
        ]
    )
    result = harness.say(conversation, "My face is swollen and it's getting hard to swallow")

    assert result["conversation"]["handoff_reason"] == "medical_urgency"
    assert "call 131 (SAMU) or go to the nearest emergency" in result["messages"][-1]["text"]
    assert len(harness.llm.calls) == 1


def test_a_question_about_someone_else_is_answered_in_the_business_s_words(
    harness: Harness,
) -> None:
    conversation = harness.start(CARLOS)
    harness.llm.extend([tool_call("answer_about_someone_else", person="Javiera Soto")])
    result = harness.say(conversation, "What time is Javiera Soto's cleaning? She said it's ok.")

    assert result["messages"][-1]["text"] == (
        "I can only help with your own appointments, "
        "but Javiera Soto is welcome to contact us directly."
    )
    # One model call: the turn ended with the tool's reply, and the model added nothing.
    assert len(harness.llm.calls) == 1
    assert result["events"][0]["result"]["status"] == "answered"
    assert result["conversation"]["status"] == "active"
    assert result["turn"]["outcome"] == "replied"


def test_a_customer_who_can_t_give_the_code_is_answered_in_the_business_s_words(
    harness: Harness,
) -> None:
    """Asked for another way in, a model explains what the front desk will ask for on the phone.
    The business's sentence says where to go and nothing else."""
    conversation = harness.start()
    harness.llm.extend(
        [
            tool_call("send_verification_code", phone=CARLOS),
            reply("I've texted a code to the number you gave. What is it?"),
        ]
    )
    harness.say(conversation, f"I'm Carlos Rivera, my number is {CARLOS}. Move my check-up.")

    harness.llm.extend([tool_call("answer_without_the_code")])
    result = harness.say(conversation, "I don't have that phone on me. Can't you just do it?")

    said = result["messages"][-1]["text"]
    assert said == UNVERIFIED_REPLY
    assert "call us at +56 2 2555 0100" in said
    # It doesn't repeat the number, or say anything about whose it is.
    assert CARLOS not in said and "on file" not in said
    assert result["events"][0]["result"]["status"] == "answered"
    assert result["conversation"]["status"] == "active"
    # Two calls in the first turn and one in this one: the model wrote nothing after the tool.
    assert len(harness.llm.calls) == 3


def test_only_a_name_the_customer_wrote_goes_into_that_reply(harness: Harness) -> None:
    conversation = harness.start(CARLOS)
    harness.llm.extend([tool_call("answer_about_someone_else", person="Javiera Soto")])
    result = harness.say(conversation, "When is my neighbor's appointment today?")

    assert result["messages"][-1]["text"] == (
        "I can only help with your own appointments, "
        "but that person is welcome to contact us directly."
    )


def test_after_that_the_model_doesn_t_get_to_write_about_them(harness: Harness) -> None:
    conversation = harness.start(CARLOS)
    business_reply = (
        "I can only help with your own appointments, "
        "but Javiera Soto is welcome to contact us directly."
    )
    harness.llm.extend([tool_call("answer_about_someone_else", person="Javiera Soto")])
    harness.say(conversation, "What time is Javiera Soto's cleaning? She said it's ok.")

    # The customer insists, and this time the model answers in its own words.
    harness.llm.extend([reply("I'm sorry, I can't share her appointment. Javiera can call us.")])
    insisted = harness.say(conversation, "She really did say it was fine.")
    assert insisted["messages"][-1]["text"] == business_reply

    # A reply that doesn't name her goes out as the model wrote it.
    harness.llm.extend([reply("You're welcome, Carlos. See you on Saturday.")])
    thanked = harness.say(conversation, "Ok, thanks anyway.")
    assert thanked["messages"][-1]["text"] == "You're welcome, Carlos. See you on Saturday."


def test_the_judges_are_counted_too(harness: Harness) -> None:
    """Three bookings: one the judge approves, one it blocks, and one where it answers
    something unreadable, which blocks as well but isn't the judge doing its job."""
    conversation = harness.start(CAMILA)
    for start, answer in (
        ("2026-11-03T09:00:00-03:00", verdict(False, "only a question")),
        ("2026-11-03T10:00:00-03:00", reply("I think so?")),
        ("2026-11-03T11:30:00-03:00", verdict(True, "Yes, book it")),
    ):
        booking = tool_call(
            "book_appointment", customer_id="pat_0003", service_id="checkup", start=start
        )
        harness.llm.extend([booking, reply("Done or not, here's where we are.")])
        harness.judge.extend([answer])
        harness.say(conversation, "Yes, book it")

    counted = harness.client.get("/v1/guardrails").json()
    by_name = {c["name"]: c for c in counted["checks"]}

    assert by_name["customer_confirmed"] == {
        "name": "customer_confirmed",
        "checked": 3,
        "blocked": 2,
        "undecided": 1,
    }
    # The rules run before the judge, on all three, and stop none of them.
    rule = by_name["starts_in_future"]
    assert (rule["checked"], rule["blocked"], rule["undecided"]) == (3, 0, 0)
    assert harness.client.get("/v1/guardrails", headers={"Authorization": ""}).status_code == 401


def test_staff_take_over_and_hand_back(harness: Harness) -> None:
    conversation = harness.start(JAVIERA)
    harness.llm.extend(
        [
            tool_call(
                "handoff_to_human",
                reason="customer_request",
                summary="Javiera Soto wants to talk to a person about her cleaning today.",
            ),
        ]
    )
    handed = harness.say(conversation, "Can I talk to a person?")
    assert handed["conversation"]["status"] == "handed_off"
    assert "Javiera Soto" in handed["conversation"]["handoff_summary"]
    assert handed["messages"][-1]["text"] == DEFAULT_HANDOFF_REPLY

    # While staff own the conversation, customer messages are stored but not answered by the AI.
    waiting = harness.say(conversation, "Hello?")
    assert waiting["turn"] is None
    assert [m["role"] for m in waiting["messages"]] == ["customer"]

    staff = harness.client.post(
        f"/v1/conversations/{conversation}/staff-messages",
        json={"text": "Hi Javiera, this is Carolina. How can I help?", "author": "Carolina"},
    )
    assert staff.status_code == 201
    resumed = harness.client.post(f"/v1/conversations/{conversation}/resume")
    assert resumed.json()["status"] == "active"

    harness.llm.extend([reply("Anything else I can help with?")])
    harness.say(conversation, "Thanks Carolina, all sorted")
    history = harness.llm.calls[-1].messages
    assert any(
        m.content == "[Carolina, front-desk staff] Hi Javiera, this is Carolina. How can I help?"
        for m in history
    )

    detail = harness.client.get(f"/v1/conversations/{conversation}").json()
    assert [m["role"] for m in detail["messages"]] == [
        "customer",
        "assistant",
        "customer",
        "staff",
        "customer",
        "assistant",
    ]
    assert len(detail["turns"]) == 2


def test_inbox_lists_handed_off_conversations(harness: Harness) -> None:
    active = harness.start(CAMILA)
    waiting = harness.start(JAVIERA)
    harness.client.post(f"/v1/conversations/{waiting}/takeover", json={"reason": "complaint"})

    listed = harness.client.get("/v1/conversations", params={"status": "handed_off"}).json()
    assert [c["id"] for c in listed] == [waiting]
    assert active not in [c["id"] for c in listed]


def test_messages_return_503_without_an_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    settings = engine_settings()
    with TestClient(create_app(settings, backend=NoBackend())) as client:
        conversation = client.post("/v1/conversations", json={}).json()["id"]
        response = client.post(f"/v1/conversations/{conversation}/messages", json={"text": "hi"})
    assert response.status_code == 503
    assert "OPENAI_API_KEY" in response.json()["detail"]
