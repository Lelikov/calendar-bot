"""FakeClubAccessStateDb must behave like the SQL of ClubAccessStateDatabaseAdapter, or later tests lie."""

from datetime import UTC, datetime, timedelta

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


async def test_finish_transfer_rejects_a_non_final_status() -> None:
    db = FakeClubAccessStateDb()
    await db.insert_transfer(transfer=_transfer())

    with pytest.raises(ValueError, match="final"):
        await db.finish_transfer(
            attempt_key="k1",
            status="open",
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
