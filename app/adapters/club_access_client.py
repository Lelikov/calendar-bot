from datetime import datetime
from http import HTTPStatus
from typing import Any

import httpx
import structlog

from app.dtos import ClubAccessDTO, ClubSnapshotDTO
from app.interfaces.club_access import ClubAccessError, IClubAccessClient
from app.settings import Settings


logger = structlog.get_logger(__name__)


class ClubAccessClient(IClubAccessClient):
    def __init__(self, *, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.transport = transport

    async def snapshot(self) -> ClubSnapshotDTO:
        data = self._json_body(await self._get(path="/v1/booking-access"))
        try:
            return ClubSnapshotDTO(
                generated_at=self._parse_datetime(data["generated_at"]),
                items=[self._parse_item(item) for item in data["items"]],
            )
        except (KeyError, TypeError, ValueError) as error:
            msg = f"Club access snapshot is malformed: {type(error).__name__}"
            raise ClubAccessError(msg) from error

    async def check(self, *, booking_user_uuid: str) -> ClubAccessDTO | None:
        response = await self._get(path=f"/v1/booking-access/{booking_user_uuid}", not_found_ok=True)
        if response.status_code == HTTPStatus.NOT_FOUND:
            return None
        data = self._json_body(response)
        try:
            return self._parse_item(data["item"])
        except (KeyError, TypeError, ValueError) as error:
            msg = f"Club access item is malformed: {type(error).__name__}"
            raise ClubAccessError(msg) from error

    async def _get(self, *, path: str, not_found_ok: bool = False) -> httpx.Response:
        token = self.settings.club_access_token
        base_url = self.settings.club_access_url.rstrip("/")
        if not base_url or token is None or not token.get_secret_value():
            msg = "Club access URL or token is not set"
            raise ClubAccessError(msg)
        try:
            async with httpx.AsyncClient(
                timeout=self.settings.club_access_timeout_seconds,
                transport=self.transport,
            ) as client:
                response = await client.get(
                    f"{base_url}{path}",
                    headers={"Authorization": f"Bearer {token.get_secret_value()}"},
                )
        except httpx.HTTPError as error:
            logger.warning(f"Club access request failed: {type(error).__name__}")
            msg = f"Club access request failed: {type(error).__name__}"
            raise ClubAccessError(msg) from error
        if response.status_code == HTTPStatus.OK:
            return response
        if not_found_ok and response.status_code == HTTPStatus.NOT_FOUND:
            return response
        logger.warning(f"Club access answered HTTP {response.status_code}")
        msg = f"Club access answered HTTP {response.status_code}"
        raise ClubAccessError(msg)

    @staticmethod
    def _json_body(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as error:
            msg = "Club access answered with non-JSON"
            raise ClubAccessError(msg) from error
        if not isinstance(data, dict):
            msg = "Club access answered with a non-object body"
            raise ClubAccessError(msg)
        return data

    @classmethod
    def _parse_item(cls, item: dict[str, Any]) -> ClubAccessDTO:
        freeze = item["freeze"]
        state_version = item["state_version"]
        if not isinstance(state_version, str) or not state_version:
            msg = "state_version must be a non-empty string"
            raise TypeError(msg)
        return ClubAccessDTO(
            booking_user_uuid=str(item["booking_user_uuid"]),
            unpaid_from=cls._parse_optional_datetime(item["unpaid_from"]),
            grace_until=cls._parse_optional_datetime(item["grace_until"]),
            freeze_starts_at=cls._parse_optional_datetime(freeze["starts_at"]) if freeze else None,
            freeze_ends_at=cls._parse_optional_datetime(freeze["ends_at"]) if freeze else None,
            state_version=state_version,
        )

    @classmethod
    def _parse_optional_datetime(cls, value: object) -> datetime | None:
        if value is None:
            return None
        return cls._parse_datetime(value)

    @staticmethod
    def _parse_datetime(value: object) -> datetime:
        if not isinstance(value, str):
            msg = "datetime must be a string"
            raise TypeError(msg)
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            msg = "datetime must be timezone-aware"
            raise ValueError(msg)
        return parsed
