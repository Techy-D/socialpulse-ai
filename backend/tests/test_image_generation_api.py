from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import image_generation as image_api
from app.core import auth as auth_module
from app.core.auth import get_current_user
from app.images.errors import ImageGenerationError
from app.images.processing import ImageProcessingError
from app.main import app
from app.services.image_storage import ImageStorageError, StoredImage

WS = "11111111-1111-1111-1111-111111111111"
DRAFT = "22222222-2222-2222-2222-222222222222"
URL = f"/api/v1/workspaces/{WS}/images/generate"


class FakePipelineResult:
    def summary(self) -> dict[str, Any]:
        return {
            "workspace_id": WS,
            "draft_id": DRAFT,
            "generation": {
                "provider": "huggingface",
                "model": "black-forest-labs/FLUX.1-schnell",
                "ai_generated": True,
            },
            "processed": {
                "width": 1080,
                "height": 1350,
                "mime_type": "image/jpeg",
                "size_bytes": 125000,
                "sha256": "a" * 64,
            },
            "storage": StoredImage(
                bucket="socialpulse-generated-images",
                path=f"workspaces/{WS}/drafts/{DRAFT}/{'a' * 64}.jpg",
                mime_type="image/jpeg",
                size_bytes=125000,
                sha256="a" * 64,
            ).summary(),
        }


@pytest.fixture
def pipeline_calls(monkeypatch):
    calls = {"count": 0, "error": None, "kwargs": None}

    async def fake_pipeline(
        client,
        workspace_id,
        draft_id,
        **kwargs,
    ):
        calls["count"] += 1
        calls["kwargs"] = kwargs

        if calls["error"]:
            raise calls["error"]

        return FakePipelineResult()

    monkeypatch.setattr(
        image_api,
        "generate_process_and_store_image",
        fake_pipeline,
    )
    return calls


@pytest.fixture
def client(monkeypatch, pipeline_calls):
    async def fake_verify(user_id, workspace_id):
        return True

    app.dependency_overrides[get_current_user] = lambda: {"id": "user-1"}
    app.dependency_overrides[image_api.get_supabase_client] = lambda: object()
    app.dependency_overrides[image_api.get_image_generator] = lambda: object()
    app.dependency_overrides[image_api.get_image_storage] = lambda: object()

    monkeypatch.setattr(
        auth_module,
        "verify_workspace_membership",
        fake_verify,
    )

    yield TestClient(app)
    app.dependency_overrides.clear()


def test_generate_image_returns_metadata_without_image_bytes_or_secrets(client):
    response = client.post(
        URL,
        json={
            "draft_id": DRAFT,
            "style": "illustration",
            "seed": 42,
        },
    )

    assert response.status_code == 200
    body = response.json()

    assert body["workspace_id"] == WS
    assert body["draft_id"] == DRAFT
    assert body["generation"]["provider"] == "huggingface"
    assert body["processed"]["mime_type"] == "image/jpeg"
    assert body["processed"]["width"] == 1080
    assert body["processed"]["height"] == 1350
    assert body["storage"]["bucket"] == "socialpulse-generated-images"
    assert body["storage"]["path"].startswith(f"workspaces/{WS}/drafts/{DRAFT}/")

    assert "data" not in body
    assert "api_key" not in response.text.lower()
    assert "secret" not in response.text.lower()


def test_generation_passes_style_and_seed_to_pipeline(client, pipeline_calls):
    response = client.post(
        URL,
        json={
            "draft_id": DRAFT,
            "style": "minimal",
            "seed": 123,
        },
    )

    assert response.status_code == 200
    assert pipeline_calls["count"] == 1
    assert pipeline_calls["kwargs"]["style"] == "minimal"
    assert pipeline_calls["kwargs"]["seed"] == 123


def test_missing_draft_returns_404(client, pipeline_calls):
    pipeline_calls["error"] = LookupError("Draft not found")

    response = client.post(URL, json={"draft_id": DRAFT})

    assert response.status_code == 404
    assert response.json()["detail"] == "Draft not found in this workspace."


@pytest.mark.parametrize(
    ("error", "status_code", "code"),
    [
        (
            ImageGenerationError(
                "prompt_rejected",
                "The image prompt was rejected.",
            ),
            422,
            "prompt_rejected",
        ),
        (
            ImageGenerationError(
                "no_provider_configured",
                "No image provider is configured.",
            ),
            503,
            "no_provider_configured",
        ),
        (
            ImageProcessingError(
                "invalid_image",
                "The generated image is invalid.",
            ),
            422,
            "invalid_image",
        ),
        (
            ImageStorageError(
                "upload_failed",
                "The generated image could not be stored.",
            ),
            503,
            "upload_failed",
        ),
    ],
)
def test_pipeline_errors_return_safe_responses(
    client,
    pipeline_calls,
    error,
    status_code,
    code,
):
    pipeline_calls["error"] = error

    response = client.post(URL, json={"draft_id": DRAFT})

    assert response.status_code == status_code
    assert response.json()["detail"]["code"] == code


def test_unexpected_pipeline_error_returns_generic_502(client, pipeline_calls):
    pipeline_calls["error"] = RuntimeError("provider failed with key sk-secret-123")

    response = client.post(URL, json={"draft_id": DRAFT})

    assert response.status_code == 502
    assert response.json()["detail"] == ("Image generation is currently unavailable.")
    assert "sk-secret-123" not in response.text


def test_invalid_style_is_rejected_before_pipeline_call(client, pipeline_calls):
    response = client.post(
        URL,
        json={
            "draft_id": DRAFT,
            "style": "unapproved-style",
        },
    )

    assert response.status_code == 422
    assert pipeline_calls["count"] == 0


def test_negative_seed_is_rejected_before_pipeline_call(client, pipeline_calls):
    response = client.post(
        URL,
        json={
            "draft_id": DRAFT,
            "seed": -1,
        },
    )

    assert response.status_code == 422
    assert pipeline_calls["count"] == 0


def test_missing_draft_id_is_rejected_before_pipeline_call(client, pipeline_calls):
    response = client.post(URL, json={})

    assert response.status_code == 422
    assert pipeline_calls["count"] == 0


def test_non_member_cannot_generate_an_image(client, pipeline_calls, monkeypatch):
    async def deny(user_id, workspace_id):
        return False

    monkeypatch.setattr(
        auth_module,
        "verify_workspace_membership",
        deny,
    )

    response = client.post(URL, json={"draft_id": DRAFT})

    assert response.status_code == 403
    assert pipeline_calls["count"] == 0
