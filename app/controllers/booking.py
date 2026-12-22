import datetime
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import structlog
from structlog.contextvars import bind_contextvars, unbind_contextvars

from app.controllers.meet_notification_state import (
    MEETING_LINK_PENDING_KEY,
    MEETING_LINK_SENT_KEY,
    meeting_link_room,
    meeting_link_ttl_seconds,
)
from app.controllers.meeting import ACCEPTED_BOOKING_STATUS
from app.dtos import (
    BookingDTO,
    BookingEventDTO,
    ClubTransferDTO,
    MeetingLinksDTO,
    NewOrganizerDeliveryDTO,
    TriggerEvent,
    UserDTO,
)
from app.interfaces.booking import IBookingDatabaseAdapter
from app.interfaces.booking_constraints import IBookingConstraintsAnalyzer
from app.interfaces.club_access import (
    BookingReassignError,
    IBookingReassignClient,
    IClubAccessStateDb,
    IClubTransferCompleter,
)
from app.interfaces.meeting import IMeetingController, INotificationStateController
from app.interfaces.notification import INotificationController
from app.settings import Settings


logger = structlog.get_logger(__name__)

BOOKING_REMINDER_NOTIFICATION_KEY = "booking_reminder_notified"
BOOKING_REMINDER_TTL_SECONDS = 60 * 60 * 24
REASSIGN_PREVIOUS_KEY = "reassign_prev"
REASSIGN_NEW_KEY = "reassign_new"
# How long a channel stays claimed while its message is being sent; the long mark comes after the delivery.
CLAIM_IN_FLIGHT_SECONDS = 300


# Prefix that calendar-pay puts into cancellationReason. That field is the only one
# Cal.com's cancel API accepts, so it is the only way to tell an automatic cancellation
# of an unpaid booking from one made by a human. Tags after the prefix: "unpaid" means
# the payment was started and abandoned, "abandoned" means it was never started.
CALENDAR_PAY_CANCELLATION_PREFIX = "[calendar-pay:"


@dataclass(slots=True)
class _ClubWebhookProgress:
    """What the club branches of one webhook learned before they failed."""

    booking: BookingDTO | None = None
    bot_handover: bool = False


def _channel_failed(delivery: NewOrganizerDeliveryDTO, channel: str) -> bool:
    return (delivery.telegram if channel == "telegram" else delivery.email) == "failed"


def _delivered_any(delivery: NewOrganizerDeliveryDTO) -> bool:
    return delivery.telegram == "delivered" or delivery.email == "sent"


def _delivered_all(delivery: NewOrganizerDeliveryDTO) -> bool:
    return "failed" not in (delivery.telegram, delivery.email)


@dataclass(frozen=True, slots=True)
class _OrganizerSend:
    """What one send of an organizer message did.

    `sent`: this call delivered on some channel. `complete`: no channel is left undelivered (a failed one is given
    back for the next try).
    """

    sent: bool
    complete: bool


@dataclass(frozen=True, slots=True)
class _ReassignResult:
    """The ordinary handling of a change of psychologist: the Zoom step, the messages, and the booking it saw."""

    zoom_done: bool
    delivered: bool
    booking: BookingDTO | None = None


class BookingController:
    def __init__(
        self,
        db: IBookingDatabaseAdapter,
        meeting_controller: IMeetingController,
        notification_controller: INotificationController,
        notification_state_controller: INotificationStateController,
        booking_constraints_analyzer: IBookingConstraintsAnalyzer,
        settings: Settings,
        club_state_db: IClubAccessStateDb,
        reassign_client: IBookingReassignClient,
        transfer_completer: IClubTransferCompleter,
    ) -> None:
        self.db = db
        self.meeting_controller = meeting_controller
        self.notification_controller = notification_controller
        self.notification_state_controller = notification_state_controller
        self.booking_constraints_analyzer = booking_constraints_analyzer
        self.client_meeting_prefix = "client_"
        self.settings = settings
        self.club_state_db = club_state_db
        self.reassign_client = reassign_client
        self.transfer_completer = transfer_completer

    async def handle_booking(self, booking_event: BookingEventDTO) -> None:
        await self._background_processing(booking_event)

    @staticmethod
    @contextmanager
    def _booking_log_context(
        booking_uid: str,
        booking: BookingDTO | None = None,
    ) -> Iterator[None]:
        bind_values = {"uid": booking_uid}

        if booking:
            bind_values.update(
                {
                    "user.email": booking.user.email,
                    "client.email": booking.client.email,
                },
            )

        bind_contextvars(**bind_values)
        try:
            yield
        finally:
            unbind_contextvars(*bind_values.keys())

    async def handle_booking_reminder(
        self,
        start_time_from_shift: int,
        start_time_to_shift: int,
        booking_uid: str,
    ) -> int:
        bookings = (
            [await self.db.get_booking(booking_uid)]
            if booking_uid
            else await self.db.get_bookings(
                start_time_from=datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=start_time_from_shift),
                start_time_to=datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=start_time_to_shift),
            )
        )
        count_sent_reminders = 0
        for booking in bookings:
            with self._booking_log_context(booking_uid=booking.uid, booking=booking):
                if await self.notification_state_controller.was_notified(
                    room=f"{booking.uid}{booking.client.email}",
                    key=BOOKING_REMINDER_NOTIFICATION_KEY,
                ):
                    continue

                meeting_url = await self.meeting_controller.get_meeting_url(
                    booking=booking,
                    external_id_prefix=self.client_meeting_prefix,
                )
                await self.notification_controller.notify_client(
                    booking=booking,
                    meeting_url=meeting_url,
                    trigger_event=TriggerEvent.BOOKING_REMINDER,
                )
                await self._remember_missing_link(booking=booking, role="client", meeting_url=meeting_url)
                await self.notification_state_controller.mark_notified(
                    room=f"{booking.uid}{booking.client.email}",
                    ttl_seconds=BOOKING_REMINDER_TTL_SECONDS,
                    key=BOOKING_REMINDER_NOTIFICATION_KEY,
                )
            count_sent_reminders += 1
        return count_sent_reminders

    async def _process_booking_flow(
        self,
        booking_event: BookingEventDTO,
        is_update_url_data: bool = False,
    ) -> None:
        booking: BookingDTO = await self.db.get_booking(booking_event.payload.uid)
        if not booking:
            logger.warning("Booking not found")
            return None

        if booking.from_reschedule:
            booking.previous_booking = await self.db.get_booking(booking.from_reschedule)

        links = await self._ensure_meeting(booking=booking, is_update_url_data=is_update_url_data)
        await self.notification_controller.notify_organizer(
            user=booking.user,
            booking=booking,
            trigger_event=booking_event.trigger_event,
            meeting_url=links.organizer_url,
        )
        await self.notification_controller.notify_client(
            booking=booking,
            trigger_event=booking_event.trigger_event,
            meeting_url=links.client_url,
        )
        await self._remember_missing_link(booking=booking, role="organizer", meeting_url=links.organizer_url)
        await self._remember_missing_link(booking=booking, role="client", meeting_url=links.client_url)
        return None

    async def _remember_missing_link(self, *, booking: BookingDTO, role: str, meeting_url: str | None) -> None:
        """Mark a participant told that the link comes later, so the repair job sends it once the meeting exists."""
        if meeting_url:
            return
        room = meeting_link_room(booking_uid=booking.uid, role=role)
        # The room is the role, not the person: a link sent earlier (e.g. to the organizer before a reassignment)
        # must not count as this promise kept.
        await self.notification_state_controller.clear_notified(room=room, key=MEETING_LINK_SENT_KEY)
        await self.notification_state_controller.mark_notified(
            room=room,
            ttl_seconds=meeting_link_ttl_seconds(booking),
            key=MEETING_LINK_PENDING_KEY,
        )

    async def _ensure_meeting(self, *, booking: BookingDTO, is_update_url_data: bool) -> MeetingLinksDTO:
        """Create or move the meeting; a failure must not stop notifications, the repair job finishes it later."""
        try:
            if is_update_url_data:
                return await self.meeting_controller.reschedule_meeting(booking=booking)
            return await self.meeting_controller.create_meeting(booking=booking)
        except Exception:
            logger.exception("Error while creating Zoom meeting, notifying without links")
            return MeetingLinksDTO(organizer_url=None, client_url=None)

    async def _validate_booking_constraints_on_create(self, booking_uid: str) -> bool:
        if not self.settings.is_enable_booking_constraints:
            return True

        booking = await self.db.get_booking(booking_uid)
        if not booking:
            logger.warning("Booking not found while validating constraints")
            return False

        attendee_bookings = await self.db.get_attendee_bookings_by_email(email=booking.client.email)
        validation_result = self.booking_constraints_analyzer.analyze_on_create(
            booking=booking,
            attendee_bookings=attendee_bookings,
        )
        if validation_result["is_allowed"]:
            return True

        previous_meeting_dates = sorted(
            [
                attendee_booking.start_time
                for attendee_booking in attendee_bookings
                if attendee_booking.booking_uid != booking.uid
                and attendee_booking.start_time.date() <= booking.start_time.date()
            ],
        )

        await self.notification_controller.notify_client_booking_rejected(
            booking=booking,
            available_from=validation_result["available_from"],
            previous_meeting_dates=previous_meeting_dates,
            rejection_type=validation_result["rejection_type"],
            active_booking_start=validation_result["active_booking_start"],
        )

        await self.db.delete_booking_and_attendee_by_booking_id(booking_id=booking.id)
        logger.warning("Booking was deleted due to booking rules violation")
        return False

    async def _handle_created(self, booking_event: BookingEventDTO) -> None:
        if not await self._validate_booking_constraints_on_create(booking_uid=booking_event.payload.uid):
            return None

        await self._process_booking_flow(booking_event=booking_event, is_update_url_data=False)
        return None

    async def _handle_rescheduled(self, booking_event: BookingEventDTO) -> None:
        await self._process_booking_flow(booking_event=booking_event, is_update_url_data=True)

    async def _handle_reassigned(self, booking_event: BookingEventDTO) -> None:
        booking_uid = booking_event.payload.uid
        if await self._handle_club_transfer_reassignment(booking_uid=booking_uid):
            return
        try:
            result = await self._reassign_for_current(booking_uid=booking_uid)
        except BaseException:
            # Whatever broke, the tick takes the change up again; the error goes on as before.
            await self._defer_manual_change(booking_uid=booking_uid, booking=None)
            raise
        if not result.delivered and result.booking is not None:
            # The message to a psychologist is not lost with a failed send: the tick takes the change up again.
            await self._defer_manual_change(booking_uid=booking_uid, booking=result.booking)

    async def _defer_manual_change(self, *, booking_uid: str, booking: BookingDTO | None) -> None:
        """Queue an ordinary change of psychologist for the tick; only when the club step really works (not dry)."""
        if not self.settings.club_access_enabled or self.settings.club_access_dry_run:
            return
        try:
            booking = booking or await self.db.get_booking(booking_uid)
            if booking is not None:
                await self._defer(booking=booking)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Reassignment could not be deferred: {type(error).__name__}", booking_uid=booking_uid)  # noqa: TRY400

    async def _handle_club_transfer_reassignment(self, *, booking_uid: str) -> bool:
        """Handle the webhook of a hand-over made by the bot; True when it was fully handled here.

        Runs only while the club step is configured (the club switch is on and the booking has an assignment
        version). It never raises: a failure is logged, the change is deferred to the tick when possible, and the
        ordinary path runs only when no bot hand-over is known for the booking, because that path would message
        the service user's stand-in and double-notify.
        """
        if not self.settings.club_access_enabled:
            return False
        progress = _ClubWebhookProgress()
        try:
            return await self._club_reassignment(booking_uid=booking_uid, progress=progress)
        except Exception as error:  # noqa: BLE001
            # The class name only: the message of a database error may carry the parameters of the query.
            logger.error(f"Club branches of a reassignment failed: {type(error).__name__}", booking_uid=booking_uid)  # noqa: TRY400
            return await self._after_club_failure(progress=progress)

    async def _club_reassignment(self, *, booking_uid: str, progress: _ClubWebhookProgress) -> bool:
        booking = await self.db.get_booking(booking_uid)
        if booking is None or booking.assignment_version is None:
            return False
        progress.booking = booking
        open_transfer = await self.club_state_db.open_transfer_for_booking(booking_uid=booking_uid)
        if open_transfer is not None:
            progress.bot_handover = True
            await self._finish_open_attempt(transfer=open_transfer, booking=booking)
            return True
        return await self._reconcile_transfers(booking_uid=booking_uid, progress=progress)

    async def _finish_open_attempt(self, *, transfer: ClubTransferDTO, booking: BookingDTO) -> None:
        """Settle an attempt whose command answer is not stored: ask the booking system, finish it only when it moved.

        Any other answer is not decided here: recovery finishes or cancels the attempt, and the change is deferred
        so that it is handled on the tick whatever the attempt turns out to be.
        """
        try:
            result = await self.reassign_client.result(attempt_key=transfer.attempt_key)
        except BookingReassignError as error:
            logger.warning(f"Attempt result is not available: {type(error).__name__}", booking_uid=booking.uid)
            await self._defer(booking=booking)
            return
        if result.outcome != "reassigned":
            await self._defer(booking=booking)
            return
        now = datetime.datetime.now(datetime.UTC)
        recorded = await self.club_state_db.finish_transfer(
            attempt_key=transfer.attempt_key,
            status="reassigned",
            reason=result.reason,
            to_user_uuid=result.to_user_uuid,
            result_version=result.assignment_version,
            now=now,
        )
        stored = transfer
        if not recorded:
            # Somebody else recorded it first: what is stored counts, not the answer in hand.
            found = await self.club_state_db.transfer_by_key(attempt_key=transfer.attempt_key)
            if found is None or found.status != "reassigned":
                logger.warning("Transfer outcome was not recorded as reassigned, deferred", booking_uid=booking.uid)
                await self._defer(booking=booking)
                return
            stored = found
        await self.transfer_completer.close_booking_row(
            booking_uid=booking.uid,
            user_uuid=stored.from_user_uuid,
            reason="transferred",
            now=now,
        )
        await self.transfer_completer.complete_transfer(attempt_key=stored.attempt_key)

    async def _reconcile_transfers(self, *, booking_uid: str, progress: _ClubWebhookProgress) -> bool:
        """Tell a bot hand-over of the current version from an older bot transfer behind a manual change."""
        booking = await self.db.get_booking(booking_uid)
        if booking is None or booking.assignment_version is None:
            return False
        progress.booking = booking
        version = booking.assignment_version
        own = await self.club_state_db.transfer_by_result(booking_uid=booking_uid, result_version=version)
        if own is not None:
            progress.bot_handover = True
            await self.transfer_completer.complete_transfer(attempt_key=own.attempt_key)
            return True
        older = [
            transfer
            for transfer in await self.club_state_db.unfinished_transfers_for_booking(booking_uid=booking_uid)
            if transfer.result_version is not None and transfer.result_version < version
        ]
        if not older:
            return False
        # The completer queues the current assignment, then skips the stale transfer without touching Zoom.
        for transfer in sorted(older, key=lambda item: item.result_version or 0):
            await self.transfer_completer.complete_transfer(attempt_key=transfer.attempt_key)
        if await self.handle_reassigned_for_current(booking_uid=booking_uid):
            await self.club_state_db.clear_pending_reassign(booking_uid=booking_uid, processed_version=version)
        return True

    async def _defer(self, *, booking: BookingDTO) -> None:
        if booking.assignment_version is None:
            return
        await self.club_state_db.defer_reassign(
            booking_uid=booking.uid,
            assignment_version=booking.assignment_version,
            now=datetime.datetime.now(datetime.UTC),
        )

    async def _after_club_failure(self, *, progress: _ClubWebhookProgress) -> bool:
        """Answer a failed club branch: defer when possible; the ordinary path only when no hand-over is known."""
        booking = progress.booking
        # Dry mode writes nothing of its own: only a hand-over of the bot, already known, is queued for the tick.
        may_defer = progress.bot_handover or not self.settings.club_access_dry_run
        if may_defer and booking is not None and booking.assignment_version is not None:
            try:
                await self._defer(booking=booking)
            except Exception as error:  # noqa: BLE001
                logger.error(f"Reassignment could not be deferred: {type(error).__name__}", booking_uid=booking.uid)  # noqa: TRY400
            else:
                return True
        service_user_id = self.settings.booking_service_user_id
        if booking is not None and service_user_id is not None and booking.reassign_by_id == service_user_id:
            # The fork marks a hand-over of the bot with the service user; its transfer row always exists, so
            # recovery finishes it, and the ordinary path would message the stand-in and double-notify.
            logger.error("Reassignment made by the bot could not be read from the club state", booking_uid=booking.uid)
            return True
        return progress.bot_handover

    async def handle_reassigned_for_current(self, *, booking_uid: str) -> bool:
        """Handle the ordinary reassignment: Zoom and the link go to whoever holds the booking under the lock.

        Returns True when the Zoom step succeeded or there was nothing to move (booking gone, not accepted, held by
        the service user) and the messages reached the psychologists; False when the Zoom step failed, gave no link
        for an accepted booking, or a message was not delivered on some channel. The club step keeps a deferred
        reassignment until it is True; a channel that delivered is not sent to again on the repeat.

        The webhook says only that the booking changed hands. The earlier read tells whom to tell "you no longer hold
        it"; everything else comes from the booking read under the lock, so a reassignment that lands in between
        (or a webhook delivered late) cannot make the bot act for a psychologist who no longer has the booking.
        """
        result = await self._reassign_for_current(booking_uid=booking_uid)
        return result.zoom_done and result.delivered

    async def _reassign_for_current(self, *, booking_uid: str) -> _ReassignResult:
        booking = await self.db.get_booking(booking_uid)
        if booking is None:
            logger.warning("Booking not found while handling reassignment")
            return _ReassignResult(zoom_done=True, delivered=True)
        try:
            meeting_url, current = await self.meeting_controller.reassign_organizer(booking=booking)
        except Exception:
            logger.exception("Error while reassigning Zoom organizer, notifying without link")
            meeting_url, current = None, booking
        if current.user is None:
            logger.error("Reassigned booking has no organizer, nobody is notified")
            return _ReassignResult(zoom_done=True, delivered=True)
        if self._is_service_user(current.user.id):
            logger.info("Booking is held by the service user, nobody is notified")
            return _ReassignResult(zoom_done=True, delivered=True)
        previous = await self._notify_previous_organizer(
            previous_id=booking.reassign_by_id,
            version=booking.assignment_version,
            current=current,
        )
        new = await self._notify_new_organizer(current=current, meeting_url=meeting_url)
        return _ReassignResult(
            zoom_done=meeting_url is not None or current.status != ACCEPTED_BOOKING_STATUS,
            delivered=previous.complete and new.complete,
            booking=current,
        )

    def _is_service_user(self, user_id: int | None) -> bool:
        return user_id is not None and user_id == self.settings.booking_service_user_id

    async def _notify_previous_organizer(
        self,
        *,
        previous_id: int | None,
        version: int | None,
        current: BookingDTO,
    ) -> _OrganizerSend:
        nothing = _OrganizerSend(sent=False, complete=True)
        if previous_id is None or self._is_service_user(previous_id):
            return nothing
        if current.user is not None and previous_id == current.user.id:
            return nothing
        previous = await self.db.get_user_by_id(user_id=previous_id)
        if previous is None:
            return nothing
        return await self._notify_once(
            booking=current,
            key=None if version is None else f"{REASSIGN_PREVIOUS_KEY}:{version}:{previous.id}",
            user=previous,
            trigger_event=TriggerEvent.BOOKING_CANCELLED,
            meeting_url=None,
        )

    async def _notify_new_organizer(self, *, current: BookingDTO, meeting_url: str | None) -> _OrganizerSend:
        if current.user is None:
            return _OrganizerSend(sent=False, complete=True)
        result = await self._notify_once(
            booking=current,
            key=(
                None
                if current.assignment_version is None
                else f"{REASSIGN_NEW_KEY}:{current.assignment_version}:{current.user.id}"
            ),
            user=current.user,
            trigger_event=TriggerEvent.BOOKING_CREATED,
            meeting_url=meeting_url,
        )
        if result.sent:
            await self._remember_missing_link(booking=current, role="organizer", meeting_url=meeting_url)
        return result

    async def _notify_once(
        self,
        *,
        booking: BookingDTO,
        key: str | None,
        user: UserDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None,
    ) -> _OrganizerSend:
        """Send an organizer message on every channel not yet delivered under this key.

        A channel is marked done only after its delivery is confirmed (a long mark under `{key}:{channel}`). Before
        the send it is claimed for a few minutes under `{key}:{channel}:sending`, atomically: two webhooks for one
        booking run one after another under the booking lock, but the send happens after the lock, and a
        check-then-mark would let both send. The short claim is given back when the send fails; if that fails
        too, or the process dies, it simply runs out and the channel is tried again. A channel claimed by another
        handler counts as NOT delivered yet (the result is incomplete, the retry looks again), and one that is
        marked done counts as delivered. The key carries the assignment version and the user. No key (no version
        column in the database) means no dedupe, as before the club work.
        """
        if key is None:
            delivery = await self.notification_controller.notify_organizer(
                user=user,
                booking=booking,
                trigger_event=trigger_event,
                meeting_url=meeting_url,
            )
            return _OrganizerSend(sent=_delivered_any(delivery), complete=_delivered_all(delivery))
        state = self.notification_state_controller
        room = booking.uid
        owned: list[str] = []
        busy = False
        for channel in ("telegram", "email"):
            done_key = f"{key}:{channel}"
            if await state.was_notified(room, done_key):
                continue
            if not await state.claim_notification(
                room=room,
                ttl_seconds=CLAIM_IN_FLIGHT_SECONDS,
                key=f"{done_key}:sending",
            ):
                busy = True
                continue
            if await state.was_notified(room, done_key):
                # Delivered by another handler between the first look and the claim.
                await self._release_claims(booking=booking, keys=[f"{done_key}:sending"])
                continue
            owned.append(channel)
        if not owned:
            if busy:
                logger.info(f"Reassignment message {key} is being sent by another handler, it is not done yet")
            else:
                logger.info(f"Reassignment message {key} was already sent")
            return _OrganizerSend(sent=False, complete=not busy)
        try:
            delivery = await self.notification_controller.notify_organizer(
                user=user,
                booking=booking,
                trigger_event=trigger_event,
                meeting_url=meeting_url,
                telegram="telegram" in owned,
                email="email" in owned,
            )
            confirmed = [channel for channel in owned if not _channel_failed(delivery, channel)]
            for channel in confirmed:
                try:
                    await state.mark_notified(
                        room=room,
                        ttl_seconds=meeting_link_ttl_seconds(booking),
                        key=f"{key}:{channel}",
                    )
                except Exception as error:  # noqa: BLE001
                    # Delivered: do not fail the handling over the mark, a repeat may at worst send once more.
                    logger.warning(f"Delivery mark was not written: {type(error).__name__}", booking_uid=booking.uid)
        finally:
            await self._release_claims(booking=booking, keys=[f"{key}:{channel}:sending" for channel in owned])
        return _OrganizerSend(sent=_delivered_any(delivery), complete=len(confirmed) == len(owned) and not busy)

    async def _release_claims(self, *, booking: BookingDTO, keys: list[str]) -> None:
        """Give short claims back; a failure is logged only, the claim runs out by itself within minutes."""
        for claim_key in keys:
            try:
                await self.notification_state_controller.release_claim(room=booking.uid, key=claim_key)
            except Exception as error:  # noqa: BLE001
                logger.warning(f"Message claim was not released: {type(error).__name__}", booking_uid=booking.uid)

    async def _handle_cancelled(self, booking_event: BookingEventDTO) -> None:
        booking = await self.db.get_booking(booking_event.payload.uid)

        # calendar-pay cancelled this booking because it was never paid for. Such a
        # booking was never confirmed: creating it fires BOOKING_REQUESTED, which is
        # not in TriggerEvent, so the organizer was never told about the meeting. The
        # meeting does not exist either - it is created in _handle_created.
        # There is nothing to announce and nothing to clean up, and a
        # cancellation email plus a Telegram message would just be spam - worse, the
        # client's one promises a refund of money that was never taken.
        #
        # The reason is taken from the event and not from the database on purpose.
        # Cal.com sends this webhook BEFORE it writes the cancellation to the booking
        # (handleCancelBooking.ts: sendPayload at :468, the update at :541 and :588),
        # so a reader that is quick enough finds the row still without a reason and
        # announces the cancellation anyway. That is exactly what happened in
        # production on 11 Aug: thirteen people got letters about a refund of money
        # they had never paid.
        cancellation_reason = booking_event.payload.cancellation_reason or booking.cancellation_reason
        if (cancellation_reason or "").startswith(CALENDAR_PAY_CANCELLATION_PREFIX):
            logger.info(
                "Skipping cancellation notifications: booking was cancelled by calendar-pay as unpaid",
                cancellation_reason=cancellation_reason,
            )
            return

        await self.notification_controller.notify_organizer(
            user=booking.user,
            booking=booking,
            trigger_event=booking_event.trigger_event,
            meeting_url=None,
        )
        # Cal.com decides the refund at the moment of cancellation and sends it along with
        # the event. We could not work it out again here: the rule depends on how long was
        # left before the meeting back then, and by now that is a different number.
        await self.notification_controller.notify_client(
            booking=booking,
            trigger_event=booking_event.trigger_event,
            meeting_url=None,
            refund=booking_event.payload.refund,
        )
        try:
            await self.meeting_controller.cancel_meeting(booking=booking)
        except Exception:
            logger.exception("Error while cancelling Zoom meeting")

    async def _background_processing(self, booking_event: BookingEventDTO) -> None:
        booking = await self.db.get_booking(booking_event.payload.uid)
        with self._booking_log_context(booking_uid=booking_event.payload.uid, booking=booking):
            logger.info("Processing booking event", type=booking_event.trigger_event)
            try:
                match booking_event.trigger_event:
                    case TriggerEvent.BOOKING_CREATED:
                        await self._handle_created(booking_event)
                    case TriggerEvent.BOOKING_RESCHEDULED:
                        await self._handle_rescheduled(booking_event)
                    case TriggerEvent.BOOKING_PAYMENT_INITIATED:
                        await self._handle_reassigned(booking_event)
                    case TriggerEvent.BOOKING_CANCELLED:
                        await self._handle_cancelled(booking_event)
                    case _:
                        logger.warning("Unknown trigger event", event=booking_event.trigger_event)
            except Exception:
                logger.exception("Error in background processing")
