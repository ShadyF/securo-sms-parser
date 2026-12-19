"""Static assets: the browser must revalidate them, so a release's CSS shows."""

from fastapi.testclient import TestClient

from app.main import app


def test_static_css_asks_the_browser_to_revalidate():
    # A stale cached app.css rendered new templates unstyled (regression guard).
    response = TestClient(app).get("/static/app.css")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers.get("etag")
