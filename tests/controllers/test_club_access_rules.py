from datetime import UTC, datetime, timedelta

import pytest

from app.controllers.club_access_rules import (
    ClubTimings,
    first_decision,
    may_lock,
    transfer_due,
    unpaid_now,
    unpaid_reason,
)
from app.dtos import ClubAccessDTO
from tests.factories import make_booking


S = datetime(2027, 2, 1, 12, tzinfo=UTC)
H = timedelta(hours=1)
TIMINGS = ClubTimings(warn=54 * H, transfer_open=30 * H, deadline=24 * H, min_wait=H)


def _access(
    *,
    unpaid_from: datetime | None = None,
    grace_until: datetime | None = None,
    freeze: tuple[datetime, datetime] | None = None,
) -> ClubAccessDTO:
    return ClubAccessDTO(
        booking_user_uuid="u1",
        unpaid_from=unpaid_from,
        grace_until=grace_until,
        freeze_starts_at=freeze[0] if freeze else None,
        freeze_ends_at=freeze[1] if freeze else None,
        state_version="v1",
    )


def _decide(now: datetime, *, transferable: bool = True, start: datetime = S) -> tuple[str, datetime | None]:
    return first_decision(start=start, now=now, transferable=transferable, timings=TIMINGS)


# first_decision


def test_wait_until_the_warning_window_opens() -> None:
    assert _decide(S - 54 * H - timedelta(seconds=1)) == ("wait", None)


def test_wait_wins_over_transferable() -> None:
    assert _decide(S - 100 * H, transferable=False) == ("wait", None)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (S - 54 * H, ("transfer", S - 30 * H)),
        (S - 30 * H - timedelta(minutes=1), ("transfer", S - 29 * H - timedelta(minutes=1))),
        (S - 25 * H - timedelta(seconds=1), ("transfer", S - 24 * H - timedelta(seconds=1))),
        (S - 25 * H, ("keep", None)),
        (S - 24 * H - timedelta(minutes=40), ("keep", None)),
    ],
)
def test_first_decision_boundaries(now: datetime, expected: tuple[str, datetime | None]) -> None:
    assert _decide(now) == expected


@pytest.mark.parametrize("now", [S - 54 * H, S - 30 * H, S - 26 * H, S - 25 * H, S - 10 * H])
def test_not_transferable_keeps_after_the_warning_opens(now: datetime) -> None:
    assert _decide(now, transferable=False) == ("keep", None)


@pytest.mark.parametrize("now", [S - 24 * H, S - 24 * H + timedelta(seconds=1), S - H, S, S + H])
def test_past_the_deadline_or_started_keeps(now: datetime) -> None:
    assert _decide(now) == ("keep", None)


def test_first_decision_grid_never_breaks_the_window() -> None:
    now = S - 55 * H
    checked = 0
    while now <= S - 23 * H:
        decision, not_before = _decide(now)
        if decision == "transfer":
            assert not_before is not None
            assert not_before < S - TIMINGS.deadline
            assert not_before >= now + TIMINGS.min_wait
            assert not_before >= S - TIMINGS.transfer_open
            checked += 1
        else:
            assert not_before is None
        now += timedelta(minutes=1)
    assert checked > 0


# transfer_due


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (S - 30 * H - timedelta(seconds=1), "early"),
        (S - 30 * H, "due"),
        (S - 24 * H - timedelta(seconds=1), "due"),
        (S - 24 * H, "late"),
        (S - 24 * H + timedelta(seconds=35), "late"),
        (S, "late"),
        (S + H, "late"),
    ],
)
def test_transfer_due_boundaries(now: datetime, expected: str) -> None:
    assert transfer_due(start=S, now=now, transfer_not_before=S - 30 * H, timings=TIMINGS) == expected


def test_transfer_due_follows_a_later_not_before() -> None:
    not_before = S - 29 * H - timedelta(minutes=1)

    assert transfer_due(start=S, now=S - 30 * H, transfer_not_before=not_before, timings=TIMINGS) == "early"
    assert transfer_due(start=S, now=not_before, transfer_not_before=not_before, timings=TIMINGS) == "due"


def test_transfer_due_with_a_not_before_later_than_the_deadline_is_never_due() -> None:
    not_before = S - 23 * H
    results = {
        transfer_due(start=S, now=now, transfer_not_before=not_before, timings=TIMINGS)
        for now in (S - 25 * H, S - 24 * H - timedelta(seconds=1), S - 24 * H, S - 23 * H - timedelta(seconds=1))
    }

    assert (
        transfer_due(start=S, now=S - 24 * H - timedelta(seconds=1), transfer_not_before=not_before, timings=TIMINGS)
        == "early"
    )
    assert transfer_due(start=S, now=S - 24 * H, transfer_not_before=not_before, timings=TIMINGS) == "early"
    assert transfer_due(start=S, now=not_before, transfer_not_before=not_before, timings=TIMINGS) == "late"
    assert transfer_due(start=S, now=S + H, transfer_not_before=not_before, timings=TIMINGS) == "late"
    assert "due" not in results


# unpaid_reason


def test_unpaid_reason_around_unpaid_from() -> None:
    access = _access(unpaid_from=S)

    assert unpaid_reason(start=S - timedelta(seconds=1), access=access) is None
    assert unpaid_reason(start=S, access=access) == "unpaid"
    assert unpaid_reason(start=S + timedelta(seconds=1), access=access) == "unpaid"


def test_unpaid_reason_with_grace() -> None:
    access = _access(unpaid_from=S, grace_until=S + 48 * H)

    assert unpaid_reason(start=S, access=access) is None
    assert unpaid_reason(start=S + 48 * H - timedelta(seconds=1), access=access) is None
    assert unpaid_reason(start=S + 48 * H, access=access) == "unpaid"


def test_grace_earlier_than_unpaid_from_is_decided_by_the_later_of_the_two() -> None:
    access = _access(unpaid_from=S, grace_until=S - 5 * H)

    assert unpaid_reason(start=S - timedelta(seconds=1), access=access) is None
    assert unpaid_reason(start=S, access=access) == "unpaid"
    assert unpaid_now(now=S - timedelta(seconds=1), access=access) is False
    assert unpaid_now(now=S, access=access) is True


def test_unpaid_reason_with_freeze() -> None:
    access = _access(freeze=(S, S + 24 * H))

    assert unpaid_reason(start=S - timedelta(seconds=1), access=access) is None
    assert unpaid_reason(start=S, access=access) == "freeze"
    assert unpaid_reason(start=S + 24 * H - timedelta(seconds=1), access=access) == "freeze"
    assert unpaid_reason(start=S + 24 * H, access=access) is None


def test_freeze_wins_over_unpaid() -> None:
    access = _access(unpaid_from=S - 10 * H, freeze=(S - H, S + H))

    assert unpaid_reason(start=S, access=access) == "freeze"
    assert unpaid_reason(start=S + H, access=access) == "unpaid"


def test_nothing_unpaid_and_no_freeze_gives_none() -> None:
    assert unpaid_reason(start=S, access=_access()) is None
    assert unpaid_now(now=S, access=_access()) is False


@pytest.mark.parametrize("ends_at", [S, S - H])
def test_freeze_that_ends_before_it_starts_never_matches(ends_at: datetime) -> None:
    access = _access(freeze=(S, ends_at))

    for moment in (S - H, S, S + H, ends_at):
        assert unpaid_reason(start=moment, access=access) is None
        assert unpaid_now(now=moment, access=access) is False


# unpaid_now


def test_unpaid_now_follows_freeze_and_unpaid_from() -> None:
    frozen = _access(freeze=(S, S + H))
    assert [
        unpaid_now(now=S + offset, access=frozen) for offset in (-H, timedelta(0), H - timedelta(seconds=1), H)
    ] == [
        False,
        True,
        True,
        False,
    ]

    graced = _access(unpaid_from=S, grace_until=S + H)
    assert [unpaid_now(now=S + offset, access=graced) for offset in (timedelta(0), H - timedelta(seconds=1), H)] == [
        False,
        False,
        True,
    ]


# may_lock


def _meeting(start: datetime, end: datetime, uid: str = "b1") -> object:
    return make_booking(uid=uid, start_time=start, end_time=end)


def _lock_at(now: datetime, access: ClubAccessDTO, *bookings: object) -> bool:
    return may_lock(now=now, access=access, bookings=list(bookings))  # type: ignore[arg-type]


@pytest.mark.parametrize("kind", ["unpaid", "freeze"])
def test_lock_waits_for_a_running_paid_meeting(kind: str) -> None:
    boundary = S
    access = _access(unpaid_from=boundary) if kind == "unpaid" else _access(freeze=(boundary, boundary + 5 * H))
    meeting = _meeting(S - timedelta(minutes=30), S + timedelta(minutes=30))

    assert _lock_at(S - timedelta(minutes=1), access, meeting) is False  # still paid
    assert _lock_at(S, access, meeting) is False
    assert _lock_at(S + timedelta(minutes=29), access, meeting) is False
    assert _lock_at(S + timedelta(minutes=30), access, meeting) is True  # ended exactly now


def test_unpaid_meeting_in_three_weeks_blocks_the_lock() -> None:
    access = _access(unpaid_from=S)
    later = _meeting(S + timedelta(days=21), S + timedelta(days=21, hours=1))

    assert _lock_at(S + H, access, later) is False


def test_meeting_that_starts_in_paid_time_and_is_not_running_does_not_block() -> None:
    access = _access(freeze=(S, S + 3 * H))
    before_freeze_ends = _meeting(S - 5 * H, S - 4 * H)
    after_freeze = _meeting(S + 3 * H, S + 4 * H, uid="b2")

    assert _lock_at(S + H, access, before_freeze_ends, after_freeze) is True


def test_no_meetings_and_a_freeze_may_lock() -> None:
    assert _lock_at(S, _access(freeze=(S - H, S + H))) is True


def test_future_grace_without_meetings_does_not_lock() -> None:
    access = _access(unpaid_from=S - H, grace_until=S + H)

    assert _lock_at(S, access) is False
    assert _lock_at(S + H, access) is True


def test_paid_access_never_locks() -> None:
    assert _lock_at(S, _access()) is False
    assert _lock_at(S, _access(unpaid_from=S + H)) is False


# naive datetimes are never coerced


NAIVE = datetime(2027, 2, 1, 12)  # noqa: DTZ001


def test_naive_inputs_raise() -> None:
    with pytest.raises(ValueError, match="aware"):
        first_decision(start=NAIVE, now=S, transferable=True, timings=TIMINGS)
    with pytest.raises(ValueError, match="aware"):
        first_decision(start=S, now=NAIVE, transferable=False, timings=TIMINGS)
    with pytest.raises(ValueError, match="aware"):
        transfer_due(start=S, now=S, transfer_not_before=NAIVE, timings=TIMINGS)
    with pytest.raises(ValueError, match="aware"):
        unpaid_reason(start=NAIVE, access=_access())
    with pytest.raises(ValueError, match="aware"):
        unpaid_reason(start=S, access=_access(unpaid_from=NAIVE))
    with pytest.raises(ValueError, match="aware"):
        unpaid_now(now=NAIVE, access=_access())
    with pytest.raises(ValueError, match="aware"):
        unpaid_now(now=S, access=_access(freeze=(NAIVE, S)))
    with pytest.raises(ValueError, match="aware"):
        may_lock(now=NAIVE, access=_access(unpaid_from=S), bookings=[])
    with pytest.raises(ValueError, match="aware"):
        may_lock(now=S, access=_access(unpaid_from=S), bookings=[make_booking(start_time=NAIVE, end_time=NAIVE)])
