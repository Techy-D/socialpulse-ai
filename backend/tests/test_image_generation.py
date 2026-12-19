import asyncio
import json
from types import SimpleNamespace

import pytest

from app.images import generation as g
from app.images.errors import ImageGenerationError
from app.images.prompting import build_image_request
from app.services import image_generation as service

DRAFT = {"platform": "instagram", "content": "Handmade silver earrings for everyday style"}
REQUEST = build_image_request(DRAFT)
PNG = g.solid_png(64, 64, (10, 20, 30))


def run(coro):
    return asyncio.run(coro)


def fail(code, retryable=True, retry_after=None):
    return ImageGenerationError(code, "failed", retryable=retryable, retry_after=retry_after)


class Scripted:
    """A provider that plays back a list of outcomes: bytes or an exception."""

    def __init__(self, name, *outcomes):
        self.name, self.model = name, f"{name}-model"
        self.outcomes = list(outcomes)
        self.requests = []

    async def generate(self, request):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def generator(clock, *providers, **kwargs):
    return g.ImageGenerator(providers, sleep=clock.sleep, clock=clock, **kwargs)


def outcomes(result):
    return [a.outcome for a in result.attempts]


# --- the happy path ---------------------------------------------------------------


def test_first_provider_success_returns_a_validated_image():
    clock, hf = Clock(), Scripted("huggingface", PNG)
    result = run(generator(clock, hf).generate(REQUEST))

    assert (result.provider, result.model) == ("huggingface", "huggingface-model")
    assert (result.image.width, result.image.height) == (64, 64)
    assert outcomes(result) == ["ok"] and clock.sleeps == []
    assert hf.requests == [REQUEST]  # the provider got the request unchanged


# --- retries ----------------------------------------------------------------------


def test_temporary_errors_are_retried_with_doubling_backoff():
    clock = Clock()
    hf = Scripted("huggingface", fail("rate_limited"), fail("unavailable"), PNG)
    result = run(generator(clock, hf).generate(REQUEST))

    assert clock.sleeps == [2.0, 4.0]
    assert outcomes(result) == ["rate_limited", "unavailable", "ok"]
    assert [a.retry_in for a in result.attempts] == [2.0, 4.0, None]


def test_the_wait_the_provider_asks_for_is_used_but_capped():
    clock = Clock()
    hf = Scripted(
        "huggingface",
        fail("model_loading", retry_after=12.5),
        fail("rate_limited", retry_after=500),
        PNG,
    )
    run(generator(clock, hf).generate(REQUEST))
    assert clock.sleeps == [12.5, 30.0]


def test_running_out_of_attempts_falls_back_to_the_next_provider():
    clock = Clock()
    hf = Scripted("huggingface", fail("unavailable"), fail("unavailable"), fail("unavailable"))
    placeholder = Scripted("placeholder", PNG)
    result = run(generator(clock, hf, placeholder).generate(REQUEST))

    assert result.provider == "placeholder"
    assert outcomes(result) == ["unavailable", "unavailable", "unavailable", "ok"]
    assert clock.sleeps == [2.0, 4.0]  # no wait after the last failed attempt


def test_max_attempts_one_means_no_retry():
    clock = Clock()
    hf = Scripted("huggingface", fail("unavailable"))
    with pytest.raises(ImageGenerationError):
        run(generator(clock, hf, max_attempts=1).generate(REQUEST))
    assert clock.sleeps == [] and len(hf.requests) == 1


# --- permanent errors and policy --------------------------------------------------


def test_a_credentials_or_quota_error_skips_straight_to_the_next_provider():
    clock = Clock()
    hf = Scripted("huggingface", fail("provider_auth", retryable=False))
    azure = Scripted("azure", fail("quota_exceeded", retryable=False))
    placeholder = Scripted("placeholder", PNG)
    result = run(generator(clock, hf, azure, placeholder).generate(REQUEST))

    assert outcomes(result) == ["provider_auth", "quota_exceeded", "ok"]
    assert clock.sleeps == [] and len(hf.requests) == 1


def test_a_policy_refusal_stops_everything_and_no_other_provider_is_asked():
    clock = Clock()
    hf = Scripted("huggingface", fail("prompt_rejected", retryable=False))
    azure = Scripted("azure", PNG)
    with pytest.raises(ImageGenerationError) as caught:
        run(generator(clock, hf, azure).generate(REQUEST))

    assert caught.value.code == "prompt_rejected"
    assert azure.requests == []
    assert [a.outcome for a in caught.value.attempts] == ["prompt_rejected"]


def test_something_that_is_not_an_image_is_rejected_and_the_next_provider_is_used():
    clock = Clock()
    hf = Scripted("huggingface", b"<html>Service unavailable</html>")
    placeholder = Scripted("placeholder", PNG)
    result = run(generator(clock, hf, placeholder).generate(REQUEST))

    assert outcomes(result) == ["invalid_image", "ok"] and result.provider == "placeholder"


def test_when_everything_fails_the_error_is_generic_and_lists_the_attempts():
    clock = Clock()
    hf = Scripted("huggingface", fail("unavailable"), fail("unavailable"), fail("unavailable"))
    azure = Scripted("azure", fail("provider_auth", retryable=False))
    with pytest.raises(ImageGenerationError) as caught:
        run(generator(clock, hf, azure).generate(REQUEST))

    error = caught.value
    assert error.code == "all_providers_failed" and error.retryable is False
    assert error.message == "Image generation is currently unavailable."
    assert [(a.provider, a.outcome) for a in error.attempts][-1] == ("azure", "provider_auth")
    assert len(error.attempts) == 4


def test_no_providers_is_its_own_error():
    with pytest.raises(ImageGenerationError) as caught:
        run(generator(Clock()).generate(REQUEST))
    assert caught.value.code == "no_provider_configured"


def test_the_time_budget_stops_waiting():
    clock = Clock()
    hf = Scripted("huggingface", fail("rate_limited"), fail("rate_limited"), PNG)
    # waits would be 2 then 4: the second wait does not fit in a 5 second budget
    with pytest.raises(ImageGenerationError) as caught:
        run(generator(clock, hf, budget_seconds=5.0).generate(REQUEST))

    assert clock.sleeps == [2.0]
    assert [(a.outcome, a.retry_in) for a in caught.value.attempts] == [
        ("rate_limited", 2.0),
        ("rate_limited", None),
    ]


def test_an_exhausted_budget_before_an_attempt_is_reported():
    clock = Clock()
    clock.now = 1000.0
    hf = Scripted("huggingface", PNG)

    class Late(Clock):
        calls = 0

        def __call__(self):
            Late.calls += 1
            return 0.0 if Late.calls == 1 else 500.0

    late = Late()
    with pytest.raises(ImageGenerationError) as caught:
        run(
            g.ImageGenerator([hf], sleep=late.sleep, clock=late, budget_seconds=10).generate(
                REQUEST
            )
        )
    assert caught.value.attempts[-1].outcome == "time_budget_exceeded" and hf.requests == []


# --- building from settings ---------------------------------------------------------


def settings(**kwargs):
    return SimpleNamespace(**kwargs)


def test_providers_come_from_settings_in_order_and_missing_credentials_are_reported():
    built = g.build_generator_from_settings(
        settings(image_generation_providers="huggingface, azure ,placeholder", hf_api_token="tok")
    )
    assert [p.name for p in built.providers] == ["huggingface", "placeholder"]
    assert built.unconfigured == ("azure",)


def test_azure_is_built_when_fully_configured():
    built = g.build_generator_from_settings(
        settings(
            image_generation_providers="azure",
            azure_openai_endpoint="https://e.openai.azure.com",
            azure_openai_api_key="k",
            azure_openai_image_deployment="d",
        )
    )
    assert [p.name for p in built.providers] == ["azure"] and built.providers[0].model == "d"


def test_unknown_provider_names_are_a_configuration_error():
    with pytest.raises(ValueError):
        g.build_generator_from_settings(
            settings(image_generation_providers="huggingface,midjourney")
        )


def test_without_credentials_generation_reports_that_nothing_is_configured():
    built = g.build_generator_from_settings(settings(image_generation_providers="huggingface"))
    assert built.providers == [] and built.unconfigured == ("huggingface",)
    with pytest.raises(ImageGenerationError) as caught:
        run(g.generate_image_for_draft(DRAFT, generator=built))
    assert caught.value.code == "no_provider_configured"


# --- the one-call function ----------------------------------------------------------


def test_one_call_turns_a_draft_into_an_image():
    gen = g.build_generator_from_settings(settings(image_generation_providers="placeholder"))
    result = run(
        g.generate_image_for_draft(DRAFT, trend_keyword="minimal jewellery", generator=gen)
    )

    assert (result.image.width, result.image.height) == (1024, 1280)
    assert "Theme: minimal jewellery" in result.request.prompt
    summary = result.summary()
    assert summary["ai_generated"] is False and summary["provider"] == "placeholder"
    assert json.dumps(summary)  # plain data
    assert "data" not in summary["image"]


def test_a_real_provider_result_is_marked_ai_generated():
    gen = generator(Clock(), Scripted("huggingface", PNG))
    assert run(g.generate_image_for_draft(DRAFT, generator=gen)).summary()["ai_generated"] is True


def test_bad_drafts_fail_before_any_provider_is_called():
    hf = Scripted("huggingface", PNG)
    gen = generator(Clock(), hf)
    with pytest.raises(ValueError):
        run(g.generate_image_for_draft({"platform": "tiktok", "content": "x"}, generator=gen))
    with pytest.raises(ImageGenerationError):
        run(g.generate_image_for_draft({"platform": "instagram", "content": "gore"}, generator=gen))
    assert hf.requests == []


# --- stored drafts ------------------------------------------------------------------


class _Query:
    def __init__(self, rows, log, table):
        self.rows, self.log, self.table, self.filters = rows, log, table, {}

    def select(self, *_):
        return self

    def eq(self, column, value):
        self.filters[column] = value
        return self

    def limit(self, _):
        return self

    def execute(self):
        self.log.append((self.table, dict(self.filters)))
        data = [r for r in self.rows if all(r.get(k) == v for k, v in self.filters.items())]
        return SimpleNamespace(data=data)


class FakeClient:
    def __init__(self, drafts, trends):
        self.data, self.log = {"drafts": drafts, "trends": trends}, []

    def table(self, name):
        return _Query(self.data[name], self.log, name)


WS, OTHER_WS = "ws-1", "ws-2"
STORED = {
    "id": "d-1",
    "workspace_id": WS,
    "platform": "instagram",
    "content": "Handmade earrings",
    "status": "draft",
    "trend_id": "t-1",
}


def test_a_stored_draft_is_loaded_with_its_trend_keyword_and_scoped_to_the_workspace():
    client = FakeClient(
        [STORED], [{"id": "t-1", "workspace_id": WS, "keyword": "minimal jewellery"}]
    )
    gen = g.build_generator_from_settings(settings(image_generation_providers="placeholder"))

    result = run(service.generate_image_for_draft_id(client, WS, "d-1", generator=gen))

    assert "Theme: minimal jewellery" in result.request.prompt
    assert all(f["workspace_id"] == WS for _, f in client.log)  # every query is workspace-scoped


def test_a_draft_from_another_workspace_is_not_found():
    client = FakeClient([STORED], [])
    with pytest.raises(LookupError):
        run(service.generate_image_for_draft_id(client, OTHER_WS, "d-1"))


def test_a_draft_without_a_trend_still_works():
    client = FakeClient([{**STORED, "trend_id": None}], [])
    draft, keyword = service.load_draft_context(client, WS, "d-1")
    assert draft["id"] == "d-1" and keyword is None
