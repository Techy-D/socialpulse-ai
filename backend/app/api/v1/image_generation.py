"""Workspace-protected API for generating and storing draft images."""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.core.auth import require_workspace
from app.db.supabase_client import get_supabase_client
from app.images.errors import ImageGenerationError
from app.images.generation import ImageGenerator, build_generator_from_settings
from app.images.processing import ImageProcessingError
from app.services.image_pipeline import generate_process_and_store_image
from app.services.image_storage import (
    ImageStorage,
    ImageStorageError,
    SupabaseImageStorage,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/workspaces/{workspace_id}/images",
    tags=["images"],
)


class ImageGenerationRequest(BaseModel):
    draft_id: UUID
    style: Literal["photo", "illustration", "flat_design", "minimal"] = "photo"
    seed: int | None = Field(default=None, ge=0)


class ImageGenerationResponse(BaseModel):
    workspace_id: UUID
    draft_id: UUID
    generation: dict[str, Any]
    processed: dict[str, Any]
    storage: dict[str, Any]


def get_image_generator() -> ImageGenerator:
    return build_generator_from_settings()


def get_image_storage() -> ImageStorage:
    return SupabaseImageStorage()


@router.post("/generate", response_model=ImageGenerationResponse)
async def generate_draft_image(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    payload: ImageGenerationRequest,
    client: Annotated[Any, Depends(get_supabase_client)],
    generator: Annotated[ImageGenerator, Depends(get_image_generator)],
    storage: Annotated[ImageStorage, Depends(get_image_storage)],
) -> dict[str, Any]:
    """Generate, process and privately store an image for a workspace draft."""

    try:
        result = await generate_process_and_store_image(
            client,
            str(workspace_id),
            str(payload.draft_id),
            style=payload.style,
            seed=payload.seed,
            generator=generator,
            storage=storage,
        )
    except LookupError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Draft not found in this workspace.",
        ) from None
    except ImageGenerationError as exc:
        if exc.code in {"empty_prompt", "prompt_rejected"}:
            http_status = status.HTTP_422_UNPROCESSABLE_ENTITY
        elif exc.code == "no_provider_configured":
            http_status = status.HTTP_503_SERVICE_UNAVAILABLE
        else:
            http_status = status.HTTP_502_BAD_GATEWAY

        raise HTTPException(
            status_code=http_status,
            detail={"code": exc.code, "message": exc.message},
        ) from None
    except ImageProcessingError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code, "message": exc.message},
        ) from None
    except ImageStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": exc.code, "message": exc.message},
        ) from None
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The image generation request is invalid.",
        ) from None
    except Exception:
        logger.exception(
            "Image generation pipeline failed",
            extra={"workspace_id": str(workspace_id)},
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Image generation is currently unavailable.",
        ) from None

    return result.summary()
