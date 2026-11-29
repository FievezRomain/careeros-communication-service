from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from hashlib import blake2b
from uuid import UUID

from sqlalchemy import Connection, Engine, Table, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import ColumnElement

from careeros_communication.adapters.postgresql.migrations.runner import (
    message_approvals,
    message_deliveries,
    message_versions,
    notification_plans,
    notification_preferences,
)
from careeros_communication.application.delivery import Approval, Arrived, DeliveryReceipt
from careeros_communication.application.drafts import (
    Actor,
    DependencyUnavailable,
    Operation,
    Preview,
    StoredVersion,
)
from careeros_communication.application.notifications import Candidate, Plan, Preferences, Scheduled
from careeros_communication.domain.message import Contract


class OwnerDrafts:
    def __init__(self, connection: Connection, actor: Actor) -> None:
        self._connection = connection
        self._owner = {"tenant_id": actor.tenant_id, "account_id": actor.account_id}
        self._scope = (
            message_versions.c.tenant_id == actor.tenant_id,
            message_versions.c.account_id == actor.account_id,
        )

    def _find(self, *conditions: ColumnElement[bool]) -> StoredVersion | None:
        return self._payload(message_versions, StoredVersion, *conditions)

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

    def _payload[T: Contract](
        self, table: Table, model: type[T], *conditions: ColumnElement[bool]
    ) -> T | None:
        statement = select(table.c.payload).where(
            table.c.tenant_id == self._owner["tenant_id"],
            table.c.account_id == self._owner["account_id"],
            *conditions,
        )
        row = self._connection.execute(statement).scalar_one_or_none()
        return model.model_validate_json(row) if row is not None else None

    def approval(self, draft_id: UUID, version: int) -> Approval | None:
        return self._payload(
            message_approvals,
            Approval,
            message_approvals.c.draft_id == draft_id,
            message_approvals.c.version == version,
        )

    def approval_by_key(self, key: str) -> Approval | None:
        return self._payload(
            message_approvals, Approval, message_approvals.c.idempotency_key == key
        )

    def insert_approval(self, approval: Approval, key: str) -> None:
        self._connection.execute(
            message_approvals.insert().values(
                **self._owner,
                draft_id=approval.draft_id,
                version=approval.version,
                idempotency_key=key,
                payload=approval.model_dump_json(by_alias=True),
            )
        )

    def delivery_for(self, draft_id: UUID, version: int) -> DeliveryReceipt | None:
        return self._payload(
            message_deliveries,
            DeliveryReceipt,
            message_deliveries.c.draft_id == draft_id,
            message_deliveries.c.version == version,
        )

    def delivery_by_key(self, key: str) -> DeliveryReceipt | None:
        return self._payload(
            message_deliveries, DeliveryReceipt, message_deliveries.c.idempotency_key == key
        )

    def receipt(self, delivery_id: UUID) -> DeliveryReceipt | None:
        return self._payload(
            message_deliveries, DeliveryReceipt, message_deliveries.c.delivery_id == delivery_id
        )

    def inbox(self, message_id: UUID) -> DeliveryReceipt | None:
        return self._payload(
            message_deliveries,
            DeliveryReceipt,
            message_deliveries.c.in_app_message_id == message_id,
        )

    def insert_delivery(self, receipt: DeliveryReceipt, key: str) -> None:
        message_id = (
            receipt.outcome.in_app_message_id if isinstance(receipt.outcome, Arrived) else None
        )
        self._connection.execute(
            message_deliveries.insert().values(
                **self._owner,
                delivery_id=receipt.delivery_id,
                draft_id=receipt.draft_id,
                version=receipt.version,
                in_app_message_id=message_id,
                idempotency_key=key,
                payload=receipt.model_dump_json(by_alias=True),
            )
        )

    def preferences(self) -> Preferences | None:
        return self._payload(notification_preferences, Preferences)

    def save_preferences(self, preferences: Preferences) -> None:
        table = notification_preferences
        payload = preferences.model_dump_json(by_alias=True)
        updated = self._connection.execute(
            table.update()
            .where(
                table.c.tenant_id == self._owner["tenant_id"],
                table.c.account_id == self._owner["account_id"],
            )
            .values(payload=payload)
        )
        if updated.rowcount == 0:
            self._connection.execute(table.insert().values(**self._owner, payload=payload))

    def notification_plan(self, event_id: UUID) -> Plan | None:
        return self._payload(notification_plans, Plan, notification_plans.c.event_id == event_id)

    def find_equivalent(self, candidate: Candidate, window: timedelta) -> UUID | None:
        c = notification_plans.c
        event_id: UUID | None = self._connection.scalar(
            select(c.event_id)
            .where(
                c.tenant_id == self._owner["tenant_id"],
                c.account_id == self._owner["account_id"],
                c.category == candidate.category,
                c.subject_id == candidate.subject_id,
                c.equivalence_id == candidate.equivalence_id,
                c.scheduled.is_(True),
                c.occurred_at.between(
                    candidate.occurred_at - window, candidate.occurred_at + window
                ),
            )
            .order_by(c.occurred_at, c.event_id)
            .limit(1)
        )
        return event_id

    def insert_notification_plan(self, plan: Plan) -> None:
        self._connection.execute(
            notification_plans.insert().values(
                **self._owner,
                **plan.candidate.model_dump(),
                scheduled=isinstance(plan.outcome, Scheduled),
                payload=plan.model_dump_json(by_alias=True),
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

    def get_approval(self, actor: Actor, draft_id: UUID, version: int) -> Approval | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).approval(draft_id, version)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    def get_delivery(self, actor: Actor, delivery_id: UUID) -> DeliveryReceipt | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).receipt(delivery_id)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    def get_inbox(self, actor: Actor, message_id: UUID) -> DeliveryReceipt | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).inbox(message_id)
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
