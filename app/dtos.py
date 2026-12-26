from __future__ import annotations
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, TypedDict


if TYPE_CHECKING:
    from datetime import datetime


class CancellationRefund(StrEnum):
    """What happens to the money when a booking is cancelled.

    Cal.com decides this at the moment of cancellation and sends it in the
    BOOKING_CANCELLED webhook. A missing value means no money was involved at all: a free
    event type, a booking older than the payment service, or an instance without it. That
    is not the same as NONE, where the money was taken and stays with us.
    """

    FULL = "full"
    NONE = "none"


class TriggerEvent(StrEnum):
    BOOKING_CREATED = "BOOKING_CREATED"
    BOOKING_RESCHEDULED = "BOOKING_RESCHEDULED"
    BOOKING_CANCELLED = "BOOKING_CANCELLED"
    BOOKING_PAYMENT_INITIATED = "BOOKING_PAYMENT_INITIATED"
    BOOKING_REMINDER = "BOOKING_REMINDER"
    BOOKING_REJECTED = "BOOKING_REJECTED"
    PING = "PING"
    MEET_CLIENT_JOINED = "MEET_CLIENT_JOINED"
    # Ours, not Cal.com's: the link of a meeting made after its participants were told it comes later.
    MEETING_LINK_READY = "MEETING_LINK_READY"
    # Ours as well: the bot ends the meeting soon; Zoom has no API to say so in the meeting's own chat.
    MEETING_ENDING_SOON = "MEETING_ENDING_SOON"


@dataclass(frozen=True, slots=True)
class BookingEventAttendeeDTO:
    name: str
    email: str
    time_zone: str


@dataclass(frozen=True, slots=True)
class BookingClientDTO:
    name: str
    email: str
    time_zone: str


@dataclass(frozen=True, slots=True)
class BookingEventOrganizerDTO:
    name: str
    email: str
    time_zone: str


@dataclass(frozen=True, slots=True)
class BookingEventPayloadDTO:
    attendees: list[BookingEventAttendeeDTO]
    end_time: str
    organizer: BookingEventOrganizerDTO
    start_time: str
    title: str
    uid: str
    description: str | None = None
    cancellation_reason: str | None = None
    new_organizer_email: str | None = None
    reschedule_end_time: str | None = None
    reschedule_start_time: str | None = None
    reschedule_uid: str | None = None
    refund: CancellationRefund | None = None


@dataclass(frozen=True, slots=True)
class BookingEventDTO:
    payload: BookingEventPayloadDTO
    trigger_event: TriggerEvent


@dataclass(frozen=True, slots=True)
class UserDTO:
    id: int
    name: str
    email: str
    locked: bool
    time_zone: str
    telegram_chat_id: int | None = None
    telegram_token: str | None = None
    username: str | None = None


@dataclass(frozen=True, slots=True)
class BookingUserContactDTO:
    """The four columns of a booking user that exist without the fork's club migration."""

    id: int
    uuid: str
    email: str
    name: str


@dataclass(frozen=True, slots=True)
class ClubUserDTO:
    """A booking user with the club columns of the Cal.com fork; the windows are aware UTC."""

    id: int
    uuid: str
    name: str
    email: str
    time_zone: str
    telegram_chat_id: int | None
    locked: bool
    locked_by_admin: bool
    locked_by_club: bool
    club_unpaid_from: datetime | None
    club_freeze_start: datetime | None
    club_freeze_end: datetime | None
    # Site admin (`users.role`) or an accepted team ADMIN/OWNER: never locked by the club.
    is_booking_admin: bool = False


@dataclass(frozen=True, slots=True)
class NewOrganizerDeliveryDTO:
    """Outcome per channel of the "new booking" message to the organizer; "skipped" is a channel not asked for."""

    telegram: Literal["delivered", "no_chat", "failed", "skipped"]
    email: Literal["sent", "skipped", "failed"]


@dataclass(frozen=True, slots=True)
class MailWebhookDeliveryInfoDTO:
    delivery_status: str | None
    destination_response: str | None


@dataclass(frozen=True, slots=True)
class MailWebhookEventDataDTO:
    # Every field is optional in the Unisender Go callback format: a
    # transactional_spam_block event carries none of them.
    job_id: str | None = None
    email: str | None = None
    status: str | None = None
    event_time: str | None = None
    metadata: dict[str, str] | None = None
    delivery_info: MailWebhookDeliveryInfoDTO | None = None


@dataclass(frozen=True, slots=True)
class MailWebhookUserEventDTO:
    event_name: str | None
    event_data: MailWebhookEventDataDTO


@dataclass(frozen=True, slots=True)
class MailWebhookEventsByUserDTO:
    user_id: int
    events: list[MailWebhookUserEventDTO]


@dataclass(frozen=True, slots=True)
class MailWebhookEventDTO:
    auth: str
    events_by_user: list[MailWebhookEventsByUserDTO]


@dataclass(frozen=True, slots=True)
class EmailEventDTO:
    """A delivery status of one email, already tied to a booking."""

    booking_uid: str
    job_id: str
    email: str
    status: str
    event_time: datetime
    trigger_event: str | None = None
    role: str | None = None
    delivery_status: str | None = None
    destination_response: str | None = None


class ResponseDTO(TypedDict):
    name: str
    email: str


@dataclass(slots=True)
class BookingDTO:
    created_at: datetime
    end_time: datetime
    # None while the fork's club migration is not applied: the database has no such column.
    assignment_version: int | None
    ical_sequence: int
    id: int
    is_recorded: bool
    paid: bool
    responses: ResponseDTO
    start_time: datetime
    status: str
    title: str
    uid: str
    cancellation_reason: str | None = None
    cancelled_by: str | None = None
    custom_inputs: dict | None = None
    description: str | None = None
    destination_calendar_id: int | None = None
    dynamic_event_slug_ref: str | None = None
    dynamic_group_slug_ref: str | None = None
    event_type_id: int | None = None
    from_reschedule: str | None = None
    previous_booking: BookingDTO | None = None
    ical_uid: str | None = None
    idempotency_key: str | None = None
    location: str | None = None
    metadata: dict | None = None
    no_show_host: bool | None = None
    one_time_password: str | None = None
    rating: int | None = None
    rating_feedback: str | None = None
    reassign_by_id: int | None = None
    reassign_reason: str | None = None
    recurring_event_id: str | None = None
    event_type_slug: str | None = None
    event_type_parent_id: int | None = None
    rejection_reason: str | None = None
    rescheduled: bool | None = None
    rescheduled_by: str | None = None
    scheduled_jobs: list[str] | None = None
    sms_reminder_number: str | None = None
    updated_at: datetime | None = None
    user_id: int | None = None
    user_primary_email: str | None = None
    user: UserDTO | None = None
    client: BookingClientDTO | None = None


@dataclass(slots=True, frozen=True)
class AttendeeBookingDTO:
    booking_id: int
    booking_uid: str
    name: str
    email: str
    start_time: datetime
    end_time: datetime
    status: str
    bad_connection: bool = False


class ZoomMeetingStatus(StrEnum):
    PENDING = "pending"
    SCHEDULED = "scheduled"
    CLOSED = "closed"
    CANCELLED = "cancelled"
    # Left to manual migration from Jitsi (reassigned before Zoom, or its window already open): no Zoom meeting
    # and no short link changes are made for it until an admin resolves it by hand.
    MANUAL = "manual"


class CleanupKind(StrEnum):
    DELETE_MEETING = "delete_meeting"
    CANCEL_REGISTRANT = "cancel_registrant"


@dataclass(frozen=True, slots=True)
class ZoomRegistrantDTO:
    registrant_id: str
    join_url: str
    email: str


@dataclass(frozen=True, slots=True)
class CleanupActionDTO:
    kind: CleanupKind
    zoom_meeting_id: int
    queued_at: datetime
    registrant_id: str | None = None
    email: str | None = None


@dataclass(frozen=True, slots=True)
class ZoomLicenseLimitDTO:
    """A Cal.com team whose bookings are counted against Zoom licenses; limit is None when it is not set."""

    team_slug: str
    limit: int | None


@dataclass(frozen=True, slots=True)
class EventTypeLicenseDTO:
    event_type_id: int
    slug: str
    uses_zoom_license: bool
    team_slug: str | None
    team_limit: int | None


@dataclass(frozen=True, slots=True)
class HostWindowDTO:
    booking_uid: str
    host_user_id: str
    window_start: datetime
    window_end: datetime


@dataclass(frozen=True, slots=True)
class ZoomMeetingDTO:
    id: int
    booking_uid: str
    # None only for a row that never had a meeting: a cancellation tombstone or a manual-migration marker.
    host_user_id: str | None
    window_start: datetime
    window_end: datetime
    status: ZoomMeetingStatus
    zoom_meeting_id: int | None = None
    organizer: ZoomRegistrantDTO | None = None
    client: ZoomRegistrantDTO | None = None
    links_published_at: datetime | None = None
    pending_cleanup: tuple[CleanupActionDTO, ...] = ()
    attempts: int = 0
    last_error: str | None = None
    updated_at: datetime | None = None
    # Bumped by every update; a copy with an older version belongs to a writer that lost the row.
    version: int = 0


@dataclass(frozen=True, slots=True)
class MeetingLinksDTO:
    organizer_url: str | None
    client_url: str | None


@dataclass(frozen=True, slots=True)
class PublishedLinkDTO:
    """Whether the booking's current psychologist already has a published link: ready, not yet, or never (gone)."""

    state: Literal["ready", "pending", "gone"]
    url: str | None


class ZoomWebhookEventType(StrEnum):
    MEETING_STARTED = "meeting.started"
    MEETING_ENDED = "meeting.ended"
    PARTICIPANT_JOINED = "meeting.participant_joined"
    PARTICIPANT_LEFT = "meeting.participant_left"


@dataclass(frozen=True, slots=True)
class ZoomParticipantDTO:
    participant_uuid: str | None
    user_id: str | None
    user_name: str | None
    email: str | None
    registrant_id: str | None


@dataclass(frozen=True, slots=True)
class ZoomWebhookEventDTO:
    event: ZoomWebhookEventType
    event_time: datetime
    zoom_meeting_id: int
    meeting_uuid: str
    participant: ZoomParticipantDTO | None
    raw: dict


class MeetingLogSource(StrEnum):
    BOT = "bot"
    ZOOM_WEBHOOK = "zoom_webhook"
    ZOOM_DASHBOARD = "zoom_dashboard"


@dataclass(frozen=True, slots=True)
class MeetingLogEntryDTO:
    occurred_at: datetime
    source: MeetingLogSource
    kind: str
    booking_uid: str | None = None
    meeting_row_id: int | None = None
    zoom_meeting_id: int | None = None
    meeting_uuid: str | None = None
    role: str | None = None
    participant_uuid: str | None = None
    participant_user_id: str | None = None
    dedup_key: str | None = None
    data: dict = field(default_factory=dict)
    # With a dedup_key: a repeat keeps the first occurred_at and only bumps data.count and data.last_at.
    count_repeats: bool = False


@dataclass(frozen=True, slots=True)
class MeetingSessionDTO:
    meeting_row_id: int | None
    booking_uid: str | None
    zoom_meeting_id: int
    meeting_uuid: str | None
    ended_at: datetime


@dataclass(frozen=True, slots=True)
class MeetingSessionEventDTO:
    kind: str
    meeting_uuid: str | None
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class DashboardTickDTO:
    polled: int
    collected: int


@dataclass(frozen=True, slots=True)
class DashboardConnectionDTO:
    participant_uuid: str
    user_id: str
    registrant_id: str | None
    user_name: str | None
    email: str | None
    join_time: datetime | None
    leave_time: datetime | None
    leave_reason: str | None
    raw: dict


@dataclass(frozen=True, slots=True)
class DashboardQosDTO:
    participant_uuid: str
    user_id: str
    points: tuple[dict, ...]


@dataclass(frozen=True, slots=True)
class ClubAccessDTO:
    booking_user_uuid: str
    unpaid_from: datetime | None
    grace_until: datetime | None
    freeze_starts_at: datetime | None
    freeze_ends_at: datetime | None
    state_version: str
    # When the club made this answer: set by a point check, None in a snapshot item (the snapshot has its own time).
    # Not part of equality: two answers with the same access data are the same access.
    generated_at: datetime | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class ClubSnapshotDTO:
    generated_at: datetime
    items: list[ClubAccessDTO]


ClubDecision = Literal["transfer", "keep"]
ClubTransferStatus = Literal["open", "reassigned", "refused", "cancelled"]


@dataclass(frozen=True, slots=True)
class ClubUserStateDTO:
    booking_user_uuid: str
    user_id: int
    state_version: str
    locked_by_us: bool
    updated_at: datetime
    # The lock was started (`locked_by_us` is written first) and the booking write is not confirmed yet.
    lock_pending: bool = False
    # A message about the lock that is still owed: `lock_unpaid`, `lock_freeze` or `unlock`; since when it is owed.
    lock_notice: str | None = None
    lock_notice_since: datetime | None = None


@dataclass(frozen=True, slots=True)
class ClubBookingStateDTO:
    booking_uid: str
    booking_user_uuid: str
    decision: ClubDecision
    first_message_at: datetime
    message_delivered: bool
    transfer_not_before: datetime | None = None
    admin_alerts: tuple[str, ...] = ()
    closed_at: datetime | None = None
    closed_reason: str | None = None
    closed_detail: str | None = None


@dataclass(frozen=True, slots=True)
class ClubTransferDTO:
    attempt_key: str
    booking_uid: str
    from_user_uuid: str
    expected_version: int
    status: ClubTransferStatus
    created_at: datetime
    reason: str | None = None
    to_user_uuid: str | None = None
    result_version: int | None = None
    previous_notified_at: datetime | None = None
    zoom_done_at: datetime | None = None
    new_notified_at: datetime | None = None
    new_emailed_at: datetime | None = None
    skipped_stale: bool = False
    completed_at: datetime | None = None
    finished_at: datetime | None = None
    fork_done_at: datetime | None = None  # the booking system finished its own work after the change (or had none)
    last_checked_at: datetime | None = None  # when recovery last looked at the row; never looked at: None


@dataclass(frozen=True, slots=True)
class PendingReassignDTO:
    booking_uid: str
    assignment_version: int
    created_at: datetime
    last_checked_at: datetime | None = None  # when recovery last looked at the row; never looked at: None


ReassignOutcomeName = Literal["reassigned", "refused", "cancelled", "in_progress", "unknown"]
REASSIGN_OUTCOMES = frozenset({"reassigned", "refused", "cancelled", "in_progress", "unknown"})
REASSIGN_FINAL_OUTCOMES = frozenset({"reassigned", "refused", "cancelled"})
ReassignCompletion = Literal["pending", "done", "superseded", "failed"]
REASSIGN_COMPLETIONS = frozenset({"pending", "done", "superseded", "failed"})
REASSIGN_REASONS = frozenset({"no_candidate", "booking_changed", "too_late", "not_permitted", "commercial"})


@dataclass(frozen=True, slots=True)
class ReassignOutcomeDTO:
    """Outcome of a hand-over attempt; an impossible combination raises ValueError."""

    outcome: ReassignOutcomeName
    reason: str | None = None
    from_user_uuid: str | None = None
    to_user_uuid: str | None = None
    assignment_version: int | None = None
    # What the booking system still owes after a recorded change (calendar, mails to the client, workflows);
    # None: not said (an older booking system, which finishes all of it inside the command).
    completion: ReassignCompletion | None = None

    def __post_init__(self) -> None:
        if self.outcome not in REASSIGN_OUTCOMES:
            msg = "unknown reassign outcome"
            raise ValueError(msg)
        if self.completion is not None and self.completion not in REASSIGN_COMPLETIONS:
            msg = "unknown reassign completion"
            raise ValueError(msg)
        if self.reason is not None and self.reason not in REASSIGN_REASONS:
            msg = "unknown reassign reason"
            raise ValueError(msg)
        if self.outcome != "reassigned":
            return
        if not isinstance(self.to_user_uuid, str) or not self.to_user_uuid:
            msg = "a reassigned outcome needs a non-empty to_user_uuid"
            raise ValueError(msg)
        if isinstance(self.assignment_version, bool) or not isinstance(self.assignment_version, int):
            msg = "a reassigned outcome needs an integer assignment_version"
            raise ValueError(msg)  # noqa: TRY004

    @property
    def final(self) -> bool:
        return self.outcome in REASSIGN_FINAL_OUTCOMES
