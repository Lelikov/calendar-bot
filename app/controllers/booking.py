import datetime
from collections.abc import Iterator
from contextlib import contextmanager

import structlog
from structlog.contextvars import bind_contextvars, unbind_contextvars

from app.controllers.meet_notification_state import (
    MEETING_LINK_PENDING_KEY,
    MEETING_LINK_SENT_KEY,
    meeting_link_room,
    meeting_link_ttl_seconds,
)
from app.controllers.meeting import ACCEPTED_BOOKING_STATUS
from app.dtos import BookingDTO, BookingEventDTO, MeetingLinksDTO, TriggerEvent, UserDTO
from app.interfaces.booking import IBookingDatabaseAdapter
from app.interfaces.booking_constraints import IBookingConstraintsAnalyzer
from app.interfaces.meeting import IMeetingController, INotificationStateController
from app.interfaces.notification import INotificationController
from app.settings import Settings


logger = structlog.get_logger(__name__)

BOOKING_REMINDER_NOTIFICATION_KEY = "booking_reminder_notified"
BOOKING_REMINDER_TTL_SECONDS = 60 * 60 * 24
REASSIGN_PREVIOUS_KEY = "reassign_prev"
REASSIGN_NEW_KEY = "reassign_new"


# Prefix that calendar-pay puts into cancellationReason. That field is the only one
# Cal.com's cancel API accepts, so it is the only way to tell an automatic cancellation
# of an unpaid booking from one made by a human. Tags after the prefix: "unpaid" means
# the payment was started and abandoned, "abandoned" means it was never started.
CALENDAR_PAY_CANCELLATION_PREFIX = "[calendar-pay:"


class BookingController:
    def __init__(
        self,
        db: IBookingDatabaseAdapter,
        meeting_controller: IMeetingController,
        notification_controller: INotificationController,
        notification_state_controller: INotificationStateController,
        booking_constraints_analyzer: IBookingConstraintsAnalyzer,
        settings: Settings,
    ) -> None:
        self.db = db
        self.meeting_controller = meeting_controller
        self.notification_controller = notification_controller
        self.notification_state_controller = notification_state_controller
        self.booking_constraints_analyzer = booking_constraints_analyzer
        self.client_meeting_prefix = "client_"
        self.settings = settings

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
        await self.handle_reassigned_for_current(booking_uid=booking_uid)

    async def _handle_club_transfer_reassignment(self, *, booking_uid: str) -> bool:  # noqa: ARG002
        """Stand for the club transfer flow: True when the webhook belongs to a transfer and was fully handled there."""
        return False

    async def handle_reassigned_for_current(self, *, booking_uid: str) -> bool:
        """Handle the ordinary reassignment: Zoom and the link go to whoever holds the booking under the lock.

        Returns True when the Zoom step succeeded or there was nothing to move (booking gone, not accepted, held by
        the service user); False when the Zoom step failed or gave no link for an accepted booking. The webhook
        handler ignores the value; the club step keeps a deferred reassignment until it is True.

        The webhook says only that the booking changed hands. The earlier read tells whom to tell "you no longer hold
        it"; everything else comes from the booking read under the lock, so a reassignment that lands in between
        (or a webhook delivered late) cannot make the bot act for a psychologist who no longer has the booking.
        """
        booking = await self.db.get_booking(booking_uid)
        if booking is None:
            logger.warning("Booking not found while handling reassignment")
            return True
        try:
            meeting_url, current = await self.meeting_controller.reassign_organizer(booking=booking)
        except Exception:
            logger.exception("Error while reassigning Zoom organizer, notifying without link")
            meeting_url, current = None, booking
        if current.user is None:
            logger.error("Reassigned booking has no organizer, nobody is notified")
            return True
        if self._is_service_user(current.user.id):
            logger.info("Booking is held by the service user, nobody is notified")
            return True
        await self._notify_previous_organizer(
            previous_id=booking.reassign_by_id,
            version=booking.assignment_version,
            current=current,
        )
        await self._notify_new_organizer(current=current, meeting_url=meeting_url)
        return meeting_url is not None or current.status != ACCEPTED_BOOKING_STATUS

    def _is_service_user(self, user_id: int | None) -> bool:
        return user_id is not None and user_id == self.settings.booking_service_user_id

    async def _notify_previous_organizer(
        self,
        *,
        previous_id: int | None,
        version: int | None,
        current: BookingDTO,
    ) -> None:
        if previous_id is None or self._is_service_user(previous_id):
            return
        if current.user is not None and previous_id == current.user.id:
            return
        previous = await self.db.get_user_by_id(user_id=previous_id)
        if previous is None:
            return
        await self._notify_once(
            booking=current,
            key=None if version is None else f"{REASSIGN_PREVIOUS_KEY}:{version}:{previous.id}",
            user=previous,
            trigger_event=TriggerEvent.BOOKING_CANCELLED,
            meeting_url=None,
        )

    async def _notify_new_organizer(self, *, current: BookingDTO, meeting_url: str | None) -> None:
        if current.user is None:
            return
        sent = await self._notify_once(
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
        if sent:
            await self._remember_missing_link(booking=current, role="organizer", meeting_url=meeting_url)

    async def _notify_once(
        self,
        *,
        booking: BookingDTO,
        key: str | None,
        user: UserDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None,
    ) -> bool:
        """Send an organizer message unless this key was already claimed; True when it was sent.

        The key is claimed atomically BEFORE the send: two webhooks for one booking run one after another under
        the booking lock, but the send happens after the lock, and a check-then-mark would let both send. A send
        that raises gives the claim back, so a retry can deliver. The key carries the assignment version and the
        user. No key (no version column in the database) means no dedupe, as before the club work.
        """
        if key is None:
            await self.notification_controller.notify_organizer(
                user=user,
                booking=booking,
                trigger_event=trigger_event,
                meeting_url=meeting_url,
            )
            return True
        won = await self.notification_state_controller.claim_notification(
            room=booking.uid,
            ttl_seconds=meeting_link_ttl_seconds(booking),
            key=key,
        )
        if not won:
            logger.info(f"Reassignment message {key} was already sent")
            return False
        try:
            await self.notification_controller.notify_organizer(
                user=user,
                booking=booking,
                trigger_event=trigger_event,
                meeting_url=meeting_url,
            )
        except BaseException:
            await self.notification_state_controller.release_claim(room=booking.uid, key=key)
            raise
        return True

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
