import json

from app.analytics.strategy_analysis import StrategyAnalysis
from app.llm.gateway import generate
from app.llm.prompts.loader import build_prompt_messages
from app.llm.schemas.strategy_explanation import StrategyExplanation


async def generate_strategy_explanation(
    analysis: StrategyAnalysis,
    *,
    provider: str = "cloud",
) -> StrategyExplanation:
    """Explain a computed strategy analysis using the shared versioned prompt.

    Raises if generation fails, the response does not match the schema, or
    its IDs do not match the analysis.
    """

    analysis_data = analysis.to_dict()

    # The cloud route does not send response_model to the provider, so the
    # expected structure has to be part of the messages.
    user_request = (
        "Explain the strategy analysis. Return only a JSON object, without "
        "Markdown fences, matching this JSON schema. List findings as all "
        "strengths, then all weaknesses, each in the supplied order.\n"
        f"{json.dumps(StrategyExplanation.model_json_schema())}"
    )

    messages = build_prompt_messages(
        "strategy_explanation",
        user_request,
        analysis_json=json.dumps(analysis_data),
    )

    result = await generate(
        messages,
        task="strategy_explanation",
        provider=provider,
        response_model=StrategyExplanation,
    )

    explanation = StrategyExplanation.model_validate_json(result["content"])
    return explanation.check_against(analysis_data)
