from typing import Annotated

from pydantic import AfterValidator, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def _use_psycopg(url: str) -> str:
    """Hosts like Neon give out plain postgresql:// URLs, which SQLAlchemy opens with psycopg2."""
    scheme, separator, rest = url.partition("://")
    return f"postgresql+psycopg://{rest}" if scheme in ("postgres", "postgresql") else url


class Settings(BaseSettings):
    """Read from environment variables, falling back to .env."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Matches the Postgres service in docker-compose.yml.
    database_url: Annotated[str, AfterValidator(_use_psycopg)] = (
        "postgresql+psycopg://grid:grid@localhost:5432/grid"
    )
    eia_api_key: SecretStr = SecretStr("")
    anthropic_api_key: SecretStr = SecretStr("")


settings = Settings()
