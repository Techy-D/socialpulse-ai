"""Tests for validation, caching and isolation around the vision call.

The vision model is replaced by a fake analyzer, so nothing here calls a provider.
"""

import asyncio
from typing import ClassVar

import pytest
from image_samples import make_png

from app.images.inspection import ImageValidationError
from app.services import image_analysis as service
from app.services.image_analysis_cache import MemoryImageAnalysisCache

WS_A = "11111111-1111-1111-1111-111111111111"
WS_B = "22222222-2222-2222-2222-222222222222"

INSIGHTS = {
    "description": "A bowl of fruit on a table.",
    "category": "food",
    "text_in_image": ["Fresh daily"],
}


class FakeInsights:
    def model_dump(self, mode="python"):
        return dict(INSIGHTS)


class FakeRun:
    insights = FakeInsights()
    provider = "gemini"
    model = "gemini-test"
    usage: ClassVar[dict] = {}


class FakeAnalyzer:
    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    async def __call__(self, image):
        self.calls += 1
        if self.error:
            raise self.error
        return FakeRun()


class BrokenCache(MemoryImageAnalysisCache):
    def __init__(self, fail_get=False, fail_put=False):
        super().__init__()
        self.fail_get, self.fail_put = fail_get, fail_put

    def get(self, *args):
        if self.fail_get:
            raise RuntimeError("cache read down")
        return super().get(*args)

    def put(self, *args, **kwargs):
        if self.fail_put:
            raise RuntimeError("cache write down")
        return super().put(*args, **kwargs)


def run(coro):
    return asyncio.run(coro)


def analyze(data, *, cache, analyzer, workspace=WS_A, refresh=False, mime="image/png"):
    return run(
        service.analyze_uploaded_image(
            workspace, data, mime, cache=cache, analyzer=analyzer, refresh=refresh
        )
    )


def test_first_call_asks_the_model_and_second_call_uses_the_cache():
    cache, analyzer, data = MemoryImageAnalysisCache(), FakeAnalyzer(), make_png(640, 480)
    first = analyze(data, cache=cache, analyzer=analyzer)
    second = analyze(data, cache=cache, analyzer=analyzer)
    assert analyzer.calls == 1
    assert first["cache_hit"] is False and second["cache_hit"] is True
    assert first["insights"] == second["insights"] == INSIGHTS
    assert second["provider"] == "gemini" and second["model"] == "gemini-test"
    assert second["prompt_version"] == service.PROMPT_VERSION


def test_technical_facts_come_from_the_file_not_the_model():
    result = analyze(make_png(640, 480), cache=MemoryImageAnalysisCache(), analyzer=FakeAnalyzer())
    assert (result["image"]["width"], result["image"]["height"]) == (640, 480)
    assert result["image"]["aspect_ratio"] == 1.333
    assert {item["platform"] for item in result["platform_fit"]} == {
        "instagram",
        "youtube",
        "linkedin",
    }


def test_a_different_image_is_a_cache_miss():
    cache, analyzer = MemoryImageAnalysisCache(), FakeAnalyzer()
    analyze(make_png(640, 480), cache=cache, analyzer=analyzer)
    analyze(make_png(641, 480), cache=cache, analyzer=analyzer)
    assert analyzer.calls == 2 and len(cache.rows) == 2


def test_workspaces_never_share_cached_results():
    cache, analyzer, data = MemoryImageAnalysisCache(), FakeAnalyzer(), make_png(640, 480)
    analyze(data, cache=cache, analyzer=analyzer, workspace=WS_A)
    other = analyze(data, cache=cache, analyzer=analyzer, workspace=WS_B)
    assert other["cache_hit"] is False and analyzer.calls == 2


def test_refresh_skips_the_cache_and_replaces_the_result():
    cache, analyzer, data = MemoryImageAnalysisCache(), FakeAnalyzer(), make_png(640, 480)
    analyze(data, cache=cache, analyzer=analyzer)
    again = analyze(data, cache=cache, analyzer=analyzer, refresh=True)
    assert again["cache_hit"] is False and analyzer.calls == 2 and len(cache.rows) == 1


def test_a_bad_file_never_reaches_the_model_or_the_cache():
    cache, analyzer = MemoryImageAnalysisCache(), FakeAnalyzer()
    for data, mime in [
        (b"", None),
        (b"not an image" * 10, "image/png"),
        (make_png(640, 480), "image/jpeg"),
    ]:
        with pytest.raises(ImageValidationError):
            analyze(data, cache=cache, analyzer=analyzer, mime=mime)
    assert analyzer.calls == 0 and cache.rows == {}


def test_a_cache_outage_does_not_stop_the_analysis():
    analyzer, data = FakeAnalyzer(), make_png(640, 480)
    read_down = analyze(data, cache=BrokenCache(fail_get=True), analyzer=analyzer)
    write_down = analyze(data, cache=BrokenCache(fail_put=True), analyzer=analyzer)
    assert read_down["insights"] == write_down["insights"] == INSIGHTS
    assert analyzer.calls == 2


def test_a_failed_model_call_is_not_cached():
    cache, data = MemoryImageAnalysisCache(), make_png(640, 480)
    with pytest.raises(RuntimeError):
        analyze(data, cache=cache, analyzer=FakeAnalyzer(error=RuntimeError("provider down")))
    assert cache.rows == {}


def test_the_response_never_contains_the_image_bytes():
    data = make_png(640, 480)
    result = analyze(data, cache=MemoryImageAnalysisCache(), analyzer=FakeAnalyzer())
    assert data not in repr(result).encode("latin-1", "ignore")
    assert "data" not in result["image"]


def test_mock_mode_does_not_call_gemini(monkeypatch):
    from app.llm.agents import image_analysis_agent

    async def gemini_must_not_run(*args, **kwargs):
        raise AssertionError("Gemini must not be called in mock mode")

    monkeypatch.setattr(service.settings, "image_analysis_mode", "mock")
    monkeypatch.setattr(image_analysis_agent, "analyze_image", gemini_must_not_run)

    result = run(
        service.analyze_uploaded_image(
            WS_A,
            make_png(640, 480),
            "image/png",
            cache=MemoryImageAnalysisCache(),
        )
    )

    assert result["provider"] == "mock"
    assert result["model"] == "mock-image-analysis-v1"
    assert result["cache_hit"] is False
    assert "Mock" in result["insights"]["description"]


def test_gemini_mode_does_not_reuse_mock_cache(monkeypatch):
    cache = MemoryImageAnalysisCache()
    data = make_png(640, 480)

    monkeypatch.setattr(service.settings, "image_analysis_mode", "mock")

    mock_result = run(service.analyze_uploaded_image(WS_A, data, "image/png", cache=cache))

    assert mock_result["provider"] == "mock"

    gemini_calls = 0

    async def fake_gemini(image):
        nonlocal gemini_calls
        gemini_calls += 1
        return FakeRun()

    monkeypatch.setattr(service.settings, "image_analysis_mode", "gemini")
    monkeypatch.setattr(service, "_default_analyzer", fake_gemini)

    gemini_result = run(service.analyze_uploaded_image(WS_A, data, "image/png", cache=cache))

    assert gemini_result["provider"] == "gemini"
    assert gemini_result["cache_hit"] is False
    assert gemini_calls == 1
    assert len(cache.rows) == 2

    # A second Gemini request should use the Gemini cache.
    second_gemini_result = run(service.analyze_uploaded_image(WS_A, data, "image/png", cache=cache))

    assert second_gemini_result["cache_hit"] is True
    assert gemini_calls == 1
