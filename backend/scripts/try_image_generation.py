"""Try image generation from the command line.

    cd backend
    python scripts/try_image_generation.py                 # placeholder image, no network
    python scripts/try_image_generation.py --live          # the providers set in .env
    python scripts/try_image_generation.py --live --platform youtube --style illustration

Writes the image to generated_preview.png (use --out to change). Do NOT commit it.
Prints the request and the attempts, never keys. One live call may use up free quota.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.images.errors import ImageGenerationError  # noqa: E402
from app.images.generation import build_generator_from_settings, generate_image_for_draft  # noqa: E402
from app.images.prompting import STYLES  # noqa: E402

SAMPLE = "Handmade silver earrings for everyday style. Light, simple and made to last."


async def main(args) -> int:
    if args.live:
        generator = build_generator_from_settings()
        print("providers in use:", [p.name for p in generator.providers] or "none")
        if generator.unconfigured:
            print("listed but missing credentials:", list(generator.unconfigured))
    else:
        generator = build_generator_from_settings(
            SimpleNamespace(image_generation_providers="placeholder")
        )

    draft = {"platform": args.platform, "content": args.content}
    try:
        result = await generate_image_for_draft(
            draft, trend_keyword=args.trend, style=args.style, seed=args.seed, generator=generator
        )
    except ImageGenerationError as error:
        print(f"FAILED: {error.code}: {error.message}")
        for attempt in error.attempts:
            print("  ", attempt.as_dict())
        return 1

    Path(args.out).write_bytes(result.image.data)
    print(json.dumps(result.summary(), indent=2))
    print(f"\nwrote {args.out} ({result.image.size_bytes} bytes). Do not commit it.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="use the providers from .env")
    parser.add_argument(
        "--platform", default="instagram", choices=["instagram", "youtube", "linkedin"]
    )
    parser.add_argument("--style", default="photo", choices=sorted(STYLES))
    parser.add_argument("--content", default=SAMPLE)
    parser.add_argument("--trend", default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--out", default="generated_preview.png")
    sys.exit(asyncio.run(main(parser.parse_args())))
