from datetime import UTC, datetime

import pytest

from careeros_communication.domain.notification import (
    DEFAULT_SETTINGS,
    Daily,
    NotificationSettings,
    QuietHours,
    next_allowed,
    schedule,
)


def settings(start: str, end: str) -> NotificationSettings:
    return DEFAULT_SETTINGS.model_copy(
        update={"timezone": "Europe/Paris", "quiet_hours": QuietHours(start=start, end=end)}
    )


@pytest.mark.parametrize(
    ("observed", "end", "expected"),
    [
        (datetime(2026, 3, 29, 0, 45, tzinfo=UTC), "02:30", datetime(2026, 3, 29, 1, tzinfo=UTC)),
        (
            datetime(2026, 10, 25, 0, 15, tzinfo=UTC),
            "02:30",
            datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
        ),
    ],
)
def test_quiet_hours_are_resolved_across_clock_changes(
    observed: datetime, end: str, expected: datetime
) -> None:
    assert next_allowed(observed, settings("22:00", end)) == expected


def test_digest_can_join_a_previous_days_slot_deferred_past_midnight() -> None:
    configured = settings("22:00", "07:00").model_copy(
        update={"digest": Daily(mode="daily", at="23:00")}
    )
    assert schedule(datetime(2026, 11, 30, 5, tzinfo=UTC), configured) == datetime(
        2026, 11, 30, 6, tzinfo=UTC
    )


def test_daily_digest_uses_the_first_allowed_time_after_the_local_slot() -> None:
    configured = settings("22:00", "07:00").model_copy(
        update={"digest": Daily(mode="daily", at="06:30")}
    )
    assert schedule(datetime(2026, 11, 29, 22, 30, tzinfo=UTC), configured) == datetime(
        2026, 11, 30, 6, tzinfo=UTC
    )
