from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Query, Request, Response
from pydantic import SecretStr

from careeros_communication.application.drafts import Actor, DependencyUnavailable
from careeros_communication.application.notification_attempts import (
    DeliveryProgress,
    DeliveryResult,
)
from careeros_communication.application.notification_sync import (
    DeliveryGrant,
    NotificationDeliveryRequest,
    NotificationHistory,
    RecommendationNotifications,
    SyncResult,
)
from careeros_communication.application.telegram import (
    BotStart,
    ConfirmLink,
    IssuedChallenge,
    LinkStatus,
    TelegramLinks,
)

LINK = "/v1/telegram-link"
INTERNAL = "/v1/internal"


def register_notification_routes(
    app: FastAPI,
    authenticate: Callable[[Request], Actor],
    correlation: Callable[[Request], UUID],
    notifications: RecommendationNotifications | None,
    telegram: TelegramLinks | None,
) -> None:
    def inbox() -> RecommendationNotifications:
        if notifications is None:
            raise DependencyUnavailable
        return notifications

    def links() -> TelegramLinks:
        if telegram is None:
            raise DependencyUnavailable
        return telegram

    @app.post(f"{INTERNAL}/recommendation-notifications/sync")
    def sync(request: Request, actor: Annotated[Actor, Depends(authenticate)]) -> SyncResult:
        bearer = SecretStr(request.headers["Authorization"].partition(" ")[2])
        return inbox().sync(actor, bearer, correlation(request))

    @app.get("/v1/notifications")
    def history(
        actor: Annotated[Actor, Depends(authenticate)],
        page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 20,
        cursor: UUID | None = None,
    ) -> NotificationHistory:
        return inbox().history(actor, cursor, page_size)

    @app.get(f"{INTERNAL}/notification-delivery-requests/{{request_id}}")
    def request(
        request_id: UUID, actor: Annotated[Actor, Depends(authenticate)]
    ) -> NotificationDeliveryRequest:
        return inbox().request(actor, request_id)

    @app.post(f"{INTERNAL}/notification-delivery-requests/{{request_id}}/claims")
    def claim(
        request_id: UUID, actor: Annotated[Actor, Depends(authenticate)]
    ) -> DeliveryGrant | DeliveryProgress:
        return inbox().claim(actor, request_id)

    @app.post(
        f"{INTERNAL}/notification-delivery-requests/{{request_id}}/claims/{{claim_id}}/result"
    )
    def report(
        request_id: UUID,
        claim_id: UUID,
        result: DeliveryResult,
        actor: Annotated[Actor, Depends(authenticate)],
    ) -> DeliveryProgress:
        return inbox().report(actor, request_id, claim_id, result)

    @app.post(f"{INTERNAL}/telegram-link-challenges", status_code=201)
    def bot_start(
        command: BotStart, response: Response, actor: Annotated[Actor, Depends(authenticate)]
    ) -> IssuedChallenge:
        challenge, replayed = links().start(actor, command)
        if replayed:
            response.headers["Idempotency-Replayed"] = "true"
        return challenge

    @app.post(f"{LINK}/confirm")
    def confirm(command: ConfirmLink, actor: Annotated[Actor, Depends(authenticate)]) -> LinkStatus:
        return links().confirm(actor, command)

    @app.get(LINK)
    def status(actor: Annotated[Actor, Depends(authenticate)]) -> LinkStatus:
        return links().status(actor)

    @app.delete(LINK, status_code=204)
    def revoke(actor: Annotated[Actor, Depends(authenticate)]) -> Response:
        links().revoke(actor)
        return Response(status_code=204)
