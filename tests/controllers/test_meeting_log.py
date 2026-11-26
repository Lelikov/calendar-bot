from datetime import UTC, datetime, timedelta

import pytest
from structlog.testing import capture_logs

from app.controllers.meeting_log import MeetingLogController
from app.dtos import MeetingLogEntryDTO, MeetingLogSource, ZoomMeetingDTO, ZoomMeetingStatus
from tests.fakes import FakeMeetingLogDb, FakeZoomMeetingDb


NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=1)


def make_row(*, row_id: int = 7, zoom_meeting_id: int | None = 555) -> ZoomMeetingDTO:
    return ZoomMeetingDTO(
        id=row_id,
        booking_uid="booking-uid",
        host_user_id="host",
        window_start=NOW,
        window_end=NOW,
        status=ZoomMeetingStatus.SCHEDULED,
        zoom_meeting_id=zoom_meeting_id,
    )


def make_entry(**overrides: object) -> MeetingLogEntryDTO:
    fields = {"occurred_at": NOW, "source": MeetingLogSource.ZOOM_WEBHOOK, "kind": "participant_joined"}
    return MeetingLogEntryDTO(**{**fields, "zoom_meeting_id": 555, **overrides})


def make_controller() -> tuple[MeetingLogController, FakeMeetingLogDb, FakeZoomMeetingDb]:
    log_db = FakeMeetingLogDb()
    zoom_db = FakeZoomMeetingDb()
    return MeetingLogController(log_db=log_db, zoom_db=zoom_db), log_db, zoom_db


async def test_record_bot_fills_row_and_zoom_ids_from_meeting() -> None:
    controller, log_db, _ = make_controller()

    await controller.record_bot(kind="meeting_created", booking_uid="booking-uid", meeting=make_row())

    (entry,) = log_db.entries
    assert (entry.meeting_row_id, entry.zoom_meeting_id) == (7, 555)
    assert entry.source == MeetingLogSource.BOT
    assert entry.kind == "meeting_created"
    assert entry.booking_uid == "booking-uid"


async def test_record_resolves_owner_from_current_row() -> None:
    controller, log_db, zoom_db = make_controller()
    zoom_db.add(make_row())

    await controller.record(make_entry())

    (entry,) = log_db.entries
    assert (entry.meeting_row_id, entry.booking_uid) == (7, "booking-uid")


async def test_record_resolves_owner_of_recreated_meeting_from_log() -> None:
    controller, log_db, _ = make_controller()
    log_db.entries.append(make_entry(meeting_row_id=7, booking_uid="booking-uid", kind="meeting_created"))

    await controller.record(make_entry(dedup_key="k"))

    assert log_db.entries[-1].meeting_row_id == 7
    assert log_db.entries[-1].booking_uid == "booking-uid"


async def test_record_keeps_unknown_owner_empty() -> None:
    controller, log_db, _ = make_controller()

    await controller.record(make_entry())

    assert log_db.entries[0].meeting_row_id is None


async def test_failed_write_does_not_raise() -> None:
    controller, log_db, _ = make_controller()
    log_db.failing = True

    with capture_logs() as logs:
        assert await controller.record_bot(kind="meeting_created", booking_uid="booking-uid") is False
        assert await controller.record(make_entry()) is False

    assert [log["log_level"] for log in logs] == ["error", "error"]
    assert all(log["exc_info"] for log in logs)


async def test_successful_write_returns_true() -> None:
    controller, _, _ = make_controller()

    assert await controller.record_bot(kind="meeting_created", booking_uid="booking-uid") is True
    assert await controller.record(make_entry()) is True


def log_entry(kind: str, **overrides: object) -> MeetingLogEntryDTO:
    return make_entry(kind=kind, **overrides)


async def test_fake_counts_collection_passes_by_qos_collect_pass_kind() -> None:
    log_db = FakeMeetingLogDb()
    log_db.entries += [
        log_entry("qos_collect_pass", meeting_uuid="u1"),
        log_entry("qos_collect_pass", meeting_uuid="u1"),
        log_entry("qos_collect_pass", meeting_uuid="u2"),
        log_entry("dashboard_collection_pass", meeting_uuid="u1"),
    ]

    assert await log_db.get_collection_passes("u1") == 2


async def test_fake_session_uuids_ignore_other_kinds() -> None:
    log_db = FakeMeetingLogDb()
    log_db.entries += [
        log_entry("meeting_started", meeting_uuid="u1"),
        log_entry("connection", meeting_uuid="u2"),
        log_entry("meeting_ended", meeting_uuid="u1"),
        log_entry("participant_joined", meeting_uuid="u3"),
        log_entry("meeting_started"),
    ]

    assert await log_db.get_session_uuids(555) == ["u1", "u2"]


async def test_fake_meeting_closed_counts_as_ended_and_owner_is_filled() -> None:
    log_db = FakeMeetingLogDb()
    log_db.entries += [
        log_entry("meeting_created", source=MeetingLogSource.BOT, meeting_row_id=7, booking_uid="booking-uid"),
        log_entry("meeting_closed"),
    ]

    (session,) = await log_db.get_sessions_to_collect(ended_after=SINCE, ended_before=NOW)

    assert (session.zoom_meeting_id, session.meeting_row_id, session.booking_uid) == (555, 7, "booking-uid")
    assert session.meeting_uuid is None
    assert session.ended_at == NOW


async def test_fake_session_uuid_comes_from_meeting_ended_with_earliest_end() -> None:
    log_db = FakeMeetingLogDb()
    later = datetime(2026, 11, 16, 13, 0, tzinfo=UTC)
    log_db.entries += [
        log_entry("meeting_closed", occurred_at=later, meeting_uuid="other"),
        log_entry("meeting_ended", meeting_uuid="u1"),
    ]

    (session,) = await log_db.get_sessions_to_collect(ended_after=SINCE, ended_before=later)

    assert (session.meeting_uuid, session.ended_at) == ("u1", NOW)
    earlier = datetime(2026, 11, 16, 11, 0, tzinfo=UTC)
    assert await log_db.get_sessions_to_collect(ended_after=SINCE, ended_before=earlier) == []


async def test_fake_skips_meeting_that_ended_before_the_window() -> None:
    log_db = FakeMeetingLogDb()
    log_db.entries += [
        log_entry("meeting_ended", occurred_at=SINCE, meeting_uuid="old"),
        log_entry("meeting_ended", occurred_at=SINCE + timedelta(minutes=1), meeting_uuid="new", zoom_meeting_id=556),
    ]

    sessions = await log_db.get_sessions_to_collect(ended_after=SINCE, ended_before=NOW)

    assert [session.meeting_uuid for session in sessions] == ["new"]


async def test_fake_excludes_meeting_whose_sessions_are_all_collected() -> None:
    log_db = FakeMeetingLogDb()
    log_db.entries += [
        log_entry("meeting_started", meeting_uuid="u1"),
        log_entry("meeting_ended", meeting_uuid="u2"),
        log_entry("qos_collected", meeting_uuid="u1", dedup_key="collected:u1"),
    ]
    assert len(await log_db.get_sessions_to_collect(ended_after=SINCE, ended_before=NOW)) == 1

    log_db.entries.append(log_entry("qos_collected", meeting_uuid="u2", dedup_key="collected:u2"))

    assert await log_db.get_sessions_to_collect(ended_after=SINCE, ended_before=NOW) == []


async def test_fake_includes_meeting_with_no_known_session() -> None:
    log_db = FakeMeetingLogDb()
    log_db.entries.append(log_entry("meeting_closed"))

    assert len(await log_db.get_sessions_to_collect(ended_after=SINCE, ended_before=NOW)) == 1


async def test_fake_excludes_meeting_given_up_without_a_session() -> None:
    log_db = FakeMeetingLogDb()
    log_db.entries += [
        log_entry("meeting_closed"),
        log_entry("qos_collected", dedup_key="collected:meeting:555"),
    ]

    assert await log_db.get_sessions_to_collect(ended_after=SINCE, ended_before=NOW) == []


async def test_fake_collection_pass_makes_its_session_known() -> None:
    log_db = FakeMeetingLogDb()
    log_db.entries += [
        log_entry("meeting_closed"),
        log_entry("qos_collect_pass", meeting_uuid="u1"),
        log_entry("qos_collected", meeting_uuid="u1", dedup_key="collected:u1"),
    ]

    assert await log_db.get_session_uuids(555) == ["u1"]
    assert await log_db.get_sessions_to_collect(ended_after=SINCE, ended_before=NOW) == []


async def test_fake_find_owner_takes_newest_by_insertion_on_equal_time() -> None:
    log_db = FakeMeetingLogDb()
    log_db.entries += [
        log_entry("a", meeting_row_id=1, booking_uid="old"),
        log_entry("b", meeting_row_id=2, booking_uid="new"),
    ]

    assert await log_db.find_owner(555) == (2, "new")


class SteppingClock:
    """datetime stand-in whose now() moves a minute forward on every call, like repair job retries."""

    def __init__(self) -> None:
        self.calls = 0

    def now(self, tz: object = None) -> datetime:  # noqa: ARG002
        self.calls += 1
        return NOW + timedelta(minutes=self.calls - 1)


async def test_repeated_entry_keeps_first_time_and_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.controllers.meeting_log.datetime", SteppingClock())
    controller, log_db, _ = make_controller()

    for _ in range(3):
        written = await controller.record_bot(
            kind="shortener_error",
            booking_uid="booking-uid",
            meeting=make_row(),
            data={"step": "create"},
            repeat_key="7:0:booking-uid:create:x",
        )
        assert written

    (entry,) = log_db.entries
    assert entry.occurred_at == NOW
    assert entry.dedup_key == "shortener_error:7:0:booking-uid:create:x"
    assert entry.data == {"step": "create", "count": 3, "last_at": (NOW + timedelta(minutes=2)).isoformat()}


async def test_repeat_with_another_key_is_a_new_entry() -> None:
    controller, log_db, _ = make_controller()

    await controller.record_bot(kind="shortener_error", booking_uid="b", data={"step": "create"}, repeat_key="a")
    await controller.record_bot(kind="shortener_error", booking_uid="b", data={"step": "update"}, repeat_key="b")

    assert [entry.data["step"] for entry in log_db.entries] == ["create", "update"]
    assert [entry.data["count"] for entry in log_db.entries] == [1, 1]
