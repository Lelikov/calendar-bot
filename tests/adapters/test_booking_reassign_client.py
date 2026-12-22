import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

import app.adapters.booking_reassign_client as module
from app.adapters.booking_reassign_client import BookingReassignClient
from app.dtos import ReassignOutcomeDTO
from app.interfaces.club_access import BookingReassignError
from tests.factories import make_settings


START = datetime(2027, 2, 1, 12, tzinfo=UTC)
KEY = "booking-1:0123456789abcdef"


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "outcome": "refused",
        "reason": "no_candidate",
        "fromUserUuid": None,
        "toUserUuid": None,
        "assignmentVersion": None,
    }
    body.update(overrides)
    return body


def _client(handler: Any, **settings: Any) -> BookingReassignClient:
    defaults: dict[str, Any] = {"booking_service_url": "https://booking.test", "booking_service_token": "svc-secret"}
    defaults.update(settings)
    return BookingReassignClient(settings=make_settings(**defaults), transport=httpx.MockTransport(handler))


def _answer(body: Any, status: int = 200) -> Any:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    return handler


async def _reassign(client: BookingReassignClient, **overrides: Any) -> ReassignOutcomeDTO:
    arguments: dict[str, Any] = {
        "booking_uid": "booking-1",
        "expected_host_uuid": "host-1",
        "expected_start": START,
        "expected_version": 7,
        "attempt_key": KEY,
    }
    arguments.update(overrides)
    return await client.reassign(**arguments)


async def test_reassign_sends_the_contract_request() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_body(outcome="in_progress", reason=None))

    outcome = await _reassign(
        _client(handler),
        expected_start=datetime(2027, 2, 1, 15, tzinfo=timezone(timedelta(hours=3))),
    )

    request = seen[0]
    assert (request.method, str(request.url)) == ("POST", "https://booking.test/api/club-access/reassign")
    assert request.headers["authorization"] == "Bearer svc-secret"
    assert json.loads(request.content) == {
        "bookingUid": "booking-1",
        "expectedHostUuid": "host-1",
        "expectedStartTime": "2027-02-01T12:00:00+00:00",
        "expectedAssignmentVersion": 7,
        "attemptKey": KEY,
    }
    assert outcome == ReassignOutcomeDTO(outcome="in_progress")
    assert outcome.final is False


async def test_base_url_trailing_slash_is_ignored() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=_body(outcome="cancelled", reason=None))

    await _client(handler, booking_service_url=" https://booking.test/ ").cancel(attempt_key=KEY)

    assert seen == ["https://booking.test/api/club-access/reassign/booking-1%3A0123456789abcdef/cancel"]


async def test_reassigned_parses_every_field() -> None:
    body = _body(outcome="reassigned", reason=None, fromUserUuid="host-1", toUserUuid="host-2", assignmentVersion=8)

    outcome = await _reassign(_client(_answer(body)))

    assert outcome == ReassignOutcomeDTO(
        outcome="reassigned",
        reason=None,
        from_user_uuid="host-1",
        to_user_uuid="host-2",
        assignment_version=8,
    )
    assert outcome.final is True


@pytest.mark.parametrize("reason", ["no_candidate", "booking_changed", "too_late", "not_permitted", "commercial", None])
async def test_refused_accepts_every_reason_and_null(reason: str | None) -> None:
    outcome = await _reassign(_client(_answer(_body(outcome="refused", reason=reason))))

    assert (outcome.outcome, outcome.reason, outcome.final) == ("refused", reason, True)


@pytest.mark.parametrize(
    ("name", "final"),
    [("reassigned", True), ("refused", True), ("cancelled", True), ("in_progress", False), ("unknown", False)],
)
async def test_result_parses_each_outcome(name: str, final: bool) -> None:
    seen: list[httpx.Request] = []
    extra = {"toUserUuid": "host-2", "assignmentVersion": 3} if name == "reassigned" else {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_body(outcome=name, reason=None, **extra))

    outcome = await _client(handler).result(attempt_key=KEY)

    assert (seen[0].method, seen[0].url.raw_path.decode()) == (
        "GET",
        "/api/club-access/reassign/booking-1%3A0123456789abcdef",
    )
    assert seen[0].headers["authorization"] == "Bearer svc-secret"
    assert (outcome.outcome, outcome.final) == (name, final)


async def test_cancel_posts_to_the_cancel_path() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_body(outcome="cancelled", reason=None))

    outcome = await _client(handler).cancel(attempt_key=KEY)

    assert (seen[0].method, seen[0].url.raw_path.decode()) == (
        "POST",
        "/api/club-access/reassign/booking-1%3A0123456789abcdef/cancel",
    )
    assert outcome.outcome == "cancelled"


async def test_cancel_may_report_a_transfer_that_already_happened() -> None:
    body = _body(outcome="reassigned", reason=None, toUserUuid="host-2", assignmentVersion=3)

    outcome = await _client(_answer(body)).cancel(attempt_key=KEY)

    assert outcome.outcome == "reassigned"


@pytest.mark.parametrize("outcome", ["unknown", "in_progress"])
async def test_cancel_without_a_real_outcome_is_an_error(outcome: str) -> None:
    with pytest.raises(BookingReassignError):
        await _client(_answer(_body(outcome=outcome, reason=None))).cancel(attempt_key=KEY)


async def test_reassign_answered_unknown_is_an_error() -> None:
    with pytest.raises(BookingReassignError):
        await _reassign(_client(_answer(_body(outcome="unknown", reason=None))))


@pytest.mark.parametrize(
    "body",
    [
        _body(outcome="bogus"),
        _body(outcome=None),
        _body(outcome=1),
        {"reason": None},
        _body(reason="other"),
        _body(reason=5),
        _body(outcome="reassigned", reason=None, assignmentVersion=3),
        _body(outcome="reassigned", reason=None, toUserUuid="", assignmentVersion=3),
        _body(outcome="reassigned", reason=None, toUserUuid=5, assignmentVersion=3),
        _body(outcome="reassigned", reason=None, toUserUuid="host-2"),
        _body(outcome="reassigned", reason=None, toUserUuid="host-2", assignmentVersion=True),
        _body(outcome="reassigned", reason=None, toUserUuid="host-2", assignmentVersion="3"),
        _body(outcome="reassigned", reason=None, toUserUuid="host-2", assignmentVersion=3.0),
        _body(fromUserUuid=5),
        _body(toUserUuid=["x"]),
        _body(assignmentVersion=False),
        _body(assignmentVersion="1"),
        [],
        "text",
        None,
    ],
)
async def test_malformed_answers_never_become_a_dto(body: Any) -> None:
    with pytest.raises(BookingReassignError):
        await _reassign(_client(_answer(body)))


async def test_missing_optional_fields_are_tolerated() -> None:
    outcome = await _reassign(_client(_answer({"outcome": "refused"})))

    assert outcome == ReassignOutcomeDTO(outcome="refused")


async def test_non_json_body_is_an_error_with_cause() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>")

    with pytest.raises(BookingReassignError) as caught:
        await _reassign(_client(handler))

    assert isinstance(caught.value.__cause__, ValueError)


@pytest.mark.parametrize("status", [201, 204, 400, 401, 404, 409, 500, 503])
async def test_non_200_is_an_error(status: int) -> None:
    with pytest.raises(BookingReassignError):
        await _reassign(_client(_answer(_body(), status)))


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("boom"), httpx.ReadTimeout("slow"), httpx.InvalidURL("bad")],
)
async def test_transport_failure_is_an_error_with_cause(error: Exception) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise error

    for call in (
        lambda client: _reassign(client),
        lambda client: client.result(attempt_key=KEY),
        lambda client: client.cancel(attempt_key=KEY),
    ):
        with pytest.raises(BookingReassignError) as caught:
            await call(_client(handler))
        assert caught.value.__cause__ is error


@pytest.mark.parametrize(
    "settings",
    [
        {"booking_service_url": ""},
        {"booking_service_url": "   "},
        {"booking_service_token": None},
        {"booking_service_token": "   "},
        {"booking_service_token": "tokén-secret"},
    ],
)
async def test_unconfigured_fails_without_a_request(settings: dict[str, Any]) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_body())

    client = _client(handler, **settings)
    with pytest.raises(BookingReassignError):
        await _reassign(client)
    with pytest.raises(BookingReassignError):
        await client.result(attempt_key=KEY)
    with pytest.raises(BookingReassignError):
        await client.cancel(attempt_key=KEY)

    assert calls == []


@pytest.mark.parametrize("key", ["", "a" * 201, "a/b", "booking-1:/x", ".", ".."])
async def test_bad_attempt_key_fails_without_a_request(key: str) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_body())

    client = _client(handler)
    with pytest.raises(BookingReassignError):
        await _reassign(client, attempt_key=key)
    with pytest.raises(BookingReassignError):
        await client.result(attempt_key=key)
    with pytest.raises(BookingReassignError):
        await client.cancel(attempt_key=key)

    assert calls == []


async def test_attempt_key_of_200_characters_is_accepted_and_percent_encoded() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json=_body())

    await _client(handler).result(attempt_key="a:b ?#" + "c" * 194)

    assert seen == ["/api/club-access/reassign/a%3Ab%20%3F%23" + "c" * 194]


async def test_naive_expected_start_is_a_value_error() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_body())

    with pytest.raises(ValueError, match="aware"):
        await _reassign(_client(handler), expected_start=datetime(2027, 2, 1, 12))  # noqa: DTZ001

    assert calls == []


async def test_no_retries() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, json={"detail": "internal"})

    with pytest.raises(BookingReassignError):
        await _reassign(_client(handler))

    assert len(calls) == 1


async def test_secrets_and_bodies_are_not_logged(capsys: pytest.CaptureFixture[str]) -> None:
    body = _body(outcome="reassigned", reason=None, toUserUuid="", assignmentVersion=3, note="body-secret-text")

    with pytest.raises(BookingReassignError):
        await _reassign(_client(_answer(body)))
    with pytest.raises(BookingReassignError):
        await _reassign(_client(_answer({"detail": "body-secret-text"}, 500)))

    output = capsys.readouterr()
    assert "svc-secret" not in output.out + output.err
    assert "body-secret-text" not in output.out + output.err


async def test_non_ascii_token_is_unconfigured_and_not_logged(capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_body())

    with pytest.raises(BookingReassignError) as caught:
        await _reassign(_client(handler, booking_service_token="tokén-secret"))  # noqa: S106

    assert calls == []
    output = capsys.readouterr()
    assert "tokén-secret" not in str(caught.value) + output.out + output.err


async def test_dto_invariant_violation_never_leaks_as_a_bare_value_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(**_: Any) -> ReassignOutcomeDTO:
        raise ValueError("invariant")

    monkeypatch.setattr(module, "ReassignOutcomeDTO", broken)

    with pytest.raises(BookingReassignError) as caught:
        await _reassign(_client(_answer(_body())))

    assert isinstance(caught.value.__cause__, ValueError)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"outcome": "bogus"},
        {"outcome": "refused", "reason": "other"},
        {"outcome": "reassigned"},
        {"outcome": "reassigned", "to_user_uuid": "", "assignment_version": 1},
        {"outcome": "reassigned", "to_user_uuid": "h", "assignment_version": True},
        {"outcome": "reassigned", "to_user_uuid": "h"},
    ],
)
def test_dto_rejects_impossible_answers(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="reassign"):
        ReassignOutcomeDTO(**kwargs)


async def test_failures_of_reassign_name_the_booking_but_not_the_token(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(BookingReassignError) as caught:
        await _reassign(_client(_answer({"detail": "x"}, 500)))

    assert "booking-1" in str(caught.value)
    output = capsys.readouterr()
    assert "booking-1" in output.out + output.err
    assert "svc-secret" not in output.out + output.err


async def test_the_client_uses_the_fork_timeout_and_not_the_club_one(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    real = httpx.AsyncClient

    class Spy(real):  # type: ignore[misc, valid-type]
        def __init__(self, **kwargs: Any) -> None:
            seen.append(kwargs["timeout"])
            super().__init__(**kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", Spy)
    client = _client(_answer(_body()), booking_service_timeout_seconds=45, club_access_timeout_seconds=2)

    await _reassign(client)

    assert seen == [45]


def _moved(**overrides: Any) -> dict[str, Any]:
    return _body(outcome="reassigned", reason=None, toUserUuid="host-2", assignmentVersion=3, **overrides)


async def test_complete_posts_to_the_complete_path_and_reads_the_completion() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_moved(completion="pending"))

    outcome = await _client(handler).complete(attempt_key=KEY)

    assert (seen[0].method, seen[0].url.raw_path.decode()) == (
        "POST",
        "/api/club-access/reassign/booking-1%3A0123456789abcdef/complete",
    )
    assert seen[0].headers["authorization"] == "Bearer svc-secret"
    assert (outcome.outcome, outcome.completion) == ("reassigned", "pending")


@pytest.mark.parametrize("completion", ["pending", "done", "superseded", "failed", None])
async def test_every_command_answer_carries_the_completion(completion: str | None) -> None:
    client = _client(_answer(_moved(completion=completion)))

    assert (await client.result(attempt_key=KEY)).completion == completion
    assert (await client.cancel(attempt_key=KEY)).completion == completion
    assert (await _reassign(client)).completion == completion


async def test_an_answer_without_the_completion_field_is_an_older_booking_system() -> None:
    outcome = await _client(_answer(_moved())).complete(attempt_key=KEY)

    assert outcome.completion is None


@pytest.mark.parametrize("completion", ["finished", 3, True])
async def test_an_unknown_completion_is_a_malformed_answer(completion: object) -> None:
    with pytest.raises(BookingReassignError):
        await _client(_answer(_moved(completion=completion))).complete(attempt_key=KEY)


@pytest.mark.parametrize("outcome", ["unknown", "in_progress"])
async def test_complete_without_a_final_outcome_is_an_error(outcome: str) -> None:
    with pytest.raises(BookingReassignError):
        await _client(_answer(_body(outcome=outcome, reason=None))).complete(attempt_key=KEY)
