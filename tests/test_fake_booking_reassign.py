"""FakeBookingReassignClient must stay in step with IBookingReassignClient, or later tests lie."""

import inspect
from datetime import UTC, datetime

import pytest

from app.dtos import ReassignOutcomeDTO
from app.interfaces.club_access import BookingReassignError, IBookingReassignClient
from tests.fakes import FakeBookingReassignClient


START = datetime(2027, 2, 1, 12, tzinfo=UTC)
METHODS = ["reassign", "result", "cancel"]


def _outcome(name: str = "reassigned") -> ReassignOutcomeDTO:
    return ReassignOutcomeDTO(outcome=name)  # type: ignore[arg-type]


async def _reassign(fake: FakeBookingReassignClient, key: str = "k1") -> ReassignOutcomeDTO:
    return await fake.reassign(
        booking_uid="b1",
        expected_host_uuid="h1",
        expected_start=START,
        expected_version=3,
        attempt_key=key,
    )


@pytest.mark.parametrize("name", METHODS)
def test_fake_matches_the_protocol_signatures(name: str) -> None:
    # The Protocol's `...` stubs are inherited, so a method missing on the fake would still be found by getattr.
    assert name in vars(FakeBookingReassignClient), f"{name} is not defined on FakeBookingReassignClient itself"
    assert inspect.iscoroutinefunction(getattr(IBookingReassignClient, name)), name
    assert inspect.iscoroutinefunction(vars(FakeBookingReassignClient)[name]), name
    expected = inspect.signature(getattr(IBookingReassignClient, name)).parameters
    actual = inspect.signature(getattr(FakeBookingReassignClient, name)).parameters
    assert [(p.name, p.kind) for p in actual.values()] == [(p.name, p.kind) for p in expected.values()], name


async def test_reassign_follows_the_call_order_script_and_records_calls() -> None:
    fake = FakeBookingReassignClient()
    boom = BookingReassignError("lost")
    fake.script_reassign(boom, _outcome("refused"))

    with pytest.raises(BookingReassignError) as caught:
        await _reassign(fake, "k1")
    assert caught.value is boom
    assert (await _reassign(fake, "k2")).outcome == "refused"

    assert [(call.method, call.arguments["attempt_key"]) for call in fake.calls] == [
        ("reassign", "k1"),
        ("reassign", "k2"),
    ]
    assert fake.calls[0].arguments == {
        "booking_uid": "b1",
        "expected_host_uuid": "h1",
        "expected_start": START,
        "expected_version": 3,
        "attempt_key": "k1",
    }


async def test_per_key_script_wins_over_the_call_order_script() -> None:
    fake = FakeBookingReassignClient()
    fake.script_reassign(_outcome("cancelled"))
    fake.script_reassign(_outcome("refused"), key="k2")

    assert (await _reassign(fake, "k2")).outcome == "refused"
    assert (await _reassign(fake, "k1")).outcome == "cancelled"


async def test_unscripted_calls_fail_loudly() -> None:
    fake = FakeBookingReassignClient()

    with pytest.raises(AssertionError):
        await _reassign(fake)
    with pytest.raises(AssertionError):
        await fake.result(attempt_key="k1")
    with pytest.raises(AssertionError):
        await fake.cancel(attempt_key="k1")


async def test_result_and_cancel_are_independent_of_what_reassign_raised() -> None:
    fake = FakeBookingReassignClient()
    fake.script_reassign(BookingReassignError("answer lost"))
    fake.set_result("k1", _outcome("in_progress"), _outcome("reassigned"))
    fake.set_cancel("k1", _outcome("cancelled"))

    with pytest.raises(BookingReassignError):
        await _reassign(fake)

    assert (await fake.result(attempt_key="k1")).outcome == "in_progress"
    assert (await fake.result(attempt_key="k1")).outcome == "reassigned"
    assert (await fake.result(attempt_key="k1")).outcome == "reassigned"  # the last answer sticks
    assert (await fake.cancel(attempt_key="k1")).outcome == "cancelled"
    assert [call.method for call in fake.calls] == ["reassign", "result", "result", "result", "cancel"]
    assert fake.calls[-1].arguments == {"attempt_key": "k1"}


async def test_result_can_raise_and_other_keys_stay_unscripted() -> None:
    fake = FakeBookingReassignClient()
    fake.set_result("k1", BookingReassignError("down"))

    with pytest.raises(BookingReassignError):
        await fake.result(attempt_key="k1")
    with pytest.raises(AssertionError):
        await fake.result(attempt_key="k2")
