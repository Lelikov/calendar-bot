"""The club access step: one minute tick that brings booking users in line with the club's subscription data.

The tick reads a snapshot from the club, writes the club windows (unpaid-from, freeze start and end) onto booking
users, cleans up users the club no longer links, enforces a per-tick change limit and supports a dry run.
Planning only reads; applying writes; the change limit sits between them, so a tick over the limit writes nothing.
Warnings, transfers and locks plug in through the private seams below (their bodies belong to later tasks).

The bot sets and clears only the club lock reason (`set_locked_by_club`); it never writes `locked` or `lockedByAdmin`.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

import structlog

from app.controllers.club_access_messages import admin_alert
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


@dataclass(frozen=True, slots=True)
class WindowWrite:
    user: ClubUserDTO
    access: ClubAccessDTO


@dataclass(frozen=True, slots=True)
class ClubPlan:
    """What one tick intends to change, decided before anything is written.

    `items` are the club's answers for users that exist in booking (the service user excluded), `users` the
    booking users by lower-case uuid. Later tasks add their planned changes to `extra_changes`, or their own lists
    with a share in `change_count`, so the limit sees every change of the tick.
    """

    items: list[ClubAccessDTO] = field(default_factory=list)
    users: dict[str, ClubUserDTO] = field(default_factory=dict)
    window_writes: list[WindowWrite] = field(default_factory=list)
    cleanups: list[ClubUserStateDTO] = field(default_factory=list)
    extra_changes: int = 0

    @property
    def change_count(self) -> int:
        return len(self.window_writes) + len(self.cleanups) + self.extra_changes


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
    ) -> None:
        self.club_client = club_client
        self.booking_db = booking_db
        self.state_db = state_db
        self.notification_controller = notification_controller
        self.cache = cache
        self.settings = settings

    async def run(self, *, now: datetime) -> dict[str, int]:
        counts = dict.fromkeys(CLUB_RESULT_KEYS, 0)
        mode = self._mode()
        if mode == "off":
            return counts
        token = await self._acquire_lock()
        if token is None:
            return counts
        try:
            await self._tick(mode=mode, now=now, counts=counts)
        except Exception as error:  # noqa: BLE001
            # The class name only: the message of a database error may carry the parameters of the query.
            logger.error(f"Club access step failed: {type(error).__name__}")  # noqa: TRY400
        finally:
            await self._release_lock(token)
        return counts

    def _mode(self) -> Mode:
        if not self.settings.club_access_enabled:
            return "off"
        if self.settings.club_access_dry_run:
            return "dry"
        return "live"

    def _transfers_enabled(self) -> bool:
        if not self.settings.club_access_transfers_enabled:
            return False
        if self.settings.club_access_windows_enabled:
            return True
        logger.error("Club access configuration error: transfers are enabled while windows are not, transfers stay off")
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

    async def _tick(self, *, mode: WorkMode, now: datetime, counts: dict[str, int]) -> None:
        transfers_enabled = self._transfers_enabled()
        snapshot = await self._read_snapshot(mode=mode, now=now)
        # Commands already sent must be brought to an end even when the club is silent.
        self._add(counts, await self._recover_transfers(mode=mode, now=now))
        if snapshot is None:
            return

        plan = await self._plan(snapshot=snapshot)
        if plan.change_count > self.settings.club_access_max_changes_per_tick:
            await self._alert_once(
                kind="limit_exceeded",
                episode_key=LIMIT_EPISODE,
                count=str(plan.change_count),
                limit=str(self.settings.club_access_max_changes_per_tick),
            )
            return
        await self._reset_episode(episode_key=LIMIT_EPISODE)

        written, windows_incomplete = await self._write_windows(mode=mode, plan=plan)
        counts["club_windows"] += written
        await self._cleanup(mode=mode, now=now, plan=plan)

        if transfers_enabled:
            self._add(
                counts,
                await self._warn_and_transfer(
                    mode=mode,
                    now=now,
                    items=plan.items,
                    users=plan.users,
                    windows_incomplete=windows_incomplete,
                ),
            )
        if not transfers_enabled:
            self._add(counts, await self._handle_switch_off(mode=mode, now=now, items=plan.items, users=plan.users))
        if self.settings.club_access_locks_enabled:
            self._add(counts, await self._apply_locks(mode=mode, now=now, items=plan.items, users=plan.users))

    @staticmethod
    def _add(counts: dict[str, int], more: dict[str, int]) -> None:
        for key, value in more.items():
            counts[key] = counts.get(key, 0) + value

    # Step 2: the snapshot.

    async def _read_snapshot(self, *, mode: WorkMode, now: datetime) -> ClubSnapshotDTO | None:
        threshold = timedelta(minutes=self.settings.club_access_snapshot_max_age_minutes)
        try:
            snapshot = await self.club_client.snapshot()
        except ClubAccessError as error:
            logger.warning(f"Club access snapshot is unavailable: {type(error).__name__}")
            await self._on_club_unavailable(mode=mode, now=now, threshold=threshold)
            return None
        age = now - snapshot.generated_at
        if age > threshold:
            logger.warning(f"Club access snapshot is stale: generated {_seconds(age)} seconds ago")
            await self._alert_once(kind="stale_snapshot", episode_key=STALE_EPISODE, age_seconds=_seconds(age))
            return None
        if mode == "live":
            await self.cache.set(LAST_FRESH_SNAPSHOT_KEY, now.isoformat())
            await self._reset_episode(episode_key=STALE_EPISODE)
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
        await self._alert_once(kind="stale_snapshot", episode_key=STALE_EPISODE, age_seconds=_seconds(age))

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

    async def _plan(self, *, snapshot: ClubSnapshotDTO) -> ClubPlan:
        service_user_id = self.settings.booking_service_user_id
        accesses = {item.booking_user_uuid.lower(): item for item in snapshot.items}
        cleanups: list[ClubUserStateDTO] = []
        for row in await self.state_db.users():
            key = row.booking_user_uuid.lower()
            if key in accesses or row.user_id == service_user_id:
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
            # The snapshot was simply behind: the club still links this user.
            accesses[key] = access

        found: list[ClubUserDTO] = []
        if accesses:
            found = await self.booking_db.get_club_users(uuids=list(accesses))
        booking_users = {user.uuid.lower(): user for user in found}

        items: list[ClubAccessDTO] = []
        users: dict[str, ClubUserDTO] = {}
        for key, access in accesses.items():
            user = booking_users.get(key)
            if user is None:
                logger.debug(f"Club item of booking user {key} has no booking user, ignored")
                continue
            if user.id == service_user_id:
                logger.debug(f"Booking user {key} is the service user, left alone")
                continue
            items.append(access)
            users[key] = user
        window_writes: list[WindowWrite] = []
        if self.settings.club_access_windows_enabled:
            window_writes = [
                WindowWrite(user=users[access.booking_user_uuid.lower()], access=access)
                for access in items
                if _windows_differ(user=users[access.booking_user_uuid.lower()], access=access)
            ]
        return ClubPlan(items=items, users=users, window_writes=window_writes, cleanups=cleanups)

    # Step 6 and the cleanup: applying.

    async def _write_windows(self, *, mode: WorkMode, plan: ClubPlan) -> tuple[int, bool]:
        written = 0
        incomplete = False
        for write in plan.window_writes:
            uuid = write.user.uuid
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

    async def _cleanup(self, *, mode: WorkMode, now: datetime, plan: ClubPlan) -> None:
        for state in plan.cleanups:
            if mode == "dry":
                logger.info(f"Club access dry run: cleanup of unlinked booking user {state.booking_user_uuid}")
                continue
            await self._cleanup_user(state=state, now=now)

    async def _cleanup_user(self, *, state: ClubUserStateDTO, now: datetime) -> None:
        """Undo what the club had set on a user it no longer links; the state row goes last, so a failure is retried."""
        uuid = state.booking_user_uuid
        try:
            await self.booking_db.set_club_windows(
                user_id=state.user_id,
                unpaid_from=None,
                freeze_start=None,
                freeze_end=None,
            )
            if state.locked_by_us:
                await self.booking_db.set_locked_by_club(user_id=state.user_id, value=False)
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

    # Alerts: one per episode.

    async def _alert_once(self, *, kind: str, episode_key: str, **details: str) -> None:
        """Send the alert to the admins unless this episode has had one; a failed delivery is retried next tick."""
        if self._mode() == "dry":
            logger.info(f"Club access dry run: alert {kind}")
            return
        key = f"{ALERT_KEY_PREFIX}{episode_key}"
        try:
            if await self.cache.get(key) is not None:
                return
            text = admin_alert(kind=kind, **details)  # type: ignore[arg-type]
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

    async def _reset_episode(self, *, episode_key: str) -> None:
        if self._mode() == "dry":
            return
        await self.cache.delete(f"{ALERT_KEY_PREFIX}{episode_key}")

    # Seams: bodies of later tasks. Each takes what its step will need and does nothing yet.

    async def _recover_transfers(self, *, mode: WorkMode, now: datetime) -> dict[str, int]:
        """Step 3: bring sent but unfinished transfers to an end (task 8). In `dry` it only logs what it would do."""
        del mode, now
        return {"club_transferred": 0}

    async def _warn_and_transfer(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        items: list[ClubAccessDTO],
        users: dict[str, ClubUserDTO],
        windows_incomplete: bool,
    ) -> dict[str, int]:
        """Step 7, transfers on: warnings and transfers (task 8); new attempts only if windows are not incomplete."""
        del mode, now, items, users, windows_incomplete
        return {"club_warned": 0, "club_transferred": 0}

    async def _handle_switch_off(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        items: list[ClubAccessDTO],
        users: dict[str, ClubUserDTO],
    ) -> dict[str, int]:
        """Step 7, transfers off: deal with promised transfers (task 8); no new warnings or attempts."""
        del mode, now, items, users
        return {"club_warned": 0, "club_transferred": 0}

    async def _apply_locks(
        self,
        *,
        mode: WorkMode,
        now: datetime,
        items: list[ClubAccessDTO],
        users: dict[str, ClubUserDTO],
    ) -> dict[str, int]:
        """Step 8: set and clear the club lock reason (task 10)."""
        del mode, now, items, users
        return {"club_locked": 0, "club_unlocked": 0}
