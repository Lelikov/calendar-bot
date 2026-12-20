"""Telegram texts of the club access step: pure functions that return HTML.

No I/O, no settings, no clock: the caller passes every moment and the psychologist's time zone. Times are shown
the way the organizer messages show them (TIME_FORMAT, the psychologist's zone); an unknown zone falls back to UTC.
"""

from datetime import datetime
from html import escape
from typing import Literal

import pytz

from app.controllers.notification import TIME_FORMAT
from app.dtos import BookingDTO


Reason = Literal["freeze", "unpaid"]
AlertKind = Literal[
    "no_candidate",
    "deadline_missed",
    "commercial",
    "late",
    "undelivered",
    "switch_off",
    "stale_snapshot",
    "limit_exceeded",
]

_ALERT_TEXTS: dict[str, str] = {
    "no_candidate": "Консультацию некому взять: нет подходящего психолога",
    "deadline_missed": "Консультация не передана до срока",
    "commercial": "Платная консультация не подлежит передаче, остаётся у психолога",
    "late": "Нарушение обнаружено слишком поздно, передать консультацию уже нельзя",
    "undelivered": "Предупреждение не доставлено психологу",
    "switch_off": "Клубный шаг выключен, при этом есть незавершённые передачи",
    "stale_snapshot": "Клубные данные устарели, шаг приостановлен",
    "limit_exceeded": "Слишком много блокировок или передач за один тик, шаг приостановлен",
}

_DETAIL_LABELS: dict[str, str] = {
    "booking_uid": "booking_uid",
    "booking_user_uuid": "booking_user_uuid",
    "start": "start",
    "reason": "reason",
    "count": "count",
    "limit": "limit",
    "attempt_key": "attempt_key",
    "age_seconds": "age_seconds",
}


def _require_aware(*, moment: datetime) -> None:
    if moment.tzinfo is None or moment.utcoffset() is None:
        msg = "datetime must be timezone-aware"
        raise ValueError(msg)


def _zone(*, time_zone: str) -> pytz.BaseTzInfo:
    try:
        return pytz.timezone(time_zone)
    except pytz.UnknownTimeZoneError:
        return pytz.UTC


def _format_moment(*, moment: datetime, time_zone: str) -> str:
    _require_aware(moment=moment)
    return moment.astimezone(_zone(time_zone=time_zone)).strftime(TIME_FORMAT)


def _consultation(*, booking: BookingDTO, time_zone: str) -> str:
    start = _format_moment(moment=booking.start_time, time_zone=time_zone)
    client = escape(booking.client.name)
    return f"📅 <b>Время консультации:</b> {start}\n👤 <b>Клиент:</b> {client}"


def warn_transfer_unpaid(*, booking: BookingDTO, pay_before: datetime, time_zone: str) -> str:
    deadline = _format_moment(moment=pay_before, time_zone=time_zone)
    return f"""⚠️ <b>Клубная подписка не оплачена на время консультации</b>

{_consultation(booking=booking, time_zone=time_zone)}

Если подписка не будет оплачена до <b>{deadline}</b>, консультацию передадут другому психологу.
Оплатите подписку, чтобы сохранить консультацию за собой."""


def warn_transfer_freeze(*, booking: BookingDTO, leave_before: datetime, time_zone: str) -> str:
    deadline = _format_moment(moment=leave_before, time_zone=time_zone)
    return f"""⚠️ <b>Консультация попадает на заморозку подписки</b>

{_consultation(booking=booking, time_zone=time_zone)}

Если заморозка не будет снята до <b>{deadline}</b>, консультацию передадут другому психологу."""


def keep_notice(*, booking: BookingDTO, reason: Reason, time_zone: str) -> str:
    cause = "не оплачено" if reason == "unpaid" else "приходится на заморозку подписки"
    return f"""ℹ️ <b>Консультация остаётся за вами</b>

{_consultation(booking=booking, time_zone=time_zone)}

Это время {cause}, но консультация остаётся у вас: другому психологу её отдать не получилось.
Пожалуйста, проведите её."""


def transferred_notice(*, booking: BookingDTO, time_zone: str) -> str:
    return f"""🔁 <b>Консультация передана другому психологу</b>

{_consultation(booking=booking, time_zone=time_zone)}

Эта консультация больше не ваша, проводить её не нужно."""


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


def admin_alert(*, kind: AlertKind, **details: str) -> str:
    headline = _ALERT_TEXTS.get(kind)
    if headline is None:
        msg = f"Unknown admin alert kind: {kind!r}"
        raise ValueError(msg)
    parts = [f"{label}={escape(str(details[key]))}" for key, label in _DETAIL_LABELS.items() if key in details]
    suffix = f" ({', '.join(parts)})" if parts else ""
    return f"🚨 {headline}{suffix}"
