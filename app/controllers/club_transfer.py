"""Completion of a club hand-over: the Zoom host, the notices to both psychologists, `completed_at`.

A small collaborator of its own so that the club step and the booking webhook handler can both call it without
depending on each other. It is the only acquirer of the booking lock on this path; the Zoom work happens inside
`IMeetingController.reassign_organizer_locked`, which takes no lock. Every action is marked after it succeeded, so
a crash between the action and its mark repeats the action on the next call (at least once, never silently lost).
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import structlog

from app.controllers.club_access_log import log_action
from app.controllers.club_access_messages import AlertKind, admin_alert, transferred_notice
from app.controllers.locks import hold_booking_locks
from app.controllers.meeting import ACCEPTED_BOOKING_STATUS
from app.dtos import BookingDTO, ClubTransferDTO, ClubUserDTO
from app.interfaces import (
    IBookingDatabaseAdapter,
    IBookingReassignClient,
    ICacheController,
    IClubAccessStateDb,
    IClubTransferCompleter,
    IMeetingController,
    INotificationController,
)
from app.interfaces.club_access import BookingReassignError, TransferMark
from app.settings import Settings


logger = structlog.get_logger(__name__)

ALERT_KEY_PREFIX = "club:alert:"
ALERT_TTL_SECONDS = 7 * 24 * 60 * 60
# Episodic alerts of a booking (one per booking until its row closes); the other alerts of a row are durable
# (`admin_alerts`, see club_access_alerts).
BOOKING_ALERT_KINDS: tuple[str, ...] = ("no_candidate",)
# A booking system that gave no usable answer to `complete` this long after the hand-over (or at all once the
# consultation has started) is given up on: the admins are told once and the transfer no longer waits for it.
FORK_COMPLETE_PATIENCE = timedelta(hours=6)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ClubTransferCompleter(IClubTransferCompleter):
    def __init__(
        self,
        *,
        state_db: IClubAccessStateDb,
        booking_db: IBookingDatabaseAdapter,
        meeting_controller: IMeetingController,
        notification_controller: INotificationController,
        reassign_client: IBookingReassignClient,
        cache: ICacheController,
        settings: Settings,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.state_db = state_db
        self.booking_db = booking_db
        self.meeting_controller = meeting_controller
        self.notification_controller = notification_controller
        self.reassign_client = reassign_client
        self.cache = cache
        self.settings = settings
        self.clock = clock
        # Set by the first transport failure of `complete` in a tick: the other rows of the tick do not ask again.
        self._fork_unreachable = False
        # The flag is only used while a tick runs: a webhook (possibly on a replica whose tick takes no lock) neither
        # sets nor reads it.
        self._in_tick = False

    def reset_fork_health(self, *, in_tick: bool = False) -> None:
        """Forget a failure of `complete`; the club step calls it at the start (in_tick) and at the end of a tick."""
        self._fork_unreachable = False
        self._in_tick = in_tick

    async def complete_transfer(self, *, attempt_key: str) -> bool:
        transfer = await self.state_db.transfer_by_key(attempt_key=attempt_key)
        if transfer is None:
            logger.warning("Transfer to complete does not exist", attempt_key=attempt_key)
            return False
        if transfer.completed_at is not None:
            return False
        async with hold_booking_locks(self.cache, booking_uids=[transfer.booking_uid]):
            return await self._complete_locked(attempt_key=attempt_key)

    async def close_booking_row(
        self,
        *,
        booking_uid: str,
        user_uuid: str,
        reason: str,
        now: datetime,
        detail: str | None = None,
    ) -> None:
        await self.state_db.close_booking_state(
            booking_uid=booking_uid,
            booking_user_uuid=user_uuid.lower(),
            reason=reason,
            now=now,
            detail=detail,
        )
        log_action("close_row", booking_user_uuid=user_uuid.lower(), booking_uid=booking_uid, reason=reason)
        # A closed row ends the booking's alert episodes.
        for kind in BOOKING_ALERT_KINDS:
            await self.cache.delete(f"{ALERT_KEY_PREFIX}{kind}:{booking_uid}")

    async def _complete_locked(self, *, attempt_key: str) -> bool:
        # Both rows are read again under the lock: a parallel path may have changed either since the caller looked.
        transfer = await self.state_db.transfer_by_key(attempt_key=attempt_key)
        if transfer is None or transfer.completed_at is not None:
            return False
        booking_uid = transfer.booking_uid
        if transfer.status != "reassigned" or transfer.result_version is None or transfer.to_user_uuid is None:
            logger.warning("Transfer has no recorded result, it is not completed", booking_uid=booking_uid)
            return False
        booking = await self.booking_db.get_booking(booking_uid)
        if booking is None:
            logger.warning("Booking of a finished transfer is gone, nothing is left to do", booking_uid=booking_uid)
            if not await self._alert(transfer=transfer, booking_uid=booking_uid, start=None):
                return False
            # One call: the booking system answers `superseded` for a booking that is gone. Whatever it answers,
            # nothing is left to wait for here, the transfer is closed as before.
            transfer = await self._complete_fork(
                transfer=transfer,
                booking_uid=booking_uid,
                start=None,
                reason=None,
            )
            if transfer.fork_done_at is None:
                logger.warning(
                    "Booking system did not end its part of a transfer whose booking is gone, it is closed anyway",
                    booking_uid=booking_uid,
                )
            await self.state_db.skip_stale_transfer(attempt_key=attempt_key)
            await self.state_db.complete_transfer(attempt_key=attempt_key, now=self.clock())
            return True
        version = booking.assignment_version
        if version is None:
            logger.error("Booking database has no assignment version, transfer is left", booking_uid=booking_uid)
            return False
        return await self._complete_booking(transfer=transfer, booking=booking, version=version)

    async def _complete_booking(self, *, transfer: ClubTransferDTO, booking: BookingDTO, version: int) -> bool:
        booking_uid = booking.uid
        if transfer.result_version is None:
            return False
        # The booking system's own work (calendar, mails to the client) goes on whatever else is left here.
        # Once the consultation has started (or the booking is cancelled) nobody gains by more retries and Zoom is
        # not touched any more: what is missing is given up, with one alert, so a stuck transfer can never hold the
        # recovery forever. The alert must reach the admins before the transfer is closed.
        give_up = booking.status != ACCEPTED_BOOKING_STATUS or self.clock() >= booking.start_time
        transfer = await self._complete_fork(
            transfer=transfer,
            booking_uid=booking_uid,
            start=booking.start_time,
            reason=self._fork_patience_reason(transfer=transfer, give_up=give_up),
        )
        if version < transfer.result_version:
            logger.error("Booking is older than the transfer result, transfer is left", booking_uid=booking_uid)
            return await self._stuck(transfer=transfer, booking=booking, give_up=give_up)

        new_user: ClubUserDTO | None = None
        if version == transfer.result_version:
            new_user = await self._current_organizer(booking=booking, transfer=transfer)
            if new_user is None:
                return await self._stuck(transfer=transfer, booking=booking, give_up=give_up)

        if give_up:
            return await self._complete_after_start(transfer=transfer, booking=booking, version=version, user=new_user)
        # A failed notice does not hold the other steps back; only the completion waits for it.
        transfer = await self._notify_previous(transfer=transfer, booking=booking)
        if version > transfer.result_version:
            return await self._complete_stale(transfer=transfer, booking=booking, version=version)
        if new_user is None:
            return False
        return await self._complete_current(transfer=transfer, booking=booking, new_user=new_user)

    async def _complete_after_start(
        self,
        *,
        transfer: ClubTransferDTO,
        booking: BookingDTO,
        version: int,
        user: ClubUserDTO | None,
    ) -> bool:
        """Close a transfer for a consultation that started or was cancelled: no Zoom call, no more messages."""
        newer = version > (transfer.result_version or 0)
        stale = newer or transfer.skipped_stale
        if newer and not transfer.skipped_stale and not await self._owned_by_bot(booking=booking, version=version):
            await self.state_db.defer_reassign(booking_uid=booking.uid, assignment_version=version, now=self.clock())
        service = user is not None and self._is_service_user(user.id)
        missing = transfer.previous_notified_at is None or not (
            stale
            or service
            or (
                transfer.zoom_done_at is not None
                and transfer.new_notified_at is not None
                and transfer.new_emailed_at is not None
            )
        )
        if missing and not await self._alert(transfer=transfer, booking_uid=booking.uid, start=booking.start_time):
            return False
        return await self._close_given_up(transfer=transfer)

    async def _close_given_up(self, *, transfer: ClubTransferDTO) -> bool:
        """Mark the notices that are still missing as given up (nothing is sent) and complete the transfer.

        Not before the booking system has finished (or given up, with the admins told) its own work.
        """
        if transfer.fork_done_at is None:
            return False
        for field in ("previous_notified_at", "new_notified_at", "new_emailed_at"):
            if getattr(transfer, field) is None:
                transfer = await self._mark(transfer=transfer, field=field)
        return await self._skip_gone(transfer=transfer)

    def _fork_patience_reason(self, *, transfer: ClubTransferDTO, give_up: bool) -> str | None:
        """Why the booking system is no longer waited for, or None while it still is."""
        if give_up:
            return "the consultation has started or the booking is not accepted"
        if self.clock() - (transfer.finished_at or transfer.created_at) >= FORK_COMPLETE_PATIENCE:
            return "6 hours have passed since the hand-over"
        return None

    async def _complete_fork(
        self,
        *,
        transfer: ClubTransferDTO,
        booking_uid: str,
        start: datetime | None,
        reason: str | None,
    ) -> ClubTransferDTO:
        """Ask the booking system to continue its own work after the change; mark it once it is over.

        `done`, `superseded` and a missing `completion` (an answer that names none) end it. `pending` leaves it for the
        next tick. `failed` means the booking system gave up: the admins are told once, and the mark follows only
        after they were told. No usable answer (HTTP 404, `unknown`, `refused`/`cancelled`, a malformed answer, an
        error of the transport) is repeated, but once `reason` is set (the consultation has started or the
        transfer is old) it is treated like `failed`: one alert, then the mark. After the first transport error of a
        tick the other rows of the tick are not asked (a hanging booking system would slow the tick down).
        Dry mode calls it too: the change is already recorded, this finishes it.
        """
        if transfer.fork_done_at is not None:
            return transfer
        if self._in_tick and self._fork_unreachable:
            # Not asked in this tick: nothing is known about this row, so it is neither alerted nor marked.
            return transfer
        try:
            answer = await self.reassign_client.complete(attempt_key=transfer.attempt_key)
        except BookingReassignError as error:
            self._fork_unreachable = self._in_tick
            logger.warning(
                f"Completion of the booking system is not available: {type(error).__name__}: {error}",
                booking_uid=booking_uid,
            )
            return await self._fork_without_answer(
                transfer=transfer,
                booking_uid=booking_uid,
                start=start,
                reason=reason,
            )
        if answer.outcome != "reassigned":
            logger.error(
                "Booking system did not answer a completion with the recorded change",
                booking_uid=booking_uid,
                outcome=answer.outcome,
            )
            return await self._fork_without_answer(
                transfer=transfer,
                booking_uid=booking_uid,
                start=start,
                reason=reason,
            )
        if answer.completion == "pending":
            return transfer
        if answer.completion == "failed":
            return await self._fork_gave_up(transfer=transfer, booking_uid=booking_uid, start=start)
        return await self._mark(transfer=transfer, field="fork_done_at")

    async def _fork_without_answer(
        self,
        *,
        transfer: ClubTransferDTO,
        booking_uid: str,
        start: datetime | None,
        reason: str | None,
    ) -> ClubTransferDTO:
        if reason is None:
            return transfer
        logger.warning(
            "Booking system gave up on completion is assumed, the admins are told",
            booking_uid=booking_uid,
            attempt_key=transfer.attempt_key,
            reason=reason,
        )
        return await self._fork_gave_up(transfer=transfer, booking_uid=booking_uid, start=start)

    async def _fork_gave_up(
        self,
        *,
        transfer: ClubTransferDTO,
        booking_uid: str,
        start: datetime | None,
    ) -> ClubTransferDTO:
        if not await self._alert(transfer=transfer, booking_uid=booking_uid, start=start, kind="calendar_sync_failed"):
            return transfer
        return await self._mark(transfer=transfer, field="fork_done_at")

    async def _stuck(self, *, transfer: ClubTransferDTO, booking: BookingDTO, give_up: bool) -> bool:
        """Handle a transfer that cannot go on (wrong organizer, older booking); closed only after the start."""
        told = await self._alert(transfer=transfer, booking_uid=booking.uid, start=booking.start_time)
        if not give_up or not told:
            return False
        return await self._close_given_up(transfer=transfer)

    async def _alert(
        self,
        *,
        transfer: ClubTransferDTO,
        booking_uid: str,
        start: datetime | None,
        kind: AlertKind = "transfer_incomplete",
    ) -> bool:
        """Tell the admins once per transfer and kind of alert; True when they were told (now or before)."""
        key = f"{ALERT_KEY_PREFIX}{kind}:{transfer.attempt_key}"
        try:
            if await self.cache.get(key) is not None:
                return True
            details = {"booking_uid": booking_uid, "attempt_key": transfer.attempt_key}
            if start is not None:
                details["start"] = start.isoformat()
            text = admin_alert(kind=kind, **details)
            delivered = False
            for chat_id in self.settings.admin_chat_ids:
                outcome = await self.notification_controller.send_to_chat(chat_id=chat_id, text=text)
                delivered = delivered or outcome == "delivered"
            if not delivered:
                logger.warning(f"Alert {kind} was not delivered, it is retried", booking_uid=booking_uid)
                return False
            await self.cache.set(key, "1", ttl_seconds=ALERT_TTL_SECONDS)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Alert {kind} failed: {type(error).__name__}", booking_uid=booking_uid)  # noqa: TRY400
            return False
        return True

    async def _current_organizer(self, *, booking: BookingDTO, transfer: ClubTransferDTO) -> ClubUserDTO | None:
        """Return the psychologist the result named, only when he really is the booking's organizer now."""
        if transfer.to_user_uuid is None:
            return None
        found = await self.booking_db.get_club_users(uuids=[transfer.to_user_uuid])
        user = found[0] if found else None
        if user is None or booking.user is None or booking.user.id != user.id:
            logger.error(
                "Organizer of the booking is not the psychologist the transfer named, nobody is notified",
                booking_uid=booking.uid,
                booking_user_uuid=transfer.to_user_uuid,
            )
            return None
        return user

    async def _mark(self, *, transfer: ClubTransferDTO, field: TransferMark) -> ClubTransferDTO:
        now = self.clock()
        await self.state_db.mark_transfer(attempt_key=transfer.attempt_key, field=field, now=now)
        return replace(transfer, **{field: now})

    def _is_service_user(self, user_id: int) -> bool:
        return user_id == self.settings.booking_service_user_id

    async def _notify_previous(self, *, transfer: ClubTransferDTO, booking: BookingDTO) -> ClubTransferDTO:
        if transfer.previous_notified_at is not None:
            return transfer
        found = await self.booking_db.get_club_users(uuids=[transfer.from_user_uuid])
        user = found[0] if found else None
        if user is None:
            logger.warning(
                "Previous psychologist is not found, nobody is told about the transfer",
                booking_uid=booking.uid,
                booking_user_uuid=transfer.from_user_uuid,
            )
            return await self._mark(transfer=transfer, field="previous_notified_at")
        if self._is_service_user(user.id):
            return await self._mark(transfer=transfer, field="previous_notified_at")
        text = transferred_notice(
            booking=booking,
            time_zone=user.time_zone,
            booking_host_url=self.settings.booking_host_url,
        )
        try:
            outcome = await self.notification_controller.send_to_chat(
                chat_id=user.telegram_chat_id,
                text=text,
                final_on_refusal=True,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning(
                f"Notice to the previous psychologist failed: {type(error).__name__}",
                booking_uid=booking.uid,
                booking_user_uuid=user.uuid,
            )
            return transfer
        if outcome == "failed":
            logger.warning(
                "Notice to the previous psychologist was not delivered, it is repeated on the next tick",
                booking_uid=booking.uid,
                booking_user_uuid=user.uuid,
            )
            return transfer
        return await self._mark(transfer=transfer, field="previous_notified_at")

    async def _complete_stale(self, *, transfer: ClubTransferDTO, booking: BookingDTO, version: int) -> bool:
        """Finish a transfer the booking has moved on from: Zoom and the new psychologist are not touched for it.

        When the newer assignment is not the bot's own, it is queued BEFORE this transfer is marked skipped, so
        no crash can leave the newer assignment unqueued behind a transfer that may reach `completed_at`.
        """
        # Queued only while the transfer is not yet skipped: afterwards the pending pass owns the newer assignment,
        # and queueing it again would run its Zoom work every minute.
        if not transfer.skipped_stale and not await self._owned_by_bot(booking=booking, version=version):
            await self.state_db.defer_reassign(booking_uid=booking.uid, assignment_version=version, now=self.clock())
        await self.state_db.skip_stale_transfer(attempt_key=transfer.attempt_key)
        return await self._finish(transfer=replace(transfer, skipped_stale=True))

    async def _owned_by_bot(self, *, booking: BookingDTO, version: int) -> bool:
        """Tell whether the booking's current version is the result of a transfer of the bot (its row finishes it)."""
        found = await self.state_db.transfer_by_result(booking_uid=booking.uid, result_version=version)
        return found is not None

    async def _complete_current(
        self,
        *,
        transfer: ClubTransferDTO,
        booking: BookingDTO,
        new_user: ClubUserDTO,
    ) -> bool:
        if self._is_service_user(new_user.id):
            # The booking system's own account never joins Zoom and is never written to: there is nothing to do
            # for it, so every step counts as done.
            for field in ("zoom_done_at", "new_notified_at", "new_emailed_at"):
                if getattr(transfer, field) is None:
                    transfer = await self._mark(transfer=transfer, field=field)
            return await self._finish(transfer=transfer)
        if transfer.zoom_done_at is None:
            transfer = await self._move_zoom(transfer=transfer, booking=booking)
        if transfer.zoom_done_at is not None and (transfer.new_notified_at is None or transfer.new_emailed_at is None):
            transfer, gone = await self._notify_new(transfer=transfer, booking=booking, new_user=new_user)
            if gone:
                told = await self._alert(transfer=transfer, booking_uid=booking.uid, start=booking.start_time)
                return told and await self._skip_gone(transfer=transfer)
        return await self._finish(transfer=transfer)

    async def _skip_gone(self, *, transfer: ClubTransferDTO) -> bool:
        await self.state_db.skip_stale_transfer(attempt_key=transfer.attempt_key)
        return await self._finish(transfer=replace(transfer, skipped_stale=True))

    async def _move_zoom(self, *, transfer: ClubTransferDTO, booking: BookingDTO) -> ClubTransferDTO:
        try:
            link = await self.meeting_controller.reassign_organizer_locked(booking=booking)
        except Exception as error:  # noqa: BLE001
            logger.error(  # noqa: TRY400
                f"Zoom host of a transferred booking was not changed: {type(error).__name__}",
                booking_uid=booking.uid,
            )
            return transfer
        if link is None:
            # The method is idempotent and continues the meeting row it started, so the next tick retries it.
            logger.warning("Zoom host of a transferred booking is not changed yet", booking_uid=booking.uid)
            return transfer
        return await self._mark(transfer=transfer, field="zoom_done_at")

    async def _notify_new(
        self,
        *,
        transfer: ClubTransferDTO,
        booking: BookingDTO,
        new_user: ClubUserDTO,
    ) -> tuple[ClubTransferDTO, bool]:
        """Send the new psychologist his link; the second value is True when the booking is gone."""
        # The link is read again under this lock, never taken from the memory of an earlier step or process.
        link = await self.meeting_controller.published_link_locked(booking=booking)
        if link.state == "gone":
            return transfer, True
        if link.state != "ready" or not link.url:
            logger.info("Link of a transferred booking is not ready yet", booking_uid=booking.uid)
            return transfer, False
        telegram = transfer.new_notified_at is None
        email = transfer.new_emailed_at is None
        try:
            delivery = await self.notification_controller.notify_new_organizer(
                user=new_user,
                booking=booking,
                meeting_url=link.url,
                telegram=telegram,
                email=email,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning(
                f"Message to the new psychologist failed: {type(error).__name__}",
                booking_uid=booking.uid,
                booking_user_uuid=new_user.uuid,
            )
            return transfer, False
        if telegram and delivery.telegram in ("delivered", "no_chat"):
            transfer = await self._mark(transfer=transfer, field="new_notified_at")
        if email and delivery.email in ("sent", "skipped"):
            transfer = await self._mark(transfer=transfer, field="new_emailed_at")
        return transfer, False

    async def _finish(self, *, transfer: ClubTransferDTO) -> bool:
        if transfer.previous_notified_at is None or transfer.fork_done_at is None:
            return False
        done = transfer.skipped_stale or (
            transfer.zoom_done_at is not None
            and transfer.new_notified_at is not None
            and transfer.new_emailed_at is not None
        )
        if not done:
            return False
        await self.state_db.complete_transfer(attempt_key=transfer.attempt_key, now=self.clock())
        return True
