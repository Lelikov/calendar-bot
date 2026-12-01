import json
from datetime import UTC, datetime

from app.dtos import (
    CleanupActionDTO,
    CleanupKind,
    HostWindowDTO,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
    ZoomRegistrantDTO,
)
from app.interfaces.sql import ISqlExecutor
from app.interfaces.zoom import IZoomMeetingDatabaseAdapter


_COLUMNS = """
    id, booking_uid, zoom_meeting_id, host_user_id, window_start, window_end,
    organizer_registrant_id, organizer_join_url, organizer_email,
    client_registrant_id, client_join_url, client_email,
    status, links_published_at, pending_cleanup, attempts, last_error, updated_at, version
"""


def _utc(value: datetime) -> datetime:
    # asyncpg may hand timestamps back naive; they are always UTC here.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _utc_or_none(value: datetime | None) -> datetime | None:
    return None if value is None else _utc(value)


class ZoomMeetingDatabaseAdapter(IZoomMeetingDatabaseAdapter):
    """Storage for Zoom meetings and the host windows they occupy.

    Kept apart from BookingDatabaseAdapter: that one reads Cal.com's tables, while
    zoom_meeting belongs to this service (see migrations/002_zoom_meeting.sql). The only
    exception is the repair query, which has to join Cal.com's Booking table.
    """

    def __init__(self, sql: ISqlExecutor) -> None:
        self.sql = sql

    async def get_active_windows(
        self,
        *,
        start: datetime,
        end: datetime,
        exclude_booking_uid: str | None = None,
    ) -> list[HostWindowDTO]:
        query = """
                SELECT booking_uid, host_user_id, window_start, window_end
                FROM zoom_meeting
                WHERE status IN ('pending', 'scheduled')
                  AND window_start < :end
                  AND window_end > :start
                  AND (CAST(:exclude_booking_uid AS text) IS NULL OR booking_uid <> :exclude_booking_uid)
                """
        rows = await self.sql.fetch_all(
            query,
            {"start": start, "end": end, "exclude_booking_uid": exclude_booking_uid},
        )
        return [
            HostWindowDTO(
                booking_uid=row["booking_uid"],
                host_user_id=row["host_user_id"],
                window_start=_utc(row["window_start"]),
                window_end=_utc(row["window_end"]),
            )
            for row in rows
        ]

    async def insert_pending(
        self,
        *,
        booking_uid: str,
        host_user_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> ZoomMeetingDTO:
        query = f"""
                INSERT INTO zoom_meeting (booking_uid, host_user_id, window_start, window_end, status)
                VALUES (:booking_uid, :host_user_id, :window_start, :window_end, 'pending')
                RETURNING {_COLUMNS}
                """  # noqa: S608
        row = await self.sql.execute_returning(
            query,
            {
                "booking_uid": booking_uid,
                "host_user_id": host_user_id,
                "window_start": window_start,
                "window_end": window_end,
            },
        )
        if row is None:
            msg = f"Insert of zoom_meeting for booking {booking_uid} returned no row"
            raise RuntimeError(msg)
        return self._to_dto(row)

    async def insert_without_host(
        self,
        *,
        booking_uid: str,
        status: ZoomMeetingStatus,
        window_start: datetime,
        window_end: datetime,
    ) -> ZoomMeetingDTO | None:
        """Insert a row with no host and no meeting unless the booking has a row already; None in that case."""
        query = f"""
                INSERT INTO zoom_meeting (booking_uid, host_user_id, window_start, window_end, status)
                VALUES (:booking_uid, NULL, :window_start, :window_end, :status)
                ON CONFLICT (booking_uid) DO NOTHING
                RETURNING {_COLUMNS}
                """  # noqa: S608
        row = await self.sql.execute_returning(
            query,
            {
                "booking_uid": booking_uid,
                "status": status.value,
                "window_start": window_start,
                "window_end": window_end,
            },
        )
        return self._to_dto(row) if row else None

    async def get_by_booking_uid(self, booking_uid: str) -> ZoomMeetingDTO | None:
        query = f"SELECT {_COLUMNS} FROM zoom_meeting WHERE booking_uid = :booking_uid"  # noqa: S608
        row = await self.sql.fetch_one(query, {"booking_uid": booking_uid})
        return self._to_dto(row) if row else None

    async def get_by_zoom_meeting_id(self, zoom_meeting_id: int) -> ZoomMeetingDTO | None:
        query = f"SELECT {_COLUMNS} FROM zoom_meeting WHERE zoom_meeting_id = :zoom_meeting_id"  # noqa: S608
        row = await self.sql.fetch_one(query, {"zoom_meeting_id": zoom_meeting_id})
        return self._to_dto(row) if row else None

    async def update(self, meeting: ZoomMeetingDTO, *, expected_status: ZoomMeetingStatus) -> ZoomMeetingDTO | None:
        """Write all mutable columns if the row is still in expected_status and at the version it was read at.

        booking_uid, host and window change too: a reschedule moves the row to the new booking.
        Returns the stored row with its new version, or None when someone else moved the meeting on.
        """
        query = f"""
                UPDATE zoom_meeting
                SET booking_uid             = :booking_uid,
                    host_user_id            = :host_user_id,
                    window_start            = :window_start,
                    window_end              = :window_end,
                    zoom_meeting_id         = :zoom_meeting_id,
                    organizer_registrant_id = :organizer_registrant_id,
                    organizer_join_url      = :organizer_join_url,
                    organizer_email         = :organizer_email,
                    client_registrant_id    = :client_registrant_id,
                    client_join_url         = :client_join_url,
                    client_email            = :client_email,
                    status                  = :status,
                    links_published_at      = :links_published_at,
                    pending_cleanup         = CAST(:pending_cleanup AS jsonb),
                    attempts                = :attempts,
                    last_error              = :last_error,
                    closed_at               = CASE WHEN CAST(:status AS text) = 'closed'
                                           THEN COALESCE(closed_at, now()) END,
                    updated_at              = now(),
                    version                 = version + 1
                WHERE id = :id
                  AND status = :expected_status
                  AND version = :version
                RETURNING {_COLUMNS}
                """  # noqa: S608
        organizer, client = meeting.organizer, meeting.client
        row = await self.sql.execute_returning(
            query,
            {
                "id": meeting.id,
                "expected_status": expected_status.value,
                "version": meeting.version,
                "booking_uid": meeting.booking_uid,
                "host_user_id": meeting.host_user_id,
                "window_start": meeting.window_start,
                "window_end": meeting.window_end,
                "zoom_meeting_id": meeting.zoom_meeting_id,
                "organizer_registrant_id": organizer.registrant_id if organizer else None,
                "organizer_join_url": organizer.join_url if organizer else None,
                "organizer_email": organizer.email if organizer else None,
                "client_registrant_id": client.registrant_id if client else None,
                "client_join_url": client.join_url if client else None,
                "client_email": client.email if client else None,
                "status": meeting.status.value,
                "links_published_at": meeting.links_published_at,
                "pending_cleanup": self._dump_cleanup(meeting.pending_cleanup),
                "attempts": meeting.attempts,
                "last_error": meeting.last_error,
            },
        )
        return self._to_dto(row) if row else None

    async def get_due_for_close(self, *, now: datetime) -> list[ZoomMeetingDTO]:
        query = f"""
                SELECT {_COLUMNS} FROM zoom_meeting
                WHERE status = 'scheduled' AND window_end <= :now
                ORDER BY window_end
                """  # noqa: S608
        return await self._fetch_meetings(query, {"now": now})

    async def get_in_window(self, *, now: datetime) -> list[ZoomMeetingDTO]:
        query = f"""
                SELECT {_COLUMNS} FROM zoom_meeting
                WHERE status = 'scheduled' AND window_start <= :now AND window_end > :now
                ORDER BY window_start
                """  # noqa: S608
        return await self._fetch_meetings(query, {"now": now})

    async def get_expired_pending(self, *, now: datetime) -> list[ZoomMeetingDTO]:
        """Pending rows whose window is over: the booking never got a meeting."""
        query = f"""
                SELECT {_COLUMNS} FROM zoom_meeting
                WHERE status = 'pending' AND window_end <= :now
                ORDER BY window_end
                """  # noqa: S608
        return await self._fetch_meetings(query, {"now": now})

    async def get_with_pending_cleanup(self) -> list[ZoomMeetingDTO]:
        query = f"""
                SELECT {_COLUMNS} FROM zoom_meeting
                WHERE pending_cleanup <> '[]'::jsonb
                ORDER BY id
                """  # noqa: S608
        return await self._fetch_meetings(query, {})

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
        """Find accepted bookings that have no usable Zoom meeting yet.

        Booking timestamps are `timestamp` without time zone (UTC), so the bounds are
        converted to match them. A booking changed less than the settle delay ago (e.g. a reschedule or a
        reassignment whose webhook is still running) is left to its webhook; Cal.com may leave updatedAt NULL.
        A booking that starts soon waits the shorter, urgent delay: five minutes may be all the time there is.

        A booking without a row is taken only when it was made under Zoom (created_from): an older one is the
        migration script's (scripts/migrate_to_zoom.py), which keeps the short links people already have and leaves
        some to be migrated by hand. A row with last_error is one of our own failed attempts, not a webhook at
        work: writing the failure touched updated_at, and waiting for it to settle would retry every five minutes,
        not every one.
        """
        query = """
                SELECT b.uid
                FROM public."Booking" b
                         LEFT JOIN zoom_meeting zm ON zm.booking_uid = b.uid
                WHERE b.status = 'accepted'
                  AND b."startTime" >= (CAST(:starting_from AS timestamptz) AT TIME ZONE 'UTC')
                  AND b."startTime" + interval '54 minutes' > (CAST(:now AS timestamptz) AT TIME ZONE 'UTC')
                  AND (
                    b."createdAt" < (CAST(:settled_before AS timestamptz) AT TIME ZONE 'UTC')
                        OR (
                        b."startTime" < (CAST(:urgent_starting_before AS timestamptz) AT TIME ZONE 'UTC')
                            AND b."createdAt" < (CAST(:urgent_settled_before AS timestamptz) AT TIME ZONE 'UTC')
                        )
                    )
                  AND (
                    b."updatedAt" IS NULL
                        OR b."updatedAt" < (CAST(:settled_before AS timestamptz) AT TIME ZONE 'UTC')
                        OR (
                        b."startTime" < (CAST(:urgent_starting_before AS timestamptz) AT TIME ZONE 'UTC')
                            AND b."updatedAt" < (CAST(:urgent_settled_before AS timestamptz) AT TIME ZONE 'UTC')
                        )
                    )
                  AND (
                    (
                        zm.id IS NULL
                            AND b."createdAt" >= (CAST(:created_from AS timestamptz) AT TIME ZONE 'UTC')
                            -- JITSI-FALLBACK: a booking made on the Jitsi path carries its own uid under this key.
                            AND b.metadata ->> 'jitsiMeetingFor' IS DISTINCT FROM b.uid
                        )
                        OR (
                        (
                            zm.updated_at < :settled_before
                                OR zm.last_error IS NOT NULL
                                OR (
                                b."startTime" < (CAST(:urgent_starting_before AS timestamptz) AT TIME ZONE 'UTC')
                                    AND zm.updated_at < :urgent_settled_before
                                )
                            )
                            AND (
                            zm.status = 'pending'
                                OR (zm.status = 'scheduled' AND zm.links_published_at IS NULL)
                            )
                        )
                    )
                ORDER BY b."startTime"
                """
        rows = await self.sql.fetch_all(
            query,
            {
                "now": now,
                "settled_before": settled_before,
                "urgent_starting_before": urgent_starting_before,
                "urgent_settled_before": urgent_settled_before,
                "starting_from": starting_from,
                "created_from": created_from,
            },
        )
        return [row["uid"] for row in rows]

    async def _fetch_meetings(self, query: str, values: dict) -> list[ZoomMeetingDTO]:
        rows = await self.sql.fetch_all(query, values)
        return [self._to_dto(row) for row in rows]

    @staticmethod
    def _dump_cleanup(actions: tuple[CleanupActionDTO, ...]) -> str:
        payload = []
        for action in actions:
            item: dict[str, object] = {
                "kind": action.kind.value,
                "zoom_meeting_id": action.zoom_meeting_id,
                "queued_at": action.queued_at.isoformat(),
            }
            if action.registrant_id is not None:
                item["registrant_id"] = action.registrant_id
            if action.email is not None:
                item["email"] = action.email
            payload.append(item)
        return json.dumps(payload)

    @staticmethod
    def _load_cleanup(raw: str | list | None) -> tuple[CleanupActionDTO, ...]:
        # Depending on the driver codec, jsonb arrives either decoded or as a string.
        items = json.loads(raw) if isinstance(raw, str) else (raw or [])
        return tuple(
            CleanupActionDTO(
                kind=CleanupKind(item["kind"]),
                zoom_meeting_id=item["zoom_meeting_id"],
                queued_at=_utc(datetime.fromisoformat(item["queued_at"])),
                registrant_id=item.get("registrant_id"),
                email=item.get("email"),
            )
            for item in items
        )

    @staticmethod
    def _registrant(row: dict, *, prefix: str) -> ZoomRegistrantDTO | None:
        registrant_id = row[f"{prefix}_registrant_id"]
        if registrant_id is None:
            return None
        return ZoomRegistrantDTO(
            registrant_id=registrant_id,
            join_url=row[f"{prefix}_join_url"],
            email=row[f"{prefix}_email"],
        )

    @classmethod
    def _to_dto(cls, row: dict) -> ZoomMeetingDTO:
        return ZoomMeetingDTO(
            id=row["id"],
            booking_uid=row["booking_uid"],
            host_user_id=row["host_user_id"],
            window_start=_utc(row["window_start"]),
            window_end=_utc(row["window_end"]),
            status=ZoomMeetingStatus(row["status"]),
            zoom_meeting_id=row["zoom_meeting_id"],
            organizer=cls._registrant(row, prefix="organizer"),
            client=cls._registrant(row, prefix="client"),
            links_published_at=_utc_or_none(row["links_published_at"]),
            pending_cleanup=cls._load_cleanup(row["pending_cleanup"]),
            attempts=row["attempts"],
            last_error=row["last_error"],
            updated_at=_utc_or_none(row["updated_at"]),
            version=row["version"],
        )
