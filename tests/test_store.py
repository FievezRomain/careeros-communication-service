import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from uuid import UUID

import pytest
from pydantic import SecretStr
from sqlalchemy import URL, Engine, create_engine, inspect
from sqlalchemy.engine import make_url

from careeros_communication.adapters.in_app import InAppDelivery
from careeros_communication.adapters.postgresql.migrations.runner import (
    SqlMigrations,
    message_versions,
)
from careeros_communication.adapters.postgresql.store import SqlDrafts
from careeros_communication.application.delivery import (
    ApproveMessage,
    Arrived,
    Deliveries,
    DeliverMessage,
    DeliveryReceipt,
    Outcome,
)
from careeros_communication.application.drafts import (
    Actor,
    CreateDraft,
    Drafts,
    NotFound,
    Preview,
    ReviseDraft,
    StoredVersion,
    VersionConflict,
)
from careeros_communication.application.notifications import (
    Candidate,
    Grouped,
    Notifications,
    Plan,
    Scheduled,
)
from careeros_communication.application.telegram import BotStart, ConfirmLink, TelegramLinks

OWNER = Actor(
    tenant_id=UUID(int=1),
    account_id=UUID(int=2),
    scopes=frozenset({"messages:drafts:read", "messages:drafts:write"}),
)
MESSAGE = {
    "channel": "in_app",
    "recipients": [{"reference": "recipient-a", "displayName": "Example recipient"}],
    "body": "Initial draft.",
}


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    configured = os.environ.get("TEST_COMMUNICATION_DATABASE_URL")
    url = (
        make_url(configured)
        if configured
        else URL.create("sqlite", database=str(tmp_path / "communication.db"))
    )
    if configured and (url.database is None or not url.database.endswith("_test")):
        pytest.fail("the persistent fixture requires an isolated _test database")
    value = create_engine(url, hide_parameters=True)
    migrations = SqlMigrations(value)
    try:
        migrations.downgrade()
        yield value
    finally:
        migrations.downgrade()
        value.dispose()


def test_notification_rollback_keeps_preferences_and_delivery(engine: Engine) -> None:
    migrations = SqlMigrations(engine)
    migrations.apply_pending()
    migrations.downgrade(to_preferences=True)
    tables = inspect(engine)
    assert tables.has_table("notification_preferences")
    assert tables.has_table("notification_plans")
    assert tables.has_table("message_deliveries")
    assert not tables.has_table("telegram_links")
    assert not tables.has_table("notification_history")
    assert not migrations.verify()
    migrations.apply_pending()
    assert migrations.verify()


def test_only_one_account_can_consume_the_same_bot_challenge(engine: Engine) -> None:
    SqlMigrations(engine).apply_pending()
    instant = datetime(2026, 11, 29, 22, 30, tzinfo=UTC)
    links = TelegramLinks(
        SqlDrafts(engine), lambda: instant, SecretStr("synthetic-signing-material")
    )
    bot = Actor(
        tenant_id=UUID(int=1),
        account_id=UUID(int=90),
        scopes=frozenset({"notifications:telegram:bot"}),
    )
    chat = 8123456
    challenge, _ = links.start(
        bot, BotStart(update_id=1, chat_id=chat, sender_id=chat, chat_type="private")
    )
    barrier = Barrier(2, timeout=10)

    def confirm(number: int) -> bool:
        actor = Actor(
            tenant_id=UUID(int=number),
            account_id=UUID(int=number),
            scopes=frozenset({"notifications:telegram:write"}),
        )
        barrier.wait()
        try:
            return links.confirm(actor, ConfirmLink(code=challenge.code, confirmed=True)).linked
        except NotFound:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm, (2, 3))) == [False, True]


def test_owned_migration_is_repeatable_and_reversible(engine: Engine) -> None:
    migrations = SqlMigrations(engine)
    assert not migrations.verify()
    migrations.apply_pending()
    migrations.apply_pending()
    assert migrations.verify()
    migrations.downgrade(to_history=True)
    assert inspect(engine).has_table("notification_history")
    assert not inspect(engine).has_table("notification_delivery_attempts")
    assert not migrations.verify()
    migrations.apply_pending()
    assert migrations.verify()
    migrations.downgrade()
    assert not inspect(engine).has_table(message_versions.name)
    assert not migrations.verify()
    migrations.apply_pending()
    assert migrations.verify()


def test_concurrent_edit_replays_a_single_immutable_version(engine: Engine) -> None:
    SqlMigrations(engine).apply_pending()
    drafts = Drafts(SqlDrafts(engine), lambda: datetime.now(UTC))
    first, _ = drafts.create(
        OWNER, CreateDraft.model_validate({"message": MESSAGE}), "initial-draft-0001"
    )
    updated = ReviseDraft.model_validate(
        {"baseVersion": 1, "message": {**MESSAGE, "body": "Revised."}}
    )
    barrier = Barrier(2, timeout=10)

    def revise(_: int) -> tuple[int, bool]:
        barrier.wait()
        version, replay = drafts.revise(OWNER, first.draft_id, updated, "revision-draft-0001")
        return version.version, replay

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(revise, [1, 2])) == {(2, False), (2, True)}
    assert drafts.preview(OWNER, first.draft_id, 1) == first
    with pytest.raises(VersionConflict):
        drafts.revise(OWNER, first.draft_id, updated, "another-edit-0001")


def test_delivery_migration_keeps_existing_draft_on_rollback(engine: Engine) -> None:
    migrations = SqlMigrations(engine)
    migrations.apply_pending()
    drafts = Drafts(SqlDrafts(engine), lambda: datetime.now(UTC))
    created, _ = drafts.create(
        OWNER, CreateDraft.model_validate({"message": MESSAGE}), "existing-draft-0001"
    )
    migrations.downgrade(to_delivery=True)
    assert inspect(engine).has_table("message_deliveries")
    assert not inspect(engine).has_table("notification_preferences")
    assert not migrations.verify()
    assert drafts.preview(OWNER, created.draft_id, 1) == created
    migrations.apply_pending()
    assert migrations.verify()
    migrations.downgrade(to_drafts=True)
    assert not inspect(engine).has_table("message_deliveries")
    assert not migrations.verify()
    assert drafts.preview(OWNER, created.draft_id, 1) == created
    migrations.apply_pending()
    assert migrations.verify()


def test_equivalent_notifications_are_grouped_even_under_concurrency(engine: Engine) -> None:
    SqlMigrations(engine).apply_pending()
    instant = datetime(2026, 11, 29, 22, 30, tzinfo=UTC)
    notifications = Notifications(SqlDrafts(engine), lambda: instant)
    actor = OWNER.model_copy(update={"scopes": OWNER.scopes | {"notifications:plans:write"}})
    barrier = Barrier(2, timeout=10)

    def plan(number: int) -> Plan:
        candidate = Candidate(
            event_id=UUID(int=number),
            category="relevant_opportunities",
            subject_id=UUID(int=40),
            equivalence_id=UUID(int=41),
            occurred_at=instant,
        )
        barrier.wait()
        return notifications.plan(actor, candidate, UUID(int=number + 100))[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(plan, (50, 51)))
    scheduled = next(item for item in results if isinstance(item.outcome, Scheduled))
    grouped = next(item.outcome for item in results if isinstance(item.outcome, Grouped))
    assert grouped.planned_event_id == scheduled.candidate.event_id


def test_concurrent_confirmations_share_one_inbox_message(engine: Engine) -> None:
    SqlMigrations(engine).apply_pending()
    registry = SqlDrafts(engine)
    actor = OWNER.model_copy(
        update={"scopes": OWNER.scopes | {"messages:drafts:approve", "messages:drafts:deliver"}}
    )
    instant = datetime.now(UTC)

    def now() -> datetime:
        return instant

    calls: list[UUID] = []

    class CountingAdapter(InAppDelivery):
        def deliver(self, actor: Actor, preview: Preview) -> Outcome:
            calls.append(preview.draft_id)
            return super().deliver(actor, preview)

    deliveries = Deliveries(registry, CountingAdapter(), now)
    message = {
        **MESSAGE,
        "recipients": [{"reference": str(actor.account_id), "displayName": "Synthetic"}],
    }
    preview, _ = Drafts(registry, now).create(
        actor,
        CreateDraft.model_validate({"message": message}),
        "delivery-draft-0001",
    )
    approval, _ = deliveries.approve(
        actor,
        preview.draft_id,
        1,
        ApproveMessage.model_validate({"approved": True, "contentSha256": preview.content_sha256}),
        "delivery-approve-0001",
        UUID(int=51),
    )
    command = DeliverMessage.model_validate(
        {"confirmed": True, "approvalId": str(approval.approval_id)}
    )
    barrier = Barrier(2, timeout=10)

    def deliver(number: int) -> tuple[DeliveryReceipt, bool]:
        barrier.wait()
        return deliveries.deliver(
            actor, preview.draft_id, 1, command, "delivery-replay-0001", UUID(int=number)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(deliver, [100, 101])
    assert first[0] == second[0] and {first[1], second[1]} == {False, True}
    assert calls == [preview.draft_id]
    result = first[0].outcome
    assert isinstance(result, Arrived)
    assert deliveries.inbox(actor, result.in_app_message_id).message == preview.message
    exported = deliveries.export_versions(actor, None, 1)
    assert len(exported.items) == 1
    assert exported.items[0].preview == preview
    assert exported.items[0].approval == approval
    assert exported.items[0].delivery == first[0]
    assert exported.next_after is None

    for scope in ("tenant_id", "account_id"):
        outsider = actor.model_copy(update={scope: UUID(int=99)})
        with registry.write(outsider) as writer:
            writer.insert(
                StoredVersion(preview=preview, fingerprint=preview.content_sha256),
                "create",
                "foreign-draft-0001",
            )
        unrelated = deliveries.export_versions(outsider, None, 1)
        assert len(unrelated.items) == 1
        assert unrelated.items[0].preview == preview
        assert unrelated.items[0].approval is None
        assert unrelated.items[0].delivery is None
