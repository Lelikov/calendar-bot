from __future__ import annotations
from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    from datetime import datetime

    from app.dtos import (
        BookingDTO,
        DashboardTickDTO,
        MeetingLinksDTO,
        MeetingLogEntryDTO,
        PublishedLinkDTO,
        ZoomMeetingDTO,
    )


class IMeetingController(Protocol):
    async def create_meeting(self, *, booking: BookingDTO) -> MeetingLinksDTO: ...

    async def reschedule_meeting(self, *, booking: BookingDTO) -> MeetingLinksDTO: ...

    async def reassign_organizer(self, *, booking: BookingDTO) -> tuple[str | None, BookingDTO]: ...

    async def reassign_organizer_locked(self, *, booking: BookingDTO) -> str | None: ...

    async def published_link_locked(self, *, booking: BookingDTO) -> PublishedLinkDTO: ...

    async def cancel_meeting(self, *, booking: BookingDTO) -> None: ...

    async def run_cleanup(self, *, booking_uid: str) -> int: ...

    async def get_meeting_url(self, booking: BookingDTO, external_id_prefix: str = "") -> str | None: ...


class IMeetingSchedulerController(Protocol):
    async def tick(self, *, now: datetime) -> dict[str, int]: ...


class INotificationStateController(Protocol):
    async def was_notified(self, room: str, key: str) -> bool: ...

    async def mark_notified(self, room: str, ttl_seconds: int, key: str) -> None: ...

    async def clear_notified(self, *, room: str, key: str) -> None: ...

    async def claim_notification(self, *, room: str, ttl_seconds: int, key: str) -> bool: ...

    async def release_claim(self, *, room: str, key: str) -> None: ...


class IMeetingLogController(Protocol):
    async def record_bot(
        self,
        *,
        kind: str,
        booking_uid: str,
        meeting: ZoomMeetingDTO | None = None,
        data: dict | None = None,
        repeat_key: str | None = None,
    ) -> bool: ...

    async def record(self, entry: MeetingLogEntryDTO) -> bool: ...


class IMeetingDashboardController(Protocol):
    async def run(self, *, now: datetime) -> DashboardTickDTO: ...
