import hashlib
import html
from asyncio import sleep
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import quote

import structlog

from app.clients.zoom_client.exceptions import ZoomError, ZoomMeetingInProgressError, ZoomNotFoundError
from app.controllers.locks import hold_booking_locks, hold_lock
from app.controllers.tariff import zoom_topic
from app.dtos import (
    BookingDTO,
    CleanupActionDTO,
    CleanupKind,
    HostWindowDTO,
    MeetingLinksDTO,
    MeetingLogEntryDTO,
    MeetingLogSource,
    PublishedLinkDTO,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
    ZoomRegistrantDTO,
)
from app.interfaces.booking import IBookingDatabaseAdapter
from app.interfaces.cache import ICacheController
from app.interfaces.meeting import IMeetingController, IMeetingLogController, INotificationStateController
from app.interfaces.notification import INotificationController
from app.interfaces.url_shortener import IUrlShortener, UrlShortenerError
from app.interfaces.zoom import IZoomClient, IZoomMeetingDatabaseAdapter
from app.settings import Settings


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


logger = structlog.get_logger(__name__)

METADATA_WAIT_ATTEMPTS = 1
METADATA_WAIT_DELAY = 5
# Zoom ends a meeting asynchronously: for a second or two after "end" it still refuses to delete it.
DELETE_AFTER_END_ATTEMPTS = 5
DELETE_AFTER_END_DELAY_SECONDS = 2

# Keys of Booking.metadata the meeting links are stored under. videoCallUrl is Cal.com's
# own key - it reads it back for its interface and emails; the client link is ours.
ORGANIZER_URL_METADATA_KEY = "videoCallUrl"
CLIENT_URL_METADATA_KEY = "clientVideoCallUrl"
CLIENT_EXTERNAL_ID_PREFIX = "client_"
# Written to the agenda of every meeting we create: the only way to find a meeting whose create answer was lost.
AGENDA_PREFIX = "booking:"

WINDOW_BEFORE_START = timedelta(minutes=4)
WINDOW_AFTER_START = timedelta(minutes=54)
RECENT_HOST_GAP = timedelta(minutes=5)
HOST_ALLOCATION_LOCK_KEY = "zoom:host_allocation"
HOST_ALLOCATION_LOCK_TTL_SECONDS = 30
NO_HOST_ALERT_KEY = "zoom_no_host_alert"
NO_HOST_ALERT_TTL_SECONDS = 24 * 60 * 60
MANUAL_ALERT_KEY = "zoom_manual_alert"
MANUAL_ALERT_TTL_SECONDS = 30 * 24 * 60 * 60
UNPROTECTED_ALERT_KEY = "zoom_unprotected_alert"
UNPROTECTED_ALERT_TTL_SECONDS = 7 * 24 * 60 * 60
STUCK_LINK_ALERT_KEY = "zoom_stuck_link_alert"
STUCK_LINK_ALERT_TTL_SECONDS = 24 * 60 * 60

NO_LINKS = MeetingLinksDTO(organizer_url=None, client_url=None)
ACCEPTED_BOOKING_STATUS = "accepted"


def meeting_window(start_time: datetime) -> tuple[datetime, datetime]:
    """Window from the start only: Cal.com slots are 60 min, the consultation is 50 plus a margin."""
    return start_time - WINDOW_BEFORE_START, start_time + WINDOW_AFTER_START


def pick_host(
    *,
    hosts: list[str],
    windows: list[HostWindowDTO],
    window_start: datetime,
    window_end: datetime,
) -> str | None:
    """First free host, preferring one whose previous meeting did not just end: a late close must not block us."""
    busy = {w.host_user_id for w in windows if w.window_start < window_end and w.window_end > window_start}
    recent = {w.host_user_id for w in windows if window_start - RECENT_HOST_GAP <= w.window_end <= window_start}
    free = [host for host in hosts if host not in busy]
    return next((host for host in free if host not in recent), free[0] if free else None)


def queue_deletion(
    queue: tuple[CleanupActionDTO, ...],
    *,
    zoom_meeting_id: int | None,
) -> tuple[CleanupActionDTO, ...]:
    """Add deletion of the meeting to the cleanup queue unless there is no meeting or it is queued already."""
    if zoom_meeting_id is None:
        return queue
    if any(item.kind == CleanupKind.DELETE_MEETING and item.zoom_meeting_id == zoom_meeting_id for item in queue):
        return queue
    action = CleanupActionDTO(
        kind=CleanupKind.DELETE_MEETING,
        zoom_meeting_id=zoom_meeting_id,
        queued_at=datetime.now(UTC),
    )
    return (*queue, action)


async def end_and_delete(zoom_client: IZoomClient, *, zoom_meeting_id: int) -> None:
    """End the meeting, then delete it; deleting is what revokes access.

    Zoom refuses to delete a meeting in progress, so it is ended first; ending one that is not running is harmless.
    An error from "end" is only logged: the delete decides, and when it fails the caller retries both steps.
    A meeting missing in Zoom at either step means there is nothing left to do.
    """
    try:
        await zoom_client.end_meeting(zoom_meeting_id=zoom_meeting_id)
    except ZoomNotFoundError:
        logger.info(f"Zoom meeting {zoom_meeting_id} is already gone, nothing to end")
        return
    except Exception:
        logger.exception(f"Zoom meeting {zoom_meeting_id} was not ended, deleting it anyway")
        # Not ended, so waiting for it to end is pointless: one delete, and the caller retries both steps.
        await _delete_meeting(zoom_client, zoom_meeting_id=zoom_meeting_id, attempts=1)
        return
    await _delete_meeting(zoom_client, zoom_meeting_id=zoom_meeting_id, attempts=DELETE_AFTER_END_ATTEMPTS)


async def _delete_meeting(zoom_client: IZoomClient, *, zoom_meeting_id: int, attempts: int) -> None:
    """Delete the meeting, waiting out the moments it still counts as in progress after being ended."""
    for attempt in range(1, attempts + 1):
        try:
            await zoom_client.delete_meeting(zoom_meeting_id=zoom_meeting_id)
        except ZoomNotFoundError:
            logger.info(f"Zoom meeting {zoom_meeting_id} is already gone, nothing to delete")
            return
        except ZoomMeetingInProgressError:
            if attempt == attempts:
                raise
            logger.info(f"Zoom meeting {zoom_meeting_id} is still ending, deleting it again")
            await sleep(DELETE_AFTER_END_DELAY_SECONDS)
            continue
        return


def is_unfinished(meeting: ZoomMeetingDTO) -> bool:
    """Tell whether the row's meeting was never published: pending, or scheduled without links."""
    if meeting.status == ZoomMeetingStatus.PENDING:
        return True
    return meeting.status == ZoomMeetingStatus.SCHEDULED and meeting.links_published_at is None


def to_manual(meeting: ZoomMeetingDTO) -> ZoomMeetingDTO:
    """Turn an unfinished row into a manual-migration marker; its Zoom meeting, if any, goes to the cleanup queue."""
    return replace(
        meeting,
        status=ZoomMeetingStatus.MANUAL,
        host_user_id=None,
        zoom_meeting_id=None,
        organizer=None,
        client=None,
        links_published_at=None,
        pending_cleanup=queue_deletion(meeting.pending_cleanup, zoom_meeting_id=meeting.zoom_meeting_id),
    )


def _to_recreate(meeting: ZoomMeetingDTO, *, host_user_id: str) -> ZoomMeetingDTO:
    """Turn the row into a reservation for a new Zoom meeting; the old one goes to the cleanup queue."""
    return replace(
        meeting,
        host_user_id=host_user_id,
        status=ZoomMeetingStatus.PENDING,
        zoom_meeting_id=None,
        organizer=None,
        client=None,
        links_published_at=None,
        attempts=0,
        last_error=None,
        pending_cleanup=queue_deletion(meeting.pending_cleanup, zoom_meeting_id=meeting.zoom_meeting_id),
    )


def entry_url(join_url: str, *, page_url: str | None) -> str:
    """Wrap a Zoom join link into our page that lets the participant pick the browser or the Zoom app.

    The link goes after "#": browsers do not send that part, so the personal token reaches no server but Zoom's.
    """
    if not page_url:
        return join_url
    return f"{page_url}#{quote(join_url, safe='')}"


def _join_urls(meeting: ZoomMeetingDTO, *, page_url: str | None) -> MeetingLinksDTO:
    return MeetingLinksDTO(
        organizer_url=entry_url(meeting.organizer.join_url, page_url=page_url) if meeting.organizer else None,
        client_url=entry_url(meeting.client.join_url, page_url=page_url) if meeting.client else None,
    )


class MeetingController(IMeetingController):
    def __init__(
        self,
        *,
        booking_db: IBookingDatabaseAdapter,
        zoom_db: IZoomMeetingDatabaseAdapter,
        zoom_client: IZoomClient,
        shortener: IUrlShortener,
        cache: ICacheController,
        notification_controller: INotificationController,
        notification_state_controller: INotificationStateController,
        meeting_log: IMeetingLogController,
        settings: Settings,
    ) -> None:
        self.booking_db = booking_db
        self.zoom_db = zoom_db
        self.zoom_client = zoom_client
        self.shortener = shortener
        self.cache = cache
        self.notification_controller = notification_controller
        self.notification_state_controller = notification_state_controller
        self.meeting_log = meeting_log
        self.settings = settings
        self._cleanup_handlers: dict[CleanupKind, Callable[[CleanupActionDTO], Awaitable[None]]] = {
            CleanupKind.DELETE_MEETING: self._delete_meeting,
            CleanupKind.CANCEL_REGISTRANT: self._cancel_registrant,
        }

    async def create_meeting(self, *, booking: BookingDTO) -> MeetingLinksDTO:
        if booking.user is None or booking.client is None:
            logger.error(f"Booking {booking.uid} has no organizer or client, meeting is not created")
            return NO_LINKS
        # A rescheduled booking resumed by the repair job still has to take over the old booking's links.
        old_booking_uid = booking.from_reschedule or booking.uid
        async with hold_booking_locks(self.cache, booking_uids=[booking.uid]):
            if not await self._is_accepted(booking.uid):
                return NO_LINKS
            return await self._create_or_resume(booking=booking, old_booking_uid=old_booking_uid)

    async def reschedule_meeting(self, *, booking: BookingDTO) -> MeetingLinksDTO:
        if booking.user is None or booking.client is None:
            logger.error(f"Booking {booking.uid} has no organizer or client, meeting is not rescheduled")
            return NO_LINKS
        old_booking_uid = booking.from_reschedule or booking.uid
        async with hold_booking_locks(self.cache, booking_uids=[old_booking_uid, booking.uid]):
            if not await self._is_accepted(booking.uid):
                return NO_LINKS
            old = await self.zoom_db.get_by_booking_uid(old_booking_uid) if old_booking_uid != booking.uid else None
            if old is None:
                return await self._create_or_resume(booking=booking, old_booking_uid=old_booking_uid)
            new = await self.zoom_db.get_by_booking_uid(booking.uid)
            if old.status == ZoomMeetingStatus.MANUAL:
                await self._carry_manual_over(booking=booking, marker=old, new=new)
                return NO_LINKS
            # Only a finished meeting is moved; an unfinished one is dropped and the new booking starts afresh.
            if old.status != ZoomMeetingStatus.SCHEDULED or new is not None:
                await self._cancel_row(old)
                return await self._create_or_resume(booking=booking, old_booking_uid=old_booking_uid)
            if not await self._move(booking=booking, meeting=old):
                return NO_LINKS
            moved = await self.zoom_db.get_by_booking_uid(booking.uid)
            if moved is not None:
                await self._run_cleanup(moved)
            return await self._create_or_resume(booking=booking, old_booking_uid=old_booking_uid)

    async def _carry_manual_over(
        self,
        *,
        booking: BookingDTO,
        marker: ZoomMeetingDTO,
        new: ZoomMeetingDTO | None,
    ) -> None:
        """Move the manual-migration marker to the rescheduled booking, so the repair job leaves that one alone too."""
        if new is None:
            window_start, window_end = meeting_window(booking.start_time)
            moved = replace(marker, booking_uid=booking.uid, window_start=window_start, window_end=window_end)
            if await self.zoom_db.update(moved, expected_status=ZoomMeetingStatus.MANUAL) is None:
                logger.warning(f"Manual marker of booking {marker.booking_uid} changed before it was moved")
        if new is not None and is_unfinished(new):
            await self._turn_manual(new)
        await self._alert_manual(booking.uid)

    async def _turn_manual(self, meeting: ZoomMeetingDTO) -> None:
        saved = await self.zoom_db.update(to_manual(meeting), expected_status=meeting.status)
        if saved is None:
            logger.warning(f"Meeting for booking {meeting.booking_uid} changed before it was marked manual")
            return
        await self.meeting_log.record_bot(kind="marked_manual", booking_uid=meeting.booking_uid, meeting=saved)
        await self._run_cleanup(saved)

    async def _alert_manual(self, booking_uid: str) -> None:
        """Alert once per booking: its meeting and links are someone's to handle by hand, nothing is done here."""
        logger.warning(f"Booking {booking_uid} is left to manual migration, its meeting is not touched")
        if await self.notification_state_controller.was_notified(booking_uid, key=MANUAL_ALERT_KEY):
            return
        delivered = await self.notification_controller.notify_admins(
            f"Бронь {booking_uid} оставлена для ручной миграции на Zoom: встреча и ссылки автоматически не меняются, "
            f"обработайте изменение брони вручную",
        )
        if not delivered:
            return
        await self.notification_state_controller.mark_notified(
            booking_uid,
            ttl_seconds=MANUAL_ALERT_TTL_SECONDS,
            key=MANUAL_ALERT_KEY,
        )

    async def _is_accepted(self, booking_uid: str) -> bool:
        """Read the booking's status from Cal.com again; called under the booking lock, before any host or Zoom work.

        The caller's copy may predate a cancellation: the webhook body or the repair listing are snapshots, and a
        cancellation that finished in between leaves nothing else to stop the meeting from being made.
        """
        current = await self.booking_db.get_booking(booking_uid)
        if current is not None and current.status == ACCEPTED_BOOKING_STATUS:
            return True
        status = current.status if current else "missing"
        logger.warning(f"Booking {booking_uid} is {status} in Cal.com, its meeting is not touched")
        return False

    async def _move(self, *, booking: BookingDTO, meeting: ZoomMeetingDTO) -> bool:
        """Re-reserve the old row for the new uid and window; False when the caller must stop.

        That is when no host is free and the old row is dropped, or when the row was changed meanwhile.

        The own host keeps the meeting, its time is changed in Zoom before publishing (see _resume_publish);
        a busy one leaves a pending row for a new meeting.
        """
        window_start, window_end = meeting_window(booking.start_time)
        async with hold_lock(self.cache, key=HOST_ALLOCATION_LOCK_KEY, ttl_seconds=HOST_ALLOCATION_LOCK_TTL_SECONDS):
            windows = await self.zoom_db.get_active_windows(
                start=window_start - RECENT_HOST_GAP,
                end=window_end,
                exclude_booking_uid=meeting.booking_uid,
            )
            host = pick_host(
                hosts=[meeting.host_user_id],
                windows=windows,
                window_start=window_start,
                window_end=window_end,
            ) or pick_host(
                hosts=self.settings.zoom_host_user_ids,
                windows=windows,
                window_start=window_start,
                window_end=window_end,
            )
            moved = replace(
                meeting,
                booking_uid=booking.uid,
                window_start=window_start,
                window_end=window_end,
                links_published_at=None,
            )
            if host is not None and host != meeting.host_user_id:
                moved = _to_recreate(moved, host_user_id=host)
            saved = host is not None and await self.zoom_db.update(moved, expected_status=ZoomMeetingStatus.SCHEDULED)
        if host is None:
            await self._alert_no_host(booking)
            await self._cancel_row(meeting)
            return False
        if not saved:
            # Another handler owns the row now; acting on our copy would make a second meeting for this booking.
            logger.warning(f"Meeting for booking {meeting.booking_uid} changed before it was moved to {booking.uid}")
            return False
        await self.meeting_log.record_bot(
            kind="meeting_moved",
            booking_uid=booking.uid,
            meeting=moved,
            data={
                "from_booking_uid": meeting.booking_uid,
                "window_start": window_start.isoformat(),
                "host_changed": moved.host_user_id != meeting.host_user_id,
            },
        )
        return True

    async def reassign_organizer(self, *, booking: BookingDTO) -> tuple[str | None, BookingDTO]:
        """Move the meeting to the booking's organizer as it is under the lock, not as the caller saw it.

        The caller's booking is a snapshot (a webhook, a listing) and another reassignment may have landed since;
        acting on it would register a host who no longer holds the booking. Returns the link and the booking read.
        """
        async with hold_booking_locks(self.cache, booking_uids=[booking.uid]):
            current = await self.booking_db.get_booking(booking.uid)
            if current is None:
                logger.warning(f"Booking {booking.uid} is gone from Cal.com, its meeting is not touched")
                return None, booking
            return await self.reassign_organizer_locked(booking=current), current

    async def reassign_organizer_locked(self, *, booking: BookingDTO) -> str | None:
        """Do the Zoom part of a reassignment; the caller holds the lock and passes the booking read under it.

        The booking's status is not re-checked against Cal.com here beyond what the passed booking says.
        """
        if booking.user is None:
            logger.error(f"Booking {booking.uid} has no organizer, Zoom registrant is not reassigned")
            return None
        if booking.user.id == self.settings.booking_service_user_id:
            # The booking system's own account holds it only while a transfer is under way; it never joins Zoom.
            logger.info(f"Booking {booking.uid} is held by the service user, Zoom registrant is not reassigned")
            return None
        if booking.status != ACCEPTED_BOOKING_STATUS:
            logger.warning(f"Booking {booking.uid} is {booking.status} in Cal.com, its meeting is not touched")
            return None
        meeting = await self.zoom_db.get_by_booking_uid(booking.uid)
        if meeting is None:
            await self._alert_reassign_without_meeting(booking)
            return None
        old_booking_uid = booking.from_reschedule or booking.uid
        if not await self._drop_organizer(
            meeting=meeting,
            new_email=booking.user.email,
            old_booking_uid=old_booking_uid,
        ):
            return None
        links = await self._create_or_resume(booking=booking, old_booking_uid=old_booking_uid)
        return links.organizer_url

    async def published_link_locked(self, *, booking: BookingDTO) -> PublishedLinkDTO:
        """Whether the booking's current psychologist can already be given a link. Caller holds the booking lock.

        Reads the booking status and the meeting row; no Zoom call. "ready" needs the row published for the
        psychologist the booking has now, so a link of the previous psychologist is never handed to the new one.
        The link is read from Shortify (bounded by the client's timeout); when Shortify errors or has no such link
        the join url of the published row is returned instead. A row that is MANUAL, unpublished, missing or
        registered for someone else is "pending": the repair job may still make it ready, but callers must not
        wait on "pending" forever.
        """
        if booking.status != ACCEPTED_BOOKING_STATUS:
            return PublishedLinkDTO(state="gone", url=None)
        row = await self.zoom_db.get_by_booking_uid(booking.uid)
        if (
            row is None
            or booking.user is None
            or row.status != ZoomMeetingStatus.SCHEDULED
            or row.links_published_at is None
            or row.organizer is None
            or row.organizer.email != booking.user.email
        ):
            return PublishedLinkDTO(state="pending", url=None)
        url = await self.get_meeting_url(booking) or await self._url_without_shortener(booking, is_client=False)
        if url is None:
            return PublishedLinkDTO(state="pending", url=None)
        return PublishedLinkDTO(state="ready", url=url)

    async def _alert_reassign_without_meeting(self, booking: BookingDTO) -> None:
        # A booking under Zoom gets its meeting from the repair job, already registered for the new organizer.
        if self._is_repaired_without_row(booking):
            logger.warning(f"Booking {booking.uid} has no Zoom meeting yet, the repair job creates it")
            await self.notification_controller.notify_admins(
                f"Бронь {booking.uid}: Zoom-встреча ещё не создана, переназначение выполнит доделывание",
            )
            return
        logger.error(f"Booking {booking.uid} has no Zoom meeting, organizer must be reassigned by hand")
        await self.notification_controller.notify_admins(
            f"Бронь {booking.uid} без Zoom-встречи: переназначение организатора нужно сделать вручную",
        )

    def _is_repaired_without_row(self, booking: BookingDTO) -> bool:
        """Mirror the repair listing: a booking made before Zoom belongs to the migration script, not to the repair."""
        created_at = booking.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        return (
            booking.start_time >= self.settings.zoom_enabled_since
            and created_at >= self.settings.zoom_repair_created_since
        )

    async def _drop_organizer(self, *, meeting: ZoomMeetingDTO, new_email: str, old_booking_uid: str) -> bool:
        """Queue the old organizer's registration for cancelling and send the row back to pending.

        As pending, the usual create flow registers the new organizer and republishes, and a failure there is
        retried by the repair job like any unfinished creation. False means the reassignment must stop.
        """
        organizer = meeting.organizer
        if organizer is None or meeting.zoom_meeting_id is None or organizer.email == new_email:
            return True
        if meeting.status not in {ZoomMeetingStatus.PENDING, ZoomMeetingStatus.SCHEDULED}:
            return True
        # The old organizer keeps the short link; repointing it would let them into the new organizer's meeting.
        # Deleted before the row changes, so a retry after a crash still finds the organizer to drop. The
        # shortener swallows errors, hence the check: a link that survived would be repointed by the publish.
        # A rescheduled booking's link may still be under the old uid if the move was never published.
        if not await self._delete_links(meeting.booking_uid, old_booking_uid):
            logger.error(f"Short link of booking {meeting.booking_uid} was not deleted, organizer is not reassigned")
            await self._alert_stuck_link(booking_uid=meeting.booking_uid, new_email=new_email)
            return False
        action = CleanupActionDTO(
            kind=CleanupKind.CANCEL_REGISTRANT,
            zoom_meeting_id=meeting.zoom_meeting_id,
            queued_at=datetime.now(UTC),
            registrant_id=organizer.registrant_id,
            email=organizer.email,
        )
        dropped = replace(
            meeting,
            status=ZoomMeetingStatus.PENDING,
            organizer=None,
            links_published_at=None,
            pending_cleanup=(*meeting.pending_cleanup, action),
        )
        saved = await self.zoom_db.update(dropped, expected_status=meeting.status)
        if saved is None:
            logger.warning(f"Meeting for booking {meeting.booking_uid} changed while its organizer was reassigned")
            return False
        await self.meeting_log.record_bot(
            kind="organizer_reassigned",
            booking_uid=meeting.booking_uid,
            meeting=saved,
            data={"old_email": organizer.email, "new_email": new_email},
        )
        await self._run_cleanup(saved)
        return True

    async def _alert_stuck_link(self, *, booking_uid: str, new_email: str) -> None:
        """Alert once per booking and new organizer: the repair job may come back to an unfinished row many times.

        Cal.com does not resend the webhook, so without the alert nobody learns the new organizer has no link.
        """
        room = f"{booking_uid}:{new_email}"
        if await self.notification_state_controller.was_notified(room, key=STUCK_LINK_ALERT_KEY):
            return
        delivered = await self.notification_controller.notify_admins(
            f"Бронь {booking_uid}: не удалось удалить короткую ссылку прежнего организатора, "
            f"переназначение не выполнено — сделайте вручную",
        )
        if not delivered:
            return
        await self.notification_state_controller.mark_notified(
            room,
            ttl_seconds=STUCK_LINK_ALERT_TTL_SECONDS,
            key=STUCK_LINK_ALERT_KEY,
        )

    async def _delete_links(self, *external_ids: str) -> bool:
        """Delete the links that exist; True only when none of them is left or could be left."""
        for external_id in dict.fromkeys(external_ids):
            if await self._link_is_gone(external_id):
                continue
            await self.shortener.delete_url(external_id=external_id)
            if not await self._link_is_gone(external_id):
                return False
        return True

    async def _link_is_gone(self, external_id: str) -> bool:
        try:
            return await self.shortener.get_url(external_id=external_id) is None
        except UrlShortenerError:
            logger.exception(f"Could not check short link {external_id}")
            return False

    async def cancel_meeting(self, *, booking: BookingDTO) -> None:
        async with hold_booking_locks(self.cache, booking_uids=[booking.uid]):
            # The links of a cancelled booking must not stay alive, whatever happens to the row or Zoom.
            try:
                meeting = await self.zoom_db.get_by_booking_uid(booking.uid)
                if meeting is None:
                    await self._leave_tombstone(booking)
                    return
                await self._cancel_row(meeting)
            finally:
                await self.shortener.delete_url(external_id=booking.uid)
                await self.shortener.delete_url(external_id=f"{CLIENT_EXTERNAL_ID_PREFIX}{booking.uid}")

    async def _leave_tombstone(self, booking: BookingDTO) -> None:
        """Record the cancellation of a booking that has no row yet, so a create already under way or late stops."""
        window_start, window_end = meeting_window(booking.start_time)
        await self.zoom_db.insert_without_host(
            booking_uid=booking.uid,
            status=ZoomMeetingStatus.CANCELLED,
            window_start=window_start,
            window_end=window_end,
        )
        logger.info(f"Booking {booking.uid} cancelled before it had a meeting, tombstone left")

    async def _cancel_row(self, meeting: ZoomMeetingDTO) -> None:
        """Cancel an active row; its Zoom meeting, even a half-made pending one, goes to the cleanup queue."""
        if meeting.status not in {ZoomMeetingStatus.PENDING, ZoomMeetingStatus.SCHEDULED}:
            return
        cancelled = replace(
            meeting,
            status=ZoomMeetingStatus.CANCELLED,
            pending_cleanup=queue_deletion(meeting.pending_cleanup, zoom_meeting_id=meeting.zoom_meeting_id),
        )
        saved = await self.zoom_db.update(cancelled, expected_status=meeting.status)
        if saved is None:
            logger.warning(f"Meeting for booking {meeting.booking_uid} changed while it was cancelled")
            return
        logger.info(f"Meeting for booking {meeting.booking_uid} cancelled")
        await self.meeting_log.record_bot(kind="meeting_cancelled", booking_uid=meeting.booking_uid, meeting=saved)
        await self._run_cleanup(saved)

    async def _create_or_resume(self, *, booking: BookingDTO, old_booking_uid: str) -> MeetingLinksDTO:
        """Carry the booking's meeting on from whatever step a previous run stopped at. Caller holds the lock."""
        meeting = await self.zoom_db.get_by_booking_uid(booking.uid)
        # A row found here was left by an earlier run, which may have died right after Zoom created its meeting.
        resumed = meeting is not None
        if meeting is None:
            meeting = await self._reserve(booking)
        if meeting is None:
            return NO_LINKS
        if meeting.status == ZoomMeetingStatus.MANUAL:
            await self._alert_manual(booking.uid)
            return NO_LINKS
        meeting = await self._drop_stale_organizer(booking=booking, meeting=meeting, old_booking_uid=old_booking_uid)
        if meeting is None:
            return NO_LINKS
        if meeting.status == ZoomMeetingStatus.PENDING:
            scheduled = await self._schedule(booking=booking, meeting=meeting, resumed=resumed)
            if scheduled is None:
                return NO_LINKS
            # A meeting kept from an earlier run (a reassignment, a failed attempt) may still carry an old time:
            # e.g. a reschedule whose time change failed and was then reassigned. Only a fresh one is surely right.
            if scheduled.zoom_meeting_id == meeting.zoom_meeting_id:
                return await self._resume_publish(booking=booking, meeting=scheduled, old_booking_uid=old_booking_uid)
            return await self._publish(booking=booking, meeting=scheduled, old_booking_uid=old_booking_uid)
        if meeting.status != ZoomMeetingStatus.SCHEDULED:
            logger.warning(f"Meeting for booking {booking.uid} is {meeting.status}, nothing to create")
            return NO_LINKS
        if meeting.links_published_at is None:
            return await self._resume_publish(booking=booking, meeting=meeting, old_booking_uid=old_booking_uid)
        return await self._read_published_links(booking=booking, meeting=meeting)

    async def _drop_stale_organizer(
        self,
        *,
        booking: BookingDTO,
        meeting: ZoomMeetingDTO,
        old_booking_uid: str,
    ) -> ZoomMeetingDTO | None:
        """Make sure an unfinished row is not published for an organizer the booking no longer has; None to stop.

        A reschedule may change the organizer too (round-robin picks another one), and the moved row still holds
        the old organizer's registration: published as it is, the new organizer would join as the old one, who
        would keep access. A published row is left alone: its organizer changes only through reassign_organizer.
        """
        organizer = meeting.organizer
        if booking.user is None or organizer is None or not is_unfinished(meeting):
            return meeting
        if organizer.email == booking.user.email:
            return meeting
        logger.warning(f"Unfinished meeting of booking {booking.uid} is registered for another organizer, dropping it")
        if not await self._drop_organizer(
            meeting=meeting,
            new_email=booking.user.email,
            old_booking_uid=old_booking_uid,
        ):
            return None
        return await self.zoom_db.get_by_booking_uid(booking.uid)

    async def _resume_publish(
        self,
        *,
        booking: BookingDTO,
        meeting: ZoomMeetingDTO,
        old_booking_uid: str,
    ) -> MeetingLinksDTO:
        """Set the meeting time again before publishing a meeting that was not created in this call.

        Such a row may be a rescheduled one whose time change never reached Zoom; setting it again is harmless.
        Until the change succeeds the links stay unpublished, so the repair job comes back to it.
        """
        if meeting.zoom_meeting_id is None:
            return await self._recreate(booking=booking, meeting=meeting, old_booking_uid=old_booking_uid)
        try:
            await self.zoom_client.update_meeting_time(
                zoom_meeting_id=meeting.zoom_meeting_id,
                start_time=booking.start_time,
            )
        except ZoomNotFoundError:
            logger.warning(f"Zoom meeting {meeting.zoom_meeting_id} of {booking.uid} is gone, creating a new one")
            return await self._recreate(booking=booking, meeting=meeting, old_booking_uid=old_booking_uid)
        except ZoomError as error:
            logger.exception(f"Failed to set the time of Zoom meeting {meeting.zoom_meeting_id} of {booking.uid}")
            await self.meeting_log.record_bot(
                kind="zoom_error",
                booking_uid=booking.uid,
                meeting=meeting,
                data={"step": "update_meeting_time", "error": str(error)},
            )
            failed = replace(meeting, attempts=meeting.attempts + 1, last_error=str(error))
            if await self.zoom_db.update(failed, expected_status=ZoomMeetingStatus.SCHEDULED) is None:
                logger.warning(f"Meeting for booking {booking.uid} changed while its time was being set")
            return _join_urls(meeting, page_url=self.settings.zoom_join_page_url)
        return await self._publish(booking=booking, meeting=meeting, old_booking_uid=old_booking_uid)

    async def _recreate(self, *, booking: BookingDTO, meeting: ZoomMeetingDTO, old_booking_uid: str) -> MeetingLinksDTO:
        """Replace a scheduled meeting that is gone in Zoom with a new one on the same host."""
        recreated = _to_recreate(meeting, host_user_id=meeting.host_user_id)
        if await self.zoom_db.update(recreated, expected_status=ZoomMeetingStatus.SCHEDULED) is None:
            logger.warning(f"Meeting for booking {booking.uid} changed while it was being recreated")
            return NO_LINKS
        await self.meeting_log.record_bot(kind="meeting_recreated", booking_uid=booking.uid, meeting=meeting)
        return await self._create_or_resume(booking=booking, old_booking_uid=old_booking_uid)

    async def _reserve(self, booking: BookingDTO) -> ZoomMeetingDTO | None:
        """Pick a host and write the pending row; no Zoom calls under the allocation lock."""
        try:
            await self._warn_if_unprotected(booking)
        # Only a warning: whatever breaks here, the meeting is still made.
        except Exception:
            logger.exception(f"Could not check the Zoom license limit of booking {booking.uid}")
        window_start, window_end = meeting_window(booking.start_time)
        async with hold_lock(self.cache, key=HOST_ALLOCATION_LOCK_KEY, ttl_seconds=HOST_ALLOCATION_LOCK_TTL_SECONDS):
            # Widened by the recent gap so pick_host also sees meetings that have just ended.
            windows = await self.zoom_db.get_active_windows(start=window_start - RECENT_HOST_GAP, end=window_end)
            host = pick_host(
                hosts=self.settings.zoom_host_user_ids,
                windows=windows,
                window_start=window_start,
                window_end=window_end,
            )
            if host is not None:
                return await self.zoom_db.insert_pending(
                    booking_uid=booking.uid,
                    host_user_id=host,
                    window_start=window_start,
                    window_end=window_end,
                )
        await self._alert_no_host(booking)
        return None

    async def _warn_if_unprotected(self, booking: BookingDTO) -> None:
        """Alert once a week per event type whose bookings Cal.com does not count against Zoom licenses.

        Cal.com hides a slot and refuses a booking only for event types that use a license, within a team that has
        a limit. Any other booking still takes one of our hosts and can leave a counted one without a meeting.
        """
        event_type = (
            await self.booking_db.get_event_type_license(booking.event_type_id)
            if booking.event_type_id is not None
            else None
        )
        if event_type is not None and event_type.uses_zoom_license and event_type.team_limit is not None:
            return
        name = event_type.slug if event_type else "неизвестен"
        room = f"event_type:{booking.event_type_id}"
        logger.warning(f"Booking {booking.uid} of event type {booking.event_type_id} is not limited by Zoom licenses")
        if await self.notification_state_controller.was_notified(room, key=UNPROTECTED_ALERT_KEY):
            return
        delivered = await self.notification_controller.notify_admins(
            f"Тип события «{html.escape(name)}» (id {booking.event_type_id}, бронь {booking.uid}) не ограничен "
            f"лицензиями Zoom в Cal.com: его брони занимают хост, но Cal.com их не считает и может пропустить "
            f"лишнюю бронь. Включите типу события usesZoomLicense и задайте команде zoomLicenseLimit",
        )
        if not delivered:
            return
        await self.notification_state_controller.mark_notified(
            room,
            ttl_seconds=UNPROTECTED_ALERT_TTL_SECONDS,
            key=UNPROTECTED_ALERT_KEY,
        )

    async def _alert_no_host(self, booking: BookingDTO) -> None:
        """Alert once per booking: the repair job tries it again every minute until its window ends."""
        message = f"No free Zoom host for booking {booking.uid} starting at {booking.start_time.isoformat()}"
        if await self.notification_state_controller.was_notified(booking.uid, key=NO_HOST_ALERT_KEY):
            logger.warning(message)
            return
        logger.error(message)
        await self.meeting_log.record_bot(
            kind="no_free_host",
            booking_uid=booking.uid,
            data={"start_time": booking.start_time.isoformat()},
        )
        delivered = await self.notification_controller.notify_admins(
            f"Нет свободного хоста Zoom для брони {booking.uid} "
            f"(начало {booking.start_time:%d.%m.%Y %H:%M} UTC). Встреча не создана, у участников нет ссылки — "
            f"освободите хост или создайте встречу вручную.",
        )
        # Undelivered, it is tried again on the next attempt instead of being silenced for a day.
        if not delivered:
            return
        await self.notification_state_controller.mark_notified(
            booking.uid,
            ttl_seconds=NO_HOST_ALERT_TTL_SECONDS,
            key=NO_HOST_ALERT_KEY,
        )

    async def _schedule(
        self,
        *,
        booking: BookingDTO,
        meeting: ZoomMeetingDTO,
        resumed: bool,
    ) -> ZoomMeetingDTO | None:
        """Create the Zoom meeting and both registrations for a pending row; None if it did not get scheduled.

        Steps already done by an earlier attempt are skipped, so a retry does not leave a second meeting behind.
        """
        progress, error = await self._create_zoom_parts(booking=booking, meeting=meeting, resumed=resumed)
        if error is not None:
            await self.meeting_log.record_bot(
                kind="zoom_error",
                booking_uid=booking.uid,
                meeting=progress,
                data={"step": "create_meeting", "error": str(error)},
            )
            failed = replace(progress, attempts=progress.attempts + 1, last_error=str(error))
            if await self.zoom_db.update(failed, expected_status=ZoomMeetingStatus.PENDING) is None:
                await self._abandon_zoom_meeting(booking_uid=booking.uid, zoom_meeting_id=progress.zoom_meeting_id)
            return None
        scheduled = replace(progress, status=ZoomMeetingStatus.SCHEDULED, links_published_at=None, last_error=None)
        saved = await self.zoom_db.update(scheduled, expected_status=ZoomMeetingStatus.PENDING)
        if saved is None:
            logger.warning(f"Meeting for booking {booking.uid} changed while it was being created")
            await self._abandon_zoom_meeting(booking_uid=booking.uid, zoom_meeting_id=scheduled.zoom_meeting_id)
            return None
        logger.info(f"Zoom meeting {saved.zoom_meeting_id} scheduled for booking {booking.uid}")
        await self.meeting_log.record_bot(
            kind="meeting_created",
            booking_uid=booking.uid,
            meeting=saved,
            data={
                "host_user_id": saved.host_user_id,
                "zoom_meeting_id": saved.zoom_meeting_id,
                "window_start": saved.window_start.isoformat(),
                "window_end": saved.window_end.isoformat(),
            },
        )
        return saved

    async def _create_zoom_parts(
        self,
        *,
        booking: BookingDTO,
        meeting: ZoomMeetingDTO,
        resumed: bool,
    ) -> tuple[ZoomMeetingDTO, ZoomError | None]:
        progress, error = await self._try_create_zoom_parts(booking=booking, meeting=meeting, search_lost=resumed)
        if not isinstance(error, ZoomNotFoundError) or meeting.zoom_meeting_id is None:
            return progress, error
        # The meeting saved by an earlier attempt is gone in Zoom; retrying it would fail until the window ends.
        # No search here: the host's list may still show the very meeting that has just answered "not found".
        logger.warning(f"Zoom meeting {meeting.zoom_meeting_id} of booking {booking.uid} is gone, creating a new one")
        fresh = replace(meeting, zoom_meeting_id=None, organizer=None, client=None)
        return await self._try_create_zoom_parts(booking=booking, meeting=fresh, search_lost=False)

    async def _try_create_zoom_parts(
        self,
        *,
        booking: BookingDTO,
        meeting: ZoomMeetingDTO,
        search_lost: bool,
    ) -> tuple[ZoomMeetingDTO, ZoomError | None]:
        """Return what got created even on failure, so it is saved and not created twice."""
        progress = meeting
        try:
            zoom_meeting_id = progress.zoom_meeting_id
            if zoom_meeting_id is None and search_lost:
                zoom_meeting_id = await self._find_lost_meeting(booking=booking, meeting=progress)
            topic = zoom_topic(booking=booking, settings=self.settings)
            is_kept = zoom_meeting_id is not None
            if zoom_meeting_id is None:
                zoom_meeting_id = await self.zoom_client.create_meeting(
                    host_user_id=progress.host_user_id,
                    topic=topic,
                    start_time=booking.start_time,
                    agenda=f"{AGENDA_PREFIX}{booking.uid}",
                )
            progress = replace(progress, zoom_meeting_id=zoom_meeting_id)
            if progress.organizer is None and booking.user is not None:
                # A kept meeting gets a new organizer after a reassignment, and its topic names the old one.
                # Renamed before the registration: a failure leaves the row without an organizer, so a retry
                # comes back here.
                if is_kept:
                    await self.zoom_client.update_meeting_topic(zoom_meeting_id=zoom_meeting_id, topic=topic)
                organizer = await self.zoom_client.add_registrant(
                    zoom_meeting_id=zoom_meeting_id,
                    email=booking.user.email,
                    name=booking.user.name,
                )
                progress = replace(progress, organizer=organizer)
            if progress.client is None and booking.client is not None:
                client = await self.zoom_client.add_registrant(
                    zoom_meeting_id=zoom_meeting_id,
                    email=booking.client.email,
                    name=booking.client.name,
                )
                progress = replace(progress, client=client)
        except ZoomError as error:
            logger.exception(f"Failed to create Zoom meeting for booking {booking.uid}")
            return progress, error
        return progress, None

    async def _find_lost_meeting(self, *, booking: BookingDTO, meeting: ZoomMeetingDTO) -> int | None:
        """Find the meeting an earlier run may have left in Zoom: created there, the answer lost or never saved here.

        Creating again would leave that one on the host for good. A meeting already queued for deletion is not
        taken back. When the list cannot be read the meeting is created anyway: a possible stray meeting on the
        host costs less than a booking that never gets one.
        """
        try:
            found = await self.zoom_client.find_meetings(
                host_user_id=meeting.host_user_id,
                agenda=f"{AGENDA_PREFIX}{booking.uid}",
            )
        except ZoomError:
            logger.exception(f"Could not look for a lost Zoom meeting of booking {booking.uid}, creating a new one")
            return None
        queued = {item.zoom_meeting_id for item in meeting.pending_cleanup if item.kind == CleanupKind.DELETE_MEETING}
        lost = [zoom_meeting_id for zoom_meeting_id in found if zoom_meeting_id not in queued]
        if not lost:
            return None
        logger.warning(f"Zoom meeting {lost[0]} of booking {booking.uid} was left by an earlier attempt, taking it")
        return lost[0]

    async def _abandon_zoom_meeting(self, *, booking_uid: str, zoom_meeting_id: int | None) -> None:
        """Queue a meeting created for a row that moved on (e.g. cancelled meanwhile) for deletion."""
        if zoom_meeting_id is None:
            return
        # The row may have moved on to a newer writer that still uses this very meeting; it must stay. Looked up by
        # the meeting, not by our uid: a reschedule moves the row, meeting included, to the new booking's uid.
        owner = await self.zoom_db.get_by_zoom_meeting_id(zoom_meeting_id)
        if owner is not None and owner.status in {ZoomMeetingStatus.PENDING, ZoomMeetingStatus.SCHEDULED}:
            logger.warning(f"Zoom meeting {zoom_meeting_id} is still used by booking {owner.booking_uid}, kept")
            return
        current = await self.zoom_db.get_by_booking_uid(booking_uid)
        if current is None:
            logger.error(f"Zoom meeting {zoom_meeting_id} of booking {booking_uid} has no row, deleting it right away")
            await self._run_cleanup_action(
                CleanupActionDTO(
                    kind=CleanupKind.DELETE_MEETING,
                    zoom_meeting_id=zoom_meeting_id,
                    queued_at=datetime.now(UTC),
                ),
            )
            return
        queue = queue_deletion(current.pending_cleanup, zoom_meeting_id=zoom_meeting_id)
        if queue != current.pending_cleanup:
            saved = await self.zoom_db.update(replace(current, pending_cleanup=queue), expected_status=current.status)
            if saved is None:
                logger.error(f"Could not queue deletion of Zoom meeting {zoom_meeting_id} of booking {booking_uid}")
                return
            current = saved
        await self._run_cleanup(current)

    async def run_cleanup(self, *, booking_uid: str) -> int:
        async with hold_booking_locks(self.cache, booking_uids=[booking_uid]):
            meeting = await self.zoom_db.get_by_booking_uid(booking_uid)
            if meeting is None:
                return 0
            cleaned = await self._run_cleanup(meeting)
        return len(meeting.pending_cleanup) - len(cleaned.pending_cleanup)

    async def _run_cleanup(self, meeting: ZoomMeetingDTO) -> ZoomMeetingDTO:
        """Try every queued cleanup item, keep the failed ones and save the rest of the queue.

        Returns the row as it is stored: when the save loses to a concurrent change the caller must not write the
        shortened queue back, or the change would be overwritten; the done items count as not done and are retried.
        """
        if not meeting.pending_cleanup:
            return meeting
        remaining = tuple([action for action in meeting.pending_cleanup if not await self._run_cleanup_action(action)])
        if len(remaining) == len(meeting.pending_cleanup):
            return meeting
        saved = await self.zoom_db.update(replace(meeting, pending_cleanup=remaining), expected_status=meeting.status)
        if saved is None:
            logger.warning(f"Meeting for booking {meeting.booking_uid} changed during cleanup")
            return meeting
        return saved

    async def _run_cleanup_action(self, action: CleanupActionDTO) -> bool:
        """Return True when the item is done; a missing meeting or registrant counts as done."""
        try:
            await self._cleanup_handlers[action.kind](action)
        except ZoomNotFoundError:
            logger.info(f"Zoom meeting {action.zoom_meeting_id} already gone for cleanup {action.kind}")
        except ZoomError:
            logger.exception(f"Cleanup {action.kind} of Zoom meeting {action.zoom_meeting_id} failed")
            return False
        return True

    async def _delete_meeting(self, action: CleanupActionDTO) -> None:
        await end_and_delete(self.zoom_client, zoom_meeting_id=action.zoom_meeting_id)
        # Only the Zoom ID is known here; the log resolves the owning row from it.
        await self.meeting_log.record(
            MeetingLogEntryDTO(
                occurred_at=datetime.now(UTC),
                source=MeetingLogSource.BOT,
                kind="meeting_deleted",
                zoom_meeting_id=action.zoom_meeting_id,
                data={"zoom_meeting_id": action.zoom_meeting_id},
            ),
        )

    async def _cancel_registrant(self, action: CleanupActionDTO) -> None:
        if not action.registrant_id or not action.email:
            logger.error(f"Cleanup of Zoom meeting {action.zoom_meeting_id} has no registrant to cancel, dropping it")
            return
        await self.zoom_client.cancel_registrant(
            zoom_meeting_id=action.zoom_meeting_id,
            registrant_id=action.registrant_id,
            email=action.email,
        )

    async def _publish(self, *, booking: BookingDTO, meeting: ZoomMeetingDTO, old_booking_uid: str) -> MeetingLinksDTO:
        """Point both short links at the Zoom join urls; links_published_at only when Shortify gave both."""
        if meeting.organizer is None or meeting.client is None:
            logger.error(f"Meeting for booking {booking.uid} has no registrants to publish")
            return NO_LINKS
        if not await self._still_owned(meeting):
            return NO_LINKS
        organizer_url, organizer_written = await self._publish_link(
            meeting=meeting,
            registrant=meeting.organizer,
            new_external_id=booking.uid,
            old_external_id=old_booking_uid,
        )
        client_url, client_written = await self._publish_link(
            meeting=meeting,
            registrant=meeting.client,
            new_external_id=f"{CLIENT_EXTERNAL_ID_PREFIX}{booking.uid}",
            old_external_id=f"{CLIENT_EXTERNAL_ID_PREFIX}{old_booking_uid}",
        )
        if not await self._still_owned(meeting):
            # Our write may have landed after the new owner's and pointed its link at a revoked registration.
            # A write without a url counts too: Shortify may have applied it and only the answer got lost.
            if organizer_written or client_written:
                await self._republish_later(booking.uid)
            return NO_LINKS
        if organizer_url is None or client_url is None:
            # The repair job retries later; this notification still gets a working direct link.
            logger.warning(f"Short links for booking {booking.uid} are not published, sending Zoom links directly")
            direct = _join_urls(meeting, page_url=self.settings.zoom_join_page_url)
            return MeetingLinksDTO(
                organizer_url=organizer_url or direct.organizer_url,
                client_url=client_url or direct.client_url,
            )
        await self._ensure_metadata_sync(booking.uid)
        await self.booking_db.update_booking_meeting_url(
            booking_uid=booking.uid,
            url=organizer_url,
            metadata_key=ORGANIZER_URL_METADATA_KEY,
        )
        await self.booking_db.update_booking_meeting_url(
            booking_uid=booking.uid,
            url=client_url,
            metadata_key=CLIENT_URL_METADATA_KEY,
        )
        published = replace(meeting, links_published_at=datetime.now(UTC))
        if await self.zoom_db.update(published, expected_status=ZoomMeetingStatus.SCHEDULED) is None:
            logger.warning(f"Meeting for booking {booking.uid} changed while its links were published")
            await self._republish_later(booking.uid)
            return MeetingLinksDTO(organizer_url=organizer_url, client_url=client_url)
        await self.meeting_log.record_bot(
            kind="links_published",
            booking_uid=booking.uid,
            meeting=meeting,
            data={"organizer_url": organizer_url, "client_url": client_url},
        )
        return MeetingLinksDTO(organizer_url=organizer_url, client_url=client_url)

    async def _republish_later(self, booking_uid: str) -> None:
        """Hand the booking's links back to the repair job after a stale publish may have overwritten them.

        The repair job republishes a scheduled row without links_published_at under the booking lock. The version
        bump also fails the new owner's own "published" write if it is still under way, so the row stays unpublished.
        """
        current = await self.zoom_db.get_by_booking_uid(booking_uid)
        if current is None or current.status != ZoomMeetingStatus.SCHEDULED:
            return
        unpublished = replace(current, links_published_at=None)
        if await self.zoom_db.update(unpublished, expected_status=ZoomMeetingStatus.SCHEDULED) is None:
            logger.error(f"Links of booking {booking_uid} may be stale and could not be handed to the repair job")
            return
        logger.warning(f"Links of booking {booking_uid} may be overwritten by a stale handler, left to the repair job")

    async def _still_owned(self, meeting: ZoomMeetingDTO) -> bool:
        """Check the row was not changed since this copy was read, before acting on the copy outside the DB.

        The booking lock may expire during slow Zoom calls and a newer handler may take the row over; the version
        check of the update stops the stale writer only at its next write, after the short links were touched.
        """
        current = await self.zoom_db.get_by_booking_uid(meeting.booking_uid)
        if current is not None and current.id == meeting.id and current.version == meeting.version:
            return True
        logger.warning(f"Meeting for booking {meeting.booking_uid} was changed by another handler, left to it")
        return False

    async def _publish_link(
        self,
        *,
        meeting: ZoomMeetingDTO,
        registrant: ZoomRegistrantDTO,
        new_external_id: str,
        old_external_id: str,
    ) -> tuple[str | None, bool]:
        """Return the short url, or None, and whether a write was sent to Shortify, whatever its outcome."""
        not_before = meeting.window_start.timestamp()
        expires_at = meeting.window_end.timestamp()
        # The new id is checked too: an earlier, partly failed publish may have renamed this link already.
        for existing_external_id in dict.fromkeys((old_external_id, new_external_id)):
            try:
                existing_url = await self.shortener.get_url(external_id=existing_external_id)
            except UrlShortenerError as error:
                # Creating a link now could leave people with a dead one; the repair job publishes later.
                logger.exception(f"Could not look up short link {existing_external_id}, it is not published")
                await self._log_shortener_failure(
                    meeting=meeting,
                    step="get",
                    external_id=existing_external_id,
                    error=str(error),
                )
                return None, False
            # Checked right before the write: the lookups above may outlast the booking lock.
            if not await self._still_owned(meeting):
                return None, False
            if existing_url is not None:
                url = await self.shortener.update_url_data(
                    long_url=entry_url(registrant.join_url, page_url=self.settings.zoom_join_page_url),
                    expires_at=expires_at,
                    not_before=not_before,
                    new_external_id=new_external_id,
                    old_external_id=existing_external_id,
                )
                if url is None:
                    await self._log_shortener_failure(meeting=meeting, step="update", external_id=new_external_id)
                return url, True
        url = await self.shortener.create_url(
            long_url=entry_url(registrant.join_url, page_url=self.settings.zoom_join_page_url),
            expires_at=expires_at,
            not_before=not_before,
            external_id=new_external_id,
        )
        if url is None:
            await self._log_shortener_failure(meeting=meeting, step="create", external_id=new_external_id)
        return url, True

    async def _log_shortener_failure(
        self,
        *,
        meeting: ZoomMeetingDTO,
        step: str,
        external_id: str,
        error: str | None = None,
    ) -> None:
        """Log which Shortify call failed, never the join url it carried; a failed write has no error text.

        The repair job retries every minute during an outage, so the same failure is one entry counting repeats.
        The row version is in the key: it changes once the links are published, so a later outage is a new entry.
        """
        data = {"step": step, "external_id": external_id}
        if error is not None:
            data["error"] = error
        error_digest = hashlib.sha256((error or "").encode()).hexdigest()[:16]
        await self.meeting_log.record_bot(
            kind="shortener_error",
            booking_uid=meeting.booking_uid,
            meeting=meeting,
            data=data,
            repeat_key=f"{meeting.id}:{meeting.version}:{external_id}:{step}:{error_digest}",
        )

    async def _read_published_links(self, *, booking: BookingDTO, meeting: ZoomMeetingDTO) -> MeetingLinksDTO:
        organizer_url = await self.get_meeting_url(booking)
        client_url = await self.get_meeting_url(booking, external_id_prefix=CLIENT_EXTERNAL_ID_PREFIX)
        direct = _join_urls(meeting, page_url=self.settings.zoom_join_page_url)
        return MeetingLinksDTO(
            organizer_url=organizer_url or direct.organizer_url,
            client_url=client_url or direct.client_url,
        )

    async def get_meeting_url(self, booking: BookingDTO, external_id_prefix: str = "") -> str | None:
        external_id = f"{external_id_prefix}{booking.uid}"
        try:
            return await self.shortener.get_url(external_id=external_id)
        except UrlShortenerError:
            logger.exception(f"Could not read short link {external_id}")
        return await self._url_without_shortener(
            booking,
            is_client=external_id_prefix == CLIENT_EXTERNAL_ID_PREFIX,
        )

    async def _url_without_shortener(self, booking: BookingDTO, *, is_client: bool) -> str | None:
        """Find a link that works while Shortify cannot be asked; None only when the meeting is not ready yet.

        The caller tells a participant without a link that it comes later, and only the repair job sends it then.
        The repair job never returns to a published meeting or to one it does not own, so those must get a link now.
        """
        row = await self.zoom_db.get_by_booking_uid(booking.uid)
        if row is None and self._is_repaired_without_row(booking):
            # Ours, only not made yet: the metadata holds at most Cal.com's own video link, never a Zoom one.
            return None
        if row is None or row.status == ZoomMeetingStatus.MANUAL:
            # Not our meeting (before Zoom or migrated by hand): the short link itself is kept in Cal.com's metadata.
            metadata = booking.metadata if isinstance(booking.metadata, dict) else {}
            return metadata.get(CLIENT_URL_METADATA_KEY if is_client else ORGANIZER_URL_METADATA_KEY) or None
        if row.status != ZoomMeetingStatus.SCHEDULED or row.links_published_at is None:
            return None
        registrant = row.client if is_client else row.organizer
        if registrant is None:
            return None
        return entry_url(registrant.join_url, page_url=self.settings.zoom_join_page_url)

    async def _ensure_metadata_sync(self, uid: str) -> None:
        """Wait until Cal.com has written its own metadata, so our merge is not overwritten.

        Checked before sleeping: the client link is written right after the organizer's,
        and by then the metadata is filled in for sure - there is nothing to wait for.
        """
        if await self._has_metadata(uid):
            return
        for _ in range(METADATA_WAIT_ATTEMPTS):
            await sleep(METADATA_WAIT_DELAY)
            if await self._has_metadata(uid):
                return

    async def _has_metadata(self, uid: str) -> bool:
        booking = await self.booking_db.get_booking(uid)
        return bool(booking and booking.metadata and str(booking.metadata) != "{}")
