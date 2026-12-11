"""Bulk-build the shared-contact (chameleon) linkage index.

    python -m app.linkage_index --census-csv census.csv [--oos-csv oos.csv]
    python -m app.linkage_index --from-cache
    python -m app.linkage_index --stats

Sources, in the order they run:

``--census-csv PATH``  The FMCSA census bulk export (az4n-8mr2, ~4.54M rows; JSON field
                       names in any case, e.g. ``DOT_NUMBER``, ``PHONE``, ``EMAIL_ADDRESS``,
                       ``PHY_STREET``, ``CARRIER_MAILING_STREET``). Read as a stream and
                       written ``--chunk`` rows per transaction, so memory stays flat
                       whatever the file size.
``--from-cache``       Every row of the local carrier cache (lookups, batch rows and
                       pSEO seeding), with out-of-service / revoked flags taken from
                       its cached supplemental data.
``--oos-csv PATH``     A p2mt-9ige export (``DOT_NUMBER``, ``RESCIND_DATE``): marks indexed
                       carriers with an unrescinded order as out of service, and carriers
                       whose orders are all rescinded as not. Two streaming passes.

Re-running is idempotent: each carrier's keys are replaced, never duplicated, and
flags that a source does not know are left as they were.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
from dataclasses import dataclass
from typing import Any, Iterator

from app.config import get_settings, load_env_file
from app.db import Database
from app.fmcsa import entity_flags, load_supplemental
from app.linkage import DEFAULT_HUB_FANOUT, EntityRow, entity_from_record, lower_keys, set_entity_flags, write_entities

logger = logging.getLogger("carriershield.linkage_index")

DEFAULT_CHUNK = 5000
MIN_CHUNK = 100
MAX_CHUNK = 50_000
# Census rows carry long free-text columns; allow them without unbounded growth.
csv.field_size_limit(1 << 20)


@dataclass
class IndexStats:
    rows_read: int = 0
    entities_written: int = 0
    rows_skipped: int = 0
    keys_written: int = 0
    oos_flagged: int = 0
    oos_cleared: int = 0
    elapsed_seconds: float = 0.0


def _chunks(rows: Iterator[EntityRow | None], size: int, stats: IndexStats) -> Iterator[list[EntityRow]]:
    batch: list[EntityRow] = []
    for row in rows:
        stats.rows_read += 1
        if row is None:
            stats.rows_skipped += 1
            continue
        batch.append(row)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _write(db: Database, rows: Iterator[EntityRow | None], *, source: str, chunk: int, stats: IndexStats) -> None:
    for batch in _chunks(rows, chunk, stats):
        with db.session() as conn:
            stats.entities_written += write_entities(conn, batch, source=source)
        stats.keys_written += sum(len(r.keys) for r in batch)
        if stats.entities_written % (chunk * 20) < chunk:
            logger.info("%s: %d carriers indexed (%d rows read)", source, stats.entities_written, stats.rows_read)


def iter_census_csv(path: str) -> Iterator[EntityRow | None]:
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as handle:
        for record in csv.DictReader(handle):
            yield entity_from_record(record)


def iter_cache(db: Database, page: int = 1000) -> Iterator[EntityRow | None]:
    last = 0
    while True:
        with db.session() as conn:
            rows = conn.execute(
                "SELECT rowid, raw_json, supplemental_json FROM carrier_cache "
                "WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (last, page),
            ).fetchall()
        if not rows:
            return
        for row in rows:
            last = int(row["rowid"])
            try:
                raw = json.loads(row["raw_json"])
            except (TypeError, ValueError):
                yield None
                continue
            supp = None
            if row["supplemental_json"]:
                try:
                    supp = load_supplemental(json.loads(row["supplemental_json"]))
                except (TypeError, ValueError):
                    supp = None
            oos, revoked = entity_flags(supp)
            yield entity_from_record(raw, oos_in_effect=oos, revoked=revoked) if isinstance(raw, dict) else None


def _oos_rows(path: str) -> Iterator[tuple[str, bool]]:
    """(dot, order_in_effect) per p2mt-9ige row."""
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as handle:
        for record in csv.DictReader(handle):
            rec = lower_keys(record)
            dot = str(rec.get("dot_number") or "").strip()
            if dot.endswith(".0"):
                dot = dot[:-2]
            if not dot.isascii() or not dot.isdigit() or len(dot) > 9:
                continue
            yield dot.lstrip("0") or "0", not str(rec.get("rescind_date") or "").strip()


def apply_oos_csv(db: Database, path: str, *, chunk: int, stats: IndexStats) -> None:
    # Pass 1 clears every listed carrier, pass 2 flags any unrescinded order, so a
    # carrier with both rescinded and active orders ends up flagged.
    for in_effect in (False, True):
        pending: list[tuple[str, bool | None, bool | None]] = []
        for dot, active in _oos_rows(path):
            if in_effect and not active:
                continue
            pending.append((dot, in_effect, None))
            if len(pending) >= chunk:
                with db.session() as conn:
                    changed = set_entity_flags(conn, pending)
                if in_effect:
                    stats.oos_flagged += changed
                pending = []
        if pending:
            with db.session() as conn:
                changed = set_entity_flags(conn, pending)
            if in_effect:
                stats.oos_flagged += changed
    with db.session() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM linkage_entities WHERE oos_in_effect = 0").fetchone()
    stats.oos_cleared = int(row["n"]) if row else 0


def index_stats(db: Database, hub_fanout: int) -> dict[str, Any]:
    with db.session() as conn:
        entities = conn.execute("SELECT COUNT(*) AS n FROM linkage_entities").fetchone()["n"]
        by_kind = {
            r["kind"]: int(r["n"])
            for r in conn.execute("SELECT kind, COUNT(*) AS n FROM linkage_keys GROUP BY kind")
        }
        hubs = {
            r["kind"]: int(r["n"])
            for r in conn.execute(
                "SELECT kind, COUNT(*) AS n FROM (SELECT kind, value FROM linkage_keys "
                "GROUP BY kind, value HAVING COUNT(DISTINCT dot_number) > ?) GROUP BY kind",
                (hub_fanout,),
            )
        }
        flagged = conn.execute(
            "SELECT SUM(oos_in_effect = 1) AS oos, SUM(revoked = 1) AS revoked FROM linkage_entities"
        ).fetchone()
    return {
        "entities": int(entities),
        "keys_by_kind": by_kind,
        "shared_hubs_over_fanout": hubs,
        "hub_fanout": hub_fanout,
        "oos_in_effect": int(flagged["oos"] or 0),
        "revoked": int(flagged["revoked"] or 0),
    }


def _peak_rss_mb() -> float | None:
    try:
        import resource
    except ImportError:  # pragma: no cover - non-POSIX
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024, 1)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.linkage_index",
        description="Build the CarrierShield shared-contact linkage index.",
    )
    parser.add_argument("--census-csv", default=None, help="FMCSA census CSV export to index (streamed)")
    parser.add_argument("--from-cache", action="store_true", help="index every cached carrier")
    parser.add_argument("--oos-csv", default=None, help="p2mt-9ige CSV export to set out-of-service flags")
    parser.add_argument("--chunk", type=int, default=DEFAULT_CHUNK,
                        help=f"rows per SQLite transaction ({MIN_CHUNK}-{MAX_CHUNK}, default {DEFAULT_CHUNK})")
    parser.add_argument("--stats", action="store_true", help="print index statistics as JSON")
    parser.add_argument("--db-path", default=None, help="SQLite file (default: DATABASE_PATH)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not (args.census_csv or args.from_cache or args.oos_csv or args.stats):
        logger.error("Nothing to do: pass --census-csv, --from-cache, --oos-csv and/or --stats.")
        return 2
    if not MIN_CHUNK <= args.chunk <= MAX_CHUNK:
        logger.error("--chunk must be between %d and %d.", MIN_CHUNK, MAX_CHUNK)
        return 2
    load_env_file()
    get_settings.cache_clear()
    settings = get_settings()
    db = Database(args.db_path or settings.database_path)
    stats = IndexStats()
    started = time.monotonic()
    try:
        if args.census_csv:
            _write(db, iter_census_csv(args.census_csv), source="census_csv", chunk=args.chunk, stats=stats)
        if args.from_cache:
            _write(db, iter_cache(db), source="cache", chunk=args.chunk, stats=stats)
        if args.oos_csv:
            apply_oos_csv(db, args.oos_csv, chunk=args.chunk, stats=stats)
        stats.elapsed_seconds = round(time.monotonic() - started, 2)
        logger.info(
            "Done: %d rows read, %d carriers indexed, %d skipped, %d keys, %d OOS flagged, %.1fs, peak RSS %s MB.",
            stats.rows_read, stats.entities_written, stats.rows_skipped, stats.keys_written,
            stats.oos_flagged, stats.elapsed_seconds, _peak_rss_mb(),
        )
        if args.stats:
            print(json.dumps(index_stats(db, settings.linkage_hub_fanout or DEFAULT_HUB_FANOUT), sort_keys=True))
    except OSError as exc:
        logger.error("Could not read input: %s", exc)
        return 1
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
