"""T-028: append-only longitudinal history + cross-entity shared-contact linkage.

Covers snapshot creation and idempotent duplicate suppression, adverse transition
detection (BIPD active -> cancelled, authority active -> inactive, OOS order added),
honest single-snapshot output, the backward-compatible migration, contact
normalization, chameleon matching against OOS / revoked carriers, shared-hub and
free-webmail false-positive suppression, SQLi / XSS safety, the deterministic risk
rules, the REST and HTML surfaces, and both CLIs.
"""

from __future__ import annotations

import asyncio
import csv
import json
import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app import linkage_index, snapshot_refresh
from app.config import Settings
from app.db import Database
from app.fmcsa import FMCSAClient, build_carrier_response, entity_flags, normalize_carrier
from app.history import HistoryStore, classify, observable_state
from app.linkage import (
    LinkageIndex,
    entity_from_record,
    identifier_keys,
    normalize_address,
    normalize_email,
    normalize_phone,
    write_entities,
)
from app.models import (
    AuthoritySummary,
    CarrierHistory,
    CarrierLinkage,
    InsuranceFiling,
    InsuranceSummary,
    LinkedCarrier,
    ObservedTransition,
    RevocationOrder,
    RevocationSummary,
    SupplementalData,
)
from app.risk_engine import evaluate_carrier_risk
from tests.supplemental_mock import SUPPLEMENTAL_DATASET_IDS, supplemental_response
from tests.test_app import _build_test_client, _make_clean_active_record
from tests.test_oos_authority import auth_row, established_fleet, oos_row
from tests.test_supplemental import cancel_row, ins_row

TODAY = date.today()


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")


def _state(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "insurance.bipd_status": "active",
        "insurance.bipd_coverage_usd": 1_000_000,
        "insurance.bipd_insurer": "ALLIED",
        "authority.overall": "ACTIVE",
        "out_of_service.in_effect": False,
        "orders.latest_involuntary_serve_date": "",
        "census.status_code": "A",
        "census.safety_rating": "S",
        "census.mcs150_date": "2026-01-30",
        "contact.phone": "3126441212",
        "contact.email": "ops@acme-freight.com",
        "contact.phy_address": "10 MAIN ST|DALLAS|TX|75201",
        "contact.mailing_address": "",
        "identity.legal_name": "ACME FREIGHT LLC",
        "identity.dba_name": "",
        "fleet.power_units": 12,
        "fleet.total_drivers": 12,
    }
    base.update(overrides)
    return base


# =============================================================================
# 1. Append-only snapshot store
# =============================================================================


class TestSnapshotStore:
    def test_first_observation_is_one_snapshot_with_zero_transitions(self) -> None:
        db = Database(":memory:")
        store = HistoryStore(db)
        t0 = 1_780_000_000.0
        written = store.observe("100", _state(), t0)
        assert written == {"snapshot": 1, "transitions": 0, "adverse": 0, "observed": 1}
        h = store.summary("100")
        assert h.status == "ok"
        assert h.snapshot_count == 1 and h.observation_count == 1
        assert h.transition_count == 0 and h.transitions == []
        assert h.observation_window_start == h.latest_observed_at
        assert h.observation_window_start == datetime.fromtimestamp(t0, tz=timezone.utc).isoformat(timespec="seconds")
        assert "Observation started" in h.note and "0 transitions observed so far" in h.note
        assert "not reconstructed" in h.note

    def test_unobserved_carrier_has_no_invented_history(self) -> None:
        h = HistoryStore(Database(":memory:")).summary("999")
        assert h.snapshot_count == 0 and h.observation_window_start is None and h.transitions == []

    def test_identical_reobservation_is_suppressed_and_replays_are_ignored(self) -> None:
        db = Database(":memory:")
        store = HistoryStore(db)
        store.observe("100", _state(), 1000.0)
        assert store.observe("100", _state(), 2000.0)["snapshot"] == 0
        # Same timestamp again (cached replay) and an older one (stale fallback): no-ops.
        assert store.observe("100", _state(), 2000.0)["observed"] == 0
        assert store.observe("100", _state(**{"census.status_code": "I"}), 1500.0)["observed"] == 0
        h = store.summary("100")
        assert (h.snapshot_count, h.observation_count, h.transition_count) == (1, 2, 0)
        assert h.latest_observed_at == datetime.fromtimestamp(2000.0, tz=timezone.utc).isoformat(timespec="seconds")
        with db.session() as conn:
            assert conn.execute("SELECT COUNT(*) FROM carrier_snapshots").fetchone()[0] == 1

    def test_adverse_transitions_are_detected_with_their_window(self) -> None:
        store = HistoryStore(Database(":memory:"))
        store.observe("100", _state(), 1000.0)
        written = store.observe(
            "100",
            _state(**{
                "insurance.bipd_status": "cancelled",
                "authority.overall": "INACTIVE",
                "out_of_service.in_effect": True,
            }),
            5000.0,
        )
        assert written == {"snapshot": 1, "transitions": 3, "adverse": 3, "observed": 1}
        h = store.summary("100")
        assert (h.snapshot_count, h.transition_count, h.adverse_transition_count) == (2, 3, 3)
        by_field = {t.field: t for t in h.transitions}
        assert by_field["insurance.bipd_status"].old_value == "active"
        assert by_field["insurance.bipd_status"].new_value == "cancelled"
        assert by_field["authority.overall"].label == "Operating authority: Active → Inactive"
        assert by_field["out_of_service.in_effect"].label == "Federal OOS order issued"
        for t in h.transitions:
            assert t.direction == "adverse"
            assert t.previous_observed_at == datetime.fromtimestamp(1000.0, tz=timezone.utc).isoformat(timespec="seconds")

    def test_unknown_values_never_create_transitions(self) -> None:
        store = HistoryStore(Database(":memory:"))
        partial = _state(**{"insurance.bipd_status": None, "authority.overall": None})
        store.observe("100", partial, 1000.0)
        # Dataset answers for the first time: newly known, not a change.
        store.observe("100", _state(), 2000.0)
        # Dataset outage on a later observation: still not a change.
        store.observe("100", partial, 3000.0)
        h = store.summary("100")
        assert h.transition_count == 0
        assert h.snapshot_count == 2  # newly known fields are a new snapshot

    def test_snapshot_tables_reject_update_and_delete(self) -> None:
        db = Database(":memory:")
        store = HistoryStore(db)
        store.observe("100", _state(), 1000.0)
        store.observe("100", _state(**{"census.status_code": "I"}), 2000.0)
        with db.session() as conn:
            for sql in (
                "UPDATE carrier_snapshots SET state_json = '{}'",
                "DELETE FROM carrier_snapshots",
                "UPDATE carrier_change_events SET new_value = 'A'",
                "DELETE FROM carrier_change_events",
            ):
                with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                    conn.execute(sql)

    @pytest.mark.parametrize(
        ("field", "old", "new", "expected"),
        [
            ("insurance.bipd_status", "active", "cancellation_pending", "adverse"),
            ("insurance.bipd_status", "active", "unfiled", "adverse"),
            ("insurance.bipd_status", "cancelled", "active", "improved"),
            ("insurance.bipd_coverage_usd", 1_000_000, 750_000, "adverse"),
            ("insurance.bipd_coverage_usd", 750_000, 1_000_000, "improved"),
            ("authority.overall", "ACTIVE", "PENDING", "adverse"),
            ("authority.overall", "INACTIVE", "ACTIVE", "improved"),
            ("authority.overall", "ACTIVE", "NONE_ON_FILE", "neutral"),
            ("out_of_service.in_effect", True, False, "improved"),
            ("census.status_code", "A", "I", "adverse"),
            ("census.safety_rating", "S", "U", "adverse"),
            ("contact.phone", "3126441212", "3126449999", "neutral"),
        ],
    )
    def test_transition_classification(self, field: str, old: Any, new: Any, expected: str) -> None:
        assert classify(field, old, new) == expected


# =============================================================================
# 2. Backward-compatible migration
# =============================================================================


def test_migration_adds_tables_to_an_existing_database(tmp_path: Path) -> None:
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
        INSERT INTO carrier_cache (dot_number, raw_json, legal_name, fetched_at)
        VALUES ('264184', '{"dot_number":"264184","legal_name":"SCHNEIDER"}', 'SCHNEIDER', 1.0);
        """
    )
    conn.commit()
    conn.close()

    db = Database(str(path))
    Database(str(path))  # running the migration twice is a no-op
    with db.session() as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type IN ('table','trigger')")}
        legacy = c.execute("SELECT legal_name FROM carrier_cache WHERE dot_number='264184'").fetchone()
    assert {
        "carrier_snapshots", "carrier_change_events", "carrier_observation",
        "linkage_entities", "linkage_keys", "carrier_snapshots_no_update", "carrier_change_events_no_delete",
    } <= tables
    assert legacy[0] == "SCHNEIDER"
    entry = db.get_cached_carrier("264184", ttl_seconds=10**12)
    assert entry is not None and entry.raw_record["legal_name"] == "SCHNEIDER"
    HistoryStore(db).observe("264184", _state(), 10.0)
    assert HistoryStore(db).summary("264184").snapshot_count == 1


# =============================================================================
# 3. Normalization
# =============================================================================


class TestNormalization:
    @pytest.mark.parametrize("raw", ["(312) 644-1212", "+1 312.644.1212", "13126441212", "312-644-1212 "])
    def test_phone_variants_normalize_to_ten_digits(self, raw: str) -> None:
        assert normalize_phone(raw) == "3126441212"

    @pytest.mark.parametrize("raw", ["", None, "2145550100", "0000000000", "2222222222", "1234567890", "12345", "0125551234"])
    def test_invalid_and_placeholder_phones_are_never_keys(self, raw: Any) -> None:
        assert normalize_phone(raw) is None

    def test_email_is_exact_full_address(self) -> None:
        assert normalize_email("  Owner.One@GMAIL.com ") == "owner.one@gmail.com"
        for junk in ("none@none.com", "NOEMAIL@gmail.com", "test@example.com", "not-an-email", "a@b", None):
            assert normalize_email(junk) is None

    def test_address_variants_share_one_key(self) -> None:
        a = normalize_address("123 North Main Street, Suite 100", "Dallas", "tx", "75201-1234")
        b = normalize_address("123 N. MAIN ST #100", "DALLAS", "TX", "75201")
        assert a == b == "123 N MAIN ST 100|DALLAS|TX|75201"

    @pytest.mark.parametrize(
        "street",
        ["PO BOX 441", "P.O. Box 12", "C/O REGISTERED AGENT 1 MAIN ST", "GENERAL DELIVERY", "MAIN STREET", "", "PMB 220 5 OAK AVE"],
    )
    def test_mail_drops_agents_and_incomplete_addresses_are_never_keys(self, street: str) -> None:
        assert normalize_address(street, "DALLAS", "TX", "75201") is None

    def test_generic_agent_domains_are_flagged(self) -> None:
        keys = identifier_keys({"email_address": "filings@quickboc3agents.com"})
        assert [(k.kind, k.generic) for k in keys] == [("email", True)]


# =============================================================================
# 4. Cross-entity linkage
# =============================================================================


def _carrier(dot: str, **fields: Any) -> dict[str, Any]:
    base = {
        "dot_number": dot,
        "legal_name": f"CARRIER {dot} LLC",
        "status_code": "A",
        "add_date": "20250101",
        "phone": "",
        "email_address": f"dispatch@carrier{dot}.com",
        "phy_street": f"{dot} INDUSTRIAL PKWY",
        "phy_city": "MEMPHIS",
        "phy_state": "TN",
        "phy_zip": "38118",
    }
    base.update(fields)
    return base


def _index(db: Database, rows: list[tuple[dict[str, Any], bool | None, bool | None]]) -> None:
    with db.session() as conn:
        write_entities(
            conn,
            [entity_from_record(r, oos_in_effect=oos, revoked=rev) for r, oos, rev in rows],
            source="test",
        )


class TestLinkage:
    def test_shared_phone_with_oos_carrier_links_with_evidence(self) -> None:
        db = Database(":memory:")
        _index(db, [(_carrier("2000001", phone="9015550000".replace("555", "644"), status_code="I", add_date="20190101"), True, None)])
        links = LinkageIndex(db).find_links(_carrier("3000001", phone="(901) 644-0000"))
        assert links.status == "ok" and links.indexed_records == 1
        assert len(links.links) == 1
        link = links.links[0]
        assert (link.linked_dot, link.linked_legal_name, link.linked_status) == ("2000001", "CARRIER 2000001 LLC", "Inactive")
        assert link.matched_on == ["phone"] and link.linked_oos_in_effect is True
        assert link.linked_revoked is None and link.adverse and link.strong_match
        assert link.matched_fields == ["phone ↔ phone"]
        assert links.suppressed_shared_hubs_count == 0

    def test_subject_never_links_to_itself(self) -> None:
        db = Database(":memory:")
        rec = _carrier("2000002", phone="9016440001")
        _index(db, [(rec, None, None)])
        assert LinkageIndex(db).find_links(rec).links == []

    def test_shared_compliance_agent_hub_is_suppressed(self) -> None:
        db = Database(":memory:")
        agent_phone = "8886440100"
        rows = [(_carrier(str(4000000 + i), phone=agent_phone), i == 0, None) for i in range(8)]
        _index(db, rows)
        subject = _carrier("4100000", phone=agent_phone)
        links = LinkageIndex(db, hub_fanout=6).find_links(subject)
        assert links.links == []
        assert links.suppressed_shared_hubs_count == 1
        hub = links.suppressed_hubs[0]
        assert (hub.kind, hub.reason, hub.fanout) == ("phone", "shared_hub_fanout", 9)  # 8 indexed + subject
        risk = evaluate_carrier_risk(subject, linkage=links)
        assert not any(f.code.startswith("CHAMELEON") for f in risk.factors)

    def test_free_webmail_links_only_on_the_exact_address(self) -> None:
        db = Database(":memory:")
        _index(db, [(_carrier("5000001", email_address="owner1@gmail.com", status_code="I"), True, None)])
        index = LinkageIndex(db)
        assert index.find_links(_carrier("5000002", email_address="owner2@gmail.com")).links == []
        exact = index.find_links(_carrier("5000003", email_address="OWNER1@Gmail.com"))
        assert [link.matched_on for link in exact.links] == [["email"]]

    def test_generic_agent_email_is_reported_not_linked(self) -> None:
        db = Database(":memory:")
        _index(db, [(_carrier("5100001", email_address="team@dotcomplianceusa.com"), True, None)])
        links = LinkageIndex(db).find_links(_carrier("5100002", email_address="team@dotcomplianceusa.com"))
        assert links.links == []
        assert [(h.kind, h.reason) for h in links.suppressed_hubs] == [("email", "generic_agent_pattern")]

    def test_address_only_link_is_info_not_scored(self) -> None:
        db = Database(":memory:")
        _index(db, [(_carrier("6000001", phy_street="77 Harbor Road"), None, True)])
        subject = _carrier("6000002", phy_street="77 HARBOR RD")
        links = LinkageIndex(db).find_links(subject)
        assert [(l.matched_on, l.strong_match) for l in links.links] == [(["address"], False)]
        risk = evaluate_carrier_risk(subject, linkage=links)
        codes = {f.code: f.points for f in risk.factors if f.code.startswith("CHAMELEON")}
        assert codes == {"CHAMELEON_ADDRESS_ONLY_LINK": 0}

    def test_unknown_flags_keep_the_last_known_value(self) -> None:
        db = Database(":memory:")
        rec = _carrier("7000001", phone="9016447000")
        _index(db, [(rec, True, True)])
        _index(db, [(rec, None, None)])  # e.g. a census-only re-index
        with db.session() as conn:
            row = conn.execute("SELECT oos_in_effect, revoked FROM linkage_entities").fetchone()
            keys = conn.execute("SELECT COUNT(*) FROM linkage_keys WHERE dot_number='7000001'").fetchone()[0]
        assert (row[0], row[1]) == (1, 1)
        assert keys == 3  # phone, email, address: replaced, not duplicated

    def test_sql_injection_values_are_stored_as_data(self) -> None:
        db = Database(":memory:")
        evil = "x'); DROP TABLE linkage_keys; --"
        hostile = _carrier(
            "8000001",
            legal_name=evil,
            phone="9016448000",
            email_address="a'or'1'='1@evil.com",
            phy_street=f"1 {evil}",
        )
        _index(db, [(hostile, True, None)])
        links = LinkageIndex(db).find_links(_carrier("8000002", phone="901-644-8000"))
        assert links.links[0].linked_legal_name == evil
        with db.session() as conn:
            assert conn.execute("SELECT COUNT(*) FROM linkage_keys").fetchone()[0] >= 1


# =============================================================================
# 5. Deterministic risk rules
# =============================================================================


def _history(*transitions: ObservedTransition, start_days_ago: float = 200) -> CarrierHistory:
    return CarrierHistory(
        status="ok",
        observation_window_start=_iso(start_days_ago),
        latest_observed_at=_iso(0),
        snapshot_count=len(transitions) + 1,
        observation_count=len(transitions) + 1,
        transition_count=len(transitions),
        adverse_transition_count=sum(t.direction == "adverse" for t in transitions),
        transitions=list(transitions),
    )


def _t(field: str, direction: str, days_ago: float, category: str = "insurance", label: str = "x") -> ObservedTransition:
    return ObservedTransition(
        field=field, category=category, direction=direction, label=label,  # type: ignore[arg-type]
        observed_at=_iso(days_ago), previous_observed_at=_iso(days_ago + 3),
    )


class TestRiskRules:
    def test_observed_adverse_transitions_score_once_each(self) -> None:
        history = _history(
            _t("insurance.bipd_status", "adverse", 10, label="BIPD insurance: Active → Cancelled (BMC-35)"),
            _t("insurance.bipd_status", "adverse", 40),
            _t("authority.overall", "adverse", 12, "authority"),
            _t("out_of_service.in_effect", "adverse", 5, "out_of_service"),
        )
        risk = evaluate_carrier_risk(_make_clean_active_record(), history=history)
        pts = {f.code: f.points for f in risk.factors}
        assert pts["OBSERVED_BIPD_LAPSE"] == 12
        assert pts["OBSERVED_AUTHORITY_LOSS"] == 12
        assert pts["OBSERVED_OOS_ORDER"] == 12
        lapse = next(f for f in risk.factors if f.code == "OBSERVED_BIPD_LAPSE")
        assert "2 such transitions" in lapse.detail and "not reconstructed" in lapse.detail

    def test_old_and_improving_transitions_do_not_score(self) -> None:
        history = _history(
            _t("insurance.bipd_status", "adverse", 400),
            _t("authority.overall", "improved", 3, "authority"),
            start_days_ago=500,
        )
        risk = evaluate_carrier_risk(_make_clean_active_record(), history=history)
        assert not any(f.code.startswith("OBSERVED_") for f in risk.factors)

    def test_contact_churn_needs_two_changes_in_180_days(self) -> None:
        one = _history(_t("contact.phone", "neutral", 20, "contact", "Phone: a → b"))
        two = _history(
            _t("contact.phone", "neutral", 20, "contact", "Phone: a → b"),
            _t("contact.email", "neutral", 60, "contact", "Email: a → b"),
        )
        rec = _make_clean_active_record()
        assert "OBSERVED_CONTACT_CHURN" not in {f.code for f in evaluate_carrier_risk(rec, history=one).factors}
        churn = next(f for f in evaluate_carrier_risk(rec, history=two).factors if f.code == "OBSERVED_CONTACT_CHURN")
        assert churn.points == 5 and "Email, Phone" in churn.detail

    def test_chameleon_rule_strength_order(self) -> None:
        rec = _make_clean_active_record(add_date="20250601")

        def link(**kw: Any) -> CarrierLinkage:
            base = dict(linked_dot="1", linked_legal_name="OLD CO", linked_status="Inactive", linked_status_code="I",
                        linked_add_date="2019-01-01", matched_on=["phone"], adverse=True, strong_match=True)
            base.update(kw)
            return CarrierLinkage(status="ok", links=[LinkedCarrier(**base)], adverse_link_count=1)

        def chameleon(linkage: CarrierLinkage) -> dict[str, int]:
            return {f.code: f.points for f in evaluate_carrier_risk(rec, linkage=linkage).factors if f.code.startswith("CHAMELEON")}

        assert chameleon(link(linked_oos_in_effect=True, linked_revoked=True)) == {"CHAMELEON_LINK_OUT_OF_SERVICE": 30}
        assert chameleon(link(linked_revoked=True)) == {"CHAMELEON_LINK_AUTHORITY_INACTIVE": 20}
        assert chameleon(link()) == {"CHAMELEON_LINK_INACTIVE": 8}
        # A newer inactive record is not the chameleon pattern.
        assert chameleon(link(linked_add_date="2026-01-01")) == {}
        # An active linked carrier is not adverse at all.
        assert chameleon(link(linked_status="Active", linked_status_code="A", adverse=False)) == {}

    def test_oos_floor_and_incomplete_semantics_are_preserved(self) -> None:
        from app.fmcsa import parse_oos_rows
        from app.risk_engine import apply_screening_completeness

        oos = parse_oos_rows([oos_row("3919006")], "3919006")
        improved = _history(_t("out_of_service.in_effect", "improved", 2, "out_of_service"))
        risk = evaluate_carrier_risk(established_fleet(), out_of_service=oos, history=improved)
        assert risk.level == "CRITICAL" and risk.score >= 85
        clean = evaluate_carrier_risk(_make_clean_active_record(), history=_history())
        partial = apply_screening_completeness(clean, {"insurance": "unavailable", "out_of_service": "ok"})
        assert partial.level == "INCOMPLETE" and partial.score_level == "LOW"


# =============================================================================
# 6. Client, REST API and /carrier page
# =============================================================================

SUBJECT = "3500001"
PRIOR = "3400001"
SHARED_PHONE = "6156440123"


def _records() -> dict[str, dict[str, Any]]:
    return {
        SUBJECT: established_fleet(SUBJECT, legal_name="NEWCO TRANSPORT LLC", phone=SHARED_PHONE, add_date="20250901"),
        PRIOR: established_fleet(
            PRIOR,
            legal_name='OLDCO <script>alert("x")</script> INC',
            phone=SHARED_PHONE,
            status_code="I",
            add_date="20190301",
        ),
    }


def _supp() -> dict[str, Any]:
    return {
        "insurance": {SUBJECT: [ins_row(SUBJECT)], PRIOR: [ins_row(PRIOR)]},
        "out_of_service": {PRIOR: [oos_row(PRIOR)]},
        "authority": {SUBJECT: [auth_row(SUBJECT)], PRIOR: [auth_row(PRIOR, status="Inactive")]},
    }


class TestEndToEnd:
    def test_api_returns_honest_single_snapshot_history_and_linkage_fields(self) -> None:
        client, _ = _build_test_client(_records(), supplemental=_supp())
        with client:
            client.get(f"/api/v1/carrier/{PRIOR}")
            body = client.get(f"/api/v1/carrier/{SUBJECT}").json()
        hist = body["history"]
        assert hist["status"] == "ok"
        assert hist["snapshot_count"] == 1 and hist["transition_count"] == 0
        assert hist["observation_window_start"] == hist["latest_observed_at"]
        assert "0 transitions observed so far" in hist["note"]
        link = body["linkage"]
        assert link["status"] == "ok" and link["suppressed_shared_hubs_count"] == 0
        first = link["links"][0]
        assert {
            "matched_on", "linked_dot", "linked_legal_name", "linked_status", "linked_oos_in_effect", "linked_revoked",
        } <= set(first)
        assert first["linked_dot"] == PRIOR and first["matched_on"] == ["phone"]
        assert first["linked_oos_in_effect"] is True and first["linked_revoked"] is True
        codes = {f["code"]: f["points"] for f in body["risk"]["factors"]}
        assert codes["CHAMELEON_LINK_OUT_OF_SERVICE"] == 30
        assert "checkout_url" not in json.dumps(body)

    def test_carrier_page_renders_panels_escaped_and_csp_clean(self) -> None:
        client, _ = _build_test_client(_records(), supplemental=_supp())
        with client:
            client.get(f"/api/v1/carrier/{PRIOR}")
            page = client.get(f"/carrier/{SUBJECT}").text
            prior_page = client.get(f"/carrier/{PRIOR}").text
        assert 'id="observed-history"' in page and 'id="shared-contacts"' in page
        assert "0 transitions observed so far" in page
        assert f'href="/carrier/{PRIOR}"' in page and "OOS order" in page
        assert '<script>alert("x")</script>' not in page
        assert "OLDCO &lt;script&gt;" in page
        for html in (page, prior_page):
            assert not re.search(r"\sstyle\s*=", html)
            scripts = re.findall(r"<script\b([^>]*)>", html)
            assert all("src=" in attrs or 'type="application/ld+json"' in attrs for attrs in scripts)
            assert "https://fonts." not in html and "cdn." not in html

    def test_batch_rows_carry_history_and_linkage_independent_of_order(self) -> None:
        def run(order: list[str]) -> dict[str, dict[str, Any]]:
            client, _ = _build_test_client(_records(), supplemental=_supp())
            with client:
                data = client.post("/api/v1/batch", json={"dot_numbers": order}).json()
            return {r["carrier"]["dot_number"]: r for r in data["results"]}

        a, b = run([SUBJECT, PRIOR]), run([PRIOR, SUBJECT])
        for rows in (a, b):
            assert rows[SUBJECT]["history"]["snapshot_count"] == 1
            assert [l["linked_dot"] for l in rows[SUBJECT]["linkage"]["links"]] == [PRIOR]
        assert a[SUBJECT]["risk"]["score"] == b[SUBJECT]["risk"]["score"]

    def test_history_disabled_reports_not_recorded(self) -> None:
        db = Database(":memory:")
        settings = Settings(history_enabled=False, linkage_enabled=False, database_path=":memory:")
        transport = httpx.MockTransport(_handler(_records(), _supp()))
        client = FMCSAClient(settings, db, http_client=httpx.AsyncClient(transport=transport))
        resp = asyncio.run(client.get_carrier(SUBJECT))
        assert resp.history.status == "not_recorded" and resp.linkage.status == "not_checked"
        with db.session() as conn:
            assert conn.execute("SELECT COUNT(*) FROM carrier_snapshots").fetchone()[0] == 0


# =============================================================================
# 7. CLIs
# =============================================================================


def _handler(records: dict[str, dict[str, Any]], supp: dict[str, Any]):
    def handle(request: httpx.Request) -> httpx.Response:
        if any(ds in request.url.path for ds in SUPPLEMENTAL_DATASET_IDS):
            return supplemental_response(request, supp)
        qs = parse_qs(urlparse(str(request.url)).query)
        if "dot_number" in qs:
            rec = records.get(qs["dot_number"][0])
            return httpx.Response(200, json=[rec] if rec else [])
        where = qs.get("$where", [""])[0]
        if where.startswith("dot_number in ("):
            dots = [d.strip() for d in where[len("dot_number in (") : -1].split(",")]
            return httpx.Response(200, json=[records[d] for d in dots if d in records])
        return httpx.Response(200, json=[])

    return handle


class TestSnapshotRefreshCLI:
    def test_refresh_records_bipd_lapse_and_engine_scores_it(self, tmp_path: Path) -> None:
        db_path = str(tmp_path / "refresh.db")
        records = _records()
        supp = _supp()
        settings = Settings(database_path=db_path)
        transport = httpx.MockTransport(_handler(records, supp))
        db = Database(db_path)
        client = FMCSAClient(settings, db, http_client=httpx.AsyncClient(transport=transport))
        first = asyncio.run(client.get_carrier(SUBJECT))
        assert first.history.snapshot_count == 1
        db.close()

        # The insurer files a BMC-35 after our first observation.
        supp["insurance"][SUBJECT] = [ins_row(SUBJECT), cancel_row(SUBJECT, trans_date="20261120", effective_date="20261201")]
        time.sleep(0.01)
        code = snapshot_refresh.main(
            ["--db-path", db_path, "--pause", "0"],
            http_client=httpx.AsyncClient(transport=transport),
        )
        assert code == 0
        # Re-running immediately with no change records an observation but no transition.
        time.sleep(0.01)
        assert snapshot_refresh.main(
            ["--db-path", db_path, "--dot", SUBJECT, "--pause", "0"],
            http_client=httpx.AsyncClient(transport=transport),
        ) == 0

        db = Database(db_path)
        hist = HistoryStore(db).summary(SUBJECT)
        assert hist.snapshot_count == 2 and hist.observation_count == 3
        lapse = [t for t in hist.transitions if t.field == "insurance.bipd_status"]
        assert [(t.old_value, t.new_value, t.direction) for t in lapse] == [("active", "cancelled", "adverse")]
        client = FMCSAClient(settings, db, http_client=httpx.AsyncClient(transport=transport))
        after = asyncio.run(client.get_carrier(SUBJECT))
        pts = {f.code: f.points for f in after.risk.factors}
        assert pts["OBSERVED_BIPD_LAPSE"] == 12 and pts["BIPD_INSURANCE_CANCELLED"] == 25
        assert after.history.transition_count >= 1

    def test_outage_during_refresh_is_not_a_transition(self, tmp_path: Path) -> None:
        db_path = str(tmp_path / "outage.db")
        records, supp = _records(), _supp()
        transport = httpx.MockTransport(_handler(records, supp))
        assert snapshot_refresh.main(["--db-path", db_path, "--dot", SUBJECT, "--pause", "0"],
                                     http_client=httpx.AsyncClient(transport=transport)) == 0
        supp["status"] = {"c5y8-a4uz": 503, "inys-ebih": 503}
        time.sleep(0.01)
        assert snapshot_refresh.main(["--db-path", db_path, "--dot", SUBJECT, "--pause", "0"],
                                     http_client=httpx.AsyncClient(transport=transport)) == 0
        hist = HistoryStore(Database(db_path)).summary(SUBJECT)
        assert hist.transition_count == 0 and hist.observation_count == 2

    def test_rejects_bad_input(self) -> None:
        assert snapshot_refresh.main(["--dot", "abc"]) == 2
        assert snapshot_refresh.main(["--limit", "0"]) == 2


class TestLinkageIndexCLI:
    def _write_census(self, path: Path, n: int) -> None:
        with path.open("w", newline="") as handle:
            w = csv.writer(handle)
            w.writerow(["DOT_NUMBER", "LEGAL_NAME", "STATUS_CODE", "ADD_DATE", "PHONE", "EMAIL_ADDRESS",
                        "PHY_STREET", "PHY_CITY", "PHY_STATE", "PHY_ZIP"])
            for i in range(1, n + 1):
                phone = "8886440100" if i % 50 == 0 else f"615{644 + i % 300:03d}{i % 10000:04d}"
                w.writerow([i, f"CARRIER {i}", "A" if i % 7 else "I", "20200101", phone,
                            f"ops{i}@carrier{i}.com", f"{i} MAIN ST", "NASHVILLE", "TN", "37201"])
            w.writerow(["not-a-dot", "BAD ROW", "A", "", "", "", "", "", "", ""])

    def test_streams_census_csv_in_chunks_idempotently(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        census = tmp_path / "census.csv"
        self._write_census(census, 1200)
        db_path = str(tmp_path / "idx.db")
        args = ["--census-csv", str(census), "--db-path", db_path, "--chunk", "100", "--stats"]
        assert linkage_index.main(args) == 0
        first = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert linkage_index.main(args) == 0
        second = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert first == second
        assert first["entities"] == 1200
        assert first["keys_by_kind"]["email"] == 1200
        assert first["shared_hubs_over_fanout"] == {"phone": 1}  # 24 carriers share 888-644-0100

    def test_oos_csv_flags_and_from_cache(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        census = tmp_path / "census.csv"
        self._write_census(census, 30)
        oos = tmp_path / "oos.csv"
        oos.write_text("DOT_NUMBER,OOS_DATE,RESCIND_DATE\n5,20260101,\n6,20250101,20250301\n6,20260201,\n7,20240101,20240201\n")
        db_path = str(tmp_path / "idx.db")
        assert linkage_index.main(["--census-csv", str(census), "--oos-csv", str(oos), "--db-path", db_path, "--chunk", "100"]) == 0
        db = Database(db_path)
        with db.session() as conn:
            flags = dict(conn.execute("SELECT dot_number, oos_in_effect FROM linkage_entities WHERE dot_number IN ('5','6','7','8')").fetchall())
        assert flags == {"5": 1, "6": 1, "7": 0, "8": None}
        db.upsert_carrier_cache(
            dot_number="9100001", raw_record=_carrier("9100001", phone="6156449999"), legal_name="CACHED",
            dba_name="", phy_state="TN", status_code="A", risk_score=0, risk_level="LOW",
        )
        assert linkage_index.main(["--from-cache", "--db-path", db_path, "--stats"]) == 0
        stats = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert stats["entities"] == 31

    def test_requires_a_source(self) -> None:
        assert linkage_index.main([]) == 2


# =============================================================================
# Gate regressions: never call a carrier revoked, or its cover reduced, when it is not
# =============================================================================


class TestGateRegressions:
    @pytest.mark.parametrize(("overall", "expected"), [("ACTIVE", False), ("INACTIVE", True), ("PENDING", None), ("NONE_ON_FILE", None)])
    def test_past_orders_never_mark_a_carrier_revoked(self, overall: str, expected: bool | None) -> None:
        order = RevocationOrder(order_type="Revocation", kind="revocation", serve_date="2020-01-01")
        supp = SupplementalData(
            authority=AuthoritySummary(status="ok", overall=overall),
            revocations=RevocationSummary(status="ok", total_orders=1, orders=[order]),
        )
        assert entity_flags(supp)[1] is expected

    def test_inactive_authority_link_is_not_described_as_revoked_or_suspended(self) -> None:
        linkage = CarrierLinkage(
            status="ok",
            links=[
                LinkedCarrier(
                    linked_dot="271225", linked_legal_name="OTHER INC", linked_status="Active", linked_status_code="A",
                    linked_revoked=True, matched_on=["phone"], adverse=True, strong_match=True,
                )
            ],
        )
        resp = build_carrier_response(_make_clean_active_record(), cached=False, linkage=linkage)
        factor = next(f for f in resp.risk.factors if f.code == "CHAMELEON_LINK_AUTHORITY_INACTIVE")
        text = f"{factor.label} {factor.detail}".lower()
        assert "inactive or withdrawn" in text
        assert "revoked" not in text and "suspended" not in text

    def test_renewing_the_primary_policy_under_an_excess_layer_is_not_a_limit_drop(self) -> None:
        def filing(day: str, limit: int, underlying: int | None) -> InsuranceFiling:
            return InsuranceFiling(
                form_label="BIPD", category="bipd", max_coverage_usd=limit, underlying_limit_usd=underlying,
                transaction_date=day, insurer_name="ALLIED",
            )

        raw = _make_clean_active_record()
        excess = filing("2026-03-01", 5_000_000, 1_000_000)

        def coverage(filings: list[InsuranceFiling]) -> Any:
            supp = SupplementalData(insurance=InsuranceSummary(status="ok", filings=filings))
            return observable_state(normalize_carrier(raw), raw, supp)["insurance.bipd_coverage_usd"]

        before = coverage([excess, filing("2026-01-01", 1_000_000, None)])
        after = coverage([filing("2026-06-01", 1_000_000, None), excess])
        assert before == after == 1_000_000
        assert coverage([excess]) == 5_000_000
