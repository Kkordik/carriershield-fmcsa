"""Seed the carrier cache with active interstate carriers for programmatic SEO.

    python -m app.seed_pseo --limit 25000 [--batch-size 1000] [--state TX]
                            [--min-power-units 1] [--dry-run] [--db-path PATH]

Pages through the live FMCSA census dataset (az4n-8mr2) with keyset pagination on
``dot_number`` and upserts every page into SQLite in its own short transaction, so
only one page of records (at most ``--batch-size``) is ever held in memory. That keeps
the run well inside a 256 MB container even for 25k+ carriers.

Cached supplemental enrichment (insurance, revocations, crashes) is never overwritten;
when it exists, the stored risk score is recomputed with it so seeding never
downgrades an enriched score to a census-only one.

Each page is also checked against unrescinded federal out-of-service orders
(p2mt-9ige, chunked IN-list queries) so a state hub never lists a carrier under a
live OOS order as LOW. If that check fails, the page is stored census-only as before
and a warning is logged. ``--skip-oos`` turns the check off.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx
from pydantic import ValidationError

from app.config import Settings, get_settings, load_env_file
from app.db import Database
from app.fmcsa import (
    DOT_RE,
    FMCSAValidationError,
    build_carrier_response,
    load_supplemental,
    parse_oos_rows,
    stored_risk_level,
    validate_state_code,
)
from app.models import SupplementalData

logger = logging.getLogger("carriershield.seed_pseo")

DEFAULT_LIMIT = 25_000
DEFAULT_BATCH_SIZE = 1000
MIN_BATCH_SIZE = 50
MAX_BATCH_SIZE = 5000
MAX_LIMIT = 2_000_000
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_BACKOFF_SECONDS = 60.0
# USDOTs per p2mt-9ige IN-list request (keeps the GET URL around 2 KB).
OOS_CHUNK = 150
OOS_ROW_LIMIT = 5000

Fetcher = Callable[[dict[str, str]], list[dict[str, Any]]]


class SeedError(RuntimeError):
    """The census API could not be read after all retries."""


@dataclass
class SeedStats:
    pages: int = 0
    fetched: int = 0
    upserted: int = 0
    skipped: int = 0
    oos_in_effect: int = 0
    oos_pages_unchecked: int = 0
    preserved_supplemental: int = 0
    last_dot: int = 0
    elapsed_seconds: float = 0.0


def build_page_params(
    *,
    batch_size: int,
    after_dot: int,
    state: str | None = None,
    min_power_units: int | None = None,
) -> dict[str, str]:
    """SoQL for one keyset page. Every interpolated value is validated/int-cast first."""
    clauses = [
        "status_code = 'A'",
        "carrier_operation = 'A'",
        f"dot_number > {int(after_dot)}",
    ]
    if state:
        clean_state = validate_state_code(state)
        if clean_state:
            clauses.append(f"phy_state = '{clean_state}'")
    if min_power_units is not None and int(min_power_units) > 0:
        # power_units is a text column in az4n-8mr2; cast so "10" > "9".
        clauses.append(f"power_units::number >= {int(min_power_units)}")
    return {
        "$where": " AND ".join(clauses),
        "$order": "dot_number ASC",
        "$limit": str(int(batch_size)),
    }


class SocrataCensusFetcher:
    """GET one census page with polite retries on 429/5xx and network errors."""

    def __init__(
        self,
        settings: Settings,
        *,
        url: str | None = None,
        client: httpx.Client | None = None,
        max_retries: int = 5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.url = url or settings.socrata_base_url
        self.max_retries = max(1, max_retries)
        self._sleep = sleep
        self._owns_client = client is None
        headers = {
            "Accept": "application/json",
            "User-Agent": "CarrierShield-VelaGrid/1.0 seed_pseo (+https://carriershield.velagridlabs.com)",
        }
        if settings.socrata_app_token:
            headers["X-App-Token"] = settings.socrata_app_token
        self._client = client or httpx.Client(
            headers=headers,
            timeout=httpx.Timeout(60.0, connect=10.0),
            follow_redirects=False,
        )
        if client is not None and settings.socrata_app_token:
            self._client.headers.setdefault("X-App-Token", settings.socrata_app_token)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        delay = min(MAX_BACKOFF_SECONDS, 1.5 * (2 ** (attempt - 1)))
        if retry_after and retry_after.strip().isdigit():
            delay = min(MAX_BACKOFF_SECONDS, max(delay, float(retry_after.strip())))
        return delay

    def __call__(self, params: dict[str, str]) -> list[dict[str, Any]]:
        for attempt in range(1, self.max_retries + 1):
            try:
                response = self._client.get(self.url, params=params)
            except httpx.HTTPError as exc:
                if attempt >= self.max_retries:
                    raise SeedError(f"FMCSA census unreachable ({type(exc).__name__}).") from exc
                delay = self._backoff(attempt, None)
                logger.warning(
                    "Census network error %s (attempt %d/%d); retrying in %.1fs",
                    type(exc).__name__, attempt, self.max_retries, delay,
                )
                self._sleep(delay)
                continue

            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise SeedError("FMCSA census returned invalid JSON.") from exc
                if not isinstance(payload, list):
                    raise SeedError("FMCSA census returned an unexpected payload shape.")
                return payload

            if response.status_code in RETRYABLE_STATUS and attempt < self.max_retries:
                delay = self._backoff(attempt, response.headers.get("Retry-After"))
                logger.warning(
                    "Census HTTP %d (attempt %d/%d); retrying in %.1fs",
                    response.status_code, attempt, self.max_retries, delay,
                )
                self._sleep(delay)
                continue
            raise SeedError(f"FMCSA census returned HTTP {response.status_code}.")
        raise SeedError("FMCSA census retries exhausted.")  # pragma: no cover


def _row_dot(raw: dict[str, Any]) -> str | None:
    text = str(raw.get("dot_number") or "").strip()
    if not DOT_RE.match(text):
        return None
    return text.lstrip("0") or None


def fetch_active_oos(fetch: Fetcher, dots: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Unrescinded p2mt-9ige orders for ``dots`` (validated digits), grouped by USDOT."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for start in range(0, len(dots), OOS_CHUNK):
        chunk = [d for d in dots[start : start + OOS_CHUNK] if DOT_RE.match(d)]
        if not chunk:
            continue
        in_list = ",".join(f"'{d}'" for d in chunk)
        rows = fetch(
            {
                "$select": "dot_number,oos_date,oos_reason,status,rescind_date",
                "$where": f"rescind_date IS NULL AND dot_number in ({in_list})",
                "$limit": str(OOS_ROW_LIMIT),
            }
        )
        for row in rows:
            if isinstance(row, dict):
                dot = _row_dot(row)
                if dot:
                    grouped.setdefault(dot, []).append(row)
    return grouped


def prepare_batch(
    rows: list[dict[str, Any]],
    existing_supplemental: dict[str, dict[str, Any]],
    *,
    fetched_at: float,
    active_oos: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """Turn raw census rows into upsert rows. Returns (rows, skipped, enriched).

    ``active_oos`` (None = not checked) only feeds the stored risk tier; it is never
    written as cached enrichment, so the carrier page still runs its full live check.
    """
    prepared: list[dict[str, Any]] = []
    skipped = 0
    enriched = 0
    for raw in rows:
        dot = _row_dot(raw)
        if dot is None or not isinstance(raw, dict):
            skipped += 1
            continue
        supplemental = load_supplemental(existing_supplemental.get(dot))
        risk_supp = supplemental
        if active_oos is not None and (
            supplemental is None or supplemental.out_of_service.status != "ok"
        ):
            risk_supp = (supplemental or SupplementalData()).model_copy(deep=True)
            risk_supp.out_of_service = parse_oos_rows(active_oos.get(dot, []), dot)
        try:
            resp = build_carrier_response(
                raw, cached=False, fetched_at=fetched_at, supplemental=risk_supp
            )
        except (ValidationError, ValueError, TypeError):
            skipped += 1
            continue
        if supplemental is not None:
            enriched += 1
        prepared.append(
            {
                "dot_number": resp.carrier.dot_number,
                "raw_record": raw,
                "legal_name": resp.carrier.legal_name,
                "dba_name": resp.carrier.dba_name or "",
                "phy_state": resp.carrier.phy_state or "",
                "status_code": resp.carrier.status_code,
                "risk_score": resp.risk.score,
                "risk_level": stored_risk_level(resp),
            }
        )
    return prepared, skipped, enriched


def seed(
    *,
    fetch: Fetcher,
    db: Database | None,
    limit: int = DEFAULT_LIMIT,
    batch_size: int = DEFAULT_BATCH_SIZE,
    state: str | None = None,
    min_power_units: int | None = None,
    start_after: int = 0,
    dry_run: bool = False,
    pause_seconds: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    oos_fetch: Fetcher | None = None,
) -> SeedStats:
    """Page through the census and upsert each page; never buffers more than one page."""
    if not dry_run and db is None:
        raise ValueError("A database is required unless dry_run=True.")
    started = time.monotonic()
    stats = SeedStats(last_dot=max(0, int(start_after)))
    remaining = max(0, int(limit))
    batch_size = max(MIN_BATCH_SIZE, min(MAX_BATCH_SIZE, int(batch_size)))

    while remaining > 0:
        page_size = min(batch_size, remaining)
        params = build_page_params(
            batch_size=page_size,
            after_dot=stats.last_dot,
            state=state,
            min_power_units=min_power_units,
        )
        rows = fetch(params)
        stats.pages += 1
        if not rows:
            break
        page_rows = len(rows)
        stats.fetched += page_rows

        numeric_dots = [int(dot) for dot in (_row_dot(r) for r in rows if isinstance(r, dict)) if dot]
        if not numeric_dots or max(numeric_dots) <= stats.last_dot:
            # The keyset cursor cannot advance; stop instead of looping forever.
            logger.warning("Census page did not advance past USDOT %d; stopping.", stats.last_dot)
            stats.skipped += page_rows
            break
        stats.last_dot = max(numeric_dots)

        now = time.time()
        existing = {} if db is None else db.get_supplemental_bulk([str(d) for d in numeric_dots])
        active_oos: dict[str, list[dict[str, Any]]] | None = None
        if oos_fetch is not None:
            try:
                active_oos = fetch_active_oos(oos_fetch, [str(d) for d in numeric_dots])
                stats.oos_in_effect += len(active_oos)
            except SeedError as exc:
                stats.oos_pages_unchecked += 1
                logger.warning("OOS check unavailable for this page (%s); stored census-only.", exc)
        prepared, skipped, enriched = prepare_batch(
            rows, existing, fetched_at=now, active_oos=active_oos
        )
        stats.skipped += skipped
        stats.preserved_supplemental += enriched
        if not dry_run and db is not None:
            stats.upserted += db.upsert_carriers_bulk(prepared, fetched_at=now)
        remaining -= page_rows
        logger.info(
            "page %d: %d rows (last USDOT %d) · total %d/%d%s",
            stats.pages, page_rows, stats.last_dot, stats.fetched, limit,
            " · dry-run" if dry_run else "",
        )
        # Drop references before the next page so peak memory stays one page.
        del rows, prepared, existing, numeric_dots
        if page_rows < page_size:
            break  # short page: the dataset is exhausted for this filter
        if remaining > 0 and pause_seconds > 0:
            sleep(pause_seconds)

    stats.elapsed_seconds = round(time.monotonic() - started, 2)
    return stats


def _peak_rss_mb() -> float | None:
    try:
        import resource
    except ImportError:  # pragma: no cover - non-POSIX
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports KiB, macOS bytes.
    return round(peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024, 1)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.seed_pseo",
        description="Seed active interstate FMCSA carriers into the CarrierShield cache.",
    )
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="max carriers to fetch (default 25000)")
    parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
        help=f"rows per Socrata page and SQLite transaction ({MIN_BATCH_SIZE}-{MAX_BATCH_SIZE}, default {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument("--state", default=None, help="only carriers whose physical state is this 2-letter code")
    parser.add_argument("--min-power-units", type=int, default=None, help="only carriers with at least N power units")
    parser.add_argument("--start-after", type=int, default=0, help="resume after this USDOT number")
    parser.add_argument("--pause", type=float, default=0.5, help="seconds to wait between pages (default 0.5)")
    parser.add_argument("--max-retries", type=int, default=5, help="attempts per page on 429/5xx/network errors")
    parser.add_argument("--db-path", default=None, help="SQLite file (default: DATABASE_PATH)")
    parser.add_argument("--dry-run", action="store_true", help="fetch and parse, but write nothing")
    parser.add_argument(
        "--skip-oos", action="store_true",
        help="do not check p2mt-9ige out-of-service orders (stored tiers become census-only)",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    fetcher: Fetcher | None = None,
    oos_fetcher: Fetcher | None = None,
) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.limit < 1 or args.limit > MAX_LIMIT:
        logger.error("--limit must be between 1 and %d.", MAX_LIMIT)
        return 2
    if not MIN_BATCH_SIZE <= args.batch_size <= MAX_BATCH_SIZE:
        logger.error("--batch-size must be between %d and %d.", MIN_BATCH_SIZE, MAX_BATCH_SIZE)
        return 2
    state = None
    if args.state:
        try:
            state = validate_state_code(args.state)
        except FMCSAValidationError:
            logger.error("--state must be a valid 2-letter state code.")
            return 2
    if args.min_power_units is not None and args.min_power_units < 0:
        logger.error("--min-power-units must be >= 0.")
        return 2

    load_env_file()
    get_settings.cache_clear()
    settings = get_settings()
    db_path = args.db_path or settings.database_path
    logger.info(
        "Seeding up to %d carriers (batch %d%s%s) into %s; Socrata app token %s.",
        args.limit, args.batch_size,
        f", state {state}" if state else "",
        f", >= {args.min_power_units} power units" if args.min_power_units else "",
        "(dry run, no writes)" if args.dry_run else db_path,
        "configured" if settings.socrata_app_token else "not set (anonymous, throttled)",
    )

    own_fetcher = None
    own_oos = None
    if fetcher is None:
        own_fetcher = SocrataCensusFetcher(settings, max_retries=args.max_retries)
        fetcher = own_fetcher
        if oos_fetcher is None and not args.skip_oos:
            own_oos = SocrataCensusFetcher(
                settings, url=settings.socrata_oos_url, max_retries=args.max_retries
            )
            oos_fetcher = own_oos
    if args.skip_oos:
        oos_fetcher = None
    db = None if args.dry_run else Database(db_path)
    try:
        stats = seed(
            fetch=fetcher,
            db=db,
            limit=args.limit,
            batch_size=args.batch_size,
            state=state,
            min_power_units=args.min_power_units,
            start_after=args.start_after,
            dry_run=args.dry_run,
            pause_seconds=max(0.0, args.pause),
            oos_fetch=oos_fetcher,
        )
    except SeedError as exc:
        logger.error("Seeding stopped: %s", exc)
        return 1
    finally:
        if own_fetcher is not None:
            own_fetcher.close()
        if own_oos is not None:
            own_oos.close()
        if db is not None:
            db.close()

    logger.info(
        "Done: %d pages, %d fetched, %d upserted, %d skipped, %d kept enrichment, "
        "%d under an OOS order, %d pages without OOS check, last USDOT %d, %.1fs, peak RSS %s MB.",
        stats.pages, stats.fetched, stats.upserted, stats.skipped,
        stats.preserved_supplemental, stats.oos_in_effect, stats.oos_pages_unchecked,
        stats.last_dot, stats.elapsed_seconds,
        _peak_rss_mb(),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
