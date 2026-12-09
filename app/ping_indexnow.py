"""Submit CarrierShield URLs to IndexNow (Bing, Yandex, Seznam, Naver, ...).

    python -m app.ping_indexnow --from-db --limit 10000 [--dry-run]
    python -m app.ping_indexnow --urls https://carriershield.velagridlabs.com/carriers/TX

The key comes from INDEXNOW_KEY (or --key) and must also be served by the app at
https://{host}/{key}.txt, which the app does automatically when INDEXNOW_KEY is set.
Key values are never printed: logs and dry-run output show a redacted form.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import httpx

from app.config import INDEXNOW_KEY_RE, get_settings, load_env_file

logger = logging.getLogger("carriershield.ping_indexnow")

DEFAULT_HOST = "carriershield.velagridlabs.com"
DEFAULT_ENDPOINT = "https://api.indexnow.org/indexnow"
MAX_URLS_PER_REQUEST = 10_000
SUCCESS_STATUS = frozenset({200, 202})
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class IndexNowError(RuntimeError):
    """Invalid input or a submission the endpoint did not accept."""


def redact(text: str, key: str) -> str:
    """Replace every occurrence of the key in ``text``."""
    return text.replace(key, f"<key:{len(key)} chars>") if key else text


def validate_key(key: str | None) -> str:
    candidate = (key or "").strip()
    if not INDEXNOW_KEY_RE.fullmatch(candidate):
        raise IndexNowError(
            "IndexNow key missing or invalid: set INDEXNOW_KEY (or --key) to 8-128 "
            "characters of a-z, A-Z, 0-9 or '-'."
        )
    return candidate


def validate_host(host: str) -> str:
    candidate = (host or "").strip().lower()
    parts = urlsplit(f"https://{candidate}/")
    if not candidate or parts.hostname != candidate or any(c in candidate for c in "/@?#: "):
        raise IndexNowError("--host must be a bare host name such as carriershield.velagridlabs.com.")
    return candidate


def validate_endpoint(endpoint: str) -> str:
    """Only plain https:// endpoints; the key is posted in the body."""
    parts = urlsplit((endpoint or "").strip())
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise IndexNowError("--endpoint must be an https:// URL without credentials.")
    return endpoint.strip()


def validate_urls(urls: Iterable[str], host: str) -> list[str]:
    """Every URL must be https on the submitted host (IndexNow rejects others with 422)."""
    clean: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        url = raw.strip()
        if not url:
            continue
        parts = urlsplit(url)
        if parts.scheme != "https" or (parts.hostname or "").lower() != host or parts.username:
            raise IndexNowError(f"URL is not on https://{host}/: {url[:200]}")
        if url not in seen:
            seen.add(url)
            clean.append(url)
    return clean


def build_payloads(
    *,
    host: str,
    key: str,
    key_location: str,
    urls: list[str],
    batch_size: int = MAX_URLS_PER_REQUEST,
) -> list[dict[str, Any]]:
    """IndexNow JSON bodies, at most ``batch_size`` (<= 10,000) URLs each."""
    size = max(1, min(MAX_URLS_PER_REQUEST, int(batch_size)))
    return [
        {"host": host, "key": key, "keyLocation": key_location, "urlList": urls[i : i + size]}
        for i in range(0, len(urls), size)
    ]


def collect_db_urls(db_path: str, base_url: str, limit: int) -> list[str]:
    """Home, the state directory, every active hub, then cached carriers by USDOT."""
    from app.db import Database
    from app.pseo import STATE_NAMES

    db = Database(db_path)
    try:
        urls = [f"{base_url}/", f"{base_url}/carriers"]
        counts = db.get_state_counts()
        urls.extend(
            f"{base_url}/carriers/{code}"
            for code in sorted(counts)
            if code in STATE_NAMES and counts[code]["active"] > 0
        )
        remaining = max(0, limit - len(urls))
        urls.extend(f"{base_url}/carrier/{dot}" for dot in db.iter_carrier_dots(limit=remaining))
        return urls[: max(0, limit)]
    finally:
        db.close()


def submit(
    payloads: list[dict[str, Any]],
    *,
    endpoint: str,
    client: httpx.Client,
    max_retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """POST every batch; returns the number of URLs accepted. Raises on the first failure."""
    accepted = 0
    for index, payload in enumerate(payloads, start=1):
        key = payload["key"]
        for attempt in range(1, max(1, max_retries) + 1):
            try:
                response = client.post(
                    endpoint,
                    content=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
            except httpx.HTTPError as exc:
                if attempt < max_retries:
                    sleep(min(30.0, 2.0 * attempt))
                    continue
                raise IndexNowError(
                    f"batch {index}: endpoint unreachable ({type(exc).__name__})"
                ) from None
            if response.status_code in SUCCESS_STATUS:
                accepted += len(payload["urlList"])
                logger.info(
                    "batch %d/%d: HTTP %d, %d URLs accepted",
                    index, len(payloads), response.status_code, len(payload["urlList"]),
                )
                break
            if response.status_code in RETRYABLE_STATUS and attempt < max_retries:
                sleep(min(30.0, 2.0 * attempt))
                continue
            snippet = redact(response.text[:200].strip(), key)
            raise IndexNowError(
                f"batch {index}: HTTP {response.status_code}" + (f" ({snippet})" if snippet else "")
            )
    return accepted


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.ping_indexnow",
        description="Submit CarrierShield URLs to the IndexNow API.",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"site host (default {DEFAULT_HOST})")
    parser.add_argument("--key", default=None, help="IndexNow key (default: INDEXNOW_KEY env)")
    parser.add_argument("--key-location", default=None, help="key file URL (default https://{host}/{key}.txt)")
    parser.add_argument("--urls", nargs="+", default=[], metavar="URL", help="URLs to submit")
    parser.add_argument("--from-db", action="store_true", help="submit home, hubs and cached carrier pages")
    parser.add_argument("--db-path", default=None, help="SQLite file for --from-db (default: DATABASE_PATH)")
    parser.add_argument("--limit", type=int, default=MAX_URLS_PER_REQUEST, help="max URLs to submit (default 10000)")
    parser.add_argument("--batch-size", type=int, default=MAX_URLS_PER_REQUEST, help="URLs per request (max 10000)")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help=f"IndexNow endpoint (default {DEFAULT_ENDPOINT})")
    parser.add_argument("--timeout", type=float, default=30.0, help="request timeout in seconds")
    parser.add_argument("--dry-run", action="store_true", help="print the payload summary, send nothing")
    return parser


def _dry_run_report(payloads: list[dict[str, Any]], key: str, endpoint: str) -> str:
    preview = []
    for payload in payloads:
        preview.append(
            {
                "host": payload["host"],
                "key": redact(payload["key"], key),
                "keyLocation": redact(payload["keyLocation"], key),
                "urlCount": len(payload["urlList"]),
                "urlList": payload["urlList"][:5] + (["..."] if len(payload["urlList"]) > 5 else []),
            }
        )
    return json.dumps({"endpoint": endpoint, "requests": len(payloads), "payloads": preview}, indent=2)


def main(argv: list[str] | None = None, *, client: httpx.Client | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env_file()
    get_settings.cache_clear()
    settings = get_settings()
    raw_key = args.key if args.key is not None else os.getenv("INDEXNOW_KEY", "")
    try:
        host = validate_host(args.host)
        key = validate_key(raw_key)
        endpoint = validate_endpoint(args.endpoint)
        key_location = args.key_location or f"https://{host}/{key}.txt"
        if urlsplit(key_location).scheme != "https" or (urlsplit(key_location).hostname or "") != host:
            raise IndexNowError(f"--key-location must be an https:// URL on {host}.")
        if args.limit < 1:
            raise IndexNowError("--limit must be at least 1.")

        candidates = list(args.urls)
        if args.from_db:
            candidates.extend(
                collect_db_urls(args.db_path or settings.database_path, f"https://{host}", args.limit)
            )
        urls = validate_urls(candidates, host)[: args.limit]
        if not urls:
            raise IndexNowError("No URLs to submit: pass --urls and/or --from-db.")
        payloads = build_payloads(
            host=host, key=key, key_location=key_location, urls=urls, batch_size=args.batch_size
        )
    except IndexNowError as exc:
        logger.error("%s", redact(str(exc), (raw_key or "").strip()))
        return 2

    if args.dry_run:
        print(_dry_run_report(payloads, key, endpoint))
        logger.info("Dry run: %d URLs in %d request(s); nothing sent.", len(urls), len(payloads))
        return 0

    own_client = client is None
    http = client or httpx.Client(
        timeout=httpx.Timeout(args.timeout, connect=10.0),
        follow_redirects=False,
        headers={"User-Agent": "CarrierShield-VelaGrid/1.0 ping_indexnow"},
    )
    try:
        accepted = submit(payloads, endpoint=endpoint, client=http)
    except IndexNowError as exc:
        logger.error("IndexNow submission failed: %s", redact(str(exc), key))
        return 1
    finally:
        if own_client:
            http.close()
    logger.info("IndexNow accepted %d URLs in %d request(s).", accepted, len(payloads))
    return 0


if __name__ == "__main__":
    sys.exit(main())
