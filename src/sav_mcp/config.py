"""Settings, read from environment variables prefixed with SAV_ (and a local .env file)."""

from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Role = Literal["viewer", "agent", "admin"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SAV_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://sav:sav@127.0.0.1:5434/sav"

    # Business clock. Unset means the real date; the eval pins it so results are reproducible.
    today: date | None = None

    # Business rules
    return_window_days: int = 14
    refund_limit_agent: Decimal = Decimal("500.000")
    refund_limit_admin: Decimal = Decimal("5000.000")
    reservation_ttl_minutes: int = 30
    max_reservation_qty: int = 50
    page_size_max: int = 100

    # stdio has no token: the person who launches the process chooses the role.
    stdio_role: Role = "agent"
    stdio_subject: str = "stdio-user"

    # Streamable HTTP
    http_host: str = "127.0.0.1"
    http_port: int = 8100
    public_url: str = "http://127.0.0.1:8100"
    tokens_file: Path = Path("tokens.json")
    cors_origins: list[str] = Field(default_factory=lambda: ["http://127.0.0.1:6274"])
    allowed_hosts: list[str] = Field(default_factory=lambda: ["127.0.0.1:*"])
    rate_limit_per_minute: int = 120
    max_body_bytes: int = 256 * 1024

    # Sibling services, used only when switched on
    rag_enabled: bool = False
    rag_url: str = "http://127.0.0.1:8000"
    rag_api_key: SecretStr | None = None
    warehouse_enabled: bool = False
    warehouse_url: str = "http://127.0.0.1:8200"
    integration_timeout_s: float = 60.0

    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
