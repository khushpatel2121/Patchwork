from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # SecretStr masks the value in repr()/print()/logs ("**********"); call
    # .get_secret_value() only at the point where the real value is needed.
    database_url: SecretStr
    jwt_secret: SecretStr
    jwt_expire_minutes: int = 60
    storage_dir: str = "./storage"
    max_upload_bytes: int = 10 * 1024 * 1024
    llm_model: str = "not-set"


@lru_cache
def get_settings() -> Settings:
    return Settings()
