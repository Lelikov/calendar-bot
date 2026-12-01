import json
from datetime import UTC, datetime

from app.adapters.zoom_meeting import ZoomMeetingDatabaseAdapter
from app.dtos import (
    CleanupActionDTO,
    CleanupKind,
    HostWindowDTO,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
    ZoomRegistrantDTO,
)
from tests.fakes import FakeSqlExecutor


START = datetime(2026, 1, 1, 12, tzinfo=UTC)
END = datetime(2026, 1, 1, 13, tzinfo=UTC)


def _row(**overrides: object) -> dict:
    row = {
        "id": 1,
        "booking_uid": "uid1",
        "zoom_meeting_id": 77,
        "host_user_id": "host1",
        "window_start": START.replace(tzinfo=None),
        "window_end": END.replace(tzinfo=None),
        "organizer_registrant_id": "r1",
        "organizer_join_url": "https://zoom/o",
        "organizer_email": "o@example.com",
        "client_registrant_id": None,
        "client_join_url": None,
        "client_email": None,
        "status": "scheduled",
        "links_published_at": None,
        "pending_cleanup": [],
        "attempts": 2,
        "last_error": "boom",
        "updated_at": START.replace(tzinfo=None),
        "version": 3,
    }
    row.update(overrides)
    return row


async def test_get_active_windows_passes_bounds_and_maps_rows() -> None:
    sql = FakeSqlExecutor(
        fetch_all_result=[
            {
                "booking_uid": "uid1",
                "host_user_id": "host1",
                "window_start": START.replace(tzinfo=None),
                "window_end": END.replace(tzinfo=None),
            },
        ],
    )

    result = await ZoomMeetingDatabaseAdapter(sql).get_active_windows(start=START, end=END, exclude_booking_uid="x")

    assert result == [HostWindowDTO("uid1", "host1", START, END)]
    _, values = sql.fetch_all_calls[0]
    assert values == {"start": START, "end": END, "exclude_booking_uid": "x"}


async def test_get_by_booking_uid_maps_registrants_and_cleanup() -> None:
    cleanup = [{"kind": "delete_meeting", "zoom_meeting_id": 5, "queued_at": "2026-01-01T12:00:00+00:00"}]
    sql = FakeSqlExecutor(fetch_one_result=_row(pending_cleanup=cleanup))

    meeting = await ZoomMeetingDatabaseAdapter(sql).get_by_booking_uid("uid1")

    assert meeting is not None
    assert meeting.organizer == ZoomRegistrantDTO("r1", "https://zoom/o", "o@example.com")
    assert meeting.client is None
    assert meeting.window_start == START
    assert meeting.status == ZoomMeetingStatus.SCHEDULED
    assert meeting.pending_cleanup == (CleanupActionDTO(CleanupKind.DELETE_MEETING, 5, START),)


async def test_pending_cleanup_accepts_json_string() -> None:
    cleanup = json.dumps(
        [
            {
                "kind": "cancel_registrant",
                "zoom_meeting_id": 5,
                "queued_at": "2026-01-01T12:00:00+00:00",
                "registrant_id": "r1",
                "email": "a@b.c",
            },
        ],
    )
    sql = FakeSqlExecutor(fetch_one_result=_row(pending_cleanup=cleanup))

    meeting = await ZoomMeetingDatabaseAdapter(sql).get_by_zoom_meeting_id(77)

    assert meeting is not None
    assert meeting.pending_cleanup == (
        CleanupActionDTO(CleanupKind.CANCEL_REGISTRANT, 5, START, registrant_id="r1", email="a@b.c"),
    )


async def test_get_by_booking_uid_returns_none_when_missing() -> None:
    assert await ZoomMeetingDatabaseAdapter(FakeSqlExecutor()).get_by_booking_uid("nope") is None


async def test_update_is_conditional() -> None:
    cleanup = CleanupActionDTO(CleanupKind.DELETE_MEETING, 5, START)
    meeting = ZoomMeetingDTO(
        id=1,
        booking_uid="uid1",
        host_user_id="host1",
        window_start=START,
        window_end=END,
        status=ZoomMeetingStatus.SCHEDULED,
        links_published_at=END,
        pending_cleanup=(cleanup,),
    )
    sql = FakeSqlExecutor(execute_returning_result=None)
    adapter = ZoomMeetingDatabaseAdapter(sql)

    assert await adapter.update(meeting, expected_status=ZoomMeetingStatus.PENDING) is None

    sql.execute_returning_result = _row()
    assert await adapter.update(meeting, expected_status=ZoomMeetingStatus.PENDING) is not None

    _, values = sql.execute_calls[0]
    assert values["id"] == 1
    assert values["expected_status"] == "pending"
    assert values["status"] == "scheduled"
    assert values["links_published_at"] == END
    assert json.loads(values["pending_cleanup"]) == [
        {"kind": "delete_meeting", "zoom_meeting_id": 5, "queued_at": "2026-01-01T12:00:00+00:00"},
    ]


async def test_update_writes_uid_host_and_window() -> None:
    meeting = ZoomMeetingDTO(
        id=1,
        booking_uid="new-uid",
        host_user_id="host2",
        window_start=START,
        window_end=END,
        status=ZoomMeetingStatus.PENDING,
    )
    sql = FakeSqlExecutor(execute_returning_result=_row())

    assert await ZoomMeetingDatabaseAdapter(sql).update(meeting, expected_status=ZoomMeetingStatus.SCHEDULED)

    query, values = sql.execute_calls[0]
    for column in ("booking_uid", "host_user_id", "window_start", "window_end"):
        assert f"{column} = :{column}" in " ".join(query.split())
    assert values["booking_uid"] == "new-uid"
    assert values["host_user_id"] == "host2"
    assert values["window_start"] == START
    assert values["window_end"] == END


async def test_insert_pending_returns_dto() -> None:
    sql = FakeSqlExecutor(execute_returning_result=_row(status="pending", zoom_meeting_id=None))

    meeting = await ZoomMeetingDatabaseAdapter(sql).insert_pending(
        booking_uid="uid1",
        host_user_id="host1",
        window_start=START,
        window_end=END,
    )

    assert meeting.status == ZoomMeetingStatus.PENDING
    assert sql.execute_calls[0][1]["booking_uid"] == "uid1"


async def test_needing_repair_passes_bounds() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[{"uid": "a"}, {"uid": "b"}])
    now, settled, starting = START, END, datetime(2025, 12, 1, tzinfo=UTC)

    result = await ZoomMeetingDatabaseAdapter(sql).get_booking_uids_needing_repair(
        now=now,
        settled_before=settled,
        urgent_starting_before=settled,
        urgent_settled_before=now,
        starting_from=starting,
        created_from=starting,
    )

    assert result == ["a", "b"]
    assert sql.fetch_all_calls[0][1] == {
        "now": now,
        "settled_before": settled,
        "urgent_starting_before": settled,
        "urgent_settled_before": now,
        "starting_from": starting,
        "created_from": starting,
    }


async def test_needing_repair_waits_for_booking_to_settle() -> None:
    sql = FakeSqlExecutor()

    await ZoomMeetingDatabaseAdapter(sql).get_booking_uids_needing_repair(
        now=START,
        settled_before=END,
        urgent_starting_before=END,
        urgent_settled_before=START,
        starting_from=datetime(2025, 12, 1, tzinfo=UTC),
        created_from=datetime(2025, 11, 1, tzinfo=UTC),
    )

    query = " ".join(sql.fetch_all_calls[0][0].split())
    assert (
        '( b."updatedAt" IS NULL OR b."updatedAt" < (CAST(:settled_before AS timestamptz) AT TIME ZONE \'UTC\') OR'
        in query
    )
    urgent = (
        "OR ( b.\"startTime\" < (CAST(:urgent_starting_before AS timestamptz) AT TIME ZONE 'UTC') "
        "AND b.\"{column}\" < (CAST(:urgent_settled_before AS timestamptz) AT TIME ZONE 'UTC') )"
    )
    assert urgent.format(column="createdAt") in query
    assert urgent.format(column="updatedAt") in query


async def test_update_checks_version_and_returns_the_stored_row() -> None:
    meeting = ZoomMeetingDTO(
        id=1,
        booking_uid="uid1",
        host_user_id="host1",
        window_start=START,
        window_end=END,
        status=ZoomMeetingStatus.SCHEDULED,
        version=3,
    )
    sql = FakeSqlExecutor(execute_returning_result=_row(version=4))

    saved = await ZoomMeetingDatabaseAdapter(sql).update(meeting, expected_status=ZoomMeetingStatus.SCHEDULED)

    assert saved is not None
    assert saved.version == 4
    query, values = sql.execute_calls[0]
    query = " ".join(query.split())
    assert "AND version = :version" in query
    assert "version = version + 1" in query
    assert values["version"] == 3


async def test_update_from_stale_version_returns_none() -> None:
    meeting = ZoomMeetingDTO(
        id=1,
        booking_uid="uid1",
        host_user_id="host1",
        window_start=START,
        window_end=END,
        status=ZoomMeetingStatus.SCHEDULED,
    )

    assert await ZoomMeetingDatabaseAdapter(FakeSqlExecutor()).update(meeting, expected_status=meeting.status) is None


async def test_insert_without_host_does_not_overwrite_an_existing_row() -> None:
    sql = FakeSqlExecutor(execute_returning_result=_row(status="cancelled", host_user_id=None, zoom_meeting_id=None))
    adapter = ZoomMeetingDatabaseAdapter(sql)

    meeting = await adapter.insert_without_host(
        booking_uid="uid1",
        status=ZoomMeetingStatus.CANCELLED,
        window_start=START,
        window_end=END,
    )

    assert meeting is not None
    assert meeting.host_user_id is None
    query, values = sql.execute_calls[0]
    assert "ON CONFLICT (booking_uid) DO NOTHING" in " ".join(query.split())
    assert values == {"booking_uid": "uid1", "status": "cancelled", "window_start": START, "window_end": END}

    sql.execute_returning_result = None
    assert (
        await adapter.insert_without_host(
            booking_uid="uid1",
            status=ZoomMeetingStatus.CANCELLED,
            window_start=START,
            window_end=END,
        )
        is None
    )


async def test_get_in_window_selects_scheduled_rows_covering_now() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_row()])

    rows = await ZoomMeetingDatabaseAdapter(sql).get_in_window(now=START)

    assert [row.zoom_meeting_id for row in rows] == [77]
    query, values = sql.fetch_all_calls[-1]
    assert "status = 'scheduled' AND window_start <= :now AND window_end > :now" in query
    assert values == {"now": START}


async def test_needing_repair_leaves_rowless_bookings_made_before_zoom_to_the_migration() -> None:
    sql = FakeSqlExecutor()

    await ZoomMeetingDatabaseAdapter(sql).get_booking_uids_needing_repair(
        now=START,
        settled_before=END,
        urgent_starting_before=END,
        urgent_settled_before=START,
        starting_from=datetime(2025, 12, 1, tzinfo=UTC),
        created_from=datetime(2025, 11, 1, tzinfo=UTC),
    )

    query = " ".join(sql.fetch_all_calls[0][0].split())
    assert "zm.id IS NULL AND b.\"createdAt\" >= (CAST(:created_from AS timestamptz) AT TIME ZONE 'UTC')" in query


async def test_needing_repair_leaves_rowless_bookings_made_in_jitsi_alone() -> None:
    sql = FakeSqlExecutor()

    await ZoomMeetingDatabaseAdapter(sql).get_booking_uids_needing_repair(
        now=START,
        settled_before=END,
        urgent_starting_before=END,
        urgent_settled_before=START,
        starting_from=datetime(2025, 12, 1, tzinfo=UTC),
        created_from=datetime(2025, 11, 1, tzinfo=UTC),
    )

    query = " ".join(sql.fetch_all_calls[0][0].split())
    assert "AND b.metadata ->> 'jitsiMeetingFor' IS DISTINCT FROM b.uid" in query


async def test_needing_repair_does_not_wait_after_its_own_failed_attempt() -> None:
    sql = FakeSqlExecutor()

    await ZoomMeetingDatabaseAdapter(sql).get_booking_uids_needing_repair(
        now=START,
        settled_before=END,
        urgent_starting_before=END,
        urgent_settled_before=START,
        starting_from=datetime(2025, 12, 1, tzinfo=UTC),
        created_from=datetime(2025, 11, 1, tzinfo=UTC),
    )

    query = " ".join(sql.fetch_all_calls[0][0].split())
    assert "( zm.updated_at < :settled_before OR zm.last_error IS NOT NULL OR (" in query
    assert "AND zm.updated_at < :urgent_settled_before )" in query
