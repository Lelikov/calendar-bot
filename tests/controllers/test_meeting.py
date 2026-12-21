import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from app.clients.zoom_client.exceptions import ZoomError, ZoomMeetingInProgressError
from app.controllers.meet_notification_state import NotificationStateController
from app.controllers.meeting import (
    CLIENT_EXTERNAL_ID_PREFIX,
    DELETE_AFTER_END_ATTEMPTS,
    NO_LINKS,
    MeetingController,
    end_and_delete,
    entry_url,
    meeting_window,
    pick_host,
)
from app.controllers.meeting_log import MeetingLogController
from app.dtos import (
    CleanupActionDTO,
    CleanupKind,
    EventTypeLicenseDTO,
    HostWindowDTO,
    MeetingLinksDTO,
    PublishedLinkDTO,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
    ZoomRegistrantDTO,
)
from tests.factories import make_booking, make_settings, make_user
from tests.fakes import FakeCache, FakeMeetingLogDb, FakeShortener, FakeZoomClient, FakeZoomMeetingDb


START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
WINDOW_START = datetime(2026, 1, 1, 11, 56, tzinfo=UTC)
WINDOW_END = datetime(2026, 1, 1, 12, 54, tzinfo=UTC)
HOSTS = ["host-1", "host-2", "host-3"]


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 1, 1, hour, minute, tzinfo=UTC)


def window(host: str, start: datetime, end: datetime) -> HostWindowDTO:
    return HostWindowDTO(booking_uid=f"uid-{host}", host_user_id=host, window_start=start, window_end=end)


def booking_at(start: datetime = START, **overrides: Any) -> Any:
    defaults: dict[str, Any] = {"start_time": start, "end_time": start + timedelta(hours=1), "user": make_user()}
    defaults.update(overrides)
    return make_booking(**defaults)


PROTECTED_EVENT_TYPE = EventTypeLicenseDTO(
    event_type_id=100,
    slug="consultation",
    uses_zoom_license=True,
    team_slug="zhivaya",
    team_limit=3,
)


class Env:
    def __init__(self) -> None:
        self.zoom_db = FakeZoomMeetingDb()
        self.log_db = FakeMeetingLogDb()
        self.zoom_client = FakeZoomClient()
        self.shortener = FakeShortener()
        self.cache = FakeCache()
        self.notifications = AsyncMock()
        self.booking_db = AsyncMock()
        self.booking_db.get_booking.return_value = make_booking(metadata={"cal": "data"})
        self.booking_db.get_event_type_license.return_value = PROTECTED_EVENT_TYPE
        self.controller = MeetingController(
            booking_db=self.booking_db,
            zoom_db=self.zoom_db,
            zoom_client=self.zoom_client,
            shortener=self.shortener,
            cache=self.cache,
            notification_controller=self.notifications,
            notification_state_controller=NotificationStateController(cache_controller=self.cache),
            meeting_log=MeetingLogController(log_db=self.log_db, zoom_db=self.zoom_db),
            settings=make_settings(),
        )

    def log_kinds(self) -> list[str]:
        return [entry.kind for entry in self.log_db.entries]

    def metadata_writes(self) -> dict[str, str]:
        return {
            call.kwargs["metadata_key"]: call.kwargs["url"]
            for call in self.booking_db.update_booking_meeting_url.await_args_list
        }


@pytest.fixture
def env() -> Env:
    return Env()


def test_meeting_window_uses_start_only() -> None:
    assert meeting_window(at(10, 0)) == (at(9, 56), at(10, 54))


class TestPickHost:
    def pick(self, windows: list[HostWindowDTO]) -> str | None:
        return pick_host(hosts=HOSTS, windows=windows, window_start=at(9, 56), window_end=at(10, 54))

    def test_none_busy_picks_first(self) -> None:
        assert self.pick([]) == "host-1"

    def test_skips_overlapping_host(self) -> None:
        assert self.pick([window("host-1", at(10, 30), at(11, 30))]) == "host-2"

    def test_all_overlapping_gives_none(self) -> None:
        assert self.pick([window(host, at(10, 0), at(11, 0)) for host in HOSTS]) is None

    def test_prefers_free_host_without_recent_meeting(self) -> None:
        assert self.pick([window("host-1", at(8, 56), at(9, 54))]) == "host-2"

    def test_recent_host_is_used_when_it_is_the_only_free_one(self) -> None:
        windows = [
            window("host-1", at(8, 56), at(9, 54)),
            window("host-2", at(10, 0), at(11, 0)),
            window("host-3", at(10, 0), at(11, 0)),
        ]
        assert self.pick(windows) == "host-1"

    def test_end_five_minutes_before_is_recent(self) -> None:
        assert self.pick([window("host-1", at(8, 50), at(9, 51))]) == "host-2"

    def test_end_six_minutes_before_is_not_recent(self) -> None:
        assert self.pick([window("host-1", at(8, 50), at(9, 50))]) == "host-1"


async def test_create_meeting_creates_zoom_meeting_and_publishes(env: Env) -> None:
    links = await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert (row.window_start, row.window_end) == (WINDOW_START, WINDOW_END)
    assert row.links_published_at is not None
    assert row.organizer is not None
    assert row.client is not None
    assert env.zoom_client.calls[0] == (
        "create_meeting",
        {"host_user_id": "host-1", "topic": "Психолог Psychologist - Социальный тариф", "start_time": START},
    )
    for external_id in ("booking-uid", "client_booking-uid"):
        link = env.shortener.links[external_id]
        assert link.not_before == WINDOW_START.timestamp()
        assert link.expires_at == WINDOW_END.timestamp()
    assert env.shortener.links["booking-uid"].long_url == row.organizer.join_url
    assert env.shortener.links["client_booking-uid"].long_url == row.client.join_url
    assert env.metadata_writes() == {
        "videoCallUrl": "https://short.test/booking-uid",
        "clientVideoCallUrl": "https://short.test/client_booking-uid",
    }
    assert links == MeetingLinksDTO(
        organizer_url="https://short.test/booking-uid",
        client_url="https://short.test/client_booking-uid",
    )


async def test_one_short_link_fails_leaves_unpublished(env: Env) -> None:
    env.shortener.failing_ids.add("client_booking-uid")

    links = await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.client is not None
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.links_published_at is None
    assert links == MeetingLinksDTO(organizer_url="https://short.test/booking-uid", client_url=row.client.join_url)
    env.booking_db.update_booking_meeting_url.assert_not_awaited()


async def test_resume_scheduled_unpublished_only_publishes(env: Env) -> None:
    env.zoom_db.add(
        ZoomMeetingDTO(
            id=7,
            booking_uid="booking-uid",
            host_user_id="host-2",
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            status=ZoomMeetingStatus.SCHEDULED,
            zoom_meeting_id=555,
            organizer=ZoomRegistrantDTO(
                registrant_id="r1",
                join_url="https://zoom.test/o",
                email="psychologist@example.test",
            ),
            client=ZoomRegistrantDTO(registrant_id="r2", join_url="https://zoom.test/c", email="c@x"),
        ),
    )

    links = await env.controller.create_meeting(booking=booking_at())

    assert env.zoom_client.calls == [("update_meeting_time", {"zoom_meeting_id": 555, "start_time": START})]
    assert env.zoom_db.rows[7].links_published_at is not None
    assert env.shortener.links["booking-uid"].long_url == "https://zoom.test/o"
    assert env.shortener.links["client_booking-uid"].long_url == "https://zoom.test/c"
    assert links == MeetingLinksDTO(
        organizer_url="https://short.test/booking-uid",
        client_url="https://short.test/client_booking-uid",
    )


async def test_published_meeting_reads_links_from_shortener(env: Env) -> None:
    await env.controller.create_meeting(booking=booking_at())
    calls_before = len(env.zoom_client.calls)

    links = await env.controller.create_meeting(booking=booking_at())

    assert len(env.zoom_client.calls) == calls_before
    assert links == MeetingLinksDTO(
        organizer_url="https://short.test/booking-uid",
        client_url="https://short.test/client_booking-uid",
    )


async def test_existing_short_link_is_updated_not_recreated(env: Env) -> None:
    await env.shortener.create_url("https://old.test", 0, 0, "booking-uid")
    env.shortener.created.clear()

    await env.controller.create_meeting(booking=booking_at())

    assert env.shortener.renamed == [("booking-uid", "booking-uid")]
    assert env.shortener.created == ["client_booking-uid"]
    assert env.shortener.links["booking-uid"].long_url.startswith("https://zoom.test/")


async def test_fourth_meeting_in_slot_alerts_admins(env: Env) -> None:
    for index in range(3):
        await env.controller.create_meeting(booking=booking_at(uid=f"uid-{index}"))

    links = await env.controller.create_meeting(booking=booking_at(uid="uid-4"))

    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)
    assert await env.zoom_db.get_by_booking_uid("uid-4") is None
    env.notifications.notify_admins.assert_awaited_once()
    assert "uid-4" in env.notifications.notify_admins.await_args.args[0]


async def test_no_host_alert_is_sent_once_per_booking(env: Env) -> None:
    for index in range(3):
        await env.controller.create_meeting(booking=booking_at(uid=f"uid-{index}"))

    await env.controller.create_meeting(booking=booking_at(uid="uid-4"))
    await env.controller.create_meeting(booking=booking_at(uid="uid-4"))
    await env.controller.create_meeting(booking=booking_at(uid="uid-5"))

    alerts = [call.args[0] for call in env.notifications.notify_admins.await_args_list]
    assert [("uid-4" in text, "uid-5" in text) for text in alerts] == [(True, False), (False, True)]


async def test_suppressed_no_host_alert_is_logged_as_warning(env: Env) -> None:
    for index in range(3):
        await env.controller.create_meeting(booking=booking_at(uid=f"uid-{index}"))
    await env.controller.create_meeting(booking=booking_at(uid="uid-4"))

    with capture_logs() as logs:
        await env.controller.create_meeting(booking=booking_at(uid="uid-4"))

    no_host = [log["log_level"] for log in logs if "No free Zoom host" in log["event"]]
    assert no_host == ["warning"]


async def test_zoom_failure_leaves_pending_row(env: Env) -> None:
    env.zoom_client.failures["add_registrant"] = ZoomError("boom")

    links = await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.PENDING
    assert row.attempts == 1
    assert row.last_error is not None
    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)


async def test_retry_after_failure_reuses_created_zoom_meeting(env: Env) -> None:
    env.zoom_client.failures["add_registrant"] = ZoomError("boom")
    await env.controller.create_meeting(booking=booking_at())
    del env.zoom_client.failures["add_registrant"]

    await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert len(env.zoom_client.created) == 1
    assert row.zoom_meeting_id == env.zoom_client.created[0]


async def test_parallel_creates_same_uid_make_one_meeting(env: Env) -> None:
    first, second = await asyncio.gather(
        env.controller.create_meeting(booking=booking_at()),
        env.controller.create_meeting(booking=booking_at()),
    )

    assert len(env.zoom_client.created) == 1
    assert len(env.zoom_db.rows) == 1
    assert first == second


async def test_parallel_creates_get_distinct_hosts(env: Env) -> None:
    await asyncio.gather(
        *(env.controller.create_meeting(booking=booking_at(uid=f"uid-{index}")) for index in range(3)),
    )

    assert {row.host_user_id for row in env.zoom_db.rows.values()} == set(HOSTS)
    assert all(row.status == ZoomMeetingStatus.SCHEDULED for row in env.zoom_db.rows.values())


async def cancel_row(env: Env) -> None:
    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    env.zoom_db.rows[row.id] = dataclasses.replace(row, status=ZoomMeetingStatus.CANCELLED)


async def test_cancel_during_create_queues_meeting_for_deletion(env: Env) -> None:
    env.zoom_client.hooks["add_registrant"] = lambda: cancel_row(env)

    links = await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.CANCELLED
    assert env.zoom_client.deleted == env.zoom_client.created
    assert row.pending_cleanup == ()
    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)


async def test_cancel_during_create_keeps_failed_deletion_queued(env: Env) -> None:
    env.zoom_client.hooks["add_registrant"] = lambda: cancel_row(env)
    env.zoom_client.failures["delete_meeting"] = ZoomError("down")

    await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.CANCELLED
    assert [item.zoom_meeting_id for item in row.pending_cleanup] == env.zoom_client.created


async def test_vanished_saved_zoom_meeting_is_recreated(env: Env) -> None:
    env.zoom_db.add(
        ZoomMeetingDTO(
            id=7,
            booking_uid="booking-uid",
            host_user_id="host-1",
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            status=ZoomMeetingStatus.PENDING,
            zoom_meeting_id=555,
            organizer=ZoomRegistrantDTO(registrant_id="r1", join_url="https://zoom.test/o", email="o@x"),
            attempts=1,
        ),
    )
    env.zoom_client.missing_meetings.add(555)

    links = await env.controller.create_meeting(booking=booking_at())

    row = env.zoom_db.rows[7]
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert len(env.zoom_client.created) == 1
    assert row.zoom_meeting_id == env.zoom_client.created[0]
    assert row.organizer is not None
    assert row.client is not None
    assert str(row.zoom_meeting_id) in row.organizer.join_url
    assert str(row.zoom_meeting_id) in row.client.join_url
    assert links.organizer_url == "https://short.test/booking-uid"


async def test_publish_retry_refreshes_link_already_renamed(env: Env) -> None:
    meeting = ZoomMeetingDTO(
        id=7,
        booking_uid="booking-uid",
        host_user_id="host-1",
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        status=ZoomMeetingStatus.SCHEDULED,
        zoom_meeting_id=555,
        organizer=ZoomRegistrantDTO(registrant_id="r1", join_url="https://zoom.test/o", email="o@x"),
        client=ZoomRegistrantDTO(registrant_id="r2", join_url="https://zoom.test/c", email="c@x"),
    )
    env.zoom_db.add(meeting)
    await env.shortener.create_url("https://zoom.test/stale", 0, 0, "booking-uid")
    await env.shortener.create_url("https://old.test/c", 0, 0, "client_old-uid")
    env.shortener.created.clear()

    links = await env.controller._publish(booking=booking_at(), meeting=meeting, old_booking_uid="old-uid")  # noqa: SLF001

    assert env.shortener.created == []
    assert env.shortener.renamed == [("booking-uid", "booking-uid"), ("client_old-uid", "client_booking-uid")]
    assert env.shortener.links["booking-uid"].long_url == "https://zoom.test/o"
    assert env.shortener.links["booking-uid"].not_before == WINDOW_START.timestamp()
    assert env.zoom_db.rows[7].links_published_at is not None
    assert links == MeetingLinksDTO(
        organizer_url="https://short.test/booking-uid",
        client_url="https://short.test/client_old-uid",
    )


ORGANIZER = ZoomRegistrantDTO(registrant_id="r1", join_url="https://zoom.test/o", email="old@x")
CLIENT = ZoomRegistrantDTO(registrant_id="r2", join_url="https://zoom.test/c", email="c@x")
# Registered for the organizer the test bookings have (make_user); ORGANIZER is someone the booking no longer has.
CURRENT_ORGANIZER = dataclasses.replace(ORGANIZER, email="psychologist@example.test")


def make_row(**overrides: Any) -> ZoomMeetingDTO:
    defaults: dict[str, Any] = {
        "id": 7,
        "booking_uid": "booking-uid",
        "host_user_id": "host-1",
        "window_start": WINDOW_START,
        "window_end": WINDOW_END,
        "status": ZoomMeetingStatus.SCHEDULED,
        "zoom_meeting_id": 555,
        "organizer": ORGANIZER,
        "client": CLIENT,
        "links_published_at": WINDOW_START,
    }
    defaults.update(overrides)
    return ZoomMeetingDTO(**defaults)


def cleanup_items(row: ZoomMeetingDTO) -> list[tuple[CleanupKind, int, str | None, str | None]]:
    return [(item.kind, item.zoom_meeting_id, item.registrant_id, item.email) for item in row.pending_cleanup]


async def add_links(env: Env, uid: str) -> None:
    await env.shortener.create_url("https://zoom.test/o", 0, 0, uid)
    await env.shortener.create_url("https://zoom.test/c", 0, 0, f"{CLIENT_EXTERNAL_ID_PREFIX}{uid}")
    env.shortener.created.clear()


def rescheduled_booking() -> Any:
    return booking_at(at(15, 0), from_reschedule="old-uid")


async def test_reschedule_same_host_patches_meeting(env: Env) -> None:
    env.zoom_db.add(make_row(organizer=CURRENT_ORGANIZER, booking_uid="old-uid"))
    await add_links(env, "old-uid")

    links = await env.controller.reschedule_meeting(booking=rescheduled_booking())

    row = env.zoom_db.rows[7]
    assert ("update_meeting_time", {"zoom_meeting_id": 555, "start_time": at(15, 0)}) in env.zoom_client.calls
    assert env.zoom_client.created == []
    assert row.booking_uid == "booking-uid"
    assert (row.window_start, row.window_end) == (at(14, 56), at(15, 54))
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.links_published_at is not None
    assert env.shortener.renamed == [("old-uid", "booking-uid"), ("client_old-uid", "client_booking-uid")]
    assert env.shortener.links["booking-uid"].not_before == at(14, 56).timestamp()
    assert links == MeetingLinksDTO(
        organizer_url="https://short.test/old-uid",
        client_url="https://short.test/client_old-uid",
    )


async def test_reschedule_to_busy_host_recreates_meeting(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    env.zoom_db.add(make_row(id=8, booking_uid="other-uid", window_start=at(14, 56), window_end=at(15, 54)))
    await add_links(env, "old-uid")

    await env.controller.reschedule_meeting(booking=rescheduled_booking())

    row = env.zoom_db.rows[7]
    assert row.booking_uid == "booking-uid"
    assert row.host_user_id == "host-2"
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert len(env.zoom_client.created) == 1
    assert row.zoom_meeting_id == env.zoom_client.created[0]
    assert env.zoom_client.deleted == [555]
    assert row.pending_cleanup == ()
    assert row.organizer is not None
    assert env.shortener.links["booking-uid"].long_url == row.organizer.join_url


async def test_reschedule_old_delete_fails_stays_in_cleanup(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    env.zoom_db.add(make_row(id=8, booking_uid="other-uid", window_start=at(14, 56), window_end=at(15, 54)))
    env.zoom_client.failures["delete_meeting"] = ZoomError("down")

    await env.controller.reschedule_meeting(booking=rescheduled_booking())

    row = env.zoom_db.rows[7]
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert cleanup_items(row) == [(CleanupKind.DELETE_MEETING, 555, None, None)]


async def test_reschedule_patch_failure_leaves_row_for_repair(env: Env) -> None:
    env.zoom_db.add(make_row(organizer=CURRENT_ORGANIZER, booking_uid="old-uid"))
    await add_links(env, "old-uid")
    env.zoom_client.failures["update_meeting_time"] = ZoomError("down")

    links = await env.controller.reschedule_meeting(booking=rescheduled_booking())

    row = env.zoom_db.rows[7]
    assert row.booking_uid == "booking-uid"
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.links_published_at is None
    # Recorded so the repair job's alerts and admins can see why it keeps coming back.
    assert (row.attempts, row.last_error) == (1, "down")
    assert env.zoom_client.created == []
    assert links == MeetingLinksDTO(organizer_url=ORGANIZER.join_url, client_url=CLIENT.join_url)

    del env.zoom_client.failures["update_meeting_time"]
    await env.controller.create_meeting(booking=rescheduled_booking())

    assert env.zoom_db.rows[7].links_published_at is not None
    assert env.shortener.renamed == [("old-uid", "booking-uid"), ("client_old-uid", "client_booking-uid")]


async def test_resume_moved_row_patches_time_before_publishing(env: Env) -> None:
    env.zoom_db.add(
        make_row(organizer=CURRENT_ORGANIZER, window_start=at(14, 56), window_end=at(15, 54), links_published_at=None),
    )

    links = await env.controller.create_meeting(booking=booking_at(at(15, 0)))

    assert env.zoom_client.calls == [("update_meeting_time", {"zoom_meeting_id": 555, "start_time": at(15, 0)})]
    assert env.zoom_db.rows[7].links_published_at is not None
    assert links.organizer_url == "https://short.test/booking-uid"


async def test_resume_moved_row_with_vanished_meeting_recreates_it(env: Env) -> None:
    env.zoom_db.add(
        make_row(organizer=CURRENT_ORGANIZER, window_start=at(14, 56), window_end=at(15, 54), links_published_at=None),
    )
    env.zoom_client.missing_meetings.add(555)

    await env.controller.create_meeting(booking=booking_at(at(15, 0)))

    row = env.zoom_db.rows[7]
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.zoom_meeting_id == env.zoom_client.created[0]
    assert row.links_published_at is not None
    assert row.organizer is not None
    assert env.shortener.links["booking-uid"].long_url == row.organizer.join_url


async def test_repeated_reschedule_after_move_makes_no_zoom_calls(env: Env) -> None:
    env.zoom_db.add(make_row(organizer=CURRENT_ORGANIZER, booking_uid="old-uid"))
    first = await env.controller.reschedule_meeting(booking=rescheduled_booking())
    env.zoom_client.calls.clear()

    second = await env.controller.reschedule_meeting(booking=rescheduled_booking())

    assert env.zoom_client.calls == []
    assert len(env.zoom_db.rows) == 1
    assert second == first


async def test_reschedule_move_losing_race_leaves_old_row(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))

    async def close_old_row() -> None:
        env.zoom_db.rows[7] = dataclasses.replace(env.zoom_db.rows[7], status=ZoomMeetingStatus.CLOSED)

    env.zoom_db.update_hooks.append(close_old_row)

    links = await env.controller.reschedule_meeting(booking=rescheduled_booking())

    # The handler lost the row and stops; the new booking without a row is left to the repair job.
    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)
    assert env.zoom_db.rows[7].booking_uid == "old-uid"
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CLOSED
    assert await env.zoom_db.get_by_booking_uid("booking-uid") is None
    assert env.zoom_client.created == []


async def test_reschedule_without_old_row_creates_and_renames_links(env: Env) -> None:
    await add_links(env, "old-uid")

    await env.controller.reschedule_meeting(booking=rescheduled_booking())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert len(env.zoom_client.created) == 1
    assert env.shortener.renamed == [("old-uid", "booking-uid"), ("client_old-uid", "client_booking-uid")]
    assert env.shortener.created == []


async def test_reschedule_cancels_old_pending_row(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid", status=ZoomMeetingStatus.PENDING, client=None))

    await env.controller.reschedule_meeting(booking=rescheduled_booking())

    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CANCELLED
    assert env.zoom_client.deleted == [555]
    new_row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert new_row is not None
    assert new_row.status == ZoomMeetingStatus.SCHEDULED


async def test_reschedule_without_free_host_alerts_and_cancels_old(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    for index, host in enumerate(HOSTS):
        env.zoom_db.add(
            make_row(
                id=10 + index,
                booking_uid=f"busy-{host}",
                host_user_id=host,
                window_start=at(14, 56),
                window_end=at(15, 54),
            ),
        )

    links = await env.controller.reschedule_meeting(booking=rescheduled_booking())

    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CANCELLED
    assert env.zoom_client.deleted == [555]
    env.notifications.notify_admins.assert_awaited_once()
    assert "booking-uid" in env.notifications.notify_admins.await_args.args[0]


def reassigned_booking() -> Any:
    return booking_at(user=make_user(email="new@x", name="New"))


async def reassign(env: Env, booking: Any) -> str | None:
    """Reassign the way the webhook handler does: Cal.com holds the booking, the controller re-reads it."""
    env.booking_db.get_booking.return_value = booking
    url, _ = await env.controller.reassign_organizer(booking=booking)
    return url


async def test_reassign_replaces_organizer_registrant(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")

    url = await reassign(env, reassigned_booking())

    row = env.zoom_db.rows[7]
    assert ("cancel_registrant", {"zoom_meeting_id": 555, "registrant_id": "r1", "email": "old@x"}) in (
        env.zoom_client.calls
    )
    assert ("add_registrant", {"zoom_meeting_id": 555, "email": "new@x", "name": "New"}) in env.zoom_client.calls
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.organizer is not None
    assert row.organizer.email == "new@x"
    assert row.client == CLIENT
    assert row.pending_cleanup == ()
    assert env.shortener.links["booking-uid"].long_url == row.organizer.join_url
    assert env.shortener.links["client_booking-uid"].long_url == CLIENT.join_url
    assert env.shortener.deleted == ["booking-uid"]
    assert env.shortener.created == ["booking-uid"]
    assert env.shortener.renamed == [("client_booking-uid", "client_booking-uid")]
    assert url == "https://short.test/booking-uid"


async def test_create_names_the_meeting_by_psychologist_and_tariff(env: Env) -> None:
    await env.controller.create_meeting(booking=booking_at())

    creates = [kwargs for method, kwargs in env.zoom_client.calls if method == "create_meeting"]
    assert [call["topic"] for call in creates] == ["Психолог Psychologist - Социальный тариф"]
    assert "update_meeting_topic" not in [method for method, _ in env.zoom_client.calls]


async def test_create_names_a_commercial_meeting(env: Env) -> None:
    booking = booking_at(event_type_parent_id=42, event_type_slug="consultation")

    await env.controller.create_meeting(booking=booking)

    creates = [kwargs for method, kwargs in env.zoom_client.calls if method == "create_meeting"]
    assert [call["topic"] for call in creates] == ["Психолог Psychologist - Коммерческий тариф"]


async def test_reassign_renames_the_meeting_before_registering_the_organizer(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")

    await reassign(env, reassigned_booking())

    methods = [method for method, _ in env.zoom_client.calls]
    rename = ("update_meeting_topic", {"zoom_meeting_id": 555, "topic": "Психолог New - Социальный тариф"})
    assert env.zoom_client.calls.count(rename) == 1
    assert methods.index("update_meeting_topic") < methods.index("add_registrant")
    assert env.zoom_client.created == []


async def test_reassign_rename_failure_is_retried_with_the_registration(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.failures["update_meeting_topic"] = ZoomError("down")

    url = await reassign(env, reassigned_booking())

    row = env.zoom_db.rows[7]
    assert url is None
    assert row.status == ZoomMeetingStatus.PENDING
    assert row.organizer is None
    assert "add_registrant" not in [method for method, _ in env.zoom_client.calls]

    del env.zoom_client.failures["update_meeting_topic"]
    await env.controller.create_meeting(booking=reassigned_booking())

    row = env.zoom_db.rows[7]
    rename = ("update_meeting_topic", {"zoom_meeting_id": 555, "topic": "Психолог New - Социальный тариф"})
    assert env.zoom_client.calls.count(rename) == 2
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.organizer is not None
    assert row.organizer.email == "new@x"
    assert row.zoom_meeting_id == 555


async def test_reassign_of_a_meeting_gone_in_zoom_creates_one_with_the_new_name(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.missing_meetings.add(555)

    await reassign(env, reassigned_booking())

    creates = [kwargs for method, kwargs in env.zoom_client.calls if method == "create_meeting"]
    assert [call["topic"] for call in creates] == ["Психолог New - Социальный тариф"]
    assert env.zoom_db.rows[7].zoom_meeting_id == env.zoom_client.created[0]


async def test_reassign_add_registrant_failure_leaves_row_resumable(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.failures["add_registrant"] = ZoomError("down")

    url = await reassign(env, reassigned_booking())

    row = env.zoom_db.rows[7]
    assert url is None
    assert ("cancel_registrant", {"zoom_meeting_id": 555, "registrant_id": "r1", "email": "old@x"}) in (
        env.zoom_client.calls
    )
    assert row.status == ZoomMeetingStatus.PENDING
    assert row.organizer is None
    assert row.pending_cleanup == ()
    assert row.attempts == 1

    del env.zoom_client.failures["add_registrant"]
    links = await env.controller.create_meeting(booking=reassigned_booking())

    row = env.zoom_db.rows[7]
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.organizer is not None
    assert row.organizer.email == "new@x"
    assert row.zoom_meeting_id == 555
    assert links.organizer_url == "https://short.test/booking-uid"


async def test_reassign_aborts_when_organizer_link_is_not_deleted(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")
    env.shortener.failing_deletes.add("booking-uid")

    url = await reassign(env, reassigned_booking())

    assert url is None
    assert env.zoom_db.rows[7] == make_row()
    assert env.zoom_client.calls == []
    assert env.shortener.renamed == []
    assert env.shortener.created == []
    assert env.shortener.links["booking-uid"].long_url == "https://zoom.test/o"
    env.booking_db.update_booking_meeting_url.assert_not_awaited()
    env.notifications.notify_admins.assert_awaited_once()
    assert "booking-uid" in env.notifications.notify_admins.await_args.args[0]


async def test_reassign_aborts_when_link_deletion_cannot_be_checked(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")
    env.shortener.failing_gets.add("booking-uid")

    url = await reassign(env, reassigned_booking())

    assert url is None
    assert env.zoom_db.rows[7] == make_row()
    assert env.zoom_client.calls == []
    env.notifications.notify_admins.assert_awaited_once()


async def test_publish_shortener_error_does_not_create_new_link(env: Env) -> None:
    await add_links(env, "booking-uid")
    env.shortener.failing_gets.add("booking-uid")

    links = await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.links_published_at is None
    assert env.shortener.created == []
    assert env.shortener.links["booking-uid"].long_url == "https://zoom.test/o"
    assert row.organizer is not None
    assert links.organizer_url == row.organizer.join_url
    assert links.client_url == "https://short.test/client_booking-uid"

    env.shortener.failing_gets.clear()
    await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.links_published_at is not None
    assert env.shortener.created == []


async def test_get_meeting_url_shortener_error_returns_none_for_unfinished_meeting(env: Env) -> None:
    env.zoom_db.add(make_row(links_published_at=None))
    env.shortener.failing_gets.add("booking-uid")

    assert await env.controller.get_meeting_url(booking_at()) is None


async def test_get_meeting_url_shortener_error_gives_direct_link_of_published_meeting(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.shortener.failing_gets.update({"booking-uid", "client_booking-uid"})

    assert await env.controller.get_meeting_url(booking_at()) == ORGANIZER.join_url
    assert await env.controller.get_meeting_url(booking_at(), CLIENT_EXTERNAL_ID_PREFIX) == CLIENT.join_url


@pytest.mark.parametrize("has_manual_row", [False, True])
async def test_get_meeting_url_shortener_error_gives_metadata_link_of_foreign_meeting(
    env: Env,
    *,
    has_manual_row: bool,
) -> None:
    if has_manual_row:
        env.zoom_db.add(make_row(status=ZoomMeetingStatus.MANUAL))
    env.shortener.failing_gets.update({"booking-uid", "client_booking-uid"})
    before_zoom = make_settings().zoom_enabled_since - timedelta(days=1)
    booking = booking_at(
        created_at=before_zoom,
        metadata={"videoCallUrl": "https://short.test/o", "clientVideoCallUrl": "https://short.test/c"},
    )

    assert await env.controller.get_meeting_url(booking) == "https://short.test/o"
    assert await env.controller.get_meeting_url(booking, CLIENT_EXTERNAL_ID_PREFIX) == "https://short.test/c"
    assert await env.controller.get_meeting_url(booking_at(created_at=before_zoom, metadata=None)) is None


async def test_get_meeting_url_shortener_error_gives_no_metadata_link_of_our_meeting_not_made_yet(env: Env) -> None:
    env.shortener.failing_gets.add("booking-uid")
    # Made under Zoom and still without a row: the metadata holds Cal.com's own video link, not a Zoom one.
    booking = booking_at(metadata={"videoCallUrl": "https://cal.test/video/booking-uid"})

    assert await env.controller.get_meeting_url(booking) is None


async def test_reschedule_to_another_organizer_registers_the_new_one(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")

    links = await env.controller.reschedule_meeting(booking=rescheduled_booking())

    row = env.zoom_db.rows[7]
    cancelled = ("cancel_registrant", {"zoom_meeting_id": 555, "registrant_id": "r1", "email": "old@x"})
    assert cancelled in env.zoom_client.calls
    assert env.zoom_client.created == []
    assert row.organizer is not None
    assert row.organizer.email == "psychologist@example.test"
    assert row.links_published_at is not None
    # The old organizer's short link is gone, not repointed: they must not get into the new organizer's meeting.
    assert "old-uid" in env.shortener.deleted
    assert env.shortener.links["booking-uid"].long_url == "https://zoom.test/w/555?who=psychologist@example.test"
    assert env.shortener.links["client_booking-uid"].long_url == CLIENT.join_url
    assert links.organizer_url == "https://short.test/booking-uid"


async def test_reschedule_to_another_organizer_stops_while_old_link_survives(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")
    env.shortener.failing_deletes.add("old-uid")

    links = await env.controller.reschedule_meeting(booking=rescheduled_booking())

    assert links == NO_LINKS
    assert env.shortener.links["old-uid"].long_url == "https://zoom.test/o"
    assert env.zoom_db.rows[7].links_published_at is None

    # The repair job comes back to the unfinished row; the admins hear about the stuck link once.
    await env.controller.create_meeting(booking=rescheduled_booking())

    env.notifications.notify_admins.assert_awaited_once()


async def test_reassign_losing_race_changes_nothing(env: Env) -> None:
    env.zoom_db.add(make_row())

    async def cancel_it() -> None:
        env.zoom_db.rows[7] = dataclasses.replace(env.zoom_db.rows[7], status=ZoomMeetingStatus.CANCELLED)

    env.zoom_db.update_hooks.append(cancel_it)

    url = await reassign(env, reassigned_booking())

    assert url is None
    assert env.zoom_db.rows[7].organizer == ORGANIZER
    assert env.zoom_client.calls == []


async def test_reassign_cancel_registrant_failure_kept_for_retry(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.failures["cancel_registrant"] = ZoomError("down")

    await reassign(env, reassigned_booking())

    row = env.zoom_db.rows[7]
    assert cleanup_items(row) == [(CleanupKind.CANCEL_REGISTRANT, 555, "r1", "old@x")]
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.organizer is not None
    assert row.organizer.email == "new@x"


async def test_reassign_without_row_leaves_new_booking_to_repair(env: Env) -> None:
    url = await reassign(env, reassigned_booking())

    assert url is None
    assert env.zoom_client.calls == []
    env.notifications.notify_admins.assert_awaited_once_with(
        "Бронь booking-uid: Zoom-встреча ещё не создана, переназначение выполнит доделывание",
    )


async def test_reassign_without_row_before_zoom_alerts_manual(env: Env) -> None:
    before_zoom = booking_at(datetime(2025, 11, 30, 12, 0, tzinfo=UTC), user=make_user(email="new@x", name="New"))

    url = await reassign(env, before_zoom)

    assert url is None
    assert env.zoom_client.calls == []
    env.notifications.notify_admins.assert_awaited_once()
    assert "вручную" in env.notifications.notify_admins.await_args.args[0]


async def test_reassign_rescheduled_booking_keeps_client_link_of_old_uid(env: Env) -> None:
    env.zoom_db.add(make_row(links_published_at=None))
    await add_links(env, "old-uid")
    booking = booking_at(from_reschedule="old-uid", user=make_user(email="new@x", name="New"))

    url = await reassign(env, booking)

    row = env.zoom_db.rows[7]
    assert row.organizer is not None
    assert row.organizer.email == "new@x"
    assert row.links_published_at is not None
    # The former organizer's link under the old uid is deleted, not repointed at the new organizer.
    assert "old-uid" in env.shortener.deleted
    assert env.shortener.created == ["booking-uid"]
    assert env.shortener.renamed == [("client_old-uid", "client_booking-uid")]
    assert env.shortener.links["client_booking-uid"].long_url == CLIENT.join_url
    assert url == "https://short.test/booking-uid"


async def test_cancel_deletes_meeting_and_links(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")

    await env.controller.cancel_meeting(booking=booking_at())

    row = env.zoom_db.rows[7]
    assert row.status == ZoomMeetingStatus.CANCELLED
    assert env.zoom_client.deleted == [555]
    assert row.pending_cleanup == ()
    assert env.shortener.links == {}


async def test_cancel_delete_failure_kept_for_retry(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.failures["delete_meeting"] = ZoomError("down")

    await env.controller.cancel_meeting(booking=booking_at())

    row = env.zoom_db.rows[7]
    assert row.status == ZoomMeetingStatus.CANCELLED
    assert cleanup_items(row) == [(CleanupKind.DELETE_MEETING, 555, None, None)]


async def test_cancel_pending_row_with_meeting_queues_deletion(env: Env) -> None:
    env.zoom_db.add(make_row(status=ZoomMeetingStatus.PENDING, client=None, links_published_at=None))

    await env.controller.cancel_meeting(booking=booking_at())

    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CANCELLED
    assert env.zoom_client.deleted == [555]


async def test_cancel_deletes_links_even_when_row_update_fails(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")

    async def db_down() -> None:
        msg = "db down"
        raise RuntimeError(msg)

    env.zoom_db.update_hooks.append(db_down)

    with pytest.raises(RuntimeError, match="db down"):
        await env.controller.cancel_meeting(booking=booking_at())

    assert env.shortener.links == {}
    assert env.shortener.deleted == ["booking-uid", "client_booking-uid"]


async def test_cancel_without_row_deletes_links(env: Env) -> None:
    await add_links(env, "booking-uid")

    await env.controller.cancel_meeting(booking=booking_at())

    assert env.shortener.links == {}
    assert env.zoom_client.calls == []


async def test_run_cleanup_returns_items_done(env: Env) -> None:
    action = CleanupActionDTO(kind=CleanupKind.DELETE_MEETING, zoom_meeting_id=777, queued_at=START)
    env.zoom_db.add(make_row(status=ZoomMeetingStatus.CANCELLED, pending_cleanup=(action,)))
    env.zoom_client.failures["delete_meeting"] = ZoomError("down")

    assert await env.controller.run_cleanup(booking_uid="booking-uid") == 0
    del env.zoom_client.failures["delete_meeting"]
    assert await env.controller.run_cleanup(booking_uid="booking-uid") == 1
    assert env.zoom_db.rows[7].pending_cleanup == ()
    assert await env.controller.run_cleanup(booking_uid="missing-uid") == 0


async def test_run_cleanup_keeps_queue_when_row_changed(env: Env) -> None:
    row = env.zoom_db.add(
        make_row(
            pending_cleanup=(CleanupActionDTO(kind=CleanupKind.DELETE_MEETING, zoom_meeting_id=777, queued_at=START),),
        ),
    )
    env.zoom_db.rows[7] = dataclasses.replace(row, status=ZoomMeetingStatus.CLOSED)

    result = await env.controller._run_cleanup(row)  # noqa: SLF001

    assert result == row


async def test_cleanup_ends_meeting_before_deleting_it(env: Env) -> None:
    env.zoom_db.add(make_row())

    await env.controller.cancel_meeting(booking=booking_at())

    assert [name for name, _ in env.zoom_client.calls] == ["end_meeting", "delete_meeting"]
    assert env.zoom_db.rows[7].pending_cleanup == ()


async def test_cleanup_of_meeting_gone_in_zoom_is_done_without_delete(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.missing_meetings.add(555)

    await env.controller.cancel_meeting(booking=booking_at())

    assert [name for name, _ in env.zoom_client.calls] == ["end_meeting"]
    assert env.zoom_db.rows[7].pending_cleanup == ()


async def test_cleanup_deletes_when_end_fails(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.failures["end_meeting"] = ZoomError("not running")

    await env.controller.cancel_meeting(booking=booking_at())

    assert env.zoom_client.deleted == [555]
    assert env.zoom_db.rows[7].pending_cleanup == ()


async def test_undelivered_no_host_alert_is_retried(env: Env) -> None:
    for index in range(3):
        await env.controller.create_meeting(booking=booking_at(uid=f"uid-{index}"))
    env.notifications.notify_admins.side_effect = [False, True, True]

    await env.controller.create_meeting(booking=booking_at(uid="uid-4"))
    await env.controller.create_meeting(booking=booking_at(uid="uid-4"))
    await env.controller.create_meeting(booking=booking_at(uid="uid-4"))

    assert env.notifications.notify_admins.await_count == 2


async def test_reassign_after_failed_reschedule_updates_zoom_time(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")
    env.zoom_client.failures["update_meeting_time"] = ZoomError("temporary PATCH failure")
    booking = rescheduled_booking()
    await env.controller.reschedule_meeting(booking=booking)
    del env.zoom_client.failures["update_meeting_time"]
    env.zoom_client.calls.clear()

    await reassign(env, dataclasses.replace(booking, user=make_user(email="new@x")))

    assert env.zoom_db.rows[7].links_published_at is not None
    assert ("update_meeting_time", {"zoom_meeting_id": 555, "start_time": at(15, 0)}) in env.zoom_client.calls
    names = [name for name, _ in env.zoom_client.calls]
    assert names.index("update_meeting_time") > names.index("add_registrant")


async def test_resumed_pending_row_with_meeting_sets_time_before_publishing(env: Env) -> None:
    env.zoom_db.add(
        make_row(organizer=CURRENT_ORGANIZER, status=ZoomMeetingStatus.PENDING, client=None, links_published_at=None),
    )

    await env.controller.create_meeting(booking=booking_at())

    assert [name for name, _ in env.zoom_client.calls] == ["add_registrant", "update_meeting_time"]
    assert env.zoom_db.rows[7].links_published_at is not None


async def test_resumed_pending_row_time_failure_leaves_it_unpublished(env: Env) -> None:
    env.zoom_db.add(
        make_row(organizer=CURRENT_ORGANIZER, status=ZoomMeetingStatus.PENDING, client=None, links_published_at=None),
    )
    env.zoom_client.failures["update_meeting_time"] = ZoomError("down")

    await env.controller.create_meeting(booking=booking_at())

    row = env.zoom_db.rows[7]
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.links_published_at is None
    assert (row.attempts, row.last_error) == (1, "down")
    assert env.shortener.links == {}


async def test_meeting_created_in_the_same_call_is_not_patched(env: Env) -> None:
    await env.controller.create_meeting(booking=booking_at())

    assert [name for name, _ in env.zoom_client.calls] == ["create_meeting", "add_registrant", "add_registrant"]


async def test_expired_lock_does_not_undo_later_reschedule(env: Env) -> None:
    clock = [0.0]
    env.cache.clock = lambda: clock[0]
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")
    entered = asyncio.Event()
    release = asyncio.Event()
    patches = 0

    async def stall_first_patch() -> None:
        nonlocal patches
        patches += 1
        if patches == 1:
            entered.set()
            await release.wait()

    env.zoom_client.hooks["update_meeting_time"] = stall_first_patch
    first = asyncio.create_task(env.controller.reschedule_meeting(booking=rescheduled_booking()))
    await entered.wait()
    # The first handler outlives its booking locks; a second reschedule takes them and moves the row on.
    clock[0] = 121.0
    newer = booking_at(at(16, 0), uid="newest-uid", from_reschedule="booking-uid")
    await env.controller.reschedule_meeting(booking=newer)
    assert env.zoom_db.rows[7].booking_uid == "newest-uid"
    newest = env.zoom_db.rows[7]

    release.set()
    await first

    assert env.zoom_db.rows[7] == newest
    # The stale handler published nothing for the booking it no longer owns.
    assert "booking-uid" not in env.shortener.links
    assert "client_booking-uid" not in env.shortener.links


async def test_update_from_stale_copy_is_rejected(env: Env) -> None:
    row = env.zoom_db.add(make_row())
    saved = await env.zoom_db.update(dataclasses.replace(row, attempts=1), expected_status=ZoomMeetingStatus.SCHEDULED)
    assert saved is not None
    assert saved.version == row.version + 1

    stale = await env.zoom_db.update(dataclasses.replace(row, attempts=5), expected_status=ZoomMeetingStatus.SCHEDULED)

    assert stale is None
    assert env.zoom_db.rows[7].attempts == 1


async def test_lost_row_keeps_meeting_a_newer_writer_still_uses(env: Env) -> None:
    env.zoom_db.add(make_row(status=ZoomMeetingStatus.PENDING, client=None, links_published_at=None))

    async def newer_writer_takes_row() -> None:
        row = env.zoom_db.rows[7]
        env.zoom_db.rows[7] = dataclasses.replace(row, version=row.version + 1)

    env.zoom_client.hooks["add_registrant"] = newer_writer_takes_row
    env.zoom_client.failures["add_registrant"] = ZoomError("down")

    await env.controller.create_meeting(booking=booking_at())

    assert env.zoom_client.deleted == []
    assert env.zoom_db.rows[7].pending_cleanup == ()


async def test_stale_publish_does_not_restore_revoked_organizer_link(env: Env) -> None:
    clock = [0.0]
    env.cache.clock = lambda: clock[0]
    env.zoom_db.add(make_row(organizer=CURRENT_ORGANIZER, links_published_at=None))
    await add_links(env, "booking-uid")
    entered = asyncio.Event()
    release = asyncio.Event()
    original_get = env.shortener.get_url
    gets = 0

    async def stall_first_get(external_id: str) -> str | None:
        nonlocal gets
        gets += 1
        if gets == 1:
            entered.set()
            await release.wait()
        return await original_get(external_id)

    env.shortener.get_url = stall_first_get  # type: ignore[method-assign]
    first = asyncio.create_task(env.controller.create_meeting(booking=booking_at()))
    await entered.wait()
    # The first handler outlives its booking lock; a reassignment takes it and publishes the new organizer.
    clock[0] = 121.0
    await reassign(env, reassigned_booking())
    current = env.zoom_db.rows[7]
    assert current.organizer is not None
    assert current.organizer.email == "new@x"
    assert current.links_published_at is not None

    release.set()
    await first

    assert env.zoom_db.rows[7] == current
    assert env.shortener.links["booking-uid"].long_url == current.organizer.join_url


@pytest.mark.parametrize("answer_lost", [False, True])
async def test_stale_publish_that_wrote_a_link_hands_row_to_repair(env: Env, *, answer_lost: bool) -> None:
    env.zoom_db.add(make_row(links_published_at=None))
    await add_links(env, "booking-uid")
    original_update = env.shortener.update_url_data

    async def new_owner_publishes_meanwhile(**kwargs: Any) -> str | None:
        # The write is in flight when the new owner finishes; ours lands after it.
        row = env.zoom_db.rows[7]
        env.zoom_db.rows[7] = dataclasses.replace(row, version=row.version + 1, links_published_at=WINDOW_END)
        env.shortener.update_url_data = original_update  # type: ignore[method-assign]
        url = await original_update(**kwargs)
        # Shortify applied the write either way; with a lost answer the adapter returns None.
        return None if answer_lost else url

    env.shortener.update_url_data = new_owner_publishes_meanwhile  # type: ignore[method-assign]

    links = await env.controller.create_meeting(booking=booking_at())

    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)
    row = env.zoom_db.rows[7]
    assert row.status == ZoomMeetingStatus.SCHEDULED
    # Unpublished again, so the repair job repoints the link from the row under the booking lock.
    assert row.links_published_at is None


async def test_stale_schedule_does_not_delete_meeting_moved_to_new_uid(env: Env) -> None:
    clock = [0.0]
    env.cache.clock = lambda: clock[0]
    env.zoom_db.add(make_row(status=ZoomMeetingStatus.PENDING, client=None, links_published_at=None))
    await add_links(env, "booking-uid")
    entered = asyncio.Event()
    release = asyncio.Event()
    registrations = 0

    async def stall_first_registration() -> None:
        nonlocal registrations
        registrations += 1
        if registrations == 1:
            entered.set()
            await release.wait()

    env.zoom_client.hooks["add_registrant"] = stall_first_registration
    first = asyncio.create_task(env.controller.create_meeting(booking=booking_at()))
    await entered.wait()
    # After the lock expires a retry finishes the same meeting, then its booking is rescheduled to a new uid.
    clock[0] = 121.0
    await env.controller.create_meeting(booking=booking_at())
    await env.controller.reschedule_meeting(booking=booking_at(at(15, 0), uid="new-uid", from_reschedule="booking-uid"))
    current = env.zoom_db.rows[7]
    assert current.booking_uid == "new-uid"
    assert current.zoom_meeting_id == 555
    assert current.links_published_at is not None

    release.set()
    await first

    assert env.zoom_db.rows[7] == current
    assert 555 not in env.zoom_client.deleted


def test_entry_url_wraps_the_zoom_link_into_our_page_after_the_hash() -> None:
    join_url = "https://us06web.zoom.us/w/123?tk=a.b&pwd=c"

    wrapped = entry_url(join_url, page_url="https://bot.test/join")

    assert wrapped == "https://bot.test/join#https%3A%2F%2Fus06web.zoom.us%2Fw%2F123%3Ftk%3Da.b%26pwd%3Dc"
    assert entry_url(join_url, page_url=None) == join_url


async def test_short_links_lead_to_the_join_page_when_it_is_configured(env: Env) -> None:
    env.controller.settings = make_settings(zoom_join_page_url="https://bot.test/join")

    await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.organizer is not None
    assert row.client is not None
    assert env.shortener.links["booking-uid"].long_url == entry_url(
        row.organizer.join_url,
        page_url="https://bot.test/join",
    )
    assert env.shortener.links["client_booking-uid"].long_url == entry_url(
        row.client.join_url,
        page_url="https://bot.test/join",
    )


async def test_direct_link_given_while_shortify_is_down_leads_to_the_join_page_too(env: Env) -> None:
    env.controller.settings = make_settings(zoom_join_page_url="https://bot.test/join")
    env.zoom_db.add(make_row())
    env.shortener.failing_gets.update({"booking-uid", "client_booking-uid"})

    assert await env.controller.get_meeting_url(booking_at()) == entry_url(
        ORGANIZER.join_url,
        page_url="https://bot.test/join",
    )


async def test_create_for_booking_cancelled_in_cal_makes_nothing(env: Env) -> None:
    env.booking_db.get_booking.return_value = make_booking(status="cancelled")

    links = await env.controller.create_meeting(booking=booking_at())

    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)
    assert env.zoom_client.calls == []
    assert env.zoom_db.rows == {}
    assert env.shortener.created == []


async def test_create_for_booking_gone_from_cal_makes_nothing(env: Env) -> None:
    env.booking_db.get_booking.return_value = None

    await env.controller.create_meeting(booking=booking_at())

    assert env.zoom_client.calls == []
    assert env.zoom_db.rows == {}


async def test_reschedule_to_cancelled_booking_leaves_old_row(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    env.booking_db.get_booking.return_value = make_booking(status="cancelled")

    await env.controller.reschedule_meeting(booking=rescheduled_booking())

    assert env.zoom_db.rows[7] == make_row(booking_uid="old-uid")
    assert env.zoom_client.calls == []


async def test_reassign_of_cancelled_booking_changes_nothing(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.booking_db.get_booking.return_value = make_booking(status="cancelled")

    url, _ = await env.controller.reassign_organizer(booking=reassigned_booking())

    assert url is None
    assert env.zoom_db.rows[7] == make_row()
    assert env.zoom_client.calls == []


async def test_cancel_without_row_leaves_tombstone_that_stops_a_late_create(env: Env) -> None:
    await env.controller.cancel_meeting(booking=booking_at())

    (tombstone,) = env.zoom_db.rows.values()
    assert tombstone.booking_uid == "booking-uid"
    assert tombstone.status == ZoomMeetingStatus.CANCELLED
    assert tombstone.host_user_id is None

    # A create that read the booking before it was cancelled still finds the tombstone under the lock.
    links = await env.controller.create_meeting(booking=booking_at())

    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)
    assert env.zoom_client.calls == []
    assert list(env.zoom_db.rows.values()) == [tombstone]


async def test_tombstone_does_not_block_a_host(env: Env) -> None:
    for index in range(3):
        await env.controller.cancel_meeting(booking=booking_at(uid=f"cancelled-{index}"))

    await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.host_user_id == "host-1"
    assert row.status == ZoomMeetingStatus.SCHEDULED


def manual_row(**overrides: Any) -> ZoomMeetingDTO:
    defaults: dict[str, Any] = {
        "host_user_id": None,
        "status": ZoomMeetingStatus.MANUAL,
        "zoom_meeting_id": None,
        "organizer": None,
        "client": None,
        "links_published_at": None,
    }
    defaults.update(overrides)
    return make_row(**defaults)


async def test_create_on_manual_booking_alerts_once_and_makes_nothing(env: Env) -> None:
    env.zoom_db.add(manual_row())
    await add_links(env, "booking-uid")

    first = await env.controller.create_meeting(booking=booking_at())
    await env.controller.create_meeting(booking=booking_at())

    assert first == MeetingLinksDTO(organizer_url=None, client_url=None)
    assert env.zoom_client.calls == []
    assert env.shortener.renamed == []
    assert env.zoom_db.rows[7] == manual_row()
    env.notifications.notify_admins.assert_awaited_once()
    assert "вручную" in env.notifications.notify_admins.await_args.args[0]


async def test_reassign_on_manual_booking_keeps_links(env: Env) -> None:
    env.zoom_db.add(manual_row())
    await add_links(env, "booking-uid")

    assert await reassign(env, reassigned_booking()) is None

    assert env.zoom_client.calls == []
    assert env.shortener.deleted == []
    assert env.shortener.created == []
    env.notifications.notify_admins.assert_awaited_once()


async def test_reschedule_of_manual_booking_carries_the_marker_over(env: Env) -> None:
    env.zoom_db.add(manual_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")

    links = await env.controller.reschedule_meeting(booking=rescheduled_booking())

    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)
    row = env.zoom_db.rows[7]
    assert (row.booking_uid, row.status) == ("booking-uid", ZoomMeetingStatus.MANUAL)
    assert (row.window_start, row.window_end) == (at(14, 56), at(15, 54))
    assert len(env.zoom_db.rows) == 1
    assert env.zoom_client.calls == []
    assert env.shortener.renamed == []
    env.notifications.notify_admins.assert_awaited_once()


async def test_manual_row_does_not_block_a_host(env: Env) -> None:
    for index, host in enumerate(HOSTS):
        env.zoom_db.add(manual_row(id=10 + index, booking_uid=f"manual-{index}", host_user_id=host))

    await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.SCHEDULED


async def test_move_losing_the_row_to_a_newer_writer_stops(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")
    get_active_windows = env.zoom_db.get_active_windows
    taken = False

    async def newer_writer_takes_row(**kwargs: Any) -> list[HostWindowDTO]:
        nonlocal taken
        if not taken:
            taken = True
            row = env.zoom_db.rows[7]
            env.zoom_db.rows[7] = dataclasses.replace(row, booking_uid="newest-uid", version=row.version + 1)
        return await get_active_windows(**kwargs)

    env.zoom_db.get_active_windows = newer_writer_takes_row  # type: ignore[method-assign]

    links = await env.controller.reschedule_meeting(booking=rescheduled_booking())

    assert links == MeetingLinksDTO(organizer_url=None, client_url=None)
    assert len(env.zoom_db.rows) == 1
    assert env.zoom_db.rows[7].booking_uid == "newest-uid"
    assert env.zoom_client.calls == []
    assert env.shortener.renamed == []
    assert env.shortener.created == []


async def test_reschedule_of_manual_booking_turns_unfinished_new_row_manual(env: Env) -> None:
    env.zoom_db.add(manual_row(booking_uid="old-uid"))
    env.zoom_db.add(make_row(id=8, status=ZoomMeetingStatus.PENDING, client=None, links_published_at=None))

    await env.controller.reschedule_meeting(booking=rescheduled_booking())

    row = env.zoom_db.rows[8]
    assert (row.status, row.zoom_meeting_id, row.organizer, row.client) == (ZoomMeetingStatus.MANUAL, None, None, None)
    assert row.pending_cleanup == ()
    assert env.zoom_client.deleted == [555]
    assert env.zoom_client.created == []
    env.notifications.notify_admins.assert_awaited_once()


def refuse_delete(zoom_client: FakeZoomClient, *, times: int) -> None:
    """Make the first `times` deletes fail as Zoom does while an ended meeting still counts as in progress."""
    refusals = [times]

    async def still_ending() -> None:
        if refusals[0] > 0:
            refusals[0] -= 1
            msg = "HTTP 400: code=3002 message=Sorry, you cannot delete this meeting since it's in progress."
            raise ZoomMeetingInProgressError(msg)

    zoom_client.hooks["delete_meeting"] = still_ending


@pytest.fixture
def no_delete_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.controllers.meeting.DELETE_AFTER_END_DELAY_SECONDS", 0)


@pytest.mark.usefixtures("no_delete_delay")
async def test_end_and_delete_waits_for_ended_meeting() -> None:
    zoom_client = FakeZoomClient()
    refuse_delete(zoom_client, times=2)

    await end_and_delete(zoom_client, zoom_meeting_id=555)

    assert [name for name, _ in zoom_client.calls] == ["end_meeting"] + ["delete_meeting"] * 3
    assert zoom_client.deleted == [555]


@pytest.mark.usefixtures("no_delete_delay")
async def test_end_and_delete_gives_up_on_meeting_that_does_not_end() -> None:
    zoom_client = FakeZoomClient()
    refuse_delete(zoom_client, times=DELETE_AFTER_END_ATTEMPTS)

    with pytest.raises(ZoomMeetingInProgressError):
        await end_and_delete(zoom_client, zoom_meeting_id=555)

    assert [name for name, _ in zoom_client.calls].count("delete_meeting") == DELETE_AFTER_END_ATTEMPTS
    assert zoom_client.deleted == []


@pytest.mark.usefixtures("no_delete_delay")
async def test_end_and_delete_does_not_wait_when_end_failed() -> None:
    zoom_client = FakeZoomClient()
    zoom_client.failures["end_meeting"] = ZoomError("down")
    refuse_delete(zoom_client, times=1)

    with pytest.raises(ZoomMeetingInProgressError):
        await end_and_delete(zoom_client, zoom_meeting_id=555)

    assert [name for name, _ in zoom_client.calls].count("delete_meeting") == 1


@pytest.mark.parametrize(
    "event_type",
    [
        None,
        dataclasses.replace(PROTECTED_EVENT_TYPE, uses_zoom_license=False),
        dataclasses.replace(PROTECTED_EVENT_TYPE, team_slug=None, team_limit=None),
        dataclasses.replace(PROTECTED_EVENT_TYPE, team_limit=None),
    ],
    ids=["unknown", "not-using-license", "no-team", "team-without-limit"],
)
async def test_meeting_for_event_type_not_limited_by_licenses_alerts_once(
    env: Env,
    event_type: EventTypeLicenseDTO | None,
) -> None:
    env.booking_db.get_event_type_license.return_value = event_type

    await env.controller.create_meeting(booking=booking_at())
    await env.controller.create_meeting(booking=booking_at(uid="other-uid"))

    alerts = [call.args[0] for call in env.notifications.notify_admins.await_args_list]
    assert len(alerts) == 1
    assert "id 100" in alerts[0]
    assert "usesZoomLicense" in alerts[0]
    # A warning only: the meetings are made all the same.
    assert len(env.zoom_client.created) == 2


async def test_meeting_for_event_type_limited_by_licenses_does_not_alert(env: Env) -> None:
    await env.controller.create_meeting(booking=booking_at())

    env.notifications.notify_admins.assert_not_awaited()
    env.booking_db.get_event_type_license.assert_awaited_once_with(100)


async def test_failed_license_check_does_not_stop_the_meeting(env: Env) -> None:
    env.booking_db.get_event_type_license.side_effect = RuntimeError("db down")

    links = await env.controller.create_meeting(booking=booking_at())

    assert links.organizer_url is not None
    assert env.zoom_client.created


async def test_undelivered_unprotected_alert_is_sent_again(env: Env) -> None:
    env.booking_db.get_event_type_license.return_value = None
    env.notifications.notify_admins.side_effect = [False, True]

    await env.controller.create_meeting(booking=booking_at())
    await env.controller.create_meeting(booking=booking_at(uid="other-uid"))

    assert env.notifications.notify_admins.await_count == 2


async def test_create_logs_created_and_published(env: Env) -> None:
    await env.controller.create_meeting(booking=booking_at())

    assert env.log_kinds() == ["meeting_created", "links_published"]
    created, published = env.log_db.entries
    assert created.data["host_user_id"] == "host-1"
    assert created.booking_uid == "booking-uid"
    assert created.meeting_row_id is not None
    assert published.data["organizer_url"].startswith("https://short.test/")
    assert not any("tk=" in str(value) for entry in env.log_db.entries for value in entry.data.values())


async def test_failed_short_link_create_is_logged(env: Env) -> None:
    env.shortener.failing_ids.add("client_booking-uid")

    await env.controller.create_meeting(booking=booking_at())

    assert env.log_kinds() == ["meeting_created", "shortener_error"]
    error = env.log_db.entries[1]
    assert error.data["step"] == "create"
    assert error.data["external_id"] == "client_booking-uid"
    assert error.data["count"] == 1
    assert error.meeting_row_id is not None


async def test_repeated_short_link_failure_is_one_entry_counting_retries(env: Env) -> None:
    env.shortener.failing_ids.add("client_booking-uid")

    for _ in range(3):
        await env.controller.create_meeting(booking=booking_at())

    assert env.log_kinds() == ["meeting_created", "shortener_error"]
    assert env.log_db.entries[1].data["count"] == 3


async def test_short_link_failure_at_another_step_is_a_new_entry(env: Env) -> None:
    env.shortener.failing_ids.add("client_booking-uid")
    await env.controller.create_meeting(booking=booking_at())
    env.shortener.failing_gets.add("client_booking-uid")

    await env.controller.create_meeting(booking=booking_at())

    errors = [entry.data for entry in env.log_db.entries if entry.kind == "shortener_error"]
    assert [(error["step"], error["count"]) for error in errors] == [("create", 1), ("get", 1)]
    assert errors[1]["error"] == "Shortify is unavailable for client_booking-uid"


async def test_failed_short_link_update_is_logged(env: Env) -> None:
    await add_links(env, "booking-uid")
    env.shortener.failing_ids.add("booking-uid")

    await env.controller.create_meeting(booking=booking_at())

    errors = [entry.data for entry in env.log_db.entries if entry.kind == "shortener_error"]
    assert [(error["step"], error["external_id"]) for error in errors] == [("update", "booking-uid")]


async def test_reschedule_logs_move(env: Env) -> None:
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")

    await env.controller.reschedule_meeting(booking=rescheduled_booking())

    moved = next(entry for entry in env.log_db.entries if entry.kind == "meeting_moved")
    assert moved.booking_uid == "booking-uid"
    assert moved.data["from_booking_uid"] == "old-uid"
    assert moved.data["host_changed"] is False


async def test_reassign_logs_organizer_change(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")

    await reassign(env, reassigned_booking())

    entry = next(entry for entry in env.log_db.entries if entry.kind == "organizer_reassigned")
    assert (entry.data["old_email"], entry.data["new_email"]) == ("old@x", "new@x")


async def test_cancel_logs_cancellation(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")

    await env.controller.cancel_meeting(booking=booking_at())

    assert env.log_kinds() == ["meeting_cancelled", "meeting_deleted"]
    assert env.log_db.entries[1].zoom_meeting_id == 555
    assert env.log_db.entries[1].booking_uid == "booking-uid"


async def test_no_free_host_is_logged(env: Env) -> None:
    for index in range(3):
        await env.controller.create_meeting(booking=booking_at(uid=f"uid-{index}"))

    await env.controller.create_meeting(booking=booking_at(uid="uid-4"))

    entry = env.log_db.entries[-1]
    assert (entry.kind, entry.booking_uid) == ("no_free_host", "uid-4")


async def test_zoom_error_is_logged(env: Env) -> None:
    env.zoom_client.failures["create_meeting"] = ZoomError("zoom is down")

    await env.controller.create_meeting(booking=booking_at())

    assert env.log_kinds() == ["zoom_error"]
    assert env.log_db.entries[0].data == {"step": "create_meeting", "error": "zoom is down"}


async def test_log_failure_does_not_stop_meeting_creation(env: Env) -> None:
    env.log_db.failing = True

    await env.controller.create_meeting(booking=booking_at())

    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.links_published_at is not None
    assert env.log_db.entries == []


async def test_retry_takes_the_meeting_a_failed_attempt_left_in_zoom(env: Env) -> None:
    env.zoom_db.add(
        make_row(
            status=ZoomMeetingStatus.PENDING,
            zoom_meeting_id=None,
            organizer=None,
            client=None,
            links_published_at=None,
            attempts=1,
            last_error="Request timeout",
        ),
    )
    # Zoom made the meeting, only its answer never arrived.
    env.zoom_client.host_meetings[777] = ("host-1", "booking:booking-uid")

    await env.controller.create_meeting(booking=booking_at())

    row = env.zoom_db.rows[7]
    assert env.zoom_client.created == []
    assert row.zoom_meeting_id == 777
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.links_published_at is not None


async def test_retry_does_not_take_back_a_meeting_queued_for_deletion(env: Env) -> None:
    queued = CleanupActionDTO(kind=CleanupKind.DELETE_MEETING, zoom_meeting_id=777, queued_at=START)
    env.zoom_db.add(
        make_row(
            status=ZoomMeetingStatus.PENDING,
            zoom_meeting_id=None,
            organizer=None,
            client=None,
            links_published_at=None,
            attempts=1,
            pending_cleanup=(queued,),
        ),
    )
    env.zoom_client.host_meetings[777] = ("host-1", "booking:booking-uid")
    env.zoom_client.failures["delete_meeting"] = ZoomError("zoom is down")

    await env.controller.create_meeting(booking=booking_at())

    assert len(env.zoom_client.created) == 1
    assert env.zoom_db.rows[7].zoom_meeting_id == env.zoom_client.created[0]


async def test_retry_creates_the_meeting_when_the_host_list_cannot_be_read(env: Env) -> None:
    env.zoom_db.add(
        make_row(
            status=ZoomMeetingStatus.PENDING,
            zoom_meeting_id=None,
            organizer=None,
            client=None,
            links_published_at=None,
            attempts=1,
        ),
    )
    env.zoom_client.failures["find_meetings"] = ZoomError("no scope to list meetings")

    await env.controller.create_meeting(booking=booking_at())

    # A booking left without a meeting is worse than a possible stray meeting on the host.
    assert len(env.zoom_client.created) == 1
    assert env.zoom_db.rows[7].links_published_at is not None


async def test_resumed_row_takes_the_lost_meeting_even_if_the_failure_was_never_saved(env: Env) -> None:
    env.zoom_db.add(
        make_row(
            status=ZoomMeetingStatus.PENDING,
            zoom_meeting_id=None,
            organizer=None,
            client=None,
            links_published_at=None,
        ),
    )
    # The process died right after Zoom made the meeting: no id and no failed attempt in the row.
    env.zoom_client.host_meetings[777] = ("host-1", "booking:booking-uid")

    await env.controller.create_meeting(booking=booking_at())

    assert env.zoom_client.created == []
    assert env.zoom_db.rows[7].zoom_meeting_id == 777


async def test_meeting_gone_in_zoom_is_replaced_without_searching_the_host_list(env: Env) -> None:
    env.zoom_db.add(make_row(status=ZoomMeetingStatus.PENDING, organizer=None, client=None, links_published_at=None))
    # The list may lag behind and still show the meeting that already answers "not found".
    env.zoom_client.host_meetings[555] = ("host-1", "booking:booking-uid")
    env.zoom_client.missing_meetings.add(555)

    await env.controller.create_meeting(booking=booking_at())

    assert len(env.zoom_client.created) == 1
    assert env.zoom_db.rows[7].zoom_meeting_id == env.zoom_client.created[0]


async def test_first_attempt_does_not_search_for_a_lost_meeting(env: Env) -> None:
    await env.controller.create_meeting(booking=booking_at())

    assert "find_meetings" not in [name for name, _ in env.zoom_client.calls]


async def test_reassign_organizer_uses_the_host_read_under_the_lock(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")
    env.booking_db.get_booking.return_value = booking_at(user=make_user(id=3, email="third@x", name="Third"))

    url, current = await env.controller.reassign_organizer(booking=reassigned_booking())

    adds = [kwargs for method, kwargs in env.zoom_client.calls if method == "add_registrant"]
    assert [call["email"] for call in adds] == ["third@x"]
    assert env.zoom_db.rows[7].organizer is not None
    assert env.zoom_db.rows[7].organizer.email == "third@x"
    assert current.user is not None
    assert current.user.email == "third@x"
    assert url == "https://short.test/booking-uid"


async def test_reassign_organizer_takes_the_booking_lock_once(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")
    env.booking_db.get_booking.return_value = reassigned_booking()

    await env.controller.reassign_organizer(booking=reassigned_booking())

    assert env.cache.acquired.count("zoom:booking:booking-uid") == 1
    assert env.cache.released.count("zoom:booking:booking-uid") == 1


async def test_reassign_organizer_locked_takes_no_lock(env: Env) -> None:
    env.zoom_db.add(make_row())
    await add_links(env, "booking-uid")

    url = await env.controller.reassign_organizer_locked(booking=reassigned_booking())

    assert env.cache.acquired == []
    assert url == "https://short.test/booking-uid"


async def test_reassign_organizer_of_a_vanished_booking_changes_nothing(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.booking_db.get_booking.return_value = None
    given = reassigned_booking()

    url, current = await env.controller.reassign_organizer(booking=given)

    assert url is None
    assert current == given
    assert env.zoom_client.calls == []


async def test_reassign_never_makes_the_service_user_the_host(env: Env) -> None:
    env.controller.settings = make_settings(booking_service_user_id=9)
    env.zoom_db.add(make_row())
    service_booking = booking_at(user=make_user(id=9, email="service@x", name="Service"))

    url = await reassign(env, service_booking)

    assert url is None
    assert env.zoom_client.calls == []
    assert env.zoom_db.rows[7].organizer == ORGANIZER


async def test_published_link_is_pending_until_the_current_host_is_registered(env: Env) -> None:
    await add_links(env, "booking-uid")
    booking = reassigned_booking()

    # No row yet, a row registered for the previous organizer, an unpublished row: the link is not ready.
    assert await env.controller.published_link_locked(booking=booking) == PublishedLinkDTO("pending", None)
    env.zoom_db.add(make_row())
    assert await env.controller.published_link_locked(booking=booking) == PublishedLinkDTO("pending", None)
    env.zoom_db.rows[7] = dataclasses.replace(
        env.zoom_db.rows[7],
        organizer=dataclasses.replace(ORGANIZER, email="new@x"),
        links_published_at=None,
    )
    assert await env.controller.published_link_locked(booking=booking) == PublishedLinkDTO("pending", None)

    env.zoom_db.rows[7] = dataclasses.replace(env.zoom_db.rows[7], links_published_at=WINDOW_START)
    assert await env.controller.published_link_locked(booking=booking) == PublishedLinkDTO(
        "ready",
        "https://short.test/booking-uid",
    )
    assert env.zoom_client.calls == []
    assert env.cache.acquired == []


async def test_published_link_is_gone_for_a_cancelled_booking(env: Env) -> None:
    env.zoom_db.add(make_row(organizer=dataclasses.replace(ORGANIZER, email="new@x")))
    await add_links(env, "booking-uid")

    link = await env.controller.published_link_locked(
        booking=booking_at(status="cancelled", user=make_user(email="new@x")),
    )

    assert link == PublishedLinkDTO("gone", None)


async def test_published_link_without_a_short_link_falls_back_to_the_join_url(env: Env) -> None:
    env.zoom_db.add(make_row(organizer=dataclasses.replace(ORGANIZER, email="new@x")))

    link = await env.controller.published_link_locked(booking=reassigned_booking())

    assert link.state == "ready"
    assert link.url is not None
    assert "zoom.test/o" in link.url
