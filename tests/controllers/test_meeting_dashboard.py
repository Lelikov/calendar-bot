import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from app.clients.zoom_client.exceptions import (
    ZoomBudgetExceededError,
    ZoomError,
    ZoomNotFoundError,
    ZoomRateLimitError,
)
from app.controllers.meeting_dashboard import (
    COLLECT_GIVE_UP_AFTER,
    COLLECT_WINDOW,
    DASHBOARD_BUDGET_SECONDS,
    DASHBOARD_LOCK_KEY,
    LIVE_QOS_WINDOW,
    MeetingDashboardController,
)
from app.controllers.meeting_log import MeetingLogController
from app.dtos import (
    DashboardConnectionDTO,
    DashboardQosDTO,
    MeetingLogEntryDTO,
    MeetingLogSource,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
    ZoomRegistrantDTO,
)
from tests.fakes import FakeCache, FakeMeetingLogDb, FakeZoomClient, FakeZoomMeetingDb


FIXTURES = Path(__file__).parent.parent / "fixtures" / "zoom_dashboard"
NOW = datetime(2026, 11, 16, 20, 20, tzinfo=UTC)
ORGANIZER_REGISTRANT = "Y-0EHZYeSIadxM22RGF2Kg"
CLIENT_REGISTRANT = "KkxUUH3xRta1yOsZKIDkXA"
SESSION_UUID = "session-uuid=="
STARTED = datetime(2026, 11, 16, 20, 18, tzinfo=UTC)
ENDED = datetime(2026, 11, 16, 20, 22, tzinfo=UTC)
UUID_A = "past-a=="
UUID_B = "past-b=="


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def load_connections(name: str = "live_participants.json") -> list[DashboardConnectionDTO]:
    return [
        DashboardConnectionDTO(
            participant_uuid=item["participant_uuid"],
            user_id=item["user_id"],
            registrant_id=item.get("registrant_id") or None,
            user_name=item.get("user_name"),
            email=item.get("email"),
            join_time=_time(item.get("join_time")),
            leave_time=_time(item.get("leave_time")),
            leave_reason=item.get("leave_reason") or None,
            raw=item,
        )
        for item in json.loads((FIXTURES / name).read_text())["participants"]
    ]


def load_qos(name: str = "live_qos.json") -> list[DashboardQosDTO]:
    return [
        DashboardQosDTO(
            participant_uuid=item["participant_uuid"],
            user_id=item["user_id"],
            points=tuple(item["user_qos"]),
        )
        for item in json.loads((FIXTURES / name).read_text())["participants"]
    ]


def make_row(row_id: int = 7, zoom_meeting_id: int = 555) -> ZoomMeetingDTO:
    return ZoomMeetingDTO(
        id=row_id,
        booking_uid=f"booking-{row_id}",
        host_user_id="host-1",
        window_start=datetime(2026, 11, 16, 20, 0, tzinfo=UTC),
        window_end=datetime(2026, 11, 16, 21, 0, tzinfo=UTC),
        status=ZoomMeetingStatus.SCHEDULED,
        zoom_meeting_id=zoom_meeting_id,
        organizer=ZoomRegistrantDTO(registrant_id=ORGANIZER_REGISTRANT, join_url="u", email="o@example.test"),
        client=ZoomRegistrantDTO(registrant_id=CLIENT_REGISTRANT, join_url="u", email="c@example.test"),
    )


class Env:
    def __init__(self) -> None:
        self.zoom_db = FakeZoomMeetingDb()
        self.log_db = FakeMeetingLogDb()
        self.zoom_client = FakeZoomClient()
        self.cache = FakeCache()
        self.clock = 0.0
        self.controller = MeetingDashboardController(
            zoom_db=self.zoom_db,
            zoom_client=self.zoom_client,
            log_db=self.log_db,
            cache=self.cache,
            meeting_log=MeetingLogController(log_db=self.log_db, zoom_db=self.zoom_db),
            monotonic=lambda: self.clock,
        )

    def add_running(self, row_id: int = 7, zoom_meeting_id: int = 555) -> None:
        self.zoom_db.add(make_row(row_id, zoom_meeting_id))
        key = str(zoom_meeting_id)
        self.zoom_client.metrics[key] = {"uuid": f"{SESSION_UUID}{zoom_meeting_id}"}
        self.zoom_client.connections[key] = load_connections()
        self.zoom_client.qos[key] = load_qos()

    def kinds(self, kind: str) -> list:
        return [entry for entry in self.log_db.entries if entry.kind == kind]

    def log(self, kind: str, *, at: datetime, meeting_uuid: str | None = None, zoom_meeting_id: int = 555) -> None:
        self.log_db.entries.append(
            MeetingLogEntryDTO(
                occurred_at=at,
                source=MeetingLogSource.ZOOM_WEBHOOK,
                kind=kind,
                booking_uid="booking-7",
                meeting_row_id=7,
                zoom_meeting_id=zoom_meeting_id,
                meeting_uuid=meeting_uuid,
            ),
        )

    def add_session(self, meeting_uuid: str, *, started: datetime, ended: datetime, zoom_meeting_id: int = 555) -> None:
        self.log("meeting_started", at=started, meeting_uuid=meeting_uuid, zoom_meeting_id=zoom_meeting_id)
        self.log("meeting_ended", at=ended, meeting_uuid=meeting_uuid, zoom_meeting_id=zoom_meeting_id)

    def add_past(self, meeting_uuid: str) -> None:
        self.zoom_client.connections[meeting_uuid] = load_connections("past_participants.json")
        self.zoom_client.qos[meeting_uuid] = load_qos("past_qos.json")

    def past_calls(self) -> list[tuple[str, str]]:
        return [(name, kwargs["meeting"]) for name, kwargs in self.zoom_client.calls if kwargs.get("live") is False]

    def collected(self) -> dict[str, dict]:
        return {entry.dedup_key: entry.data for entry in self.kinds("qos_collected")}

    async def run_after_end(self, minutes: int, *, ended: datetime = ENDED) -> int:
        return (await self.controller.run(now=ended + timedelta(minutes=minutes))).collected


@pytest.fixture
def env() -> Env:
    return Env()


async def test_polls_meetings_in_window_and_writes_connections_and_qos(env: Env) -> None:
    env.add_running()

    polled = (await env.controller.run(now=NOW)).polled

    assert polled == 1
    connections = env.kinds("connection")
    assert len(connections) == 2
    assert {entry.role for entry in connections} == {"organizer", "client"}
    qos = env.kinds("qos")
    assert len(qos) == sum(len(item.points) for item in load_qos())
    assert {entry.role for entry in qos} == {"organizer", "client"}
    entry = qos[0]
    assert entry.meeting_row_id == 7
    assert entry.booking_uid == "booking-7"
    assert entry.meeting_uuid == f"{SESSION_UUID}555"
    assert entry.occurred_at.tzinfo is not None
    assert entry.dedup_key == (
        f"qos:{SESSION_UUID}555:{entry.participant_uuid}:{entry.participant_user_id}:{entry.data['raw']['date_time']}"
    )
    assert set(entry.data) == {"raw", "metrics"}


async def test_repeated_poll_overwrites_the_same_points(env: Env) -> None:
    env.add_running()

    await env.controller.run(now=NOW)
    first = (len(env.kinds("connection")), len(env.kinds("qos")))
    await env.controller.run(now=NOW)

    assert (len(env.kinds("connection")), len(env.kinds("qos"))) == first


async def test_not_running_meeting_is_skipped_quietly(env: Env) -> None:
    env.zoom_db.add(make_row())

    polled = (await env.controller.run(now=NOW)).polled

    assert polled == 0
    assert env.log_db.entries == []
    assert [name for name, _ in env.zoom_client.calls] == ["get_meeting_metrics"]


async def test_rate_limit_stops_the_step(env: Env) -> None:
    env.add_running(7, 555)
    env.add_running(8, 556)
    env.zoom_client.failures[("get_meeting_metrics", "555")] = ZoomRateLimitError("429")

    polled = (await env.controller.run(now=NOW)).polled

    assert polled == 0
    assert [kwargs["meeting"] for _, kwargs in env.zoom_client.calls] == ["555"]


async def test_error_on_one_meeting_does_not_stop_others(env: Env) -> None:
    env.add_running(7, 555)
    env.add_running(8, 556)
    env.zoom_client.failures[("get_participants", "555")] = ZoomError("boom")

    polled = (await env.controller.run(now=NOW)).polled

    assert polled == 1
    assert {entry.meeting_row_id for entry in env.log_db.entries} == {8}


async def test_missing_live_data_mid_poll_is_an_error_for_that_meeting_only(env: Env) -> None:
    env.add_running(7, 555)
    env.add_running(8, 556)
    env.zoom_client.failures[("get_participants_qos", "555")] = ZoomNotFoundError("gone")

    assert (await env.controller.run(now=NOW)).polled == 1


async def test_held_lock_skips_polling(env: Env) -> None:
    env.add_running()
    await env.cache.acquire_lock(key=DASHBOARD_LOCK_KEY, ttl_seconds=60)

    assert (await env.controller.run(now=NOW)).polled == 0
    assert env.zoom_client.calls == []


async def test_lock_is_released_after_polling(env: Env) -> None:
    env.add_running()

    await env.controller.run(now=NOW)

    assert await env.cache.acquire_lock(key=DASHBOARD_LOCK_KEY, ttl_seconds=60) is not None


async def test_budget_stops_starting_new_meetings(env: Env) -> None:
    env.add_running(7, 555)
    env.add_running(8, 556)

    async def spend_budget() -> None:
        env.clock += DASHBOARD_BUDGET_SECONDS + 1

    env.zoom_client.hooks["get_participants_qos"] = spend_budget

    polled = (await env.controller.run(now=NOW)).polled

    assert polled == 1
    assert {entry.meeting_row_id for entry in env.log_db.entries} == {7}


async def test_first_pass_waits_five_minutes(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)

    assert await env.run_after_end(4) == 0
    assert env.past_calls() == []

    assert await env.run_after_end(6) == 1

    assert env.past_calls() == [("get_participants", UUID_A), ("get_participants_qos", UUID_A)]
    (collect_pass,) = env.kinds("qos_collect_pass")
    assert collect_pass.dedup_key == f"collect_pass:{UUID_A}:0"
    assert (collect_pass.meeting_uuid, collect_pass.zoom_meeting_id) == (UUID_A, 555)
    connections = env.kinds("connection")
    assert {entry.role for entry in connections} == {"organizer", "client"}
    assert all(entry.meeting_uuid == UUID_A for entry in connections)
    organizer = next(entry for entry in connections if entry.role == "organizer")
    assert organizer.dedup_key == f"connection:{UUID_A}:{organizer.participant_uuid}:{organizer.participant_user_id}"
    assert organizer.data["leave_time"] == "2026-11-16T20:21:50+00:00"
    assert organizer.data["leave_reason"].startswith("Организатор Тест")
    assert len(env.kinds("qos")) == sum(len(item.points) for item in load_qos("past_qos.json"))
    assert {entry.role for entry in env.kinds("qos")} == {"organizer", "client"}
    assert env.collected() == {}


async def test_second_pass_after_thirty_minutes_marks_collected(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)

    assert await env.run_after_end(6) == 1
    assert await env.run_after_end(20) == 0
    assert await env.run_after_end(31) == 1

    assert [entry.dedup_key for entry in env.kinds("qos_collect_pass")] == [
        f"collect_pass:{UUID_A}:0",
        f"collect_pass:{UUID_A}:1",
    ]
    assert env.collected() == {f"collected:{UUID_A}": {}}
    (collected,) = env.kinds("qos_collected")
    assert (collected.meeting_uuid, collected.zoom_meeting_id) == (UUID_A, 555)
    calls = len(env.past_calls())
    assert await env.run_after_end(45) == 0
    assert len(env.past_calls()) == calls


async def test_past_data_overwrites_live_points(env: Env) -> None:
    env.add_running()
    live_uuid = f"{SESSION_UUID}555"
    await env.controller.run(now=NOW)
    live_points = len(env.kinds("qos"))
    participant = load_qos()[0]
    past_point = {**participant.points[0], "cpu_usage": {"zoom_avg_cpu_usage": "99%"}}
    del env.zoom_client.metrics["555"]
    env.log("meeting_ended", at=ENDED, meeting_uuid=live_uuid)
    env.zoom_client.connections[live_uuid] = load_connections()
    env.zoom_client.qos[live_uuid] = [
        DashboardQosDTO(
            participant_uuid=participant.participant_uuid,
            user_id=participant.user_id,
            points=(past_point,),
        ),
    ]

    assert await env.run_after_end(6) == 1

    assert len(env.kinds("qos")) == live_points
    key = f"qos:{live_uuid}:{participant.participant_uuid}:{participant.user_id}:{past_point['date_time']}"
    (entry,) = (entry for entry in env.kinds("qos") if entry.dedup_key == key)
    assert entry.data["raw"] == past_point


async def test_session_found_by_numeric_id_without_webhooks(env: Env) -> None:
    past_meeting = json.loads((FIXTURES / "past_meeting.json").read_text())
    session_uuid = past_meeting["uuid"]
    env.log("meeting_closed", at=ENDED)
    env.zoom_client.metrics["555"] = past_meeting
    env.add_past(session_uuid)

    assert await env.run_after_end(6) == 1

    assert env.past_calls() == [
        ("get_meeting_metrics", "555"),
        ("get_participants", session_uuid),
        ("get_participants_qos", session_uuid),
    ]
    assert {entry.meeting_uuid for entry in env.kinds("connection")} == {session_uuid}
    assert all(entry.meeting_row_id == 7 for entry in env.kinds("qos"))

    assert await env.run_after_end(31) == 1

    assert [name for name, _ in env.past_calls()].count("get_meeting_metrics") == 1
    assert env.collected() == {f"collected:{session_uuid}": {}}


async def test_meeting_without_any_session_is_given_up_after_the_last_pass(env: Env) -> None:
    env.log("meeting_closed", at=ENDED)

    assert await env.run_after_end(6) == 0
    assert await env.run_after_end(31) == 0

    assert env.past_calls() == [("get_meeting_metrics", "555"), ("get_meeting_metrics", "555")]
    assert env.collected() == {"collected:meeting:555": {"missing": True}}
    assert await env.run_after_end(32) == 0
    assert len(env.past_calls()) == 2


async def test_empty_past_data_is_marked_missing(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)

    assert await env.run_after_end(6) == 1
    assert await env.run_after_end(31) == 1

    assert env.collected() == {f"collected:{UUID_A}": {"missing": True}}


async def test_data_of_the_first_pass_is_not_missing(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)
    await env.run_after_end(6)
    env.zoom_client.connections.pop(UUID_A)
    env.zoom_client.qos.pop(UUID_A)

    await env.run_after_end(31)

    assert env.collected() == {f"collected:{UUID_A}": {}}


async def test_not_found_past_data_counts_as_an_empty_pass(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.zoom_client.failures[("get_participants", UUID_A)] = ZoomNotFoundError("not ready")

    with capture_logs() as logs:
        assert await env.run_after_end(6) == 1
        assert await env.run_after_end(31) == 1

    assert env.collected() == {f"collected:{UUID_A}": {"missing": True}}
    assert {log["log_level"] for log in logs if UUID_A in log["event"]} == {"warning"}
    assert not any("exc_info" in log for log in logs)


async def test_restarted_meeting_collects_every_session(env: Env) -> None:
    env.add_session(
        UUID_A,
        started=datetime(2026, 11, 16, 20, 5, tzinfo=UTC),
        ended=datetime(2026, 11, 16, 20, 10, tzinfo=UTC),
    )
    env.add_session(UUID_B, started=datetime(2026, 11, 16, 20, 12, tzinfo=UTC), ended=ENDED)
    env.add_past(UUID_A)
    env.add_past(UUID_B)

    assert await env.run_after_end(6) == 2
    assert await env.run_after_end(31) == 2

    assert set(env.collected()) == {f"collected:{UUID_A}", f"collected:{UUID_B}"}
    assert {entry.meeting_uuid for entry in env.kinds("connection")} == {UUID_A, UUID_B}


async def test_running_session_of_a_restarted_meeting_waits_for_its_own_end(env: Env) -> None:
    first_end = datetime(2026, 11, 16, 20, 10, tzinfo=UTC)
    env.add_session(UUID_A, started=datetime(2026, 11, 16, 20, 5, tzinfo=UTC), ended=first_end)
    env.log("meeting_started", at=datetime(2026, 11, 16, 20, 12, tzinfo=UTC), meeting_uuid=UUID_B)

    assert await env.run_after_end(6, ended=first_end) == 1

    assert {meeting for _, meeting in env.past_calls()} == {UUID_A}

    second_end = datetime(2026, 11, 16, 20, 40, tzinfo=UTC)
    env.log("meeting_ended", at=second_end, meeting_uuid=UUID_B)

    assert await env.run_after_end(3, ended=second_end) == 1
    assert [entry.dedup_key for entry in env.kinds("qos_collect_pass")][-1] == f"collect_pass:{UUID_A}:1"
    assert await env.run_after_end(6, ended=second_end) == 1
    assert [entry.dedup_key for entry in env.kinds("qos_collect_pass")][-1] == f"collect_pass:{UUID_B}:0"


async def test_session_known_only_from_dashboard_does_not_take_another_sessions_end(env: Env) -> None:
    first_end = datetime(2026, 11, 16, 20, 10, tzinfo=UTC)
    env.add_session(UUID_A, started=datetime(2026, 11, 16, 20, 5, tzinfo=UTC), ended=first_end)
    # Session B lost its meeting_started: only the live poll's connections know it, and it is still running.
    env.log("connection", at=datetime(2026, 11, 16, 20, 13, tzinfo=UTC), meeting_uuid=UUID_B)

    for minutes in (6, 31, 45):
        await env.run_after_end(minutes, ended=first_end)

    assert {meeting for _, meeting in env.past_calls()} == {UUID_A}
    assert set(env.collected()) == {f"collected:{UUID_A}"}

    second_end = datetime(2026, 11, 16, 21, 0, tzinfo=UTC)
    env.log("meeting_ended", at=second_end, meeting_uuid=UUID_B)
    env.add_past(UUID_B)

    assert await env.run_after_end(6, ended=second_end) == 1
    assert await env.run_after_end(31, ended=second_end) == 1

    assert [entry.dedup_key for entry in env.kinds("qos_collect_pass") if entry.meeting_uuid == UUID_B] == [
        f"collect_pass:{UUID_B}:0",
        f"collect_pass:{UUID_B}:1",
    ]
    assert env.collected()[f"collected:{UUID_B}"] == {}


async def test_session_without_start_ends_with_the_meeting_close(env: Env) -> None:
    first_end = datetime(2026, 11, 16, 20, 10, tzinfo=UTC)
    env.add_session(UUID_A, started=datetime(2026, 11, 16, 20, 5, tzinfo=UTC), ended=first_end)
    env.log("connection", at=datetime(2026, 11, 16, 20, 13, tzinfo=UTC), meeting_uuid=UUID_B)
    env.log("meeting_closed", at=ENDED)
    env.add_past(UUID_A)
    env.add_past(UUID_B)

    await env.run_after_end(4)
    assert {meeting for _, meeting in env.past_calls()} == {UUID_A}

    assert await env.run_after_end(6) == 1
    assert await env.run_after_end(31) == 2

    assert env.collected() == {f"collected:{UUID_A}": {}, f"collected:{UUID_B}": {}}
    assert ("get_participants", UUID_B) in env.past_calls()


async def test_pass_with_a_failed_point_write_is_retried(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)
    failing_point = f"qos:{UUID_A}:"
    env.log_db.failing_keys.add(failing_point)

    assert await env.run_after_end(6) == 0

    assert env.kinds("qos_collect_pass") == []
    assert env.kinds("connection")
    reads = len(env.past_calls())

    env.log_db.failing_keys.clear()
    assert await env.run_after_end(7) == 1

    assert len(env.past_calls()) == reads + 2
    (collect_pass,) = env.kinds("qos_collect_pass")
    assert collect_pass.dedup_key == f"collect_pass:{UUID_A}:0"
    assert len(env.kinds("qos")) == collect_pass.data["qos_points"]


async def test_last_pass_with_a_failed_write_is_not_marked_collected(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)
    assert await env.run_after_end(6) == 1
    env.log_db.failing_keys.add(f"connection:{UUID_A}:")

    assert await env.run_after_end(31) == 0

    assert [entry.dedup_key for entry in env.kinds("qos_collect_pass")] == [f"collect_pass:{UUID_A}:0"]
    assert env.collected() == {}

    env.log_db.failing_keys.clear()
    assert await env.run_after_end(32) == 1

    assert env.collected() == {f"collected:{UUID_A}": {}}


async def test_last_pass_whose_marker_failed_is_not_marked_collected(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)
    assert await env.run_after_end(6) == 1
    env.log_db.failing_keys.add(f"collect_pass:{UUID_A}:1")

    await env.run_after_end(31)

    assert env.collected() == {}
    env.log_db.failing_keys.clear()
    assert await env.run_after_end(32) == 1
    assert env.collected() == {f"collected:{UUID_A}": {}}


async def test_reconnect_without_registrant_keeps_the_role(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)
    organizer = env.zoom_client.connections[UUID_A][0]
    reconnect = DashboardConnectionDTO(
        participant_uuid=organizer.participant_uuid,
        user_id="99999999",
        registrant_id=None,
        user_name=organizer.user_name,
        email=None,
        join_time=ENDED,
        leave_time=None,
        leave_reason=None,
        raw={"participant_uuid": organizer.participant_uuid, "user_id": "99999999"},
    )
    env.zoom_client.connections[UUID_A].append(reconnect)

    await env.run_after_end(6)

    roles = {entry.participant_user_id: entry.role for entry in env.kinds("connection")}
    assert roles[organizer.user_id] == roles["99999999"] == "organizer"
    organizer_qos = [entry for entry in env.kinds("qos") if entry.participant_uuid == organizer.participant_uuid]
    assert {entry.role for entry in organizer_qos} == {"organizer"}


async def test_error_in_one_session_does_not_stop_others(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_session(UUID_B, started=STARTED, ended=ENDED, zoom_meeting_id=556)
    env.add_past(UUID_A)
    env.add_past(UUID_B)
    env.zoom_client.failures[("get_participants_qos", UUID_A)] = ZoomError("boom")

    assert await env.run_after_end(6) == 1

    assert [entry.meeting_uuid for entry in env.kinds("qos_collect_pass")] == [UUID_B]


async def test_budget_is_checked_before_every_collection_request(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)

    async def spend_budget() -> None:
        env.clock += DASHBOARD_BUDGET_SECONDS + 1

    env.zoom_client.hooks["get_participants"] = spend_budget

    assert await env.run_after_end(6) == 0

    assert env.past_calls() == [("get_participants", UUID_A)]
    assert env.kinds("qos_collect_pass") == []


async def test_every_dashboard_call_gets_the_budget_deadline(env: Env) -> None:
    env.clock = 100.0
    env.add_running(7, 555)
    env.add_session(UUID_A, started=STARTED, ended=ENDED, zoom_meeting_id=556)
    env.add_past(UUID_A)

    await env.controller.run(now=ENDED + timedelta(minutes=6))

    dashboard_calls = [kwargs for name, kwargs in env.zoom_client.calls if name.startswith("get_")]
    assert len(dashboard_calls) == 5
    assert {kwargs["deadline"] for kwargs in dashboard_calls} == {100.0 + DASHBOARD_BUDGET_SECONDS}


async def test_deadline_passed_inside_pagination_stops_the_step(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_session(UUID_B, started=STARTED, ended=ENDED, zoom_meeting_id=556)
    env.add_past(UUID_A)
    env.add_past(UUID_B)
    env.zoom_client.failures[("get_participants", UUID_A)] = ZoomBudgetExceededError("deadline passed")

    with capture_logs() as logs:
        assert await env.run_after_end(6) == 0

    assert env.past_calls() == [("get_participants", UUID_A)]
    assert env.kinds("qos_collect_pass") == []
    assert [log["log_level"] for log in logs] == ["warning"]
    assert "budget" in logs[0]["event"]
    assert not any("exc_info" in log for log in logs)
    assert env.cache.acquired == [DASHBOARD_LOCK_KEY]


async def test_polling_and_collection_share_one_lock_and_budget(env: Env) -> None:
    env.add_running()
    env.add_session(UUID_A, started=STARTED, ended=ENDED, zoom_meeting_id=556)
    env.add_past(UUID_A)

    async def spend_budget() -> None:
        env.clock += DASHBOARD_BUDGET_SECONDS + 1

    env.zoom_client.hooks["get_participants_qos"] = spend_budget

    result = await env.controller.run(now=ENDED + timedelta(minutes=6))

    assert (result.polled, result.collected) == (1, 0)
    assert env.past_calls() == []
    assert env.cache.acquired == [DASHBOARD_LOCK_KEY]


async def test_rate_limit_while_polling_stops_collection_too(env: Env) -> None:
    env.add_running()
    env.add_session(UUID_A, started=STARTED, ended=ENDED, zoom_meeting_id=556)
    env.add_past(UUID_A)
    env.zoom_client.failures[("get_meeting_metrics", "555")] = ZoomRateLimitError("429")

    result = await env.controller.run(now=ENDED + timedelta(minutes=6))

    assert (result.polled, result.collected) == (0, 0)
    assert env.past_calls() == []


HARDWARE_FIELDS = ("mac_addr", "harddisk_id", "pc_name", "customer_key", "domain", "sip_uri")


async def test_connection_keeps_only_listed_participant_fields(env: Env) -> None:
    env.zoom_db.add(make_row())
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)
    assert all(field in env.zoom_client.connections[UUID_A][0].raw for field in HARDWARE_FIELDS)

    await env.run_after_end(6)

    connections = env.kinds("connection")
    assert connections
    for entry in connections:
        assert not set(HARDWARE_FIELDS) & set(entry.data)
        assert {"device", "os", "ip_address", "network_type", "join_time", "leave_time"} <= set(entry.data)


async def test_live_poll_writes_only_recent_points(env: Env) -> None:
    env.add_running()
    participant = env.zoom_client.qos["555"][0]
    old_time = (NOW - LIVE_QOS_WINDOW - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_point = {**participant.points[0], "date_time": old_time}
    env.zoom_client.qos["555"][0] = DashboardQosDTO(
        participant_uuid=participant.participant_uuid,
        user_id=participant.user_id,
        points=(old_point, *participant.points),
    )

    await env.controller.run(now=NOW)

    times = {entry.data["raw"]["date_time"] for entry in env.kinds("qos")}
    assert old_time not in times
    assert len(env.kinds("qos")) == sum(len(item.points) for item in load_qos())


async def test_final_collection_writes_every_point(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)
    participant = env.zoom_client.qos[UUID_A][0]
    old_time = (STARTED - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env.zoom_client.qos[UUID_A][0] = DashboardQosDTO(
        participant_uuid=participant.participant_uuid,
        user_id=participant.user_id,
        points=({**participant.points[0], "date_time": old_time}, *participant.points),
    )

    await env.run_after_end(6)

    assert old_time in {entry.data["raw"]["date_time"] for entry in env.kinds("qos")}


async def test_meeting_that_ended_before_the_window_is_not_collected(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)

    await env.controller.run(now=ENDED + COLLECT_WINDOW + timedelta(minutes=1))

    assert env.past_calls() == []
    assert env.log_db.entries[2:] == []


async def test_session_whose_reads_keep_failing_is_given_up(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.zoom_client.failures[("get_participants", UUID_A)] = ZoomError("boom")

    assert await env.run_after_end(6) == 0
    assert await env.run_after_end(31) == 0
    calls = len(env.past_calls())

    give_up = int(COLLECT_GIVE_UP_AFTER.total_seconds() // 60)
    assert await env.run_after_end(give_up) == 1

    assert len(env.past_calls()) == calls
    assert env.collected() == {f"collected:{UUID_A}": {"missing": True, "gave_up": True}}
    assert await env.run_after_end(give_up + 1) == 0
    assert len(env.past_calls()) == calls


async def test_meeting_whose_session_lookup_keeps_failing_is_given_up(env: Env) -> None:
    env.log("meeting_closed", at=ENDED)
    env.zoom_client.failures[("get_meeting_metrics", "555")] = ZoomError("boom")

    await env.run_after_end(6)
    await env.run_after_end(31)
    calls = len(env.past_calls())

    await env.run_after_end(int(COLLECT_GIVE_UP_AFTER.total_seconds() // 60))

    assert len(env.past_calls()) == calls
    assert env.collected() == {"collected:meeting:555": {"missing": True, "gave_up": True}}


async def test_session_with_both_passes_but_no_marker_gets_marked(env: Env) -> None:
    env.add_session(UUID_A, started=STARTED, ended=ENDED)
    env.add_past(UUID_A)
    await env.run_after_end(6)
    env.log_db.failing = True
    await env.run_after_end(31)
    env.log_db.failing = False
    # The second pass got written later, but its qos_collected marker did not.
    env.log_db.entries.append(
        MeetingLogEntryDTO(
            occurred_at=ENDED,
            source=MeetingLogSource.ZOOM_DASHBOARD,
            kind="qos_collect_pass",
            zoom_meeting_id=555,
            meeting_uuid=UUID_A,
            dedup_key=f"collect_pass:{UUID_A}:1",
            data={"participants": 0, "qos_points": 0},
        ),
    )
    assert env.collected() == {}
    calls = len(env.past_calls())

    assert await env.run_after_end(32) == 1

    assert env.collected() == {f"collected:{UUID_A}": {}}
    assert len(env.past_calls()) == calls
    assert await env.run_after_end(33) == 0
