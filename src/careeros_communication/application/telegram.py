from base64 import urlsafe_b64encode
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field, SecretStr, StrictBool, model_validator

from careeros_communication.application.drafts import Actor, Denied, DependencyUnavailable, NotFound
from careeros_communication.domain.message import Contract

CHALLENGE_TTL = timedelta(minutes=10)
ChatId = Annotated[int, Field(strict=True, gt=0, lt=2**52)]
UpdateId = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
LinkCode = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]


class LinkConflict(Exception):
    pass


class StartConflict(Exception):
    pass


class BotStart(Contract):
    update_id: UpdateId
    chat_id: ChatId
    sender_id: ChatId
    chat_type: Literal["private"]

    @model_validator(mode="after")
    def sender_owns_chat(self) -> BotStart:
        if self.chat_id != self.sender_id:
            raise ValueError("the bot start requires the sender's private chat")
        return self


class Challenge(Contract):
    update_id: UpdateId
    chat_id: ChatId | None
    code_sha256: str
    expires_at: AwareDatetime
    consumed: bool = False


class IssuedChallenge(Contract):
    code: LinkCode
    expires_at: AwareDatetime


class ConfirmLink(Contract):
    code: LinkCode
    confirmed: StrictBool

    @model_validator(mode="after")
    def explicitly_confirmed(self) -> ConfirmLink:
        if not self.confirmed:
            raise ValueError("explicit confirmation is required")
        return self


class TelegramLink(Contract):
    link_id: UUID
    chat_id: ChatId
    linked_at: AwareDatetime


class LinkStatus(Contract):
    linked: bool
    linked_at: AwareDatetime | None = None


class TelegramWriter(Protocol):
    def challenge_by_update(self, update_id: int) -> Challenge | None: ...

    def challenge_by_digest(self, code_sha256: str) -> Challenge | None: ...

    def insert_challenge(self, challenge: Challenge) -> None: ...

    def redact_expired_chats(self, now: datetime) -> None: ...

    def consume_challenge(self, code_sha256: str) -> None: ...

    def telegram_link(self) -> TelegramLink | None: ...

    def lock_telegram_chat(self, chat_id: int) -> None: ...

    def telegram_chat_exists(self, chat_id: int) -> bool: ...

    def insert_telegram_link(self, link: TelegramLink) -> None: ...

    def delete_telegram_link(self) -> None: ...


class TelegramRegistry(Protocol):
    def write(self, actor: Actor) -> AbstractContextManager[TelegramWriter]: ...


class TelegramLinks:
    def __init__(
        self, registry: TelegramRegistry, now: Callable[[], datetime], signing_key: SecretStr | None
    ) -> None:
        self._registry = registry
        self._now = now
        self._signing_key = signing_key

    def start(self, actor: Actor, update: BotStart) -> tuple[IssuedChallenge, bool]:
        if "notifications:telegram:bot" not in actor.scopes:
            raise Denied
        if self._signing_key is None:
            raise DependencyUnavailable
        identity = (
            f"careeros:telegram-link:v1:{actor.tenant_id}:{actor.account_id}"
            f":{update.update_id}:{update.chat_id}"
        )
        token = digest(self._signing_key.get_secret_value().encode(), identity.encode(), "sha256")
        code = urlsafe_b64encode(token).decode("ascii").rstrip("=")
        fingerprint = sha256(code.encode("ascii")).hexdigest()
        with self._registry.write(actor) as writer:
            now = self._now()
            prior = writer.challenge_by_update(update.update_id)
            if prior is not None:
                if (
                    prior.consumed
                    or prior.expires_at <= now
                    or not compare_digest(prior.code_sha256, fingerprint)
                ):
                    raise StartConflict
                return IssuedChallenge(code=code, expires_at=prior.expires_at), True
            writer.redact_expired_chats(now)
            challenge = Challenge(
                update_id=update.update_id,
                chat_id=update.chat_id,
                code_sha256=fingerprint,
                expires_at=now + CHALLENGE_TTL,
            )
            writer.insert_challenge(challenge)
            return IssuedChallenge(code=code, expires_at=challenge.expires_at), False

    def confirm(self, actor: Actor, command: ConfirmLink) -> LinkStatus:
        if "notifications:telegram:write" not in actor.scopes:
            raise Denied
        fingerprint = sha256(command.code.encode("ascii")).hexdigest()
        with self._registry.write(actor) as writer:
            challenge = writer.challenge_by_digest(fingerprint)
            now = self._now()
            if challenge is None or challenge.consumed or challenge.expires_at <= now:
                raise NotFound
            chat_id = challenge.chat_id
            if chat_id is None:
                raise NotFound
            writer.lock_telegram_chat(chat_id)
            if challenge.expires_at <= self._now():
                raise NotFound
            current = writer.telegram_link()
            if current is None:
                if writer.telegram_chat_exists(chat_id):
                    raise LinkConflict
                current = TelegramLink(link_id=uuid4(), chat_id=chat_id, linked_at=self._now())
                writer.insert_telegram_link(current)
            elif current.chat_id != chat_id:
                raise LinkConflict
            writer.consume_challenge(fingerprint)
            return LinkStatus(linked=True, linked_at=current.linked_at)

    def status(self, actor: Actor) -> LinkStatus:
        if "notifications:telegram:read" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            current = writer.telegram_link()
            return LinkStatus(
                linked=current is not None, linked_at=current.linked_at if current else None
            )

    def revoke(self, actor: Actor) -> None:
        if "notifications:telegram:write" not in actor.scopes:
            raise Denied
        with self._registry.write(actor) as writer:
            current = writer.telegram_link()
            if current is not None:
                writer.lock_telegram_chat(current.chat_id)
                writer.delete_telegram_link()
