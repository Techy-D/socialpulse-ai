import asyncio
from unittest.mock import AsyncMock

from app.llm.agents.content_generation_agent import generate_content_drafts
from app.llm.schemas.content_generation import (
    ContentDrafts,
    ContentGenerationRequest,
)


def test_generate_content_drafts():
    mock_response = {
        "content": '{"instagram": {"caption": "Handmade with love", "hashtags": ["#Handmade"], "call_to_action": "Shop now"}, "youtube": {"title": "Handmade Jewellery Ideas", "script": "Discover beautiful handmade jewellery.", "description": "Explore our handmade collection."}, "linkedin": {"post": "Handmade creativity brings unique value.", "hashtags": ["#SmallBusiness"], "call_to_action": "Connect with us"}}',
        "provider": "test",
        "model": "test-model",
        "usage": {},
    }

    mock_generate = AsyncMock(return_value=mock_response)

    async def run_test():
        request = ContentGenerationRequest(
            brand_profile={
                "brand_name": "Vivid Artworks",
                "industry": "Handmade products",
                "tone": "Friendly and creative",
                "target_audience": "Handmade gift buyers",
                "keywords": ["handmade", "custom gifts"],
                "forbidden_claims": [],
            },
            topic="Handmade jewellery",
            user_request="Create engaging promotional content.",
            trend_insights=[
                {
                    "keyword": "handmade jewellery",
                    "source": "Google Trends",
                    "region": "India",
                    "trend_value": 80,
                    "momentum": "rising",
                }
            ],
            performance_insights=[
                {
                    "platform": "instagram",
                    "topic": "handmade jewellery",
                    "views": 1000,
                    "likes": 100,
                    "comments": 20,
                    "shares": 10,
                    "reach": 800,
                    "impressions": 1200,
                }
            ],
        )

        import app.llm.agents.content_generation_agent as agent

        original_generate = agent.generate
        agent.generate = mock_generate

        try:
            result = await generate_content_drafts(request)
        finally:
            agent.generate = original_generate

        mock_generate.assert_awaited_once()

        call_kwargs = mock_generate.await_args.kwargs

        assert call_kwargs["task"] == "multi_platform_content_generation"
        assert call_kwargs["provider"] == "cloud"
        assert call_kwargs["response_model"] is ContentDrafts

        messages = mock_generate.await_args.args[0]
        prompt = messages[0]["content"]

        assert "Vivid Artworks" in prompt
        assert "Handmade jewellery" in prompt
        assert "Google Trends" in prompt
        assert "1000" in prompt
        assert messages[1]["content"] == "Create engaging promotional content."

        assert result == mock_response

    asyncio.run(run_test())
