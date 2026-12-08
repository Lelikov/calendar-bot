import time
from collections.abc import Callable
from datetime import datetime
from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import niquests
from niquests import AsyncSession
from tenacity import retry_if_exception_type, stop_after_attempt

from app.clients.base_client import BaseClient
from .exceptions import (
    ZoomAuthenticationError,
    ZoomBudgetExceededError,
    ZoomError,
    ZoomMeetingInProgressError,
    ZoomNotFoundError,
    ZoomRateLimitError,
)


TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
MEETING_DURATION_MINUTES = 54
MEETING_IN_PROGRESS_CODE = 3002
DASHBOARD_TIMEOUT_SECONDS = 10
PARTICIPANTS_PAGE_SIZE = 30
QOS_PAGE_SIZE = 10
MEETINGS_PAGE_SIZE = 300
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


def _encode_meeting(meeting: str) -> str:
    # Zoom wants a session UUID that starts with "/" or contains "//" encoded twice, any other one once.
    once = quote(meeting, safe="")
    if meeting.startswith("/") or "//" in meeting:
        return quote(once, safe="")
    return once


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
        *,
        api_url: str,
        api_key: str,
        timeout: int = 30,
        max_retries: int = 3,
        session: AsyncSession | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        super().__init__(
            api_url=api_url,
            api_key=api_key,
            service_name="zoom_client",
            base_error_class=ZoomError,
            timeout=timeout,
            max_retries=max_retries,
            session=session,
        )

    async def create_meeting(
        self,
        *,
        host_user_id: str,
        topic: str,
        start_time: datetime,
        agenda: str,
    ) -> dict[str, Any]:
        # Creating is not idempotent: after a network error Zoom may have made the meeting, and a repeat would
        # leave a second one nobody knows about. A 429 is safe to repeat - nothing was created.
        request = ZoomClient._make_request.retry_with(retry=retry_if_exception_type(ZoomRateLimitError))
        return await request(
            self,
            method="POST",
            endpoint=f"/users/{host_user_id}/meetings",
            json_data={
                "topic": topic,
                "agenda": agenda,
                "type": 2,
                "start_time": start_time.strftime(TIME_FORMAT),
                "timezone": "UTC",
                "duration": MEETING_DURATION_MINUTES,
                "settings": dict(MEETING_SETTINGS),
            },
        )

    async def list_meetings(self, *, host_user_id: str) -> list[dict[str, Any]]:
        """List the host's scheduled meetings that have not expired, whether or not their start time has passed."""
        meetings: list[dict[str, Any]] = []
        params: dict[str, Any] = {"type": "scheduled", "page_size": MEETINGS_PAGE_SIZE}
        while True:
            body = await self._make_request(method="GET", endpoint=f"/users/{host_user_id}/meetings", params=params)
            meetings.extend(body.get("meetings") or [])
            next_page_token = body.get("next_page_token")
            if not next_page_token:
                return meetings
            params = {**params, "next_page_token": next_page_token}

    async def get_meeting(self, *, zoom_meeting_id: int) -> dict[str, Any]:
        return await self._make_request(method="GET", endpoint=f"/meetings/{zoom_meeting_id}")

    async def update_meeting_time(self, *, zoom_meeting_id: int, start_time: datetime) -> None:
        await self._make_request(
            method="PATCH",
            endpoint=f"/meetings/{zoom_meeting_id}",
            json_data={"start_time": start_time.strftime(TIME_FORMAT)},
        )

    async def update_meeting_topic(self, *, zoom_meeting_id: int, topic: str) -> None:
        await self._make_request(
            method="PATCH",
            endpoint=f"/meetings/{zoom_meeting_id}",
            json_data={"topic": topic},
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

    async def get_dashboard_meeting(
        self,
        *,
        meeting: str,
        live: bool,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        return await self._dashboard_request(
            endpoint=f"/metrics/meetings/{_encode_meeting(meeting)}",
            params={"type": "live" if live else "past"},
            deadline=deadline,
        )

    async def get_dashboard_participants(
        self,
        *,
        meeting: str,
        live: bool,
        deadline: float | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"type": "live" if live else "past", "page_size": PARTICIPANTS_PAGE_SIZE}
        if not live:
            params["include_fields"] = "registrant_id"
        return await self._dashboard_pages(
            endpoint=f"/metrics/meetings/{_encode_meeting(meeting)}/participants",
            params=params,
            deadline=deadline,
        )

    async def get_dashboard_participants_qos(
        self,
        *,
        meeting: str,
        live: bool,
        deadline: float | None = None,
    ) -> list[dict[str, Any]]:
        return await self._dashboard_pages(
            endpoint=f"/metrics/meetings/{_encode_meeting(meeting)}/participants/qos",
            params={"type": "live" if live else "past", "page_size": QOS_PAGE_SIZE},
            deadline=deadline,
        )

    async def _dashboard_pages(
        self,
        *,
        endpoint: str,
        params: dict[str, Any],
        deadline: float | None,
    ) -> list[dict[str, Any]]:
        participants: list[dict[str, Any]] = []
        page_params = dict(params)
        while True:
            body = await self._dashboard_request(endpoint=endpoint, params=page_params, deadline=deadline)
            participants.extend(body.get("participants") or [])
            next_page_token = body.get("next_page_token")
            if not next_page_token:
                return participants
            page_params = {**params, "next_page_token": next_page_token}

    async def _dashboard_request(
        self,
        *,
        endpoint: str,
        params: dict[str, Any],
        deadline: float | None,
    ) -> dict[str, Any]:
        # Checked before every page: a long list must not keep the caller past its time budget and its lock.
        if deadline is not None and self._clock() >= deadline:
            msg = f"Deadline passed before Dashboard request {endpoint}"
            raise ZoomBudgetExceededError(msg)
        # Dashboard is a Heavy-category API with a tight rate limit: retrying a 429 only digs deeper, the caller
        # (a periodic collector) simply tries again on its next pass.
        request = ZoomClient._make_request.retry_with(stop=stop_after_attempt(1))
        return await request(
            self,
            method="GET",
            endpoint=endpoint,
            params=params,
            request_timeout=DASHBOARD_TIMEOUT_SECONDS,
        )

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
        if response.status_code == HTTPStatus.NOT_FOUND:
            # Normal for a meeting that is not running yet or is already removed; not worth an error.
            self.logger.warning("not_found", status_code=response.status_code, error=text)
            raise ZoomNotFoundError(text)
        self.logger.error("request_failed", status_code=response.status_code, error=text)
        raise error_class(text)
