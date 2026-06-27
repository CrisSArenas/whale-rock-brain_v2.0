"""Runtime configuration loaded from environment / .env file."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
SNAPSHOT_DIR = DATA_DIR / "snapshots"
TICKERS_FILE = DATA_DIR / "tickers.json"


class Settings(BaseSettings):
    """Application settings — populated from .env at startup."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    anthropic_api_key: SecretStr = Field(default=SecretStr(""))
    github_token: SecretStr = Field(default=SecretStr(""))
    edgar_contact_email: str = Field(default="research@example.com")

    # Reddit application-only OAuth (free "script" app) — the reliable fix for the
    # 403 "Blocked" responses Reddit now returns on the public .json endpoints.
    # Create one at https://www.reddit.com/prefs/apps (type: script). When unset,
    # the source falls back to the public endpoint.
    reddit_client_id: SecretStr = Field(default=SecretStr(""))
    reddit_client_secret: SecretStr = Field(default=SecretStr(""))

    # X / Twitter v2 API (paid tier required).
    x_bearer_token: SecretStr = Field(default=SecretStr(""))

    # Storage backend: "local" (filesystem, dev) or "blob" (Azure, prod).
    storage_backend: str = Field(default="local")
    azure_storage_connection_string: SecretStr = Field(default=SecretStr(""))
    azure_blob_container: str = Field(default="snapshots")

    model: str = Field(default="claude-sonnet-4-6")
    max_tokens: int = Field(default=2000)
    temperature: float = Field(default=0.3)

    log_level: str = Field(default="INFO")
    log_json: bool = Field(default=False)

    # Per-source ingestion knobs
    reddit_items_per_sub: int = Field(default=8)
    hn_items: int = Field(default=20)
    github_items: int = Field(default=15)
    edgar_items: int = Field(default=10)

    # Connection engine knobs. Connections are cross-source only, and cross-source
    # items share fewer exact words than same-source ones, so the candidate gate is
    # set lower than a same-source design would use — the LLM judge (Medium+) is the
    # real quality filter and drops keyword-only coincidences.
    connection_min_similarity: float = Field(default=0.11)
    connection_max_pairs: int = Field(default=14)
    connection_judge_threshold: int = Field(default=2)  # min confidence (1=Low, 2=Med, 3=High)


settings = Settings()


def load_tickers() -> dict[str, dict[str, Any]]:
    """Load the ticker metadata file."""
    with TICKERS_FILE.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def get_ticker_meta(ticker: str) -> dict[str, Any]:
    tickers = load_tickers()
    if ticker not in tickers:
        raise ValueError(f"Unknown ticker {ticker!r}. Known: {list(tickers)}")
    return tickers[ticker]
