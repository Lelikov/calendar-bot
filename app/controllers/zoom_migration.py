from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime  # noqa: TC003
from typing import TYPE_CHECKING

import structlog

from app.controllers.meeting import CLIENT_EXTERNAL_ID_PREFIX, is_unfinished, meeting_window, to_manual
from app.dtos import ZoomMeetingStatus
from app.interfaces.url_shortener import UrlShortenerError


if TYPE_CHECKING:
    from app.dtos import BookingDTO, ZoomMeetingDTO
    from app.interfaces import IMeetingController, IUrlShortener, IZoomMeetingDatabaseAdapter


logger = structlog.get_logger(__name__)

__all__ = ["MigrationReport", "migrate_bookings"]


@dataclass
class MigrationReport:
    migrated: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)


def _is_manual(booking: BookingDTO, *, now: datetime) -> bool:
    if meeting_window(booking.start_time)[0] <= now:
        return True
    # The short link may still be in the hands of the organizer it was reassigned from; repointing it would
    # let them into the new organizer's meeting.
    if booking.reassign_by_id is not None:
        logger.warning(f"Booking {booking.uid} was reassigned before Zoom, it is migrated by hand")
        return True
    return False


async def _mark_manual(
    booking: BookingDTO,
    *,
    row: ZoomMeetingDTO | None,
    zoom_db: IZoomMeetingDatabaseAdapter,
    meeting_controller: IMeetingController,
    apply: bool,
) -> None:
    """Persist the decision: without the row the repair job would create the meeting and repoint the links anyway.

    A dry run only reports it. An unfinished row (e.g. left pending by an earlier failed run) becomes the marker and
    its Zoom meeting is deleted through the cleanup queue; any other existing row is kept.
    """
    if not apply:
        return
    if row is not None:
        if not is_unfinished(row):
            return
        if await zoom_db.update(to_manual(row), expected_status=row.status) is None:
            logger.warning(f"Meeting for booking {booking.uid} changed before it was marked manual")
            return
        await meeting_controller.run_cleanup(booking_uid=booking.uid)
        return
    window_start, window_end = meeting_window(booking.start_time)
    await zoom_db.insert_without_host(
        booking_uid=booking.uid,
        status=ZoomMeetingStatus.MANUAL,
        window_start=window_start,
        window_end=window_end,
    )


def _is_published(row: ZoomMeetingDTO | None) -> bool:
    return row is not None and row.status == ZoomMeetingStatus.SCHEDULED and row.links_published_at is not None


async def migrate_bookings(
    *,
    bookings: list[BookingDTO],
    meeting_controller: IMeetingController,
    zoom_db: IZoomMeetingDatabaseAdapter,
    shortener: IUrlShortener,
    now: datetime,
    apply: bool,
) -> MigrationReport:
    """Move future bookings to Zoom keeping their short links; safe to re-run, sends no participant notifications."""
    report = MigrationReport()
    for booking in bookings:
        uid = booking.uid
        row = await zoom_db.get_by_booking_uid(uid)
        if _is_published(row):
            report.skipped.append(uid)
            continue
        if _is_manual(booking, now=now):
            report.manual.append(uid)
            await _mark_manual(booking, row=row, zoom_db=zoom_db, meeting_controller=meeting_controller, apply=apply)
            continue
        try:
            organizer_link = await shortener.get_url(uid)
            client_link = await shortener.get_url(f"{CLIENT_EXTERNAL_ID_PREFIX}{uid}")
        except UrlShortenerError as error:
            logger.exception(f"Short links of booking {uid} could not be checked")
            report.failed.append((uid, f"{type(error).__name__}: {error}"))
            continue
        if organizer_link is None or client_link is None:
            report.failed.append((uid, "no short link"))
            continue
        if not apply:
            report.migrated.append(uid)
            continue
        try:
            links = await meeting_controller.create_meeting(booking=booking)
        except Exception as error:
            logger.exception(f"Migration of booking {uid} failed")
            report.failed.append((uid, f"{type(error).__name__}: {error}"))
            continue
        row = await zoom_db.get_by_booking_uid(uid)
        if not _is_published(row):
            report.failed.append((uid, (row.last_error if row else None) or "links not published"))
            continue
        # Participants only have the links found above; a newly made short link would never reach them.
        if (links.organizer_url, links.client_url) != (organizer_link, client_link):
            logger.error(f"Short links of booking {uid} were replaced instead of updated")
            report.failed.append((uid, "short links were replaced, participants still have the old ones"))
            continue
        report.migrated.append(uid)
    return report
