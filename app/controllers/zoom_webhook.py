import json

import structlog

from app.dtos import (
    MeetingLogEntryDTO,
    MeetingLogSource,
    TriggerEvent,
    ZoomMeetingDTO,
    ZoomParticipantDTO,
    ZoomWebhookEventDTO,
    ZoomWebhookEventType,
)
from app.interfaces.booking import IBookingDatabaseAdapter
from app.interfaces.meeting import IMeetingLogController, INotificationStateController
from app.interfaces.notification import INotificationController
from app.interfaces.zoom import IZoomEventDatabaseAdapter, IZoomMeetingDatabaseAdapter, IZoomWebhookController


logger = structlog.get_logger(__name__)

CLIENT_ENTER_NOTIFICATION_KEY = "client_enter_notified"
CLIENT_ENTER_TTL_SECONDS = 60 * 60 * 2

LOG_KINDS = {
    ZoomWebhookEventType.MEETING_STARTED: "meeting_started",
    ZoomWebhookEventType.MEETING_ENDED: "meeting_ended",
    ZoomWebhookEventType.PARTICIPANT_JOINED: "participant_joined",
    ZoomWebhookEventType.PARTICIPANT_LEFT: "participant_left",
}


def _raw_leave_reason(raw: object) -> str | None:
    """leave_reason is only in the raw payload; its shape is not validated, and logging must not break the event."""
    for key in ("payload", "object", "participant"):
        if not isinstance(raw, dict):
            return None
        raw = raw.get(key)
    if not isinstance(raw, dict):
        return None
    reason = raw.get("leave_reason")
    return reason if isinstance(reason, str) else None


class ZoomWebhookController(IZoomWebhookController):
    def __init__(
        self,
        *,
        zoom_db: IZoomMeetingDatabaseAdapter,
        zoom_event_db: IZoomEventDatabaseAdapter,
        booking_db: IBookingDatabaseAdapter,
        notification_controller: INotificationController,
        notification_state_controller: INotificationStateController,
        meeting_log: IMeetingLogController,
    ) -> None:
        self.zoom_db = zoom_db
        self.zoom_event_db = zoom_event_db
        self.booking_db = booking_db
        self.notification_controller = notification_controller
        self.notification_state_controller = notification_state_controller
        self.meeting_log = meeting_log

    async def handle_event(self, event: ZoomWebhookEventDTO) -> None:
        meeting = await self.zoom_db.get_by_zoom_meeting_id(event.zoom_meeting_id)
        if not meeting:
            logger.warning(f"Zoom event {event.event} for unknown meeting {event.zoom_meeting_id}")
            await self.zoom_event_db.save_event(event=event, booking_uid=None, role=None)
            await self._log_event(event=event, meeting=None, role=None)
            return

        role = self._detect_role(meeting=meeting, participant=event.participant)
        await self.zoom_event_db.save_event(event=event, booking_uid=meeting.booking_uid, role=role)
        await self._log_event(event=event, meeting=meeting, role=role)

        # Not conditioned on save_event: after a crash between the insert and the Telegram message
        # the redelivery sees an existing row, and the notification state alone decides.
        if event.event == ZoomWebhookEventType.PARTICIPANT_JOINED and role == "client":
            await self._notify_client_joined(meeting.booking_uid)

    async def _log_event(self, *, event: ZoomWebhookEventDTO, meeting: ZoomMeetingDTO | None, role: str | None) -> None:
        participant = event.participant
        participant_uuid = participant.participant_uuid if participant else None
        dedup_key = (
            f"webhook:{event.event}:{event.meeting_uuid}:{participant_uuid or ''}:{event.event_time.isoformat()}"
        )
        data = {
            "user_name": participant.user_name if participant else None,
            "email": participant.email if participant else None,
            "registrant_id": participant.registrant_id if participant else None,
            "leave_reason": _raw_leave_reason(event.raw),
        }
        await self.meeting_log.record(
            MeetingLogEntryDTO(
                occurred_at=event.event_time,
                source=MeetingLogSource.ZOOM_WEBHOOK,
                kind=LOG_KINDS[event.event],
                booking_uid=meeting.booking_uid if meeting else None,
                meeting_row_id=meeting.id if meeting else None,
                zoom_meeting_id=event.zoom_meeting_id,
                meeting_uuid=event.meeting_uuid,
                role=role,
                participant_uuid=participant_uuid,
                participant_user_id=participant.user_id if participant else None,
                dedup_key=dedup_key,
                data={key: value for key, value in data.items() if value is not None},
            ),
        )

    @staticmethod
    def _detect_role(*, meeting: ZoomMeetingDTO, participant: ZoomParticipantDTO | None) -> str | None:
        if not participant:
            return None
        roles = {"organizer": meeting.organizer, "client": meeting.client}
        if participant.registrant_id:
            for role, registrant in roles.items():
                if registrant and registrant.registrant_id == participant.registrant_id:
                    return role
        if participant.email:
            email = participant.email.lower()
            for role, registrant in roles.items():
                if registrant and registrant.email.lower() == email:
                    return role
        return None

    async def _notify_client_joined(self, booking_uid: str) -> None:
        if await self.notification_state_controller.was_notified(room=booking_uid, key=CLIENT_ENTER_NOTIFICATION_KEY):
            logger.info(f"Client join already notified for booking {booking_uid}")
            return
        booking = await self.booking_db.get_booking(booking_uid)
        if not booking:
            return
        metadata = json.loads(booking.metadata) if isinstance(booking.metadata, str) else booking.metadata
        await self.notification_controller.notify_organizer_telegram(
            user=booking.user,
            booking=booking,
            trigger_event=TriggerEvent.MEET_CLIENT_JOINED,
            meeting_url=(metadata or {}).get("videoCallUrl"),
        )
        await self.notification_state_controller.mark_notified(
            room=booking_uid,
            key=CLIENT_ENTER_NOTIFICATION_KEY,
            ttl_seconds=CLIENT_ENTER_TTL_SECONDS,
        )
