"""Telegram texts of the club access step: pure functions that return HTML.

No I/O, no settings, no clock: the caller passes every moment and the psychologist's time zone. Times are shown
as "10 января, 16:30" in the psychologist's zone; an unknown zone falls back to UTC.
"""

from datetime import datetime
from html import escape
from typing import Literal

import pytz

from app.controllers.notification_format import client_info_link, time_zone_city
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
    "calendar_sync_failed",
    "switch_off",
    "stale_snapshot",
    "limit_exceeded",
    "transfer_limit_exceeded",
]

_ALLOWED_REASONS = frozenset(
    {"no_candidate", "booking_changed", "too_late", "not_permitted", "commercial", "freeze", "unpaid"},
)

_ALERT_TEXTS: dict[str, str] = {
    "no_candidate": (
        "Не найден психолог для передачи консультации. Нет свободных специалистов с действующей подпиской."
    ),
    "deadline_missed": "Истёк срок передачи консультации. Консультация остаётся за первоначальным психологом.",
    "commercial": (
        "Консультация по коммерческому тарифу. Передача другому психологу не предусмотрена. "
        "Консультация остаётся за первоначальным специалистом."
    ),
    "not_permitted": (
        "Передача консультации недоступна. Данный тип консультаций не предусматривает передачу другому специалисту."
    ),
    "late": (
        "Неоплата подписки обнаружена после истечения срока передачи. "
        "Консультация остаётся за первоначальным психологом."
    ),
    "undelivered": (
        "Психолог не получил предупреждение о возможной передаче консультации. Необходимо связаться с ним вручную."
    ),
    "notice_undelivered": (
        "Уведомление об изменении доступа к записи не доставлено в течение 24 часов. "
        "Необходимо связаться с психологом вручную."
    ),
    "transfer_incomplete": (
        "Передача консультации не завершена. Необходимо проверить, за кем закреплена консультация, "
        "получили ли участники уведомления и кто является организатором встречи в Zoom."
    ),
    "calendar_sync_failed": (
        "Консультация передана новому психологу, но обновить календарь и письма автоматически не удалось. "
        "Необходимо проверить события в календарях прежнего и нового психолога, "
        "письма участникам и напоминания клиенту."
    ),
    "switch_off": (
        "Автоматическая передача консультаций отключена. Есть незавершённые передачи. "
        "Консультация остаётся за первоначальным психологом."
    ),
    "stale_snapshot": (
        "Данные о статусах подписок не обновлены. "
        "Автоматическое управление доступом к консультированию приостановлено до актуализации данных."
    ),
    "transfer_limit_exceeded": (
        "Обнаружено нетипично большое количество консультаций для передачи. "
        "Автоматическая передача временно приостановлена. Остальные функции работают в штатном режиме."
    ),
    "limit_exceeded": (
        "Обнаружено нетипично большое количество изменений. Временно приостановлены новые блокировки записи, "
        "отправка предупреждений, передача консультаций, обновление периодов неоплаты и очистка данных "
        "отвязанных психологов. Снятие блокировок и очистка периодов неоплаты продолжаются."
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


_MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def _format_moment(*, moment: datetime, zone: str) -> str:
    """Show a moment as "10 января, 16:30" in the given zone."""
    _require_aware(moment=moment)
    local = moment.astimezone(pytz.timezone(zone))
    return f"{local.day} {_MONTHS[local.month - 1]}, {local:%H:%M}"


def _consultation(*, booking: BookingDTO, zone: str, city: str, booking_host_url: str) -> str:
    start = _format_moment(moment=booking.start_time, zone=zone)
    link = client_info_link(booking_host_url=booking_host_url, booking_uid=booking.uid)
    return f"📅 <b>Дата и время:</b> {start}\n🌍 <b>Часовой пояс:</b> {city}\n{link}"


def warn_transfer_unpaid(*, booking: BookingDTO, pay_before: datetime, time_zone: str, booking_host_url: str) -> str:
    zone, city = _resolve_zone(time_zone=time_zone)
    deadline = _format_moment(moment=pay_before, zone=zone)
    consultation = _consultation(booking=booking, zone=zone, city=city, booking_host_url=booking_host_url)
    return f"""⚠️ <b>Напоминание от отдела заботы</b>

У тебя запланирована консультация, но на дату её проведения подписка на Психологический клуб не оплачена.

{consultation}

Продли подписку до <b>{deadline}</b> ({city}), чтобы консультация осталась за тобой. \
В противном случае она будет передана другому психологу."""


def warn_transfer_freeze(*, booking: BookingDTO, leave_before: datetime, time_zone: str, booking_host_url: str) -> str:
    zone, city = _resolve_zone(time_zone=time_zone)
    deadline = _format_moment(moment=leave_before, zone=zone)
    consultation = _consultation(booking=booking, zone=zone, city=city, booking_host_url=booking_host_url)
    return f"""⚠️ <b>Консультация в период фриза</b>

У тебя запланирована консультация, дата которой приходится на период заморозки твоей подписки.

{consultation}

Если ты планируешь провести эту консультацию, необходимо завершить фриз до <b>{deadline}</b> ({city}). \
В противном случае консультация будет передана другому психологу."""


def keep_notice(*, booking: BookingDTO, reason: Reason, time_zone: str, booking_host_url: str) -> str:
    zone, city = _resolve_zone(time_zone=time_zone)
    consultation = _consultation(booking=booking, zone=zone, city=city, booking_host_url=booking_host_url)
    cause = (
        "подписка на дату консультации не оплачена"
        if reason == "unpaid"
        else "дата консультации приходится на период фриза"
    )
    return f"""❗️ <b>Важно! Консультация остаётся за тобой</b>

{consultation}

Несмотря на то, что {cause}, эта встреча остаётся за тобой.

Пожалуйста, проведи консультацию в назначенное время. Клиент будет ждать тебя!"""


def transferred_notice(*, booking: BookingDTO, time_zone: str, booking_host_url: str) -> str:
    zone, city = _resolve_zone(time_zone=time_zone)
    consultation = _consultation(booking=booking, zone=zone, city=city, booking_host_url=booking_host_url)
    return f"""🔄 <b>Консультация передана другому психологу</b>

{consultation}

О клиенте позаботится другой специалист нашего сервиса. Твоё участие в этой консультации больше не требуется."""


def locked_notice(*, reason: Reason) -> str:
    if reason == "unpaid":
        return (
            "🔒 <b>Запись на консультации временно закрыта</b>\n\n"
            "Срок действия твоей подписки на Психологический клуб закончился, "
            "поэтому новые клиенты пока не могут записаться к тебе на консультацию.\n\n"
            "Как только ты продлишь подписку, возможность записи восстановится автоматически.\n\n"
            "Будем рады твоему возвращению! 💜"
        )
    return (
        "🔒 <b>Запись на консультации временно закрыта</b>\n\n"
        "Твоя подписка на Психологический клуб сейчас на фризе, "
        "поэтому новые записи на консультации временно недоступны.\n\n"
        "Как только период фриза завершится, возможность записи восстановится автоматически."
    )


def unlocked_notice() -> str:
    return (
        "🔓 <b>Снова в строю!</b>\n\n"
        "Возможность записи на консультации восстановлена. "
        "Клиенты снова могут записываться к тебе на свободное время в твоём расписании.\n\n"
        "Желаем продуктивной работы и интересных встреч! 💜"
    )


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
