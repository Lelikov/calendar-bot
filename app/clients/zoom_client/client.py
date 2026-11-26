from datetime import datetime
from http import HTTPStatus
from typing import Any

import niquests
from niquests import AsyncSession

from app.clients.base_client import BaseClient
from .exceptions import (
    ZoomAuthenticationError,
    ZoomError,
    ZoomMeetingInProgressError,
    ZoomNotFoundError,
    ZoomRateLimitError,
)


TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
MEETING_DURATION_MINUTES = 54
MEETING_IN_PROGRESS_CODE = 3002
MEETING_SETTINGS: dict[str, Any] = {
    "join_before_host": True,
    "jbh_time": 5,
    "waiting_room": False,
    "use_pmi": False,
    "approval_type": 0,
    "registration_type": 1,
    "registrants_confirmation_email": False,
    "registrants_email_notification": False,
    "auto_recording": "none",
}


def _error_text(response: niquests.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}: {response.text}"
    # A proxy or gateway in front of Zoom may answer with something other than Zoom's error object.
    if not isinstance(body, dict):
        return f"HTTP {response.status_code}: {response.text}"
    return f"HTTP {response.status_code}: code={body.get('code')} message={body.get('message')}"


def _error_code(response: niquests.Response) -> int | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("code") if isinstance(body, dict) else None


def _split_name(name: str) -> tuple[str, str]:
    first_name, _, last_name = name.strip().partition(" ")
    # Zoom rejects an empty or blank last_name
    return first_name, last_name.strip() or "."


async def fetch_access_token(
    *,
    session: AsyncSession,
    oauth_url: str,
    account_id: str,
    client_id: str,
    client_secret: str,
) -> tuple[str, int]:
    response = await session.post(
        oauth_url,
        data={"grant_type": "account_credentials", "account_id": account_id},
        auth=(client_id, client_secret),
        timeout=30,
    )
    if response.status_code != HTTPStatus.OK:
        raise ZoomAuthenticationError(f"Zoom token request failed: {_error_text(response)}")
    body = response.json()
    return body["access_token"], int(body["expires_in"])


class ZoomClient(BaseClient):
    def __init__(
        self,
        api_url: str,
        api_key: str,
        timeout: int = 30,
        max_retries: int = 3,
        session: AsyncSession | None = None,
    ) -> None:
        super().__init__(
            api_url=api_url,
            api_key=api_key,
            service_name="zoom_client",
            base_error_class=ZoomError,
            timeout=timeout,
            max_retries=max_retries,
            session=session,
        )

    async def create_meeting(self, *, host_user_id: str, topic: str, start_time: datetime) -> dict[str, Any]:
        return await self._make_request(
            method="POST",
            endpoint=f"/users/{host_user_id}/meetings",
            json_data={
                "topic": topic,
                "type": 2,
                "start_time": start_time.strftime(TIME_FORMAT),
                "timezone": "UTC",
                "duration": MEETING_DURATION_MINUTES,
                "settings": dict(MEETING_SETTINGS),
            },
        )

    async def update_meeting_time(self, *, zoom_meeting_id: int, start_time: datetime) -> None:
        await self._make_request(
            method="PATCH",
            endpoint=f"/meetings/{zoom_meeting_id}",
            json_data={"start_time": start_time.strftime(TIME_FORMAT)},
        )

    async def add_registrant(self, *, zoom_meeting_id: int, email: str, name: str) -> dict[str, Any]:
        first_name, last_name = _split_name(name)
        return await self._make_request(
            method="POST",
            endpoint=f"/meetings/{zoom_meeting_id}/registrants",
            json_data={"email": email, "first_name": first_name, "last_name": last_name},
        )

    async def cancel_registrant(self, *, zoom_meeting_id: int, registrant_id: str, email: str) -> None:
        await self._make_request(
            method="PUT",
            endpoint=f"/meetings/{zoom_meeting_id}/registrants/status",
            json_data={"action": "cancel", "registrants": [{"id": registrant_id, "email": email}]},
        )

    async def end_meeting(self, *, zoom_meeting_id: int) -> None:
        await self._make_request(
            method="PUT",
            endpoint=f"/meetings/{zoom_meeting_id}/status",
            json_data={"action": "end"},
        )

    async def delete_meeting(self, *, zoom_meeting_id: int) -> None:
        await self._make_request(method="DELETE", endpoint=f"/meetings/{zoom_meeting_id}")

    def _get_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _handle_response_errors(self, response: niquests.Response) -> None:
        if response.ok:
            return
        text = _error_text(response)
        errors = {
            HTTPStatus.UNAUTHORIZED: ZoomAuthenticationError,
            HTTPStatus.TOO_MANY_REQUESTS: ZoomRateLimitError,
            HTTPStatus.NOT_FOUND: ZoomNotFoundError,
        }
        error_class = errors.get(response.status_code, ZoomError)
        if response.status_code == HTTPStatus.BAD_REQUEST and _error_code(response) == MEETING_IN_PROGRESS_CODE:
            # Expected right after ending a meeting, the caller deletes it again; not worth an error.
            self.logger.warning("meeting_in_progress", status_code=response.status_code, error=text)
            raise ZoomMeetingInProgressError(text)
        self.logger.error("request_failed", status_code=response.status_code, error=text)
        raise error_class(text)
