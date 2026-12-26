import sqlite3
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.adapters.db import _CLUB_USER_SELECT, BookingDatabaseAdapter
from app.dtos import ClubUserDTO
from tests.adapters.test_db import BASE_BOOKING_ROW
from tests.fakes import FakeSqlExecutor


NOW = datetime(2027, 1, 14, 21, 0, 0, 123456, tzinfo=UTC)
NAIVE = datetime(2027, 1, 14, 21, 0, 0, 123456)  # noqa: DTZ001


def _user_row(**overrides: object) -> dict:
    row = {
        "id": 7,
        "uuid": "0b9f1c52-7d5e-4f0a-9d3c-2f1a8e6b4c10",
        "name": "Jane",
        "email": "jane@example.test",
        "timeZone": "Europe/Moscow",
        "telegram_chat_id": 555,
        "locked": True,
        "lockedByAdmin": False,
        "lockedByClub": True,
        "clubUnpaidFrom": NAIVE,
        "clubFreezeStart": None,
        "clubFreezeEnd": NAIVE + timedelta(days=1),
        "isBookingAdmin": False,
    }
    row.update(overrides)
    return row


async def test_set_club_windows_writes_naive_utc_without_rounding() -> None:
    sql = FakeSqlExecutor()
    plus3 = timezone(timedelta(hours=3))

    await BookingDatabaseAdapter(sql).set_club_windows(
        user_id=7,
        unpaid_from=datetime(2027, 1, 15, 0, 0, 0, 123456, tzinfo=plus3),
        freeze_start=None,
        freeze_end=NOW,
    )

    [(query, values)] = sql.execute_calls
    assert values == {"user_id": 7, "unpaid_from": NAIVE, "freeze_start": None, "freeze_end": NAIVE}
    assert values["unpaid_from"].microsecond == 123456
    assert 'SET "clubUnpaidFrom" = :unpaid_from' in query
    assert '"clubFreezeStart" = :freeze_start' in query
    assert '"clubFreezeEnd" = :freeze_end' in query
    assert "WHERE id = :user_id" in query


async def test_set_club_windows_touches_only_window_columns() -> None:
    sql = FakeSqlExecutor()

    await BookingDatabaseAdapter(sql).set_club_windows(user_id=7, unpaid_from=None, freeze_start=None, freeze_end=None)

    [(query, _)] = sql.execute_calls
    assert query.split("SET")[1].split("WHERE")[0].count("=") == 3
    assert "locked" not in query.lower()
    assert "Booking" not in query


@pytest.mark.parametrize("field", ["unpaid_from", "freeze_start", "freeze_end"])
async def test_set_club_windows_rejects_naive_datetime(field: str) -> None:
    sql = FakeSqlExecutor()
    windows: dict = {"unpaid_from": None, "freeze_start": None, "freeze_end": None}
    windows[field] = NAIVE

    with pytest.raises(ValueError, match="timezone-aware"):
        await BookingDatabaseAdapter(sql).set_club_windows(user_id=7, **windows)

    assert sql.execute_calls == []


@pytest.mark.parametrize("value", [True, False])
async def test_set_locked_by_club_writes_only_its_own_column(value: bool) -> None:
    sql = FakeSqlExecutor()

    await BookingDatabaseAdapter(sql).set_locked_by_club(user_id=7, value=value)

    [(query, values)] = sql.execute_calls
    assert values == {"user_id": 7, "value": value}
    assert 'SET "lockedByClub" = :value' in query
    assert "WHERE id = :user_id" in query
    assert query.split("SET")[1].split("WHERE")[0].count("=") == 1
    assert '"lockedByAdmin"' not in query
    assert "locked =" not in query
    assert "Booking" not in query


async def test_get_club_users_without_uuids_does_not_query() -> None:
    sql = FakeSqlExecutor()

    assert await BookingDatabaseAdapter(sql).get_club_users(uuids=[]) == []

    assert sql.fetch_all_calls == []


async def test_get_club_users_maps_rows_and_reads_windows_as_utc() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_user_row()])

    [user] = await BookingDatabaseAdapter(sql).get_club_users(uuids=["0B9F1C52-7D5E-4F0A-9D3C-2F1A8E6B4C10"])

    assert user == ClubUserDTO(
        id=7,
        uuid="0b9f1c52-7d5e-4f0a-9d3c-2f1a8e6b4c10",
        name="Jane",
        email="jane@example.test",
        time_zone="Europe/Moscow",
        telegram_chat_id=555,
        locked=True,
        locked_by_admin=False,
        locked_by_club=True,
        club_unpaid_from=NOW,
        club_freeze_start=None,
        club_freeze_end=NOW + timedelta(days=1),
    )
    assert user.club_unpaid_from.tzinfo is not None


async def test_get_club_users_matches_uuids_as_lowercase_text_without_locked_filter() -> None:
    sql = FakeSqlExecutor()

    await BookingDatabaseAdapter(sql).get_club_users(uuids=["AAA", "bbb"])

    [(query, values)] = sql.fetch_all_calls
    assert values == {"uuids": ["aaa", "bbb"], "social_event_type_id": 30}
    assert "lower(CAST(uuid AS text)) = ANY(CAST(:uuids AS text[]))" in query
    assert "locked =" not in query
    assert "FROM users" in query
    assert "telegram_chat_id" in query


async def test_get_club_users_keeps_missing_chat_id_as_none() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_user_row(telegram_chat_id=None, uuid=_Uuid())])

    [user] = await BookingDatabaseAdapter(sql).get_club_users(uuids=["x"])

    assert user.telegram_chat_id is None
    assert user.uuid == "from-uuid-object"


class _Uuid:
    """A driver may return a uuid object for a `uuid` column; the DTO holds text."""

    def __str__(self) -> str:
        return "from-uuid-object"


async def test_get_unlocked_booking_users_filters_on_locked_flag() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_user_row(locked=False, lockedByClub=False)])

    [user] = await BookingDatabaseAdapter(sql).get_unlocked_booking_users()

    [(query, values)] = sql.fetch_all_calls
    assert values == {"social_event_type_id": 30}
    assert "locked = FALSE" in query
    assert "ORDER BY id" in query
    assert user.locked is False


async def test_get_unlocked_user_contacts_selects_only_id_uuid_email_and_name() -> None:
    sql = FakeSqlExecutor(
        fetch_all_result=[{"id": 7, "uuid": _Uuid(), "email": "jane@example.test", "name": "Jane"}],
    )

    [user] = await BookingDatabaseAdapter(sql).get_unlocked_user_contacts()

    [(query, values)] = sql.fetch_all_calls
    assert values == {}
    assert "SELECT id, uuid, email, name" in query
    assert "locked = FALSE" in query
    assert "ORDER BY id" in query
    # The export must run before the fork's club migration: no club column may be named.
    assert "club" not in query.lower()
    assert "lockedby" not in query.lower()
    assert "timezone" not in query.lower()
    assert (user.id, user.uuid, user.email, user.name) == (7, "from-uuid-object", "jane@example.test", "Jane")


async def test_get_organizer_bookings_query_and_parameters() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[{**BASE_BOOKING_ROW, "assignmentVersion": 4}])

    [booking] = await BookingDatabaseAdapter(sql).get_organizer_bookings(user_id=10, ends_after=NOW)

    [(query, values)] = sql.fetch_all_calls
    assert values == {"user_id": 10, "ends_after": NAIVE}
    assert "b.status = 'accepted'" in query
    assert 'b."userId" = :user_id' in query
    assert 'b."endTime" > :ends_after' in query
    assert query.rstrip().endswith('ORDER BY b."startTime" ASC, b.id ASC, a.id ASC')
    assert "locked" not in query.lower().replace("u.locked as user_locked", "")
    assert booking.assignment_version == 4
    assert booking.uid == "booking-uid"
    assert booking.user is not None
    assert booking.client is not None


async def test_get_organizer_bookings_rejects_naive_ends_after() -> None:
    sql = FakeSqlExecutor()

    with pytest.raises(ValueError, match="timezone-aware"):
        await BookingDatabaseAdapter(sql).get_organizer_bookings(user_id=10, ends_after=NAIVE)

    assert sql.fetch_all_calls == []


async def test_get_booking_and_get_bookings_read_assignment_version() -> None:
    row = {**BASE_BOOKING_ROW, "assignmentVersion": 9}
    sql = FakeSqlExecutor(fetch_one_result=row, fetch_all_result=[row])
    adapter = BookingDatabaseAdapter(sql)

    booking = await adapter.get_booking("booking-uid")
    [listed] = await adapter.get_bookings(NOW, NOW)

    assert booking is not None
    assert booking.assignment_version == 9
    assert listed.assignment_version == 9


async def test_get_organizer_bookings_returns_one_dto_per_booking_for_several_attendees() -> None:
    first = {**BASE_BOOKING_ROW, "client_email": "first@example.test"}
    second = {**BASE_BOOKING_ROW, "client_email": "second@example.test"}
    other = {**BASE_BOOKING_ROW, "id": 2, "uid": "other-uid"}
    sql = FakeSqlExecutor(fetch_all_result=[first, second, other])

    result = await BookingDatabaseAdapter(sql).get_organizer_bookings(user_id=10, ends_after=NOW)

    assert [(b.uid, b.client.email) for b in result] == [
        ("booking-uid", "first@example.test"),
        ("other-uid", "client@example.test"),
    ]


async def test_booking_without_the_fork_column_reads_assignment_version_none() -> None:
    row = {key: value for key, value in BASE_BOOKING_ROW.items() if key != "assignmentVersion"}
    sql = FakeSqlExecutor(fetch_one_result=row, fetch_all_result=[row])
    adapter = BookingDatabaseAdapter(sql)

    booking = await adapter.get_booking("booking-uid")
    [listed] = await adapter.get_bookings(NOW, NOW)
    [organizer] = await adapter.get_organizer_bookings(user_id=10, ends_after=NOW)

    assert booking is not None
    assert (booking.assignment_version, listed.assignment_version, organizer.assignment_version) == (None, None, None)


async def test_get_booking_starts_without_uids_does_not_query() -> None:
    sql = FakeSqlExecutor()

    assert await BookingDatabaseAdapter(sql).get_booking_starts(booking_uids=[]) == {}

    assert sql.fetch_all_calls == []


async def test_get_booking_starts_reads_all_uids_in_one_parameterised_query() -> None:
    sql = FakeSqlExecutor(
        fetch_all_result=[
            {"uid": "b1", "startTime": NAIVE, "status": "accepted"},
            {"uid": "b2", "startTime": NAIVE, "status": "cancelled"},
        ],
    )

    found = await BookingDatabaseAdapter(sql).get_booking_starts(booking_uids=["b1", "b2", "gone"])

    assert found == {"b1": (NOW, "accepted"), "b2": (NOW, "cancelled")}
    assert found["b1"][0].tzinfo is not None
    [(query, values)] = sql.fetch_all_calls
    assert values == {"uids": ["b1", "b2", "gone"]}
    assert "uid = ANY(CAST(:uids AS text[]))" in query


async def test_club_user_read_marks_booking_admins_in_the_same_query() -> None:
    sql = FakeSqlExecutor(fetch_all_result=[_user_row(isBookingAdmin=True)])

    [user] = await BookingDatabaseAdapter(sql).get_club_users(uuids=["aaa"])

    assert user.is_booking_admin is True
    [(query, _)] = sql.fetch_all_calls
    assert "users.role = 'ADMIN'" in query
    assert 'FROM "Membership" m' in query
    assert "m.accepted = TRUE" in query
    assert "m.role IN ('ADMIN', 'OWNER')" in query
    assert 'm."teamId" = (SELECT et."teamId" FROM "EventType" et WHERE et.id = :social_event_type_id)' in query
    assert 'AS "isBookingAdmin"' in query


async def test_club_team_comes_from_the_adapter_setting_as_a_bound_parameter() -> None:
    sql = FakeSqlExecutor()

    await BookingDatabaseAdapter(sql, social_event_type_id=77).get_club_users(uuids=["aaa"])
    await BookingDatabaseAdapter(sql, social_event_type_id=77).get_unlocked_booking_users()

    for query, values in sql.fetch_all_calls:
        assert values["social_event_type_id"] == 77
        assert "77" not in query


def _admin_flags(*, social_event_type_id: int = 30) -> dict[int, bool]:
    """Run the real club user SELECT on a throwaway in-memory SQLite copy of the few tables it reads."""
    db = sqlite3.connect(":memory:")
    db.executescript(
        """
        CREATE TABLE users (id, uuid, name, email, "timeZone", telegram_chat_id, locked, "lockedByAdmin",
            "lockedByClub", "clubUnpaidFrom", "clubFreezeStart", "clubFreezeEnd", role);
        CREATE TABLE "Membership" ("userId", "teamId", role, accepted);
        CREATE TABLE "EventType" (id, "teamId");
        INSERT INTO "EventType" VALUES (30, 1), (31, NULL), (32, 2);
        INSERT INTO users (id, role) VALUES (1, 'USER'), (2, 'USER'), (3, 'USER'), (4, 'USER'), (5, 'ADMIN'),
            (6, 'USER'), (7, 'USER');
        INSERT INTO "Membership" VALUES
            (1, 1, 'ADMIN', 1), (2, 1, 'OWNER', 1), (3, 9, 'OWNER', 1), (4, 1, 'MEMBER', 1),
            (5, 9, 'OWNER', 1), (6, 1, 'OWNER', 0), (7, 2, 'OWNER', 1);
        """,
    )
    db.row_factory = sqlite3.Row
    rows = db.execute(_CLUB_USER_SELECT, {"social_event_type_id": social_event_type_id}).fetchall()
    return {row["id"]: bool(row["isBookingAdmin"]) for row in rows}


def test_only_the_club_team_and_the_site_role_make_a_booking_admin() -> None:
    assert _admin_flags() == {
        1: True,  # ADMIN of the club team
        2: True,  # OWNER of the club team
        3: False,  # OWNER of a team of their own
        4: False,  # plain member of the club team
        5: True,  # site admin by role, whatever the teams
        6: False,  # OWNER of the club team, invitation not accepted
        7: False,  # OWNER of another team
    }


@pytest.mark.parametrize("event_type_id", [31, 999])
def test_event_type_without_a_team_or_missing_gives_no_membership_exemption(event_type_id: int) -> None:
    flags = _admin_flags(social_event_type_id=event_type_id)

    assert [number for number, admin in flags.items() if admin] == [5]
