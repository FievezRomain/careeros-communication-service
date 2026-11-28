import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine

from careeros_communication.adapters.http import create_app
from careeros_communication.adapters.postgresql.migrations.runner import SqlMigrations
from careeros_communication.adapters.postgresql.store import SqlDrafts
from careeros_communication.application.drafts import Actor, Drafts
from careeros_communication.application.startup import StartCommunication

PATH = "/v1/message-drafts"
KEY = "synthetic-message-001"
CORRELATION = str(UUID(int=99))
MESSAGE = {
    "channel": "telegram",
    "recipients": [{"reference": "recipient-a", "displayName": "Example recipient"}],
    "body": "  Synthetic follow-up.\nSecond line.  ",
}


def headers(subject: str = "owner", key: str = KEY) -> dict[str, str]:
    return {
        "Authorization": f"Bearer synthetic-{subject}",
        "Idempotency-Key": key,
        "X-Correlation-ID": CORRELATION,
    }


class Identity:
    def verify(self, token: str) -> Actor:
        subject = token.removeprefix("synthetic-")
        if subject not in {"owner", "account", "tenant", "reader"}:
            raise ValueError("invalid synthetic credential")
        scopes = {"messages:drafts:read"}
        if subject != "reader":
            scopes.add("messages:drafts:write")
        return Actor(
            account_id=UUID(int=2 if subject == "account" else 1),
            tenant_id=UUID(int=2 if subject == "tenant" else 1),
            scopes=frozenset(scopes),
        )


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    engine = create_engine(URL.create("sqlite", database=str(tmp_path / "fixture.db")))
    app = create_app(
        Drafts(SqlDrafts(engine), lambda: datetime(2026, 11, 28, tzinfo=UTC)),
        StartCommunication(SqlMigrations(engine)),
        Identity(),
        engine.dispose,
    )
    with TestClient(app) as api:
        yield api


def test_owned_preview_is_an_exact_immutable_version(client: TestClient) -> None:
    assert client.get("/readyz").json() == {"status": "ready"}
    created = client.post(PATH, headers=headers(), json={"message": MESSAGE})
    assert created.status_code == 201
    first = created.json()
    assert first["version"] == 1 and first["state"] == "draft"
    assert first["createdAt"] == "2026-11-28T00:00:00Z"
    assert first["message"] == MESSAGE
    location = f"{PATH}/{first['draftId']}/versions/1/preview"
    assert created.headers["Location"] == location
    assert client.get(location, headers=headers()).json() == first
    assert created.headers["Cache-Control"] == "no-store"

    update = {"baseVersion": 1, "message": {**MESSAGE, "channel": "in_app"}}
    versions = f"{PATH}/{first['draftId']}/versions"
    revised = client.post(versions, headers=headers(key=KEY), json=update)
    assert revised.status_code == 201
    assert revised.json()["version"] == 2
    assert revised.json()["contentSha256"] != first["contentSha256"]
    assert client.get(location, headers=headers()).json() == first

    replay = client.post(versions, headers=headers(key=KEY), json=update)
    assert replay.headers["Idempotency-Replayed"] == "true" and replay.json() == revised.json()
    stale = client.post(versions, headers=headers(key=KEY + "-2"), json=update)
    assert stale.status_code == 409 and stale.json()["code"] == "DRAFT_VERSION_CONFLICT"


def test_scope_and_privacy_of_previews(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="careeros.communication"):
        result = client.post(PATH, headers=headers(), json={"message": MESSAGE})
        assert result.status_code == 201
        location = result.headers["Location"]
        base = f"{PATH}/{result.json()['draftId']}"
        for subject in ("account", "tenant"):
            assert client.get(location, headers=headers(subject)).status_code == 404
            assert (
                client.post(
                    f"{base}/versions",
                    headers=headers(subject),
                    json={"message": MESSAGE, "baseVersion": 1},
                ).status_code
                == 404
            )
        assert client.get(location).status_code == 401
        assert client.get(location, headers=headers("reader")).status_code == 200
        assert (
            client.post(PATH, headers=headers("reader"), json={"message": MESSAGE}).status_code
            == 403
        )
        assert (
            client.post(
                PATH, headers=headers(), json={"message": MESSAGE, "send": True}
            ).status_code
            == 422
        )
        assert client.get(location.replace("/1/", "/0/"), headers=headers()).status_code == 400
    entries = [
        json.loads(item.getMessage())
        for item in caplog.records
        if item.name == "careeros.communication"
    ]
    assert {
        "service": "communication-service",
        "correlationId": CORRELATION,
        "status": 201,
    } in entries
    for sensitive in ("Synthetic follow-up.", "recipient-a", "synthetic-owner", KEY):
        assert sensitive not in caplog.text


def test_startup_rejects_unverified_schema() -> None:
    class Unverified:
        def apply_pending(self) -> None:
            pass

        def verify(self) -> bool:
            return False

    engine = create_engine("sqlite://")
    app = create_app(
        Drafts(SqlDrafts(engine), lambda: datetime.now(UTC)),
        StartCommunication(Unverified()),
        Identity(),
        engine.dispose,
    )
    with pytest.raises(RuntimeError, match="communication schema is incomplete"), TestClient(app):
        pytest.fail("the service started before verifying migrations")
