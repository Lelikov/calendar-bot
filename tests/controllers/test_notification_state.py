from app.controllers.meet_notification_state import NotificationStateController
from tests.fakes import FakeCache


async def test_the_fake_cache_sets_if_absent_truthfully() -> None:
    now = [0.0]
    cache = FakeCache(clock=lambda: now[0])

    assert await cache.set_if_absent("k", 1, ttl_seconds=10) is True
    assert await cache.set_if_absent("k", 2, ttl_seconds=10) is False
    assert await cache.get("k") == 1
    now[0] = 11.0
    assert await cache.set_if_absent("k", 3, ttl_seconds=10) is True


async def test_only_the_first_claim_wins_and_a_released_claim_can_be_taken_again() -> None:
    state = NotificationStateController(cache_controller=FakeCache())

    assert await state.claim_notification(room="r", ttl_seconds=60, key="k") is True
    assert await state.claim_notification(room="r", ttl_seconds=60, key="k") is False
    assert await state.was_notified(room="r", key="k") is True
    await state.release_claim(room="r", key="k")
    assert await state.claim_notification(room="r", ttl_seconds=60, key="k") is True
