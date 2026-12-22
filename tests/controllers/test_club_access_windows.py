import itertools
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from app.controllers.club_access import CLUB_RESULT_KEYS, ClubAccessController, PlannedLock, PlannedTransfer
from app.controllers.club_transfer import ClubTransferCompleter
from app.dtos import (
    ClubAccessDTO,
    ClubBookingStateDTO,
    ClubSnapshotDTO,
    ClubUserDTO,
    ClubUserStateDTO,
    ReassignOutcomeDTO,
)
from app.interfaces.club_access import ClubAccessError
from tests.factories import make_booking, make_settings
from tests.fakes import (
    FakeBookingDb,
    FakeBookingReassignClient,
    FakeCache,
    FakeClubAccessClient,
    FakeClubAccessStateDb,
    FakeMeetingController,
    FakeNotificationController,
)


NOW = datetime(2027, 1, 14, 12, tzinfo=UTC)
ZEROS = dict.fromkeys(CLUB_RESULT_KEYS, 0)
ADMIN_CHAT = 100
LOCK_KEY = "club:access_step"


def uid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


def make_user(number: int, **overrides: Any) -> ClubUserDTO:
    values: dict[str, Any] = {
        "id": number,
        "uuid": uid(number),
        "name": f"Psychologist {number}",
        "email": f"u{number}@example.test",
        "time_zone": "Europe/Moscow",
        "telegram_chat_id": number * 10,
        "locked": False,
        "locked_by_admin": False,
        "locked_by_club": False,
        "club_unpaid_from": None,
        "club_freeze_start": None,
        "club_freeze_end": None,
    }
    values.update(overrides)
    return ClubUserDTO(**values)


def make_access(number: int, **overrides: Any) -> ClubAccessDTO:
    values: dict[str, Any] = {
        "booking_user_uuid": uid(number),
        "unpaid_from": NOW + timedelta(days=3),
        "grace_until": None,
        "freeze_starts_at": NOW + timedelta(days=10),
        "freeze_ends_at": NOW + timedelta(days=20),
        "state_version": "v1",
    }
    values.update(overrides)
    return ClubAccessDTO(**values)


def windows_of(access: ClubAccessDTO) -> tuple[datetime | None, datetime | None, datetime | None]:
    return access.unpaid_from, access.freeze_starts_at, access.freeze_ends_at


def user_windows(user: ClubUserDTO) -> tuple[datetime | None, datetime | None, datetime | None]:
    return user.club_unpaid_from, user.club_freeze_start, user.club_freeze_end


def planned_due(number: int) -> PlannedTransfer:
    return PlannedTransfer(kind="due", user=make_user(1), booking=make_booking(uid=f"due-{number}"))


def planned_lock(number: int, kind: str = "lock") -> PlannedLock:
    return PlannedLock(
        kind=kind,  # type: ignore[arg-type]
        user=make_user(number),
        access=make_access(number),
        state=ClubUserStateDTO(
            booking_user_uuid=uid(number),
            user_id=number,
            state_version="v0",
            locked_by_us=kind == "unlock",
            updated_at=NOW,
        ),
    )


class Env:
    def __init__(self, **settings: Any) -> None:
        values: dict[str, Any] = {
            "club_access_enabled": True,
            "club_access_dry_run": False,
            "club_access_windows_enabled": True,
            "admin_chat_ids": [ADMIN_CHAT],
            "booking_service_user_id": 900,
            "booking_service_url": "https://booking.test",
            "booking_service_token": "svc-secret",
        }
        values.update(settings)
        self.settings = make_settings(**values)
        self.club = FakeClubAccessClient()
        self.booking_db = FakeBookingDb()
        self.state_db = FakeClubAccessStateDb()
        self.cache = FakeCache()
        self.notifications = FakeNotificationController()
        self.reassign = FakeBookingReassignClient()
        self.reassign.answer_unscripted_complete(
            ReassignOutcomeDTO(outcome="reassigned", to_user_uuid="unscripted", assignment_version=0),
        )
        self.meeting = FakeMeetingController()
        self.booking_controller = AsyncMock()
        self.current = NOW
        self.drift = timedelta(0)  # how far the controller's own clock runs ahead of the tick's `now`
        self.completer = ClubTransferCompleter(
            state_db=self.state_db,
            booking_db=self.booking_db,
            meeting_controller=self.meeting,  # type: ignore[arg-type]
            notification_controller=self.notifications,
            reassign_client=self.reassign,
            cache=self.cache,
            settings=self.settings,
            clock=lambda: self.current,
        )
        self.attempt_numbers = itertools.count(1)
        self.controller = ClubAccessController(
            club_client=self.club,
            booking_db=self.booking_db,
            state_db=self.state_db,
            notification_controller=self.notifications,
            cache=self.cache,
            settings=self.settings,
            reassign_client=self.reassign,
            transfer_completer=self.completer,
            booking_controller=self.booking_controller,
            uuid_factory=lambda: f"k{next(self.attempt_numbers)}",
            clock=lambda: self.current + self.drift,
        )
        self.window_writes: list[int] = []
        self.lock_writes: list[tuple[int, bool]] = []
        self._record_writes()

    def _record_writes(self) -> None:
        set_windows = self.booking_db.set_club_windows
        set_lock = self.booking_db.set_locked_by_club

        async def recorded_windows(**kwargs: Any) -> None:
            self.window_writes.append(kwargs["user_id"])
            await set_windows(**kwargs)

        async def recorded_lock(**kwargs: Any) -> None:
            self.lock_writes.append((kwargs["user_id"], kwargs["value"]))
            await set_lock(**kwargs)

        self.booking_db.set_club_windows = recorded_windows  # type: ignore[method-assign]
        self.booking_db.set_locked_by_club = recorded_lock  # type: ignore[method-assign]

    def add_user(self, number: int, **overrides: Any) -> ClubUserDTO:
        return self.booking_db.add_user(make_user(number, **overrides))

    def snapshot(self, *items: ClubAccessDTO, generated_at: datetime = NOW) -> None:
        self.club.set_snapshot(ClubSnapshotDTO(generated_at=generated_at, items=list(items)))

    async def add_state(self, number: int, *, locked_by_us: bool = False) -> None:
        await self.state_db.upsert_user(
            state=ClubUserStateDTO(
                booking_user_uuid=uid(number),
                user_id=number,
                state_version="v0",
                locked_by_us=locked_by_us,
                updated_at=NOW - timedelta(days=1),
            ),
        )

    async def add_open_booking(self, number: int, booking_uid: str = "b1") -> None:
        await self.state_db.insert_booking_state(
            state=ClubBookingStateDTO(
                booking_uid=booking_uid,
                booking_user_uuid=uid(number),
                decision="keep",
                first_message_at=NOW - timedelta(hours=5),
                message_delivered=True,
                admin_alerts=("late",),  # its alert was delivered: the fixture owes the admins nothing
            ),
        )

    def seams(self) -> dict[str, AsyncMock]:
        mocks = {
            name: AsyncMock(return_value={})
            for name in ("_recover_transfers", "_warn_and_transfer", "_handle_switch_off", "_apply_locks")
        }
        for name, mock in mocks.items():
            setattr(self.controller, name, mock)
        return mocks

    def alerts(self) -> list[str]:
        return [message.text for message in self.notifications.sent]

    def user(self, number: int) -> ClubUserDTO:
        return self.booking_db.users[number]

    async def run(self, now: datetime = NOW) -> dict[str, int]:
        self.current = now
        return await self.controller.run(now=now)


@pytest.fixture
def env() -> Env:
    return Env()


async def test_disabled_step_does_nothing() -> None:
    env = Env(club_access_enabled=False)
    seams = env.seams()
    env.add_user(1)
    env.snapshot(make_access(1))

    assert await env.run() == ZEROS

    assert env.club.snapshot_calls == 0
    assert env.window_writes == []
    assert env.cache.acquired == []
    assert all(not mock.await_count for mock in seams.values())


async def test_windows_are_written_exactly_as_the_club_gave_them(env: Env) -> None:
    env.add_user(1)
    access = make_access(1, grace_until=NOW + timedelta(days=5))
    env.snapshot(access)

    result = await env.run()

    assert result == {**ZEROS, "club_windows": 1}
    assert user_windows(env.user(1)) == windows_of(access)


async def test_windows_are_cleared_when_the_club_has_none(env: Env) -> None:
    env.add_user(1, club_unpaid_from=NOW, club_freeze_start=NOW, club_freeze_end=NOW + timedelta(days=1))
    env.snapshot(make_access(1, unpaid_from=None, freeze_starts_at=None, freeze_ends_at=None))

    assert (await env.run())["club_windows"] == 1
    assert user_windows(env.user(1)) == (None, None, None)


async def test_unchanged_windows_are_not_rewritten(env: Env) -> None:
    access = make_access(1)
    moscow = datetime.fromisoformat("2027-01-14T15:00:00+03:00")
    env.add_user(
        1,
        club_unpaid_from=access.unpaid_from.astimezone(moscow.tzinfo),
        club_freeze_start=access.freeze_starts_at,
        club_freeze_end=access.freeze_ends_at,
    )
    env.add_user(2, club_unpaid_from=None)
    env.snapshot(access, make_access(2, unpaid_from=None, freeze_starts_at=None, freeze_ends_at=None))

    assert await env.run() == ZEROS
    assert env.window_writes == []


async def test_a_fresh_snapshot_is_remembered(env: Env) -> None:
    env.snapshot()

    await env.run()

    assert await env.cache.get("club:last_fresh_snapshot") == NOW.isoformat()


async def test_club_error_changes_nothing(env: Env) -> None:
    env.add_user(1)
    env.club.set_snapshot(ClubAccessError("down"))

    assert await env.run() == ZEROS

    assert env.window_writes == []
    assert env.alerts() == []


async def test_old_snapshot_with_http_200_changes_nothing_and_alerts_once(env: Env) -> None:
    env.add_user(1)
    env.snapshot(make_access(1), generated_at=NOW - timedelta(minutes=31))

    assert await env.run() == ZEROS
    assert await env.run(NOW + timedelta(minutes=1)) == ZEROS

    assert env.window_writes == []
    assert len(env.alerts()) == 1
    assert "Данные о статусах подписок не обновлены" in env.alerts()[0]
    assert env.notifications.sent[0].chat_id == ADMIN_CHAT


async def test_stale_alert_comes_again_after_a_fresh_snapshot(env: Env) -> None:
    env.snapshot(generated_at=NOW - timedelta(minutes=31))
    await env.run()
    env.snapshot(generated_at=NOW + timedelta(minutes=1))
    await env.run(NOW + timedelta(minutes=1))
    env.snapshot(generated_at=NOW + timedelta(minutes=2) - timedelta(minutes=31))

    await env.run(NOW + timedelta(minutes=2))

    assert len(env.alerts()) == 2


async def test_timeouts_longer_than_threshold_alert_once(env: Env) -> None:
    env.snapshot()
    await env.run()
    env.club.set_snapshot(ClubAccessError("timeout"))

    await env.run(NOW + timedelta(minutes=10))
    assert env.alerts() == []
    await env.run(NOW + timedelta(minutes=31))
    await env.run(NOW + timedelta(minutes=32))

    assert len(env.alerts()) == 1


async def test_never_fresh_club_does_not_alert_before_the_threshold(env: Env) -> None:
    env.club.set_snapshot(ClubAccessError("down"))

    await env.run()
    await env.run(NOW + timedelta(minutes=29))
    assert env.alerts() == []
    await env.run(NOW + timedelta(minutes=31))
    await env.run(NOW + timedelta(minutes=32))

    assert len(env.alerts()) == 1


async def test_user_missing_from_snapshot_is_cleaned_only_after_404(env: Env) -> None:
    env.add_user(
        2,
        locked=True,
        locked_by_club=True,
        club_unpaid_from=NOW,
        club_freeze_start=NOW,
        club_freeze_end=NOW + timedelta(days=1),
    )
    await env.add_state(2, locked_by_us=True)
    await env.add_open_booking(2)
    env.snapshot()
    env.club.set_check(uid(2), None)

    result = await env.run()

    assert result == {**ZEROS, "club_unlocked": 1}
    assert env.club.check_calls == [uid(2)]
    assert user_windows(env.user(2)) == (None, None, None)
    assert env.user(2).locked_by_club is False
    assert env.state_db.user_rows == {}
    closed = env.state_db.booking_rows[("b1", uid(2))]
    assert (closed.closed_reason, closed.closed_at) == ("unlinked", NOW)


async def test_user_missing_from_snapshot_but_known_to_the_club_is_a_normal_item(env: Env) -> None:
    env.add_user(2)
    await env.add_state(2)
    behind = make_access(2)
    env.snapshot()
    env.club.set_check(uid(2), behind)

    result = await env.run()

    assert result == {**ZEROS, "club_windows": 1}
    assert user_windows(env.user(2)) == windows_of(behind)
    assert list(env.state_db.user_rows) == [uid(2)]


async def test_failed_point_check_leaves_user_untouched(env: Env) -> None:
    env.add_user(2, locked_by_club=True, locked=True, club_unpaid_from=NOW)
    await env.add_state(2, locked_by_us=True)
    env.snapshot()
    env.club.set_check(uid(2), ClubAccessError("down"))

    assert await env.run() == ZEROS

    assert env.user(2).club_unpaid_from == NOW
    assert env.user(2).locked_by_club is True
    assert list(env.state_db.user_rows) == [uid(2)]
    assert env.window_writes == []
    assert env.lock_writes == []


async def test_admin_lock_survives_unlinking(env: Env) -> None:
    env.add_user(2, locked_by_admin=True, locked_by_club=True, club_unpaid_from=NOW)
    await env.add_state(2, locked_by_us=True)
    env.snapshot()
    env.club.set_check(uid(2), None)

    await env.run()

    assert env.lock_writes == [(2, False)]
    assert env.user(2).locked is True
    assert env.user(2).locked_by_admin is True
    assert env.user(2).locked_by_club is False


async def test_unlinking_does_not_touch_a_lock_the_bot_did_not_set(env: Env) -> None:
    env.add_user(2, locked_by_club=True, locked=True)
    await env.add_state(2, locked_by_us=False)
    env.snapshot()
    env.club.set_check(uid(2), None)

    await env.run()

    assert env.lock_writes == []
    assert env.state_db.user_rows == {}


async def test_cleanup_stops_for_a_user_when_a_step_raises_and_is_retried_next_tick(env: Env) -> None:
    env.add_user(2, locked_by_club=True, locked=True, club_unpaid_from=NOW)
    env.add_user(3, club_unpaid_from=NOW)
    await env.add_state(2, locked_by_us=True)
    await env.add_state(3)
    await env.add_open_booking(2)
    env.snapshot()
    env.club.set_check(uid(2), None)
    env.club.set_check(uid(3), None)
    set_lock = env.booking_db.set_locked_by_club
    failures = [RuntimeError("db down")]

    async def flaky_lock(**kwargs: Any) -> None:
        if failures:
            raise failures.pop()
        await set_lock(**kwargs)

    env.booking_db.set_locked_by_club = flaky_lock  # type: ignore[method-assign]

    with capture_logs() as logs:
        assert await env.run() == ZEROS

    assert list(env.state_db.user_rows) == [uid(2)]
    assert env.state_db.booking_rows[("b1", uid(2))].closed_at is None
    assert env.user(3).club_unpaid_from is None
    assert any(uid(2) in log["event"] and "RuntimeError" in log["event"] for log in logs)
    assert not any("db down" in str(log) for log in logs)

    await env.run(NOW + timedelta(minutes=1))

    assert env.state_db.user_rows == {}
    assert env.user(2).locked_by_club is False
    assert env.state_db.booking_rows[("b1", uid(2))].closed_reason == "unlinked"


async def test_change_limit_stops_the_whole_batch_before_the_first_write(env: Env) -> None:
    for number in range(1, 12):
        env.add_user(number)
    env.add_user(50, club_unpaid_from=NOW)
    await env.add_state(50)
    env.snapshot(*(make_access(number) for number in range(1, 12)))
    env.club.set_check(uid(50), None)

    assert await env.run() == ZEROS
    assert await env.run(NOW + timedelta(minutes=1)) == ZEROS

    assert env.window_writes == []
    assert env.user(50).club_unpaid_from == NOW
    assert list(env.state_db.user_rows) == [uid(50)]
    assert len(env.alerts()) == 1
    assert "count=12" in env.alerts()[0]
    assert "limit=10" in env.alerts()[0]


async def test_change_limit_alert_resets_on_the_first_tick_within_the_limit(env: Env) -> None:
    for number in range(1, 12):
        env.add_user(number)
    env.snapshot(*(make_access(number) for number in range(1, 12)))
    await env.run()
    env.snapshot(*(make_access(number) for number in range(1, 4)))

    assert (await env.run(NOW + timedelta(minutes=1)))["club_windows"] == 3
    env.snapshot(*(make_access(number, unpaid_from=NOW + timedelta(days=9)) for number in range(1, 12)))
    assert await env.run(NOW + timedelta(minutes=2)) == ZEROS

    assert len(env.alerts()) == 2
    assert env.window_writes == [1, 2, 3]


async def test_exactly_the_limit_is_allowed(env: Env) -> None:
    for number in range(1, 11):
        env.add_user(number)
    env.snapshot(*(make_access(number) for number in range(1, 11)))

    assert (await env.run())["club_windows"] == 10
    assert env.alerts() == []


async def test_dry_run_logs_and_writes_nothing() -> None:
    env = Env(club_access_dry_run=True)
    env.seams()
    env.add_user(1)
    env.add_user(2, locked_by_club=True, locked=True, club_unpaid_from=NOW)
    await env.add_state(2, locked_by_us=True)
    await env.add_open_booking(2)
    env.snapshot(make_access(1))
    env.club.set_check(uid(2), None)
    # The real recovery: nothing is in flight, so it calls nothing.
    del env.controller._recover_transfers  # noqa: SLF001
    users_before = dict(env.booking_db.users)
    rows_before = dict(env.state_db.user_rows)
    bookings_before = dict(env.state_db.booking_rows)
    transfers_before = dict(env.state_db.transfers)
    pending_before = dict(env.state_db.pending)

    with capture_logs() as logs:
        result = await env.run()

    assert result == {**ZEROS, "club_windows": 1, "club_unlocked": 1}
    assert env.reassign.calls == []
    assert env.meeting.calls == []
    env.booking_controller.handle_reassigned_for_current.assert_not_awaited()
    assert env.state_db.transfers == transfers_before
    assert env.state_db.pending == pending_before
    assert env.booking_db.users == users_before
    assert env.state_db.user_rows == rows_before
    assert env.state_db.booking_rows == bookings_before
    assert env.window_writes == []
    assert env.lock_writes == []
    assert env.notifications.sent == []
    assert env.cache.store == {}
    events = [log["event"] for log in logs if log["event"].startswith("Club access dry run:")]
    assert any("write_windows" in event and uid(1) in event for event in events)
    assert any("cleanup" in event and uid(2) in event for event in events)
    assert any("create_state_row" in event and uid(1) in event for event in events)
    assert not any("would_ask_result" in event or "would_complete" in event for event in events)


async def test_dry_run_does_not_alert_or_remember_anything() -> None:
    env = Env(club_access_dry_run=True)
    env.club.set_snapshot(ClubAccessError("down"))
    stale = Env(club_access_dry_run=True)
    stale.snapshot(generated_at=NOW - timedelta(hours=2))
    over = Env(club_access_dry_run=True, club_access_max_changes_per_tick=1)
    for number in (1, 2):
        over.add_user(number)
    over.snapshot(make_access(1), make_access(2))

    with capture_logs() as logs:
        for scenario in (env, stale, over):
            assert await scenario.run() == ZEROS
            await scenario.run(NOW + timedelta(hours=1))

    for scenario in (env, stale, over):
        assert scenario.notifications.sent == []
        assert scenario.cache.store == {}
        assert scenario.window_writes == []
    assert any("Club access dry run: alert" in log["event"] for log in logs)


async def test_transfers_enabled_without_windows_starts_no_transfers_and_logs_a_config_error() -> None:
    env = Env(club_access_windows_enabled=False, club_access_transfers_enabled=True)
    seams = env.seams()
    env.add_user(1)
    env.snapshot(make_access(1))

    with capture_logs() as logs:
        await env.run()

    assert seams["_warn_and_transfer"].await_count == 0
    assert seams["_handle_switch_off"].await_count == 0  # a configuration error pauses transfers, it closes nothing
    assert env.window_writes == []
    assert [log["log_level"] for log in logs if "configuration" in log["event"].lower()] == ["error"]


async def test_second_run_while_locked_returns_zeros(env: Env) -> None:
    env.add_user(1)
    env.snapshot(make_access(1))
    assert await env.cache.acquire_lock(key=LOCK_KEY, ttl_seconds=120) is not None

    assert await env.run() == ZEROS

    assert env.club.snapshot_calls == 0
    assert env.window_writes == []
    assert LOCK_KEY in env.cache.store


async def test_lock_is_taken_for_120_seconds_and_released(env: Env) -> None:
    env.snapshot()
    ttl_seen: list[float] = []
    original = env.cache.acquire_lock

    async def spy(*, key: str, ttl_seconds: int) -> str | None:
        ttl_seen.append(ttl_seconds)
        return await original(key=key, ttl_seconds=ttl_seconds)

    env.cache.acquire_lock = spy  # type: ignore[method-assign]

    await env.run()

    assert ttl_seen == [120]
    assert env.cache.released == [LOCK_KEY]


async def test_user_without_link_is_never_read_or_written(env: Env) -> None:
    env.add_user(1)
    env.add_user(9, club_unpaid_from=NOW)
    env.snapshot(make_access(1))

    await env.run()

    assert all(uid(9) not in call for call in env.booking_db.get_club_users_calls)
    assert env.window_writes == [1]
    assert env.user(9).club_unpaid_from == NOW


async def test_snapshot_item_without_booking_user_is_ignored(env: Env) -> None:
    env.snapshot(make_access(7))

    with capture_logs() as logs:
        assert await env.run() == ZEROS

    assert any(log["log_level"] == "debug" and uid(7) in log["event"] for log in logs)


async def test_uuid_is_matched_case_insensitively(env: Env) -> None:
    env.add_user(1, uuid=uid(1).upper())
    env.snapshot(make_access(1))

    assert (await env.run())["club_windows"] == 1
    assert env.window_writes == [1]


async def test_service_user_is_never_touched() -> None:
    env = Env(booking_service_user_id=7)
    env.add_user(7, club_unpaid_from=NOW)
    env.add_user(8, club_unpaid_from=NOW)
    await env.add_state(8)
    env.add_user(1)
    env.snapshot(make_access(7), make_access(1))
    env.club.set_check(uid(8), None)
    await env.state_db.upsert_user(
        state=ClubUserStateDTO(
            booking_user_uuid=uid(7),
            user_id=7,
            state_version="v0",
            locked_by_us=False,
            updated_at=NOW,
        ),
    )
    seams = env.seams()

    await env.run()

    assert env.window_writes == [1, 8]  # 8 is the cleanup of the unlinked user
    assert env.user(7).club_unpaid_from == NOW
    assert uid(7) not in env.club.check_calls
    assert uid(7) in env.state_db.user_rows
    plan = seams["_handle_switch_off"].await_args.kwargs["plan"]
    assert list(plan.items) == [uid(1)]
    assert uid(7) not in plan.users


async def test_failed_window_write_for_one_user_goes_on_and_marks_the_windows_incomplete() -> None:
    env = Env(club_access_transfers_enabled=True)
    seams = env.seams()
    for number in (1, 2, 3):
        env.add_user(number)
    env.snapshot(*(make_access(number) for number in (1, 2, 3)))
    set_windows = env.booking_db.set_club_windows

    async def flaky(**kwargs: Any) -> None:
        if kwargs["user_id"] == 2:
            msg = "db down"
            raise RuntimeError(msg)
        await set_windows(**kwargs)

    env.booking_db.set_club_windows = flaky  # type: ignore[method-assign]

    result = await env.run()

    assert result["club_windows"] == 2
    assert env.user(1).club_unpaid_from is not None
    assert env.user(2).club_unpaid_from is None
    assert env.user(3).club_unpaid_from is not None
    assert seams["_warn_and_transfer"].await_args.kwargs["windows_incomplete"] is True


async def test_an_unexpected_exception_does_not_escape_and_releases_the_lock(env: Env) -> None:
    env.add_user(1)
    env.snapshot(make_access(1))
    env.booking_db.get_club_users = AsyncMock(side_effect=RuntimeError("secret@example.test"))  # type: ignore[method-assign]

    with capture_logs() as logs:
        assert await env.run() == ZEROS

    assert env.cache.released == [LOCK_KEY]
    assert any("RuntimeError" in log["event"] for log in logs)
    assert not any("secret@example.test" in str(log) for log in logs)


async def test_an_exception_after_some_work_returns_the_counts_reached(env: Env) -> None:
    seams = env.seams()
    seams["_apply_locks"].side_effect = RuntimeError("boom")
    env.settings.club_access_locks_enabled = True
    env.add_user(1)
    env.snapshot(make_access(1))

    assert await env.run() == {**ZEROS, "club_windows": 1}
    assert env.cache.released == [LOCK_KEY]


async def test_a_failed_alert_delivery_is_retried_on_the_next_tick(env: Env) -> None:
    env.snapshot(generated_at=NOW - timedelta(hours=1))
    env.notifications.script_send_to_chat("failed")

    await env.run()
    assert "club:alert:stale_snapshot" not in env.cache.store
    await env.run(NOW + timedelta(minutes=1))
    await env.run(NOW + timedelta(minutes=2))

    assert len(env.alerts()) == 2


async def test_an_alert_delivery_that_raises_never_escapes_run(env: Env) -> None:
    env.snapshot(generated_at=NOW - timedelta(hours=1))
    env.notifications.script_send_to_chat(RuntimeError("telegram down"))

    assert await env.run() == ZEROS

    assert "club:alert:stale_snapshot" not in env.cache.store
    assert env.cache.released == [LOCK_KEY]


async def test_without_admin_chats_the_alert_is_retried(env: Env) -> None:
    env.settings.admin_chat_ids = []
    env.snapshot(generated_at=NOW - timedelta(hours=1))

    await env.run()

    assert env.alerts() == []
    assert "club:alert:stale_snapshot" not in env.cache.store


async def test_alert_reaches_every_admin_chat_and_counts_one_delivery_as_enough(env: Env) -> None:
    env.settings.admin_chat_ids = [1, 2]
    env.snapshot(generated_at=NOW - timedelta(hours=1))
    env.notifications.script_send_to_chat("failed", "delivered")

    await env.run()
    await env.run(NOW + timedelta(minutes=1))

    assert [message.chat_id for message in env.notifications.sent] == [1, 2]


async def test_transfers_enabled_runs_warn_and_transfer_and_not_switch_off() -> None:
    env = Env(club_access_transfers_enabled=True)
    seams = env.seams()
    env.add_user(1)
    access = make_access(1)
    env.snapshot(access)

    await env.run()

    seams["_warn_and_transfer"].assert_awaited_once()
    seams["_handle_switch_off"].assert_not_awaited()
    kwargs = seams["_warn_and_transfer"].await_args.kwargs
    assert kwargs["mode"] == "live"
    assert kwargs["now"] == NOW
    assert kwargs["plan"].items == {uid(1): access}
    assert [user.id for user in kwargs["plan"].users.values()] == [1]
    assert kwargs["windows_incomplete"] is False


async def test_transfers_disabled_runs_switch_off_handling_and_not_warn_and_transfer(env: Env) -> None:
    seams = env.seams()
    env.add_user(1)
    env.snapshot(make_access(1))

    await env.run()

    seams["_handle_switch_off"].assert_awaited_once()
    seams["_warn_and_transfer"].assert_not_awaited()
    assert seams["_handle_switch_off"].await_args.kwargs["mode"] == "live"


async def test_transfers_switched_off_with_promised_transfers_runs_switch_off_handling(env: Env) -> None:
    env.add_user(1)
    await env.add_state(1)
    await env.state_db.insert_booking_state(
        state=ClubBookingStateDTO(
            booking_uid="b1",
            booking_user_uuid=uid(1),
            decision="transfer",
            transfer_not_before=NOW + timedelta(hours=5),
            first_message_at=NOW - timedelta(hours=1),
            message_delivered=True,
        ),
    )
    await env.add_open_booking(1, "b2")  # a keep row stays as it is
    for booking_uid in ("b1", "b2"):  # both consultations are still the psychologist's
        env.booking_db.bookings.append(
            make_booking(
                uid=booking_uid,
                user_id=1,
                start_time=NOW + timedelta(hours=40),
                end_time=NOW + timedelta(hours=41),
            ),
        )
    env.snapshot(make_access(1))

    await env.run()
    await env.run()

    promised = env.state_db.booking_rows[("b1", uid(1))]
    assert (promised.closed_reason, promised.closed_at) == ("switch_off", NOW)
    assert env.state_db.booking_rows[("b2", uid(1))].closed_at is None
    admin_texts = [message.text for message in env.notifications.sent if message.chat_id == ADMIN_CHAT]
    assert len(admin_texts) == 1
    assert "b1" in admin_texts[0]
    assert len(env.alerts()) == 2  # and the psychologist was told the consultation stays
    assert env.reassign.calls == []


async def test_locks_are_applied_when_enabled_and_live_but_not_in_dry_mode_with_locks_off() -> None:
    off = Env()
    off_seams = off.seams()
    dry_off = Env(club_access_dry_run=True)
    dry_off_seams = dry_off.seams()
    on = Env(club_access_locks_enabled=True)
    on_seams = on.seams()
    for scenario in (off, dry_off, on):
        scenario.add_user(1)
        scenario.snapshot(make_access(1))
        await scenario.run()

    dry_off_seams["_apply_locks"].assert_not_awaited()
    # Live with the switch off still runs it: the unlocks are the safe direction, and it plans no new lock.
    off_seams["_apply_locks"].assert_awaited_once()
    assert off_seams["_apply_locks"].await_args.kwargs["plan"].locks == []
    on_seams["_apply_locks"].assert_awaited_once()
    assert on_seams["_apply_locks"].await_args.kwargs["mode"] == "live"


async def test_seam_counts_are_added_to_the_result() -> None:
    env = Env(club_access_transfers_enabled=True, club_access_locks_enabled=True)
    seams = env.seams()
    seams["_recover_transfers"].return_value = {"club_transferred": 1}
    seams["_warn_and_transfer"].return_value = {"club_warned": 2, "club_transferred": 1}
    seams["_apply_locks"].return_value = {"club_locked": 3, "club_unlocked": 4}
    env.snapshot()

    assert await env.run() == {
        "club_windows": 0,
        "club_warned": 2,
        "club_transferred": 2,
        "club_locked": 3,
        "club_unlocked": 4,
    }


async def test_nothing_is_awaited_when_the_step_is_off() -> None:
    env = Env(club_access_enabled=False, club_access_transfers_enabled=True, club_access_locks_enabled=True)
    seams = env.seams()
    env.snapshot()

    await env.run()

    assert all(not mock.await_count for mock in seams.values())


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"club_access_windows_enabled": False},
        {"club_access_transfers_enabled": True},
    ],
)
async def test_recovery_runs_in_live_regardless_of_the_switches(settings: dict[str, Any]) -> None:
    env = Env(**settings)
    seams = env.seams()
    env.snapshot()

    await env.run()

    seams["_recover_transfers"].assert_awaited_once()
    assert seams["_recover_transfers"].await_args.kwargs == {"mode": "live", "now": NOW}


@pytest.mark.parametrize("failure", ["error", "stale"])
async def test_recovery_runs_in_live_even_when_the_snapshot_failed_but_nothing_else_does(failure: str) -> None:
    env = Env(club_access_transfers_enabled=True, club_access_locks_enabled=True)
    seams = env.seams()
    env.add_user(1)
    if failure == "error":
        env.club.set_snapshot(ClubAccessError("down"))
    else:
        env.snapshot(make_access(1), generated_at=NOW - timedelta(hours=2))

    assert await env.run() == ZEROS

    seams["_recover_transfers"].assert_awaited_once()
    for name in ("_warn_and_transfer", "_handle_switch_off", "_apply_locks"):
        seams[name].assert_not_awaited()
    assert env.window_writes == []


async def test_recovery_is_awaited_with_the_dry_mode_in_dry_run() -> None:
    env = Env(club_access_dry_run=True)
    seams = env.seams()
    env.snapshot()

    await env.run()

    assert seams["_recover_transfers"].await_args.kwargs["mode"] == "dry"


async def test_the_dry_mode_reaches_the_later_seams() -> None:
    env = Env(club_access_dry_run=True, club_access_locks_enabled=True)
    seams = env.seams()
    env.snapshot()

    await env.run()

    assert seams["_handle_switch_off"].await_args.kwargs["mode"] == "dry"
    assert seams["_apply_locks"].await_args.kwargs["mode"] == "dry"


async def test_seams_do_nothing_by_default(env: Env) -> None:
    env.add_user(1)
    env.snapshot(make_access(1))

    assert await env.run() == {**ZEROS, "club_windows": 1}


# Fix round 1.

MICRO = datetime(2027, 1, 20, 10, 0, 0, 123456, tzinfo=UTC)
MILLI = datetime(2027, 1, 20, 10, 0, 0, 123000, tzinfo=UTC)


async def test_club_instants_are_truncated_to_milliseconds_when_written(env: Env) -> None:
    env.add_user(1)
    env.snapshot(make_access(1, unpaid_from=MICRO, grace_until=MICRO, freeze_starts_at=MICRO, freeze_ends_at=MICRO))
    seams = env.seams()

    await env.run()

    assert user_windows(env.user(1)) == (MILLI, MILLI, MILLI)
    plan = seams["_handle_switch_off"].await_args.kwargs["plan"]
    assert plan.items[uid(1)].grace_until == MILLI


async def test_stored_millisecond_value_is_not_rewritten_while_the_club_keeps_sending_microseconds(env: Env) -> None:
    env.add_user(1, club_unpaid_from=MILLI, club_freeze_start=None, club_freeze_end=None)
    env.snapshot(make_access(1, unpaid_from=MICRO, freeze_starts_at=None, freeze_ends_at=None))

    assert await env.run() == ZEROS
    assert env.window_writes == []


async def test_many_users_with_sub_millisecond_windows_settle_after_one_tick() -> None:
    env = Env(club_access_max_changes_per_tick=20)
    for number in range(1, 12):
        env.add_user(number)
    env.snapshot(*(make_access(number, unpaid_from=MICRO) for number in range(1, 12)))

    assert (await env.run())["club_windows"] == 11
    assert await env.run(NOW + timedelta(minutes=1)) == ZEROS

    assert len(env.window_writes) == 11
    assert env.alerts() == []


def empty_access(number: int) -> ClubAccessDTO:
    return make_access(number, unpaid_from=None, freeze_starts_at=None, freeze_ends_at=None)


async def test_a_linked_user_without_a_row_gets_one_and_it_is_not_a_counted_change(env: Env) -> None:
    access = make_access(1)
    env.add_user(
        1,
        club_unpaid_from=access.unpaid_from,
        club_freeze_start=access.freeze_starts_at,
        club_freeze_end=access.freeze_ends_at,
    )
    env.add_user(2)
    env.snapshot(access, empty_access(2))

    result = await env.run()

    assert result == ZEROS
    rows = {row.booking_user_uuid: row for row in await env.state_db.users()}
    assert set(rows) == {uid(1), uid(2)}
    assert (rows[uid(1)].user_id, rows[uid(1)].locked_by_us, rows[uid(1)].state_version) == (1, False, "v1")
    assert rows[uid(1)].updated_at == NOW


async def test_a_user_without_a_row_who_leaves_the_club_is_cleaned_later(env: Env) -> None:
    env.add_user(1)
    env.snapshot(make_access(1))
    await env.run()
    env.snapshot()
    env.club.set_check(uid(1), None)

    await env.run(NOW + timedelta(minutes=1))

    assert user_windows(env.user(1)) == (None, None, None)
    assert env.state_db.user_rows == {}


async def test_an_existing_row_is_never_downgraded(env: Env) -> None:
    env.add_user(1, locked_by_club=True, locked=True)
    await env.add_state(1, locked_by_us=True)
    env.snapshot(make_access(1, state_version="v9", unpaid_from=NOW - timedelta(days=1), freeze_starts_at=None))

    await env.run()

    row = env.state_db.user_rows[uid(1)]
    assert (row.locked_by_us, row.state_version) == (True, "v0")


async def test_rows_are_created_before_the_window_write_and_not_counted_against_the_limit() -> None:
    env = Env(club_access_max_changes_per_tick=1)
    order: list[str] = []
    insert = env.state_db.insert_user_if_absent
    set_windows = env.booking_db.set_club_windows

    async def recorded_insert(**kwargs: Any) -> bool:
        order.append("row")
        return await insert(**kwargs)

    async def recorded_windows(**kwargs: Any) -> None:
        order.append("windows")
        await set_windows(**kwargs)

    env.state_db.insert_user_if_absent = recorded_insert  # type: ignore[method-assign]
    env.booking_db.set_club_windows = recorded_windows  # type: ignore[method-assign]
    for number in (1, 2, 3):
        env.add_user(number)
    env.snapshot(make_access(1), empty_access(2), empty_access(3))

    result = await env.run()

    assert result["club_windows"] == 1
    assert env.alerts() == []
    assert order.index("windows") > order.index("row")
    assert len(env.state_db.user_rows) == 3


async def test_nothing_not_even_a_row_is_written_over_the_limit() -> None:
    env = Env(club_access_max_changes_per_tick=1)
    for number in (1, 2):
        env.add_user(number)
    env.snapshot(make_access(1), make_access(2))

    await env.run()

    assert env.state_db.user_rows == {}
    assert env.window_writes == []


async def test_a_failed_row_creation_skips_that_users_window_write_and_marks_incomplete() -> None:
    env = Env(club_access_transfers_enabled=True)
    seams = env.seams()
    for number in (1, 2):
        env.add_user(number)
    env.snapshot(make_access(1), make_access(2))
    insert = env.state_db.insert_user_if_absent

    async def flaky(**kwargs: Any) -> bool:
        if kwargs["state"].user_id == 2:
            msg = "db down"
            raise RuntimeError(msg)
        return await insert(**kwargs)

    env.state_db.insert_user_if_absent = flaky  # type: ignore[method-assign]

    result = await env.run()

    assert result["club_windows"] == 1
    assert env.user(2).club_unpaid_from is None
    assert seams["_warn_and_transfer"].await_args.kwargs["windows_incomplete"] is True
    assert list(env.state_db.user_rows) == [uid(1)]

    env.state_db.insert_user_if_absent = insert  # type: ignore[method-assign]
    assert (await env.run(NOW + timedelta(minutes=1)))["club_windows"] == 1
    assert env.user(2).club_unpaid_from is not None


async def test_cleanup_runs_whatever_the_windows_and_locks_switches_say() -> None:
    env = Env(club_access_windows_enabled=False, club_access_locks_enabled=False)
    env.add_user(2, locked_by_club=True, locked=True, club_unpaid_from=NOW)
    await env.add_state(2, locked_by_us=True)
    env.snapshot()
    env.club.set_check(uid(2), None)

    result = await env.run()

    assert result["club_unlocked"] == 1
    assert env.user(2).club_unpaid_from is None
    assert env.user(2).locked_by_club is False
    assert env.state_db.user_rows == {}


async def test_planning_seams_are_pure_and_get_the_normalised_inputs() -> None:
    env = Env(club_access_transfers_enabled=True, club_access_locks_enabled=True)
    plan_transfers = AsyncMock(return_value=[])
    plan_locks = AsyncMock(return_value=[])
    env.controller._plan_transfers = plan_transfers  # type: ignore[method-assign]  # noqa: SLF001
    env.controller._plan_locks = plan_locks  # type: ignore[method-assign]  # noqa: SLF001
    env.seams()
    env.add_user(1)
    env.snapshot(make_access(1, unpaid_from=MICRO))

    await env.run()

    assert set(plan_transfers.await_args.kwargs) == {"mode", "now", "items", "users"}
    assert set(plan_locks.await_args.kwargs) == {"now", "items", "users", "state_rows", "new_locks"}
    assert plan_transfers.await_args.kwargs["mode"] == "live"
    assert list(plan_locks.await_args.kwargs["state_rows"]) == [uid(1)]
    for mock in (plan_transfers, plan_locks):
        kwargs = mock.await_args.kwargs
        assert kwargs["items"][uid(1)].unpaid_from == MILLI
        assert list(kwargs["users"]) == [uid(1)]
        assert env.window_writes == [1]


async def test_planning_seams_are_not_called_when_their_switch_is_off(env: Env) -> None:
    plan_transfers = AsyncMock(return_value=[])
    plan_locks = AsyncMock(return_value=[])
    env.controller._plan_transfers = plan_transfers  # type: ignore[method-assign]  # noqa: SLF001
    env.controller._plan_locks = plan_locks  # type: ignore[method-assign]  # noqa: SLF001
    env.snapshot()

    await env.run()

    plan_transfers.assert_not_awaited()
    # Live, the lock plan still runs for the unlocks (the safe direction), but it may plan no new lock.
    assert plan_locks.await_args.kwargs["new_locks"] is False


async def test_the_lock_plan_is_not_called_in_dry_mode_with_locks_off() -> None:
    env = Env(club_access_dry_run=True)
    plan_locks = AsyncMock(return_value=[])
    env.controller._plan_locks = plan_locks  # type: ignore[method-assign]  # noqa: SLF001
    env.snapshot()

    await env.run()

    plan_locks.assert_not_awaited()


async def test_planned_lists_reach_the_applying_seams() -> None:
    env = Env(club_access_transfers_enabled=True, club_access_locks_enabled=True)
    seams = env.seams()
    env.controller._plan_transfers = AsyncMock(return_value=[planned_due(1), planned_due(2)])  # type: ignore[method-assign]  # noqa: SLF001
    env.controller._plan_locks = AsyncMock(return_value=[planned_lock(1)])  # type: ignore[method-assign]  # noqa: SLF001
    env.snapshot()

    await env.run()

    assert [item.booking.uid for item in seams["_warn_and_transfer"].await_args.kwargs["plan"].transfers] == [
        "due-1",
        "due-2",
    ]
    assert seams["_apply_locks"].await_args.kwargs["plan"].locks == [planned_lock(1)]


async def test_planned_locks_count_toward_the_limit() -> None:
    env = Env(club_access_locks_enabled=True)
    seams = env.seams()
    env.controller._plan_locks = AsyncMock(return_value=[planned_lock(n) for n in range(1, 12)])  # type: ignore[method-assign]  # noqa: SLF001
    env.add_user(1, club_unpaid_from=NOW)
    await env.add_state(1)
    env.snapshot(make_access(1, unpaid_from=NOW, freeze_starts_at=None, freeze_ends_at=None))

    assert await env.run() == ZEROS

    assert env.window_writes == []
    assert env.state_db.user_rows[uid(1)].state_version == "v0"
    assert len(env.alerts()) == 1
    assert "count=11" in env.alerts()[0]
    assert all(not mock.await_count for name, mock in seams.items() if name != "_recover_transfers")


async def test_planned_transfers_count_toward_the_limit() -> None:
    env = Env(club_access_transfers_enabled=True, club_access_max_changes_per_tick=2)
    env.seams()
    env.controller._plan_transfers = AsyncMock(return_value=[planned_due(1), planned_due(2)])  # type: ignore[method-assign]  # noqa: SLF001
    env.add_user(1)
    env.snapshot(make_access(1))

    await env.run()

    assert env.window_writes == []
    assert "count=3" in env.alerts()[0]


class Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


async def test_point_checks_stop_when_the_budget_is_spent() -> None:
    clock = Clock()
    env = Env(club_access_point_check_budget_seconds=40)
    env.controller.monotonic = clock
    for number in (2, 3, 4):
        env.add_user(number, club_unpaid_from=NOW)
        await env.add_state(number)
        env.club.set_check(uid(number), None)
    env.snapshot()
    check = env.club.check

    async def slow_check(**kwargs: Any) -> ClubAccessDTO | None:
        clock.value += 25
        return await check(**kwargs)

    env.club.check = slow_check  # type: ignore[method-assign]

    with capture_logs() as logs:
        await env.run()

    assert env.club.check_calls == [uid(2), uid(3)]
    assert sorted(env.state_db.user_rows) == [uid(4)]
    assert env.user(4).club_unpaid_from == NOW
    assert [log["event"] for log in logs if "budget" in log["event"]] == [
        "Club point checks ran out of budget, 1 users wait for the next tick",
    ]


async def test_the_lock_is_prolonged_before_applying(env: Env) -> None:
    env.add_user(1)
    env.snapshot(make_access(1))
    calls: list[tuple[str, int]] = []
    extend = env.cache.extend_lock

    async def spy(*, key: str, token: str, ttl_seconds: int) -> bool:
        calls.append((key, ttl_seconds))
        return await extend(key=key, token=token, ttl_seconds=ttl_seconds)

    env.cache.extend_lock = spy  # type: ignore[method-assign]

    await env.run()

    assert calls == [(LOCK_KEY, 120)]
    assert env.window_writes == [1]


@pytest.mark.parametrize("failure", ["lost", "raises"])
async def test_a_lost_lock_stops_the_tick_before_any_write(env: Env, failure: str) -> None:
    env.add_user(1)
    env.add_user(2, club_unpaid_from=NOW)
    await env.add_state(2)
    env.snapshot(make_access(1))
    env.club.set_check(uid(2), None)
    if failure == "lost":
        env.cache.extend_lock = AsyncMock(return_value=False)  # type: ignore[method-assign]
    else:
        env.cache.extend_lock = AsyncMock(side_effect=RuntimeError("redis down"))  # type: ignore[method-assign]
    seams = env.seams()

    with capture_logs() as logs:
        assert await env.run() == ZEROS

    assert env.window_writes == []
    assert env.lock_writes == []
    assert sorted(env.state_db.user_rows) == [uid(2)]
    assert seams["_handle_switch_off"].await_count == 0
    assert any(log["log_level"] == "error" and "lock" in log["event"] for log in logs)
    assert env.cache.released == [LOCK_KEY]


async def test_a_snapshot_from_the_future_is_not_trusted(env: Env) -> None:
    env.add_user(1)
    env.snapshot(make_access(1), generated_at=NOW + timedelta(seconds=301))

    assert await env.run() == ZEROS

    assert env.window_writes == []
    assert "club:first_run" in env.cache.store
    assert "club:last_fresh_snapshot" not in env.cache.store


async def test_a_small_clock_skew_is_tolerated(env: Env) -> None:
    env.add_user(1)
    env.snapshot(make_access(1), generated_at=NOW + timedelta(seconds=299))

    assert (await env.run())["club_windows"] == 1


async def test_a_future_snapshot_alerts_like_a_failed_one_after_the_threshold(env: Env) -> None:
    env.snapshot()
    await env.run()
    env.snapshot(generated_at=NOW + timedelta(minutes=40, seconds=400))

    await env.run(NOW + timedelta(minutes=40))

    assert len(env.alerts()) == 1


@pytest.mark.parametrize("breakage", ["snapshot_raises", "cache_raises"])
async def test_any_failure_of_the_snapshot_phase_is_a_failed_snapshot_and_recovery_still_runs(
    env: Env,
    breakage: str,
) -> None:
    seams = env.seams()
    env.add_user(1)
    if breakage == "snapshot_raises":
        env.club.set_snapshot(RuntimeError("boom"))
    else:
        env.snapshot(make_access(1))
        env.cache.set = AsyncMock(side_effect=RuntimeError("redis down"))  # type: ignore[method-assign]

    assert await env.run() == ZEROS

    seams["_recover_transfers"].assert_awaited_once()
    assert env.window_writes == []
    seams["_handle_switch_off"].assert_not_awaited()


async def test_the_configuration_error_is_logged_in_live_only() -> None:
    logged = {}
    for dry in (False, True):
        env = Env(club_access_dry_run=dry, club_access_windows_enabled=False, club_access_transfers_enabled=True)
        env.snapshot()
        with capture_logs() as logs:
            await env.run()
        logged[dry] = [log for log in logs if "configuration" in log["event"].lower()]

    assert len(logged[False]) == 1
    assert logged[True] == []
