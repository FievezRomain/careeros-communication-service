from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import blake2b
from uuid import UUID

from sqlalchemy import Connection, Engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import ColumnElement

from careeros_communication.adapters.postgresql.migrations.runner import message_versions
from careeros_communication.application.drafts import (
    Actor,
    DependencyUnavailable,
    Operation,
    Preview,
    StoredVersion,
)


class OwnerDrafts:
    def __init__(self, connection: Connection, actor: Actor) -> None:
        self._connection = connection
        self._owner = {"tenant_id": actor.tenant_id, "account_id": actor.account_id}
        self._scope = (
            message_versions.c.tenant_id == actor.tenant_id,
            message_versions.c.account_id == actor.account_id,
        )

    def _find(self, *conditions: ColumnElement[bool]) -> StoredVersion | None:
        statement = select(message_versions.c.payload).where(*self._scope, *conditions)
        payload = self._connection.execute(statement).scalar_one_or_none()
        return StoredVersion.model_validate_json(payload) if payload is not None else None

    def get(self, draft_id: UUID, version: int) -> Preview | None:
        record = self._find(
            message_versions.c.draft_id == draft_id,
            message_versions.c.version == version,
        )
        return record.preview if record is not None else None

    def by_key(self, operation: Operation, key: str) -> StoredVersion | None:
        return self._find(
            message_versions.c.operation == operation,
            message_versions.c.idempotency_key == key,
        )

    def latest_version(self, draft_id: UUID) -> int | None:
        statement = (
            select(message_versions.c.version)
            .where(*self._scope, message_versions.c.draft_id == draft_id)
            .order_by(message_versions.c.version.desc())
            .limit(1)
        )
        number: int | None = self._connection.execute(statement).scalar_one_or_none()
        return number

    def insert(self, record: StoredVersion, operation: Operation, key: str) -> None:
        self._connection.execute(
            message_versions.insert().values(
                **self._owner,
                draft_id=record.preview.draft_id,
                version=record.preview.version,
                operation=operation,
                idempotency_key=key,
                payload=record.model_dump_json(by_alias=True),
            )
        )


class SqlDrafts:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def get(self, actor: Actor, draft_id: UUID, version: int) -> Preview | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).get(draft_id, version)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    @contextmanager
    def write(self, actor: Actor) -> Iterator[OwnerDrafts]:
        try:
            with self._engine.begin() as connection:
                if connection.dialect.name == "postgresql":
                    scope = blake2b(
                        actor.tenant_id.bytes + actor.account_id.bytes,
                        digest_size=8,
                        person=b"communication",
                    ).digest()
                    connection.execute(
                        select(
                            func.pg_advisory_xact_lock(int.from_bytes(scope, "big", signed=True))
                        )
                    )
                else:
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                yield OwnerDrafts(connection, actor)
        except SQLAlchemyError:
            raise DependencyUnavailable from None
