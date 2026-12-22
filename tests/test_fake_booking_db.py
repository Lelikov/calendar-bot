"""FakeBookingDb must behave like the SQL of BookingDatabaseAdapter's club methods, or later tests lie."""

import inspect
from datetime import UTC, datetime, timedelta

import pytest

from app.dtos import ClubUserDTO, UserDTO
from app.interfaces.booking import IBookingDatabaseAdapter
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


async def test_get_unlocked_user_contacts_skips_locked_and_keeps_four_fields() -> None:
    db = FakeBookingDb()
    db.add_user(_user(1, locked_by_club=True))
    db.add_user(_user(2))

    [contact] = await db.get_unlocked_user_contacts()

    assert (contact.id, contact.uuid, contact.email, contact.name) == (2, "uuid-2", "u2@example.test", "Jane")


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


def test_fake_has_every_protocol_method_with_the_same_parameters() -> None:
    names = [
        name
        for name, member in inspect.getmembers(IBookingDatabaseAdapter, inspect.isfunction)
        if not name.startswith("_")
    ]
    assert names
    for name in names:
        # The Protocol's `...` stubs are inherited, so a method missing on the fake would still be found by getattr.
        assert name in vars(FakeBookingDb), f"{name} is not defined on FakeBookingDb itself"
        assert inspect.iscoroutinefunction(getattr(IBookingDatabaseAdapter, name)), name
        assert inspect.iscoroutinefunction(vars(FakeBookingDb)[name]), name
        expected = inspect.signature(getattr(IBookingDatabaseAdapter, name)).parameters
        actual = inspect.signature(getattr(FakeBookingDb, name)).parameters
        assert [(p.name, p.kind) for p in actual.values()] == [(p.name, p.kind) for p in expected.values()], name


async def test_user_reads_follow_the_adapter() -> None:
    db = FakeBookingDb()
    db.add_user(_user(1, telegram_chat_id=11))
    db.add_user(_user(2, telegram_chat_id=22, locked_by_club=True))
    db.add_user(_user(3, telegram_chat_id=None))

    assert (await db.get_user_by_email("u1@example.test")).telegram_chat_id == 11
    assert (await db.get_user_by_id(2)).locked is True
    assert await db.get_user_by_id(99) is None
    assert await db.get_user_by_email("nobody@example.test") is None
    assert await db.get_organizer_chat_id("u1@example.test") == 11
    assert await db.get_organizer_chat_id("u2@example.test") is None  # locked
    assert await db.get_organizer_chat_id("u3@example.test") is None  # no chat


async def test_booking_reads_follow_the_adapter_and_return_copies() -> None:
    db = FakeBookingDb()
    db.bookings = [
        make_booking(uid="in", start_time=T0, end_time=T0 + timedelta(hours=1), metadata={"a": "1"}),
        make_booking(uid="edge", id=2, start_time=T0 + timedelta(hours=1), end_time=T0 + timedelta(hours=2)),
        make_booking(uid="out", id=3, start_time=T0 + timedelta(hours=2), end_time=T0 + timedelta(hours=3)),
        make_booking(uid="cancelled", id=4, status="cancelled", start_time=T0),
    ]

    listed = await db.get_bookings(T0, T0 + timedelta(hours=1))
    assert [b.uid for b in listed] == ["in", "edge"]
    assert (await db.get_booking("cancelled")).status == "cancelled"
    assert await db.get_booking("missing") is None

    listed[0].metadata["a"] = "mutated"
    (await db.get_booking("in")).metadata["b"] = "mutated"
    assert db.bookings[0].metadata == {"a": "1"}

    await db.update_booking_meeting_url("in", "https://z", "zoom")
    assert (await db.get_booking("in")).metadata == {"a": "1", "zoom": "https://z"}


async def test_unused_methods_raise_not_implemented() -> None:
    db = FakeBookingDb()
    with pytest.raises(NotImplementedError):
        await db.get_zoom_license_limits()
    with pytest.raises(NotImplementedError):
        await db.get_attendee_bookings_by_email(email="a@b.c")


async def test_booking_reads_show_the_current_user_like_the_sql_join() -> None:
    db = FakeBookingDb()
    db.add_user(_user(1))
    db.bookings = [
        make_booking(
            uid="b1",
            user_id=1,
            start_time=T0,
            end_time=T0 + timedelta(hours=1),
            user=UserDTO(id=1, name="Old", email="old@x.test", locked=False, time_zone="UTC"),
        ),
    ]

    await db.set_locked_by_club(user_id=1, value=True)

    for booking in (
        await db.get_booking("b1"),
        (await db.get_bookings(T0 - timedelta(days=1), T0 + timedelta(days=1)))[0],
        (await db.get_organizer_bookings(user_id=1, ends_after=T0 - timedelta(days=1)))[0],
    ):
        assert booking.user.locked is True
        assert (booking.user.name, booking.user.email) == ("Jane", "u1@example.test")
    assert db.bookings[0].user.locked is False


async def test_get_booking_starts_answers_known_uids_only_and_records_the_call() -> None:
    db = FakeBookingDb()
    db.bookings.append(make_booking(uid="in", start_time=T0, status="accepted"))
    db.bookings.append(make_booking(uid="other", start_time=T0))

    found = await db.get_booking_starts(booking_uids=["in", "missing"])

    assert found == {"in": (T0, "accepted")}
    assert db.get_booking_starts_calls == [["in", "missing"]]
