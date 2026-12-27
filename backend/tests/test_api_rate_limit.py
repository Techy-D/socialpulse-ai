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


def test_changing_an_id_does_not_reset_the_limit(monkeypatch):
    monkeypatch.setattr(rate_limit.settings, "rate_limit_requests_per_minute", 1)

    with TestClient(app, client=("192.0.2.78", 1)) as client:
        first = client.get("/api/v1/x/11111111-1111-4111-8111-111111111111")
        second = client.get("/api/v1/x/22222222-2222-4222-8222-222222222222")

    assert (first.status_code, second.status_code) == (404, 429)


def test_overall_ip_limit_covers_different_paths(monkeypatch):
    monkeypatch.setattr(rate_limit.settings, "rate_limit_ip_requests_per_minute", 2)

    with TestClient(app, client=("192.0.2.79", 1)) as client:
        codes = [client.get(f"/api/v1/path-{name}").status_code for name in "abc"]

    assert codes == [404, 404, 429]
