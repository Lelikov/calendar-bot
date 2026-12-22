"""Every applied action of the club step is logged with the booking user's uuid, and nothing personal."""

from typing import Any

from structlog.testing import capture_logs

from app.dtos import ReassignOutcomeDTO
from tests.controllers.test_club_access_locks import LockEnv
from tests.controllers.test_club_access_transfers import TransferEnv, hours
from tests.controllers.test_club_access_windows import NOW, Env, make_access, uid


def actions(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [log for log in logs if "action" in log and log["log_level"] == "info"]


def named(logs: list[dict[str, Any]], action: str) -> list[dict[str, Any]]:
    return [log for log in actions(logs) if log["action"] == action]


async def test_a_window_write_is_logged_with_the_booking_user() -> None:
    env = Env()
    env.add_user(1)
    access = make_access(1)
    env.snapshot(access)

    with capture_logs() as logs:
        await env.run(NOW)

    [line] = named(logs, "write_windows")
    assert line["booking_user_uuid"] == uid(1)
    assert line["outcome"] == "applied"


async def test_a_window_clear_is_logged_as_a_clear() -> None:
    env = Env()
    env.add_user(1, club_unpaid_from=NOW)
    env.snapshot(make_access(1, unpaid_from=None, freeze_starts_at=None, freeze_ends_at=None))

    with capture_logs() as logs:
        await env.run(NOW)

    [line] = named(logs, "clear_windows")
    assert line["booking_user_uuid"] == uid(1)


async def test_cleanup_of_an_unlinked_user_is_logged() -> None:
    env = Env()
    env.add_user(1, club_unpaid_from=NOW)
    await env.add_state(1)
    env.snapshot()
    env.club.set_check(uid(1), None)

    with capture_logs() as logs:
        await env.run(NOW)

    [line] = named(logs, "cleanup_unlinked")
    assert line["booking_user_uuid"] == uid(1)


async def test_warning_hand_over_attempt_and_its_outcome_are_logged() -> None:
    env = TransferEnv()
    env.person(1)
    env.person(2, unpaid=False)
    env.book()

    with capture_logs() as logs:
        await env.tick()
    [warned] = named(logs, "warning_sent")
    assert (warned["booking_user_uuid"], warned["booking_uid"], warned["outcome"]) == (uid(1), "b1", "delivered")

    due = env.row().transfer_not_before
    env.hand_over()
    with capture_logs() as logs:
        await env.tick(due)

    [started] = named(logs, "transfer_attempt_started")
    assert (started["booking_user_uuid"], started["booking_uid"]) == (uid(1), "b1")
    [finished] = named(logs, "transfer_attempt_outcome")
    assert (finished["booking_uid"], finished["outcome"]) == ("b1", "reassigned")
    [closed] = named(logs, "close_row")
    assert (closed["booking_user_uuid"], closed["booking_uid"], closed["reason"]) == (uid(1), "b1", "transferred")


async def test_a_refused_attempt_is_logged_with_its_reason() -> None:
    env = TransferEnv()
    env.person(1)
    env.person(2, unpaid=False)
    env.book()
    await env.tick()
    due = env.row().transfer_not_before
    env.reassign.script_reassign(ReassignOutcomeDTO(outcome="refused", reason="no_candidate"))

    with capture_logs() as logs:
        await env.tick(due)

    [finished] = named(logs, "transfer_attempt_outcome")
    assert (finished["outcome"], finished["reason"]) == ("refused", "no_candidate")


async def test_a_keep_notice_is_logged() -> None:
    env = TransferEnv()
    env.person(1)
    env.book(event_type_id=99)

    with capture_logs() as logs:
        await env.tick()

    [line] = named(logs, "keep_notice_sent")
    assert (line["booking_user_uuid"], line["booking_uid"]) == (uid(1), "b1")


async def test_lock_and_unlock_are_logged() -> None:
    env = LockEnv()
    env.person(1)

    with capture_logs() as logs:
        await env.tick(NOW)
    [locked] = named(logs, "lock")
    assert locked["booking_user_uuid"] == uid(1)

    env.pay(1)
    with capture_logs() as logs:
        await env.tick(hours(0.1))
    [unlocked] = named(logs, "unlock")
    assert unlocked["booking_user_uuid"] == uid(1)


async def test_a_reconciliation_is_logged() -> None:
    env = LockEnv()
    env.person(1, unpaid=False)
    await env.own(1)

    with capture_logs() as logs:
        await env.tick()

    [line] = named(logs, "reconcile_lock")
    assert line["booking_user_uuid"] == uid(1)


async def test_no_log_line_carries_a_name_an_email_a_chat_or_a_message_text() -> None:
    env = LockEnv(club_access_transfers_enabled=True)
    env.person(1)
    env.person(2, unpaid=False)
    env.book()

    with capture_logs() as logs:
        await env.tick()
        due = env.row().transfer_not_before
        env.hand_over()
        await env.tick(due)
        env.pay(2)
        await env.tick(due)

    assert actions(logs)
    dumped = repr(logs)
    for user in env.booking_db.users.values():
        assert user.email not in dumped
        assert user.name not in dumped
    assert not any("chat_id" in line or "email" in line or "text" in line for line in logs)
    for message in env.notifications.sent:
        assert message.text not in dumped
