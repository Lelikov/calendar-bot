from __future__ import annotations
from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    from datetime import datetime

    from app.dtos import (
        DashboardConnectionDTO,
        DashboardQosDTO,
        HostWindowDTO,
        MeetingLogEntryDTO,
        MeetingSessionDTO,
        MeetingSessionEventDTO,
        ZoomMeetingDTO,
        ZoomMeetingStatus,
        ZoomRegistrantDTO,
        ZoomWebhookEventDTO,
    )


class IZoomMeetingDatabaseAdapter(Protocol):
    async def get_active_windows(
        self,
        *,
        start: datetime,
        end: datetime,
        exclude_booking_uid: str | None = None,
    ) -> list[HostWindowDTO]: ...

    async def insert_pending(
        self,
        *,
        booking_uid: str,
        host_user_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> ZoomMeetingDTO: ...

    async def insert_without_host(
        self,
        *,
        booking_uid: str,
        status: ZoomMeetingStatus,
        window_start: datetime,
        window_end: datetime,
    ) -> ZoomMeetingDTO | None: ...

    async def get_by_booking_uid(self, booking_uid: str) -> ZoomMeetingDTO | None: ...

    async def get_by_zoom_meeting_id(self, zoom_meeting_id: int) -> ZoomMeetingDTO | None: ...

    async def update(
        self,
        meeting: ZoomMeetingDTO,
        *,
        expected_status: ZoomMeetingStatus,
    ) -> ZoomMeetingDTO | None: ...

    async def get_due_for_close(self, *, now: datetime) -> list[ZoomMeetingDTO]: ...

    async def get_in_window(self, *, now: datetime) -> list[ZoomMeetingDTO]: ...

    async def get_expired_pending(self, *, now: datetime) -> list[ZoomMeetingDTO]: ...

    async def get_with_pending_cleanup(self) -> list[ZoomMeetingDTO]: ...

    async def get_booking_uids_needing_repair(
        self,
        *,
        now: datetime,
        settled_before: datetime,
        urgent_starting_before: datetime,
        urgent_settled_before: datetime,
        starting_from: datetime,
        created_from: datetime,
    ) -> list[str]: ...


class IZoomClient(Protocol):
    async def create_meeting(self, *, host_user_id: str, topic: str, start_time: datetime, agenda: str) -> int: ...

    async def find_meetings(self, *, host_user_id: str, agenda: str) -> list[int]:
        """Return the ids of the host's meetings created with this very agenda."""
        ...

    async def is_meeting_running(self, *, zoom_meeting_id: int) -> bool: ...

    async def update_meeting_time(self, *, zoom_meeting_id: int, start_time: datetime) -> None: ...

    async def update_meeting_topic(self, *, zoom_meeting_id: int, topic: str) -> None: ...

    async def add_registrant(self, *, zoom_meeting_id: int, email: str, name: str) -> ZoomRegistrantDTO: ...

    async def cancel_registrant(self, *, zoom_meeting_id: int, registrant_id: str, email: str) -> None: ...

    async def end_meeting(self, *, zoom_meeting_id: int) -> None: ...

    async def delete_meeting(self, *, zoom_meeting_id: int) -> None: ...

    # deadline is an absolute time.monotonic() value: a Dashboard method checks it before every page it requests
    # and raises ZoomBudgetExceededError once it has passed.
    async def get_meeting_metrics(self, *, meeting: str, live: bool, deadline: float | None = None) -> dict | None: ...

    async def get_participants(
        self,
        *,
        meeting: str,
        live: bool,
        deadline: float | None = None,
    ) -> list[DashboardConnectionDTO]: ...

    async def get_participants_qos(
        self,
        *,
        meeting: str,
        live: bool,
        deadline: float | None = None,
    ) -> list[DashboardQosDTO]: ...


class IZoomEventDatabaseAdapter(Protocol):
    async def save_event(self, *, event: ZoomWebhookEventDTO, booking_uid: str | None, role: str | None) -> bool: ...


class IZoomWebhookController(Protocol):
    async def handle_event(self, event: ZoomWebhookEventDTO) -> None: ...


class IMeetingLogDatabaseAdapter(Protocol):
    async def add(self, entry: MeetingLogEntryDTO) -> None: ...

    async def find_owner(self, zoom_meeting_id: int) -> tuple[int | None, str | None]: ...

    async def get_session_uuids(self, zoom_meeting_id: int) -> list[str]: ...

    async def get_sessions_to_collect(
        self,
        *,
        ended_after: datetime,
        ended_before: datetime,
    ) -> list[MeetingSessionDTO]: ...

    async def get_collection_passes(self, meeting_uuid: str) -> int: ...

    async def get_session_events(self, zoom_meeting_id: int) -> list[MeetingSessionEventDTO]: ...

    async def get_entry_data(self, dedup_key: str) -> dict | None: ...
