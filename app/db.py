"""SQLite storage layer (WAL mode) and in-memory token-bucket rate limiter."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


@dataclass(frozen=True)
class CachedCarrier:
    dot_number: str
    raw_record: dict[str, Any]
    fetched_at: float
    view_count: int
    stale: bool
    # Supplemental enrichment JSON (None for rows cached before the migration or
    # warmed by search results, which only carry census data).
    supplemental: dict[str, Any] | None = None
    supplemental_fetched_at: float | None = None


# Columns added after the first production release. ALTER TABLE ... ADD COLUMN keeps
# every pre-existing cached row readable; the new columns are simply NULL there.
_CARRIER_CACHE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("supplemental_json", "TEXT"),
    ("supplemental_fetched_at", "REAL"),
)


def _decode_supplemental(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) else None


class Database:
    """Thread-safe SQLite store with WAL mode for carrier cache, views, search cache, and leads."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._is_memory = db_path == ":memory:"
        self._lock = threading.Lock()
        self._mem_conn: sqlite3.Connection | None = None
        if not self._is_memory:
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._mem_conn is None:
                self._mem_conn = sqlite3.connect(
                    ":memory:",
                    timeout=5.0,
                    check_same_thread=False,
                )
                self._mem_conn.row_factory = sqlite3.Row
            return self._mem_conn
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            with self._lock:
                conn = self._connect()
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        else:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def init_db(self) -> None:
        with self._session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS carrier_cache (
                    dot_number TEXT PRIMARY KEY,
                    raw_json TEXT NOT NULL,
                    legal_name TEXT NOT NULL DEFAULT '',
                    dba_name TEXT NOT NULL DEFAULT '',
                    phy_state TEXT NOT NULL DEFAULT '',
                    status_code TEXT NOT NULL DEFAULT '',
                    risk_score INTEGER NOT NULL DEFAULT 0,
                    risk_level TEXT NOT NULL DEFAULT 'LOW',
                    fetched_at REAL NOT NULL,
                    view_count INTEGER NOT NULL DEFAULT 0,
                    last_viewed_at REAL
                );

                CREATE INDEX IF NOT EXISTS idx_carrier_cache_sitemap
                    ON carrier_cache (view_count DESC, fetched_at DESC);

                CREATE TABLE IF NOT EXISTS search_cache (
                    cache_key TEXT PRIMARY KEY,
                    results_json TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pro_leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL,
                    company TEXT NOT NULL DEFAULT '',
                    fleet_volume TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'homepage',
                    dot_number TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    ip_hash TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_pro_leads_created
                    ON pro_leads (created_at DESC);
                """
            )
            existing = {
                str(row["name"]) for row in conn.execute("PRAGMA table_info(carrier_cache)")
            }
            for column, col_type in _CARRIER_CACHE_MIGRATIONS:
                if column not in existing:
                    # Names come from the constant tuple above, never from input.
                    conn.execute(f"ALTER TABLE carrier_cache ADD COLUMN {column} {col_type}")

    def close(self) -> None:
        with self._lock:
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None

    def get_cached_carrier(
        self,
        dot_number: str,
        *,
        ttl_seconds: float,
        allow_stale: bool = False,
    ) -> CachedCarrier | None:
        now = time.time()
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT dot_number, raw_json, fetched_at, view_count,
                       supplemental_json, supplemental_fetched_at
                FROM carrier_cache
                WHERE dot_number = ?
                """,
                (dot_number,),
            ).fetchone()
        if row is None:
            return None
        fetched_at = float(row["fetched_at"])
        is_stale = (now - fetched_at) > ttl_seconds
        if is_stale and not allow_stale:
            return None
        return CachedCarrier(
            dot_number=row["dot_number"],
            raw_record=json.loads(row["raw_json"]),
            fetched_at=fetched_at,
            view_count=int(row["view_count"]),
            stale=is_stale,
            supplemental=_decode_supplemental(row["supplemental_json"]),
            supplemental_fetched_at=(
                float(row["supplemental_fetched_at"])
                if row["supplemental_fetched_at"] is not None
                else None
            ),
        )

    def get_cached_carriers_bulk(
        self,
        dot_numbers: list[str],
        *,
        ttl_seconds: float,
    ) -> dict[str, CachedCarrier]:
        if not dot_numbers:
            return {}
        now = time.time()
        placeholders = ",".join("?" for _ in dot_numbers)
        with self._session() as conn:
            rows = conn.execute(
                f"""
                SELECT dot_number, raw_json, fetched_at, view_count,
                       supplemental_json, supplemental_fetched_at
                FROM carrier_cache
                WHERE dot_number IN ({placeholders})
                """,
                tuple(dot_numbers),
            ).fetchall()
        results: dict[str, CachedCarrier] = {}
        for row in rows:
            fetched_at = float(row["fetched_at"])
            is_stale = (now - fetched_at) > ttl_seconds
            if not is_stale:
                results[row["dot_number"]] = CachedCarrier(
                    dot_number=row["dot_number"],
                    raw_record=json.loads(row["raw_json"]),
                    fetched_at=fetched_at,
                    view_count=int(row["view_count"]),
                    stale=False,
                    supplemental=_decode_supplemental(row["supplemental_json"]),
                    supplemental_fetched_at=(
                        float(row["supplemental_fetched_at"])
                        if row["supplemental_fetched_at"] is not None
                        else None
                    ),
                )
        return results

    def upsert_carrier_cache(
        self,
        *,
        dot_number: str,
        raw_record: dict[str, Any],
        legal_name: str,
        dba_name: str,
        phy_state: str,
        status_code: str,
        risk_score: int,
        risk_level: str,
        fetched_at: float | None = None,
        supplemental: dict[str, Any] | None = None,
        supplemental_fetched_at: float | None = None,
    ) -> float:
        """Insert or refresh a census row.

        Passing ``supplemental=None`` (search warming, batch) keeps whatever enrichment
        is already cached for the carrier instead of wiping it.
        """
        ts = fetched_at if fetched_at is not None else time.time()
        raw_json = json.dumps(raw_record, separators=(",", ":"), ensure_ascii=True)
        supp_json = (
            json.dumps(supplemental, separators=(",", ":"), ensure_ascii=True)
            if supplemental is not None
            else None
        )
        supp_ts = (
            (supplemental_fetched_at if supplemental_fetched_at is not None else ts)
            if supplemental is not None
            else None
        )
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO carrier_cache (
                    dot_number, raw_json, legal_name, dba_name, phy_state,
                    status_code, risk_score, risk_level, fetched_at,
                    supplemental_json, supplemental_fetched_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dot_number) DO UPDATE SET
                    raw_json = excluded.raw_json,
                    legal_name = excluded.legal_name,
                    dba_name = excluded.dba_name,
                    phy_state = excluded.phy_state,
                    status_code = excluded.status_code,
                    risk_score = excluded.risk_score,
                    risk_level = excluded.risk_level,
                    fetched_at = excluded.fetched_at,
                    supplemental_json = COALESCE(
                        excluded.supplemental_json, carrier_cache.supplemental_json
                    ),
                    supplemental_fetched_at = COALESCE(
                        excluded.supplemental_fetched_at, carrier_cache.supplemental_fetched_at
                    )
                """,
                (
                    dot_number,
                    raw_json,
                    legal_name,
                    dba_name,
                    phy_state,
                    status_code,
                    risk_score,
                    risk_level,
                    ts,
                    supp_json,
                    supp_ts,
                ),
            )
        return ts

    def update_supplemental(
        self,
        dot_number: str,
        *,
        supplemental: dict[str, Any],
        supplemental_fetched_at: float,
        risk_score: int | None = None,
        risk_level: str | None = None,
    ) -> None:
        """Attach enrichment to an existing cached row without touching census freshness."""
        supp_json = json.dumps(supplemental, separators=(",", ":"), ensure_ascii=True)
        with self._session() as conn:
            conn.execute(
                """
                UPDATE carrier_cache
                SET supplemental_json = ?,
                    supplemental_fetched_at = ?,
                    risk_score = COALESCE(?, risk_score),
                    risk_level = COALESCE(?, risk_level)
                WHERE dot_number = ?
                """,
                (supp_json, supplemental_fetched_at, risk_score, risk_level, dot_number),
            )

    def record_carrier_view(self, dot_number: str) -> None:
        now = time.time()
        with self._session() as conn:
            conn.execute(
                """
                UPDATE carrier_cache
                SET view_count = view_count + 1, last_viewed_at = ?
                WHERE dot_number = ?
                """,
                (now, dot_number),
            )

    def get_sitemap_carriers(self, limit: int = 5000) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT dot_number, fetched_at, last_viewed_at, view_count
                FROM carrier_cache
                ORDER BY view_count DESC, fetched_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "dot_number": row["dot_number"],
                "fetched_at": float(row["fetched_at"]),
                "last_viewed_at": float(row["last_viewed_at"])
                if row["last_viewed_at"] is not None
                else None,
                "view_count": int(row["view_count"]),
            }
            for row in rows
        ]

    def get_cached_search(
        self,
        cache_key: str,
        *,
        ttl_seconds: float,
    ) -> list[dict[str, Any]] | None:
        now = time.time()
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT results_json, fetched_at
                FROM search_cache
                WHERE cache_key = ?
                """,
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        if (now - float(row["fetched_at"])) > ttl_seconds:
            return None
        return json.loads(row["results_json"])

    def upsert_search_cache(
        self,
        cache_key: str,
        results: list[dict[str, Any]],
        *,
        max_age_seconds: float = 3600.0,
        max_rows: int = 2000,
    ) -> None:
        now = time.time()
        payload = json.dumps(results, separators=(",", ":"), ensure_ascii=True)
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO search_cache (cache_key, results_json, fetched_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    results_json = excluded.results_json,
                    fetched_at = excluded.fetched_at
                """,
                (cache_key, payload, now),
            )
            # Keys come from arbitrary user input, so bound the table on disk.
            conn.execute(
                "DELETE FROM search_cache WHERE fetched_at < ?",
                (now - max_age_seconds,),
            )
            conn.execute(
                """
                DELETE FROM search_cache WHERE cache_key IN (
                    SELECT cache_key FROM search_cache
                    ORDER BY fetched_at DESC LIMIT -1 OFFSET ?
                )
                """,
                (max_rows,),
            )

    def insert_pro_lead(
        self,
        *,
        email: str,
        company: str,
        fleet_volume: str,
        source: str,
        dot_number: str,
        ip_hash: str,
    ) -> int:
        created_at = datetime.now(timezone.utc).isoformat()
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO pro_leads (
                    email, company, fleet_volume, source, dot_number, created_at, ip_hash
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (email, company, fleet_volume, source, dot_number, created_at, ip_hash),
            )
            return int(cur.lastrowid)

    def count_leads(self) -> int:
        with self._session() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM pro_leads").fetchone()
            return int(row["cnt"]) if row else 0

    def health_check(self) -> tuple[bool, int]:
        try:
            with self._session() as conn:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM carrier_cache").fetchone()
                return True, int(row["cnt"]) if row else 0
        except sqlite3.Error:
            return False, 0


def hash_ip(ip: str, salt: str) -> str:
    """Return a non-reversible salted SHA-256 hex digest of a client IP."""
    digest = hashlib.sha256(f"{salt}:{ip}".encode("utf-8")).hexdigest()
    return digest[:32]


class TokenBucketRateLimiter:
    """Thread-safe in-memory token bucket rate limiter with bounded key growth."""

    def __init__(self, max_entries: int = 10_000) -> None:
        self._max_entries = max_entries
        self._buckets: OrderedDict[tuple[str, str], tuple[float, float]] = OrderedDict()
        self._lock = threading.Lock()

    def check(self, bucket: str, client_key: str, rpm: int) -> tuple[bool, int, int]:
        """Consume 1 token if available.

        Returns (allowed, remaining_tokens, retry_after_seconds).
        """
        capacity = max(1, rpm)
        refill_per_sec = capacity / 60.0
        now = time.monotonic()
        key = (bucket, client_key)

        with self._lock:
            # LRU eviction: O(1), hard memory bound, and a flood of new keys can
            # never reset the buckets of clients that are still active.
            if key in self._buckets:
                self._buckets.move_to_end(key)
            else:
                while len(self._buckets) >= self._max_entries:
                    self._buckets.popitem(last=False)

            tokens, last_ts = self._buckets.get(key, (float(capacity), now))
            elapsed = max(0.0, now - last_ts)
            tokens = min(float(capacity), tokens + elapsed * refill_per_sec)

            if tokens >= 1.0:
                tokens -= 1.0
                self._buckets[key] = (tokens, now)
                return True, int(tokens), 0

            needed = 1.0 - tokens
            retry_after = max(1, int(needed / refill_per_sec) + 1)
            self._buckets[key] = (tokens, now)
            return False, 0, retry_after

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
