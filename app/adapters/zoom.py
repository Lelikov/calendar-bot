import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TypeVar

import niquests
import structlog
from niquests import AsyncSession

from app.clients.zoom_client import ZoomAuthenticationError, ZoomClient, ZoomError, fetch_access_token
from app.dtos import ZoomRegistrantDTO
from app.interfaces.zoom import IZoomClient
from app.settings import Settings


logger = structlog.get_logger(__name__)

TOKEN_REFRESH_MARGIN_SECONDS = 5 * 60

T = TypeVar("T")


class ZoomAdapter(IZoomClient):
    def __init__(
        self,
        settings: Settings,
        *,
        session_factory: Callable[[], AsyncSession] = AsyncSession,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self._session_factory = session_factory
        self._clock = clock
        self._token: str | None = None
        self._expires_at = 0.0

    async def create_meeting(self, *, host_user_id: str, topic: str, start_time: datetime) -> int:
        response = await self._run(
            lambda client: client.create_meeting(host_user_id=host_user_id, topic=topic, start_time=start_time),
        )
        return int(response["id"])

    async def update_meeting_time(self, *, zoom_meeting_id: int, start_time: datetime) -> None:
        await self._run(
            lambda client: client.update_meeting_time(zoom_meeting_id=zoom_meeting_id, start_time=start_time),
        )

    async def add_registrant(self, *, zoom_meeting_id: int, email: str, name: str) -> ZoomRegistrantDTO:
        response = await self._run(
            lambda client: client.add_registrant(zoom_meeting_id=zoom_meeting_id, email=email, name=name),
        )
        # "id" in this response is the meeting's id; the registration has its own "registrant_id".
        return ZoomRegistrantDTO(
            registrant_id=str(response["registrant_id"]),
            join_url=response["join_url"],
            email=email,
        )

    async def cancel_registrant(self, *, zoom_meeting_id: int, registrant_id: str, email: str) -> None:
        await self._run(
            lambda client: client.cancel_registrant(
                zoom_meeting_id=zoom_meeting_id,
                registrant_id=registrant_id,
                email=email,
            ),
        )

    async def end_meeting(self, *, zoom_meeting_id: int) -> None:
        await self._run(lambda client: client.end_meeting(zoom_meeting_id=zoom_meeting_id))

    async def delete_meeting(self, *, zoom_meeting_id: int) -> None:
        await self._run(lambda client: client.delete_meeting(zoom_meeting_id=zoom_meeting_id))

    async def _run(self, operation: Callable[[ZoomClient], Awaitable[T]]) -> T:
        session = self._session_factory()
        try:
            token = await self._get_token(session)
            async with ZoomClient(api_url=self.settings.zoom_api_url, api_key=token, session=session) as client:
                return await operation(client)
        except ZoomAuthenticationError:
            logger.warning("Zoom rejected the access token, dropping cached token")
            self._token = None
            raise
        # BaseClient re-raises network errors as they are once its retries run out; callers only handle ZoomError.
        except niquests.exceptions.RequestException as error:
            msg = f"Zoom request failed: {error}"
            raise ZoomError(msg) from error
        finally:
            await session.close()

    async def _get_token(self, session: AsyncSession) -> str:
        now = self._clock()
        if self._token and self._expires_at - now >= TOKEN_REFRESH_MARGIN_SECONDS:
            return self._token
        token, expires_in = await fetch_access_token(
            session=session,
            oauth_url=self.settings.zoom_oauth_url,
            account_id=self.settings.zoom_account_id,
            client_id=self.settings.zoom_client_id,
            client_secret=self.settings.zoom_client_secret,
        )
        self._token = token
        self._expires_at = now + expires_in
        return token
