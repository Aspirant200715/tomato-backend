from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    secret_key: SecretStr = SecretStr("dev-only-change-me")
    jwt_algorithm: str = "HS256"
    access_token_ttl_minutes: int = 24 * 60

    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:55432/tomato_live"
    db_pool_size: int = 10
    db_max_overflow: int = 10
    redis_url: str = "redis://localhost:56379/0"
    # Empty means "derive from REDIS_URL using db 1" so one Redis add-on is enough in deployment.
    celery_broker_url: str = ""

    payment_webhook_secret: SecretStr = SecretStr("")
    webhook_tolerance_seconds: int = 300

    enable_eval_actors: bool = False
    rate_limit_enabled: bool = True

    dispatch_radius_km: float = 5.0
    dispatch_max_radius_km: float = 10.0
    offer_ttl_seconds: int = 30
    rider_offline_seconds: int = 60

    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_timeout_seconds: float = 8.0

    @field_validator("database_url")
    @classmethod
    def _async_driver(cls, value: str) -> str:
        # Managed Postgres providers hand out postgres:// or postgresql:// URLs.
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+asyncpg://" + value[len(prefix) :]
        return value

    @model_validator(mode="after")
    def _derive_and_guard(self) -> "Settings":
        if not self.celery_broker_url:
            self.celery_broker_url = urlsplit(self.redis_url)._replace(path="/1").geturl()
        if self.app_env == "production":
            key = self.secret_key.get_secret_value()
            if key in {"dev-only-change-me", "replace_me"} or len(key) < 32:
                raise ValueError("SECRET_KEY must be set to at least 32 characters in production")
            if not self.payment_webhook_secret.get_secret_value():
                raise ValueError("PAYMENT_WEBHOOK_SECRET must be set in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
