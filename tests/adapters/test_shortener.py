from collections.abc import Callable

import httpx
import pytest

from app.adapters.shortener import UrlShortenerAdapter
from app.interfaces.url_shortener import UrlShortenerError
from tests.factories import make_settings


Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def route(monkeypatch: pytest.MonkeyPatch) -> Callable[[Handler], None]:
    original = httpx.AsyncClient

    def install(handler: Handler) -> None:
        monkeypatch.setattr(httpx, "AsyncClient", lambda: original(transport=httpx.MockTransport(handler)))

    return install


def adapter(**overrides: object) -> UrlShortenerAdapter:
    return UrlShortenerAdapter(make_settings(shortify_api_key="key", **overrides))


async def test_get_url_returns_short_url(route: Callable[[Handler], None]) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ident": "abc"})

    route(handler)

    assert await adapter().get_url("booking-uid") == "https://short.test/abc"
    assert requests[0].url.path == "/api/v1/urls/external/booking-uid"


async def test_get_url_not_found_returns_none(route: Callable[[Handler], None]) -> None:
    route(lambda _: httpx.Response(404, json={"detail": "not found"}))

    assert await adapter().get_url("booking-uid") is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"detail": "boom"}),
        httpx.Response(503, text="unavailable"),
        httpx.Response(200, json={"no": "ident"}),
        httpx.Response(200, text="not json"),
    ],
)
async def test_get_url_failure_raises(route: Callable[[Handler], None], response: httpx.Response) -> None:
    route(lambda _: response)

    with pytest.raises(UrlShortenerError):
        await adapter().get_url("booking-uid")


async def test_get_url_network_error_raises(route: Callable[[Handler], None]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        msg = "connection refused"
        raise httpx.ConnectError(msg, request=request)

    route(handler)

    with pytest.raises(UrlShortenerError, match="connection refused") as exc_info:
        await adapter().get_url("booking-uid")

    assert isinstance(exc_info.value.__cause__, httpx.ConnectError)


async def test_get_url_without_api_key_raises() -> None:
    with pytest.raises(UrlShortenerError):
        await UrlShortenerAdapter(make_settings(shortify_api_key="")).get_url("booking-uid")
