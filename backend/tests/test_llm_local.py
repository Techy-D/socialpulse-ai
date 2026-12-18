from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, ValidationError

from app.llm import gateway, local
from app.llm.errors import OutputTruncatedError, TokenBudgetExceededError
from app.llm.router import VISION_MODEL

MESSAGES = [{"role": "user", "content": "Hello"}]
LIMIT = 77


class _Answer(BaseModel):
    text: str


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


def _body(content="hello", **overrides):
    body = {
        "message": {"role": "assistant", "content": content},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 7,
        "eval_count": 3,
    }
    body.update(overrides)
    return body


def _install_ollama(monkeypatch, body=None):
    """Replace the HTTP client and return the list of recorded requests."""
    requests = []

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def post(self, url, json):
            requests.append({"url": url, "json": json})
            return _FakeResponse(body if body is not None else _body())

    monkeypatch.setattr(local.httpx, "AsyncClient", _FakeClient)
    return requests


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(local.settings, "llm_max_completion_tokens", LIMIT)
    monkeypatch.setattr(local.settings, "ollama_fallback_enabled", True)
    monkeypatch.setattr(local.settings, "ollama_base_url", "http://ollama.test:11434/")
    monkeypatch.setattr(local.settings, "ollama_model", "phi3:latest")


@pytest.mark.asyncio
async def test_payload_includes_num_predict(monkeypatch):
    requests = _install_ollama(monkeypatch)

    await local.generate_local(MESSAGES, task="t")

    assert len(requests) == 1
    assert requests[0]["url"] == "http://ollama.test:11434/api/chat"
    assert requests[0]["json"] == {
        "model": "phi3:latest",
        "messages": MESSAGES,
        "stream": False,
        "options": {"num_predict": LIMIT},
    }


@pytest.mark.asyncio
async def test_structured_payload_includes_format_and_num_predict(monkeypatch):
    requests = _install_ollama(monkeypatch, _body('{"text": "hi"}'))

    await local.generate_local(MESSAGES, response_model=_Answer)

    payload = requests[0]["json"]
    assert payload["format"] == _Answer.model_json_schema()
    assert payload["options"] == {"num_predict": LIMIT}


@pytest.mark.asyncio
async def test_response_structure_is_preserved(monkeypatch):
    _install_ollama(monkeypatch)

    result = await local.generate_local(MESSAGES)

    assert result == {
        "content": "hello",
        "provider": "ollama",
        "model": "phi3:latest",
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    }


@pytest.mark.asyncio
async def test_eval_count_equal_to_limit_succeeds(monkeypatch):
    _install_ollama(monkeypatch, _body(eval_count=LIMIT))

    result = await local.generate_local(MESSAGES)

    assert result["usage"]["completion_tokens"] == LIMIT


@pytest.mark.asyncio
async def test_eval_count_above_limit_raises_budget_error(monkeypatch):
    _install_ollama(monkeypatch, _body(eval_count=LIMIT + 1))

    with pytest.raises(TokenBudgetExceededError) as exc_info:
        await local.generate_local(MESSAGES, task="over")

    error = exc_info.value
    assert error.task == "over"
    assert error.limit == LIMIT
    assert error.completion_tokens == LIMIT + 1
    assert error.provider == "ollama"
    assert error.model == "phi3:latest"


@pytest.mark.asyncio
async def test_done_reason_length_raises_truncation_error(monkeypatch):
    _install_ollama(monkeypatch, _body('{"text": "unfinis', done_reason="length", eval_count=LIMIT))

    with pytest.raises(OutputTruncatedError) as exc_info:
        await local.generate_local(MESSAGES, task="cut", response_model=_Answer)

    error = exc_info.value
    assert error.task == "cut"
    assert error.limit == LIMIT
    assert error.completion_tokens == LIMIT
    assert error.provider == "ollama"


@pytest.mark.asyncio
async def test_missing_done_reason_and_counts_do_not_crash(monkeypatch):
    body = _body()
    for key in ("done_reason", "prompt_eval_count", "eval_count"):
        del body[key]
    _install_ollama(monkeypatch, body)

    result = await local.generate_local(MESSAGES)

    assert result["content"] == "hello"
    assert result["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


@pytest.mark.asyncio
async def test_invalid_structured_output_still_raises_validation_error(monkeypatch):
    _install_ollama(monkeypatch, _body("not json"))

    with pytest.raises(ValidationError):
        await local.generate_local(MESSAGES, response_model=_Answer)


@pytest.mark.asyncio
async def test_token_limit_errors_do_not_log_content(monkeypatch, caplog):
    _install_ollama(monkeypatch, _body("SECRET-CONTENT", done_reason="length"))

    with caplog.at_level("INFO"), pytest.raises(OutputTruncatedError) as exc_info:
        await local.generate_local([{"role": "user", "content": "SECRET-PROMPT"}])

    assert "SECRET-CONTENT" not in caplog.text
    assert "SECRET-PROMPT" not in caplog.text
    assert "SECRET-CONTENT" not in str(exc_info.value)


# --- Through the gateway ---------------------------------------------------------


def _install_failing_router(monkeypatch):
    acompletion = AsyncMock(side_effect=RuntimeError("provider down"))
    monkeypatch.setattr(gateway, "get_router", lambda: SimpleNamespace(acompletion=acompletion))
    return acompletion


@pytest.mark.asyncio
async def test_gateway_direct_ollama_request_includes_limit(monkeypatch):
    requests = _install_ollama(monkeypatch)

    result = await gateway.generate(MESSAGES, task="direct", provider="ollama")

    assert result["provider"] == "ollama"
    assert requests[0]["json"]["options"] == {"num_predict": LIMIT}


@pytest.mark.asyncio
async def test_gateway_local_fallback_request_includes_same_limit(monkeypatch):
    requests = _install_ollama(monkeypatch)
    acompletion = _install_failing_router(monkeypatch)

    result = await gateway.generate(MESSAGES, task="fallback")

    assert result["provider"] == "ollama"
    acompletion.assert_awaited_once()
    assert acompletion.await_args.kwargs["max_completion_tokens"] == LIMIT
    assert requests[0]["json"]["options"] == {"num_predict": LIMIT}


@pytest.mark.asyncio
async def test_gateway_local_fallback_truncation_propagates(monkeypatch):
    _install_ollama(monkeypatch, _body(done_reason="length"))
    _install_failing_router(monkeypatch)

    with pytest.raises(OutputTruncatedError):
        await gateway.generate(MESSAGES, task="fallback")


@pytest.mark.asyncio
async def test_gateway_image_analysis_style_call_sends_nothing_to_ollama(monkeypatch):
    requests = _install_ollama(monkeypatch)
    _install_failing_router(monkeypatch)

    with pytest.raises(RuntimeError, match="provider down"):
        await gateway.generate(
            MESSAGES,
            task="image_analysis",
            fallback_to_local=False,
            model=VISION_MODEL,
        )

    assert requests == []


@pytest.mark.asyncio
async def test_gateway_cloud_budget_error_sends_nothing_to_ollama(monkeypatch):
    requests = _install_ollama(monkeypatch)
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="x"), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=LIMIT + 1, total_tokens=LIMIT + 2),
        model="test-model",
        _hidden_params={"custom_llm_provider": "test-provider"},
    )
    acompletion = AsyncMock(return_value=response)
    monkeypatch.setattr(gateway, "get_router", lambda: SimpleNamespace(acompletion=acompletion))

    with pytest.raises(TokenBudgetExceededError):
        await gateway.generate(MESSAGES)

    assert requests == []
