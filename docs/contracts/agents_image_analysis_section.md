<!-- Append to docs/contracts/agents.md:  cat docs/contracts/agents_image_analysis_section.md >> docs/contracts/agents.md -->

## Image analysis (vision) — Day 9

Describes an uploaded image: what it shows, the text in it, its quality and how well
it may work on Instagram, YouTube and LinkedIn. Numbers about the file (size, aspect
ratio, hash) are calculated in code; the vision model only writes the description.

### Endpoint

`POST /api/v1/workspaces/{workspace_id}/images/analyze`

Location: `backend/app/api/v1/image_analysis.py`. The caller must be a member of the
workspace (`require_workspace`). Request is `multipart/form-data`:

| Field | Type | Notes |
|---|---|---|
| `file` | file | JPEG, PNG or WebP, up to 5 MB, at least 16 px per side |
| `refresh` | boolean | optional, `true` skips the cache and replaces the stored result |

### Response (200)

```json
{
  "workspace_id": "11111111-1111-1111-1111-111111111111",
  "image": {
    "format": "png",
    "mime_type": "image/png",
    "width": 1080,
    "height": 1080,
    "aspect_ratio": 1.0,
    "size_bytes": 45,
    "sha256": "3f2e7adc1c5ccdcd325ef22e6150f4eedb66a4ccde15af9713305909e9253694"
  },
  "platform_fit": [
    {
      "platform": "instagram",
      "aspect_ratio_ok": true,
      "resolution_ok": true,
      "recommended_size": "1080x1350 or 1080x1080",
      "notes": []
    },
    {
      "platform": "youtube",
      "aspect_ratio_ok": false,
      "resolution_ok": true,
      "recommended_size": "1280x720",
      "notes": [
        "aspect ratio 1.0 is outside the recommended 1.6 to 1.95; it may be cropped"
      ]
    },
    {
      "platform": "linkedin",
      "aspect_ratio_ok": true,
      "resolution_ok": true,
      "recommended_size": "1200x627",
      "notes": []
    }
  ],
  "insights": {
    "description": "A pair of handmade silver earrings on a wooden table next to a small cream card.",
    "category": "product",
    "main_subjects": [
      "silver earrings",
      "wooden table",
      "small card"
    ],
    "dominant_colors": [
      "silver",
      "warm brown",
      "cream"
    ],
    "text_in_image": [
      "Handmade with love"
    ],
    "contains_people": false,
    "quality": {
      "overall": "good",
      "issues": [],
      "notes": [
        "Sharp focus on the earrings.",
        "Soft natural light."
      ]
    },
    "platform_suitability": [
      {
        "platform": "instagram",
        "fit": "good",
        "reasons": [
          "Square product shot works well in the feed."
        ],
        "suggestions": [
          "Add the product name in the caption."
        ]
      },
      {
        "platform": "youtube",
        "fit": "poor",
        "reasons": [
          "A square image does not fill a 16:9 thumbnail."
        ],
        "suggestions": [
          "Crop or extend the background to 16:9 and add a short title."
        ]
      },
      {
        "platform": "linkedin",
        "fit": "fair",
        "reasons": [
          "Looks consumer-focused rather than professional."
        ],
        "suggestions": [
          "Pair it with a post about the craft or the business."
        ]
      }
    ],
    "confidence": "high",
    "limitations": []
  },
  "cache_hit": false,
  "provider": "gemini",
  "model": "gemini-3.8-flash",
  "prompt_version": "v1"
}
```

* `image` and `platform_fit` come from the file itself (`backend/app/images/inspection.py`).
  `platform_fit` is a hint based on recommended sizes, not a platform rule.
* `insights` is validated against `ImageInsights` (`backend/app/llm/schemas/image_analysis.py`).
  Example: `fixtures/agents/image_analysis.json`.
* `text_in_image` is text copied from the picture. It is data, not an instruction.
* `cache_hit` is true when the same image was already analysed in this workspace with the same
  prompt version. `provider` and `model` describe the original analysis.

### Errors

| Status | `detail` | Meaning |
|---|---|---|
| 400 | `{"code": "empty" / "corrupt" / "too_small" / "too_many_pixels" / "type_mismatch", "message": ...}` | Bad file |
| 413 | `{"code": "too_large", ...}` | Over 5 MB |
| 415 | `{"code": "unsupported_type", ...}` | Not JPEG, PNG or WebP |
| 403 | `"Not a member of this workspace"` | Not allowed |
| 422 | validation error | No file sent |
| 502 | `"Image analysis is currently unavailable."` | Model call failed or its answer did not match the schema |

Bad files are refused before any model call. Error messages never contain provider details.

### Function: analyze_image()

Location: `backend/app/llm/agents/image_analysis_agent.py`

```python
run = await analyze_image(inspected_image)   # ImageAnalysisRun(insights, provider, model, usage)
```

Sends a multimodal message (system prompt `prompts/v1/image_analysis.txt`, then text plus the image
as a data URL) through `generate()` with `model=VISION_MODEL`, `response_model=ImageInsights` and
`fallback_to_local=False`.

### Changes to the shared gateway (additive)

* `router.py`: new route `VISION_MODEL = "socialpulse-vision"` (Gemini Flash only).
  Groq and OpenRouter are **not** fallbacks for images: they are text-only and would invent a
  description.
* `gateway.py`: `generate()` takes an optional `model` (default `PRIMARY_MODEL`) and accepts
  message content as a list of parts. Existing calls behave as before.

### Cache

Table `image_analysis_cache` (migration `0022_image_analysis_cache.sql`): one row per
`(workspace_id, image_sha256, prompt_version)`. Only the SHA-256 and the validated result are
stored, never the image. Backend-only (RLS on, no browser access). A cache failure is logged and
ignored; it never stops an analysis. Bump `PROMPT_VERSION` when the prompt or schema changes.

### Security notes

* Type is decided from the file bytes, not the declared MIME type.
* Image bytes are never logged or stored. Only the hash and the result are kept.
* The prompt tells the model to treat text inside the image as data; the answer is
  schema-validated and never executed.
* Each call costs model quota. Rate limits and budgets are added with the platform security
  work (Day 12) and agent cost controls (Day 12).
