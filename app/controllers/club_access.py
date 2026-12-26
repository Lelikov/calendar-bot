"""The club access step: one minute tick that brings booking users in line with the club's subscription data.

Order of a tick: the snapshot is read; commands already sent are finished first (recovery, also when the snapshot
failed); planning only reads and builds a `ClubPlan`; the change limit sits between planning and applying, so a tick
over the limit writes no new window, hand-over or lock. What applying does, in order: create state rows, clear and
write windows, clean up users the club no longer links, close rows (promises that were kept or missed, bookings that
are gone), warn and hand over, release and set locks, finish the messages a lock still owes. Alerts owed by booking
rows go out last and are durable (`ClubAlertDelivery`).

The safe direction (a paid psychologist is unlocked and their windows are cleared) runs whatever its switch says and
does not count toward the limit, as long as the step is live. A dry tick only logs and decides nothing new.

The bot sets and clears only the club lock reason (`set_locked_by_club`) and the three club window columns; it never
writes `locked` or `lockedByAdmin`.
"""

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

import structlog

from app.controllers.club_access_alerts import KEEP_NOTICE_REASONS, ClubAlertDelivery
from app.controllers.club_access_log import log_action
from app.controllers.club_access_messages import (
    AlertKind,
    admin_alert,
    keep_notice,
    locked_notice,
    unlocked_notice,
    warn_transfer_freeze,
    warn_transfer_unpaid,
)
from app.controllers.club_access_rules import (
    ClubTimings,
    first_decision,
    may_lock,
    transfer_due,
    unpaid_now,
    unpaid_reason,
)
from app.controllers.club_transfer import ALERT_KEY_PREFIX, ALERT_TTL_SECONDS
from app.dtos import (
    BookingDTO,
    ClubAccessDTO,
    ClubBookingStateDTO,
    ClubSnapshotDTO,
    ClubTransferDTO,
    ClubUserDTO,
    ClubUserStateDTO,
    PendingReassignDTO,
    ReassignOutcomeDTO,
)
from app.interfaces import (
    IBookingController,
    IBookingDatabaseAdapter,
    IBookingReassignClient,
    ICacheController,
    IClubAccessClient,
    IClubAccessController,
    IClubAccessStateDb,
    IClubTransferCompleter,
    INotificationController,
)
from app.interfaces.club_access import BookingReassignError, ClubAccessError, ClubTransferConflictError
from app.interfaces.notification import ChatSendOutcome
from app.settings import Settings


logger = structlog.get_logger(__name__)

CLUB_RESULT_KEYS = ("club_windows", "club_warned", "club_transferred", "club_locked", "club_unlocked")

LOCK_KEY = "club:access_step"
LOCK_TTL_SECONDS = 120
LAST_FRESH_SNAPSHOT_KEY = "club:last_fresh_snapshot"
FIRST_RUN_KEY = "club:first_run"
# An alert of an episode that ends and may come back (stale snapshot, limit, one booking's "no candidate"): the key is
# reset explicitly when the episode ends, the TTL only bounds a lost reset, so a day is enough. An alert about one
# transfer attempt (`club_transfer.ALERT_TTL_SECONDS`, a week) has no end to reset it, so it must outlive the attempt.
ALERT_EPISODE_TTL_SECONDS = 24 * 60 * 60
# A message about a lock that does not get through is retried this long, then the admins are told once.
LOCK_NOTICE_GIVE_UP = timedelta(hours=24)
STALE_EPISODE = "stale_snapshot"
LIMIT_EPISODE = "limit_exceeded"
TRANSFER_LIMIT_EPISODE = "limit_exceeded:transfers"
UNLINKED_REASON = "unlinked"
# A booking row closed for one of these reasons is a decision that no longer holds: when the consultation is unpaid
# again it is decided afresh. The other closing reasons are final.
REOPEN_REASONS = ("paid", "switch_off", "unlinked")
# The consultation is over, cancelled or no longer with the psychologist: the row is closed silently and for good.
BOOKING_GONE_REASON = "booking_gone"

Mode = Literal["off", "dry", "live"]
# The modes a tick that works has: `off` never gets past the first line of `run`.
WorkMode = Literal["dry", "live"]


LockKind = Literal["lock", "unlock"]

TransferKind = Literal["warn", "keep", "due", "late", "paid"]
KeepCause = Literal["commercial", "late"]
Reason = Literal["freeze", "unpaid"]


@dataclass(frozen=True, slots=True)
class PlannedTransfer:
    """One decision of this tick about one consultation of an unpaid or frozen psychologist.

    `due` is an attempt to hand the booking over (the only kind counted toward the change limit); `warn` and `keep`
    are first decisions with their message; `late` and `paid` close a promised transfer.
    """

    kind: TransferKind
    user: ClubUserDTO
    booking: BookingDTO
    reason: Reason | None = None
    transfer_not_before: datetime | None = None
    keep_cause: KeepCause | None = None
    reopen: bool = False


@dataclass(frozen=True, slots=True)
class PlannedLock:
    """One lock or unlock of a psychologist; only a lock counts toward the change limit.

    An unlock with `booking_write=False` only clears our flag: the booking user is not locked by the club any more
    (somebody cleared it, or our lock was started and never reached the booking system).
    """

    kind: LockKind
    user: ClubUserDTO
    access: ClubAccessDTO
    state: ClubUserStateDTO
    booking_write: bool = True
    silent: bool = False  # an unlock nobody is told about (a lock that was never announced by us)


@dataclass(frozen=True, slots=True)
class WindowWrite:
    user: ClubUserDTO
    access: ClubAccessDTO


@dataclass(frozen=True, slots=True)
class ClubPlan:
    """What one tick intends to do, decided before anything is written.

    All dicts are keyed by the lower-case booking user uuid. `items` are the club's answers, normalised to
    millisecond precision, for users that exist in booking (the service user excluded); `users` are those booking
    users as read in planning (their window fields are the values BEFORE this tick's writes). `state_rows` holds the
    existing `club_access_user` rows plus the new ones of `new_state_rows` (as they are after applying).
    `new_state_rows` is bookkeeping: created before a user's window write, not counted toward the limit.
    `window_writes` holds the non-null window writes (counted); `window_clears` the clearing of all three columns of
    a psychologist the snapshot no longer shows as unpaid or frozen (the safe direction: not counted, done over the
    limit).
    `transfers` holds only the attempts to hand a booking over (counted toward the limit); `transfer_notes` holds the
    other transfer decisions (warnings, keep notices, closures), which are not counted. `gone_rows` are open rows
    whose consultation is over, cancelled or with another psychologist: closed silently, not counted.
    `due_total` counts every due hand-over of the tick before the per-tick cap and feeds the hand-over breaker.
    `locks` holds the new locks (counted toward the limit); `unlocks` holds the unlocks and the state-only
    reconciliations (not counted: they are the safe direction, and a renewal day must not keep paid psychologists
    locked). The messages and the confirmations a lock still owes are read from `state_rows` when applying.
    """

    items: dict[str, ClubAccessDTO] = field(default_factory=dict)
    users: dict[str, ClubUserDTO] = field(default_factory=dict)
    state_rows: dict[str, ClubUserStateDTO] = field(default_factory=dict)
    new_state_rows: list[ClubUserStateDTO] = field(default_factory=list)
    window_writes: list[WindowWrite] = field(default_factory=list)
    window_clears: list[WindowWrite] = field(default_factory=list)
    cleanups: list[ClubUserStateDTO] = field(default_factory=list)
    transfers: list[PlannedTransfer] = field(default_factory=list)
    transfer_notes: list[PlannedTransfer] = field(default_factory=list)
    gone_rows: list[ClubBookingStateDTO] = field(default_factory=list)
    due_total: int = 0
    locks: list[PlannedLock] = field(default_factory=list)
    unlocks: list[PlannedLock] = field(default_factory=list)

    @property
    def change_count(self) -> int:
        return len(self.window_writes) + len(self.cleanups) + len(self.transfers) + len(self.locks)


def _truncate_ms(value: datetime | None) -> datetime | None:
    # The booking columns are TIMESTAMP(3): a truncated value is stored exactly, so the next tick compares equal.
    if value is None:
        return None
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


def _normalised(access: ClubAccessDTO) -> ClubAccessDTO:
    return replace(
        access,
        unpaid_from=_truncate_ms(access.unpaid_from),
        grace_until=_truncate_ms(access.grace_until),
        freeze_starts_at=_truncate_ms(access.freeze_starts_at),
        freeze_ends_at=_truncate_ms(access.freeze_ends_at),
    )


def _same_instant(left: datetime | None, right: datetime | None) -> bool:
    if left is None or right is None:
        return left is right
    return left == right


def _windows_differ(*, user: ClubUserDTO, access: ClubAccessDTO) -> bool:
    return not (
        _same_instant(user.club_unpaid_from, access.unpaid_from)
        and _same_instant(user.club_freeze_start, access.freeze_starts_at)
        and _same_instant(user.club_freeze_end, access.freeze_ends_at)
    )


def _clears(access: ClubAccessDTO) -> bool:
    """Tell whether the club gives no window at all, so writing it empties the three columns."""
    return access.unpaid_from is None and access.freeze_starts_at is None and access.freeze_ends_at is None


def _seconds(delta: timedelta) -> str:
    return str(int(delta.total_seconds()))


def _time_problem(
    *,
    generated_at: datetime,
    now: datetime,
    skew: timedelta,
    threshold: timedelta,
) -> Literal["future", "stale"] | None:
    """Judge the time of a club answer, a snapshot or a point check alike: one threshold, one clock skew."""
    if generated_at - now > skew:
        return "future"
    if now - generated_at > threshold:
        return "stale"
    return None


class ClubAccessController(IClubAccessController):
    def __init__(
        self,
        *,
        club_client: IClubAccessClient,
        booking_db: IBookingDatabaseAdapter,
        state_db: IClubAccessStateDb,
        notification_controller: INotificationController,
        cache: ICacheController,
        settings: Settings,
        reassign_client: IBookingReassignClient,
        transfer_completer: IClubTransferCompleter,
        booking_controller: IBookingController,
        monotonic: Callable[[], float] = time.monotonic,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        uuid_factory: Callable[[], str] = lambda: uuid4().hex,
    ) -> None:
        self.club_client = club_client
        self.booking_db = booking_db
        self.state_db = state_db
        self.notification_controller = notification_controller
        self.cache = cache
        self.settings = settings
        self.reassign_client = reassign_client
        self.transfer_completer = transfer_completer
        self.booking_controller = booking_controller
        self.monotonic = monotonic
        self.uuid_factory = uuid_factory
        self.clock = clock
        self.alerts = ClubAlertDelivery(
            state_db=state_db,
            booking_db=booking_db,
            notification_controller=notification_controller,
            settings=settings,
        )
        self._lock_token: str | None = None
        # The time of this tick's accepted snapshot: a point check answer made before it is not used.
        self._snapshot_generated_at: datetime | None = None
        # Bookings whose attempts recovery handled in this tick: no new attempt for them before the next tick.
        self._recovered: set[str] = set()
        # Organizer bookings read in this tick's planning, so a psychologist's bookings are read once.
        self._organizer_bookings_read: dict[tuple[int, datetime], list[BookingDTO]] = {}
        # Open booking rows read in this tick's planning, by lower-case booking user uuid.
        self._open_rows_read: dict[str, list[ClubBookingStateDTO]] = {}

    async def run(self, *, now: datetime) -> dict[str, int]:
        counts = dict.fromkeys(CLUB_RESULT_KEYS, 0)
        mode = self._mode()
        if mode == "off":
            return counts
        token = await self._acquire_lock()
        if token is None:
            return counts
        self._lock_token = token
        try:
            await self._tick(mode=mode, now=now, counts=counts)
        except Exception as error:  # noqa: BLE001
            # The class name only: the message of a database error may carry the parameters of the query.
            logger.error(f"Club access step failed: {type(error).__name__}")  # noqa: TRY400
        finally:
            self._lock_token = None
            await self._release_lock(token)
        return counts

    def _mode(self) -> Mode:
        if not self.settings.club_access_enabled:
            return "off"
        if self.settings.club_access_dry_run:
            return "dry"
        return "live"

    def _transfers_enabled(self, *, mode: WorkMode) -> bool:
        if not self.settings.club_access_transfers_enabled:
            return False
        if not self.settings.club_access_windows_enabled:
            if mode == "live":
                logger.error(
                    "Club access configuration error: transfers are enabled while windows are not, "
                    "transfers are paused",
                )
            return False
        if mode == "live" and not self.settings.admin_chat_ids:
            logger.error(
                "Club access configuration error: transfers are enabled without admin chats, transfers are paused",
            )
            return False
        if mode == "live" and self.settings.booking_service_user_id is None:
            logger.error(
                "Club access configuration error: transfers are enabled without a booking service user, "
                "transfers are paused",
            )
            return False
        if mode == "live" and not self._fork_configured():
            logger.error(
                "Club access configuration error: transfers are enabled without a booking service URL or token, "
                "transfers are paused",
            )
            return False
        return True

    def _fork_configured(self) -> bool:
        """Apply the fork client's own test: a blank address, or a token that cannot go into a header, is unset."""
        secret = self.settings.booking_service_token
        token = secret.get_secret_value().strip() if secret is not None else ""
        return bool(self.settings.booking_service_url.strip()) and bool(token) and token.isascii()

    async def _acquire_lock(self) -> str | None:
        try:
            token = await self.cache.acquire_lock(key=LOCK_KEY, ttl_seconds=LOCK_TTL_SECONDS)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Club access step could not take its lock: {type(error).__name__}")  # noqa: TRY400
            return None
        if token is None:
            logger.info("Club access step skipped: another tick holds the lock")
        return token

    async def _release_lock(self, token: str) -> None:
        try:
            await self.cache.release_lock(key=LOCK_KEY, token=token)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Club access step could not release its lock: {type(error).__name__}")  # noqa: TRY400

    async def _keep_lock(self) -> bool:
        """Prolong the step lock; False when it is lost, and the caller must stop before its next write.

        Call it between phases: the later seams use it too, before each of their own phases.
        """
        token = self._lock_token
        if token is None:
            return False
        try:
            extended = await self.cache.extend_lock(key=LOCK_KEY, token=token, ttl_seconds=LOCK_TTL_SECONDS)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Club access step could not prolong its lock: {type(error).__name__}")  # noqa: TRY400
            return False
        if not extended:
            logger.error("Club access step lost its lock, the tick stops")
        return extended

    async def _tick(self, *, mode: WorkMode, now: datetime, counts: dict[str, int]) -> None:
        self._recovered.clear()
        self._organizer_bookings_read.clear()
        self._open_rows_read.clear()
        self._snapshot_generated_at = None
        self.transfer_completer.reset_fork_health(in_tick=True)
        try:
            try:
                await self._tick_steps(mode=mode, now=now, counts=counts)
            except Exception:
                # A failure of a step still lets the owed alerts out; a cancellation (a BaseException) does not.
                await self._deliver_owed_alerts(now=now)
                raise
            await self._deliver_owed_alerts(now=now)
        finally:
            self.transfer_completer.reset_fork_health()

    async def _deliver_owed_alerts(self, *, now: datetime) -> None:
        try:
            await self.alerts.deliver(now=now, keep_lock=self._keep_lock)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Club access alerts of booking rows failed: {type(error).__name__}")  # noqa: TRY400

    async def _tick_steps(self, *, mode: WorkMode, now: datetime, counts: dict[str, int]) -> None:
        transfers_on = self.settings.club_access_transfers_enabled
        transfers_enabled = self._transfers_enabled(mode=mode)
        # On but paused by a configuration error: no new decision, no attempt, but what was promised is still closed.
        paused = transfers_on and not transfers_enabled
        snapshot = await self._read_snapshot(mode=mode, now=now)
        # Commands already sent must be brought to an end even when the club is silent.
        self._add(counts, await self._recover_transfers(mode=mode, now=now))
        if snapshot is None:
            return

        plan = await self._plan(
            mode=mode,
            now=now,
            snapshot=snapshot,
            transfers_enabled=transfers_enabled,
            closure_only=paused,
        )
        limit = self.settings.club_access_max_changes_per_tick
        if plan.change_count > limit:
            await self._alert_once(
                mode=mode,
                kind="limit_exceeded",
                episode_key=LIMIT_EPISODE,
                count=str(plan.change_count),
                limit=str(limit),
            )
            # No new window, hand-over or lock is written, but the clearing of windows, the unlocks and the tail of
            # earlier locks are the safe direction.
            cleared, _ = await self._write_windows(mode=mode, writes=plan.window_clears, skip=set())
            counts["club_windows"] += cleared
            counts["club_unlocked"] += (await self._apply_unlocks(mode=mode, now=now, plan=plan))["club_unlocked"]
            await self._finish_locks(mode=mode, now=now, plan=plan)
            return
        await self._reset_episode(mode=mode, episode_key=LIMIT_EPISODE)
        if not await self._keep_lock():
            return

        failed_rows = await self._create_state_rows(mode=mode, plan=plan)
        written, windows_incomplete = await self._write_windows(mode=mode, writes=plan.window_clears, skip=set())
        more, incomplete = await self._write_windows(mode=mode, writes=plan.window_writes, skip=failed_rows)
        counts["club_windows"] += written + more
        windows_incomplete = windows_incomplete or incomplete
        counts["club_unlocked"] += await self._cleanup(mode=mode, now=now, plan=plan)
        windows_incomplete = windows_incomplete or bool(failed_rows)

        if transfers_enabled:
            self._add(
                counts,
                await self._warn_and_transfer(
                    mode=mode,
                    now=now,
                    plan=plan,
                    windows_incomplete=windows_incomplete,
                ),
            )
        elif paused:
            self._add(counts, await self._close_while_paused(mode=mode, now=now, plan=plan))
        if not transfers_on:
            self._add(counts, await self._handle_switch_off(mode=mode, now=now, plan=plan))
        if self.settings.club_access_locks_enabled or mode == "live":
            self._add(counts, await self._apply_locks(mode=mode, now=now, plan=plan))
        await self._finish_locks(mode=mode, now=now, plan=plan)

    @staticmethod
    def _add(counts: dict[str, int], more: dict[str, int]) -> None:
        for key, value in more.items():
            counts[key] = counts.get(key, 0) + value

    # Step 2: the snapshot. Any failure of this phase is a failed snapshot: the tick does nothing but recovery.

    async def _read_snapshot(self, *, mode: WorkMode, now: datetime) -> ClubSnapshotDTO | None:
        try:
            return await self._fetch_snapshot(mode=mode, now=now)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Club access snapshot phase failed: {type(error).__name__}")  # noqa: TRY400
            return None

    async def _fetch_snapshot(self, *, mode: WorkMode, now: datetime) -> ClubSnapshotDTO | None:
        threshold = timedelta(minutes=self.settings.club_access_snapshot_max_age_minutes)
        try:
            snapshot = await self.club_client.snapshot()
        except Exception as error:  # noqa: BLE001
            logger.warning(f"Club access snapshot is unavailable: {type(error).__name__}")
            await self._on_club_unavailable(mode=mode, now=now, threshold=threshold)
            return None
        problem = _time_problem(
            generated_at=snapshot.generated_at,
            now=now,
            skew=self._max_clock_skew(),
            threshold=threshold,
        )
        if problem == "future":
            logger.warning("Club access snapshot comes from the future, it is not trusted")
            await self._on_club_unavailable(mode=mode, now=now, threshold=threshold)
            return None
        age = now - snapshot.generated_at
        if problem == "stale":
            logger.warning(f"Club access snapshot is stale: generated {_seconds(age)} seconds ago")
            await self._alert_once(
                mode=mode,
                kind="stale_snapshot",
                episode_key=STALE_EPISODE,
                age_seconds=_seconds(age),
            )
            return None
        self._snapshot_generated_at = snapshot.generated_at
        if mode == "live":
            await self.cache.set(LAST_FRESH_SNAPSHOT_KEY, now.isoformat())
            await self._reset_episode(mode=mode, episode_key=STALE_EPISODE)
        return snapshot

    def _max_clock_skew(self) -> timedelta:
        return timedelta(seconds=self.settings.club_access_max_clock_skew_seconds)

    async def _point_check_of(self, *, booking_user_uuid: str) -> ClubAccessDTO | None:
        """Ask the club about one user and trust the answer only as far as the snapshot is trusted.

        The answer must pass the age and clock skew checks of the snapshot, and must not be older than the snapshot
        the action was decided on; otherwise ClubAccessError, the same as for a club that cannot answer.
        """
        access = await self.club_client.check(booking_user_uuid=booking_user_uuid)
        if access is None:
            return None
        generated_at = access.generated_at
        if generated_at is None:
            logger.warning("Club point check answer has no time, it is not trusted")
            msg = "Club point check answer has no time"
            raise ClubAccessError(msg)
        problem = _time_problem(
            generated_at=generated_at,
            now=self.clock(),
            skew=self._max_clock_skew(),
            threshold=timedelta(minutes=self.settings.club_access_snapshot_max_age_minutes),
        )
        if problem is not None:
            logger.warning(f"Club point check answer is {problem}, it is not trusted")
            msg = f"Club point check answer is {problem}"
            raise ClubAccessError(msg)
        # The club stamps both answers with its own clock at the moment of the read, possibly on another instance:
        # an answer older than the snapshot by no more than the clock skew is still the later read.
        if (
            self._snapshot_generated_at is not None
            and self._snapshot_generated_at - generated_at > self._max_clock_skew()
        ):
            logger.warning("Club point check answer is older than the snapshot of this tick, it is not trusted")
            msg = "Club point check answer is older than the snapshot"
            raise ClubAccessError(msg)
        return access

    async def _on_club_unavailable(self, *, mode: WorkMode, now: datetime, threshold: timedelta) -> None:
        reference = await self._read_instant(LAST_FRESH_SNAPSHOT_KEY)
        if reference is None:
            # A club that has never answered is given the threshold from the first tick, not alerted at once.
            reference = await self._read_instant(FIRST_RUN_KEY)
        if reference is None:
            if mode == "live":
                await self.cache.set(FIRST_RUN_KEY, now.isoformat())
            return
        age = now - reference
        if age <= threshold:
            return
        await self._alert_once(
            mode=mode,
            kind="stale_snapshot",
            episode_key=STALE_EPISODE,
            age_seconds=_seconds(age),
        )

    async def _read_instant(self, key: str) -> datetime | None:
        raw = await self.cache.get(key)
        if raw is None:
            return None
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            logger.warning(f"Club access cache key {key} holds no instant, ignored")
            return None

    # Step 4: planning. Reads only.

    async def _plan(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        snapshot: ClubSnapshotDTO,
        transfers_enabled: bool,
        closure_only: bool = False,
    ) -> ClubPlan:
        service_user_id = self.settings.booking_service_user_id
        state_rows = {row.booking_user_uuid.lower(): row for row in await self.state_db.users()}
        accesses = {item.booking_user_uuid.lower(): _normalised(item) for item in snapshot.items}
        # Cleanup of an unlinked user runs whatever the windows and locks switches say: it only removes what
        # the bot set for someone the club no longer links.
        cleanups = await self._check_missing(state_rows=state_rows, accesses=accesses, service_user_id=service_user_id)

        found: list[ClubUserDTO] = []
        if accesses:
            found = await self.booking_db.get_club_users(uuids=list(accesses))
        booking_users = {user.uuid.lower(): user for user in found}

        items: dict[str, ClubAccessDTO] = {}
        users: dict[str, ClubUserDTO] = {}
        for key, access in accesses.items():
            user = booking_users.get(key)
            if user is None:
                logger.debug(f"Club item of booking user {key} has no booking user, ignored")
                continue
            if user.id == service_user_id:
                logger.debug(f"Booking user {key} is the service user, left alone")
                continue
            items[key] = access
            users[key] = user

        # Every linked user gets a row, so cleanup can find them when the club unlinks them.
        new_rows = [
            ClubUserStateDTO(
                booking_user_uuid=key,
                user_id=users[key].id,
                state_version=access.state_version,
                locked_by_us=False,
                updated_at=now,
            )
            for key, access in items.items()
            if key not in state_rows
        ]
        all_rows = {**state_rows, **{row.booking_user_uuid: row for row in new_rows}}
        window_writes, window_clears = self._plan_windows(mode=mode, items=items, users=users)
        transfers: list[PlannedTransfer] = []
        due_total = 0
        transfer_notes: list[PlannedTransfer] = []
        gone_rows: list[ClubBookingStateDTO] = []
        if transfers_enabled or closure_only:
            planned = await self._plan_transfers(mode=mode, now=now, items=items, users=users)
            if closure_only:
                planned = [item for item in planned if item.kind == "late"]
            gone_rows = await self._plan_gone_rows(now=now, items=items, users=users)
            # Only an attempt to hand a booking over is a change that counts toward the limit.
            due = sorted((item for item in planned if item.kind == "due"), key=lambda item: item.booking.start_time)
            # The earliest consultations first; the rest is planned again on the next tick.
            transfers = due[: self.settings.club_access_max_attempts_per_tick]
            due_total = len(due)
            transfer_notes = [item for item in planned if item.kind != "due"]
        locks: list[PlannedLock] = []
        unlocks: list[PlannedLock] = []
        locks_on = self.settings.club_access_locks_enabled
        # The safe direction: a psychologist who is paid again gets their lock released and their windows cleared
        # whatever the switches say, as long as the step is live. New locks and windows need their switch.
        if locks_on or mode == "live":
            planned_locks = await self._plan_locks(
                now=now,
                items=items,
                users=users,
                state_rows=all_rows,
                new_locks=locks_on,
            )
            unlocks = [item for item in planned_locks if item.kind == "unlock"]
            locks = [item for item in planned_locks if item.kind == "lock"]
            if locks and not self._locks_allowed(mode=mode):
                locks = []
        return ClubPlan(
            items=items,
            users=users,
            state_rows=all_rows,
            new_state_rows=new_rows,
            window_writes=window_writes,
            window_clears=window_clears,
            cleanups=cleanups,
            transfers=transfers,
            transfer_notes=transfer_notes,
            gone_rows=gone_rows,
            due_total=due_total,
            locks=locks,
            unlocks=unlocks,
        )

    def _plan_windows(
        self,
        *,
        mode: WorkMode,
        items: dict[str, ClubAccessDTO],
        users: dict[str, ClubUserDTO],
    ) -> tuple[list[WindowWrite], list[WindowWrite]]:
        """Split the differences into non-null writes (they need the switch) and clears (live, whatever the switch)."""
        writes: list[WindowWrite] = []
        clears: list[WindowWrite] = []
        windows_on = self.settings.club_access_windows_enabled
        for key, access in items.items():
            if not _windows_differ(user=users[key], access=access):
                continue
            if _clears(access):
                if windows_on or mode == "live":
                    clears.append(WindowWrite(user=users[key], access=access))
            elif windows_on:
                writes.append(WindowWrite(user=users[key], access=access))
        return writes, clears

    def _locks_allowed(self, *, mode: WorkMode) -> bool:
        """Allow new locks only with admin chats: the give-up alert is the one signal of a psychologist not told."""
        if mode == "live" and not self.settings.admin_chat_ids:
            logger.error("Club access configuration error: locks are enabled without admin chats, new locks are paused")
            return False
        return True

    async def _check_missing(
        self,
        *,
        state_rows: dict[str, ClubUserStateDTO],
        accesses: dict[str, ClubAccessDTO],
        service_user_id: int | None,
    ) -> list[ClubUserStateDTO]:
        """Point-check the users with a state row the snapshot lacks; only a 404 makes one a cleanup.

        A user the club still knows joins `accesses` (the snapshot was behind). A failed check leaves the user alone.
        The checks are sequential, so they share a budget: the unchecked rest waits for the next tick.
        """
        cleanups: list[ClubUserStateDTO] = []
        deadline = self.monotonic() + self.settings.club_access_point_check_budget_seconds
        unchecked = 0
        for key, row in state_rows.items():
            if key in accesses or row.user_id == service_user_id:
                continue
            if self.monotonic() >= deadline:
                unchecked += 1
                continue
            try:
                access = await self._point_check_of(booking_user_uuid=row.booking_user_uuid)
            except ClubAccessError as error:
                logger.warning(
                    f"Club point check of booking user {row.booking_user_uuid} failed: {type(error).__name__}",
                )
                continue
            if access is None:
                cleanups.append(row)
                continue
            accesses[key] = _normalised(access)
        if unchecked:
            logger.warning(f"Club point checks ran out of budget, {unchecked} users wait for the next tick")
        return cleanups

    # Seams of planning: pure, no writes. Called inside `_plan`, so what they return counts toward the limit.

    def _timings(self) -> ClubTimings:
        return ClubTimings(
            warn=timedelta(hours=self.settings.club_access_warn_hours),
            transfer_open=timedelta(hours=self.settings.club_access_transfer_open_hours),
            deadline=timedelta(hours=self.settings.club_access_transfer_deadline_hours),
            min_wait=timedelta(minutes=self.settings.club_access_min_wait_minutes),
        )

    def _transferable(self, *, booking: BookingDTO) -> bool:
        """Only the social tariff is handed over; anything else is treated as commercial."""
        return booking.event_type_id is not None and booking.event_type_id == self.settings.social_event_type_id

    async def _plan_transfers(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        items: dict[str, ClubAccessDTO],
        users: dict[str, ClubUserDTO],
    ) -> list[PlannedTransfer]:
        """Every transfer decision this tick could act on; reads only, called only when transfers are on.

        The organizer bookings of a psychologist are read once, here. Without the fork's migration (no assignment
        version) nothing is planned at all: no warning, no attempt, no closure, and one error line per tick.
        """
        timings = self._timings()
        planned: list[PlannedTransfer] = []
        missing_version = False
        for key in sorted(items):
            try:
                found, has_unversioned = await self._plan_user_transfers(
                    now=now,
                    timings=timings,
                    access=items[key],
                    user=users[key],
                )
            except Exception as error:  # noqa: BLE001
                logger.error(  # noqa: TRY400
                    f"Transfers of booking user {users[key].uuid} were not planned: {type(error).__name__}",
                )
                continue
            missing_version = missing_version or has_unversioned
            planned.extend(found)
        if missing_version:
            if mode == "live":
                logger.error(
                    "Club access configuration error: the booking database has no assignment version, "
                    "so no consultation can be warned about or handed over",
                )
            return []
        return planned

    async def _plan_gone_rows(
        self,
        *,
        now: datetime,
        items: dict[str, ClubAccessDTO],
        users: dict[str, ClubUserDTO],
    ) -> list[ClubBookingStateDTO]:
        """Open rows whose consultation is not among the psychologist's accepted, unfinished ones any more.

        The read holds only those, so any other open row is over, cancelled or with someone else. A psychologist
        whose bookings carry no assignment version is skipped (the fork's migration is missing, nothing is decided).
        """
        gone: list[ClubBookingStateDTO] = []
        for key in sorted(items):
            user = users[key]
            try:
                rows = await self._open_rows(user=user)
                if not rows:
                    continue
                bookings = await self._organizer_bookings(user=user, now=now)
            except Exception as error:  # noqa: BLE001
                logger.error(f"Open rows of booking user {user.uuid} were not checked: {type(error).__name__}")  # noqa: TRY400
                continue
            if any(booking.assignment_version is None for booking in bookings):
                continue
            present = {booking.uid for booking in bookings}
            gone.extend(row for row in rows if row.booking_uid not in present)
        return gone

    async def _open_rows(self, *, user: ClubUserDTO) -> list[ClubBookingStateDTO]:
        """Read the open booking rows of a psychologist once per tick."""
        key = user.uuid.lower()
        if key not in self._open_rows_read:
            self._open_rows_read[key] = await self.state_db.open_booking_states(booking_user_uuid=key)
        return self._open_rows_read[key]

    async def _plan_user_transfers(
        self,
        *,
        now: datetime,
        timings: ClubTimings,
        access: ClubAccessDTO,
        user: ClubUserDTO,
    ) -> tuple[list[PlannedTransfer], bool]:
        has_window = access.unpaid_from is not None or access.freeze_starts_at is not None
        if not has_window and not await self._open_rows(user=user):
            return [], False
        bookings = await self._organizer_bookings(user=user, now=now)
        stored = await self.state_db.booking_states(booking_uids=[booking.uid for booking in bookings])
        rows = {(row.booking_uid, row.booking_user_uuid.lower()): row for row in stored}
        planned: list[PlannedTransfer] = []
        unversioned = False
        for booking in bookings:
            unversioned = unversioned or booking.assignment_version is None
            try:
                note = await self._classify(
                    now=now,
                    timings=timings,
                    access=access,
                    user=user,
                    booking=booking,
                    row=rows.get((booking.uid, user.uuid.lower())),
                )
            except Exception as error:  # noqa: BLE001
                logger.error(  # noqa: TRY400
                    f"Booking was not planned: {type(error).__name__}",
                    booking_uid=booking.uid,
                    booking_user_uuid=user.uuid,
                )
                continue
            if note is not None:
                planned.append(note)
        return planned, unversioned

    async def _classify(
        self,
        *,
        now: datetime,
        timings: ClubTimings,
        access: ClubAccessDTO,
        user: ClubUserDTO,
        booking: BookingDTO,
        row: ClubBookingStateDTO | None,
    ) -> PlannedTransfer | None:
        reason = unpaid_reason(start=booking.start_time, access=access)
        if row is None or (row.closed_at is not None and row.closed_reason in REOPEN_REASONS):
            if reason is None:
                return None
            return self._first_decision(
                now=now,
                timings=timings,
                user=user,
                booking=booking,
                reason=reason,
                reopen=row is not None,
            )
        if row.closed_at is not None or row.decision != "transfer":
            return None
        # An open attempt is the business of recovery: nothing else is decided about the booking meanwhile.
        if await self.state_db.open_transfer_for_booking(booking_uid=booking.uid) is not None:
            return None
        if reason is None:
            return PlannedTransfer(kind="paid", user=user, booking=booking)
        if row.transfer_not_before is None:
            return None
        due = transfer_due(
            start=booking.start_time,
            now=now,
            transfer_not_before=row.transfer_not_before,
            timings=timings,
        )
        if due == "early":
            return None
        if due == "late":
            return PlannedTransfer(kind="late", user=user, booking=booking, reason=reason)
        if await self._waiting_after_no_candidate(now=now, booking=booking):
            return None
        return PlannedTransfer(
            kind="due",
            user=user,
            booking=booking,
            reason=reason,
            transfer_not_before=row.transfer_not_before,
        )

    async def _waiting_after_no_candidate(self, *, now: datetime, booking: BookingDTO) -> bool:
        """After "no candidate" the booking is not tried again for a while; the deadline still wins (see `late`)."""
        latest = await self.state_db.latest_transfer_for_booking(booking_uid=booking.uid)
        if latest is None or latest.status != "refused" or latest.reason != "no_candidate":
            return False
        if latest.finished_at is None:
            return False
        return now < latest.finished_at + timedelta(minutes=self.settings.club_access_no_candidate_retry_minutes)

    def _first_decision(
        self,
        *,
        now: datetime,
        timings: ClubTimings,
        user: ClubUserDTO,
        booking: BookingDTO,
        reason: Reason,
        reopen: bool = False,
    ) -> PlannedTransfer | None:
        transferable = self._transferable(booking=booking)
        decision, not_before = first_decision(
            start=booking.start_time,
            now=now,
            transferable=transferable,
            timings=timings,
        )
        if decision == "wait":
            return None
        if decision == "transfer":
            return PlannedTransfer(
                kind="warn",
                user=user,
                booking=booking,
                reason=reason,
                transfer_not_before=not_before,
                reopen=reopen,
            )
        return PlannedTransfer(
            kind="keep",
            user=user,
            booking=booking,
            reason=reason,
            keep_cause="late" if transferable else "commercial",
            reopen=reopen,
        )

    async def _organizer_bookings(self, *, user: ClubUserDTO, now: datetime) -> list[BookingDTO]:
        """Read the psychologist's bookings that end after `now`; transfers and locks share one read per tick."""
        key = (user.id, now)
        if key not in self._organizer_bookings_read:
            self._organizer_bookings_read[key] = await self.booking_db.get_organizer_bookings(
                user_id=user.id,
                ends_after=now,
            )
        return self._organizer_bookings_read[key]

    async def _plan_locks(
        self,
        *,
        now: datetime,
        items: dict[str, ClubAccessDTO],
        users: dict[str, ClubUserDTO],
        state_rows: dict[str, ClubUserStateDTO],
        new_locks: bool = True,
    ) -> list[PlannedLock]:
        """Locks to set and clear this tick; reads only.

        With `new_locks` off (the locks switch is off) only the unlocks and reconciliations are planned: a lock of
        ours is released when access is back, whatever the switch says. Only a psychologist who has lost access now
        can need a lock, and only then are their bookings read. A lock that is not ours (set by hand, or by an
        earlier crash before our state write) is never touched.
        """
        planned: list[PlannedLock] = []
        for key in sorted(items):
            user = users[key]
            state = state_rows.get(key) or ClubUserStateDTO(
                booking_user_uuid=key,
                user_id=user.id,
                state_version=items[key].state_version,
                locked_by_us=False,
                updated_at=now,
            )
            try:
                found = await self._plan_user_lock(
                    now=now,
                    access=items[key],
                    user=user,
                    state=state,
                    new_locks=new_locks,
                )
            except Exception as error:  # noqa: BLE001
                logger.error(  # noqa: TRY400
                    f"Lock of booking user {user.uuid} was not planned: {type(error).__name__}",
                )
                continue
            if found is not None:
                planned.append(found)
        return planned

    async def _plan_user_lock(
        self,
        *,
        now: datetime,
        access: ClubAccessDTO,
        user: ClubUserDTO,
        state: ClubUserStateDTO,
        new_locks: bool,
    ) -> PlannedLock | None:
        unpaid = unpaid_now(now=now, access=access)
        lock = PlannedLock(kind="lock", user=user, access=access, state=state)
        unlock = PlannedLock(kind="unlock", user=user, access=access, state=state, booking_write=user.locked_by_club)
        if user.is_booking_admin:
            return self._plan_admin_lock(unpaid=unpaid, new_locks=new_locks, user=user, state=state, unlock=unlock)
        if not state.locked_by_us:
            if user.locked_by_club or not unpaid or not new_locks:
                return None
            bookings = await self._organizer_bookings(user=user, now=now)
            return lock if may_lock(now=now, access=access, bookings=bookings) else None
        if not unpaid:
            return unlock
        if not state.lock_pending:
            # Ours and confirmed; the booking user shows no lock any more: somebody cleared it.
            return None if user.locked_by_club else replace(unlock, booking_write=False)
        if user.locked_by_club:
            return None  # started and written: the confirmation is finished when applying
        if not new_locks:
            return None  # started, never written, still unpaid: it waits until locks are switched on
        # Started but never written: finish it while it is still allowed, otherwise forget the intent.
        bookings = await self._organizer_bookings(user=user, now=now)
        return lock if may_lock(now=now, access=access, bookings=bookings) else replace(unlock, booking_write=False)

    @staticmethod
    def _plan_admin_lock(
        *,
        unpaid: bool,
        new_locks: bool,
        user: ClubUserDTO,
        state: ClubUserStateDTO,
        unlock: PlannedLock,
    ) -> PlannedLock | None:
        """Plan around a booking admin, who is never locked by the club: a locked Cal.com user cannot sign in.

        A club lock is released like a paid user's, ours or not (a lock that is not ours is released without a
        message); no new lock is planned. Windows, warnings and hand-overs are not affected.
        """
        if state.locked_by_us:
            return unlock
        if user.locked_by_club:
            return replace(unlock, silent=True)
        if unpaid and new_locks:
            logger.info(f"Club access: lock skipped, booking admin {user.uuid}")
        return None

    # Applying.

    async def _create_state_rows(self, *, mode: WorkMode, plan: ClubPlan) -> set[str]:
        """Create the missing rows before any window write; return the keys whose row could not be created."""
        failed: set[str] = set()
        for row in plan.new_state_rows:
            if mode == "dry":
                logger.info(f"Club access dry run: create_state_row for booking user {row.booking_user_uuid}")
                continue
            try:
                await self.state_db.insert_user_if_absent(state=row)
            except Exception as error:  # noqa: BLE001
                logger.error(  # noqa: TRY400
                    f"State row of booking user {row.booking_user_uuid} was not created: {type(error).__name__}",
                )
                failed.add(row.booking_user_uuid)
        return failed

    async def _write_windows(
        self,
        *,
        mode: WorkMode,
        writes: list[WindowWrite],
        skip: set[str],
    ) -> tuple[int, bool]:
        written = 0
        incomplete = False
        for write in writes:
            uuid = write.user.uuid
            if uuid.lower() in skip:
                continue
            if mode == "dry":
                action = "clear_windows" if _clears(write.access) else "write_windows"
                logger.info(f"Club access dry run: {action} for booking user {uuid}")
                written += 1
                continue
            try:
                await self.booking_db.set_club_windows(
                    user_id=write.user.id,
                    unpaid_from=write.access.unpaid_from,
                    freeze_start=write.access.freeze_starts_at,
                    freeze_end=write.access.freeze_ends_at,
                )
            except Exception as error:  # noqa: BLE001
                logger.error(f"Club windows of booking user {uuid} were not written: {type(error).__name__}")  # noqa: TRY400
                incomplete = True
                continue
            log_action("clear_windows" if _clears(write.access) else "write_windows", booking_user_uuid=uuid)
            written += 1
        return written, incomplete

    async def _cleanup(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> int:
        """Clean up the unlinked users; return how many club locks of ours were cleared (or would be, in dry)."""
        unlocked = 0
        for state in plan.cleanups:
            if mode == "dry":
                logger.info(f"Club access dry run: cleanup of unlinked booking user {state.booking_user_uuid}")
                unlocked += int(state.locked_by_us)
                continue
            unlocked += await self._cleanup_user(state=state, now=now)
        return unlocked

    async def _cleanup_user(self, *, state: ClubUserStateDTO, now: datetime) -> int:
        """Undo what the club had set on a user it no longer links; the state row goes last, so a failure is retried."""
        uuid = state.booking_user_uuid
        unlocked = 0
        try:
            await self.booking_db.set_club_windows(
                user_id=state.user_id,
                unpaid_from=None,
                freeze_start=None,
                freeze_end=None,
            )
            if state.locked_by_us:
                await self.booking_db.set_locked_by_club(user_id=state.user_id, value=False)
                unlocked = 1
            for row in await self.state_db.open_booking_states(booking_user_uuid=uuid):
                await self.state_db.close_booking_state(
                    booking_uid=row.booking_uid,
                    booking_user_uuid=uuid,
                    reason=UNLINKED_REASON,
                    now=now,
                )
            await self.state_db.delete_user(booking_user_uuid=uuid)
            log_action("cleanup_unlinked", booking_user_uuid=uuid)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Cleanup of unlinked booking user {uuid} stopped: {type(error).__name__}")  # noqa: TRY400
        return unlocked

    # Alerts: one per episode.

    async def _alert_once(
        self,
        *,
        mode: WorkMode,
        kind: AlertKind,
        episode_key: str,
        ttl_seconds: int = ALERT_EPISODE_TTL_SECONDS,
        **details: str,
    ) -> bool:
        """Send the alert to the admins unless this episode has had one; a failed delivery is retried next tick.

        Returns True when the admins have been told (now or earlier in the episode).
        """
        if mode == "dry":
            logger.info(f"Club access dry run: alert {kind}")
            return True
        key = f"{ALERT_KEY_PREFIX}{episode_key}"
        try:
            if await self.cache.get(key) is not None:
                return True
            text = admin_alert(kind=kind, **details)
            delivered = False
            for chat_id in self.settings.admin_chat_ids:
                outcome = await self.notification_controller.send_to_chat(chat_id=chat_id, text=text)
                delivered = delivered or outcome == "delivered"
            if not delivered:
                logger.warning(f"Club access alert {kind} was not delivered, it is retried on the next tick")
                return False
            await self.cache.set(key, "1", ttl_seconds=ttl_seconds)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Club access alert {kind} failed: {type(error).__name__}")  # noqa: TRY400
            return False
        return True

    async def _reset_episode(self, *, mode: WorkMode, episode_key: str) -> None:
        if mode == "dry":
            return
        await self.cache.delete(f"{ALERT_KEY_PREFIX}{episode_key}")

    # Applying: transfers. Every step is restartable: the state row is written before the call it guards
    # (an attempt), or the mark comes after the action it records (a message), and the booking system decides
    # what an attempt did.

    async def _safely(
        self,
        *,
        action: Awaitable[int],
        booking_uid: str | None = None,
        booking_user_uuid: str | None = None,
    ) -> int:
        """Run one item; whatever goes wrong with it is logged and the tick goes on with the next item."""
        try:
            return await action
        except Exception as error:  # noqa: BLE001
            ids = {"booking_uid": booking_uid, "booking_user_uuid": booking_user_uuid}
            logger.error(  # noqa: TRY400
                f"Club access item failed: {type(error).__name__}",
                **{name: value for name, value in ids.items() if value is not None},
            )
            return 0

    async def _booking_alert(
        self,
        *,
        mode: WorkMode,
        kind: AlertKind,
        booking_uid: str,
        user_uuid: str,
        start: datetime | None = None,
        reason: str | None = None,
    ) -> None:
        """Episodic alert of a booking; the durable alerts of a row are sent by `ClubAlertDelivery`."""
        details = {"booking_uid": booking_uid, "booking_user_uuid": user_uuid}
        if start is not None:
            details["start"] = start.isoformat()
        if reason is not None:
            details["reason"] = reason
        await self._alert_once(mode=mode, kind=kind, episode_key=f"{kind}:{booking_uid}", **details)

    async def _close_booking_row(
        self,
        *,
        booking_uid: str,
        user_uuid: str,
        reason: str,
        now: datetime,
        detail: str | None = None,
    ) -> bool:
        """Close the row; False (nothing closed) when the closing owes the keep notice but a hand-over is unfinished.

        The one place every closing with a keep notice goes through: while an attempt is open or a reassigned
        transfer is not completed, recovery settles it first and the row is closed on a later tick.
        """
        if reason in KEEP_NOTICE_REASONS and (
            await self.state_db.open_transfer_for_booking(booking_uid=booking_uid) is not None
            or await self.state_db.unfinished_transfers_for_booking(booking_uid=booking_uid)
        ):
            return False
        await self.transfer_completer.close_booking_row(
            booking_uid=booking_uid,
            user_uuid=user_uuid,
            reason=reason,
            now=now,
            detail=detail,
        )
        return True

    async def _send_to_user(self, *, user: ClubUserDTO, text: str, booking_uid: str | None = None) -> ChatSendOutcome:
        try:
            return await self.notification_controller.send_to_chat(chat_id=user.telegram_chat_id, text=text)
        except Exception as error:  # noqa: BLE001
            ids = {"booking_uid": booking_uid, "booking_user_uuid": user.uuid}
            logger.warning(
                f"Message to a psychologist failed: {type(error).__name__}",
                **{name: value for name, value in ids.items() if value is not None},
            )
            return "failed"

    async def complete_transfer(self, *, attempt_key: str) -> bool:
        return await self.transfer_completer.complete_transfer(attempt_key=attempt_key)

    async def _warn_and_transfer(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        plan: ClubPlan,
        windows_incomplete: bool,
    ) -> dict[str, int]:
        """Step 7, transfers on: closures, then first decisions, then attempts (only if the windows are complete)."""
        counts = {"club_warned": 0, "club_transferred": 0}
        decisions = [note for note in plan.transfer_notes if note.kind in ("warn", "keep")]
        if not await self._apply_closures(mode=mode, now=now, plan=plan):
            return counts
        if decisions:
            if not await self._keep_lock():
                return counts
            for note in decisions:
                counts["club_warned"] += await self._safely(
                    booking_uid=note.booking.uid,
                    action=self._first_message(mode=mode, now=now, note=note),
                )
        if not await self._transfers_within_limit(mode=mode, plan=plan):
            return counts
        if not plan.transfers:
            return counts
        if windows_incomplete:
            logger.warning("Club windows are incomplete, no new transfer attempts this tick")
            return counts
        counts["club_transferred"] += await self._run_attempts(mode=mode, notes=plan.transfers)
        return counts

    async def _apply_closures(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> bool:
        """Close the promises that were kept or missed and the rows whose booking is gone; False: the lock is lost."""
        closures = [note for note in plan.transfer_notes if note.kind in ("paid", "late")]
        if not closures and not plan.gone_rows:
            return True
        if not await self._keep_lock():
            return False
        for note in closures:
            await self._safely(
                booking_uid=note.booking.uid,
                action=self._close_promised(mode=mode, now=now, note=note),
            )
        for row in plan.gone_rows:
            await self._safely(
                booking_uid=row.booking_uid,
                booking_user_uuid=row.booking_user_uuid,
                action=self._close_gone(mode=mode, now=now, row=row),
            )
        return True

    async def _close_while_paused(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> dict[str, int]:
        """Transfers are on but paused by a configuration error: no decision and no attempt, the closures still run."""
        await self._apply_closures(mode=mode, now=now, plan=plan)
        return {"club_warned": 0, "club_transferred": 0}

    async def _close_gone(self, *, mode: WorkMode, now: datetime, row: ClubBookingStateDTO) -> int:
        """Close, silently and for good, an open row whose consultation is over, cancelled or with someone else.

        A hand-over of the booking that is not finished yet keeps the row: recovery closes it as `transferred`.
        """
        uid = row.booking_uid
        if mode == "dry":
            logger.info(f"Club access dry run: close_booking_state {BOOKING_GONE_REASON} of booking {uid}")
            return 0
        if await self.state_db.open_transfer_for_booking(booking_uid=uid) is not None:
            return 0
        if await self.state_db.unfinished_transfers_for_booking(booking_uid=uid):
            return 0
        await self._close_booking_row(
            booking_uid=uid,
            user_uuid=row.booking_user_uuid,
            reason=BOOKING_GONE_REASON,
            now=now,
        )
        return 0

    async def _transfers_within_limit(self, *, mode: WorkMode, plan: ClubPlan) -> bool:
        """Breaker for hand-overs: more due attempts than the change limit pause all of them for this tick."""
        limit = self.settings.club_access_max_changes_per_tick
        if plan.due_total <= limit:
            await self._reset_episode(mode=mode, episode_key=TRANSFER_LIMIT_EPISODE)
            return True
        if mode == "dry":
            logger.info(f"Club access dry run: would_pause_transfers, {plan.due_total} due, limit {limit}")
            return False
        logger.warning(f"Club access transfers paused: {plan.due_total} due hand-overs exceed the limit {limit}")
        await self._alert_once(
            mode=mode,
            kind="transfer_limit_exceeded",
            episode_key=TRANSFER_LIMIT_EPISODE,
            count=str(plan.due_total),
            limit=str(limit),
        )
        return False

    async def _run_attempts(self, *, mode: WorkMode, notes: list[PlannedTransfer]) -> int:
        transferred = 0
        for note in notes:
            if not await self._keep_lock():
                return transferred
            transferred += await self._safely(
                booking_uid=note.booking.uid,
                action=self._attempt(mode=mode, note=note),
            )
        return transferred

    async def _close_promised(self, *, mode: WorkMode, now: datetime, note: PlannedTransfer) -> int:
        """Close a promised transfer that became paid (no message) or missed its deadline (an alert is owed)."""
        booking, user = note.booking, note.user
        reason = "paid" if note.kind == "paid" else "deadline_missed"
        if mode == "dry":
            logger.info(f"Club access dry run: close_booking_state {reason} of booking {booking.uid} for {user.uuid}")
            return 0
        if await self.state_db.open_transfer_for_booking(booking_uid=booking.uid) is not None:
            return 0
        detail = note.reason if reason == "deadline_missed" else None
        await self._close_booking_row(
            booking_uid=booking.uid,
            user_uuid=user.uuid,
            reason=reason,
            now=now,
            detail=detail,
        )
        return 0

    def _first_text(self, *, note: PlannedTransfer) -> str:
        booking, user = note.booking, note.user
        host_url = self.settings.booking_host_url
        if note.kind == "keep":
            return keep_notice(
                booking=booking,
                reason=note.reason or "unpaid",
                time_zone=user.time_zone,
                booking_host_url=host_url,
            )
        deadline = note.transfer_not_before
        if deadline is None:
            msg = "a warning needs transfer_not_before"
            raise ValueError(msg)
        if note.reason == "freeze":
            return warn_transfer_freeze(
                booking=booking,
                leave_before=deadline,
                time_zone=user.time_zone,
                booking_host_url=host_url,
            )
        return warn_transfer_unpaid(
            booking=booking,
            pay_before=deadline,
            time_zone=user.time_zone,
            booking_host_url=host_url,
        )

    async def _first_message(self, *, mode: WorkMode, now: datetime, note: PlannedTransfer) -> int:
        """Tell the psychologist what will happen, then store the decision; returns 1 for a stored warning.

        The hour to pay is counted from the moment the message goes out: the clock is read again right before the
        first attempt to send, the decision is made again at that moment, and the time in the text and
        `first_message_at` come from it. `now` (the start of the tick) only chooses what is planned.
        The alerts the decision owes (keep, undelivered) are sent by the delivery pass of the tick.
        """
        booking, user = note.booking, note.user
        if mode == "dry":
            logger.info(f"Club access dry run: {note.kind} booking {booking.uid} for {user.uuid}")
            return int(note.kind == "warn")
        sent_at = max(self.clock(), now)
        decided = self._first_decision(
            now=sent_at,
            timings=self._timings(),
            user=user,
            booking=booking,
            reason=note.reason or "unpaid",
            reopen=note.reopen,
        )
        if decided is None:
            logger.info("The warning is not due on the fresh clock, it waits", booking_uid=booking.uid)
            return 0
        if decided.kind != note.kind:
            logger.info(
                f"The first decision changed from {note.kind} to {decided.kind} on the fresh clock",
                booking_uid=booking.uid,
            )
        note = decided
        text = self._first_text(note=note)
        outcome = await self._send_to_user(user=user, text=text, booking_uid=booking.uid)
        state = ClubBookingStateDTO(
            booking_uid=booking.uid,
            booking_user_uuid=user.uuid.lower(),
            decision="transfer" if note.kind == "warn" else "keep",
            transfer_not_before=note.transfer_not_before,
            first_message_at=sent_at,
            message_delivered=outcome == "delivered",
        )
        if note.reopen:
            stored = await self.state_db.reopen_booking_state(state=state, reasons=REOPEN_REASONS)
        else:
            stored = await self.state_db.insert_booking_state(state=state)
        if not stored:
            return 0
        log_action(
            "warning_sent" if note.kind == "warn" else "keep_notice_sent",
            booking_user_uuid=user.uuid,
            booking_uid=booking.uid,
            outcome=outcome,
        )
        return int(note.kind == "warn")

    async def _attempt(self, *, mode: WorkMode, note: PlannedTransfer) -> int:
        """Hand one booking over: check the deadline on a fresh clock, point-check the club, store the intent, call.

        Returns 1 for a hand-over brought to its end (in dry mode: one that would be started).
        """
        booking, user = note.booking, note.user
        if mode == "dry":
            logger.info(f"Club access dry run: start_transfer_attempt of booking {booking.uid} from {user.uuid}")
            return 1
        if booking.uid in self._recovered:
            logger.info(
                "Recovery handled an attempt of this booking, the next one waits for the next tick",
                booking_uid=booking.uid,
            )
            return 0
        if await self.state_db.open_transfer_for_booking(booking_uid=booking.uid) is not None:
            return 0
        # The tick may have run for a while since `now` was taken: the deadline is judged on the clock of this moment.
        fresh = self.clock()
        if not await self._still_in_window(now=fresh, note=note):
            return 0
        if not await self._still_unpaid(note=note):
            return 0
        version = booking.assignment_version
        if version is None:
            return 0
        transfer = ClubTransferDTO(
            attempt_key=f"{booking.uid}:{self.uuid_factory()}",
            booking_uid=booking.uid,
            from_user_uuid=user.uuid,
            expected_version=version,
            status="open",
            created_at=fresh,
        )
        try:
            await self.state_db.insert_transfer(transfer=transfer)
        except ClubTransferConflictError:
            logger.info("Another transfer attempt is in flight, nothing is sent", booking_uid=booking.uid)
            return 0
        log_action("transfer_attempt_started", booking_user_uuid=user.uuid, booking_uid=booking.uid)
        try:
            outcome = await self.reassign_client.reassign(
                booking_uid=booking.uid,
                expected_host_uuid=user.uuid,
                expected_start=booking.start_time,
                expected_version=version,
                attempt_key=transfer.attempt_key,
            )
        except BookingReassignError as error:
            # The attempt's fate is unknown: it stays open and recovery asks for its result.
            logger.warning(
                f"Transfer attempt got no answer: {type(error).__name__}",
                booking_uid=booking.uid,
                booking_user_uuid=user.uuid,
            )
            return 0
        if outcome.outcome == "in_progress":
            return 0
        return await self._settle(now=fresh, transfer=transfer, outcome=outcome, command=True, start=booking.start_time)

    async def _still_in_window(self, *, now: datetime, note: PlannedTransfer) -> bool:
        """Tell whether the attempt may start on the fresh clock; past the deadline the row is closed instead."""
        if note.transfer_not_before is None:
            return True
        due = transfer_due(
            start=note.booking.start_time,
            now=now,
            transfer_not_before=note.transfer_not_before,
            timings=self._timings(),
        )
        if due == "late":
            logger.warning("The deadline passed during the tick, the booking stays", booking_uid=note.booking.uid)
            await self._close_booking_row(
                booking_uid=note.booking.uid,
                user_uuid=note.user.uuid,
                reason="deadline_missed",
                now=now,
                detail=note.reason,
            )
        return due == "due"

    async def _still_unpaid(self, *, note: PlannedTransfer) -> bool:
        """Point-check the club just before an attempt; anything but "still unpaid" skips this booking this tick."""
        booking, user = note.booking, note.user
        try:
            access = await self._point_check_of(booking_user_uuid=user.uuid)
        except ClubAccessError as error:
            logger.warning(
                f"Club point check before a transfer failed: {type(error).__name__}",
                booking_uid=booking.uid,
                booking_user_uuid=user.uuid,
            )
            return False
        if access is None:
            logger.info(
                "Club no longer links the psychologist, the transfer waits for cleanup",
                booking_uid=booking.uid,
            )
            return False
        if unpaid_reason(start=booking.start_time, access=_normalised(access)) is None:
            # The snapshot of this tick said unpaid: the two answers of the club disagree. The row is closed as
            # paid only by planning, when the snapshot itself stops showing the booking as unpaid.
            logger.warning(
                "Club point check says paid while the snapshot says unpaid, the booking is skipped this tick",
                booking_uid=booking.uid,
                booking_user_uuid=user.uuid,
            )
            return False
        return True

    async def _settle(
        self,
        *,
        now: datetime,
        transfer: ClubTransferDTO,
        outcome: ReassignOutcomeDTO,
        command: bool,
        start: datetime | None = None,
    ) -> int:
        """Record a final outcome of an attempt and act on it; returns 1 when a transfer was brought to its end."""
        status, reason = outcome.outcome, outcome.reason
        if status == "cancelled" and command:
            # A command is not cancelled by anyone; treat the unexpected answer as a changed booking.
            status, reason = "refused", "booking_changed"
        if status not in ("reassigned", "refused", "cancelled"):
            return 0
        recorded = await self.state_db.finish_transfer(
            attempt_key=transfer.attempt_key,
            status=status,
            reason=reason,
            to_user_uuid=outcome.to_user_uuid if status == "reassigned" else None,
            result_version=outcome.assignment_version if status == "reassigned" else None,
            now=now,
        )
        if not recorded:
            # Somebody else recorded it first: what is stored counts, not the answer in hand.
            stored = await self.state_db.transfer_by_key(attempt_key=transfer.attempt_key)
            if stored is None or stored.status == "open":
                logger.warning(
                    "Transfer outcome was not recorded and the row is not final",
                    booking_uid=transfer.booking_uid,
                )
                return 0
            status, reason = stored.status, stored.reason
        else:
            log_action(
                "transfer_attempt_outcome",
                booking_user_uuid=transfer.from_user_uuid,
                booking_uid=transfer.booking_uid,
                outcome=status,
                reason=reason,
            )
        return await self._after_final(now=now, transfer=transfer, status=status, reason=reason, start=start)

    async def _after_final(
        self,
        *,
        now: datetime,
        transfer: ClubTransferDTO,
        status: str,
        reason: str | None,
        start: datetime | None,
    ) -> int:
        uid, user_uuid = transfer.booking_uid, transfer.from_user_uuid
        if status == "reassigned":
            await self._close_booking_row(booking_uid=uid, user_uuid=user_uuid, reason="transferred", now=now)
            return int(await self.transfer_completer.complete_transfer(attempt_key=transfer.attempt_key))
        if status != "refused":
            return 0
        if reason == "no_candidate":
            await self._booking_alert(
                mode="live",
                kind="no_candidate",
                booking_uid=uid,
                user_uuid=user_uuid,
                start=start,
                reason=reason,
            )
            return 0
        # The alerts of these closings are owed by the row and sent by the delivery pass of the tick.
        if reason == "too_late":
            await self._close_booking_row(
                booking_uid=uid,
                user_uuid=user_uuid,
                reason="deadline_missed",
                now=now,
                detail="too_late",
            )
            return 0
        if reason in ("commercial", "not_permitted"):
            await self._close_booking_row(booking_uid=uid, user_uuid=user_uuid, reason=reason, now=now)
            return 0
        if reason is None:
            logger.error("Booking system ended the attempt on its own error, it is retried", booking_uid=uid)
        return 0

    # Recovery (step 3): attempts and hand-overs sent but not finished, and deferred reassignments.

    async def _recover_transfers(self, *, mode: WorkMode, now: datetime) -> dict[str, int]:
        """Bring unfinished transfers to an end: open attempts first, then reassigned rows, then deferred changes.

        Dry mode stops new decisions, never the finishing of operations already started: this runs as in live mode,
        and a dry tick that finishes something says so in one warning. With nothing in flight it reads and does
        nothing else. Each group is bounded per tick on its own, so rows that cannot finish never starve the open
        attempts. Inside a group the rows come in the order of their last look (never looked at first), and each
        row is marked as looked at before it is handled: a row that stays unfinished goes to the back of the line, so
        the rows behind a full batch of stuck ones are reached within a few ticks, also after a restart.
        """
        counts = {"club_transferred": 0}
        batch = self.settings.club_access_recovery_batch
        warned = False
        try:
            unfinished = await self.state_db.unfinished_transfers()
        except Exception as error:  # noqa: BLE001
            logger.error(f"Unfinished transfers were not read: {type(error).__name__}")  # noqa: TRY400
            unfinished = []
        attempts = [item for item in unfinished if item.status == "open"][:batch]
        # The starts of every unfinished row come from one query, so rows past their start cannot hide the others.
        reassigned = await self._upcoming_first(
            now=now,
            rows=[item for item in unfinished if item.status != "open"],
            batch=batch,
        )
        for transfer in (*attempts, *reassigned):
            if not await self._keep_lock():
                return counts
            warned = warned or self._warn_dry_recovery(mode=mode)
            await self._safely(
                booking_uid=transfer.booking_uid,
                action=self._touch(self.state_db.touch_transfer_check(attempt_key=transfer.attempt_key, now=now)),
            )
            counts["club_transferred"] += await self._safely(
                booking_uid=transfer.booking_uid,
                action=self._recover_one(now=now, transfer=transfer),
            )
            await self._safely(
                booking_uid=transfer.booking_uid,
                action=self._alert_if_unanswered(transfer=transfer),
            )
        try:
            pending = (await self.state_db.pending_reassigns())[:batch]
        except Exception as error:  # noqa: BLE001
            logger.error(f"Deferred reassignments were not read: {type(error).__name__}")  # noqa: TRY400
            return counts
        for row in pending:
            if not await self._keep_lock():
                return counts
            warned = warned or self._warn_dry_recovery(mode=mode)
            await self._safely(
                booking_uid=row.booking_uid,
                action=self._touch(self.state_db.touch_pending_reassign(booking_uid=row.booking_uid, now=now)),
            )
            counts["club_transferred"] += await self._safely(
                booking_uid=row.booking_uid,
                action=self._recover_pending(row=row),
            )
        return counts

    @staticmethod
    async def _touch(write: Awaitable[None]) -> int:
        """Await a last-looked-at write; a failure is logged by the caller's guard and never stops the item."""
        await write
        return 0

    @staticmethod
    def _warn_dry_recovery(*, mode: WorkMode) -> bool:
        """Log once per tick that dry mode finishes an operation that was already started; True once logged."""
        if mode != "dry":
            return False
        logger.warning("Club access dry run: finishing a hand-over or a deferred reassignment already in flight")
        return True

    async def _upcoming_first(
        self,
        *,
        now: datetime,
        rows: list[ClubTransferDTO],
        batch: int,
    ) -> list[ClubTransferDTO]:
        """Pick at most `batch` rows: those before their consultation first, a quarter of the batch kept for the rest.

        Rows past the start (waiting on an alert) cannot starve the upcoming ones, and stuck upcoming rows cannot
        shut the started ones out: while both kinds exist, at least a quarter of the batch (one row at the least)
        goes to the started ones. Each kind keeps the order of the recovery queue, so its own rows take turns.

        The transfer row holds no start, so the starts of all given rows come from one query; a booking that is
        missing or cannot be read counts as past, its row needs the give-up path anyway. Order inside each group
        stays as stored.
        """
        if not rows:
            return []
        try:
            starts = await self.booking_db.get_booking_starts(booking_uids=[row.booking_uid for row in rows])
        except Exception as error:  # noqa: BLE001
            logger.warning(f"Starts of the bookings of transfers were not read: {type(error).__name__}")
            starts = {}
        ahead: list[ClubTransferDTO] = []
        past: list[ClubTransferDTO] = []
        for row in rows:
            known = starts.get(row.booking_uid)
            started = known is None or now >= known[0]
            (past if started else ahead).append(row)
        if not ahead or not past:
            return [*ahead, *past][:batch]
        if batch < 2:
            # One slot cannot be shared: the two kinds take it in turn, a minute each.
            return ([*ahead, *past] if int(now.timestamp() // 60) % 2 == 0 else [*past, *ahead])[:1]
        reserved = min(len(past), max(1, batch // 4))
        chosen = [*ahead[: batch - reserved], *past[:reserved]]
        return [*chosen, *past[reserved:]][:batch]

    async def _recover_one(self, *, now: datetime, transfer: ClubTransferDTO) -> int:
        uid = transfer.booking_uid
        self._recovered.add(uid)
        if transfer.status == "reassigned":
            # A crash between recording the result and closing the row leaves the row open: close it idempotently.
            await self._close_booking_row(
                booking_uid=uid,
                user_uuid=transfer.from_user_uuid,
                reason="transferred",
                now=now,
            )
            return int(await self.transfer_completer.complete_transfer(attempt_key=transfer.attempt_key))
        try:
            outcome = await self.reassign_client.result(attempt_key=transfer.attempt_key)
        except BookingReassignError as error:
            logger.warning(f"Attempt result is not available: {type(error).__name__}", booking_uid=uid)
            return 0
        if outcome.final:
            return await self._settle(now=now, transfer=transfer, outcome=outcome, command=False)
        stale_after = timedelta(minutes=self.settings.club_access_attempt_stale_minutes)
        if outcome.outcome == "in_progress" and now - transfer.created_at <= stale_after:
            return 0
        # Unknown to the booking system, or running for too long: cancel it and act on the final answer.
        try:
            answer = await self.reassign_client.cancel(attempt_key=transfer.attempt_key)
        except BookingReassignError as error:
            logger.warning(f"Attempt was not cancelled: {type(error).__name__}", booking_uid=uid)
            return 0
        if not answer.final:
            logger.warning("Cancelling an attempt gave no final answer, it stays open", booking_uid=uid)
            return 0
        return await self._settle(now=now, transfer=transfer, outcome=answer, command=False)

    async def _alert_if_unanswered(self, *, transfer: ClubTransferDTO) -> int:
        """Tell the admins, once per attempt, that a hand-over is still unresolved past its deadline.

        Unresolved: the attempt is still open (the fork does not answer, or only with errors), or the fork said
        `reassigned` without naming the new psychologist. The attempt stays as it is and recovery goes on asking;
        the deadline is the one planning uses (`start - deadline`), judged on a fresh clock.
        """
        current = await self.state_db.transfer_by_key(attempt_key=transfer.attempt_key)
        if current is None or current.completed_at is not None:
            return 0
        no_target = current.status == "reassigned" and (current.to_user_uuid is None or current.result_version is None)
        if current.status != "open" and not no_target:
            return 0
        starts = await self.booking_db.get_booking_starts(booking_uids=[current.booking_uid])
        known = starts.get(current.booking_uid)
        if known is None:
            return 0
        start = known[0]
        if self.clock() < start - timedelta(hours=self.settings.club_access_transfer_deadline_hours):
            return 0
        await self._alert_once(
            mode="live",
            kind="transfer_incomplete",
            episode_key=f"transfer_incomplete:{current.attempt_key}:unanswered",
            ttl_seconds=ALERT_TTL_SECONDS,
            booking_uid=current.booking_uid,
            attempt_key=current.attempt_key,
            start=start.isoformat(),
        )
        return 0

    async def _recover_pending(self, *, row: PendingReassignDTO) -> int:
        """Handle a change of psychologist that was deferred because the club step was busy with the booking.

        The row is cleared only when the handling worked; when the Zoom step failed or a message was not delivered it
        stays for the next tick, and once the consultation has started it is cleared anyway, with a note in the log.
        """
        uid = row.booking_uid
        if await self.state_db.open_transfer_for_booking(booking_uid=uid) is not None:
            return 0
        booking = await self.booking_db.get_booking(uid)
        if booking is None:
            logger.warning("Booking of a deferred reassignment is gone", booking_uid=uid)
            await self.state_db.clear_pending_reassign(booking_uid=uid, processed_version=row.assignment_version)
            return 0
        version = booking.assignment_version
        if version is None:
            logger.error("Booking database has no assignment version, deferred reassignment is left", booking_uid=uid)
            return 0
        own = await self.state_db.transfer_by_result(booking_uid=uid, result_version=version)
        if own is not None:
            completed = int(await self.transfer_completer.complete_transfer(attempt_key=own.attempt_key))
            await self.state_db.clear_pending_reassign(booking_uid=uid, processed_version=version)
            return completed
        if self.clock() >= booking.start_time:
            # Zoom is not touched once the consultation has started, and nobody is alerted: a manual change is the
            # admins' own doing. The row is closed with a note in the log.
            logger.warning(
                "Consultation of a deferred manual reassignment has started, the row is closed",
                booking_uid=uid,
            )
        elif not await self.booking_controller.handle_reassigned_for_current(booking_uid=uid):
            logger.warning("Zoom step of a deferred reassignment failed, it is retried", booking_uid=uid)
            return 0
        await self.state_db.clear_pending_reassign(booking_uid=uid, processed_version=version)
        return 0

    async def _handle_switch_off(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> dict[str, int]:
        """Step 7, transfers off: close the promised transfers; open attempts are left to recovery.

        A row whose consultation is over, cancelled or with someone else is closed silently as `booking_gone`.

        Runs only when `club_access_transfers_enabled` itself is off, never for a mere configuration error.
        """
        cleaned = {row.booking_user_uuid for row in plan.cleanups}
        for key in sorted(plan.state_rows):
            if key in cleaned:
                continue
            try:
                rows = await self.state_db.open_booking_states(booking_user_uuid=plan.state_rows[key].booking_user_uuid)
                present = await self._present_bookings(now=now, plan=plan, key=key) if rows else None
            except Exception as error:  # noqa: BLE001
                logger.error(f"Open booking rows of {key} were not read: {type(error).__name__}")  # noqa: TRY400
                continue
            for row in rows:
                if present is not None and row.booking_uid not in present:
                    # Over, cancelled or with someone else: nothing to alert about, the row is just done.
                    await self._safely(
                        booking_uid=row.booking_uid,
                        booking_user_uuid=row.booking_user_uuid,
                        action=self._close_gone(mode=mode, now=now, row=row),
                    )
                    continue
                if row.decision != "transfer":
                    continue
                await self._safely(
                    booking_uid=row.booking_uid,
                    action=self._switch_off_one(mode=mode, now=now, row=row),
                )
        return {"club_warned": 0, "club_transferred": 0}

    async def _present_bookings(self, *, now: datetime, plan: ClubPlan, key: str) -> set[str] | None:
        """Uids of the psychologist's accepted consultations that are not over; None when the user is not read."""
        user = plan.users.get(key)
        if user is None:
            return None
        return {booking.uid for booking in await self._organizer_bookings(user=user, now=now)}

    async def _switch_off_one(self, *, mode: WorkMode, now: datetime, row: ClubBookingStateDTO) -> int:
        if mode == "dry":
            logger.info(f"Club access dry run: close_booking_state switch_off of booking {row.booking_uid}")
            return 0
        await self._close_booking_row(
            booking_uid=row.booking_uid,
            user_uuid=row.booking_user_uuid,
            reason="switch_off",
            now=now,
        )
        return 0

    async def _apply_unlocks(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> dict[str, int]:
        """Carry out the planned unlocks and state-only reconciliations; they do not count toward the limit."""
        counts = {"club_locked": 0, "club_unlocked": 0}
        for item in plan.unlocks:
            if not await self._keep_lock():
                return counts
            counts["club_unlocked"] += await self._safely(
                booking_user_uuid=item.user.uuid,
                action=self._unlock(mode=mode, now=now, item=item),
            )
        return counts

    async def _apply_locks(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> dict[str, int]:
        """Step 8: carry out the planned unlocks and locks (the tail of earlier locks is `_finish_locks`).

        Every lock is written to the state row before it is written to the booking user, so the bot never holds a
        lock it does not know it owns; the messages follow and are retried until they get through.
        """
        counts = await self._apply_unlocks(mode=mode, now=now, plan=plan)
        for item in plan.locks:
            if not await self._keep_lock():
                return counts
            counts["club_locked"] += await self._safely(
                booking_user_uuid=item.user.uuid,
                action=self._lock(mode=mode, item=item),
            )
        return counts

    async def _lock(self, *, mode: WorkMode, item: PlannedLock) -> int:
        """Lock one psychologist if the club and the bookings still agree; returns 1 for a lock written."""
        user = item.user
        if mode == "dry":
            logger.info(f"Club access dry run: would_lock booking user {user.uuid}")
            return 1
        access = await self._point_check(user=user)
        if access is None:
            return 0
        # The tick may have run for a while, and a consultation may have been booked or handed over since planning.
        fresh = self.clock()
        bookings = await self.booking_db.get_organizer_bookings(user_id=user.id, ends_after=fresh)
        if not may_lock(now=fresh, access=access, bookings=bookings):
            logger.info(f"Lock of booking user {user.uuid} is not allowed any more, it waits")
            return 0
        state = replace(
            item.state,
            locked_by_us=True,
            lock_pending=True,
            lock_notice=None,
            lock_notice_since=None,
            updated_at=fresh,
        )
        await self.state_db.upsert_user(state=state)
        await self.booking_db.set_locked_by_club(user_id=user.id, value=True)
        log_action("lock", booking_user_uuid=user.uuid)
        await self._confirm_lock(user=user, state=state, access=access, now=fresh)
        return 1

    async def _confirm_lock(
        self,
        *,
        user: ClubUserDTO,
        state: ClubUserStateDTO,
        access: ClubAccessDTO,
        now: datetime,
    ) -> None:
        """Record a lock that reached the booking user as ours for good, and owe the message about it."""
        reason = unpaid_reason(start=now, access=access) or "unpaid"
        confirmed = replace(
            state,
            lock_pending=False,
            lock_notice=f"lock_{reason}",
            lock_notice_since=now,
            updated_at=now,
        )
        await self.state_db.upsert_user(state=confirmed)
        await self._send_lock_notice(user=user, state=confirmed, now=now)

    async def _unlock(self, *, mode: WorkMode, now: datetime, item: PlannedLock) -> int:
        """Clear our lock reason; returns 1 for a lock cleared in the booking system (in dry: one that would be).

        The message is recorded as owed before the booking write, so a crash after that write still sends it.
        Nothing is said when the psychologist never learned of the lock, or when somebody else had cleared it.
        """
        user, state = item.user, item.state
        # An owed message of a lock that is already gone is the tail of a live decision: dry mode sends it.
        finishing = state.lock_notice == "unlock" and not item.booking_write
        if mode == "dry" and not finishing:
            logger.info(f"Club access dry run: would_unlock booking user {user.uuid}")
            return int(item.booking_write)
        owed = state.lock_notice == "unlock"
        announce = owed or (item.booking_write and state.lock_notice is None and not item.silent)
        if announce and not owed:
            state = replace(state, lock_notice="unlock", lock_notice_since=now, updated_at=now)
            await self.state_db.upsert_user(state=state)
        if item.booking_write:
            await self.booking_db.set_locked_by_club(user_id=user.id, value=False)
        action = "unlock" if item.booking_write else "reconcile_lock"
        state = replace(
            state,
            locked_by_us=False,
            lock_pending=False,
            lock_notice=state.lock_notice if announce else None,
            # The message is owed from the moment the lock was really cleared, not from an older intent.
            lock_notice_since=(now if item.booking_write else state.lock_notice_since) if announce else None,
            updated_at=now,
        )
        await self.state_db.upsert_user(state=state)
        log_action(action, booking_user_uuid=user.uuid)
        if announce:
            await self._send_lock_notice(user=user, state=state, now=now)
        return int(item.booking_write)

    async def _point_check(self, *, user: ClubUserDTO) -> ClubAccessDTO | None:
        """Ask the club about one psychologist; None when it cannot answer or does not link them."""
        try:
            access = await self._point_check_of(booking_user_uuid=user.uuid)
        except ClubAccessError as error:
            logger.warning(
                f"Club point check before a lock failed: {type(error).__name__}",
                booking_user_uuid=user.uuid,
            )
            return None
        if access is None:
            logger.info("Club does not link the psychologist, the lock waits for cleanup", booking_user_uuid=user.uuid)
            return None
        return _normalised(access)

    async def _finish_locks(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> None:
        """Confirm locks that were written but not recorded, and send the messages still owed (dry mode too).

        These are the tail of what an earlier tick started: they are not counted toward the limit and run
        whatever the locks switch says. An `unlock` message while the lock is still ours belongs to the unlock path,
        which resends it; if the psychologist is unpaid again the stale intent is dropped.
        """
        handled = {item.user.uuid.lower() for item in (*plan.locks, *plan.unlocks)}
        for key in sorted(plan.items):
            state = plan.state_rows.get(key)
            user = plan.users[key]
            if key in handled or state is None:
                continue
            if state.locked_by_us and state.lock_pending and not user.locked_by_club:
                continue  # started, never written to the booking user: nothing to confirm, nothing to announce
            confirm = state.locked_by_us and state.lock_pending
            stale_intent = state.locked_by_us and state.lock_notice == "unlock" and user.locked_by_club
            if stale_intent and unpaid_now(now=now, access=plan.items[key]) is False:
                continue
            if not confirm and state.lock_notice is None:
                continue
            if not await self._keep_lock():
                return
            await self._safely(
                booking_user_uuid=user.uuid,
                action=self._finish_lock(mode=mode, now=now, user=user, state=state, access=plan.items[key]),
            )

    async def _finish_lock(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        user: ClubUserDTO,
        state: ClubUserStateDTO,
        access: ClubAccessDTO,
    ) -> int:
        if state.locked_by_us and state.lock_pending and user.locked_by_club:
            await self._confirm_lock(user=user, state=state, access=access, now=now)
            return 0
        if state.locked_by_us and state.lock_notice == "unlock" and user.locked_by_club:
            # Unpaid again before the unlock went through: nobody was unlocked, so nobody is told.
            await self.state_db.upsert_user(
                state=replace(state, lock_notice=None, lock_notice_since=None, updated_at=now),
            )
            return 0
        if state.locked_by_us and state.lock_notice == "unlock":
            # The unlock did happen (the booking user is clear) but its state write did not: complete it now; the
            # message is owed from this moment.
            state = replace(state, locked_by_us=False, lock_pending=False, lock_notice_since=now, updated_at=now)
            await self.state_db.upsert_user(state=state)
        if state.lock_notice_since is not None and now - state.lock_notice_since > LOCK_NOTICE_GIVE_UP:
            await self._give_up_lock_notice(mode=mode, now=now, user=user, state=state)
            return 0
        await self._send_lock_notice(user=user, state=state, now=now)
        return 0

    async def _send_lock_notice(self, *, user: ClubUserDTO, state: ClubUserStateDTO, now: datetime) -> None:
        """Send the owed message; delivered or no chat ends it, a failure leaves it owed for the next tick."""
        texts = {
            "lock_unpaid": locked_notice(reason="unpaid"),
            "lock_freeze": locked_notice(reason="freeze"),
            "unlock": unlocked_notice(),
        }
        text = texts.get(state.lock_notice or "")
        if text is None:
            return
        outcome = await self._send_to_user(user=user, text=text)
        if outcome == "failed":
            return
        await self.state_db.upsert_user(
            state=replace(state, lock_notice=None, lock_notice_since=None, updated_at=now),
        )

    async def _give_up_lock_notice(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        user: ClubUserDTO,
        state: ClubUserStateDTO,
    ) -> None:
        """Tell the admins once about a message that did not get through for a day, and stop trying."""
        since = state.lock_notice_since.isoformat() if state.lock_notice_since else ""
        told = await self._alert_once(
            mode=mode,
            kind="notice_undelivered",
            episode_key=f"lock_notice:{user.uuid.lower()}:{since}",
            booking_user_uuid=user.uuid,
        )
        if mode == "dry" or not told:
            return
        await self.state_db.upsert_user(
            state=replace(state, lock_notice=None, lock_notice_since=None, updated_at=now),
        )
