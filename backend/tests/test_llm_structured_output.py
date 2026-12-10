import pytest
from pydantic import ValidationError

from app.llm.local import generate_local
from app.llm.schemas.caption_generation import CaptionGeneration


class FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {
            "message": {
                "content": '{"wrong_field": "Hello!"}'
            }
        }


class FakeAsyncClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def post(self, *args, **kwargs):
        return FakeResponse()


@pytest.mark.asyncio
async def test_local_route_rejects_invalid_json(monkeypatch):
    monkeypatch.setattr(
        "app.llm.local.httpx.AsyncClient",
        FakeAsyncClient,
    )

    with pytest.raises(ValidationError):
        await generate_local(
            [{"role": "user", "content": "Write a caption."}],
            response_model=CaptionGeneration,
        )


def test_caption_schema_accepts_valid_output():
    result = CaptionGeneration.model_validate_json(
        '{"caption": "Handmade with love!"}'
    )

    assert result.caption == "Handmade with love!"


def test_caption_schema_rejects_empty_caption():
    with pytest.raises(ValidationError):
        CaptionGeneration.model_validate_json(
            '{"caption": ""}'
        )