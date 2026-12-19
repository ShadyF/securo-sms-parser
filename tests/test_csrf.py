"""Cross-site write guard: browsers cannot post to the app from another site."""

import pytest
from fastapi.testclient import TestClient

from app.main import app

# POST /health is not a route: an allowed request reaches routing (405),
# a refused one stops at the middleware (403). No database is needed.
PATH = "/health"


@pytest.mark.parametrize(
    "headers",
    [
        {"sec-fetch-site": "cross-site"},
        {"sec-fetch-site": "same-site"},
        {"origin": "https://evil.example"},
    ],
)
def test_cross_site_post_is_refused(headers):
    client = TestClient(app)

    response = client.post(PATH, headers=headers)

    assert response.status_code == 403


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"sec-fetch-site": "same-origin"},
        {"sec-fetch-site": "none"},
        {"origin": "http://testserver"},
        {"origin": "https://sms.example", "x-forwarded-host": "sms.example"},
        {"origin": "https://sms.example", "x-forwarded-host": "edge.example, sms.example"},
    ],
)
def test_same_site_or_non_browser_post_passes(headers):
    client = TestClient(app)

    response = client.post(PATH, headers=headers)

    assert response.status_code == 405


def test_cross_site_get_is_not_blocked():
    client = TestClient(app)

    response = client.get(PATH, headers={"sec-fetch-site": "cross-site"})

    assert response.status_code == 200
