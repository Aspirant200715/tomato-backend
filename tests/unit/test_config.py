import pytest

from app.config import Settings


def test_plain_postgres_url_gets_async_driver():
    s = Settings(database_url="postgresql://u:p@h:5432/d")
    assert s.database_url == "postgresql+asyncpg://u:p@h:5432/d"
    s = Settings(database_url="postgres://u:p@h:5432/d")
    assert s.database_url == "postgresql+asyncpg://u:p@h:5432/d"


@pytest.mark.parametrize(
    ("redis_url", "broker"),
    [
        ("redis://h:6379/0", "redis://h:6379/1"),
        ("redis://default:pw@h:6379", "redis://default:pw@h:6379/1"),
    ],
)
def test_broker_defaults_to_redis_db_1(redis_url, broker):
    assert Settings(redis_url=redis_url, celery_broker_url="").celery_broker_url == broker


def test_production_requires_real_secrets():
    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(app_env="production", secret_key="replace_me", payment_webhook_secret="x")
    with pytest.raises(ValueError, match="PAYMENT_WEBHOOK_SECRET"):
        Settings(app_env="production", secret_key="k" * 32, payment_webhook_secret="")
    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(app_env="production", secret_key="too-short", payment_webhook_secret="x")
