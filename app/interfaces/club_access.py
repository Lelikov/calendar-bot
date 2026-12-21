from __future__ import annotations
from typing import TYPE_CHECKING, Literal, Protocol, get_args


if TYPE_CHECKING:
    from datetime import datetime

    from app.dtos import (
        ClubAccessDTO,
        ClubBookingStateDTO,
        ClubSnapshotDTO,
        ClubTransferDTO,
        ClubUserStateDTO,
        PendingReassignDTO,
        ReassignOutcomeDTO,
    )


TransferMark = Literal["previous_notified_at", "zoom_done_at", "new_notified_at", "new_emailed_at", "fork_done_at"]
FinalTransferStatus = Literal["reassigned", "refused", "cancelled"]
TRANSFER_FINAL_STATUSES = frozenset(get_args(FinalTransferStatus))
TRANSFER_MARKS = frozenset(get_args(TransferMark))


class ClubAccessError(Exception):
    """The club could not answer: not configured, network error, non-200 status or a malformed body."""


class BookingReassignError(Exception):
    """No outcome was received: not configured, bad key, network error, timeout, non-200 status or a malformed body."""


class ClubTransferConflictError(Exception):
    """A transfer was not stored: an open transfer already exists for this booking.

    Practically impossible: the attempt key repeats. Read `open_transfer_for_booking` to see which one it is.
    """


class IClubAccessClient(Protocol):
    async def snapshot(self) -> ClubSnapshotDTO:
        """Return access data of every linked booking user; raise ClubAccessError on any failure."""
        ...

    async def check(self, *, booking_user_uuid: str) -> ClubAccessDTO | None:
        """Return access data of one user, None only when the club answers 404; raise ClubAccessError otherwise.

        The answer carries `generated_at`; the client does not judge it, the caller checks its age.
        """
        ...


class IBookingReassignClient(Protocol):
    """The booking system's hand-over endpoints. No retries inside: the caller decides what to do after an error.

    BookingReassignError means no outcome was received, so the transfer may still have happened; read `result`.
    The attempt key must be URL-safe: non-empty, at most 200 characters and without "/".
    """

    async def reassign(
        self,
        *,
        booking_uid: str,
        expected_host_uuid: str,
        expected_start: datetime,
        expected_version: int,
        attempt_key: str,
    ) -> ReassignOutcomeDTO:
        """Hand the booking over to a colleague; `expected_start` must be timezone-aware, else ValueError."""
        ...

    async def result(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        """Read the outcome of an attempt; `unknown` means the booking system has never seen the key."""
        ...

    async def cancel(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        """Cancel an attempt; the answer is a final outcome, `unknown` or `in_progress` raises BookingReassignError."""
        ...

    async def complete(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        """Continue the booking system's own work after a recorded change; never changes the assignment.

        The answer is the stored final outcome with `completion`; `unknown` or `in_progress` raises
        BookingReassignError.
        """
        ...


class IClubAccessStateDb(Protocol):
    """The bot's own durable state of the club access step.

    Every conditional write is decided by the database in one statement, so a repeated call after a crash
    or a parallel tick changes nothing. Datetimes are timezone-aware UTC; a naive one raises ValueError.
    """

    async def users(self) -> list[ClubUserStateDTO]: ...

    async def upsert_user(self, *, state: ClubUserStateDTO) -> None: ...

    async def insert_user_if_absent(self, *, state: ClubUserStateDTO) -> bool:
        """Store the row unless the user has one; False when it exists, whose fields stay as they were."""
        ...

    async def delete_user(self, *, booking_user_uuid: str) -> None: ...

    async def booking_states(self, *, booking_uids: list[str]) -> list[ClubBookingStateDTO]: ...

    async def open_booking_states(self, *, booking_user_uuid: str) -> list[ClubBookingStateDTO]:
        """Rows of the user that are not closed."""
        ...

    async def insert_booking_state(self, *, state: ClubBookingStateDTO) -> bool:
        """Store the row; False when it exists already, closed or not."""
        ...

    async def reopen_booking_state(self, *, state: ClubBookingStateDTO, reasons: tuple[str, ...]) -> bool:
        """Reopen a closed row whose closed_reason is one of `reasons` with the new decision; clears admin_alerts.

        One conditional statement; False when the row is open, missing or was closed for another reason.
        """
        ...

    async def recent_booking_states(self, *, since: datetime) -> list[ClubBookingStateDTO]:
        """Rows (open or closed) whose first message or closing is not older than `since`."""
        ...

    async def add_admin_alert(self, *, booking_uid: str, booking_user_uuid: str, alert: str) -> bool:
        """Append the alert unless it is there; False when it was there or the row does not exist."""
        ...

    async def close_booking_state(
        self,
        *,
        booking_uid: str,
        booking_user_uuid: str,
        reason: str,
        now: datetime,
        detail: str | None = None,
    ) -> None:
        """Close the row; a closed row keeps its first reason, detail and time."""
        ...

    async def unfinished_transfers(self) -> list[ClubTransferDTO]:
        """Open transfers and reassigned ones without completed_at, oldest first."""
        ...

    async def unfinished_transfers_for_booking(self, *, booking_uid: str) -> list[ClubTransferDTO]:
        """Reassigned transfers of the booking without completed_at, oldest result version first."""
        ...

    async def open_transfer_for_booking(self, *, booking_uid: str) -> ClubTransferDTO | None: ...

    async def insert_transfer(self, *, transfer: ClubTransferDTO) -> None:
        """Store the transfer.

        ClubTransferConflictError means an open transfer already exists for this booking (or, practically
        impossible, the key repeats); read `open_transfer_for_booking`.
        """
        ...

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
        """Move an open transfer to a final status; a finished one is never overwritten.

        True when this call made the move; False when the transfer was not open (finished by another path)
        or does not exist, so the caller knows its outcome was not recorded.
        """
        ...

    async def latest_transfer_for_booking(self, *, booking_uid: str) -> ClubTransferDTO | None:
        """Return the newest transfer of the booking in any status."""
        ...

    async def transfer_by_key(self, *, attempt_key: str) -> ClubTransferDTO | None:
        """Read one transfer in any status; None when the key is unknown."""
        ...

    async def transfer_by_result(self, *, booking_uid: str, result_version: int) -> ClubTransferDTO | None:
        """Find the reassigned transfer of the booking that produced this assignment version."""
        ...

    async def mark_transfer(self, *, attempt_key: str, field: TransferMark, now: datetime) -> None:
        """Call after the action succeeded; the first time stays, a repeat changes nothing."""
        ...

    async def skip_stale_transfer(self, *, attempt_key: str) -> None: ...

    async def defer_reassign(self, *, booking_uid: str, assignment_version: int, now: datetime) -> None:
        """Upsert keeping the greater version; a lower or equal one changes nothing."""
        ...

    async def pending_reassigns(self) -> list[PendingReassignDTO]:
        """Rows never looked at first, then the longest unchecked; see `touch_pending_reassign`."""
        ...

    async def touch_transfer_check(self, *, attempt_key: str, now: datetime) -> None:
        """Record that recovery looked at the transfer, so the rows behind it get their turn."""
        ...

    async def touch_pending_reassign(self, *, booking_uid: str, now: datetime) -> None:
        """Record that recovery looked at the deferred row, so the rows behind it get their turn."""
        ...

    async def clear_pending_reassign(self, *, booking_uid: str, processed_version: int) -> None:
        """Delete the row only if processed_version is not lower than the stored one."""
        ...

    async def complete_transfer(self, *, attempt_key: str, now: datetime) -> None:
        """Set completed_at; the first time stays."""
        ...


class IClubTransferCompleter(Protocol):
    """Brings a finished hand-over to its end: Zoom host, notices to both psychologists, `completed_at`.

    The only acquirer of the booking lock on this path. It depends on neither the booking controller nor the club
    step, so both can call it without a dependency cycle.
    """

    async def complete_transfer(self, *, attempt_key: str) -> bool:
        """Do what is still left; True when this call set `completed_at`.

        Every action is marked after it succeeded, so a repeat after a crash does only the rest (at least once).
        A transfer that cannot go further now (no link yet, a failed message) is left for the next call.
        """
        ...

    async def close_booking_row(
        self,
        *,
        booking_uid: str,
        user_uuid: str,
        reason: str,
        now: datetime,
        detail: str | None = None,
    ) -> None:
        """Close the club row of a booking and end its episodic alerts; the one place that does it, idempotent."""
        ...

    def reset_fork_health(self, *, in_tick: bool = False) -> None:
        """Forget that the booking system was unreachable; called at the start (in_tick) and the end of a club tick.

        Outside a tick the failure is neither remembered nor honoured.
        """
        ...


class IClubAccessController(Protocol):
    async def run(self, *, now: datetime) -> dict[str, int]:
        """One minute tick of the club access step; never raises. Keys: CLUB_RESULT_KEYS of the controller."""
        ...

    async def complete_transfer(self, *, attempt_key: str) -> bool:
        """Bring one hand-over to its end (see IClubTransferCompleter)."""
        ...
