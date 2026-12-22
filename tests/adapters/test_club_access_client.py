from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.adapters.club_access_client import ClubAccessClient
from app.interfaces.club_access import ClubAccessError
from tests.factories import make_settings


UUID = "11111111-2222-3333-4444-555555555555"
VERSION = "a" * 32


def _item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "booking_user_uuid": UUID,
        "unpaid_from": "2027-01-14T21:00:00Z",
        "grace_until": "2027-01-16T21:00:00Z",
        "freeze": {"starts_at": "2027-02-01T00:00:00Z", "ends_at": "2027-02-10T00:00:00Z"},
        "state_version": VERSION,
    }
    item.update(overrides)
    return item


def _client(handler: Any, **settings: Any) -> ClubAccessClient:
    defaults: dict[str, Any] = {"club_access_url": "https://club.test", "club_access_token": "club-secret"}
    defaults.update(settings)
    return ClubAccessClient(
        settings=make_settings(**defaults),
        transport=httpx.MockTransport(handler),
    )


async def test_snapshot_parses_items_and_nulls() -> None:
    body = {
        "generated_at": "2027-01-10T10:00:00Z",
        "items": [
            _item(),
            _item(
                booking_user_uuid="99999999-2222-3333-4444-555555555555",
                unpaid_from=None,
                grace_until=None,
                freeze=None,
                state_version="b" * 32,
            ),
        ],
    }
    client = _client(lambda _request: httpx.Response(200, json=body))

    snapshot = await client.snapshot()

    assert snapshot.generated_at == datetime(2027, 1, 10, 10, 0, tzinfo=UTC)
    first, second = snapshot.items
    assert first.booking_user_uuid == UUID
    assert first.unpaid_from == datetime(2027, 1, 14, 21, 0, tzinfo=UTC)
    assert first.grace_until == datetime(2027, 1, 16, 21, 0, tzinfo=UTC)
    assert first.freeze_starts_at == datetime(2027, 2, 1, tzinfo=UTC)
    assert first.freeze_ends_at == datetime(2027, 2, 10, tzinfo=UTC)
    assert first.state_version == VERSION
    assert second.unpaid_from is None
    assert second.grace_until is None
    assert second.freeze_starts_at is None
    assert second.freeze_ends_at is None


async def test_datetimes_with_z_suffix_are_parsed_as_aware_utc() -> None:
    body = {"generated_at": "2027-01-10T10:00:00Z", "items": [_item()]}
    client = _client(lambda _request: httpx.Response(200, json=body))

    snapshot = await client.snapshot()

    assert snapshot.generated_at == datetime(2027, 1, 10, 10, 0, tzinfo=UTC)
    assert snapshot.generated_at.tzinfo is UTC
    assert snapshot.items[0].unpaid_from == datetime(2027, 1, 14, 21, 0, tzinfo=UTC)
    assert snapshot.items[0].unpaid_from.tzinfo is UTC


async def test_naive_datetime_raises_club_access_error() -> None:
    body = {"generated_at": "2027-01-10T10:00:00Z", "items": [_item(unpaid_from="2027-01-14T21:00:00")]}
    client = _client(lambda _request: httpx.Response(200, json=body))

    with pytest.raises(ClubAccessError):
        await client.snapshot()


async def test_check_returns_none_only_on_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/booking-access/{UUID}"
        return httpx.Response(404, json={"detail": "booking_link_not_found"})

    assert await _client(handler).check(booking_user_uuid=UUID) is None

    ok = _client(lambda _request: httpx.Response(200, json={"generated_at": "2027-01-10T10:00:00Z", "item": _item()}))
    item = await ok.check(booking_user_uuid=UUID)
    assert item is not None
    assert item.state_version == VERSION

    with pytest.raises(ClubAccessError):
        await _client(lambda _request: httpx.Response(500)).check(booking_user_uuid=UUID)


def _timeout(request: httpx.Request) -> httpx.Response:
    msg = "timed out"
    raise httpx.ReadTimeout(msg, request=request)


@pytest.mark.parametrize(
    "handler",
    [
        lambda _request: httpx.Response(500),
        _timeout,
        lambda _request: httpx.Response(200, content=b"not json"),
    ],
    ids=["500", "timeout", "bad_json"],
)
async def test_500_timeout_and_bad_json_raise_club_access_error(handler: Any) -> None:
    client = _client(handler)

    with pytest.raises(ClubAccessError):
        await client.snapshot()
    with pytest.raises(ClubAccessError):
        await client.check(booking_user_uuid=UUID)


async def test_item_without_state_version_raises() -> None:
    item = _item()
    del item["state_version"]
    body = {"generated_at": "2027-01-10T10:00:00Z", "items": [item]}
    client = _client(lambda _request: httpx.Response(200, json=body))

    with pytest.raises(ClubAccessError):
        await client.snapshot()


async def test_bearer_token_is_sent() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"generated_at": "2027-01-10T10:00:00Z", "items": []})

    await _client(handler, club_access_url="https://club.test/").snapshot()

    assert seen[0].headers["Authorization"] == "Bearer club-secret"
    assert str(seen[0].url) == "https://club.test/v1/booking-access"


@pytest.mark.parametrize(
    "overrides",
    [{"club_access_url": ""}, {"club_access_token": None}],
    ids=["no_url", "no_token"],
)
async def test_unconfigured_client_raises_without_a_request(overrides: dict[str, Any]) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    client = _client(handler, **overrides)

    with pytest.raises(ClubAccessError):
        await client.snapshot()
    with pytest.raises(ClubAccessError):
        await client.check(booking_user_uuid=UUID)
    assert calls == []


@pytest.mark.parametrize("status", [401, 403])
async def test_401_raises_club_access_error(status: int) -> None:
    client = _client(lambda _request: httpx.Response(status, json={"detail": "nope"}))

    with pytest.raises(ClubAccessError):
        await client.snapshot()
    with pytest.raises(ClubAccessError):
        await client.check(booking_user_uuid=UUID)


def _snapshot_client(**item_overrides: Any) -> ClubAccessClient:
    body = {"generated_at": "2027-01-10T10:00:00Z", "items": [_item(**item_overrides)]}
    return _client(lambda _request: httpx.Response(200, json=body))


def _check_client(body: Any, status: int = 200) -> ClubAccessClient:
    return _client(lambda _request: httpx.Response(status, json=body))


@pytest.mark.parametrize(
    "freeze",
    [
        {},
        [],
        0,
        False,
        "",
        {"starts_at": "2027-02-01T00:00:00Z", "ends_at": None},
        {"starts_at": None, "ends_at": "2027-02-10T00:00:00Z"},
        {"starts_at": None, "ends_at": None},
        {"starts_at": "2027-02-01T00:00:00Z"},
        {"starts_at": "2027-02-01T00:00:00Z", "ends_at": "2027-02-10T00:00:00"},
    ],
    ids=[
        "empty_dict",
        "empty_list",
        "zero",
        "false",
        "empty_str",
        "end_null",
        "start_null",
        "both_null",
        "no_end",
        "naive_end",
    ],
)
async def test_malformed_freeze_raises(freeze: Any) -> None:
    with pytest.raises(ClubAccessError):
        await _snapshot_client(freeze=freeze).snapshot()


@pytest.mark.parametrize("value", [None, 5, "", "not-a-uuid"], ids=["null", "int", "empty", "not_uuid"])
async def test_malformed_booking_user_uuid_raises(value: Any) -> None:
    with pytest.raises(ClubAccessError):
        await _snapshot_client(booking_user_uuid=value).snapshot()


@pytest.mark.parametrize("items", [{}, "", "abc", None, [1], [None], ["x"]], ids=str)
async def test_malformed_items_raise(items: Any) -> None:
    client = _check_client({"generated_at": "2027-01-10T10:00:00Z", "items": items})

    with pytest.raises(ClubAccessError):
        await client.snapshot()


@pytest.mark.parametrize("body", [[], "text", 5, None], ids=str)
async def test_non_object_body_raises(body: Any) -> None:
    with pytest.raises(ClubAccessError):
        await _check_client(body).snapshot()
    with pytest.raises(ClubAccessError):
        await _check_client(body).check(booking_user_uuid=UUID)


async def test_200_without_item_raises() -> None:
    with pytest.raises(ClubAccessError):
        await _check_client({"generated_at": "2027-01-10T10:00:00Z"}).check(booking_user_uuid=UUID)


async def test_check_answer_about_another_user_raises() -> None:
    other = _item(booking_user_uuid="99999999-2222-3333-4444-555555555555")
    client = _check_client({"generated_at": "2027-01-10T10:00:00Z", "item": other})

    with pytest.raises(ClubAccessError):
        await client.check(booking_user_uuid=UUID)


async def test_check_compares_canonical_uuid_forms() -> None:
    client = _check_client({"generated_at": "2027-01-10T10:00:00Z", "item": _item(booking_user_uuid=UUID.upper())})

    item = await client.check(booking_user_uuid=UUID)

    assert item is not None
    assert item.booking_user_uuid == UUID


async def test_check_validates_generated_at() -> None:
    client = _check_client({"generated_at": "2027-01-10T10:00:00", "item": _item()})

    with pytest.raises(ClubAccessError):
        await client.check(booking_user_uuid=UUID)


async def test_check_with_invalid_requested_uuid_raises_without_a_request() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    with pytest.raises(ClubAccessError):
        await _client(handler).check(booking_user_uuid="../etc")
    assert calls == []


@pytest.mark.parametrize("field", ["unpaid_from", "grace_until"])
async def test_naive_optional_datetime_raises(field: str) -> None:
    with pytest.raises(ClubAccessError):
        await _snapshot_client(**{field: "2027-01-14T21:00:00"}).snapshot()


async def test_naive_generated_at_raises() -> None:
    client = _check_client({"generated_at": "2027-01-10T10:00:00", "items": []})

    with pytest.raises(ClubAccessError):
        await client.snapshot()


async def test_offset_datetimes_are_converted_to_utc() -> None:
    client = _snapshot_client(unpaid_from="2027-01-15T00:00:00+03:00")

    item = (await client.snapshot()).items[0]

    assert item.unpaid_from == datetime(2027, 1, 14, 21, 0, tzinfo=UTC)
    assert item.unpaid_from.tzinfo is UTC


async def test_404_on_snapshot_raises() -> None:
    with pytest.raises(ClubAccessError):
        await _check_client({"detail": "booking_link_not_found"}, status=404).snapshot()


@pytest.mark.parametrize(
    "body",
    [{"detail": "Not Found"}, {}, {"detail": None}, ["booking_link_not_found"]],
    ids=str,
)
async def test_check_404_with_another_body_raises(body: Any) -> None:
    with pytest.raises(ClubAccessError):
        await _check_client(body, status=404).check(booking_user_uuid=UUID)


async def test_check_404_with_non_json_body_raises() -> None:
    client = _client(lambda _request: httpx.Response(404, content=b"<html>proxy</html>"))

    with pytest.raises(ClubAccessError):
        await client.check(booking_user_uuid=UUID)


async def test_check_404_with_booking_link_not_found_returns_none() -> None:
    assert await _check_client({"detail": "booking_link_not_found"}, status=404).check(booking_user_uuid=UUID) is None


@pytest.mark.parametrize("value", [None, "", 5], ids=str)
async def test_malformed_state_version_raises(value: Any) -> None:
    with pytest.raises(ClubAccessError):
        await _snapshot_client(state_version=value).snapshot()


async def test_duplicate_uuids_raise() -> None:
    body = {"generated_at": "2027-01-10T10:00:00Z", "items": [_item(), _item(state_version="c" * 32)]}
    client = _client(lambda _request: httpx.Response(200, json=body))

    with pytest.raises(ClubAccessError):
        await client.snapshot()


async def test_malformed_base_url_raises_club_access_error() -> None:
    client = _client(lambda _request: httpx.Response(200), club_access_url="http://[bad")

    with pytest.raises(ClubAccessError):
        await client.snapshot()


async def test_whitespace_only_token_raises_without_a_request() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    with pytest.raises(ClubAccessError):
        await _client(handler, club_access_token="   ").snapshot()  # noqa: S106
    assert calls == []


async def test_check_returns_the_time_the_club_made_the_answer() -> None:
    client = _check_client({"generated_at": "2001-01-01T00:00:00Z", "item": _item()})

    item = await client.check(booking_user_uuid=UUID)

    assert item is not None
    assert item.generated_at == datetime(2001, 1, 1, tzinfo=UTC)
