from litellm import Router

from app.core.config import settings

PRIMARY_MODEL = "socialpulse-primary"
GROQ_MODEL = "socialpulse-groq"
OPENROUTER_MODEL = "socialpulse-openrouter"
VISION_MODEL = "socialpulse-vision"


def build_router() -> Router:
    """Build the SocialPulse LLM router with ordered provider fallbacks."""

    model_list = [
        {
            "model_name": PRIMARY_MODEL,
            "litellm_params": {
                "model": "gemini/gemini-3.8-flash",
                "api_key": settings.gemini_api_key or "disabled",
            },
        },
        {
            "model_name": GROQ_MODEL,
            "litellm_params": {
                "model": "groq/openai/gpt-oss-120b",
                "api_key": settings.groq_api_key or "disabled",
            },
        },
        {
            "model_name": OPENROUTER_MODEL,
            "litellm_params": {
                "model": "openrouter/openai/gpt-oss-120b",
                "api_key": settings.openrouter_api_key or "disabled",
            },
        },
        {
            "model_name": VISION_MODEL,
            "litellm_params": {
                "model": "gemini/gemini-3.8-flash",
                "api_key": settings.gemini_api_key or "disabled",
            },
        },
    ]

    return Router(
        model_list=model_list,
        fallbacks=[
            {PRIMARY_MODEL: [GROQ_MODEL, OPENROUTER_MODEL]},
            {GROQ_MODEL: [OPENROUTER_MODEL]},
        ],
        num_retries=1,
        retry_policy={
            "RateLimitErrorRetries": 2,
            "TimeoutErrorRetries": 1,
            "ServiceUnavailableErrorRetries": 1,
            "AuthenticationErrorRetries": 0,
        },
        max_fallbacks=2,
        cooldown_time=30,
        allowed_fails_policy={
            "AuthenticationErrorAllowedFails": 0,
            "RateLimitErrorAllowedFails": 1,
        },
    )
