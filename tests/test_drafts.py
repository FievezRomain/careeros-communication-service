import pytest
from pydantic import ValidationError

from careeros_communication.domain.message import Message


@pytest.mark.parametrize(
    "invalid",
    [
        {"body": "  \n "},
        {"channel": "email"},
        {"recipients": []},
        {
            "recipients": [
                {"reference": "recipient-a", "displayName": "Example A"},
                {"reference": "recipient-a", "displayName": "Example A again"},
            ]
        },
    ],
)
def test_draft_rejects_invalid_delivery_intent(invalid: dict[str, object]) -> None:
    valid = {
        "channel": "telegram",
        "recipients": [{"reference": "recipient-a", "displayName": "Example A"}],
        "body": "Example draft.",
    }
    with pytest.raises(ValidationError):
        Message.model_validate(valid | invalid)
