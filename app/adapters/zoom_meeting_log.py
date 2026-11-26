import json
from datetime import UTC, datetime

from app.dtos import MeetingLogEntryDTO, MeetingSessionDTO, MeetingSessionEventDTO
from app.interfaces.sql import ISqlExecutor
from app.interfaces.zoom import IMeetingLogDatabaseAdapter


def _utc(value: datetime) -> datetime:
    # asyncpg may hand timestamps back naive; they are always UTC here.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


REPLACE_ON_CONFLICT = """
    ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO UPDATE
    SET occurred_at    = EXCLUDED.occurred_at,
        data           = EXCLUDED.data,
        role           = EXCLUDED.role,
        -- A later write that could not find the owner must not erase the one already known.
        booking_uid    = COALESCE(EXCLUDED.booking_uid, zoom_meeting_log.booking_uid),
        meeting_row_id = COALESCE(EXCLUDED.meeting_row_id, zoom_meeting_log.meeting_row_id),
        updated_at     = now()
    """

COUNT_ON_CONFLICT = """
    ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO UPDATE
    SET data       = zoom_meeting_log.data || jsonb_build_object(
            'count', COALESCE((zoom_meeting_log.data ->> 'count')::int, 1) + 1,
            'last_at', EXCLUDED.data -> 'last_at'),
        updated_at = now()
    """


def _upsert_clause(entry: MeetingLogEntryDTO) -> str:
    if entry.dedup_key is None:
        return ""
    return COUNT_ON_CONFLICT if entry.count_repeats else REPLACE_ON_CONFLICT


class ZoomMeetingLogDatabaseAdapter(IMeetingLogDatabaseAdapter):
    """Storage for the chronological log of Zoom meetings (see migrations/003_zoom_meeting_log.sql)."""

    def __init__(self, sql: ISqlExecutor) -> None:
        self.sql = sql

    async def add(self, entry: MeetingLogEntryDTO) -> None:
        """Insert an entry; one with a dedup_key replaces the earlier entry that has the same key.

        With count_repeats the earlier entry stays as it was and only counts the repeat: a failure retried every
        minute during an outage is one entry with its first time, the number of failures and the latest time.
        """
        upsert = _upsert_clause(entry)
        query = f"""
                INSERT INTO zoom_meeting_log (meeting_row_id, booking_uid, zoom_meeting_id, meeting_uuid, occurred_at,
                                              source, kind, role, participant_uuid, participant_user_id, dedup_key,
                                              data)
                VALUES (:meeting_row_id, :booking_uid, :zoom_meeting_id, :meeting_uuid, :occurred_at,
                        :source, :kind, :role, :participant_uuid, :participant_user_id, :dedup_key,
                        CAST(:data AS jsonb))
                {upsert}
                """  # noqa: S608
        await self.sql.execute(
            query,
            {
                "meeting_row_id": entry.meeting_row_id,
                "booking_uid": entry.booking_uid,
                "zoom_meeting_id": entry.zoom_meeting_id,
                "meeting_uuid": entry.meeting_uuid,
                "occurred_at": entry.occurred_at,
                "source": entry.source.value,
                "kind": entry.kind,
                "role": entry.role,
                "participant_uuid": entry.participant_uuid,
                "participant_user_id": entry.participant_user_id,
                "dedup_key": entry.dedup_key,
                "data": json.dumps(entry.data, default=str),
            },
        )

    async def find_owner(self, zoom_meeting_id: int) -> tuple[int | None, str | None]:
        """(meeting_row_id, booking_uid) from the newest entry of this Zoom meeting that knows its row."""
        query = """
                SELECT meeting_row_id, booking_uid
                FROM zoom_meeting_log
                WHERE zoom_meeting_id = :zoom_meeting_id
                  AND meeting_row_id IS NOT NULL
                ORDER BY occurred_at DESC, id DESC
                LIMIT 1
                """
        row = await self.sql.fetch_one(query, {"zoom_meeting_id": zoom_meeting_id})
        if row is None:
            return None, None
        return row["meeting_row_id"], row["booking_uid"]

    async def get_session_uuids(self, zoom_meeting_id: int) -> list[str]:
        """Sessions the meeting is known by; a collection pass counts, it may have found the uuid by numeric ID."""
        query = """
                SELECT DISTINCT meeting_uuid
                FROM zoom_meeting_log
                WHERE zoom_meeting_id = :zoom_meeting_id
                  AND kind IN ('meeting_started', 'connection', 'meeting_ended', 'qos_collect_pass')
                  AND meeting_uuid IS NOT NULL
                ORDER BY meeting_uuid
                """
        rows = await self.sql.fetch_all(query, {"zoom_meeting_id": zoom_meeting_id})
        return [row["meeting_uuid"] for row in rows]

    async def get_sessions_to_collect(
        self,
        *,
        ended_after: datetime,
        ended_before: datetime,
    ) -> list[MeetingSessionDTO]:
        """Meetings that ended in (ended_after, ended_before] and whose sessions are not all collected yet.

        A meeting is collected once every session it is known by has a qos_collected entry; one with no
        known session yet is still waiting for its first webhook or collection pass, unless the collection gave
        up on it (qos_collected with dedup_key collected:meeting:{zoom_meeting_id}). The uuid of meeting_ended
        counts as a session too, so a missed meeting_started cannot keep a collected meeting here forever.

        Only ends after ended_after are read: whatever is still not collected by then drops out instead of being
        asked about forever, and the query reads the candidates' entries, not the whole history.
        """
        query = """
                WITH ended AS (SELECT zoom_meeting_id,
                                      MIN(occurred_at)                                           AS ended_at,
                                      MAX(meeting_uuid) FILTER (WHERE kind = 'meeting_ended')    AS meeting_uuid
                               FROM zoom_meeting_log
                               WHERE kind IN ('meeting_ended', 'meeting_closed')
                                 AND zoom_meeting_id IS NOT NULL
                                 AND occurred_at > :ended_after
                                 AND occurred_at <= :ended_before
                               GROUP BY zoom_meeting_id),
                     sessions AS (SELECT DISTINCT l.zoom_meeting_id, l.meeting_uuid
                                  FROM zoom_meeting_log l
                                  WHERE l.zoom_meeting_id IN (SELECT zoom_meeting_id FROM ended)
                                    AND l.kind IN ('meeting_started', 'connection', 'meeting_ended',
                                                   'qos_collect_pass')
                                    AND l.meeting_uuid IS NOT NULL)
                SELECT o.meeting_row_id, o.booking_uid, e.zoom_meeting_id, e.meeting_uuid, e.ended_at
                FROM ended e
                         LEFT JOIN LATERAL (SELECT meeting_row_id, booking_uid
                                            FROM zoom_meeting_log
                                            WHERE zoom_meeting_id = e.zoom_meeting_id
                                              AND meeting_row_id IS NOT NULL
                                            ORDER BY occurred_at DESC, id DESC
                                            LIMIT 1) o ON TRUE
                WHERE (NOT EXISTS (SELECT 1 FROM sessions s WHERE s.zoom_meeting_id = e.zoom_meeting_id)
                    AND NOT EXISTS (SELECT 1
                                    FROM zoom_meeting_log c
                                    WHERE c.kind = 'qos_collected'
                                      AND c.dedup_key = 'collected:meeting:' || e.zoom_meeting_id))
                   OR EXISTS (SELECT 1
                              FROM sessions s
                              WHERE s.zoom_meeting_id = e.zoom_meeting_id
                                AND NOT EXISTS (SELECT 1
                                                FROM zoom_meeting_log c
                                                WHERE c.kind = 'qos_collected'
                                                  AND c.dedup_key = 'collected:' || s.meeting_uuid))
                ORDER BY e.ended_at
                """
        rows = await self.sql.fetch_all(query, {"ended_after": ended_after, "ended_before": ended_before})
        return [
            MeetingSessionDTO(
                meeting_row_id=row["meeting_row_id"],
                booking_uid=row["booking_uid"],
                zoom_meeting_id=row["zoom_meeting_id"],
                meeting_uuid=row["meeting_uuid"],
                ended_at=_utc(row["ended_at"]),
            )
            for row in rows
        ]

    async def get_collection_passes(self, meeting_uuid: str) -> int:
        query = """
                SELECT COUNT(*) AS passes
                FROM zoom_meeting_log
                WHERE kind = 'qos_collect_pass'
                  AND meeting_uuid = :meeting_uuid
                """
        row = await self.sql.fetch_one(query, {"meeting_uuid": meeting_uuid})
        return int(row["passes"]) if row else 0

    async def get_session_events(self, zoom_meeting_id: int) -> list[MeetingSessionEventDTO]:
        """Read starts and ends of the meeting's sessions, oldest first: they tell which session is still running."""
        query = """
                SELECT kind, meeting_uuid, occurred_at
                FROM zoom_meeting_log
                WHERE zoom_meeting_id = :zoom_meeting_id
                  AND kind IN ('meeting_started', 'meeting_ended', 'meeting_closed')
                ORDER BY occurred_at, id
                """
        rows = await self.sql.fetch_all(query, {"zoom_meeting_id": zoom_meeting_id})
        return [
            MeetingSessionEventDTO(
                kind=row["kind"],
                meeting_uuid=row["meeting_uuid"],
                occurred_at=_utc(row["occurred_at"]),
            )
            for row in rows
        ]

    async def get_entry_data(self, dedup_key: str) -> dict | None:
        query = """
                SELECT data
                FROM zoom_meeting_log
                WHERE dedup_key = :dedup_key
                """
        row = await self.sql.fetch_one(query, {"dedup_key": dedup_key})
        if row is None:
            return None
        data = row["data"]
        return json.loads(data) if isinstance(data, str) else data
