from app.routes import zoom_join_page


async def test_join_page_is_served_as_html_that_loads_nothing_and_is_not_cached() -> None:
    response = await zoom_join_page()

    body = response.body.decode()
    assert response.media_type == "text/html"
    assert "Войти через браузер" in body
    assert "Открыть в приложении Zoom" in body
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-robots-tag"] == "noindex"


async def test_join_page_takes_only_zoom_meeting_links() -> None:
    body = (await zoom_join_page()).body.decode()

    # The page builds its buttons from the address; these checks are what keeps a foreign link out of them.
    assert 'zoom.hostname === "zoom.us" || zoom.hostname.endsWith(".zoom.us")' in body
    assert 'zoom.protocol === "https:"' in body
    assert "https://app.zoom.us/wc/" in body
