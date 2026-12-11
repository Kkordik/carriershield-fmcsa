"""Cross-entity shared-contact linkage ("chameleon carrier" candidates).

Every indexed USDOT record contributes normalized identifier keys:

* ``phone``   — 10-digit NANP numbers from ``phone`` / ``cell_phone`` / ``fax``
* ``email``   — the full, lower-cased address (never the domain alone)
* ``address`` — street | city | state | ZIP5 of the physical and mailing address

A lookup returns the other USDOT records that share a key with the subject, with the
evidence (``matched_on``) and the linked record's status. Two layers keep legitimate
carriers from being flagged:

1. **Generic / placeholder patterns** are never keyed: invalid or fictitious phone
   numbers (``555`` exchange, repeated or sequential digits), placeholder emails
   (``none@``, ``@example.com``), PO boxes / mail drops / "c/o" / registered-agent
   addresses, and identifiers on known BOC-3 / process-agent / filing-service domains.
2. **Shared hubs** are suppressed by fanout: an identifier held by more than
   ``hub_fanout`` distinct USDOT records (a compliance agent, factoring company or
   registered agent) is reported as suppressed, not as a link.

Free webmail domains (gmail.com, yahoo.com, ...) never link by domain: only an exact
full-address match counts, as for any other email.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterable

from app.db import Database
from app.models import CarrierLinkage, LinkedCarrier, SuppressedHub
from app.risk_engine import PO_BOX_RE

DEFAULT_HUB_FANOUT = 6
MAX_LINKS_RETURNED = 25
MAX_FANOUT_COUNTED = 10_000
INDEXED_COUNT_TTL_SECONDS = 300.0

STATUS_LABELS = {"A": "Active", "I": "Inactive", "O": "Out of Service", "P": "Pending"}

# --------------------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------------------

_NON_DIGIT = re.compile(r"\D")
_SEQUENTIAL = {"0123456789", "1234567890", "9876543210", "0987654321"}


def normalize_phone(raw: Any) -> str | None:
    """10-digit NANP number, or None for anything blank, invalid or fictitious."""
    if raw is None:
        return None
    digits = _NON_DIGIT.sub("", str(raw))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return None
    area, exchange, line = digits[:3], digits[3:6], digits[6:]
    if area[0] in "01" or exchange[0] in "01":
        return None  # not a valid NANP area code / exchange
    if len(set(digits)) <= 2 or digits in _SEQUENTIAL:
        return None  # 2222222222, 2020202020, 1234567890 ...
    if exchange == "555":
        return None  # 555-xxxx is reserved / fictional
    if line == "0000" and len(set(area + exchange)) == 1:
        return None
    return digits


_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,63}$")
PLACEHOLDER_EMAIL_LOCALS = frozenset(
    {
        "none", "noemail", "no-email", "no_email", "no", "na", "n.a", "null", "nil",
        "unknown", "test", "noreply", "no-reply", "donotreply", "do-not-reply",
        "x", "xx", "xxx", "abc", "email", "mail", "nomail", "notavailable",
    }
)
PLACEHOLDER_EMAIL_DOMAINS = frozenset(
    {
        "none.com", "noemail.com", "nomail.com", "example.com", "example.org",
        "example.net", "test.com", "na.com", "fake.com", "domain.com", "email.address",
        "noneprovided.com", "unknown.com",
    }
)
# Domains (substring match) of BOC-3 process agents, registered agents and permit /
# filing services that file on behalf of many unrelated carriers.
GENERIC_AGENT_DOMAIN_KEYWORDS = (
    "boc3", "boc-3", "processagent", "process-agent", "registeredagent", "registered-agent",
    "dotcompliance", "truckingcompliance", "compliancesolutions", "permitservice",
    "permitsservice", "filingservice", "dotfiling", "fmcsafiling", "mcs150", "dotauthority",
    "truckingpermits", "dotregistration",
)


def normalize_email(raw: Any) -> str | None:
    """Lower-cased full address, or None for blanks, placeholders and agent domains."""
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text or not _EMAIL_RE.match(text):
        return None
    local, _, domain = text.rpartition("@")
    if local in PLACEHOLDER_EMAIL_LOCALS or domain in PLACEHOLDER_EMAIL_DOMAINS:
        return None
    return text


def is_generic_agent_email(email: str) -> bool:
    domain = email.rpartition("@")[2]
    return any(keyword in domain for keyword in GENERIC_AGENT_DOMAIN_KEYWORDS)


_ADDR_TOKENS = {
    "STREET": "ST", "STR": "ST", "AVENUE": "AVE", "AV": "AVE", "ROAD": "RD", "DRIVE": "DR",
    "BOULEVARD": "BLVD", "HIGHWAY": "HWY", "LANE": "LN", "COURT": "CT", "PLACE": "PL",
    "PARKWAY": "PKWY", "CIRCLE": "CIR", "TERRACE": "TER", "TRAIL": "TRL", "SUITE": "STE",
    "APARTMENT": "APT", "UNIT": "UNIT", "BUILDING": "BLDG", "FLOOR": "FL", "NORTH": "N",
    "SOUTH": "S", "EAST": "E", "WEST": "W", "NORTHEAST": "NE", "NORTHWEST": "NW",
    "SOUTHEAST": "SE", "SOUTHWEST": "SW", "FIRST": "1ST", "SECOND": "2ND", "THIRD": "3RD",
    "EXPRESSWAY": "EXPY", "FREEWAY": "FWY", "ROUTE": "RTE", "MOUNT": "MT", "SAINT": "ST",
}
GENERIC_ADDRESS_PATTERNS = re.compile(
    r"\b(?:REGISTERED AGENT|PROCESS AGENT|C ?/ ?O|CARE OF|GENERAL DELIVERY|UNKNOWN|NONE|"
    r"SAME AS|NOT PROVIDED|N ?/ ?A|PRIVATE MAILBOX|MAIL ?DROP|PMB)\b"
)
_ADDR_CLEAN = re.compile(r"[^A-Z0-9 /]")
_UNIT_WORDS = frozenset({"STE", "APT", "UNIT", "RM", "ROOM", "NO"})


def _clean_address_part(raw: Any) -> str:
    text = _ADDR_CLEAN.sub(" ", str(raw or "").upper())
    return " ".join(_ADDR_TOKENS.get(tok, tok) for tok in text.split())


def normalize_address(street: Any, city: Any, state: Any, zip_code: Any) -> str | None:
    """``STREET|CITY|ST|ZIP5`` or None for incomplete, PO-box and agent addresses."""
    raw_street = str(street or "").strip()
    if not raw_street or PO_BOX_RE.search(raw_street):
        return None
    if GENERIC_ADDRESS_PATTERNS.search(raw_street.upper()):
        return None
    clean_street = _clean_address_part(raw_street).replace("/", " ")
    # "STE 100", "SUITE 100", "#100" and "UNIT 100" all key as "100".
    clean_street = " ".join(t for t in clean_street.split() if t not in _UNIT_WORDS)
    clean_city = _clean_address_part(city).replace("/", " ")
    clean_state = _clean_address_part(state).replace(" ", "")
    zip5 = _NON_DIGIT.sub("", str(zip_code or ""))[:5]
    if not re.search(r"\d", clean_street) or not clean_city or len(clean_state) != 2:
        return None  # needs a house number, a city and a state to identify a premises
    return f"{clean_street}|{' '.join(clean_city.split())}|{clean_state}|{zip5}"


# Census JSON (az4n-8mr2) field names, plus the upper-case bulk CSV variants.
_PHONE_FIELDS = (("phone", ("phone", "telephone")), ("cell_phone", ("cell_phone", "cellphone")), ("fax", ("fax",)))
_EMAIL_FIELDS = (("email_address", ("email_address", "email")),)
_ADDRESS_FIELDS = (
    ("phy_address", ("phy_street",), ("phy_city",), ("phy_state",), ("phy_zip",)),
    (
        "mailing_address",
        ("carrier_mailing_street", "mailing_street", "mai_street"),
        ("carrier_mailing_city", "mailing_city", "mai_city"),
        ("carrier_mailing_state", "mailing_state", "mai_state"),
        ("carrier_mailing_zip", "mailing_zip", "mai_zip"),
    ),
)


def _first(record: dict[str, Any], names: tuple[str, ...]) -> Any:
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return value
    return None


@dataclass(frozen=True)
class IdentifierKey:
    kind: str  # phone | email | address
    value: str
    field: str
    generic: bool = False  # matches a known agent / filing-service pattern


def identifier_keys(record: dict[str, Any]) -> list[IdentifierKey]:
    """Normalized identifiers of one census record (lower-case keys expected)."""
    keys: list[IdentifierKey] = []
    seen: set[tuple[str, str, str]] = set()

    def add(kind: str, value: str | None, field: str, generic: bool = False) -> None:
        if value and (kind, value, field) not in seen:
            seen.add((kind, value, field))
            keys.append(IdentifierKey(kind, value, field, generic))

    for field, names in _PHONE_FIELDS:
        add("phone", normalize_phone(_first(record, names)), field)
    for field, names in _EMAIL_FIELDS:
        email = normalize_email(_first(record, names))
        if email:
            add("email", email, field, is_generic_agent_email(email))
    for field, street, city, state, zip_code in _ADDRESS_FIELDS:
        add(
            "address",
            normalize_address(
                _first(record, street), _first(record, city), _first(record, state), _first(record, zip_code)
            ),
            field,
        )
    return keys


def lower_keys(record: dict[str, Any]) -> dict[str, Any]:
    return {str(k).strip().lower(): v for k, v in record.items()}


def _dot_of(record: dict[str, Any]) -> str | None:
    text = str(record.get("dot_number") or "").strip()
    if text.endswith(".0"):
        text = text[:-2]
    if not text.isascii() or not text.isdigit() or len(text) > 9:
        return None
    return text.lstrip("0") or None


def _iso_date(raw: Any) -> str | None:
    digits = _NON_DIGIT.sub("", str(raw or ""))[:8]
    if len(digits) != 8:
        return None
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"


def _flag(value: bool | None) -> int | None:
    return None if value is None else int(bool(value))


# --------------------------------------------------------------------------------------
# Index writes
# --------------------------------------------------------------------------------------

_UPSERT_ENTITY_SQL = """
INSERT INTO linkage_entities (
    dot_number, legal_name, status_code, add_date, oos_in_effect, revoked, source, indexed_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(dot_number) DO UPDATE SET
    legal_name = excluded.legal_name,
    status_code = excluded.status_code,
    add_date = COALESCE(excluded.add_date, linkage_entities.add_date),
    -- An unknown flag (NULL) keeps the last known value instead of erasing it.
    oos_in_effect = COALESCE(excluded.oos_in_effect, linkage_entities.oos_in_effect),
    revoked = COALESCE(excluded.revoked, linkage_entities.revoked),
    source = excluded.source,
    indexed_at = excluded.indexed_at
"""


@dataclass(frozen=True)
class EntityRow:
    dot_number: str
    legal_name: str
    status_code: str
    add_date: str | None
    oos_in_effect: bool | None
    revoked: bool | None
    keys: tuple[IdentifierKey, ...]


def entity_from_record(
    raw: dict[str, Any],
    *,
    oos_in_effect: bool | None = None,
    revoked: bool | None = None,
) -> EntityRow | None:
    record = lower_keys(raw)
    dot = _dot_of(record)
    if dot is None:
        return None
    return EntityRow(
        dot_number=dot,
        legal_name=str(record.get("legal_name") or "").strip()[:200],
        status_code=str(record.get("status_code") or "").strip().upper()[:2],
        add_date=_iso_date(record.get("add_date")),
        oos_in_effect=oos_in_effect,
        revoked=revoked,
        keys=tuple(k for k in identifier_keys(record) if not k.generic),
    )


def write_entities(conn: sqlite3.Connection, rows: Iterable[EntityRow], *, source: str, now: float | None = None) -> int:
    """Upsert entities and replace their keys inside the caller's transaction."""
    ts = now if now is not None else time.time()
    batch = list(rows)
    if not batch:
        return 0
    conn.executemany(
        _UPSERT_ENTITY_SQL,
        [
            (
                r.dot_number, r.legal_name, r.status_code, r.add_date,
                _flag(r.oos_in_effect), _flag(r.revoked), source, ts,
            )
            for r in batch
        ],
    )
    conn.executemany("DELETE FROM linkage_keys WHERE dot_number = ?", [(r.dot_number,) for r in batch])
    conn.executemany(
        "INSERT OR IGNORE INTO linkage_keys (kind, value, dot_number, field) VALUES (?, ?, ?, ?)",
        [(k.kind, k.value, r.dot_number, k.field) for r in batch for k in r.keys],
    )
    return len(batch)


def set_entity_flags(
    conn: sqlite3.Connection, flags: Iterable[tuple[str, bool | None, bool | None]]
) -> int:
    """Set (dot, oos_in_effect, revoked) on already-indexed entities; None leaves a flag."""
    changed = 0
    for dot, oos, revoked in flags:
        cur = conn.execute(
            "UPDATE linkage_entities SET oos_in_effect = COALESCE(?, oos_in_effect), "
            "revoked = COALESCE(?, revoked) WHERE dot_number = ?",
            (_flag(oos), _flag(revoked), dot),
        )
        changed += cur.rowcount
    return changed


# --------------------------------------------------------------------------------------
# Lookup
# --------------------------------------------------------------------------------------


class LinkageIndex:
    """Reads and incremental writes against the linkage tables of one Database."""

    def __init__(self, db: Database, *, hub_fanout: int = DEFAULT_HUB_FANOUT) -> None:
        self.db = db
        self.hub_fanout = max(2, int(hub_fanout))
        self._count_lock = threading.Lock()
        self._count_cache: tuple[float, int] | None = None

    def index_record(
        self,
        raw: dict[str, Any],
        *,
        oos_in_effect: bool | None = None,
        revoked: bool | None = None,
        source: str = "lookup",
    ) -> None:
        row = entity_from_record(raw, oos_in_effect=oos_in_effect, revoked=revoked)
        if row is None:
            return
        with self.db.session() as conn:
            existed = conn.execute(
                "SELECT 1 FROM linkage_entities WHERE dot_number = ?", (row.dot_number,)
            ).fetchone()
            write_entities(conn, [row], source=source)
        if not existed:
            with self._count_lock:
                if self._count_cache is not None:
                    self._count_cache = (self._count_cache[0], self._count_cache[1] + 1)

    def indexed_records(self, conn: sqlite3.Connection | None = None) -> int:
        now = time.monotonic()
        with self._count_lock:
            if self._count_cache and now - self._count_cache[0] < INDEXED_COUNT_TTL_SECONDS:
                return self._count_cache[1]
        if conn is None:
            with self.db.session() as own:
                row = own.execute("SELECT COUNT(*) AS n FROM linkage_entities").fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) AS n FROM linkage_entities").fetchone()
        count = int(row["n"]) if row else 0
        with self._count_lock:
            self._count_cache = (now, count)
        return count

    def find_links(self, raw: dict[str, Any], conn: sqlite3.Connection | None = None) -> CarrierLinkage:
        if conn is None:
            with self.db.session() as own:
                return self.find_links(raw, own)
        record = lower_keys(raw)
        subject = _dot_of(record) or ""
        keys = identifier_keys(record)
        suppressed: list[SuppressedHub] = []
        # (kind, value) -> subject fields holding it
        wanted: dict[tuple[str, str], list[str]] = {}
        for key in keys:
            if key.generic:
                if not any(h.kind == key.kind and h.reason == "generic_agent_pattern" for h in suppressed):
                    suppressed.append(SuppressedHub(kind=key.kind, reason="generic_agent_pattern"))
                continue
            wanted.setdefault((key.kind, key.value), []).append(key.field)

        # linked dot -> {kind -> set of "subject_field ↔ linked_field"}
        matches: dict[str, dict[str, set[str]]] = {}
        for (kind, value), subject_fields in wanted.items():
            rows = conn.execute(
                "SELECT dot_number, field FROM linkage_keys "
                "WHERE kind = ? AND value = ? AND dot_number != ? LIMIT ?",
                (kind, value, subject, self.hub_fanout * 4),
            ).fetchall()
            others = {str(r["dot_number"]) for r in rows}
            if len(others) + 1 > self.hub_fanout:
                # Bounded count: a giant hub must not slow the lookup down.
                total = conn.execute(
                    "SELECT COUNT(*) AS n FROM (SELECT DISTINCT dot_number FROM linkage_keys "
                    "WHERE kind = ? AND value = ? LIMIT ?)",
                    (kind, value, MAX_FANOUT_COUNTED),
                ).fetchone()
                suppressed.append(
                    SuppressedHub(
                        kind=kind,  # type: ignore[arg-type]
                        reason="shared_hub_fanout",
                        fanout=max(int(total["n"]) if total else 0, len(others) + 1),
                    )
                )
                continue
            for r in rows:
                pairs = matches.setdefault(str(r["dot_number"]), {}).setdefault(kind, set())
                for sf in subject_fields:
                    pairs.add(f"{sf} ↔ {r['field']}")
        entities: dict[str, sqlite3.Row] = {}
        dots = list(matches)
        for start in range(0, len(dots), 500):
            chunk = dots[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT * FROM linkage_entities WHERE dot_number IN ({placeholders})", chunk
            ).fetchall():
                entities[str(row["dot_number"])] = row

        links: list[LinkedCarrier] = []
        for dot, kinds in matches.items():
            ent = entities.get(dot)
            if ent is None:
                continue
            status_code = str(ent["status_code"] or "")
            oos = None if ent["oos_in_effect"] is None else bool(ent["oos_in_effect"])
            revoked = None if ent["revoked"] is None else bool(ent["revoked"])
            matched_on = [k for k in ("phone", "email", "address") if k in kinds]
            links.append(
                LinkedCarrier(
                    linked_dot=dot,
                    linked_legal_name=str(ent["legal_name"] or f"USDOT {dot}"),
                    linked_status=STATUS_LABELS.get(status_code, status_code or "Unknown"),
                    linked_status_code=status_code,
                    linked_oos_in_effect=oos,
                    linked_revoked=revoked,
                    linked_add_date=ent["add_date"],
                    matched_on=matched_on,
                    matched_fields=sorted(p for k in matched_on for p in kinds[k]),
                    adverse=bool(oos) or bool(revoked) or (status_code not in ("", "A")),
                    strong_match=("phone" in kinds or "email" in kinds),
                )
            )
        links.sort(key=_link_sort_key)
        return CarrierLinkage(
            status="ok",
            indexed_records=self.indexed_records(conn),
            identifiers_checked=len(wanted) + sum(1 for k in keys if k.generic),
            hub_fanout_threshold=self.hub_fanout,
            suppressed_shared_hubs_count=len(suppressed),
            suppressed_hubs=suppressed,
            adverse_link_count=sum(1 for link in links if link.adverse),
            links=links[:MAX_LINKS_RETURNED],
        )


def _link_sort_key(link: LinkedCarrier) -> tuple[int, int, int]:
    if link.linked_oos_in_effect:
        rank = 0
    elif link.linked_revoked:
        rank = 1
    elif link.adverse:
        rank = 2
    else:
        rank = 3
    dot = int(link.linked_dot) if link.linked_dot.isdigit() else 0
    return (rank, 0 if link.strong_match else 1, dot)
