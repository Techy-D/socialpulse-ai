"""Private Supabase Storage for processed, workspace-scoped images."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Protocol

from app.db.supabase_client import get_supabase_client
from app.images.processing import ProcessedImage

IMAGE_BUCKET = "socialpulse-generated-images"
_SEGMENT = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class ImageStorageError(RuntimeError):
    """Safe storage error that does not expose SDK details."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class StoredImage:
    bucket: str
    path: str
    mime_type: str
    size_bytes: int
    sha256: str

    def summary(self) -> dict[str, str | int]:
        return {
            "bucket": self.bucket,
            "path": self.path,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


class ImageStorage(Protocol):
    async def upload(
        self,
        workspace_id: str,
        draft_id: str,
        image: ProcessedImage,
    ) -> StoredImage:
        """Store a processed image and return metadata only."""


class SupabaseImageStorage:
    """Upload images through the backend's service-role Supabase client."""

    def __init__(self, client=None, *, bucket: str = IMAGE_BUCKET):
        self._client = client
        self._bucket = bucket

    def _get_client(self):
        return self._client if self._client is not None else get_supabase_client()

    @staticmethod
    def _validate_segment(value: str, field: str) -> str:
        value = str(value)
        if not _SEGMENT.fullmatch(value):
            raise ImageStorageError(
                "invalid_path",
                f"The {field} is not valid for an image storage path.",
            )
        return value

    async def upload(
        self,
        workspace_id: str,
        draft_id: str,
        image: ProcessedImage,
    ) -> StoredImage:
        workspace = self._validate_segment(workspace_id, "workspace ID")
        draft = self._validate_segment(draft_id, "draft ID")

        if image.mime_type != "image/jpeg" or image.format.lower() != "jpeg":
            raise ImageStorageError(
                "unsupported_type",
                "Only processed JPEG images can be stored.",
            )

        if not image.data or len(image.data) != image.size_bytes:
            raise ImageStorageError(
                "invalid_image",
                "The processed image data is invalid.",
            )

        if len(image.data) > 5 * 1024 * 1024:
            raise ImageStorageError(
                "too_large",
                "The processed image exceeds the storage size limit.",
            )

        path = f"workspaces/{workspace}/drafts/{draft}/{image.sha256}.jpg"

        def _upload() -> None:
            self._get_client().storage.from_(self._bucket).upload(
                path,
                image.data,
                file_options={
                    "content-type": "image/jpeg",
                    "upsert": "true",
                },
            )

        try:
            await asyncio.to_thread(_upload)
        except Exception:  # noqa: BLE001
            # Do not expose SDK errors, response bodies, or credentials.
            raise ImageStorageError(
                "upload_failed",
                "The generated image could not be stored.",
            ) from None

        return StoredImage(
            bucket=self._bucket,
            path=path,
            mime_type=image.mime_type,
            size_bytes=image.size_bytes,
            sha256=image.sha256,
        )
