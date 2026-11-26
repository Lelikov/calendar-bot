import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import niquests
import pytest

from app.adapters.zoom import ZoomAdapter
from app.clients.zoom_client import (
    ZoomAuthenticationError,
    ZoomClient,
    ZoomError,
    ZoomMeetingInProgressError,
    ZoomNotFoundError,
    ZoomRateLimitError,
    fetch_access_token,
)
from app.controllers.zoom_webhook import ZoomWebhookController
from app.dtos import ZoomMeetingDTO, ZoomMeetingStatus, ZoomRegistrantDTO
from app.schemas import ZoomWebhookEvent
from tests.factories import make_booking, make_settings, make_user


START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
EXPECTED_SETTINGS = {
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


class FakeResponse:
    def __init__(self, status_code: int = 200, body: Any = None) -> None:
        self.status_code = status_code
        self._body = body
        self.content = b"" if body is None else b"{}"
        self.text = str(body)

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def json(self) -> Any:
        return self._body or {}


class FakeSession:
    def __init__(self, responses: list[FakeResponse] | None = None) -> None:
        self.responses = responses or []
        self.calls: list[dict[str, Any]] = []
        self.token_requests = 0
        self.token_calls: list[dict[str, Any]] = []
        self.token_response: FakeResponse | None = None
        self.expires_in = 3600
        self.request_error: Exception | None = None
        self.token_error: Exception | None = None

    async def request(self, *, method: str, url: str, json: Any = None, headers: Any = None, **_: Any) -> FakeResponse:
        self.calls.append({"method": method, "url": url, "json": json, "headers": headers})
        if self.request_error is not None:
            raise self.request_error
        return self.responses.pop(0) if self.responses else FakeResponse(200, {})

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.token_calls.append({"url": url, **kwargs})
        self.token_requests += 1
        if self.token_error is not None:
            raise self.token_error
        if self.token_response is not None:
            return self.token_response
        return FakeResponse(200, {"access_token": f"token-{self.token_requests}", "expires_in": self.expires_in})

    async def close(self) -> None:
        return None


def make_adapter(session: FakeSession, clock: list[float] | None = None) -> ZoomAdapter:
    now = clock if clock is not None else [0.0]
    return ZoomAdapter(make_settings(), session_factory=lambda: session, clock=lambda: now[0])  # type: ignore[arg-type]


async def test_create_meeting_sends_spec_settings() -> None:
    session = FakeSession([FakeResponse(201, {"id": 123456, "join_url": "x"})])

    meeting_id = await make_adapter(session).create_meeting(
        host_user_id="host-1",
        topic="Консультация",
        start_time=START,
    )

    call = session.calls[0]
    assert call["url"].endswith("/users/host-1/meetings")
    assert call["headers"]["Authorization"] == "Bearer token-1"
    assert call["json"]["duration"] == 54
    assert call["json"]["start_time"] == "2026-01-01T12:00:00Z"
    assert call["json"]["settings"] == EXPECTED_SETTINGS
    assert call["json"]["settings"]["registrants_confirmation_email"] is False
    assert meeting_id == 123456


def registrant_response(registrant_id: str = "reg-1", join_url: str = "https://zoom.test/j/1") -> dict[str, Any]:
    # The shape of POST /meetings/{id}/registrants: "id" is the meeting, "registrant_id" the registration.
    return {
        "id": 86287042350,
        "registrant_id": registrant_id,
        "join_url": join_url,
        "start_time": "2026-01-01T12:00:00Z",
        "topic": "Consultation",
    }


async def test_add_registrant_splits_name() -> None:
    session = FakeSession([FakeResponse(201, registrant_response())])

    result = await make_adapter(session).add_registrant(zoom_meeting_id=1, email="a@b.test", name="Анна Мария Петрова")

    assert session.calls[0]["json"] == {"email": "a@b.test", "first_name": "Анна", "last_name": "Мария Петрова"}
    assert result == ZoomRegistrantDTO(registrant_id="reg-1", join_url="https://zoom.test/j/1", email="a@b.test")


async def test_add_registrant_reads_registrant_id_not_meeting_id() -> None:
    session = FakeSession([FakeResponse(201, registrant_response("real-registrant-id"))])

    result = await make_adapter(session).add_registrant(zoom_meeting_id=86287042350, email="a@b.test", name="A B")

    assert result.registrant_id == "real-registrant-id"


async def test_registrant_id_from_registration_identifies_client_and_is_cancelled() -> None:
    session = FakeSession(
        [
            FakeResponse(201, registrant_response("organizer-registrant", "https://zoom.test/o")),
            FakeResponse(201, registrant_response("client-registrant", "https://zoom.test/c")),
            FakeResponse(204),
        ],
    )
    adapter = make_adapter(session)
    organizer = await adapter.add_registrant(zoom_meeting_id=86287042350, email="o@b.test", name="Org")
    client = await adapter.add_registrant(zoom_meeting_id=86287042350, email="c@b.test", name="Client")
    meeting = ZoomMeetingDTO(
        id=1,
        booking_uid="booking-uid",
        host_user_id="host-1",
        window_start=START,
        window_end=START,
        status=ZoomMeetingStatus.SCHEDULED,
        zoom_meeting_id=86287042350,
        organizer=organizer,
        client=client,
    )
    zoom_db = AsyncMock()
    zoom_db.get_by_zoom_meeting_id.return_value = meeting
    event_db = AsyncMock()
    booking_db = AsyncMock()
    booking_db.get_booking.return_value = make_booking(user=make_user(), metadata={})
    notifications = AsyncMock()
    state = AsyncMock()
    state.was_notified.return_value = False
    webhook = ZoomWebhookController(
        zoom_db=zoom_db,
        zoom_event_db=event_db,
        booking_db=booking_db,
        notification_controller=notifications,
        notification_state_controller=state,
        meeting_log=AsyncMock(),
    )
    # A participant joining by the registration link: Zoom sends the registrant id, not always an email.
    raw: dict[str, Any] = {
        "event": "meeting.participant_joined",
        "event_ts": 1767268800000,
        "payload": {
            "object": {
                "id": 86287042350,
                "uuid": "uuid-1",
                "participant": {"registrant_id": "client-registrant", "participant_uuid": "p1"},
            },
        },
    }

    await webhook.handle_event(ZoomWebhookEvent.model_validate(raw).to_dto(raw))
    await adapter.cancel_registrant(
        zoom_meeting_id=86287042350,
        registrant_id=organizer.registrant_id,
        email=organizer.email,
    )

    assert event_db.save_event.await_args.kwargs["role"] == "client"
    notifications.notify_organizer_telegram.assert_awaited_once()
    assert session.calls[-1]["json"] == {
        "action": "cancel",
        "registrants": [{"id": "organizer-registrant", "email": "o@b.test"}],
    }


async def test_add_registrant_single_word_name() -> None:
    session = FakeSession([FakeResponse(201, registrant_response(join_url="u"))])

    await make_adapter(session).add_registrant(zoom_meeting_id=1, email="a@b.test", name="  Анна ")

    assert session.calls[0]["json"]["first_name"] == "Анна"
    assert session.calls[0]["json"]["last_name"] == "."


async def test_delete_meeting_404_raises_not_found() -> None:
    session = FakeSession([FakeResponse(404, {"code": 3001, "message": "Meeting does not exist: 1"})])

    with pytest.raises(ZoomNotFoundError, match="3001"):
        await make_adapter(session).delete_meeting(zoom_meeting_id=1)


async def test_delete_meeting_in_progress_raises_in_progress() -> None:
    body = {"code": 3002, "message": "Sorry, you cannot delete this meeting since it's in progress."}
    session = FakeSession([FakeResponse(400, body)])

    with pytest.raises(ZoomMeetingInProgressError, match="3002"):
        await make_adapter(session).delete_meeting(zoom_meeting_id=1)


async def test_empty_body_response_is_ok() -> None:
    session = FakeSession([FakeResponse(204)])

    await make_adapter(session).end_meeting(zoom_meeting_id=1)

    assert session.calls[0]["json"] == {"action": "end"}


async def test_adapter_reuses_token_until_expiry() -> None:
    session = FakeSession()
    clock = [0.0]
    adapter = make_adapter(session, clock)

    await adapter.end_meeting(zoom_meeting_id=1)
    await adapter.end_meeting(zoom_meeting_id=1)
    assert session.token_requests == 1

    clock[0] = 3600 - 4 * 60
    await adapter.end_meeting(zoom_meeting_id=1)
    assert session.token_requests == 2


def test_client_exposes_bearer_header() -> None:
    assert ZoomClient(api_url="https://z.test", api_key="k")._get_headers()["Authorization"] == "Bearer k"  # noqa: SLF001


async def test_auth_error_drops_cached_token() -> None:
    session = FakeSession([FakeResponse(401, {"code": 124, "message": "Invalid access token"})])
    adapter = make_adapter(session)

    with pytest.raises(ZoomAuthenticationError):
        await adapter.end_meeting(zoom_meeting_id=1)
    await adapter.end_meeting(zoom_meeting_id=1)

    assert session.token_requests == 2
    assert session.calls[1]["headers"]["Authorization"] == "Bearer token-2"


async def test_rate_limit_maps_to_rate_limit_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    session = FakeSession([FakeResponse(429, {"code": 429, "message": "Too many"}) for _ in range(5)])

    with pytest.raises(ZoomRateLimitError):
        await make_adapter(session).end_meeting(zoom_meeting_id=1)

    assert len(session.calls) > 1


@pytest.mark.parametrize("status", [400, 500])
async def test_other_errors_include_zoom_code_and_message(status: int) -> None:
    session = FakeSession([FakeResponse(status, {"code": 300, "message": "Bad thing happened"})])

    with pytest.raises(ZoomError, match="300") as exc_info:
        await make_adapter(session).end_meeting(zoom_meeting_id=1)

    assert "Bad thing happened" in str(exc_info.value)
    assert not isinstance(exc_info.value, ZoomNotFoundError | ZoomRateLimitError | ZoomAuthenticationError)


async def test_cancel_registrant_request() -> None:
    session = FakeSession([FakeResponse(204)])

    await make_adapter(session).cancel_registrant(zoom_meeting_id=7, registrant_id="reg-1", email="a@b.test")

    call = session.calls[0]
    assert call["method"] == "PUT"
    assert call["url"].endswith("/meetings/7/registrants/status")
    assert call["json"] == {"action": "cancel", "registrants": [{"id": "reg-1", "email": "a@b.test"}]}


async def test_update_meeting_time_request() -> None:
    session = FakeSession([FakeResponse(204)])

    await make_adapter(session).update_meeting_time(zoom_meeting_id=7, start_time=START)

    call = session.calls[0]
    assert call["method"] == "PATCH"
    assert call["url"].endswith("/meetings/7")
    assert call["json"] == {"start_time": "2026-01-01T12:00:00Z"}


async def test_fetch_access_token_sends_form_and_basic_auth() -> None:
    session = FakeSession()

    token, expires_in = await fetch_access_token(
        session=session,  # type: ignore[arg-type]
        oauth_url="https://oauth.test/token",
        account_id="acc",
        client_id="cid",
        client_secret="sec",  # noqa: S106
    )

    call = session.token_calls[0]
    assert (token, expires_in) == ("token-1", 3600)
    assert call["url"] == "https://oauth.test/token"
    assert call["data"] == {"grant_type": "account_credentials", "account_id": "acc"}
    assert call["auth"] == ("cid", "sec")


async def test_fetch_access_token_non_200_raises_auth_error() -> None:
    session = FakeSession()
    session.token_response = FakeResponse(400, {"code": 4700, "message": "Invalid client"})

    with pytest.raises(ZoomAuthenticationError, match="Invalid client"):
        await fetch_access_token(
            session=session,  # type: ignore[arg-type]
            oauth_url="https://oauth.test/token",
            account_id="acc",
            client_id="cid",
            client_secret="bad",  # noqa: S106
        )


@pytest.fixture
def no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)


@pytest.mark.usefixtures("no_retry_sleep")
async def test_network_error_becomes_zoom_error() -> None:
    session = FakeSession()
    session.request_error = niquests.exceptions.ConnectionError("connection reset")

    with pytest.raises(ZoomError, match="connection reset") as exc_info:
        await make_adapter(session).delete_meeting(zoom_meeting_id=1)

    assert isinstance(exc_info.value.__cause__, niquests.exceptions.ConnectionError)
    assert len(session.calls) > 1


async def test_token_network_error_becomes_zoom_error() -> None:
    session = FakeSession()
    session.token_error = niquests.exceptions.ConnectionError("dns failure")

    with pytest.raises(ZoomError, match="dns failure") as exc_info:
        await make_adapter(session).end_meeting(zoom_meeting_id=1)

    assert isinstance(exc_info.value.__cause__, niquests.exceptions.ConnectionError)
    assert session.calls == []


@pytest.mark.parametrize("body", [["unexpected", "list"], "plain string"])
async def test_non_dict_error_body_still_raises_zoom_error(body: object) -> None:
    session = FakeSession([FakeResponse(502, body)])

    with pytest.raises(ZoomError, match="HTTP 502"):
        await make_adapter(session).end_meeting(zoom_meeting_id=1)


async def test_token_non_dict_error_body_raises_auth_error() -> None:
    session = FakeSession()
    session.token_response = FakeResponse(502, ["bad gateway"])

    with pytest.raises(ZoomAuthenticationError, match="HTTP 502"):
        await make_adapter(session).end_meeting(zoom_meeting_id=1)
