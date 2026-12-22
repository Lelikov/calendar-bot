import asyncio
from unittest.mock import AsyncMock

import pytest

from app.controllers.booking import CALENDAR_PAY_CANCELLATION_PREFIX, CLAIM_IN_FLIGHT_SECONDS, BookingController
from app.controllers.meet_notification_state import (
    MEETING_LINK_PENDING_KEY,
    MEETING_LINK_SENT_KEY,
    NotificationStateController,
)
from app.dtos import (
    BookingDTO,
    BookingEventDTO,
    BookingEventOrganizerDTO,
    BookingEventPayloadDTO,
    MeetingLinksDTO,
    NewOrganizerDeliveryDTO,
    TriggerEvent,
)
from tests.factories import make_booking, make_settings, make_user
from tests.fakes import FakeBookingReassignClient, FakeCache, FakeClubAccessStateDb


DELIVERED = NewOrganizerDeliveryDTO(telegram="delivered", email="sent")
BOTH_DOWN = NewOrganizerDeliveryDTO(telegram="failed", email="failed")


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
        self.notifications.notify_organizer.return_value = DELIVERED
        self.state = AsyncMock()
        self.state.was_notified.return_value = False
        self.state.claim_notification.return_value = True
        self.controller = BookingController(
            db=self.db,
            meeting_controller=self.meeting,
            notification_controller=self.notifications,
            notification_state_controller=self.state,
            booking_constraints_analyzer=AsyncMock(),
            settings=make_settings(is_enable_booking_constraints=False),
            club_state_db=FakeClubAccessStateDb(),
            reassign_client=FakeBookingReassignClient(),
            transfer_completer=AsyncMock(),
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

    calls = env.notifications.notify_organizer.await_args_list
    assert [call.kwargs["trigger_event"] for call in calls] == [
        TriggerEvent.BOOKING_CANCELLED,
        TriggerEvent.BOOKING_CREATED,
    ]
    assert [call.kwargs["meeting_url"] for call in calls] == [None, None]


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


def claimed_keys(env: Env) -> list[str]:
    return [call.kwargs["key"] for call in env.state.claim_notification.await_args_list]


def use_real_state(env: Env) -> FakeCache:
    cache = FakeCache()
    env.controller.notification_state_controller = NotificationStateController(cache_controller=cache)
    return cache


def triggers_sent(env: Env) -> list[TriggerEvent]:
    return [call.kwargs["trigger_event"] for call in env.notifications.notify_organizer.await_args_list]


async def test_reassign_dedupe_keys_name_the_version_and_the_user(env: Env) -> None:
    await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")

    assert claimed_keys(env) == [
        "reassign_prev:0:7:telegram:sending",
        "reassign_prev:0:7:email:sending",
        "reassign_new:0:1:telegram:sending",
        "reassign_new:0:1:email:sending",
    ]
    rooms = {call.kwargs["room"] for call in env.state.claim_notification.await_args_list}
    assert rooms == {"booking-uid"}


async def test_reassign_notification_that_failed_to_send_gives_the_claim_back_and_is_retried(env: Env) -> None:
    cache = use_real_state(env)
    failures = [RuntimeError("telegram is down")]

    async def deliver(**kwargs: object) -> NewOrganizerDeliveryDTO:
        if kwargs["trigger_event"] == TriggerEvent.BOOKING_CREATED and failures:
            raise failures.pop()
        return DELIVERED

    env.notifications.notify_organizer.side_effect = deliver

    with pytest.raises(RuntimeError):
        await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")
    assert "reassign_new:0:1:telegram:booking-uid" not in cache.store
    assert "reassign_new:0:1:email:booking-uid" not in cache.store
    assert "reassign_prev:0:7:telegram:booking-uid" in cache.store

    await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")

    assert triggers_sent(env) == [
        TriggerEvent.BOOKING_CANCELLED,
        TriggerEvent.BOOKING_CREATED,
        TriggerEvent.BOOKING_CREATED,
    ]
    assert "reassign_new:0:1:telegram:booking-uid" in cache.store
    assert "reassign_new:0:1:email:booking-uid" in cache.store


async def test_two_concurrent_handlers_send_each_message_once(env: Env) -> None:
    use_real_state(env)
    release = asyncio.Event()
    started = asyncio.Event()

    async def slow_send(**_: object) -> NewOrganizerDeliveryDTO:
        started.set()
        await release.wait()
        return DELIVERED

    env.notifications.notify_organizer.side_effect = slow_send

    first = asyncio.create_task(env.controller.handle_reassigned_for_current(booking_uid="booking-uid"))
    await started.wait()
    second = asyncio.create_task(env.controller.handle_reassigned_for_current(booking_uid="booking-uid"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)

    assert sorted(triggers_sent(env)) == sorted([TriggerEvent.BOOKING_CANCELLED, TriggerEvent.BOOKING_CREATED])


async def test_concurrent_notify_once_for_one_key_sends_once(env: Env, booking: BookingDTO) -> None:
    use_real_state(env)
    release = asyncio.Event()

    async def slow_send(**_: object) -> NewOrganizerDeliveryDTO:
        await release.wait()
        return DELIVERED

    env.notifications.notify_organizer.side_effect = slow_send
    arguments = {
        "booking": booking,
        "key": "reassign_new:3:1",
        "user": make_user(),
        "trigger_event": TriggerEvent.BOOKING_CREATED,
        "meeting_url": None,
    }

    tasks = [asyncio.create_task(env.controller._notify_once(**arguments)) for _ in range(2)]  # noqa: SLF001
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks)

    assert sorted(result.sent for result in results) == [False, True]
    assert env.notifications.notify_organizer.await_count == 1


async def test_notify_once_gives_the_claim_back_when_the_send_is_cancelled(env: Env, booking: BookingDTO) -> None:
    cache = use_real_state(env)
    env.notifications.notify_organizer.side_effect = asyncio.CancelledError
    arguments = {
        "booking": booking,
        "key": "reassign_new:3:1",
        "user": make_user(),
        "trigger_event": TriggerEvent.BOOKING_CREATED,
        "meeting_url": None,
    }

    with pytest.raises(asyncio.CancelledError):
        await env.controller._notify_once(**arguments)  # noqa: SLF001

    assert cache.store == {}
    env.notifications.notify_organizer.side_effect = None
    assert (await env.controller._notify_once(**arguments)).sent is True  # noqa: SLF001


async def test_without_an_assignment_version_every_webhook_notifies_again_as_before(env: Env) -> None:
    unversioned = make_booking(user=make_user(id=1), reassign_by_id=7, assignment_version=None)
    env.db.get_booking.return_value = unversioned
    env.meeting.reassign_organizer.return_value = ("o", unversioned)

    await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")
    await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")

    assert triggers_sent(env) == [TriggerEvent.BOOKING_CANCELLED, TriggerEvent.BOOKING_CREATED] * 2
    env.state.claim_notification.assert_not_awaited()


async def test_a_cancelled_zoom_step_propagates_and_nobody_is_told(env: Env) -> None:
    env.meeting.reassign_organizer.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")

    env.notifications.notify_organizer.assert_not_awaited()
    env.state.claim_notification.assert_not_awaited()


async def test_current_organizer_missing_under_the_lock_sends_nothing_and_marks_nothing(env: Env) -> None:
    vanished = make_booking(user=None, reassign_by_id=7)
    env.meeting.reassign_organizer.return_value = (None, vanished)

    await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")

    env.notifications.notify_organizer.assert_not_awaited()
    env.state.claim_notification.assert_not_awaited()
    env.state.mark_notified.assert_not_awaited()


async def test_reassign_does_not_tell_the_current_organizer_they_lost_the_booking(env: Env) -> None:
    same = make_booking(user=make_user(id=1), reassign_by_id=1)
    env.db.get_booking.return_value = same
    env.db.get_user_by_id.return_value = make_user(id=1)
    env.meeting.reassign_organizer.return_value = ("o", same)

    await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")

    triggers = [call.kwargs["trigger_event"] for call in env.notifications.notify_organizer.await_args_list]
    assert triggers == [TriggerEvent.BOOKING_CREATED]


# A message to a psychologist: a short claim while it is in flight, the long mark only once it is delivered


class Crash(BaseException):
    """Stands for a process that died: it is not an Exception."""


def real_state(env: Env, *, now: list[float]) -> FakeCache:
    cache = FakeCache(clock=lambda: now[0])
    env.controller.notification_state_controller = NotificationStateController(cache_controller=cache)
    return cache


def ttl_of(cache: FakeCache, key: str, *, now: list[float]) -> float | None:
    entry = cache.store.get(key)
    return None if entry is None or entry[1] is None else entry[1] - now[0]


async def test_the_claim_is_short_while_sending_and_the_long_mark_comes_after_delivery(env: Env) -> None:
    now = [1000.0]
    cache = real_state(env, now=now)
    seen: dict[str, float | None] = {}

    async def deliver(**kwargs: object) -> NewOrganizerDeliveryDTO:
        if kwargs["trigger_event"] == TriggerEvent.BOOKING_CREATED:
            seen["sending"] = ttl_of(cache, "reassign_new:0:1:telegram:sending:booking-uid", now=now)
            seen["done"] = ttl_of(cache, "reassign_new:0:1:telegram:booking-uid", now=now)
        return DELIVERED

    env.notifications.notify_organizer.side_effect = deliver

    assert await env.controller.handle_reassigned_for_current(booking_uid="booking-uid") is True

    assert seen["done"] is None
    assert seen["sending"] is not None
    assert seen["sending"] <= CLAIM_IN_FLIGHT_SECONDS
    assert ttl_of(cache, "reassign_new:0:1:telegram:booking-uid", now=now) > CLAIM_IN_FLIGHT_SECONDS
    assert ttl_of(cache, "reassign_new:0:1:telegram:sending:booking-uid", now=now) is None


async def test_a_process_that_died_after_the_claim_does_not_lose_the_message(env: Env) -> None:
    now = [1000.0]
    cache = real_state(env, now=now)
    env.notifications.notify_organizer.side_effect = Crash

    with pytest.raises(Crash):
        await env.controller.handle_reassigned_for_current(booking_uid="booking-uid")
    # The in-flight claims stay as the dead process left them (the release was never reached in a real crash).
    cache.store["reassign_new:0:1:telegram:sending:booking-uid"] = (1, now[0] + CLAIM_IN_FLIGHT_SECONDS)
    cache.store["reassign_new:0:1:email:sending:booking-uid"] = (1, now[0] + CLAIM_IN_FLIGHT_SECONDS)
    env.notifications.notify_organizer.side_effect = None
    env.notifications.notify_organizer.reset_mock()

    # Another handler meets the claim: the message is not delivered yet, and it says so.
    assert await env.controller.handle_reassigned_for_current(booking_uid="booking-uid") is False
    new_user_calls = [
        call
        for call in env.notifications.notify_organizer.await_args_list
        if call.kwargs["trigger_event"] == TriggerEvent.BOOKING_CREATED
    ]
    assert new_user_calls == []

    now[0] += CLAIM_IN_FLIGHT_SECONDS + 1

    assert await env.controller.handle_reassigned_for_current(booking_uid="booking-uid") is True
    assert TriggerEvent.BOOKING_CREATED in triggers_sent(env)


async def test_a_failed_release_of_the_claim_only_delays_the_retry(env: Env) -> None:
    now = [1000.0]
    cache = real_state(env, now=now)
    env.notifications.notify_organizer.side_effect = lambda **kwargs: (
        BOTH_DOWN if kwargs["trigger_event"] == TriggerEvent.BOOKING_CREATED else DELIVERED
    )
    original_delete = cache.delete

    async def broken_delete(key: str) -> None:
        if "reassign_new" in key:
            msg = "cache is down"
            raise RuntimeError(msg)
        await original_delete(key)

    cache.delete = broken_delete  # type: ignore[method-assign]

    assert await env.controller.handle_reassigned_for_current(booking_uid="booking-uid") is False

    env.notifications.notify_organizer.side_effect = None
    env.notifications.notify_organizer.return_value = DELIVERED
    now[0] += CLAIM_IN_FLIGHT_SECONDS + 1

    assert await env.controller.handle_reassigned_for_current(booking_uid="booking-uid") is True
    assert triggers_sent(env).count(TriggerEvent.BOOKING_CREATED) == 2
