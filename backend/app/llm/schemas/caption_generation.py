
from pydantic import BaseModel, Field


class CaptionGeneration(BaseModel):
    """Structured output for social media caption generation."""

    caption: str = Field(
        min_length=1,
        description="The generated social media caption.",
    )
