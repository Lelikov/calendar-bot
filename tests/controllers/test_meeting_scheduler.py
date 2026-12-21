import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from dishka import Provider, Scope, make_async_container, provide
from dishka.integrations.fastapi import FastapiProvider, setup_dishka
from fastapi import FastAPI
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from app.clients.zoom_client.exceptions import ZoomError
from app.controllers.club_access import CLUB_RESULT_KEYS
from app.controllers.meet_notification_state import (
    MEETING_LINK_PENDING_KEY,
    NotificationStateController,
    meeting_link_room,
)
from app.controllers.meeting import CLIENT_EXTERNAL_ID_PREFIX, MeetingController
from app.controllers.meeting_dashboard import MeetingDashboardController
from app.controllers.meeting_log import MeetingLogController
from app.controllers.meeting_scheduler import MeetingSchedulerController, license_config_problem
from app.controllers.notification import NotificationController
from app.controllers.zoom_migration import migrate_bookings
from app.dtos import (
    BookingDTO,
    CleanupActionDTO,
    CleanupKind,
    EventTypeLicenseDTO,
    MeetingLogEntryDTO,
    MeetingLogSource,
    TriggerEvent,
    ZoomLicenseLimitDTO,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
    ZoomRegistrantDTO,
)
from app.interfaces.meeting import IMeetingSchedulerController
from app.routes import root_router
from app.settings import Settings
from tests.factories import make_booking, make_settings, make_user
from tests.fakes import FakeCache, FakeMeetingLogDb, FakeShortener, FakeZoomClient, FakeZoomMeetingDb


CLUB_ZEROS = dict.fromkeys(CLUB_RESULT_KEYS, 0)

START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
WINDOW_START = datetime(2026, 1, 1, 11, 56, tzinfo=UTC)
WINDOW_END = datetime(2026, 1, 1, 12, 54, tzinfo=UTC)
ORGANIZER = ZoomRegistrantDTO(registrant_id="r1", join_url="https://zoom.test/o", email="psychologist@example.test")
CLIENT = ZoomRegistrantDTO(registrant_id="r2", join_url="https://zoom.test/c", email="client@example.test")


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 1, 1, hour, minute, tzinfo=UTC)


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


def booking_at(start: datetime = START, **overrides: Any) -> BookingDTO:
    defaults: dict[str, Any] = {
        "start_time": start,
        "end_time": start + timedelta(hours=1),
        "user": make_user(),
        "metadata": {"cal": "data"},
    }
    defaults.update(overrides)
    return make_booking(**defaults)


class Env:
    def __init__(self) -> None:
        self.settings = make_settings()
        self.zoom_db = FakeZoomMeetingDb()
        self.log_db = FakeMeetingLogDb()
        self.meeting_log = MeetingLogController(log_db=self.log_db, zoom_db=self.zoom_db)
        self.zoom_client = FakeZoomClient()
        self.shortener = FakeShortener()
        self.cache = FakeCache()
        self.notifications = AsyncMock()
        self.bookings: dict[str, BookingDTO] = {}
        self.booking_db = AsyncMock()
        self.booking_db.get_booking.side_effect = self.bookings.get
        self.booking_db.get_zoom_license_limits.return_value = [ZoomLicenseLimitDTO(team_slug="zhivaya", limit=3)]
        self.booking_db.get_event_type_license.return_value = EventTypeLicenseDTO(
            event_type_id=100,
            slug="consultation",
            uses_zoom_license=True,
            team_slug="zhivaya",
            team_limit=3,
        )
        self.meeting_controller = MeetingController(
            booking_db=self.booking_db,
            zoom_db=self.zoom_db,
            zoom_client=self.zoom_client,
            shortener=self.shortener,
            cache=self.cache,
            notification_controller=self.notifications,
            notification_state_controller=NotificationStateController(cache_controller=self.cache),
            meeting_log=self.meeting_log,
            settings=self.settings,
        )
        self.dashboard = MeetingDashboardController(
            zoom_db=self.zoom_db,
            zoom_client=self.zoom_client,
            log_db=self.log_db,
            cache=self.cache,
            meeting_log=self.meeting_log,
        )
        self.club_access = AsyncMock()
        self.club_access.run.return_value = dict.fromkeys(CLUB_RESULT_KEYS, 0)
        self.scheduler = MeetingSchedulerController(
            zoom_db=self.zoom_db,
            zoom_client=self.zoom_client,
            booking_db=self.booking_db,
            meeting_controller=self.meeting_controller,
            notification_controller=self.notifications,
            notification_state_controller=NotificationStateController(cache_controller=self.cache),
            cache=self.cache,
            meeting_log=self.meeting_log,
            log_db=self.log_db,
            dashboard=self.dashboard,
            club_access=self.club_access,
            settings=self.settings,
        )

    def admin_alerts(self) -> list[str]:
        return [call.args[0] for call in self.notifications.notify_admins.await_args_list]

    def zoom_calls(self, method: str) -> list[dict]:
        return [kwargs for name, kwargs in self.zoom_client.calls if name == method]


@pytest.fixture
def env() -> Env:
    return Env()


async def test_tick_closes_due_meeting(env: Env) -> None:
    env.zoom_db.add(make_row())

    result = await env.scheduler.tick(now=at(12, 55))

    assert result == {"warned": 0, "closed": 1, "cleaned": 0, "polled": 0, "collected": 0, "repaired": 0, **CLUB_ZEROS}
    assert env.zoom_calls("end_meeting") == [{"zoom_meeting_id": 555}]
    assert env.zoom_client.deleted == [555]
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CLOSED
    assert env.admin_alerts() == []


async def test_tick_leaves_meeting_with_open_window(env: Env) -> None:
    env.zoom_db.add(make_row())

    result = await env.scheduler.tick(now=at(12, 53))

    assert result["closed"] == 0
    # Only the live Dashboard poll reaches Zoom, nothing that closes the meeting.
    assert [name for name, _ in env.zoom_client.calls] == ["get_meeting_metrics"]
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.SCHEDULED


async def test_close_treats_not_found_as_done(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.missing_meetings.add(555)

    result = await env.scheduler.tick(now=at(12, 55))

    assert result["closed"] == 1
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CLOSED


async def test_close_deletes_meeting_when_end_fails(env: Env) -> None:
    # Deleting is what revokes access, so a failed "end" does not stop the close.
    env.zoom_db.add(make_row())
    env.zoom_client.failures["end_meeting"] = ZoomError("zoom is down")

    result = await env.scheduler.tick(now=at(12, 55))

    assert result["closed"] == 1
    assert env.zoom_client.deleted == [555]
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CLOSED


async def test_close_failure_retries_and_alerts_once_after_5_minutes(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.failures["delete_meeting"] = ZoomError("zoom is down")

    first = await env.scheduler.tick(now=WINDOW_END + timedelta(minutes=2))

    row = env.zoom_db.rows[7]
    assert first["closed"] == 0
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert (row.attempts, row.last_error) == (1, "zoom is down")
    assert env.admin_alerts() == []

    await env.scheduler.tick(now=WINDOW_END + timedelta(minutes=6))

    assert env.zoom_db.rows[7].attempts == 2
    assert len(env.admin_alerts()) == 1
    assert "booking-uid" in env.admin_alerts()[0]

    await env.scheduler.tick(now=WINDOW_END + timedelta(minutes=7))

    assert env.zoom_db.rows[7].attempts == 3
    assert len(env.admin_alerts()) == 1

    del env.zoom_client.failures["delete_meeting"]
    result = await env.scheduler.tick(now=WINDOW_END + timedelta(minutes=8))

    assert result["closed"] == 1
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CLOSED


async def test_close_alert_escapes_error_text(env: Env) -> None:
    # Admin alerts go out with Telegram HTML parse mode; a raw Zoom error page would make the send fail.
    env.zoom_db.add(make_row())
    env.zoom_client.failures["delete_meeting"] = ZoomError("<html><b>502 Bad Gateway</b></html>")

    await env.scheduler.tick(now=WINDOW_END + timedelta(minutes=6))

    (alert,) = env.admin_alerts()
    assert "<html>" not in alert
    assert "&lt;html&gt;" in alert


async def test_close_unexpected_error_does_not_stop_other_rows(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_db.add(
        make_row(id=8, booking_uid="other-uid", zoom_meeting_id=556, window_end=WINDOW_END + timedelta(minutes=1)),
    )
    delete_meeting = env.zoom_client.delete_meeting

    async def network_fails_for_first(*, zoom_meeting_id: int) -> None:
        if zoom_meeting_id == 555:
            raise ConnectionError("connection reset")
        await delete_meeting(zoom_meeting_id=zoom_meeting_id)

    env.zoom_client.delete_meeting = network_fails_for_first

    result = await env.scheduler.tick(now=WINDOW_END + timedelta(minutes=2))

    assert result["closed"] == 1
    assert env.zoom_db.rows[8].status == ZoomMeetingStatus.CLOSED
    failed = env.zoom_db.rows[7]
    assert failed.status == ZoomMeetingStatus.SCHEDULED
    assert (failed.attempts, failed.last_error) == (1, "connection reset")
    assert env.admin_alerts() == []

    await env.scheduler.tick(now=WINDOW_END + timedelta(minutes=6))

    assert len(env.admin_alerts()) == 1
    assert "booking-uid" in env.admin_alerts()[0]


def rescheduled_booking() -> BookingDTO:
    return booking_at(at(15, 0), from_reschedule="old-uid")


async def add_links(env: Env, uid: str) -> None:
    await env.shortener.create_url(ORGANIZER.join_url, 0, 0, uid)
    await env.shortener.create_url(CLIENT.join_url, 0, 0, f"{CLIENT_EXTERNAL_ID_PREFIX}{uid}")


async def let_run() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


def assert_no_closed_row_for_live_booking(env: Env) -> None:
    for row in env.zoom_db.rows.values():
        if row.booking_uid == "booking-uid":
            assert row.status == ZoomMeetingStatus.SCHEDULED
            assert (row.window_start, row.window_end) == (at(14, 56), at(15, 54))


async def test_reschedule_during_close_is_serialized_close_first(env: Env) -> None:
    env.bookings["booking-uid"] = rescheduled_booking()
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")
    tasks: list[asyncio.Task] = []

    async def reschedule_meanwhile() -> None:
        env.zoom_client.hooks.pop("end_meeting")
        tasks.append(asyncio.create_task(env.meeting_controller.reschedule_meeting(booking=rescheduled_booking())))
        await let_run()

    env.zoom_client.hooks["end_meeting"] = reschedule_meanwhile

    result = await env.scheduler.tick(now=at(12, 55))
    await asyncio.gather(*tasks)

    assert result["closed"] == 1
    assert env.zoom_db.rows[7].booking_uid == "old-uid"
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CLOSED
    assert any(row.booking_uid == "booking-uid" for row in env.zoom_db.rows.values())
    assert_no_closed_row_for_live_booking(env)


async def test_reschedule_during_close_is_serialized_reschedule_first(env: Env) -> None:
    env.bookings["booking-uid"] = rescheduled_booking()
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")
    tasks: list[asyncio.Task] = []

    async def close_meanwhile() -> None:
        # The tick reads the old row as due before the move, then waits for the booking lock.
        tasks.append(asyncio.create_task(env.scheduler.tick(now=at(12, 55))))
        await let_run()

    env.zoom_db.update_hooks.append(close_meanwhile)

    await env.meeting_controller.reschedule_meeting(booking=rescheduled_booking())
    (result,) = await asyncio.gather(*tasks)

    assert result["closed"] == 0
    assert env.zoom_db.rows[7].booking_uid == "booking-uid"
    assert env.zoom_calls("end_meeting") == []
    assert_no_closed_row_for_live_booking(env)


async def test_cleanup_retries_and_alerts_after_5_minutes(env: Env) -> None:
    action = CleanupActionDTO(kind=CleanupKind.DELETE_MEETING, zoom_meeting_id=555, queued_at=at(12, 0))
    env.zoom_db.add(make_row(status=ZoomMeetingStatus.CANCELLED, pending_cleanup=(action,)))
    env.zoom_client.failures["delete_meeting"] = ZoomError("zoom is down")

    first = await env.scheduler.tick(now=at(12, 3))

    assert first["cleaned"] == 0
    assert env.zoom_db.rows[7].pending_cleanup == (action,)
    assert env.admin_alerts() == []

    await env.scheduler.tick(now=at(12, 6))

    assert len(env.admin_alerts()) == 1
    assert "booking-uid" in env.admin_alerts()[0]
    assert "555" in env.admin_alerts()[0]

    await env.scheduler.tick(now=at(12, 7))

    assert len(env.admin_alerts()) == 1

    del env.zoom_client.failures["delete_meeting"]
    result = await env.scheduler.tick(now=at(12, 8))

    assert result["cleaned"] == 1
    assert env.zoom_db.rows[7].pending_cleanup == ()
    assert env.zoom_client.deleted == [555]


async def test_expired_pending_row_becomes_cancelled(env: Env) -> None:
    env.zoom_db.add(make_row(status=ZoomMeetingStatus.PENDING, organizer=None, client=None, links_published_at=None))

    result = await env.scheduler.tick(now=at(12, 55))

    row = env.zoom_db.rows[7]
    assert row.status == ZoomMeetingStatus.CANCELLED
    # The half-made Zoom meeting is not left behind.
    assert env.zoom_client.deleted == [555]
    assert row.pending_cleanup == ()
    assert result == {"warned": 0, "closed": 0, "cleaned": 1, "polled": 0, "collected": 0, "repaired": 0, **CLUB_ZEROS}


async def test_expired_pending_row_without_zoom_meeting_is_cancelled(env: Env) -> None:
    env.zoom_db.add(
        make_row(
            status=ZoomMeetingStatus.PENDING,
            zoom_meeting_id=None,
            organizer=None,
            client=None,
            links_published_at=None,
        ),
    )

    await env.scheduler.tick(now=at(12, 55))

    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CANCELLED
    assert env.zoom_db.rows[7].pending_cleanup == ()
    assert env.zoom_client.calls == []


def assert_no_participant_notifications(env: Env) -> None:
    env.notifications.notify_client.assert_not_awaited()
    env.notifications.notify_organizer.assert_not_awaited()
    env.notifications.notify_organizer_telegram.assert_not_awaited()


RESTORED = "Встреча восстановлена для брони booking-uid, проверьте, что у участников есть ссылка"


async def test_repair_creates_missing_meeting_and_alerts_admins(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.repair_uids = ["booking-uid"]

    result = await env.scheduler.tick(now=at(10, 0))

    row = next(iter(env.zoom_db.rows.values()))
    assert result == {"warned": 0, "closed": 0, "cleaned": 0, "polled": 0, "collected": 0, "repaired": 1, **CLUB_ZEROS}
    assert row.status == ZoomMeetingStatus.SCHEDULED
    assert row.links_published_at is not None
    assert env.admin_alerts() == [RESTORED]
    assert_no_participant_notifications(env)


async def test_repair_publishes_scheduled_unpublished(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.add(make_row(links_published_at=None))
    env.zoom_db.repair_uids = ["booking-uid"]

    result = await env.scheduler.tick(now=at(10, 0))

    assert result["repaired"] == 1
    assert env.zoom_client.created == []
    assert env.zoom_calls("update_meeting_time") == [{"zoom_meeting_id": 555, "start_time": START}]
    assert env.zoom_db.rows[7].links_published_at is not None
    assert set(env.shortener.links) == {"booking-uid", "client_booking-uid"}
    assert env.admin_alerts() == [RESTORED]
    assert_no_participant_notifications(env)


async def test_repair_skips_row_already_published_without_alert(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.add(make_row())
    env.zoom_db.repair_uids = ["booking-uid"]

    result = await env.scheduler.tick(now=at(10, 0))

    assert result["repaired"] == 0
    assert env.zoom_client.calls == []
    assert env.shortener.links == {}
    assert env.admin_alerts() == []


async def test_repair_uses_reschedule_for_rescheduled_booking(env: Env) -> None:
    env.bookings["booking-uid"] = rescheduled_booking()
    env.zoom_db.add(make_row(booking_uid="old-uid"))
    await add_links(env, "old-uid")
    env.zoom_db.repair_uids = ["booking-uid"]

    result = await env.scheduler.tick(now=at(10, 0))

    row = env.zoom_db.rows[7]
    assert result["repaired"] == 1
    assert row.booking_uid == "booking-uid"
    assert row.links_published_at is not None
    assert env.zoom_client.created == []
    assert env.shortener.renamed == [("old-uid", "booking-uid"), ("client_old-uid", "client_booking-uid")]
    assert env.admin_alerts() == [RESTORED]


async def test_repair_passes_zoom_enabled_since(env: Env) -> None:
    now = at(10, 0)

    await env.scheduler.tick(now=now)

    assert env.zoom_db.repair_calls == [
        {
            "now": now,
            "settled_before": now - timedelta(minutes=5),
            "urgent_starting_before": now + timedelta(hours=1),
            "urgent_settled_before": now - timedelta(minutes=1),
            "starting_from": env.settings.zoom_enabled_since,
            "created_from": env.settings.zoom_enabled_since,
        },
    ]


async def test_repair_failure_close_to_start_sends_urgent_alert_once(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.repair_uids = ["booking-uid"]
    env.zoom_client.failures["create_meeting"] = ZoomError("zoom is down")

    far = await env.scheduler.tick(now=at(10, 0))

    assert far["repaired"] == 0
    assert env.admin_alerts() == []

    await env.scheduler.tick(now=at(11, 0))

    assert len(env.admin_alerts()) == 1
    assert "booking-uid" in env.admin_alerts()[0]

    await env.scheduler.tick(now=at(11, 1))

    assert len(env.admin_alerts()) == 1
    assert_no_participant_notifications(env)


async def test_repair_alert_escapes_error_text(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.repair_uids = ["booking-uid"]
    env.zoom_client.failures["create_meeting"] = ZoomError("<html>502</html>")

    await env.scheduler.tick(now=at(11, 0))

    (alert,) = env.admin_alerts()
    assert "<html>" not in alert
    assert "&lt;html&gt;" in alert


async def test_repair_without_free_host_alerts_once(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    for index, host in enumerate(env.settings.zoom_host_user_ids):
        env.zoom_db.add(make_row(id=10 + index, booking_uid=f"busy-{host}", host_user_id=host))
    env.zoom_db.repair_uids = ["booking-uid"]

    await env.scheduler.tick(now=at(9, 0))
    await env.scheduler.tick(now=at(9, 1))

    assert len(env.admin_alerts()) == 1
    assert "booking-uid" in env.admin_alerts()[0]


async def test_repair_error_on_one_booking_does_not_stop_others(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.repair_uids = ["bad-uid", "booking-uid"]

    def get_booking(uid: str) -> BookingDTO | None:
        if uid == "bad-uid":
            raise ConnectionError("db is down")
        return env.bookings.get(uid)

    env.booking_db.get_booking.side_effect = get_booking

    result = await env.scheduler.tick(now=at(10, 0))

    assert result["repaired"] == 1


async def test_cleanup_error_on_one_row_does_not_stop_others(env: Env) -> None:
    action = CleanupActionDTO(kind=CleanupKind.DELETE_MEETING, zoom_meeting_id=555, queued_at=at(12, 0))
    other = CleanupActionDTO(kind=CleanupKind.DELETE_MEETING, zoom_meeting_id=556, queued_at=at(12, 0))
    env.zoom_db.add(make_row(status=ZoomMeetingStatus.CANCELLED, pending_cleanup=(action,)))
    env.zoom_db.add(
        make_row(
            id=8,
            booking_uid="other-uid",
            status=ZoomMeetingStatus.CANCELLED,
            zoom_meeting_id=556,
            window_end=WINDOW_END + timedelta(minutes=1),
            pending_cleanup=(other,),
        ),
    )
    delete_meeting = env.zoom_client.delete_meeting

    async def network_fails_for_first(*, zoom_meeting_id: int) -> None:
        if zoom_meeting_id == 555:
            raise ConnectionError("connection reset")
        await delete_meeting(zoom_meeting_id=zoom_meeting_id)

    env.zoom_client.delete_meeting = network_fails_for_first

    result = await env.scheduler.tick(now=at(12, 3))

    assert result["cleaned"] == 1
    assert env.zoom_db.rows[8].pending_cleanup == ()


async def test_repair_skips_missing_booking(env: Env) -> None:
    env.zoom_db.repair_uids = ["gone-uid"]

    result = await env.scheduler.tick(now=at(10, 0))

    assert result["repaired"] == 0
    assert env.zoom_db.rows == {}


async def test_close_error_does_not_block_repair(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.repair_uids = ["booking-uid"]
    env.zoom_db.get_due_for_close = AsyncMock(side_effect=RuntimeError("db is down"))

    result = await env.scheduler.tick(now=at(10, 0))

    assert result == {"warned": 0, "closed": 0, "cleaned": 0, "polled": 0, "collected": 0, "repaired": 1, **CLUB_ZEROS}


class RouteProvider(Provider):
    def __init__(self, scheduler: IMeetingSchedulerController) -> None:
        super().__init__()
        self.scheduler = scheduler

    @provide(scope=Scope.APP)
    def provide_settings(self) -> Settings:
        return make_settings()

    @provide(scope=Scope.REQUEST)
    def provide_scheduler(self) -> IMeetingSchedulerController:
        return self.scheduler


@pytest.fixture
def route_scheduler() -> AsyncMock:
    scheduler = AsyncMock()
    scheduler.tick.return_value = {"warned": 0, "closed": 1, "cleaned": 2, "polled": 4, "collected": 5, "repaired": 3}
    return scheduler


@pytest.fixture
def client(route_scheduler: AsyncMock) -> TestClient:
    app = FastAPI()
    app.include_router(root_router)
    setup_dishka(make_async_container(RouteProvider(route_scheduler), FastapiProvider()), app)
    return TestClient(app)


def test_tick_route_requires_admin_token(client: TestClient, route_scheduler: AsyncMock) -> None:
    response = client.post("/meeting/tick", headers={"admin-api-token": "wrong"})

    assert response.status_code == 403
    route_scheduler.tick.assert_not_awaited()


def test_tick_route_runs_tick(client: TestClient, route_scheduler: AsyncMock) -> None:
    response = client.post("/meeting/tick", headers={"admin-api-token": "test-admin-token"})

    assert response.status_code == 200
    assert response.json() == {"warned": 0, "closed": 1, "cleaned": 2, "polled": 4, "collected": 5, "repaired": 3}
    now = route_scheduler.tick.await_args.kwargs["now"]
    assert now.tzinfo is not None


async def test_cancel_running_meeting_ends_it_before_cleanup(env: Env) -> None:
    # Zoom refuses to delete a meeting in progress (code 3002) until it is ended.
    env.zoom_db.add(make_row())
    running = [True]

    async def end() -> None:
        running[0] = False

    async def refuse_delete_while_running() -> None:
        if running[0]:
            msg = "HTTP 400: code=3002 meeting is in progress and cannot be deleted"
            raise ZoomError(msg)

    env.zoom_client.hooks["end_meeting"] = end
    env.zoom_client.hooks["delete_meeting"] = refuse_delete_while_running

    await env.meeting_controller.cancel_meeting(booking=booking_at())
    await env.scheduler.tick(now=at(12, 55))

    assert not running[0]
    assert env.zoom_client.deleted == [555]
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CANCELLED
    assert env.zoom_db.rows[7].pending_cleanup == ()


def flaky_telegram(env: Env) -> AsyncMock:
    """Admin alerts go through the real NotificationController; the first Telegram send fails, the rest succeed."""
    bot = AsyncMock()
    bot.send_message.side_effect = [RuntimeError("Telegram unavailable"), None, None, None]
    real = NotificationController(
        db=AsyncMock(),
        bot=bot,
        settings=make_settings(admin_chat_ids=[1]),
        email_controller=AsyncMock(),
    )
    env.notifications.notify_admins.side_effect = real.notify_admins
    return bot


async def test_failed_admin_alert_is_retried(env: Env) -> None:
    bot = flaky_telegram(env)

    await env.scheduler._alert_once(room="booking-uid", key="zoom_close_alert", text="Close failed")  # noqa: SLF001
    await env.scheduler._alert_once(room="booking-uid", key="zoom_close_alert", text="Close failed")  # noqa: SLF001
    await env.scheduler._alert_once(room="booking-uid", key="zoom_close_alert", text="Close failed")  # noqa: SLF001

    assert bot.send_message.await_count == 2


async def test_undelivered_restored_alert_is_retried_on_next_tick(env: Env) -> None:
    bot = flaky_telegram(env)
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.repair_uids = ["booking-uid"]

    first = await env.scheduler.tick(now=at(10, 0))

    assert first["repaired"] == 1
    assert bot.send_message.await_count == 1
    # The row is published now: the repair listing does not return it again.
    env.zoom_db.repair_uids = []

    await env.scheduler.tick(now=at(10, 1))
    await env.scheduler.tick(now=at(10, 2))

    texts = [call.kwargs["text"] for call in bot.send_message.await_args_list]
    assert texts == [RESTORED, RESTORED]


async def test_repair_does_not_recreate_cancelled_booking_from_snapshot(env: Env) -> None:
    # The uid was accepted when the repair listing was taken; the cancellation finished before repair read it.
    env.bookings["booking-uid"] = booking_at(status="cancelled")
    env.zoom_db.repair_uids = ["booking-uid"]
    await env.meeting_controller.cancel_meeting(booking=booking_at())

    result = await env.scheduler.tick(now=at(11, 30))

    assert result["repaired"] == 0
    assert env.zoom_client.created == []
    assert env.shortener.created == []
    assert env.admin_alerts() == []


async def test_repair_rechecks_booking_status_under_the_lock(env: Env) -> None:
    accepted, cancelled = booking_at(), booking_at(status="cancelled")
    # Accepted when repair loads it, cancelled by the time the booking lock is taken.
    env.booking_db.get_booking.side_effect = [accepted, cancelled, cancelled]
    env.zoom_db.repair_uids = ["booking-uid"]

    await env.scheduler.tick(now=at(10, 0))

    assert env.zoom_client.created == []
    assert env.zoom_db.rows == {}


async def test_scheduler_preserves_manual_migration_exclusion(env: Env) -> None:
    booking = booking_at(at(15, 0), reassign_by_id=42)
    env.bookings[booking.uid] = booking
    await add_links(env, booking.uid)
    links_before = dict(env.shortener.links)

    report = await migrate_bookings(
        bookings=[booking],
        meeting_controller=env.meeting_controller,
        zoom_db=env.zoom_db,
        shortener=env.shortener,
        now=at(14, 0),
        apply=True,
    )
    assert report.manual == [booking.uid]
    # The real query joins Cal.com's Booking table and skips the manual row; the scheduler must hold even if not.
    env.zoom_db.repair_uids = [booking.uid]
    env.zoom_db.respect_rows_in_repair = False

    await env.scheduler.tick(now=at(14, 0))

    assert env.zoom_client.calls == []
    assert env.shortener.links == links_before
    assert env.zoom_db.rows[1].status == ZoomMeetingStatus.MANUAL
    assert env.admin_alerts() == []


@pytest.mark.parametrize(
    ("limits", "expected"),
    [
        ([ZoomLicenseLimitDTO(team_slug="zhivaya", limit=3)], None),
        ([ZoomLicenseLimitDTO(team_slug="zhivaya", limit=2)], None),
        ([], "ни у одного типа события"),
        ([ZoomLicenseLimitDTO(team_slug="zhivaya", limit=None)], "у команд zhivaya не задан"),
        (
            [ZoomLicenseLimitDTO(team_slug="zhivaya", limit=2), ZoomLicenseLimitDTO(team_slug="other", limit=2)],
            "сумма лимитов команд (4) больше числа хостов Zoom (3)",
        ),
    ],
)
def test_license_config_problem(limits: list[ZoomLicenseLimitDTO], expected: str | None) -> None:
    problem = license_config_problem(limits=limits, hosts=3)

    if expected is None:
        assert problem is None
        return
    assert problem is not None
    assert expected in problem


async def test_tick_alerts_about_license_config_once(env: Env) -> None:
    env.booking_db.get_zoom_license_limits.return_value = [ZoomLicenseLimitDTO(team_slug="zhivaya", limit=5)]

    first = await env.scheduler.tick(now=at(10, 0))
    await env.scheduler.tick(now=at(10, 1))

    assert first == {"warned": 0, "closed": 0, "cleaned": 0, "polled": 0, "collected": 0, "repaired": 0, **CLUB_ZEROS}
    alerts = env.admin_alerts()
    assert len(alerts) == 1
    assert "сумма лимитов команд (5) больше числа хостов Zoom (3)" in alerts[0]


async def test_tick_alerts_again_when_license_problem_changes(env: Env) -> None:
    env.booking_db.get_zoom_license_limits.return_value = [ZoomLicenseLimitDTO(team_slug="zhivaya", limit=5)]
    await env.scheduler.tick(now=at(10, 0))
    env.booking_db.get_zoom_license_limits.return_value = []

    await env.scheduler.tick(now=at(10, 1))

    assert len(env.admin_alerts()) == 2


async def test_tick_without_license_problem_does_not_alert(env: Env) -> None:
    await env.scheduler.tick(now=at(10, 0))

    env.notifications.notify_admins.assert_not_awaited()


async def test_failed_license_check_does_not_break_tick(env: Env) -> None:
    env.booking_db.get_zoom_license_limits.side_effect = RuntimeError("db down")

    assert await env.scheduler.tick(now=at(10, 0)) == {
        "warned": 0,
        "closed": 0,
        "cleaned": 0,
        "polled": 0,
        "collected": 0,
        "repaired": 0,
        **CLUB_ZEROS,
    }


async def mark_link_pending(env: Env, *roles: str) -> None:
    for role in roles:
        await env.scheduler.notification_state_controller.mark_notified(
            meeting_link_room(booking_uid="booking-uid", role=role),
            ttl_seconds=3600,
            key=MEETING_LINK_PENDING_KEY,
        )


async def test_repair_sends_link_to_participants_told_it_comes_later(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.repair_uids = ["booking-uid"]
    await mark_link_pending(env, "organizer", "client")

    await env.scheduler.tick(now=at(10, 0))

    organizer = env.notifications.notify_organizer.await_args.kwargs
    client = env.notifications.notify_client.await_args.kwargs
    assert organizer["trigger_event"] == TriggerEvent.MEETING_LINK_READY
    assert organizer["meeting_url"] == env.shortener.links["booking-uid"].short_url
    assert client["trigger_event"] == TriggerEvent.MEETING_LINK_READY
    assert client["meeting_url"] == env.shortener.links["client_booking-uid"].short_url


async def test_repair_sends_link_only_to_the_participant_without_it(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.repair_uids = ["booking-uid"]
    await mark_link_pending(env, "organizer")

    await env.scheduler.tick(now=at(10, 0))

    env.notifications.notify_organizer.assert_awaited_once()
    env.notifications.notify_client.assert_not_awaited()


async def test_late_link_is_sent_once(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.add(make_row(links_published_at=None))
    env.zoom_db.repair_uids = ["booking-uid"]
    await mark_link_pending(env, "client")

    await env.scheduler.tick(now=at(10, 0))
    # The row may be unpublished again, e.g. by a stale publish; the repair runs a second time.
    env.zoom_db.rows[7] = dataclasses.replace(env.zoom_db.rows[7], links_published_at=None)
    await env.scheduler.tick(now=at(10, 1))

    env.notifications.notify_client.assert_awaited_once()


async def test_failed_late_link_is_not_marked_sent(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.add(make_row(links_published_at=None))
    env.zoom_db.repair_uids = ["booking-uid"]
    await mark_link_pending(env, "client")
    env.notifications.notify_client.side_effect = [RuntimeError("down"), None]

    await env.scheduler.tick(now=at(10, 0))
    env.zoom_db.rows[7] = dataclasses.replace(env.zoom_db.rows[7], links_published_at=None)
    await env.scheduler.tick(now=at(10, 1))

    assert env.notifications.notify_client.await_count == 2


async def test_close_logs_closed(env: Env) -> None:
    env.zoom_db.add(make_row())

    await env.scheduler.tick(now=at(12, 55))

    entry = env.log_db.entries[-1]
    assert (entry.kind, entry.booking_uid, entry.zoom_meeting_id) == ("meeting_closed", "booking-uid", 555)


async def test_close_failure_logs_close_failed(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.failures["delete_meeting"] = ZoomError("zoom is down")

    await env.scheduler.tick(now=WINDOW_END + timedelta(minutes=2))

    kinds = [entry.kind for entry in env.log_db.entries]
    assert "close_failed" in kinds
    assert "meeting_closed" not in kinds
    assert next(entry for entry in env.log_db.entries if entry.kind == "close_failed").data == {
        "error": "zoom is down",
    }


async def test_tick_reports_polled_and_collected(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.zoom_client.metrics["555"] = {"uuid": "session-uuid"}
    env.zoom_client.connections["555"] = []
    env.zoom_client.qos["555"] = []

    result = await env.scheduler.tick(now=at(12, 10))

    assert list(result) == ["warned", "closed", "cleaned", "polled", "collected", "repaired", *CLUB_RESULT_KEYS]
    assert result["polled"] == 1
    assert result["collected"] == 0


async def test_failing_log_write_does_not_stop_closing(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.log_db.failing = True

    result = await env.scheduler.tick(now=at(12, 55))

    assert result["closed"] == 1
    assert env.zoom_db.rows[7].status == ZoomMeetingStatus.CLOSED
    assert env.log_db.entries == []


async def test_failing_dashboard_step_does_not_block_repair(env: Env) -> None:
    env.bookings["booking-uid"] = booking_at()
    env.zoom_db.repair_uids = ["booking-uid"]
    env.scheduler.dashboard = AsyncMock()
    env.scheduler.dashboard.run.side_effect = RuntimeError("dashboard is down")

    with capture_logs() as logs:
        result = await env.scheduler.tick(now=at(10, 0))

    assert result == {"warned": 0, "closed": 0, "cleaned": 0, "polled": 0, "collected": 0, "repaired": 1, **CLUB_ZEROS}
    failures = [log["event"] for log in logs if log["log_level"] == "error"]
    assert "Meeting scheduler step polled/collected failed" in failures


def session_event(kind: str, *, minute: int) -> MeetingLogEntryDTO:
    return MeetingLogEntryDTO(
        occurred_at=at(12, minute),
        source=MeetingLogSource.ZOOM_WEBHOOK,
        kind=kind,
        booking_uid="booking-uid",
        zoom_meeting_id=555,
        meeting_uuid="session-uuid",
    )


async def test_tick_warns_the_organizer_five_minutes_before_the_end_once(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.bookings["booking-uid"] = booking_at()
    env.log_db.entries.append(session_event("meeting_started", minute=0))

    early = await env.scheduler.tick(now=at(12, 48))
    first = await env.scheduler.tick(now=at(12, 49))
    second = await env.scheduler.tick(now=at(12, 50))

    assert (early["warned"], first["warned"], second["warned"]) == (0, 1, 0)
    (call,) = env.notifications.notify_organizer_telegram.await_args_list
    assert call.kwargs["trigger_event"] == TriggerEvent.MEETING_ENDING_SOON
    assert call.kwargs["user"] == env.bookings["booking-uid"].user
    # The log already says the meeting is running, Zoom is not asked.
    assert env.zoom_calls("is_meeting_running") == []


async def test_tick_asks_zoom_when_the_log_shows_no_running_session(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.bookings["booking-uid"] = booking_at()
    env.zoom_client.running_meetings.add(555)

    result = await env.scheduler.tick(now=at(12, 49))

    assert result["warned"] == 1
    assert env.zoom_calls("is_meeting_running") == [{"zoom_meeting_id": 555}]


async def test_tick_does_not_warn_about_a_meeting_nobody_holds(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.bookings["booking-uid"] = booking_at()
    env.log_db.entries.append(session_event("meeting_started", minute=0))
    env.log_db.entries.append(session_event("meeting_ended", minute=30))

    result = await env.scheduler.tick(now=at(12, 49))

    assert result["warned"] == 0
    env.notifications.notify_organizer_telegram.assert_not_awaited()


async def test_tick_warns_on_the_next_tick_once_the_meeting_starts(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.bookings["booking-uid"] = booking_at()

    idle = await env.scheduler.tick(now=at(12, 49))
    env.zoom_client.running_meetings.add(555)
    started = await env.scheduler.tick(now=at(12, 50))

    assert (idle["warned"], started["warned"]) == (0, 1)


async def test_tick_does_not_warn_when_zoom_cannot_tell(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.bookings["booking-uid"] = booking_at()
    env.zoom_client.failures["is_meeting_running"] = ZoomError("zoom is down")

    result = await env.scheduler.tick(now=at(12, 49))

    assert result["warned"] == 0
    env.notifications.notify_organizer_telegram.assert_not_awaited()


async def test_tick_does_not_warn_when_too_little_time_is_left(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.bookings["booking-uid"] = booking_at()
    env.zoom_client.running_meetings.add(555)

    result = await env.scheduler.tick(now=at(12, 52))

    assert result["warned"] == 0
    env.notifications.notify_organizer_telegram.assert_not_awaited()


async def test_tick_does_not_warn_about_a_cancelled_booking(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.bookings["booking-uid"] = booking_at(status="cancelled")
    env.zoom_client.running_meetings.add(555)

    result = await env.scheduler.tick(now=at(12, 49))

    assert result["warned"] == 0
    env.notifications.notify_organizer_telegram.assert_not_awaited()


async def test_tick_reports_club_counters(env: Env) -> None:
    counts = {"club_windows": 1, "club_warned": 2, "club_transferred": 3, "club_locked": 4, "club_unlocked": 5}
    env.club_access.run.return_value = counts

    result = await env.scheduler.tick(now=at(10, 0))

    assert counts.keys() == set(CLUB_RESULT_KEYS)
    assert {key: result[key] for key in CLUB_RESULT_KEYS} == counts
    env.club_access.run.assert_awaited_once_with(now=at(10, 0))


async def test_club_step_runs_last(env: Env) -> None:
    order: list[str] = []
    env.booking_db.get_zoom_license_limits.side_effect = lambda: order.append("license") or []
    env.club_access.run.side_effect = lambda **_: order.append("club") or dict.fromkeys(CLUB_RESULT_KEYS, 0)

    await env.scheduler.tick(now=at(10, 0))

    assert order == ["license", "club"]


async def test_failing_club_step_does_not_block_other_steps(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.club_access.run.side_effect = RuntimeError("club is down")

    result = await env.scheduler.tick(now=at(12, 55))

    assert result["closed"] == 1
    assert {key: result[key] for key in CLUB_RESULT_KEYS} == CLUB_ZEROS


async def test_a_failing_club_step_is_logged_with_the_exception_type_only(env: Env) -> None:
    env.club_access.run.side_effect = RuntimeError("secret@example.test refused")

    with capture_logs() as logs:
        await env.scheduler.tick(now=at(10, 0))

    [failure] = [log for log in logs if "club" in log["event"] and log["log_level"] == "error"]
    assert "RuntimeError" in failure["event"]
    assert "exc_info" not in failure
    assert "secret@example.test" not in repr(logs)


async def test_a_failed_license_check_still_runs_the_club_step(env: Env) -> None:
    env.booking_db.get_zoom_license_limits.side_effect = RuntimeError("license check is down")

    await env.scheduler.tick(now=at(10, 0))

    env.club_access.run.assert_awaited_once_with(now=at(10, 0))


async def test_failing_repair_step_does_not_block_club(env: Env) -> None:
    env.zoom_db.get_booking_uids_needing_repair = AsyncMock(side_effect=RuntimeError("db is down"))
    env.club_access.run.return_value = {**CLUB_ZEROS, "club_windows": 2}

    result = await env.scheduler.tick(now=at(10, 0))

    assert result["repaired"] == 0
    assert result["club_windows"] == 2


async def test_cancellation_in_club_step_is_not_swallowed(env: Env) -> None:
    env.club_access.run.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await env.scheduler.tick(now=at(10, 0))


async def test_tick_result_has_counters_only(env: Env) -> None:
    result = await env.scheduler.tick(now=at(10, 0))

    assert all(isinstance(value, int) for value in result.values())
