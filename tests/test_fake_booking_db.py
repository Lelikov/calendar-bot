"""FakeBookingDb must behave like the SQL of BookingDatabaseAdapter's club methods, or later tests lie."""

from datetime import UTC, datetime, timedelta

import pytest

from app.dtos import ClubUserDTO
from tests.factories import make_booking
from tests.fakes import FakeBookingDb


T0 = datetime(2027, 1, 14, 12, tzinfo=UTC)


def _user(user_id: int = 1, **overrides: object) -> ClubUserDTO:
    values = {
        "id": user_id,
        "uuid": f"uuid-{user_id}",
        "name": "Jane",
        "email": f"u{user_id}@example.test",
        "time_zone": "Europe/Moscow",
        "telegram_chat_id": None,
        "locked": False,
        "locked_by_admin": False,
        "locked_by_club": False,
        "club_unpaid_from": None,
        "club_freeze_start": None,
        "club_freeze_end": None,
    }
    values.update(overrides)
    return ClubUserDTO(**values)


async def test_locked_is_derived_from_both_flags() -> None:
    db = FakeBookingDb()
    db.add_user(_user(1, locked_by_admin=True))
    db.add_user(_user(2))

    await db.set_locked_by_club(user_id=2, value=True)
    await db.set_locked_by_club(user_id=1, value=False)

    assert [(u.locked, u.locked_by_admin, u.locked_by_club) for u in db.users.values()] == [
        (True, True, False),
        (True, False, True),
    ]
    await db.set_locked_by_club(user_id=2, value=False)
    assert db.users[2].locked is False


async def test_get_club_users_includes_locked_and_ignores_uuid_case_and_unknown() -> None:
    db = FakeBookingDb()
    db.add_user(_user(1, locked_by_admin=True))
    db.add_user(_user(2))

    found = await db.get_club_users(uuids=["UUID-1", "missing"])

    assert [u.id for u in found] == [1]
    assert await db.get_club_users(uuids=[]) == []


async def test_get_unlocked_booking_users_skips_locked() -> None:
    db = FakeBookingDb()
    db.add_user(_user(1, locked_by_club=True))
    db.add_user(_user(2))

    assert [u.id for u in await db.get_unlocked_booking_users()] == [2]


async def test_set_club_windows_replaces_all_three_and_keeps_microseconds() -> None:
    db = FakeBookingDb()
    db.add_user(_user(1, club_unpaid_from=T0, locked_by_club=True))
    moment = T0.replace(microsecond=123456)

    await db.set_club_windows(user_id=1, unpaid_from=None, freeze_start=moment, freeze_end=moment + timedelta(days=1))

    user = db.users[1]
    assert (user.club_unpaid_from, user.club_freeze_start, user.club_freeze_end) == (
        None,
        moment,
        moment + timedelta(days=1),
    )
    assert user.locked_by_club is True


async def test_set_club_windows_rejects_naive() -> None:
    db = FakeBookingDb()
    db.add_user(_user(1))

    with pytest.raises(ValueError, match="timezone-aware"):
        await db.set_club_windows(user_id=1, unpaid_from=T0.replace(tzinfo=None), freeze_start=None, freeze_end=None)


async def test_get_organizer_bookings_filters_and_orders_like_the_sql() -> None:
    db = FakeBookingDb()
    db.bookings = [
        make_booking(
            uid="late",
            user_id=1,
            start_time=T0 + timedelta(days=2),
            end_time=T0 + timedelta(days=2, hours=1),
        ),
        make_booking(
            uid="running",
            user_id=1,
            start_time=T0 - timedelta(minutes=30),
            end_time=T0 + timedelta(minutes=30),
        ),
        make_booking(uid="ended", user_id=1, start_time=T0 - timedelta(hours=2), end_time=T0),
        make_booking(uid="cancelled", user_id=1, status="cancelled", end_time=T0 + timedelta(days=1)),
        make_booking(uid="other", user_id=2, end_time=T0 + timedelta(days=1)),
    ]

    result = await db.get_organizer_bookings(user_id=1, ends_after=T0)

    assert [b.uid for b in result] == ["running", "late"]
