"""Refresh tracked carriers and record what changed (append-only snapshot history).

    python -m app.snapshot_refresh [--source tracked|cached] [--limit 500]
                                   [--dot 264184 --dot 3919006] [--chunk 20]
                                   [--pause 1.0] [--db-path PATH]

``tracked`` (default) walks every USDOT that already has an observation; ``cached``
walks the carrier cache (e.g. pSEO-seeded rows) and starts their history. Carriers are
processed in ascending USDOT order, ``--chunk`` at a time (one census IN-list query,
then the full supplemental suite with the batch concurrency and deadline settings).

Each carrier gets one observation stamped with the run time. Only values that changed
since the last known observation create a snapshot and change events; a dataset that
did not answer on this run is left out of the snapshot, so an outage is never recorded
as a transition. Nothing earlier than a carrier's first observation is ever written.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from dataclasses import dataclass

import httpx

from app.config import get_settings, load_env_file
from app.db import Database
from app.fmcsa import FMCSAClient, FMCSAUpstreamError, FMCSAValidationError, validate_dot_number
from app.history import HistoryStore

logger = logging.getLogger("carriershield.snapshot_refresh")

MAX_CHUNK = 20
MAX_LIMIT = 1_000_000


@dataclass
class RefreshStats:
    carriers: int = 0
    observed: int = 0
    snapshots: int = 0
    transitions: int = 0
    adverse: int = 0
    not_found: int = 0
    failed_chunks: int = 0
    elapsed_seconds: float = 0.0


def _select_dots(db: Database, source: str, limit: int) -> list[str]:
    if source == "cached":
        return list(db.iter_carrier_dots(limit=limit))
    dots: list[str] = []
    store = HistoryStore(db)
    after = -1
    while len(dots) < limit:
        page = store.tracked_dots(limit=min(1000, limit - len(dots)), after=after)
        if not page:
            break
        dots.extend(page)
        after = int(page[-1])
    return dots


async def refresh(
    client: FMCSAClient,
    dots: list[str],
    *,
    chunk: int = MAX_CHUNK,
    pause_seconds: float = 0.0,
) -> RefreshStats:
    stats = RefreshStats()
    started = time.monotonic()
    size = max(1, min(MAX_CHUNK, chunk))
    for start in range(0, len(dots), size):
        part = dots[start : start + size]
        try:
            results = await client.refresh_carriers(part)
        except FMCSAUpstreamError as exc:
            stats.failed_chunks += 1
            logger.warning("Census unavailable for %d carriers starting at USDOT %s: %s", len(part), part[0], exc)
            continue
        for dot in part:
            counts = results.get(dot, {})
            stats.carriers += 1
            stats.not_found += counts.get("not_found", 0)
            stats.observed += counts.get("observed", 0)
            stats.snapshots += counts.get("snapshot", 0)
            stats.transitions += counts.get("transitions", 0)
            stats.adverse += counts.get("adverse", 0)
            if counts.get("transitions"):
                logger.info(
                    "USDOT %s: %d transition(s), %d adverse", dot, counts["transitions"], counts.get("adverse", 0)
                )
        if pause_seconds and start + size < len(dots):
            await asyncio.sleep(pause_seconds)
    stats.elapsed_seconds = round(time.monotonic() - started, 2)
    return stats


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.snapshot_refresh",
        description="Re-check tracked FMCSA carriers and record observed changes.",
    )
    parser.add_argument("--source", choices=("tracked", "cached"), default="tracked",
                        help="tracked = already-observed USDOTs (default); cached = every cached carrier")
    parser.add_argument("--dot", action="append", default=[], help="refresh only this USDOT (repeatable)")
    parser.add_argument("--limit", type=int, default=500, help="max carriers this run (default 500)")
    parser.add_argument("--chunk", type=int, default=MAX_CHUNK, help=f"carriers per census query (1-{MAX_CHUNK})")
    parser.add_argument("--pause", type=float, default=1.0, help="seconds between chunks (default 1.0)")
    parser.add_argument("--db-path", default=None, help="SQLite file (default: DATABASE_PATH)")
    return parser


def main(argv: list[str] | None = None, *, http_client: httpx.AsyncClient | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not 1 <= args.limit <= MAX_LIMIT:
        logger.error("--limit must be between 1 and %d.", MAX_LIMIT)
        return 2
    try:
        explicit = [validate_dot_number(d) for d in args.dot]
    except FMCSAValidationError as exc:
        logger.error("--dot: %s", exc)
        return 2

    load_env_file()
    get_settings.cache_clear()
    settings = get_settings()
    if not settings.history_enabled:
        logger.error("HISTORY_ENABLED is off; nothing would be recorded.")
        return 2
    db = Database(args.db_path or settings.database_path)
    dots = explicit[: args.limit] or _select_dots(db, args.source, args.limit)
    logger.info(
        "Refreshing %d carriers (%s); Socrata app token %s.",
        len(dots), "explicit" if explicit else args.source,
        "configured" if settings.socrata_app_token else "not set (anonymous, throttled)",
    )

    async def run() -> RefreshStats:
        client = FMCSAClient(settings, db, http_client=http_client)
        try:
            return await refresh(client, dots, chunk=args.chunk, pause_seconds=max(0.0, args.pause))
        finally:
            await client.aclose()

    try:
        stats = asyncio.run(run())
    finally:
        db.close()
    logger.info(
        "Done: %d carriers, %d new observations, %d new snapshots, %d transitions (%d adverse), "
        "%d not found, %d failed chunks, %.1fs.",
        stats.carriers, stats.observed, stats.snapshots, stats.transitions, stats.adverse,
        stats.not_found, stats.failed_chunks, stats.elapsed_seconds,
    )
    return 1 if stats.failed_chunks and not stats.observed else 0


if __name__ == "__main__":
    sys.exit(main())
