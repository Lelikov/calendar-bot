from __future__ import annotations
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog

from app.clients.zoom_client.exceptions import ZoomError
from app.controllers.tariff import zoom_topic
from app.dtos import ZoomMeetingStatus


if TYPE_CHECKING:
    from app.dtos import BookingDTO, ZoomMeetingDTO
    from app.interfaces import IZoomClient, IZoomMeetingDatabaseAdapter
    from app.settings import Settings


logger = structlog.get_logger(__name__)

__all__ = ["RenameReport", "rename_meetings"]

RENAMED_STATUSES = {ZoomMeetingStatus.PENDING, ZoomMeetingStatus.SCHEDULED}


@dataclass
class RenameReport:
    renamed: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


def _meeting_to_rename(booking: BookingDTO, row: ZoomMeetingDTO | None) -> int | None:
    # Without an organizer the topic would stay the booking title, there is nothing to rename to.
    if row is None or booking.user is None:
        return None
    if row.status not in RENAMED_STATUSES:
        return None
    return row.zoom_meeting_id


async def rename_meetings(
    *,
    bookings: list[BookingDTO],
    zoom_db: IZoomMeetingDatabaseAdapter,
    zoom_client: IZoomClient,
    settings: Settings,
    apply: bool,
) -> RenameReport:
    """Give the Zoom meetings of existing bookings their topic by psychologist and tariff; safe to re-run."""
    report = RenameReport()
    for booking in bookings:
        uid = booking.uid
        zoom_meeting_id = _meeting_to_rename(booking, await zoom_db.get_by_booking_uid(uid))
        if zoom_meeting_id is None:
            report.skipped.append(uid)
            continue
        topic = zoom_topic(booking=booking, settings=settings)
        if not apply:
            report.renamed.append((uid, topic))
            continue
        try:
            await zoom_client.update_meeting_topic(zoom_meeting_id=zoom_meeting_id, topic=topic)
        except ZoomError as error:
            logger.exception(f"Zoom meeting {zoom_meeting_id} of booking {uid} was not renamed")
            report.failed.append((uid, f"{type(error).__name__}: {error}"))
            continue
        report.renamed.append((uid, topic))
    return report
