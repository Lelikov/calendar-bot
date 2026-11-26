# ruff: noqa: S105
import hashlib
import hmac
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.routes import zoom_webhook
from tests.factories import make_settings


SECRET = "s3cret"
TS = "1700000000"


class FakeRequest:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def body(self) -> bytes:
        return self._body


def sign(body: bytes) -> str:
    return "v0=" + hmac.new(SECRET.encode(), b"v0:" + TS.encode() + b":" + body, hashlib.sha256).hexdigest()


async def call(
    body: bytes,
    controller: AsyncMock,
    *,
    signature: str | None = "auto",
    timestamp: str | None = TS,
) -> Any:
    return await zoom_webhook(
        request=FakeRequest(body),  # type: ignore[arg-type]
        settings=make_settings(zoom_webhook_secret_token=SECRET),
        zoom_controller=controller,
        signature=sign(body) if signature == "auto" else signature,
        timestamp=timestamp,
    )


def event_body(**object_overrides: Any) -> bytes:
    obj: dict[str, Any] = {"id": 123, "uuid": "u1", "participant": {"registrant_id": "r"}}
    obj.update(object_overrides)
    return json.dumps(
        {"event": "meeting.participant_joined", "event_ts": 1767268800000, "payload": {"object": obj}},
    ).encode()


async def test_missing_signature_is_forbidden() -> None:
    controller = AsyncMock()
    with pytest.raises(HTTPException) as exc:
        await call(event_body(), controller, signature=None)
    assert exc.value.status_code == 403


async def test_bad_signature_is_forbidden() -> None:
    controller = AsyncMock()
    with pytest.raises(HTTPException) as exc:
        await call(event_body(), controller, signature="v0=bad")
    assert exc.value.status_code == 403
    controller.handle_event.assert_not_awaited()


async def test_url_validation_returns_encrypted_token() -> None:
    body = json.dumps({"event": "endpoint.url_validation", "payload": {"plainToken": "abc"}}).encode()

    result = await call(body, AsyncMock())

    assert result == {
        "plainToken": "abc",
        "encryptedToken": hmac.new(SECRET.encode(), b"abc", hashlib.sha256).hexdigest(),
    }


@pytest.mark.parametrize(
    "body",
    [
        b'{"event": "meeting.created", "payload": {}}',
        b"not json",
        b"[1, 2]",
        json.dumps(
            {"event": "meeting.participant_joined", "event_ts": 1, "payload": {"object": {"uuid": "u"}}},
        ).encode(),
    ],
)
async def test_unknown_or_malformed_payload_is_acknowledged(body: bytes) -> None:
    controller = AsyncMock()

    assert await call(body, controller) is None
    controller.handle_event.assert_not_awaited()


async def test_valid_event_is_handled_once() -> None:
    controller = AsyncMock()

    await call(event_body(), controller)

    controller.handle_event.assert_awaited_once()


async def test_controller_failure_propagates_so_zoom_retries() -> None:
    controller = AsyncMock()
    controller.handle_event.side_effect = RuntimeError("db down")

    with pytest.raises(RuntimeError):
        await call(event_body(), controller)
