import json
from datetime import UTC, datetime, timedelta

from app.adapters.zoom_meeting_log import ZoomMeetingLogDatabaseAdapter
from app.dtos import MeetingLogEntryDTO, MeetingLogSource, MeetingSessionDTO, MeetingSessionEventDTO
from tests.fakes import FakeSqlExecutor


AT = datetime(2026, 1, 1, 12, tzinfo=UTC)
SINCE = AT - timedelta(days=1)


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
    assert "COALESCE(EXCLUDED.booking_uid, zoom_meeting_log.booking_uid)" in query
    assert "COALESCE(EXCLUDED.meeting_row_id, zoom_meeting_log.meeting_row_id)" in query


async def test_add_counting_repeats_keeps_first_entry() -> None:
    sql = FakeSqlExecutor()

    await ZoomMeetingLogDatabaseAdapter(sql).add(_entry(dedup_key="k1", count_repeats=True))

    query = " ".join(sql.execute_calls[0][0].split())
    assert "ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO UPDATE" in query
    assert "'count', COALESCE((zoom_meeting_log.data ->> 'count')::int, 1) + 1" in query
    assert "'last_at', EXCLUDED.data -> 'last_at'" in query
    assert "occurred_at = EXCLUDED.occurred_at" not in query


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
    assert "'qos_collect_pass'" in query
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

    result = await ZoomMeetingLogDatabaseAdapter(sql).get_sessions_to_collect(ended_after=SINCE, ended_before=AT)

    assert sql.fetch_all_calls[0][1] == {"ended_after": SINCE, "ended_before": AT}
    assert result == [MeetingSessionDTO(5, "uid1", 555, "u1", AT)]


async def test_get_collection_passes_counts_entries() -> None:
    sql = FakeSqlExecutor(fetch_one_result={"passes": 2})

    assert await ZoomMeetingLogDatabaseAdapter(sql).get_collection_passes("u1") == 2


async def test_get_sessions_to_collect_skips_meetings_given_up_without_a_session() -> None:
    sql = FakeSqlExecutor()

    await ZoomMeetingLogDatabaseAdapter(sql).get_sessions_to_collect(ended_after=SINCE, ended_before=AT)

    query = sql.fetch_all_calls[0][0]
    assert "'collected:meeting:' || e.zoom_meeting_id" in query
    assert "'qos_collect_pass'" in query


async def test_get_sessions_to_collect_reads_only_recent_ends_and_their_meetings() -> None:
    sql = FakeSqlExecutor()

    await ZoomMeetingLogDatabaseAdapter(sql).get_sessions_to_collect(ended_after=SINCE, ended_before=AT)

    query = " ".join(sql.fetch_all_calls[0][0].split())
    assert "occurred_at > :ended_after AND occurred_at <= :ended_before" in query
    assert "l.zoom_meeting_id IN (SELECT zoom_meeting_id FROM ended)" in query
    assert "LEFT JOIN LATERAL" in query
    assert "DISTINCT ON" not in query


async def test_get_session_events_maps_rows() -> None:
    sql = FakeSqlExecutor(
        fetch_all_result=[
            {"kind": "meeting_started", "meeting_uuid": "u1", "occurred_at": AT.replace(tzinfo=None)},
            {"kind": "meeting_closed", "meeting_uuid": None, "occurred_at": AT},
        ],
    )

    result = await ZoomMeetingLogDatabaseAdapter(sql).get_session_events(555)

    query, values = sql.fetch_all_calls[0]
    assert "'meeting_closed'" in query
    assert values == {"zoom_meeting_id": 555}
    assert result == [
        MeetingSessionEventDTO(kind="meeting_started", meeting_uuid="u1", occurred_at=AT),
        MeetingSessionEventDTO(kind="meeting_closed", meeting_uuid=None, occurred_at=AT),
    ]


async def test_get_entry_data_decodes_json() -> None:
    sql = FakeSqlExecutor(fetch_one_result={"data": json.dumps({"participants": 2})})

    assert await ZoomMeetingLogDatabaseAdapter(sql).get_entry_data("collect_pass:u1:0") == {"participants": 2}
    assert sql.fetch_one_calls[0][1] == {"dedup_key": "collect_pass:u1:0"}


async def test_get_entry_data_without_entry() -> None:
    assert await ZoomMeetingLogDatabaseAdapter(FakeSqlExecutor()).get_entry_data("collect_pass:u1:0") is None
