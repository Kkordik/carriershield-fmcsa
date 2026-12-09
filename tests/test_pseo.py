"""T-005 pSEO: census seeder, sharded sitemaps, state hubs and IndexNow."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app import ping_indexnow, seed_pseo
from app.config import Settings, normalize_indexnow_key
from app.db import Database
from app.main import create_app
from app.pseo import HUB_PAGE_SIZE, normalize_state_code, parse_page_number

BASE = "https://carriershield.velagridlabs.com"
NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
KEY = "0123456789abcdef0123456789abcdef"
# Retired hosts/handles that must never appear in output (assembled so the
# literals themselves never appear in the repository).
FORBIDDEN_MARKERS = ("deck" + "me.io", "Kk" + "ordik")


def assert_no_forbidden(text: str) -> None:
    lowered = text.lower()
    for marker in FORBIDDEN_MARKERS:
        assert marker.lower() not in lowered, marker


def make_record(
    dot: int,
    *,
    state: str = "TX",
    units: int = 5,
    status: str = "A",
    operation: str = "A",
    name: str | None = None,
    city: str = "AUSTIN",
) -> dict[str, Any]:
    return {
        "dot_number": str(dot),
        "legal_name": name or f"CARRIER {dot} LLC",
        "status_code": status,
        "carrier_operation": operation,
        "classdef": "AUTHORIZED FOR HIRE",
        "phy_street": "100 MAIN ST",
        "phy_city": city,
        "phy_state": state,
        "phy_zip": "78701",
        "phone": "5125550100",
        "email_address": "ops@example-carrier.com",
        "power_units": str(units),
        "truck_units": str(units),
        "total_drivers": str(units),
        "mcs150_date": "20260601",
        "add_date": "20150101",
    }


def seed_rows(db: Database, records: list[dict[str, Any]]) -> None:
    prepared, skipped, _ = seed_pseo.prepare_batch(records, {}, fetched_at=time.time())
    assert skipped == 0
    db.upsert_carriers_bulk(prepared)


def make_client(db: Database, **overrides: Any) -> TestClient:
    settings = Settings(
        public_base_url=BASE,
        database_path=":memory:",
        rate_limit_api_rpm=1000,
        **overrides,
    )
    return TestClient(create_app(settings=settings, db=db))


def parse_xml(text: str) -> ET.Element:
    return ET.fromstring(text.encode("utf-8"))


SUPPLEMENTAL_OK = {
    "insurance": {"status": "ok", "bipd_on_file": True, "filings": []},
    "revocations": {"status": "ok", "orders": []},
    "crashes": {"status": "ok", "total_crashes": 0},
    "fetched_at": 1_700_000_000.0,
}


# =============================================================================
# Database: migration, derived columns, bulk upsert
# =============================================================================


class TestDatabasePseo:
    def test_legacy_rows_are_backfilled_and_indexed(self, tmp_path: Path) -> None:
        path = tmp_path / "legacy.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE carrier_cache (
                dot_number TEXT PRIMARY KEY, raw_json TEXT NOT NULL,
                legal_name TEXT NOT NULL DEFAULT '', dba_name TEXT NOT NULL DEFAULT '',
                phy_state TEXT NOT NULL DEFAULT '', status_code TEXT NOT NULL DEFAULT '',
                risk_score INTEGER NOT NULL DEFAULT 0, risk_level TEXT NOT NULL DEFAULT 'LOW',
                fetched_at REAL NOT NULL, view_count INTEGER NOT NULL DEFAULT 0, last_viewed_at REAL
            );
            """
        )
        for dot, units in ((10, 3), (9, 40), (100, "1,200")):
            rec = make_record(dot, units=0)
            rec["power_units"] = str(units)
            conn.execute(
                "INSERT INTO carrier_cache (dot_number, raw_json, legal_name, phy_state, status_code, fetched_at, view_count) "
                "VALUES (?, ?, ?, 'tx', 'A', ?, 4)",
                (str(dot), json.dumps(rec), rec["legal_name"], time.time()),
            )
        conn.commit()
        conn.close()

        db = Database(str(path))
        with db._session() as c:  # noqa: SLF001 - inspecting the migrated schema
            rows = c.execute(
                "SELECT dot_number, dot_int, power_units, phy_state, phy_city, carrier_operation, view_count "
                "FROM carrier_cache ORDER BY dot_int"
            ).fetchall()
            indexes = {r["name"] for r in c.execute("PRAGMA index_list(carrier_cache)")}
        assert [(r["dot_int"], r["power_units"]) for r in rows] == [(9, 40), (10, 3), (100, 1200)]
        assert {r["phy_state"] for r in rows} == {"TX"}
        assert {r["carrier_operation"] for r in rows} == {"A"}
        assert all(r["view_count"] == 4 for r in rows)
        assert {"idx_carrier_cache_dot_int", "idx_carrier_cache_state_hub"} <= indexes
        # Re-opening is a no-op migration.
        Database(str(path)).close()

    def test_bulk_upsert_preserves_supplemental_and_views(self) -> None:
        db = Database(":memory:")
        rec = make_record(264184, units=10)
        db.upsert_carrier_cache(
            dot_number="264184", raw_record=rec, legal_name="OLD NAME", dba_name="",
            phy_state="TX", status_code="A", risk_score=0, risk_level="LOW",
            supplemental=SUPPLEMENTAL_OK, supplemental_fetched_at=123.0,
        )
        db.record_carrier_view("264184")
        refreshed = dict(rec, legal_name="NEW NAME", power_units="99")
        seed_rows(db, [refreshed])
        cached = db.get_cached_carrier("264184", ttl_seconds=3600)
        assert cached is not None
        assert cached.raw_record["legal_name"] == "NEW NAME"
        assert cached.supplemental == SUPPLEMENTAL_OK
        assert cached.supplemental_fetched_at == 123.0
        assert cached.view_count == 1
        assert db.get_state_carriers("TX", limit=5, offset=0)[0]["power_units"] == 99

    def test_state_counts_refresh_after_writes(self) -> None:
        db = Database(":memory:")
        seed_rows(db, [make_record(1, state="TX"), make_record(2, state="CA", operation="C")])
        assert db.get_state_counts() == {
            "TX": {"active": 1, "interstate": 1},
            "CA": {"active": 1, "interstate": 0},
        }
        seed_rows(db, [make_record(3, state="TX"), make_record(4, state="TX", status="I")])
        assert db.get_state_counts()["TX"] == {"active": 2, "interstate": 2}

    def test_sitemap_shards_are_numeric_and_bounded(self) -> None:
        db = Database(":memory:")
        seed_rows(db, [make_record(d) for d in (100, 9, 10, 2, 1000)])
        assert db.count_sitemap_carriers() == 5
        assert [d for d, _ in db.get_sitemap_shard(1, 2)] == ["2", "9"]
        assert [d for d, _ in db.get_sitemap_shard(2, 2)] == ["10", "100"]
        assert [d for d, _ in db.get_sitemap_shard(3, 2)] == ["1000"]
        assert db.get_sitemap_shard(4, 2) == []
        assert len(db.get_sitemap_shard_lastmods(2)) == 3
        assert list(db.iter_carrier_dots(limit=4, batch_size=3)) == ["2", "9", "10", "100"]


# =============================================================================
# Seeder
# =============================================================================


class FakeCensus:
    """Keyset-aware fake of the az4n-8mr2 endpoint."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = sorted(records, key=lambda r: int(r["dot_number"]))
        self.calls: list[dict[str, str]] = []

    def __call__(self, params: dict[str, str]) -> list[dict[str, Any]]:
        self.calls.append(dict(params))
        after = int(re.search(r"dot_number > (\d+)", params["$where"]).group(1))
        limit = int(params["$limit"])
        state = re.search(r"phy_state = '([A-Z]{2})'", params["$where"])
        rows = [
            r for r in self.records
            if int(r["dot_number"]) > after and (not state or r["phy_state"] == state.group(1))
        ]
        return rows[:limit]


class TestSeeder:
    def test_page_params_are_safe_keyset_soql(self) -> None:
        params = seed_pseo.build_page_params(batch_size=500, after_dot=1018, state="tx", min_power_units=5)
        assert params["$order"] == "dot_number ASC"
        assert params["$limit"] == "500"
        assert params["$where"] == (
            "status_code = 'A' AND carrier_operation = 'A' AND dot_number > 1018 "
            "AND phy_state = 'TX' AND power_units::number >= 5"
        )
        with pytest.raises(Exception):
            seed_pseo.build_page_params(batch_size=10, after_dot=0, state="T' OR 1=1")

    def test_batched_upsert_never_exceeds_batch_size(self) -> None:
        db = Database(":memory:")
        census = FakeCensus([make_record(d, units=d % 7) for d in range(1, 251)])
        sizes: list[int] = []
        original = db.upsert_carriers_bulk

        def spy(rows: list[dict[str, Any]], **kw: Any) -> int:
            sizes.append(len(rows))
            return original(rows, **kw)

        db.upsert_carriers_bulk = spy  # type: ignore[method-assign]
        stats = seed_pseo.seed(fetch=census, db=db, limit=230, batch_size=60, pause_seconds=0)
        assert stats.fetched == 230 and stats.upserted == 230 and stats.pages == 4
        assert sizes == [60, 60, 60, 50]
        assert [int(c["$limit"]) for c in census.calls] == [60, 60, 60, 50]
        afters = [int(re.search(r"dot_number > (\d+)", c["$where"]).group(1)) for c in census.calls]
        assert afters == [0, 60, 120, 180]
        assert db.count_sitemap_carriers() == 230

    def test_stops_on_short_page_and_honours_state(self) -> None:
        db = Database(":memory:")
        records = [make_record(d, state="TX" if d % 2 else "CA") for d in range(1, 41)]
        census = FakeCensus(records)
        stats = seed_pseo.seed(fetch=census, db=db, limit=1000, batch_size=50, state="TX", pause_seconds=0)
        assert stats.fetched == 20 and stats.pages == 1
        assert set(db.get_state_counts()) == {"TX"}

    def test_preserves_supplemental_and_scores_with_it(self) -> None:
        from app.fmcsa import build_carrier_response, load_supplemental

        db = Database(":memory:")
        rec = make_record(3336264, units=4)
        crashes = {
            **SUPPLEMENTAL_OK,
            "crashes": {"status": "ok", "total_crashes": 3, "fatal_crashes": 1, "fatalities": 1,
                        "injury_crashes": 1, "nonfatal_injury_crashes": 1},
        }
        db.upsert_carrier_cache(
            dot_number="3336264", raw_record=rec, legal_name=rec["legal_name"], dba_name="",
            phy_state="TX", status_code="A", risk_score=0, risk_level="LOW",
            supplemental=crashes, supplemental_fetched_at=50.0,
        )
        enriched_score = build_carrier_response(rec, cached=False, supplemental=load_supplemental(crashes)).risk.score
        census_score = build_carrier_response(rec, cached=False).risk.score
        assert enriched_score > census_score

        stats = seed_pseo.seed(fetch=FakeCensus([rec]), db=db, limit=10, batch_size=50, pause_seconds=0)
        assert stats.preserved_supplemental == 1 and stats.upserted == 1
        cached = db.get_cached_carrier("3336264", ttl_seconds=3600)
        assert cached is not None and cached.supplemental == crashes
        assert cached.supplemental_fetched_at == 50.0
        assert db.get_state_carriers("TX", limit=1, offset=0)[0]["risk_score"] == enriched_score

    def test_dry_run_writes_nothing(self) -> None:
        db = Database(":memory:")
        stats = seed_pseo.seed(
            fetch=FakeCensus([make_record(d) for d in range(1, 11)]),
            db=db, limit=10, batch_size=50, dry_run=True, pause_seconds=0,
        )
        assert stats.fetched == 10 and stats.upserted == 0
        assert db.count_sitemap_carriers() == 0

    def test_bad_rows_are_skipped_and_stalled_cursor_stops(self) -> None:
        db = Database(":memory:")
        rows = [make_record(5), {"dot_number": "abc"}, {"legal_name": "no dot"}]
        stats = seed_pseo.seed(fetch=lambda p: rows, db=db, limit=100, batch_size=50, pause_seconds=0)
        assert stats.upserted == 1 and stats.skipped == 2
        calls: list[int] = []

        def stuck(params: dict[str, str]) -> list[dict[str, Any]]:
            calls.append(1)
            return [make_record(5)] * 50

        stats = seed_pseo.seed(fetch=stuck, db=db, limit=1000, batch_size=50, start_after=5, pause_seconds=0)
        assert len(calls) == 1 and stats.upserted == 0

    def _fetcher(self, handler: Any, **kw: Any) -> tuple[seed_pseo.SocrataCensusFetcher, list[float]]:
        sleeps: list[float] = []
        client = httpx.Client(transport=httpx.MockTransport(handler))
        settings = Settings(socrata_app_token="seed-secret-token")
        return seed_pseo.SocrataCensusFetcher(settings, client=client, sleep=sleeps.append, **kw), sleeps

    def test_fetcher_retries_429_with_retry_after_then_succeeds(self) -> None:
        responses = [
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(503),
            httpx.Response(200, json=[make_record(1)]),
        ]
        seen_tokens: list[str | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_tokens.append(request.headers.get("X-App-Token"))
            return responses.pop(0)

        fetcher, sleeps = self._fetcher(handler, max_retries=5)
        rows = fetcher(seed_pseo.build_page_params(batch_size=10, after_dot=0))
        assert len(rows) == 1
        assert sleeps == [7.0, 3.0]
        assert seen_tokens == ["seed-secret-token"] * 3

    def test_fetcher_gives_up_and_never_retries_4xx(self, caplog: pytest.LogCaptureFixture) -> None:
        fetcher, sleeps = self._fetcher(lambda r: httpx.Response(500), max_retries=3)
        with pytest.raises(seed_pseo.SeedError, match="HTTP 500"):
            fetcher({"$limit": "1"})
        assert len(sleeps) == 2
        fetcher, sleeps = self._fetcher(lambda r: httpx.Response(400), max_retries=3)
        with pytest.raises(seed_pseo.SeedError, match="HTTP 400"):
            fetcher({"$limit": "1"})
        assert sleeps == []

        def boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("timeout", request=request)

        fetcher, sleeps = self._fetcher(boom, max_retries=2)
        with pytest.raises(seed_pseo.SeedError, match="ConnectTimeout"):
            fetcher({"$limit": "1"})
        assert len(sleeps) == 1
        assert "seed-secret-token" not in caplog.text

    def test_cli_main(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        db_path = tmp_path / "seed.sqlite"
        census = FakeCensus([make_record(d, state="IL") for d in range(1, 31)])
        code = seed_pseo.main(
            ["--limit", "25", "--batch-size", "50", "--pause", "0", "--db-path", str(db_path)],
            fetcher=census,
        )
        assert code == 0
        db = Database(str(db_path))
        assert db.get_state_counts() == {"IL": {"active": 25, "interstate": 25}}
        db.close()
        assert seed_pseo.main(["--batch-size", "10"], fetcher=census) == 2
        assert seed_pseo.main(["--state", "QQ"], fetcher=census) == 2

        def failing(params: dict[str, str]) -> list[dict[str, Any]]:
            raise seed_pseo.SeedError("FMCSA census returned HTTP 503.")

        assert seed_pseo.main(["--db-path", str(db_path), "--pause", "0"], fetcher=failing) == 1


# =============================================================================
# Sitemaps & robots
# =============================================================================


class TestSitemaps:
    def test_index_core_and_shards(self) -> None:
        db = Database(":memory:")
        seed_rows(db, [make_record(d, state="TX" if d < 5 else "CA") for d in (1, 2, 3, 4, 10, 20, 300)])
        seed_rows(db, [make_record(77, state="WY", status="I")])
        with make_client(db, sitemap_shard_size=3) as client:
            index = client.get("/sitemap-index.xml")
            assert index.status_code == 200
            assert index.headers["content-type"].startswith("application/xml")
            assert "default-src 'none'" in index.headers["content-security-policy"]
            root = parse_xml(index.text)
            assert root.tag == "{http://www.sitemaps.org/schemas/sitemap/0.9}sitemapindex"
            locs = [el.text for el in root.findall("sm:sitemap/sm:loc", NS)]
            # 8 cached carriers / 3 per shard = 3 shards.
            assert locs == [
                f"{BASE}/sitemaps/core.xml",
                f"{BASE}/sitemaps/carriers-1.xml",
                f"{BASE}/sitemaps/carriers-2.xml",
                f"{BASE}/sitemaps/carriers-3.xml",
            ]
            assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", el.text or "") for el in root.findall("sm:sitemap/sm:lastmod", NS))

            core = parse_xml(client.get("/sitemaps/core.xml").text)
            core_locs = [el.text for el in core.findall("sm:url/sm:loc", NS)]
            assert core_locs[:2] == [f"{BASE}/", f"{BASE}/carriers"]
            assert f"{BASE}/carriers/TX" in core_locs and f"{BASE}/carriers/CA" in core_locs
            assert f"{BASE}/carriers/WY" not in core_locs  # no active carriers

            shard_dots = []
            for page, expected in ((1, 3), (2, 3), (3, 2)):
                resp = client.get(f"/sitemaps/carriers-{page}.xml")
                assert resp.status_code == 200
                assert "default-src 'none'" in resp.headers["content-security-policy"]
                urls = parse_xml(resp.text).findall("sm:url", NS)
                assert len(urls) == expected
                shard_dots += [u.find("sm:loc", NS).text.rsplit("/", 1)[1] for u in urls]
            assert shard_dots == ["1", "2", "3", "4", "10", "20", "77", "300"]

            for bad in ("4", "0", "-1", "01", "abc", "1.5", "9999999"):
                assert client.get(f"/sitemaps/carriers-{bad}.xml").status_code == 404, bad
            for path in ("/sitemap-index.xml", "/sitemaps/core.xml", "/sitemaps/carriers-1.xml"):
                body = client.get(path).text
                assert_no_forbidden(body)
                assert all(loc.startswith(BASE) for loc in re.findall(r"<loc>([^<]+)</loc>", body))

    def test_default_shard_size_is_5000(self) -> None:
        db = Database(":memory:")
        seed_rows(db, [make_record(d) for d in range(1, 5002)])
        with make_client(db) as client:
            locs = [el.text for el in parse_xml(client.get("/sitemap-index.xml").text).findall("sm:sitemap/sm:loc", NS)]
            assert locs[1:] == [f"{BASE}/sitemaps/carriers-1.xml", f"{BASE}/sitemaps/carriers-2.xml"]
            first = parse_xml(client.get("/sitemaps/carriers-1.xml").text).findall("sm:url", NS)
            second = parse_xml(client.get("/sitemaps/carriers-2.xml").text).findall("sm:url", NS)
            assert len(first) == 5000 and len(second) == 1
            assert second[0].find("sm:loc", NS).text == f"{BASE}/carrier/5001"
            assert client.get("/sitemaps/carriers-3.xml").status_code == 404

    def test_empty_cache_and_legacy_sitemap(self) -> None:
        db = Database(":memory:")
        with make_client(db) as client:
            locs = [el.text for el in parse_xml(client.get("/sitemap-index.xml").text).findall("sm:sitemap/sm:loc", NS)]
            assert locs == [f"{BASE}/sitemaps/core.xml"]
            assert client.get("/sitemaps/carriers-1.xml").status_code == 404
            legacy = parse_xml(client.get("/sitemap.xml").text)
            legacy_locs = [el.text for el in legacy.findall("sm:url/sm:loc", NS)]
            assert f"{BASE}/carriers" in legacy_locs and f"{BASE}/" in legacy_locs

    def test_robots_advertises_sitemap_index(self) -> None:
        with make_client(Database(":memory:")) as client:
            robots = client.get("/robots.txt").text
        assert "Sitemap: https://carriershield.velagridlabs.com/sitemap-index.xml" in robots
        assert "Sitemap: https://carriershield.velagridlabs.com/sitemap.xml" in robots
        assert "User-agent: *" in robots and "Disallow: /api/v1/leads" in robots
        assert_no_forbidden(robots)


# =============================================================================
# State hubs
# =============================================================================


def _assert_strict_page(resp: httpx.Response) -> str:
    assert resp.status_code == 200
    csp = resp.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "style-src 'self'" in csp and "unsafe-inline" not in csp
    html = resp.text
    assert not re.search(r"\sstyle\s*=", html, re.I)
    for tag in re.findall(r"<script\b[^>]*>", html):
        assert " src=" in tag or 'type="application/ld+json"' in tag, tag
    assert re.search(r'<link rel="stylesheet" href="/static/styles\.css\?v=[0-9a-f]{10}">', html)
    assert_no_forbidden(html)
    return html


def _jsonld(html: str) -> list[Any]:
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    assert blocks
    return [json.loads(b) for b in blocks]


class TestStateHubs:
    def test_directory_lists_states_with_counts(self) -> None:
        db = Database(":memory:")
        seed_rows(db, [make_record(d, state="TX") for d in range(1, 4)] + [make_record(9, state="CA")])
        with make_client(db) as client:
            html = _assert_strict_page(client.get("/carriers"))
        assert '<link rel="canonical" href="https://carriershield.velagridlabs.com/carriers">' in html
        assert 'href="/carriers/TX"' in html and 'href="/carriers/CA"' in html
        assert 'href="/carriers/WY"' not in html  # empty states are not linked
        assert "Texas" in html and "Puerto Rico" in html
        assert "3 active" in html
        types = {block[0]["@type"] for block in _jsonld(html)} | {block[1]["@type"] for block in _jsonld(html)}
        assert {"BreadcrumbList", "CollectionPage"} <= types

    def test_state_hub_pagination_and_ordering(self) -> None:
        db = Database(":memory:")
        records = [make_record(1000 + i, state="TX", units=(i * 37) % 120) for i in range(120)]
        records.append(make_record(5, state="TX", units=500, status="I"))  # inactive: excluded
        records.append(make_record(6, state="OK", units=900))
        seed_rows(db, records)
        expected = sorted(
            (r for r in records if r["phy_state"] == "TX" and r["status_code"] == "A"),
            key=lambda r: (-int(r["power_units"]), int(r["dot_number"])),
        )
        seen: list[str] = []
        with make_client(db) as client:
            for page, size in ((1, 50), (2, 50), (3, 20)):
                url = "/carriers/TX" if page == 1 else f"/carriers/TX?page={page}"
                html = _assert_strict_page(client.get(url))
                canonical = f"{BASE}/carriers/TX" + ("" if page == 1 else f"?page={page}")
                assert f'<link rel="canonical" href="{canonical}">' in html
                dots = re.findall(r'class="hub-name" href="/carrier/(\d+)"', html)
                assert len(dots) == size
                seen += dots
                assert f"Page {page} / 3" in html
            assert seen == [r["dot_number"] for r in expected]
            assert "5" not in seen and "6" not in seen

            for bad in ("4", "0", "-2", "abc", "02"):
                assert client.get(f"/carriers/TX?page={bad}").status_code == 404, bad

            redirect = client.get("/carriers/tx?page=2", follow_redirects=False)
            assert redirect.status_code == 301 and redirect.headers["location"] == "/carriers/TX?page=2"
            redirect = client.get("/carriers/Tx", follow_redirects=False)
            assert redirect.status_code == 301 and redirect.headers["location"] == "/carriers/TX"

    def test_state_hub_header_search_breadcrumbs_and_jsonld(self) -> None:
        db = Database(":memory:")
        seed_rows(db, [make_record(264184, state="WI", units=9866, city="GREEN BAY"),
                       make_record(11, state="WI", units=2, operation="C")])
        with make_client(db) as client:
            html = _assert_strict_page(client.get("/carriers/WI"))
        assert "<title>Wisconsin Trucking Companies" in html
        assert '<meta name="description" content="2 active FMCSA motor carriers based in Wisconsin (WI)' in html
        assert '<meta name="robots"' not in html
        assert '<nav class="crumbs" aria-label="Breadcrumb"><a href="/">Lookup</a>' in html
        assert '<a href="/carriers">Carriers</a>' in html
        assert '<form action="/search" method="get"' in html
        assert '<option value="WI" selected>' in html
        assert 'href="/carrier/264184"' in html and "Green Bay" in html
        assert ">9,866 <" in html
        assert html.index("/carrier/264184") < html.index("/carrier/11\"")
        blocks = _jsonld(html)[0]
        crumbs = next(b for b in blocks if b["@type"] == "BreadcrumbList")
        assert crumbs["itemListElement"][-1]["item"] == f"{BASE}/carriers/WI"
        page = next(b for b in blocks if b["@type"] == "CollectionPage")
        assert page["mainEntity"]["numberOfItems"] == 2
        assert page["mainEntity"]["itemListElement"][0]["url"] == f"{BASE}/carrier/264184"

    def test_unknown_states_404_and_empty_states_noindex(self) -> None:
        db = Database(":memory:")
        with make_client(db) as client:
            for bad in ("ZZ", "TXX", "1A", "T", "ON", "%3Cscript%3E"):
                resp = client.get(f"/carriers/{bad}", follow_redirects=False)
                assert resp.status_code == 404, bad
                assert "<script>" not in resp.text
                assert "unsafe-inline" not in resp.headers["content-security-policy"]
            resp = client.get("/carriers/WY")
            html = _assert_strict_page(resp)
            assert '<meta name="robots" content="noindex,follow">' in html
            assert "No Wyoming carriers cached yet" in html
            assert client.get("/carriers/WY?page=2").status_code == 404

    def test_hub_escapes_hostile_names(self) -> None:
        db = Database(":memory:")
        evil = make_record(777777, state="TX", name='EVIL </script><script>alert("x")</script> LLC',
                           city='<img src=x onerror=alert(1)>')
        seed_rows(db, [evil])
        with make_client(db) as client:
            html = _assert_strict_page(client.get("/carriers/TX"))
        assert '<script>alert("x")</script>' not in html
        assert "<img src=x" not in html
        assert "&lt;/script&gt;&lt;script&gt;" in html
        assert "\\u003c/script\\u003e" in html  # JSON-LD breakout escaped

    def test_hub_query_is_parameterized(self) -> None:
        db = Database(":memory:")
        seed_rows(db, [make_record(1, state="TX")])
        assert db.get_state_carriers("TX' OR '1'='1", limit=10, offset=0) == []
        assert normalize_state_code("tx") == "TX"
        assert normalize_state_code("TX' --") is None
        assert parse_page_number(None) == 1 and parse_page_number("007") is None

    def test_carrier_page_links_to_state_hub(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if "az4n-8mr2" in request.url.path:
                return httpx.Response(200, json=[make_record(264184, state="WI")])
            return httpx.Response(200, json=[])

        from app.fmcsa import FMCSAClient

        db = Database(":memory:")
        settings = Settings(public_base_url=BASE, database_path=":memory:", supplemental_enabled=False)
        fmcsa = FMCSAClient(settings, db, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        with TestClient(create_app(settings=settings, db=db, fmcsa_client=fmcsa)) as client:
            html = client.get("/carrier/264184").text
        assert '<a href="/carriers/WI">Wisconsin</a>' in html
        assert db.get_state_counts() == {"WI": {"active": 1, "interstate": 1}}

    def test_home_nav_links_to_directory(self) -> None:
        with make_client(Database(":memory:")) as client:
            html = client.get("/").text
        assert '<a href="/carriers">Carriers</a>' in html


# =============================================================================
# IndexNow key route
# =============================================================================


class TestIndexNowRoute:
    def test_key_file_served_only_on_exact_match(self) -> None:
        with make_client(Database(":memory:"), indexnow_key=KEY) as client:
            resp = client.get(f"/{KEY}.txt")
            assert resp.status_code == 200
            assert resp.text == KEY
            assert resp.headers["content-type"].startswith("text/plain")
            for bad in (KEY.upper(), KEY[:-1], KEY + "0", "humans", "..%2Fapp%2Fconfig", "static"):
                assert client.get(f"/{bad}.txt").status_code == 404, bad
            assert client.get("/robots.txt").text.startswith("User-agent")
            assert client.get("/llms.txt").text.startswith("# CarrierShield")

    def test_key_file_404_when_unset(self) -> None:
        with make_client(Database(":memory:")) as client:
            assert client.get(f"/{KEY}.txt").status_code == 404
            assert client.get("/.txt").status_code == 404

    def test_env_key_validation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert normalize_indexnow_key(KEY) == KEY
        assert normalize_indexnow_key("short") == ""
        assert normalize_indexnow_key("bad/key/../x") == ""
        assert normalize_indexnow_key("a" * 129) == ""
        monkeypatch.setenv("INDEXNOW_KEY", "not a key!")
        assert Settings.from_env().indexnow_key == ""
        monkeypatch.setenv("INDEXNOW_KEY", KEY)
        monkeypatch.setenv("SITEMAP_SHARD_SIZE", "999999")
        settings = Settings.from_env()
        assert settings.indexnow_key == KEY and settings.sitemap_shard_size == 50_000
        assert KEY not in repr(settings)


# =============================================================================
# IndexNow ping CLI
# =============================================================================


class TestPingIndexNow:
    def test_payload_format_and_batching(self) -> None:
        urls = [f"{BASE}/carrier/{i}" for i in range(1, 25_002)]
        payloads = ping_indexnow.build_payloads(
            host="carriershield.velagridlabs.com", key=KEY,
            key_location=f"{BASE}/{KEY}.txt", urls=urls,
        )
        assert [len(p["urlList"]) for p in payloads] == [10_000, 10_000, 5_001]
        assert set(payloads[0]) == {"host", "key", "keyLocation", "urlList"}
        assert payloads[0]["host"] == "carriershield.velagridlabs.com"
        assert payloads[2]["urlList"][-1] == f"{BASE}/carrier/25001"
        assert len(ping_indexnow.build_payloads(host="h", key=KEY, key_location="k", urls=urls, batch_size=99_999)) == 3

    def test_validation_guards(self) -> None:
        with pytest.raises(ping_indexnow.IndexNowError):
            ping_indexnow.validate_endpoint("http://api.indexnow.org/indexnow")
        with pytest.raises(ping_indexnow.IndexNowError):
            ping_indexnow.validate_endpoint("https://user:pw@api.indexnow.org/indexnow")
        assert ping_indexnow.validate_endpoint("https://www.bing.com/indexnow")
        with pytest.raises(ping_indexnow.IndexNowError):
            ping_indexnow.validate_urls(["https://evil.example/carrier/1"], "carriershield.velagridlabs.com")
        with pytest.raises(ping_indexnow.IndexNowError):
            ping_indexnow.validate_urls([f"http://carriershield.velagridlabs.com/"], "carriershield.velagridlabs.com")
        with pytest.raises(ping_indexnow.IndexNowError):
            ping_indexnow.validate_host("evil.com/path")
        assert ping_indexnow.validate_urls([f"{BASE}/", f"{BASE}/"], "carriershield.velagridlabs.com") == [f"{BASE}/"]

    def _client(self, statuses: list[int], bodies: list[dict[str, Any]]) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "POST"
            assert str(request.url) == "https://api.indexnow.org/indexnow"
            assert request.headers["content-type"].startswith("application/json")
            bodies.append(json.loads(request.content))
            status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
            return httpx.Response(status, text=f"echo {KEY}" if status >= 400 else "")

        return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)

    @pytest.mark.parametrize("status", [200, 202])
    def test_submit_success(self, status: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("INDEXNOW_KEY", KEY)
        bodies: list[dict[str, Any]] = []
        code = ping_indexnow.main(
            ["--urls", f"{BASE}/", f"{BASE}/carriers/TX"], client=self._client([status], bodies)
        )
        assert code == 0
        assert bodies == [
            {
                "host": "carriershield.velagridlabs.com",
                "key": KEY,
                "keyLocation": f"{BASE}/{KEY}.txt",
                "urlList": [f"{BASE}/", f"{BASE}/carriers/TX"],
            }
        ]

    def test_submit_failure_never_logs_key(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(ping_indexnow.time, "sleep", lambda s: None)
        bodies: list[dict[str, Any]] = []
        code = ping_indexnow.main(
            ["--key", KEY, "--urls", f"{BASE}/"], client=self._client([403], bodies)
        )
        assert code == 1 and len(bodies) == 1
        assert "HTTP 403" in caplog.text and KEY not in caplog.text

    def test_retryable_errors_then_success(self) -> None:
        bodies: list[dict[str, Any]] = []
        sleeps: list[float] = []
        payloads = ping_indexnow.build_payloads(host="carriershield.velagridlabs.com", key=KEY,
                                                key_location=f"{BASE}/{KEY}.txt", urls=[f"{BASE}/"])
        accepted = ping_indexnow.submit(
            payloads, endpoint="https://api.indexnow.org/indexnow",
            client=self._client([429, 503, 202], bodies), sleep=sleeps.append,
        )
        assert accepted == 1 and len(bodies) == 3 and len(sleeps) == 2
        with pytest.raises(ping_indexnow.IndexNowError, match="HTTP 500"):
            ping_indexnow.submit(payloads, endpoint="https://api.indexnow.org/indexnow",
                                 client=self._client([500], []), sleep=sleeps.append)

    def test_dry_run_redacts_and_sends_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(tmp_path)
        db_path = tmp_path / "ping.sqlite"
        db = Database(str(db_path))
        seed_rows(db, [make_record(d, state="TX") for d in (264184, 2, 30)])
        db.close()

        def explode(request: httpx.Request) -> httpx.Response:
            raise AssertionError("dry run must not send")

        code = ping_indexnow.main(
            ["--key", KEY, "--from-db", "--db-path", str(db_path), "--dry-run"],
            client=httpx.Client(transport=httpx.MockTransport(explode)),
        )
        assert code == 0
        out = capsys.readouterr().out
        assert KEY not in out
        report = json.loads(out)
        assert report["endpoint"] == "https://api.indexnow.org/indexnow"
        payload = report["payloads"][0]
        assert payload["urlCount"] == 6  # home, /carriers, TX hub, 3 carriers
        assert payload["urlList"][:3] == [f"{BASE}/", f"{BASE}/carriers", f"{BASE}/carriers/TX"]
        assert payload["keyLocation"] == f"{BASE}/<key:32 chars>.txt"

    def test_cli_rejects_bad_input(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                   caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("INDEXNOW_KEY", raising=False)
        assert ping_indexnow.main(["--urls", f"{BASE}/"]) == 2  # no key
        assert ping_indexnow.main(["--key", KEY, "--urls", f"{BASE}/", "--endpoint", "http://x.example/indexnow"]) == 2
        assert ping_indexnow.main(["--key", KEY, "--urls", "https://other.example/"]) == 2
        assert ping_indexnow.main(["--key", KEY]) == 2  # nothing to submit
        assert ping_indexnow.main(["--key", KEY, "--urls", f"{BASE}/", "--key-location", "https://evil.example/k.txt"]) == 2
        assert KEY not in caplog.text
