from uuid import uuid4

from careeros_communication.application.delivery import Arrived, Failed, Outcome
from careeros_communication.application.drafts import Actor, Preview


class InAppDelivery:
    def deliver(self, actor: Actor, preview: Preview) -> Outcome:
        message = preview.message
        if message.channel != "in_app":
            return Failed(failure_code="CHANNEL_UNAVAILABLE")
        if tuple(recipient.reference for recipient in message.recipients) != (
            str(actor.account_id),
        ):
            return Failed(failure_code="RECIPIENT_UNAVAILABLE")
        return Arrived(in_app_message_id=uuid4())
