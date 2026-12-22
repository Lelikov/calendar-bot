from datetime import UTC, datetime
from typing import get_args

from app.dtos import ClubBookingStateDTO, ClubTransferDTO, ClubUserStateDTO, PendingReassignDTO
from app.interfaces.club_access import (
    TRANSFER_FINAL_STATUSES,
    ClubTransferConflictError,
    FinalTransferStatus,
    IClubAccessStateDb,
    TransferMark,
)
from app.interfaces.sql import ISqlExecutor


_USER_COLUMNS = (
    "booking_user_uuid, user_id, state_version, locked_by_us, updated_at, lock_pending, lock_notice, lock_notice_since"
)

# Rows the alert pass looks at per tick: the open ones and those closed since the cut-off, newest touched first.
RECENT_BOOKING_LIMIT = 200

_BOOKING_COLUMNS = """
    booking_uid, booking_user_uuid, decision, transfer_not_before, first_message_at, message_delivered,
    admin_alerts, closed_at, closed_reason, closed_detail
"""

_TRANSFER_COLUMNS = """
    attempt_key, booking_uid, from_user_uuid, expected_version, status, reason, to_user_uuid, result_version,
    previous_notified_at, zoom_done_at, new_notified_at, new_emailed_at, skipped_stale, completed_at,
    created_at, finished_at, fork_done_at, last_checked_at
"""

# One fixed statement per mark: the column name is never built from the caller's input.
_MARK_TRANSFER_QUERIES: dict[TransferMark, str] = {
    "previous_notified_at": """
        UPDATE club_access_transfer SET previous_notified_at = :now
        WHERE attempt_key = :attempt_key AND previous_notified_at IS NULL
        """,
    "zoom_done_at": """
        UPDATE club_access_transfer SET zoom_done_at = :now
        WHERE attempt_key = :attempt_key AND zoom_done_at IS NULL
        """,
    "new_notified_at": """
        UPDATE club_access_transfer SET new_notified_at = :now
        WHERE attempt_key = :attempt_key AND new_notified_at IS NULL
        """,
    "new_emailed_at": """
        UPDATE club_access_transfer SET new_emailed_at = :now
        WHERE attempt_key = :attempt_key AND new_emailed_at IS NULL
        """,
    "fork_done_at": """
        UPDATE club_access_transfer SET fork_done_at = :now
        WHERE attempt_key = :attempt_key AND fork_done_at IS NULL
        """,
}


def _to_db(value: datetime) -> datetime:
    """Naive UTC for a `timestamp` column; a naive value would be silently read as local time, so reject it."""
    if value.tzinfo is None:
        msg = f"Expected a timezone-aware datetime, got naive {value!r}"
        raise ValueError(msg)
    return value.astimezone(UTC).replace(tzinfo=None)


def _to_db_or_none(value: datetime | None) -> datetime | None:
    return None if value is None else _to_db(value)


def _utc(value: datetime) -> datetime:
    # asyncpg hands `timestamp` back naive; it is always UTC here.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _utc_or_none(value: datetime | None) -> datetime | None:
    return None if value is None else _utc(value)


class ClubAccessStateDatabaseAdapter(IClubAccessStateDb):
    """The bot's own state of the club access step (see migrations/004_club_access.sql).

    Every "only if" rule lives in the WHERE clause of one statement, so a repeated call or a parallel tick
    cannot double an action.
    """

    def __init__(self, sql: ISqlExecutor) -> None:
        self.sql = sql

    async def users(self) -> list[ClubUserStateDTO]:
        query = f"SELECT {_USER_COLUMNS} FROM club_access_user ORDER BY booking_user_uuid"  # noqa: S608
        rows = await self.sql.fetch_all(query, {})
        return [
            ClubUserStateDTO(
                booking_user_uuid=row["booking_user_uuid"],
                user_id=row["user_id"],
                state_version=row["state_version"],
                locked_by_us=row["locked_by_us"],
                updated_at=_utc(row["updated_at"]),
                lock_pending=row["lock_pending"],
                lock_notice=row["lock_notice"],
                lock_notice_since=_utc_or_none(row["lock_notice_since"]),
            )
            for row in rows
        ]

    @staticmethod
    def _user_params(state: ClubUserStateDTO) -> dict[str, object]:
        return {
            "booking_user_uuid": state.booking_user_uuid,
            "user_id": state.user_id,
            "state_version": state.state_version,
            "locked_by_us": state.locked_by_us,
            "updated_at": _to_db(state.updated_at),
            "lock_pending": state.lock_pending,
            "lock_notice": state.lock_notice,
            "lock_notice_since": _to_db_or_none(state.lock_notice_since),
        }

    async def upsert_user(self, *, state: ClubUserStateDTO) -> None:
        query = """
                INSERT INTO club_access_user (booking_user_uuid, user_id, state_version, locked_by_us, updated_at,
                                              lock_pending, lock_notice, lock_notice_since)
                VALUES (:booking_user_uuid, :user_id, :state_version, :locked_by_us, :updated_at,
                        :lock_pending, :lock_notice, :lock_notice_since)
                ON CONFLICT (booking_user_uuid) DO UPDATE
                SET user_id           = EXCLUDED.user_id,
                    state_version     = EXCLUDED.state_version,
                    locked_by_us      = EXCLUDED.locked_by_us,
                    updated_at        = EXCLUDED.updated_at,
                    lock_pending      = EXCLUDED.lock_pending,
                    lock_notice       = EXCLUDED.lock_notice,
                    lock_notice_since = EXCLUDED.lock_notice_since
                """
        await self.sql.execute(query, self._user_params(state))

    async def insert_user_if_absent(self, *, state: ClubUserStateDTO) -> bool:
        query = """
                INSERT INTO club_access_user (booking_user_uuid, user_id, state_version, locked_by_us, updated_at,
                                              lock_pending, lock_notice, lock_notice_since)
                VALUES (:booking_user_uuid, :user_id, :state_version, :locked_by_us, :updated_at,
                        :lock_pending, :lock_notice, :lock_notice_since)
                ON CONFLICT (booking_user_uuid) DO NOTHING
                RETURNING booking_user_uuid
                """
        row = await self.sql.execute_returning(query, self._user_params(state))
        return row is not None

    async def delete_user(self, *, booking_user_uuid: str) -> None:
        query = "DELETE FROM club_access_user WHERE booking_user_uuid = :booking_user_uuid"
        await self.sql.execute(query, {"booking_user_uuid": booking_user_uuid})

    async def booking_states(self, *, booking_uids: list[str]) -> list[ClubBookingStateDTO]:
        if not booking_uids:
            return []
        query = f"""
                SELECT {_BOOKING_COLUMNS} FROM club_access_booking
                WHERE booking_uid = ANY(CAST(:booking_uids AS text[]))
                ORDER BY booking_uid, booking_user_uuid
                """  # noqa: S608
        rows = await self.sql.fetch_all(query, {"booking_uids": booking_uids})
        return [self._to_booking(row) for row in rows]

    async def open_booking_states(self, *, booking_user_uuid: str) -> list[ClubBookingStateDTO]:
        query = f"""
                SELECT {_BOOKING_COLUMNS} FROM club_access_booking
                WHERE booking_user_uuid = :booking_user_uuid AND closed_at IS NULL
                ORDER BY booking_uid
                """  # noqa: S608
        rows = await self.sql.fetch_all(query, {"booking_user_uuid": booking_user_uuid})
        return [self._to_booking(row) for row in rows]

    async def insert_booking_state(self, *, state: ClubBookingStateDTO) -> bool:
        query = """
                INSERT INTO club_access_booking (
                    booking_uid, booking_user_uuid, decision, transfer_not_before, first_message_at,
                    message_delivered, admin_alerts, closed_at, closed_reason, closed_detail
                )
                VALUES (
                    :booking_uid, :booking_user_uuid, :decision, :transfer_not_before, :first_message_at,
                    :message_delivered, CAST(:admin_alerts AS text[]), :closed_at, :closed_reason, :closed_detail
                )
                ON CONFLICT (booking_uid, booking_user_uuid) DO NOTHING
                RETURNING 1 AS inserted
                """
        row = await self.sql.execute_returning(
            query,
            {
                "booking_uid": state.booking_uid,
                "booking_user_uuid": state.booking_user_uuid,
                "decision": state.decision,
                "transfer_not_before": _to_db_or_none(state.transfer_not_before),
                "first_message_at": _to_db(state.first_message_at),
                "message_delivered": state.message_delivered,
                "admin_alerts": list(state.admin_alerts),
                "closed_at": _to_db_or_none(state.closed_at),
                "closed_reason": state.closed_reason,
                "closed_detail": state.closed_detail,
            },
        )
        return row is not None

    async def reopen_booking_state(self, *, state: ClubBookingStateDTO, reasons: tuple[str, ...]) -> bool:
        query = """
                UPDATE club_access_booking
                SET decision            = :decision,
                    transfer_not_before = :transfer_not_before,
                    first_message_at    = :first_message_at,
                    message_delivered   = :message_delivered,
                    admin_alerts        = '{}',
                    closed_at           = NULL,
                    closed_reason       = NULL,
                    closed_detail       = NULL
                WHERE booking_uid = :booking_uid
                  AND booking_user_uuid = :booking_user_uuid
                  AND closed_at IS NOT NULL
                  AND closed_reason = ANY(CAST(:reasons AS text[]))
                RETURNING 1 AS reopened
                """
        row = await self.sql.execute_returning(
            query,
            {
                "booking_uid": state.booking_uid,
                "booking_user_uuid": state.booking_user_uuid,
                "decision": state.decision,
                "transfer_not_before": _to_db_or_none(state.transfer_not_before),
                "first_message_at": _to_db(state.first_message_at),
                "message_delivered": state.message_delivered,
                "reasons": list(reasons),
            },
        )
        return row is not None

    async def recent_booking_states(self, *, since: datetime) -> list[ClubBookingStateDTO]:
        query = f"""
                SELECT {_BOOKING_COLUMNS} FROM club_access_booking
                WHERE closed_at IS NULL OR closed_at >= :since
                ORDER BY COALESCE(closed_at, first_message_at) DESC, booking_uid, booking_user_uuid
                LIMIT :limit
                """  # noqa: S608
        rows = await self.sql.fetch_all(query, {"since": _to_db(since), "limit": RECENT_BOOKING_LIMIT})
        return [self._to_booking(row) for row in rows]

    async def add_admin_alert(self, *, booking_uid: str, booking_user_uuid: str, alert: str) -> bool:
        query = """
                UPDATE club_access_booking
                SET admin_alerts = array_append(admin_alerts, CAST(:alert AS text))
                WHERE booking_uid = :booking_uid
                  AND booking_user_uuid = :booking_user_uuid
                  AND NOT (CAST(:alert AS text) = ANY(admin_alerts))
                RETURNING 1 AS added
                """
        row = await self.sql.execute_returning(
            query,
            {"booking_uid": booking_uid, "booking_user_uuid": booking_user_uuid, "alert": alert},
        )
        return row is not None

    async def close_booking_state(
        self,
        *,
        booking_uid: str,
        booking_user_uuid: str,
        reason: str,
        now: datetime,
        detail: str | None = None,
    ) -> None:
        query = """
                UPDATE club_access_booking
                SET closed_at = :now, closed_reason = :reason, closed_detail = :detail
                WHERE booking_uid = :booking_uid
                  AND booking_user_uuid = :booking_user_uuid
                  AND closed_at IS NULL
                """
        await self.sql.execute(
            query,
            {
                "booking_uid": booking_uid,
                "booking_user_uuid": booking_user_uuid,
                "reason": reason,
                "detail": detail,
                "now": _to_db(now),
            },
        )

    async def unfinished_transfers(self) -> list[ClubTransferDTO]:
        query = f"""
                SELECT {_TRANSFER_COLUMNS} FROM club_access_transfer
                WHERE status = 'open' OR (status = 'reassigned' AND completed_at IS NULL)
                ORDER BY last_checked_at NULLS FIRST, created_at, attempt_key
                """  # noqa: S608
        rows = await self.sql.fetch_all(query, {})
        return [self._to_transfer(row) for row in rows]

    async def unfinished_transfers_for_booking(self, *, booking_uid: str) -> list[ClubTransferDTO]:
        query = f"""
                SELECT {_TRANSFER_COLUMNS} FROM club_access_transfer
                WHERE booking_uid = :booking_uid AND status = 'reassigned' AND completed_at IS NULL
                ORDER BY result_version, created_at, attempt_key
                """  # noqa: S608
        rows = await self.sql.fetch_all(query, {"booking_uid": booking_uid})
        return [self._to_transfer(row) for row in rows]

    async def open_transfer_for_booking(self, *, booking_uid: str) -> ClubTransferDTO | None:
        query = f"""
                SELECT {_TRANSFER_COLUMNS} FROM club_access_transfer
                WHERE booking_uid = :booking_uid AND status = 'open'
                """  # noqa: S608
        row = await self.sql.fetch_one(query, {"booking_uid": booking_uid})
        return self._to_transfer(row) if row else None

    async def insert_transfer(self, *, transfer: ClubTransferDTO) -> None:
        # No conflict target: the attempt key and the one-open-transfer index both end in the same clear error.
        # Note: any unique index added to this table later is swallowed by this DO NOTHING as well.
        query = """
                INSERT INTO club_access_transfer (
                    attempt_key, booking_uid, from_user_uuid, expected_version, status, reason, to_user_uuid,
                    result_version, previous_notified_at, zoom_done_at, new_notified_at, new_emailed_at,
                    skipped_stale, completed_at, created_at, finished_at, fork_done_at,
                    last_checked_at
                )
                VALUES (
                    :attempt_key, :booking_uid, :from_user_uuid, :expected_version, :status, :reason, :to_user_uuid,
                    :result_version, :previous_notified_at, :zoom_done_at, :new_notified_at, :new_emailed_at,
                    :skipped_stale, :completed_at, :created_at, :finished_at, :fork_done_at,
                    :last_checked_at
                )
                ON CONFLICT DO NOTHING
                RETURNING 1 AS inserted
                """
        row = await self.sql.execute_returning(
            query,
            {
                "attempt_key": transfer.attempt_key,
                "booking_uid": transfer.booking_uid,
                "from_user_uuid": transfer.from_user_uuid,
                "expected_version": transfer.expected_version,
                "status": transfer.status,
                "reason": transfer.reason,
                "to_user_uuid": transfer.to_user_uuid,
                "result_version": transfer.result_version,
                "previous_notified_at": _to_db_or_none(transfer.previous_notified_at),
                "zoom_done_at": _to_db_or_none(transfer.zoom_done_at),
                "new_notified_at": _to_db_or_none(transfer.new_notified_at),
                "new_emailed_at": _to_db_or_none(transfer.new_emailed_at),
                "skipped_stale": transfer.skipped_stale,
                "completed_at": _to_db_or_none(transfer.completed_at),
                "created_at": _to_db(transfer.created_at),
                "finished_at": _to_db_or_none(transfer.finished_at),
                "fork_done_at": _to_db_or_none(transfer.fork_done_at),
                "last_checked_at": _to_db_or_none(transfer.last_checked_at),
            },
        )
        if row is None:
            msg = (
                f"Transfer {transfer.attempt_key} of booking {transfer.booking_uid} was not stored: "
                "the key exists or the booking has an open transfer"
            )
            raise ClubTransferConflictError(msg)

    async def finish_transfer(
        self,
        *,
        attempt_key: str,
        status: FinalTransferStatus,
        reason: str | None,
        to_user_uuid: str | None,
        result_version: int | None,
        now: datetime,
    ) -> bool:
        if status not in TRANSFER_FINAL_STATUSES:
            msg = (
                f"Transfer cannot be finished with status {status!r}; final statuses: {sorted(TRANSFER_FINAL_STATUSES)}"
            )
            raise ValueError(msg)
        query = """
                UPDATE club_access_transfer
                SET status         = :status,
                    reason         = :reason,
                    to_user_uuid   = :to_user_uuid,
                    result_version = :result_version,
                    finished_at    = :now
                WHERE attempt_key = :attempt_key AND status = 'open'
                RETURNING 1 AS finished
                """
        row = await self.sql.execute_returning(
            query,
            {
                "attempt_key": attempt_key,
                "status": status,
                "reason": reason,
                "to_user_uuid": to_user_uuid,
                "result_version": result_version,
                "now": _to_db(now),
            },
        )
        return row is not None

    async def latest_transfer_for_booking(self, *, booking_uid: str) -> ClubTransferDTO | None:
        query = f"""
                SELECT {_TRANSFER_COLUMNS} FROM club_access_transfer
                WHERE booking_uid = :booking_uid
                ORDER BY created_at DESC, attempt_key DESC
                LIMIT 1
                """  # noqa: S608
        row = await self.sql.fetch_one(query, {"booking_uid": booking_uid})
        return self._to_transfer(row) if row else None

    async def transfer_by_key(self, *, attempt_key: str) -> ClubTransferDTO | None:
        query = f"SELECT {_TRANSFER_COLUMNS} FROM club_access_transfer WHERE attempt_key = :attempt_key"  # noqa: S608
        row = await self.sql.fetch_one(query, {"attempt_key": attempt_key})
        return self._to_transfer(row) if row else None

    async def transfer_by_result(self, *, booking_uid: str, result_version: int) -> ClubTransferDTO | None:
        query = f"""
                SELECT {_TRANSFER_COLUMNS} FROM club_access_transfer
                WHERE booking_uid = :booking_uid AND status = 'reassigned' AND result_version = :result_version
                ORDER BY created_at, attempt_key
                LIMIT 1
                """  # noqa: S608
        row = await self.sql.fetch_one(query, {"booking_uid": booking_uid, "result_version": result_version})
        return self._to_transfer(row) if row else None

    async def mark_transfer(self, *, attempt_key: str, field: TransferMark, now: datetime) -> None:
        if field not in get_args(TransferMark):
            msg = f"Unknown transfer mark {field!r}; allowed: {get_args(TransferMark)}"
            raise ValueError(msg)
        await self.sql.execute(_MARK_TRANSFER_QUERIES[field], {"attempt_key": attempt_key, "now": _to_db(now)})

    async def skip_stale_transfer(self, *, attempt_key: str) -> None:
        query = "UPDATE club_access_transfer SET skipped_stale = true WHERE attempt_key = :attempt_key"
        await self.sql.execute(query, {"attempt_key": attempt_key})

    async def defer_reassign(self, *, booking_uid: str, assignment_version: int, now: datetime) -> None:
        # A lower or equal version fails the WHERE and leaves the row, including created_at, as it was.
        query = """
                INSERT INTO club_access_pending_reassign (booking_uid, assignment_version, created_at)
                VALUES (:booking_uid, :assignment_version, :now)
                ON CONFLICT (booking_uid) DO UPDATE
                SET assignment_version = EXCLUDED.assignment_version,
                    created_at         = EXCLUDED.created_at,
                    last_checked_at    = NULL
                WHERE EXCLUDED.assignment_version > club_access_pending_reassign.assignment_version
                """
        await self.sql.execute(
            query,
            {"booking_uid": booking_uid, "assignment_version": assignment_version, "now": _to_db(now)},
        )

    async def pending_reassigns(self) -> list[PendingReassignDTO]:
        query = """
                SELECT booking_uid, assignment_version, created_at, last_checked_at FROM club_access_pending_reassign
                ORDER BY last_checked_at NULLS FIRST, created_at, booking_uid
                """
        rows = await self.sql.fetch_all(query, {})
        return [
            PendingReassignDTO(
                booking_uid=row["booking_uid"],
                assignment_version=row["assignment_version"],
                created_at=_utc(row["created_at"]),
                last_checked_at=_utc_or_none(row["last_checked_at"]),
            )
            for row in rows
        ]

    async def touch_transfer_check(self, *, attempt_key: str, now: datetime) -> None:
        query = "UPDATE club_access_transfer SET last_checked_at = :now WHERE attempt_key = :attempt_key"
        await self.sql.execute(query, {"attempt_key": attempt_key, "now": _to_db(now)})

    async def touch_pending_reassign(self, *, booking_uid: str, now: datetime) -> None:
        query = "UPDATE club_access_pending_reassign SET last_checked_at = :now WHERE booking_uid = :booking_uid"
        await self.sql.execute(query, {"booking_uid": booking_uid, "now": _to_db(now)})

    async def clear_pending_reassign(self, *, booking_uid: str, processed_version: int) -> None:
        query = """
                DELETE FROM club_access_pending_reassign
                WHERE booking_uid = :booking_uid AND assignment_version <= :processed_version
                """
        await self.sql.execute(query, {"booking_uid": booking_uid, "processed_version": processed_version})

    async def complete_transfer(self, *, attempt_key: str, now: datetime) -> None:
        query = """
                UPDATE club_access_transfer SET completed_at = :now
                WHERE attempt_key = :attempt_key AND completed_at IS NULL
                """
        await self.sql.execute(query, {"attempt_key": attempt_key, "now": _to_db(now)})

    @staticmethod
    def _to_booking(row: dict) -> ClubBookingStateDTO:
        return ClubBookingStateDTO(
            booking_uid=row["booking_uid"],
            booking_user_uuid=row["booking_user_uuid"],
            decision=row["decision"],
            transfer_not_before=_utc_or_none(row["transfer_not_before"]),
            first_message_at=_utc(row["first_message_at"]),
            message_delivered=row["message_delivered"],
            admin_alerts=tuple(row["admin_alerts"] or ()),
            closed_at=_utc_or_none(row["closed_at"]),
            closed_reason=row["closed_reason"],
            closed_detail=row["closed_detail"],
        )

    @staticmethod
    def _to_transfer(row: dict) -> ClubTransferDTO:
        return ClubTransferDTO(
            attempt_key=row["attempt_key"],
            booking_uid=row["booking_uid"],
            from_user_uuid=row["from_user_uuid"],
            expected_version=row["expected_version"],
            status=row["status"],
            reason=row["reason"],
            to_user_uuid=row["to_user_uuid"],
            result_version=row["result_version"],
            previous_notified_at=_utc_or_none(row["previous_notified_at"]),
            zoom_done_at=_utc_or_none(row["zoom_done_at"]),
            new_notified_at=_utc_or_none(row["new_notified_at"]),
            new_emailed_at=_utc_or_none(row["new_emailed_at"]),
            skipped_stale=row["skipped_stale"],
            completed_at=_utc_or_none(row["completed_at"]),
            created_at=_utc(row["created_at"]),
            finished_at=_utc_or_none(row["finished_at"]),
            fork_done_at=_utc_or_none(row["fork_done_at"]),
            last_checked_at=_utc_or_none(row["last_checked_at"]),
        )
