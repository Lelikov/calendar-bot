"""Telegram texts of the club access step: pure functions that return HTML.

No I/O, no settings, no clock: the caller passes every moment and the psychologist's time zone. Times are shown
the way the organizer messages show them (TIME_FORMAT, the psychologist's zone); an unknown zone falls back to UTC.
"""

from datetime import datetime
from html import escape
from typing import Literal

import pytz

from app.controllers.notification_format import client_info_link, format_participant_time, time_zone_city
from app.dtos import BookingDTO


Reason = Literal["freeze", "unpaid"]
AlertKind = Literal[
    "no_candidate",
    "deadline_missed",
    "commercial",
    "not_permitted",
    "late",
    "undelivered",
    "notice_undelivered",
    "transfer_incomplete",
    "switch_off",
    "stale_snapshot",
    "limit_exceeded",
    "transfer_limit_exceeded",
]

_ALLOWED_REASONS = frozenset(
    {"no_candidate", "booking_changed", "too_late", "not_permitted", "commercial", "freeze", "unpaid"},
)

_ALERT_TEXTS: dict[str, str] = {
    "no_candidate": "Консультацию некому взять: нет подходящего психолога",
    "deadline_missed": "Консультация не передана до срока",
    "commercial": "Платная консультация не подлежит передаче, остаётся у психолога",
    "not_permitted": "Консультацию не разрешено передавать, она остаётся у психолога",
    "late": "Просрочка обнаружена слишком поздно, передать консультацию уже нельзя",
    "undelivered": ("Предупреждение о передаче консультации не доставлено психологу, сообщите ему об этом вручную"),
    "notice_undelivered": (
        "Сообщение психологу о блокировке или снятии блокировки записи не доставлено в течение суток, "
        "сообщите ему об этом вручную"
    ),
    "transfer_incomplete": (
        "Передача консультации не завершена: проверьте вручную, кто её проводит, "
        "получили ли участники сообщения и кто организатор в Zoom"
    ),
    "switch_off": (
        "Передачи консультаций выключены, при этом есть незавершённые передачи: консультация остаётся у психолога"
    ),
    "stale_snapshot": (
        "Данные клуба об оплате подписок устарели: работа с доступом психологов приостановлена до их обновления"
    ),
    "transfer_limit_exceeded": (
        "Слишком много консультаций нужно передать одновременно: передачи приостановлены, остальная работа продолжается"
    ),
    "limit_exceeded": (
        "Слишком много изменений одновременно. Приостановлены: новые блокировки записи, предупреждения, "
        "передачи консультаций, обновление периодов без оплаты и очистка данных отвязанных психологов. "
        "Снятие блокировок и очистка периодов без оплаты продолжаются"
    ),
}

_ALLOWED_DETAILS = (
    "booking_uid",
    "booking_user_uuid",
    "start",
    "reason",
    "count",
    "limit",
    "attempt_key",
    "age_seconds",
)


def _require_aware(*, moment: datetime) -> None:
    if moment.tzinfo is None or moment.utcoffset() is None:
        msg = "datetime must be timezone-aware"
        raise ValueError(msg)


def _resolve_zone(*, time_zone: str) -> tuple[str, str]:
    """Return the zone to render in and its label; an unknown zone becomes UTC and says so."""
    try:
        pytz.timezone(time_zone)
        return time_zone, time_zone_city(time_zone=time_zone)
    except (pytz.UnknownTimeZoneError, LookupError):
        return "UTC", "UTC"


def _format_moment(*, moment: datetime, zone: str) -> str:
    _require_aware(moment=moment)
    return format_participant_time(time_zone=zone, moment=moment)


def _consultation(*, booking: BookingDTO, zone: str, city: str, booking_host_url: str) -> str:
    start = _format_moment(moment=booking.start_time, zone=zone)
    link = client_info_link(booking_host_url=booking_host_url, booking_uid=booking.uid)
    return f"📅 <b>Время консультации:</b> {start}\n🌍 <b>Часовой пояс:</b> {city}\n{link}"


def warn_transfer_unpaid(*, booking: BookingDTO, pay_before: datetime, time_zone: str, booking_host_url: str) -> str:
    zone, city = _resolve_zone(time_zone=time_zone)
    deadline = _format_moment(moment=pay_before, zone=zone)
    consultation = _consultation(booking=booking, zone=zone, city=city, booking_host_url=booking_host_url)
    return f"""⚠️ <b>Клубная подписка не оплачена на время консультации</b>

{consultation}

Если подписка не будет оплачена до <b>{deadline}</b> ({city}), консультацию передадут другому психологу.
Оплатите подписку, чтобы сохранить консультацию за собой."""


def warn_transfer_freeze(*, booking: BookingDTO, leave_before: datetime, time_zone: str, booking_host_url: str) -> str:
    zone, city = _resolve_zone(time_zone=time_zone)
    deadline = _format_moment(moment=leave_before, zone=zone)
    consultation = _consultation(booking=booking, zone=zone, city=city, booking_host_url=booking_host_url)
    return f"""⚠️ <b>Консультация попадает на заморозку подписки</b>

{consultation}

Если заморозка не будет снята до <b>{deadline}</b> ({city}), консультацию передадут другому психологу."""


def keep_notice(*, booking: BookingDTO, reason: Reason, time_zone: str, booking_host_url: str) -> str:
    zone, city = _resolve_zone(time_zone=time_zone)
    consultation = _consultation(booking=booking, zone=zone, city=city, booking_host_url=booking_host_url)
    cause = "Подписка на это время не оплачена" if reason == "unpaid" else "Это время приходится на заморозку подписки"
    return f"""ℹ️ <b>Консультация остаётся за вами</b>

{consultation}

{cause}. Консультация остаётся за вами, пожалуйста, проведите её."""


def transferred_notice(*, booking: BookingDTO, time_zone: str, booking_host_url: str) -> str:
    zone, city = _resolve_zone(time_zone=time_zone)
    consultation = _consultation(booking=booking, zone=zone, city=city, booking_host_url=booking_host_url)
    return f"""🔁 <b>Консультация передана</b>

{consultation}

Эту консультацию проведёт другой психолог, вам проводить её не нужно."""


def locked_notice(*, reason: Reason) -> str:
    if reason == "unpaid":
        return (
            "🔒 <b>Запись к вам закрыта</b>\n\n"
            "Новые записи к вам закрыты, потому что клубная подписка не оплачена. "
            "Запись откроется снова после оплаты подписки."
        )
    return (
        "🔒 <b>Запись к вам закрыта</b>\n\n"
        "Новые записи к вам закрыты на время заморозки подписки. "
        "Запись откроется снова, когда заморозка закончится."
    )


def unlocked_notice() -> str:
    return "🔓 <b>Запись к вам снова открыта</b>\n\nДоступ восстановлен: новые записи снова возможны."


def _detail_value(*, key: str, value: str) -> str:
    one_line = " ".join(str(value).split())
    if key == "reason" and one_line not in _ALLOWED_REASONS:
        return "unknown"
    return escape(one_line)


def admin_alert(*, kind: AlertKind, **details: str) -> str:
    headline = _ALERT_TEXTS.get(kind)
    if headline is None:
        msg = f"Unknown admin alert kind: {kind!r}"
        raise ValueError(msg)
    parts = [f"{key}={_detail_value(key=key, value=details[key])}" for key in _ALLOWED_DETAILS if key in details]
    suffix = f" ({', '.join(parts)})" if parts else ""
    return f"🚨 {headline}{suffix}"
