from datetime import UTC, datetime

import pytest

from app.controllers.club_access_messages import (
    admin_alert,
    keep_notice,
    locked_notice,
    transferred_notice,
    unlocked_notice,
    warn_transfer_freeze,
    warn_transfer_unpaid,
)
from app.dtos import BookingClientDTO
from tests.factories import make_booking


START = datetime(2026, 1, 10, 9, 30, tzinfo=UTC)  # 12:30 in Moscow
DEADLINE = datetime(2026, 1, 8, 15, 45, tzinfo=UTC)  # 18:45 in Moscow
ZONE = "Europe/Moscow"
EVIL_NAME = "<b>x</b>"


def booking_for(*, name: str = "Anna") -> object:
    return make_booking(
        start_time=START,
        uid="uid-42",
        client=BookingClientDTO(name=name, email="client@example.test", time_zone="Europe/Moscow"),
    )


def all_texts(*, name: str = "Anna", time_zone: str = ZONE) -> list[str]:
    booking = booking_for(name=name)
    return [
        warn_transfer_unpaid(booking=booking, pay_before=DEADLINE, time_zone=time_zone),
        warn_transfer_freeze(booking=booking, leave_before=DEADLINE, time_zone=time_zone),
        keep_notice(booking=booking, reason="unpaid", time_zone=time_zone),
        keep_notice(booking=booking, reason="freeze", time_zone=time_zone),
        transferred_notice(booking=booking, time_zone=time_zone),
    ]


def test_every_text_has_the_consultation_time_in_the_psychologist_zone() -> None:
    for text in all_texts():
        assert "10-01-2026, 12:30" in text


def test_time_follows_the_given_zone() -> None:
    for text in all_texts(time_zone="Asia/Yekaterinburg"):
        assert "10-01-2026, 14:30" in text


def test_warnings_carry_the_exact_deadline_in_the_same_zone() -> None:
    booking = booking_for()
    assert "08-01-2026, 18:45" in warn_transfer_unpaid(booking=booking, pay_before=DEADLINE, time_zone=ZONE)
    assert "08-01-2026, 18:45" in warn_transfer_freeze(booking=booking, leave_before=DEADLINE, time_zone=ZONE)


def test_keep_notice_never_says_transferred() -> None:
    booking = booking_for()
    for reason in ("freeze", "unpaid"):
        assert "передан" not in keep_notice(booking=booking, reason=reason, time_zone=ZONE).lower()
        assert "передать" not in keep_notice(booking=booking, reason=reason, time_zone=ZONE).lower()


def test_transferred_notice_does_not_name_a_colleague() -> None:
    assert "передан" in transferred_notice(booking=booking_for(), time_zone=ZONE)


def test_client_name_is_escaped_in_every_text() -> None:
    for text in all_texts(name=EVIL_NAME):
        assert EVIL_NAME not in text
        assert "&lt;b&gt;x&lt;/b&gt;" in text


def test_naive_datetimes_are_rejected() -> None:
    naive = datetime(2026, 1, 10, 9, 30)  # noqa: DTZ001
    booking = make_booking(start_time=naive)
    with pytest.raises(ValueError, match="aware"):
        transferred_notice(booking=booking, time_zone=ZONE)
    with pytest.raises(ValueError, match="aware"):
        warn_transfer_unpaid(booking=booking_for(), pay_before=naive, time_zone=ZONE)
    with pytest.raises(ValueError, match="aware"):
        warn_transfer_freeze(booking=booking_for(), leave_before=naive, time_zone=ZONE)


@pytest.mark.parametrize("time_zone", ["", "Not/AZone"])
def test_bad_zone_falls_back_to_utc(time_zone: str) -> None:
    for text in all_texts(time_zone=time_zone):
        assert "10-01-2026, 09:30" in text


def test_locked_notice_explains_how_it_reopens() -> None:
    unpaid = locked_notice(reason="unpaid")
    freeze = locked_notice(reason="freeze")
    assert "оплат" in unpaid
    assert "заморозк" in freeze
    assert unpaid != freeze


def test_unlocked_notice_is_not_empty() -> None:
    assert "восстановлен" in unlocked_notice()


ALL_KINDS = [
    "no_candidate",
    "deadline_missed",
    "commercial",
    "late",
    "undelivered",
    "switch_off",
    "stale_snapshot",
    "limit_exceeded",
]


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_admin_alert_has_ids_and_no_personal_data(kind: str) -> None:
    text = admin_alert(
        kind=kind,
        booking_uid="uid-42",
        booking_user_uuid="user-uuid-1",
        email="psychologist@example.test",
        name="Ivan Petrov",
    )
    assert "uid-42" in text
    assert "user-uuid-1" in text
    assert "@example.test" not in text
    assert "Ivan" not in text
    assert "\n" not in text


def test_admin_alert_renders_only_allow_listed_details_and_escapes() -> None:
    text = admin_alert(kind="limit_exceeded", count="7", limit="5", note="leaked-value", reason="<i>")
    assert "7" in text
    assert "5" in text
    assert "leaked-value" not in text
    assert "&lt;i&gt;" in text


def test_admin_alert_unknown_kind_raises() -> None:
    with pytest.raises(ValueError, match="kind"):
        admin_alert(kind="nope")  # type: ignore[arg-type]
