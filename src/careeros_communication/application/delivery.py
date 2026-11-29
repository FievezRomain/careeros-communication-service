from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import AfterValidator, AwareDatetime, ConfigDict, Field, StrictBool

from careeros_communication.application.drafts import (
    Actor,
    Denied,
    NotFound,
    Preview,
    ReplayConflict,
    Version,
    VersionConflict,
)
from careeros_communication.domain.message import Contract, Digest, Message


def _explicit(value: bool) -> bool:
    if not value:
        raise ValueError("explicit confirmation is required")
    return value


Confirmation = Annotated[StrictBool, AfterValidator(_explicit)]


class ApproveMessage(Contract):
    model_config = ConfigDict(validate_by_name=False)
    approved: Confirmation
    content_sha256: Digest


class DeliverMessage(Contract):
    model_config = ConfigDict(validate_by_name=False)
    confirmed: Confirmation
    approval_id: UUID


class Approval(Contract):
    approval_id: UUID
    draft_id: UUID
    version: Version
    content_sha256: Digest
    approved_by: UUID
    approved_at: AwareDatetime
    correlation_id: UUID


class Arrived(Contract):
    status: Literal["delivered"] = "delivered"
    in_app_message_id: UUID


class Failed(Contract):
    status: Literal["failed"] = "failed"
    failure_code: Literal["CHANNEL_UNAVAILABLE", "RECIPIENT_UNAVAILABLE"]
    retry_safe: Literal[False] = False


Outcome = Annotated[Arrived | Failed, Field(discriminator="status")]


class DeliveryReceipt(Contract):
    delivery_id: UUID
    draft_id: UUID
    version: Version
    approval_id: UUID
    content_sha256: Digest
    requested_by: UUID
    requested_at: AwareDatetime
    correlation_id: UUID
    outcome: Outcome


class MessageExportCursor(Contract):
    draft_id: UUID
    version: Version


class ExportedMessageVersion(Contract):
    preview: Preview
    approval: Approval | None
    delivery: DeliveryReceipt | None


class MessageExportPage(Contract):
    items: tuple[ExportedMessageVersion, ...]
    next_after: MessageExportCursor | None


class InboxMessage(Contract):
    message_id: UUID
    delivery_id: UUID
    draft_id: UUID
    version: Version
    delivered_at: AwareDatetime
    message: Message


class InvalidMessageExportCursor(Exception):
    pass


class ApprovalMismatch(Exception):
    pass


class ApprovalAlreadyRecorded(Exception):
    pass


class DeliveryAlreadyRecorded(Exception):
    pass


class DeliveryAdapter(Protocol):
    def deliver(self, actor: Actor, preview: Preview) -> Outcome: ...


class DeliveryWriter(Protocol):
    def get(self, draft_id: UUID, version: int) -> Preview | None: ...
    def latest_version(self, draft_id: UUID) -> int | None: ...
    def approval(self, draft_id: UUID, version: int) -> Approval | None: ...
    def approval_by_key(self, key: str) -> Approval | None: ...
    def insert_approval(self, approval: Approval, key: str) -> None: ...
    def delivery_for(self, draft_id: UUID, version: int) -> DeliveryReceipt | None: ...
    def delivery_by_key(self, key: str) -> DeliveryReceipt | None: ...
    def insert_delivery(self, receipt: DeliveryReceipt, key: str) -> None: ...


class DeliveryRegistry(Protocol):
    def get(self, actor: Actor, draft_id: UUID, version: int) -> Preview | None: ...
    def get_approval(self, actor: Actor, draft_id: UUID, version: int) -> Approval | None: ...
    def get_delivery(self, actor: Actor, delivery_id: UUID) -> DeliveryReceipt | None: ...
    def get_inbox(self, actor: Actor, message_id: UUID) -> DeliveryReceipt | None: ...

    def list_owned_versions(
        self, actor: Actor, after: MessageExportCursor | None, limit: int
    ) -> tuple[ExportedMessageVersion, ...]: ...
    def write(self, actor: Actor) -> AbstractContextManager[DeliveryWriter]: ...


def _current(writer: DeliveryWriter, draft_id: UUID, version: int) -> Preview:
    result = writer.get(draft_id, version)
    if result is None:
        raise NotFound
    if writer.latest_version(draft_id) != version:
        raise VersionConflict
    return result


def _can_read(actor: Actor) -> None:
    if "messages:drafts:read" not in actor.scopes:
        raise Denied


class Deliveries:
    def __init__(
        self, registry: DeliveryRegistry, adapter: DeliveryAdapter, now: Callable[[], datetime]
    ) -> None:
        self._registry = registry
        self._adapter = adapter
        self._now = now

    def approve(
        self,
        actor: Actor,
        draft_id: UUID,
        version: int,
        command: ApproveMessage,
        key: str,
        correlation_id: UUID,
    ) -> tuple[Approval, bool]:
        if "messages:drafts:approve" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            replay = writer.approval_by_key(key)
            if replay is not None:
                if (replay.draft_id, replay.version, replay.content_sha256) != (
                    draft_id,
                    version,
                    command.content_sha256,
                ):
                    raise ReplayConflict
                return replay, True

            preview = _current(writer, draft_id, version)
            if preview.content_sha256 != command.content_sha256:
                raise ApprovalMismatch
            if writer.approval(draft_id, version) is not None:
                raise ApprovalAlreadyRecorded
            approval = Approval(
                approval_id=uuid4(),
                draft_id=draft_id,
                version=version,
                content_sha256=preview.content_sha256,
                approved_by=actor.account_id,
                approved_at=self._now(),
                correlation_id=correlation_id,
            )
            writer.insert_approval(approval, key)
        return approval, False

    def deliver(
        self,
        actor: Actor,
        draft_id: UUID,
        version: int,
        command: DeliverMessage,
        key: str,
        correlation_id: UUID,
    ) -> tuple[DeliveryReceipt, bool]:
        if "messages:drafts:deliver" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            replay = writer.delivery_by_key(key)
            if replay is not None:
                if (replay.draft_id, replay.version, replay.approval_id) != (
                    draft_id,
                    version,
                    command.approval_id,
                ):
                    raise ReplayConflict
                return replay, True
            preview = _current(writer, draft_id, version)
            approval = writer.approval(draft_id, version)
            if (
                approval is None
                or approval.approval_id != command.approval_id
                or approval.content_sha256 != preview.content_sha256
            ):
                raise ApprovalMismatch
            if writer.delivery_for(draft_id, version) is not None:
                raise DeliveryAlreadyRecorded

            outcome = self._adapter.deliver(actor, preview)
            receipt = DeliveryReceipt(
                delivery_id=uuid4(),
                draft_id=draft_id,
                version=version,
                approval_id=approval.approval_id,
                content_sha256=preview.content_sha256,
                requested_by=actor.account_id,
                requested_at=self._now(),
                correlation_id=correlation_id,
                outcome=outcome,
            )
            writer.insert_delivery(receipt, key)
        return receipt, False

    def export_versions(
        self, actor: Actor, after: MessageExportCursor | None, limit: int
    ) -> MessageExportPage:
        _can_read(actor)
        records = self._registry.list_owned_versions(actor, after, limit + 1)
        items = records[:limit]
        cursor = None
        if len(records) > limit:
            last = items[-1].preview
            cursor = MessageExportCursor(draft_id=last.draft_id, version=last.version)
        return MessageExportPage(items=items, next_after=cursor)

    def approval(self, actor: Actor, draft_id: UUID, version: int) -> Approval:
        _can_read(actor)
        result = self._registry.get_approval(actor, draft_id, version)
        if result is None:
            raise NotFound
        return result

    def receipt(self, actor: Actor, delivery_id: UUID) -> DeliveryReceipt:
        _can_read(actor)
        result = self._registry.get_delivery(actor, delivery_id)
        if result is None:
            raise NotFound
        return result

    def inbox(self, actor: Actor, message_id: UUID) -> InboxMessage:
        _can_read(actor)
        result = self._registry.get_inbox(actor, message_id)
        if result is None or not isinstance(result.outcome, Arrived):
            raise NotFound
        preview = self._registry.get(actor, result.draft_id, result.version)
        if preview is None:
            raise NotFound
        return InboxMessage(
            message_id=message_id,
            delivery_id=result.delivery_id,
            draft_id=result.draft_id,
            version=result.version,
            delivered_at=result.requested_at,
            message=preview.message,
        )
