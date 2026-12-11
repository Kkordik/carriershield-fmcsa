"""Append-only longitudinal history of what CarrierShield observed per USDOT.

Each lookup, batch row or refresh job run produces an *observable state*: a flat
dict of normalized values (BIPD policy status, latest BIPD limit and insurer,
operating-authority rollup, federal OOS order in effect, USDOT status, safety rating,
contact details, ...). Values that were not checked on that observation (a dataset
that did not answer) are ``None`` and never count as a change.

* A snapshot row is appended only when a known value differs from the last known
  value for that field (or a field becomes known for the first time). Re-observing
  an identical state only advances ``latest_observed_at`` / ``observation_count``.
* Each differing field appends a change event bounded by the previous observation
  (still old value) and this one (new value). Nothing is ever back-filled: history
  starts at the first observation, and an observation older than the latest one
  (a stale cache replay) records nothing.
* ``carrier_snapshots`` and ``carrier_change_events`` reject UPDATE and DELETE via
  SQLite triggers.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import date, datetime, timezone
from typing import Any

from app.db import Database
from app.models import (
    CarrierHistory,
    CarrierProfile,
    ObservedTransition,
    SupplementalData,
)
from app.risk_engine import bipd_policy_status

MAX_TRANSITIONS_RETURNED = 50

# field -> (category, human label)
FIELDS: dict[str, tuple[str, str]] = {
    "insurance.bipd_status": ("insurance", "BIPD insurance"),
    "insurance.bipd_coverage_usd": ("insurance", "Latest BIPD limit"),
    "insurance.bipd_insurer": ("insurance", "BIPD insurer"),
    "authority.overall": ("authority", "Operating authority"),
    "out_of_service.in_effect": ("out_of_service", "Federal OOS order"),
    "orders.latest_involuntary_serve_date": ("orders", "Involuntary suspension order"),
    "census.status_code": ("census", "USDOT status"),
    "census.safety_rating": ("census", "Safety rating"),
    "census.mcs150_date": ("census", "MCS-150 filing"),
    "contact.phone": ("contact", "Phone"),
    "contact.email": ("contact", "Email"),
    "contact.phy_address": ("contact", "Physical address"),
    "contact.mailing_address": ("contact", "Mailing address"),
    "identity.legal_name": ("identity", "Legal name"),
    "identity.dba_name": ("identity", "DBA name"),
    "fleet.power_units": ("fleet", "Power units"),
    "fleet.total_drivers": ("fleet", "Drivers"),
}
CONTACT_FIELDS = frozenset(f for f, (cat, _) in FIELDS.items() if cat == "contact")

_BIPD_RANK = {"active": 0, "unfiled": 1, "cancellation_pending": 2, "cancelled": 3}
_BIPD_LABEL = {
    "active": "Active",
    "unfiled": "No BIPD filing",
    "cancellation_pending": "Cancellation pending",
    "cancelled": "Cancelled (BMC-35)",
}
_AUTH_LABEL = {
    "ACTIVE": "Active",
    "PENDING": "Pending",
    "INACTIVE": "Inactive",
    "NONE_ON_FILE": "Not listed",
}
_STATUS_LABEL = {"A": "Active", "I": "Inactive", "O": "Out of Service", "P": "Pending"}
_RATING_RANK = {"S": 0, "": 1, "C": 2, "U": 3}
_RATING_LABEL = {"S": "Satisfactory", "C": "Conditional", "U": "Unsatisfactory", "": "Unrated"}


# --------------------------------------------------------------------------------------
# Observable state
# --------------------------------------------------------------------------------------


def observable_state(
    profile: CarrierProfile,
    raw: dict[str, Any],
    supplemental: SupplementalData | None,
    *,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Flat, JSON-safe state of one observation. ``None`` = not checked this time."""
    today = as_of or date.today()
    supp = supplemental or SupplementalData()
    ins = supp.insurance
    bipd = [f for f in ins.filings if f.category == "bipd"] if ins.status == "ok" else []
    # Prefer the primary layer: with a primary and an excess policy on file, renewing the
    # primary would otherwise read as the limit dropping from the excess amount.
    latest_bipd = next((f for f in bipd if not f.underlying_limit_usd), bipd[0] if bipd else None)
    revs = supp.revocations
    involuntary = (
        sorted(
            (o.serve_date for o in revs.orders if o.kind in {"involuntary", "revocation"} and o.serve_date),
            reverse=True,
        )
        if revs.status == "ok"
        else []
    )
    return {
        "insurance.bipd_status": bipd_policy_status(ins, today),
        "insurance.bipd_coverage_usd": (
            (latest_bipd.max_coverage_usd if latest_bipd else 0) if ins.status == "ok" else None
        ),
        "insurance.bipd_insurer": (
            ((latest_bipd.insurer_name or "").upper() if latest_bipd else "") if ins.status == "ok" else None
        ),
        "authority.overall": supp.authority.overall if supp.authority.status == "ok" else None,
        "out_of_service.in_effect": (
            bool(supp.out_of_service.in_effect) if supp.out_of_service.status == "ok" else None
        ),
        "orders.latest_involuntary_serve_date": (
            (involuntary[0] if involuntary else "") if revs.status == "ok" else None
        ),
        "census.status_code": profile.status_code or "",
        "census.safety_rating": profile.safety_rating or "",
        "census.mcs150_date": profile.mcs150_date or "",
        "contact.phone": _phone_digits(raw.get("phone")) or _phone_digits(raw.get("cell_phone")),
        "contact.email": str(raw.get("email_address") or "").strip().lower(),
        "contact.phy_address": _address_key(
            raw.get("phy_street"), raw.get("phy_city"), raw.get("phy_state"), raw.get("phy_zip")
        ),
        "contact.mailing_address": _address_key(
            raw.get("carrier_mailing_street"),
            raw.get("carrier_mailing_city"),
            raw.get("carrier_mailing_state"),
            raw.get("carrier_mailing_zip"),
        ),
        "identity.legal_name": (profile.legal_name or "").upper(),
        "identity.dba_name": (profile.dba_name or "").upper(),
        "fleet.power_units": int(profile.power_units),
        "fleet.total_drivers": int(profile.total_drivers),
    }


def _phone_digits(raw: Any) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    return digits[1:] if len(digits) == 11 and digits.startswith("1") else digits


def _address_key(street: Any, city: Any, state: Any, zip_code: Any) -> str:
    """Upper-cased, whitespace-collapsed STREET|CITY|ST|ZIP5 ('' when no street).

    Deliberately lighter than the linkage normalizer: a move to a PO box is a
    change worth recording even though a PO box is never used as a linkage key.
    """
    def clean(value: Any) -> str:
        return " ".join(re.sub(r"[^A-Z0-9# ]", " ", str(value or "").upper()).split())

    if not clean(street):
        return ""
    zip5 = re.sub(r"\D", "", str(zip_code or ""))[:5]
    return f"{clean(street)}|{clean(city)}|{clean(state)}|{zip5}"


def fingerprint(state: dict[str, Any]) -> str:
    canonical = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


# --------------------------------------------------------------------------------------
# Transition classification
# --------------------------------------------------------------------------------------


def classify(field: str, old: Any, new: Any) -> str:
    """adverse / improved / neutral for one observed change."""
    if field == "insurance.bipd_status":
        a, b = _BIPD_RANK.get(str(old), 1), _BIPD_RANK.get(str(new), 1)
        return "adverse" if b > a else ("improved" if b < a else "neutral")
    if field == "insurance.bipd_coverage_usd":
        if isinstance(old, int) and isinstance(new, int):
            return "adverse" if new < old else ("improved" if new > old else "neutral")
        return "neutral"
    if field == "authority.overall":
        if new in {"PENDING", "INACTIVE"} and old in {"ACTIVE", "PENDING"} and old != new:
            return "adverse"
        if new == "ACTIVE":
            return "improved"
        return "neutral"
    if field == "out_of_service.in_effect":
        return "adverse" if new is True else "improved"
    if field == "census.status_code":
        if old == "A" and new != "A":
            return "adverse"
        return "improved" if new == "A" else "neutral"
    if field == "census.safety_rating":
        a, b = _RATING_RANK.get(str(old), 1), _RATING_RANK.get(str(new), 1)
        if b > a and new in {"C", "U"}:
            return "adverse"
        return "improved" if b < a else "neutral"
    if field == "census.mcs150_date":
        return "improved" if str(new) > str(old) else "neutral"
    if field == "orders.latest_involuntary_serve_date":
        return "adverse" if str(new) > str(old) else "neutral"
    return "neutral"


def display_value(field: str, value: Any) -> str:
    if value is None:
        return "not checked"
    if field == "insurance.bipd_status":
        return _BIPD_LABEL.get(str(value), str(value))
    if field == "insurance.bipd_coverage_usd":
        return f"${int(value):,}" if value else "none listed"
    if field == "authority.overall":
        return _AUTH_LABEL.get(str(value), str(value))
    if field == "out_of_service.in_effect":
        return "in effect" if value else "none in effect"
    if field == "census.status_code":
        return _STATUS_LABEL.get(str(value), str(value) or "missing")
    if field == "census.safety_rating":
        return _RATING_LABEL.get(str(value), str(value))
    if field == "contact.phone" and isinstance(value, str) and len(value) == 10:
        return f"({value[:3]}) {value[3:6]}-{value[6:]}"
    if field in {"contact.phy_address", "contact.mailing_address"} and isinstance(value, str) and value:
        street, city, state, zip5 = (value.split("|") + ["", "", "", ""])[:4]
        return f"{street}, {city}, {state} {zip5}".strip()
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return str(value) if value != "" else "none"


def transition_label(field: str, old: Any, new: Any) -> str:
    _, name = FIELDS.get(field, ("census", field))
    if field == "out_of_service.in_effect":
        return "Federal OOS order issued" if new else "Federal OOS order rescinded"
    if field == "orders.latest_involuntary_serve_date":
        return f"New involuntary suspension order served {new}"
    return f"{name}: {display_value(field, old)} → {display_value(field, new)}"


# --------------------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------------------


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds")


def _stored(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class HistoryStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def observe(
        self,
        dot_number: str,
        state: dict[str, Any],
        observed_at: float,
        *,
        source: str = "lookup",
    ) -> dict[str, int]:
        """Record one observation. Returns counts of what was written (for the CLI)."""
        result = {"snapshot": 0, "transitions": 0, "adverse": 0, "observed": 0}
        with self.db.session() as conn:
            if self.is_replay(conn, dot_number, observed_at):
                return result  # cached replay or out-of-order observation: nothing new
        with self.db.session() as conn:
            if not self.db.is_memory:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM carrier_observation WHERE dot_number = ?", (dot_number,)
            ).fetchone()
            if row is not None and observed_at <= float(row["latest_observed_at"]):
                return result
            result["observed"] = 1
            known = {k: v for k, v in state.items() if v is not None}
            if row is None:
                snap_id = self._insert_snapshot(conn, dot_number, state, observed_at, source)
                conn.execute(
                    "INSERT INTO carrier_observation (dot_number, observation_window_start, "
                    "latest_observed_at, snapshot_count, observation_count, last_snapshot_id, "
                    "last_known_json) VALUES (?, ?, ?, 1, 1, ?, ?)",
                    (dot_number, observed_at, observed_at, snap_id, _dump(known)),
                )
                result["snapshot"] = 1
                return result

            last_known: dict[str, Any] = json.loads(row["last_known_json"] or "{}")
            changes = [
                (field, last_known[field], value)
                for field, value in known.items()
                if field in last_known and last_known[field] != value
            ]
            newly_known = [f for f in known if f not in last_known]
            merged = {**last_known, **known}
            if not changes and not newly_known:
                conn.execute(
                    "UPDATE carrier_observation SET latest_observed_at = ?, "
                    "observation_count = observation_count + 1 WHERE dot_number = ?",
                    (observed_at, dot_number),
                )
                return result
            snap_id = self._insert_snapshot(conn, dot_number, state, observed_at, source)
            for field, old, new in changes:
                category = FIELDS.get(field, ("census", field))[0]
                direction = classify(field, old, new)
                conn.execute(
                    "INSERT INTO carrier_change_events (dot_number, observed_at, "
                    "previous_observed_at, from_snapshot_id, to_snapshot_id, field, category, "
                    "direction, old_value, new_value) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        dot_number, observed_at, float(row["latest_observed_at"]),
                        row["last_snapshot_id"], snap_id, field, category, direction,
                        _stored(old), _stored(new),
                    ),
                )
                result["transitions"] += 1
                result["adverse"] += direction == "adverse"
            conn.execute(
                "UPDATE carrier_observation SET latest_observed_at = ?, "
                "snapshot_count = snapshot_count + 1, observation_count = observation_count + 1, "
                "last_snapshot_id = ?, last_known_json = ? WHERE dot_number = ?",
                (observed_at, snap_id, _dump(merged), dot_number),
            )
            result["snapshot"] = 1
        return result

    @staticmethod
    def is_replay(conn: sqlite3.Connection, dot_number: str, observed_at: float) -> bool:
        """True when ``observed_at`` is not newer than the latest stored observation."""
        row = conn.execute(
            "SELECT latest_observed_at FROM carrier_observation WHERE dot_number = ?",
            (dot_number,),
        ).fetchone()
        return row is not None and observed_at <= float(row["latest_observed_at"])

    @staticmethod
    def _insert_snapshot(
        conn: sqlite3.Connection, dot: str, state: dict[str, Any], observed_at: float, source: str
    ) -> int:
        cur = conn.execute(
            "INSERT INTO carrier_snapshots (dot_number, observed_at, fingerprint, state_json, source) "
            "VALUES (?, ?, ?, ?, ?)",
            (dot, observed_at, fingerprint(state), _dump(state), source[:20]),
        )
        return int(cur.lastrowid)

    def summary(self, dot_number: str, conn: sqlite3.Connection | None = None) -> CarrierHistory:
        if conn is None:
            with self.db.session() as own:
                return self.summary(dot_number, own)
        obs = conn.execute(
            "SELECT * FROM carrier_observation WHERE dot_number = ?", (dot_number,)
        ).fetchone()
        if obs is None:
            return CarrierHistory(
                status="ok",
                note="Not observed yet. History starts at the first CarrierShield observation.",
            )
        counts = conn.execute(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN direction = 'adverse' THEN 1 ELSE 0 END) AS a "
            "FROM carrier_change_events WHERE dot_number = ?",
            (dot_number,),
        ).fetchone()
        events = conn.execute(
            "SELECT * FROM carrier_change_events WHERE dot_number = ? "
            "ORDER BY observed_at DESC, id DESC LIMIT ?",
            (dot_number, MAX_TRANSITIONS_RETURNED),
        ).fetchall()
        start = _iso(obs["observation_window_start"])
        transitions = [
            ObservedTransition(
                field=str(e["field"]),
                category=str(e["category"]),  # type: ignore[arg-type]
                direction=str(e["direction"]),  # type: ignore[arg-type]
                label=transition_label(
                    str(e["field"]), _loaded(e["field"], e["old_value"]), _loaded(e["field"], e["new_value"])
                ),
                old_value=e["old_value"],
                new_value=e["new_value"],
                observed_at=_iso(e["observed_at"]) or "",
                previous_observed_at=_iso(e["previous_observed_at"]),
            )
            for e in events
        ]
        total = int(counts["n"] or 0)
        adverse = int(counts["a"] or 0)
        snapshots = int(obs["snapshot_count"])
        shown = (start or "")[:16].replace("T", " ")
        if total == 0:
            note = (
                f"Observation started {shown} UTC. {snapshots} snapshot"
                f"{'' if snapshots == 1 else 's'}, 0 transitions observed so far. "
                "History before the first observation is not reconstructed."
            )
        else:
            note = (
                f"Observed since {shown} UTC: {snapshots} snapshots, {total} transition"
                f"{'' if total == 1 else 's'} ({adverse} adverse). "
                "History before the first observation is not reconstructed."
            )
        return CarrierHistory(
            status="ok",
            observation_window_start=start,
            latest_observed_at=_iso(obs["latest_observed_at"]),
            snapshot_count=snapshots,
            observation_count=int(obs["observation_count"]),
            transition_count=total,
            adverse_transition_count=adverse,
            transitions=transitions,
            note=note,
        )

    def tracked_dots(self, *, limit: int, after: int = -1) -> list[str]:
        """Observed USDOTs in numeric order (keyset pagination for the refresh job)."""
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT dot_number FROM carrier_observation "
                "WHERE CAST(dot_number AS INTEGER) > ? ORDER BY CAST(dot_number AS INTEGER) LIMIT ?",
                (after, limit),
            ).fetchall()
        return [str(r["dot_number"]) for r in rows]


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _loaded(field: str, stored: Any) -> Any:
    """Inverse of _stored for display."""
    if stored is None:
        return None
    if field == "out_of_service.in_effect":
        return stored == "true"
    if field in {"insurance.bipd_coverage_usd", "fleet.power_units", "fleet.total_drivers"}:
        try:
            return int(stored)
        except ValueError:
            return stored
    return stored
