from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Read from environment variables, falling back to .env."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Matches the Postgres service in docker-compose.yml.
    database_url: str = "postgresql+psycopg://grid:grid@localhost:5432/grid"
    eia_api_key: SecretStr = SecretStr("")
    anthropic_api_key: SecretStr = SecretStr("")


settings = Settings()
