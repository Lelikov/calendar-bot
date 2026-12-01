from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field
from pydantic.alias_generators import to_camel

from app.dtos import (
    BookingEventAttendeeDTO,
    BookingEventDTO,
    BookingEventOrganizerDTO,
    BookingEventPayloadDTO,
    CancellationRefund,
    MailWebhookDeliveryInfoDTO,
    MailWebhookEventDataDTO,
    MailWebhookEventDTO,
    MailWebhookEventsByUserDTO,
    MailWebhookUserEventDTO,
    MeetWebhookEventDTO,
    MeetWebhookEventType,
    TriggerEvent,
    ZoomParticipantDTO,
    ZoomWebhookEventDTO,
    ZoomWebhookEventType,
)


class BaseCalComModel(BaseModel):
    class Config:
        alias_generator = to_camel
        populate_by_name = True


class BookingReminderBody(BaseModel):
    start_time_from_shift: int = Field(default=23)
    start_time_to_shift: int = Field(default=24)
    booking_uid: str | None = None


class BookingEventAttendee(BaseCalComModel):
    name: str
    email: str
    time_zone: str

    def to_dto(self) -> BookingEventAttendeeDTO:
        return BookingEventAttendeeDTO(
            name=self.name,
            email=self.email,
            time_zone=self.time_zone,
        )


class BookingEventOrganizer(BaseCalComModel):
    name: str
    email: str
    time_zone: str

    def to_dto(self) -> BookingEventOrganizerDTO:
        return BookingEventOrganizerDTO(
            name=self.name,
            email=self.email,
            time_zone=self.time_zone,
        )


class BookingEventPayload(BaseCalComModel):
    attendees: list[BookingEventAttendee]
    description: str | None = None
    end_time: str
    organizer: BookingEventOrganizer
    start_time: str
    title: str
    uid: str | None = None
    cancellation_reason: str | None = None
    new_organizer_email: str | None = Field(default=None, alias="rescheduledBy")
    reschedule_end_time: str | None = None
    reschedule_start_time: str | None = None
    reschedule_uid: str | None = None
    # Kept as a plain string rather than the enum: an unknown value should cost us one
    # email of the old kind, not a rejected delivery of the whole event with a 422.
    refund: str | None = None

    def _parse_refund(self) -> CancellationRefund | None:
        try:
            return CancellationRefund(self.refund)
        except ValueError:
            return None

    def to_dto(self) -> BookingEventPayloadDTO:
        return BookingEventPayloadDTO(
            attendees=[attendee.to_dto() for attendee in self.attendees],
            description=self.description,
            end_time=self.end_time,
            organizer=self.organizer.to_dto(),
            start_time=self.start_time,
            title=self.title,
            uid=self.uid,
            cancellation_reason=self.cancellation_reason,
            new_organizer_email=self.new_organizer_email,
            reschedule_end_time=self.reschedule_end_time,
            reschedule_start_time=self.reschedule_start_time,
            reschedule_uid=self.reschedule_uid,
            refund=self._parse_refund(),
        )


class BookingEvent(BaseCalComModel):
    payload: BookingEventPayload
    trigger_event: TriggerEvent

    def to_dto(self) -> BookingEventDTO:
        return BookingEventDTO(
            payload=self.payload.to_dto(),
            trigger_event=self.trigger_event,
        )


class MailWebhookDeliveryInfo(BaseModel):
    delivery_status: str | None = None
    destination_response: str | None = None

    def to_dto(self) -> MailWebhookDeliveryInfoDTO:
        return MailWebhookDeliveryInfoDTO(
            delivery_status=self.delivery_status,
            destination_response=self.destination_response,
        )


class MailWebhookEventData(BaseModel):
    # Everything here is optional in the Unisender Go callback format. A
    # transactional_spam_block event shares the envelope but carries a completely
    # different payload, and delivery_info is only sent when the webhook is registered
    # with delivery_info=1. Requiring any of it answers the whole call with a 422, and
    # Unisender retries such a call for 24 hours and then disables the handler - taking
    # the delivery statuses down with it.
    job_id: str | None = None
    email: str | None = None
    status: str | None = None
    event_time: str | None = None
    metadata: dict[str, str] | None = None
    delivery_info: MailWebhookDeliveryInfo | None = None

    def to_dto(self) -> MailWebhookEventDataDTO:
        return MailWebhookEventDataDTO(
            job_id=self.job_id,
            email=self.email,
            status=self.status,
            event_time=self.event_time,
            metadata=self.metadata,
            delivery_info=self.delivery_info.to_dto() if self.delivery_info else None,
        )


class MailWebhookUserEvent(BaseModel):
    event_name: str | None = None
    event_data: MailWebhookEventData = MailWebhookEventData()

    def to_dto(self) -> MailWebhookUserEventDTO:
        return MailWebhookUserEventDTO(
            event_name=self.event_name,
            event_data=self.event_data.to_dto(),
        )


class MailWebhookEventsByUser(BaseModel):
    user_id: int
    events: list[MailWebhookUserEvent]

    def to_dto(self) -> MailWebhookEventsByUserDTO:
        return MailWebhookEventsByUserDTO(
            user_id=self.user_id,
            events=[event.to_dto() for event in self.events],
        )


class MailWebhookEvent(BaseModel):
    auth: str
    events_by_user: list[MailWebhookEventsByUser]

    def to_dto(self) -> MailWebhookEventDTO:
        return MailWebhookEventDTO(
            auth=self.auth,
            events_by_user=[event.to_dto() for event in self.events_by_user],
        )


class ZoomWebhookParticipant(BaseModel):
    # Participants outside the registrant list come without most of these fields.
    participant_uuid: str | None = None
    user_id: str | int | None = None
    user_name: str | None = None
    id: str | None = None
    email: str | None = None
    registrant_id: str | None = None

    def to_dto(self) -> ZoomParticipantDTO:
        return ZoomParticipantDTO(
            participant_uuid=self.participant_uuid or self.id or None,
            user_id=str(self.user_id) if self.user_id not in (None, "") else None,
            user_name=self.user_name or None,
            email=self.email or None,
            registrant_id=self.registrant_id or None,
        )


class ZoomWebhookObject(BaseModel):
    id: int
    uuid: str
    participant: ZoomWebhookParticipant | None = None


class ZoomWebhookPayload(BaseModel):
    object: ZoomWebhookObject


class ZoomWebhookEvent(BaseModel):
    event: ZoomWebhookEventType
    event_ts: int
    payload: ZoomWebhookPayload

    def to_dto(self, raw: dict) -> ZoomWebhookEventDTO:
        participant = self.payload.object.participant
        return ZoomWebhookEventDTO(
            event=self.event,
            event_time=datetime.fromtimestamp(self.event_ts / 1000, tz=UTC),
            zoom_meeting_id=self.payload.object.id,
            meeting_uuid=self.payload.object.uuid,
            participant=participant.to_dto() if participant else None,
            raw=raw,
        )


# JITSI-FALLBACK
class JitsiWebhookEvent(BaseModel):
    event: Literal["handleApiReady", "videoConferenceJoined", "videoConferenceLeft"]
    jwt: str
    payload: dict

    class Config:
        alias_generator = to_camel

    def to_dto(self) -> MeetWebhookEventDTO:
        return MeetWebhookEventDTO(event=MeetWebhookEventType(self.event), jwt=self.jwt)
