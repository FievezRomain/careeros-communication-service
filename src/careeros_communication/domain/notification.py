from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, StrictBool, field_validator, model_validator

from careeros_communication.domain.message import Contract

Category = Literal["relevant_opportunities", "application_updates", "follow_ups"]
NotificationChannel = Literal["in_app", "telegram"]
WallTime = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]


class Categories(Contract):
    relevant_opportunities: StrictBool
    application_updates: StrictBool
    follow_ups: StrictBool

    def enabled(self, category: Category) -> bool:
        match category:
            case "relevant_opportunities":
                return self.relevant_opportunities
            case "application_updates":
                return self.application_updates
            case "follow_ups":
                return self.follow_ups


class Channels(Contract):
    in_app: StrictBool
    telegram: StrictBool

    def enabled(self) -> tuple[NotificationChannel, ...]:
        channels: list[NotificationChannel] = []
        if self.in_app:
            channels.append("in_app")
        if self.telegram:
            channels.append("telegram")
        return tuple(channels)


class QuietHours(Contract):
    start: WallTime
    end: WallTime

    @model_validator(mode="after")
    def nonempty_window(self) -> QuietHours:
        if self.start == self.end:
            raise ValueError("quiet hours require distinct local times")
        return self


class Immediate(Contract):
    mode: Literal["immediate"] = "immediate"


class Daily(Contract):
    mode: Literal["daily"]
    at: WallTime


class NotificationSettings(Contract):
    categories: Categories
    channels: Channels
    timezone: Annotated[str, Field(min_length=1, max_length=100)]
    quiet_hours: QuietHours | None
    digest: Annotated[Immediate | Daily, Field(discriminator="mode")]

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("use an IANA time zone") from None
        return value


DEFAULT_SETTINGS = NotificationSettings(
    categories=Categories(relevant_opportunities=True, application_updates=True, follow_ups=True),
    channels=Channels(in_app=True, telegram=False),
    timezone="UTC",
    quiet_hours=None,
    digest=Immediate(),
)


def _local_instant(local: datetime, zone: ZoneInfo) -> datetime:
    # Skip nonexistent local minutes and choose the later instant in a repeated minute.
    while True:
        candidates = [local.replace(tzinfo=zone, fold=fold).astimezone(UTC) for fold in (0, 1)]
        valid = [
            candidate
            for candidate in candidates
            if candidate.astimezone(zone).replace(tzinfo=None) == local
        ]
        if valid:
            return max(valid)
        local += timedelta(minutes=1)


def next_allowed(at: datetime, settings: NotificationSettings) -> datetime:
    quiet = settings.quiet_hours
    if quiet is None:
        return at
    zone = ZoneInfo(settings.timezone)
    local = at.astimezone(zone)
    start = time.fromisoformat(quiet.start)
    end = time.fromisoformat(quiet.end)
    wall = local.time()
    if start < end:
        if not start <= wall < end:
            return at
    elif end <= wall < start:
        return at
    day = local.date() + timedelta(days=int(start > end and wall >= start))
    return _local_instant(datetime.combine(day, end), zone)


def schedule(at: datetime, settings: NotificationSettings) -> datetime:
    if isinstance(settings.digest, Immediate):
        return next_allowed(at, settings)
    zone = ZoneInfo(settings.timezone)
    wall = time.fromisoformat(settings.digest.at)
    local = datetime.combine(at.astimezone(zone).date() - timedelta(days=1), wall)
    while True:
        available = next_allowed(_local_instant(local, zone), settings)
        if available >= at:
            return available
        local += timedelta(days=1)
