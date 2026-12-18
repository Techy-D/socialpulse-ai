import json
from pathlib import Path
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient
from image_samples import make_png

from app.api.v1 import image_analysis as image_api
from app.core import auth as auth_module
from app.core.auth import get_current_user
from app.images.inspection import MAX_BYTES
from app.main import app
from app.services import image_analysis as service
from app.services.image_analysis_cache import MemoryImageAnalysisCache

WS = "11111111-1111-1111-1111-111111111111"
URL = f"/api/v1/workspaces/{WS}/images/analyze"
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "agents"


class _Insights:
    def model_dump(self, mode="python"):
        return json.loads((FIXTURES / "image_analysis.json").read_text(encoding="utf-8"))


class _Run:
    insights = _Insights()
    provider = "gemini"
    model = "gemini-3.8-flash"
    usage: ClassVar[dict] = {}


def _png_upload(data=None, name="photo.png", mime="image/png"):
    return {"file": (name, data if data is not None else make_png(640, 480), mime)}


@pytest.fixture
def analyzer(monkeypatch):
    calls = {"count": 0, "error": None}

    async def fake_analyzer(image):
        calls["count"] += 1
        if calls["error"]:
            raise calls["error"]
        return _Run()

    monkeypatch.setattr(service, "_default_analyzer", fake_analyzer)
    return calls


@pytest.fixture
def client(monkeypatch, analyzer):
    async def fake_verify(user_id, workspace_id):
        return True

    cache = MemoryImageAnalysisCache()
    app.dependency_overrides[get_current_user] = lambda: {"id": "user-1"}
    app.dependency_overrides[image_api.get_image_analysis_cache] = lambda: cache
    monkeypatch.setattr(auth_module, "verify_workspace_membership", fake_verify)
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_upload_returns_structured_insights_and_code_calculated_facts(client):
    response = client.post(URL, files=_png_upload())

    assert response.status_code == 200
    body = response.json()
    assert body["workspace_id"] == WS
    assert body["insights"]["category"] == "product"
    assert body["insights"]["text_in_image"] == ["Handmade with love"]
    assert len(body["insights"]["platform_suitability"]) == 3
    assert (body["image"]["width"], body["image"]["height"]) == (640, 480)
    assert body["image"]["aspect_ratio"] == 1.333
    assert {item["platform"] for item in body["platform_fit"]} == {
        "instagram",
        "youtube",
        "linkedin",
    }
    assert body["cache_hit"] is False and body["prompt_version"] == "v1"
    assert (body["provider"], body["model"]) == ("gemini", "gemini-3.8-flash")


def test_the_same_image_is_served_from_the_cache(client, analyzer):
    first = client.post(URL, files=_png_upload()).json()
    second = client.post(URL, files=_png_upload()).json()

    assert analyzer["count"] == 1
    assert first["cache_hit"] is False and second["cache_hit"] is True
    assert first["insights"] == second["insights"]


def test_refresh_asks_the_model_again(client, analyzer):
    client.post(URL, files=_png_upload())
    again = client.post(URL, files=_png_upload(), data={"refresh": "true"}).json()

    assert analyzer["count"] == 2 and again["cache_hit"] is False


@pytest.mark.parametrize(
    ("files", "status_code", "code"),
    [
        (_png_upload(b"just some text" * 20, "note.png"), 415, "unsupported_type"),
        (_png_upload(make_png(640, 480), "photo.jpg", "image/jpeg"), 400, "type_mismatch"),
        (_png_upload(b"\x89PNG\r\n\x1a\n" + b"\x00" * 6), 400, "corrupt"),
        (_png_upload(b""), 400, "empty"),
        (_png_upload(make_png(64, 64) + b"\x00" * MAX_BYTES), 413, "too_large"),
    ],
)
def test_bad_uploads_are_refused_before_the_model_is_called(
    client, analyzer, files, status_code, code
):
    response = client.post(URL, files=files)

    assert response.status_code == status_code
    assert response.json()["detail"]["code"] == code
    assert analyzer["count"] == 0


def test_a_missing_file_is_a_validation_error(client):
    assert client.post(URL).status_code == 422


def test_a_model_failure_returns_a_generic_502(client, analyzer):
    analyzer["error"] = RuntimeError("provider down: key sk-secret-123")

    response = client.post(URL, files=_png_upload())

    assert response.status_code == 502
    assert response.json() == {"detail": "Image analysis is currently unavailable."}
    assert "sk-secret-123" not in response.text


def test_a_non_member_is_refused_and_nothing_is_analysed(client, analyzer, monkeypatch):
    async def deny(user_id, workspace_id):
        return False

    monkeypatch.setattr(auth_module, "verify_workspace_membership", deny)

    response = client.post(URL, files=_png_upload())

    assert response.status_code == 403
    assert analyzer["count"] == 0
