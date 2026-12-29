"""HTTP API. Run with: uvicorn openfrontdesk.api.app:create_app --factory --port 8000"""

import hmac
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import SecretStr

from openfrontdesk import __version__
from openfrontdesk.api.schemas import (
    BusinessOut,
    ConversationCreate,
    ConversationDetail,
    ConversationOut,
    CustomerMessageIn,
    CustomerMessageOut,
    GuardrailCount,
    GuardrailsOut,
    MessageOut,
    StaffMessageIn,
    TakeOverIn,
    TurnOut,
    visible_messages,
)
from openfrontdesk.backends import BookingBackend
from openfrontdesk.business import BusinessProfile
from openfrontdesk.llm import LLMClient
from openfrontdesk.observability import configure_tracing
from openfrontdesk.service import (
    AssistantNotConfiguredError,
    ConversationNotFoundError,
    ConversationService,
)
from openfrontdesk.settings import Settings
from openfrontdesk.wiring import open_conversation_service

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    llm: LLMClient | None = None,
    judge_llm: LLMClient | None = None,
    backend: BookingBackend | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    """Build the app. Tests inject fakes for the LLMs, the booking backend and the clock."""
    settings = settings or Settings()
    business = BusinessProfile.load(settings.business_profile)
    configure_tracing(settings.otlp_endpoint, content=settings.trace_content)
    if settings.integration_key is None:
        logger.warning("no integration key: whatsapp, sms and voice conversations are off")
    if settings.staff_key is None:
        logger.warning("no staff key: the staff endpoints are off")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with open_conversation_service(
            settings, business=business, llm=llm, judge_llm=judge_llm, backend=backend, clock=clock
        ) as service:
            app.state.service = service
            yield

    app = FastAPI(title="openfrontdesk", version=__version__, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(ConversationNotFoundError)
    async def not_found(_: Request, exc: ConversationNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": f"Conversation {exc} not found"})

    @app.exception_handler(AssistantNotConfiguredError)
    async def not_configured(_: Request, exc: AssistantNotConfiguredError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(_routes(business, settings.integration_key, settings.staff_key))
    return app


def _service(request: Request) -> ConversationService:
    service: ConversationService = request.app.state.service
    return service


ServiceDep = Annotated[ConversationService, Depends(_service)]


def _routes(
    business: BusinessProfile, integration_key: SecretStr | None, staff_key: SecretStr | None
) -> APIRouter:
    router = APIRouter(prefix="/v1")
    # A channel only starts conversations and sends the customer's messages. Everything that
    # reads across conversations or acts as the front desk is staff only.
    staff = [Depends(_staff_only(staff_key))]

    @router.get("/business")
    async def get_business() -> BusinessOut:
        return BusinessOut.model_validate(business.model_dump())

    @router.post("/conversations", status_code=201)
    async def start_conversation(
        body: ConversationCreate,
        service: ServiceDep,
        x_integration_key: Annotated[str | None, Header()] = None,
    ) -> ConversationOut:
        # On WhatsApp, SMS or a call the phone number is proven by the carrier, so only a trusted
        # integration may open such a conversation. A web visitor's number is just a claim.
        if body.channel != "web":
            if integration_key is None or not integration_key.get_secret_value():
                raise HTTPException(503, "These channels are off: set OFD_INTEGRATION_KEY.")
            if not _matches(x_integration_key, integration_key):
                raise HTTPException(401, "Only an integration can open this kind of conversation.")
        conversation = await service.start(
            channel=body.channel,
            customer_phone=body.customer_phone,
            customer_name=body.customer_name,
        )
        return ConversationOut.model_validate(conversation)

    @router.get("/conversations", dependencies=staff)
    async def list_conversations(
        service: ServiceDep, status: str | None = None
    ) -> list[ConversationOut]:
        rows = await service.repo.list_conversations(status=status)
        return [ConversationOut.model_validate(r) for r in rows]

    @router.get("/guardrails", dependencies=staff)
    async def guardrail_counts(
        service: ServiceDep, hours: Annotated[int, Query(ge=1, le=24 * 90)] = 24
    ) -> GuardrailsOut:
        """Who watches the judges: what each check looked at and stopped lately. One that
        blocks everything, blocks nothing, or can't decide shows here before a customer
        complains."""
        since = datetime.now(UTC) - timedelta(hours=hours)
        counts: dict[str, GuardrailCount] = {}
        for check in await service.repo.checks_since(since):
            count = counts.setdefault(
                check["name"],
                GuardrailCount(name=check["name"], checked=0, blocked=0, undecided=0),
            )
            count.checked += 1
            count.blocked += not check["passed"]
            count.undecided += bool(check.get("error"))
        return GuardrailsOut(since=since, checks=sorted(counts.values(), key=lambda c: c.name))

    @router.get("/conversations/{conversation_id}", dependencies=staff)
    async def get_conversation(conversation_id: str, service: ServiceDep) -> ConversationDetail:
        conversation = await service.get(conversation_id)
        return ConversationDetail(
            conversation=ConversationOut.model_validate(conversation),
            messages=visible_messages(await service.repo.messages(conversation_id)),
            events=await service.repo.events(conversation_id),
            turns=[TurnOut.model_validate(t) for t in await service.repo.turns(conversation_id)],
        )

    @router.post("/conversations/{conversation_id}/messages")
    async def send_customer_message(
        conversation_id: str,
        body: CustomerMessageIn,
        service: ServiceDep,
        authorization: Annotated[str | None, Header()] = None,
    ) -> CustomerMessageOut:
        outcome = await service.handle_customer_message(
            conversation_id, body.text, message_id=body.message_id
        )
        # The tool events, the turn's model and token counts, and the summary written for
        # staff are for staff. A channel gets the replies, and calling this directly doesn't
        # get anyone more than that.
        for_staff = _holds_staff_key(authorization, staff_key)
        conversation = ConversationOut.model_validate(outcome.conversation)
        if not for_staff:
            conversation = conversation.model_copy(update={"handoff_summary": None})
        return CustomerMessageOut(
            conversation=conversation,
            messages=visible_messages(outcome.messages),
            events=outcome.events if for_staff else [],
            turn=TurnOut.model_validate(outcome.turn) if outcome.turn and for_staff else None,
            duplicate=outcome.duplicate,
        )

    @router.post(
        "/conversations/{conversation_id}/staff-messages", status_code=201, dependencies=staff
    )
    async def send_staff_message(
        conversation_id: str, body: StaffMessageIn, service: ServiceDep
    ) -> MessageOut:
        row = await service.staff_reply(conversation_id, body.text, body.author)
        return visible_messages([row])[0]

    @router.post("/conversations/{conversation_id}/takeover", dependencies=staff)
    async def take_over(
        conversation_id: str, body: TakeOverIn, service: ServiceDep
    ) -> ConversationOut:
        conversation = await service.take_over(
            conversation_id, reason=body.reason, summary=body.summary
        )
        return ConversationOut.model_validate(conversation)

    @router.post("/conversations/{conversation_id}/resume", dependencies=staff)
    async def resume_assistant(conversation_id: str, service: ServiceDep) -> ConversationOut:
        return ConversationOut.model_validate(await service.resume_assistant(conversation_id))

    return router


_bearer = HTTPBearer(auto_error=False, description="The staff key (OFD_STAFF_KEY).")


def _staff_only(staff_key: SecretStr | None) -> Callable[..., Awaitable[None]]:
    async def check(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> None:
        if staff_key is None or not staff_key.get_secret_value():
            raise HTTPException(503, "The staff endpoints are off: set OFD_STAFF_KEY.")
        if credentials is None or not _matches(credentials.credentials, staff_key):
            raise HTTPException(
                401, "This needs the staff key.", headers={"WWW-Authenticate": "Bearer"}
            )

    return check


def _holds_staff_key(authorization: str | None, staff_key: SecretStr | None) -> bool:
    scheme, _, token = (authorization or "").partition(" ")
    return (
        staff_key is not None
        and bool(staff_key.get_secret_value())
        and scheme.lower() == "bearer"
        and _matches(token, staff_key)
    )


def _matches(given: str | None, secret: SecretStr) -> bool:
    """Constant time, and as bytes: a header with characters outside ASCII is a mismatch, not
    an error."""
    return hmac.compare_digest((given or "").encode(), secret.get_secret_value().encode())
