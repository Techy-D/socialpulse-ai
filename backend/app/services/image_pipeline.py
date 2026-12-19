"""End-to-end image generation, processing and private storage pipeline."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from app.images.generation import GeneratedImageResult, ImageGenerator
from app.images.processing import process_image
from app.services.image_generation import generate_image_for_draft_id
from app.services.image_storage import (
    ImageStorage,
    StoredImage,
    SupabaseImageStorage,
)


@dataclass(frozen=True)
class ImagePipelineResult:
    workspace_id: str
    draft_id: str
    generation: dict[str, Any]
    processed: dict[str, Any]
    storage: StoredImage

    def summary(self) -> dict[str, Any]:
        """Return API-safe metadata without image bytes."""
        return {
            "workspace_id": self.workspace_id,
            "draft_id": self.draft_id,
            "generation": self.generation,
            "processed": self.processed,
            "storage": self.storage.summary(),
        }


async def generate_process_and_store_image(
    client: Any,
    workspace_id: str,
    draft_id: str,
    *,
    style: str = "photo",
    seed: int | None = None,
    generator: ImageGenerator | None = None,
    storage: ImageStorage | None = None,
) -> ImagePipelineResult:
    """Generate an image for a workspace draft, process it and store it privately."""

    generated: GeneratedImageResult = await generate_image_for_draft_id(
        client,
        workspace_id,
        draft_id,
        style=style,
        seed=seed,
        generator=generator,
    )

    processed = await asyncio.to_thread(
        process_image,
        generated.image.data,
        generated.request.platform,
    )

    image_storage = storage or SupabaseImageStorage()
    stored = await image_storage.upload(
        workspace_id,
        draft_id,
        processed,
    )

    return ImagePipelineResult(
        workspace_id=workspace_id,
        draft_id=draft_id,
        generation=generated.summary(),
        processed=processed.summary(),
        storage=stored,
    )
