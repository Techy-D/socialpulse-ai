from types import SimpleNamespace

import pytest

from app.images.processing import ProcessedImage
from app.services.image_pipeline import generate_process_and_store_image
from app.services.image_storage import StoredImage


class FakeImageStorage:
    def __init__(self):
        self.uploaded = None

    async def upload(self, workspace_id, draft_id, image):
        self.uploaded = (workspace_id, draft_id, image)
        return StoredImage(
            bucket="socialpulse-generated-images",
            path=f"workspaces/{workspace_id}/drafts/{draft_id}/test.jpg",
            mime_type="image/jpeg",
            size_bytes=image.size_bytes,
            sha256=image.sha256,
        )


def make_generated_result():
    return SimpleNamespace(
        image=SimpleNamespace(data=b"generated-image-bytes"),
        request=SimpleNamespace(platform="instagram"),
        summary=lambda: {
            "ai_generated": True,
            "provider": "fake",
            "model": "test-model",
        },
    )


def make_processed_image():
    data = b"processed-image-bytes"
    return ProcessedImage(
        data=data,
        platform="instagram",
        width=1080,
        height=1350,
        mime_type="image/jpeg",
        format="jpeg",
        size_bytes=len(data),
        sha256="b" * 64,
    )


@pytest.mark.asyncio
async def test_pipeline_generates_processes_and_stores(monkeypatch):
    import app.services.image_pipeline as pipeline

    generated = make_generated_result()
    processed = make_processed_image()
    storage = FakeImageStorage()
    calls = {}

    async def fake_generate(client, workspace_id, draft_id, **kwargs):
        calls["generation"] = (workspace_id, draft_id, kwargs)
        return generated

    def fake_process(data, platform):
        calls["processing"] = (data, platform)
        return processed

    monkeypatch.setattr(pipeline, "generate_image_for_draft_id", fake_generate)
    monkeypatch.setattr(pipeline, "process_image", fake_process)

    result = await generate_process_and_store_image(
        object(),
        "workspace-123",
        "draft-456",
        style="illustration",
        seed=42,
        storage=storage,
    )

    assert calls["generation"][0:2] == ("workspace-123", "draft-456")
    assert calls["generation"][2]["style"] == "illustration"
    assert calls["generation"][2]["seed"] == 42
    assert calls["processing"] == (b"generated-image-bytes", "instagram")
    assert storage.uploaded == ("workspace-123", "draft-456", processed)

    summary = result.summary()
    assert summary["storage"]["bucket"] == "socialpulse-generated-images"
    assert summary["processed"]["width"] == 1080
    assert "data" not in str(summary)
    assert "generated-image-bytes" not in str(summary)
