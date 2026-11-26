import json
from datetime import UTC, datetime

from app.adapters.zoom_meeting_log import ZoomMeetingLogDatabaseAdapter
from app.dtos import MeetingLogEntryDTO, MeetingLogSource, MeetingSessionDTO
from tests.fakes import FakeSqlExecutor


AT = datetime(2026, 1, 1, 12, tzinfo=UTC)


def _entry(**overrides: object) -> MeetingLogEntryDTO:
    values: dict = {
        "occurred_at": AT,
        "source": MeetingLogSource.BOT,
        "kind": "meeting_created",
        "booking_uid": "uid1",
        "meeting_row_id": 5,
        "zoom_meeting_id": 555,
        "data": {"host": "h1"},
    }
    values.update(overrides)
    return MeetingLogEntryDTO(**values)


async def test_add_without_dedup_key_inserts() -> None:
    sql = FakeSqlExecutor()

    await ZoomMeetingLogDatabaseAdapter(sql).add(_entry())

    assert len(sql.execute_calls) == 1
    query, values = sql.execute_calls[0]
    assert "INSERT INTO zoom_meeting_log" in query
    assert "ON CONFLICT" not in query
    assert values["source"] == "bot"
    assert values["dedup_key"] is None
    assert json.loads(values["data"]) == {"host": "h1"}


async def test_add_with_dedup_key_upserts() -> None:
    sql = FakeSqlExecutor()

    await ZoomMeetingLogDatabaseAdapter(sql).add(_entry(dedup_key="k1"))

    query, values = sql.execute_calls[0]
    assert "ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO UPDATE" in query
    assert values["dedup_key"] == "k1"


async def test_find_owner_returns_newest_row() -> None:
    sql = FakeSqlExecutor(fetch_one_result={"meeting_row_id": 5, "booking_uid": "uid1"})

    result = await ZoomMeetingLogDatabaseAdapter(sql).find_owner(555)

    assert result == (5, "uid1")
    assert sql.fetch_one_calls[0][1] == {"zoom_meeting_id": 555}


async def test_find_owner_without_entries() -> None:
    result = await ZoomMeetingLogDatabaseAdapter(FakeSqlExecutor()).find_owner(555)

    assert result == (None, None)


async def test_get_session_uuids_reads_started_and_connection_entries() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[{"meeting_uuid": "u1"}, {"meeting_uuid": "u2"}])

    result = await ZoomMeetingLogDatabaseAdapter(sql).get_session_uuids(555)

    query, values = sql.fetch_all_calls[0]
    assert "'meeting_started'" in query
    assert "'connection'" in query
    assert "'meeting_ended'" in query
    assert values == {"zoom_meeting_id": 555}
    assert result == ["u1", "u2"]


async def test_get_sessions_to_collect_maps_rows() -> None:
    sql = FakeSqlExecutor(
        fetch_all_result=[
            {
                "meeting_row_id": 5,
                "booking_uid": "uid1",
                "zoom_meeting_id": 555,
                "meeting_uuid": "u1",
                "ended_at": AT.replace(tzinfo=None),
            },
        ],
    )

    result = await ZoomMeetingLogDatabaseAdapter(sql).get_sessions_to_collect(ended_before=AT)

    assert sql.fetch_all_calls[0][1] == {"ended_before": AT}
    assert result == [MeetingSessionDTO(5, "uid1", 555, "u1", AT)]


async def test_get_collection_passes_counts_entries() -> None:
    sql = FakeSqlExecutor(fetch_one_result={"passes": 2})

    assert await ZoomMeetingLogDatabaseAdapter(sql).get_collection_passes("u1") == 2
