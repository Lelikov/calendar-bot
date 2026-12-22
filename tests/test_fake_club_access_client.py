"""FakeClubAccessClient must keep the Protocol's signatures and refuse answers the real client never gives."""

import inspect
from datetime import UTC, datetime

import pytest

from app.dtos import ClubAccessDTO, ClubSnapshotDTO
from app.interfaces.club_access import ClubAccessError, IClubAccessClient
from tests.fakes import FakeClubAccessClient


NOW = datetime(2027, 1, 14, 12, tzinfo=UTC)
U1 = "00000000-0000-4000-8000-000000000001"
U2 = "00000000-0000-4000-8000-000000000002"


def _access(uuid: str) -> ClubAccessDTO:
    return ClubAccessDTO(
        booking_user_uuid=uuid,
        unpaid_from=None,
        grace_until=None,
        freeze_starts_at=None,
        freeze_ends_at=None,
        state_version="v1",
    )


@pytest.mark.parametrize("name", ["snapshot", "check"])
def test_fake_matches_the_protocol_signatures(name: str) -> None:
    assert name in vars(FakeClubAccessClient)
    assert inspect.iscoroutinefunction(vars(FakeClubAccessClient)[name])
    expected = inspect.signature(getattr(IClubAccessClient, name)).parameters
    actual = inspect.signature(getattr(FakeClubAccessClient, name)).parameters
    assert [(p.name, p.kind) for p in actual.values()] == [(p.name, p.kind) for p in expected.values()]


def test_a_snapshot_with_duplicate_uuids_cannot_be_scripted() -> None:
    fake = FakeClubAccessClient()

    with pytest.raises(AssertionError):
        fake.set_snapshot(ClubSnapshotDTO(generated_at=NOW, items=[_access(U1), _access(U1.upper())]))


def test_a_check_answer_about_another_user_cannot_be_scripted() -> None:
    fake = FakeClubAccessClient()

    with pytest.raises(AssertionError):
        fake.set_check(U1, _access(U2))


async def test_scripted_answers_are_returned_and_recorded() -> None:
    fake = FakeClubAccessClient()
    fake.set_check(U1, None)
    fake.set_check(U2, ClubAccessError("down"))
    fake.set_snapshot(ClubSnapshotDTO(generated_at=NOW, items=[_access(U1)]))

    assert (await fake.snapshot()).items[0].booking_user_uuid == U1
    assert await fake.check(booking_user_uuid=U1) is None
    with pytest.raises(ClubAccessError):
        await fake.check(booking_user_uuid=U2)
    assert fake.snapshot_calls == 1
    assert fake.check_calls == [U1, U2]
