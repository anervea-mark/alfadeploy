from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "MCP Server"
    backend_url: str = "http://backend:8100"
    mcp_api_key: str = "change-this-mcp-key"
    github_token: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
