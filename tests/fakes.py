import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from typing import Any, TypeVar

from app.adapters.booking_reassign_client import ALLOWED_OUTCOMES, check_attempt_key, check_expected_start
from app.adapters.club_access_state import RECENT_BOOKING_LIMIT
from app.clients.zoom_client.exceptions import ZoomNotFoundError
from app.dtos import (
    AttendeeBookingDTO,
    BookingDTO,
    BookingUserContactDTO,
    CancellationRefund,
    ClubAccessDTO,
    ClubBookingStateDTO,
    ClubSnapshotDTO,
    ClubTransferDTO,
    ClubUserDTO,
    ClubUserStateDTO,
    DashboardConnectionDTO,
    DashboardQosDTO,
    EventTypeLicenseDTO,
    HostWindowDTO,
    MeetingLogEntryDTO,
    MeetingSessionDTO,
    MeetingSessionEventDTO,
    NewOrganizerDeliveryDTO,
    PendingReassignDTO,
    PublishedLinkDTO,
    ReassignOutcomeDTO,
    TriggerEvent,
    UserDTO,
    ZoomLicenseLimitDTO,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
    ZoomRegistrantDTO,
)
from app.interfaces.booking import IBookingDatabaseAdapter
from app.interfaces.club_access import (
    TRANSFER_FINAL_STATUSES,
    TRANSFER_MARKS,
    ClubTransferConflictError,
    FinalTransferStatus,
    IBookingReassignClient,
    IClubAccessClient,
    IClubAccessStateDb,
    TransferMark,
)
from app.interfaces.notification import ChatSendOutcome, INotificationController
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

    async def set_if_absent(self, key: str, value: Any, ttl_seconds: int | None = None) -> bool:
        if self._alive(key):
            return False
        self.store[key] = (value, None if ttl_seconds is None else self.clock() + ttl_seconds)
        return True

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


_Dto = TypeVar("_Dto")


def _require_aware(value: datetime) -> datetime:
    """Reject a naive datetime and convert to UTC, as the adapter does at the database boundary."""
    if value.tzinfo is None:
        msg = f"Expected a timezone-aware datetime, got naive {value!r}"
        raise ValueError(msg)
    return value.astimezone(UTC)


def _checked_first(moment: datetime | None) -> tuple[bool, datetime]:
    """Sort key of `ORDER BY last_checked_at NULLS FIRST`: rows never looked at first, then the longest unchecked."""
    return (moment is not None, moment or datetime.min.replace(tzinfo=UTC))


def _utc_fields(dto: _Dto) -> _Dto:
    """Validate and convert every datetime field of a DTO, so reads give back what the database would."""
    changes = {
        field.name: _require_aware(value)
        for field in fields(dto)  # type: ignore[arg-type]
        if isinstance(value := getattr(dto, field.name), datetime)
    }
    return replace(dto, **changes)  # type: ignore[type-var]


class FakeBookingDb(IBookingDatabaseAdapter):
    """In-memory users and bookings behind BookingDatabaseAdapter, with the semantics of its SQL.

    `locked` is derived as `locked_by_admin or locked_by_club` like the fork's triggers do; writes take
    the same parameters as the adapter and never touch other rows. Reads return copies, so a test that mutates
    a returned DTO cannot change the stored state. Methods no test needs yet raise NotImplementedError.
    tests/test_fake_booking_db.py pins the rules and the signatures against the Protocol.
    """

    def __init__(self) -> None:
        self.users: dict[int, ClubUserDTO] = {}
        self.bookings: list[BookingDTO] = []
        self.get_booking_starts_calls: list[list[str]] = []
        self.get_club_users_calls: list[list[str]] = []

    def _sorted_users(self) -> list[ClubUserDTO]:
        return sorted(self.users.values(), key=lambda row: row.id)

    @staticmethod
    def _to_user_dto(user: ClubUserDTO) -> UserDTO:
        return UserDTO(
            id=user.id,
            name=user.name,
            email=user.email,
            locked=user.locked,
            time_zone=user.time_zone,
            telegram_chat_id=user.telegram_chat_id,
        )

    def _read_booking(self, booking: BookingDTO) -> BookingDTO:
        """Copy the stored booking, with the user taken from the fake's current users, as the SQL join would."""
        copy = deepcopy(booking)
        if booking.user_id is None:
            return copy
        current = self.users.get(booking.user_id)
        if current is None or copy.user is None:
            return copy
        user = replace(copy.user, name=current.name, email=current.email, locked=current.locked)
        return replace(copy, user=user)

    def add_user(self, user: ClubUserDTO) -> ClubUserDTO:
        stored = replace(_utc_fields(user), locked=user.locked_by_admin or user.locked_by_club)
        self.users[stored.id] = stored
        return replace(stored)

    async def get_club_users(self, *, uuids: list[str]) -> list[ClubUserDTO]:
        await asyncio.sleep(0)
        self.get_club_users_calls.append(list(uuids))
        wanted = {uuid.lower() for uuid in uuids}
        return [replace(user) for user in self._sorted_users() if user.uuid.lower() in wanted]

    async def get_unlocked_booking_users(self) -> list[ClubUserDTO]:
        await asyncio.sleep(0)
        return [replace(user) for user in self._sorted_users() if not user.locked]

    async def get_unlocked_user_contacts(self) -> list[BookingUserContactDTO]:
        await asyncio.sleep(0)
        return [
            BookingUserContactDTO(id=user.id, uuid=user.uuid, email=user.email, name=user.name)
            for user in self._sorted_users()
            if not user.locked
        ]

    async def set_club_windows(
        self,
        *,
        user_id: int,
        unpaid_from: datetime | None,
        freeze_start: datetime | None,
        freeze_end: datetime | None,
    ) -> None:
        await asyncio.sleep(0)
        windows = [
            None if value is None else _require_aware(value) for value in (unpaid_from, freeze_start, freeze_end)
        ]
        user = self.users.get(user_id)
        if user is None:
            return
        self.users[user_id] = replace(
            user,
            club_unpaid_from=windows[0],
            club_freeze_start=windows[1],
            club_freeze_end=windows[2],
        )

    async def set_locked_by_club(self, *, user_id: int, value: bool) -> None:
        await asyncio.sleep(0)
        user = self.users.get(user_id)
        if user is None:
            return
        self.users[user_id] = replace(user, locked_by_club=value, locked=user.locked_by_admin or value)

    async def get_organizer_bookings(self, *, user_id: int, ends_after: datetime) -> list[BookingDTO]:
        await asyncio.sleep(0)
        limit = _require_aware(ends_after)
        rows = [
            booking
            for booking in self.bookings
            if booking.status == "accepted" and booking.user_id == user_id and booking.end_time > limit
        ]
        return [
            self._read_booking(booking)
            for booking in sorted(rows, key=lambda booking: (booking.start_time, booking.id))
        ]

    async def get_user_by_email(self, email: str) -> UserDTO | None:
        await asyncio.sleep(0)
        return next((self._to_user_dto(user) for user in self._sorted_users() if user.email == email), None)

    async def get_user_by_id(self, user_id: int) -> UserDTO | None:
        await asyncio.sleep(0)
        user = self.users.get(user_id)
        return None if user is None else self._to_user_dto(user)

    async def get_organizer_chat_id(self, email: str) -> int | None:
        await asyncio.sleep(0)
        for user in self._sorted_users():
            if not user.locked and user.email == email and user.telegram_chat_id is not None:
                return user.telegram_chat_id
        return None

    async def get_booking(self, booking_uid: str) -> BookingDTO | None:
        await asyncio.sleep(0)
        return next((self._read_booking(booking) for booking in self.bookings if booking.uid == booking_uid), None)

    async def get_booking_starts(self, *, booking_uids: list[str]) -> dict[str, tuple[datetime, str]]:
        await asyncio.sleep(0)
        self.get_booking_starts_calls.append(list(booking_uids))
        wanted = set(booking_uids)
        return {item.uid: (item.start_time, item.status) for item in self.bookings if item.uid in wanted}

    async def get_bookings(self, start_time_from: datetime, start_time_to: datetime) -> list[BookingDTO]:
        await asyncio.sleep(0)
        low = _require_aware(start_time_from)
        high = _require_aware(start_time_to)
        return [
            self._read_booking(booking)
            for booking in self.bookings
            if booking.status == "accepted" and low <= booking.start_time <= high
        ]

    async def update_booking_meeting_url(self, booking_uid: str, url: str, metadata_key: str) -> None:
        await asyncio.sleep(0)
        for index, booking in enumerate(self.bookings):
            if booking.uid == booking_uid:
                self.bookings[index] = replace(booking, metadata={**(booking.metadata or {}), metadata_key: url})

    async def get_attendee_bookings_by_email(self, *, email: str) -> list[AttendeeBookingDTO]:
        raise NotImplementedError

    async def delete_booking_and_attendee_by_booking_id(self, *, booking_id: int) -> None:
        raise NotImplementedError

    async def get_zoom_license_limits(self) -> list[ZoomLicenseLimitDTO]:
        raise NotImplementedError

    async def get_event_type_license(self, event_type_id: int) -> EventTypeLicenseDTO | None:
        raise NotImplementedError


class FakeClubAccessStateDb(IClubAccessStateDb):
    """In-memory club access tables with the conditional semantics of ClubAccessStateDatabaseAdapter's SQL.

    tests/test_fake_club_access_state.py pins each rule, so a test built on this fake cannot rely on
    behaviour the database would not give.
    """

    def __init__(self) -> None:
        self.user_rows: dict[str, ClubUserStateDTO] = {}
        self.booking_rows: dict[tuple[str, str], ClubBookingStateDTO] = {}
        self.transfers: dict[str, ClubTransferDTO] = {}
        self.pending: dict[str, PendingReassignDTO] = {}

    async def users(self) -> list[ClubUserStateDTO]:
        await asyncio.sleep(0)
        return [self.user_rows[key] for key in sorted(self.user_rows)]

    async def upsert_user(self, *, state: ClubUserStateDTO) -> None:
        await asyncio.sleep(0)
        self.user_rows[state.booking_user_uuid] = _utc_fields(state)

    async def insert_user_if_absent(self, *, state: ClubUserStateDTO) -> bool:
        await asyncio.sleep(0)
        stored = _utc_fields(state)
        if state.booking_user_uuid in self.user_rows:
            return False
        self.user_rows[state.booking_user_uuid] = stored
        return True

    async def delete_user(self, *, booking_user_uuid: str) -> None:
        await asyncio.sleep(0)
        self.user_rows.pop(booking_user_uuid, None)

    async def booking_states(self, *, booking_uids: list[str]) -> list[ClubBookingStateDTO]:
        await asyncio.sleep(0)
        return [row for key, row in sorted(self.booking_rows.items()) if key[0] in booking_uids]

    async def open_booking_states(self, *, booking_user_uuid: str) -> list[ClubBookingStateDTO]:
        await asyncio.sleep(0)
        return [
            row
            for _, row in sorted(self.booking_rows.items(), key=lambda item: item[0][0])
            if row.booking_user_uuid == booking_user_uuid and row.closed_at is None
        ]

    async def insert_booking_state(self, *, state: ClubBookingStateDTO) -> bool:
        await asyncio.sleep(0)
        stored = _utc_fields(state)
        key = (state.booking_uid, state.booking_user_uuid)
        if key in self.booking_rows:
            return False
        self.booking_rows[key] = stored
        return True

    async def reopen_booking_state(self, *, state: ClubBookingStateDTO, reasons: tuple[str, ...]) -> bool:
        await asyncio.sleep(0)
        stored = _utc_fields(state)
        key = (state.booking_uid, state.booking_user_uuid)
        row = self.booking_rows.get(key)
        # No await from the check to the write: one atomic statement in the database.
        if row is None or row.closed_at is None or row.closed_reason not in reasons:
            return False
        self.booking_rows[key] = replace(
            row,
            decision=stored.decision,
            transfer_not_before=stored.transfer_not_before,
            first_message_at=stored.first_message_at,
            message_delivered=stored.message_delivered,
            admin_alerts=(),
            closed_at=None,
            closed_reason=None,
            closed_detail=None,
        )
        return True

    async def recent_booking_states(self, *, since: datetime) -> list[ClubBookingStateDTO]:
        await asyncio.sleep(0)
        moment = _require_aware(since)
        rows = [row for _, row in sorted(self.booking_rows.items()) if row.closed_at is None or row.closed_at >= moment]
        # Same order and bound as the adapter: newest touched first, ties by the key.
        rows.sort(key=lambda row: (row.booking_uid, row.booking_user_uuid))
        rows.sort(key=lambda row: row.closed_at or row.first_message_at, reverse=True)
        return rows[:RECENT_BOOKING_LIMIT]

    async def add_admin_alert(self, *, booking_uid: str, booking_user_uuid: str, alert: str) -> bool:
        await asyncio.sleep(0)
        key = (booking_uid, booking_user_uuid)
        row = self.booking_rows.get(key)
        if row is None or alert in row.admin_alerts:
            return False
        self.booking_rows[key] = replace(row, admin_alerts=(*row.admin_alerts, alert))
        return True

    async def close_booking_state(
        self,
        *,
        booking_uid: str,
        booking_user_uuid: str,
        reason: str,
        now: datetime,
        detail: str | None = None,
    ) -> None:
        await asyncio.sleep(0)
        moment = _require_aware(now)
        key = (booking_uid, booking_user_uuid)
        row = self.booking_rows.get(key)
        if row is None or row.closed_at is not None:
            return
        self.booking_rows[key] = replace(row, closed_at=moment, closed_reason=reason, closed_detail=detail)

    async def unfinished_transfers(self) -> list[ClubTransferDTO]:
        await asyncio.sleep(0)
        rows = [
            row
            for row in self.transfers.values()
            if row.status == "open" or (row.status == "reassigned" and row.completed_at is None)
        ]
        return sorted(rows, key=lambda row: (*_checked_first(row.last_checked_at), row.created_at, row.attempt_key))

    async def unfinished_transfers_for_booking(self, *, booking_uid: str) -> list[ClubTransferDTO]:
        await asyncio.sleep(0)
        rows = [
            row
            for row in self.transfers.values()
            if row.booking_uid == booking_uid and row.status == "reassigned" and row.completed_at is None
        ]
        return sorted(rows, key=lambda row: (row.result_version or 0, row.created_at, row.attempt_key))

    def _open_transfer(self, booking_uid: str) -> ClubTransferDTO | None:
        # Synchronous on purpose: a check-then-write must not yield in between, or two callers both pass.
        return next(
            (row for row in self.transfers.values() if row.booking_uid == booking_uid and row.status == "open"),
            None,
        )

    async def open_transfer_for_booking(self, *, booking_uid: str) -> ClubTransferDTO | None:
        await asyncio.sleep(0)
        return self._open_transfer(booking_uid)

    async def insert_transfer(self, *, transfer: ClubTransferDTO) -> None:
        await asyncio.sleep(0)
        stored = _utc_fields(transfer)
        # No await from here to the write: the checks and the insert are atomic, like the database's indexes.
        if transfer.attempt_key in self.transfers:
            msg = f"Transfer {transfer.attempt_key} exists already"
            raise ClubTransferConflictError(msg)
        if transfer.status == "open" and self._open_transfer(transfer.booking_uid):
            msg = f"Booking {transfer.booking_uid} has an open transfer already"
            raise ClubTransferConflictError(msg)
        self.transfers[transfer.attempt_key] = stored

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
        await asyncio.sleep(0)
        if status not in TRANSFER_FINAL_STATUSES:
            msg = f"Transfer cannot be finished with status {status!r}: not a final status"
            raise ValueError(msg)
        moment = _require_aware(now)
        row = self.transfers.get(attempt_key)
        if row is None or row.status != "open":
            return False
        self.transfers[attempt_key] = replace(
            row,
            status=status,
            reason=reason,
            to_user_uuid=to_user_uuid,
            result_version=result_version,
            finished_at=moment,
        )
        return True

    async def latest_transfer_for_booking(self, *, booking_uid: str) -> ClubTransferDTO | None:
        await asyncio.sleep(0)
        rows = [row for row in self.transfers.values() if row.booking_uid == booking_uid]
        return max(rows, key=lambda row: (row.created_at, row.attempt_key), default=None)

    async def transfer_by_key(self, *, attempt_key: str) -> ClubTransferDTO | None:
        await asyncio.sleep(0)
        return self.transfers.get(attempt_key)

    async def transfer_by_result(self, *, booking_uid: str, result_version: int) -> ClubTransferDTO | None:
        await asyncio.sleep(0)
        rows = [
            row
            for row in self.transfers.values()
            if row.booking_uid == booking_uid and row.status == "reassigned" and row.result_version == result_version
        ]
        return min(rows, key=lambda row: (row.created_at, row.attempt_key), default=None)

    async def mark_transfer(self, *, attempt_key: str, field: TransferMark, now: datetime) -> None:
        await asyncio.sleep(0)
        if field not in TRANSFER_MARKS:
            msg = f"Unknown transfer mark {field!r}"
            raise ValueError(msg)
        moment = _require_aware(now)
        row = self.transfers.get(attempt_key)
        if row is None or getattr(row, field) is not None:
            return
        self.transfers[attempt_key] = replace(row, **{field: moment})

    async def skip_stale_transfer(self, *, attempt_key: str) -> None:
        await asyncio.sleep(0)
        row = self.transfers.get(attempt_key)
        if row is not None:
            self.transfers[attempt_key] = replace(row, skipped_stale=True)

    async def defer_reassign(self, *, booking_uid: str, assignment_version: int, now: datetime) -> None:
        await asyncio.sleep(0)
        moment = _require_aware(now)
        row = self.pending.get(booking_uid)
        if row is not None and row.assignment_version >= assignment_version:
            return
        self.pending[booking_uid] = PendingReassignDTO(booking_uid, assignment_version, moment)

    async def pending_reassigns(self) -> list[PendingReassignDTO]:
        await asyncio.sleep(0)
        return sorted(
            self.pending.values(),
            key=lambda row: (*_checked_first(row.last_checked_at), row.created_at, row.booking_uid),
        )

    async def touch_transfer_check(self, *, attempt_key: str, now: datetime) -> None:
        await asyncio.sleep(0)
        moment = _require_aware(now)
        row = self.transfers.get(attempt_key)
        if row is not None:
            self.transfers[attempt_key] = replace(row, last_checked_at=moment)

    async def touch_pending_reassign(self, *, booking_uid: str, now: datetime) -> None:
        await asyncio.sleep(0)
        moment = _require_aware(now)
        row = self.pending.get(booking_uid)
        if row is not None:
            self.pending[booking_uid] = replace(row, last_checked_at=moment)

    async def clear_pending_reassign(self, *, booking_uid: str, processed_version: int) -> None:
        await asyncio.sleep(0)
        row = self.pending.get(booking_uid)
        if row is not None and row.assignment_version <= processed_version:
            del self.pending[booking_uid]

    async def complete_transfer(self, *, attempt_key: str, now: datetime) -> None:
        await asyncio.sleep(0)
        moment = _require_aware(now)
        row = self.transfers.get(attempt_key)
        if row is None or row.completed_at is not None:
            return
        self.transfers[attempt_key] = replace(row, completed_at=moment)


@dataclass(frozen=True, slots=True)
class ReassignCall:
    method: str
    arguments: dict[str, Any]


ReassignAnswer = ReassignOutcomeDTO | Exception


class FakeBookingReassignClient(IBookingReassignClient):
    """Scriptable booking hand-over client that records every call.

    `reassign` answers come from a queue per attempt key (`script_reassign(..., key=...)`) or, without a key,
    from one queue in call order; each answer is used once. `result` and `cancel` answers are set per key with
    `set_result` / `set_cancel`, independently of what `reassign` raised, so a test can model a lost HTTP answer
    of a transfer the booking system did perform. The last answer of a key sticks. An unscripted call raises
    AssertionError, so a test never relies on an answer it did not choose.
    tests/test_fake_booking_reassign.py keeps the signatures in step with the Protocol.
    """

    def __init__(self) -> None:
        self.calls: list[ReassignCall] = []
        self._reassign_queue: list[ReassignAnswer] = []
        self._reassign_by_key: dict[str, list[ReassignAnswer]] = {}
        self._results: dict[str, list[ReassignAnswer]] = {}
        self._cancels: dict[str, list[ReassignAnswer]] = {}
        self._completes: dict[str, list[ReassignAnswer]] = {}
        self._complete_default: ReassignOutcomeDTO | None = None

    def script_reassign(self, *answers: ReassignAnswer, key: str | None = None) -> None:
        self._check_scripted("reassign", answers)
        if key is None:
            self._reassign_queue.extend(answers)
            return
        self._reassign_by_key.setdefault(key, []).extend(answers)

    def set_result(self, key: str, *answers: ReassignAnswer) -> None:
        self._check_scripted("result", answers)
        self._results[key] = list(answers)

    def set_cancel(self, key: str, *answers: ReassignAnswer) -> None:
        self._check_scripted("cancel", answers)
        self._cancels[key] = list(answers)

    def set_complete(self, key: str, *answers: ReassignAnswer) -> None:
        """Script the answers to `complete` for a key; the last one repeats.

        An unscripted call raises AssertionError, unless the environment of the test chose a default with
        `answer_unscripted_complete`: tests of the completion script every answer they depend on.
        """
        self._check_scripted("complete", answers)
        self._completes[key] = list(answers)

    def answer_unscripted_complete(self, answer: ReassignOutcomeDTO | None) -> None:
        """Choose what `complete` answers for a key nobody scripted; None (the start state) makes it an AssertionError.

        The club environment of the tests answers like an ordinary fork (the recorded change, no `completion`),
        so tests that are not about the completion need no script; the completion tests switch it off.
        """
        self._complete_default = answer

    async def reassign(
        self,
        *,
        booking_uid: str,
        expected_host_uuid: str,
        expected_start: datetime,
        expected_version: int,
        attempt_key: str,
    ) -> ReassignOutcomeDTO:
        await asyncio.sleep(0)
        check_expected_start(expected_start)
        check_attempt_key(attempt_key, booking_uid=booking_uid)
        self.calls.append(
            ReassignCall(
                method="reassign",
                arguments={
                    "booking_uid": booking_uid,
                    "expected_host_uuid": expected_host_uuid,
                    "expected_start": expected_start,
                    "expected_version": expected_version,
                    "attempt_key": attempt_key,
                },
            ),
        )
        # A key with its own script never falls back to the call-order queue, even when it ran out.
        queue = self._reassign_by_key.get(attempt_key, self._reassign_queue)
        assert queue, f"reassign for {attempt_key} is not scripted"
        return self._answer(queue.pop(0))

    async def result(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        await asyncio.sleep(0)
        check_attempt_key(attempt_key)
        self.calls.append(ReassignCall(method="result", arguments={"attempt_key": attempt_key}))
        return self._answer(self._sticky(self._results, attempt_key, "result"))

    async def cancel(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        await asyncio.sleep(0)
        check_attempt_key(attempt_key)
        self.calls.append(ReassignCall(method="cancel", arguments={"attempt_key": attempt_key}))
        return self._answer(self._sticky(self._cancels, attempt_key, "cancel"))

    async def complete(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        await asyncio.sleep(0)
        check_attempt_key(attempt_key)
        self.calls.append(ReassignCall(method="complete", arguments={"attempt_key": attempt_key}))
        if attempt_key not in self._completes and self._complete_default is not None:
            return self._complete_default
        return self._answer(self._sticky(self._completes, attempt_key, "complete"))

    @staticmethod
    def _check_scripted(method: str, answers: tuple[ReassignAnswer, ...]) -> None:
        for answer in answers:
            if isinstance(answer, Exception):
                continue
            allowed = ALLOWED_OUTCOMES[method]
            assert answer.outcome in allowed, f"the booking system never answers {answer.outcome} to {method}"

    @staticmethod
    def _sticky(answers: dict[str, list[ReassignAnswer]], key: str, method: str) -> ReassignAnswer:
        queue = answers.get(key)
        assert queue, f"{method} for {key} is not scripted"
        if len(queue) > 1:
            return queue.pop(0)
        return queue[0]

    @staticmethod
    def _answer(answer: ReassignAnswer) -> ReassignOutcomeDTO:
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeClubAccessClient(IClubAccessClient):
    """Scriptable club client: the snapshot and every point check are set by the test and each call is recorded.

    An answer may be an Exception (raised, like ClubAccessError). A call nobody scripted raises AssertionError,
    so a test never relies on an answer it did not choose; `check` answers `None` only when scripted so (the 404).
    """

    def __init__(self) -> None:
        self.snapshot_calls = 0
        self.check_calls: list[str] = []
        self._snapshot: ClubSnapshotDTO | Exception | None = None
        self._checks: dict[str, ClubAccessDTO | Exception | None] = {}

    def set_snapshot(self, answer: ClubSnapshotDTO | Exception) -> None:
        if isinstance(answer, ClubSnapshotDTO):
            uuids = [item.booking_user_uuid.lower() for item in answer.items]
            assert len(set(uuids)) == len(uuids), "the real client rejects a snapshot with duplicate uuids"
        self._snapshot = answer

    def set_check(self, booking_user_uuid: str, answer: ClubAccessDTO | Exception | None) -> None:
        if isinstance(answer, ClubAccessDTO):
            assert answer.booking_user_uuid.lower() == booking_user_uuid.lower(), (
                "the real client rejects an answer about another user"
            )
        self._checks[booking_user_uuid.lower()] = answer

    async def snapshot(self) -> ClubSnapshotDTO:
        await asyncio.sleep(0)
        self.snapshot_calls += 1
        assert self._snapshot is not None, "snapshot is not scripted"
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return self._snapshot

    async def check(self, *, booking_user_uuid: str) -> ClubAccessDTO | None:
        await asyncio.sleep(0)
        self.check_calls.append(booking_user_uuid)
        key = booking_user_uuid.lower()
        assert key in self._checks, f"check of {booking_user_uuid} is not scripted"
        answer = self._checks[key]
        if isinstance(answer, Exception):
            raise answer
        if answer is not None and answer.generated_at is None and isinstance(self._snapshot, ClubSnapshotDTO):
            # Like the real client, every answer has a time; unless the test chose one it is that of the snapshot.
            return replace(answer, generated_at=self._snapshot.generated_at)
        return answer


@dataclass(frozen=True, slots=True)
class SentMessage:
    chat_id: int | None
    text: str


@dataclass(frozen=True, slots=True)
class NewOrganizerCall:
    user: ClubUserDTO
    booking: BookingDTO
    meeting_url: str
    telegram: bool
    email: bool


class FakeNotificationController(INotificationController):
    """Notification controller for the club step tests: records what it sends, answers as scripted.

    Only `send_to_chat` and `notify_new_organizer` work; the other methods of the Protocol raise
    NotImplementedError, so a test fails loudly when code under test starts using one of them.
    Answers come from a queue per method (`script_send_to_chat`, `script_new_organizer`); an Exception is raised,
    and once the queue is empty the answer is the success one. tests/test_fake_notification_controller.py
    keeps the signatures in step with the Protocol.
    """

    def __init__(self) -> None:
        self.sent: list[SentMessage] = []
        self.new_organizer_calls: list[NewOrganizerCall] = []
        self._send_answers: list[ChatSendOutcome | Exception] = []
        self._new_organizer_answers: list[NewOrganizerDeliveryDTO | Exception] = []

    def script_send_to_chat(self, *answers: ChatSendOutcome | Exception) -> None:
        self._send_answers.extend(answers)

    def script_new_organizer(self, *answers: NewOrganizerDeliveryDTO | Exception) -> None:
        self._new_organizer_answers.extend(answers)

    async def notify_organizer(
        self,
        user: UserDTO,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
        *,
        telegram: bool = True,
        email: bool = True,
    ) -> NewOrganizerDeliveryDTO:
        raise NotImplementedError

    async def notify_organizer_telegram(
        self,
        *,
        user: UserDTO,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
    ) -> None:
        raise NotImplementedError

    async def notify_client(
        self,
        booking: BookingDTO,
        trigger_event: TriggerEvent,
        meeting_url: str | None = None,
        refund: CancellationRefund | None = None,
    ) -> None:
        raise NotImplementedError

    async def notify_client_booking_rejected(
        self,
        *,
        booking: BookingDTO,
        available_from: datetime,
        previous_meeting_dates: list[datetime],
        rejection_type: str | None,
        active_booking_start: datetime | None,
    ) -> None:
        raise NotImplementedError

    async def notify_admins(self, text: str) -> bool:
        raise NotImplementedError

    async def send_to_chat(
        self,
        *,
        chat_id: int | None,
        text: str,
        final_on_refusal: bool = False,  # noqa: ARG002 - the fake answers as scripted
    ) -> ChatSendOutcome:
        await asyncio.sleep(0)
        self.sent.append(SentMessage(chat_id=chat_id, text=text))
        if not self._send_answers:
            return "delivered"
        answer = self._send_answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def notify_new_organizer(
        self,
        *,
        user: ClubUserDTO,
        booking: BookingDTO,
        meeting_url: str,
        telegram: bool = True,
        email: bool = True,
    ) -> NewOrganizerDeliveryDTO:
        await asyncio.sleep(0)
        self.new_organizer_calls.append(
            NewOrganizerCall(user=user, booking=booking, meeting_url=meeting_url, telegram=telegram, email=email),
        )
        if not self._new_organizer_answers:
            return NewOrganizerDeliveryDTO(
                telegram="delivered" if telegram else "skipped",
                email="sent" if email else "skipped",
            )
        answer = self._new_organizer_answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeMeetingController:
    """The two lock-free meeting calls the club hand-over uses, scriptable, with a record of every call.

    `script_reassign` queues answers of `reassign_organizer_locked` (a link, None or an Exception); `script_link`
    queues answers of `published_link_locked`. Once a queue is empty the answer is the success one: a link, and a
    "ready" link. `calls` holds `(method, booking_uid)` in call order.
    """

    def __init__(self, *, link: str = "https://short.test/booking-link") -> None:
        self.link = link
        self.calls: list[tuple[str, str]] = []
        self._reassign_answers: list[str | None | Exception] = []
        self._link_answers: list[PublishedLinkDTO | Exception] = []

    def script_reassign(self, *answers: str | None | Exception) -> None:
        self._reassign_answers.extend(answers)

    def script_link(self, *answers: PublishedLinkDTO | Exception) -> None:
        self._link_answers.extend(answers)

    async def reassign_organizer_locked(self, *, booking: BookingDTO) -> str | None:
        await asyncio.sleep(0)
        self.calls.append(("reassign_organizer_locked", booking.uid))
        if not self._reassign_answers:
            return self.link
        answer = self._reassign_answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def published_link_locked(self, *, booking: BookingDTO) -> PublishedLinkDTO:
        await asyncio.sleep(0)
        self.calls.append(("published_link_locked", booking.uid))
        if not self._link_answers:
            return PublishedLinkDTO(state="ready", url=self.link)
        answer = self._link_answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
