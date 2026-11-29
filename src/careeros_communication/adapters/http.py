import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Protocol, cast
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from careeros_communication.adapters.notification_routes import register_notification_routes
from careeros_communication.application.delivery import (
    Approval,
    ApprovalAlreadyRecorded,
    ApprovalMismatch,
    ApproveMessage,
    Deliveries,
    DeliverMessage,
    DeliveryAlreadyRecorded,
    DeliveryReceipt,
    InboxMessage,
    InvalidMessageExportCursor,
    MessageExportCursor,
    MessageExportPage,
)
from careeros_communication.application.drafts import (
    Actor,
    CreateDraft,
    Denied,
    DependencyUnavailable,
    Drafts,
    NotFound,
    Preview,
    ReplayConflict,
    ReviseDraft,
    VersionConflict,
)
from careeros_communication.application.notification_attempts import ResultConflict
from careeros_communication.application.notification_sync import (
    DeliveryUnavailable,
    InvalidHistoryCursor,
    RecommendationNotifications,
    SyncConflict,
)
from careeros_communication.application.notifications import (
    Candidate,
    EffectivePlan,
    EventReplayConflict,
    Notifications,
    Plan,
    Preferences,
    PreferencesConflict,
    TelegramConsentRequired,
    UpdatePreferences,
)
from careeros_communication.application.startup import StartCommunication
from careeros_communication.application.telegram import LinkConflict, StartConflict, TelegramLinks
from careeros_communication.domain.message import Contract

logger = logging.getLogger("careeros.communication")
PATH = "/v1/message-drafts"
PREFERENCES = "/v1/notification-preferences"
PLANS = "/v1/internal/notification-plans"
KEY = re.compile(r"[A-Za-z0-9._:-]{16,128}")


class Identity(Protocol):
    def verify(self, token: str) -> Actor: ...


class Problem(Contract):
    type: str
    title: str
    status: int
    detail: str
    instance: str
    code: str
    correlation_id: UUID


class AuthenticationRequired(Exception):
    pass


class InvalidKey(Exception):
    pass


FAILURES: dict[type[Exception], tuple[int, str, str]] = {
    AuthenticationRequired: (401, "UNAUTHENTICATED", "A valid bearer token is required."),
    Denied: (403, "FORBIDDEN", "The account lacks the required scope."),
    NotFound: (404, "NOT_FOUND", "The requested resource is unavailable."),
    VersionConflict: (409, "DRAFT_VERSION_CONFLICT", "Use the current draft version."),
    ReplayConflict: (409, "IDEMPOTENCY_KEY_REUSED", "Use a new key for a different request."),
    ApprovalMismatch: (409, "APPROVAL_MISMATCH", "Approve the exact message version and digest."),
    ApprovalAlreadyRecorded: (
        409,
        "APPROVAL_ALREADY_RECORDED",
        "This version already has an approval.",
    ),
    DeliveryAlreadyRecorded: (
        409,
        "DELIVERY_ALREADY_RECORDED",
        "This approved version already has a recorded delivery result.",
    ),
    PreferencesConflict: (
        409,
        "NOTIFICATION_PREFERENCES_CONFLICT",
        "Reload the current notification preferences.",
    ),
    TelegramConsentRequired: (
        409,
        "TELEGRAM_CONSENT_REQUIRED",
        "Confirm Telegram opt-in before enabling it.",
    ),
    EventReplayConflict: (
        409,
        "NOTIFICATION_EVENT_REUSED",
        "The event ID is already bound to another candidate.",
    ),
    SyncConflict: (409, "NOTIFICATION_SYNC_CONFLICT", "Retry the owned synchronization."),
    InvalidHistoryCursor: (400, "NOTIFICATION_CURSOR_INVALID", "Use a cursor from this history."),
    InvalidMessageExportCursor: (
        400,
        "INVALID_MESSAGE_EXPORT_CURSOR",
        "Use both cursor fields from your message export, or omit both.",
    ),
    DeliveryUnavailable: (
        409,
        "NOTIFICATION_DELIVERY_UNAVAILABLE",
        "This request cannot be dispatched now.",
    ),
    ResultConflict: (
        409,
        "NOTIFICATION_DELIVERY_RESULT_CONFLICT",
        "This claim already has a different result.",
    ),
    LinkConflict: (409, "TELEGRAM_LINK_CONFLICT", "The Telegram association is unavailable."),
    StartConflict: (409, "TELEGRAM_START_REUSED", "Start a new private bot conversation command."),
    InvalidKey: (400, "INVALID_IDEMPOTENCY_KEY", "Provide one valid Idempotency-Key header."),
    DependencyUnavailable: (
        503,
        "UNAVAILABLE",
        "The communication service is temporarily unavailable.",
    ),
}


def idempotency_key(request: Request) -> str:
    keys = request.headers.getlist("Idempotency-Key")
    if len(keys) != 1 or not KEY.fullmatch(keys[0]):
        raise InvalidKey
    return keys[0]


def correlation(request: Request) -> UUID:
    value: object = request.state.correlation_id
    if not isinstance(value, UUID):
        raise RuntimeError("correlation was not initialized")
    return value


def problem(request: Request, status: int, code: str, detail: str) -> JSONResponse:
    item = Problem(
        type=f"urn:careeros:problem:{code.lower().replace('_', '-')}",
        title=code.replace("_", " ").capitalize(),
        status=status,
        detail=detail,
        instance=f"urn:uuid:{uuid4()}",
        code=code,
        correlation_id=correlation(request),
    )
    return JSONResponse(
        item.model_dump(mode="json", by_alias=True),
        status_code=status,
        media_type="application/problem+json",
        headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
    )


async def known_failure(request: Request, exc: Exception) -> JSONResponse:
    return problem(request, *FAILURES[type(exc)])


async def invalid_request(request: Request, exc: Exception) -> JSONResponse:
    errors = cast(RequestValidationError, exc).errors()
    malformed = any(
        error["type"] == "json_invalid" or error["loc"][0] == "path" for error in errors
    )
    if malformed:
        return problem(request, 400, "MALFORMED_REQUEST", "The request syntax is invalid.")
    return problem(request, 422, "VALIDATION_FAILED", "One or more fields are invalid.")


async def http_failure(request: Request, error: Exception) -> JSONResponse:
    exc = cast(HTTPException, error)
    if exc.status_code == 405:
        response = problem(request, 405, "METHOD_NOT_ALLOWED", "This method is unavailable.")
        if exc.headers and "Allow" in exc.headers:
            response.headers["Allow"] = exc.headers["Allow"]
        return response
    return problem(request, exc.status_code, "NOT_FOUND", "The requested resource is unavailable.")


def create_app(
    drafts: Drafts,
    startup: StartCommunication,
    identity: Identity,
    close: Callable[[], None],
    *,
    deliveries: Deliveries | None = None,
    notifications: Notifications | None = None,
    recommendation_notifications: RecommendationNotifications | None = None,
    telegram_links: TelegramLinks | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            startup.run()
            app.state.ready = True
            yield
        finally:
            app.state.ready = False
            close()

    app = FastAPI(
        title="CareerOS Communication API",
        version="1.4.0",
        lifespan=lifespan,
        openapi_url=None,
    )
    app.state.ready = False
    for failure in FAILURES:
        app.add_exception_handler(failure, known_failure)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(HTTPException, http_failure)

    @app.middleware("http")
    async def observed(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        values = request.headers.getlist("X-Correlation-ID")
        try:
            trace = UUID(values[0]) if len(values) == 1 else uuid4()
        except ValueError:
            trace = uuid4()
        request.state.correlation_id = trace
        try:
            response = await call_next(request)
        except Exception:
            response = problem(request, 500, "INTERNAL_ERROR", "An unexpected error occurred.")
        response.headers["X-Correlation-ID"] = str(trace)
        response.headers["Cache-Control"] = "no-store"
        logger.info(
            json.dumps(
                {
                    "service": "communication-service",
                    "correlationId": str(trace),
                    "status": response.status_code,
                }
            )
        )
        return response

    def authenticate(request: Request) -> Actor:
        values = request.headers.getlist("Authorization")
        if len(values) != 1:
            raise AuthenticationRequired
        scheme, _, token = values[0].partition(" ")
        if scheme.casefold() != "bearer" or not token or any(char.isspace() for char in token):
            raise AuthenticationRequired
        try:
            return identity.verify(token)
        except ValueError:
            raise AuthenticationRequired from None

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def ready(request: Request) -> JSONResponse:
        if app.state.ready:
            return JSONResponse({"status": "ready"})
        return problem(request, 503, "UNAVAILABLE", "The communication service is starting.")

    def receipt_headers(response: Response, location: str, replayed: bool) -> None:
        response.headers["Location"] = location
        if replayed:
            response.headers["Idempotency-Replayed"] = "true"

    def created(response: Response, result: tuple[Preview, bool]) -> Preview:
        preview, replayed = result
        receipt_headers(
            response, f"{PATH}/{preview.draft_id}/versions/{preview.version}/preview", replayed
        )
        return preview

    @app.post(PATH, status_code=201)
    def create_draft(
        request: Request,
        response: Response,
        command: CreateDraft,
        actor: Annotated[Actor, Depends(authenticate)],
    ) -> Preview:
        return created(response, drafts.create(actor, command, idempotency_key(request)))

    @app.post(f"{PATH}/{{draft_id}}/versions", status_code=201)
    def revise_draft(
        request: Request,
        response: Response,
        draft_id: UUID,
        command: ReviseDraft,
        actor: Annotated[Actor, Depends(authenticate)],
    ) -> Preview:
        return created(response, drafts.revise(actor, draft_id, command, idempotency_key(request)))

    @app.get(f"{PATH}/{{draft_id}}/versions/{{version}}/preview")
    def preview(
        draft_id: UUID,
        version: Annotated[int, Path(ge=1, le=2**31 - 1)],
        actor: Annotated[Actor, Depends(authenticate)],
    ) -> Preview:
        return drafts.preview(actor, draft_id, version)

    def delivery_service() -> Deliveries:
        if deliveries is None:
            raise DependencyUnavailable
        return deliveries

    @app.get(f"{PATH}/export")
    def export_messages(
        actor: Annotated[Actor, Depends(authenticate)],
        after_draft_id: Annotated[UUID | None, Query(alias="afterDraftId")] = None,
        after_version: Annotated[
            int | None, Query(alias="afterVersion", ge=1, le=2**31 - 1)
        ] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> MessageExportPage:
        after = None
        if after_draft_id is not None and after_version is not None:
            after = MessageExportCursor(draft_id=after_draft_id, version=after_version)
        elif after_draft_id is not None or after_version is not None:
            raise InvalidMessageExportCursor
        return delivery_service().export_versions(actor, after, limit)

    @app.post(f"{PATH}/{{draft_id}}/versions/{{version}}/approval", status_code=201)
    def approve(
        request: Request,
        response: Response,
        draft_id: UUID,
        version: Annotated[int, Path(ge=1, le=2**31 - 1)],
        command: ApproveMessage,
        actor: Annotated[Actor, Depends(authenticate)],
    ) -> Approval:
        result, replayed = delivery_service().approve(
            actor, draft_id, version, command, idempotency_key(request), correlation(request)
        )
        receipt_headers(response, f"{PATH}/{draft_id}/versions/{version}/approval", replayed)
        return result

    @app.get(f"{PATH}/{{draft_id}}/versions/{{version}}/approval")
    def approval(
        draft_id: UUID,
        version: Annotated[int, Path(ge=1, le=2**31 - 1)],
        actor: Annotated[Actor, Depends(authenticate)],
    ) -> Approval:
        return delivery_service().approval(actor, draft_id, version)

    @app.post(f"{PATH}/{{draft_id}}/versions/{{version}}/deliveries", status_code=201)
    def deliver(
        request: Request,
        response: Response,
        draft_id: UUID,
        version: Annotated[int, Path(ge=1, le=2**31 - 1)],
        command: DeliverMessage,
        actor: Annotated[Actor, Depends(authenticate)],
    ) -> DeliveryReceipt:
        result, replayed = delivery_service().deliver(
            actor, draft_id, version, command, idempotency_key(request), correlation(request)
        )
        receipt_headers(response, f"/v1/message-deliveries/{result.delivery_id}", replayed)
        return result

    @app.get("/v1/message-deliveries/{delivery_id}")
    def receipt(
        delivery_id: UUID, actor: Annotated[Actor, Depends(authenticate)]
    ) -> DeliveryReceipt:
        return delivery_service().receipt(actor, delivery_id)

    @app.get("/v1/in-app-messages/{message_id}")
    def inbox(message_id: UUID, actor: Annotated[Actor, Depends(authenticate)]) -> InboxMessage:
        return delivery_service().inbox(actor, message_id)

    def notification_service() -> Notifications:
        if notifications is None:
            raise DependencyUnavailable
        return notifications

    @app.get(PREFERENCES)
    def preferences(actor: Annotated[Actor, Depends(authenticate)]) -> Preferences:
        return notification_service().preferences(actor)

    @app.put(PREFERENCES)
    def update_preferences(
        command: UpdatePreferences, actor: Annotated[Actor, Depends(authenticate)]
    ) -> Preferences:
        return notification_service().update(actor, command)

    @app.post(PLANS, status_code=201)
    def plan(
        request: Request,
        response: Response,
        command: Candidate,
        actor: Annotated[Actor, Depends(authenticate)],
    ) -> Plan:
        result, replayed = notification_service().plan(actor, command, correlation(request))
        receipt_headers(response, f"{PLANS}/{result.candidate.event_id}", replayed)
        return result

    @app.get(f"{PLANS}/{{event_id}}")
    def effective_plan(
        event_id: UUID, actor: Annotated[Actor, Depends(authenticate)]
    ) -> EffectivePlan:
        return notification_service().effective(actor, event_id)

    register_notification_routes(
        app, authenticate, correlation, recommendation_notifications, telegram_links
    )
    return app
