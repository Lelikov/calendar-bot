"""Pure decisions of the club access step: no I/O, no settings, no clock; every instant is a parameter.

All datetimes must be timezone-aware; a naive one raises ValueError instead of being coerced.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from app.dtos import BookingDTO, ClubAccessDTO


@dataclass(frozen=True, slots=True)
class ClubTimings:
    warn: timedelta  # warn this long before the consultation (54h)
    transfer_open: timedelta  # hand over no earlier than this long before the start (30h)
    deadline: timedelta  # no hand-over later than this long before the start (24h)
    min_wait: timedelta  # let the psychologist react to the warning for this long (1h)


def _require_aware(*values: datetime | None) -> None:
    for value in values:
        if value is not None and value.tzinfo is None:
            msg = "datetime must be timezone-aware"
            raise ValueError(msg)


def _require_aware_access(access: ClubAccessDTO) -> None:
    _require_aware(access.unpaid_from, access.grace_until, access.freeze_starts_at, access.freeze_ends_at)


def _in_freeze(*, moment: datetime, access: ClubAccessDTO) -> bool:
    if access.freeze_starts_at is None or access.freeze_ends_at is None:
        return False
    return access.freeze_starts_at <= moment < access.freeze_ends_at


def _is_unpaid(*, moment: datetime, access: ClubAccessDTO) -> bool:
    if access.unpaid_from is None:
        return False
    return moment >= max(access.unpaid_from, access.grace_until or access.unpaid_from)


def unpaid_reason(*, start: datetime, access: ClubAccessDTO) -> Literal["freeze", "unpaid"] | None:
    """Why a consultation starting at `start` is not covered by the club; a freeze wins over unpaid."""
    _require_aware(start)
    _require_aware_access(access)
    if _in_freeze(moment=start, access=access):
        return "freeze"
    if _is_unpaid(moment=start, access=access):
        return "unpaid"
    return None


def first_decision(
    *,
    start: datetime,
    now: datetime,
    transferable: bool,
    timings: ClubTimings,
) -> tuple[Literal["wait", "transfer", "keep"], datetime | None]:
    """Decide once the consultation is warned about; the second value is `transfer_not_before` for a transfer."""
    _require_aware(start, now)
    if now < start - timings.warn:
        return "wait", None
    if not transferable:
        return "keep", None
    not_before = max(start - timings.transfer_open, now + timings.min_wait)
    if not_before >= start - timings.deadline:
        return "keep", None
    return "transfer", not_before


def transfer_due(
    *,
    start: datetime,
    now: datetime,
    transfer_not_before: datetime,
    timings: ClubTimings,
) -> Literal["early", "due", "late"]:
    """Early before `transfer_not_before`, late from `start - deadline`, due in between; early wins over late."""
    _require_aware(start, now, transfer_not_before)
    if now < transfer_not_before:
        return "early"
    if now >= start - timings.deadline:
        return "late"
    return "due"


def unpaid_now(*, now: datetime, access: ClubAccessDTO) -> bool:
    """Tell whether a freeze is on, or `now` is at or after the later of `unpaid_from` and `grace_until`."""
    _require_aware(now)
    _require_aware_access(access)
    return _in_freeze(moment=now, access=access) or _is_unpaid(moment=now, access=access)


def may_lock(*, now: datetime, access: ClubAccessDTO, bookings: list[BookingDTO]) -> bool:
    """Lock only when access is lost now and no consultation is unpaid or still running."""
    _require_aware(now)
    _require_aware_access(access)
    for booking in bookings:
        _require_aware(booking.start_time, booking.end_time)
    if not unpaid_now(now=now, access=access):
        return False
    for booking in bookings:
        if booking.end_time <= now:
            continue
        if unpaid_reason(start=booking.start_time, access=access) is not None:
            return False
        if booking.start_time <= now:
            return False
    return True
