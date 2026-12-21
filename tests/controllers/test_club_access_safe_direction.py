"""The safe direction: while the step is on and live, a psychologist who is paid again is released.

Unlocks and the clearing of windows never wait for their own switches and do not count toward the change limit; new
locks and new or changed non-null windows still do and still pause. Dry mode and a switched-off step write nothing.
"""

from datetime import timedelta
from typing import Any

import pytest

from tests.controllers.test_club_access_locks import LockEnv
from tests.controllers.test_club_access_windows import NOW, ZEROS, Env, make_access, user_windows


NO_WINDOWS: dict[str, Any] = {"unpaid_from": None, "freeze_starts_at": None, "freeze_ends_at": None}
WINDOWS = {
    "club_unpaid_from": NOW - timedelta(days=1),
    "club_freeze_start": NOW + timedelta(days=5),
    "club_freeze_end": NOW + timedelta(days=9),
}


def alerts(env: Env) -> list[str]:
    return [message.text for message in env.notifications.sent if "🚨" in message.text]


# Locks


async def test_with_locks_off_a_paid_psychologist_is_unlocked_and_told_once() -> None:
    env = LockEnv(club_access_locks_enabled=False)
    env.person(1, unpaid=False, locked_by_club=True)
    await env.own(1)

    first = await env.tick()
    second = await env.tick(NOW + timedelta(minutes=1))

    assert first == {**ZEROS, "club_unlocked": 1}
    assert second == ZEROS
    assert env.lock_writes == [(1, False)]
    assert env.flag() is False
    assert env.lock_row().locked_by_us is False
    assert len(env.chat()) == 1


async def test_with_locks_off_no_new_lock_is_set() -> None:
    env = LockEnv(club_access_locks_enabled=False)
    env.person(1)  # unpaid, would be locked

    assert await env.tick() == ZEROS

    assert env.lock_writes == []
    assert env.flag() is False
    assert env.chat() == []


async def test_with_locks_off_a_still_unpaid_psychologist_keeps_the_lock() -> None:
    env = LockEnv(club_access_locks_enabled=False)
    env.person(1, locked_by_club=True)
    await env.own(1)

    assert await env.tick() == ZEROS

    assert env.lock_writes == []
    assert env.flag() is True


async def test_with_locks_off_a_pending_lock_that_never_reached_the_booking_user_stays_pending() -> None:
    env = LockEnv(club_access_locks_enabled=False)
    env.person(1)
    await env.own(1, lock_pending=True)

    await env.tick()

    assert env.lock_writes == []
    assert env.lock_row().lock_pending is True


@pytest.mark.parametrize("settings", [{"club_access_dry_run": True}, {"club_access_enabled": False}])
async def test_dry_mode_and_a_switched_off_step_release_nobody(settings: dict[str, Any]) -> None:
    env = LockEnv(club_access_locks_enabled=False, **settings)
    env.person(1, unpaid=False, locked_by_club=True, **WINDOWS)
    await env.own(1)

    await env.tick()

    assert env.lock_writes == []
    assert env.window_writes == []
    assert env.flag() is True
    assert env.chat() == []


# Windows


async def test_with_windows_off_the_columns_of_a_paid_psychologist_are_cleared() -> None:
    env = Env(club_access_windows_enabled=False)
    env.add_user(1, **WINDOWS)
    env.snapshot(make_access(1, **NO_WINDOWS))

    result = await env.run()

    assert result == {**ZEROS, "club_windows": 1}
    assert user_windows(env.user(1)) == (None, None, None)


async def test_with_windows_off_no_new_or_changed_non_null_window_is_written() -> None:
    env = Env(club_access_windows_enabled=False)
    env.add_user(1)
    env.add_user(2, **WINDOWS)
    env.snapshot(make_access(1), make_access(2, unpaid_from=NOW + timedelta(days=30)))

    assert await env.run() == ZEROS

    assert env.window_writes == []
    assert user_windows(env.user(2)) == tuple(WINDOWS.values())


async def test_with_windows_off_a_partial_target_is_not_a_clear() -> None:
    env = Env(club_access_windows_enabled=False)
    env.add_user(1, **WINDOWS)
    env.snapshot(make_access(1, unpaid_from=None, freeze_starts_at=NOW, freeze_ends_at=NOW + timedelta(days=1)))

    assert await env.run() == ZEROS

    assert env.window_writes == []


@pytest.mark.parametrize("settings", [{"club_access_dry_run": True}, {"club_access_enabled": False}])
async def test_dry_mode_and_a_switched_off_step_clear_no_window(settings: dict[str, Any]) -> None:
    env = Env(club_access_windows_enabled=False, **settings)
    env.add_user(1, **WINDOWS)
    env.snapshot(make_access(1, **NO_WINDOWS))

    await env.run()

    assert env.window_writes == []
    assert user_windows(env.user(1)) == tuple(WINDOWS.values())


async def test_a_stale_snapshot_clears_nothing() -> None:
    env = Env(club_access_windows_enabled=False)
    env.add_user(1, **WINDOWS)
    env.snapshot(make_access(1, **NO_WINDOWS), generated_at=NOW - timedelta(hours=2))

    await env.run()

    assert env.window_writes == []


# The limit


async def test_fifteen_clears_with_a_limit_of_ten_are_all_done_without_an_alert() -> None:
    env = Env(club_access_max_changes_per_tick=10)
    for number in range(1, 16):
        env.add_user(number, **WINDOWS)
    env.snapshot(*(make_access(number, **NO_WINDOWS) for number in range(1, 16)))

    result = await env.run()

    assert result == {**ZEROS, "club_windows": 15}
    assert sorted(env.window_writes) == list(range(1, 16))
    assert alerts(env) == []


async def test_over_the_limit_by_non_null_writes_the_clears_and_unlocks_still_run() -> None:
    env = LockEnv(club_access_max_changes_per_tick=10)
    for number in range(1, 12):
        env.person(number)  # eleven windows to write
    for number in range(12, 14):
        env.add_user(number, **WINDOWS)
        env.accesses[number] = make_access(number, **NO_WINDOWS)  # two clears
    env.person(14, unpaid=False, locked_by_club=True)
    await env.own(14)  # one unlock

    result = await env.tick()

    assert result == {**ZEROS, "club_windows": 2, "club_unlocked": 1}
    assert sorted(env.window_writes) == [12, 13]
    assert env.lock_writes == [(14, False)]
    assert len(alerts(env)) == 1
    assert "count=" in alerts(env)[0]


async def test_clears_do_not_count_toward_the_limit_of_the_tick() -> None:
    env = Env(club_access_max_changes_per_tick=3)
    for number in range(1, 4):
        env.add_user(number)  # three writes: exactly the limit
    for number in range(4, 10):
        env.add_user(number, **WINDOWS)
    env.snapshot(
        *(make_access(number) for number in range(1, 4)),
        *(make_access(number, **NO_WINDOWS) for number in range(4, 10)),
    )

    result = await env.run()

    assert result == {**ZEROS, "club_windows": 9}
    assert alerts(env) == []


async def test_a_clear_that_fails_is_retried_on_the_next_tick() -> None:
    env = Env(club_access_windows_enabled=False)
    env.add_user(1, **WINDOWS)
    env.snapshot(make_access(1, **NO_WINDOWS))
    original = env.booking_db.set_club_windows
    calls: list[int] = []

    async def flaky(**kwargs: Any) -> None:
        calls.append(kwargs["user_id"])
        if len(calls) == 1:
            msg = "database is gone"
            raise RuntimeError(msg)
        await original(**kwargs)

    env.booking_db.set_club_windows = flaky  # type: ignore[method-assign]

    await env.run()
    assert user_windows(env.user(1)) == tuple(WINDOWS.values())
    await env.run(NOW + timedelta(minutes=1))

    assert user_windows(env.user(1)) == (None, None, None)
