from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.adapters.club_access_state import _MARK_TRANSFER_QUERIES, ClubAccessStateDatabaseAdapter
from app.dtos import ClubBookingStateDTO, ClubTransferDTO, ClubUserStateDTO
from app.interfaces.club_access import TRANSFER_MARKS, ClubTransferConflictError
from tests.fakes import FakeSqlExecutor


NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)
NAIVE = NOW.replace(tzinfo=None)


def _booking_row(**overrides: object) -> dict:
    row = {
        "booking_uid": "b1",
        "booking_user_uuid": "u1",
        "decision": "transfer",
        "transfer_not_before": NAIVE,
        "first_message_at": NAIVE,
        "message_delivered": True,
        "admin_alerts": ["a1"],
        "closed_at": None,
        "closed_reason": None,
        "closed_detail": None,
    }
    row.update(overrides)
    return row


def _transfer_row(**overrides: object) -> dict:
    row = {
        "attempt_key": "k1",
        "booking_uid": "b1",
        "from_user_uuid": "u1",
        "expected_version": 3,
        "status": "open",
        "reason": None,
        "to_user_uuid": None,
        "result_version": None,
        "previous_notified_at": None,
        "zoom_done_at": None,
        "new_notified_at": None,
        "new_emailed_at": None,
        "skipped_stale": False,
        "completed_at": None,
        "created_at": NAIVE,
        "finished_at": None,
        "fork_done_at": None,
        "last_checked_at": None,
    }
    row.update(overrides)
    return row


def _transfer(**overrides: object) -> ClubTransferDTO:
    values = {
        "attempt_key": "k1",
        "booking_uid": "b1",
        "from_user_uuid": "u1",
        "expected_version": 3,
        "status": "open",
        "created_at": NOW,
    }
    values.update(overrides)
    return ClubTransferDTO(**values)


def _booking(**overrides: object) -> ClubBookingStateDTO:
    values = {
        "booking_uid": "b1",
        "booking_user_uuid": "u1",
        "decision": "transfer",
        "first_message_at": NOW,
        "message_delivered": True,
        "transfer_not_before": NOW,
    }
    values.update(overrides)
    return ClubBookingStateDTO(**values)


async def test_users_maps_rows_to_utc() -> None:
    sql = FakeSqlExecutor(
        fetch_all_result=[
            {
                "booking_user_uuid": "u1",
                "user_id": 5,
                "state_version": "v1",
                "locked_by_us": True,
                "updated_at": NAIVE,
                "lock_pending": True,
                "lock_notice": "lock_unpaid",
                "lock_notice_since": NAIVE,
            },
        ],
    )

    result = await ClubAccessStateDatabaseAdapter(sql).users()

    assert result == [ClubUserStateDTO("u1", 5, "v1", True, NOW, True, "lock_unpaid", NOW)]
    assert "FROM club_access_user" in sql.fetch_all_calls[0][0]


async def test_upsert_user_writes_naive_utc() -> None:
    sql = FakeSqlExecutor()
    local = datetime(2026, 1, 1, 15, tzinfo=timezone(timedelta(hours=3)))

    await ClubAccessStateDatabaseAdapter(sql).upsert_user(
        state=ClubUserStateDTO("u1", 5, "v1", False, local, True, "unlock", local),
    )

    query, values = sql.execute_calls[0]
    assert "ON CONFLICT (booking_user_uuid) DO UPDATE" in query
    assert values == {
        "booking_user_uuid": "u1",
        "user_id": 5,
        "state_version": "v1",
        "locked_by_us": False,
        "updated_at": NAIVE,
        "lock_pending": True,
        "lock_notice": "unlock",
        "lock_notice_since": NAIVE,
    }


async def test_insert_user_if_absent_never_overwrites() -> None:
    sql = FakeSqlExecutor(execute_returning_result={"booking_user_uuid": "u1"})
    adapter = ClubAccessStateDatabaseAdapter(sql)

    stored = await adapter.insert_user_if_absent(state=ClubUserStateDTO("u1", 5, "v1", False, NOW))

    query, values = sql.execute_calls[0]
    assert "ON CONFLICT (booking_user_uuid) DO NOTHING" in query
    assert "DO UPDATE" not in query
    assert "RETURNING" in query
    assert stored is True
    assert values["updated_at"] == NAIVE
    sql.execute_returning_result = None
    assert await adapter.insert_user_if_absent(state=ClubUserStateDTO("u1", 5, "v1", False, NOW)) is False


async def test_delete_user_deletes_by_key() -> None:
    sql = FakeSqlExecutor()

    await ClubAccessStateDatabaseAdapter(sql).delete_user(booking_user_uuid="u1")

    query, values = sql.execute_calls[0]
    assert query.strip().startswith("DELETE FROM club_access_user")
    assert values == {"booking_user_uuid": "u1"}


async def test_booking_states_filters_by_uids_and_maps_rows() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_booking_row()])

    result = await ClubAccessStateDatabaseAdapter(sql).booking_states(booking_uids=["b1", "b2"])

    assert result == [_booking(admin_alerts=("a1",))]
    assert "= ANY(CAST(:booking_uids AS text[]))" in sql.fetch_all_calls[0][0]
    assert sql.fetch_all_calls[0][1] == {"booking_uids": ["b1", "b2"]}


async def test_booking_states_without_uids_does_not_query() -> None:
    sql = FakeSqlExecutor()

    assert await ClubAccessStateDatabaseAdapter(sql).booking_states(booking_uids=[]) == []
    assert sql.fetch_all_calls == []


async def test_open_booking_states_selects_only_not_closed() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_booking_row(closed_at=NAIVE, closed_reason="x")])

    result = await ClubAccessStateDatabaseAdapter(sql).open_booking_states(booking_user_uuid="u1")

    query, values = sql.fetch_all_calls[0]
    assert "closed_at IS NULL" in query
    assert values == {"booking_user_uuid": "u1"}
    assert result[0].closed_at == NOW
    assert result[0].closed_reason == "x"


async def test_insert_booking_state_is_do_nothing_on_conflict() -> None:
    sql = FakeSqlExecutor(execute_returning_result={"inserted": 1})

    stored = await ClubAccessStateDatabaseAdapter(sql).insert_booking_state(state=_booking(admin_alerts=("a",)))

    query, values = sql.execute_calls[0]
    assert "ON CONFLICT (booking_uid, booking_user_uuid) DO NOTHING" in query
    assert "RETURNING" in query
    assert stored is True
    assert values["admin_alerts"] == ["a"]
    assert values["transfer_not_before"] == NAIVE
    assert values["first_message_at"] == NAIVE


async def test_insert_booking_state_returns_false_when_row_exists() -> None:
    sql = FakeSqlExecutor(execute_returning_result=None)

    assert await ClubAccessStateDatabaseAdapter(sql).insert_booking_state(state=_booking()) is False


async def test_add_admin_alert_appends_only_once() -> None:
    sql = FakeSqlExecutor(execute_returning_result={"added": 1})
    adapter = ClubAccessStateDatabaseAdapter(sql)

    added = await adapter.add_admin_alert(booking_uid="b1", booking_user_uuid="u1", alert="no_chat")

    query, values = sql.execute_calls[0]
    assert "array_append(admin_alerts" in query
    assert "NOT (CAST(:alert AS text) = ANY(admin_alerts))" in query
    assert values == {"booking_uid": "b1", "booking_user_uuid": "u1", "alert": "no_chat"}
    assert added is True

    sql.execute_returning_result = None
    assert await adapter.add_admin_alert(booking_uid="b1", booking_user_uuid="u1", alert="no_chat") is False


async def test_close_booking_state_only_when_not_closed() -> None:
    sql = FakeSqlExecutor()

    await ClubAccessStateDatabaseAdapter(sql).close_booking_state(
        booking_uid="b1",
        booking_user_uuid="u1",
        reason="paid",
        now=NOW,
    )

    query, values = sql.execute_calls[0]
    assert "closed_at IS NULL" in query
    assert values == {"booking_uid": "b1", "booking_user_uuid": "u1", "reason": "paid", "detail": None, "now": NAIVE}


async def test_close_booking_state_stores_the_detail() -> None:
    sql = FakeSqlExecutor()

    await ClubAccessStateDatabaseAdapter(sql).close_booking_state(
        booking_uid="b1",
        booking_user_uuid="u1",
        reason="deadline_missed",
        now=NOW,
        detail="freeze",
    )

    query, values = sql.execute_calls[0]
    assert "closed_detail = :detail" in query
    assert values["detail"] == "freeze"


async def test_unfinished_transfers_include_reassigned_without_completed_at() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_transfer_row(), _transfer_row(attempt_key="k2", status="reassigned")])

    result = await ClubAccessStateDatabaseAdapter(sql).unfinished_transfers()

    query = " ".join(sql.fetch_all_calls[0][0].split())
    assert "status = 'open' OR (status = 'reassigned' AND completed_at IS NULL)" in query
    assert "ORDER BY last_checked_at NULLS FIRST, created_at, attempt_key" in query
    assert [transfer.attempt_key for transfer in result] == ["k1", "k2"]
    assert result[0].created_at == NOW


async def test_open_transfer_for_booking_returns_row_or_none() -> None:
    sql = FakeSqlExecutor(fetch_one_result=_transfer_row())
    adapter = ClubAccessStateDatabaseAdapter(sql)

    assert await adapter.open_transfer_for_booking(booking_uid="b1") == _transfer()

    query, values = sql.fetch_one_calls[0]
    assert "status = 'open'" in query
    assert values == {"booking_uid": "b1"}

    sql.fetch_one_result = None
    assert await adapter.open_transfer_for_booking(booking_uid="b1") is None


async def test_insert_transfer_writes_all_columns() -> None:
    sql = FakeSqlExecutor(execute_returning_result={"inserted": 1})

    await ClubAccessStateDatabaseAdapter(sql).insert_transfer(transfer=_transfer())

    query, values = sql.execute_calls[0]
    assert "INSERT INTO club_access_transfer" in query
    assert "ON CONFLICT DO NOTHING" in query
    assert "RETURNING" in query
    assert values["attempt_key"] == "k1"
    assert values["created_at"] == NAIVE
    assert values["skipped_stale"] is False


async def test_insert_transfer_raises_on_conflict() -> None:
    sql = FakeSqlExecutor(execute_returning_result=None)

    with pytest.raises(ClubTransferConflictError):
        await ClubAccessStateDatabaseAdapter(sql).insert_transfer(transfer=_transfer())


async def test_finish_transfer_only_while_open() -> None:
    sql = FakeSqlExecutor(execute_returning_result={"finished": 1})

    await ClubAccessStateDatabaseAdapter(sql).finish_transfer(
        attempt_key="k1",
        status="reassigned",
        reason=None,
        to_user_uuid="u2",
        result_version=4,
        now=NOW,
    )

    query, values = sql.execute_calls[0]
    assert "status = 'open'" in query
    assert "finished_at    = :now" in query
    assert "RETURNING" in query
    assert values == {
        "attempt_key": "k1",
        "status": "reassigned",
        "reason": None,
        "to_user_uuid": "u2",
        "result_version": 4,
        "now": NAIVE,
    }


async def test_finish_transfer_reports_whether_it_finished() -> None:
    sql = FakeSqlExecutor(execute_returning_result={"finished": 1})
    adapter = ClubAccessStateDatabaseAdapter(sql)
    kwargs = {"attempt_key": "k1", "reason": None, "to_user_uuid": None, "result_version": None, "now": NOW}

    assert await adapter.finish_transfer(status="refused", **kwargs) is True  # type: ignore[arg-type]

    sql.execute_returning_result = None
    assert await adapter.finish_transfer(status="refused", **kwargs) is False  # type: ignore[arg-type]


async def test_finish_transfer_rejects_a_non_final_status() -> None:
    sql = FakeSqlExecutor()

    with pytest.raises(ValueError, match="final"):
        await ClubAccessStateDatabaseAdapter(sql).finish_transfer(
            attempt_key="k1",
            status="open",  # type: ignore[arg-type]
            reason=None,
            to_user_uuid=None,
            result_version=None,
            now=NOW,
        )
    assert sql.execute_calls == []


async def test_transfer_by_result_selects_reassigned_with_that_version() -> None:
    sql = FakeSqlExecutor(fetch_one_result=_transfer_row(status="reassigned", result_version=4))

    result = await ClubAccessStateDatabaseAdapter(sql).transfer_by_result(booking_uid="b1", result_version=4)

    query, values = sql.fetch_one_calls[0]
    assert "status = 'reassigned'" in query
    assert "result_version = :result_version" in query
    assert values == {"booking_uid": "b1", "result_version": 4}
    assert result is not None
    assert result.result_version == 4


async def test_transfer_by_key_selects_one_transfer_whatever_its_status() -> None:
    sql = FakeSqlExecutor(fetch_one_result=_transfer_row(status="refused"))

    result = await ClubAccessStateDatabaseAdapter(sql).transfer_by_key(attempt_key="k1")

    query, values = sql.fetch_one_calls[0]
    assert "WHERE attempt_key = :attempt_key" in query
    assert "status" not in query.split("WHERE")[1]
    assert values == {"attempt_key": "k1"}
    assert result is not None
    assert result.status == "refused"


async def test_transfer_by_key_returns_none_for_an_unknown_key() -> None:
    sql = FakeSqlExecutor(fetch_one_result=None)

    assert await ClubAccessStateDatabaseAdapter(sql).transfer_by_key(attempt_key="nope") is None


@pytest.mark.parametrize("field", ["previous_notified_at", "zoom_done_at", "new_notified_at", "new_emailed_at"])
async def test_mark_transfer_keeps_the_first_time(field: str) -> None:
    sql = FakeSqlExecutor()

    await ClubAccessStateDatabaseAdapter(sql).mark_transfer(attempt_key="k1", field=field, now=NOW)  # type: ignore[arg-type]

    query, values = sql.execute_calls[0]
    assert f"SET {field} = :now" in query
    assert f"{field} IS NULL" in query
    assert values == {"attempt_key": "k1", "now": NAIVE}


async def test_mark_transfer_rejects_an_unknown_field() -> None:
    sql = FakeSqlExecutor()

    with pytest.raises(ValueError, match="Unknown transfer mark"):
        await ClubAccessStateDatabaseAdapter(sql).mark_transfer(
            attempt_key="k1",
            field="status = 'x', completed_at",  # type: ignore[arg-type]
            now=NOW,
        )
    assert sql.execute_calls == []


async def test_skip_stale_transfer_sets_the_flag() -> None:
    sql = FakeSqlExecutor()

    await ClubAccessStateDatabaseAdapter(sql).skip_stale_transfer(attempt_key="k1")

    query, values = sql.execute_calls[0]
    assert "skipped_stale = true" in query
    assert values == {"attempt_key": "k1"}


async def test_defer_reassign_keeps_the_highest_version() -> None:
    sql = FakeSqlExecutor()

    await ClubAccessStateDatabaseAdapter(sql).defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)

    query, values = " ".join(sql.execute_calls[0][0].split()), sql.execute_calls[0][1]
    assert "ON CONFLICT (booking_uid) DO UPDATE" in query
    assert "WHERE EXCLUDED.assignment_version > club_access_pending_reassign.assignment_version" in query
    assert values == {"booking_uid": "b1", "assignment_version": 5, "now": NAIVE}


async def test_pending_reassigns_maps_rows() -> None:
    sql = FakeSqlExecutor(
        fetch_all_result=[{"booking_uid": "b1", "assignment_version": 5, "created_at": NAIVE, "last_checked_at": None}],
    )

    result = await ClubAccessStateDatabaseAdapter(sql).pending_reassigns()

    assert "FROM club_access_pending_reassign" in sql.fetch_all_calls[0][0]
    assert "ORDER BY last_checked_at NULLS FIRST, created_at" in sql.fetch_all_calls[0][0]
    assert [(row.booking_uid, row.assignment_version, row.created_at) for row in result] == [("b1", 5, NOW)]


async def test_clear_pending_reassign_ignores_an_older_processed_version() -> None:
    sql = FakeSqlExecutor()

    await ClubAccessStateDatabaseAdapter(sql).clear_pending_reassign(booking_uid="b1", processed_version=4)

    query, values = sql.execute_calls[0]
    assert "assignment_version <= :processed_version" in query
    assert values == {"booking_uid": "b1", "processed_version": 4}


async def test_complete_transfer_keeps_the_first_time() -> None:
    sql = FakeSqlExecutor()

    await ClubAccessStateDatabaseAdapter(sql).complete_transfer(attempt_key="k1", now=NOW)

    query, values = sql.execute_calls[0]
    assert "completed_at IS NULL" in query
    assert values == {"attempt_key": "k1", "now": NAIVE}


async def test_naive_datetime_is_a_programming_error() -> None:
    sql = FakeSqlExecutor()

    with pytest.raises(ValueError, match="timezone-aware"):
        await ClubAccessStateDatabaseAdapter(sql).complete_transfer(attempt_key="k1", now=NAIVE)
    assert sql.execute_calls == []


def test_every_transfer_mark_has_its_fixed_statement() -> None:
    assert set(_MARK_TRANSFER_QUERIES) == TRANSFER_MARKS


async def test_reopen_booking_state_is_one_conditional_statement() -> None:
    sql = FakeSqlExecutor(execute_returning_result={"reopened": 1})
    state = ClubBookingStateDTO(
        booking_uid="b1",
        booking_user_uuid="u1",
        decision="transfer",
        transfer_not_before=NOW,
        first_message_at=NOW,
        message_delivered=True,
    )

    reopened = await ClubAccessStateDatabaseAdapter(sql).reopen_booking_state(state=state, reasons=("paid", "unlinked"))

    query, values = sql.execute_calls[0]
    assert "closed_at IS NOT NULL" in query
    assert "closed_reason = ANY" in query
    assert "admin_alerts        = '{}'" in query
    assert values["reasons"] == ["paid", "unlinked"]
    assert values["first_message_at"] == NAIVE
    assert reopened is True


async def test_reopen_booking_state_is_false_when_nothing_matched() -> None:
    sql = FakeSqlExecutor(execute_returning_result=None)
    state = ClubBookingStateDTO(
        booking_uid="b1",
        booking_user_uuid="u1",
        decision="keep",
        first_message_at=NOW,
        message_delivered=True,
    )

    assert await ClubAccessStateDatabaseAdapter(sql).reopen_booking_state(state=state, reasons=("paid",)) is False


async def test_recent_booking_states_selects_open_or_recently_closed_newest_first_with_a_limit() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_booking_row()])

    rows = await ClubAccessStateDatabaseAdapter(sql).recent_booking_states(since=NOW)

    query, values = sql.fetch_all_calls[0]
    query = " ".join(query.split())
    assert "WHERE closed_at IS NULL OR closed_at >= :since" in query
    assert "ORDER BY COALESCE(closed_at, first_message_at) DESC" in query
    assert "LIMIT :limit" in query
    assert values == {"since": NAIVE, "limit": 200}
    assert [row.booking_uid for row in rows] == ["b1"]


async def test_latest_transfer_for_booking_takes_the_newest() -> None:
    sql = FakeSqlExecutor(fetch_one_result=_transfer_row())

    result = await ClubAccessStateDatabaseAdapter(sql).latest_transfer_for_booking(booking_uid="b1")

    query, values = sql.fetch_one_calls[0]
    assert "ORDER BY created_at DESC" in query
    assert "LIMIT 1" in query
    assert values == {"booking_uid": "b1"}
    assert result is not None


async def test_unfinished_transfers_for_booking_reads_one_booking_by_result_version() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_transfer_row(status="reassigned")])

    result = await ClubAccessStateDatabaseAdapter(sql).unfinished_transfers_for_booking(booking_uid="b1")

    [(query, values)] = sql.fetch_all_calls
    query = " ".join(query.split())
    assert values == {"booking_uid": "b1"}
    assert "booking_uid = :booking_uid AND status = 'reassigned' AND completed_at IS NULL" in query
    assert "ORDER BY result_version" in query
    assert [transfer.attempt_key for transfer in result] == ["k1"]


async def test_touch_transfer_check_and_pending_reassign_write_the_moment_of_the_look() -> None:
    sql = FakeSqlExecutor()
    adapter = ClubAccessStateDatabaseAdapter(sql)

    await adapter.touch_transfer_check(attempt_key="k1", now=NOW)
    await adapter.touch_pending_reassign(booking_uid="b1", now=NOW)

    (first, first_values), (second, second_values) = sql.execute_calls
    assert "UPDATE club_access_transfer SET last_checked_at = :now" in first
    assert first_values == {"attempt_key": "k1", "now": NAIVE}
    assert "UPDATE club_access_pending_reassign SET last_checked_at = :now" in second
    assert second_values == {"booking_uid": "b1", "now": NAIVE}
