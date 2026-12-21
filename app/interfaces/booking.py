from __future__ import annotations
from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    import datetime

    from app.dtos import (
        AttendeeBookingDTO,
        BookingDTO,
        BookingEventDTO,
        BookingUserContactDTO,
        ClubUserDTO,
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

    async def get_booking_starts(self, *, booking_uids: list[str]) -> dict[str, tuple[datetime.datetime, str]]:
        """Start time (UTC) and status of each existing booking in one query; unknown uids are absent."""
        ...

    async def update_booking_meeting_url(self, booking_uid: str, url: str, metadata_key: str) -> None: ...

    async def get_bookings(
        self,
        start_time_from: datetime.datetime,
        start_time_to: datetime.datetime,
    ) -> list[BookingDTO]: ...

    async def get_zoom_license_limits(self) -> list[ZoomLicenseLimitDTO]: ...

    async def get_event_type_license(self, event_type_id: int) -> EventTypeLicenseDTO | None: ...

    async def get_club_users(self, *, uuids: list[str]) -> list[ClubUserDTO]:
        """Users by uuid, locked or not: a locked psychologist still gets club messages."""
        ...

    async def set_club_windows(
        self,
        *,
        user_id: int,
        unpaid_from: datetime.datetime | None,
        freeze_start: datetime.datetime | None,
        freeze_end: datetime.datetime | None,
    ) -> None: ...

    async def set_locked_by_club(self, *, user_id: int, value: bool) -> None: ...

    async def get_organizer_bookings(self, *, user_id: int, ends_after: datetime.datetime) -> list[BookingDTO]: ...

    async def get_unlocked_booking_users(self) -> list[ClubUserDTO]: ...

    async def get_unlocked_user_contacts(self) -> list[BookingUserContactDTO]:
        """Return id, uuid, e-mail and name of every unlocked user, with no club column (works before the migration)."""
        ...


class IBookingController(Protocol):
    async def handle_booking(self, booking_event: BookingEventDTO) -> None: ...

    async def handle_reassigned_for_current(self, *, booking_uid: str) -> bool:
        """Handle the ordinary reassignment: Zoom and the link go to whoever holds the booking, read under its lock.

        True when the Zoom step succeeded or nothing had to be moved; False when it failed or gave no link.
        """
        ...

    async def handle_booking_reminder(
        self,
        start_time_from_shift: int,
        start_time_to_shift: int,
        booking_uid: str,
    ) -> int: ...
