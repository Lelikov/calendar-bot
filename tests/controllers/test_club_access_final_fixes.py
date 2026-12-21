"""The final fix wave of the club step.

Fork configuration, unanswered hand-overs, paused transfers, keep notices for given-up promises, and rows that no
longer matter. Through the public `run` on fakes.
"""

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from structlog.testing import capture_logs

from app.controllers.club_access_messages import keep_notice
from app.dtos import ClubBookingStateDTO
from app.interfaces.club_access import BookingReassignError
from tests.controllers.test_club_access_transfers import (
    COMMERCIAL,
    MINUTE,
    TransferEnv,
    hours,
    moved,
    outcome,
    refused,
    warn_and_get_due,
)
from tests.controllers.test_club_access_windows import NOW, uid


INCOMPLETE = "Передача консультации не завершена"
DEADLINE = hours(26)  # start in 50 hours, deadline 24 hours before it


@pytest.fixture
def env() -> TransferEnv:
    env = TransferEnv()
    env.person(1)
    env.person(2, unpaid=False)
    return env


def incomplete_alerts(env: TransferEnv) -> list[str]:
    return [text for text in env.admin_texts() if INCOMPLETE in text]


def keep_text(env: TransferEnv, *, reason: str = "unpaid") -> str:
    return keep_notice(
        booking=env.booking(),
        reason=reason,  # type: ignore[arg-type]
        time_zone="Europe/Moscow",
        booking_host_url=env.settings.booking_host_url,
    )


async def promised_row(env: TransferEnv, *, booking_uid: str = "b1", delivered: bool = True) -> None:
    await env.state_db.insert_booking_state(
        state=ClubBookingStateDTO(
            booking_uid=booking_uid,
            booking_user_uuid=uid(1),
            decision="transfer",
            transfer_not_before=hours(20),
            first_message_at=NOW,
            message_delivered=delivered,
        ),
    )


# Item 2: the fork's address and token


@pytest.mark.parametrize(
    ("url", "token"),
    [("", "secret"), ("   ", "secret"), ("https://booking.test", None), ("https://booking.test", "  ")],
)
async def test_transfers_without_the_fork_url_or_token_are_paused_before_any_attempt(
    url: str,
    token: str | None,
) -> None:
    env = TransferEnv(booking_service_url=url, booking_service_token=SecretStr(token) if token is not None else None)
    env.person(1)
    env.person(2, unpaid=False)
    env.book()

    with capture_logs() as logs:
        await env.tick()
        await env.tick(hours(20))

    assert env.fork_calls() == []
    assert env.state_db.transfers == {}
    assert env.to_chat(1) == []
    errors = [log for log in logs if log["log_level"] == "error" and "booking service URL or token" in log["event"]]
    assert len(errors) == 2  # one per tick


async def test_the_fork_configuration_is_not_an_error_in_dry_mode() -> None:
    env = TransferEnv(booking_service_url="", club_access_dry_run=True)
    env.person(1)
    env.book()

    with capture_logs() as logs:
        await env.tick()

    assert not any("booking service URL or token" in log["event"] for log in logs)


# Item 3: a hand-over that is never answered


async def test_a_hand_over_the_fork_never_answers_alerts_once_after_the_deadline(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.reassign.set_result("b1:k1", BookingReassignError("401"))
    env.reassign.set_cancel("b1:k1", BookingReassignError("401"))
    await env.tick(due)

    for moment in (hours(25), DEADLINE - MINUTE):
        await env.tick(moment)
    assert incomplete_alerts(env) == []

    for step in (0, 1, 2, 30):
        await env.tick(DEADLINE + step * MINUTE)

    [text] = incomplete_alerts(env)
    assert "attempt_key=b1:k1" in text
    assert "booking_uid=b1" in text
    assert env.state_db.transfers["b1:k1"].status == "open"
    assert [call.method for call in env.fork_calls()].count("result") >= 5  # recovery keeps asking


async def test_an_alert_that_was_not_delivered_is_sent_again_on_a_later_tick(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.reassign.set_result("b1:k1", BookingReassignError("timeout"))
    env.reassign.set_cancel("b1:k1", BookingReassignError("timeout"))
    await env.tick(due)
    env.notifications.script_send_to_chat("failed")

    await env.tick(DEADLINE)
    await env.tick(DEADLINE + MINUTE)
    await env.tick(DEADLINE + 2 * MINUTE)

    assert len(incomplete_alerts(env)) == 2  # the first one failed, the second is the delivered one, the third is not


async def test_a_hand_over_resolved_before_the_deadline_never_alerts(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.reassign.set_result("b1:k1", BookingReassignError("401"), refused("no_candidate"))
    await env.tick(due)
    await env.tick(due + MINUTE)  # the first answer of the fork is an error
    await env.tick(due + 2 * MINUTE)
    assert env.state_db.transfers["b1:k1"].status == "refused"

    await env.tick(DEADLINE + MINUTE)

    assert incomplete_alerts(env) == []


async def test_a_reassigned_row_without_a_target_user_alerts_once_after_the_deadline(env: TransferEnv) -> None:
    env.book()
    await env.seed_transfer("b1:k9", status="reassigned", result_version=4, finished_at=NOW)

    await env.tick(DEADLINE - MINUTE)
    assert incomplete_alerts(env) == []
    for step in (0, 1, 2):
        await env.tick(DEADLINE + step * MINUTE)

    [text] = incomplete_alerts(env)
    assert "attempt_key=b1:k9" in text


async def test_a_malformed_reassigned_answer_is_an_unanswered_attempt(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("malformed: reassigned without toUserUuid"))
    env.reassign.set_result("b1:k1", BookingReassignError("malformed"))
    env.reassign.set_cancel("b1:k1", BookingReassignError("malformed"))
    await env.tick(due)

    for step in (0, 1, 2):
        await env.tick(DEADLINE + step * MINUTE)

    assert len(incomplete_alerts(env)) == 1
    assert env.state_db.transfers["b1:k1"].status == "open"


# Item 4: paused transfers still close what was promised


@pytest.mark.parametrize(
    "paused",
    [
        {"club_access_windows_enabled": False},
        {"booking_service_user_id": None},
        {"booking_service_url": ""},
        {"admin_chat_ids": []},
    ],
    ids=["windows_off_first", "no_service_user", "no_fork_url", "no_admin_chats"],
)
async def test_a_paused_transfer_still_closes_a_promise_past_its_deadline(paused: dict[str, Any]) -> None:
    env = TransferEnv(**paused)
    env.person(1)
    env.person(2, unpaid=False)
    env.book()
    await promised_row(env)

    await env.tick(DEADLINE - MINUTE)
    assert env.row().closed_at is None

    await env.tick(DEADLINE + timedelta(seconds=35))
    await env.tick(DEADLINE + MINUTE)

    assert (env.row().closed_reason, env.row().closed_detail) == ("deadline_missed", "unpaid")
    assert env.fork_calls() == []
    assert env.state_db.transfers == {}
    if paused.get("admin_chat_ids") != []:
        assert len([text for text in env.admin_texts() if "Истёк срок передачи" in text]) == 1


async def test_a_paused_transfer_makes_no_new_decision() -> None:
    env = TransferEnv(booking_service_url="")
    env.person(1)
    env.book()

    await env.tick()

    assert env.row() is None
    assert env.to_chat(1) == []


async def test_dry_mode_with_paused_transfers_closes_nothing() -> None:
    env = TransferEnv(club_access_windows_enabled=False, club_access_dry_run=True)
    env.person(1)
    env.book()
    await promised_row(env)

    await env.tick(DEADLINE + MINUTE)

    assert env.row().closed_at is None
    assert env.to_chat(1) == []
    assert env.admin_texts() == []


# Item 5: the keep notice when a promised hand-over is given up


async def test_a_missed_deadline_tells_the_psychologist_the_booking_stays_once(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    before = len(env.to_chat(1))

    await env.tick(DEADLINE + timedelta(seconds=35))
    await env.tick(DEADLINE + MINUTE)
    await env.tick(DEADLINE + 2 * MINUTE)

    assert env.to_chat(1)[before:] == [keep_text(env)]


async def test_switching_transfers_off_tells_the_psychologist_the_booking_stays_once(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    before = len(env.to_chat(1))
    env.settings.club_access_transfers_enabled = False

    await env.tick(NOW + MINUTE)
    await env.tick(NOW + 2 * MINUTE)

    assert env.row().closed_reason == "switch_off"
    assert env.to_chat(1)[before:] == [keep_text(env)]


async def test_giving_up_after_a_too_late_refusal_tells_the_psychologist(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    before = len(env.to_chat(1))
    env.reassign.script_reassign(refused("too_late"))

    await env.tick(due)

    assert env.to_chat(1)[before:] == [keep_text(env)]


@pytest.mark.parametrize("reason", ["commercial", "not_permitted"])
async def test_a_refusal_that_keeps_the_booking_tells_the_psychologist(env: TransferEnv, reason: str) -> None:
    due = await warn_and_get_due(env)
    before = len(env.to_chat(1))
    env.reassign.script_reassign(refused(reason))

    await env.tick(due)

    assert env.to_chat(1)[before:] == [keep_text(env)]


async def test_a_failed_keep_notice_is_retried_until_it_is_delivered(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    before = len(env.to_chat(1))
    env.settings.club_access_transfers_enabled = False
    env.notifications.script_send_to_chat("delivered", "failed")  # the admin alert, then the keep notice

    await env.tick(NOW + MINUTE)
    await env.tick(NOW + 2 * MINUTE)
    await env.tick(NOW + 3 * MINUTE)

    assert env.to_chat(1)[before:] == [keep_text(env)] * 2


async def test_no_keep_notice_once_the_consultation_has_started(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    before = len(env.to_chat(1))
    env.settings.club_access_transfers_enabled = False

    await env.tick(hours(50) + 10 * MINUTE)  # running: still the psychologist's, no longer a hand-over

    assert env.row().closed_reason == "switch_off"
    assert env.to_chat(1)[before:] == []


async def test_no_keep_notice_when_the_psychologist_is_no_longer_the_organizer(env: TransferEnv) -> None:
    env.book()
    await promised_row(env)
    env.move("b1", to=2, version=4)
    await env.state_db.close_booking_state(
        booking_uid="b1",
        booking_user_uuid=uid(1),
        reason="deadline_missed",
        now=NOW,
        detail="unpaid",
    )

    await env.tick(NOW + MINUTE)
    await env.tick(NOW + 2 * MINUTE)

    assert env.to_chat(1) == []


async def test_no_keep_notice_when_the_warning_never_reached_the_psychologist(env: TransferEnv) -> None:
    env.notifications.script_send_to_chat("no_chat")
    await warn_and_get_due(env)
    before = len(env.to_chat(1))

    await env.tick(DEADLINE + MINUTE)

    assert env.row().closed_reason == "deadline_missed"
    assert env.to_chat(1)[before:] == []


async def test_an_unlinked_psychologist_gets_no_message(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    before = len(env.to_chat(1))
    del env.accesses[1]
    env.club.set_check(uid(1), None)

    await env.tick(NOW + MINUTE)

    assert env.row().closed_reason == "unlinked"
    assert env.to_chat(1)[before:] == []


async def test_a_paid_row_gets_no_keep_notice(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    before = len(env.to_chat(1))
    env.pay(1)

    await env.tick(NOW + MINUTE)

    assert env.row().closed_reason == "paid"
    assert env.to_chat(1)[before:] == []


# Item 7: rows that no longer matter are closed silently


async def switched_off(env: TransferEnv) -> int:
    await warn_and_get_due(env)
    env.settings.club_access_transfers_enabled = False
    return len(env.to_chat(1))


async def test_switch_off_closes_a_cancelled_booking_silently(env: TransferEnv) -> None:
    before = await switched_off(env)
    env.booking_db.bookings[0] = replace(env.booking(), status="cancelled")

    await env.tick(NOW + MINUTE)

    assert env.row().closed_reason == "booking_gone"
    assert env.admin_texts() == []
    assert env.to_chat(1)[before:] == []


async def test_switch_off_closes_a_booking_moved_to_another_psychologist_silently(env: TransferEnv) -> None:
    before = await switched_off(env)
    env.move("b1", to=2, version=4)

    await env.tick(NOW + MINUTE)

    assert env.row().closed_reason == "booking_gone"
    assert env.admin_texts() == []
    assert env.to_chat(1)[before:] == []


async def test_switch_off_closes_a_consultation_that_is_over_silently(env: TransferEnv) -> None:
    before = await switched_off(env)

    await env.tick(hours(52))

    assert env.row().closed_reason == "booking_gone"
    assert env.admin_texts() == []
    assert env.to_chat(1)[before:] == []


async def test_switch_off_still_alerts_for_a_booking_that_is_there(env: TransferEnv) -> None:
    await switched_off(env)

    await env.tick(NOW + MINUTE)

    assert env.row().closed_reason == "switch_off"
    assert len(env.admin_texts()) == 1


@pytest.mark.parametrize("how", ["cancelled", "moved", "over"])
async def test_a_kept_row_is_closed_when_its_booking_is_gone_and_is_not_read_again(
    env: TransferEnv,
    how: str,
) -> None:
    env.book(event_type_id=COMMERCIAL)
    await env.tick()
    assert env.row().decision == "keep"
    assert env.row().closed_at is None
    env.pay(1)
    if how == "cancelled":
        env.booking_db.bookings[0] = replace(env.booking(), status="cancelled")
    if how == "moved":
        env.move("b1", to=2, version=4)
    when = hours(52) if how == "over" else NOW + MINUTE

    await env.tick(when)

    assert env.row().closed_reason == "booking_gone"
    reads: list[int] = []
    original = env.booking_db.get_organizer_bookings

    async def counting(**kwargs: Any) -> Any:
        reads.append(kwargs["user_id"])
        return await original(**kwargs)

    env.booking_db.get_organizer_bookings = counting  # type: ignore[method-assign]
    await env.tick(when + MINUTE)
    assert reads == []


async def test_a_kept_row_of_a_booking_that_is_still_there_stays_open(env: TransferEnv) -> None:
    env.book(event_type_id=COMMERCIAL)
    await env.tick()

    await env.tick(NOW + MINUTE)

    assert env.row().closed_at is None


async def test_a_booking_in_the_middle_of_a_hand_over_is_not_closed_as_gone(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    await env.seed_transfer("b1:k9")
    env.reassign.set_result("b1:k9", outcome("in_progress"))
    env.move("b1", to=2, version=4, by=900)

    await env.tick(NOW + MINUTE)

    assert env.row().closed_at is None


# Re-review: no closing that owes the keep notice while a hand-over is unfinished


async def open_attempt_then_switch_off(env: TransferEnv) -> datetime:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.reassign.set_result("b1:k1", outcome("in_progress"))
    await env.tick(due)
    assert env.state_db.transfers["b1:k1"].status == "open"
    env.settings.club_access_transfers_enabled = False
    return due


def switch_off_alerts(env: TransferEnv) -> list[str]:
    return [text for text in env.admin_texts() if "Истёк срок передачи" in text or "остаётся за первоначальным" in text]


async def test_switch_off_leaves_a_row_with_an_open_attempt_until_the_fork_answers_reassigned(
    env: TransferEnv,
) -> None:
    due = await open_attempt_then_switch_off(env)
    before = len(env.to_chat(1))

    await env.tick(due + MINUTE)
    await env.tick(due + 2 * MINUTE)

    assert env.row().closed_at is None
    assert env.to_chat(1)[before:] == []
    assert switch_off_alerts(env) == []

    env.move("b1", to=2, version=4)  # the fork moved the booking after the timeout
    env.reassign.set_result("b1:k1", moved())
    await env.tick(due + 3 * MINUTE)
    await env.tick(due + 4 * MINUTE)

    assert env.row().closed_reason == "transferred"
    assert [text for text in env.to_chat(1)[before:] if "передана" in text] == env.to_chat(1)[before:]
    assert len(env.to_chat(1)[before:]) == 1
    assert switch_off_alerts(env) == []


async def test_switch_off_closes_with_one_notice_and_one_alert_when_the_open_attempt_is_refused(
    env: TransferEnv,
) -> None:
    due = await open_attempt_then_switch_off(env)
    before = len(env.to_chat(1))

    await env.tick(due + MINUTE)
    assert env.row().closed_at is None
    assert env.to_chat(1)[before:] == []
    env.reassign.set_result("b1:k1", refused("booking_changed"))
    await env.tick(due + MINUTE + MINUTE // 2)
    await env.tick(due + 2 * MINUTE)
    await env.tick(due + 3 * MINUTE)

    assert env.row().closed_reason == "switch_off"
    assert env.to_chat(1)[before:] == [keep_text(env)]
    assert len(switch_off_alerts(env)) == 1


@pytest.mark.parametrize("reason", ["deadline_missed", "switch_off", "commercial", "not_permitted"])
@pytest.mark.parametrize("pending", ["open", "reassigned"])
async def test_no_closing_that_owes_the_keep_notice_goes_through_while_a_hand_over_is_unfinished(
    env: TransferEnv,
    reason: str,
    pending: str,
) -> None:
    await promised_row(env)
    env.book()
    await env.seed_transfer("b1:k9", status=pending, finished_at=None if pending == "open" else NOW)

    await env.controller._close_booking_row(  # noqa: SLF001
        booking_uid="b1",
        user_uuid=uid(1),
        reason=reason,
        now=NOW,
    )

    assert env.row().closed_at is None


async def test_a_closing_without_a_notice_still_goes_through_the_shared_helper(env: TransferEnv) -> None:
    await promised_row(env)
    env.book()
    await env.seed_transfer("b1:k9", status="reassigned", result_version=4, finished_at=NOW)

    await env.controller._close_booking_row(  # noqa: SLF001
        booking_uid="b1",
        user_uuid=uid(1),
        reason="transferred",
        now=NOW,
    )

    assert env.row().closed_reason == "transferred"


# Re-review: the unanswered-attempt alert and the completer's alert are both delivered


async def test_an_unanswered_attempt_alert_does_not_hide_the_completers_alert(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.reassign.set_result("b1:k1", BookingReassignError("401"))
    env.reassign.set_cancel("b1:k1", BookingReassignError("401"))
    await env.tick(due)
    await env.tick(DEADLINE + MINUTE)
    assert len(incomplete_alerts(env)) == 1

    # The fork answers at last, but only after the start: the completer gives up the missing notices, with its alert.
    env.reassign.set_result("b1:k1", moved())
    await env.tick(hours(50) + MINUTE)
    await env.tick(hours(50) + 2 * MINUTE)

    assert len(incomplete_alerts(env)) == 2
