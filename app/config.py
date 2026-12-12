"""Application settings loaded from environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import lru_cache

SOCRATA_RESOURCE_ROOT = "https://data.transportation.gov/resource"
DEFAULT_INSURANCE_URL = f"{SOCRATA_RESOURCE_ROOT}/c5y8-a4uz.json"
DEFAULT_REVOCATIONS_URL = f"{SOCRATA_RESOURCE_ROOT}/wb4f-neki.json"
DEFAULT_CRASHES_URL = f"{SOCRATA_RESOURCE_ROOT}/aayw-vxb3.json"
DEFAULT_OOS_URL = f"{SOCRATA_RESOURCE_ROOT}/p2mt-9ige.json"
DEFAULT_AUTHORITY_URL = f"{SOCRATA_RESOURCE_ROOT}/inys-ebih.json"
DEFAULT_AUTHORITY_HISTORY_URL = f"{SOCRATA_RESOURCE_ROOT}/yu5v-wbh6.json"


# IndexNow spec: 8-128 characters from a-z, A-Z, 0-9 and "-".
INDEXNOW_KEY_RE = re.compile(r"^[A-Za-z0-9-]{8,128}$")
DEFAULT_SITEMAP_SHARD_SIZE = 5000
# sitemaps.org protocol hard limit per <urlset>.
MAX_SITEMAP_SHARD_SIZE = 50_000
# Only these keys are read from a local .env by the CLIs; real env vars always win.
ENV_FILE_KEYS: frozenset[str] = frozenset(
    {
        "SOCRATA_APP_TOKEN",
        "SOCRATA_BASE_URL",
        "DATABASE_PATH",
        "PUBLIC_BASE_URL",
        "INDEXNOW_KEY",
        "LINKAGE_HUB_FANOUT",
    }
)


def load_env_file(path: str = ".env", keys: frozenset[str] = ENV_FILE_KEYS) -> list[str]:
    """Copy allow-listed KEY=VALUE pairs from a dotenv file into os.environ.

    Used by the command-line tools (the server gets its env from Docker). Existing
    environment variables are never overridden. Returns the names that were set,
    never their values.
    """
    loaded: list[str] = []
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return loaded
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        name = name.strip()
        if name.startswith("export "):
            name = name[len("export ") :].strip()
        if name not in keys or os.environ.get(name, "").strip():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if value:
            os.environ[name] = value
            loaded.append(name)
    return loaded


def normalize_indexnow_key(raw: str | None) -> str:
    """Return the key when it satisfies the IndexNow format, otherwise ''."""
    candidate = (raw or "").strip()
    return candidate if INDEXNOW_KEY_RE.fullmatch(candidate) else ""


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


def _env_https_url(name: str, default: str) -> str:
    """Operator-supplied dataset URL; anything that is not plain https falls back to the default."""
    raw = (os.getenv(name) or "").strip()
    if not raw or not raw.startswith("https://") or any(ch.isspace() for ch in raw):
        return default
    return raw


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
    public_base_url: str = "https://carriershield.velagridlabs.com"
    database_path: str = "./data/carriershield.db"
    cache_ttl_hours: float = 12.0
    search_cache_ttl_hours: float = 1.0
    ip_hash_salt: str = field(default="carriershield-velagrid-salt", repr=False)
    rate_limit_api_rpm: int = 60
    rate_limit_batch_rpm: int = 15
    rate_limit_leads_rpm: int = 5
    fmcsa_timeout_seconds: float = 15.0
    fmcsa_max_retries: int = 3
    trust_proxy_headers: bool = True
    log_level: str = "INFO"
    # Supplemental FMCSA datasets fetched in parallel on single-carrier lookups.
    socrata_insurance_url: str = DEFAULT_INSURANCE_URL
    socrata_revocations_url: str = DEFAULT_REVOCATIONS_URL
    socrata_crashes_url: str = DEFAULT_CRASHES_URL
    socrata_oos_url: str = DEFAULT_OOS_URL
    socrata_authority_url: str = DEFAULT_AUTHORITY_URL
    socrata_authority_history_url: str = DEFAULT_AUTHORITY_HISTORY_URL
    supplemental_enabled: bool = True
    supplemental_timeout_seconds: float = 6.0
    # How soon a dataset that was unavailable on the last lookup is retried.
    supplemental_retry_seconds: float = 300.0
    # Batch screening: carriers enriched at once, and the wall-clock budget for the whole
    # batch: docket and census lookups with their retries, then every supplemental check.
    # Rows that miss it are marked incomplete. (The name predates the census being inside.)
    batch_supplemental_concurrency: int = 5
    batch_supplemental_deadline_seconds: float = 20.0
    # pSEO: carrier URLs per /sitemaps/carriers-{page}.xml shard.
    sitemap_shard_size: int = DEFAULT_SITEMAP_SHARD_SIZE
    # IndexNow ownership key served at /{key}.txt ('' disables the route).
    indexnow_key: str = field(default="", repr=False)
    # T-028: append-only snapshot history and the shared-contact linkage index.
    history_enabled: bool = True
    linkage_enabled: bool = True
    # An identifier shared by more than this many USDOT records is a shared hub
    # (compliance / process agent, factoring company) and is never used as a link.
    linkage_hub_fanout: int = 6

    @classmethod
    def from_env(cls) -> "Settings":
        base_url = os.getenv("PUBLIC_BASE_URL", "https://carriershield.velagridlabs.com").strip().rstrip("/")
        if not base_url:
            base_url = "https://carriershield.velagridlabs.com"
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
            ip_hash_salt=os.getenv("IP_HASH_SALT", "carriershield-velagrid-salt").strip()
            or "carriershield-velagrid-salt",
            rate_limit_api_rpm=_env_int("RATE_LIMIT_API_RPM", 60),
            rate_limit_batch_rpm=_env_int("RATE_LIMIT_BATCH_RPM", 15),
            rate_limit_leads_rpm=_env_int("RATE_LIMIT_LEADS_RPM", 5),
            fmcsa_timeout_seconds=_env_float("FMCSA_TIMEOUT_SECONDS", 15.0),
            fmcsa_max_retries=_env_int("FMCSA_MAX_RETRIES", 3),
            trust_proxy_headers=_env_bool("TRUST_PROXY_HEADERS", True),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
            socrata_insurance_url=_env_https_url("SOCRATA_INSURANCE_URL", DEFAULT_INSURANCE_URL),
            socrata_revocations_url=_env_https_url(
                "SOCRATA_REVOCATIONS_URL", DEFAULT_REVOCATIONS_URL
            ),
            socrata_crashes_url=_env_https_url("SOCRATA_CRASHES_URL", DEFAULT_CRASHES_URL),
            socrata_oos_url=_env_https_url("SOCRATA_OOS_URL", DEFAULT_OOS_URL),
            socrata_authority_url=_env_https_url("SOCRATA_AUTHORITY_URL", DEFAULT_AUTHORITY_URL),
            socrata_authority_history_url=_env_https_url(
                "SOCRATA_AUTHORITY_HISTORY_URL", DEFAULT_AUTHORITY_HISTORY_URL
            ),
            supplemental_enabled=_env_bool("SUPPLEMENTAL_ENABLED", True),
            supplemental_timeout_seconds=_env_float("SUPPLEMENTAL_TIMEOUT_SECONDS", 6.0),
            supplemental_retry_seconds=_env_float("SUPPLEMENTAL_RETRY_SECONDS", 300.0),
            batch_supplemental_concurrency=max(
                1, min(20, _env_int("BATCH_SUPPLEMENTAL_CONCURRENCY", 5))
            ),
            batch_supplemental_deadline_seconds=max(
                1.0, _env_float("BATCH_SUPPLEMENTAL_DEADLINE_SECONDS", 20.0)
            ),
            sitemap_shard_size=max(
                1,
                min(
                    MAX_SITEMAP_SHARD_SIZE,
                    _env_int("SITEMAP_SHARD_SIZE", DEFAULT_SITEMAP_SHARD_SIZE),
                ),
            ),
            indexnow_key=normalize_indexnow_key(os.getenv("INDEXNOW_KEY")),
            history_enabled=_env_bool("HISTORY_ENABLED", True),
            linkage_enabled=_env_bool("LINKAGE_ENABLED", True),
            linkage_hub_fanout=max(2, min(100, _env_int("LINKAGE_HUB_FANOUT", 6))),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
