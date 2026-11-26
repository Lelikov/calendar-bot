import json
from datetime import UTC, datetime

from app.dtos import MeetingLogEntryDTO, MeetingSessionDTO
from app.interfaces.sql import ISqlExecutor
from app.interfaces.zoom import IMeetingLogDatabaseAdapter


def _utc(value: datetime) -> datetime:
    # asyncpg may hand timestamps back naive; they are always UTC here.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


class ZoomMeetingLogDatabaseAdapter(IMeetingLogDatabaseAdapter):
    """Storage for the chronological log of Zoom meetings (see migrations/003_zoom_meeting_log.sql)."""

    def __init__(self, sql: ISqlExecutor) -> None:
        self.sql = sql

    async def add(self, entry: MeetingLogEntryDTO) -> None:
        """Insert an entry; one with a dedup_key replaces the earlier entry that has the same key."""
        upsert = ""
        if entry.dedup_key is not None:
            upsert = """
                ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO UPDATE
                SET occurred_at    = EXCLUDED.occurred_at,
                    data           = EXCLUDED.data,
                    role           = EXCLUDED.role,
                    booking_uid    = EXCLUDED.booking_uid,
                    meeting_row_id = EXCLUDED.meeting_row_id,
                    updated_at     = now()
                """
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
        query = """
                SELECT DISTINCT meeting_uuid
                FROM zoom_meeting_log
                WHERE zoom_meeting_id = :zoom_meeting_id
                  AND kind IN ('meeting_started', 'connection', 'meeting_ended')
                  AND meeting_uuid IS NOT NULL
                ORDER BY meeting_uuid
                """
        rows = await self.sql.fetch_all(query, {"zoom_meeting_id": zoom_meeting_id})
        return [row["meeting_uuid"] for row in rows]

    async def get_sessions_to_collect(self, *, ended_before: datetime) -> list[MeetingSessionDTO]:
        """Meetings that ended by ended_before and whose sessions are not all collected yet.

        A meeting is collected once every session it is known by has a qos_collected entry; one with no
        known session yet is still waiting for its first webhook or collection pass. The uuid of meeting_ended
        counts as a session too, so a missed meeting_started cannot keep a collected meeting here forever.
        """
        query = """
                WITH ended AS (SELECT zoom_meeting_id,
                                      MIN(occurred_at)                                           AS ended_at,
                                      MAX(meeting_uuid) FILTER (WHERE kind = 'meeting_ended')    AS meeting_uuid
                               FROM zoom_meeting_log
                               WHERE kind IN ('meeting_ended', 'meeting_closed')
                                 AND zoom_meeting_id IS NOT NULL
                                 AND occurred_at <= :ended_before
                               GROUP BY zoom_meeting_id),
                     sessions AS (SELECT DISTINCT zoom_meeting_id, meeting_uuid
                                  FROM zoom_meeting_log
                                  WHERE kind IN ('meeting_started', 'connection', 'meeting_ended')
                                    AND meeting_uuid IS NOT NULL),
                     owners AS (SELECT DISTINCT ON (zoom_meeting_id) zoom_meeting_id, meeting_row_id, booking_uid
                                FROM zoom_meeting_log
                                WHERE meeting_row_id IS NOT NULL
                                ORDER BY zoom_meeting_id, occurred_at DESC, id DESC)
                SELECT o.meeting_row_id, o.booking_uid, e.zoom_meeting_id, e.meeting_uuid, e.ended_at
                FROM ended e
                         LEFT JOIN owners o ON o.zoom_meeting_id = e.zoom_meeting_id
                WHERE NOT EXISTS (SELECT 1 FROM sessions s WHERE s.zoom_meeting_id = e.zoom_meeting_id)
                   OR EXISTS (SELECT 1
                              FROM sessions s
                              WHERE s.zoom_meeting_id = e.zoom_meeting_id
                                AND NOT EXISTS (SELECT 1
                                                FROM zoom_meeting_log c
                                                WHERE c.kind = 'qos_collected'
                                                  AND c.dedup_key = 'collected:' || s.meeting_uuid))
                ORDER BY e.ended_at
                """
        rows = await self.sql.fetch_all(query, {"ended_before": ended_before})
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
