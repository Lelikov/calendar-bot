"""Completion of a club hand-over: the Zoom host, the notices to both psychologists, `completed_at`.

A small collaborator of its own so that the club step and the booking webhook handler can both call it without
depending on each other. It is the only acquirer of the booking lock on this path; the Zoom work happens inside
`IMeetingController.reassign_organizer_locked`, which takes no lock. Every action is marked after it succeeded, so
a crash between the action and its mark repeats the action on the next call (at least once, never silently lost).
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

import structlog

from app.controllers.club_access_messages import transferred_notice
from app.controllers.locks import hold_booking_locks
from app.controllers.meeting import ACCEPTED_BOOKING_STATUS
from app.dtos import BookingDTO, ClubTransferDTO, ClubUserDTO
from app.interfaces import (
    IBookingDatabaseAdapter,
    ICacheController,
    IClubAccessStateDb,
    IClubTransferCompleter,
    IMeetingController,
    INotificationController,
)
from app.interfaces.club_access import TransferMark
from app.settings import Settings


logger = structlog.get_logger(__name__)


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
        cache: ICacheController,
        settings: Settings,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.state_db = state_db
        self.booking_db = booking_db
        self.meeting_controller = meeting_controller
        self.notification_controller = notification_controller
        self.cache = cache
        self.settings = settings
        self.clock = clock

    async def complete_transfer(self, *, attempt_key: str) -> bool:
        transfer = await self.state_db.transfer_by_key(attempt_key=attempt_key)
        if transfer is None:
            logger.warning("Transfer to complete does not exist", attempt_key=attempt_key)
            return False
        if transfer.completed_at is not None:
            return False
        async with hold_booking_locks(self.cache, booking_uids=[transfer.booking_uid]):
            return await self._complete_locked(attempt_key=attempt_key)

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
            await self.state_db.skip_stale_transfer(attempt_key=attempt_key)
            await self.state_db.complete_transfer(attempt_key=attempt_key, now=self.clock())
            return True
        version = booking.assignment_version
        if version is None:
            logger.error("Booking database has no assignment version, transfer is left", booking_uid=booking_uid)
            return False
        if version < transfer.result_version:
            logger.error("Booking is older than the transfer result, transfer is left", booking_uid=booking_uid)
            return False

        new_user: ClubUserDTO | None = None
        if version == transfer.result_version:
            new_user = await self._current_organizer(booking=booking, transfer=transfer)
            if new_user is None:
                return False

        transfer = await self._notify_previous(transfer=transfer, booking=booking)
        if version > transfer.result_version:
            return await self._complete_stale(transfer=transfer, booking=booking, version=version)
        if new_user is None:
            return False
        return await self._complete_current(transfer=transfer, booking=booking, new_user=new_user)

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
            outcome = await self.notification_controller.send_to_chat(chat_id=user.telegram_chat_id, text=text)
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
        if await self.state_db.transfer_by_result(booking_uid=booking.uid, result_version=version) is None:
            await self.state_db.defer_reassign(booking_uid=booking.uid, assignment_version=version, now=self.clock())
        await self.state_db.skip_stale_transfer(attempt_key=transfer.attempt_key)
        return await self._finish(transfer=replace(transfer, skipped_stale=True))

    async def _complete_current(
        self,
        *,
        transfer: ClubTransferDTO,
        booking: BookingDTO,
        new_user: ClubUserDTO,
    ) -> bool:
        if self._is_service_user(new_user.id):
            # The booking system's own account never joins Zoom and is never written to.
            for field in ("zoom_done_at", "new_notified_at", "new_emailed_at"):
                if getattr(transfer, field) is None:
                    transfer = await self._mark(transfer=transfer, field=field)
            return await self._finish(transfer=transfer)
        if booking.status != ACCEPTED_BOOKING_STATUS:
            return await self._skip_gone(transfer=transfer)
        if transfer.zoom_done_at is None:
            transfer = await self._move_zoom(transfer=transfer, booking=booking)
            if transfer.zoom_done_at is None:
                return False
        if transfer.new_notified_at is None or transfer.new_emailed_at is None:
            transfer, gone = await self._notify_new(transfer=transfer, booking=booking, new_user=new_user)
            if gone:
                return await self._skip_gone(transfer=transfer)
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
        if transfer.previous_notified_at is None:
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
