from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"
    cors_origins: str = "http://localhost:3000"

    supabase_url: str = ""
    supabase_anon_key: str = ""
    supabase_service_role_key: str = ""
    token_encryption_key: str = ""
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""
    google_oauth_redirect_uri: str = ""
    youtube_api_key: str = ""
    resend_api_key: str = ""
    resend_from_email: str = ""
    frontend_base_url: str = "http://localhost:3000"

    gemini_api_key: str = ""
    image_analysis_mode: str = "mock"
    # Image generation providers.
    image_generation_providers: str = "huggingface"
    image_generation_timeout_seconds: int = Field(default=60, ge=1, le=300)

    hf_api_token: str = ""
    hf_image_model: str = "black-forest-labs/FLUX.1-schnell"
    hf_image_api_url: str = "https://router.huggingface.co/hf-inference/models"

    azure_openai_endpoint: str = ""
    azure_openai_api_key: str = ""
    azure_openai_api_version: str = "2025-04-01-preview"
    azure_openai_image_deployment: str = ""
    groq_api_key: str = ""
    openrouter_api_key: str = ""
    # Maximum completion tokens allowed for a single cloud generation request.
    llm_max_completion_tokens: int = Field(default=4096, ge=1, le=65536)
    # Optional Langfuse tracing (metadata only).
    langfuse_enabled: bool = False
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = ""
    # Topic-analysis embedding configuration.
    topic_embedding_provider: str = "gemini"
    topic_embedding_model: str = "gemini/gemini-embedding-001"
    topic_embedding_batch_size: int = Field(default=64, ge=1, le=256)
    topic_embedding_dimensions: int | None = Field(default=None, ge=1, le=8192)
    # Celery / Redis.
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_redis_ssl_cert_reqs: str = "required"

    # YouTube sync.
    youtube_sync_dispatch_interval_seconds: int = Field(default=21600, ge=60)
    youtube_sync_min_interval_seconds: int = Field(default=3600, ge=0)
    youtube_sync_active_job_timeout_seconds: int = Field(default=7200, ge=300)
    youtube_sync_lease_seconds: int = Field(default=120, ge=30)
    youtube_sync_heartbeat_interval_seconds: int = Field(default=30, ge=5)
    youtube_sync_queued_timeout_seconds: int = Field(default=3600, ge=60)
    youtube_sync_stale_grace_seconds: int = Field(default=30, ge=0)
    youtube_sync_post_limit: int = Field(default=50, ge=1, le=500)
    youtube_sync_max_retries: int = Field(default=5, ge=0, le=20)
    youtube_sync_retry_backoff_seconds: int = Field(default=30, ge=1)
    youtube_sync_retry_backoff_max_seconds: int = Field(default=600, ge=1)

    # Post-publication metric monitoring cadence: one minute to one day.
    post_monitoring_interval_seconds: int = Field(default=3600, ge=60, le=86400)

    rate_limit_requests_per_minute: int = Field(default=120, ge=1, le=10000)
    rate_limit_ip_requests_per_minute: int = Field(default=600, ge=1, le=100000)

    @model_validator(mode="after")
    def _check_sync_lease_settings(self) -> "Settings":
        if self.youtube_sync_heartbeat_interval_seconds * 2 > self.youtube_sync_lease_seconds:
            raise ValueError(
                "YOUTUBE_SYNC_HEARTBEAT_INTERVAL_SECONDS must be at most half of "
                "YOUTUBE_SYNC_LEASE_SECONDS"
            )
        return self

    # Local Ollama fallback.
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "phi3:latest"
    ollama_fallback_enabled: bool = True
    langgraph_checkpoint_path: str = "./data/langgraph-checkpoints/checkpoints.sqlite"


settings = Settings()
