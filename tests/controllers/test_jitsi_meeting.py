"""JITSI-FALLBACK: tests of the meeting path used before Zoom. Delete together with the fallback."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest

from app.controllers.jitsi_meeting import JITSI_MARKER_METADATA_KEY, JitsiMeetingController, is_jitsi_booking
from app.dtos import BookingDTO, TriggerEvent, ZoomMeetingDTO, ZoomMeetingStatus
from tests.factories import make_booking, make_settings, make_user
from tests.fakes import FakeCache, FakeShortener, FakeZoomMeetingDb


START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def booking_at(**overrides: Any) -> BookingDTO:
    defaults: dict[str, Any] = {
        "start_time": START,
        "end_time": START + timedelta(hours=1),
        "user": make_user(),
        "metadata": {"cal": "data"},
    }
    defaults.update(overrides)
    return make_booking(**defaults)


class Env:
    def __init__(self) -> None:
        self.settings = make_settings(meeting_provider="jitsi")
        self.db = AsyncMock()
        self.db.get_booking.return_value = booking_at()
        self.zoom_db = FakeZoomMeetingDb()
        self.shortener = FakeShortener()
        self.chat = AsyncMock()
        self.chat.create_token = MagicMock(return_value="chat-token")
        self.meeting = AsyncMock()
        self.notifications = AsyncMock()
        self.cache = FakeCache()
        self.controller = JitsiMeetingController(
            db=self.db,
            zoom_db=self.zoom_db,
            shortener=self.shortener,
            chat_controller=self.chat,
            meeting_controller=self.meeting,
            notification_controller=self.notifications,
            cache=self.cache,
            settings=self.settings,
        )

    def metadata_writes(self) -> dict[str, str]:
        return {
            call.kwargs["metadata_key"]: call.kwargs["url"]
            for call in self.db.update_booking_meeting_url.await_args_list
        }


@pytest.fixture
def env() -> Env:
    return Env()


def test_mark_counts_only_for_the_booking_it_was_written_for() -> None:
    assert is_jitsi_booking(booking_at(metadata={JITSI_MARKER_METADATA_KEY: "booking-uid"}))
    assert is_jitsi_booking(booking_at(metadata=f'{{"{JITSI_MARKER_METADATA_KEY}": "booking-uid"}}'))
    # Cal.com copies metadata to the booking a reschedule makes.
    assert not is_jitsi_booking(booking_at(metadata={JITSI_MARKER_METADATA_KEY: "previous-uid"}))
    assert not is_jitsi_booking(booking_at(metadata=None))
    assert not is_jitsi_booking(None)


async def test_created_booking_gets_chat_links_mark_and_notifications(env: Env) -> None:
    booking = booking_at()

    await env.controller.process_booking(
        booking=booking,
        trigger_event=TriggerEvent.BOOKING_CREATED,
        is_reschedule=False,
    )

    env.chat.create_chat.assert_awaited_once()
    assert env.shortener.created == ["booking-uid", "client_booking-uid"]
    link = env.shortener.links["booking-uid"]
    assert link.long_url.startswith("https://meet.test/booking-uid?jwt_video=")
    assert (link.not_before, link.expires_at) == (
        START.timestamp() - 300,
        (START + timedelta(hours=1)).timestamp() + 300,
    )
    token = link.long_url.split("jwt_video=")[1].split("&")[0]
    claims = jwt.decode(token, options={"verify_signature": False})
    assert (claims["room"], claims["context"]["user"]["role"]) == ("booking-uid", "organizer")
    assert env.metadata_writes() == {
        JITSI_MARKER_METADATA_KEY: "booking-uid",
        "videoCallUrl": "https://short.test/booking-uid",
        "clientVideoCallUrl": "https://short.test/client_booking-uid",
    }
    assert is_jitsi_booking(booking)
    assert env.notifications.notify_organizer.await_args.kwargs["meeting_url"] == "https://short.test/booking-uid"
    assert env.notifications.notify_client.await_args.kwargs["meeting_url"] == "https://short.test/client_booking-uid"


async def test_rescheduled_jitsi_booking_keeps_its_short_links_and_drops_the_old_chat(env: Env) -> None:
    await env.shortener.create_url("old", 0, 0, "previous-uid")
    await env.shortener.create_url("old", 0, 0, "client_previous-uid")
    env.shortener.created.clear()
    booking = booking_at(from_reschedule="previous-uid", previous_booking=booking_at(uid="previous-uid"))

    await env.controller.process_booking(
        booking=booking,
        trigger_event=TriggerEvent.BOOKING_RESCHEDULED,
        is_reschedule=True,
    )

    assert env.shortener.renamed == [("previous-uid", "booking-uid"), ("client_previous-uid", "client_booking-uid")]
    assert env.shortener.created == []
    env.chat.delete_chat.assert_awaited_once_with(channel_id="previous-uid")
    env.meeting.cancel_meeting.assert_not_awaited()


async def test_rescheduled_zoom_booking_loses_its_zoom_meeting_and_gets_new_links(env: Env) -> None:
    previous = booking_at(uid="previous-uid")
    env.zoom_db.add(
        ZoomMeetingDTO(
            id=1,
            booking_uid="previous-uid",
            host_user_id="host-1",
            window_start=START,
            window_end=START + timedelta(minutes=54),
            status=ZoomMeetingStatus.SCHEDULED,
        ),
    )
    booking = booking_at(from_reschedule="previous-uid", previous_booking=previous)

    await env.controller.process_booking(
        booking=booking,
        trigger_event=TriggerEvent.BOOKING_RESCHEDULED,
        is_reschedule=True,
    )

    env.meeting.cancel_meeting.assert_awaited_once_with(booking=previous)
    env.chat.delete_chat.assert_not_awaited()
    assert env.shortener.created == ["booking-uid", "client_booking-uid"]
    assert env.shortener.renamed == []


async def test_long_link_is_used_when_shortify_fails(env: Env) -> None:
    env.shortener.failing_ids = {"booking-uid", "client_booking-uid"}

    await env.controller.process_booking(
        booking=booking_at(),
        trigger_event=TriggerEvent.BOOKING_CREATED,
        is_reschedule=False,
    )

    url = env.notifications.notify_organizer.await_args.kwargs["meeting_url"]
    assert url.startswith("https://meet.test/booking-uid?jwt_video=")


async def test_reassignment_takes_the_short_link_away_from_the_previous_organizer(env: Env) -> None:
    await env.shortener.create_url("old", 0, 0, "booking-uid")
    env.shortener.created.clear()
    # Before the link window: the previous organizer could not have opened the short link yet.
    upcoming = datetime.now(UTC) + timedelta(days=1)
    booking = booking_at(
        start_time=upcoming,
        end_time=upcoming + timedelta(hours=1),
        from_reschedule="previous-uid",
        metadata={"videoCallUrl": "https://short.test/booking-uid"},
    )

    await env.controller.reassign_organizer(booking=booking)

    env.chat.delete_chat.assert_awaited_once_with(channel_id="booking-uid")
    env.chat.create_chat.assert_awaited_once()
    # Not repointed: the previous organizer still has the old short url.
    assert env.shortener.renamed == []
    assert (env.shortener.deleted, env.shortener.created) == (["booking-uid"], ["booking-uid"])
    call = env.notifications.notify_organizer.await_args.kwargs
    assert (call["trigger_event"], call["meeting_url"]) == (
        TriggerEvent.BOOKING_CREATED,
        "https://short.test/booking-uid",
    )
    env.notifications.notify_admins.assert_not_awaited()


async def test_reassignment_tells_admins_when_the_previous_link_cannot_be_revoked(env: Env) -> None:
    await env.shortener.create_url("old", 0, 0, "booking-uid")
    env.shortener.failing_deletes = {"booking-uid"}

    await env.controller.reassign_organizer(booking=booking_at())

    assert "не удалось удалить" in env.notifications.notify_admins.await_args.args[0]


async def test_reassignment_tells_admins_about_a_direct_link_with_a_token(env: Env) -> None:
    booking = booking_at(metadata={"videoCallUrl": "https://meet.test/booking-uid?jwt_video=old"})

    await env.controller.reassign_organizer(booking=booking)

    assert "прямая ссылка" in env.notifications.notify_admins.await_args.args[0]


async def test_late_event_of_a_cancelled_booking_makes_nothing(env: Env) -> None:
    env.db.get_booking.return_value = booking_at(status="cancelled")

    await env.controller.process_booking(
        booking=booking_at(),
        trigger_event=TriggerEvent.BOOKING_CREATED,
        is_reschedule=False,
    )

    assert env.shortener.created == []
    env.chat.create_chat.assert_not_awaited()
    env.notifications.notify_client.assert_not_awaited()
    env.notifications.notify_organizer.assert_not_awaited()


async def test_creation_and_cancellation_share_the_booking_lock(env: Env) -> None:
    await env.controller.process_booking(
        booking=booking_at(),
        trigger_event=TriggerEvent.BOOKING_CREATED,
        is_reschedule=False,
    )
    await env.controller.cancel_meeting(booking=booking_at())

    assert env.cache.acquired == ["zoom:booking:booking-uid", "zoom:booking:booking-uid"]


async def test_repeated_event_keeps_the_links_made_by_the_first_one(env: Env) -> None:
    for _ in range(2):
        await env.controller.process_booking(
            booking=booking_at(),
            trigger_event=TriggerEvent.BOOKING_CREATED,
            is_reschedule=False,
        )

    assert env.shortener.created == ["booking-uid", "client_booking-uid"]
    assert env.notifications.notify_client.await_args.kwargs["meeting_url"] == "https://short.test/client_booking-uid"


async def test_booking_with_a_meeting_keeps_its_path_when_the_provider_is_switched(env: Env) -> None:
    marked = booking_at(metadata={JITSI_MARKER_METADATA_KEY: "booking-uid"})
    env.controller.settings = make_settings(meeting_provider="zoom")
    assert await env.controller.handles(booking=marked)
    assert not await env.controller.handles(booking=booking_at())

    env.controller.settings = make_settings(meeting_provider="jitsi")
    assert await env.controller.handles(booking=booking_at())
    env.zoom_db.add(
        ZoomMeetingDTO(
            id=1,
            booking_uid="booking-uid",
            host_user_id="host-1",
            window_start=START,
            window_end=START + timedelta(minutes=54),
            status=ZoomMeetingStatus.SCHEDULED,
        ),
    )
    assert not await env.controller.handles(booking=booking_at())


async def test_cancellation_deletes_the_chat_and_both_links(env: Env) -> None:
    await env.controller.cancel_meeting(booking=booking_at())

    env.chat.delete_chat.assert_awaited_once_with(channel_id="booking-uid")
    assert env.shortener.deleted == ["booking-uid", "client_booking-uid"]


async def test_repeated_event_after_cancellation_does_not_bring_the_meeting_back(env: Env) -> None:
    # Cal.com sends the cancellation before it writes the status: the database still says "accepted".
    await env.controller.cancel_meeting(booking=booking_at())

    await env.controller.process_booking(
        booking=booking_at(),
        trigger_event=TriggerEvent.BOOKING_CREATED,
        is_reschedule=False,
    )

    assert env.shortener.links == {}
    env.notifications.notify_client.assert_not_awaited()


async def test_reassignment_inside_the_link_window_tells_admins_the_token_cannot_be_revoked(env: Env) -> None:
    started = datetime.now(UTC) - timedelta(minutes=10)
    booking = booking_at(start_time=started, end_time=started + timedelta(hours=1))
    env.db.get_booking.return_value = booking

    await env.controller.reassign_organizer(booking=booking)

    assert "токен из неё отозвать нельзя" in env.notifications.notify_admins.await_args.args[0]
