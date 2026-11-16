import dataclasses
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.controllers.meeting_log import MeetingLogController
from app.controllers.zoom_webhook import ZoomWebhookController
from app.dtos import (
    MeetingLogSource,
    ZoomMeetingDTO,
    ZoomMeetingStatus,
    ZoomParticipantDTO,
    ZoomRegistrantDTO,
    ZoomWebhookEventType,
)
from app.schemas import ZoomWebhookEvent
from tests.factories import make_booking, make_user
from tests.fakes import FakeMeetingLogDb


NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_meeting() -> ZoomMeetingDTO:
    return ZoomMeetingDTO(
        id=1,
        booking_uid="booking-uid",
        host_user_id="host",
        window_start=NOW,
        window_end=NOW,
        status=ZoomMeetingStatus.SCHEDULED,
        zoom_meeting_id=123,
        organizer=ZoomRegistrantDTO(registrant_id="reg-org", join_url="u1", email="Org@example.test"),
        client=ZoomRegistrantDTO(registrant_id="reg-cl", join_url="u2", email="Client@example.test"),
    )


def make_event(participant: dict[str, Any] | None, *, meeting_id: int | str = 123) -> Any:
    raw: dict[str, Any] = {
        "event": "meeting.participant_joined",
        "event_ts": 1767268800000,
        "payload": {"object": {"id": meeting_id, "uuid": "uuid-1"}},
    }
    if participant is not None:
        raw["payload"]["object"]["participant"] = participant
    return ZoomWebhookEvent.model_validate(raw).to_dto(raw)


class Setup:
    def __init__(
        self,
        *,
        meeting: ZoomMeetingDTO | None = None,
        save_result: bool = True,
        notified: bool = False,
    ) -> None:
        self.zoom_db = AsyncMock()
        self.zoom_db.get_by_zoom_meeting_id.return_value = meeting if meeting is not None else make_meeting()
        self.event_db = AsyncMock()
        self.event_db.save_event.return_value = save_result
        self.booking_db = AsyncMock()
        self.booking = make_booking(user=make_user(), metadata={"videoCallUrl": "https://zoom/org"})
        self.booking_db.get_booking.return_value = self.booking
        self.notifications = AsyncMock()
        self.state = AsyncMock()
        self.state.was_notified.return_value = notified
        self.log_db = FakeMeetingLogDb()
        self.controller = ZoomWebhookController(
            zoom_db=self.zoom_db,
            zoom_event_db=self.event_db,
            booking_db=self.booking_db,
            notification_controller=self.notifications,
            notification_state_controller=self.state,
            meeting_log=MeetingLogController(log_db=self.log_db, zoom_db=self.zoom_db),
        )


async def test_client_joined_saves_event_and_notifies_organizer() -> None:
    s = Setup()

    await s.controller.handle_event(make_event({"registrant_id": "reg-cl", "participant_uuid": "p1"}))

    assert s.event_db.save_event.await_args.kwargs["role"] == "client"
    assert s.event_db.save_event.await_args.kwargs["booking_uid"] == "booking-uid"
    s.notifications.notify_organizer_telegram.assert_awaited_once()
    assert s.notifications.notify_organizer_telegram.await_args.kwargs["meeting_url"] == "https://zoom/org"
    kwargs = s.state.mark_notified.await_args.kwargs
    assert kwargs["room"] == "booking-uid"
    assert kwargs["key"] == "client_enter_notified"
    assert kwargs["ttl_seconds"] == 7200


async def test_role_by_email_when_no_registrant_id() -> None:
    s = Setup()

    await s.controller.handle_event(make_event({"email": "client@EXAMPLE.test", "participant_uuid": "p1"}))

    assert s.event_db.save_event.await_args.kwargs["role"] == "client"
    s.notifications.notify_organizer_telegram.assert_awaited_once()


async def test_external_participant_without_ids_saved_without_role() -> None:
    s = Setup()

    await s.controller.handle_event(make_event({"user_name": "Client"}))

    assert s.event_db.save_event.await_args.kwargs["role"] is None
    s.notifications.notify_organizer_telegram.assert_not_awaited()


async def test_duplicate_delivery_notifies_once() -> None:
    s = Setup(save_result=False, notified=True)

    await s.controller.handle_event(make_event({"registrant_id": "reg-cl"}))

    s.notifications.notify_organizer_telegram.assert_not_awaited()


async def test_redelivery_after_crash_before_telegram_notifies() -> None:
    s = Setup(save_result=False, notified=False)

    await s.controller.handle_event(make_event({"registrant_id": "reg-cl"}))

    s.notifications.notify_organizer_telegram.assert_awaited_once()


async def test_unknown_meeting_saved_without_booking() -> None:
    s = Setup()
    s.zoom_db.get_by_zoom_meeting_id.return_value = None

    await s.controller.handle_event(make_event({"registrant_id": "reg-cl"}))

    kwargs = s.event_db.save_event.await_args.kwargs
    assert kwargs["booking_uid"] is None
    assert kwargs["role"] is None
    s.notifications.notify_organizer_telegram.assert_not_awaited()


def test_schema_accepts_string_meeting_id() -> None:
    event = make_event({"user_id": 5, "participant_uuid": "p1"}, meeting_id="123")

    assert event.zoom_meeting_id == 123
    assert event.event == ZoomWebhookEventType.PARTICIPANT_JOINED
    assert event.event_time == datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert event.participant == ZoomParticipantDTO(
        participant_uuid="p1",
        user_id="5",
        user_name=None,
        email=None,
        registrant_id=None,
    )


async def test_webhook_join_is_logged_with_role() -> None:
    s = Setup()

    await s.controller.handle_event(
        make_event({"registrant_id": "reg-cl", "participant_uuid": "p1", "user_name": "Ann"}),
    )

    [entry] = s.log_db.entries
    assert (entry.source, entry.kind, entry.role) == (MeetingLogSource.ZOOM_WEBHOOK, "participant_joined", "client")
    assert (entry.booking_uid, entry.meeting_row_id, entry.zoom_meeting_id) == ("booking-uid", 1, 123)
    assert (entry.meeting_uuid, entry.participant_uuid) == ("uuid-1", "p1")
    assert entry.data == {"user_name": "Ann", "registrant_id": "reg-cl"}
    assert entry.dedup_key == f"webhook:meeting.participant_joined:uuid-1:p1:{NOW.isoformat()}"


async def test_duplicate_webhook_is_logged_once() -> None:
    s = Setup()
    event = make_event({"registrant_id": "reg-cl", "participant_uuid": "p1"})

    await s.controller.handle_event(event)
    await s.controller.handle_event(event)

    assert len(s.log_db.entries) == 1


async def test_unknown_meeting_event_is_still_logged() -> None:
    s = Setup()
    s.zoom_db.get_by_zoom_meeting_id.return_value = None

    await s.controller.handle_event(make_event({"registrant_id": "reg-cl", "participant_uuid": "p1"}))

    [entry] = s.log_db.entries
    assert (entry.kind, entry.booking_uid, entry.meeting_row_id, entry.zoom_meeting_id) == (
        "participant_joined",
        None,
        None,
        123,
    )


@pytest.mark.parametrize(
    "raw",
    [
        {"payload": {"object": {"participant": ["not", "a", "dict"]}}},
        {"payload": {"object": "not a dict"}},
        {"payload": None},
        {"payload": {"object": {"participant": {"leave_reason": {"nested": True}}}}},
    ],
)
async def test_malformed_raw_payload_does_not_break_the_event(raw: dict[str, Any]) -> None:
    s = Setup()
    event = dataclasses.replace(make_event({"registrant_id": "reg-cl", "participant_uuid": "p1"}), raw=raw)

    await s.controller.handle_event(event)

    [entry] = s.log_db.entries
    assert "leave_reason" not in entry.data
    s.notifications.notify_organizer_telegram.assert_awaited_once()
