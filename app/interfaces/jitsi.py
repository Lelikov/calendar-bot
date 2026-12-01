"""JITSI-FALLBACK: interfaces of the meeting path used before Zoom. Delete together with the fallback."""

from __future__ import annotations
from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    from app.dtos import BookingDTO, MeetWebhookEventDTO, TriggerEvent


class IJitsiMeetingController(Protocol):
    async def handles(self, *, booking: BookingDTO) -> bool:
        """Tell whether the meeting of this created or rescheduled booking is made in Jitsi."""
        ...

    async def process_booking(self, *, booking: BookingDTO, trigger_event: TriggerEvent, is_reschedule: bool) -> None:
        """Make the chat and both links of a created or rescheduled booking and notify its participants."""
        ...

    async def reassign_organizer(self, *, booking: BookingDTO) -> None:
        """Make a new chat and a new organizer link and notify the new organizer."""
        ...

    async def cancel_meeting(self, *, booking: BookingDTO) -> None: ...

    async def delete_chat(self, *, booking: BookingDTO) -> None: ...


class IMeetWebhookController(Protocol):
    async def handle_webhook(self, event: MeetWebhookEventDTO) -> None: ...
