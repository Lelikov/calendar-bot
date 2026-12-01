from __future__ import annotations
from typing import Protocol


class UrlShortenerError(Exception):
    """Shortify could not tell whether a link exists: network error, server error or an unexpected answer."""


class IUrlShortener(Protocol):
    async def create_url(self, long_url: str, expires_at: float, not_before: float, external_id: str) -> str | None: ...

    async def get_url(self, external_id: str) -> str | None:
        """Return the short url, None when no link has this external id; raise UrlShortenerError on any failure.

        The two must not be mixed up: a caller that takes a failure for "no link" creates a second link.
        """
        ...

    async def update_url_data(
        self,
        *,
        long_url: str,
        expires_at: float,
        not_before: float,
        new_external_id: str,
        old_external_id: str,
    ) -> str | None: ...

    async def delete_url(self, *, external_id: str) -> str | None: ...
