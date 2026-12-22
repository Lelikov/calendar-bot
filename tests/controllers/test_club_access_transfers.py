"""The club step's warnings, hand-overs and recovery, through the public `run` on fakes.

Scenarios that begin with a reassignment webhook seed the state the webhook handler leaves (`defer_reassign`,
stored rows): the handler's club branches belong to a later task. They are marked "seeded webhook" below.
"""

import asyncio
import itertools
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytz
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from structlog.testing import capture_logs

from app.controllers.booking import BookingController
from app.controllers.club_access import ClubAccessController
from app.controllers.club_access_messages import admin_alert, keep_notice
from app.controllers.club_transfer import ClubTransferCompleter
from app.controllers.meet_notification_state import NotificationStateController
from app.controllers.meeting import MeetingController, meeting_window
from app.controllers.meeting_log import MeetingLogController
from app.controllers.notification import NotificationController
from app.dtos import (
    BookingDTO,
    ClubAccessDTO,
    ClubBookingStateDTO,
    ClubTransferDTO,
    NewOrganizerDeliveryDTO,
    PublishedLinkDTO,
    ReassignOutcomeDTO,
    TriggerEvent,
    UserDTO,
    ZoomRegistrantDTO,
)
from app.interfaces.club_access import BookingReassignError, ClubAccessError
from tests.controllers.test_booking import make_event
from tests.controllers.test_club_access_windows import (
    ADMIN_CHAT,
    NOW,
    ZEROS,
    Env,
    make_access,
    uid,
)
from tests.controllers.test_meeting import CLIENT, PROTECTED_EVENT_TYPE, make_row
from tests.controllers.test_notification import FakeEmailController
from tests.factories import make_booking
from tests.fakes import (
    FakeMeetingLogDb,
    FakeShortener,
    FakeZoomClient,
    FakeZoomMeetingDb,
)


SOCIAL = 30
COMMERCIAL = 99
UNPAID_FROM = NOW - timedelta(days=1)
MINUTE = timedelta(minutes=1)


def hours(count: float) -> datetime:
    return NOW + timedelta(hours=count)


def moved(to: int = 2, version: int = 4) -> ReassignOutcomeDTO:
    return ReassignOutcomeDTO(
        outcome="reassigned",
        from_user_uuid=uid(1),
        to_user_uuid=uid(to),
        assignment_version=version,
    )


def refused(reason: str | None) -> ReassignOutcomeDTO:
    return ReassignOutcomeDTO(outcome="refused", reason=reason)


def completed(completion: str | None) -> ReassignOutcomeDTO:
    return replace(moved(), completion=completion)  # type: ignore[arg-type]


def outcome(name: str) -> ReassignOutcomeDTO:
    return ReassignOutcomeDTO(outcome=name)  # type: ignore[arg-type]


class TransferEnv(Env):
    """The club Env with transfers on, psychologists as people, bookings and a fork that moves the booking."""

    def __init__(self, **settings: Any) -> None:
        values: dict[str, Any] = {
            "club_access_transfers_enabled": True,
            "club_access_max_changes_per_tick": 50,
            "booking_service_user_id": 900,
        }
        values.update(settings)
        super().__init__(**values)
        self.accesses: dict[int, ClubAccessDTO] = {}
        self.ids = itertools.count(1)
        self.checks: dict[int, ClubAccessDTO | Exception | None] = {}
        self.pending_move: tuple[int, int, int | None] | None = None
        self._wrap_reassign()

    def _wrap_reassign(self) -> None:
        original = self.reassign.reassign

        async def moving(**kwargs: Any) -> ReassignOutcomeDTO:
            move = self.pending_move
            try:
                return await original(**kwargs)
            finally:
                if move is not None:
                    self.pending_move = None
                    self.move(kwargs["booking_uid"], to=move[0], version=move[1], by=move[2])

        self.reassign.reassign = moving  # type: ignore[method-assign]

    def person(self, number: int, *, unpaid: bool = True, **user: Any) -> None:
        windows = {"club_unpaid_from": UNPAID_FROM if unpaid else None}
        self.add_user(number, **{**windows, **user})
        self.accesses[number] = make_access(
            number,
            unpaid_from=UNPAID_FROM if unpaid else None,
            freeze_starts_at=None,
            freeze_ends_at=None,
        )

    def pay(self, number: int) -> None:
        self.accesses[number] = replace(self.accesses[number], unpaid_from=None)

    def user_dto(self, number: int) -> UserDTO:
        stored = self.booking_db.users[number]
        return UserDTO(
            id=number,
            name=stored.name,
            email=stored.email,
            locked=False,
            time_zone=stored.time_zone,
            telegram_chat_id=stored.telegram_chat_id,
        )

    def book(
        self,
        booking_uid: str = "b1",
        *,
        owner: int = 1,
        start: datetime | None = None,
        event_type_id: int = SOCIAL,
        version: int = 3,
        **overrides: Any,
    ) -> BookingDTO:
        start = start or hours(50)
        booking = make_booking(
            id=next(self.ids),
            uid=booking_uid,
            user_id=owner,
            user=self.user_dto(owner),
            start_time=start,
            end_time=start + timedelta(hours=1),
            assignment_version=version,
            event_type_id=event_type_id,
            **{"metadata": {"cal": "data"}, **overrides},
        )
        self.booking_db.bookings.append(booking)
        return booking

    def booking(self, booking_uid: str = "b1") -> BookingDTO:
        return next(item for item in self.booking_db.bookings if item.uid == booking_uid)

    def move(self, booking_uid: str, *, to: int, version: int, by: int | None = None) -> None:
        index = next(i for i, item in enumerate(self.booking_db.bookings) if item.uid == booking_uid)
        current = self.booking_db.bookings[index]
        self.booking_db.bookings[index] = replace(
            current,
            user_id=to,
            user=self.user_dto(to),
            assignment_version=version,
            reassign_by_id=by,
        )

    def hand_over(self, *, to: int = 2, version: int = 4, by: int | None = None) -> None:
        """Make the next attempt succeed: the booking system moves the booking and answers `reassigned`."""
        self.reassign.script_reassign(moved(to, version))
        self.pending_move = (to, version, by)

    async def tick(self, now: datetime = NOW) -> dict[str, int]:
        self.snapshot(*self.accesses.values(), generated_at=now)
        for number, access in self.accesses.items():
            self.club.set_check(uid(number), self.checks.get(number, access))
        return await self.run(now)

    def to_chat(self, number: int) -> list[str]:
        return [message.text for message in self.notifications.sent if message.chat_id == number * 10]

    def admin_texts(self) -> list[str]:
        return [message.text for message in self.notifications.sent if message.chat_id == ADMIN_CHAT]

    def fork_calls(self, method: str | None = None) -> list[Any]:
        """Return the calls to the booking system; `complete` is counted only when asked for by name."""
        return [
            call
            for call in self.reassign.calls
            if call.method == method or (method is None and call.method != "complete")
        ]

    def attempt_keys(self) -> list[str]:
        return [call.arguments["attempt_key"] for call in self.fork_calls("reassign")]

    def row(self, booking_uid: str = "b1", number: int = 1) -> Any:
        return self.state_db.booking_rows.get((booking_uid, uid(number)))

    async def seed_transfer(self, key: str = "b1:seed", **overrides: Any) -> ClubTransferDTO:
        values: dict[str, Any] = {
            "attempt_key": key,
            "booking_uid": "b1",
            "from_user_uuid": uid(1),
            "expected_version": 3,
            "status": "open",
            "created_at": NOW,
        }
        values.update(overrides)
        transfer = ClubTransferDTO(**values)
        await self.state_db.insert_transfer(transfer=transfer)
        return transfer

    def rewire(
        self,
        *,
        meeting: Any = None,
        booking_controller: Any = None,
        notifications: Any = None,
        completer: Any = None,
    ) -> None:
        """Build a new controller instance on the same state, like a restarted process."""
        if notifications is not None:
            self.notifications = notifications
        if meeting is not None:
            self.meeting = meeting
        if booking_controller is not None:
            self.booking_controller = booking_controller
        self.completer = completer or ClubTransferCompleter(
            state_db=self.state_db,
            booking_db=self.booking_db,
            meeting_controller=self.meeting,
            notification_controller=self.notifications,
            reassign_client=self.reassign,
            cache=self.cache,
            settings=self.settings,
            clock=lambda: self.current,
        )
        self.controller = ClubAccessController(
            club_client=self.club,
            booking_db=self.booking_db,
            state_db=self.state_db,
            notification_controller=self.notifications,
            cache=self.cache,
            settings=self.settings,
            reassign_client=self.reassign,
            transfer_completer=self.completer,
            booking_controller=self.booking_controller,
            uuid_factory=lambda: f"k{next(self.attempt_numbers)}",
            clock=lambda: self.current + self.drift,
        )


@pytest.fixture
def env() -> TransferEnv:
    env = TransferEnv()
    env.person(1)
    env.person(2, unpaid=False)
    return env


async def warn_and_get_due(env: TransferEnv, *, start_hours: float = 50) -> datetime:
    """Warn at NOW; return the moment the warned transfer becomes due."""
    env.book(start=hours(start_hours))
    await env.tick(NOW)
    row = env.row()
    assert row is not None
    assert row.transfer_not_before is not None
    return row.transfer_not_before


# Warnings and first decisions


async def test_warning_goes_once_with_the_promised_time(env: TransferEnv) -> None:
    env.book()

    result = await env.tick()

    local = hours(20).astimezone(pytz.timezone("Europe/Moscow"))
    promised = f", {local:%H:%M}</b> (Москва)"
    assert result == {**ZEROS, "club_warned": 1}
    assert len(env.to_chat(1)) == 1
    assert promised in env.to_chat(1)[0]
    row = env.row()
    assert (row.decision, row.transfer_not_before, row.message_delivered) == ("transfer", hours(20), True)
    assert env.fork_calls() == []


async def test_no_second_warning_on_next_ticks(env: TransferEnv) -> None:
    env.book()
    await env.tick()

    second = await env.tick(NOW + MINUTE)
    third = await env.tick(NOW + 2 * MINUTE)

    assert second["club_warned"] == third["club_warned"] == 0
    assert len(env.to_chat(1)) == 1
    assert env.admin_texts() == []


async def test_freeze_gets_its_own_warning() -> None:
    env = TransferEnv()
    env.person(1, unpaid=False)
    env.accesses[1] = make_access(1, unpaid_from=None, freeze_starts_at=hours(40), freeze_ends_at=hours(80))
    env.booking_db.users[1] = replace(
        env.booking_db.users[1],
        club_freeze_start=hours(40),
        club_freeze_end=hours(80),
    )
    env.book()

    await env.tick()

    assert "заморозк" in env.to_chat(1)[0]


async def test_commercial_booking_gets_keep_notice_and_one_admin_alert(env: TransferEnv) -> None:
    booking = env.book(event_type_id=COMMERCIAL)

    result = await env.tick()
    await env.tick(NOW + MINUTE)

    assert result["club_warned"] == 0
    assert env.to_chat(1) == [
        keep_notice(
            booking=booking,
            reason="unpaid",
            time_zone="Europe/Moscow",
            booking_host_url=env.settings.booking_host_url,
        ),
    ]
    assert env.row().decision == "keep"
    assert len(env.admin_texts()) == 1
    assert "не предусмотрена" in env.admin_texts()[0]
    assert env.fork_calls() == []


async def test_late_knowledge_between_30h_and_25h_waits_one_hour(env: TransferEnv) -> None:
    env.book(start=hours(28))
    await env.tick()
    assert env.row().transfer_not_before == NOW + timedelta(hours=1)
    env.hand_over()

    await env.tick(NOW + timedelta(minutes=59))
    assert env.fork_calls() == []
    await env.tick(NOW + timedelta(hours=1))

    assert len(env.fork_calls("reassign")) == 1


async def test_the_hour_to_pay_counts_from_the_moment_the_warning_is_sent(env: TransferEnv) -> None:
    env.book(start=hours(28))
    env.drift = timedelta(minutes=2)  # the club step runs two minutes after the tick began
    await env.tick()
    sent_at = NOW + timedelta(minutes=2)
    row = env.row()
    assert (row.first_message_at, row.transfer_not_before) == (sent_at, sent_at + timedelta(hours=1))
    promised = f", {(sent_at + timedelta(hours=1)).astimezone(pytz.timezone('Europe/Moscow')):%H:%M}</b> (Москва)"
    assert promised in env.to_chat(1)[0]
    env.hand_over()

    await env.tick(NOW + timedelta(minutes=60))
    assert env.fork_calls() == []
    await env.tick(NOW + timedelta(minutes=62))

    assert len(env.fork_calls("reassign")) == 1
    created = env.state_db.transfers["b1:k1"].created_at
    assert created - row.first_message_at >= timedelta(hours=1)


async def test_a_delay_that_leaves_no_full_hour_before_the_deadline_keeps_the_booking(env: TransferEnv) -> None:
    # 25h01m ahead: at the tick's start there is one full hour before start - 24h, after two minutes there is not
    env.book(start=hours(25) + MINUTE)
    env.drift = timedelta(minutes=2)

    await env.tick()

    row = env.row()
    assert (row.decision, row.transfer_not_before) == ("keep", None)
    assert row.first_message_at == NOW + timedelta(minutes=2)
    assert "передадут" not in env.to_chat(1)[0]
    assert "остаётся за тобой" in env.to_chat(1)[0]
    assert len(env.admin_texts()) == 1
    assert "после истечения срока" in env.admin_texts()[0]
    await env.tick(NOW + timedelta(hours=1, minutes=2))
    assert env.fork_calls() == []


async def test_the_same_booking_without_a_delay_is_still_warned_about_a_transfer(env: TransferEnv) -> None:
    env.book(start=hours(25) + MINUTE)

    await env.tick()

    assert env.row().decision == "transfer"
    assert env.row().transfer_not_before == NOW + timedelta(hours=1)


async def test_late_knowledge_after_25h_keeps_without_threat(env: TransferEnv) -> None:
    env.book(start=hours(25))

    await env.tick()

    assert len(env.to_chat(1)) == 1
    assert "передадут" not in env.to_chat(1)[0]
    assert "остаётся за тобой" in env.to_chat(1)[0]
    assert env.row().decision == "keep"
    assert len(env.admin_texts()) == 1
    assert "после истечения срока" in env.admin_texts()[0]
    assert env.fork_calls() == []


async def test_undelivered_warning_alerts_admins_and_still_transfers(env: TransferEnv) -> None:
    env.notifications.script_send_to_chat("no_chat")
    env.book()
    await env.tick()
    assert env.row().message_delivered is False
    assert env.row().transfer_not_before == hours(20)
    assert len(env.admin_texts()) == 1
    assert "не получил предупреждение" in env.admin_texts()[0]
    env.hand_over()

    await env.tick(hours(20))
    await env.tick(hours(20) + MINUTE)

    assert len(env.fork_calls("reassign")) == 1
    assert len(env.admin_texts()) == 1
    assert len(env.to_chat(1)) == 2  # the warning and, later, the notice that the booking was handed over


async def test_failed_warning_is_not_sent_again(env: TransferEnv) -> None:
    env.notifications.script_send_to_chat("failed")
    env.book()

    result = await env.tick()
    await env.tick(NOW + MINUTE)

    assert result["club_warned"] == 1
    assert env.row().message_delivered is False
    assert len(env.to_chat(1)) == 1
    assert len(env.admin_texts()) == 1


async def test_grace_bookings_are_left_alone(env: TransferEnv) -> None:
    env.accesses[1] = make_access(
        1,
        unpaid_from=UNPAID_FROM,
        grace_until=hours(80),
        freeze_starts_at=None,
        freeze_ends_at=None,
    )
    env.book()

    result = await env.tick()

    assert result["club_warned"] == 0
    assert env.to_chat(1) == []
    assert env.row() is None
    assert env.admin_texts() == []


async def test_a_booking_further_than_the_warning_horizon_waits(env: TransferEnv) -> None:
    env.book(start=hours(60))

    await env.tick()

    assert env.row() is None
    assert env.to_chat(1) == []


async def test_booking_that_became_paid_closes_the_row_without_messages(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    env.pay(1)

    await env.tick(NOW + MINUTE)

    assert env.row().closed_reason == "paid"
    assert len(env.to_chat(1)) == 1
    assert env.admin_texts() == []
    assert env.fork_calls() == []


# Attempts


async def test_transfer_window_opens_at_30h_and_retries_until_24h(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(refused("no_candidate"))

    await env.tick(due - MINUTE)
    assert env.fork_calls() == []
    first = await env.tick(due)
    assert first["club_transferred"] == 0
    assert len(env.admin_texts()) == 1
    assert "Не найден психолог" in env.admin_texts()[0]
    env.hand_over()

    second = await env.tick(due + 10 * MINUTE)

    assert second["club_transferred"] == 1
    keys = env.attempt_keys()
    assert len(keys) == 2
    assert keys[0] != keys[1]
    assert {key.split(":")[0] for key in keys} == {"b1"}
    assert env.state_db.transfers[keys[0]].status == "refused"
    assert env.state_db.transfers[keys[1]].completed_at is not None


async def test_no_candidate_alerts_once_per_booking(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(refused("no_candidate"), refused("no_candidate"), refused("no_candidate"))

    for step in range(3):
        await env.tick(due + step * 10 * MINUTE)

    assert len(env.fork_calls("reassign")) == 3
    assert len(env.admin_texts()) == 1


async def test_tick_35_seconds_after_deadline_keeps_booking_and_alerts_once(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    late = hours(50) - timedelta(hours=24) + timedelta(seconds=35)

    await env.tick(late)
    await env.tick(late + MINUTE)

    assert env.fork_calls() == []
    assert env.row().closed_reason == "deadline_missed"
    assert len(env.admin_texts()) == 1
    assert "Истёк срок передачи" in env.admin_texts()[0]
    assert len(env.to_chat(1)) == 2  # the warning, then the notice that the booking stays


async def test_point_check_paid_against_an_unpaid_snapshot_skips_the_booking_and_keeps_the_row(
    env: TransferEnv,
) -> None:
    due = await warn_and_get_due(env)
    env.checks[1] = replace(env.accesses[1], unpaid_from=None)

    with capture_logs() as logs:
        await env.tick(due)
        await env.tick(due + MINUTE)

    assert env.fork_calls() == []
    assert env.state_db.transfers == {}
    assert env.row().closed_at is None
    assert len(env.to_chat(1)) == 1  # no new warning
    assert env.admin_texts() == []
    assert any(log["log_level"] == "warning" and "point check says paid" in log["event"].lower() for log in logs)
    assert any(log.get("booking_uid") == "b1" and log.get("booking_user_uuid") == uid(1) for log in logs)


async def test_the_deadline_still_closes_a_row_the_point_check_keeps_open(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.checks[1] = replace(env.accesses[1], unpaid_from=None)
    await env.tick(due)

    await env.tick(hours(26) + timedelta(seconds=35))

    assert env.row().closed_reason == "deadline_missed"
    assert env.fork_calls() == []


async def test_failed_point_check_skips_the_attempt(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.checks[1] = ClubAccessError("down")

    await env.tick(due)

    assert env.fork_calls() == []
    assert env.state_db.transfers == {}
    assert env.row().closed_at is None
    env.checks.pop(1)
    env.hand_over()

    await env.tick(due + MINUTE)

    assert len(env.fork_calls("reassign")) == 1


UNTRUSTED_ANSWER_TIMES = {
    "answer_dated_2001": datetime.fromisoformat("2001-01-01T00:00:00+00:00"),
    "answer_dated_30_days_ahead": NOW + timedelta(days=30),
    # younger than the 30 minute threshold, but made before the snapshot the attempt was decided on
    "older_than_the_snapshot": NOW + timedelta(hours=19, minutes=40),
}


@pytest.mark.parametrize("generated_at", UNTRUSTED_ANSWER_TIMES.values(), ids=UNTRUSTED_ANSWER_TIMES.keys())
async def test_point_check_answer_that_is_stale_or_older_than_the_snapshot_skips_the_attempt(
    env: TransferEnv,
    generated_at: datetime,
) -> None:
    due = await warn_and_get_due(env)
    env.checks[1] = replace(env.accesses[1], generated_at=generated_at)

    await env.tick(due)

    assert env.club.check_calls == [uid(1)]
    assert env.fork_calls() == []
    assert env.state_db.transfers == {}
    assert env.row().closed_at is None
    env.checks.pop(1)
    env.hand_over()

    await env.tick(due + MINUTE)

    assert len(env.fork_calls("reassign")) == 1


async def test_point_check_answer_that_aged_past_the_threshold_during_the_tick_skips_the_attempt(
    env: TransferEnv,
) -> None:
    due = await warn_and_get_due(env)
    env.drift = timedelta(minutes=32)  # the tick ran long: the clock is now past the age threshold of the answer
    env.checks[1] = replace(env.accesses[1], generated_at=due + timedelta(minutes=1))  # newer than the snapshot

    await env.tick(due)

    assert env.club.check_calls == [uid(1)]
    assert env.fork_calls() == []
    assert env.state_db.transfers == {}


async def test_point_check_answer_a_little_older_than_the_snapshot_is_within_the_clock_skew(
    env: TransferEnv,
) -> None:
    due = await warn_and_get_due(env)
    env.checks[1] = replace(env.accesses[1], generated_at=due - timedelta(seconds=60))
    env.hand_over()

    await env.tick(due)

    assert len(env.fork_calls("reassign")) == 1


async def test_point_check_answer_made_after_the_snapshot_still_transfers(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.checks[1] = replace(env.accesses[1], generated_at=due + timedelta(seconds=30))
    env.hand_over()

    await env.tick(due)

    assert len(env.fork_calls("reassign")) == 1


async def test_unlinked_user_at_the_point_check_skips_the_attempt(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.checks[1] = None

    await env.tick(due)

    assert env.fork_calls() == []
    assert env.state_db.transfers == {}


async def test_no_transfers_when_a_window_write_failed(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.accesses[1] = replace(env.accesses[1], freeze_starts_at=hours(200), freeze_ends_at=hours(300))
    env.booking_db.set_club_windows = AsyncMock(side_effect=RuntimeError("db down"))  # type: ignore[method-assign]

    result = await env.tick(due)

    assert env.fork_calls() == []
    assert env.state_db.transfers == {}
    assert result["club_transferred"] == 0


async def test_windows_incomplete_still_warns_but_starts_no_attempts(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.book("b2", start=hours(52))
    env.accesses[1] = replace(env.accesses[1], freeze_starts_at=hours(200), freeze_ends_at=hours(300))
    env.booking_db.set_club_windows = AsyncMock(side_effect=RuntimeError("db down"))  # type: ignore[method-assign]

    result = await env.tick(due)

    assert result["club_warned"] == 1
    assert env.row("b2") is not None
    assert env.fork_calls() == []


async def test_due_attempts_count_toward_the_limit_and_warnings_do_not() -> None:
    env = TransferEnv(club_access_max_changes_per_tick=2)
    for number in (1, 2, 3):
        env.person(number)
    for number in (1, 2, 3):
        env.book(f"w{number}", owner=number)
    first = await env.tick()
    assert first["club_warned"] == 3  # three warnings do not count toward a limit of two
    for number in (1, 2, 3):
        env.book(f"x{number}", owner=number, start=hours(52 + number))
    due = hours(20)

    result = await env.tick(due)

    assert result == ZEROS
    assert env.fork_calls() == []
    assert admin_alert(kind="limit_exceeded", count="3", limit="2") in env.admin_texts()


async def test_attempts_within_the_limit_all_run() -> None:
    env = TransferEnv(club_access_max_changes_per_tick=3)
    for number in (1, 2, 3):
        env.person(number)
        env.book(f"w{number}", owner=number)
    await env.tick()
    env.reassign.script_reassign(refused("no_candidate"), refused("no_candidate"), refused("no_candidate"))

    await env.tick(hours(20))

    assert len(env.fork_calls("reassign")) == 3


async def test_the_attempt_is_stored_before_the_fork_is_called(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    seen: list[Any] = []
    original = env.reassign.reassign

    async def spying(**kwargs: Any) -> ReassignOutcomeDTO:
        seen.append(await env.state_db.open_transfer_for_booking(booking_uid="b1"))
        return await original(**kwargs)

    env.reassign.reassign = spying  # type: ignore[method-assign]
    env.reassign.script_reassign(refused("no_candidate"))

    await env.tick(due)

    assert seen[0] is not None
    assert seen[0].attempt_key == "b1:k1"
    assert (seen[0].from_user_uuid, seen[0].expected_version) == (uid(1), 3)
    call = env.fork_calls("reassign")[0].arguments
    assert call["expected_host_uuid"] == uid(1)
    assert call["expected_start"] == hours(50)
    assert call["expected_version"] == 3


async def test_conflict_on_insert_sends_nothing_to_the_fork(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    await env.seed_transfer("b1:other", created_at=due)
    env.reassign.set_result("b1:other", outcome("in_progress"))
    env.state_db.open_transfer_for_booking = AsyncMock(return_value=None)  # type: ignore[method-assign]

    with capture_logs() as logs:
        await env.tick(due)

    assert env.fork_calls("reassign") == []
    assert list(env.state_db.transfers) == ["b1:other"]
    assert not any(log["log_level"] == "error" for log in logs)


async def test_keep_lock_lost_before_an_attempt_inserts_nothing_and_calls_nothing(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    answers = iter([True, False])  # the tick's own check, then the first attempt
    env.controller._keep_lock = AsyncMock(side_effect=lambda: next(answers))  # type: ignore[method-assign]  # noqa: SLF001

    await env.tick(due)

    assert env.controller._keep_lock.await_count == 2  # noqa: SLF001
    assert env.fork_calls() == []
    assert env.state_db.transfers == {}


async def test_assignment_version_none_plans_nothing_and_logs_one_config_error(env: TransferEnv) -> None:
    env.book(version=None)  # type: ignore[arg-type]
    env.book("b2", start=hours(52), version=None)  # type: ignore[arg-type]

    with capture_logs() as logs:
        result = await env.tick()

    assert result == ZEROS
    assert env.to_chat(1) == []
    assert env.row() is None
    assert env.fork_calls() == []
    errors = [log for log in logs if log["log_level"] == "error" and "configuration error" in log["event"]]
    assert len(errors) == 1


async def test_exception_in_one_booking_does_not_stop_the_next(env: TransferEnv) -> None:
    env.book("b1")
    env.book("b2", start=hours(52))
    original = env.state_db.insert_booking_state

    async def flaky(*, state: Any) -> bool:
        if state.booking_uid == "b1":
            msg = "boom"
            raise RuntimeError(msg)
        return await original(state=state)

    env.state_db.insert_booking_state = flaky  # type: ignore[method-assign]

    with capture_logs() as logs:
        result = await env.tick()

    assert result["club_warned"] == 1
    assert env.row("b2") is not None
    failures = [log for log in logs if "item failed" in log["event"]]
    assert failures
    assert failures[0]["booking_uid"] == "b1"
    assert "RuntimeError" in failures[0]["event"]


async def test_logs_carry_uids_only(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.checks[1] = ClubAccessError("secret@example.test")

    with capture_logs() as logs:
        await env.tick(due)

    text = " ".join(str(log) for log in logs)
    assert "secret@example.test" not in text
    assert "u1@example.test" not in text
    assert "Psychologist 1" not in text


# Outcomes of the command


async def test_refused_without_reason_is_retried_next_tick_with_a_new_key_without_alert(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(refused(None))

    with capture_logs() as logs:
        await env.tick(due)
    env.reassign.script_reassign(refused(None))
    await env.tick(due + MINUTE)

    assert env.attempt_keys() == ["b1:k1", "b1:k2"]
    assert env.admin_texts() == []
    assert any(log["log_level"] == "error" and "own error" in log["event"] for log in logs)
    assert env.state_db.transfers["b1:k1"].status == "refused"


async def test_refused_booking_changed_is_evaluated_again_next_tick(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(refused("booking_changed"))

    await env.tick(due)
    env.hand_over()
    await env.tick(due + MINUTE)

    assert env.attempt_keys() == ["b1:k1", "b1:k2"]
    assert env.admin_texts() == []


async def test_refused_too_late_closes_like_late(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(refused("too_late"))

    await env.tick(due)
    await env.tick(due + MINUTE)

    assert env.row().closed_reason == "deadline_missed"
    assert len(env.fork_calls("reassign")) == 1
    assert len(env.admin_texts()) == 1


@pytest.mark.parametrize("reason", ["commercial", "not_permitted"])
async def test_refused_commercial_or_not_permitted_closes_and_alerts(env: TransferEnv, reason: str) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(refused(reason))

    await env.tick(due)
    await env.tick(due + MINUTE)

    assert env.row().closed_reason == reason
    assert len(env.fork_calls("reassign")) == 1
    assert len(env.admin_texts()) == 1


async def test_cancelled_answer_to_the_command_counts_as_booking_changed(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(outcome("cancelled"))

    await env.tick(due)

    stored = env.state_db.transfers["b1:k1"]
    assert (stored.status, stored.reason) == ("refused", "booking_changed")
    assert env.row().closed_at is None


async def test_in_progress_answer_leaves_the_attempt_open(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(outcome("in_progress"))

    await env.tick(due)

    assert env.state_db.transfers["b1:k1"].status == "open"
    assert env.row().closed_at is None


async def test_finish_false_follows_the_stored_status(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.hand_over()
    original = env.state_db.finish_transfer

    async def lost_race(**kwargs: Any) -> bool:
        # Another path recorded a refusal first; the answer in hand says "reassigned".
        await original(
            **{**kwargs, "status": "refused", "reason": "commercial", "to_user_uuid": None, "result_version": None},
        )
        return False

    env.state_db.finish_transfer = lost_race  # type: ignore[method-assign]

    result = await env.tick(due)

    assert result["club_transferred"] == 0
    assert env.row().closed_reason == "commercial"
    assert len(env.to_chat(1)) == 1
    assert env.meeting.calls == []
    assert len(env.admin_texts()) == 1


# Completion


async def test_successful_transfer_completes_in_the_same_tick(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.hand_over()

    result = await env.tick(due)

    assert result == {**ZEROS, "club_transferred": 1}
    transfer = env.state_db.transfers["b1:k1"]
    assert (transfer.status, transfer.to_user_uuid, transfer.result_version) == ("reassigned", uid(2), 4)
    assert transfer.completed_at == due
    assert env.row().closed_reason == "transferred"
    assert len(env.to_chat(1)) == 2
    assert "передана" in env.to_chat(1)[1]
    assert env.meeting.calls == [("reassign_organizer_locked", "b1"), ("published_link_locked", "b1")]
    assert [
        (call.user.id, call.meeting_url, call.telegram, call.email) for call in env.notifications.new_organizer_calls
    ] == [
        (2, env.meeting.link, True, True),
    ]


async def test_timeout_then_reassigned_result_completes_once(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.pending_move = (2, 4, None)

    first = await env.tick(due)

    assert first["club_transferred"] == 0
    assert env.state_db.transfers["b1:k1"].status == "open"
    env.pay(1)  # the previous psychologist pays in the meantime
    env.reassign.set_result("b1:k1", moved())

    second = await env.tick(due + MINUTE)
    third = await env.tick(due + 2 * MINUTE)

    assert second["club_transferred"] == 1
    assert third["club_transferred"] == 0
    assert env.state_db.transfers["b1:k1"].completed_at is not None
    assert env.row().closed_reason == "transferred"
    assert len(env.to_chat(1)) == 2
    assert [call for call in env.meeting.calls if call[0] == "reassign_organizer_locked"] == [
        ("reassign_organizer_locked", "b1"),
    ]
    assert len(env.notifications.new_organizer_calls) == 1


async def test_restart_after_result_saved_and_lost_webhook_is_completed_by_recovery(env: TransferEnv) -> None:
    """Seeded webhook: the webhook never came; the stored result is all there is."""
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4, finished_at=NOW)

    result = await env.tick()

    assert result["club_transferred"] == 1
    assert len(env.to_chat(1)) == 1
    assert env.meeting.calls[0] == ("reassign_organizer_locked", "b1")
    assert [call.user.id for call in env.notifications.new_organizer_calls] == [2]
    assert env.state_db.transfers["b1:seed"].completed_at is not None


async def test_zoom_error_is_retried_on_the_next_tick_and_new_host_is_notified_after_it(env: TransferEnv) -> None:
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    env.meeting.script_reassign(RuntimeError("zoom down"))

    first = await env.tick()

    assert first["club_transferred"] == 0
    assert env.notifications.new_organizer_calls == []
    assert env.state_db.transfers["b1:seed"].completed_at is None
    assert len(env.to_chat(1)) == 1

    second = await env.tick(NOW + MINUTE)

    assert second["club_transferred"] == 1
    assert [call.user.id for call in env.notifications.new_organizer_calls] == [2]
    assert len(env.to_chat(1)) == 1


async def test_failure_between_the_two_notifications_resumes_with_the_second(env: TransferEnv) -> None:
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    env.notifications.script_new_organizer(NewOrganizerDeliveryDTO(telegram="delivered", email="failed"))

    await env.tick()
    stored = env.state_db.transfers["b1:seed"]
    assert (stored.new_notified_at is not None, stored.new_emailed_at, stored.completed_at) == (True, None, None)
    await env.tick(NOW + MINUTE)

    assert [(call.telegram, call.email) for call in env.notifications.new_organizer_calls] == [
        (True, True),
        (False, True),
    ]
    assert env.state_db.transfers["b1:seed"].completed_at is not None


async def test_restart_after_zoom_done_sends_the_link_without_touching_zoom_again(env: TransferEnv) -> None:
    env.book(owner=2, version=4)
    await env.seed_transfer(
        status="reassigned",
        to_user_uuid=uid(2),
        result_version=4,
        previous_notified_at=NOW,
        zoom_done_at=NOW,
    )
    env.rewire()  # the process restarted: a new controller and completer on the same state

    await env.tick(NOW + MINUTE)

    assert env.meeting.calls == [("published_link_locked", "b1")]
    assert [call.meeting_url for call in env.notifications.new_organizer_calls] == [env.meeting.link]
    assert env.to_chat(1) == []
    assert env.state_db.transfers["b1:seed"].completed_at is not None


async def test_none_link_for_an_accepted_booking_is_not_marked_as_done(env: TransferEnv) -> None:
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    env.meeting.script_reassign(None)

    await env.tick()

    stored = env.state_db.transfers["b1:seed"]
    assert stored.zoom_done_at is None
    assert env.notifications.new_organizer_calls == []
    assert stored.completed_at is None

    await env.tick(NOW + MINUTE)

    assert env.state_db.transfers["b1:seed"].zoom_done_at is not None
    assert len(env.notifications.new_organizer_calls) == 1


async def test_pending_link_is_left_for_the_next_tick_and_never_awaited(env: TransferEnv) -> None:
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    env.meeting.script_link(PublishedLinkDTO(state="pending", url=None))

    await env.tick()

    assert env.notifications.new_organizer_calls == []
    assert env.state_db.transfers["b1:seed"].completed_at is None
    assert env.meeting.calls.count(("published_link_locked", "b1")) == 1


async def test_gone_booking_is_skipped_as_stale_and_completed(env: TransferEnv) -> None:
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    env.meeting.script_link(PublishedLinkDTO(state="gone", url=None))

    await env.tick()

    stored = env.state_db.transfers["b1:seed"]
    assert (stored.skipped_stale, stored.completed_at is not None) == (True, True)
    assert env.notifications.new_organizer_calls == []


async def test_new_host_without_chat_is_completed_by_email_alone(env: TransferEnv) -> None:
    env.person(3, unpaid=False, telegram_chat_id=None)
    env.book(owner=3, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(3), result_version=4)
    bot = AsyncMock()
    email = FakeEmailController()
    real = NotificationController(db=None, bot=bot, settings=env.settings, email_controller=email)  # type: ignore[arg-type]
    env.rewire(notifications=real)

    result = await env.tick()

    assert result["club_transferred"] == 1
    assert [call["to_email"] for call in email.calls] == ["u3@example.test"]
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [10]
    stored = env.state_db.transfers["b1:seed"]
    assert (stored.new_notified_at is not None, stored.new_emailed_at is not None) == (True, True)


async def test_telegram_error_with_successful_email_is_retried_only_for_telegram(env: TransferEnv) -> None:
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    bot = AsyncMock()
    bot.send_message.side_effect = [None, RuntimeError("telegram down"), None]
    email = FakeEmailController()
    env.rewire(notifications=NotificationController(db=None, bot=bot, settings=env.settings, email_controller=email))  # type: ignore[arg-type]

    first = await env.tick()
    mid = env.state_db.transfers["b1:seed"]
    assert (mid.new_notified_at, mid.new_emailed_at is not None, mid.completed_at) == (None, True, None)
    second = await env.tick(NOW + MINUTE)

    assert (first["club_transferred"], second["club_transferred"]) == (0, 1)
    # The previous psychologist once, the new one twice.
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [10, 20, 20]
    assert len(email.calls) == 1
    assert env.state_db.transfers["b1:seed"].completed_at is not None


async def test_service_user_as_previous_psychologist_is_not_messaged() -> None:
    env = TransferEnv(booking_service_user_id=1)
    env.person(2, unpaid=False)
    env.add_user(1)
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)

    await env.tick()

    assert env.to_chat(1) == []
    stored = env.state_db.transfers["b1:seed"]
    assert (stored.previous_notified_at is not None, stored.completed_at is not None) == (True, True)
    assert [call.user.id for call in env.notifications.new_organizer_calls] == [2]


async def test_new_organizer_other_than_the_named_one_notifies_nobody(env: TransferEnv) -> None:
    env.person(3, unpaid=False)
    env.book(owner=3, version=4)  # the booking is held by 3, the result names 2
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)

    with capture_logs() as logs:
        result = await env.tick()

    assert result["club_transferred"] == 0
    assert env.to_chat(1) == []
    assert env.meeting.calls == []
    assert env.notifications.new_organizer_calls == []
    stored = env.state_db.transfers["b1:seed"]
    assert (stored.previous_notified_at, stored.completed_at) == (None, None)
    assert any(log["log_level"] == "error" for log in logs)


async def test_transferred_booking_unpaid_at_new_host_is_handled_as_his(env: TransferEnv) -> None:
    env.person(2)  # the colleague is unpaid as well
    due = await warn_and_get_due(env)
    env.hand_over()
    await env.tick(due)

    result = await env.tick(due + MINUTE)

    assert result["club_warned"] == 1
    assert len(env.to_chat(2)) == 1
    assert env.row("b1", 2).decision == "transfer"
    assert env.row("b1", 1).closed_reason == "transferred"
    assert env.row("b1", 2).transfer_not_before == due + MINUTE + timedelta(hours=1)


# Recovery


async def test_timeout_then_unknown_key_is_cancelled_without_transfer(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.reassign.set_result("b1:k1", outcome("unknown"))
    env.reassign.set_cancel("b1:k1", outcome("cancelled"))
    await env.tick(due)

    await env.tick(due + MINUTE)

    stored = env.state_db.transfers["b1:k1"]
    assert stored.status == "cancelled"
    assert stored.completed_at is None
    assert [call.method for call in env.fork_calls()] == ["reassign", "result", "cancel"]
    assert len(env.to_chat(1)) == 1
    assert env.meeting.calls == []
    assert env.row().closed_at is None


async def test_unknown_then_cancel_returns_reassigned_is_completed(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.pending_move = (2, 4, None)
    await env.tick(due)
    env.reassign.set_result("b1:k1", outcome("unknown"))
    env.reassign.set_cancel("b1:k1", moved())

    result = await env.tick(due + MINUTE)

    assert result["club_transferred"] == 1
    stored = env.state_db.transfers["b1:k1"]
    assert (stored.status, stored.completed_at is not None) == ("reassigned", True)


async def test_cancel_timeout_keeps_intent_open_and_blocks_new_attempts(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.reassign.set_result("b1:k1", outcome("unknown"))
    env.reassign.set_cancel("b1:k1", BookingReassignError("timeout"))
    await env.tick(due)

    for step in (1, 2, 3):
        await env.tick(due + step * MINUTE)

    assert env.state_db.transfers["b1:k1"].status == "open"
    assert len(env.fork_calls("reassign")) == 1
    assert [call.method for call in env.fork_calls()].count("cancel") == 3


async def test_lost_cancel_answer_then_cancelled_closes_intent(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.reassign.set_result("b1:k1", outcome("unknown"), outcome("cancelled"))
    env.reassign.set_cancel("b1:k1", BookingReassignError("timeout"))
    await env.tick(due)
    await env.tick(due + MINUTE)
    assert env.state_db.transfers["b1:k1"].status == "open"

    await env.tick(due + 2 * MINUTE)

    assert env.state_db.transfers["b1:k1"].status == "cancelled"


async def test_attempt_in_progress_for_five_minutes_is_cancelled(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(BookingReassignError("timeout"))
    env.reassign.set_result("b1:k1", outcome("in_progress"))
    env.reassign.set_cancel("b1:k1", outcome("cancelled"))
    await env.tick(due)

    await env.tick(due + timedelta(minutes=4, seconds=59))
    assert [call.method for call in env.fork_calls()].count("cancel") == 0
    await env.tick(due + timedelta(minutes=5, seconds=1))

    assert [call.method for call in env.fork_calls()].count("cancel") == 1
    assert env.state_db.transfers["b1:k1"].status == "cancelled"


async def test_final_result_of_an_open_attempt_is_recorded(env: TransferEnv) -> None:
    await env.seed_transfer("b1:k9")
    env.book()
    env.reassign.set_result("b1:k9", refused("no_candidate"))

    await env.tick()

    stored = env.state_db.transfers["b1:k9"]
    assert (stored.status, stored.reason) == ("refused", "no_candidate")


async def test_recovery_runs_in_the_tick_whose_snapshot_failed(env: TransferEnv) -> None:
    await env.seed_transfer("b1:k9")
    env.reassign.set_result("b1:k9", refused("booking_changed"))
    env.club.set_snapshot(ClubAccessError("down"))

    await env.run()

    assert env.state_db.transfers["b1:k9"].status == "refused"


async def test_recovery_batch_is_bounded_and_oldest_first() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    for number in (1, 2, 3):
        env.book(f"b{number}")
        await env.seed_transfer(f"b{number}:k", booking_uid=f"b{number}", created_at=NOW + number * MINUTE)
        env.reassign.set_result(f"b{number}:k", outcome("in_progress"))

    await env.tick(NOW + 10 * MINUTE)

    asked = [call.arguments["attempt_key"] for call in env.fork_calls("result")]
    assert asked == ["b1:k", "b2:k"]
    await env.tick(NOW + 11 * MINUTE)
    # The rows asked last time go to the back of the line: the third one is next, then the first again.
    assert [call.arguments["attempt_key"] for call in env.fork_calls("result")][2:] == ["b3:k", "b1:k"]


async def test_open_attempts_that_cannot_be_read_do_not_hide_the_next_one() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    for number in (1, 2, 3):
        env.book(f"b{number}")
        await env.seed_transfer(f"b{number}:k", booking_uid=f"b{number}", created_at=NOW + number * MINUTE)
    env.reassign.set_result("b1:k", BookingReassignError("timeout"))
    env.reassign.set_result("b2:k", BookingReassignError("timeout"))
    env.reassign.set_result("b3:k", outcome("cancelled"))

    for step in range(3):
        await env.tick(NOW + (10 + step) * MINUTE)

    assert env.state_db.transfers["b3:k"].status == "cancelled"
    assert env.state_db.transfers["b1:k"].status == "open"
    assert env.state_db.transfers["b2:k"].status == "open"


async def test_stuck_open_attempts_are_asked_again_in_turn() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    for number in (1, 2, 3):
        env.book(f"b{number}", start=NOW + timedelta(hours=1))
        await env.seed_transfer(f"b{number}:k", booking_uid=f"b{number}", created_at=NOW + number * MINUTE)
        env.reassign.set_result(f"b{number}:k", BookingReassignError("timeout"))

    for step in range(3):
        await env.tick(NOW + (10 + step) * MINUTE)

    asked = [call.arguments["attempt_key"] for call in env.fork_calls("result")]
    assert set(asked) == {"b1:k", "b2:k", "b3:k"}
    assert [asked.count(key) for key in ("b1:k", "b2:k", "b3:k")] == [3, 2, 1]  # in turn, nothing is forgotten


async def test_unfinished_hand_overs_that_stay_unfinished_do_not_hide_the_next_one() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    env.person(2, unpaid=False)
    for number in (1, 2, 3):
        env.book(f"p{number}", owner=2, version=1, start=hours(5))
        await env.seed_transfer(
            f"p{number}:k",
            booking_uid=f"p{number}",
            status="reassigned",
            to_user_uuid=uid(2),
            result_version=4,
            created_at=NOW + number * MINUTE,
        )
    seen: list[str] = []

    async def lost_webhook(*, attempt_key: str) -> bool:
        seen.append(attempt_key)
        if attempt_key != "p3:k":
            return False
        await env.state_db.complete_transfer(attempt_key=attempt_key, now=NOW)
        return True

    env.completer.complete_transfer = lost_webhook  # type: ignore[method-assign]

    for step in range(3):
        await env.tick(NOW + (10 + step) * MINUTE)

    assert "p3:k" in seen
    assert env.state_db.transfers["p3:k"].completed_at is not None


async def test_deferred_reassignments_that_stay_deferred_do_not_hide_the_next_one() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    env.person(2, unpaid=False)
    for number in (1, 2, 3):
        env.book(f"d{number}", owner=2, version=5, start=hours(5))
        await env.state_db.defer_reassign(booking_uid=f"d{number}", assignment_version=5, now=NOW + number * MINUTE)
    env.booking_controller.handle_reassigned_for_current.side_effect = lambda *, booking_uid: booking_uid == "d3"

    for step in range(3):
        await env.tick(NOW + (10 + step) * MINUTE)

    assert sorted(env.state_db.pending) == ["d1", "d2"]


async def test_keep_lock_is_called_between_recovery_items(env: TransferEnv) -> None:
    for number in (1, 2, 3):
        env.book(f"b{number}")
        await env.seed_transfer(f"b{number}:k", booking_uid=f"b{number}")
        env.reassign.set_result(f"b{number}:k", outcome("in_progress"))
    answers = iter([True, False])
    env.controller._keep_lock = AsyncMock(side_effect=lambda: next(answers, False))  # type: ignore[method-assign]  # noqa: SLF001

    await env.tick()

    assert len(env.fork_calls("result")) == 1


async def test_in_progress_result_within_five_minutes_just_waits(env: TransferEnv) -> None:
    await env.seed_transfer("b1:k9")
    env.book()
    env.reassign.set_result("b1:k9", outcome("in_progress"))

    await env.tick(NOW + timedelta(minutes=2))

    assert [call.method for call in env.fork_calls()] == ["result"]
    assert env.state_db.transfers["b1:k9"].status == "open"


# Switch-off


async def test_switch_off_after_warning_keeps_bookings_and_alerts(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    env.settings.club_access_transfers_enabled = False

    await env.tick(NOW + MINUTE)
    await env.tick(NOW + 2 * MINUTE)

    assert env.row().closed_reason == "switch_off"
    assert env.fork_calls() == []
    assert len(env.admin_texts()) == 1
    assert "отключена" in env.admin_texts()[0]
    assert env.booking().user_id == 1


async def test_switch_off_leaves_open_attempts_to_recovery(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    await env.seed_transfer("b1:k9")
    env.reassign.set_result("b1:k9", outcome("in_progress"))
    env.settings.club_access_transfers_enabled = False

    await env.tick(NOW + MINUTE)

    assert env.state_db.transfers["b1:k9"].status == "open"
    assert env.row().closed_at is None  # closed only after recovery settles the attempt
    assert [call.method for call in env.fork_calls()] == ["result"]


# Dry mode


async def test_dry_mode_logs_intentions_and_changes_nothing() -> None:
    env = TransferEnv(club_access_dry_run=True)
    env.person(1)
    env.person(2, unpaid=False)
    env.book()
    env.book("b2", start=hours(40), event_type_id=COMMERCIAL)
    rows_before = dict(env.state_db.booking_rows)
    transfers_before = dict(env.state_db.transfers)

    with capture_logs() as logs:
        result = await env.tick()

    assert result["club_warned"] == 1
    assert env.fork_calls() == []
    assert env.notifications.sent == []
    assert env.meeting.calls == []
    assert env.state_db.booking_rows == rows_before
    assert env.state_db.transfers == transfers_before
    assert env.cache.store == {}
    events = [log["event"] for log in logs if log["event"].startswith("Club access dry run:")]
    assert any("warn" in event and "b1" in event for event in events)
    assert any("keep" in event and "b2" in event for event in events)
    assert env.state_db.pending == {}


# Deferred reassignments (seeded webhook state)


async def test_pending_reassign_waits_while_an_attempt_is_open(env: TransferEnv) -> None:
    env.book(owner=2, version=5)
    await env.seed_transfer("b1:k9")
    env.reassign.set_result("b1:k9", outcome("in_progress"))
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)

    await env.tick()

    env.booking_controller.handle_reassigned_for_current.assert_not_awaited()
    assert [row.booking_uid for row in await env.state_db.pending_reassigns()] == ["b1"]


async def test_pending_reassign_takes_the_ordinary_path_and_is_cleared_with_the_read_version(env: TransferEnv) -> None:
    env.book(owner=2, version=5)
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)

    await env.tick()

    env.booking_controller.handle_reassigned_for_current.assert_awaited_once_with(booking_uid="b1")
    assert await env.state_db.pending_reassigns() == []


async def test_a_newer_pending_version_stays_until_the_next_tick(env: TransferEnv) -> None:
    env.book(owner=2, version=5)
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=6, now=NOW)

    await env.tick()

    env.booking_controller.handle_reassigned_for_current.assert_awaited_once()
    assert [row.assignment_version for row in await env.state_db.pending_reassigns()] == [6]


async def test_pending_reassign_of_a_bot_transfer_goes_to_the_completer(env: TransferEnv) -> None:
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4, completed_at=NOW)
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=4, now=NOW)

    await env.tick()

    env.booking_controller.handle_reassigned_for_current.assert_not_awaited()
    assert await env.state_db.pending_reassigns() == []


async def test_pending_failure_keeps_the_row(env: TransferEnv) -> None:
    env.book(owner=2, version=5)
    env.booking_controller.handle_reassigned_for_current.side_effect = RuntimeError("zoom")
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)

    await env.tick()

    assert len(await env.state_db.pending_reassigns()) == 1


# Fix round 1


def unpay(env: TransferEnv, number: int) -> None:
    env.accesses[number] = replace(env.accesses[number], unpaid_from=UNPAID_FROM)


async def test_blocked_previous_notice_does_not_hold_zoom_and_new_host_and_is_given_up_after_the_start(
    env: TransferEnv,
) -> None:
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    env.notifications.script_send_to_chat("failed")

    first = await env.tick()

    assert first["club_transferred"] == 0
    assert env.meeting.calls[0] == ("reassign_organizer_locked", "b1")
    assert [call.user.id for call in env.notifications.new_organizer_calls] == [2]
    stored = env.state_db.transfers["b1:seed"]
    assert (stored.previous_notified_at, stored.completed_at) == (None, None)
    assert env.admin_texts() == []

    env.notifications.script_send_to_chat("failed")
    zoom_calls = list(env.meeting.calls)
    between = await env.tick(NOW + MINUTE)

    assert between["club_transferred"] == 0
    assert len(env.to_chat(1)) == 2  # only the previous notice is retried
    assert len(env.notifications.new_organizer_calls) == 1
    assert [call for call in env.meeting.calls if call[0] == "reassign_organizer_locked"] == [
        call for call in zoom_calls if call[0] == "reassign_organizer_locked"
    ]
    assert env.admin_texts() == []

    after_start = hours(50) + MINUTE
    second = await env.tick(after_start)
    third = await env.tick(after_start + MINUTE)

    assert second["club_transferred"] == 1
    assert third["club_transferred"] == 0
    stored = env.state_db.transfers["b1:seed"]
    assert (stored.previous_notified_at is not None, stored.completed_at is not None) == (True, True)
    assert len(env.to_chat(1)) == 2  # nothing is sent after the start
    assert len(env.admin_texts()) == 1
    assert "attempt_key=b1:seed" in env.admin_texts()[0]
    assert len(env.notifications.new_organizer_calls) == 1


async def test_missing_notices_are_given_up_for_a_cancelled_booking(env: TransferEnv) -> None:
    env.book(owner=2, version=4, status="cancelled")
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    env.state_db.mark_transfer = env.state_db.mark_transfer  # the real marks

    await env.tick()

    stored = env.state_db.transfers["b1:seed"]
    assert stored.completed_at is not None
    assert env.to_chat(1) == []
    assert env.notifications.new_organizer_calls == []
    assert len(env.admin_texts()) == 1
    assert "Необходимо проверить" in env.admin_texts()[0]


async def test_identity_mismatch_alerts_once_retries_before_the_start_and_closes_after_it(env: TransferEnv) -> None:
    env.person(3, unpaid=False)
    env.book(owner=3, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)

    await env.tick()
    await env.tick(NOW + MINUTE)

    stored = env.state_db.transfers["b1:seed"]
    assert stored.completed_at is None
    assert len(env.admin_texts()) == 1
    assert env.notifications.new_organizer_calls == []

    await env.tick(hours(50) + MINUTE)

    stored = env.state_db.transfers["b1:seed"]
    assert (stored.skipped_stale, stored.completed_at is not None) == (True, True)
    assert len(env.admin_texts()) == 1
    assert env.meeting.calls == []


async def test_older_booking_than_the_result_is_closed_after_the_start(env: TransferEnv) -> None:
    env.book(owner=2, version=1)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)

    await env.tick()
    assert env.state_db.transfers["b1:seed"].completed_at is None
    await env.tick(hours(50) + MINUTE)

    assert env.state_db.transfers["b1:seed"].completed_at is not None
    assert len(env.admin_texts()) == 1


async def test_stuck_reassigned_rows_do_not_delay_an_open_attempt() -> None:
    env = TransferEnv()
    env.person(1)
    env.person(2, unpaid=False)
    for number in range(25):
        env.book(f"s{number}", owner=2, version=1)
        await env.seed_transfer(
            f"s{number}:k",
            booking_uid=f"s{number}",
            status="reassigned",
            to_user_uuid=uid(2),
            result_version=4,
            created_at=NOW - timedelta(minutes=100 - number),
        )
    env.book("b1")
    await env.seed_transfer("b1:k", created_at=NOW)
    env.reassign.set_result("b1:k", outcome("in_progress"))

    await env.tick()

    assert [call.arguments["attempt_key"] for call in env.fork_calls("result")] == ["b1:k"]


async def test_reassigned_rows_before_their_start_come_before_rows_past_it() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    env.person(2, unpaid=False)
    for number in range(3):
        env.book(f"p{number}", owner=2, version=1, start=NOW - timedelta(hours=1))
        await env.seed_transfer(
            f"p{number}:k",
            booking_uid=f"p{number}",
            status="reassigned",
            to_user_uuid=uid(2),
            result_version=4,
            created_at=NOW - timedelta(minutes=100 - number),
        )
    env.book("a", owner=2, version=1, start=hours(5))
    await env.seed_transfer("a:k", booking_uid="a", status="reassigned", to_user_uuid=uid(2), result_version=4)
    seen: list[str] = []
    original = env.completer.complete_transfer

    async def recorded(*, attempt_key: str) -> bool:
        seen.append(attempt_key)
        return await original(attempt_key=attempt_key)

    env.completer.complete_transfer = recorded  # type: ignore[method-assign]

    await env.tick()

    assert seen[0] == "a:k"
    assert len(seen) == 2  # the batch bound stays


async def test_recovery_reads_the_starts_of_all_unfinished_rows_in_one_query() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    env.person(2, unpaid=False)
    for number in range(12):
        env.book(f"p{number:02d}", owner=2, version=1, start=hours(5))
        await env.seed_transfer(
            f"p{number:02d}:k",
            booking_uid=f"p{number:02d}",
            status="reassigned",
            to_user_uuid=uid(2),
            result_version=4,
            created_at=NOW - timedelta(minutes=100 - number),
        )

    await env.tick()

    assert env.booking_db.get_booking_starts_calls == [[f"p{number:02d}" for number in range(12)]]


async def test_stuck_upcoming_rows_do_not_shut_out_the_started_ones_and_all_get_their_turn() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    env.person(2, unpaid=False)
    for number in range(3):
        env.book(f"a{number}", owner=2, version=1, start=hours(5))
        env.book(f"p{number}", owner=2, version=1, start=NOW - timedelta(hours=1))
        for prefix in ("a", "p"):
            await env.seed_transfer(
                f"{prefix}{number}:k",
                booking_uid=f"{prefix}{number}",
                status="reassigned",
                to_user_uuid=uid(2),
                result_version=4,
                created_at=NOW - timedelta(minutes=100 - number),
            )
    seen: list[str] = []

    async def never_finishes(*, attempt_key: str) -> bool:
        seen.append(attempt_key)
        return False

    env.completer.complete_transfer = never_finishes  # type: ignore[method-assign]

    await env.tick(NOW)
    assert any(key.startswith("p") for key in seen)  # a started row is reached in the very first tick
    for step in (1, 2):
        await env.tick(NOW + step * MINUTE)

    assert {"a0:k", "a1:k", "a2:k", "p0:k", "p1:k", "p2:k"} <= set(seen)


async def test_150_stuck_rows_past_their_start_do_not_hide_a_newer_upcoming_row() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    env.person(2, unpaid=False)
    for number in range(150):
        env.book(f"p{number:03d}", owner=2, version=1, start=NOW - timedelta(hours=1))
        await env.seed_transfer(
            f"p{number:03d}:k",
            booking_uid=f"p{number:03d}",
            status="reassigned",
            to_user_uuid=uid(2),
            result_version=4,
            created_at=NOW - timedelta(minutes=500 - number),
        )
    env.book("a", owner=2, version=1, start=hours(5))
    await env.seed_transfer("a:k", booking_uid="a", status="reassigned", to_user_uuid=uid(2), result_version=4)
    seen: list[str] = []
    original = env.completer.complete_transfer

    async def recorded(*, attempt_key: str) -> bool:
        seen.append(attempt_key)
        return await original(attempt_key=attempt_key)

    env.completer.complete_transfer = recorded  # type: ignore[method-assign]

    await env.tick()

    assert seen[0] == "a:k"
    assert len(seen) == 2  # the processing batch bound stays
    assert len(env.booking_db.get_booking_starts_calls) == 1


async def test_transfers_without_the_service_user_are_paused_and_the_error_is_logged_once() -> None:
    env = TransferEnv(booking_service_user_id=None)
    env.person(1)
    env.person(2, unpaid=False)
    env.book()

    with capture_logs() as logs:
        await env.tick()

    assert env.fork_calls("reassign") == []
    assert env.to_chat(1) == []
    errors = [log for log in logs if log["log_level"] == "error" and "service user" in log["event"]]
    assert len(errors) == 1


async def test_transfers_without_the_service_user_in_dry_mode_are_not_an_error() -> None:
    env = TransferEnv(booking_service_user_id=None, club_access_dry_run=True)
    env.person(1)
    env.book()

    with capture_logs() as logs:
        await env.tick()

    assert not any("service user" in log["event"] for log in logs)
    assert any("dry run: warn booking b1" in log["event"] for log in logs)  # dry planning still goes ahead


async def test_transfers_without_admin_chats_are_paused_and_the_error_is_logged_once() -> None:
    env = TransferEnv(admin_chat_ids=[])
    env.person(1)
    env.person(2, unpaid=False)
    env.book()

    with capture_logs() as logs:
        await env.tick()

    assert env.fork_calls("reassign") == []
    assert env.to_chat(1) == []
    errors = [log for log in logs if log["log_level"] == "error" and "admin chats" in log["event"]]
    assert len(errors) == 1


async def test_transfers_without_admin_chats_in_dry_mode_are_not_an_error() -> None:
    env = TransferEnv(admin_chat_ids=[], club_access_dry_run=True)
    env.person(1)
    env.book()

    with capture_logs() as logs:
        await env.tick()

    assert not any("admin chats" in log["event"] for log in logs)


async def test_stale_transfer_defers_the_newer_assignment_once(env: TransferEnv) -> None:
    """Seeded webhook: B -> C by hand over the unfinished bot transfer A -> B; the notice to A keeps failing."""
    env.person(3, unpaid=False)
    env.book(owner=3, version=5, reassign_by_id=2)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    env.notifications.script_send_to_chat("failed", "failed", "failed")

    for step in range(3):
        await env.tick(NOW + step * MINUTE)

    env.booking_controller.handle_reassigned_for_current.assert_awaited_once_with(booking_uid="b1")
    assert await env.state_db.pending_reassigns() == []
    assert env.meeting.calls == []
    stored = env.state_db.transfers["b1:seed"]
    assert (stored.skipped_stale, stored.completed_at) == (True, None)

    await env.tick(NOW + 3 * MINUTE)

    assert env.state_db.transfers["b1:seed"].completed_at is not None
    env.booking_controller.handle_reassigned_for_current.assert_awaited_once()


# Durable alerts of the booking rows


async def test_an_alert_that_was_not_delivered_is_sent_on_a_later_tick_and_once(env: TransferEnv) -> None:
    env.book(event_type_id=COMMERCIAL)
    env.notifications.script_send_to_chat("delivered", "failed")  # the keep notice, then the admin alert

    await env.tick()
    assert env.row().admin_alerts == ()
    await env.tick(NOW + MINUTE)
    await env.tick(NOW + 2 * MINUTE)

    assert len(env.admin_texts()) == 2
    assert env.row().admin_alerts == ("commercial",)


async def test_a_closing_alert_is_owed_after_the_closing_tick(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    env.admin_failure = None
    env.notifications.script_send_to_chat("failed")
    late = hours(26) + timedelta(seconds=35)

    await env.tick(late)
    assert env.row().closed_reason == "deadline_missed"
    assert env.row().admin_alerts == ("keep_notice",)  # only the message to the psychologist got through
    await env.tick(late + MINUTE)
    await env.tick(late + 2 * MINUTE)

    assert len(env.admin_texts()) == 2
    assert env.row().admin_alerts == ("keep_notice", "deadline_missed")


async def test_owed_alerts_of_existing_rows_are_delivered_in_dry_mode() -> None:
    env = TransferEnv(club_access_dry_run=True)
    env.person(1)
    await env.state_db.insert_booking_state(
        state=replace(
            __import__("app.dtos", fromlist=["ClubBookingStateDTO"]).ClubBookingStateDTO(
                booking_uid="b1",
                booking_user_uuid=uid(1),
                decision="keep",
                first_message_at=NOW,
                message_delivered=False,
            ),
        ),
    )

    with capture_logs() as logs:
        await env.tick()

    assert len(env.admin_texts()) == 2  # the keep decision and the undelivered warning
    assert env.state_db.booking_rows[("b1", uid(1))].admin_alerts != ()
    assert not any("alert owed" in log["event"] for log in logs)


# Deadline on a fresh clock


async def test_attempt_is_skipped_and_the_row_closed_when_the_fresh_clock_is_past_the_deadline(
    env: TransferEnv,
) -> None:
    due = await warn_and_get_due(env)
    env.drift = timedelta(hours=7)  # the tick started in time, the attempt would start after start - 24h

    await env.tick(due)

    assert env.fork_calls() == []
    assert env.state_db.transfers == {}
    assert env.row().closed_reason == "deadline_missed"
    assert len(env.admin_texts()) == 1


async def test_attempt_is_stamped_with_the_fresh_clock(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.drift = timedelta(minutes=2)
    env.reassign.script_reassign(refused("no_candidate"))

    await env.tick(due)

    assert env.state_db.transfers["b1:k1"].created_at == due + timedelta(minutes=2)


# Reopening closed decisions


async def test_unpaid_then_paid_then_unpaid_again_warns_again_and_transfers(env: TransferEnv) -> None:
    first_due = await warn_and_get_due(env)
    env.pay(1)
    await env.tick(NOW + MINUTE)
    assert env.row().closed_reason == "paid"
    unpay(env, 1)
    again = hours(21)

    result = await env.tick(again)

    assert result["club_warned"] == 1
    assert len(env.to_chat(1)) == 2
    row = env.row()
    assert (row.closed_at, row.decision) == (None, "transfer")
    assert row.transfer_not_before != first_due  # recomputed from the new warning, not kept from the first one
    assert row.transfer_not_before > again  # now plus the minimum wait, past the first window opening
    env.hand_over()
    done = await env.tick(row.transfer_not_before)
    assert done["club_transferred"] == 1


async def test_switch_off_then_switched_on_again_warns_again(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    env.settings.club_access_transfers_enabled = False
    await env.tick(NOW + MINUTE)
    assert env.row().closed_reason == "switch_off"
    assert len(env.admin_texts()) == 1
    env.settings.club_access_transfers_enabled = True

    result = await env.tick(NOW + 2 * MINUTE)

    assert result["club_warned"] == 1
    assert len(env.to_chat(1)) == 3  # the warning, the notice that the booking stays, the new warning
    assert (env.row().closed_at, env.row().admin_alerts) == (None, ())


async def test_unlinked_then_relinked_user_is_decided_afresh(env: TransferEnv) -> None:
    env.book()
    await env.tick()
    await env.state_db.close_booking_state(booking_uid="b1", booking_user_uuid=uid(1), reason="unlinked", now=NOW)

    result = await env.tick(NOW + MINUTE)

    assert result["club_warned"] == 1
    assert env.row().closed_at is None


@pytest.mark.parametrize("reason", ["transferred", "commercial", "not_permitted", "deadline_missed", "booking_gone"])
async def test_other_closings_are_final(env: TransferEnv, reason: str) -> None:
    env.book()
    await env.tick()
    await env.state_db.close_booking_state(booking_uid="b1", booking_user_uuid=uid(1), reason=reason, now=NOW)

    result = await env.tick(NOW + MINUTE)

    assert result["club_warned"] == 0
    assert env.row().closed_reason == reason


async def test_windows_off_configuration_error_closes_nothing() -> None:
    env = TransferEnv(club_access_windows_enabled=False)
    env.person(1)
    await env.state_db.insert_booking_state(
        state=replace(
            __import__("app.dtos", fromlist=["ClubBookingStateDTO"]).ClubBookingStateDTO(
                booking_uid="b1",
                booking_user_uuid=uid(1),
                decision="transfer",
                transfer_not_before=hours(20),
                first_message_at=NOW,
                message_delivered=True,
            ),
        ),
    )
    env.book()

    with capture_logs() as logs:
        await env.tick()

    assert env.row().closed_at is None
    assert env.admin_texts() == []
    assert env.fork_calls() == []
    assert any(log["log_level"] == "error" and "configuration" in log["event"] for log in logs)


# Deferred reassignments and the Zoom step


async def test_pending_row_is_kept_while_the_zoom_step_fails_and_cleared_after_success(env: TransferEnv) -> None:
    env.book(owner=2, version=5)
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)
    env.booking_controller.handle_reassigned_for_current.return_value = False

    await env.tick()
    await env.tick(NOW + MINUTE)

    assert len(await env.state_db.pending_reassigns()) == 1
    assert env.booking_controller.handle_reassigned_for_current.await_count == 2
    assert env.admin_texts() == []
    env.booking_controller.handle_reassigned_for_current.return_value = True

    await env.tick(NOW + 2 * MINUTE)

    assert await env.state_db.pending_reassigns() == []


async def test_pending_manual_change_after_the_start_is_closed_without_an_alert_or_touching_zoom(
    env: TransferEnv,
) -> None:
    env.book(owner=2, version=5)
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)

    with capture_logs() as logs:
        await env.tick(hours(50) + MINUTE)
    await env.tick(hours(50) + 2 * MINUTE)

    assert await env.state_db.pending_reassigns() == []
    assert env.admin_texts() == []
    assert any(log["log_level"] == "warning" and "started" in log["event"] for log in logs)
    env.booking_controller.handle_reassigned_for_current.assert_not_awaited()


# Fix round 2


async def _seed_unfinished_after_the_start(env: TransferEnv) -> None:
    """Seed a transfer whose Zoom step and notices are all missing (the tests then tick past the start)."""
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)


async def test_give_up_alert_that_fails_leaves_the_transfer_open_and_the_next_tick_completes_it(
    env: TransferEnv,
) -> None:
    await _seed_unfinished_after_the_start(env)
    started = hours(50) + MINUTE
    env.notifications.script_send_to_chat("failed")

    first = await env.tick(started)

    assert first["club_transferred"] == 0
    assert env.state_db.transfers["b1:seed"].completed_at is None

    second = await env.tick(started + MINUTE)
    third = await env.tick(started + 2 * MINUTE)

    assert (second["club_transferred"], third["club_transferred"]) == (1, 0)
    assert env.state_db.transfers["b1:seed"].completed_at is not None
    assert len(env.admin_texts()) == 2  # one lost, one delivered; nothing more once it was delivered


async def test_no_zoom_call_and_no_message_after_the_start(env: TransferEnv) -> None:
    await _seed_unfinished_after_the_start(env)

    await env.tick(hours(50) + MINUTE)

    assert [call for call in env.meeting.calls if call[0] == "reassign_organizer_locked"] == []
    assert env.to_chat(1) == []
    assert env.notifications.new_organizer_calls == []
    assert len(env.admin_texts()) == 1
    assert "attempt_key=b1:seed" in env.admin_texts()[0]
    assert "start=" in env.admin_texts()[0]
    assert env.state_db.transfers["b1:seed"].completed_at is not None


async def test_gone_booking_gives_one_incomplete_alert_and_completes(env: TransferEnv) -> None:
    await _seed_unfinished_after_the_start(env)
    env.booking_db.bookings.remove(env.booking())

    await env.tick()
    await env.tick(NOW + MINUTE)

    assert len(env.admin_texts()) == 1
    assert "Необходимо проверить" in env.admin_texts()[0]
    assert env.state_db.transfers["b1:seed"].completed_at is not None


async def test_gone_booking_stays_open_while_its_alert_is_not_delivered(env: TransferEnv) -> None:
    await _seed_unfinished_after_the_start(env)
    env.booking_db.bookings.remove(env.booking())
    env.notifications.script_send_to_chat("failed")

    await env.tick()
    assert env.state_db.transfers["b1:seed"].completed_at is None
    await env.tick(NOW + MINUTE)

    assert env.state_db.transfers["b1:seed"].completed_at is not None


async def test_identity_mismatch_after_the_start_stays_open_until_the_alert_is_delivered(env: TransferEnv) -> None:
    env.person(3, unpaid=False)
    env.book(owner=3, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)
    env.notifications.script_send_to_chat("failed")
    started = hours(50) + MINUTE

    await env.tick(started)
    assert env.state_db.transfers["b1:seed"].completed_at is None
    await env.tick(started + MINUTE)

    assert env.state_db.transfers["b1:seed"].completed_at is not None
    assert env.meeting.calls == []


# Alert details and the alerts pass


async def test_deadline_missed_alert_carries_start_and_the_reason(env: TransferEnv) -> None:
    await warn_and_get_due(env)

    await env.tick(hours(26) + timedelta(seconds=35))

    [text] = env.admin_texts()
    assert "start=" in text
    assert "reason=unpaid" in text
    assert env.row().closed_detail == "unpaid"


async def test_too_late_refusal_alert_carries_start_and_the_reason(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(refused("too_late"))

    await env.tick(due)

    [text] = env.admin_texts()
    assert "start=" in text
    assert "reason=too_late" in text


async def test_closing_and_keep_alerts_carry_the_start() -> None:
    env = TransferEnv()
    env.person(1)
    env.book(event_type_id=COMMERCIAL)

    await env.tick()

    [text] = env.admin_texts()
    assert "start=" in text
    assert "reason" not in text.replace("booking_uid", "")


async def test_switch_off_alert_carries_the_start(env: TransferEnv) -> None:
    await warn_and_get_due(env)
    env.settings.club_access_transfers_enabled = False

    await env.tick(NOW + MINUTE)

    [text] = env.admin_texts()
    assert "start=" in text


async def test_an_open_row_older_than_48_hours_still_gets_its_alert() -> None:
    env = TransferEnv()
    env.person(1, unpaid=False)
    env.book()
    await env.state_db.insert_booking_state(
        state=ClubBookingStateDTO(
            booking_uid="b1",
            booking_user_uuid=uid(1),
            decision="keep",
            first_message_at=NOW - timedelta(days=5),
            message_delivered=True,
        ),
    )

    await env.tick()

    assert len(env.admin_texts()) == 1


async def test_a_cancelled_tick_sends_no_alerts_and_an_ordinary_failure_still_does(env: TransferEnv) -> None:
    env.book(event_type_id=COMMERCIAL)
    env.notifications.script_send_to_chat("delivered", "failed")  # the keep notice, then the lost admin alert
    await env.tick()
    assert env.row().admin_alerts == ()
    sent = len(env.notifications.sent)

    env.controller._plan = AsyncMock(side_effect=asyncio.CancelledError)  # type: ignore[method-assign]  # noqa: SLF001
    with pytest.raises(asyncio.CancelledError):
        await env.tick(NOW + MINUTE)

    assert len(env.notifications.sent) == sent

    env.controller._plan = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]  # noqa: SLF001
    await env.tick(NOW + 2 * MINUTE)

    assert len(env.notifications.sent) == sent + 1
    assert env.row().admin_alerts == ("commercial",)


# Load control


async def test_no_candidate_backs_off_for_ten_minutes_but_the_deadline_wins(env: TransferEnv) -> None:
    due = await warn_and_get_due(env)
    env.reassign.script_reassign(refused("no_candidate"), refused("no_candidate"))
    await env.tick(due)

    for minutes in (1, 5, 9):
        await env.tick(due + minutes * MINUTE)
    assert len(env.fork_calls("reassign")) == 1
    await env.tick(due + 10 * MINUTE)
    assert len(env.fork_calls("reassign")) == 2

    late = hours(26) + timedelta(seconds=5)
    await env.tick(late)

    assert len(env.fork_calls("reassign")) == 2
    assert env.row().closed_reason == "deadline_missed"


async def test_at_most_three_attempts_per_tick_earliest_consultation_first(env: TransferEnv) -> None:
    for number in range(5):
        env.book(f"b{number + 1}", start=hours(50 + number))
    await env.tick()
    due = hours(24)
    env.reassign.script_reassign(*[refused("no_candidate")] * 5)

    first = await env.tick(due)
    first_keys = [call.arguments["booking_uid"] for call in env.fork_calls("reassign")]
    second = await env.tick(due + MINUTE)

    assert first_keys == ["b1", "b2", "b3"]
    assert [call.arguments["booking_uid"] for call in env.fork_calls("reassign")][3:] == ["b4", "b5"]
    assert first["club_transferred"] == second["club_transferred"] == 0


async def _eleven_due(env: TransferEnv, count: int = 11) -> datetime:
    for number in range(1, count + 1):
        env.person(number)
        env.book(f"w{number}", owner=number)
    await env.tick()
    return hours(20)


def _limit_alerts(env: TransferEnv) -> list[str]:
    return [text for text in env.admin_texts() if "count=" in text]


async def test_more_due_hand_overs_than_the_limit_pause_all_of_them_and_the_rest_of_the_tick_goes_on() -> None:
    env = TransferEnv(club_access_max_changes_per_tick=10)
    due = await _eleven_due(env)
    env.person(20, unpaid=False)
    env.accesses[20] = replace(env.accesses[20], unpaid_from=UNPAID_FROM)  # a window write for him
    env.book("n20", owner=20)

    result = await env.tick(due)

    assert env.fork_calls() == []
    assert (result["club_windows"], result["club_warned"]) == (1, 1)
    assert len(_limit_alerts(env)) == 1
    assert "count=11" in _limit_alerts(env)[0]
    assert "limit=10" in _limit_alerts(env)[0]
    assert _limit_alerts(env)[0] == admin_alert(kind="transfer_limit_exceeded", count="11", limit="10")

    await env.tick(due + MINUTE)

    assert env.fork_calls() == []
    assert len(_limit_alerts(env)) == 1


async def test_ten_due_hand_overs_run_three_per_tick() -> None:
    env = TransferEnv(club_access_max_changes_per_tick=10)
    due = await _eleven_due(env, count=10)
    env.reassign.script_reassign(*[refused("no_candidate")] * 10)

    await env.tick(due)

    assert len(env.fork_calls("reassign")) == 3
    assert _limit_alerts(env) == []


async def test_bookings_in_no_candidate_backoff_are_not_counted() -> None:
    env = TransferEnv(club_access_max_changes_per_tick=10, club_access_max_attempts_per_tick=20)
    due = await _eleven_due(env)
    env.reassign.script_reassign(refused("no_candidate"), *[refused("no_candidate")] * 20)
    for number in range(1, 3):  # two of them were refused a minute ago
        await env.state_db.insert_transfer(
            transfer=ClubTransferDTO(
                attempt_key=f"w{number}:old",
                booking_uid=f"w{number}",
                from_user_uuid=uid(number),
                expected_version=3,
                status="open",
                created_at=due - MINUTE,
            ),
        )
        await env.state_db.finish_transfer(
            attempt_key=f"w{number}:old",
            status="refused",
            reason="no_candidate",
            to_user_uuid=None,
            result_version=None,
            now=due - MINUTE,
        )

    await env.tick(due)

    assert len(env.fork_calls("reassign")) == 9
    assert _limit_alerts(env) == []


async def test_paused_hand_overs_are_only_logged_in_dry_mode() -> None:
    env = TransferEnv(club_access_max_changes_per_tick=10)
    await _eleven_due(env)
    env.settings.club_access_dry_run = True
    sent_before = len(env.notifications.sent)

    with capture_logs() as logs:
        await env.tick(hours(20))

    assert env.fork_calls() == []
    assert len(env.notifications.sent) == sent_before
    assert any("would_pause_transfers" in log["event"] for log in logs)


async def test_a_paused_booking_that_reaches_the_deadline_is_closed() -> None:
    env = TransferEnv(club_access_max_changes_per_tick=10)
    due = await _eleven_due(env)
    await env.tick(due)

    await env.tick(hours(26) + timedelta(seconds=35))

    assert env.fork_calls() == []
    assert env.row("w1").closed_reason == "deadline_missed"


async def test_a_psychologist_without_windows_or_open_rows_is_not_queried() -> None:
    env = TransferEnv()
    env.person(1, unpaid=False)
    env.book()
    queried: list[int] = []
    original = env.booking_db.get_organizer_bookings

    async def spy(*, user_id: int, ends_after: datetime) -> list[BookingDTO]:
        queried.append(user_id)
        return await original(user_id=user_id, ends_after=ends_after)

    env.booking_db.get_organizer_bookings = spy  # type: ignore[method-assign]

    await env.tick()
    assert queried == []
    await env.add_open_booking(1)
    await env.tick(NOW + MINUTE)

    assert queried == [1]


async def test_recovery_closes_the_previous_row_when_the_crash_came_between_result_and_closing(
    env: TransferEnv,
) -> None:
    await warn_and_get_due(env)
    env.move("b1", to=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)

    await env.tick(NOW + MINUTE)

    assert env.row().closed_reason == "transferred"


# The real meeting and booking controllers


class Crash(BaseException):
    """A process stop: not an Exception, so no item boundary swallows it."""


class RealParts:
    """The real MeetingController and BookingController on fakes, wired into a TransferEnv."""

    def __init__(self, env: TransferEnv, *, organizer_number: int = 1) -> None:
        self.zoom_db = FakeZoomMeetingDb()
        self.zoom_client = FakeZoomClient()
        self.shortener = FakeShortener()
        env.booking_db.get_event_type_license = AsyncMock(return_value=PROTECTED_EVENT_TYPE)  # type: ignore[method-assign]
        self.start = env.booking().start_time
        window_start, window_end = meeting_window(self.start)
        registrant = ZoomRegistrantDTO(
            registrant_id="r-old",
            join_url="https://zoom.test/o",
            email=f"u{organizer_number}@example.test",
        )
        self.zoom_db.add(
            make_row(booking_uid="b1", organizer=registrant, window_start=window_start, window_end=window_end),
        )
        self.meeting_notifications = AsyncMock()
        self.booking_notifications = AsyncMock()
        self.booking_notifications.notify_organizer.return_value = NewOrganizerDeliveryDTO(
            telegram="delivered",
            email="sent",
        )
        self.meeting = MeetingController(
            booking_db=env.booking_db,
            zoom_db=self.zoom_db,
            zoom_client=self.zoom_client,
            shortener=self.shortener,
            cache=env.cache,
            notification_controller=self.meeting_notifications,
            notification_state_controller=NotificationStateController(cache_controller=env.cache),
            meeting_log=MeetingLogController(log_db=FakeMeetingLogDb(), zoom_db=self.zoom_db),
            settings=env.settings,
        )
        self.completer = ClubTransferCompleter(
            state_db=env.state_db,
            booking_db=env.booking_db,
            meeting_controller=self.meeting,
            notification_controller=env.notifications,
            reassign_client=env.reassign,
            cache=env.cache,
            settings=env.settings,
            clock=lambda: env.current,
        )
        self.booking_controller = BookingController(
            db=env.booking_db,
            meeting_controller=self.meeting,
            notification_controller=self.booking_notifications,
            notification_state_controller=NotificationStateController(cache_controller=env.cache),
            booking_constraints_analyzer=AsyncMock(),
            settings=env.settings,
            club_state_db=env.state_db,
            reassign_client=env.reassign,
            transfer_completer=self.completer,
        )

    async def publish_links(self) -> None:
        await self.shortener.create_url("https://zoom.test/o", 0, 0, "b1")
        await self.shortener.create_url(CLIENT.join_url, 0, 0, "client_b1")
        self.shortener.created.clear()

    def registrants(self) -> list[str]:
        return [kwargs["email"] for method, kwargs in self.zoom_client.calls if method == "add_registrant"]

    def organizer_email(self) -> str | None:
        organizer = self.zoom_db.rows[7].organizer
        return organizer.email if organizer else None

    def links_sent_to(self) -> list[tuple[int, str | None]]:
        return [
            (call.kwargs["user"].id, call.kwargs["meeting_url"])
            for call in self.booking_notifications.notify_organizer.await_args_list
            if call.kwargs["meeting_url"] is not None
        ]


async def real_env() -> tuple[TransferEnv, RealParts]:
    env = TransferEnv()
    env.person(1)
    env.person(2, unpaid=False)
    env.person(3, unpaid=False)
    env.book(version=3)
    parts = RealParts(env)
    await parts.publish_links()
    env.rewire(meeting=parts.meeting, booking_controller=parts.booking_controller, completer=parts.completer)
    return env, parts


async def test_completion_takes_the_booking_lock_once() -> None:
    env, parts = await real_env()
    env.move("b1", to=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4)

    result = await env.tick()

    assert result["club_transferred"] == 1
    assert env.cache.acquired.count("zoom:booking:b1") == 1
    assert parts.organizer_email() == "u2@example.test"
    assert [call.meeting_url for call in env.notifications.new_organizer_calls] == ["https://short.test/b1"]
    assert env.state_db.transfers["b1:seed"].completed_at is not None


async def test_deferred_manual_reassignment_survives_refusal_and_restart() -> None:
    """Seeded webhook: the handler deferred the manual A -> C change while the attempt was open."""
    env, parts = await real_env()
    await env.seed_transfer("b1:k9")
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)
    await env.state_db.finish_transfer(
        attempt_key="b1:k9",
        status="refused",
        reason="booking_changed",
        to_user_uuid=None,
        result_version=None,
        now=NOW,
    )
    env.move("b1", to=3, version=5, by=1)
    env.rewire()  # the process restarted: a new controller on the same state

    first = await env.tick(NOW + MINUTE)
    second = await env.tick(NOW + 2 * MINUTE)

    assert first["club_transferred"] == 0
    assert parts.organizer_email() == "u3@example.test"
    assert parts.registrants() == ["u3@example.test"]
    assert parts.links_sent_to() == [(3, "https://short.test/b1")]
    assert second == ZEROS
    assert await env.state_db.pending_reassigns() == []
    assert len(parts.booking_notifications.notify_organizer.await_args_list) == 2  # told B it left, told C it came


async def manual_reassignment_over_an_unfinished_transfer() -> tuple[TransferEnv, RealParts]:
    """Seeded webhook: A -> B by the bot (stored, not completed), then B -> C by hand; only the second webhook came."""
    env, parts = await real_env()
    env.move("b1", to=3, version=5, by=2)
    await env.seed_transfer(
        status="reassigned",
        to_user_uuid=uid(2),
        result_version=4,
        finished_at=NOW,
    )
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)
    return env, parts


async def test_manual_reassignment_during_unfinished_club_transfer_is_processed() -> None:
    env, parts = await manual_reassignment_over_an_unfinished_transfer()

    first = await env.tick(NOW + MINUTE)
    second = await env.tick(NOW + 2 * MINUTE)

    assert first["club_transferred"] == 1
    stale = env.state_db.transfers["b1:seed"]
    assert (stale.skipped_stale, stale.completed_at is not None) == (True, True)
    assert parts.organizer_email() == "u3@example.test"
    assert parts.registrants() == ["u3@example.test"]  # the stale host B was never registered
    assert parts.links_sent_to() == [(3, "https://short.test/b1")]
    assert env.notifications.new_organizer_calls == []
    assert len(env.to_chat(1)) == 1
    assert second == ZEROS
    assert len(parts.booking_notifications.notify_organizer.await_args_list) == 2
    assert await env.state_db.pending_reassigns() == []


async def test_stop_after_old_transfer_completed_does_not_lose_the_manual_assignment() -> None:
    env, parts = await real_env()
    env.move("b1", to=3, version=5, by=2)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4, finished_at=NOW)
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)
    parts.booking_controller.handle_reassigned_for_current = AsyncMock(side_effect=Crash)  # type: ignore[method-assign]
    env.rewire(booking_controller=parts.booking_controller)

    with pytest.raises(Crash):
        await env.tick(NOW + MINUTE)

    assert env.state_db.transfers["b1:seed"].completed_at is not None
    assert len(await env.state_db.pending_reassigns()) == 1
    assert parts.registrants() == []
    # A fresh process: the real handler, the same state, no webhook again.
    real_booking = BookingController(
        db=env.booking_db,
        meeting_controller=parts.meeting,
        notification_controller=parts.booking_notifications,
        notification_state_controller=NotificationStateController(cache_controller=env.cache),
        booking_constraints_analyzer=AsyncMock(),
        settings=env.settings,
        club_state_db=env.state_db,
        reassign_client=env.reassign,
        transfer_completer=parts.completer,
    )
    env.rewire(meeting=parts.meeting, booking_controller=real_booking)

    await env.tick(NOW + 2 * MINUTE)
    notified = len(parts.booking_notifications.notify_organizer.await_args_list)
    await env.tick(NOW + 3 * MINUTE)

    assert parts.organizer_email() == "u3@example.test"
    assert parts.links_sent_to() == [(3, "https://short.test/b1")]
    assert len(parts.booking_notifications.notify_organizer.await_args_list) == notified
    assert parts.registrants() == ["u3@example.test"]


async def test_stop_after_queueing_before_old_transfer_completed() -> None:
    env, parts = await real_env()
    env.move("b1", to=3, version=5, by=2)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4, finished_at=NOW)
    # The webhook handler left nothing queued: the completer has to queue the manual assignment itself.
    env.state_db.skip_stale_transfer = AsyncMock(side_effect=Crash)  # type: ignore[method-assign]

    with pytest.raises(Crash):
        await env.tick(NOW + MINUTE)

    assert [row.assignment_version for row in await env.state_db.pending_reassigns()] == [5]
    assert env.state_db.transfers["b1:seed"].completed_at is None
    del env.state_db.skip_stale_transfer  # the process restarted with a working database
    env.rewire()

    await env.tick(NOW + 2 * MINUTE)
    await env.tick(NOW + 3 * MINUTE)

    assert env.state_db.transfers["b1:seed"].completed_at is not None
    assert len(env.to_chat(1)) == 1
    assert parts.organizer_email() == "u3@example.test"
    assert parts.registrants() == ["u3@example.test"]
    assert parts.links_sent_to() == [(3, "https://short.test/b1")]
    assert await env.state_db.pending_reassigns() == []


# Dry mode finishes what is already in flight


async def test_dry_mode_finishes_what_is_already_in_flight_and_warns_once_per_tick() -> None:
    env, parts = await dry_in_flight_env()
    env.reassign.set_result("b1:k1", moved(2, 4))
    await env.seed_transfer("b1:k1")
    env.move("b1", to=2, version=4, by=None)

    with capture_logs() as logs:
        result = await env.tick(NOW + MINUTE)
        again = await env.tick(NOW + 2 * MINUTE)

    assert result["club_transferred"] == 1
    assert again["club_transferred"] == 0
    assert [call.method for call in env.fork_calls()] == ["result"]
    assert env.state_db.transfers["b1:k1"].completed_at is not None
    assert env.row().closed_reason == "transferred"
    assert parts.organizer_email() == "u2@example.test"
    assert new_organizer_links(env) == ["https://short.test/b1"]
    warnings = [log for log in logs if log["log_level"] == "warning" and "dry" in log["event"].lower()]
    assert len(warnings) == 1


async def test_dry_mode_cancels_a_stuck_attempt_and_processes_a_deferred_reassignment() -> None:
    env, parts = await dry_in_flight_env()
    await env.seed_transfer("b1:k1", created_at=NOW - timedelta(hours=1))
    env.reassign.set_result("b1:k1", outcome("unknown"))
    env.reassign.set_cancel("b1:k1", refused("booking_changed"))
    env.move("b1", to=3, version=5, by=1)
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)

    await env.tick(NOW + MINUTE)

    assert [call.method for call in env.fork_calls()] == ["result", "cancel"]
    assert env.state_db.transfers["b1:k1"].status == "refused"
    assert await env.state_db.pending_reassigns() == []
    assert parts.organizer_email() == "u3@example.test"


async def test_a_clean_dry_run_writes_nothing_and_calls_nothing() -> None:
    env, parts = await dry_in_flight_env()
    rows = dict(env.state_db.booking_rows)

    with capture_logs() as logs:
        result = await env.tick(NOW + MINUTE)

    assert result["club_transferred"] == 0
    assert env.fork_calls() == []
    assert parts.zoom_client.calls == []
    assert env.state_db.transfers == {}
    assert await env.state_db.pending_reassigns() == []
    assert env.state_db.booking_rows == rows
    assert not any(log["log_level"] == "warning" for log in logs)


async def dry_in_flight_env() -> tuple[TransferEnv, RealParts]:
    """Dry mode, real controllers, the club row and the warning of an earlier live run already there."""
    env = TransferEnv(club_access_dry_run=False)
    env.person(1)
    env.person(2, unpaid=False)
    env.person(3, unpaid=False)
    env.book(version=3)
    parts = RealParts(env)
    await parts.publish_links()
    env.rewire(meeting=parts.meeting, booking_controller=parts.booking_controller, completer=parts.completer)
    await env.tick()
    env.settings.club_access_dry_run = True
    return env, parts


def new_organizer_links(env: TransferEnv) -> list[str | None]:
    return [call.meeting_url for call in env.notifications.new_organizer_calls]


# The ordinary (manual) change of psychologist: its messages are kept until a channel confirms them


class SwitchableEmail(FakeEmailController):
    """The mail transport that can be down: the failed call is recorded but delivers nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.delivered: list[str] = []

    async def send_email(self, to_email: str, **kwargs: Any) -> None:  # type: ignore[override]
        await super().send_email(to_email, **kwargs)
        if self.down:
            msg = "mail is down"
            raise RuntimeError(msg)
        self.delivered.append(to_email)


async def manual_change_env() -> tuple[TransferEnv, AsyncMock, SwitchableEmail]:
    """Build a manual A -> C change deferred to the tick, the link ready, the real messages on switchable transports."""
    env, parts = await real_env()
    env.move("b1", to=3, version=5, by=2)
    await env.state_db.defer_reassign(booking_uid="b1", assignment_version=5, now=NOW)
    bot = AsyncMock()
    email = SwitchableEmail()
    notifications = NotificationController(
        db=env.booking_db,
        bot=bot,
        settings=env.settings,
        email_controller=email,  # type: ignore[arg-type]
    )
    booking_controller = BookingController(
        db=env.booking_db,
        meeting_controller=parts.meeting,
        notification_controller=notifications,
        notification_state_controller=NotificationStateController(cache_controller=env.cache),
        booking_constraints_analyzer=AsyncMock(),
        settings=env.settings,
        club_state_db=env.state_db,
        reassign_client=env.reassign,
        transfer_completer=parts.completer,
    )
    env.rewire(meeting=parts.meeting, booking_controller=booking_controller, completer=parts.completer)
    return env, bot, email


def to_new_host(bot: AsyncMock) -> list[Any]:
    return [call for call in bot.send_message.await_args_list if call.kwargs["chat_id"] == 30]


async def test_manual_change_is_delivered_once_after_both_transports_were_down() -> None:
    env, bot, email = await manual_change_env()
    bot.send_message.side_effect = RuntimeError("telegram down")
    email.down = True

    await env.tick(NOW + MINUTE)

    assert [row.booking_uid for row in await env.state_db.pending_reassigns()] == ["b1"]
    bot.send_message.side_effect = None
    email.down = False

    await env.tick(NOW + 2 * MINUTE)
    await env.tick(NOW + 3 * MINUTE)

    assert await env.state_db.pending_reassigns() == []
    assert len(to_new_host(bot)) == 2  # one failed attempt, one delivery
    assert email.delivered.count("u3@example.test") == 1
    assert email.delivered.count("u2@example.test") == 1  # the previous psychologist, once as well


async def test_manual_change_with_one_channel_down_repeats_only_that_channel() -> None:
    env, bot, email = await manual_change_env()
    email.down = True

    await env.tick(NOW + MINUTE)
    assert [row.booking_uid for row in await env.state_db.pending_reassigns()] == ["b1"]
    email.down = False
    await env.tick(NOW + 2 * MINUTE)
    await env.tick(NOW + 3 * MINUTE)

    assert await env.state_db.pending_reassigns() == []
    assert len(to_new_host(bot)) == 1  # Telegram got through the first time and is not sent again
    assert email.delivered.count("u3@example.test") == 1


async def test_manual_change_to_a_host_who_blocked_the_bot_is_finished_by_email_without_retries() -> None:
    env, bot, email = await manual_change_env()
    bot.send_message.side_effect = TelegramForbiddenError(
        method=SendMessage(chat_id=30, text="x"),
        message="Forbidden: bot was blocked by the user",
    )

    await env.tick(NOW + MINUTE)
    await env.tick(NOW + 2 * MINUTE)

    assert await env.state_db.pending_reassigns() == []
    assert email.delivered.count("u3@example.test") == 1
    assert len(to_new_host(bot)) == 1  # one try, the answer is final
    assert env.admin_texts() == []


async def test_manual_change_webhook_with_both_transports_down_is_repeatable_and_deferred() -> None:
    env, bot, email = await manual_change_env()
    await env.state_db.clear_pending_reassign(booking_uid="b1", processed_version=5)
    bot.send_message.side_effect = RuntimeError("telegram down")
    email.down = True
    event = make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED, uid="b1")

    await env.booking_controller.handle_booking(event)

    assert [row.booking_uid for row in await env.state_db.pending_reassigns()] == ["b1"]
    bot.send_message.side_effect = None
    email.down = False

    await env.booking_controller.handle_booking(event)

    assert len(to_new_host(bot)) == 2
    assert email.delivered.count("u3@example.test") == 1


async def test_manual_change_webhook_that_raises_is_deferred_and_still_logged() -> None:
    env, bot, _email = await manual_change_env()
    await env.state_db.clear_pending_reassign(booking_uid="b1", processed_version=5)
    env.booking_controller.notification_controller.notify_organizer = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("boom"),
    )

    with capture_logs() as logs:
        await env.booking_controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED, uid="b1"))

    assert [row.booking_uid for row in await env.state_db.pending_reassigns()] == ["b1"]
    assert any(log["log_level"] == "error" for log in logs)
    assert bot.send_message.await_count == 0


async def test_manual_change_webhook_in_dry_mode_does_not_write_the_deferred_row() -> None:
    env, bot, email = await manual_change_env()
    await env.state_db.clear_pending_reassign(booking_uid="b1", processed_version=5)
    env.settings.club_access_dry_run = True
    bot.send_message.side_effect = RuntimeError("telegram down")
    email.down = True

    await env.booking_controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED, uid="b1"))

    assert await env.state_db.pending_reassigns() == []


async def test_manual_change_webhook_that_raises_in_dry_mode_does_not_write_the_deferred_row() -> None:
    env, _bot, _email = await manual_change_env()
    await env.state_db.clear_pending_reassign(booking_uid="b1", processed_version=5)
    env.settings.club_access_dry_run = True
    env.booking_controller.notification_controller.notify_organizer = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("boom"),
    )

    await env.booking_controller.handle_booking(make_event(TriggerEvent.BOOKING_PAYMENT_INITIATED, uid="b1"))

    assert await env.state_db.pending_reassigns() == []


# The booking system's own work after the change (calendar, mails to the client): `complete`


async def seed_changed(env: TransferEnv, **overrides: Any) -> str:
    """Seed a recorded hand-over to psychologist 2 whose booking is held by him already.

    The tests of the completion script every answer of `complete` themselves: no default for the others.
    """
    env.reassign.answer_unscripted_complete(None)
    env.book(owner=2, version=4)
    await env.seed_transfer(status="reassigned", to_user_uuid=uid(2), result_version=4, **overrides)
    return "b1:seed"


def calendar_alerts(env: TransferEnv) -> list[str]:
    return [text for text in env.admin_texts() if "напоминания клиенту" in text]


async def test_a_transfer_waits_for_the_booking_system_while_its_completion_is_pending(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, completed("pending"))

    first = await env.tick()
    second = await env.tick(NOW + MINUTE)

    assert (first["club_transferred"], second["club_transferred"]) == (0, 0)
    stored = env.state_db.transfers[key]
    assert (stored.fork_done_at, stored.completed_at) == (None, None)
    assert len(env.fork_calls("complete")) == 2
    # The bot's own work is not held back by it.
    assert (stored.zoom_done_at is not None, stored.new_notified_at is not None, stored.new_emailed_at is not None) == (
        True,
        True,
        True,
    )
    env.reassign.set_complete(key, completed("done"))

    third = await env.tick(NOW + 2 * MINUTE)

    assert third["club_transferred"] == 1
    stored = env.state_db.transfers[key]
    assert (stored.fork_done_at is not None, stored.completed_at is not None) == (True, True)


@pytest.mark.parametrize("completion", ["done", "superseded", None])
async def test_done_superseded_and_no_answer_at_all_end_the_booking_systems_part(
    env: TransferEnv,
    completion: str | None,
) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, completed(completion))

    result = await env.tick()

    assert result["club_transferred"] == 1
    stored = env.state_db.transfers[key]
    assert (stored.fork_done_at is not None, stored.completed_at is not None) == (True, True)
    assert env.admin_texts() == []
    await env.tick(NOW + MINUTE)
    assert len(env.fork_calls("complete")) == 1  # once ended, it is not asked again


async def test_an_error_of_the_booking_system_leaves_the_part_open_and_is_asked_again(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, BookingReassignError("timeout"), completed("done"))

    first = await env.tick()
    second = await env.tick(NOW + MINUTE)

    assert (first["club_transferred"], second["club_transferred"]) == (0, 1)


async def test_a_failed_completion_tells_the_admins_once_and_then_ends_the_part(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, completed("failed"))

    first = await env.tick()
    second = await env.tick(NOW + MINUTE)

    assert first["club_transferred"] == 1
    assert len(calendar_alerts(env)) == 1
    assert "календар" in calendar_alerts(env)[0]
    assert "booking_uid=b1" in calendar_alerts(env)[0]
    assert env.state_db.transfers[key].fork_done_at is not None
    assert second["club_transferred"] == 0
    assert len(env.fork_calls("complete")) == 1


async def test_a_failed_completion_whose_alert_is_not_delivered_is_not_marked_until_it_is(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, completed("failed"))
    env.notifications.script_send_to_chat("failed")  # the first send is the alert to the admins

    first = await env.tick()

    assert first["club_transferred"] == 0
    assert env.state_db.transfers[key].fork_done_at is None
    assert len(calendar_alerts(env)) == 1  # the attempt that did not get through

    second = await env.tick(NOW + MINUTE)

    assert second["club_transferred"] == 1
    assert len(calendar_alerts(env)) == 2  # sent again, then marked
    assert env.state_db.transfers[key].fork_done_at is not None


async def test_after_the_start_the_transfer_is_not_closed_before_the_booking_system_is_done(env: TransferEnv) -> None:
    done_at = {"previous_notified_at": NOW, "zoom_done_at": NOW, "new_notified_at": NOW, "new_emailed_at": NOW}
    key = await seed_changed(env, **done_at)
    env.reassign.set_complete(key, completed("pending"))
    started = hours(50) + MINUTE

    await env.tick(started)

    assert env.state_db.transfers[key].completed_at is None
    env.reassign.set_complete(key, completed("failed"))

    result = await env.tick(started + MINUTE)

    assert result["club_transferred"] == 1
    assert env.state_db.transfers[key].completed_at is not None
    assert len(calendar_alerts(env)) == 1


async def test_the_stale_branch_asks_the_booking_system_too(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.person(3, unpaid=False)
    env.move("b1", to=3, version=5, by=2)  # a manual change after the hand-over: the transfer is stale
    env.reassign.set_complete(key, completed("pending"))

    await env.tick()

    assert len(env.fork_calls("complete")) == 1
    assert env.state_db.transfers[key].completed_at is None
    env.reassign.set_complete(key, completed("superseded"))

    await env.tick(NOW + MINUTE)

    assert env.state_db.transfers[key].completed_at is not None


async def test_stuck_completions_do_not_hide_the_rows_behind_them() -> None:
    env = TransferEnv(club_access_recovery_batch=2)
    env.person(1)
    env.person(2, unpaid=False)
    for number in (1, 2, 3):
        env.book(f"b{number}", owner=2, version=4)
        await env.seed_transfer(
            f"b{number}:k",
            booking_uid=f"b{number}",
            status="reassigned",
            to_user_uuid=uid(2),
            result_version=4,
            created_at=NOW + number * MINUTE,
        )
        env.reassign.set_complete(f"b{number}:k", completed("done" if number == 3 else "pending"))

    for step in range(3):
        await env.tick(NOW + (10 + step) * MINUTE)

    assert env.state_db.transfers["b3:k"].completed_at is not None
    assert env.state_db.transfers["b1:k"].completed_at is None


async def test_dry_mode_completes_a_recorded_transfer_and_asks_for_nothing_else() -> None:
    env = TransferEnv(club_access_dry_run=True)
    env.person(1)
    env.person(2, unpaid=False)
    key = await seed_changed(env)
    env.book("b2", owner=1)  # an unpaid psychologist's booking with no transfer: dry mode only logs
    env.reassign.set_complete(key, completed("done"))

    result = await env.tick()

    assert result["club_transferred"] == 1
    assert [call.arguments["attempt_key"] for call in env.fork_calls("complete")] == [key]
    assert env.fork_calls() == []
    assert env.state_db.transfers[key].fork_done_at is not None


async def test_a_previous_psychologist_who_blocked_the_bot_does_not_hold_the_transfer(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, completed("done"))
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramForbiddenError(
        method=SendMessage(chat_id=10, text="x"),
        message="Forbidden: bot was blocked by the user",
    )
    env.rewire(
        notifications=NotificationController(
            db=None,  # type: ignore[arg-type]
            bot=bot,
            settings=env.settings,
            email_controller=FakeEmailController(),  # type: ignore[arg-type]
        ),
    )

    result = await env.tick()

    assert result["club_transferred"] == 1
    assert env.state_db.transfers[key].previous_notified_at is not None


# A booking system that never gives a usable answer to `complete` must not hold a transfer open without a signal


ALL_BOT_STEPS_DONE = {"previous_notified_at": NOW, "zoom_done_at": NOW, "new_notified_at": NOW, "new_emailed_at": NOW}


@pytest.mark.parametrize(
    "answer",
    [
        BookingReassignError("Booking reassign answered HTTP 404"),
        BookingReassignError("Booking reassign answer is malformed: field outcome, unknown is not an answer"),
        outcome("refused"),
        outcome("cancelled"),
    ],
)
async def test_a_complete_that_never_answers_validly_alerts_once_after_the_start_and_ends_the_part(
    env: TransferEnv,
    answer: Any,
) -> None:
    key = await seed_changed(env, **ALL_BOT_STEPS_DONE)
    env.reassign.set_complete(key, answer)
    started = hours(50) + MINUTE

    first = await env.tick(started)
    second = await env.tick(started + MINUTE)

    assert first["club_transferred"] == 1
    assert len(calendar_alerts(env)) == 1
    stored = env.state_db.transfers[key]
    assert (stored.fork_done_at is not None, stored.completed_at is not None) == (True, True)
    assert second["club_transferred"] == 0
    assert len(env.fork_calls("complete")) == 1


async def test_an_unknown_answer_to_complete_alerts_after_six_hours_even_before_the_start(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, BookingReassignError("malformed: unknown is not an answer to complete"))

    early = await env.tick(hours(5.9))

    assert calendar_alerts(env) == []
    assert env.state_db.transfers[key].fork_done_at is None
    assert early["club_transferred"] == 0

    late = await env.tick(hours(6) + MINUTE)

    assert late["club_transferred"] == 1
    assert len(calendar_alerts(env)) == 1
    assert env.state_db.transfers[key].fork_done_at is not None


async def test_timeouts_before_the_thresholds_are_only_repeated(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, BookingReassignError("timeout"))

    for step in range(5):
        await env.tick(NOW + step * MINUTE)
    await env.tick(hours(5))

    assert calendar_alerts(env) == []
    assert env.state_db.transfers[key].fork_done_at is None
    assert len(env.fork_calls("complete")) == 6


async def test_timeouts_after_the_threshold_follow_the_same_alert_rule(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, BookingReassignError("timeout"))

    await env.tick(hours(6) + MINUTE)

    assert len(calendar_alerts(env)) == 1
    assert env.state_db.transfers[key].fork_done_at is not None


async def test_an_undelivered_alert_for_a_complete_that_never_answers_is_repeated_before_the_mark(
    env: TransferEnv,
) -> None:
    key = await seed_changed(env, **ALL_BOT_STEPS_DONE)
    env.reassign.set_complete(key, BookingReassignError("HTTP 404"))
    env.notifications.script_send_to_chat("failed")
    started = hours(50) + MINUTE

    first = await env.tick(started)

    assert first["club_transferred"] == 0
    assert env.state_db.transfers[key].fork_done_at is None

    second = await env.tick(started + MINUTE)

    assert second["club_transferred"] == 1
    assert len(calendar_alerts(env)) == 2


async def test_a_gone_booking_asks_the_booking_system_once_and_marks_its_part(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.booking_db.bookings.remove(env.booking())
    env.reassign.set_complete(key, completed("superseded"))

    await env.tick()
    await env.tick(NOW + MINUTE)

    stored = env.state_db.transfers[key]
    assert (stored.fork_done_at is not None, stored.completed_at is not None) == (True, True)
    assert len(env.fork_calls("complete")) == 1


async def test_a_gone_booking_is_closed_as_before_when_complete_fails(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.booking_db.bookings.remove(env.booking())
    env.reassign.set_complete(key, BookingReassignError("timeout"))

    with capture_logs() as logs:
        await env.tick()

    stored = env.state_db.transfers[key]
    assert (stored.fork_done_at, stored.completed_at is not None) == (None, True)
    assert any("closed anyway" in str(log["event"]) for log in logs)
    assert len(env.fork_calls("complete")) == 1


async def test_a_single_slot_batch_serves_upcoming_and_started_rows_in_turns() -> None:
    env = TransferEnv(club_access_recovery_batch=1)
    env.person(1)
    env.person(2, unpaid=False)
    for name, start in (("a", hours(5)), ("p", NOW - timedelta(hours=1))):
        env.book(name, owner=2, version=4, start=start)
        await env.seed_transfer(
            f"{name}:k",
            booking_uid=name,
            status="reassigned",
            to_user_uuid=uid(2),
            result_version=4,
        )
        env.reassign.set_complete(f"{name}:k", completed("pending"))

    for step in range(4):
        await env.tick(NOW + (10 + step) * MINUTE)

    asked = {call.arguments["attempt_key"] for call in env.fork_calls("complete")}
    assert asked == {"a:k", "p:k"}


async def test_a_hanging_booking_system_is_asked_once_per_tick_but_the_other_steps_go_on() -> None:
    env = TransferEnv()
    env.person(1)
    env.person(2, unpaid=False)
    for number in (1, 2, 3):
        env.book(f"b{number}", owner=2, version=4)
        await env.seed_transfer(
            f"b{number}:k",
            booking_uid=f"b{number}",
            status="reassigned",
            to_user_uuid=uid(2),
            result_version=4,
            created_at=NOW + number * MINUTE,
        )
        env.reassign.set_complete(f"b{number}:k", BookingReassignError("timeout"))

    await env.tick(NOW + 10 * MINUTE)

    assert len(env.fork_calls("complete")) == 1
    for number in (1, 2, 3):
        stored = env.state_db.transfers[f"b{number}:k"]
        assert (stored.zoom_done_at is not None, stored.fork_done_at) == (True, None)

    await env.tick(NOW + 11 * MINUTE)

    assert len(env.fork_calls("complete")) == 2  # asked again on the next tick


async def test_a_row_not_asked_because_of_a_failure_earlier_in_the_tick_is_neither_alerted_nor_marked() -> None:
    env = TransferEnv()
    env.person(1)
    env.person(2, unpaid=False)
    for number in (1, 2):
        env.book(f"b{number}", owner=2, version=4)
        await env.seed_transfer(
            f"b{number}:k",
            booking_uid=f"b{number}",
            status="reassigned",
            to_user_uuid=uid(2),
            result_version=4,
            created_at=NOW + number * MINUTE,
            **ALL_BOT_STEPS_DONE,
        )
    env.reassign.set_complete("b1:k", BookingReassignError("timeout"))
    env.reassign.set_complete("b2:k", completed("done"))
    started = hours(50) + MINUTE

    await env.tick(started)

    assert [call.arguments["attempt_key"] for call in env.fork_calls("complete")] == ["b1:k"]
    assert env.state_db.transfers["b2:k"].fork_done_at is None
    alerted = [text for text in calendar_alerts(env) if "booking_uid=b2" in text]
    assert alerted == []

    await env.tick(started + MINUTE)

    assert env.state_db.transfers["b2:k"].fork_done_at is not None
    assert [text for text in calendar_alerts(env) if "booking_uid=b2" in text] == []


async def test_the_failure_flag_is_neither_set_nor_read_outside_a_tick(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, BookingReassignError("timeout"), completed("done"))

    await env.completer.complete_transfer(attempt_key=key)  # a webhook: the error does not set the flag
    assert env.completer._fork_unreachable is False  # noqa: SLF001
    await env.completer.complete_transfer(attempt_key=key)  # and nothing keeps the next call from asking

    assert len(env.fork_calls("complete")) == 2
    assert env.state_db.transfers[key].fork_done_at is not None


async def test_logs_carry_the_error_text_the_outcome_and_the_reason_of_an_escalation(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, BookingReassignError("Booking reassign answered HTTP 404"))

    with capture_logs() as logs:
        await env.tick(hours(6) + MINUTE)

    events = " | ".join(str(log) for log in logs)
    assert "Booking reassign answered HTTP 404" in events
    escalation = [log for log in logs if "gave up" in str(log["event"])]
    assert len(escalation) == 1
    assert escalation[0]["attempt_key"] == key
    assert "6 hours" in escalation[0]["reason"]


async def test_the_log_of_an_invalid_answer_names_the_outcome(env: TransferEnv) -> None:
    key = await seed_changed(env)
    env.reassign.set_complete(key, outcome("refused"))

    with capture_logs() as logs:
        await env.tick()

    assert any(log.get("outcome") == "refused" for log in logs)
