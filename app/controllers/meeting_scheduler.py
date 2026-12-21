import hashlib
import html
import json
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from app.clients.zoom_client.exceptions import ZoomError
from app.controllers.club_access import CLUB_RESULT_KEYS
from app.controllers.locks import LockTimeoutError, hold_booking_locks
from app.controllers.meet_notification_state import (
    MEETING_LINK_PENDING_KEY,
    MEETING_LINK_SENT_KEY,
    meeting_link_room,
    meeting_link_ttl_seconds,
)
from app.controllers.meeting import ACCEPTED_BOOKING_STATUS, end_and_delete, meeting_window, queue_deletion
from app.dtos import (
    BookingDTO,
    CleanupActionDTO,
    MeetingLinksDTO,
    TriggerEvent,
    ZoomLicenseLimitDTO,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
)
from app.interfaces.booking import IBookingDatabaseAdapter
from app.interfaces.cache import ICacheController
from app.interfaces.club_access import IClubAccessController
from app.interfaces.meeting import (
    IMeetingController,
    IMeetingDashboardController,
    IMeetingLogController,
    IMeetingSchedulerController,
    INotificationStateController,
)
from app.interfaces.notification import INotificationController
from app.interfaces.zoom import IMeetingLogDatabaseAdapter, IZoomClient, IZoomMeetingDatabaseAdapter
from app.settings import Settings


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


logger = structlog.get_logger(__name__)

CLOSE_ALERT_DELAY = timedelta(minutes=5)
CLEANUP_ALERT_DELAY = timedelta(minutes=5)
# A booking whose row was touched less than this ago may still be in the hands of its webhook.
REPAIR_SETTLE_DELAY = timedelta(minutes=5)
URGENT_REPAIR_BEFORE_START = timedelta(hours=1)
# Close to the start the usual delay may be all the time left; the booking lock still keeps the webhook's work safe.
URGENT_REPAIR_SETTLE_DELAY = timedelta(minutes=1)

ENDING_SOON_WARNING = timedelta(minutes=5)
# The text says "in 5 minutes": after missed ticks a warning this late would mislead more than help.
ENDING_SOON_MIN_LEFT = timedelta(minutes=3)

MEETING_STARTED_KIND = "meeting_started"
ENDING_SOON_KEY = "zoom_ending_soon"
CLOSE_ALERT_KEY = "zoom_close_alert"
CLEANUP_ALERT_KEY = "zoom_cleanup_alert"
REPAIR_ALERT_KEY = "zoom_repair_alert"
LICENSE_CONFIG_ALERT_KEY = "zoom_license_config_alert"
TICK_RESULT_KEYS = ("warned", "closed", "cleaned", "polled", "collected", "repaired", *CLUB_RESULT_KEYS)
ALERT_TTL_SECONDS = 24 * 60 * 60
# Restored meetings whose admin alert was not delivered yet, as a JSON list of booking uids.
UNANNOUNCED_REPAIRS_CACHE_KEY = "zoom:unannounced_repairs"


def license_config_problem(*, limits: list[ZoomLicenseLimitDTO], hosts: int) -> str | None:
    """Describe why Cal.com's Zoom license limit cannot keep bookings within our hosts, or None when it can.

    Cal.com counts licenses per team, while the hosts are shared by all bookings: the team limits must add up to
    no more than the hosts.
    """
    if not limits:
        return "ни у одного типа события не включён учёт лицензий, Cal.com не ограничивает брони"
    unlimited = [html.escape(limit.team_slug) for limit in limits if limit.limit is None]
    if unlimited:
        return f"у команд {', '.join(unlimited)} не задан zoomLicenseLimit, их брони не ограничены"
    total = sum(limit.limit or 0 for limit in limits)
    if total > hosts:
        return f"сумма лимитов команд ({total}) больше числа хостов Zoom ({hosts})"
    return None


def _is_published(row: ZoomMeetingDTO | None) -> bool:
    return row is not None and row.status == ZoomMeetingStatus.SCHEDULED and row.links_published_at is not None


class MeetingSchedulerController(IMeetingSchedulerController):
    """Work driven by an external cron once a minute: close finished meetings, retry cleanups, repair bookings.

    Every row is handled under its booking lock and read again once locked: a webhook may have rescheduled or
    cancelled it between the listing and the lock.
    """

    def __init__(
        self,
        *,
        zoom_db: IZoomMeetingDatabaseAdapter,
        zoom_client: IZoomClient,
        booking_db: IBookingDatabaseAdapter,
        meeting_controller: IMeetingController,
        notification_controller: INotificationController,
        notification_state_controller: INotificationStateController,
        cache: ICacheController,
        meeting_log: IMeetingLogController,
        log_db: IMeetingLogDatabaseAdapter,
        dashboard: IMeetingDashboardController,
        club_access: IClubAccessController,
        settings: Settings,
    ) -> None:
        self.zoom_db = zoom_db
        self.zoom_client = zoom_client
        self.booking_db = booking_db
        self.meeting_controller = meeting_controller
        self.notification_controller = notification_controller
        self.notification_state_controller = notification_state_controller
        self.cache = cache
        self.meeting_log = meeting_log
        self.log_db = log_db
        self.dashboard = dashboard
        self.club_access = club_access
        self.settings = settings

    async def tick(self, *, now: datetime) -> dict[str, int]:
        # Cleanup runs after close, so the deletion queued for an expired pending row is tried in the same tick.
        # Dashboard polling and collection are one step: they share one lock and one time budget.
        # A step is named by the result keys it fills, so a failure in the log points at the zero it caused.
        parts: dict[str, Callable[[datetime], Awaitable[dict[str, int]]]] = {
            # First: the steps below wait for Zoom, and this message is only worth sending on time.
            "warned": self._warn_ending_soon,
            "closed": self._close_due,
            "cleaned": self._clean_up,
            "polled/collected": self._read_dashboard,
            "repaired": self._repair,
        }
        result = dict.fromkeys(TICK_RESULT_KEYS, 0)
        for name, part in parts.items():
            try:
                result.update(await part(now))
            except Exception:
                logger.exception(f"Meeting scheduler step {name} failed")
        try:
            await self._check_license_config()
        except Exception:
            logger.exception("Zoom license limit check failed")
        # Last: it may take long and has its own lock and budget. The controller decides by its switches whether
        # to work; with the club off it returns zero counters. A failure here leaves the zeros in the result.
        try:
            result.update(await self.club_access.run(now=now))
        except Exception as error:  # noqa: BLE001
            # The class name only: the message of a database or network error may carry data about people.
            logger.error(f"Meeting scheduler step club failed: {type(error).__name__}")  # noqa: TRY400
        logger.info(f"Meeting scheduler tick done: {result}")
        return result

    async def _read_dashboard(self, now: datetime) -> dict[str, int]:
        result = await self.dashboard.run(now=now)
        return {"polled": result.polled, "collected": result.collected}

    async def _check_license_config(self) -> None:
        """Cal.com's license limit is the first guard against more meetings than hosts; tell when it cannot hold."""
        limits = await self.booking_db.get_zoom_license_limits()
        problem = license_config_problem(limits=limits, hosts=len(self.settings.zoom_host_user_ids))
        if problem is None:
            return
        logger.error(f"Zoom license limit in Cal.com cannot hold: {problem}")
        # Keyed by the problem itself, so a different one is reported at once instead of after a day.
        digest = hashlib.sha256(problem.encode()).hexdigest()[:16]
        await self._alert_once(
            room=f"license_config:{digest}",
            key=LICENSE_CONFIG_ALERT_KEY,
            text=f"Лимит лицензий Zoom в Cal.com не защищает от лишних броней: {problem}. "
            f"Хостов Zoom у бота: {len(self.settings.zoom_host_user_ids)}",
        )

    async def _warn_ending_soon(self, now: datetime) -> dict[str, int]:
        warned = 0
        for meeting in await self.zoom_db.get_in_window(now=now):
            if not ENDING_SOON_MIN_LEFT <= meeting.window_end - now <= ENDING_SOON_WARNING:
                continue
            try:
                warned += await self._warn_organizer(meeting=meeting)
            except Exception:
                logger.exception(f"Failed to warn that the meeting of booking {meeting.booking_uid} ends soon")
        return {"warned": warned}

    async def _warn_organizer(self, *, meeting: ZoomMeetingDTO) -> bool:
        # Keyed by the end as well: a meeting moved to another time is warned about again.
        room = f"{meeting.booking_uid}:{meeting.window_end.isoformat()}"
        if await self.notification_state_controller.was_notified(room, key=ENDING_SOON_KEY):
            return False
        booking = await self.booking_db.get_booking(meeting.booking_uid)
        if booking is None or booking.status != ACCEPTED_BOOKING_STATUS or booking.user is None:
            logger.info(f"Booking {meeting.booking_uid} has nobody to warn that its meeting ends soon")
            return False
        # Not marked: a meeting that starts in the minutes left is still warned about on the next tick.
        if not await self._is_running(meeting):
            return False
        # Marked before sending: the warning is not repeated, a second one a minute later would only confuse.
        await self.notification_state_controller.mark_notified(room, ttl_seconds=ALERT_TTL_SECONDS, key=ENDING_SOON_KEY)
        await self.notification_controller.notify_organizer_telegram(
            user=booking.user,
            booking=booking,
            trigger_event=TriggerEvent.MEETING_ENDING_SOON,
        )
        logger.info(f"Organizer of booking {meeting.booking_uid} warned that the meeting ends soon")
        return True

    async def _is_running(self, meeting: ZoomMeetingDTO) -> bool:
        """Tell whether anybody is in the meeting: nobody needs the warning about one that is not held.

        The log of Zoom's webhooks answers for free; Zoom itself is asked only when the log does not show a
        running session, because a lost "started" webhook must not cost the warning.
        """
        if meeting.zoom_meeting_id is None:
            return False
        events = await self.log_db.get_session_events(meeting.zoom_meeting_id)
        if events and events[-1].kind == MEETING_STARTED_KIND:
            return True
        try:
            return await self.zoom_client.is_meeting_running(zoom_meeting_id=meeting.zoom_meeting_id)
        except ZoomError:
            logger.exception(f"Zoom did not tell whether the meeting of booking {meeting.booking_uid} is running")
            return False

    async def _close_due(self, now: datetime) -> dict[str, int]:
        closed = 0
        for meeting in await self.zoom_db.get_due_for_close(now=now):
            try:
                async with hold_booking_locks(self.cache, booking_uids=[meeting.booking_uid]):
                    closed += await self._close(booking_uid=meeting.booking_uid, now=now)
            except LockTimeoutError:
                logger.warning(f"Booking {meeting.booking_uid} is locked, its meeting is closed on the next tick")
            except Exception:
                logger.exception(f"Failed to close meeting of booking {meeting.booking_uid}")
        for meeting in await self.zoom_db.get_expired_pending(now=now):
            try:
                async with hold_booking_locks(self.cache, booking_uids=[meeting.booking_uid]):
                    await self._expire(booking_uid=meeting.booking_uid, now=now)
            except LockTimeoutError:
                logger.warning(f"Booking {meeting.booking_uid} is locked, its pending meeting expires on the next tick")
            except Exception:
                logger.exception(f"Failed to expire pending meeting of booking {meeting.booking_uid}")
        return {"closed": closed}

    async def _close(self, *, booking_uid: str, now: datetime) -> bool:
        meeting = await self.zoom_db.get_by_booking_uid(booking_uid)
        if meeting is None or meeting.status != ZoomMeetingStatus.SCHEDULED or meeting.window_end > now:
            logger.info(f"Meeting for booking {booking_uid} changed before closing, skipped")
            return False
        try:
            if meeting.zoom_meeting_id is not None:
                await end_and_delete(self.zoom_client, zoom_meeting_id=meeting.zoom_meeting_id)
        # Not only ZoomError: a network fault that lasts must reach the admins too, not just the log.
        except Exception as error:
            logger.exception(f"Failed to close Zoom meeting {meeting.zoom_meeting_id} of booking {booking_uid}")
            await self.meeting_log.record_bot(
                kind="close_failed",
                booking_uid=booking_uid,
                meeting=meeting,
                data={"error": str(error)},
            )
            failed = replace(meeting, attempts=meeting.attempts + 1, last_error=str(error))
            if not await self.zoom_db.update(failed, expected_status=ZoomMeetingStatus.SCHEDULED):
                logger.warning(f"Meeting for booking {booking_uid} changed while it was being closed")
            if now - meeting.window_end > CLOSE_ALERT_DELAY:
                await self._alert_once(
                    room=booking_uid,
                    key=CLOSE_ALERT_KEY,
                    text=f"Встреча Zoom {meeting.zoom_meeting_id} брони {booking_uid} не закрыта больше 5 минут "
                    f"после окончания: {html.escape(str(error))}. Доступ участников не отозван — проверьте вручную",
                )
            return False
        closed = replace(meeting, status=ZoomMeetingStatus.CLOSED)
        if not await self.zoom_db.update(closed, expected_status=ZoomMeetingStatus.SCHEDULED):
            logger.warning(f"Meeting for booking {booking_uid} changed while it was being closed")
            return False
        logger.info(f"Zoom meeting {meeting.zoom_meeting_id} of booking {booking_uid} closed")
        await self.meeting_log.record_bot(kind="meeting_closed", booking_uid=booking_uid, meeting=closed)
        return True

    async def _expire(self, *, booking_uid: str, now: datetime) -> None:
        """Cancel a row that never got its meeting; a meeting a failed attempt left in Zoom goes to cleanup."""
        meeting = await self.zoom_db.get_by_booking_uid(booking_uid)
        if meeting is None or meeting.status != ZoomMeetingStatus.PENDING or meeting.window_end > now:
            return
        cancelled = replace(
            meeting,
            status=ZoomMeetingStatus.CANCELLED,
            pending_cleanup=queue_deletion(meeting.pending_cleanup, zoom_meeting_id=meeting.zoom_meeting_id),
        )
        if not await self.zoom_db.update(cancelled, expected_status=ZoomMeetingStatus.PENDING):
            logger.warning(f"Meeting for booking {booking_uid} changed while it was being expired")
            return
        logger.warning(f"Meeting for booking {booking_uid} was never created, its window is over")

    async def _clean_up(self, now: datetime) -> dict[str, int]:
        cleaned = 0
        for meeting in await self.zoom_db.get_with_pending_cleanup():
            try:
                cleaned += await self._clean_up_row(booking_uid=meeting.booking_uid, now=now)
            except Exception:
                logger.exception(f"Failed to check cleanup of booking {meeting.booking_uid}")
        return {"cleaned": cleaned}

    async def _clean_up_row(self, *, booking_uid: str, now: datetime) -> int:
        cleaned = 0
        try:
            cleaned = await self.meeting_controller.run_cleanup(booking_uid=booking_uid)
        except LockTimeoutError:
            logger.warning(f"Booking {booking_uid} is locked, its cleanup runs on the next tick")
        # Whatever went wrong, items stuck for too long are still reported.
        except Exception:
            logger.exception(f"Cleanup of booking {booking_uid} failed")
        remaining = await self.zoom_db.get_by_booking_uid(booking_uid)
        for action in remaining.pending_cleanup if remaining else ():
            if now - action.queued_at > CLEANUP_ALERT_DELAY:
                await self._alert_cleanup(booking_uid=booking_uid, action=action)
        return cleaned

    async def _alert_cleanup(self, *, booking_uid: str, action: CleanupActionDTO) -> None:
        logger.error(f"Cleanup {action.kind} of Zoom meeting {action.zoom_meeting_id} is failing for over 5 minutes")
        await self._alert_once(
            room=f"{booking_uid}:{action.kind}:{action.zoom_meeting_id}:{action.registrant_id}",
            key=CLEANUP_ALERT_KEY,
            text=f"Бронь {booking_uid}: не удаётся выполнить {action.kind} для встречи Zoom "
            f"{action.zoom_meeting_id} больше 5 минут — проверьте вручную",
        )

    async def _repair(self, now: datetime) -> dict[str, int]:
        booking_uids = await self.zoom_db.get_booking_uids_needing_repair(
            now=now,
            settled_before=now - REPAIR_SETTLE_DELAY,
            urgent_starting_before=now + URGENT_REPAIR_BEFORE_START,
            urgent_settled_before=now - URGENT_REPAIR_SETTLE_DELAY,
            starting_from=self.settings.zoom_enabled_since,
            created_from=self.settings.zoom_repair_created_since,
        )
        repaired: list[str] = []
        for booking_uid in booking_uids:
            try:
                if await self._repair_booking(booking_uid=booking_uid, now=now):
                    repaired.append(booking_uid)
            except LockTimeoutError:
                logger.warning(f"Booking {booking_uid} is locked, it is repaired on the next tick")
            except Exception:
                logger.exception(f"Failed to repair meeting of booking {booking_uid}")
        await self._announce_repaired(repaired)
        return {"repaired": len(repaired)}

    async def _announce_repaired(self, booking_uids: list[str]) -> None:
        """Tell the admins about restored meetings; the undelivered ones are kept and tried on every next tick.

        A restored row is published, so the repair listing never returns it again: without the queue a Telegram
        failure would lose the alert for good. The queue lives in the cache for a day; two overlapping ticks may
        drop an entry, which only costs an alert, not a meeting.
        """
        raw = await self.cache.get(UNANNOUNCED_REPAIRS_CACHE_KEY)
        queued: list[str] = json.loads(raw) if raw else []
        pending = list(dict.fromkeys([*queued, *booking_uids]))
        undelivered = [
            booking_uid
            for booking_uid in pending
            if not await self.notification_controller.notify_admins(
                f"Встреча восстановлена для брони {booking_uid}, проверьте, что у участников есть ссылка",
            )
        ]
        if undelivered == queued:
            return
        if undelivered:
            logger.warning(f"Restored meeting alerts not delivered, retried on the next tick: {undelivered}")
        await self.cache.set(UNANNOUNCED_REPAIRS_CACHE_KEY, json.dumps(undelivered), ttl_seconds=ALERT_TTL_SECONDS)

    async def _repair_booking(self, *, booking_uid: str, now: datetime) -> bool:
        """Carry the webhook's work on; only participants told that the link comes later get it now.

        The others may already have it (e.g. a direct Zoom link when Shortify failed) or never were notified at all.
        """
        booking = await self.booking_db.get_booking(booking_uid)
        if booking is None:
            logger.warning(f"Booking {booking_uid} to repair is gone")
            return False
        # The listing is a snapshot; the meeting controller checks the status again under the booking lock.
        if booking.status != ACCEPTED_BOOKING_STATUS:
            logger.info(f"Booking {booking_uid} to repair is {booking.status} now, skipped")
            return False
        row = await self.zoom_db.get_by_booking_uid(booking_uid)
        if row is not None and row.status == ZoomMeetingStatus.MANUAL:
            logger.info(f"Booking {booking_uid} is left to manual migration, not repaired")
            return False
        # The listing is a snapshot: a webhook may have finished the booking since, then there is nothing to restore.
        if _is_published(row):
            logger.info(f"Meeting for booking {booking_uid} is already published, no repair needed")
            return False
        # Without a row of its own a rescheduled booking still has to take the old booking's meeting over.
        repair = (
            self.meeting_controller.reschedule_meeting
            if booking.from_reschedule and row is None
            else self.meeting_controller.create_meeting
        )
        links = await repair(booking=booking)
        row = await self.zoom_db.get_by_booking_uid(booking_uid)
        if _is_published(row):
            logger.info(f"Meeting for booking {booking_uid} repaired")
            await self._send_late_links(booking=booking, links=links)
            return True
        logger.warning(f"Meeting for booking {booking_uid} is still not repaired")
        window_start, _ = meeting_window(booking.start_time)
        if window_start - now < URGENT_REPAIR_BEFORE_START:
            error = html.escape(row.last_error) if row and row.last_error else "нет данных"
            await self._alert_once(
                room=booking_uid,
                key=REPAIR_ALERT_KEY,
                text=f"Срочно: встреча для брони {booking_uid} (начало {booking.start_time:%d.%m.%Y %H:%M} UTC) "
                f"не создана, до начала меньше часа. Ошибка: {error}",
            )
        return False

    async def _send_late_links(self, *, booking: BookingDTO, links: MeetingLinksDTO) -> None:
        """Send the link to each participant who was told it comes later, once."""
        senders = {
            "organizer": (links.organizer_url, self._send_organizer_link),
            "client": (links.client_url, self._send_client_link),
        }
        for role, (url, send) in senders.items():
            room = meeting_link_room(booking_uid=booking.uid, role=role)
            if not url or not await self.notification_state_controller.was_notified(
                room,
                key=MEETING_LINK_PENDING_KEY,
            ):
                continue
            if await self.notification_state_controller.was_notified(room, key=MEETING_LINK_SENT_KEY):
                continue
            try:
                await send(booking=booking, url=url)
            except Exception:
                logger.exception(f"Failed to send the late meeting link of booking {booking.uid} to {role}")
                continue
            logger.info(f"Late meeting link of booking {booking.uid} sent to {role}")
            await self.meeting_log.record_bot(kind="late_link_sent", booking_uid=booking.uid, data={"role": role})
            await self.notification_state_controller.mark_notified(
                room,
                ttl_seconds=meeting_link_ttl_seconds(booking),
                key=MEETING_LINK_SENT_KEY,
            )

    async def _send_organizer_link(self, *, booking: BookingDTO, url: str) -> None:
        await self.notification_controller.notify_organizer(
            user=booking.user,
            booking=booking,
            trigger_event=TriggerEvent.MEETING_LINK_READY,
            meeting_url=url,
        )

    async def _send_client_link(self, *, booking: BookingDTO, url: str) -> None:
        await self.notification_controller.notify_client(
            booking=booking,
            trigger_event=TriggerEvent.MEETING_LINK_READY,
            meeting_url=url,
        )

    async def _alert_once(self, *, room: str, key: str, text: str) -> None:
        """Send the alert once; it is marked as sent only when delivered, so a Telegram failure is retried."""
        if await self.notification_state_controller.was_notified(room, key=key):
            return
        if not await self.notification_controller.notify_admins(text):
            logger.warning(f"Alert {key} for {room} was not delivered, it is retried")
            return
        await self.notification_state_controller.mark_notified(room, ttl_seconds=ALERT_TTL_SECONDS, key=key)
