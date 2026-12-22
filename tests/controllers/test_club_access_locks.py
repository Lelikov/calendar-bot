"""Locking and unlocking by club access, through the public `run` on fakes.

The bot writes only `lockedByClub`; the state row `club_access_user` says whether the lock is ours (`locked_by_us`),
whether it is only started (`lock_pending`) and which message about it is still owed (`lock_notice`).
"""

import asyncio
import contextlib
import itertools
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from app.controllers.club_access_messages import admin_alert, locked_notice, unlocked_notice
from app.dtos import ClubUserStateDTO
from app.interfaces.club_access import ClubAccessError
from tests.controllers.test_club_access_transfers import (
    COMMERCIAL,
    MINUTE,
    UNPAID_FROM,
    TransferEnv,
    hours,
    outcome,
)
from tests.controllers.test_club_access_windows import NOW, ZEROS, make_access, uid


LOCKED = locked_notice(reason="unpaid")
FROZEN = locked_notice(reason="freeze")
UNLOCKED = unlocked_notice()


class LockEnv(TransferEnv):
    """Locks on, transfers off unless a test turns them on."""

    def __init__(self, **settings: Any) -> None:
        values: dict[str, Any] = {"club_access_locks_enabled": True, "club_access_transfers_enabled": False}
        values.update(settings)
        super().__init__(**values)

    def freeze(self, number: int, start: datetime, end: datetime) -> None:
        self.add_user(number, club_freeze_start=start, club_freeze_end=end)
        self.accesses[number] = make_access(
            number,
            unpaid_from=None,
            freeze_starts_at=start,
            freeze_ends_at=end,
        )

    def lock_row(self, number: int = 1) -> ClubUserStateDTO:
        return self.state_db.user_rows[uid(number)]

    async def own(self, number: int = 1, **marks: Any) -> None:
        """Seed the state row of a lock of ours."""
        await self.state_db.upsert_user(
            state=ClubUserStateDTO(
                booking_user_uuid=uid(number),
                user_id=number,
                state_version="v1",
                locked_by_us=True,
                updated_at=NOW - timedelta(days=1),
                **marks,
            ),
        )

    def flag(self, number: int = 1) -> bool:
        return self.booking_db.users[number].locked_by_club

    def chat(self, number: int = 1) -> list[str]:
        return self.to_chat(number)

    def fail_upsert(self, nth: int) -> None:
        """Make the `nth` write of a user state row from now on fail, like a crash right before it."""
        original = self.state_db.upsert_user
        calls = itertools.count(1)

        async def flaky(**kwargs: Any) -> None:
            if next(calls) == nth:
                msg = "database is gone"
                raise RuntimeError(msg)
            await original(**kwargs)

        self.state_db.upsert_user = flaky  # type: ignore[method-assign]

    def fail_lock_write(self, *, times: int = 1) -> None:
        original = self.booking_db.set_locked_by_club
        left = itertools.count(1)

        async def flaky(**kwargs: Any) -> None:
            if next(left) <= times:
                msg = "database is gone"
                raise RuntimeError(msg)
            await original(**kwargs)

        self.booking_db.set_locked_by_club = flaky  # type: ignore[method-assign]


def minutes(count: float) -> datetime:
    return NOW + count * MINUTE


# The brief's tests.


async def test_lock_waits_for_the_end_of_the_last_unpaid_consultation() -> None:
    env = LockEnv()
    env.person(1)
    env.book("b1", start=hours(1))

    before = await env.tick(NOW)
    middle = await env.tick(hours(1.5))
    last_minute = await env.tick(hours(2) - MINUTE)
    assert (before, middle, last_minute) == (ZEROS, ZEROS, ZEROS)
    assert env.lock_writes == []

    at_the_end = await env.tick(hours(2))

    assert at_the_end == {**ZEROS, "club_locked": 1}
    assert env.lock_writes == [(1, True)]
    assert env.flag() is True
    assert env.chat() == [LOCKED]


async def _paid_consultation_env(*, freeze: bool) -> LockEnv:
    env = LockEnv()
    start, end = NOW - timedelta(minutes=30), NOW + timedelta(minutes=30)  # 11:30 - 12:30
    if freeze:
        env.freeze(1, NOW, NOW + timedelta(days=1))
    if not freeze:
        env.person(1, unpaid=False)
        env.accesses[1] = make_access(1, unpaid_from=NOW, freeze_starts_at=None, freeze_ends_at=None)
        env.add_user(1, club_unpaid_from=NOW)
    env.book("b1", start=start)
    env.booking_db.bookings[0] = replace(env.booking_db.bookings[0], end_time=end)
    return env


async def test_lock_waits_for_a_running_paid_consultation() -> None:
    for freeze in (False, True):
        env = await _paid_consultation_env(freeze=freeze)

        for now in (minutes(-1), NOW, minutes(29)):
            assert await env.tick(now) == ZEROS
        assert env.lock_writes == []

        assert await env.tick(minutes(30)) == {**ZEROS, "club_locked": 1}
        assert env.lock_writes == [(1, True)]


async def test_commercial_booking_weeks_ahead_postpones_lock() -> None:
    env = LockEnv()
    env.person(1)
    env.book("b1", start=NOW + timedelta(weeks=3), event_type_id=COMMERCIAL)

    assert await env.tick() == ZEROS

    assert env.lock_writes == []
    assert env.state_db.user_rows[uid(1)].locked_by_us is False
    assert env.chat() == []

    start = NOW + timedelta(weeks=3)
    assert await env.tick(start + timedelta(hours=1) - MINUTE) == ZEROS
    assert await env.tick(start + timedelta(hours=1)) == {**ZEROS, "club_locked": 1}
    assert env.lock_writes == [(1, True)]


async def test_the_lock_waits_for_the_end_of_the_grace_period() -> None:
    env = LockEnv()
    env.person(1)
    env.accesses[1] = make_access(
        1,
        unpaid_from=UNPAID_FROM,
        grace_until=hours(2),
        freeze_starts_at=None,
        freeze_ends_at=None,
    )

    assert await env.tick(hours(2) - MINUTE) == ZEROS
    assert env.lock_writes == []

    assert await env.tick(hours(2)) == {**ZEROS, "club_locked": 1}
    assert env.lock_writes == [(1, True)]


async def test_point_check_showing_payment_prevents_lock() -> None:
    env = LockEnv()
    env.person(1)
    env.checks[1] = make_access(1, unpaid_from=None, freeze_starts_at=None, freeze_ends_at=None)

    assert await env.tick() == ZEROS

    assert env.club.check_calls == [uid(1)]
    assert env.lock_writes == []
    assert env.lock_row().locked_by_us is False
    assert env.lock_row().lock_pending is False
    assert env.chat() == []


async def test_failed_point_check_prevents_lock() -> None:
    env = LockEnv()
    env.person(1)
    env.checks[1] = ClubAccessError()

    assert await env.tick() == ZEROS

    assert env.lock_writes == []
    assert env.lock_row().locked_by_us is False
    assert env.chat() == []


UNTRUSTED_ANSWER_TIMES = {
    "answer_dated_2001": datetime.fromisoformat("2001-01-01T00:00:00+00:00"),
    "answer_dated_a_day_ahead": NOW + timedelta(days=1),
    # younger than the 30 minute threshold, but made before the snapshot the lock was decided on
    "older_than_the_snapshot": NOW - timedelta(minutes=10),
}


@pytest.mark.parametrize("generated_at", UNTRUSTED_ANSWER_TIMES.values(), ids=UNTRUSTED_ANSWER_TIMES.keys())
async def test_point_check_answer_that_is_stale_or_older_than_the_snapshot_prevents_lock(
    generated_at: datetime,
) -> None:
    env = LockEnv()
    env.person(1)
    env.checks[1] = replace(env.accesses[1], generated_at=generated_at)

    assert await env.tick() == ZEROS

    assert env.club.check_calls == [uid(1)]
    assert env.lock_writes == []
    assert env.lock_row().locked_by_us is False
    assert env.lock_row().lock_pending is False
    assert env.chat() == []


async def test_point_check_answer_that_aged_past_the_threshold_during_the_tick_prevents_lock() -> None:
    env = LockEnv()
    env.person(1)
    env.drift = timedelta(minutes=32)  # the tick ran long: the clock is now past the age threshold of the answer
    env.checks[1] = replace(env.accesses[1], generated_at=NOW + timedelta(minutes=1))  # newer than the snapshot

    assert await env.tick() == ZEROS

    assert env.club.check_calls == [uid(1)]
    assert env.lock_writes == []
    assert env.lock_row().locked_by_us is False


async def test_point_check_answer_a_little_older_than_the_snapshot_is_within_the_clock_skew() -> None:
    env = LockEnv()
    env.person(1)
    env.checks[1] = replace(env.accesses[1], generated_at=NOW - timedelta(seconds=60))

    assert await env.tick() == {**ZEROS, "club_locked": 1}


async def test_point_check_answer_made_after_the_snapshot_still_locks() -> None:
    env = LockEnv()
    env.person(1)
    env.checks[1] = replace(env.accesses[1], generated_at=NOW + timedelta(seconds=30))

    assert await env.tick() == {**ZEROS, "club_locked": 1}

    assert env.lock_writes == [(1, True)]


async def test_payment_unlocks_only_our_reason() -> None:
    env = LockEnv()
    env.person(1, unpaid=False, locked_by_admin=True, locked_by_club=True, locked=True)
    await env.own(1)

    assert await env.tick() == {**ZEROS, "club_unlocked": 1}

    assert env.lock_writes == [(1, False)]
    user = env.booking_db.users[1]
    assert (user.locked_by_admin, user.locked_by_club, user.locked) == (True, False, True)
    assert env.lock_row().locked_by_us is False
    assert env.chat() == [UNLOCKED]


async def test_lock_set_by_admin_first_then_club_then_payment() -> None:
    env = LockEnv()
    env.person(1, locked_by_admin=True, locked=True)

    await env.tick(NOW)
    assert env.flag() is True
    assert env.booking_db.users[1].locked_by_admin is True

    env.pay(1)
    await env.tick(NOW + MINUTE)

    user = env.booking_db.users[1]
    assert (user.locked_by_admin, user.locked_by_club, user.locked) == (True, False, True)
    assert env.lock_writes == [(1, True), (1, False)]


async def test_lock_set_by_club_first_then_admin_then_payment() -> None:
    env = LockEnv()
    env.person(1)

    await env.tick(NOW)
    assert env.flag() is True
    env.booking_db.users[1] = replace(env.booking_db.users[1], locked_by_admin=True)

    env.pay(1)
    await env.tick(NOW + MINUTE)

    user = env.booking_db.users[1]
    assert (user.locked_by_admin, user.locked_by_club, user.locked) == (True, False, True)
    assert env.lock_writes == [(1, True), (1, False)]


async def test_locked_psychologist_still_gets_club_messages() -> None:
    env = LockEnv(club_access_transfers_enabled=True)
    env.person(1, locked_by_club=True)
    await env.own(1)
    env.book("b1", start=hours(20), event_type_id=COMMERCIAL)

    await env.tick()

    texts = env.chat()
    assert len(texts) == 1
    assert "остаётся за тобой" in texts[0]
    assert env.flag() is True


async def test_locks_disabled_switch_sets_no_new_lock_but_releases_the_paid_and_finishes_what_was_started() -> None:
    env = LockEnv(club_access_locks_enabled=False)
    env.person(1)  # unpaid, would be locked
    env.person(2, unpaid=False, locked_by_club=True)  # paid, our lock: released although locks are off
    env.person(3, locked_by_club=True)  # a confirmed lock of ours whose notice is owed
    env.person(4, locked_by_club=True)  # a lock started and written, not yet confirmed
    env.person(5, unpaid=False, locked_by_club=True)  # an unlock started, the booking write not done
    env.person(6)  # a lock started and never written, still unpaid: it waits for the switch
    await env.own(2)
    await env.own(3, lock_notice="lock_unpaid", lock_notice_since=NOW - MINUTE)
    await env.own(4, lock_pending=True)
    await env.own(5, lock_notice="unlock", lock_notice_since=NOW - MINUTE)
    await env.own(6, lock_pending=True)

    assert await env.tick() == {**ZEROS, "club_unlocked": 2}

    assert sorted(env.lock_writes) == [(2, False), (5, False)]
    assert env.flag(1) is False
    assert env.flag(2) is False
    assert env.lock_row(2).locked_by_us is False
    assert env.chat(1) == []
    assert env.chat(2) == [UNLOCKED]  # told once
    # the finishing of what was started goes on
    assert env.chat(3) == [LOCKED]
    assert env.lock_row(3).lock_notice is None
    assert env.chat(4) == [LOCKED]
    assert env.lock_row(4).lock_pending is False
    assert env.flag(5) is False
    assert env.chat(5) == [UNLOCKED]
    assert env.lock_row(6).lock_pending is True
    assert env.flag(6) is False


# The state machine.


async def test_a_lock_is_written_to_the_state_row_before_the_booking_user() -> None:
    env = LockEnv()
    env.person(1)
    seen: list[tuple[bool, bool]] = []
    original = env.booking_db.set_locked_by_club

    async def spy(**kwargs: Any) -> None:
        seen.append((env.lock_row().locked_by_us, env.lock_row().lock_pending))
        await original(**kwargs)

    env.booking_db.set_locked_by_club = spy  # type: ignore[method-assign]

    await env.tick()

    assert seen == [(True, True)]
    row = env.lock_row()
    assert (row.locked_by_us, row.lock_pending, row.lock_notice) == (True, False, None)
    assert env.chat() == [LOCKED]


async def test_crash_between_the_state_write_and_the_booking_write_finishes_the_lock_next_tick() -> None:
    env = LockEnv()
    env.person(1)
    env.fail_lock_write()

    assert await env.tick(NOW) == ZEROS

    assert env.flag() is False
    assert (env.lock_row().locked_by_us, env.lock_row().lock_pending) == (True, True)
    assert env.chat() == []

    assert await env.tick(minutes(1)) == {**ZEROS, "club_locked": 1}

    assert env.flag() is True
    assert (env.lock_row().locked_by_us, env.lock_row().lock_pending, env.lock_row().lock_notice) == (True, False, None)
    assert env.chat() == [LOCKED]
    assert (1, False) not in env.lock_writes  # the half-done lock was not mistaken for a cleared one


async def test_a_half_done_lock_is_dropped_when_the_psychologist_paid_meanwhile() -> None:
    env = LockEnv()
    env.person(1)
    env.fail_lock_write()
    await env.tick(NOW)

    env.pay(1)
    await env.tick(minutes(1))

    assert env.lock_writes == []  # no booking write to undo what never happened
    assert env.lock_row().locked_by_us is False
    assert env.lock_row().lock_pending is False
    assert env.chat() == []


async def test_a_half_done_lock_is_dropped_when_a_consultation_appeared_meanwhile() -> None:
    env = LockEnv()
    env.person(1)
    env.fail_lock_write()
    await env.tick(NOW)

    env.book("b1", start=hours(3))
    await env.tick(minutes(1))

    assert env.flag() is False
    assert env.lock_row().locked_by_us is False
    assert env.chat() == []


async def test_crash_after_the_booking_write_before_the_confirmation_sends_the_notice_next_tick_once() -> None:
    env = LockEnv()
    env.person(1)
    env.fail_upsert(2)  # the confirmation: pending off, notice owed

    await env.tick(NOW)

    assert env.flag() is True
    assert (env.lock_row().locked_by_us, env.lock_row().lock_pending) == (True, True)
    assert env.chat() == []

    await env.tick(minutes(1))
    await env.tick(minutes(2))

    assert env.chat() == [LOCKED]
    assert env.lock_row().lock_pending is False
    assert env.lock_row().lock_notice is None
    assert env.lock_writes == [(1, True)]


async def test_crash_after_the_confirmation_before_the_notice_sends_it_next_tick_once() -> None:
    env = LockEnv()
    env.person(1)
    env.notifications.send_to_chat = AsyncMock(side_effect=asyncio.CancelledError)  # type: ignore[method-assign]

    with contextlib.suppress(asyncio.CancelledError):
        await env.tick(NOW)
    assert env.lock_row().lock_notice == "lock_unpaid"

    env.notifications = type(env.notifications)()
    env.rewire(notifications=env.notifications)
    await env.tick(minutes(1))
    await env.tick(minutes(2))

    assert env.chat() == [LOCKED]
    assert env.lock_row().lock_notice is None
    assert env.lock_writes == [(1, True)]


async def test_lock_notice_failed_then_delivered() -> None:
    env = LockEnv()
    env.person(1)
    env.notifications.script_send_to_chat("failed", RuntimeError("telegram is down"))

    await env.tick(NOW)
    assert env.lock_row().lock_notice == "lock_unpaid"
    await env.tick(minutes(1))
    assert env.lock_row().lock_notice == "lock_unpaid"
    await env.tick(minutes(2))
    await env.tick(minutes(3))

    assert env.chat() == [LOCKED, LOCKED, LOCKED]
    assert env.lock_row().lock_notice is None
    assert env.lock_writes == [(1, True)]


async def test_lock_notice_without_a_chat_is_done() -> None:
    env = LockEnv()
    env.person(1)
    env.notifications.script_send_to_chat("no_chat")

    await env.tick(NOW)
    await env.tick(minutes(1))

    assert env.chat() == [LOCKED]
    assert env.lock_row().lock_notice is None


async def test_lock_notice_gives_up_after_a_day_with_one_alert() -> None:
    env = LockEnv()
    env.person(1)
    env.notifications.script_send_to_chat("failed", "failed")  # the notice and its retry

    await env.tick(NOW)
    await env.tick(NOW + timedelta(hours=12))
    assert env.admin_texts() == []

    await env.tick(NOW + timedelta(hours=24, minutes=1))
    await env.tick(NOW + timedelta(hours=25))
    await env.tick(NOW + timedelta(hours=26))

    assert len(env.admin_texts()) == 1
    assert admin_alert(kind="notice_undelivered", booking_user_uuid=uid(1)) == env.admin_texts()[0]
    assert uid(1) in env.admin_texts()[0]
    assert env.chat() == [LOCKED, LOCKED]  # the lock itself and the retry; none after the give-up
    assert env.lock_row().lock_notice is None
    assert env.flag() is True


async def test_a_failed_give_up_alert_is_retried() -> None:
    env = LockEnv()
    env.person(1)
    env.notifications.script_send_to_chat("failed", "failed", "failed")  # the notice, its retry, the first alert
    await env.tick(NOW)
    await env.tick(NOW + timedelta(hours=12))

    await env.tick(NOW + timedelta(hours=24, minutes=1))
    assert env.lock_row().lock_notice == "lock_unpaid"
    await env.tick(NOW + timedelta(hours=24, minutes=2))

    assert env.lock_row().lock_notice is None
    assert len(env.admin_texts()) == 2  # the failed delivery and the retry
    assert env.chat() == [LOCKED, LOCKED]


async def test_freeze_lock_has_its_own_text() -> None:
    env = LockEnv()
    env.freeze(1, NOW - timedelta(days=1), NOW + timedelta(days=5))

    await env.tick()

    assert env.chat() == [FROZEN]
    assert FROZEN != LOCKED
    assert env.flag() is True


async def test_unlock_is_written_to_the_booking_user_then_to_the_state_row_then_announced() -> None:
    env = LockEnv()
    env.person(1, unpaid=False, locked_by_club=True)
    await env.own(1)
    seen: list[tuple[bool, str | None]] = []
    original = env.booking_db.set_locked_by_club

    async def spy(**kwargs: Any) -> None:
        seen.append((env.lock_row().locked_by_us, env.lock_row().lock_notice))
        await original(**kwargs)

    env.booking_db.set_locked_by_club = spy  # type: ignore[method-assign]

    assert await env.tick() == {**ZEROS, "club_unlocked": 1}

    assert seen == [(True, "unlock")]  # the owed notice is recorded before the booking write
    row = env.lock_row()
    assert (row.locked_by_us, row.lock_pending, row.lock_notice) == (False, False, None)
    assert env.chat() == [UNLOCKED]
    assert env.flag() is False


async def test_crash_between_the_unlock_and_the_state_write_still_sends_the_notice_once() -> None:
    env = LockEnv()
    env.person(1, unpaid=False, locked_by_club=True)
    await env.own(1)
    env.fail_upsert(2)  # intent first, then the booking write, then this one

    await env.tick(NOW)

    assert env.flag() is False
    assert env.lock_row().locked_by_us is True
    assert env.chat() == []

    await env.tick(minutes(1))
    await env.tick(minutes(2))

    assert env.chat() == [UNLOCKED]
    assert env.lock_row().locked_by_us is False
    assert env.lock_row().lock_notice is None
    assert env.lock_writes == [(1, False)]  # no second booking write for the reconciliation


async def test_unlock_notice_failed_then_delivered() -> None:
    env = LockEnv()
    env.person(1, unpaid=False, locked_by_club=True)
    await env.own(1)
    env.notifications.script_send_to_chat("failed")

    await env.tick(NOW)
    assert env.lock_row().lock_notice == "unlock"
    await env.tick(minutes(1))

    assert env.chat() == [UNLOCKED, UNLOCKED]
    assert env.lock_row().lock_notice is None
    assert env.lock_row().locked_by_us is False


async def test_unlock_says_nothing_when_the_lock_notice_never_reached_the_psychologist() -> None:
    env = LockEnv()
    env.person(1)
    env.notifications.script_send_to_chat("failed")
    await env.tick(NOW)
    assert env.lock_row().lock_notice == "lock_unpaid"

    env.pay(1)
    await env.tick(minutes(1))

    assert env.chat() == [LOCKED]
    assert env.flag() is False
    assert env.lock_row().locked_by_us is False
    assert env.lock_row().lock_notice is None


async def test_a_lock_the_bot_does_not_own_is_never_unlocked() -> None:
    env = LockEnv()
    env.person(1, unpaid=False, locked_by_club=True)  # set by hand, no state row of ours
    env.person(2, locked_by_club=True)
    await env.add_state(1)
    await env.add_state(2)

    assert await env.tick() == ZEROS

    assert env.lock_writes == []
    assert env.flag(1) is True
    assert env.flag(2) is True
    assert env.chat(1) == env.chat(2) == []


async def test_a_lock_cleared_by_hand_is_reconciled_without_a_booking_write_or_a_message() -> None:
    env = LockEnv()
    env.person(1, unpaid=False)  # locked_by_club is already False in booking
    env.person(2)
    await env.own(1)
    await env.own(2)

    result = await env.tick()

    assert result == ZEROS
    assert env.lock_writes == []
    assert env.lock_row(1).locked_by_us is False
    assert env.lock_row(2).locked_by_us is False
    assert env.chat(1) == env.chat(2) == []


async def test_fresh_point_check_shows_a_newly_booked_consultation_so_no_lock() -> None:
    env = LockEnv()
    env.person(1)
    original = env.club.check

    async def check_after_a_booking(**kwargs: Any) -> Any:
        env.book("late", start=hours(2))
        return await original(**kwargs)

    env.club.check = check_after_a_booking  # type: ignore[method-assign]

    assert await env.tick() == ZEROS

    assert env.lock_writes == []
    assert env.lock_row().locked_by_us is False
    assert env.lock_row().lock_pending is False
    assert env.chat() == []


async def test_planned_locks_count_toward_the_limit() -> None:
    env = LockEnv(club_access_max_changes_per_tick=10)
    for number in range(1, 12):
        env.person(number)

    assert await env.tick() == ZEROS

    assert env.lock_writes == []
    assert all(row.locked_by_us is False for row in env.state_db.user_rows.values())
    assert len(env.admin_texts()) == 1
    assert "count=11" in env.admin_texts()[0]


async def test_exactly_the_limit_of_locks_is_applied() -> None:
    env = LockEnv(club_access_max_changes_per_tick=10)
    for number in range(1, 11):
        env.person(number)

    assert await env.tick() == {**ZEROS, "club_locked": 10}

    assert len(env.lock_writes) == 10
    assert not any("🚨" in message.text for message in env.notifications.sent)


async def test_unlocks_do_not_count_toward_the_limit() -> None:
    env = LockEnv(club_access_max_changes_per_tick=10)
    for number in range(1, 16):
        env.person(number, unpaid=False, locked_by_club=True)
        await env.own(number)

    assert await env.tick() == {**ZEROS, "club_unlocked": 15}

    assert sorted(env.lock_writes) == [(number, False) for number in range(1, 16)]
    assert not any("🚨" in message.text for message in env.notifications.sent)


async def test_over_the_limit_nothing_new_is_set_but_unlocks_and_the_tail_still_run() -> None:
    env = LockEnv(club_access_max_changes_per_tick=10)
    for number in range(1, 12):
        env.person(number)  # 11 locks
    for number in range(12, 15):
        env.person(number, unpaid=False, locked_by_club=True)
        await env.own(number)
    env.person(15, locked_by_club=True)
    await env.own(15, lock_notice="lock_unpaid", lock_notice_since=NOW - MINUTE)
    env.person(16, unpaid=False)  # a window write would be needed
    env.add_user(16, club_unpaid_from=None)
    env.accesses[16] = make_access(16, unpaid_from=NOW + timedelta(days=9), freeze_starts_at=None, freeze_ends_at=None)

    assert await env.tick() == {**ZEROS, "club_unlocked": 3}

    assert sorted(env.lock_writes) == [(12, False), (13, False), (14, False)]
    assert env.window_writes == []
    assert env.chat(15) == [LOCKED]
    alerts = [message.text for message in env.notifications.sent if "🚨" in message.text]
    assert len(alerts) == 1
    assert "count=12" in alerts[0]  # 11 locks and a window write


async def test_a_still_locked_psychologist_is_not_told_about_an_unlock_that_failed() -> None:
    env = LockEnv()
    env.person(1, unpaid=False, locked_by_club=True)
    await env.own(1)
    env.fail_lock_write()

    await env.tick(NOW)  # paid: the intent is recorded, then the booking write fails
    assert env.flag() is True
    assert env.lock_row().lock_notice == "unlock"

    env.accesses[1] = make_access(1, unpaid_from=UNPAID_FROM, freeze_starts_at=None, freeze_ends_at=None)
    await env.tick(minutes(1))  # unpaid again while the lock never went away

    assert env.chat() == []
    assert env.lock_row().lock_notice is None  # the stale intent is dropped
    assert env.lock_row().locked_by_us is True

    env.pay(1)
    await env.tick(minutes(2))

    assert env.flag() is False
    assert env.chat() == [UNLOCKED]  # told exactly once, by the real unlock


async def test_locks_without_admin_chats_are_paused_but_unlocks_still_run() -> None:
    env = LockEnv(admin_chat_ids=[])
    env.person(1)
    env.person(2, unpaid=False, locked_by_club=True)
    await env.own(2)

    with capture_logs() as logs:
        result = await env.tick()

    assert result == {**ZEROS, "club_unlocked": 1}
    assert env.lock_writes == [(2, False)]
    assert env.flag(1) is False
    errors = [log for log in logs if log["log_level"] == "error" and "admin chats" in log["event"]]
    assert len(errors) == 1


async def test_locks_without_admin_chats_in_dry_mode_are_not_an_error() -> None:
    env = LockEnv(admin_chat_ids=[], club_access_dry_run=True)
    env.person(1)

    with capture_logs() as logs:
        await env.tick()

    assert not any("admin chats" in log["event"] for log in logs)
    assert any("would_lock" in log["event"] for log in logs)


async def test_dry_mode_sends_an_unlock_notice_owed_from_a_live_period() -> None:
    env = LockEnv(club_access_dry_run=True)
    env.person(1, unpaid=False)  # the booking flag is already cleared, the notice is owed
    await env.own(1, lock_notice="unlock", lock_notice_since=NOW - MINUTE)

    await env.tick()

    assert env.chat() == [UNLOCKED]
    assert env.lock_row().locked_by_us is False
    assert env.lock_row().lock_notice is None
    assert env.lock_writes == []


async def test_dry_mode_only_logs_new_decisions() -> None:
    env = LockEnv(club_access_dry_run=True)
    env.person(1)
    env.person(2, unpaid=False, locked_by_club=True)
    await env.own(2)

    with capture_logs() as logs:
        result = await env.tick()

    assert result == {**ZEROS, "club_locked": 1, "club_unlocked": 1}
    events = [log["event"] for log in logs]
    assert any(event.startswith("Club access dry run: would_lock") and uid(1) in event for event in events)
    assert any(event.startswith("Club access dry run: would_unlock") and uid(2) in event for event in events)
    assert env.lock_writes == []
    assert env.club.check_calls == []
    assert env.flag(1) is False
    assert env.flag(2) is True
    assert uid(1) not in env.state_db.user_rows
    assert env.lock_row(2).locked_by_us is True
    assert env.chat(1) == env.chat(2) == []


async def test_dry_mode_still_sends_the_notice_of_a_lock_made_in_a_live_period() -> None:
    env = LockEnv(club_access_dry_run=True)
    env.person(1, locked_by_club=True)
    await env.own(1, lock_notice="lock_unpaid", lock_notice_since=NOW - MINUTE)

    await env.tick()

    assert env.chat() == [LOCKED]
    assert env.lock_row().lock_notice is None
    assert env.lock_writes == []


async def test_only_lock_by_club_is_ever_written() -> None:
    env = LockEnv()
    env.person(1, locked_by_admin=True, locked=True)
    env.person(2, unpaid=False, locked_by_club=True, locked_by_admin=True, locked=True)
    await env.own(2)
    before = {number: replace(env.booking_db.users[number]) for number in (1, 2)}

    await env.tick()

    assert env.window_writes == []
    assert env.lock_writes == [(2, False), (1, True)]
    assert env.booking_db.users[1] == replace(before[1], locked_by_club=True, locked=True)
    assert env.booking_db.users[2] == replace(before[2], locked_by_club=False, locked=True)


async def test_service_user_is_never_locked() -> None:
    env = LockEnv(booking_service_user_id=1)
    env.person(1)
    env.person(2)

    assert await env.tick() == {**ZEROS, "club_locked": 1}

    assert env.lock_writes == [(2, True)]
    assert env.club.check_calls == [uid(2)]
    assert env.chat(1) == []


async def test_psychologist_with_a_pending_hand_over_is_not_locked_until_it_is_done() -> None:
    env = LockEnv(club_access_transfers_enabled=True)
    env.person(1)
    env.person(2, unpaid=False)
    env.book("b1", start=hours(50))

    await env.tick(NOW)  # the warning: the consultation is promised away, still theirs
    assert env.lock_row(1).locked_by_us is False
    assert env.lock_writes == []

    env.hand_over(to=2, version=4)
    due = hours(20) + MINUTE
    await env.tick(due)  # the hand-over runs after planning: planning still saw the consultation
    assert env.booking().user_id == 2
    assert env.lock_writes == []

    await env.tick(due + MINUTE)

    assert env.lock_writes == [(1, True)]
    assert env.flag(1) is True


async def test_an_open_transfer_attempt_keeps_the_psychologist_unlocked() -> None:
    env = LockEnv(club_access_transfers_enabled=True)
    env.person(1)
    env.person(2, unpaid=False)
    env.book("b1", start=hours(50))
    await env.seed_transfer("b1:k", booking_uid="b1")
    env.reassign.set_result("b1:k", outcome("in_progress"))

    await env.tick(NOW)

    assert env.lock_writes == []


async def test_bookings_are_read_only_for_unpaid_psychologists() -> None:
    env = LockEnv()
    env.person(1)
    env.person(2, unpaid=False)
    env.person(3, unpaid=False, locked_by_club=True)
    await env.own(3)
    reads: list[int] = []
    original = env.booking_db.get_organizer_bookings

    async def counted(**kwargs: Any) -> Any:
        reads.append(kwargs["user_id"])
        return await original(**kwargs)

    env.booking_db.get_organizer_bookings = counted  # type: ignore[method-assign]

    await env.tick()

    assert 2 not in reads
    assert 3 not in reads
    assert reads.count(1) == 2  # planning, and the fresh read of the apply step


async def test_organizer_bookings_of_transfer_planning_are_reused_for_the_lock_plan() -> None:
    env = LockEnv(club_access_transfers_enabled=True)
    env.person(1)
    env.person(2, unpaid=False)
    env.book("b1", start=hours(50))
    reads: list[int] = []
    original = env.booking_db.get_organizer_bookings

    async def counted(**kwargs: Any) -> Any:
        reads.append(kwargs["user_id"])
        return await original(**kwargs)

    env.booking_db.get_organizer_bookings = counted  # type: ignore[method-assign]

    await env.tick()

    assert reads == [1]


async def test_a_failing_item_does_not_stop_the_others() -> None:
    env = LockEnv()
    env.person(1)
    env.person(2)
    original = env.booking_db.set_locked_by_club

    async def flaky(**kwargs: Any) -> None:
        if kwargs["user_id"] == 1:
            msg = "database is gone"
            raise RuntimeError(msg)
        await original(**kwargs)

    env.booking_db.set_locked_by_club = flaky  # type: ignore[method-assign]

    with capture_logs() as logs:
        result = await env.tick()

    assert result == {**ZEROS, "club_locked": 1}
    assert env.flag(2) is True
    assert any("RuntimeError" in log["event"] for log in logs)
    assert not any("database is gone" in str(log) for log in logs)


async def test_keep_lock_is_asked_before_each_item_and_a_lost_lock_stops_the_step() -> None:
    env = LockEnv()
    env.person(1)
    env.person(2)
    answers = iter([True, True, False])  # the tick itself, the first item, then the lock is lost
    env.controller._keep_lock = AsyncMock(side_effect=lambda: next(answers, False))  # type: ignore[method-assign]  # noqa: SLF001

    result = await env.tick()

    assert result == {**ZEROS, "club_locked": 1}
    assert env.lock_writes == [(1, True)]


async def test_a_consultation_missed_by_planning_but_found_by_the_fresh_read_prevents_the_lock() -> None:
    env = LockEnv()
    env.person(1)
    env.drift = timedelta(minutes=5)
    # a consultation that starts between the tick's `now` and the fresh clock is running when the lock is applied
    env.book("b1", start=NOW + timedelta(minutes=2))
    env.booking_db.bookings[0] = replace(env.booking_db.bookings[0], end_time=NOW + timedelta(minutes=60))
    original = env.booking_db.get_organizer_bookings
    first = True

    async def planning_sees_nothing(**kwargs: Any) -> Any:
        nonlocal first
        if first:
            first = False
            return []
        return await original(**kwargs)

    env.booking_db.get_organizer_bookings = planning_sees_nothing  # type: ignore[method-assign]

    assert await env.tick() == ZEROS

    assert env.lock_writes == []


# Fix round 2.


async def test_a_pending_lock_whose_booking_write_never_happened_confirms_nothing_with_locks_off() -> None:
    env = LockEnv(club_access_locks_enabled=False)
    env.person(1)  # unpaid, B=F
    await env.own(1, lock_pending=True, lock_notice="unlock", lock_notice_since=NOW - MINUTE)

    await env.tick()

    assert env.chat() == []
    assert env.lock_row().lock_pending is True
    assert env.lock_row().lock_notice == "unlock"


async def test_a_pending_lock_that_cannot_be_planned_confirms_nothing() -> None:
    env = LockEnv()
    env.person(1)
    await env.own(1, lock_pending=True, lock_notice="unlock", lock_notice_since=NOW - MINUTE)

    async def broken(**_: Any) -> Any:
        raise RuntimeError

    env.booking_db.get_organizer_bookings = broken  # type: ignore[method-assign]

    await env.tick()

    assert env.chat() == []
    assert env.lock_row().lock_pending is True


async def test_a_new_lock_drops_an_old_notice_in_its_first_write() -> None:
    env = LockEnv()
    env.person(1)
    await env.add_state(1)
    await env.state_db.upsert_user(
        state=replace(env.state_db.user_rows[uid(1)], lock_notice="unlock", lock_notice_since=NOW - MINUTE),
    )
    env.fail_lock_write()

    await env.tick()

    row = env.lock_row()
    assert (row.lock_pending, row.lock_notice, row.lock_notice_since) == (True, None, None)


async def test_an_unlock_that_happened_is_announced_once_even_with_locks_off() -> None:
    for unpaid in (False, True):
        env = LockEnv(club_access_locks_enabled=False)
        env.person(1, unpaid=unpaid)  # B=F: the booking write of the unlock went through
        await env.own(1, lock_notice="unlock", lock_notice_since=NOW - MINUTE)

        await env.tick(NOW)
        await env.tick(minutes(1))

        assert env.chat() == [UNLOCKED]
        assert env.lock_row().locked_by_us is False
        assert env.lock_row().lock_notice is None
        assert env.lock_writes == []


async def test_a_late_unlock_gets_its_full_retry_period() -> None:
    env = LockEnv()
    env.person(1, unpaid=False, locked_by_club=True)
    await env.own(1, lock_notice="unlock", lock_notice_since=NOW - timedelta(hours=30))
    env.notifications.script_send_to_chat("failed")

    await env.tick(NOW)
    assert env.lock_row().lock_notice == "unlock"
    assert env.lock_row().lock_notice_since == NOW
    await env.tick(minutes(1))

    assert env.chat() == [UNLOCKED, UNLOCKED]
    assert env.admin_texts() == []


async def test_a_completed_unlock_of_a_psychologist_unpaid_again_is_announced_once_with_locks_on() -> None:
    env = LockEnv()
    env.person(1)  # unpaid, B=F: the unlock went through, its state write did not
    await env.own(1, lock_notice="unlock", lock_notice_since=NOW - MINUTE)

    await env.tick(NOW)
    assert env.chat() == [UNLOCKED]
    assert env.lock_writes == []
    await env.tick(minutes(1))

    assert env.chat()[0] == UNLOCKED
    assert env.chat().count(UNLOCKED) == 1
    assert env.chat()[1:] == [LOCKED]  # the re-lock follows its normal path
