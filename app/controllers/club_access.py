"""The club access step: one minute tick that brings booking users in line with the club's subscription data.

The tick reads a snapshot from the club, writes the club windows (unpaid-from, freeze start and end) onto booking
users, cleans up users the club no longer links, enforces a per-tick change limit and supports a dry run.
Planning only reads; applying writes; the change limit sits between them, so a tick over the limit writes nothing.
Warnings, transfers and locks plug in through the private seams below (their bodies belong to later tasks): each
has a pure planning seam called inside `_plan`, so its changes count toward the limit, and an applying seam that
only carries out what the plan holds.

The bot sets and clears only the club lock reason (`set_locked_by_club`); it never writes `locked` or `lockedByAdmin`.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal

import structlog

from app.controllers.club_access_messages import AlertKind, admin_alert
from app.dtos import ClubAccessDTO, ClubSnapshotDTO, ClubUserDTO, ClubUserStateDTO
from app.interfaces import (
    IBookingDatabaseAdapter,
    ICacheController,
    IClubAccessClient,
    IClubAccessController,
    IClubAccessStateDb,
    INotificationController,
)
from app.interfaces.club_access import ClubAccessError
from app.settings import Settings


logger = structlog.get_logger(__name__)

CLUB_RESULT_KEYS = ("club_windows", "club_warned", "club_transferred", "club_locked", "club_unlocked")

LOCK_KEY = "club:access_step"
LOCK_TTL_SECONDS = 120
LAST_FRESH_SNAPSHOT_KEY = "club:last_fresh_snapshot"
FIRST_RUN_KEY = "club:first_run"
ALERT_KEY_PREFIX = "club:alert:"
# One alert per episode; the key is also reset explicitly when the episode ends, the TTL only bounds a lost reset.
ALERT_EPISODE_TTL_SECONDS = 24 * 60 * 60
STALE_EPISODE = "stale_snapshot"
LIMIT_EPISODE = "limit_exceeded"
UNLINKED_REASON = "unlinked"

Mode = Literal["off", "dry", "live"]
# The modes a tick that works has: `off` never gets past the first line of `run`.
WorkMode = Literal["dry", "live"]


# Tasks 8 and 10 replace these with the dataclasses of what they plan.
PlannedTransfer = Any
PlannedLock = Any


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
    `transfers` and `locks` are filled by the planning seams of tasks 8 and 10 and are counted.
    """

    items: dict[str, ClubAccessDTO] = field(default_factory=dict)
    users: dict[str, ClubUserDTO] = field(default_factory=dict)
    state_rows: dict[str, ClubUserStateDTO] = field(default_factory=dict)
    new_state_rows: list[ClubUserStateDTO] = field(default_factory=list)
    window_writes: list[WindowWrite] = field(default_factory=list)
    cleanups: list[ClubUserStateDTO] = field(default_factory=list)
    transfers: list[PlannedTransfer] = field(default_factory=list)
    locks: list[PlannedLock] = field(default_factory=list)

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


def _seconds(delta: timedelta) -> str:
    return str(int(delta.total_seconds()))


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
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.club_client = club_client
        self.booking_db = booking_db
        self.state_db = state_db
        self.notification_controller = notification_controller
        self.cache = cache
        self.settings = settings
        self.monotonic = monotonic
        self._lock_token: str | None = None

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
        if self.settings.club_access_windows_enabled:
            return True
        if mode == "live":
            logger.error(
                "Club access configuration error: transfers are enabled while windows are not, transfers stay off",
            )
        return False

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
        transfers_enabled = self._transfers_enabled(mode=mode)
        snapshot = await self._read_snapshot(mode=mode, now=now)
        # Commands already sent must be brought to an end even when the club is silent.
        self._add(counts, await self._recover_transfers(mode=mode, now=now))
        if snapshot is None:
            return

        plan = await self._plan(mode=mode, now=now, snapshot=snapshot, transfers_enabled=transfers_enabled)
        limit = self.settings.club_access_max_changes_per_tick
        if plan.change_count > limit:
            await self._alert_once(
                mode=mode,
                kind="limit_exceeded",
                episode_key=LIMIT_EPISODE,
                count=str(plan.change_count),
                limit=str(limit),
            )
            return
        await self._reset_episode(mode=mode, episode_key=LIMIT_EPISODE)
        if not await self._keep_lock():
            return

        failed_rows = await self._create_state_rows(mode=mode, plan=plan)
        written, windows_incomplete = await self._write_windows(mode=mode, plan=plan, skip=failed_rows)
        counts["club_windows"] += written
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
        if not transfers_enabled:
            self._add(counts, await self._handle_switch_off(mode=mode, now=now, plan=plan))
        if self.settings.club_access_locks_enabled:
            self._add(counts, await self._apply_locks(mode=mode, now=now, plan=plan))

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
        skew = timedelta(seconds=self.settings.club_access_max_clock_skew_seconds)
        if snapshot.generated_at - now > skew:
            logger.warning("Club access snapshot comes from the future, it is not trusted")
            await self._on_club_unavailable(mode=mode, now=now, threshold=threshold)
            return None
        age = now - snapshot.generated_at
        if age > threshold:
            logger.warning(f"Club access snapshot is stale: generated {_seconds(age)} seconds ago")
            await self._alert_once(
                mode=mode,
                kind="stale_snapshot",
                episode_key=STALE_EPISODE,
                age_seconds=_seconds(age),
            )
            return None
        if mode == "live":
            await self.cache.set(LAST_FRESH_SNAPSHOT_KEY, now.isoformat())
            await self._reset_episode(mode=mode, episode_key=STALE_EPISODE)
        return snapshot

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
        window_writes: list[WindowWrite] = []
        if self.settings.club_access_windows_enabled:
            window_writes = [
                WindowWrite(user=users[key], access=access)
                for key, access in items.items()
                if _windows_differ(user=users[key], access=access)
            ]
        transfers: list[PlannedTransfer] = []
        if transfers_enabled:
            transfers = await self._plan_transfers(
                mode=mode,
                now=now,
                items=items,
                users=users,
                state_rows=all_rows,
            )
        locks: list[PlannedLock] = []
        if self.settings.club_access_locks_enabled:
            locks = await self._plan_locks(mode=mode, now=now, items=items, users=users, state_rows=all_rows)
        return ClubPlan(
            items=items,
            users=users,
            state_rows=all_rows,
            new_state_rows=new_rows,
            window_writes=window_writes,
            cleanups=cleanups,
            transfers=transfers,
            locks=locks,
        )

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
                access = await self.club_client.check(booking_user_uuid=row.booking_user_uuid)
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

    async def _plan_transfers(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        items: dict[str, ClubAccessDTO],
        users: dict[str, ClubUserDTO],
        state_rows: dict[str, ClubUserStateDTO],
    ) -> list[PlannedTransfer]:
        """Transfers this tick may start (task 8), called only when transfers are on.

        An upper bound: whether new attempts start depends on `windows_incomplete`, known only after applying.
        """
        del mode, now, items, users, state_rows
        return []

    async def _plan_locks(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        items: dict[str, ClubAccessDTO],
        users: dict[str, ClubUserDTO],
        state_rows: dict[str, ClubUserStateDTO],
    ) -> list[PlannedLock]:
        """Locks to set and clear this tick (task 10), called only when locks are on."""
        del mode, now, items, users, state_rows
        return []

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

    async def _write_windows(self, *, mode: WorkMode, plan: ClubPlan, skip: set[str]) -> tuple[int, bool]:
        written = 0
        incomplete = False
        for write in plan.window_writes:
            uuid = write.user.uuid
            if uuid.lower() in skip:
                continue
            if mode == "dry":
                logger.info(f"Club access dry run: write_windows for booking user {uuid}")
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
        except Exception as error:  # noqa: BLE001
            logger.error(f"Cleanup of unlinked booking user {uuid} stopped: {type(error).__name__}")  # noqa: TRY400
        return unlocked

    # Alerts: one per episode.

    async def _alert_once(self, *, mode: WorkMode, kind: AlertKind, episode_key: str, **details: str) -> None:
        """Send the alert to the admins unless this episode has had one; a failed delivery is retried next tick."""
        if mode == "dry":
            logger.info(f"Club access dry run: alert {kind}")
            return
        key = f"{ALERT_KEY_PREFIX}{episode_key}"
        try:
            if await self.cache.get(key) is not None:
                return
            text = admin_alert(kind=kind, **details)
            delivered = False
            for chat_id in self.settings.admin_chat_ids:
                outcome = await self.notification_controller.send_to_chat(chat_id=chat_id, text=text)
                delivered = delivered or outcome == "delivered"
            if not delivered:
                logger.warning(f"Club access alert {kind} was not delivered, it is retried on the next tick")
                return
            await self.cache.set(key, "1", ttl_seconds=ALERT_EPISODE_TTL_SECONDS)
        except Exception as error:  # noqa: BLE001
            logger.error(f"Club access alert {kind} failed: {type(error).__name__}")  # noqa: TRY400

    async def _reset_episode(self, *, mode: WorkMode, episode_key: str) -> None:
        if mode == "dry":
            return
        await self.cache.delete(f"{ALERT_KEY_PREFIX}{episode_key}")

    # Seams of applying: bodies of later tasks. They carry out what `plan` holds, nothing they plan themselves.

    async def _recover_transfers(self, *, mode: WorkMode, now: datetime) -> dict[str, int]:
        """Step 3: bring sent but unfinished transfers to an end (task 8). In `dry` it only logs what it would do."""
        del mode, now
        return {"club_transferred": 0}

    async def _warn_and_transfer(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        plan: ClubPlan,
        windows_incomplete: bool,
    ) -> dict[str, int]:
        """Step 7, transfers on: apply `plan.transfers` (task 8); new attempts only if windows are not incomplete."""
        del mode, now, plan, windows_incomplete
        return {"club_warned": 0, "club_transferred": 0}

    async def _handle_switch_off(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> dict[str, int]:
        """Step 7, transfers off: deal with promised transfers (task 8); no new warnings or attempts."""
        del mode, now, plan
        return {"club_warned": 0, "club_transferred": 0}

    async def _apply_locks(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> dict[str, int]:
        """Step 8: apply `plan.locks`, setting and clearing the club lock reason (task 10)."""
        del mode, now, plan
        return {"club_locked": 0, "club_unlocked": 0}
