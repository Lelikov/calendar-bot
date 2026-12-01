import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog

from app.clients.zoom_client.exceptions import ZoomBudgetExceededError, ZoomNotFoundError, ZoomRateLimitError
from app.controllers.meeting_quality import normalize_qos_point
from app.dtos import (
    DashboardConnectionDTO,
    DashboardQosDTO,
    DashboardTickDTO,
    MeetingLogEntryDTO,
    MeetingLogSource,
    MeetingSessionDTO,
    MeetingSessionEventDTO,
    ZoomMeetingDTO,
)
from app.interfaces.cache import ICacheController
from app.interfaces.meeting import IMeetingDashboardController, IMeetingLogController
from app.interfaces.zoom import IMeetingLogDatabaseAdapter, IZoomClient, IZoomMeetingDatabaseAdapter


logger = structlog.get_logger(__name__)

DASHBOARD_LOCK_KEY = "zoom:dashboard_poll"
DASHBOARD_LOCK_TTL_SECONDS = 60
# The tick is called synchronously by cron once a minute: what is not done in time waits for the next tick.
DASHBOARD_BUDGET_SECONDS = 20
# Zoom fills past Dashboard data with a delay: the second pass picks up what the first one missed.
COLLECT_PASS_DELAYS = (timedelta(minutes=5), timedelta(minutes=30))
# A session not collected this long after its end (its reads keep failing, its marker was not written) is given
# up: qos_collected with data.gave_up, so it stops costing Heavy requests of the shared daily limit.
COLLECT_GIVE_UP_AFTER = timedelta(hours=3)
# Ends older than this are not read at all: whatever is left uncollected there (a session that never got its own
# end, a give-up marker that failed to write) drops out instead of being selected forever.
COLLECT_WINDOW = timedelta(days=1)
# The live poll rewrites only the recent points: older ones are already written and the final collection
# overwrites them all anyway.
LIVE_QOS_WINDOW = timedelta(minutes=5)
# Only these participant fields are kept: the raw object also carries hardware identifiers (mac_addr,
# harddisk_id, pc_name, ...) the log has no use for.
CONNECTION_FIELDS = (
    "user_name",
    "email",
    "registrant_id",
    "device",
    "client",
    "os",
    "os_version",
    "browser_name",
    "browser_version",
    "device_name",
    "location",
    "network_type",
    "connection_type",
    "video_connection_type",
    "as_connection_type",
    "data_center",
    "full_data_center",
    "ip_address",
    "health",
    "join_time",
    "leave_time",
    "leave_reason",
    "role",
    "status",
)


class _BudgetSpentError(Exception):
    pass


# Errors that stop the whole Dashboard step for the tick rather than one meeting or session.
_STEP_STOPS = (_BudgetSpentError, ZoomBudgetExceededError, ZoomRateLimitError)


@dataclass(slots=True)
class _Tick:
    """One Dashboard step of a scheduler tick: live polling and collection share its lock and time budget.

    deadline is on the controller's monotonic clock, which must be the client's one (time.monotonic in production).
    """

    deadline: float
    polled: int = 0
    collected: int = 0


@dataclass(frozen=True, slots=True)
class _Owner:
    meeting_row_id: int | None
    booking_uid: str | None
    zoom_meeting_id: int
    row: ZoomMeetingDTO | None

    def role(self, registrant_id: str | None) -> str | None:
        if not registrant_id or self.row is None:
            return None
        if self.row.organizer and self.row.organizer.registrant_id == registrant_id:
            return "organizer"
        if self.row.client and self.row.client.registrant_id == registrant_id:
            return "client"
        return None


def _parse_point_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _registrants(connections: list[DashboardConnectionDTO]) -> dict[str, str]:
    # A reconnect may come without registrant_id: it must not erase the role the first connection gave.
    registrants: dict[str, str] = {}
    for connection in connections:
        if connection.registrant_id:
            registrants.setdefault(connection.participant_uuid, connection.registrant_id)
    return registrants


def _session_end(*, events: list[MeetingSessionEventDTO], meeting_uuid: str, now: datetime) -> datetime | None:
    """End of the session; None while it is running.

    Only the session's own meeting_ended or the bot's meeting_closed (no uuid, it ends the whole meeting) end it:
    another session's meeting_ended says nothing about this one, which may still be running after a restart.
    """
    past = [event for event in events if event.occurred_at <= now]
    own_end = next(
        (event.occurred_at for event in past if event.kind == "meeting_ended" and event.meeting_uuid == meeting_uuid),
        None,
    )
    if own_end is not None:
        return own_end
    closes = [event.occurred_at for event in past if event.kind == "meeting_closed"]
    starts = [
        event.occurred_at for event in past if event.kind == "meeting_started" and event.meeting_uuid == meeting_uuid
    ]
    if not starts:
        # The start webhook was lost: the session is known from Dashboard data only, and nothing but the close
        # tells when it is over.
        return closes[-1] if closes else None
    started = min(starts)
    return next((closed for closed in closes if closed >= started), None)


def _has_data(pass_data: dict | None) -> bool:
    return bool(pass_data and (pass_data.get("participants") or pass_data.get("qos_points")))


def _connection_data(connection: DashboardConnectionDTO) -> dict:
    data = {key: connection.raw[key] for key in CONNECTION_FIELDS if key in connection.raw}
    data["leave_time"] = connection.leave_time.isoformat() if connection.leave_time else None
    data["leave_reason"] = connection.leave_reason
    return data


class MeetingDashboardController(IMeetingDashboardController):
    """Reads Zoom Dashboard quality of meetings into the meeting log; never touches zoom_meeting rows.

    Live polling covers running meetings, collection re-reads past data of ended sessions, overwriting the live
    points under the same dedup keys.
    """

    def __init__(
        self,
        *,
        zoom_db: IZoomMeetingDatabaseAdapter,
        zoom_client: IZoomClient,
        log_db: IMeetingLogDatabaseAdapter,
        cache: ICacheController,
        meeting_log: IMeetingLogController,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.zoom_db = zoom_db
        self.zoom_client = zoom_client
        self.log_db = log_db
        self.cache = cache
        self.meeting_log = meeting_log
        self.monotonic = monotonic

    async def run(self, *, now: datetime) -> DashboardTickDTO:
        token = await self.cache.acquire_lock(key=DASHBOARD_LOCK_KEY, ttl_seconds=DASHBOARD_LOCK_TTL_SECONDS)
        if token is None:
            logger.info("Dashboard step skipped: another tick holds the lock")
            return DashboardTickDTO(polled=0, collected=0)
        tick = _Tick(deadline=self.monotonic() + DASHBOARD_BUDGET_SECONDS)
        try:
            await self._poll_all(tick=tick, now=now)
            await self._collect_all(tick=tick, now=now)
        except (_BudgetSpentError, ZoomBudgetExceededError):
            logger.warning("Dashboard budget is spent, the rest waits for the next tick")
        except ZoomRateLimitError:
            logger.warning("Zoom rate limit hit, Dashboard reading stops until the next tick")
        finally:
            await self.cache.release_lock(key=DASHBOARD_LOCK_KEY, token=token)
        return DashboardTickDTO(polled=tick.polled, collected=tick.collected)

    def _check_budget(self, tick: _Tick) -> None:
        if self.monotonic() >= tick.deadline:
            raise _BudgetSpentError

    async def _poll_all(self, *, tick: _Tick, now: datetime) -> None:
        for row in await self.zoom_db.get_in_window(now=now):
            if row.zoom_meeting_id is None:
                continue
            try:
                tick.polled += await self._poll_meeting(tick=tick, row=row, now=now)
            except _STEP_STOPS:
                raise
            except ZoomNotFoundError:
                logger.warning(f"Meeting {row.zoom_meeting_id} ended while its live Dashboard data was read")
            except Exception:
                logger.exception(f"Dashboard poll of meeting {row.zoom_meeting_id} failed")

    async def _poll_meeting(self, *, tick: _Tick, row: ZoomMeetingDTO, now: datetime) -> int:
        meeting = str(row.zoom_meeting_id)
        self._check_budget(tick)
        metrics = await self.zoom_client.get_meeting_metrics(meeting=meeting, live=True, deadline=tick.deadline)
        if metrics is None:
            return 0
        self._check_budget(tick)
        connections = await self.zoom_client.get_participants(meeting=meeting, live=True, deadline=tick.deadline)
        self._check_budget(tick)
        qos = await self.zoom_client.get_participants_qos(meeting=meeting, live=True, deadline=tick.deadline)
        owner = _Owner(meeting_row_id=row.id, booking_uid=row.booking_uid, zoom_meeting_id=row.zoom_meeting_id, row=row)
        await self._write(
            owner=owner,
            meeting_uuid=metrics["uuid"],
            connections=connections,
            qos=qos,
            now=now,
            qos_since=now - LIVE_QOS_WINDOW,
        )
        return 1

    async def _collect_all(self, *, tick: _Tick, now: datetime) -> None:
        sessions = await self.log_db.get_sessions_to_collect(
            ended_after=now - COLLECT_WINDOW,
            ended_before=now - COLLECT_PASS_DELAYS[0],
        )
        for session in sessions:
            try:
                await self._collect_meeting(tick=tick, session=session, now=now)
            except _STEP_STOPS:
                raise
            except Exception:
                logger.exception(f"Dashboard collection of meeting {session.zoom_meeting_id} failed")

    async def _collect_meeting(self, *, tick: _Tick, session: MeetingSessionDTO, now: datetime) -> None:
        owner = _Owner(
            meeting_row_id=session.meeting_row_id,
            booking_uid=session.booking_uid,
            zoom_meeting_id=session.zoom_meeting_id,
            row=await self.zoom_db.get_by_zoom_meeting_id(session.zoom_meeting_id),
        )
        uuids = await self.log_db.get_session_uuids(session.zoom_meeting_id)
        if not uuids and now >= session.ended_at + COLLECT_GIVE_UP_AFTER:
            logger.warning(f"No session of meeting {session.zoom_meeting_id} is found in time, its quality is given up")
            await self._record_no_session(owner=owner, now=now, data={"missing": True, "gave_up": True})
            return
        if not uuids:
            last_session = await self._find_last_session(tick=tick, owner=owner, ended_at=session.ended_at, now=now)
            if last_session is None:
                return
            uuids = [last_session]
        events = await self.log_db.get_session_events(session.zoom_meeting_id)
        for meeting_uuid in uuids:
            ended_at = _session_end(events=events, meeting_uuid=meeting_uuid, now=now)
            if ended_at is None:
                continue
            try:
                tick.collected += await self._collect_session(
                    tick=tick,
                    owner=owner,
                    meeting_uuid=meeting_uuid,
                    ended_at=ended_at,
                    now=now,
                )
            except _STEP_STOPS:
                raise
            except Exception:
                logger.exception(f"Dashboard collection of session {meeting_uuid} failed")

    async def _find_last_session(
        self,
        *,
        tick: _Tick,
        owner: _Owner,
        ended_at: datetime,
        now: datetime,
    ) -> str | None:
        """Without webhooks or live points the session is unknown; Zoom gives the last one by numeric ID."""
        self._check_budget(tick)
        metrics = await self.zoom_client.get_meeting_metrics(
            meeting=str(owner.zoom_meeting_id),
            live=False,
            deadline=tick.deadline,
        )
        if metrics:
            return metrics["uuid"]
        if now < ended_at + COLLECT_PASS_DELAYS[-1]:
            return None
        # Nobody joined, most likely: the marker keeps the meeting from being asked about on every tick.
        logger.warning(f"Zoom knows no session of meeting {owner.zoom_meeting_id}, its quality is not collected")
        await self._record_no_session(owner=owner, now=now, data={"missing": True})
        return None

    async def _record_no_session(self, *, owner: _Owner, now: datetime, data: dict) -> None:
        await self.meeting_log.record(
            self._entry(
                owner=owner,
                meeting_uuid=None,
                kind="qos_collected",
                occurred_at=now,
                dedup_key=f"collected:meeting:{owner.zoom_meeting_id}",
                data=data,
            ),
        )

    async def _collect_session(
        self,
        *,
        tick: _Tick,
        owner: _Owner,
        meeting_uuid: str,
        ended_at: datetime,
        now: datetime,
    ) -> int:
        """Run the pass that is due; mark the session collected after the last pass or once it is too old.

        The marker is checked, not assumed, past the last pass: a failed write of it must not leave the session
        selected forever.
        """
        number = await self.log_db.get_collection_passes(meeting_uuid)
        if number >= len(COLLECT_PASS_DELAYS):
            if await self.log_db.get_entry_data(f"collected:{meeting_uuid}") is not None:
                return 0
            await self._mark_collected(owner=owner, meeting_uuid=meeting_uuid, passes=number, now=now)
            return 1
        if now >= ended_at + COLLECT_GIVE_UP_AFTER:
            logger.warning(f"Session {meeting_uuid} is not collected in time, its quality is given up")
            await self._mark_collected(owner=owner, meeting_uuid=meeting_uuid, passes=number, now=now, gave_up=True)
            return 1
        if now < ended_at + COLLECT_PASS_DELAYS[number]:
            return 0
        connections, qos = await self._read_past(tick=tick, meeting_uuid=meeting_uuid)
        if not await self._write(owner=owner, meeting_uuid=meeting_uuid, connections=connections, qos=qos, now=now):
            # A pass counted as done is never read again: with a lost point it must stay due for the next tick.
            logger.warning(f"Pass {number} of session {meeting_uuid} is not fully written, it is retried")
            return 0
        pass_data = {"participants": len(connections), "qos_points": sum(len(item.points) for item in qos)}
        recorded = await self.meeting_log.record(
            self._entry(
                owner=owner,
                meeting_uuid=meeting_uuid,
                kind="qos_collect_pass",
                occurred_at=now,
                dedup_key=f"collect_pass:{meeting_uuid}:{number}",
                data=pass_data,
            ),
        )
        if not recorded or number < len(COLLECT_PASS_DELAYS) - 1:
            return 1
        await self._mark_collected(owner=owner, meeting_uuid=meeting_uuid, passes=number, now=now, last=pass_data)
        return 1

    async def _mark_collected(
        self,
        *,
        owner: _Owner,
        meeting_uuid: str,
        passes: int,
        now: datetime,
        last: dict | None = None,
        gave_up: bool = False,
    ) -> None:
        """Write qos_collected: data.missing when no pass found anything, data.gave_up when time ran out first."""
        found = _has_data(last)
        for earlier in range(passes):
            found = found or _has_data(await self.log_db.get_entry_data(f"collect_pass:{meeting_uuid}:{earlier}"))
        data: dict = {} if found else {"missing": True}
        if gave_up:
            data["gave_up"] = True
        await self.meeting_log.record(
            self._entry(
                owner=owner,
                meeting_uuid=meeting_uuid,
                kind="qos_collected",
                occurred_at=now,
                dedup_key=f"collected:{meeting_uuid}",
                data=data,
            ),
        )

    async def _read_past(
        self,
        *,
        tick: _Tick,
        meeting_uuid: str,
    ) -> tuple[list[DashboardConnectionDTO], list[DashboardQosDTO]]:
        try:
            self._check_budget(tick)
            connections = await self.zoom_client.get_participants(
                meeting=meeting_uuid,
                live=False,
                deadline=tick.deadline,
            )
            self._check_budget(tick)
            qos = await self.zoom_client.get_participants_qos(meeting=meeting_uuid, live=False, deadline=tick.deadline)
        except ZoomNotFoundError:
            logger.warning(f"Past Dashboard data of session {meeting_uuid} is not found, the pass counts as empty")
            return [], []
        return connections, qos

    async def _write(
        self,
        *,
        owner: _Owner,
        meeting_uuid: str,
        connections: list[DashboardConnectionDTO],
        qos: list[DashboardQosDTO],
        now: datetime,
        qos_since: datetime | None = None,
    ) -> bool:
        """Write connections and QoS points; False when any of them was not written."""
        registrants = _registrants(connections)
        written = True
        for connection in connections:
            written &= await self.meeting_log.record(
                self._entry(
                    owner=owner,
                    meeting_uuid=meeting_uuid,
                    kind="connection",
                    occurred_at=connection.join_time or now,
                    role=owner.role(registrants.get(connection.participant_uuid)),
                    participant_uuid=connection.participant_uuid,
                    user_id=connection.user_id,
                    dedup_key=f"connection:{meeting_uuid}:{connection.participant_uuid}:{connection.user_id}",
                    data=_connection_data(connection),
                ),
            )
        for participant in qos:
            role = owner.role(registrants.get(participant.participant_uuid))
            for point in participant.points:
                date_time = point["date_time"]
                occurred_at = _parse_point_time(date_time)
                if qos_since is not None and occurred_at < qos_since:
                    continue
                written &= await self.meeting_log.record(
                    self._entry(
                        owner=owner,
                        meeting_uuid=meeting_uuid,
                        kind="qos",
                        occurred_at=occurred_at,
                        role=role,
                        participant_uuid=participant.participant_uuid,
                        user_id=participant.user_id,
                        dedup_key=(
                            f"qos:{meeting_uuid}:{participant.participant_uuid}:{participant.user_id}:{date_time}"
                        ),
                        data={"raw": point, "metrics": normalize_qos_point(point)},
                    ),
                )
        return written

    @staticmethod
    def _entry(
        *,
        owner: _Owner,
        meeting_uuid: str | None,
        kind: str,
        occurred_at: datetime,
        dedup_key: str,
        data: dict,
        role: str | None = None,
        participant_uuid: str | None = None,
        user_id: str | None = None,
    ) -> MeetingLogEntryDTO:
        return MeetingLogEntryDTO(
            occurred_at=occurred_at,
            source=MeetingLogSource.ZOOM_DASHBOARD,
            kind=kind,
            booking_uid=owner.booking_uid,
            meeting_row_id=owner.meeting_row_id,
            zoom_meeting_id=owner.zoom_meeting_id,
            meeting_uuid=meeting_uuid,
            role=role,
            participant_uuid=participant_uuid,
            participant_user_id=user_id,
            dedup_key=dedup_key,
            data=data,
        )
