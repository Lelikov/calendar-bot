from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, cast
from urllib.parse import quote

import httpx
import structlog

from app.dtos import ReassignOutcomeDTO, ReassignOutcomeName
from app.interfaces.club_access import BookingReassignError, IBookingReassignClient
from app.settings import Settings


logger = structlog.get_logger(__name__)

REASSIGN_PATH = "/api/club-access/reassign"
OUTCOMES = frozenset({"reassigned", "refused", "cancelled", "in_progress", "unknown"})
REASONS = frozenset({"no_candidate", "booking_changed", "too_late", "not_permitted", "commercial"})
CANCEL_OUTCOMES = frozenset({"reassigned", "refused", "cancelled"})
MAX_ATTEMPT_KEY_LENGTH = 200


def _fail(message: str, *, cause: Exception | None = None) -> BookingReassignError:
    # Field names and reasons only: response bodies and the token never reach the log.
    logger.warning(message)
    error = BookingReassignError(message)
    error.__cause__ = cause
    return error


def _malformed(*, field: str, reason: str) -> BookingReassignError:
    return _fail(f"Booking reassign answer is malformed: field {field}, {reason}")


def _optional_string(data: dict[str, Any], *, field: str) -> str | None:
    value = data.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _malformed(field=field, reason="not a string")
    return value


def _optional_int(data: dict[str, Any], *, field: str) -> int | None:
    value = data.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _malformed(field=field, reason="not an integer")
    return value


def _parse_outcome(data: object) -> ReassignOutcomeDTO:
    if not isinstance(data, dict):
        raise _malformed(field="body", reason="not an object")
    outcome = data.get("outcome")
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise _malformed(field="outcome", reason="missing or unknown")
    reason = data.get("reason")
    if reason is not None and (not isinstance(reason, str) or reason not in REASONS):
        raise _malformed(field="reason", reason="unknown")
    from_user_uuid = _optional_string(data, field="fromUserUuid")
    to_user_uuid = _optional_string(data, field="toUserUuid")
    assignment_version = _optional_int(data, field="assignmentVersion")
    if outcome == "reassigned" and not to_user_uuid:
        raise _malformed(field="toUserUuid", reason="missing for a reassigned outcome")
    if outcome == "reassigned" and assignment_version is None:
        raise _malformed(field="assignmentVersion", reason="missing for a reassigned outcome")
    return ReassignOutcomeDTO(
        outcome=cast("ReassignOutcomeName", outcome),
        reason=reason,
        from_user_uuid=from_user_uuid,
        to_user_uuid=to_user_uuid,
        assignment_version=assignment_version,
    )


def _check_attempt_key(attempt_key: str) -> str:
    if not attempt_key or len(attempt_key) > MAX_ATTEMPT_KEY_LENGTH or "/" in attempt_key:
        raise _fail("Booking reassign attempt key is empty, too long or contains a slash")
    return quote(attempt_key, safe="")


class BookingReassignClient(IBookingReassignClient):
    def __init__(self, *, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self.transport = transport

    async def reassign(
        self,
        *,
        booking_uid: str,
        expected_host_uuid: str,
        expected_start: datetime,
        expected_version: int,
        attempt_key: str,
    ) -> ReassignOutcomeDTO:
        if expected_start.tzinfo is None:
            msg = "expected_start must be timezone-aware"
            raise ValueError(msg)
        _check_attempt_key(attempt_key)
        body = {
            "bookingUid": booking_uid,
            "expectedHostUuid": expected_host_uuid,
            "expectedStartTime": expected_start.astimezone(UTC).isoformat(),
            "expectedAssignmentVersion": expected_version,
            "attemptKey": attempt_key,
        }
        outcome = _parse_outcome(await self._request(method="POST", path=REASSIGN_PATH, body=body))
        if outcome.outcome == "unknown":
            raise _malformed(field="outcome", reason="unknown is not an answer to reassign")
        return outcome

    async def result(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        encoded = _check_attempt_key(attempt_key)
        return _parse_outcome(await self._request(method="GET", path=f"{REASSIGN_PATH}/{encoded}"))

    async def cancel(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        encoded = _check_attempt_key(attempt_key)
        outcome = _parse_outcome(await self._request(method="POST", path=f"{REASSIGN_PATH}/{encoded}/cancel"))
        if outcome.outcome not in CANCEL_OUTCOMES:
            raise _malformed(field="outcome", reason=f"{outcome.outcome} is not an answer to cancel")
        return outcome

    async def _request(self, *, method: str, path: str, body: dict[str, Any] | None = None) -> object:
        secret = self.settings.booking_service_token
        token = secret.get_secret_value().strip() if secret is not None else ""
        base_url = self.settings.booking_service_url.strip().rstrip("/")
        if not base_url or not token:
            raise _fail("Booking service URL or token is not set")
        try:
            async with httpx.AsyncClient(
                timeout=self.settings.club_access_timeout_seconds,
                transport=self.transport,
            ) as client:
                response = await client.request(
                    method,
                    f"{base_url}{path}",
                    headers={"Authorization": f"Bearer {token}"},
                    json=body,
                )
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            raise _fail(f"Booking reassign request failed: {type(error).__name__}", cause=error) from error
        if response.status_code != HTTPStatus.OK:
            raise _fail(f"Booking reassign answered HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as error:
            raise _fail("Booking reassign answer is malformed: field body, non-JSON", cause=error) from error
