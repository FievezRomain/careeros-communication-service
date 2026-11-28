import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from uuid import UUID

import pytest
from sqlalchemy import URL, Engine, create_engine, inspect
from sqlalchemy.engine import make_url

from careeros_communication.adapters.postgresql.migrations.runner import (
    SqlMigrations,
    message_versions,
)
from careeros_communication.adapters.postgresql.store import SqlDrafts
from careeros_communication.application.drafts import (
    Actor,
    CreateDraft,
    Drafts,
    ReviseDraft,
    VersionConflict,
)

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


def test_owned_migration_is_repeatable_and_reversible(engine: Engine) -> None:
    migrations = SqlMigrations(engine)
    assert not migrations.verify()
    migrations.apply_pending()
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
