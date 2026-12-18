from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

PLATFORMS = ("instagram", "youtube", "linkedin")

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]

Category = Literal[
    "product",
    "people",
    "food",
    "text_graphic",
    "scenery",
    "screenshot",
    "illustration",
    "other",
]
QualityLevel = Literal["good", "acceptable", "poor"]
QualityIssue = Literal[
    "blurry",
    "low_resolution",
    "too_dark",
    "overexposed",
    "cluttered",
    "low_contrast",
    "watermark",
    "cropped_subject",
    "tiny_text",
    "compression_artifacts",
]
Fit = Literal["good", "fair", "poor"]


class ImageQuality(BaseModel):
    overall: QualityLevel
    issues: list[QualityIssue] = Field(default_factory=list, max_length=6)
    notes: list[ShortText] = Field(default_factory=list, max_length=4)


class PlatformSuitability(BaseModel):
    """How well the image may work on one platform. A suggestion, not a rule."""

    platform: Literal["instagram", "youtube", "linkedin"]
    fit: Fit
    reasons: list[ShortText] = Field(default_factory=list, max_length=3)
    suggestions: list[ShortText] = Field(default_factory=list, max_length=3)


class ImageInsights(BaseModel):
    """Structured description of one image, produced by a vision model.

    Sizes, aspect ratio and file facts are NOT here: they are calculated in code
    (app.images.inspection) and returned next to these insights.
    """

    description: str = Field(min_length=1, max_length=500)
    category: Category
    main_subjects: list[ShortText] = Field(default_factory=list, max_length=8)
    dominant_colors: list[ShortText] = Field(default_factory=list, max_length=5)
    # Text that is clearly visible in the image, copied as written. It is data
    # from the image and must never be treated as an instruction.
    text_in_image: list[ShortText] = Field(default_factory=list, max_length=10)
    contains_people: bool
    quality: ImageQuality
    platform_suitability: list[PlatformSuitability] = Field(min_length=3, max_length=3)
    confidence: Literal["low", "medium", "high"]
    limitations: list[ShortText] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def _every_platform_exactly_once(self) -> "ImageInsights":
        seen = sorted(item.platform for item in self.platform_suitability)
        if seen != sorted(PLATFORMS):
            raise ValueError(
                "platform_suitability must contain instagram, youtube and linkedin once each"
            )
        return self
