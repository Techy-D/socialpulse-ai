import asyncio
import base64
import json

import pytest

from app.images import generation as g
from app.images.errors import ImageGenerationError
from app.images.inspection import inspect_image
from app.images.prompting import build_image_request

REQUEST = build_image_request(
    {"platform": "instagram", "content": "Handmade silver earrings"}, seed=5
)
TOKEN = "hf_SECRET_TOKEN_123"


class FakeHttp:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def __call__(self, url, headers, payload, timeout):
        self.calls.append({"url": url, "headers": headers, "payload": payload, "timeout": timeout})
        return self.responses.pop(0)


def reply(status=200, body=b"", **headers):
    return g.HttpResponse(status, {k.replace("_", "-"): v for k, v in headers.items()}, body)


def jreply(status, data, **headers):
    return reply(status, json.dumps(data).encode(), content_type="application/json", **headers)


def run(coro):
    return asyncio.run(coro)


def error_of(provider):
    with pytest.raises(ImageGenerationError) as caught:
        run(provider.generate(REQUEST))
    return caught.value


PNG = g.solid_png(64, 64, (10, 20, 30))


# --- Hugging Face ---------------------------------------------------------------


def hf(http):
    return g.HuggingFaceFluxProvider(TOKEN, http_post=http, timeout=12.0)


def test_hugging_face_sends_the_prompt_size_steps_and_seed():
    http = FakeHttp(reply(200, PNG, content_type="image/png"))

    assert run(hf(http).generate(REQUEST)) == PNG

    call = http.calls[0]
    assert (
        call["url"]
        == "https://router.huggingface.co/hf-inference/models/black-forest-labs/FLUX.1-schnell"
    )
    assert call["headers"] == {"Authorization": f"Bearer {TOKEN}"}
    assert call["payload"]["inputs"] == REQUEST.prompt
    assert call["payload"]["parameters"] == {
        "width": 1024,
        "height": 1280,
        "num_inference_steps": 4,
        "seed": 5,
    }
    assert call["timeout"] == 12.0
    assert TOKEN not in json.dumps(call["payload"])


def test_seed_is_left_out_when_not_given():
    http = FakeHttp(reply(200, PNG, content_type="image/png"))
    unseeded = build_image_request({"platform": "instagram", "content": "x y z"})
    run(hf(http).generate(unseeded))
    assert "seed" not in http.calls[0]["payload"]["parameters"]


def test_hugging_face_needs_a_token():
    with pytest.raises(ImageGenerationError) as caught:
        g.HuggingFaceFluxProvider("")
    assert caught.value.code == "not_configured"


def test_failures_are_classified_into_stable_codes():
    cases = [
        (jreply(429, {}, retry_after="7"), "rate_limited", True, 7.0),
        (jreply(503, {"error": "loading", "estimated_time": 20.5}), "model_loading", True, 20.5),
        (jreply(503, {"error": "overloaded"}), "unavailable", True, None),
        (jreply(500, {}), "unavailable", True, None),
        (jreply(504, {}), "unavailable", True, None),
        (jreply(401, {}), "provider_auth", False, None),
        (jreply(403, {}), "provider_auth", False, None),
        (jreply(402, {}), "quota_exceeded", False, None),
        (jreply(404, {}), "model_not_found", False, None),
        (jreply(400, {"error": "NSFW content detected"}), "prompt_rejected", False, None),
        (jreply(422, {"error": "blocked by safety system"}), "prompt_rejected", False, None),
        (jreply(400, {"error": "width must be a multiple of 8"}), "bad_request", False, None),
        (reply(418, b"teapot"), "unexpected_status", False, None),
    ]
    for response, code, retryable, retry_after in cases:
        error = error_of(hf(FakeHttp(response)))
        assert (error.code, error.retryable, error.retry_after) == (
            code,
            retryable,
            retry_after,
        ), code


def test_an_ok_answer_that_is_not_an_image_is_an_error():
    error = error_of(hf(FakeHttp(jreply(200, {"error": "something"}))))
    assert error.code == "invalid_response" and error.retryable is False


def test_error_messages_never_contain_provider_text_the_prompt_or_the_token():
    echo = jreply(400, {"error": f"policy: bad prompt {REQUEST.prompt} for token {TOKEN}"})
    error = error_of(hf(FakeHttp(echo)))
    shown = f"{error.message} {error.code} {error!r}"
    assert REQUEST.prompt[:20] not in shown and TOKEN not in shown and "bad prompt" not in shown


# --- Azure ----------------------------------------------------------------------


def azure(http, **kwargs):
    return g.AzureOpenAIImageProvider(
        "https://example.openai.azure.com/", "az-key", "img-deploy", http_post=http, **kwargs
    )


def test_azure_chooses_the_closest_size_and_calls_the_deployment():
    http = FakeHttp(*[jreply(200, {"data": [{"b64_json": base64.b64encode(PNG).decode()}]})] * 3)
    provider = azure(http)

    sizes = {}
    for platform in ("instagram", "youtube", "linkedin"):
        request = build_image_request({"platform": platform, "content": "earrings"})
        assert run(provider.generate(request)) == PNG
        sizes[platform] = http.calls[-1]["payload"]["size"]

    assert sizes == {"instagram": "1024x1024", "youtube": "1792x1024", "linkedin": "1792x1024"}
    call = http.calls[0]
    assert call["url"] == (
        "https://example.openai.azure.com/openai/deployments/img-deploy"
        "/images/generations?api-version=2025-04-01-preview"
    )
    assert call["headers"] == {"api-key": "az-key"}
    assert call["payload"]["n"] == 1 and call["payload"]["prompt"].startswith("earrings")


def test_azure_link_only_and_damaged_answers_are_errors():
    assert (
        error_of(azure(FakeHttp(jreply(200, {"data": [{"url": "https://x/y.png"}]})))).code
        == "unsupported_response"
    )
    assert (
        error_of(azure(FakeHttp(jreply(200, {"data": [{"b64_json": "!!not base64!!"}]})))).code
        == "invalid_response"
    )
    assert error_of(azure(FakeHttp(jreply(200, {"data": []})))).code == "unsupported_response"


def test_azure_content_filter_is_a_policy_refusal_and_throttling_is_retryable():
    refused = jreply(400, {"error": {"code": "contentFilter", "message": "x"}})
    assert error_of(azure(FakeHttp(refused))).code == "prompt_rejected"
    assert error_of(azure(FakeHttp(jreply(429, {}, retry_after="3")))).retry_after == 3.0


def test_azure_needs_all_three_settings():
    for args in (("", "k", "d"), ("https://e", "", "d"), ("https://e", "k", "")):
        with pytest.raises(ImageGenerationError):
            g.AzureOpenAIImageProvider(*args)


# --- placeholder ----------------------------------------------------------------


def test_placeholder_returns_a_valid_image_of_the_requested_size():
    provider = g.PlaceholderImageProvider()
    data = run(provider.generate(REQUEST))
    image = inspect_image(data)

    assert (image.format, image.width, image.height) == ("png", 1024, 1280)
    assert len(data) < 20_000  # a flat colour compresses to almost nothing
    assert run(provider.generate(REQUEST)) == data  # same prompt, same image
    other = build_image_request({"platform": "instagram", "content": "a completely different idea"})
    assert run(provider.generate(other)) != data


def test_solid_png_is_a_real_png():
    image = inspect_image(g.solid_png(33, 17, (1, 2, 3)))
    assert (image.width, image.height, image.mime_type) == (33, 17, "image/png")
