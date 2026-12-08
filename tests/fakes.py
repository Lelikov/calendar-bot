import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from app.clients.zoom_client.exceptions import ZoomNotFoundError
from app.dtos import (
    DashboardConnectionDTO,
    DashboardQosDTO,
    HostWindowDTO,
    MeetingLogEntryDTO,
    MeetingSessionDTO,
    MeetingSessionEventDTO,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
    ZoomRegistrantDTO,
)
from app.interfaces.url_shortener import UrlShortenerError


class FakeSqlExecutor:
    def __init__(
        self,
        *,
        fetch_one_result: dict | None = None,
        fetch_all_result: list[dict] | None = None,
        execute_returning_result: dict | None = None,
    ) -> None:
        self.fetch_one_result = fetch_one_result
        self.fetch_all_result = fetch_all_result or []
        self.execute_returning_result = execute_returning_result
        self.fetch_one_calls: list[tuple[str, dict]] = []
        self.fetch_all_calls: list[tuple[str, dict]] = []
        self.execute_calls: list[tuple[str, dict]] = []

    async def fetch_one(self, query: str, values: dict) -> dict | None:
        self.fetch_one_calls.append((query, values))
        return self.fetch_one_result

    async def fetch_all(self, query: str, values: dict) -> list[dict]:
        self.fetch_all_calls.append((query, values))
        return self.fetch_all_result

    async def execute(self, query: str, values: dict) -> None:
        self.execute_calls.append((query, values))

    async def execute_returning(self, query: str, values: dict) -> dict | None:
        self.execute_calls.append((query, values))
        return self.execute_returning_result

    async def execute_in_transaction(self, statements: list[tuple[str, dict]]) -> None:
        raise NotImplementedError


class FakeCache:
    """In-memory cache honouring NX and TTL; time comes from an injectable clock."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.store: dict[str, tuple[Any, float | None]] = {}
        self.acquired: list[str] = []
        self.released: list[str] = []

    def _alive(self, key: str) -> bool:
        entry = self.store.get(key)
        if entry is None:
            return False
        expires_at = entry[1]
        if expires_at is not None and expires_at <= self.clock():
            del self.store[key]
            return False
        return True

    async def get(self, key: str) -> Any | None:
        if not self._alive(key):
            return None
        return self.store[key][0]

    async def set(self, key: str, value: Any, ttl_seconds: int | None = None) -> None:
        self.store[key] = (value, None if ttl_seconds is None else self.clock() + ttl_seconds)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)

    async def acquire_lock(self, *, key: str, ttl_seconds: int) -> str | None:
        if self._alive(key):
            return None
        token = uuid.uuid4().hex
        self.store[key] = (token, self.clock() + ttl_seconds)
        self.acquired.append(key)
        return token

    async def extend_lock(self, *, key: str, token: str, ttl_seconds: int) -> bool:
        if not self._alive(key) or self.store[key][0] != token:
            return False
        self.store[key] = (token, self.clock() + ttl_seconds)
        return True

    async def release_lock(self, *, key: str, token: str) -> None:
        if self._alive(key) and self.store[key][0] == token:
            del self.store[key]
            self.released.append(key)


# Exactly the columns ZoomMeetingDatabaseAdapter.update writes, so the fake is not more permissive than the SQL.
UPDATED_COLUMNS = (
    "booking_uid",
    "host_user_id",
    "window_start",
    "window_end",
    "zoom_meeting_id",
    "organizer",
    "client",
    "status",
    "links_published_at",
    "pending_cleanup",
    "attempts",
    "last_error",
)


def _needs_repair(row: ZoomMeetingDTO) -> bool:
    if row.status == ZoomMeetingStatus.PENDING:
        return True
    return row.status == ZoomMeetingStatus.SCHEDULED and row.links_published_at is None


class FakeZoomMeetingDb:
    """In-memory zoom_meeting table; update() honours expected_status and version like the real conditional UPDATE."""

    def __init__(self) -> None:
        self.rows: dict[int, ZoomMeetingDTO] = {}
        # One-shot hooks run before the next update() calls, to simulate a concurrent change.
        self.update_hooks: list[Callable[[], Awaitable[None]]] = []
        # The repair query joins Cal.com's Booking table, so its result is set by the test.
        self.repair_uids: list[str] = []
        self.repair_calls: list[dict[str, datetime]] = []
        # Off to test what the scheduler does when the listing returns a booking the SQL would have skipped.
        self.respect_rows_in_repair = True
        self._next_id = 1

    async def get_active_windows(
        self,
        *,
        start: datetime,
        end: datetime,
        exclude_booking_uid: str | None = None,
    ) -> list[HostWindowDTO]:
        await asyncio.sleep(0)
        return [
            HostWindowDTO(
                booking_uid=row.booking_uid,
                host_user_id=row.host_user_id,
                window_start=row.window_start,
                window_end=row.window_end,
            )
            for row in self.rows.values()
            if row.status in {ZoomMeetingStatus.PENDING, ZoomMeetingStatus.SCHEDULED}
            and row.window_start < end
            and row.window_end > start
            and row.booking_uid != exclude_booking_uid
        ]

    async def insert_pending(
        self,
        *,
        booking_uid: str,
        host_user_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> ZoomMeetingDTO:
        await asyncio.sleep(0)
        row = ZoomMeetingDTO(
            id=self._next_id,
            booking_uid=booking_uid,
            host_user_id=host_user_id,
            window_start=window_start,
            window_end=window_end,
            status=ZoomMeetingStatus.PENDING,
        )
        self._next_id += 1
        self.rows[row.id] = row
        return row

    async def insert_without_host(
        self,
        *,
        booking_uid: str,
        status: ZoomMeetingStatus,
        window_start: datetime,
        window_end: datetime,
    ) -> ZoomMeetingDTO | None:
        await asyncio.sleep(0)
        if any(row.booking_uid == booking_uid for row in self.rows.values()):
            return None
        row = ZoomMeetingDTO(
            id=self._next_id,
            booking_uid=booking_uid,
            host_user_id=None,
            window_start=window_start,
            window_end=window_end,
            status=status,
        )
        self._next_id += 1
        self.rows[row.id] = row
        return row

    def add(self, row: ZoomMeetingDTO) -> ZoomMeetingDTO:
        self.rows[row.id] = row
        self._next_id = max(self._next_id, row.id + 1)
        return row

    async def get_by_booking_uid(self, booking_uid: str) -> ZoomMeetingDTO | None:
        await asyncio.sleep(0)
        return next((row for row in self.rows.values() if row.booking_uid == booking_uid), None)

    async def get_by_zoom_meeting_id(self, zoom_meeting_id: int) -> ZoomMeetingDTO | None:
        return next((row for row in self.rows.values() if row.zoom_meeting_id == zoom_meeting_id), None)

    async def update(self, meeting: ZoomMeetingDTO, *, expected_status: ZoomMeetingStatus) -> ZoomMeetingDTO | None:
        await asyncio.sleep(0)
        if hook := self.update_hooks.pop(0) if self.update_hooks else None:
            await hook()
        current = self.rows.get(meeting.id)
        if current is None or current.status != expected_status or current.version != meeting.version:
            return None
        stored = replace(
            current,
            **{column: getattr(meeting, column) for column in UPDATED_COLUMNS},
            version=current.version + 1,
        )
        self.rows[meeting.id] = stored
        return stored

    def _select(self, condition: Callable[[ZoomMeetingDTO], bool]) -> list[ZoomMeetingDTO]:
        return sorted((row for row in self.rows.values() if condition(row)), key=lambda row: row.window_end)

    async def get_due_for_close(self, *, now: datetime) -> list[ZoomMeetingDTO]:
        await asyncio.sleep(0)
        return self._select(lambda row: row.status == ZoomMeetingStatus.SCHEDULED and row.window_end <= now)

    async def get_in_window(self, *, now: datetime) -> list[ZoomMeetingDTO]:
        await asyncio.sleep(0)
        return sorted(
            (
                row
                for row in self.rows.values()
                if row.status == ZoomMeetingStatus.SCHEDULED and row.window_start <= now < row.window_end
            ),
            key=lambda row: row.window_start,
        )

    async def get_expired_pending(self, *, now: datetime) -> list[ZoomMeetingDTO]:
        await asyncio.sleep(0)
        return self._select(lambda row: row.status == ZoomMeetingStatus.PENDING and row.window_end <= now)

    async def get_with_pending_cleanup(self) -> list[ZoomMeetingDTO]:
        await asyncio.sleep(0)
        return self._select(lambda row: bool(row.pending_cleanup))

    async def get_booking_uids_needing_repair(
        self,
        *,
        now: datetime,
        settled_before: datetime,
        urgent_starting_before: datetime,
        urgent_settled_before: datetime,
        starting_from: datetime,
        created_from: datetime,
    ) -> list[str]:
        await asyncio.sleep(0)
        self.repair_calls.append(
            {
                "now": now,
                "settled_before": settled_before,
                "urgent_starting_before": urgent_starting_before,
                "urgent_settled_before": urgent_settled_before,
                "starting_from": starting_from,
                "created_from": created_from,
            },
        )
        if not self.respect_rows_in_repair:
            return list(self.repair_uids)
        # The zoom_meeting half of the real condition: no row, a pending one or a scheduled unpublished one.
        rows = {row.booking_uid: row for row in self.rows.values()}
        return [uid for uid in self.repair_uids if uid not in rows or _needs_repair(rows[uid])]


SESSION_KINDS = frozenset({"meeting_started", "connection", "meeting_ended", "qos_collect_pass"})


class FakeMeetingLogDb:
    """In-memory zoom_meeting_log mirroring ZoomMeetingLogDatabaseAdapter; a dedup_key upsert keeps the row's place."""

    def __init__(self) -> None:
        self.entries: list[MeetingLogEntryDTO] = []
        self.failing = False
        # Entries whose dedup_key starts with one of these fail to write, e.g. a single QoS point.
        self.failing_keys: set[str] = set()

    async def add(self, entry: MeetingLogEntryDTO) -> None:
        if self.failing or any((entry.dedup_key or "").startswith(key) for key in self.failing_keys):
            msg = "log db is down"
            raise RuntimeError(msg)
        if entry.dedup_key is not None:
            for index, item in enumerate(self.entries):
                if item.dedup_key == entry.dedup_key:
                    self.entries[index] = self._counted(item, entry) if entry.count_repeats else entry
                    return
        self.entries.append(entry)

    @staticmethod
    def _counted(item: MeetingLogEntryDTO, repeat: MeetingLogEntryDTO) -> MeetingLogEntryDTO:
        # Like COUNT_ON_CONFLICT: the first entry stays, only data.count and data.last_at move on.
        data = {**item.data, "count": item.data.get("count", 1) + 1, "last_at": repeat.data.get("last_at")}
        return replace(item, data=data)

    def _newest_owned(self, zoom_meeting_id: int) -> MeetingLogEntryDTO | None:
        # Like ORDER BY occurred_at DESC, id DESC: insertion order stands in for id.
        owned = [
            (item.occurred_at, index, item)
            for index, item in enumerate(self.entries)
            if item.zoom_meeting_id == zoom_meeting_id and item.meeting_row_id is not None
        ]
        return max(owned, key=lambda triple: triple[:2])[2] if owned else None

    async def find_owner(self, zoom_meeting_id: int) -> tuple[int | None, str | None]:
        newest = self._newest_owned(zoom_meeting_id)
        if newest is None:
            return None, None
        return newest.meeting_row_id, newest.booking_uid

    def _session_uuids(self, zoom_meeting_id: int) -> set[str]:
        return {
            item.meeting_uuid
            for item in self.entries
            if item.zoom_meeting_id == zoom_meeting_id and item.kind in SESSION_KINDS and item.meeting_uuid
        }

    async def get_session_uuids(self, zoom_meeting_id: int) -> list[str]:
        return sorted(self._session_uuids(zoom_meeting_id))

    async def get_sessions_to_collect(
        self,
        *,
        ended_after: datetime,
        ended_before: datetime,
    ) -> list[MeetingSessionDTO]:
        collected = {item.dedup_key for item in self.entries if item.kind == "qos_collected"}
        ended: dict[int, list[MeetingLogEntryDTO]] = {}
        for item in self.entries:
            if (
                item.kind in {"meeting_ended", "meeting_closed"}
                and item.zoom_meeting_id is not None
                and ended_after < item.occurred_at <= ended_before
            ):
                ended.setdefault(item.zoom_meeting_id, []).append(item)
        sessions = []
        for zoom_meeting_id, items in ended.items():
            uuids = self._session_uuids(zoom_meeting_id)
            if uuids and all(f"collected:{uuid_}" in collected for uuid_ in uuids):
                continue
            if not uuids and f"collected:meeting:{zoom_meeting_id}" in collected:
                continue
            owner = self._newest_owned(zoom_meeting_id)
            ended_uuids = [item.meeting_uuid for item in items if item.kind == "meeting_ended" and item.meeting_uuid]
            sessions.append(
                MeetingSessionDTO(
                    meeting_row_id=owner.meeting_row_id if owner else None,
                    booking_uid=owner.booking_uid if owner else None,
                    zoom_meeting_id=zoom_meeting_id,
                    meeting_uuid=max(ended_uuids) if ended_uuids else None,
                    ended_at=min(item.occurred_at for item in items),
                ),
            )
        return sorted(sessions, key=lambda session: session.ended_at)

    async def get_collection_passes(self, meeting_uuid: str) -> int:
        return sum(1 for item in self.entries if item.kind == "qos_collect_pass" and item.meeting_uuid == meeting_uuid)

    async def get_session_events(self, zoom_meeting_id: int) -> list[MeetingSessionEventDTO]:
        events = [
            MeetingSessionEventDTO(kind=item.kind, meeting_uuid=item.meeting_uuid, occurred_at=item.occurred_at)
            for item in self.entries
            if item.zoom_meeting_id == zoom_meeting_id
            and item.kind in {"meeting_started", "meeting_ended", "meeting_closed"}
        ]
        return sorted(events, key=lambda event: event.occurred_at)

    async def get_entry_data(self, dedup_key: str) -> dict | None:
        return next((item.data for item in self.entries if item.dedup_key == dedup_key), None)


class FakeZoomClient:
    """Records calls; `failures[method]` raises, `hooks[method]` runs before the method does its work."""

    def __init__(self) -> None:
        self.failures: dict[str | tuple[str, Any], Exception] = {}
        self.hooks: dict[str, Callable[[], Awaitable[None]]] = {}
        self.calls: list[tuple[str, dict]] = []
        self.created: list[int] = []
        self.deleted: list[int] = []
        self.missing_meetings: set[int] = set()
        # What Zoom holds, as id -> (host, agenda); put one here to play a meeting whose create answer was lost.
        self.host_meetings: dict[int, tuple[str, str]] = {}
        self.running_meetings: set[int] = set()
        # Dashboard answers keyed by the `meeting` argument (numeric id or session uuid). No data: metrics -> None,
        # live participants/qos raise ZoomNotFoundError (meeting not running, like the real adapter), past -> [].
        self.metrics: dict[str, dict] = {}
        self.connections: dict[str, list[DashboardConnectionDTO]] = {}
        self.qos: dict[str, list[DashboardQosDTO]] = {}
        self._next_meeting_id = 1000

    async def _enter(self, method: str, **kwargs: Any) -> None:
        await asyncio.sleep(0)
        self.calls.append((method, kwargs))
        if hook := self.hooks.get(method):
            await hook()
        if error := self.failures.get(method):
            raise error
        # A failure for one meeting only, e.g. failures[("get_participants", "82078341660")].
        if error := self.failures.get((method, kwargs.get("meeting"))):
            raise error
        if kwargs.get("zoom_meeting_id") in self.missing_meetings:
            msg = f"Meeting {kwargs['zoom_meeting_id']} not found"
            raise ZoomNotFoundError(msg)

    async def create_meeting(self, *, host_user_id: str, topic: str, start_time: datetime, agenda: str) -> int:
        await self._enter("create_meeting", host_user_id=host_user_id, topic=topic, start_time=start_time)
        self._next_meeting_id += 1
        self.created.append(self._next_meeting_id)
        self.host_meetings[self._next_meeting_id] = (host_user_id, agenda)
        return self._next_meeting_id

    async def find_meetings(self, *, host_user_id: str, agenda: str) -> list[int]:
        await self._enter("find_meetings", host_user_id=host_user_id, agenda=agenda)
        return [
            meeting_id
            for meeting_id, found in self.host_meetings.items()
            if found == (host_user_id, agenda) and meeting_id not in self.deleted
        ]

    async def update_meeting_time(self, *, zoom_meeting_id: int, start_time: datetime) -> None:
        await self._enter("update_meeting_time", zoom_meeting_id=zoom_meeting_id, start_time=start_time)

    async def update_meeting_topic(self, *, zoom_meeting_id: int, topic: str) -> None:
        await self._enter("update_meeting_topic", zoom_meeting_id=zoom_meeting_id, topic=topic)

    async def add_registrant(self, *, zoom_meeting_id: int, email: str, name: str) -> ZoomRegistrantDTO:
        await self._enter("add_registrant", zoom_meeting_id=zoom_meeting_id, email=email, name=name)
        return ZoomRegistrantDTO(
            registrant_id=f"reg-{email}",
            join_url=f"https://zoom.test/w/{zoom_meeting_id}?who={email}",
            email=email,
        )

    async def cancel_registrant(self, *, zoom_meeting_id: int, registrant_id: str, email: str) -> None:
        await self._enter(
            "cancel_registrant",
            zoom_meeting_id=zoom_meeting_id,
            registrant_id=registrant_id,
            email=email,
        )

    async def is_meeting_running(self, *, zoom_meeting_id: int) -> bool:
        await self._enter("is_meeting_running", zoom_meeting_id=zoom_meeting_id)
        return zoom_meeting_id in self.running_meetings

    async def end_meeting(self, *, zoom_meeting_id: int) -> None:
        await self._enter("end_meeting", zoom_meeting_id=zoom_meeting_id)

    async def delete_meeting(self, *, zoom_meeting_id: int) -> None:
        await self._enter("delete_meeting", zoom_meeting_id=zoom_meeting_id)
        self.deleted.append(zoom_meeting_id)

    async def get_meeting_metrics(
        self,
        *,
        meeting: str,
        live: bool,
        deadline: float | None = None,
    ) -> dict | None:
        await self._enter("get_meeting_metrics", meeting=meeting, live=live, deadline=deadline)
        return self.metrics.get(meeting)

    async def get_participants(
        self,
        *,
        meeting: str,
        live: bool,
        deadline: float | None = None,
    ) -> list[DashboardConnectionDTO]:
        await self._enter("get_participants", meeting=meeting, live=live, deadline=deadline)
        self._require_live_data(self.connections, meeting=meeting, live=live)
        return list(self.connections.get(meeting, []))

    async def get_participants_qos(
        self,
        *,
        meeting: str,
        live: bool,
        deadline: float | None = None,
    ) -> list[DashboardQosDTO]:
        await self._enter("get_participants_qos", meeting=meeting, live=live, deadline=deadline)
        self._require_live_data(self.qos, meeting=meeting, live=live)
        return list(self.qos.get(meeting, []))

    @staticmethod
    def _require_live_data(data: dict, *, meeting: str, live: bool) -> None:
        if live and meeting not in data:
            msg = f"Meeting {meeting} is not running"
            raise ZoomNotFoundError(msg)


@dataclass
class ShortLink:
    short_url: str
    long_url: str
    not_before: float
    expires_at: float


class FakeShortener:
    """Shortify by external id; ids in `failing_ids` make create/update return None, `failing_gets` make get raise."""

    def __init__(self) -> None:
        self.links: dict[str, ShortLink] = {}
        self.failing_ids: set[str] = set()
        self.created: list[str] = []
        self.renamed: list[tuple[str, str]] = []
        self.deleted: list[str] = []
        # Like the real adapter, a failed delete is swallowed: it returns None and the link stays.
        self.failing_deletes: set[str] = set()
        self.failing_gets: set[str] = set()

    async def create_url(self, long_url: str, expires_at: float, not_before: float, external_id: str) -> str | None:
        if external_id in self.failing_ids:
            return None
        link = ShortLink(f"https://short.test/{external_id}", long_url, not_before, expires_at)
        self.links[external_id] = link
        self.created.append(external_id)
        return link.short_url

    async def get_url(self, external_id: str) -> str | None:
        if external_id in self.failing_gets:
            msg = f"Shortify is unavailable for {external_id}"
            raise UrlShortenerError(msg)
        link = self.links.get(external_id)
        return link.short_url if link else None

    async def update_url_data(
        self,
        *,
        long_url: str,
        expires_at: float,
        not_before: float,
        new_external_id: str,
        old_external_id: str,
    ) -> str | None:
        if new_external_id in self.failing_ids or old_external_id not in self.links:
            return None
        old = self.links.pop(old_external_id)
        self.links[new_external_id] = ShortLink(old.short_url, long_url, not_before, expires_at)
        self.renamed.append((old_external_id, new_external_id))
        return old.short_url

    async def delete_url(self, *, external_id: str) -> str | None:
        if external_id in self.failing_deletes:
            return None
        link = self.links.pop(external_id, None)
        self.deleted.append(external_id)
        return link.short_url if link else None
