from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.controllers.meet_notification_state import NotificationStateController
from app.controllers.meeting import MeetingController
from app.controllers.meeting_log import MeetingLogController
from app.controllers.zoom_migration import migrate_bookings
from app.dtos import ZoomMeetingStatus
from tests.factories import make_booking, make_settings, make_user
from tests.fakes import FakeCache, FakeMeetingLogDb, FakeShortener, FakeZoomClient, FakeZoomMeetingDb


class ReplacingShortener(FakeShortener):
    """Links found by the pre-check vanish before publishing, so publishing makes new ones with other urls."""

    def __init__(self) -> None:
        super().__init__()
        self.gets = 0

    async def get_url(self, external_id: str) -> str | None:
        self.gets += 1
        url = await super().get_url(external_id)
        if self.gets == 2:
            self.links.clear()
        return url

    async def create_url(self, long_url: str, expires_at: float, not_before: float, external_id: str) -> str | None:
        await super().create_url(long_url, expires_at, not_before, external_id)
        if self.gets < 2:
            return self.links[external_id].short_url
        self.links[external_id].short_url = f"https://short.test/new-{external_id}"
        return self.links[external_id].short_url


NOW = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
START = NOW + timedelta(days=3)


class Env:
    def __init__(self) -> None:
        self.zoom_db = FakeZoomMeetingDb()
        self.log_db = FakeMeetingLogDb()
        self.zoom_client = FakeZoomClient()
        self.shortener = FakeShortener()
        cache = FakeCache()
        booking_db = AsyncMock()
        booking_db.get_booking.return_value = make_booking(metadata={})
        self.controller = MeetingController(
            booking_db=booking_db,
            zoom_db=self.zoom_db,
            zoom_client=self.zoom_client,
            shortener=self.shortener,
            cache=cache,
            notification_controller=AsyncMock(),
            notification_state_controller=NotificationStateController(cache_controller=cache),
            meeting_log=MeetingLogController(log_db=self.log_db, zoom_db=self.zoom_db),
            settings=make_settings(),
        )

    async def add_short_links(self, uid: str = "booking-uid") -> None:
        for external_id in (uid, f"client_{uid}"):
            await self.shortener.create_url("https://jitsi.test/x", 0, 0, external_id)
        self.shortener.created.clear()

    async def migrate(self, *bookings: object, apply: bool = True) -> object:
        return await migrate_bookings(
            bookings=list(bookings),
            meeting_controller=self.controller,
            zoom_db=self.zoom_db,
            shortener=self.shortener,
            now=NOW,
            apply=apply,
        )


def booking(uid: str = "booking-uid", start: datetime = START) -> object:
    return make_booking(uid=uid, start_time=start, end_time=start + timedelta(hours=1), user=make_user())


@pytest.fixture
def env() -> Env:
    return Env()


async def test_dry_run_makes_no_zoom_calls(env: Env) -> None:
    await env.add_short_links()

    report = await env.migrate(booking(), apply=False)

    assert report.migrated == ["booking-uid"]
    assert env.zoom_client.calls == []
    assert env.zoom_db.rows == {}
    assert env.shortener.renamed == []


async def test_published_row_is_skipped(env: Env) -> None:
    await env.add_short_links()
    await env.migrate(booking())
    calls_before = len(env.zoom_client.calls)

    report = await env.migrate(booking())

    assert report.skipped == ["booking-uid"]
    assert report.migrated == []
    assert len(env.zoom_client.calls) == calls_before


async def test_pending_row_is_resumed(env: Env) -> None:
    await env.add_short_links()
    await env.zoom_db.insert_pending(
        booking_uid="booking-uid",
        host_user_id="host-1",
        window_start=START - timedelta(minutes=4),
        window_end=START + timedelta(minutes=54),
    )

    report = await env.migrate(booking())

    assert report.migrated == ["booking-uid"]
    assert len(env.zoom_client.created) == 1
    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    assert row is not None
    assert row.status == ZoomMeetingStatus.SCHEDULED


async def test_missing_short_link_is_failed_and_untouched(env: Env) -> None:
    await env.shortener.create_url("https://jitsi.test/x", 0, 0, "booking-uid")

    report = await env.migrate(booking())

    assert report.failed == [("booking-uid", "no short link")]
    assert env.zoom_client.calls == []
    assert env.zoom_db.rows == {}


async def test_opened_window_goes_to_manual(env: Env) -> None:
    await env.add_short_links()

    report = await env.migrate(booking(start=NOW + timedelta(minutes=3)))

    assert report.manual == ["booking-uid"]
    assert env.zoom_client.calls == []


async def test_apply_updates_existing_short_links(env: Env) -> None:
    await env.add_short_links()

    report = await env.migrate(booking())

    assert report.migrated == ["booking-uid"]
    assert env.shortener.renamed == [("booking-uid", "booking-uid"), ("client_booking-uid", "client_booking-uid")]
    assert env.shortener.created == []


async def test_short_link_update_returning_none_is_failed(env: Env) -> None:
    await env.add_short_links()
    env.shortener.failing_ids = {"client_booking-uid"}

    report = await env.migrate(booking())

    assert [uid for uid, _ in report.failed] == ["booking-uid"]
    assert report.migrated == []

    env.shortener.failing_ids = set()
    report = await env.migrate(booking())

    assert report.migrated == ["booking-uid"]
    assert report.failed == []


async def test_shortener_error_in_pre_check_is_failed_and_untouched(env: Env) -> None:
    await env.add_short_links()
    env.shortener.failing_gets = {"client_booking-uid"}

    report = await env.migrate(booking())

    assert [uid for uid, _ in report.failed] == ["booking-uid"]
    assert "UrlShortenerError" in report.failed[0][1]
    assert env.zoom_client.calls == []
    assert env.zoom_db.rows == {}


async def test_replaced_short_links_are_failed(env: Env) -> None:
    env.shortener = ReplacingShortener()
    env.controller.shortener = env.shortener
    await env.add_short_links()

    report = await env.migrate(booking())

    assert report.migrated == []
    assert report.failed == [("booking-uid", "short links were replaced, participants still have the old ones")]


async def test_reassigned_booking_goes_to_manual(env: Env) -> None:
    await env.add_short_links()
    reassigned = make_booking(
        uid="booking-uid",
        start_time=START,
        end_time=START + timedelta(hours=1),
        user=make_user(),
        reassign_by_id=42,
    )

    report = await env.migrate(reassigned)

    assert report.manual == ["booking-uid"]
    assert report.migrated == []
    assert env.zoom_client.calls == []
    assert env.shortener.renamed == []
    assert env.shortener.created == []
    (row,) = env.zoom_db.rows.values()
    assert (row.booking_uid, row.status, row.host_user_id) == ("booking-uid", ZoomMeetingStatus.MANUAL, None)
    assert (row.window_start, row.window_end) == (START - timedelta(minutes=4), START + timedelta(minutes=54))


async def test_manual_marker_is_not_written_in_dry_run(env: Env) -> None:
    await env.add_short_links()

    report = await env.migrate(booking(start=NOW + timedelta(minutes=3)), apply=False)

    assert report.manual == ["booking-uid"]
    assert env.zoom_db.rows == {}


async def test_opened_window_is_marked_manual_on_apply(env: Env) -> None:
    await env.add_short_links()

    await env.migrate(booking(start=NOW + timedelta(minutes=3)))

    (row,) = env.zoom_db.rows.values()
    assert row.status == ZoomMeetingStatus.MANUAL


async def test_manual_marker_does_not_replace_an_existing_row(env: Env) -> None:
    await env.add_short_links()
    await env.migrate(booking())
    row = await env.zoom_db.get_by_booking_uid("booking-uid")
    reassigned = make_booking(
        uid="booking-uid",
        start_time=START,
        end_time=START + timedelta(hours=1),
        user=make_user(),
        reassign_by_id=42,
    )

    report = await env.migrate(reassigned)

    assert report.skipped == ["booking-uid"]
    assert list(env.zoom_db.rows.values()) == [row]


async def test_unfinished_row_of_manual_booking_turns_manual(env: Env) -> None:
    # A first --apply left a pending row with a meeting after a Zoom failure; by the next run the window has opened.
    await env.add_short_links()
    start = NOW + timedelta(minutes=3)
    pending = await env.zoom_db.insert_pending(
        booking_uid="booking-uid",
        host_user_id="host-1",
        window_start=start - timedelta(minutes=4),
        window_end=start + timedelta(minutes=54),
    )
    env.zoom_db.rows[pending.id] = replace(pending, zoom_meeting_id=777)

    report = await env.migrate(booking(start=start))

    assert report.manual == ["booking-uid"]
    row = env.zoom_db.rows[pending.id]
    assert (row.status, row.zoom_meeting_id, row.pending_cleanup) == (ZoomMeetingStatus.MANUAL, None, ())
    assert env.zoom_client.deleted == [777]
    assert env.zoom_client.created == []


async def test_unfinished_row_is_kept_in_dry_run(env: Env) -> None:
    await env.add_short_links()
    start = NOW + timedelta(minutes=3)
    pending = await env.zoom_db.insert_pending(
        booking_uid="booking-uid",
        host_user_id="host-1",
        window_start=start - timedelta(minutes=4),
        window_end=start + timedelta(minutes=54),
    )

    await env.migrate(booking(start=start), apply=False)

    assert env.zoom_db.rows[pending.id] == pending
