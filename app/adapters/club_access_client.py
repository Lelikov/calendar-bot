from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx
import structlog

from app.dtos import ClubAccessDTO, ClubSnapshotDTO
from app.interfaces.club_access import ClubAccessError, IClubAccessClient
from app.settings import Settings


logger = structlog.get_logger(__name__)

NOT_LINKED_DETAIL = "booking_link_not_found"


def _malformed(*, field: str, reason: str) -> ClubAccessError:
    # Field name and reason only: the values are personal data and the lock decisions depend on them.
    logger.warning(f"Club access answer is malformed: field {field}, {reason}")
    return ClubAccessError(f"Club access answer is malformed: field {field}, {reason}")


def _require(data: dict[str, Any], *, field: str, label: str | None = None) -> Any:
    if field not in data:
        raise _malformed(field=label or field, reason="missing")
    return data[field]


def _parse_datetime(value: object, *, field: str) -> datetime:
    if not isinstance(value, str):
        raise _malformed(field=field, reason="not a string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise _malformed(field=field, reason=type(error).__name__) from error
    if parsed.tzinfo is None:
        raise _malformed(field=field, reason="naive datetime")
    return parsed.astimezone(UTC)


def _parse_optional_datetime(value: object, *, field: str) -> datetime | None:
    if value is None:
        return None
    return _parse_datetime(value, field=field)


def _parse_uuid(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise _malformed(field=field, reason="not a string")
    try:
        return str(UUID(value))
    except ValueError as error:
        raise _malformed(field=field, reason="not a UUID") from error


def _parse_item(item: object) -> ClubAccessDTO:
    if not isinstance(item, dict):
        raise _malformed(field="item", reason="not an object")
    state_version = _require(item, field="state_version")
    if not isinstance(state_version, str) or not state_version:
        raise _malformed(field="state_version", reason="not a non-empty string")
    freeze = _require(item, field="freeze")
    freeze_starts_at = None
    freeze_ends_at = None
    if freeze is not None:
        if not isinstance(freeze, dict):
            raise _malformed(field="freeze", reason="not an object")
        freeze_starts_at = _parse_datetime(
            _require(freeze, field="starts_at", label="freeze.starts_at"),
            field="freeze.starts_at",
        )
        freeze_ends_at = _parse_datetime(
            _require(freeze, field="ends_at", label="freeze.ends_at"),
            field="freeze.ends_at",
        )
    return ClubAccessDTO(
        booking_user_uuid=_parse_uuid(_require(item, field="booking_user_uuid"), field="booking_user_uuid"),
        unpaid_from=_parse_optional_datetime(_require(item, field="unpaid_from"), field="unpaid_from"),
        grace_until=_parse_optional_datetime(_require(item, field="grace_until"), field="grace_until"),
        freeze_starts_at=freeze_starts_at,
        freeze_ends_at=freeze_ends_at,
        state_version=state_version,
    )


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as error:
        raise _malformed(field="body", reason="non-JSON") from error
    if not isinstance(data, dict):
        raise _malformed(field="body", reason="not an object")
    return data


class ClubAccessClient(IClubAccessClient):
    def __init__(self, *, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.transport = transport

    async def snapshot(self) -> ClubSnapshotDTO:
        data = _json_object(await self._get(path="/v1/booking-access"))
        generated_at = _parse_datetime(_require(data, field="generated_at"), field="generated_at")
        raw_items = _require(data, field="items")
        if not isinstance(raw_items, list):
            raise _malformed(field="items", reason="not a list")
        items = [_parse_item(raw_item) for raw_item in raw_items]
        if len({item.booking_user_uuid for item in items}) != len(items):
            raise _malformed(field="items", reason="duplicate booking_user_uuid")
        return ClubSnapshotDTO(generated_at=generated_at, items=items)

    async def check(self, *, booking_user_uuid: str) -> ClubAccessDTO | None:
        requested = _parse_uuid(booking_user_uuid, field="requested booking_user_uuid")
        response = await self._get(path=f"/v1/booking-access/{quote(requested, safe='')}", not_found_ok=True)
        data = _json_object(response)
        if response.status_code == HTTPStatus.NOT_FOUND:
            if data.get("detail") == NOT_LINKED_DETAIL:
                return None
            logger.warning("Club access answered HTTP 404 that is not a missing link")
            msg = "Club access answered HTTP 404 that is not a missing link"
            raise ClubAccessError(msg)
        generated_at = _parse_datetime(_require(data, field="generated_at"), field="generated_at")
        item = _parse_item(_require(data, field="item"))
        if item.booking_user_uuid != requested:
            raise _malformed(field="booking_user_uuid", reason="answer is about another user")
        # The caller judges the age: it knows the clock and the snapshot the action was decided on.
        return replace(item, generated_at=generated_at)

    async def _get(self, *, path: str, not_found_ok: bool = False) -> httpx.Response:
        secret = self.settings.club_access_token
        token = secret.get_secret_value().strip() if secret is not None else ""
        base_url = self.settings.club_access_url.strip().rstrip("/")
        if not base_url or not token:
            msg = "Club access URL or token is not set"
            raise ClubAccessError(msg)
        try:
            async with httpx.AsyncClient(
                timeout=self.settings.club_access_timeout_seconds,
                transport=self.transport,
            ) as client:
                response = await client.get(f"{base_url}{path}", headers={"Authorization": f"Bearer {token}"})
        except (httpx.HTTPError, httpx.InvalidURL) as error:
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
