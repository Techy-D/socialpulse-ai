
from fastapi.testclient import TestClient

from app.core import rate_limit
from app.main import app


def test_api_rate_limit_returns_429_after_configured_limit(monkeypatch):
    monkeypatch.setattr(
        rate_limit.settings,
        "rate_limit_requests_per_minute",
        1,
    )

    with TestClient(
        app,
        client=("192.0.2.77", 12345),
    ) as client:
        first = client.get("/api/v1/rate-limit-test")
        second = client.get("/api/v1/rate-limit-test")

    assert first.status_code == 404
    assert second.status_code == 429
    assert second.json()["detail"] == "Rate limit exceeded. Try again later."
    assert int(second.headers["Retry-After"]) > 0
