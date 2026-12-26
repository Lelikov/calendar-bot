"""A booking admin is never locked by the club: no new lock, a lock already set is released, nothing else changes."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from structlog.testing import capture_logs

from tests.controllers.test_club_access_locks import LockEnv, minutes
from tests.controllers.test_club_access_transfers import MINUTE, hours
from tests.controllers.test_club_access_windows import NOW, ZEROS, make_access, uid


if TYPE_CHECKING:
    from app.dtos import ClubUserDTO


SKIPPED = "Club access: lock skipped, booking admin"


async def test_unpaid_admin_is_not_locked_and_the_skip_is_logged_once_per_tick() -> None:
    env = LockEnv()
    env.person(1, is_booking_admin=True)
    env.person(2)

    with capture_logs() as logs:
        result = await env.tick()

    assert result == {**ZEROS, "club_locked": 1}
    assert env.lock_writes == [(2, True)]
    assert env.flag(1) is False
    assert uid(1) not in {key for key, row in env.state_db.user_rows.items() if row.locked_by_us}
    assert env.chat(1) == []
    skips = [log["event"] for log in logs if SKIPPED in log["event"]]
    assert skips == [f"{SKIPPED} {uid(1)}"]
    assert "@" not in skips[0]


async def test_admin_stays_unlocked_on_every_following_tick() -> None:
    env = LockEnv()
    env.person(1, is_booking_admin=True)

    results = [await env.tick(minutes(count)) for count in range(3)]

    assert results == [ZEROS] * 3
    assert env.lock_writes == []
    assert env.flag(1) is False


async def test_dry_mode_does_not_log_would_lock_for_an_admin() -> None:
    env = LockEnv(club_access_dry_run=True)
    env.person(1, is_booking_admin=True)
    env.person(2)

    with capture_logs() as logs:
        result = await env.tick()

    assert result == {**ZEROS, "club_locked": 1}
    events = [log["event"] for log in logs]
    assert any(event.startswith("Club access dry run: would_lock") and uid(2) in event for event in events)
    assert not any("would_lock" in event and uid(1) in event for event in events)


@pytest.mark.parametrize("locks_enabled", [True, False])
async def test_admin_locked_by_the_club_is_unlocked_and_stays_unlocked(*, locks_enabled: bool) -> None:
    env = LockEnv(club_access_locks_enabled=locks_enabled)
    env.person(1, is_booking_admin=True, locked_by_club=True, locked=True)
    await env.own(1)

    first = await env.tick(NOW)
    second = await env.tick(NOW + MINUTE)
    third = await env.tick(NOW + 2 * MINUTE)

    assert (first, second, third) == ({**ZEROS, "club_unlocked": 1}, ZEROS, ZEROS)
    assert env.lock_writes == [(1, False)]
    assert env.flag(1) is False
    assert env.booking_db.users[1].locked is False
    assert env.lock_row(1).locked_by_us is False


async def test_admin_locked_by_the_club_without_our_state_row_is_unlocked_silently() -> None:
    env = LockEnv()
    env.person(1, is_booking_admin=True, locked_by_club=True, locked=True)

    first = await env.tick(NOW)
    second = await env.tick(NOW + MINUTE)

    assert (first, second) == ({**ZEROS, "club_unlocked": 1}, ZEROS)
    assert env.lock_writes == [(1, False)]
    assert env.chat(1) == []


async def test_admin_with_a_started_lock_that_never_reached_booking_only_forgets_it() -> None:
    env = LockEnv()
    env.person(1, is_booking_admin=True)
    await env.own(1, lock_pending=True)

    assert await env.tick() == ZEROS

    assert env.lock_writes == []
    assert env.lock_row(1).locked_by_us is False
    assert env.lock_row(1).lock_pending is False


async def test_a_lock_not_set_by_the_club_is_left_alone_for_an_admin() -> None:
    env = LockEnv()
    env.person(1, is_booking_admin=True, locked_by_admin=True, locked=True)

    assert await env.tick() == ZEROS

    assert env.lock_writes == []
    user = env.booking_db.users[1]
    assert (user.locked, user.locked_by_admin, user.locked_by_club) == (True, True, False)


async def test_a_member_is_locked_as_before() -> None:
    env = LockEnv()
    env.person(1, is_booking_admin=False)

    assert await env.tick() == {**ZEROS, "club_locked": 1}

    assert env.lock_writes == [(1, True)]


async def test_excluded_admin_locks_do_not_count_toward_the_limit() -> None:
    env = LockEnv(club_access_max_changes_per_tick=10)
    for number in range(1, 11):
        env.person(number)
    for number in range(11, 16):
        env.person(number, is_booking_admin=True)

    assert await env.tick() == {**ZEROS, "club_locked": 10}

    assert len(env.lock_writes) == 10
    assert not any("🚨" in message.text for message in env.notifications.sent)


async def _scenario(*, admin: bool) -> tuple[dict[str, int], list[str], list[int], dict[str, Any]]:
    env = LockEnv(club_access_transfers_enabled=True, club_access_windows_enabled=True)
    env.person(1, is_booking_admin=admin)
    env.add_user(2, club_unpaid_from=None, is_booking_admin=admin)
    env.accesses[2] = make_access(2, unpaid_from=NOW + timedelta(days=9), freeze_starts_at=None, freeze_ends_at=None)
    env.book()
    result = await env.tick()
    user: ClubUserDTO = env.booking_db.users[2]
    windows = {"unpaid_from": user.club_unpaid_from, "freeze_start": user.club_freeze_start}
    return result, env.to_chat(1), env.window_writes, windows


async def test_windows_and_warnings_of_an_admin_are_the_same_as_of_a_member() -> None:
    admin = await _scenario(admin=True)
    member = await _scenario(admin=False)

    assert admin == member
    result, chat, window_writes, _ = admin
    assert result["club_warned"] == 1
    assert result["club_windows"] == 1
    assert len(chat) == 1
    assert window_writes == [2]


async def test_admin_whose_consultation_ends_is_still_not_locked() -> None:
    env = LockEnv()
    env.person(1, is_booking_admin=True)
    env.book("b1", start=hours(1))

    await env.tick(NOW)
    after = await env.tick(hours(2))

    assert after == ZEROS
    assert env.lock_writes == []


async def test_owner_of_a_team_of_their_own_is_no_admin_and_is_locked_like_a_member() -> None:
    # The read marks only a role admin or an admin of the club's team (see the adapter tests): the owner of a
    # self-made team arrives with `is_booking_admin=False`.
    env = LockEnv()
    env.person(1, is_booking_admin=False)
    env.person(2, is_booking_admin=True)

    assert await env.tick() == {**ZEROS, "club_locked": 1}

    assert env.lock_writes == [(1, True)]
