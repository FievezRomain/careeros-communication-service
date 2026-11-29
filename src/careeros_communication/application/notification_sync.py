from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Annotated, Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import AwareDatetime, ConfigDict, Field, SecretStr

from careeros_communication.application.drafts import Actor, Denied, DependencyUnavailable, NotFound
from careeros_communication.application.notification_attempts import (
    CLAIM_WINDOW,
    AttemptState,
    DeliveryAttempt,
    DeliveryProgress,
    DeliveryResult,
    ResultConflict,
)
from careeros_communication.application.notifications import (
    Candidate,
    EffectivePlan,
    NotificationWriter,
    Plan,
    Preferences,
    Scheduled,
    effective_policy,
    record_plan,
)
from careeros_communication.application.telegram import TelegramLink
from careeros_communication.domain.message import Contract

PAGE_SIZE = 50
RecommendationReason = Literal["new_matching_opportunity"]
REASON: RecommendationReason = "new_matching_opportunity"
DeliveryState = Literal["disabled", "link_required", "pending", "unavailable"] | AttemptState


class SyncConflict(Exception):
    pass


class InvalidHistoryCursor(Exception):
    pass


class DeliveryUnavailable(Exception):
    pass


class RecommendationData(Contract):
    model_config = ConfigDict(extra="ignore")

    tenant_id: UUID
    account_id: UUID
    recommendation_id: UUID
    opportunity_version_id: UUID
    profile_snapshot_id: UUID
    criteria_version_id: UUID


class RecommendationEvent(Contract):
    model_config = ConfigDict(extra="ignore")

    specversion: Literal["1.0"]
    id: UUID
    source: Literal["urn:careeros:matching-service"]
    type: Literal["com.careeros.recommendation.created.v1"]
    time: AwareDatetime
    correlationid: UUID
    datacontenttype: Literal["application/json"]
    data: RecommendationData


class RecommendationPage(Contract):
    model_config = ConfigDict(extra="ignore")

    items: Annotated[tuple[RecommendationEvent, ...], Field(max_length=PAGE_SIZE)]


class SyncResult(Contract):
    processed: int
    notifications_created: int
    next_offset: int
    may_have_more: bool
    delivery_request_ids: tuple[UUID, ...]


class HistoryRecord(Contract):
    notification_id: UUID
    opportunity_version_id: UUID
    available_at: AwareDatetime
    telegram_requested: bool
    link_id: UUID | None
    delivery_request_id: UUID | None


class NotificationItem(Contract):
    notification_id: UUID
    reason: RecommendationReason = REASON
    target_path: str
    available_at: AwareDatetime
    telegram_state: DeliveryState
    delivery_request_id: UUID | None


class NotificationHistory(Contract):
    items: tuple[NotificationItem, ...]
    next_cursor: UUID | None


class NotificationDeliveryRequest(Contract):
    request_id: UUID
    channel: Literal["telegram"] = "telegram"
    recipient_reference: str
    reason: RecommendationReason = REASON
    target_path: str
    notification_count: int
    available_at: AwareDatetime


class DeliveryGrant(Contract):
    state: Literal["granted"] = "granted"
    claim_id: UUID
    attempt: int
    expires_at: AwareDatetime
    request: NotificationDeliveryRequest


class RecommendationEvents(Protocol):
    def page(self, bearer: SecretStr, correlation_id: UUID, offset: int) -> RecommendationPage: ...


class HistoryWriter(NotificationWriter, Protocol):
    def recommendation_offset(self) -> int: ...

    def save_recommendation_offset(self, offset: int) -> None: ...

    def telegram_link(self) -> TelegramLink | None: ...

    def history_item(self, notification_id: UUID) -> HistoryRecord | None: ...

    def insert_history_item(self, item: HistoryRecord) -> None: ...

    def history_page(
        self, now: datetime, after: HistoryRecord | None, limit: int
    ) -> tuple[HistoryRecord, ...]: ...

    def delivery_group(self, request_id: UUID) -> tuple[HistoryRecord, ...]: ...

    def delivery_attempt(
        self, request_id: UUID, claim_id: UUID | None = None
    ) -> DeliveryAttempt | None: ...

    def save_delivery_attempt(self, request_id: UUID, attempt: DeliveryAttempt) -> None: ...


class HistoryRegistry(Protocol):
    def write(self, actor: Actor) -> AbstractContextManager[HistoryWriter]: ...


def _history_record(
    plan: Plan, outcome: Scheduled, link: TelegramLink | None, consent: datetime | None
) -> HistoryRecord:
    wants_telegram = "telegram" in outcome.channels
    link_id = link.link_id if wants_telegram and link is not None else None
    group = outcome.digest_id or plan.candidate.event_id
    request_id = (
        uuid5(
            NAMESPACE_URL,
            f"urn:careeros:notification-delivery:{group}:{link_id}:{consent.isoformat()}",
        )
        if link_id is not None and consent is not None
        else None
    )
    return HistoryRecord(
        notification_id=plan.candidate.event_id,
        opportunity_version_id=plan.candidate.subject_id,
        available_at=outcome.available_at,
        telegram_requested=wants_telegram,
        link_id=link_id,
        delivery_request_id=request_id,
    )


def _telegram_window(
    item: HistoryRecord,
    link: TelegramLink | None,
    preferences: Preferences,
    plan: Plan | None,
    now: datetime,
) -> EffectivePlan | None:
    if link is None or item.link_id != link.link_id or plan is None:
        return None
    window = effective_policy(plan, preferences, now)
    return window if "telegram" in window.channels else None


def _target(item: HistoryRecord) -> str:
    return f"/app/jobs/{item.opportunity_version_id}"


def _eligible_request(
    writer: HistoryWriter, request_id: UUID, now: datetime
) -> NotificationDeliveryRequest:
    group = writer.delivery_group(request_id)
    if not group:
        raise NotFound
    link = writer.telegram_link()
    if link is None:
        raise DeliveryUnavailable
    preferences = writer.preferences() or Preferences()
    ready: list[HistoryRecord] = []
    deferred = False
    for item in group:
        plan = writer.notification_plan(item.notification_id)
        window = _telegram_window(item, link, preferences, plan, now)
        if window is None or window.available_at is None:
            continue
        if window.available_at > now:
            deferred = True
            continue
        ready.append(item)
    if not ready or deferred:
        raise DeliveryUnavailable
    return NotificationDeliveryRequest(
        request_id=request_id,
        recipient_reference=str(link.chat_id),
        target_path=_target(ready[0]) if len(ready) == 1 else "/app/jobs",
        notification_count=len(ready),
        available_at=max(item.available_at for item in ready),
    )


def _history_state(
    writer: HistoryWriter,
    item: HistoryRecord,
    link: TelegramLink | None,
    preferences: Preferences,
    now: datetime,
) -> DeliveryState:
    if not item.telegram_requested:
        return "disabled"
    if item.link_id is None:
        return "link_required"
    attempt = (
        writer.delivery_attempt(item.delivery_request_id)
        if item.delivery_request_id is not None
        else None
    )
    progress = attempt.progress(now) if attempt is not None else None
    if progress is not None and progress.state != "retry_scheduled":
        return progress.state
    window = _telegram_window(
        item, link, preferences, writer.notification_plan(item.notification_id), now
    )
    if window is None:
        return "unavailable"
    return progress.state if progress is not None else "pending"


class RecommendationNotifications:
    def __init__(
        self, registry: HistoryRegistry, events: RecommendationEvents, now: Callable[[], datetime]
    ) -> None:
        self._registry = registry
        self._events = events
        self._now = now

    def sync(self, actor: Actor, bearer: SecretStr, correlation_id: UUID) -> SyncResult:
        if not {"notifications:recommendations:sync", "matching:recommendations:deliver"}.issubset(
            actor.scopes
        ):
            raise Denied
        with self._registry.write(actor) as writer:
            offset = writer.recommendation_offset()
        page = self._events.page(bearer, correlation_id, offset)
        if any(
            event.data.account_id != actor.account_id or event.data.tenant_id != actor.tenant_id
            for event in page.items
        ):
            raise DependencyUnavailable

        created = 0
        requests: dict[UUID, None] = {}
        with self._registry.write(actor) as writer:
            if writer.recommendation_offset() != offset:
                raise SyncConflict
            now = self._now()
            link = writer.telegram_link()
            preferences = writer.preferences() or Preferences()
            for event in page.items:
                candidate = Candidate(
                    event_id=event.id,
                    category="relevant_opportunities",
                    subject_id=event.data.opportunity_version_id,
                    equivalence_id=event.data.recommendation_id,
                    occurred_at=event.time,
                )
                plan, _ = record_plan(writer, actor, candidate, event.correlationid, now)
                if not isinstance(plan.outcome, Scheduled):
                    continue
                item = writer.history_item(event.id)
                if item is None:
                    # A pre-existing policy receipt can be older than the current association.
                    consent = preferences.telegram_consented_at
                    eligible_link = (
                        link
                        if link is not None
                        and consent is not None
                        and link.linked_at <= plan.recorded_at
                        and consent <= plan.recorded_at
                        else None
                    )
                    item = _history_record(plan, plan.outcome, eligible_link, consent)
                    writer.insert_history_item(item)
                    created += 1
                if item.delivery_request_id is not None:
                    requests[item.delivery_request_id] = None
            next_offset = offset + len(page.items)
            if page.items:
                writer.save_recommendation_offset(next_offset)
        return SyncResult(
            processed=len(page.items),
            notifications_created=created,
            next_offset=next_offset,
            may_have_more=len(page.items) == PAGE_SIZE,
            delivery_request_ids=tuple(requests),
        )

    def history(self, actor: Actor, cursor: UUID | None, limit: int) -> NotificationHistory:
        if "notifications:history:read" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            now = self._now()
            after = writer.history_item(cursor) if cursor is not None else None
            if cursor is not None and (after is None or after.available_at > now):
                raise InvalidHistoryCursor
            rows = writer.history_page(now, after, limit + 1)
            link = writer.telegram_link()
            preferences = writer.preferences() or Preferences()
            items: list[NotificationItem] = []
            for item in rows[:limit]:
                items.append(
                    NotificationItem(
                        notification_id=item.notification_id,
                        target_path=_target(item),
                        available_at=item.available_at,
                        telegram_state=_history_state(writer, item, link, preferences, now),
                        delivery_request_id=item.delivery_request_id,
                    )
                )
        return NotificationHistory(
            items=tuple(items),
            next_cursor=items[-1].notification_id if len(rows) > limit else None,
        )

    def request(self, actor: Actor, request_id: UUID) -> NotificationDeliveryRequest:
        if "notifications:delivery:read" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            return _eligible_request(writer, request_id, self._now())

    def claim(self, actor: Actor, request_id: UUID) -> DeliveryGrant | DeliveryProgress:
        if "notifications:delivery:write" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            now = self._now()
            previous = writer.delivery_attempt(request_id)
            if previous is not None:
                progress = previous.progress(now)
                if progress.retry_at is None or progress.retry_at > now:
                    return progress
            request = _eligible_request(writer, request_id, now)
            attempt = DeliveryAttempt(
                claim_id=uuid4(),
                number=1 if previous is None else previous.number + 1,
                expires_at=now + CLAIM_WINDOW,
            )
            writer.save_delivery_attempt(request_id, attempt)
            return DeliveryGrant(
                claim_id=attempt.claim_id,
                attempt=attempt.number,
                expires_at=attempt.expires_at,
                request=request,
            )

    def report(
        self, actor: Actor, request_id: UUID, claim_id: UUID, result: DeliveryResult
    ) -> DeliveryProgress:
        if "notifications:delivery:write" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            attempt = writer.delivery_attempt(request_id, claim_id)
            if attempt is None:
                raise NotFound
            now = self._now()
            if attempt.result is not None:
                if attempt.result != result:
                    raise ResultConflict
                return attempt.progress(now)
            reported = attempt.model_copy(update={"result": result, "reported_at": now})
            writer.save_delivery_attempt(request_id, reported)
            return reported.progress(now)
