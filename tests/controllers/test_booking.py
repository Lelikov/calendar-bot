from unittest.mock import AsyncMock

import pytest

from app.controllers.booking import CALENDAR_PAY_CANCELLATION_PREFIX, BookingController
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
        self.controller = BookingController(
            db=self.db,
            meeting_controller=self.meeting,
            notification_controller=self.notifications,
            notification_state_controller=AsyncMock(),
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
