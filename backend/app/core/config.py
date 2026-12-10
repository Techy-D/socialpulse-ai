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

    gemini_api_key: str = ""
    groq_api_key: str = ""
    openrouter_api_key: str = ""

    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "phi3:latest"

    ollama_fallback_enabled: bool = True

settings = Settings()
