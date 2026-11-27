import socket
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Все настройки приходят из переменных окружения (в контейнере — из
    docker-compose.yml, при локальной разработке — из .env)."""

    app_name: str = "auction-system"
    app_version: str = "0.1.0"
    # Lab 6: commit, из которого собран образ (зашивается при сборке: ARG GIT_SHA).
    app_commit: str = "unknown"
    environment: str = "development"
    database_url: str
    test_database_url: str | None = None
    backup_file: str = "backup.sql"
    session_ttl_days: int = 7
    cookie_secure: bool = False
    # Lab 4: идентификатор экземпляра приложения (INSTANCE_ID). Отдаётся в
    # заголовке X-Instance-Id каждого ответа, чтобы было видно, какой экземпляр
    # за балансировщиком обработал запрос. По умолчанию — имя хоста (контейнера).
    instance_id: str = Field(default_factory=socket.gethostname)
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


@lru_cache
def get_settings() -> Settings:
    return Settings()
