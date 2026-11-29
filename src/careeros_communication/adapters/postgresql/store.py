from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import blake2b
from typing import cast
from uuid import UUID

from sqlalchemy import Connection, Engine, Table, func, select, tuple_
from sqlalchemy.engine import ScalarResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import ColumnElement

from careeros_communication.adapters.postgresql.migrations.runner import (
    message_approvals,
    message_deliveries,
    message_versions,
    notification_delivery_attempts,
    notification_history,
    notification_plans,
    notification_preferences,
    notification_sync_offsets,
    telegram_link_challenges,
    telegram_links,
)
from careeros_communication.application.delivery import (
    Approval,
    Arrived,
    DeliveryReceipt,
    ExportedMessageVersion,
    InvalidMessageExportCursor,
    MessageExportCursor,
)
from careeros_communication.application.drafts import (
    Actor,
    DependencyUnavailable,
    Operation,
    Preview,
    StoredVersion,
)
from careeros_communication.application.notification_attempts import DeliveryAttempt
from careeros_communication.application.notification_sync import HistoryRecord
from careeros_communication.application.notifications import Candidate, Plan, Preferences, Scheduled
from careeros_communication.application.telegram import Challenge, TelegramLink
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

    def list_owned_versions(
        self, after: MessageExportCursor | None, limit: int
    ) -> tuple[ExportedMessageVersion, ...]:
        versions = message_versions.c
        joined = message_versions.outerjoin(message_approvals).outerjoin(message_deliveries)
        statement = (
            select(
                cast("ColumnElement[str]", versions.payload),
                cast("ColumnElement[str | None]", message_approvals.c.payload),
                cast("ColumnElement[str | None]", message_deliveries.c.payload),
            )
            .select_from(joined)
            .where(*self._scope)
            .order_by(versions.draft_id, versions.version)
            .limit(limit)
        )
        if after is not None:
            if self.get(after.draft_id, after.version) is None:
                raise InvalidMessageExportCursor
            statement = statement.where(
                tuple_(versions.draft_id, versions.version) > tuple_(after.draft_id, after.version)
            )

        return tuple(
            ExportedMessageVersion(
                preview=StoredVersion.model_validate_json(payload).preview,
                approval=Approval.model_validate_json(approval) if approval is not None else None,
                delivery=DeliveryReceipt.model_validate_json(delivery)
                if delivery is not None
                else None,
            )
            for payload, approval, delivery in self._connection.execute(statement)
        )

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

    def _challenge(self, condition: ColumnElement[bool]) -> Challenge | None:
        c = telegram_link_challenges.c
        statement = (
            select(c.update_id, c.code_sha256, c.chat_id, c.expires_at, c.consumed)
            .where(condition)
            .with_for_update()
        )
        row = self._connection.execute(statement).mappings().one_or_none()
        if row is None:
            return None
        values = dict(row)
        expires = values["expires_at"]
        if isinstance(expires, datetime) and expires.tzinfo is None:
            values["expires_at"] = expires.replace(tzinfo=UTC)
        return Challenge.model_validate(values)

    def challenge_by_update(self, update_id: int) -> Challenge | None:
        c = telegram_link_challenges.c
        return self._challenge(
            (c.tenant_id == self._owner["tenant_id"])
            & (c.account_id == self._owner["account_id"])
            & (c.update_id == update_id)
        )

    def challenge_by_digest(self, code_sha256: str) -> Challenge | None:
        return self._challenge(telegram_link_challenges.c.code_sha256 == code_sha256)

    def insert_challenge(self, challenge: Challenge) -> None:
        self._connection.execute(
            telegram_link_challenges.insert().values(**self._owner, **challenge.model_dump())
        )

    def redact_expired_chats(self, now: datetime) -> None:
        table = telegram_link_challenges
        self._connection.execute(
            table.update()
            .where(table.c.expires_at <= now, table.c.chat_id.is_not(None))
            .values(chat_id=None)
        )

    def consume_challenge(self, code_sha256: str) -> None:
        table = telegram_link_challenges
        self._connection.execute(
            table.update()
            .where(table.c.code_sha256 == code_sha256)
            .values(consumed=True, chat_id=None)
        )

    def telegram_link(self) -> TelegramLink | None:
        return self._payload(telegram_links, TelegramLink)

    def lock_telegram_chat(self, chat_id: int) -> None:
        if self._connection.dialect.name == "postgresql":
            scope = blake2b(str(chat_id).encode("ascii"), digest_size=8, person=b"telegram-link")
            self._connection.execute(
                select(
                    func.pg_advisory_xact_lock(int.from_bytes(scope.digest(), "big", signed=True))
                )
            )

    def telegram_chat_exists(self, chat_id: int) -> bool:
        return (
            self._connection.scalar(
                select(telegram_links.c.chat_id).where(telegram_links.c.chat_id == chat_id)
            )
            is not None
        )

    def insert_telegram_link(self, link: TelegramLink) -> None:
        self._connection.execute(
            telegram_links.insert().values(
                **self._owner, chat_id=link.chat_id, payload=link.model_dump_json(by_alias=True)
            )
        )

    def delete_telegram_link(self) -> None:
        table = telegram_links
        self._connection.execute(
            table.delete().where(
                table.c.tenant_id == self._owner["tenant_id"],
                table.c.account_id == self._owner["account_id"],
            )
        )

    def recommendation_offset(self) -> int:
        c = notification_sync_offsets.c
        current: int | None = self._connection.scalar(
            select(c.next_offset).where(
                c.tenant_id == self._owner["tenant_id"], c.account_id == self._owner["account_id"]
            )
        )
        return current or 0

    def save_recommendation_offset(self, offset: int) -> None:
        table = notification_sync_offsets
        updated = self._connection.execute(
            table.update()
            .where(
                table.c.tenant_id == self._owner["tenant_id"],
                table.c.account_id == self._owner["account_id"],
            )
            .values(next_offset=offset)
        )
        if updated.rowcount == 0:
            self._connection.execute(table.insert().values(**self._owner, next_offset=offset))

    def history_item(self, notification_id: UUID) -> HistoryRecord | None:
        return self._payload(
            notification_history,
            HistoryRecord,
            notification_history.c.notification_id == notification_id,
        )

    def insert_history_item(self, item: HistoryRecord) -> None:
        self._connection.execute(
            notification_history.insert().values(
                **self._owner,
                notification_id=item.notification_id,
                available_at=item.available_at,
                request_id=item.delivery_request_id,
                payload=item.model_dump_json(by_alias=True),
            )
        )

    def _history(
        self, *conditions: ColumnElement[bool], limit: int | None = None
    ) -> tuple[HistoryRecord, ...]:
        c = notification_history.c
        statement = (
            select(c.payload)
            .where(
                c.tenant_id == self._owner["tenant_id"],
                c.account_id == self._owner["account_id"],
                *conditions,
            )
            .order_by(c.available_at.desc(), c.notification_id.desc())
            .limit(limit)
        )
        payloads: ScalarResult[str] = self._connection.scalars(statement)
        return tuple(HistoryRecord.model_validate_json(row) for row in payloads)

    def history_page(
        self, now: datetime, after: HistoryRecord | None, limit: int
    ) -> tuple[HistoryRecord, ...]:
        c = notification_history.c
        conditions = [c.available_at <= now]
        if after is not None:
            conditions.append(
                tuple_(c.available_at, c.notification_id)
                < tuple_(after.available_at, after.notification_id)
            )
        return self._history(*conditions, limit=limit)

    def delivery_group(self, request_id: UUID) -> tuple[HistoryRecord, ...]:
        return self._history(notification_history.c.request_id == request_id)

    def delivery_attempt(
        self, request_id: UUID, claim_id: UUID | None = None
    ) -> DeliveryAttempt | None:
        c = notification_delivery_attempts.c
        query = select(c.payload).where(
            c.tenant_id == self._owner["tenant_id"],
            c.account_id == self._owner["account_id"],
            c.request_id == request_id,
        )
        if claim_id is not None:
            query = query.where(c.claim_id == claim_id)
        payload = self._connection.scalar(query.order_by(c.attempt_number.desc()).limit(1))
        return DeliveryAttempt.model_validate_json(payload) if payload is not None else None

    def save_delivery_attempt(self, request_id: UUID, attempt: DeliveryAttempt) -> None:
        table = notification_delivery_attempts
        c = table.c
        payload = attempt.model_dump_json()
        if attempt.result is None:
            self._connection.execute(
                table.insert().values(
                    **self._owner,
                    request_id=request_id,
                    attempt_number=attempt.number,
                    claim_id=attempt.claim_id,
                    payload=payload,
                )
            )
        else:
            self._connection.execute(
                table.update()
                .where(
                    c.tenant_id == self._owner["tenant_id"],
                    c.account_id == self._owner["account_id"],
                    c.request_id == request_id,
                    c.claim_id == attempt.claim_id,
                )
                .values(payload=payload)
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

    def list_owned_versions(
        self, actor: Actor, after: MessageExportCursor | None, limit: int
    ) -> tuple[ExportedMessageVersion, ...]:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).list_owned_versions(after, limit)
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
