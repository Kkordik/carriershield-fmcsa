"""FMCSA Socrata Open Data API client with strict SoQL hardening and caching.

Census dataset az4n-8mr2 is the primary record. Insurance (c5y8-a4uz), authority
revocation/suspension orders (wb4f-neki) and crash reports (aayw-vxb3) are fetched in
parallel as best-effort enrichment: any of them failing leaves the lookup intact.
"""

from __future__ import annotations

import asyncio
import calendar
import contextlib
import logging
import re
import time
from datetime import date, datetime, timezone
from typing import Any

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.db import CachedCarrier, Database
from app.models import (
    CarrierProfile,
    CarrierResponse,
    CrashRecord,
    CrashSummary,
    DatasetFetchStatus,
    InsuranceFiling,
    InsuranceSummary,
    RevocationOrder,
    RevocationSummary,
    SearchResultItem,
    SupplementalData,
)
from app.risk_engine import evaluate_carrier_risk, parse_fmcsa_date

logger = logging.getLogger(__name__)


class FMCSAValidationError(ValueError):
    """Raised when user-supplied USDOT or search inputs fail strict validation."""


class FMCSANotFoundError(LookupError):
    """Raised when a USDOT carrier does not exist in FMCSA records."""


class FMCSAUpstreamError(RuntimeError):
    """Raised when FMCSA Socrata API fails after retries and no fallback cache exists."""


class SupplementalUnavailableError(RuntimeError):
    """A supplemental dataset request failed; the dataset is reported as unavailable."""


# ASCII digits only: \d would also accept Unicode digits that Socrata rejects.
DOT_RE = re.compile(r"^[0-9]{1,9}$")
SEARCH_WHITELIST_RE = re.compile(r"^[A-Za-z0-9 &.,\-/']+$")
# Comment/statement tokens only. SQL keywords are NOT blocked: real carriers are named
# "Union ..." / "Select ...", and the quoted, escaped literal already neutralizes them.
FORBIDDEN_SOQL_PATTERNS = re.compile(r"--|/\*|\*/|;")

# Valid FMCSA state/territory/province codes (US, DC, territories, Canada, Mexico)
VALID_STATE_CODES: frozenset[str] = frozenset(
    {
        # US States + DC + Territories
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
        "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
        "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
        "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
        "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI",
        "WY", "PR", "VI", "GU", "AS", "MP",
        # Canadian provinces/territories in FMCSA census
        "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE",
        "QC", "SK", "YT",
        # Mexican states commonly in FMCSA census
        "AG", "BN", "BS", "CH", "CI", "CL", "CP", "CS", "DF", "DG",
        "EM", "GJ", "GR", "HG", "JA", "MX", "NA", "NL", "OA", "PU",
        "QE", "QI", "SI", "SL", "SO", "TA", "TB", "TL", "VC", "YU", "ZA",
    }
)

STATUS_LABELS: dict[str, str] = {
    "A": "Active",
    "I": "Inactive",
    "O": "Out of Service",
    "P": "Pending",
}

OPERATION_LABELS: dict[str, str] = {
    "A": "Interstate",
    "B": "Intrastate Only (HazMat)",
    "C": "Intrastate Only (Non-HazMat)",
}

SAFETY_RATING_LABELS: dict[str, str] = {
    "S": "Satisfactory",
    "C": "Conditional",
    "U": "Unsatisfactory",
}

CARGO_FIELD_LABELS: dict[str, str] = {
    "crgo_genfreight": "General Freight",
    "crgo_household": "Household Goods",
    "crgo_metalsheet": "Metal: Sheets, Coils, Rolls",
    "crgo_motoveh": "Motor Vehicles",
    "crgo_drivetow": "Drive / Tow Away",
    "crgo_logpole": "Logs, Poles, Beams, Lumber",
    "crgo_bldgmat": "Building Materials",
    "crgo_mobilehome": "Mobile Homes",
    "crgo_machlrg": "Machinery & Large Objects",
    "crgo_produce": "Fresh Produce",
    "crgo_liqgas": "Liquids / Gases",
    "crgo_intermodal": "Intermodal Containers",
    "crgo_passengers": "Passengers",
    "crgo_oilfield": "Oilfield Equipment",
    "crgo_livestock": "Livestock",
    "crgo_grainfeed": "Grain, Feed, Hay",
    "crgo_coalcoke": "Coal / Coke",
    "crgo_meat": "Meat",
    "crgo_garbage": "Garbage / Refuse",
    "crgo_usmail": "US Mail",
    "crgo_chem": "Chemicals",
    "crgo_drybulk": "Commodities Dry Bulk",
    "crgo_coldfood": "Refrigerated Food",
    "crgo_beverages": "Beverages",
    "crgo_paperprod": "Paper Products",
    "crgo_utility": "Utilities",
    "crgo_farmsupp": "Agricultural / Farm Supplies",
    "crgo_construct": "Construction",
    "crgo_waterwell": "Water Well",
}


def validate_dot_number(raw: str) -> str:
    """Strictly validate a USDOT number (digits only, 1-9 digits, non-zero)."""
    if not isinstance(raw, str):
        raise FMCSAValidationError("USDOT number must be a string of digits.")
    cleaned = raw.strip()
    if not DOT_RE.match(cleaned):
        raise FMCSAValidationError(
            "Invalid USDOT number. Enter digits only (1 to 9 digits, e.g. 264184)."
        )
    normalized = cleaned.lstrip("0")
    if not normalized:
        raise FMCSAValidationError("USDOT number must be greater than zero.")
    return normalized


def validate_state_code(state: str | None) -> str | None:
    """Validate optional 2-letter FMCSA state/province code."""
    if state is None or not state.strip():
        return None
    cleaned = state.strip().upper()
    if cleaned not in VALID_STATE_CODES:
        raise FMCSAValidationError(
            f"Invalid state code '{cleaned}'. Use a valid 2-letter US/CA/MX code (e.g. TX, WI, CA)."
        )
    return cleaned


def sanitize_search_query(q: str) -> str:
    """Strictly validate and sanitize company/DOT search queries against SoQL injection."""
    if not isinstance(q, str):
        raise FMCSAValidationError("Search query must be a text string.")
    # Phone keyboards auto-substitute typographic apostrophes.
    cleaned = " ".join(q.replace("\u2019", "'").replace("\u2018", "'").split())
    if len(cleaned) < 2 or len(cleaned) > 80:
        raise FMCSAValidationError("Search query must be between 2 and 80 characters.")
    if not SEARCH_WHITELIST_RE.match(cleaned):
        raise FMCSAValidationError(
            "Search query contains unsupported characters. Use letters, numbers, spaces, and basic punctuation (& . , - /)."
        )
    if FORBIDDEN_SOQL_PATTERNS.search(cleaned):
        raise FMCSAValidationError("Search query contains disallowed syntax.")
    # Allow apostrophes ONLY inside words (e.g., O'REILLY), rejecting trailing/quote-injection attempts.
    if "'" in cleaned:
        for idx, ch in enumerate(cleaned):
            if ch == "'":
                prev_ok = idx > 0 and cleaned[idx - 1].isalpha()
                next_ok = idx + 1 < len(cleaned) and cleaned[idx + 1].isalpha()
                if not (prev_ok and next_ok):
                    raise FMCSAValidationError(
                        "Apostrophes are only permitted inside company names (e.g. O'Reilly)."
                    )
    return cleaned


def escape_soql_literal(value: str) -> str:
    """Escape a validated string for safe inclusion inside single-quoted SoQL string literals."""
    return value.replace("'", "''")


def build_search_params(
    q: str,
    state: str | None = None,
    limit: int = 20,
    *,
    mode: str = "prefix",
) -> dict[str, str]:
    """Build hardened Socrata query parameters for carrier search."""
    clean_q = sanitize_search_query(q)
    clean_state = validate_state_code(state)
    bounded_limit = max(1, min(50, int(limit)))

    # Pure numeric search -> exact dot_number parameter (zero SoQL interpolation)
    if DOT_RE.match(clean_q):
        dot = validate_dot_number(clean_q)
        params: dict[str, str] = {"dot_number": dot, "$limit": "1"}
        if clean_state:
            params["phy_state"] = clean_state
        return params

    if mode == "fulltext":
        params = {"$q": clean_q, "$limit": str(bounded_limit)}
        if clean_state:
            params["phy_state"] = clean_state
        return params

    # Prefix match on legal_name or dba_name using upper() + strictly escaped literal
    soql_lit = escape_soql_literal(clean_q.upper())
    where_clause = (
        f"(starts_with(upper(legal_name), '{soql_lit}') "
        f"OR starts_with(upper(dba_name), '{soql_lit}'))"
    )
    if clean_state:
        where_clause = f"{where_clause} AND phy_state = '{clean_state}'"
    return {"$where": where_clause, "$limit": str(bounded_limit)}


def _clean_str(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _clean_int(raw: Any, default: int = 0) -> int:
    if raw is None:
        return default
    text = str(raw).strip().replace(",", "")
    if not text:
        return default
    try:
        return max(0, int(float(text)))
    except ValueError:
        return default


def _format_phone(raw: Any) -> str | None:
    text = _clean_str(raw)
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+1 ({digits[1:4]}) {digits[4:7]}-{digits[7:]}"
    return text


def _format_iso_date(raw: Any) -> str | None:
    parsed = parse_fmcsa_date(raw)
    return parsed.isoformat() if parsed else None


def normalize_carrier(raw: dict[str, Any], *, as_of: date | None = None) -> CarrierProfile:
    """Normalize a raw FMCSA Socrata az4n-8mr2 record into a structured CarrierProfile."""
    today = as_of or date.today()
    dot_number = str(raw.get("dot_number") or "").strip().lstrip("0") or "0"
    legal_name = _clean_str(raw.get("legal_name")) or f"USDOT {dot_number}"
    dba_name = _clean_str(raw.get("dba_name"))

    status_code = (str(raw.get("status_code") or "").strip().upper())
    status_label = STATUS_LABELS.get(status_code, status_code or "Unknown")

    op_code = _clean_str(raw.get("carrier_operation"))
    op_upper = op_code.upper() if op_code else None
    op_label = OPERATION_LABELS.get(op_upper, op_upper) if op_upper else None

    docket_prefix = _clean_str(raw.get("docket1prefix"))
    docket_num = _clean_str(raw.get("docket1"))
    docket_number = f"{docket_prefix}-{docket_num}" if (docket_prefix and docket_num) else docket_num

    mail_parts = [
        _clean_str(raw.get("carrier_mailing_street")),
        _clean_str(raw.get("carrier_mailing_city")),
        _clean_str(raw.get("carrier_mailing_state")),
        _clean_str(raw.get("carrier_mailing_zip")),
    ]
    mailing_address = ", ".join(p for p in mail_parts if p) or None

    add_dt = parse_fmcsa_date(raw.get("add_date"))
    authority_age_days = max(0, (today - add_dt).days) if add_dt else None

    mcs_mileage_raw = _clean_str(raw.get("mcs150_mileage"))
    mcs_mileage = _clean_int(mcs_mileage_raw, 0) if mcs_mileage_raw is not None else None
    mcs_year_raw = _clean_str(raw.get("mcs150_mileage_year"))
    mcs_year = mcs_year_raw if (mcs_year_raw and mcs_year_raw != "0") else None

    safety_rating = _clean_str(raw.get("safety_rating"))
    safety_upper = safety_rating.upper() if safety_rating else None
    safety_label = SAFETY_RATING_LABELS.get(safety_upper, safety_upper) if safety_upper else None

    hm_ind = str(raw.get("hm_ind") or "").strip().upper() == "Y"
    # FMCSA data dictionary: "U" = Undeliverable, otherwise blank.
    undeliv_phy = str(raw.get("undeliv_phy") or "").strip().upper() in {"U", "Y"}
    prior_revoke = str(raw.get("prior_revoke_flag") or "").strip().upper() == "Y"

    cargo_carried: list[str] = []
    for field_name, label in CARGO_FIELD_LABELS.items():
        if str(raw.get(field_name) or "").strip().upper() == "X":
            cargo_carried.append(label)
    if str(raw.get("crgo_cargoothr") or "").strip().upper() == "X":
        other_desc = _clean_str(raw.get("crgo_cargoothr_desc"))
        cargo_carried.append(f"Other ({other_desc})" if other_desc else "Other Cargo")

    return CarrierProfile(
        dot_number=dot_number,
        legal_name=legal_name,
        dba_name=dba_name,
        status_code=status_code,
        status_label=status_label,
        carrier_operation=op_upper,
        carrier_operation_label=op_label,
        classdef=_clean_str(raw.get("classdef")),
        business_org_desc=_clean_str(raw.get("business_org_desc")),
        docket_number=docket_number,
        docket_status_code=_clean_str(raw.get("docket1_status_code")),
        phy_street=_clean_str(raw.get("phy_street")),
        phy_city=_clean_str(raw.get("phy_city")),
        phy_state=_clean_str(raw.get("phy_state")),
        phy_zip=_clean_str(raw.get("phy_zip")),
        phy_country=_clean_str(raw.get("phy_country")),
        undeliv_phy=undeliv_phy,
        mailing_address=mailing_address,
        phone=_format_phone(raw.get("phone")),
        cell_phone=_format_phone(raw.get("cell_phone")),
        email_address=_clean_str(raw.get("email_address")),
        company_officer_1=_clean_str(raw.get("company_officer_1")),
        company_officer_2=_clean_str(raw.get("company_officer_2")),
        power_units=_clean_int(raw.get("power_units"), 0),
        truck_units=_clean_int(raw.get("truck_units"), 0),
        bus_units=_clean_int(raw.get("bus_units"), 0),
        total_drivers=_clean_int(raw.get("total_drivers"), 0),
        total_cdl=_clean_int(raw.get("total_cdl"), 0),
        mcs150_date=_format_iso_date(raw.get("mcs150_date")),
        mcs150_mileage=mcs_mileage,
        mcs150_mileage_year=mcs_year,
        add_date=add_dt.isoformat() if add_dt else None,
        authority_age_days=authority_age_days,
        hm_ind=hm_ind,
        safety_rating=safety_upper,
        safety_rating_label=safety_label,
        safety_rating_date=_format_iso_date(raw.get("safety_rating_date")),
        prior_revoke_flag=prior_revoke,
        prior_revoke_dot_number=_clean_str(raw.get("prior_revoke_dot_number")),
        cargo_carried=cargo_carried,
    )


# =============================================================================
# Supplemental datasets: live-verified schemas (see docs/SOCRATA_SCHEMAS.md)
# =============================================================================

INSURANCE_ROW_LIMIT = 200
REVOCATION_ROW_LIMIT = 200
CRASH_RECENT_LIMIT = 25
CRASH_GROUP_LIMIT = 500
CRASH_WINDOW_MONTHS = 24
MAX_FILINGS_KEPT = 60
MAX_ORDERS_KEPT = 40

INS_FORM_LABELS: dict[str, str] = {
    "BMC-91": "BIPD liability insurance",
    "BMC-91X": "BIPD liability insurance",
    "BMC-35": "BIPD cancellation notice",
    "BMC-34": "Cargo insurance",
    "BMC-83": "Cargo surety bond",
    "BMC-82": "Surety bond",
    "BMC-84": "Broker surety bond",
    "BMC-85": "Broker trust fund",
}

INS_TYPE_CATEGORIES: dict[str, str] = {
    "1": "bipd",
    "2": "cargo",
    "3": "bond",
    "4": "trust_fund",
}

CRASH_SELECT = (
    "crash_id,report_date,report_state,report_number,city,location,fatalities,injuries,"
    "tow_away,federal_recordable,hazmat_released,vehicles_in_accident"
)
CRASH_GROUP_FIELDS = "fatalities,injuries,tow_away,federal_recordable"


def _normalize_dot_text(raw: Any) -> str:
    """Socrata stores these as text; tolerate zero padding and whitespace on read."""
    text = str(raw or "").strip()
    if not text or not text.isascii() or not text.isdigit():
        return ""
    return text.lstrip("0") or "0"


def _money(raw: Any) -> int | None:
    text = str(raw if raw is not None else "").strip().replace(",", "").replace("$", "")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if value != value or value < 0 or value > 1e12:  # NaN / negative / absurd
        return None
    return int(round(value))


def _bounded_int(raw: Any, *, upper: int = 999) -> int:
    value = _clean_int(raw, 0)
    return min(value, upper)


def _yes(raw: Any) -> bool:
    return str(raw or "").strip().upper() in {"Y", "YES", "TRUE", "1"}


def _minus_months(day: date, months: int) -> date:
    total = day.year * 12 + (day.month - 1) - months
    year, month0 = divmod(total, 12)
    last_day = calendar.monthrange(year, month0 + 1)[1]
    return date(year, month0 + 1, min(day.day, last_day))


def parse_insurance_rows(
    rows: list[dict[str, Any]],
    dot_number: str,
    *,
    truncated: bool = False,
) -> InsuranceSummary:
    """Normalize c5y8-a4uz rows (deduplicated; the live dataset repeats identical rows)."""
    seen: set[tuple[Any, ...]] = set()
    filings: list[InsuranceFiling] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_dot = _normalize_dot_text(row.get("usdot_number"))
        if row_dot and row_dot != dot_number:
            continue
        form = (_clean_str(row.get("ins_form_code")) or "").upper() or None
        type_code = _clean_str(row.get("ins_type_code"))
        if form == "BMC-35":
            category = "bipd_cancellation"
        else:
            category = INS_TYPE_CATEGORIES.get(type_code or "", "other")
        filing = InsuranceFiling(
            docket_number=_clean_str(row.get("docket_number")),
            form_code=form,
            form_label=INS_FORM_LABELS.get(form or "", "Insurance filing"),
            type_code=type_code,
            class_code=_clean_str(row.get("ins_class_code")),
            category=category,
            max_coverage_usd=_money(row.get("max_cov_amount")),
            underlying_limit_usd=_money(row.get("underl_lim_amount")),
            policy_number=_clean_str(row.get("policy_no")),
            effective_date=_format_iso_date(row.get("effective_date")),
            transaction_date=_format_iso_date(row.get("trans_date")),
            insurer_name=_clean_str(row.get("insurance_company_name")),
        )
        key = tuple(filing.model_dump().values())
        if key in seen:
            continue
        seen.add(key)
        filings.append(filing)

    filings.sort(
        key=lambda f: (f.transaction_date or "", f.effective_date or "", f.max_coverage_usd or 0),
        reverse=True,
    )
    bipd = [f for f in filings if f.category == "bipd"]
    bipd_amounts = [f.max_coverage_usd for f in bipd if f.max_coverage_usd is not None]
    trans_dates = [f.transaction_date for f in filings if f.transaction_date]
    return InsuranceSummary(
        status="ok",
        total_filings=len(filings),
        bipd_filings=len(bipd),
        max_bipd_coverage_usd=max(bipd_amounts) if bipd_amounts else None,
        cargo_filings=sum(1 for f in filings if f.category == "cargo"),
        bond_filings=sum(1 for f in filings if f.category in {"bond", "trust_fund"}),
        cancellation_notices=sum(1 for f in filings if f.category == "bipd_cancellation"),
        latest_transaction_date=max(trans_dates) if trans_dates else None,
        truncated=truncated or len(filings) > MAX_FILINGS_KEPT,
        filings=filings[:MAX_FILINGS_KEPT],
    )


def _order_kind(description: str) -> str:
    text = description.lower()
    if "involuntary" in text:
        return "involuntary"
    if "voluntary" in text:
        return "voluntary"
    if "revoc" in text or "revok" in text:
        return "revocation"
    return "other"


def parse_revocation_rows(
    rows: list[dict[str, Any]],
    dot_number: str,
    *,
    truncated: bool = False,
) -> RevocationSummary:
    """Normalize wb4f-neki rows; identical orders (up to ~50 copies live) collapse to one."""
    by_key: dict[tuple[Any, ...], RevocationOrder] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_dot = _normalize_dot_text(row.get("usdot_number"))
        if row_dot and row_dot != dot_number:
            continue
        description = _clean_str(row.get("order1_type_desc")) or "Unspecified order"
        order = RevocationOrder(
            docket_number=_clean_str(row.get("docket_number")),
            authority_type=_clean_str(row.get("op_auth_type")),
            order_type=description,
            kind=_order_kind(description),
            serve_date=_format_iso_date(row.get("order1_serve_date")),
            effective_date=_format_iso_date(row.get("order1_effective_date")),
        )
        key = (
            order.docket_number,
            order.authority_type,
            order.order_type,
            order.serve_date,
            order.effective_date,
        )
        if key in by_key:
            by_key[key].duplicate_rows += 1
        else:
            by_key[key] = order

    orders = sorted(by_key.values(), key=lambda o: o.serve_date or "", reverse=True)
    serve_dates = [o.serve_date for o in orders if o.serve_date]
    return RevocationSummary(
        status="ok",
        total_orders=len(orders),
        involuntary_orders=sum(1 for o in orders if o.kind in {"involuntary", "revocation"}),
        voluntary_orders=sum(1 for o in orders if o.kind == "voluntary"),
        latest_serve_date=max(serve_dates) if serve_dates else None,
        truncated=truncated or len(orders) > MAX_ORDERS_KEPT,
        orders=orders[:MAX_ORDERS_KEPT],
    )


def parse_crash_rows(
    group_rows: list[dict[str, Any]],
    recent_rows: list[dict[str, Any]],
    dot_number: str,
    *,
    window_start: date,
    window_end: date,
) -> CrashSummary:
    """Build a 24-month crash summary from aayw-vxb3.

    ``group_rows`` are server-side aggregates (one row per distinct fatalities/injuries/
    tow_away combination with a ``crash_count``) so totals stay exact even for fleets
    with hundreds of crashes, while ``recent_rows`` holds the newest crash records.
    """
    total = fatal = injury = injury_only = tow = fatalities = injuries = 0
    for row in group_rows:
        if not isinstance(row, dict):
            continue
        count = _clean_int(row.get("crash_count"), 0)
        if count <= 0:
            continue
        fat = _bounded_int(row.get("fatalities"))
        inj = _bounded_int(row.get("injuries"))
        total += count
        fatalities += fat * count
        injuries += inj * count
        if fat > 0:
            fatal += count
        if inj > 0:
            injury += count
            if fat == 0:
                injury_only += count
        if _yes(row.get("tow_away")):
            tow += count

    recent: list[CrashRecord] = []
    seen_ids: set[str] = set()
    for row in recent_rows:
        if not isinstance(row, dict):
            continue
        row_dot = _normalize_dot_text(row.get("dot_number"))
        if row_dot and row_dot != dot_number:
            continue
        crash_id = _clean_str(row.get("crash_id"))
        if not crash_id or crash_id in seen_ids:
            continue
        seen_ids.add(crash_id)
        vehicles_raw = _clean_str(row.get("vehicles_in_accident"))
        recent.append(
            CrashRecord(
                crash_id=crash_id,
                report_date=_format_iso_date(row.get("report_date")),
                report_state=_clean_str(row.get("report_state")),
                city=_clean_str(row.get("city")),
                location=_clean_str(row.get("location")),
                report_number=_clean_str(row.get("report_number")),
                fatalities=_bounded_int(row.get("fatalities")),
                injuries=_bounded_int(row.get("injuries")),
                tow_away=_yes(row.get("tow_away")),
                federal_recordable=_yes(row.get("federal_recordable")),
                hazmat_released=_yes(row.get("hazmat_released")),
                vehicles_in_accident=_bounded_int(vehicles_raw) if vehicles_raw else None,
            )
        )
    recent.sort(key=lambda c: (c.report_date or "", c.crash_id), reverse=True)
    # If aggregates failed to parse but records exist, never under-report below them.
    total = max(total, len(recent))
    return CrashSummary(
        status="ok",
        window_months=CRASH_WINDOW_MONTHS,
        window_start=window_start.isoformat(),
        window_end=window_end.isoformat(),
        total_crashes=total,
        fatal_crashes=fatal,
        injury_crashes=injury,
        nonfatal_injury_crashes=injury_only,
        tow_away_crashes=tow,
        fatalities=fatalities,
        injuries=injuries,
        recent=recent[:CRASH_RECENT_LIMIT],
    )


def merge_supplemental(
    previous: SupplementalData | None,
    fresh: SupplementalData,
) -> SupplementalData:
    """Prefer fresh 'ok' data; keep a previous 'ok' dataset when the refresh failed."""
    if previous is None:
        return fresh
    merged = fresh.model_copy(deep=True)
    for name in ("insurance", "revocations", "crashes"):
        new_part = getattr(fresh, name)
        old_part = getattr(previous, name)
        if new_part.status != "ok" and old_part.status == "ok":
            setattr(merged, name, old_part.model_copy(deep=True))
    return merged


def load_supplemental(raw: dict[str, Any] | None) -> SupplementalData | None:
    if not raw:
        return None
    try:
        return SupplementalData.model_validate(raw)
    except ValidationError:
        # Corrupt / incompatible cache entry: treat as never fetched and re-hydrate.
        return None


def build_carrier_response(
    raw: dict[str, Any],
    *,
    cached: bool,
    stale: bool = False,
    fetched_at: float | None = None,
    supplemental: SupplementalData | None = None,
    as_of: date | None = None,
) -> CarrierResponse:
    profile = normalize_carrier(raw)
    supp = supplemental or SupplementalData()
    crashes = supp.crashes
    if crashes.status == "ok":
        crashes = crashes.model_copy(
            update={
                "crashes_per_100_power_units": round(
                    crashes.total_crashes * 100.0 / max(1, profile.power_units), 2
                )
            }
        )
    risk = evaluate_carrier_risk(
        raw,
        insurance=supp.insurance,
        revocations=supp.revocations,
        crashes=crashes,
        as_of=as_of,
    )
    fetched_iso = (
        datetime.fromtimestamp(fetched_at, tz=timezone.utc).isoformat()
        if fetched_at is not None
        else None
    )
    supp_iso = (
        datetime.fromtimestamp(supp.fetched_at, tz=timezone.utc).isoformat()
        if supp.fetched_at is not None
        else None
    )
    return CarrierResponse(
        carrier=profile,
        risk=risk,
        cached=cached,
        stale=stale,
        fetched_at=fetched_iso,
        insurance=supp.insurance,
        revocations=supp.revocations,
        crashes=crashes,
        datasets=DatasetFetchStatus(
            insurance=supp.insurance.status,
            revocations=supp.revocations.status,
            crashes=supp.crashes.status,
        ),
        supplemental_fetched_at=supp_iso,
    )


class FMCSAClient:
    """Async FMCSA Socrata Open Data API client with SQLite cache and retry resilience."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self._external_client = http_client is not None
        self._client = http_client or self._create_client()
        self._ttl_seconds = max(60.0, settings.cache_ttl_hours * 3600.0)
        self._search_ttl_seconds = max(60.0, settings.search_cache_ttl_hours * 3600.0)

    def _create_client(self) -> httpx.AsyncClient:
        headers = {
            "Accept": "application/json",
            "User-Agent": "CarrierShield-VelaGrid/1.0 (+https://carriershield.velagridlabs.com)",
        }
        if self.settings.socrata_app_token:
            headers["X-App-Token"] = self.settings.socrata_app_token
        return httpx.AsyncClient(
            headers=headers,
            timeout=httpx.Timeout(
                self.settings.fmcsa_timeout_seconds,
                connect=min(5.0, self.settings.fmcsa_timeout_seconds),
            ),
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    async def _request_socrata(self, params: dict[str, str]) -> list[dict[str, Any]]:
        """Execute a GET request to FMCSA Socrata with retries and backoff."""
        max_attempts = max(1, self.settings.fmcsa_max_retries)
        last_error: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                response = await self._client.get(
                    self.settings.socrata_base_url,
                    params=params,
                )
                if response.status_code == 200:
                    payload = response.json()
                    if not isinstance(payload, list):
                        raise FMCSAUpstreamError("Unexpected response format from FMCSA API.")
                    return payload

                if response.status_code in {429, 500, 502, 503, 504}:
                    retry_after_hdr = response.headers.get("Retry-After")
                    delay = min(5.0, 0.8 * (2 ** (attempt - 1)))
                    if retry_after_hdr and retry_after_hdr.isdigit():
                        delay = min(5.0, max(delay, float(retry_after_hdr)))
                    logger.warning(
                        "FMCSA API returned HTTP %s (attempt %s/%s); retrying in %.1fs",
                        response.status_code,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    last_error = FMCSAUpstreamError(
                        f"FMCSA API temporary error (HTTP {response.status_code})."
                    )
                    if attempt < max_attempts:
                        await asyncio.sleep(delay)
                        continue
                    raise last_error

                logger.error("FMCSA API rejected request with HTTP %s", response.status_code)
                raise FMCSAUpstreamError(
                    f"FMCSA data service returned HTTP {response.status_code}."
                )

            except httpx.HTTPError as exc:
                last_error = exc
                delay = min(5.0, 0.8 * (2 ** (attempt - 1)))
                logger.warning(
                    "FMCSA network/timeout error on attempt %s/%s: %s",
                    attempt,
                    max_attempts,
                    type(exc).__name__,
                )
                if attempt < max_attempts:
                    await asyncio.sleep(delay)
                    continue
                raise FMCSAUpstreamError(
                    "FMCSA public data service timed out. Please retry shortly."
                ) from exc
            except ValueError as exc:
                raise FMCSAUpstreamError("Invalid JSON received from FMCSA API.") from exc

        raise FMCSAUpstreamError("Unable to reach FMCSA public data service.") from last_error

    def _store_record(
        self,
        raw: dict[str, Any],
        *,
        supplemental: SupplementalData | None = None,
    ) -> tuple[CarrierResponse, float]:
        """Cache a census row. Without ``supplemental`` any cached enrichment is kept."""
        now = time.time()
        resp = build_carrier_response(
            raw, cached=False, stale=False, fetched_at=now, supplemental=supplemental
        )
        fetched_at = self.db.upsert_carrier_cache(
            dot_number=resp.carrier.dot_number,
            raw_record=raw,
            legal_name=resp.carrier.legal_name,
            dba_name=resp.carrier.dba_name or "",
            phy_state=resp.carrier.phy_state or "",
            status_code=resp.carrier.status_code,
            risk_score=resp.risk.score,
            risk_level=resp.risk.level,
            fetched_at=now,
            supplemental=supplemental.model_dump(mode="json") if supplemental else None,
            supplemental_fetched_at=supplemental.fetched_at if supplemental else None,
        )
        return resp, fetched_at

    # ------------------------------------------------------------------
    # Supplemental datasets (best effort, parallel, never fatal)
    # ------------------------------------------------------------------

    async def _get_supplemental_rows(self, url: str, params: dict[str, str]) -> list[dict[str, Any]]:
        """Single bounded attempt; any non-200 (429/5xx/4xx) or bad payload => unavailable."""
        timeout = max(0.5, self.settings.supplemental_timeout_seconds)
        request_timeout = httpx.Timeout(timeout, connect=min(2.5, timeout))
        try:
            response = await self._client.get(url, params=params, timeout=request_timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # One immediate retry for connection setup blips only; the caller's
            # asyncio.wait_for budget still bounds the total time spent.
            response = await self._client.get(url, params=params, timeout=request_timeout)
        if response.status_code != 200:
            raise SupplementalUnavailableError(f"HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise SupplementalUnavailableError("invalid JSON") from exc
        if not isinstance(payload, list):
            raise SupplementalUnavailableError("unexpected payload shape")
        return [row for row in payload if isinstance(row, dict)]

    async def _fetch_insurance(self, dot_number: str) -> InsuranceSummary:
        # Plain equality filter: Socrata binds the value, no SoQL string is built.
        rows = await self._get_supplemental_rows(
            self.settings.socrata_insurance_url,
            {
                "usdot_number": dot_number,
                "$order": "trans_date DESC",
                "$limit": str(INSURANCE_ROW_LIMIT),
            },
        )
        return parse_insurance_rows(
            rows, dot_number, truncated=len(rows) >= INSURANCE_ROW_LIMIT
        )

    async def _fetch_revocations(self, dot_number: str) -> RevocationSummary:
        rows = await self._get_supplemental_rows(
            self.settings.socrata_revocations_url,
            {
                "usdot_number": dot_number,
                "$order": "order1_serve_date DESC",
                "$limit": str(REVOCATION_ROW_LIMIT),
            },
        )
        return parse_revocation_rows(
            rows, dot_number, truncated=len(rows) >= REVOCATION_ROW_LIMIT
        )

    async def _fetch_crashes(self, dot_number: str, today: date) -> CrashSummary:
        window_start = _minus_months(today, CRASH_WINDOW_MONTHS)
        # report_date is YYYYMMDD text, so a lexical >= on a server-built digit string is exact.
        window_clause = f"report_date >= '{window_start.strftime('%Y%m%d')}'"
        groups, recent = await asyncio.gather(
            self._get_supplemental_rows(
                self.settings.socrata_crashes_url,
                {
                    "dot_number": dot_number,
                    "$where": window_clause,
                    "$select": f"{CRASH_GROUP_FIELDS},count(*) AS crash_count",
                    "$group": CRASH_GROUP_FIELDS,
                    "$limit": str(CRASH_GROUP_LIMIT),
                },
            ),
            self._get_supplemental_rows(
                self.settings.socrata_crashes_url,
                {
                    "dot_number": dot_number,
                    "$where": window_clause,
                    "$select": CRASH_SELECT,
                    "$order": "report_date DESC, crash_id DESC",
                    "$limit": str(CRASH_RECENT_LIMIT),
                },
            ),
        )
        return parse_crash_rows(
            groups, recent, dot_number, window_start=window_start, window_end=today
        )

    async def fetch_supplemental(
        self,
        raw_dot: str,
        *,
        as_of: date | None = None,
    ) -> SupplementalData:
        """Fetch insurance, revocations and crashes concurrently. Never raises for upstream errors."""
        dot_number = validate_dot_number(raw_dot)
        if not self.settings.supplemental_enabled:
            return SupplementalData()
        today = as_of or date.today()
        budget = max(0.5, self.settings.supplemental_timeout_seconds) + 1.0
        names = ("insurance", "revocations", "crashes")
        results = await asyncio.gather(
            asyncio.wait_for(self._fetch_insurance(dot_number), budget),
            asyncio.wait_for(self._fetch_revocations(dot_number), budget),
            asyncio.wait_for(self._fetch_crashes(dot_number, today), budget),
            return_exceptions=True,
        )
        parts: dict[str, Any] = {}
        defaults = {
            "insurance": InsuranceSummary,
            "revocations": RevocationSummary,
            "crashes": CrashSummary,
        }
        for name, result in zip(names, results):
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                # Log the exception type only: messages could echo upstream bodies.
                logger.warning(
                    "Supplemental FMCSA dataset '%s' unavailable for USDOT %s: %s",
                    name,
                    dot_number,
                    type(result).__name__,
                )
                parts[name] = defaults[name](status="unavailable")
            else:
                parts[name] = result
        return SupplementalData(**parts, fetched_at=time.time())

    def _supplemental_needs_refresh(self, supp: SupplementalData | None) -> bool:
        if not self.settings.supplemental_enabled:
            return False
        if supp is None or supp.fetched_at is None:
            return True
        age = time.time() - supp.fetched_at
        if age > self._ttl_seconds:
            return True
        statuses = (supp.insurance.status, supp.revocations.status, supp.crashes.status)
        if "not_queried" in statuses:
            return True
        return "unavailable" in statuses and age > max(
            0.0, self.settings.supplemental_retry_seconds
        )

    async def _hydrate_cached(self, entry: CachedCarrier) -> SupplementalData | None:
        """Return cached enrichment, (re)fetching it for legacy or partially failed rows."""
        supp = load_supplemental(entry.supplemental)
        if not self._supplemental_needs_refresh(supp):
            return supp
        fresh = merge_supplemental(supp, await self.fetch_supplemental(entry.dot_number))
        resp = build_carrier_response(
            entry.raw_record, cached=True, fetched_at=entry.fetched_at, supplemental=fresh
        )
        self.db.update_supplemental(
            entry.dot_number,
            supplemental=fresh.model_dump(mode="json"),
            supplemental_fetched_at=fresh.fetched_at or time.time(),
            risk_score=resp.risk.score,
            risk_level=resp.risk.level,
        )
        return fresh

    @staticmethod
    async def _discard(task: asyncio.Task[Any]) -> None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def get_carrier(self, raw_dot: str) -> CarrierResponse:
        """Fetch a single carrier by USDOT number using 12h SQLite cache."""
        dot_number = validate_dot_number(raw_dot)

        cached = self.db.get_cached_carrier(dot_number, ttl_seconds=self._ttl_seconds)
        if cached is not None:
            supp = await self._hydrate_cached(cached)
            return build_carrier_response(
                cached.raw_record,
                cached=True,
                stale=False,
                fetched_at=cached.fetched_at,
                supplemental=supp,
            )

        # Census + the three supplemental datasets run concurrently.
        supp_task: asyncio.Task[SupplementalData] = asyncio.create_task(
            self.fetch_supplemental(dot_number)
        )
        try:
            rows = await self._request_socrata({"dot_number": dot_number, "$limit": "1"})
        except FMCSAUpstreamError:
            stale = self.db.get_cached_carrier(
                dot_number,
                ttl_seconds=self._ttl_seconds,
                allow_stale=True,
            )
            if stale is not None:
                logger.info("Serving stale cached record for USDOT %s during upstream error", dot_number)
                supp = merge_supplemental(load_supplemental(stale.supplemental), await supp_task)
                return build_carrier_response(
                    stale.raw_record,
                    cached=True,
                    stale=True,
                    fetched_at=stale.fetched_at,
                    supplemental=supp,
                )
            await self._discard(supp_task)
            raise
        except BaseException:
            await self._discard(supp_task)
            raise

        if not rows:
            await self._discard(supp_task)
            raise FMCSANotFoundError(f"USDOT {dot_number} was not found in FMCSA public records.")

        supplemental = await supp_task
        resp, _ = self._store_record(rows[0], supplemental=supplemental)
        return resp

    async def get_carriers_batch(
        self,
        raw_dots: list[str],
    ) -> tuple[list[CarrierResponse], list[str]]:
        """Fetch up to 20 carriers in order, batching cache misses into one Socrata query."""
        if not raw_dots or len(raw_dots) > 20:
            raise FMCSAValidationError("Batch screening requires between 1 and 20 USDOT numbers.")

        ordered_dots: list[str] = []
        seen: set[str] = set()
        for raw in raw_dots:
            dot = validate_dot_number(raw)
            if dot not in seen:
                seen.add(dot)
                ordered_dots.append(dot)

        cached_map = self.db.get_cached_carriers_bulk(
            ordered_dots,
            ttl_seconds=self._ttl_seconds,
        )
        missing = [d for d in ordered_dots if d not in cached_map]

        fetched_map: dict[str, CarrierResponse] = {}
        if missing:
            # All items in `missing` are strictly validated digits-only integers
            in_list = ",".join(missing)
            try:
                rows = await self._request_socrata(
                    {"$where": f"dot_number in ({in_list})", "$limit": str(len(missing))}
                )
            except FMCSAUpstreamError:
                # Serve stale data only if it covers every miss; otherwise an outage
                # would be misreported as "not found".
                for dot in missing:
                    entry = self.db.get_cached_carrier(
                        dot, ttl_seconds=self._ttl_seconds, allow_stale=True
                    )
                    if entry is None:
                        raise
                    fetched_map[dot] = build_carrier_response(
                        entry.raw_record,
                        cached=True,
                        stale=True,
                        fetched_at=entry.fetched_at,
                    )
                rows = []
            for row in rows:
                resp, _ = self._store_record(row)
                fetched_map[resp.carrier.dot_number] = resp

        results: list[CarrierResponse] = []
        not_found: list[str] = []
        for dot in ordered_dots:
            if dot in cached_map:
                entry = cached_map[dot]
                results.append(
                    build_carrier_response(
                        entry.raw_record,
                        cached=True,
                        stale=False,
                        fetched_at=entry.fetched_at,
                        supplemental=self._cached_supplemental_if_fresh(entry),
                    )
                )
            elif dot in fetched_map:
                results.append(fetched_map[dot])
            else:
                not_found.append(dot)

        return results, not_found

    def _cached_supplemental_if_fresh(self, entry: CachedCarrier) -> SupplementalData | None:
        """Batch screening reuses enrichment from earlier single lookups but never fetches it."""
        supp = load_supplemental(entry.supplemental)
        if supp is None or supp.fetched_at is None:
            return None
        if time.time() - supp.fetched_at > self._ttl_seconds:
            return None
        return supp

    async def search_carriers(
        self,
        q: str,
        *,
        state: str | None = None,
        limit: int = 20,
    ) -> tuple[list[SearchResultItem], bool]:
        """Search FMCSA carriers by USDOT number or company name with safe SoQL."""
        clean_q = sanitize_search_query(q)
        clean_state = validate_state_code(state)
        bounded_limit = max(1, min(50, int(limit)))

        cache_key = f"{clean_q.upper()}|{clean_state or ''}|{bounded_limit}"
        cached_rows = self.db.get_cached_search(
            cache_key,
            ttl_seconds=self._search_ttl_seconds,
        )
        if cached_rows is not None:
            return [self._row_to_search_item(row) for row in cached_rows], True

        params = build_search_params(clean_q, clean_state, bounded_limit, mode="prefix")
        rows = await self._request_socrata(params)

        # If a company name prefix query yields nothing, fall back to parameterized Socrata $q
        if not rows and not DOT_RE.match(clean_q):
            fallback_params = build_search_params(
                clean_q, clean_state, bounded_limit, mode="fulltext"
            )
            rows = await self._request_socrata(fallback_params)

        # Warm carrier cache for returned rows so clicking a search result is instant
        for row in rows:
            if row.get("dot_number"):
                self._store_record(row)

        self.db.upsert_search_cache(cache_key, rows, max_age_seconds=self._search_ttl_seconds)
        items = [self._row_to_search_item(row) for row in rows]
        return items, False

    @staticmethod
    def _row_to_search_item(raw: dict[str, Any]) -> SearchResultItem:
        profile = normalize_carrier(raw)
        risk = evaluate_carrier_risk(raw)
        return SearchResultItem(
            dot_number=profile.dot_number,
            legal_name=profile.legal_name,
            dba_name=profile.dba_name,
            status_code=profile.status_code,
            status_label=profile.status_label,
            phy_city=profile.phy_city,
            phy_state=profile.phy_state,
            power_units=profile.power_units,
            total_drivers=profile.total_drivers,
            add_date=profile.add_date,
            risk_score=risk.score,
            risk_level=risk.level,
        )
