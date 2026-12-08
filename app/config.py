"""Application settings loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_name: str = "CarrierShield by VelaGrid"
    socrata_base_url: str = "https://data.transportation.gov/resource/az4n-8mr2.json"
    socrata_app_token: str = field(default="", repr=False)
    public_base_url: str = "https://deckme.io"
    database_path: str = "./data/carriershield.db"
    cache_ttl_hours: float = 12.0
    search_cache_ttl_hours: float = 1.0
    pro_checkout_url: str = ""
    ip_hash_salt: str = field(default="carriershield-velagrid-salt", repr=False)
    rate_limit_api_rpm: int = 60
    rate_limit_batch_rpm: int = 15
    rate_limit_leads_rpm: int = 5
    fmcsa_timeout_seconds: float = 15.0
    fmcsa_max_retries: int = 3
    trust_proxy_headers: bool = True
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Settings":
        base_url = os.getenv("PUBLIC_BASE_URL", "https://deckme.io").strip().rstrip("/")
        if not base_url:
            base_url = "https://deckme.io"
        return cls(
            socrata_base_url=os.getenv(
                "SOCRATA_BASE_URL",
                "https://data.transportation.gov/resource/az4n-8mr2.json",
            ).strip(),
            socrata_app_token=os.getenv("SOCRATA_APP_TOKEN", "").strip(),
            public_base_url=base_url,
            database_path=os.getenv("DATABASE_PATH", "./data/carriershield.db").strip()
            or "./data/carriershield.db",
            cache_ttl_hours=_env_float("CACHE_TTL_HOURS", 12.0),
            search_cache_ttl_hours=_env_float("SEARCH_CACHE_TTL_HOURS", 1.0),
            pro_checkout_url=os.getenv("PRO_CHECKOUT_URL", "").strip(),
            ip_hash_salt=os.getenv("IP_HASH_SALT", "carriershield-velagrid-salt").strip()
            or "carriershield-velagrid-salt",
            rate_limit_api_rpm=_env_int("RATE_LIMIT_API_RPM", 60),
            rate_limit_batch_rpm=_env_int("RATE_LIMIT_BATCH_RPM", 15),
            rate_limit_leads_rpm=_env_int("RATE_LIMIT_LEADS_RPM", 5),
            fmcsa_timeout_seconds=_env_float("FMCSA_TIMEOUT_SECONDS", 15.0),
            fmcsa_max_retries=_env_int("FMCSA_MAX_RETRIES", 3),
            trust_proxy_headers=_env_bool("TRUST_PROXY_HEADERS", True),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
