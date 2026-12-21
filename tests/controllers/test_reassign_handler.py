"""The reassignment webhook handler against the real meeting controller on fakes: Zoom, links and messages together."""

import dataclasses
from unittest.mock import AsyncMock

from app.controllers.booking import BookingController
from app.controllers.meet_notification_state import NotificationStateController
from app.dtos import BookingDTO, BookingEventDTO, NewOrganizerDeliveryDTO, TriggerEvent, UserDTO
from tests.controllers.test_booking import make_event
from tests.controllers.test_meeting import ORGANIZER, add_links, make_row
from tests.controllers.test_meeting import Env as MeetingEnv
from tests.factories import make_booking, make_settings, make_user
from tests.fakes import FakeBookingReassignClient, FakeClubAccessStateDb


PSYCHOLOGISTS = {
    1: make_user(id=1, email="a@x", name="Anna"),
    2: make_user(id=2, email="b@x", name="Boris"),
    3: make_user(id=3, email="c@x", name="Clara"),
}
ADMIN = make_user(id=50, email="admin@x", name="Admin")
SERVICE = make_user(id=9, email="service@x", name="Service")
USERS = {**PSYCHOLOGISTS, 50: ADMIN, 9: SERVICE}
REASSIGNED = make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED)


class Harness:
    """Cal.com state is `booking`, read by every get_booking; a test can move it in the middle of a handler run."""

    def __init__(self, *, service_user_id: int | None = None, first_organizer: UserDTO = PSYCHOLOGISTS[1]) -> None:
        self.meeting_env = MeetingEnv()
        settings = make_settings(booking_service_user_id=service_user_id)
        self.meeting_env.controller.settings = settings
        self.booking: BookingDTO = self.state(user=first_organizer, reassign_by_id=None, version=0)
        self.pending_state: BookingDTO | None = None
        self.reads_before_move = 0
        self.notifications = AsyncMock()
        self.notifications.notify_organizer.return_value = NewOrganizerDeliveryDTO(telegram="delivered", email="sent")
        self.db = self.meeting_env.booking_db
        self.db.get_booking.side_effect = self._get_booking
        self.db.get_user_by_id.side_effect = lambda user_id: USERS.get(user_id)
        self.controller = BookingController(
            db=self.db,
            meeting_controller=self.meeting_env.controller,
            notification_controller=self.notifications,
            notification_state_controller=NotificationStateController(cache_controller=self.meeting_env.cache),
            booking_constraints_analyzer=AsyncMock(),
            settings=settings,
            club_state_db=FakeClubAccessStateDb(),
            reassign_client=FakeBookingReassignClient(),
            transfer_completer=AsyncMock(),
        )

    @staticmethod
    def state(*, user: UserDTO, reassign_by_id: int | None, version: int) -> BookingDTO:
        return make_booking(
            user=user,
            reassign_by_id=reassign_by_id,
            assignment_version=version,
            metadata={"cal": "data"},
        )

    async def _get_booking(self, _uid: str) -> BookingDTO:
        if self.pending_state is None:
            return self.booking
        if self.reads_before_move == 0:
            self.booking, self.pending_state = self.pending_state, None
            return self.booking
        self.reads_before_move -= 1
        return self.booking

    def move_to(self, user: UserDTO, *, by: int | None, version: int) -> None:
        self.booking = self.state(user=user, reassign_by_id=by, version=version)

    def move_during_the_handler(self, user: UserDTO, *, by: int | None, version: int) -> None:
        """Cal.com moves the booking after the handler's own two reads, before the read under the lock."""
        self.pending_state = self.state(user=user, reassign_by_id=by, version=version)
        self.reads_before_move = 2

    async def prepare_zoom_for(self, user: UserDTO) -> None:
        registrant = dataclasses.replace(ORGANIZER, email=user.email)
        self.meeting_env.zoom_db.add(make_row(organizer=registrant))
        await add_links(self.meeting_env, "booking-uid")

    async def webhook(self, event: BookingEventDTO = REASSIGNED) -> None:
        await self.controller.handle_booking(event)

    def sent(self) -> list[tuple[int, TriggerEvent, str | None]]:
        return [
            (call.kwargs["user"].id, call.kwargs["trigger_event"], call.kwargs["meeting_url"])
            for call in self.notifications.notify_organizer.await_args_list
        ]

    def zoom_added(self) -> list[str]:
        return [kwargs["email"] for method, kwargs in self.meeting_env.zoom_client.calls if method == "add_registrant"]

    def organizer_email(self) -> str | None:
        organizer = self.meeting_env.zoom_db.rows[7].organizer
        return organizer.email if organizer else None


LINK = "https://short.test/booking-uid"


async def test_plain_admin_reassignment_still_works_and_is_deduplicated() -> None:
    harness = Harness()
    await harness.prepare_zoom_for(PSYCHOLOGISTS[1])
    harness.move_to(PSYCHOLOGISTS[2], by=1, version=0)

    await harness.webhook()
    await harness.webhook()

    assert harness.sent() == [(1, TriggerEvent.BOOKING_CANCELLED, None), (2, TriggerEvent.BOOKING_CREATED, LINK)]
    assert harness.organizer_email() == "b@x"
    assert harness.zoom_added() == ["b@x"]


async def test_second_reassignment_without_the_version_column_is_still_announced() -> None:
    harness = Harness()
    await harness.prepare_zoom_for(PSYCHOLOGISTS[1])
    harness.move_to(PSYCHOLOGISTS[2], by=1, version=0)
    await harness.webhook()
    harness.move_to(PSYCHOLOGISTS[3], by=2, version=0)

    await harness.webhook()

    assert harness.sent()[2:] == [(2, TriggerEvent.BOOKING_CANCELLED, None), (3, TriggerEvent.BOOKING_CREATED, LINK)]
    assert harness.organizer_email() == "c@x"


async def test_repeated_webhook_sends_nothing_new() -> None:
    harness = Harness(service_user_id=9)
    await harness.prepare_zoom_for(PSYCHOLOGISTS[1])
    harness.move_to(PSYCHOLOGISTS[2], by=1, version=4)

    await harness.webhook()
    sent_once = harness.sent()
    await harness.webhook()

    assert harness.sent() == sent_once
    assert len(sent_once) == 2
    assert harness.zoom_added() == ["b@x"]


async def test_service_user_is_never_notified_on_the_ordinary_path() -> None:
    harness = Harness(service_user_id=9)
    await harness.prepare_zoom_for(PSYCHOLOGISTS[1])
    harness.move_to(PSYCHOLOGISTS[2], by=9, version=2)

    await harness.webhook()

    assert harness.sent() == [(2, TriggerEvent.BOOKING_CREATED, LINK)]
    assert harness.organizer_email() == "b@x"


async def test_service_user_as_the_current_organizer_gets_nothing_and_no_zoom_access() -> None:
    harness = Harness(service_user_id=9)
    await harness.prepare_zoom_for(PSYCHOLOGISTS[1])
    harness.move_to(SERVICE, by=1, version=2)

    await harness.webhook()

    assert harness.sent() == []
    assert harness.meeting_env.zoom_client.calls == []
    assert harness.organizer_email() == "a@x"


async def test_stale_operation_does_not_touch_zoom_or_new_host() -> None:
    """A -> B, then B -> C is processed first: Zoom ends with C, B gets no link, C is told once."""
    harness = Harness(service_user_id=9)
    await harness.prepare_zoom_for(PSYCHOLOGISTS[1])
    harness.move_to(PSYCHOLOGISTS[2], by=1, version=1)
    harness.move_during_the_handler(PSYCHOLOGISTS[3], by=2, version=2)

    await harness.webhook()  # the A -> B webhook; by the time it holds the lock the booking is with C
    await harness.webhook()  # the B -> C webhook

    assert harness.zoom_added() == ["c@x"]
    assert harness.organizer_email() == "c@x"
    created = [entry for entry in harness.sent() if entry[1] == TriggerEvent.BOOKING_CREATED]
    assert created == [(3, TriggerEvent.BOOKING_CREATED, LINK)]
    assert sorted(entry[0] for entry in harness.sent() if entry[1] == TriggerEvent.BOOKING_CANCELLED) == [1, 2]
    assert all(entry[0] != 2 or entry[2] is None for entry in harness.sent())


async def test_without_a_version_a_returning_psychologist_is_told_every_time() -> None:
    """No assignmentVersion column: no dedupe, exactly as production before the club work. A -> B, B -> A, A -> B."""
    harness = Harness()
    await harness.prepare_zoom_for(PSYCHOLOGISTS[1])
    for user, by in ((PSYCHOLOGISTS[2], 1), (PSYCHOLOGISTS[1], 2), (PSYCHOLOGISTS[2], 1)):
        harness.booking = dataclasses.replace(
            harness.state(user=user, reassign_by_id=by, version=0),
            assignment_version=None,
        )
        await harness.webhook()

    sent = harness.sent()
    assert [entry[:2] for entry in sent if entry[0] == 2] == [
        (2, TriggerEvent.BOOKING_CREATED),
        (2, TriggerEvent.BOOKING_CANCELLED),
        (2, TriggerEvent.BOOKING_CREATED),
    ]
    assert [entry[:2] for entry in sent if entry[0] == 1] == [
        (1, TriggerEvent.BOOKING_CANCELLED),
        (1, TriggerEvent.BOOKING_CREATED),
        (1, TriggerEvent.BOOKING_CANCELLED),
    ]


async def test_without_a_version_the_identical_webhook_notifies_again_as_production_does_today() -> None:
    harness = Harness()
    await harness.prepare_zoom_for(PSYCHOLOGISTS[1])
    harness.booking = dataclasses.replace(
        harness.state(user=PSYCHOLOGISTS[2], reassign_by_id=1, version=0),
        assignment_version=None,
    )

    await harness.webhook()
    await harness.webhook()

    assert len(harness.sent()) == 4
