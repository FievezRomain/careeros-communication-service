import json
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, alias_generator=to_camel, validate_by_name=True
    )


class Recipient(Contract):
    model_config = ConfigDict(validate_by_name=False)
    reference: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    display_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ]


class Message(Contract):
    channel: Literal["in_app", "telegram"]
    recipients: Annotated[tuple[Recipient, ...], Field(min_length=1, max_length=10)]
    body: str = Field(min_length=1, max_length=4000)

    @field_validator("body")
    @classmethod
    def visible_body(cls, body: str) -> str:
        if not body.strip():
            raise ValueError("message body is required")
        return body

    @model_validator(mode="after")
    def distinct_recipients(self) -> Message:
        if len({item.reference for item in self.recipients}) != len(self.recipients):
            raise ValueError("recipient references must be unique")
        return self

    def content_digest(self) -> str:
        content = json.dumps(
            self.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return sha256(content.encode("utf-8")).hexdigest()
