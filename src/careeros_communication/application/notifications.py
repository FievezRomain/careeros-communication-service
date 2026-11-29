from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, Field, StrictBool, field_validator

from careeros_communication.application.drafts import Actor, Denied, NotFound
from careeros_communication.domain.message import Contract
from careeros_communication.domain.notification import (
    DEFAULT_SETTINGS,
    Category,
    Daily,
    NotificationChannel,
    NotificationSettings,
    next_allowed,
    schedule,
)

DEDUP_WINDOW = timedelta(minutes=15)


class PreferencesConflict(Exception):
    pass


class TelegramConsentRequired(Exception):
    pass


class EventReplayConflict(Exception):
    pass


class UpdatePreferences(Contract):
    expected_revision: Annotated[int, Field(strict=True, ge=0)]
    settings: NotificationSettings
    confirm_telegram_opt_in: StrictBool = False


class Preferences(Contract):
    revision: int = 0
    settings: NotificationSettings = DEFAULT_SETTINGS
    updated_at: AwareDatetime | None = None
    telegram_consented_at: AwareDatetime | None = None


class Candidate(Contract):
    event_id: UUID
    category: Category
    subject_id: UUID
    equivalence_id: UUID
    occurred_at: AwareDatetime

    @field_validator("occurred_at")
    @classmethod
    def utc_occurrence(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class Suppressed(Contract):
    status: Literal["suppressed"] = "suppressed"
    reason: Literal["category_disabled", "channels_disabled"]


class Grouped(Contract):
    status: Literal["grouped"] = "grouped"
    planned_event_id: UUID


class Scheduled(Contract):
    status: Literal["scheduled"] = "scheduled"
    channels: tuple[NotificationChannel, ...]
    available_at: AwareDatetime
    digest_id: UUID | None
    telegram_link_required: bool


Outcome = Annotated[Suppressed | Grouped | Scheduled, Field(discriminator="status")]


class Plan(Contract):
    candidate: Candidate
    preferences_revision: int
    recorded_at: AwareDatetime
    correlation_id: UUID
    outcome: Outcome


class EffectivePlan(Contract):
    plan: Plan
    current_revision: int
    channels: tuple[NotificationChannel, ...]
    available_at: AwareDatetime | None
    telegram_link_required: bool


class NotificationWriter(Protocol):
    def preferences(self) -> Preferences | None: ...

    def save_preferences(self, preferences: Preferences) -> None: ...

    def notification_plan(self, event_id: UUID) -> Plan | None: ...

    def find_equivalent(self, candidate: Candidate, window: timedelta) -> UUID | None: ...

    def insert_notification_plan(self, plan: Plan) -> None: ...


class NotificationRegistry(Protocol):
    def write(self, actor: Actor) -> AbstractContextManager[NotificationWriter]: ...


class Notifications:
    def __init__(self, registry: NotificationRegistry, now: Callable[[], datetime]) -> None:
        self._registry = registry
        self._now = now

    def preferences(self, actor: Actor) -> Preferences:
        if "notifications:preferences:read" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            return writer.preferences() or Preferences()

    def update(self, actor: Actor, command: UpdatePreferences) -> Preferences:
        if "notifications:preferences:write" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            current = writer.preferences() or Preferences()
            if current.settings == command.settings:
                return current
            if command.expected_revision != current.revision:
                raise PreferencesConflict
            enabled = command.settings.channels.telegram
            prior = current.settings.channels.telegram
            if enabled and not prior and not command.confirm_telegram_opt_in:
                raise TelegramConsentRequired
            now = self._now()
            consent = (current.telegram_consented_at if prior else now) if enabled else None
            result = Preferences(
                revision=current.revision + 1,
                settings=command.settings,
                updated_at=now,
                telegram_consented_at=consent,
            )
            writer.save_preferences(result)
            return result

    def plan(self, actor: Actor, candidate: Candidate, correlation_id: UUID) -> tuple[Plan, bool]:
        if "notifications:plans:write" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            prior = writer.notification_plan(candidate.event_id)
            if prior is not None:
                if prior.candidate != candidate:
                    raise EventReplayConflict
                return prior, True

            preferences = writer.preferences() or Preferences()
            now = self._now()
            settings = preferences.settings
            outcome: Suppressed | Grouped | Scheduled
            channels = settings.channels.enabled()
            if not settings.categories.enabled(candidate.category):
                outcome = Suppressed(reason="category_disabled")
            elif not channels:
                outcome = Suppressed(reason="channels_disabled")
            else:
                existing = writer.find_equivalent(candidate, DEDUP_WINDOW)
                if existing is not None:
                    outcome = Grouped(planned_event_id=existing)
                else:
                    due = schedule(now, settings)
                    digest_id = (
                        uuid5(
                            NAMESPACE_URL,
                            f"urn:careeros:digest:{actor.tenant_id}:{actor.account_id}"
                            f":{due.isoformat()}",
                        )
                        if isinstance(settings.digest, Daily)
                        else None
                    )
                    outcome = Scheduled(
                        channels=channels,
                        available_at=due,
                        digest_id=digest_id,
                        telegram_link_required="telegram" in channels,
                    )

            plan = Plan(
                candidate=candidate,
                preferences_revision=preferences.revision,
                recorded_at=now,
                correlation_id=correlation_id,
                outcome=outcome,
            )
            writer.insert_notification_plan(plan)
            return plan, False

    def effective(self, actor: Actor, event_id: UUID) -> EffectivePlan:
        if "notifications:plans:read" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            plan = writer.notification_plan(event_id)
            if plan is None:
                raise NotFound
            current = writer.preferences() or Preferences()
            settings = current.settings
            channels: tuple[NotificationChannel, ...] = ()
            available_at: datetime | None = None
            outcome = plan.outcome
            if isinstance(outcome, Scheduled) and settings.categories.enabled(
                plan.candidate.category
            ):
                enabled = settings.channels.enabled()
                consent = current.telegram_consented_at
                telegram_allowed = consent is not None and consent <= plan.recorded_at
                channels = tuple(
                    channel
                    for channel in outcome.channels
                    if channel in enabled and (channel != "telegram" or telegram_allowed)
                )
                if channels:
                    check = max(outcome.available_at, self._now())
                    allowed = next_allowed(check, settings)
                    available_at = allowed if allowed > check else outcome.available_at
            return EffectivePlan(
                plan=plan,
                current_revision=current.revision,
                channels=channels,
                available_at=available_at,
                telegram_link_required="telegram" in channels,
            )
