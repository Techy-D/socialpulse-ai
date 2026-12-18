import base64
from dataclasses import dataclass
from typing import Any

from app.images.inspection import InspectedImage
from app.llm.gateway import generate
from app.llm.prompts.loader import load_prompt
from app.llm.router import VISION_MODEL
from app.llm.schemas.image_analysis import ImageInsights

PROMPT_NAME = "image_analysis"
PROMPT_VERSION = "v1"


@dataclass(frozen=True)
class ImageAnalysisRun:
    insights: ImageInsights
    provider: str
    model: str
    usage: dict[str, Any]


async def analyze_image(
    image: InspectedImage,
    *,
    provider: str = "cloud",
) -> ImageAnalysisRun:
    """Describe one image with the Gemini vision route.

    Raises if generation fails or the answer does not match the schema. There is
    deliberately no fallback to the text-only providers or to the local model:
    they cannot see the image and would invent a description.
    """

    if provider != "cloud":
        raise ValueError("Image analysis is only available on the cloud vision route")

    system_prompt = load_prompt(PROMPT_NAME, version=PROMPT_VERSION)
    data_url = f"data:{image.mime_type};base64,{base64.b64encode(image.data).decode('ascii')}"

    # The cloud route does not send response_model to the provider, so the output
    # structure is part of the system prompt.
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        f"Analyse this image. Its real size is {image.width}x{image.height} "
                        "pixels. Return only the JSON object."
                    ),
                },
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        },
    ]

    result = await generate(
        messages,
        task="image_analysis",
        provider=provider,
        response_model=ImageInsights,
        fallback_to_local=False,
        model=VISION_MODEL,
    )

    insights = ImageInsights.model_validate_json(result["content"])
    return ImageAnalysisRun(
        insights=insights,
        provider=result["provider"],
        model=result["model"],
        usage=result["usage"],
    )
