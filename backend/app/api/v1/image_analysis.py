import logging
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel

from app.core.auth import require_workspace
from app.images.inspection import MAX_BYTES, ImageValidationError
from app.llm.schemas.image_analysis import ImageInsights
from app.services.image_analysis import analyze_uploaded_image
from app.services.image_analysis_cache import (
    ImageAnalysisCache,
    SupabaseImageAnalysisCache,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workspaces/{workspace_id}/images", tags=["images"])

_VALIDATION_STATUS = {
    "empty": status.HTTP_400_BAD_REQUEST,
    "corrupt": status.HTTP_400_BAD_REQUEST,
    "too_small": status.HTTP_400_BAD_REQUEST,
    "too_many_pixels": status.HTTP_400_BAD_REQUEST,
    "type_mismatch": status.HTTP_400_BAD_REQUEST,
    "too_large": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    "unsupported_type": status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
}


class ImageTechnical(BaseModel):
    format: str
    mime_type: str
    width: int
    height: int
    aspect_ratio: float
    size_bytes: int
    sha256: str


class PlatformFit(BaseModel):
    platform: str
    aspect_ratio_ok: bool
    resolution_ok: bool
    recommended_size: str
    notes: list[str]


class ImageAnalysisResponse(BaseModel):
    workspace_id: UUID
    # Calculated in code from the file itself.
    image: ImageTechnical
    platform_fit: list[PlatformFit]
    # Written by the vision model and validated against a schema.
    insights: ImageInsights
    cache_hit: bool
    provider: str | None = None
    model: str | None = None
    prompt_version: str


def get_image_analysis_cache() -> ImageAnalysisCache:
    return SupabaseImageAnalysisCache()


@router.post("/analyze", response_model=ImageAnalysisResponse)
async def analyze_image_upload(
    workspace_id: Annotated[UUID, Depends(require_workspace)],
    cache: Annotated[ImageAnalysisCache, Depends(get_image_analysis_cache)],
    file: Annotated[UploadFile, File(description="JPEG, PNG or WebP, up to 5 MB")],
    refresh: Annotated[bool, Form()] = False,
) -> dict[str, Any]:
    """Describe an uploaded image: content, text in it, quality and platform fit."""

    # Read at most one byte more than the limit so a huge upload is not held in memory.
    data = await file.read(MAX_BYTES + 1)

    try:
        result = await analyze_uploaded_image(
            str(workspace_id),
            data,
            file.content_type,
            cache=cache,
            refresh=refresh,
        )
    except ImageValidationError as exc:
        raise HTTPException(
            status_code=_VALIDATION_STATUS.get(exc.code, status.HTTP_400_BAD_REQUEST),
            detail={"code": exc.code, "message": exc.message},
        ) from None
    except Exception:
        # Never put provider errors, prompts or image data in the response.
        logger.exception("Image analysis failed", extra={"workspace_id": str(workspace_id)})
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Image analysis is currently unavailable.",
        ) from None

    return {"workspace_id": workspace_id, **result}
