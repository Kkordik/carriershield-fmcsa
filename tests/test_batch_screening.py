"""T-034 regressions: batch screening runs the full supplemental suite on every row.

Field benchmark 2026-12-09: the cold batch skipped insurance, suspension and crash
checks on 169/169 uncached rows and still returned LOW (11 of 14 carriers with
cancelled insurance came back LOW). Now every batch row, cold or cached, is checked
against insurance (c5y8-a4uz), revocations (wb4f-neki), crashes (aayw-vxb3), OOS
orders (p2mt-9ige), operating authority (inys-ebih) and its grant history (yu5v-wbh6,
T-055). A row whose checks did not
all answer is marked incomplete and never carries a LOW verdict.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.config import Settings
from app.db import Database
from app.fmcsa import FMCSAClient, build_carrier_response
from app.models import (
    AuthorityHistorySummary,
    AuthoritySummary,
    CrashSummary,
    InsuranceSummary,
    OutOfServiceSummary,
    RevocationSummary,
    SupplementalData,
)
from app.risk_engine import apply_screening_completeness, evaluate_carrier_risk
from tests.supplemental_mock import (
    AUTHORITY_HISTORY_ID,
    AUTHORITY_ID,
    CRASHES_ID,
    INSURANCE_ID,
    OOS_ID,
    REVOCATIONS_ID,
    SUPPLEMENTAL_DATASET_IDS,
    supplemental_response,
)
from tests.test_app import _build_test_client
from tests.test_oos_authority import (
    INLINE_SCRIPT_RE,
    INLINE_STYLE_RE,
    auth_row,
    established_fleet,
    oos_row,
)
from tests.test_supplemental import cancel_row, crash_row, ins_row, rev_row

# --- Fixtures --------------------------------------------------------------------

CLEAN = "264184"  # clean for-hire fleet, active BIPD on file
OOS = "3919006"  # unrescinded federal OOS order
CANCELLED = "3629122"  # BMC-35 cancellation, no replacement filing (benchmark example)
SUSPENDED = "3336264"  # involuntary suspension served recently
CRASHY = "1452143"  # recent crashes on file

ALL_DOTS = [CLEAN, OOS, CANCELLED, SUSPENDED, CRASHY]
RECORDS = {
    CLEAN: established_fleet(CLEAN, legal_name="CLEAN FLEET INC"),
    OOS: established_fleet(OOS, legal_name="G XPRESS INC"),
    CANCELLED: established_fleet(CANCELLED, legal_name="CANCEL CARRIERS LLC"),
    SUSPENDED: established_fleet(SUSPENDED, legal_name="AKA EXPRESS INC"),
    CRASHY: established_fleet(CRASHY, legal_name="CRASHY HAULING INC", power_units="3", total_drivers="3"),
}


def _ins_ok(dot: str) -> list[dict[str, Any]]:
    return [ins_row(dot, docket_number=f"MC{dot}")]


def supp_config(**extra: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "insurance": {
            CLEAN: _ins_ok(CLEAN),
            OOS: _ins_ok(OOS),
            CANCELLED: [cancel_row(CANCELLED, docket_number=f"MC{CANCELLED}")],
            SUSPENDED: _ins_ok(SUSPENDED),
            CRASHY: _ins_ok(CRASHY),
        },
        "revocations": {SUSPENDED: [rev_row(SUSPENDED, order1_serve_date="20261101", order1_effective_date="20261201")]},
        "crashes": {
            CRASHY: [crash_row(CRASHY, str(9_000_000 + i), "20261015", fatalities="1") for i in range(4)],
        },
        "out_of_service": {OOS: [oos_row(OOS)]},
        "authority": {dot: [auth_row(dot)] for dot in ALL_DOTS},
    }
    cfg.update(extra)
    return cfg


def _codes(row: dict[str, Any]) -> set[str]:
    return {f["code"] for f in row["risk"]["factors"]}


def _by_dot(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["carrier"]["dot_number"]: r for r in data["results"]}


def _census_handler(request: httpx.Request) -> httpx.Response:
    qs = parse_qs(urlparse(str(request.url)).query)
    where = qs.get("$where", [""])[0]
    if where.startswith("dot_number in ("):
        dots = [d.strip() for d in where[len("dot_number in (") : -1].split(",")]
        return httpx.Response(200, json=[RECORDS[d] for d in dots if d in RECORDS])
    dot = qs.get("dot_number", [""])[0]
    return httpx.Response(200, json=[RECORDS[dot]] if dot in RECORDS else [])


def _fmcsa(
    handler: Any,
    db: Database | None = None,
    **settings: Any,
) -> tuple[FMCSAClient, Database]:
    db = db or Database(":memory:")
    db.init_db()
    opts: dict[str, Any] = {"database_path": ":memory:", "fmcsa_max_retries": 1}
    opts.update(settings)
    client = FMCSAClient(
        Settings(**opts),
        db,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return client, db


def _router(config: dict[str, Any], counter: dict[str, int] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if any(ds in request.url.path for ds in SUPPLEMENTAL_DATASET_IDS):
            if counter is not None:
                counter["supplemental"] = counter.get("supplemental", 0) + 1
            return supplemental_response(request, config)
        if counter is not None:
            counter["census"] = counter.get("census", 0) + 1
        return _census_handler(request)

    return handler


# =============================================================================
# 1. Completeness rule (unit)
# =============================================================================

OK_STATUSES = {
    name: "ok"
    for name in ("insurance", "revocations", "crashes", "out_of_service", "authority", "authority_history")
}


class TestCompletenessRule:
    def test_complete_low_stays_low(self) -> None:
        risk = apply_screening_completeness(evaluate_carrier_risk(RECORDS[CLEAN]), OK_STATUSES)
        assert risk.level == "LOW" and risk.complete is True and risk.missing_checks == []
        assert risk.score_level == "LOW"

    def test_low_with_missing_check_becomes_incomplete(self) -> None:
        statuses = {**OK_STATUSES, "crashes": "unavailable", "insurance": "not_queried"}
        risk = apply_screening_completeness(evaluate_carrier_risk(RECORDS[CLEAN]), statuses)
        assert risk.level == "INCOMPLETE"
        assert risk.score_level == "LOW"
        assert risk.complete is False
        assert risk.missing_checks == ["insurance", "crashes"]
        assert "no LOW verdict" in risk.summary

    def test_confirmed_critical_survives_missing_checks(self) -> None:
        base = evaluate_carrier_risk(
            RECORDS[OOS],
            out_of_service=OutOfServiceSummary(status="ok", in_effect=True, active_orders=1),
            authority=AuthoritySummary(status="ok"),
        )
        assert base.level == "CRITICAL"
        risk = apply_screening_completeness(base, {**OK_STATUSES, "insurance": "unavailable"})
        assert risk.level == "CRITICAL" and risk.complete is False
        assert risk.missing_checks == ["insurance"]
        assert "floor" in risk.summary

    def test_build_response_without_enrichment_never_low(self) -> None:
        resp = build_carrier_response(RECORDS[CLEAN], cached=False)
        assert resp.risk.level == "INCOMPLETE"
        assert resp.screening_status == "incomplete"
        assert resp.missing_checks == ["insurance", "revocations", "crashes", "out_of_service", "authority", "authority_history"]
        assert resp.checks_status["census"] == "checked"
        assert set(v for k, v in resp.checks_status.items() if k != "census") == {"not_checked"}

    def test_build_response_with_every_check_ok_is_complete(self) -> None:
        supp = SupplementalData(
            insurance=InsuranceSummary(status="ok"),
            revocations=RevocationSummary(status="ok"),
            crashes=CrashSummary(status="ok"),
            out_of_service=OutOfServiceSummary(status="ok"),
            authority=AuthoritySummary(status="ok", overall="ACTIVE"),
            authority_history=AuthorityHistorySummary(status="ok"),
            fetched_at=time.time(),
        )
        resp = build_carrier_response(
            {**RECORDS[CLEAN], "classdef": "PRIVATE PROPERTY"}, cached=False, supplemental=supp
        )
        assert resp.screening_status == "complete" and resp.missing_checks == []
        assert set(resp.checks_status.values()) == {"checked"}
        assert resp.risk.level == "LOW"


# =============================================================================
# 2. Cold batch runs every check (API + HTML)
# =============================================================================


class TestColdBatchFullSuite:
    def test_cold_batch_fetches_every_dataset_and_scores_findings(self) -> None:
        client, counter = _build_test_client(RECORDS, supplemental=supp_config())
        with client:
            resp = client.post("/api/v1/batch", json={"dot_numbers": ALL_DOTS})
        assert resp.status_code == 200
        data = resp.json()
        rows = _by_dot(data)
        assert data["found"] == 5 and data["screening_complete"] == 5 and data["screening_incomplete"] == 0
        # One census IN query; OOS, authority and grant history in three bulk queries;
        # insurance, revocations and two crash queries per row.
        assert counter["upstream_calls"] == 1
        assert counter["supplemental_calls"] == 3 + 4 * len(ALL_DOTS)
        for row in rows.values():
            assert set(row["datasets"].values()) == {"ok"}
            assert row["screening_status"] == "complete" and row["missing_checks"] == []
            assert row["risk"]["complete"] is True

        assert rows[CLEAN]["risk"]["level"] == "LOW"
        assert rows[OOS]["risk"]["level"] == "CRITICAL"
        assert "FMCSA_OUT_OF_SERVICE_ORDER" in _codes(rows[OOS])
        assert rows[OOS]["operating_status"]["code"] == "OUT_OF_SERVICE"
        # Cancelled insurance: the benchmark case that came back LOW in 11/14 batch rows.
        assert "BIPD_INSURANCE_CANCELLED" in _codes(rows[CANCELLED])
        assert rows[CANCELLED]["insurance"]["status"] == "ok"
        assert rows[CANCELLED]["risk"]["level"] in {"MODERATE", "HIGH", "CRITICAL"}
        assert rows[SUSPENDED]["risk"]["level"] != "LOW"
        assert any(c.startswith("INVOLUNTARY_SUSPENSION") for c in _codes(rows[SUSPENDED]))
        assert rows[CRASHY]["crashes"]["total_crashes"] == 4
        assert {"FATAL_CRASH_24M", "ELEVATED_CRASH_RATE_24M"} <= _codes(rows[CRASHY])
        assert rows[CRASHY]["risk"]["score"] > rows[CLEAN]["risk"]["score"]

    def test_batch_scores_match_single_lookup(self) -> None:
        cold, _ = _build_test_client(RECORDS, supplemental=supp_config())
        with cold:
            batch = _by_dot(cold.post("/api/v1/batch", json={"dot_numbers": ALL_DOTS}).json())
        single, _ = _build_test_client(RECORDS, supplemental=supp_config())
        with single:
            for dot in ALL_DOTS:
                one = single.get(f"/api/v1/carrier/{dot}").json()
                assert one["risk"]["score"] == batch[dot]["risk"]["score"], dot
                assert one["risk"]["level"] == batch[dot]["risk"]["level"], dot

    def test_crash_timeout_withholds_low_but_keeps_critical(self) -> None:
        client, _ = _build_test_client(RECORDS, supplemental=supp_config(**{"raise": [CRASHES_ID]}))
        with client:
            data = client.post("/api/v1/batch", json={"dot_numbers": [CLEAN, OOS, CANCELLED]}).json()
        rows = _by_dot(data)
        assert data["screening_incomplete"] == 3 and data["screening_complete"] == 0
        clean = rows[CLEAN]
        assert clean["risk"]["level"] == "INCOMPLETE"
        assert clean["risk"]["score_level"] == "LOW"
        assert clean["screening_status"] == "incomplete"
        assert clean["missing_checks"] == ["crashes"]
        assert clean["checks_status"]["crashes"] == "not_checked"
        assert clean["checks_status"]["insurance"] == "checked"
        assert clean["datasets"]["crashes"] == "unavailable"
        # A live OOS order is a confirmed finding: CRITICAL still surfaces.
        assert rows[OOS]["risk"]["level"] == "CRITICAL"
        assert rows[OOS]["missing_checks"] == ["crashes"]
        # Cancelled insurance is confirmed too: its tier stays (as a floor).
        assert "BIPD_INSURANCE_CANCELLED" in _codes(rows[CANCELLED])
        assert rows[CANCELLED]["risk"]["level"] not in {"LOW", "INCOMPLETE"}
        assert rows[CANCELLED]["risk"]["complete"] is False

    def test_insurance_outage_never_reports_cancelled_carrier_as_low(self) -> None:
        client, _ = _build_test_client(RECORDS, supplemental=supp_config(status={INSURANCE_ID: 503}))
        with client:
            data = client.post("/api/v1/batch", json={"dot_numbers": [CANCELLED, CLEAN]}).json()
        for row in data["results"]:
            assert row["risk"]["level"] != "LOW"
            assert row["risk"]["level"] == "INCOMPLETE"
            assert row["missing_checks"] == ["insurance"]

    def test_every_dataset_down_marks_all_missing(self) -> None:
        status = {ds: 503 for ds in SUPPLEMENTAL_DATASET_IDS}
        client, _ = _build_test_client(RECORDS, supplemental=supp_config(status=status))
        with client:
            data = client.post("/api/v1/batch", json={"dot_numbers": [CLEAN]}).json()
        row = data["results"][0]
        assert row["risk"]["level"] == "INCOMPLETE"
        assert row["missing_checks"] == ["insurance", "revocations", "crashes", "out_of_service", "authority", "authority_history"]
        assert row["operating_status"]["code"] == "ACTIVE_UNVERIFIED"

    def test_supplemental_disabled_batch_never_low(self) -> None:
        handler = _router(supp_config())
        fmcsa, _ = _fmcsa(handler, supplemental_enabled=False)
        results, _ = asyncio.run(fmcsa.get_carriers_batch([CLEAN]))
        assert results[0].risk.level == "INCOMPLETE"
        assert len(results[0].missing_checks) == 6

    def test_batch_html_renders_incomplete_badges_with_strict_csp(self) -> None:
        client, _ = _build_test_client(RECORDS, supplemental=supp_config(**{"raise": [CRASHES_ID]}))
        with client:
            html = client.post("/batch", data={"dot_numbers": f"{CLEAN}\n{OOS}"}).text
        assert "data-incomplete-alert" in html
        assert "2 of 2 rows could not be fully checked" in html
        assert 'data-screening="incomplete"' in html
        assert 'data-missing-check="crashes"' in html
        assert 'data-risk-level="INCOMPLETE"' in html
        assert 'data-risk-level="CRITICAL"' in html
        assert 'data-risk-level="LOW"' not in html
        assert "Incomplete - not checked: crashes" in html
        assert "CRITICAL (floor)" in html
        assert not INLINE_STYLE_RE.search(html)
        assert not INLINE_SCRIPT_RE.search(html)

    def test_batch_html_complete_rows_show_checked(self) -> None:
        client, _ = _build_test_client(RECORDS, supplemental=supp_config())
        with client:
            html = client.post("/batch", data={"dot_numbers": f"{CLEAN}"}).text
        assert "data-incomplete-alert" not in html
        assert 'data-screening="complete"' in html
        assert "7/7 checked" in html and "Complete (7/7)" in html
        assert 'data-risk-level="LOW"' in html


# =============================================================================
# 3. Concurrency, timeouts, deadline, fallback
# =============================================================================


class TestBoundsAndFallback:
    def test_per_carrier_concurrency_is_bounded(self) -> None:
        dots = [str(4_000_000 + i) for i in range(8)]
        for dot in dots:
            RECORDS.setdefault(dot, established_fleet(dot))
        state = {"live": 0, "peak": 0}
        config = supp_config()

        async def handler(request: httpx.Request) -> httpx.Response:
            if INSURANCE_ID in request.url.path:
                state["live"] += 1
                state["peak"] = max(state["peak"], state["live"])
                await asyncio.sleep(0.05)
                state["live"] -= 1
            if any(ds in request.url.path for ds in SUPPLEMENTAL_DATASET_IDS):
                return supplemental_response(request, config)
            return _census_handler(request)

        try:
            fmcsa, _ = _fmcsa(handler, batch_supplemental_concurrency=2)
            results, _ = asyncio.run(fmcsa.get_carriers_batch(dots))
        finally:
            for dot in dots:
                RECORDS.pop(dot, None)
        assert len(results) == 8
        assert state["peak"] == 2
        assert all(r.screening_status == "complete" for r in results)

    def test_slow_dataset_times_out_alone(self) -> None:
        config = supp_config()

        async def handler(request: httpx.Request) -> httpx.Response:
            if REVOCATIONS_ID in request.url.path:
                await asyncio.sleep(5)
            if any(ds in request.url.path for ds in SUPPLEMENTAL_DATASET_IDS):
                return supplemental_response(request, config)
            return _census_handler(request)

        fmcsa, _ = _fmcsa(handler, supplemental_timeout_seconds=0.5)
        started = time.monotonic()
        results, _ = asyncio.run(fmcsa.get_carriers_batch([CLEAN, OOS]))
        assert time.monotonic() - started < 4
        rows = {r.carrier.dot_number: r for r in results}
        assert rows[CLEAN].datasets.revocations == "unavailable"
        assert rows[CLEAN].datasets.insurance == "ok"
        assert rows[CLEAN].risk.level == "INCOMPLETE"
        assert rows[CLEAN].missing_checks == ["revocations"]
        assert rows[OOS].risk.level == "CRITICAL"

    def test_batch_deadline_marks_unfinished_rows_incomplete(self) -> None:
        config = supp_config()

        async def handler(request: httpx.Request) -> httpx.Response:
            qs = parse_qs(urlparse(str(request.url)).query)
            if INSURANCE_ID in request.url.path and qs.get("usdot_number") == [CANCELLED]:
                await asyncio.sleep(30)
            if any(ds in request.url.path for ds in SUPPLEMENTAL_DATASET_IDS):
                return supplemental_response(request, config)
            return _census_handler(request)

        fmcsa, _ = _fmcsa(
            handler, supplemental_timeout_seconds=20, batch_supplemental_deadline_seconds=1.0
        )
        started = time.monotonic()
        results, _ = asyncio.run(fmcsa.get_carriers_batch([CLEAN, CANCELLED, OOS]))
        assert time.monotonic() - started < 3
        rows = {r.carrier.dot_number: r for r in results}
        assert rows[CLEAN].screening_status == "complete" and rows[CLEAN].risk.level == "LOW"
        assert rows[OOS].risk.level == "CRITICAL"
        slow = rows[CANCELLED]
        assert slow.screening_status == "incomplete"
        assert slow.risk.level == "INCOMPLETE"
        # T-055: per-dataset budgets clamp to the shared deadline, so the checks that did
        # answer for the slow carrier are kept and only the hanging one is missing.
        assert slow.missing_checks == ["insurance"]
        assert slow.datasets.revocations == "ok" and slow.datasets.authority_history == "ok"

    def test_bulk_status_failure_falls_back_to_per_carrier_queries(self) -> None:
        config = supp_config()
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            qs = parse_qs(urlparse(str(request.url)).query)
            where = qs.get("$where", [""])[0]
            if (OOS_ID in request.url.path or AUTHORITY_ID in request.url.path) and " in (" in where:
                calls.append("bulk")
                return httpx.Response(503)
            if OOS_ID in request.url.path or AUTHORITY_ID in request.url.path:
                calls.append("single")
            if any(ds in request.url.path for ds in SUPPLEMENTAL_DATASET_IDS):
                return supplemental_response(request, config)
            return _census_handler(request)

        fmcsa, _ = _fmcsa(handler)
        results, _ = asyncio.run(fmcsa.get_carriers_batch([CLEAN, OOS]))
        rows = {r.carrier.dot_number: r for r in results}
        assert calls.count("bulk") == 2 and calls.count("single") == 4
        assert rows[CLEAN].screening_status == "complete" and rows[CLEAN].risk.level == "LOW"
        assert rows[OOS].risk.level == "CRITICAL"
        assert rows[OOS].operating_status is not None
        assert rows[OOS].operating_status.code == "OUT_OF_SERVICE"


# =============================================================================
# 4. SQLite cache reuse and write-through
# =============================================================================


class TestCacheWriteThrough:
    def test_cold_batch_writes_through_and_repeat_lookups_cost_nothing(self) -> None:
        counter: dict[str, int] = {}
        fmcsa, db = _fmcsa(_router(supp_config(), counter))
        first, _ = asyncio.run(fmcsa.get_carriers_batch([CLEAN, OOS, CANCELLED]))
        assert counter == {"census": 1, "supplemental": 3 + 4 * 3}
        stored = db.get_supplemental_bulk([CLEAN, OOS, CANCELLED])
        assert set(stored) == {CLEAN, OOS, CANCELLED}
        counter.clear()

        second, _ = asyncio.run(fmcsa.get_carriers_batch([CLEAN, OOS, CANCELLED]))
        single = asyncio.run(fmcsa.get_carrier(CANCELLED))
        assert counter == {}
        assert [r.risk.model_dump() for r in first] == [r.risk.model_dump() for r in second]
        assert all(r.cached for r in second)
        assert "BIPD_INSURANCE_CANCELLED" in {f.code for f in single.risk.factors}
        with db._session() as conn:
            tiers = dict(conn.execute("SELECT dot_number, risk_level FROM carrier_cache").fetchall())
        assert tiers[OOS] == "CRITICAL" and tiers[CLEAN] == "LOW"

    def test_cached_census_without_enrichment_is_enriched_in_batch(self) -> None:
        counter: dict[str, int] = {}
        fmcsa, db = _fmcsa(_router(supp_config(), counter))
        # Search warming caches census rows without any enrichment.
        fmcsa._store_record(RECORDS[CANCELLED])
        results, _ = asyncio.run(fmcsa.get_carriers_batch([CANCELLED]))
        assert counter.get("census", 0) == 0
        assert counter["supplemental"] == 3 + 4
        row = results[0]
        assert row.cached is True and row.screening_status == "complete"
        assert "BIPD_INSURANCE_CANCELLED" in {f.code for f in row.risk.factors}
        assert db.get_supplemental_bulk([CANCELLED])

    def test_incomplete_row_retries_only_missing_dataset_after_retry_window(self) -> None:
        config = supp_config(**{"raise": [CRASHES_ID]})
        counter: dict[str, int] = {}
        fmcsa, _ = _fmcsa(_router(config, counter), supplemental_retry_seconds=0)
        first, _ = asyncio.run(fmcsa.get_carriers_batch([CLEAN]))
        assert first[0].risk.level == "INCOMPLETE"
        # The cache index (pSEO / stats) keeps the score's own tier, never INCOMPLETE.
        with fmcsa.db._session() as conn:
            assert conn.execute("SELECT risk_level FROM carrier_cache").fetchone()[0] == "LOW"
        config["raise"] = []
        counter.clear()
        second, _ = asyncio.run(fmcsa.get_carriers_batch([CLEAN]))
        assert counter == {"supplemental": 2}  # only the two crash queries
        assert second[0].screening_status == "complete"
        assert second[0].risk.level == "LOW"

    def test_incomplete_row_inside_retry_window_stays_incomplete_without_refetch(self) -> None:
        config = supp_config(**{"raise": [CRASHES_ID]})
        counter: dict[str, int] = {}
        fmcsa, _ = _fmcsa(_router(config, counter), supplemental_retry_seconds=300)
        asyncio.run(fmcsa.get_carriers_batch([CLEAN]))
        config["raise"] = []
        counter.clear()
        again, _ = asyncio.run(fmcsa.get_carriers_batch([CLEAN]))
        assert counter == {}
        assert again[0].risk.level == "INCOMPLETE"
        assert again[0].missing_checks == ["crashes"]

    def test_failed_refresh_keeps_cached_ok_answer(self) -> None:
        config = supp_config()
        counter: dict[str, int] = {}
        fmcsa, db = _fmcsa(_router(config, counter))
        asyncio.run(fmcsa.get_carriers_batch([CANCELLED]))
        # Expire the enrichment, then make insurance fail on the refresh.
        supp = SupplementalData.model_validate(db.get_supplemental_bulk([CANCELLED])[CANCELLED])
        supp.fetched_at = time.time() - 86400
        db.update_supplemental(
            CANCELLED, supplemental=supp.model_dump(mode="json"), supplemental_fetched_at=supp.fetched_at
        )
        config["status"] = {INSURANCE_ID: 503}
        results, _ = asyncio.run(fmcsa.get_carriers_batch([CANCELLED]))
        assert results[0].datasets.insurance == "ok"
        assert "BIPD_INSURANCE_CANCELLED" in {f.code for f in results[0].risk.factors}

    def test_stale_census_fallback_still_runs_supplemental_suite(self) -> None:
        counter: dict[str, int] = {}
        config = supp_config()
        fmcsa, db = _fmcsa(_router(config, counter))
        fmcsa._store_record(RECORDS[OOS])
        with db._session() as conn:
            conn.execute("UPDATE carrier_cache SET fetched_at = ?", (time.time() - 86400 * 3,))

        def census_down(request: httpx.Request) -> httpx.Response:
            if any(ds in request.url.path for ds in SUPPLEMENTAL_DATASET_IDS):
                return supplemental_response(request, config)
            return httpx.Response(503)

        stale_client, _ = _fmcsa(census_down, db=db)
        results, _ = asyncio.run(stale_client.get_carriers_batch([OOS]))
        assert results[0].stale is True
        assert results[0].risk.level == "CRITICAL"
        assert results[0].screening_status == "complete"


@pytest.mark.parametrize("dot", [CLEAN, OOS])
def test_api_schema_exposes_screening_fields(dot: str) -> None:
    client, _ = _build_test_client(RECORDS, supplemental=supp_config())
    with client:
        row = client.post("/api/v1/batch", json={"dot_numbers": [dot]}).json()["results"][0]
        schema = client.get("/openapi.json").json()["components"]["schemas"]
    for key in ("screening_status", "checks_status", "missing_checks"):
        assert key in row
        assert key in schema["CarrierResponse"]["properties"]
    assert "INCOMPLETE" in str(schema["RiskAssessment"]["properties"]["level"])
