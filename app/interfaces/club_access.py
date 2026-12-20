from __future__ import annotations
from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    from app.dtos import ClubAccessDTO, ClubSnapshotDTO


class ClubAccessError(Exception):
    """The club could not answer: not configured, network error, non-200 status or a malformed body."""


class IClubAccessClient(Protocol):
    async def snapshot(self) -> ClubSnapshotDTO:
        """Return access data of every linked booking user; raise ClubAccessError on any failure."""
        ...

    async def check(self, *, booking_user_uuid: str) -> ClubAccessDTO | None:
        """Return access data of one user, None only when the club answers 404; raise ClubAccessError otherwise."""
        ...
