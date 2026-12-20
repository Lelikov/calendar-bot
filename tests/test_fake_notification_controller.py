"""FakeNotificationController must keep the Protocol's signatures, or the club tests drift from production."""

import inspect

import pytest

from app.dtos import NewOrganizerDeliveryDTO
from app.interfaces.notification import INotificationController
from tests.factories import make_booking
from tests.fakes import FakeNotificationController
from tests.test_fake_booking_db import _user


PROTOCOL_METHODS = sorted(
    name
    for name, member in vars(INotificationController).items()
    if not name.startswith("_") and inspect.iscoroutinefunction(member)
)


def test_protocol_has_methods_to_compare() -> None:
    assert "send_to_chat" in PROTOCOL_METHODS
    assert "notify_new_organizer" in PROTOCOL_METHODS


@pytest.mark.parametrize("name", PROTOCOL_METHODS)
def test_every_protocol_method_is_defined_on_the_fake_with_the_same_signature(name: str) -> None:
    assert name in vars(FakeNotificationController), f"{name} is not defined on FakeNotificationController itself"
    assert inspect.iscoroutinefunction(vars(FakeNotificationController)[name]), name
    expected = inspect.signature(getattr(INotificationController, name)).parameters
    actual = inspect.signature(getattr(FakeNotificationController, name)).parameters
    assert [(p.name, p.kind, p.default) for p in actual.values()] == [
        (p.name, p.kind, p.default) for p in expected.values()
    ], name


async def test_unused_methods_raise_not_implemented() -> None:
    fake = FakeNotificationController()
    with pytest.raises(NotImplementedError):
        await fake.notify_admins("text")


async def test_send_to_chat_records_and_follows_the_script() -> None:
    fake = FakeNotificationController()
    fake.script_send_to_chat("failed", RuntimeError("boom"))

    assert await fake.send_to_chat(chat_id=1, text="a") == "failed"
    with pytest.raises(RuntimeError):
        await fake.send_to_chat(chat_id=2, text="b")
    assert await fake.send_to_chat(chat_id=3, text="c") == "delivered"
    assert [(m.chat_id, m.text) for m in fake.sent] == [(1, "a"), (2, "b"), (3, "c")]


async def test_notify_new_organizer_records_and_defaults_to_success() -> None:
    fake = FakeNotificationController()
    fake.script_new_organizer(NewOrganizerDeliveryDTO(telegram="failed", email="skipped"))
    user, booking = _user(1), make_booking()

    first = await fake.notify_new_organizer(user=user, booking=booking, meeting_url="https://m", email=False)
    second = await fake.notify_new_organizer(user=user, booking=booking, meeting_url="https://m")

    assert (first.telegram, first.email) == ("failed", "skipped")
    assert (second.telegram, second.email) == ("delivered", "sent")
    assert [call.email for call in fake.new_organizer_calls] == [False, True]
