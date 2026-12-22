"""Settings, read from environment variables (or a local .env file)."""

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_ignore_empty: compose passes unset keys through as "", which must mean "not configured".
    model_config = SettingsConfigDict(env_file=(".env", "../.env"), extra="ignore", env_ignore_empty=True)

    database_url: str = "postgresql+asyncpg://sandbox:sandbox@localhost:5442/sandbox"
    cors_origins: list[str] = ["http://localhost:5180", "http://127.0.0.1:5180"]

    llm_provider: str = "mock"
    llm_timeout_s: float = 120.0
    llm_max_output_tokens: int = 16_000

    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-opus-5-6"
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-4o-mini"
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.8-flash"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.1"

    # Prices for models missing from the built-in table (USD per million tokens).
    llm_price_input_per_mtok: float | None = None
    llm_price_output_per_mtok: float | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
