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
from app.controllers.notification import NotificationController
from app.dtos import BookingClientDTO, BookingDTO, TriggerEvent
from tests.factories import make_booking, make_settings, make_user


START = datetime(2026, 1, 10, 9, 30, tzinfo=UTC)  # 12:30 in Moscow
DEADLINE = datetime(2026, 1, 8, 15, 45, tzinfo=UTC)  # 18:45 in Moscow
ZONE = "Europe/Moscow"
EVIL_NAME = "<b>x</b>"


HOST = "https://booking.example"
CLIENT_EMAIL = "client@example.test"


def booking_for(*, name: str = "Anna", **overrides: object) -> BookingDTO:
    return make_booking(
        start_time=START,
        uid="uid-42",
        client=BookingClientDTO(name=name, email=CLIENT_EMAIL, time_zone="Europe/Moscow"),
        **overrides,
    )


def all_texts(*, name: str = "Anna", time_zone: str = ZONE) -> list[str]:
    booking = booking_for(name=name)
    common = {"time_zone": time_zone, "booking_host_url": HOST}
    return [
        warn_transfer_unpaid(booking=booking, pay_before=DEADLINE, **common),
        warn_transfer_freeze(booking=booking, leave_before=DEADLINE, **common),
        keep_notice(booking=booking, reason="unpaid", **common),
        keep_notice(booking=booking, reason="freeze", **common),
        transferred_notice(booking=booking, **common),
    ]


def test_every_text_has_the_consultation_time_in_the_psychologist_zone() -> None:
    for text in all_texts():
        assert "10 января, 12:30" in text


def test_every_text_labels_the_zone_like_the_organizer_texts() -> None:
    for text in all_texts():
        assert "🌍 <b>Часовой пояс:</b> Москва" in text
    for text in all_texts(time_zone="Asia/Novosibirsk"):
        assert "10 января, 16:30" in text
        assert "🌍 <b>Часовой пояс:</b> Новосибирск" in text


def test_warnings_name_the_zone_next_to_the_deadline() -> None:
    booking = booking_for()
    text = warn_transfer_unpaid(
        booking=booking,
        pay_before=DEADLINE,
        time_zone="Asia/Novosibirsk",
        booking_host_url=HOST,
    )
    assert "<b>8 января, 22:45</b> (Новосибирск)" in text


def test_warnings_carry_the_exact_deadline_in_the_same_zone() -> None:
    booking = booking_for()
    common = {"time_zone": ZONE, "booking_host_url": HOST}
    assert "8 января, 18:45" in warn_transfer_unpaid(booking=booking, pay_before=DEADLINE, **common)
    assert "8 января, 18:45" in warn_transfer_freeze(booking=booking, leave_before=DEADLINE, **common)


def test_texts_show_no_client_name_or_email_only_the_info_link() -> None:
    for text in all_texts(name="Zinaida Unique"):
        assert "Zinaida" not in text
        assert CLIENT_EMAIL not in text
        assert f'<a href="{HOST}/booking/uid-42">Информация о клиенте</a>' in text


def test_info_link_is_the_one_the_organizer_texts_use() -> None:
    notification_controller = NotificationController(
        db=None,
        bot=None,
        settings=make_settings(),
        email_controller=None,
    )
    organizer_text = notification_controller._get_telegram_notification_text(  # noqa: SLF001
        booking=booking_for(),
        time_zone=ZONE,
        meeting_url=None,
        trigger_event=TriggerEvent.BOOKING_CREATED,
    )
    assert organizer_text is not None
    organizer_host = notification_controller.settings.booking_host_url
    organizer_link = next(line for line in organizer_text.splitlines() if "Информация" in line)
    club_link = next(line for line in all_texts()[0].splitlines() if "Информация" in line)
    assert organizer_link.replace(organizer_host, HOST) == club_link


FORBIDDEN_IN_KEEP = ("передан", "передать", "отдать", "другому", "другой психолог")


def test_keep_notice_mentions_no_handover() -> None:
    for reason in ("freeze", "unpaid"):
        text = keep_notice(booking=booking_for(), reason=reason, time_zone=ZONE, booking_host_url=HOST).lower()
        for word in FORBIDDEN_IN_KEEP:
            assert word not in text
    assert "подписка на дату консультации не оплачена" in keep_notice(
        booking=booking_for(),
        reason="unpaid",
        time_zone=ZONE,
        booking_host_url=HOST,
    )
    assert "приходится на период фриза" in keep_notice(
        booking=booking_for(),
        reason="freeze",
        time_zone=ZONE,
        booking_host_url=HOST,
    )


def test_transferred_notice_does_not_name_the_new_organizer() -> None:
    new_organizer = make_user(name="Zakhar Newcomer", email="newcomer@example.test", username="zakhar-newcomer")
    text = transferred_notice(booking=booking_for(user=new_organizer), time_zone=ZONE, booking_host_url=HOST)
    assert "Zakhar" not in text
    assert "Newcomer" not in text
    assert "newcomer@example.test" not in text
    assert "zakhar-newcomer" not in text
    assert "Твоё участие в этой консультации больше не требуется." in text


def test_naive_datetimes_are_rejected() -> None:
    naive = datetime(2026, 1, 10, 9, 30)  # noqa: DTZ001
    common = {"time_zone": ZONE, "booking_host_url": HOST}
    with pytest.raises(ValueError, match="aware"):
        transferred_notice(booking=make_booking(start_time=naive), **common)
    with pytest.raises(ValueError, match="aware"):
        warn_transfer_unpaid(booking=booking_for(), pay_before=naive, **common)
    with pytest.raises(ValueError, match="aware"):
        warn_transfer_freeze(booking=booking_for(), leave_before=naive, **common)


@pytest.mark.parametrize("time_zone", ["", "Not/AZone"])
def test_bad_zone_falls_back_to_utc_and_says_so(time_zone: str) -> None:
    for text in all_texts(time_zone=time_zone):
        assert "10 января, 09:30" in text
        assert "🌍 <b>Часовой пояс:</b> UTC" in text
    unpaid = all_texts(time_zone=time_zone)[0]
    assert "<b>8 января, 15:45</b> (UTC)" in unpaid


def test_locked_notice_explains_how_it_reopens() -> None:
    unpaid = locked_notice(reason="unpaid")
    freeze = locked_notice(reason="freeze")
    assert "продлишь подписку" in unpaid
    assert "фриза завершится" in freeze
    assert unpaid != freeze


def test_unlocked_notice_is_not_empty() -> None:
    assert "восстановлен" in unlocked_notice()


ALL_KINDS = [
    "no_candidate",
    "deadline_missed",
    "commercial",
    "late",
    "not_permitted",
    "undelivered",
    "notice_undelivered",
    "switch_off",
    "stale_snapshot",
    "limit_exceeded",
    "transfer_limit_exceeded",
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
    text = admin_alert(kind="limit_exceeded", count="7", limit="5", note="leaked-value", booking_uid="<i>")
    assert "7" in text
    assert "5" in text
    assert "leaked-value" not in text
    assert "&lt;i&gt;" in text


def test_admin_alert_unknown_kind_raises() -> None:
    with pytest.raises(ValueError, match="kind"):
        admin_alert(kind="nope")  # type: ignore[arg-type]


def test_admin_alert_stays_one_line_and_collapses_whitespace() -> None:
    text = admin_alert(kind="late", booking_uid="a\nb\r\n  c", start="x\ty")
    assert "\n" not in text
    assert "\r" not in text
    assert "booking_uid=a b c" in text
    assert "start=x y" in text


@pytest.mark.parametrize(
    "reason",
    ["no_candidate", "booking_changed", "too_late", "not_permitted", "commercial", "freeze", "unpaid"],
)
def test_admin_alert_keeps_known_reasons(reason: str) -> None:
    assert f"reason={reason}" in admin_alert(kind="late", reason=reason)


def test_admin_alert_renders_unknown_reason_as_unknown() -> None:
    text = admin_alert(kind="late", reason="Ivan Petrov ivan@example.test")
    assert "reason=unknown" in text
    assert "Ivan" not in text
    assert "@" not in text


def test_late_alert_wording() -> None:
    assert "обнаружена после истечения срока передачи" in admin_alert(kind="late")


def test_the_switch_off_alert_speaks_about_hand_overs_not_about_the_club_step() -> None:
    text = admin_alert(kind="switch_off", booking_uid="b1")

    assert "Автоматическая передача консультаций отключена" in text
    assert "незавершённые передачи" in text
    assert "Клубный шаг" not in text


def test_the_limit_alert_names_what_is_paused_and_what_goes_on() -> None:
    text = admin_alert(kind="limit_exceeded", count="12", limit="10")

    for paused in (
        "новые блокировки записи",
        "отправка предупреждений",
        "передача консультаций",
        "обновление периодов неоплаты",
        "очистка данных отвязанных психологов",
    ):
        assert paused in text
    assert "приостановлены" in text
    assert "Снятие блокировок и очистка периодов неоплаты продолжаются" in text
    assert "тик" not in text
    assert "count=12" in text


def test_calendar_sync_failed_alert_is_written_for_the_admins_and_names_the_booking() -> None:
    text = admin_alert(
        kind="calendar_sync_failed",
        booking_uid="b1",
        attempt_key="b1:k1",
        start="2027-02-01T12:00:00+00:00",
    )

    assert "календар" in text
    assert "события в календарях прежнего и нового психолога, письма участникам и напоминания клиенту" in text
    assert "в календаре психолога" not in text
    assert "booking_uid=b1" in text
