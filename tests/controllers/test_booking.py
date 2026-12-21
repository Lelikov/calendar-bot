from unittest.mock import AsyncMock

import pytest

from app.controllers.booking import CALENDAR_PAY_CANCELLATION_PREFIX, BookingController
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
        self.booking = booking
        self.db = AsyncMock()
        self.db.get_booking.return_value = booking
        self.db.get_user_by_id.return_value = make_user(id=7, email="previous@example.test")
        self.meeting = AsyncMock()
        self.meeting.create_meeting.return_value = MeetingLinksDTO("o", "c")
        self.meeting.reschedule_meeting.return_value = MeetingLinksDTO("o", "c")
        self.meeting.reassign_organizer.return_value = ("o", booking)
        self.notifications = AsyncMock()
        self.state = AsyncMock()
        self.state.was_notified.return_value = False
        self.controller = BookingController(
            db=self.db,
            meeting_controller=self.meeting,
            notification_controller=self.notifications,
            notification_state_controller=self.state,
            booking_constraints_analyzer=AsyncMock(),
            settings=make_settings(is_enable_booking_constraints=False),
        )


@pytest.fixture
def booking() -> BookingDTO:
    return make_booking(user=make_user(), reassign_by_id=7)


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
    env.meeting.reassign_organizer.return_value = (None, env.booking)

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED))

    assert pending_link_rooms(env) == ["booking-uid:organizer"]
    # A link sent to the previous organizer must not count as sent to the new one.
    env.state.clear_notified.assert_awaited_once_with(room="booking-uid:organizer", key=MEETING_LINK_SENT_KEY)


async def test_reminder_without_link_marks_client_pending(env: Env) -> None:
    env.meeting.get_meeting_url.return_value = None

    await env.controller.handle_booking_reminder(0, 0, "booking-uid")

    assert pending_link_rooms(env) == ["booking-uid:client"]


def notified_keys(env: Env) -> list[str]:
    return [
        call.kwargs["key"]
        for call in env.state.mark_notified.await_args_list
        if call.kwargs["key"].startswith("reassign_")
    ]


async def test_reassign_dedupe_keys_name_the_version_and_the_user(env: Env) -> None:
    await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")

    assert notified_keys(env) == ["reassign_prev:0:7", "reassign_new:0:1"]
    rooms = {
        call.kwargs["room"]
        for call in env.state.mark_notified.await_args_list
        if call.kwargs["key"].startswith("reassign_")
    }
    assert rooms == {"booking-uid"}


async def test_reassign_notification_that_failed_to_send_is_not_marked_and_is_retried(env: Env) -> None:
    sent: list[TriggerEvent] = []

    async def deliver(**kwargs: object) -> None:
        if kwargs["trigger_event"] == TriggerEvent.BOOKING_CREATED and not sent:
            sent.append(TriggerEvent.BOOKING_CREATED)
            msg = "telegram is down"
            raise RuntimeError(msg)

    env.notifications.notify_organizer.side_effect = deliver
    marked: set[str] = set()
    env.state.was_notified.side_effect = lambda room, key: f"{key}:{room}" in marked
    env.state.mark_notified.side_effect = lambda room, key, **_: marked.add(f"{key}:{room}")

    with pytest.raises(RuntimeError):
        await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")
    assert "reassign_new:0:1:booking-uid" not in marked
    assert "reassign_prev:0:7:booking-uid" in marked

    await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")

    triggers = [call.kwargs["trigger_event"] for call in env.notifications.notify_organizer.await_args_list]
    assert triggers == [TriggerEvent.BOOKING_CANCELLED, TriggerEvent.BOOKING_CREATED, TriggerEvent.BOOKING_CREATED]
    assert "reassign_new:0:1:booking-uid" in marked


async def test_reassign_does_not_tell_the_current_organizer_they_lost_the_booking(env: Env) -> None:
    same = make_booking(user=make_user(id=1), reassign_by_id=1)
    env.db.get_booking.return_value = same
    env.db.get_user_by_id.return_value = make_user(id=1)
    env.meeting.reassign_organizer.return_value = ("o", same)

    await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")

    triggers = [call.kwargs["trigger_event"] for call in env.notifications.notify_organizer.await_args_list]
    assert triggers == [TriggerEvent.BOOKING_CREATED]
