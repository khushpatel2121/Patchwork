from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", extra="ignore")

    # SecretStr masks the value in repr()/print()/logs ("**********"); call
    # .get_secret_value() only at the point where the real value is needed.
    database_url: SecretStr
    jwt_secret: SecretStr = Field(min_length=32)
    jwt_expire_minutes: int = Field(default=60, gt=0, le=1440)
    storage_dir: Path = PROJECT_ROOT / "storage"
    max_upload_bytes: int = Field(default=10 * 1024 * 1024, gt=0)

    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: SecretStr = SecretStr("ollama")
    llm_model: str = "qwen2.5-coder:7b"
    llm_timeout_seconds: float = 120

    worker_max_rounds: int = Field(default=3, ge=1, le=10)
    worker_test_timeout_seconds: float = 60
    worker_poll_seconds: float = 2

    @field_validator("database_url")
    @classmethod
    def must_use_psycopg(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("DATABASE_URL must start with postgresql+psycopg://")
        return value

    @field_validator("storage_dir")
    @classmethod
    def resolve_storage_dir(cls, value: Path) -> Path:
        return value if value.is_absolute() else PROJECT_ROOT / value


@lru_cache
def get_settings() -> Settings:
    return Settings()
