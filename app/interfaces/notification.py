from __future__ import annotations
from typing import TYPE_CHECKING, Literal, Protocol


if TYPE_CHECKING:
    import datetime

    from app.dtos import (
        BookingDTO,
        CancellationRefund,
        ClubUserDTO,
        NewOrganizerDeliveryDTO,
        TriggerEvent,
        UserDTO,
    )


ChatSendOutcome = Literal["delivered", "no_chat", "failed"]


class INotificationController(Protocol):
    async def notify_organizer(
        self,
        user: UserDTO,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
        *,
        telegram: bool = True,
        email: bool = True,
    ) -> NewOrganizerDeliveryDTO: ...

    async def notify_organizer_telegram(
        self,
        *,
        user: UserDTO,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
    ) -> None: ...

    async def notify_client(
        self,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
        refund: CancellationRefund | None = None,
    ) -> None: ...

    async def notify_client_booking_rejected(
        self,
        *,
        booking: BookingDTO,
        available_from: datetime.datetime,
        previous_meeting_dates: list[datetime.datetime],
        rejection_type: str | None,
        active_booking_start: datetime.datetime | None,
    ) -> None: ...

    async def notify_admins(self, text: str) -> bool: ...

    async def send_to_chat(
        self,
        *,
        chat_id: int | None,
        text: str,
        final_on_refusal: bool = False,
    ) -> ChatSendOutcome: ...

    async def notify_new_organizer(
        self,
        *,
        user: ClubUserDTO,
        booking: BookingDTO,
        meeting_url: str,
        telegram: bool = True,
        email: bool = True,
    ) -> NewOrganizerDeliveryDTO: ...
