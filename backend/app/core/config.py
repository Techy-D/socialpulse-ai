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
    resend_api_key: str = ""
    resend_from_email: str = ""
    frontend_base_url: str = "http://localhost:3000"

    gemini_api_key: str = ""
    groq_api_key: str = ""
    openrouter_api_key: str = ""

    # Celery / Redis. For Upstash, set this to the rediss:// URL from the console.
    celery_broker_url: str = "redis://localhost:6379/0"
    # TLS certificate verification for rediss:// URLs: required | optional | none.
    celery_redis_ssl_cert_reqs: str = "required"

    # YouTube sync.
    youtube_sync_dispatch_interval_seconds: int = Field(default=21600, ge=60)
    youtube_sync_min_interval_seconds: int = Field(default=3600, ge=0)
    # Legacy fallback for jobs written before leases existed (no lease columns set),
    # and the hard ceiling on how long one worker attempt may keep renewing its lease.
    youtube_sync_active_job_timeout_seconds: int = Field(default=7200, ge=300)
    # Worker lease: a running job is only considered lost once its lease has been
    # expired for the grace period. Workers renew every heartbeat interval.
    youtube_sync_lease_seconds: int = Field(default=120, ge=30)
    youtube_sync_heartbeat_interval_seconds: int = Field(default=30, ge=5)
    # How long a queued (or retrying) job may wait for a worker before it is
    # considered lost. Measured from scheduling, never from created_at.
    youtube_sync_queued_timeout_seconds: int = Field(default=3600, ge=60)
    # Tolerance for clock skew between hosts when judging whether a lease expired.
    youtube_sync_stale_grace_seconds: int = Field(default=30, ge=0)
    youtube_sync_post_limit: int = Field(default=50, ge=1, le=500)
    youtube_sync_max_retries: int = Field(default=5, ge=0, le=20)
    youtube_sync_retry_backoff_seconds: int = Field(default=30, ge=1)
    youtube_sync_retry_backoff_max_seconds: int = Field(default=600, ge=1)

    @model_validator(mode="after")
    def _check_sync_lease_settings(self) -> "Settings":
        # Several missed heartbeats must fit inside one lease.
        if self.youtube_sync_heartbeat_interval_seconds * 2 > self.youtube_sync_lease_seconds:
            raise ValueError(
                "YOUTUBE_SYNC_HEARTBEAT_INTERVAL_SECONDS must be at most half of "
                "YOUTUBE_SYNC_LEASE_SECONDS"
            )
        return self

    # Local Ollama fallback
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "phi3:latest"
    ollama_fallback_enabled: bool = True


settings = Settings()
