"""FakeClubAccessStateDb must behave like the SQL of ClubAccessStateDatabaseAdapter, or later tests lie."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.dtos import ClubBookingStateDTO, ClubTransferDTO, ClubUserStateDTO
from app.interfaces.club_access import ClubTransferConflictError
from tests.fakes import FakeClubAccessStateDb


T0 = datetime(2026, 1, 1, 12, tzinfo=UTC)
T1 = T0 + timedelta(hours=1)


def _booking(**overrides: object) -> ClubBookingStateDTO:
    values = {
        "booking_uid": "b1",
        "booking_user_uuid": "u1",
        "decision": "keep",
        "first_message_at": T0,
        "message_delivered": True,
    }
    values.update(overrides)
    return ClubBookingStateDTO(**values)


def _transfer(**overrides: object) -> ClubTransferDTO:
    values = {
        "attempt_key": "k1",
        "booking_uid": "b1",
        "from_user_uuid": "u1",
        "expected_version": 1,
        "status": "open",
        "created_at": T0,
    }
    values.update(overrides)
    return ClubTransferDTO(**values)


async def test_users_are_upserted_and_deleted() -> None:
    db = FakeClubAccessStateDb()

    await db.upsert_user(state=ClubUserStateDTO("u1", 1, "v1", False, T0))
    await db.upsert_user(state=ClubUserStateDTO("u1", 1, "v2", True, T1))
    assert [(u.state_version, u.locked_by_us) for u in await db.users()] == [("v2", True)]

    await db.delete_user(booking_user_uuid="u1")
    assert await db.users() == []


async def test_the_lock_marks_of_a_user_row_are_stored_as_given() -> None:
    db = FakeClubAccessStateDb()

    await db.upsert_user(state=ClubUserStateDTO("u1", 1, "v1", True, T0, True, "lock_freeze", T1))

    [row] = await db.users()
    assert (row.lock_pending, row.lock_notice, row.lock_notice_since) == (True, "lock_freeze", T1)
    await db.upsert_user(state=ClubUserStateDTO("u1", 1, "v1", True, T0))
    [row] = await db.users()
    assert (row.lock_pending, row.lock_notice, row.lock_notice_since) == (False, None, None)


async def test_insert_user_if_absent_keeps_an_existing_row() -> None:
    db = FakeClubAccessStateDb()

    assert await db.insert_user_if_absent(state=ClubUserStateDTO("u1", 1, "v1", True, T0)) is True
    assert await db.insert_user_if_absent(state=ClubUserStateDTO("u1", 2, "v2", False, T1)) is False
    assert [(u.user_id, u.state_version, u.locked_by_us) for u in await db.users()] == [(1, "v1", True)]


async def test_insert_booking_state_returns_false_for_an_existing_or_closed_row() -> None:
    db = FakeClubAccessStateDb()

    assert await db.insert_booking_state(state=_booking()) is True
    assert await db.insert_booking_state(state=_booking(decision="transfer")) is False
    await db.close_booking_state(booking_uid="b1", booking_user_uuid="u1", reason="paid", now=T1)
    assert await db.insert_booking_state(state=_booking()) is False
    assert [s.decision for s in await db.booking_states(booking_uids=["b1"])] == ["keep"]


async def test_add_admin_alert_appends_only_once() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_booking_state(state=_booking())

    assert await db.add_admin_alert(booking_uid="b1", booking_user_uuid="u1", alert="a") is True
    assert await db.add_admin_alert(booking_uid="b1", booking_user_uuid="u1", alert="a") is False
    assert await db.add_admin_alert(booking_uid="b1", booking_user_uuid="u1", alert="b") is True
    assert (await db.booking_states(booking_uids=["b1"]))[0].admin_alerts == ("a", "b")


async def test_add_admin_alert_is_false_for_a_missing_row() -> None:
    db = FakeClubAccessStateDb()

    assert await db.add_admin_alert(booking_uid="b1", booking_user_uuid="u1", alert="a") is False


async def test_close_booking_state_keeps_the_first_reason_and_time() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_booking_state(state=_booking())

    await db.close_booking_state(booking_uid="b1", booking_user_uuid="u1", reason="paid", now=T0)
    await db.close_booking_state(booking_uid="b1", booking_user_uuid="u1", reason="gone", now=T1)

    row = (await db.booking_states(booking_uids=["b1"]))[0]
    assert (row.closed_reason, row.closed_at) == ("paid", T0)


async def test_open_booking_states_skip_closed_rows_and_other_users() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_booking_state(state=_booking(booking_uid="b1"))
    await db.insert_booking_state(state=_booking(booking_uid="b2"))
    await db.insert_booking_state(state=_booking(booking_uid="b3", booking_user_uuid="u2"))
    await db.close_booking_state(booking_uid="b2", booking_user_uuid="u1", reason="x", now=T0)

    assert [s.booking_uid for s in await db.open_booking_states(booking_user_uuid="u1")] == ["b1"]


async def test_finish_transfer_never_overwrites_a_finished_one() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer())

    await db.finish_transfer(
        attempt_key="k1",
        status="reassigned",
        reason=None,
        to_user_uuid="u2",
        result_version=2,
        now=T0,
    )
    await db.finish_transfer(
        attempt_key="k1",
        status="cancelled",
        reason="late",
        to_user_uuid=None,
        result_version=None,
        now=T1,
    )

    row = db.transfers["k1"]
    assert (row.status, row.to_user_uuid, row.result_version, row.reason, row.finished_at) == (
        "reassigned",
        "u2",
        2,
        None,
        T0,
    )


async def test_finish_transfer_reports_whether_it_finished() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer())
    kwargs = {"reason": None, "to_user_uuid": None, "result_version": None, "now": T0}

    assert await db.finish_transfer(attempt_key="k1", status="refused", **kwargs) is True  # type: ignore[arg-type]
    assert await db.finish_transfer(attempt_key="k1", status="cancelled", **kwargs) is False  # type: ignore[arg-type]
    assert await db.finish_transfer(attempt_key="missing", status="refused", **kwargs) is False  # type: ignore[arg-type]


async def test_finish_transfer_rejects_a_non_final_status() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer())

    with pytest.raises(ValueError, match="final"):
        await db.finish_transfer(
            attempt_key="k1",
            status="open",  # type: ignore[arg-type]
            reason=None,
            to_user_uuid=None,
            result_version=None,
            now=T0,
        )


async def test_mark_transfer_keeps_the_first_time() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer())

    await db.mark_transfer(attempt_key="k1", field="zoom_done_at", now=T0)
    await db.mark_transfer(attempt_key="k1", field="zoom_done_at", now=T1)

    assert db.transfers["k1"].zoom_done_at == T0
    assert db.transfers["k1"].new_emailed_at is None


async def test_mark_transfer_rejects_an_unknown_field() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer())

    with pytest.raises(ValueError, match="Unknown transfer mark"):
        await db.mark_transfer(attempt_key="k1", field="status", now=T0)  # type: ignore[arg-type]


async def test_unfinished_transfers_include_reassigned_without_completed_at() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer(attempt_key="k3", booking_uid="b3", created_at=T1))
    await db.insert_transfer(transfer=_transfer(attempt_key="k1", booking_uid="b1", status="reassigned"))
    await db.insert_transfer(
        transfer=_transfer(attempt_key="k2", booking_uid="b2", status="reassigned", completed_at=T1),
    )
    await db.insert_transfer(transfer=_transfer(attempt_key="k4", booking_uid="b4", status="refused"))

    assert [t.attempt_key for t in await db.unfinished_transfers()] == ["k1", "k3"]


async def test_second_open_transfer_for_a_booking_is_refused() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer())

    with pytest.raises(ClubTransferConflictError):
        await db.insert_transfer(transfer=_transfer(attempt_key="k2"))
    with pytest.raises(ClubTransferConflictError):
        await db.insert_transfer(transfer=_transfer(booking_uid="b2"))  # same attempt key

    await db.finish_transfer(
        attempt_key="k1",
        status="refused",
        reason="r",
        to_user_uuid=None,
        result_version=None,
        now=T0,
    )
    await db.insert_transfer(transfer=_transfer(attempt_key="k2"))
    assert (await db.open_transfer_for_booking(booking_uid="b1")).attempt_key == "k2"  # type: ignore[union-attr]
    assert await db.open_transfer_for_booking(booking_uid="b9") is None


async def test_transfer_by_result_finds_only_reassigned_with_that_version() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer())
    assert await db.transfer_by_result(booking_uid="b1", result_version=2) is None

    await db.finish_transfer(
        attempt_key="k1",
        status="reassigned",
        reason=None,
        to_user_uuid="u2",
        result_version=2,
        now=T0,
    )

    assert (await db.transfer_by_result(booking_uid="b1", result_version=2)).attempt_key == "k1"  # type: ignore[union-attr]
    assert await db.transfer_by_result(booking_uid="b1", result_version=3) is None
    assert await db.transfer_by_result(booking_uid="b2", result_version=2) is None


async def test_transfer_by_key_finds_a_transfer_in_any_status() -> None:
    db = FakeClubAccessStateDb()
    assert await db.transfer_by_key(attempt_key="k1") is None
    await db.insert_transfer(transfer=_transfer())
    assert (await db.transfer_by_key(attempt_key="k1")).status == "open"  # type: ignore[union-attr]

    await db.finish_transfer(
        attempt_key="k1",
        status="refused",
        reason="no_candidate",
        to_user_uuid=None,
        result_version=None,
        now=T0,
    )

    assert (await db.transfer_by_key(attempt_key="k1")).status == "refused"  # type: ignore[union-attr]
    assert await db.transfer_by_key(attempt_key="k2") is None


async def test_skip_stale_and_complete_are_idempotent() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer())

    await db.skip_stale_transfer(attempt_key="k1")
    await db.skip_stale_transfer(attempt_key="k1")
    await db.complete_transfer(attempt_key="k1", now=T0)
    await db.complete_transfer(attempt_key="k1", now=T1)

    assert db.transfers["k1"].skipped_stale is True
    assert db.transfers["k1"].completed_at == T0


async def test_defer_reassign_keeps_the_highest_version() -> None:
    db = FakeClubAccessStateDb()

    await db.defer_reassign(booking_uid="b1", assignment_version=3, now=T0)
    await db.defer_reassign(booking_uid="b1", assignment_version=2, now=T1)
    row = (await db.pending_reassigns())[0]
    assert (row.assignment_version, row.created_at) == (3, T0)

    await db.defer_reassign(booking_uid="b1", assignment_version=3, now=T1)
    assert (await db.pending_reassigns())[0].created_at == T0

    await db.defer_reassign(booking_uid="b1", assignment_version=4, now=T1)
    row = (await db.pending_reassigns())[0]
    assert (row.assignment_version, row.created_at) == (4, T1)


async def test_clear_pending_reassign_ignores_an_older_processed_version() -> None:
    db = FakeClubAccessStateDb()
    await db.defer_reassign(booking_uid="b1", assignment_version=5, now=T0)

    await db.clear_pending_reassign(booking_uid="b1", processed_version=4)
    assert len(await db.pending_reassigns()) == 1

    await db.clear_pending_reassign(booking_uid="b1", processed_version=5)
    assert await db.pending_reassigns() == []


async def test_naive_datetime_is_a_programming_error() -> None:
    db = FakeClubAccessStateDb()

    with pytest.raises(ValueError, match="timezone-aware"):
        await db.defer_reassign(booking_uid="b1", assignment_version=1, now=T0.replace(tzinfo=None))


async def test_concurrent_inserts_leave_one_open_transfer_per_booking() -> None:
    db = FakeClubAccessStateDb()

    results = await asyncio.gather(
        db.insert_transfer(transfer=_transfer(attempt_key="k1")),
        db.insert_transfer(transfer=_transfer(attempt_key="k2")),
        return_exceptions=True,
    )

    assert sorted(type(result).__name__ for result in results) == ["ClubTransferConflictError", "NoneType"]
    assert len(db.transfers) == 1


async def test_concurrent_inserts_with_one_key_keep_the_first() -> None:
    db = FakeClubAccessStateDb()

    results = await asyncio.gather(
        db.insert_transfer(transfer=_transfer(booking_uid="b1")),
        db.insert_transfer(transfer=_transfer(booking_uid="b2")),
        return_exceptions=True,
    )

    assert sorted(type(result).__name__ for result in results) == ["ClubTransferConflictError", "NoneType"]
    assert db.transfers["k1"].booking_uid == "b1"


async def test_a_finished_transfer_coexists_with_a_new_open_one() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer(attempt_key="k1", status="refused"))
    await db.insert_transfer(transfer=_transfer(attempt_key="k2", status="reassigned"))
    await db.insert_transfer(transfer=_transfer(attempt_key="k3"))

    assert (await db.open_transfer_for_booking(booking_uid="b1")).attempt_key == "k3"  # type: ignore[union-attr]
    assert len(db.transfers) == 3


async def test_values_read_back_are_utc() -> None:
    db = FakeClubAccessStateDb()
    plus3 = datetime(2026, 1, 1, 15, tzinfo=timezone(timedelta(hours=3)))

    await db.insert_transfer(transfer=_transfer(created_at=plus3, zoom_done_at=plus3))
    await db.insert_booking_state(state=_booking(first_message_at=plus3, transfer_not_before=plus3))
    await db.defer_reassign(booking_uid="b1", assignment_version=1, now=plus3)
    await db.mark_transfer(attempt_key="k1", field="new_emailed_at", now=plus3)
    await db.upsert_user(state=ClubUserStateDTO("u1", 1, "v", False, plus3))

    transfer = db.transfers["k1"]
    booking = (await db.booking_states(booking_uids=["b1"]))[0]
    values = [
        transfer.created_at,
        transfer.zoom_done_at,
        transfer.new_emailed_at,
        booking.first_message_at,
        booking.transfer_not_before,
        (await db.pending_reassigns())[0].created_at,
        (await db.users())[0].updated_at,
    ]
    assert all(value == T0 and value.tzinfo is UTC for value in values)  # type: ignore[union-attr]


async def test_a_naive_value_in_an_optional_field_raises() -> None:
    db = FakeClubAccessStateDb()
    naive = T0.replace(tzinfo=None)

    with pytest.raises(ValueError, match="timezone-aware"):
        await db.insert_transfer(transfer=_transfer(zoom_done_at=naive))
    with pytest.raises(ValueError, match="timezone-aware"):
        await db.insert_booking_state(state=_booking(transfer_not_before=naive))
    with pytest.raises(ValueError, match="timezone-aware"):
        await db.insert_booking_state(state=_booking(closed_at=naive))
    assert db.transfers == {}
    assert db.booking_rows == {}


_FINISH = {"reason": None, "to_user_uuid": None, "result_version": None, "now": T0}

# method, keyword arguments, what the step after the initial yield must do: finish or raise.
_CHECK_THEN_WRITE_CASES = [
    ("insert_booking_state", {"state": _booking(booking_uid="new")}, StopIteration),
    ("add_admin_alert", {"booking_uid": "b1", "booking_user_uuid": "u1", "alert": "a"}, StopIteration),
    ("close_booking_state", {"booking_uid": "b1", "booking_user_uuid": "u1", "reason": "r", "now": T0}, StopIteration),
    ("insert_transfer", {"transfer": _transfer(attempt_key="k2", booking_uid="empty")}, StopIteration),
    ("insert_transfer", {"transfer": _transfer(attempt_key="k2", booking_uid="b1")}, ClubTransferConflictError),
    ("finish_transfer", {"attempt_key": "k1", "status": "refused", **_FINISH}, StopIteration),
    ("mark_transfer", {"attempt_key": "k1", "field": "zoom_done_at", "now": T0}, StopIteration),
    ("skip_stale_transfer", {"attempt_key": "k1"}, StopIteration),
    ("defer_reassign", {"booking_uid": "b1", "assignment_version": 2, "now": T0}, StopIteration),
    ("clear_pending_reassign", {"booking_uid": "b1", "processed_version": 1}, StopIteration),
    ("complete_transfer", {"attempt_key": "k1", "now": T0}, StopIteration),
]


@pytest.mark.parametrize(("method", "kwargs", "outcome"), _CHECK_THEN_WRITE_CASES)
async def test_fake_methods_do_not_suspend_between_check_and_write(
    method: str,
    kwargs: dict,
    outcome: type[BaseException],
) -> None:
    """A method may yield once at its start; after that it must run to the end, as one database statement does.

    Driven by hand: the first send reaches the initial yield, the second must finish (or raise) without
    suspending again. Another task could otherwise slip in between a check and its write.
    """
    db = FakeClubAccessStateDb()
    await db.insert_booking_state(state=_booking())
    await db.insert_transfer(transfer=_transfer())
    await db.defer_reassign(booking_uid="b1", assignment_version=1, now=T0)
    coro = getattr(db, method)(**kwargs)

    try:
        coro.send(None)
        with pytest.raises(outcome):
            coro.send(None)
    finally:
        coro.close()


async def test_reopen_booking_state_reopens_only_for_the_listed_reasons() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_booking_state(state=_booking(decision="transfer", transfer_not_before=T1, admin_alerts=("late",)))
    fresh = _booking(decision="keep", first_message_at=T1, message_delivered=False)
    assert await db.reopen_booking_state(state=fresh, reasons=("paid",)) is False  # open rows are not reopened

    await db.close_booking_state(booking_uid="b1", booking_user_uuid="u1", reason="transferred", now=T1)
    assert await db.reopen_booking_state(state=fresh, reasons=("paid", "switch_off")) is False

    db2 = FakeClubAccessStateDb()
    await db2.insert_booking_state(state=_booking(decision="transfer", transfer_not_before=T1, admin_alerts=("late",)))
    await db2.close_booking_state(booking_uid="b1", booking_user_uuid="u1", reason="paid", now=T1)
    assert await db2.reopen_booking_state(state=fresh, reasons=("paid", "switch_off")) is True
    row = db2.booking_rows[("b1", "u1")]
    assert (row.decision, row.closed_at, row.closed_reason, row.admin_alerts) == ("keep", None, None, ())
    assert (row.first_message_at, row.message_delivered, row.transfer_not_before) == (T1, False, None)


async def test_recent_booking_states_are_open_or_recently_closed_newest_touched_first() -> None:
    db = FakeClubAccessStateDb()
    old = T0 - timedelta(days=5)
    await db.insert_booking_state(state=_booking(booking_uid="old-open", first_message_at=old))
    await db.insert_booking_state(state=_booking(booking_uid="old-closed", first_message_at=old))
    await db.close_booking_state(
        booking_uid="old-closed",
        booking_user_uuid="u1",
        reason="paid",
        now=T0 - timedelta(days=3),
    )
    await db.insert_booking_state(state=_booking(booking_uid="closed", first_message_at=old))
    await db.close_booking_state(booking_uid="closed", booking_user_uuid="u1", reason="paid", now=T0)
    await db.insert_booking_state(state=_booking(booking_uid="new", first_message_at=T0 - timedelta(minutes=1)))

    rows = await db.recent_booking_states(since=T0 - timedelta(hours=48))

    assert [row.booking_uid for row in rows] == ["closed", "new", "old-open"]


async def test_recent_booking_states_are_bounded() -> None:
    db = FakeClubAccessStateDb()
    for number in range(205):
        await db.insert_booking_state(state=_booking(booking_uid=f"b{number:03}", first_message_at=T0))

    assert len(await db.recent_booking_states(since=T0 - timedelta(hours=48))) == 200


async def test_close_booking_state_keeps_the_detail_and_reopening_clears_it() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_booking_state(state=_booking(booking_uid="b1", first_message_at=T0))
    await db.close_booking_state(booking_uid="b1", booking_user_uuid="u1", reason="paid", now=T0, detail="freeze")
    assert db.booking_rows[("b1", "u1")].closed_detail == "freeze"

    await db.reopen_booking_state(state=_booking(booking_uid="b1", first_message_at=T1), reasons=("paid",))

    assert db.booking_rows[("b1", "u1")].closed_detail is None


async def test_latest_transfer_for_booking_is_the_newest_in_any_status() -> None:
    db = FakeClubAccessStateDb()
    assert await db.latest_transfer_for_booking(booking_uid="b1") is None
    await db.insert_transfer(transfer=_transfer(attempt_key="k1", created_at=T0))
    await db.finish_transfer(
        attempt_key="k1",
        status="refused",
        reason="no_candidate",
        to_user_uuid=None,
        result_version=None,
        now=T0,
    )
    await db.insert_transfer(transfer=_transfer(attempt_key="k2", created_at=T1))

    assert (await db.latest_transfer_for_booking(booking_uid="b1")).attempt_key == "k2"  # type: ignore[union-attr]
    assert await db.latest_transfer_for_booking(booking_uid="b2") is None


async def test_unfinished_transfers_for_booking_are_only_that_bookings_reassigned_rows_by_version() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer(attempt_key="k1", status="reassigned", result_version=5))
    await db.insert_transfer(transfer=_transfer(attempt_key="k2", status="reassigned", result_version=4))
    await db.insert_transfer(
        transfer=_transfer(attempt_key="k3", status="reassigned", result_version=3, completed_at=T1),
    )
    await db.insert_transfer(transfer=_transfer(attempt_key="k4", booking_uid="b2", status="reassigned"))
    await db.insert_transfer(transfer=_transfer(attempt_key="k5", status="refused"))

    found = await db.unfinished_transfers_for_booking(booking_uid="b1")

    assert [t.attempt_key for t in found] == ["k2", "k1"]


async def test_recovery_queue_puts_unchecked_rows_first_then_the_longest_unchecked() -> None:
    db = FakeClubAccessStateDb()
    for key, created in (("k1", T0), ("k2", T0 + timedelta(minutes=1)), ("k3", T0 + timedelta(minutes=2))):
        await db.insert_transfer(transfer=_transfer(attempt_key=key, booking_uid=key, created_at=created))
    await db.touch_transfer_check(attempt_key="k1", now=T1)
    await db.touch_transfer_check(attempt_key="k2", now=T1 + timedelta(minutes=1))

    assert [row.attempt_key for row in await db.unfinished_transfers()] == ["k3", "k1", "k2"]


async def test_a_newer_deferred_version_goes_back_to_the_unchecked_rows() -> None:
    db = FakeClubAccessStateDb()
    await db.defer_reassign(booking_uid="b1", assignment_version=1, now=T0)
    await db.defer_reassign(booking_uid="b2", assignment_version=1, now=T0 + timedelta(minutes=1))
    await db.touch_pending_reassign(booking_uid="b1", now=T1)
    assert [row.booking_uid for row in await db.pending_reassigns()] == ["b2", "b1"]

    await db.defer_reassign(booking_uid="b1", assignment_version=2, now=T1)
    await db.touch_pending_reassign(booking_uid="b2", now=T1)

    assert [row.booking_uid for row in await db.pending_reassigns()] == ["b1", "b2"]
