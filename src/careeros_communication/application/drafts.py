from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import AwareDatetime, ConfigDict, Field

from careeros_communication.domain.message import Contract, Digest, Message

Version = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
Operation = Literal["create", "revise"]


class Actor(Contract):
    tenant_id: UUID
    account_id: UUID
    scopes: frozenset[str]


class CreateDraft(Contract):
    message: Message


class ReviseDraft(CreateDraft):
    model_config = ConfigDict(validate_by_name=False)
    base_version: Version


class Preview(Contract):
    draft_id: UUID
    version: Version
    state: Literal["draft"] = "draft"
    message: Message
    content_sha256: Digest
    created_at: AwareDatetime


class StoredVersion(Contract):
    preview: Preview
    fingerprint: Digest


class Denied(Exception):
    pass


class NotFound(Exception):
    pass


class ReplayConflict(Exception):
    pass


class VersionConflict(Exception):
    pass


class DependencyUnavailable(Exception):
    pass


class DraftWriter(Protocol):
    def by_key(self, operation: Operation, key: str) -> StoredVersion | None: ...

    def latest_version(self, draft_id: UUID) -> int | None: ...

    def insert(self, record: StoredVersion, operation: Operation, key: str) -> None: ...


class DraftRegistry(Protocol):
    def get(self, actor: Actor, draft_id: UUID, version: int) -> Preview | None: ...

    def write(self, actor: Actor) -> AbstractContextManager[DraftWriter]: ...


class Drafts:
    def __init__(self, registry: DraftRegistry, now: Callable[[], datetime]) -> None:
        self._registry = registry
        self._now = now

    def create(self, actor: Actor, request: CreateDraft, key: str) -> tuple[Preview, bool]:
        return self._register(actor, request.message, key, None, None)

    def revise(
        self, actor: Actor, draft_id: UUID, request: ReviseDraft, key: str
    ) -> tuple[Preview, bool]:
        return self._register(actor, request.message, key, draft_id, request.base_version)

    def _register(
        self, actor: Actor, message: Message, key: str, draft_id: UUID | None, base: int | None
    ) -> tuple[Preview, bool]:
        if "messages:drafts:write" not in actor.scopes:
            raise Denied

        operation: Operation = "create" if draft_id is None else "revise"
        digest = message.content_digest()
        fingerprint = sha256(f"{draft_id}:{base}:{digest}".encode("ascii")).hexdigest()

        with self._registry.write(actor) as writer:
            replay = writer.by_key(operation, key)
            if replay is not None:
                if replay.fingerprint != fingerprint:
                    raise ReplayConflict
                return replay.preview, True

            number = 1
            if draft_id is None:
                draft_id = uuid4()
            else:
                latest = writer.latest_version(draft_id)
                if latest is None:
                    raise NotFound
                if latest != base or latest == 2**31 - 1:
                    raise VersionConflict
                number = latest + 1
            result = Preview(
                draft_id=draft_id,
                version=number,
                message=message,
                content_sha256=digest,
                created_at=self._now(),
            )
            writer.insert(StoredVersion(preview=result, fingerprint=fingerprint), operation, key)
        return result, False

    def preview(self, actor: Actor, draft_id: UUID, version: int) -> Preview:
        if "messages:drafts:read" not in actor.scopes:
            raise Denied
        result = self._registry.get(actor, draft_id, version)
        if result is None:
            raise NotFound
        return result
