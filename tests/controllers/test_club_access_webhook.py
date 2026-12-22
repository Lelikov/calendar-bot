"""The reassignment webhook against the club hand-overs: the real BookingController, completer and step on fakes.

Every scenario starts with an actual webhook call, so the handler's club branches (the open attempt, the transfer
that owns the current version, an older unfinished transfer) are driven the way production drives them.
"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.clients.zoom_client.exceptions import ZoomError
from app.dtos import BookingDTO, TriggerEvent
from app.interfaces.club_access import BookingReassignError
from tests.controllers.test_booking import Env as BookingEnv
from tests.controllers.test_booking import make_event
from tests.controllers.test_club_access_transfers import (
    MINUTE,
    NOW,
    RealParts,
    TransferEnv,
    moved,
    outcome,
    refused,
    uid,
)
from tests.factories import make_booking, make_settings, make_user


SERVICE = 9
LINK = "https://short.test/b1"
WEBHOOK = make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED, uid="b1")


async def webhook_env(**settings: Any) -> tuple[TransferEnv, RealParts]:
    env = TransferEnv(**{"booking_service_user_id": SERVICE, **settings})
    env.person(1)
    env.person(2, unpaid=False)
    env.person(3, unpaid=False)
    env.person(SERVICE, unpaid=False)
    env.book(version=3)
    parts = RealParts(env)
    await parts.publish_links()
    env.rewire(meeting=parts.meeting, booking_controller=parts.booking_controller, completer=parts.completer)
    await env.tick()  # the warning and the club row of the booking
    return env, parts


async def open_attempt(env: TransferEnv, *, key: str = "b1:k1", result: Any = None) -> None:
    """Leave the bot's command out and the booking moved to the stand-in of the service user."""
    await env.seed_transfer(key)
    env.reassign.set_result(key, result or moved(2, 4))
    env.move("b1", to=2, version=4, by=SERVICE)


async def hand_over_by_hand(env: TransferEnv) -> None:
    """Move the booking A -> C by an administrator, while the bot's attempt is open."""
    env.move("b1", to=3, version=5, by=1)


async def webhook(parts: RealParts) -> None:
    await parts.booking_controller.handle_booking(WEBHOOK)


def ordinary(parts: RealParts) -> list[tuple[int, TriggerEvent, str | None]]:
    return [
        (call.kwargs["user"].id, call.kwargs["trigger_event"], call.kwargs["meeting_url"])
        for call in parts.booking_notifications.notify_organizer.await_args_list
    ]


def new_hosts(env: TransferEnv) -> list[tuple[int, str | None]]:
    return [(call.user.id, call.meeting_url) for call in env.notifications.new_organizer_calls]


def everything_sent(env: TransferEnv, parts: RealParts) -> tuple[Any, ...]:
    """All that anybody was told, in every channel; two equal snapshots mean nothing new went out."""
    return (
        [(message.chat_id, message.text) for message in env.notifications.sent],
        new_hosts(env),
        ordinary(parts),
        parts.registrants(),
    )


async def pending(env: TransferEnv) -> list[int]:
    return [row.assignment_version for row in await env.state_db.pending_reassigns()]


# The hand-over made by the bot


async def test_club_transfer_notifies_previous_and_new_host_not_the_service_user() -> None:
    env, parts = await webhook_env()
    warned = len(env.to_chat(1))
    await open_attempt(env)

    await webhook(parts)

    assert len(env.to_chat(1)) == warned + 1  # the previous psychologist: the hand-over notice
    assert new_hosts(env) == [(2, LINK)]
    assert env.to_chat(SERVICE) == []
    assert env.to_chat(2) == []
    assert ordinary(parts) == []  # the ordinary path never ran over the hand-over
    assert parts.registrants() == ["u2@example.test"]
    assert parts.organizer_email() == "u2@example.test"
    assert env.row().closed_reason == "transferred"
    stored = env.state_db.transfers["b1:k1"]
    assert (stored.status, stored.result_version, stored.completed_at is not None) == ("reassigned", 4, True)
    assert [call.method for call in env.fork_calls()] == ["result"]


async def test_webhook_before_the_command_answer_does_not_take_the_ordinary_path() -> None:
    env, parts = await webhook_env()
    due = env.row().transfer_not_before
    assert due is not None
    warned = len(env.to_chat(1))
    env.hand_over(to=2, version=4, by=SERVICE)
    env.reassign.set_result("b1:k1", moved(2, 4))
    moved_booking = asyncio.Event()
    release = asyncio.Event()
    inner = env.reassign.reassign

    async def slow_answer(**kwargs: Any) -> Any:
        answer = await inner(**kwargs)  # the booking system has moved the booking by now
        moved_booking.set()
        await release.wait()
        return answer

    env.reassign.reassign = slow_answer  # type: ignore[method-assign]
    tick = asyncio.create_task(env.tick(due))
    await moved_booking.wait()

    await webhook(parts)
    during = everything_sent(env, parts)
    release.set()
    await tick

    assert env.to_chat(SERVICE) == []
    assert len(env.to_chat(1)) == warned + 1
    assert new_hosts(env) == [(2, LINK)]
    assert ordinary(parts) == []
    assert everything_sent(env, parts) == during  # the late command answer adds nothing
    assert env.state_db.transfers["b1:k1"].completed_at is not None
    assert env.row().closed_reason == "transferred"


@pytest.mark.parametrize(
    "answer",
    [
        BookingReassignError("down"),
        outcome("in_progress"),
        outcome("unknown"),
        refused("booking_changed"),
        outcome("cancelled"),
    ],
    ids=["unavailable", "in_progress", "unknown", "refused", "cancelled"],
)
async def test_webhook_with_open_attempt_and_unavailable_result_is_deferred(answer: Any) -> None:
    env, parts = await webhook_env()
    await open_attempt(env, result=answer)
    sent = everything_sent(env, parts)

    await webhook(parts)

    assert await pending(env) == [4]
    assert env.state_db.transfers["b1:k1"].status == "open"  # recovery owns finishing or cancelling the attempt
    assert [call.method for call in env.fork_calls()] == ["result"]
    assert everything_sent(env, parts) == sent
    assert ordinary(parts) == []


async def test_manual_reassignment_while_an_attempt_is_open_is_processed_after_reconciliation() -> None:
    env, parts = await webhook_env()
    await env.seed_transfer("b1:k1")
    env.reassign.set_result("b1:k1", BookingReassignError("down"))
    await hand_over_by_hand(env)

    await webhook(parts)

    assert await pending(env) == [5]
    assert ordinary(parts) == []
    env.reassign.set_result("b1:k1", refused("booking_changed"))

    first = await env.tick(NOW + MINUTE)
    second = await env.tick(NOW + 2 * MINUTE)

    assert first["club_transferred"] == 0
    assert env.state_db.transfers["b1:k1"].status == "refused"
    assert parts.organizer_email() == "u3@example.test"
    assert parts.registrants() == ["u3@example.test"]
    assert ordinary(parts) == [(1, TriggerEvent.BOOKING_CANCELLED, None), (3, TriggerEvent.BOOKING_CREATED, LINK)]
    assert await pending(env) == []
    assert second["club_transferred"] == 0
    assert len(ordinary(parts)) == 2


async def test_deferred_manual_reassignment_survives_refusal_and_restart() -> None:
    env, parts = await webhook_env()
    await env.seed_transfer("b1:k9")
    env.reassign.set_result("b1:k9", outcome("in_progress"))
    await hand_over_by_hand(env)

    await webhook(parts)  # deferred: the attempt is not finished yet
    env.reassign.set_result("b1:k9", refused("booking_changed"))
    env.rewire()  # the process restarted: new controllers on the same state

    first = await env.tick(NOW + MINUTE)
    second = await env.tick(NOW + 2 * MINUTE)

    assert first["club_transferred"] == 0
    assert parts.organizer_email() == "u3@example.test"
    assert parts.registrants() == ["u3@example.test"]
    assert parts.links_sent_to() == [(3, LINK)]
    assert second["club_transferred"] == 0
    assert await pending(env) == []
    assert len(ordinary(parts)) == 2  # told the previous psychologist it left, told C it came


# Repeats and races


async def test_repeated_webhook_sends_nothing_new() -> None:
    env, parts = await webhook_env()
    await open_attempt(env)
    await webhook(parts)
    assert new_hosts(env) == [(2, LINK)]  # the club path was taken ...
    assert ordinary(parts) == []  # ... and the ordinary path was not
    sent = everything_sent(env, parts)
    calls = len(env.fork_calls())

    await webhook(parts)
    await webhook(parts)

    assert everything_sent(env, parts) == sent
    assert len(env.fork_calls()) == calls  # the transfer is stored: the booking system is not asked again


async def test_webhook_after_recovery_sends_nothing_new() -> None:
    env, parts = await webhook_env()
    await open_attempt(env)
    result = await env.tick(NOW + MINUTE)
    assert result["club_transferred"] == 1
    sent = everything_sent(env, parts)

    await webhook(parts)

    assert everything_sent(env, parts) == sent
    assert new_hosts(env) == [(2, LINK)]
    assert env.to_chat(SERVICE) == []


async def test_webhook_and_tick_completing_the_same_transfer_send_each_message_once() -> None:
    env, parts = await webhook_env()
    warned = len(env.to_chat(1))
    await open_attempt(env)
    entered = asyncio.Event()
    release = asyncio.Event()
    send = env.notifications.send_to_chat
    stalled = False

    async def stall_first_notice(*, chat_id: int, text: str, **options: Any) -> Any:
        nonlocal stalled
        if not stalled and chat_id == 10:
            stalled = True
            entered.set()
            await release.wait()
        return await send(chat_id=chat_id, text=text, **options)

    env.notifications.send_to_chat = stall_first_notice  # type: ignore[method-assign]
    handler = asyncio.create_task(webhook(parts))
    await entered.wait()  # the webhook holds the booking lock and is inside the notice to the previous host

    tick = asyncio.create_task(env.tick(NOW + MINUTE))
    for _ in range(20):
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(handler, tick)

    assert len(env.to_chat(1)) == warned + 1
    assert new_hosts(env) == [(2, LINK)]
    assert parts.registrants() == ["u2@example.test"]
    assert ordinary(parts) == []
    assert env.state_db.transfers["b1:k1"].completed_at is not None


async def test_finish_transfer_returning_false_follows_the_status_somebody_else_stored() -> None:
    env, parts = await webhook_env()
    warned = len(env.to_chat(1))
    await open_attempt(env)
    finish = env.state_db.finish_transfer

    async def lost_race(**kwargs: Any) -> bool:
        await finish(**kwargs)  # recovery recorded the same result a moment earlier
        return False

    env.state_db.finish_transfer = lost_race  # type: ignore[method-assign]

    await webhook(parts)

    assert len(env.to_chat(1)) == warned + 1
    assert new_hosts(env) == [(2, LINK)]
    assert ordinary(parts) == []
    assert env.state_db.transfers["b1:k1"].completed_at is not None


async def test_finish_transfer_returning_false_with_a_refusal_stored_defers() -> None:
    env, parts = await webhook_env()
    await open_attempt(env)
    finish = env.state_db.finish_transfer

    async def refused_meanwhile(**kwargs: Any) -> bool:
        await finish(**{**kwargs, "status": "refused", "reason": "booking_changed", "to_user_uuid": None})
        return False

    env.state_db.finish_transfer = refused_meanwhile  # type: ignore[method-assign]
    sent = everything_sent(env, parts)

    await webhook(parts)

    assert await pending(env) == [4]
    assert everything_sent(env, parts) == sent
    assert env.state_db.transfers["b1:k1"].status == "refused"


# Older unfinished transfers: a second hand-over over an unfinished one


async def unfinished_transfer_then_manual_change(env: TransferEnv) -> None:
    """Store A -> B by the bot (not completed), then move B -> C by hand; only the second webhook came."""
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4, finished_at=NOW)
    env.move("b1", to=3, version=5, by=2)


async def test_manual_reassignment_during_unfinished_club_transfer_is_processed() -> None:
    env, parts = await webhook_env()
    warned = len(env.to_chat(1))
    await unfinished_transfer_then_manual_change(env)

    await webhook(parts)
    await webhook(parts)
    await env.tick(NOW + MINUTE)

    stale = env.state_db.transfers["b1:seed"]
    assert (stale.skipped_stale, stale.completed_at is not None) == (True, True)
    assert parts.organizer_email() == "u3@example.test"
    assert parts.registrants() == ["u3@example.test"]  # the stale host B was never registered
    assert parts.links_sent_to() == [(3, LINK)]
    assert env.notifications.new_organizer_calls == []
    assert len(env.to_chat(1)) == warned + 1
    assert len(ordinary(parts)) == 2
    assert await pending(env) == []


async def test_stale_operation_does_not_touch_zoom_or_new_host_after_a_manual_second_hand_over() -> None:
    env, parts = await webhook_env()
    await unfinished_transfer_then_manual_change(env)

    await webhook(parts)

    assert parts.registrants() == ["u3@example.test"]
    assert [(user, link) for user, _event, link in ordinary(parts) if link] == [(3, LINK)]
    assert new_hosts(env) == []
    assert env.to_chat(2) == []  # B never got a link and the stale transfer did not mention B again


async def test_stale_operation_does_not_touch_zoom_or_new_host_after_an_automatic_second_hand_over() -> None:
    env, parts = await webhook_env()
    warned_b = len(env.to_chat(2))
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4, finished_at=NOW)
    await env.seed_transfer(
        "b1:second",
        from_user_uuid=uid(2),
        expected_version=4,
        status="reassigned",
        to_user_uuid=uid(3),
        result_version=5,
        finished_at=NOW,
    )
    env.move("b1", to=3, version=5, by=SERVICE)

    await webhook(parts)
    await env.tick(NOW + MINUTE)
    await env.tick(NOW + 2 * MINUTE)

    assert parts.registrants() == ["u3@example.test"]
    assert new_hosts(env) == [(3, LINK)]  # C once; B never; the stale transfer sent nobody a link
    assert ordinary(parts) == []
    assert len(env.to_chat(2)) == warned_b + 1  # B: only the notice that the booking moved on
    assert env.to_chat(SERVICE) == []
    assert env.state_db.transfers["b1:seed"].completed_at is not None
    assert env.state_db.transfers["b1:second"].completed_at is not None
    assert await pending(env) == []


async def test_ordinary_path_that_could_not_finish_keeps_the_pending_row() -> None:
    env, parts = await webhook_env()
    await unfinished_transfer_then_manual_change(env)
    parts.zoom_client.failures["add_registrant"] = ZoomError("down")

    await webhook(parts)

    assert await pending(env) == [5]  # queued by the stale transfer and not cleared: Zoom did not finish
    del parts.zoom_client.failures["add_registrant"]
    await env.tick(NOW + MINUTE)

    assert await pending(env) == []
    assert parts.organizer_email() == "u3@example.test"


# Configuration and failures


async def test_club_branches_do_not_run_when_the_club_step_is_off() -> None:
    booking = make_booking(user=make_user(), reassign_by_id=7, assignment_version=2)
    env = BookingEnv(booking)
    state, reassign = AsyncMock(), AsyncMock()
    env.controller.club_state_db = state
    env.controller.reassign_client = reassign
    env.controller.transfer_completer = AsyncMock()

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED))

    assert state.mock_calls == []
    assert reassign.mock_calls == []
    env.meeting.reassign_organizer.assert_awaited_once()
    assert env.controller.transfer_completer.mock_calls == []


async def test_booking_without_an_assignment_version_takes_the_ordinary_path() -> None:
    booking: BookingDTO = make_booking(user=make_user(), reassign_by_id=7, assignment_version=None)
    env = BookingEnv(booking)
    env.controller.settings = make_settings(club_access_enabled=True)
    state, reassign = AsyncMock(), AsyncMock()
    env.controller.club_state_db = state
    env.controller.reassign_client = reassign

    await env.controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED))

    assert state.mock_calls == []
    assert reassign.mock_calls == []
    env.meeting.reassign_organizer.assert_awaited_once()


async def test_dry_mode_webhook_completes_a_bot_hand_over_like_live_mode() -> None:
    env, parts = await webhook_env(club_access_dry_run=True)
    warned = len(env.to_chat(1))
    await open_attempt(env)

    await webhook(parts)

    assert [call.method for call in env.fork_calls()] == ["result"]
    assert len(env.to_chat(1)) == warned + 1
    assert new_hosts(env) == [(2, LINK)]
    assert parts.registrants() == ["u2@example.test"]
    assert ordinary(parts) == []


async def test_dry_mode_without_an_open_attempt_takes_the_ordinary_path_and_never_calls_the_fork() -> None:
    env, parts = await webhook_env(club_access_dry_run=True)
    await hand_over_by_hand(env)

    await webhook(parts)

    assert env.fork_calls() == []
    assert ordinary(parts) == [(1, TriggerEvent.BOOKING_CANCELLED, None), (3, TriggerEvent.BOOKING_CREATED, LINK)]


async def test_exception_in_club_state_defers_and_nobody_is_notified() -> None:
    env, parts = await webhook_env()
    await open_attempt(env)
    sent = everything_sent(env, parts)
    env.state_db.open_transfer_for_booking = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    await webhook(parts)  # never raises

    assert await pending(env) == [4]
    assert everything_sent(env, parts) == sent
    assert env.fork_calls() == []


async def test_dry_mode_does_not_defer_an_ordinary_change_when_the_club_read_fails() -> None:
    env, parts = await webhook_env(club_access_dry_run=True)
    await hand_over_by_hand(env)
    env.state_db.open_transfer_for_booking = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    await webhook(parts)

    assert await pending(env) == []
    assert ordinary(parts) == [(1, TriggerEvent.BOOKING_CANCELLED, None), (3, TriggerEvent.BOOKING_CREATED, LINK)]


async def test_dry_mode_still_defers_a_known_hand_over_of_the_bot_when_the_fork_read_fails() -> None:
    env, parts = await webhook_env(club_access_dry_run=True)
    await open_attempt(env)
    env.reassign.result = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    await webhook(parts)

    assert await pending(env) == [4]


async def test_failing_fork_client_with_an_open_attempt_defers() -> None:
    env, parts = await webhook_env()
    await open_attempt(env)
    sent = everything_sent(env, parts)
    env.reassign.result = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    await webhook(parts)

    assert await pending(env) == [4]
    assert everything_sent(env, parts) == sent


async def test_failing_completer_defers_and_nobody_is_notified_by_the_ordinary_path() -> None:
    env, parts = await webhook_env()
    await open_attempt(env)
    parts.completer.complete_transfer = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    await webhook(parts)

    assert await pending(env) == [4]
    assert ordinary(parts) == []
    assert env.to_chat(SERVICE) == []


async def test_dead_club_state_without_knowledge_of_a_hand_over_falls_back_to_the_ordinary_path() -> None:
    env, parts = await webhook_env()
    await hand_over_by_hand(env)
    for name in (
        "open_transfer_for_booking",
        "defer_reassign",
        "transfer_by_result",
        "unfinished_transfers_for_booking",
    ):
        setattr(env.state_db, name, AsyncMock(side_effect=RuntimeError("down")))

    await webhook(parts)

    assert ordinary(parts) == [(1, TriggerEvent.BOOKING_CANCELLED, None), (3, TriggerEvent.BOOKING_CREATED, LINK)]


async def test_dead_club_state_with_a_known_open_attempt_does_nothing_at_all() -> None:
    env, parts = await webhook_env()
    await open_attempt(env)
    sent = everything_sent(env, parts)
    env.reassign.result = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]
    env.state_db.defer_reassign = AsyncMock(side_effect=RuntimeError("down"))  # type: ignore[method-assign]

    await webhook(parts)

    assert everything_sent(env, parts) == sent


async def test_webhook_reads_only_the_transfers_of_its_booking() -> None:
    env, parts = await webhook_env()
    await unfinished_transfer_then_manual_change(env)
    env.state_db.unfinished_transfers = AsyncMock(side_effect=AssertionError("full scan"))  # type: ignore[method-assign]

    await webhook(parts)

    assert parts.registrants() == ["u3@example.test"]
    assert await pending(env) == []


async def test_dead_club_state_with_the_service_user_as_the_changer_is_a_bot_hand_over() -> None:
    env, parts = await webhook_env()
    env.move("b1", to=2, version=4, by=SERVICE)  # the fork's mark of a hand-over by the bot
    sent = everything_sent(env, parts)
    for name in (
        "open_transfer_for_booking",
        "defer_reassign",
        "transfer_by_result",
        "unfinished_transfers_for_booking",
    ):
        setattr(env.state_db, name, AsyncMock(side_effect=RuntimeError("down")))

    await webhook(parts)  # never raises

    assert everything_sent(env, parts) == sent
    assert parts.zoom_client.calls == []
    assert env.to_chat(SERVICE) == []


async def test_dead_club_state_without_a_service_user_does_not_mistake_an_empty_changer_for_the_bot() -> None:
    env, parts = await webhook_env(booking_service_user_id=None)
    env.move("b1", to=3, version=5, by=None)
    for name in ("open_transfer_for_booking", "defer_reassign"):
        setattr(env.state_db, name, AsyncMock(side_effect=RuntimeError("down")))

    await webhook(parts)

    assert [(user, event) for user, event, _link in ordinary(parts)] == [(3, TriggerEvent.BOOKING_CREATED)]
