"""Durable admin alerts of the club booking rows.

A row owes an alert for what happened to it: a keep decision (`commercial` or `late`), a warning that was not
delivered (`undelivered`), a closing as `deadline_missed`, `switch_off`, `commercial` or `not_permitted`. The kinds
already delivered live in the row's `admin_alerts` column and are written only AFTER the admins got the message, so a
failed delivery is retried on a later tick and a crash between the delivery and the mark repeats the alert (at least
once). The pass looks at rows touched in the last 48 hours and sends at most a bounded number per tick.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import structlog

from app.controllers.club_access_messages import AlertKind, admin_alert
from app.dtos import BookingDTO, ClubBookingStateDTO
from app.interfaces import IBookingDatabaseAdapter, IClubAccessStateDb, INotificationController
from app.settings import Settings


logger = structlog.get_logger(__name__)

LOOKBACK = timedelta(hours=48)
ROWS_PER_TICK = 20
KEEP_KINDS = frozenset({"commercial", "late"})
CLOSING_KINDS = frozenset({"deadline_missed", "switch_off", "commercial", "not_permitted"})
REASON_DETAIL_KINDS = frozenset({"commercial", "not_permitted"})


def owed_kinds(*, row: ClubBookingStateDTO) -> list[str]:
    """Alert kinds the row owes and has not delivered; a keep row's kind (`commercial` or `late`) is "keep"."""
    delivered = set(row.admin_alerts)
    owed: list[str] = []
    if row.decision == "keep" and not (delivered & KEEP_KINDS):
        owed.append("keep")
    if not row.message_delivered and "undelivered" not in delivered:
        owed.append("undelivered")
    if row.closed_reason in CLOSING_KINDS and row.closed_reason not in delivered:
        owed.append(row.closed_reason)
    return owed


class ClubAlertDelivery:
    def __init__(
        self,
        *,
        state_db: IClubAccessStateDb,
        booking_db: IBookingDatabaseAdapter,
        notification_controller: INotificationController,
        settings: Settings,
    ) -> None:
        self.state_db = state_db
        self.booking_db = booking_db
        self.notification_controller = notification_controller
        self.settings = settings

    async def deliver(self, *, dry: bool, now: datetime, keep_lock: Callable[[], Awaitable[bool]]) -> None:
        """Send the owed alerts of recent rows, marking each after it was delivered; dry mode only logs them.

        `keep_lock` is awaited once before the first send; False (the step lock is lost) stops the pass.
        """
        rows = await self.state_db.recent_booking_states(since=now - LOOKBACK)
        owing = [row for row in rows if owed_kinds(row=row)][:ROWS_PER_TICK]
        if owing and not dry and not await keep_lock():
            return
        for row in owing:
            if dry:
                logger.info(f"Club access dry run: alert owed by booking {row.booking_uid}: {owed_kinds(row=row)}")
                continue
            try:
                await self._deliver_row(row=row)
            except Exception as error:  # noqa: BLE001
                logger.error(  # noqa: TRY400
                    f"Club access alert of a booking row failed: {type(error).__name__}",
                    booking_uid=row.booking_uid,
                )

    async def _deliver_row(self, *, row: ClubBookingStateDTO) -> None:
        # Every alert names the consultation's start, so the booking is read for each row.
        booking = await self.booking_db.get_booking(row.booking_uid)
        for owed in owed_kinds(row=row):
            kind = self._kind(owed=owed, booking=booking)
            text = admin_alert(kind=kind, **self._details(row=row, booking=booking, kind=kind))
            if not await self._send(text=text):
                logger.warning(f"Club access alert {kind} was not delivered, it is retried on the next tick")
                continue
            await self.state_db.add_admin_alert(
                booking_uid=row.booking_uid,
                booking_user_uuid=row.booking_user_uuid,
                alert=kind,
            )

    def _kind(self, *, owed: str, booking: BookingDTO | None) -> AlertKind:
        if owed != "keep":
            return owed  # type: ignore[return-value]
        transferable = booking is not None and booking.event_type_id == self.settings.social_event_type_id
        return "late" if transferable else "commercial"

    @staticmethod
    def _details(*, row: ClubBookingStateDTO, booking: BookingDTO | None, kind: str) -> dict[str, str]:
        details = {"booking_uid": row.booking_uid, "booking_user_uuid": row.booking_user_uuid}
        if booking is not None:
            details["start"] = booking.start_time.isoformat()
        if kind in REASON_DETAIL_KINDS and row.closed_reason == kind:
            details["reason"] = kind
        if kind == "deadline_missed" and row.closed_detail is not None:
            details["reason"] = row.closed_detail
        return details

    async def _send(self, *, text: str) -> bool:
        delivered = False
        for chat_id in self.settings.admin_chat_ids:
            outcome = await self.notification_controller.send_to_chat(chat_id=chat_id, text=text)
            delivered = delivered or outcome == "delivered"
        return delivered
