from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from careeros_communication.domain.message import Contract

MAX_ATTEMPTS = 3
CLAIM_WINDOW = timedelta(minutes=2)

AttemptState = Literal["sending", "retry_scheduled", "delivered", "failed", "uncertain"]


class ResultConflict(Exception):
    pass


class Delivered(Contract):
    outcome: Literal["delivered"]
    provider_message_id: Annotated[int, Field(strict=True, gt=0, le=2**53 - 1)]


class Failed(Contract):
    outcome: Literal["failed"]


class Uncertain(Contract):
    outcome: Literal["uncertain"]


class RateLimited(Contract):
    outcome: Literal["rate_limited"]
    retry_after_seconds: Annotated[int, Field(strict=True, ge=1, le=86400)]


DeliveryResult = Annotated[
    Delivered | Failed | Uncertain | RateLimited, Field(discriminator="outcome")
]


class DeliveryProgress(Contract):
    state: AttemptState
    retry_at: AwareDatetime | None = None


class DeliveryAttempt(Contract):
    claim_id: UUID
    number: Annotated[int, Field(ge=1, le=MAX_ATTEMPTS)]
    expires_at: AwareDatetime
    result: DeliveryResult | None = None
    reported_at: AwareDatetime | None = None

    def progress(self, now: datetime) -> DeliveryProgress:
        match self.result:
            case None:
                return DeliveryProgress(state="sending" if now < self.expires_at else "uncertain")
            case RateLimited(retry_after_seconds=delay):
                if self.number >= MAX_ATTEMPTS:
                    return DeliveryProgress(state="failed")
                if self.reported_at is None:
                    return DeliveryProgress(state="uncertain")
                return DeliveryProgress(
                    state="retry_scheduled", retry_at=self.reported_at + timedelta(seconds=delay)
                )
            case Delivered() | Failed() | Uncertain():
                return DeliveryProgress(state=self.result.outcome)
