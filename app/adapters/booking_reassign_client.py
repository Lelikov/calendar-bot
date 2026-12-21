from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any, cast
from urllib.parse import quote

import httpx
import structlog

from app.dtos import (
    REASSIGN_COMPLETIONS,
    REASSIGN_OUTCOMES,
    REASSIGN_REASONS,
    ReassignCompletion,
    ReassignOutcomeDTO,
    ReassignOutcomeName,
)
from app.interfaces.club_access import BookingReassignError, IBookingReassignClient
from app.settings import Settings


logger = structlog.get_logger(__name__)

REASSIGN_PATH = "/api/club-access/reassign"
CANCEL_OUTCOMES = frozenset({"reassigned", "refused", "cancelled"})
# Outcomes the booking system can really answer to each method; the fake obeys the same table.
ALLOWED_OUTCOMES = {
    "reassign": REASSIGN_OUTCOMES - {"unknown"},
    "result": REASSIGN_OUTCOMES,
    "cancel": CANCEL_OUTCOMES,
    "complete": CANCEL_OUTCOMES,
}
MAX_ATTEMPT_KEY_LENGTH = 200


def _fail(message: str, *, cause: Exception | None = None, booking_uid: str | None = None) -> BookingReassignError:
    # Field names and reasons only: response bodies and the token never reach the log.
    if booking_uid is not None:
        message = f"{message} (booking {booking_uid})"
    logger.warning(message)
    error = BookingReassignError(message)
    error.__cause__ = cause
    return error


def _malformed(*, field: str, reason: str, booking_uid: str | None = None) -> BookingReassignError:
    return _fail(f"Booking reassign answer is malformed: field {field}, {reason}", booking_uid=booking_uid)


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


def _parse_outcome(data: object, *, booking_uid: str | None = None) -> ReassignOutcomeDTO:
    if not isinstance(data, dict):
        raise _malformed(field="body", reason="not an object", booking_uid=booking_uid)
    outcome = data.get("outcome")
    if not isinstance(outcome, str) or outcome not in REASSIGN_OUTCOMES:
        raise _malformed(field="outcome", reason="missing or unknown", booking_uid=booking_uid)
    reason = data.get("reason")
    if reason is not None and (not isinstance(reason, str) or reason not in REASSIGN_REASONS):
        raise _malformed(field="reason", reason="unknown", booking_uid=booking_uid)
    completion = data.get("completion")
    if completion is not None and (not isinstance(completion, str) or completion not in REASSIGN_COMPLETIONS):
        raise _malformed(field="completion", reason="unknown", booking_uid=booking_uid)
    from_user_uuid = _optional_string(data, field="fromUserUuid")
    to_user_uuid = _optional_string(data, field="toUserUuid")
    assignment_version = _optional_int(data, field="assignmentVersion")
    if outcome == "reassigned" and not to_user_uuid:
        raise _malformed(field="toUserUuid", reason="missing for a reassigned outcome", booking_uid=booking_uid)
    if outcome == "reassigned" and assignment_version is None:
        raise _malformed(field="assignmentVersion", reason="missing for a reassigned outcome", booking_uid=booking_uid)
    try:
        return ReassignOutcomeDTO(
            outcome=cast("ReassignOutcomeName", outcome),
            reason=reason,
            from_user_uuid=from_user_uuid,
            to_user_uuid=to_user_uuid,
            assignment_version=assignment_version,
            completion=cast("ReassignCompletion | None", completion),
        )
    except ValueError as error:
        raise _fail(
            "Booking reassign answer is malformed: inconsistent fields",
            cause=error,
            booking_uid=booking_uid,
        ) from error


def check_attempt_key(attempt_key: str, *, booking_uid: str | None = None) -> str:
    """Return the percent-encoded key; refuse one that is not URL-safe. The real client and the fake share it."""
    if not attempt_key or len(attempt_key) > MAX_ATTEMPT_KEY_LENGTH or "/" in attempt_key or attempt_key in {".", ".."}:
        raise _fail(
            "Booking reassign attempt key is empty, too long, a dot segment or contains a slash",
            booking_uid=booking_uid,
        )
    return quote(attempt_key, safe="")


def check_expected_start(expected_start: datetime) -> None:
    if expected_start.tzinfo is None:
        msg = "expected_start must be timezone-aware"
        raise ValueError(msg)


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
        check_expected_start(expected_start)
        check_attempt_key(attempt_key, booking_uid=booking_uid)
        body = {
            "bookingUid": booking_uid,
            "expectedHostUuid": expected_host_uuid,
            "expectedStartTime": expected_start.astimezone(UTC).isoformat(),
            "expectedAssignmentVersion": expected_version,
            "attemptKey": attempt_key,
        }
        answer = await self._request(method="POST", path=REASSIGN_PATH, body=body, booking_uid=booking_uid)
        outcome = _parse_outcome(answer, booking_uid=booking_uid)
        if outcome.outcome not in ALLOWED_OUTCOMES["reassign"]:
            raise _malformed(
                field="outcome",
                reason=f"{outcome.outcome} is not an answer to reassign",
                booking_uid=booking_uid,
            )
        return outcome

    async def result(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        encoded = check_attempt_key(attempt_key)
        return _parse_outcome(await self._request(method="GET", path=f"{REASSIGN_PATH}/{encoded}"))

    async def cancel(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        encoded = check_attempt_key(attempt_key)
        outcome = _parse_outcome(await self._request(method="POST", path=f"{REASSIGN_PATH}/{encoded}/cancel"))
        if outcome.outcome not in ALLOWED_OUTCOMES["cancel"]:
            raise _malformed(field="outcome", reason=f"{outcome.outcome} is not an answer to cancel")
        return outcome

    async def complete(self, *, attempt_key: str) -> ReassignOutcomeDTO:
        encoded = check_attempt_key(attempt_key)
        outcome = _parse_outcome(await self._request(method="POST", path=f"{REASSIGN_PATH}/{encoded}/complete"))
        if outcome.outcome not in ALLOWED_OUTCOMES["complete"]:
            raise _malformed(field="outcome", reason=f"{outcome.outcome} is not an answer to complete")
        return outcome

    async def _request(
        self,
        *,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        booking_uid: str | None = None,
    ) -> object:
        secret = self.settings.booking_service_token
        token = secret.get_secret_value().strip() if secret is not None else ""
        base_url = self.settings.booking_service_url.strip().rstrip("/")
        if not base_url or not token or not token.isascii():
            # A token that cannot go into a header counts as not set; its value is never logged.
            raise _fail("Booking service URL or token is not set", booking_uid=booking_uid)
        try:
            async with httpx.AsyncClient(
                timeout=self.settings.booking_service_timeout_seconds,
                transport=self.transport,
            ) as client:
                response = await client.request(
                    method,
                    f"{base_url}{path}",
                    headers={"Authorization": f"Bearer {token}"},
                    json=body,
                )
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            raise _fail(
                f"Booking reassign request failed: {type(error).__name__}",
                cause=error,
                booking_uid=booking_uid,
            ) from error
        if response.status_code != HTTPStatus.OK:
            raise _fail(f"Booking reassign answered HTTP {response.status_code}", booking_uid=booking_uid)
        try:
            return response.json()
        except ValueError as error:
            raise _fail(
                "Booking reassign answer is malformed: field body, non-JSON",
                cause=error,
                booking_uid=booking_uid,
            ) from error
