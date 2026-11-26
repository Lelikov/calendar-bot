import json

from app.dtos import ZoomWebhookEventDTO
from app.interfaces.sql import ISqlExecutor
from app.interfaces.zoom import IZoomEventDatabaseAdapter


class ZoomEventDatabaseAdapter(IZoomEventDatabaseAdapter):
    """Storage for Zoom participant events (see migrations/002_zoom_meeting.sql)."""

    def __init__(self, sql: ISqlExecutor) -> None:
        self.sql = sql

    async def save_event(self, *, event: ZoomWebhookEventDTO, booking_uid: str | None, role: str | None) -> bool:
        """Store one event. Returns False if it was already stored.

        Zoom repeats a webhook until it is answered with 200; the unique index decides which insert wins.
        """
        query = """
                INSERT INTO zoom_participant_event (zoom_meeting_id, meeting_uuid, booking_uid, event, event_time,
                                                    participant_uuid, participant_user_id, registrant_id, role,
                                                    user_name, email, raw)
                VALUES (:zoom_meeting_id, :meeting_uuid, :booking_uid, :event, :event_time,
                        :participant_uuid, :participant_user_id, :registrant_id, :role,
                        :user_name, :email, CAST(:raw AS jsonb))
                ON CONFLICT DO NOTHING
                RETURNING id
                """
        participant = event.participant
        row = await self.sql.execute_returning(
            query,
            {
                "zoom_meeting_id": event.zoom_meeting_id,
                "meeting_uuid": event.meeting_uuid,
                "booking_uid": booking_uid,
                "event": event.event.value,
                "event_time": event.event_time,
                "participant_uuid": participant.participant_uuid if participant else None,
                "participant_user_id": participant.user_id if participant else None,
                "registrant_id": participant.registrant_id if participant else None,
                "role": role,
                "user_name": participant.user_name if participant else None,
                "email": participant.email if participant else None,
                "raw": json.dumps(event.raw),
            },
        )
        return row is not None
