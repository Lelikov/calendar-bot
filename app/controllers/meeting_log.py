from dataclasses import replace
from datetime import UTC, datetime

import structlog

from app.dtos import MeetingLogEntryDTO, MeetingLogSource, ZoomMeetingDTO
from app.interfaces.meeting import IMeetingLogController
from app.interfaces.zoom import IMeetingLogDatabaseAdapter, IZoomMeetingDatabaseAdapter


logger = structlog.get_logger(__name__)


class MeetingLogController(IMeetingLogController):
    """Writes the meeting log; a logging failure must never break the flow that produced the event.

    Both methods return whether the entry was written, for the callers that must not count a lost entry as done.
    """

    def __init__(self, *, log_db: IMeetingLogDatabaseAdapter, zoom_db: IZoomMeetingDatabaseAdapter) -> None:
        self.log_db = log_db
        self.zoom_db = zoom_db

    async def record_bot(
        self,
        *,
        kind: str,
        booking_uid: str,
        meeting: ZoomMeetingDTO | None = None,
        data: dict | None = None,
        repeat_key: str | None = None,
    ) -> bool:
        """Write a bot entry; with a repeat_key, entries of the same kind and key are one entry counting repeats.

        A failure retried by the repair job every minute would otherwise bury the chronology under copies.
        """
        now = datetime.now(UTC)
        entry = MeetingLogEntryDTO(
            occurred_at=now,
            source=MeetingLogSource.BOT,
            kind=kind,
            booking_uid=booking_uid,
            meeting_row_id=meeting.id if meeting else None,
            zoom_meeting_id=meeting.zoom_meeting_id if meeting else None,
            data=data or {},
        )
        if repeat_key is not None:
            entry = replace(
                entry,
                dedup_key=f"{kind}:{repeat_key}",
                count_repeats=True,
                data={**entry.data, "count": 1, "last_at": now.isoformat()},
            )
        try:
            await self.log_db.add(entry)
        except Exception:
            logger.exception(f"Failed to write meeting log entry {kind} for booking {booking_uid}")
            return False
        return True

    async def record(self, entry: MeetingLogEntryDTO) -> bool:
        try:
            await self.log_db.add(await self._with_owner(entry))
        except Exception:
            logger.exception(f"Failed to write meeting log entry {entry.kind} for meeting {entry.zoom_meeting_id}")
            return False
        return True

    async def _with_owner(self, entry: MeetingLogEntryDTO) -> MeetingLogEntryDTO:
        if entry.meeting_row_id is not None or entry.zoom_meeting_id is None:
            return entry
        meeting = await self.zoom_db.get_by_zoom_meeting_id(entry.zoom_meeting_id)
        if meeting:
            return replace(entry, meeting_row_id=meeting.id, booking_uid=meeting.booking_uid)
        # The meeting may have been recreated under another Zoom ID; the log still remembers who owned this one.
        row_id, booking_uid = await self.log_db.find_owner(entry.zoom_meeting_id)
        return replace(entry, meeting_row_id=row_id, booking_uid=booking_uid)
