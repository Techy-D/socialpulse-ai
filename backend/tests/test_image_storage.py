import pytest

from app.images.processing import ProcessedImage
from app.services.image_storage import (
    IMAGE_BUCKET,
    ImageStorageError,
    SupabaseImageStorage,
)


class FakeBucket:
    def __init__(self):
        self.calls = []

    def upload(self, path, data, file_options):
        self.calls.append((path, data, file_options))
        return {"path": path}


class FakeStorage:
    def __init__(self, bucket):
        self.bucket = bucket

    def from_(self, bucket_name):
        assert bucket_name == IMAGE_BUCKET
        return self.bucket


class FakeSupabase:
    def __init__(self, bucket):
        self.storage = FakeStorage(bucket)


def make_processed_image():
    return ProcessedImage(
        data=b"processed-jpeg-data",
        platform="instagram",
        width=1080,
        height=1350,
        mime_type="image/jpeg",
        format="jpeg",
        size_bytes=len(b"processed-jpeg-data"),
        sha256="a" * 64,
    )


@pytest.mark.asyncio
async def test_upload_uses_private_workspace_scoped_path():
    bucket = FakeBucket()
    storage = SupabaseImageStorage(FakeSupabase(bucket))

    result = await storage.upload(
        "workspace-123",
        "draft-456",
        make_processed_image(),
    )

    assert result.bucket == IMAGE_BUCKET
    assert result.path == (f"workspaces/workspace-123/drafts/draft-456/{'a' * 64}.jpg")
    assert result.mime_type == "image/jpeg"
    assert result.size_bytes == len(b"processed-jpeg-data")

    path, data, options = bucket.calls[0]
    assert path == result.path
    assert data == b"processed-jpeg-data"
    assert options["content-type"] == "image/jpeg"
    assert options["upsert"] == "true"


@pytest.mark.asyncio
async def test_upload_rejects_path_traversal():
    storage = SupabaseImageStorage(FakeSupabase(FakeBucket()))

    with pytest.raises(ImageStorageError) as error:
        await storage.upload("../other-workspace", "draft-456", make_processed_image())

    assert error.value.code == "invalid_path"


@pytest.mark.asyncio
async def test_upload_rejects_non_jpeg():
    storage = SupabaseImageStorage(FakeSupabase(FakeBucket()))
    image = make_processed_image()
    image = ProcessedImage(
        data=image.data,
        platform=image.platform,
        width=image.width,
        height=image.height,
        mime_type="image/png",
        format="png",
        size_bytes=image.size_bytes,
        sha256=image.sha256,
    )

    with pytest.raises(ImageStorageError) as error:
        await storage.upload("workspace-123", "draft-456", image)

    assert error.value.code == "unsupported_type"


@pytest.mark.asyncio
async def test_upload_does_not_expose_supabase_error():
    class BrokenBucket:
        def upload(self, *args, **kwargs):
            raise RuntimeError("sensitive SDK response")

    storage = SupabaseImageStorage(FakeSupabase(BrokenBucket()))

    with pytest.raises(ImageStorageError) as error:
        await storage.upload("workspace-123", "draft-456", make_processed_image())

    assert error.value.code == "upload_failed"
    assert "sensitive" not in str(error.value)
