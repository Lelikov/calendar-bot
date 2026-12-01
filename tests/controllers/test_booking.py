from unittest.mock import AsyncMock

import pytest

from app.controllers.booking import CALENDAR_PAY_CANCELLATION_PREFIX, BookingController
from app.controllers.jitsi_meeting import JITSI_MARKER_METADATA_KEY
from app.controllers.meet_notification_state import MEETING_LINK_PENDING_KEY, MEETING_LINK_SENT_KEY
from app.dtos import (
    BookingDTO,
    BookingEventDTO,
    BookingEventOrganizerDTO,
    BookingEventPayloadDTO,
    MeetingLinksDTO,
    TriggerEvent,
)
from tests.factories import make_booking, make_settings, make_user


def make_event(trigger_event: TriggerEvent, **payload_overrides: object) -> BookingEventDTO:
    fields: dict = {
        "attendees": [],
        "end_time": "2026-01-01T13:00:00Z",
        "organizer": BookingEventOrganizerDTO(name="Psychologist", email="psychologist@example.test", time_zone="UTC"),
        "start_time": "2026-01-01T12:00:00Z",
        "title": "Consultation",
        "uid": "booking-uid",
    }
    fields.update(payload_overrides)
    return BookingEventDTO(payload=BookingEventPayloadDTO(**fields), trigger_event=trigger_event)


class Env:
    def __init__(self, booking: BookingDTO) -> None:
        self.db = AsyncMock()
        self.db.get_booking.return_value = booking
        self.db.get_user_by_id.return_value = make_user(id=7, email="previous@example.test")
        self.meeting = AsyncMock()
        self.meeting.create_meeting.return_value = MeetingLinksDTO("o", "c")
        self.meeting.reschedule_meeting.return_value = MeetingLinksDTO("o", "c")
        self.meeting.reassign_organizer.return_value = "o"
        self.notifications = AsyncMock()
        self.state = AsyncMock()
        self.state.was_notified.return_value = False
        self.jitsi = AsyncMock()
        self.jitsi.handles.return_value = False
        self.controller = BookingController(
            db=self.db,
            meeting_controller=self.meeting,
            jitsi_meeting_controller=self.jitsi,
            notification_controller=self.notifications,
            notification_state_controller=self.state,
            booking_constraints_analyzer=AsyncMock(),
            settings=make_settings(is_enable_booking_constraints=False),
        )


@pytest.fixture
def booking() -> BookingDTO:
    return make_booking(user=make_user())


@pytest.fixture
def env(booking: BookingDTO) -> Env:
    return Env(booking)


async def test_created_booking_notifies_with_zoom_links(env: Env, booking: BookingDTO) -> None:
    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_CREATED))

    env.meeting.create_meeting.assert_awaited_once_with(booking=booking)
    assert env.notifications.notify_organizer.await_args.kwargs["meeting_url"] == "o"
    assert env.notifications.notify_client.await_args.kwargs["meeting_url"] == "c"


async def test_rescheduled_booking_uses_reschedule_meeting(env: Env, booking: BookingDTO) -> None:
    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_RESCHEDULED))

    env.meeting.reschedule_meeting.assert_awaited_once_with(booking=booking)
    env.meeting.create_meeting.assert_not_awaited()
    assert env.notifications.notify_organizer.await_args.kwargs["meeting_url"] == "o"
    assert env.notifications.notify_client.await_args.kwargs["meeting_url"] == "c"


async def test_reassigned_booking_uses_reassign_organizer(env: Env, booking: BookingDTO) -> None:
    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED))

    env.meeting.reassign_organizer.assert_awaited_once_with(booking=booking)
    calls = env.notifications.notify_organizer.await_args_list
    assert [c.kwargs["trigger_event"] for c in calls] == [TriggerEvent.BOOKING_CANCELLED, TriggerEvent.BOOKING_CREATED]
    assert calls[1].kwargs["meeting_url"] == "o"


async def test_cancelled_booking_cancels_meeting(env: Env, booking: BookingDTO) -> None:
    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_CANCELLED))

    env.meeting.cancel_meeting.assert_awaited_once_with(booking=booking)
    env.notifications.notify_organizer.assert_awaited_once()
    env.notifications.notify_client.assert_awaited_once()


async def test_calendar_pay_cancellation_does_not_touch_meeting(env: Env) -> None:
    event = make_event(
        TriggerEvent.BOOKING_CANCELLED,
        cancellation_reason=f"{CALENDAR_PAY_CANCELLATION_PREFIX}unpaid] never paid",
    )

    await env.controller.handle_booking(event)

    env.meeting.cancel_meeting.assert_not_awaited()
    env.notifications.notify_organizer.assert_not_awaited()


@pytest.mark.parametrize(
    "trigger_event",
    [TriggerEvent.BOOKING_CREATED, TriggerEvent.BOOKING_RESCHEDULED],
)
async def test_meeting_failure_does_not_stop_notifications(env: Env, trigger_event: TriggerEvent) -> None:
    env.meeting.create_meeting.side_effect = RuntimeError("zoom is down")
    env.meeting.reschedule_meeting.side_effect = RuntimeError("zoom is down")

    await env.controller.handle_booking(make_event(trigger_event))

    assert env.notifications.notify_organizer.await_args.kwargs["meeting_url"] is None
    assert env.notifications.notify_client.await_args.kwargs["meeting_url"] is None


async def test_reassign_failure_still_notifies_organizer(env: Env) -> None:
    env.meeting.reassign_organizer.side_effect = RuntimeError("zoom is down")

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED))

    assert env.notifications.notify_organizer.await_args.kwargs["meeting_url"] is None
    assert env.notifications.notify_organizer.await_args.kwargs["trigger_event"] == TriggerEvent.BOOKING_CREATED


async def test_cancel_failure_does_not_stop_notifications(env: Env) -> None:
    env.meeting.cancel_meeting.side_effect = RuntimeError("zoom is down")

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_CANCELLED))

    env.notifications.notify_organizer.assert_awaited_once()
    env.notifications.notify_client.assert_awaited_once()


def pending_link_rooms(env: Env) -> list[str]:
    return [
        call.kwargs["room"]
        for call in env.state.mark_notified.await_args_list
        if call.kwargs["key"] == MEETING_LINK_PENDING_KEY
    ]


async def test_booking_with_links_marks_nothing_pending(env: Env) -> None:
    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_CREATED))

    assert pending_link_rooms(env) == []


@pytest.mark.parametrize("trigger_event", [TriggerEvent.BOOKING_CREATED, TriggerEvent.BOOKING_RESCHEDULED])
async def test_booking_without_meeting_marks_both_links_pending(env: Env, trigger_event: TriggerEvent) -> None:
    env.meeting.create_meeting.return_value = MeetingLinksDTO(None, None)
    env.meeting.reschedule_meeting.return_value = MeetingLinksDTO(None, None)

    await env.controller.handle_booking(make_event(trigger_event))

    assert pending_link_rooms(env) == ["booking-uid:organizer", "booking-uid:client"]


async def test_reassignment_without_link_marks_organizer_pending(env: Env) -> None:
    env.meeting.reassign_organizer.return_value = None

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED))

    assert pending_link_rooms(env) == ["booking-uid:organizer"]
    # A link sent to the previous organizer must not count as sent to the new one.
    env.state.clear_notified.assert_awaited_once_with(room="booking-uid:organizer", key=MEETING_LINK_SENT_KEY)


async def test_reminder_without_link_marks_client_pending(env: Env) -> None:
    env.meeting.get_meeting_url.return_value = None

    await env.controller.handle_booking_reminder(0, 0, "booking-uid")

    assert pending_link_rooms(env) == ["booking-uid:client"]


# JITSI-FALLBACK: the tests below go together with the fallback.
JITSI_METADATA = {JITSI_MARKER_METADATA_KEY: "booking-uid"}


def use_jitsi(env: Env) -> None:
    env.jitsi.handles.return_value = True


@pytest.mark.parametrize(
    ("trigger_event", "is_reschedule"),
    [(TriggerEvent.BOOKING_CREATED, False), (TriggerEvent.BOOKING_RESCHEDULED, True)],
)
async def test_jitsi_provider_makes_new_meetings_the_old_way(
    env: Env,
    booking: BookingDTO,
    trigger_event: TriggerEvent,
    is_reschedule: bool,
) -> None:
    use_jitsi(env)

    await env.controller.handle_booking(make_event(trigger_event))

    env.jitsi.process_booking.assert_awaited_once_with(
        booking=booking,
        trigger_event=trigger_event,
        is_reschedule=is_reschedule,
    )
    env.meeting.create_meeting.assert_not_awaited()
    env.meeting.reschedule_meeting.assert_not_awaited()
    env.notifications.notify_organizer.assert_not_awaited()


async def test_zoom_provider_does_not_touch_jitsi(env: Env) -> None:
    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_CREATED))

    env.jitsi.process_booking.assert_not_awaited()
    env.meeting.create_meeting.assert_awaited_once()


async def test_zoom_reschedule_of_a_jitsi_booking_drops_its_chat(env: Env, booking: BookingDTO) -> None:
    previous = make_booking(uid="previous-uid", metadata={JITSI_MARKER_METADATA_KEY: "previous-uid"})
    booking.from_reschedule = "previous-uid"
    env.db.get_booking.side_effect = {"booking-uid": booking, "previous-uid": previous}.get

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_RESCHEDULED))

    env.jitsi.delete_chat.assert_awaited_once_with(booking=previous)
    env.meeting.reschedule_meeting.assert_awaited_once_with(booking=booking)


async def test_jitsi_booking_is_reassigned_the_old_way_whatever_the_provider(env: Env, booking: BookingDTO) -> None:
    booking.metadata = JITSI_METADATA

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED))

    env.jitsi.reassign_organizer.assert_awaited_once_with(booking=booking)
    env.meeting.reassign_organizer.assert_not_awaited()


async def test_jitsi_booking_is_cancelled_the_old_way_whatever_the_provider(env: Env, booking: BookingDTO) -> None:
    booking.metadata = JITSI_METADATA

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_CANCELLED))

    env.jitsi.cancel_meeting.assert_awaited_once_with(booking=booking)
    env.meeting.cancel_meeting.assert_not_awaited()
    env.notifications.notify_client.assert_awaited_once()


async def test_zoom_booking_is_cancelled_in_zoom_while_jitsi_makes_new_meetings(env: Env, booking: BookingDTO) -> None:
    env.controller.settings = make_settings(is_enable_booking_constraints=False, meeting_provider="jitsi")

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_CANCELLED))

    env.meeting.cancel_meeting.assert_awaited_once_with(booking=booking)
    env.jitsi.cancel_meeting.assert_not_awaited()
