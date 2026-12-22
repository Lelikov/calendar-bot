from datetime import UTC, datetime, timedelta

from app.dtos import BookingDTO
from app.interfaces.cache import ICacheController
from app.interfaces.meeting import INotificationStateController


# A participant was notified without a meeting link, as "it comes later"; the repair job sends it once the meeting
# exists. Rooms are "{booking_uid}:{role}": a reassignment leaves only the organizer without a link.
MEETING_LINK_PENDING_KEY = "zoom_link_pending"
MEETING_LINK_SENT_KEY = "zoom_link_sent"
MEETING_LINK_KEEP_AFTER_END = timedelta(days=1)


def meeting_link_room(*, booking_uid: str, role: str) -> str:
    return f"{booking_uid}:{role}"


def meeting_link_ttl_seconds(booking: BookingDTO) -> int:
    """Keep the mark until the meeting is over: the repair job may make it any time before, even months ahead."""
    left = booking.end_time + MEETING_LINK_KEEP_AFTER_END - datetime.now(UTC)
    return max(int(left.total_seconds()), int(MEETING_LINK_KEEP_AFTER_END.total_seconds()))


class NotificationStateController(INotificationStateController):
    def __init__(self, cache_controller: ICacheController) -> None:
        self.cache_controller = cache_controller

    @staticmethod
    def _build_key(room: str, key: str) -> str:
        return f"{key}:{room}"

    async def was_notified(self, room: str, key: str) -> bool:
        return bool(await self.cache_controller.get(self._build_key(room, key=key)))

    async def mark_notified(self, room: str, ttl_seconds: int, key: str) -> None:
        await self.cache_controller.set(self._build_key(room, key=key), 1, ttl_seconds=ttl_seconds)

    async def claim_notification(self, *, room: str, ttl_seconds: int, key: str) -> bool:
        """Mark atomically and say whether this caller won: only the winner may send."""
        return await self.cache_controller.set_if_absent(self._build_key(room, key=key), 1, ttl_seconds=ttl_seconds)

    async def release_claim(self, *, room: str, key: str) -> None:
        await self.cache_controller.delete(self._build_key(room, key=key))

    async def clear_notified(self, *, room: str, key: str) -> None:
        await self.cache_controller.delete(self._build_key(room, key=key))
