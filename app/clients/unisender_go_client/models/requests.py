from typing import Any, Self

from pydantic import BaseModel, Field, model_validator

from app.clients.models import Attachment, EmailAddress


class SendMessageRequest(BaseModel):
    to: list[str | EmailAddress] = Field(..., min_length=1)
    from_address: str | EmailAddress
    subject: str | None = None
    reply_address: str | EmailAddress | None = None
    context: dict | None = None
    template_engine: str = "simple"
    template_id: str | None = None
    html_body: str | None = None
    plain_body: str | None = None
    attachments: list[Attachment] | None = None
    headers: dict[str, str] | None = None
    # Unisender Go returns these keys back in the delivery webhooks, which is the only
    # way to tell which booking an event belongs to.
    metadata: dict[str, str] | None = None
    track_links: int | None = 0
    track_read: int | None = 0

    @model_validator(mode="after")
    def validate_body(self) -> Self:
        if self.plain_body is None and self.html_body is None and self.template_id is None:
            raise ValueError("At least one of plain_body or html_body or template_id must be provided")
        return self

    def model_dump(self, **_: Any) -> dict[str, Any]:  # noqa: C901
        message: dict[str, Any] = {}

        # Recipients
        recipients = []
        for recipient in self.to:
            email = recipient.email if isinstance(recipient, EmailAddress) else recipient
            recipient_data: dict[str, Any] = {"email": email, "substitutions": self.context}
            if self.metadata:
                recipient_data["metadata"] = self.metadata
            recipients.append(recipient_data)
        message["recipients"] = recipients

        # Body
        body = {}
        if self.html_body:
            body["html"] = self.html_body
        if self.plain_body:
            body["plaintext"] = self.plain_body
        message["body"] = body

        message["subject"] = self.subject

        # From
        message["from_email"] = self._address_email(self.from_address)
        if isinstance(self.from_address, EmailAddress) and self.from_address.name:
            message["from_name"] = self.from_address.name

        message["reply_to"] = self._address_email(self.reply_address)
        if isinstance(self.reply_address, EmailAddress) and self.reply_address.name:
            message["reply_to_name"] = self.reply_address.name

        # Attachments
        if self.attachments:
            message["attachments"] = [
                {"type": att.content_type, "name": att.name, "content": att.data} for att in self.attachments
            ]

        if self.headers:
            message["headers"] = self.headers

        if self.template_engine:
            message["template_engine"] = self.template_engine
        if self.template_id:
            message["template_id"] = self.template_id

        if self.track_links is not None:
            message["track_links"] = self.track_links
        if self.track_read is not None:
            message["track_read"] = self.track_read

        return {"message": message}

    @staticmethod
    def _address_email(address: str | EmailAddress | None) -> str | None:
        return address.email if isinstance(address, EmailAddress) else address
