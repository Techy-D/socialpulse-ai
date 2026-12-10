from pydantic import BaseModel, Field


class BrandProfileInput(BaseModel):
    """Temporary input contract for a workspace brand profile."""

    brand_name: str = Field(min_length=1)
    industry: str = ""
    tone: str = ""
    target_audience: str = ""
    keywords: list[str] = Field(default_factory=list)
    forbidden_claims: list[str] = Field(default_factory=list)


class TrendInsight(BaseModel):
    """Trend information supplied to the content generator."""

    keyword: str
    source: str = ""
    region: str = ""
    trend_value: str | float | None = None
    momentum: str = ""


class PerformanceInsight(BaseModel):
    """Historical post-performance information."""

    platform: str = ""
    topic: str = ""
    views: int = Field(default=0, ge=0)
    likes: int = Field(default=0, ge=0)
    comments: int = Field(default=0, ge=0)
    shares: int = Field(default=0, ge=0)
    reach: int = Field(default=0, ge=0)
    impressions: int = Field(default=0, ge=0)


class ContentGenerationRequest(BaseModel):
    """Input required to generate drafts for all three platforms."""

    brand_profile: BrandProfileInput
    topic: str = Field(min_length=1)
    user_request: str = ""
    trend_insights: list[TrendInsight] = Field(default_factory=list)
    performance_insights: list[PerformanceInsight] = Field(default_factory=list)


class InstagramDraft(BaseModel):
    caption: str = Field(min_length=1)
    hashtags: list[str] = Field(default_factory=list)
    call_to_action: str = ""


class YouTubeDraft(BaseModel):
    title: str = Field(min_length=1)
    script: str = Field(min_length=1)
    description: str = ""


class LinkedInDraft(BaseModel):
    post: str = Field(min_length=1)
    hashtags: list[str] = Field(default_factory=list)
    call_to_action: str = ""


class ContentDrafts(BaseModel):
    """Combined structured output for all three platforms."""

    instagram: InstagramDraft
    youtube: YouTubeDraft
    linkedin: LinkedInDraft
