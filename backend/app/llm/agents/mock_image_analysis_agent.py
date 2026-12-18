from dataclasses import dataclass
from typing import Any

from app.images.inspection import InspectedImage
from app.llm.schemas.image_analysis import ImageInsights


@dataclass(frozen=True)
class MockImageAnalysisRun:
    insights: ImageInsights
    provider: str
    model: str
    usage: dict[str, Any]


async def analyze_image(image: InspectedImage) -> MockImageAnalysisRun:
    """Return clearly labelled sample insights without calling an AI provider."""

    insights = ImageInsights(
        description=(
            "Mock demonstration response. This is sample content and does not "
            "describe the uploaded image."
        ),
        category="other",
        main_subjects=["Sample subject"],
        dominant_colors=["Sample colour"],
        text_in_image=[],
        contains_people=False,
        quality={
            "overall": "acceptable",
            "issues": [],
            "notes": ["Sample quality assessment; image was not analysed."],
        },
        platform_suitability=[
            {
                "platform": "instagram",
                "fit": "fair",
                "reasons": ["Sample demonstration result."],
                "suggestions": ["Replace with actual image analysis."],
            },
            {
                "platform": "youtube",
                "fit": "fair",
                "reasons": ["Sample demonstration result."],
                "suggestions": ["Replace with actual image analysis."],
            },
            {
                "platform": "linkedin",
                "fit": "fair",
                "reasons": ["Sample demonstration result."],
                "suggestions": ["Replace with actual image analysis."],
            },
        ],
        confidence="low",
        limitations=["Mock mode: no visual understanding was performed."],
    )

    return MockImageAnalysisRun(
        insights=insights,
        provider="mock",
        model="mock-image-analysis-v1",
        usage={},
    )
