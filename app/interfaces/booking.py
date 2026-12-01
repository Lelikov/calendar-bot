from __future__ import annotations
from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    import datetime

    from app.dtos import (
        AttendeeBookingDTO,
        BookingDTO,
        BookingEventDTO,
        EventTypeLicenseDTO,
        UserDTO,
        ZoomLicenseLimitDTO,
    )


class IBookingDatabaseAdapter(Protocol):
    async def get_user_by_email(self, email: str) -> UserDTO | None: ...

    async def get_attendee_bookings_by_email(self, *, email: str) -> list[AttendeeBookingDTO]: ...

    async def delete_booking_and_attendee_by_booking_id(self, *, booking_id: int) -> None: ...

    async def get_user_by_id(self, user_id: int) -> UserDTO | None: ...

    async def get_organizer_chat_id(self, email: str) -> int | None: ...

    async def get_booking(self, booking_uid: str) -> BookingDTO | None: ...

    async def update_booking_meeting_url(self, booking_uid: str, url: str, metadata_key: str) -> None: ...

    async def get_bookings(
        self,
        start_time_from: datetime.datetime,
        start_time_to: datetime.datetime,
    ) -> list[BookingDTO]: ...

    async def get_zoom_license_limits(self) -> list[ZoomLicenseLimitDTO]: ...

    async def get_event_type_license(self, event_type_id: int) -> EventTypeLicenseDTO | None: ...


class IBookingController(Protocol):
    async def handle_booking(self, booking_event: BookingEventDTO) -> None: ...

    async def handle_booking_reminder(
        self,
        start_time_from_shift: int,
        start_time_to_shift: int,
        booking_uid: str,
    ) -> int: ...
