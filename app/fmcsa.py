"""FMCSA Socrata Open Data API client (dataset az4n-8mr2) with strict SoQL hardening and caching."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timezone
from typing import Any

import httpx

from app.config import Settings
from app.db import Database
from app.models import CarrierProfile, CarrierResponse, SearchResultItem
from app.risk_engine import evaluate_carrier_risk, parse_fmcsa_date

logger = logging.getLogger(__name__)


class FMCSAValidationError(ValueError):
    """Raised when user-supplied USDOT or search inputs fail strict validation."""


class FMCSANotFoundError(LookupError):
    """Raised when a USDOT carrier does not exist in FMCSA records."""


class FMCSAUpstreamError(RuntimeError):
    """Raised when FMCSA Socrata API fails after retries and no fallback cache exists."""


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


def build_carrier_response(
    raw: dict[str, Any],
    *,
    cached: bool,
    stale: bool = False,
    fetched_at: float | None = None,
) -> CarrierResponse:
    profile = normalize_carrier(raw)
    risk = evaluate_carrier_risk(raw)
    fetched_iso = (
        datetime.fromtimestamp(fetched_at, tz=timezone.utc).isoformat()
        if fetched_at is not None
        else None
    )
    return CarrierResponse(
        carrier=profile,
        risk=risk,
        cached=cached,
        stale=stale,
        fetched_at=fetched_iso,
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
            "User-Agent": "CarrierShield-VelaGrid/1.0 (+https://deckme.io)",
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

    def _store_record(self, raw: dict[str, Any]) -> tuple[CarrierResponse, float]:
        profile = normalize_carrier(raw)
        risk = evaluate_carrier_risk(raw)
        fetched_at = self.db.upsert_carrier_cache(
            dot_number=profile.dot_number,
            raw_record=raw,
            legal_name=profile.legal_name,
            dba_name=profile.dba_name or "",
            phy_state=profile.phy_state or "",
            status_code=profile.status_code,
            risk_score=risk.score,
            risk_level=risk.level,
        )
        fetched_iso = datetime.fromtimestamp(fetched_at, tz=timezone.utc).isoformat()
        resp = CarrierResponse(
            carrier=profile,
            risk=risk,
            cached=False,
            stale=False,
            fetched_at=fetched_iso,
        )
        return resp, fetched_at

    async def get_carrier(self, raw_dot: str) -> CarrierResponse:
        """Fetch a single carrier by USDOT number using 12h SQLite cache."""
        dot_number = validate_dot_number(raw_dot)

        cached = self.db.get_cached_carrier(dot_number, ttl_seconds=self._ttl_seconds)
        if cached is not None:
            return build_carrier_response(
                cached.raw_record,
                cached=True,
                stale=False,
                fetched_at=cached.fetched_at,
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
                return build_carrier_response(
                    stale.raw_record,
                    cached=True,
                    stale=True,
                    fetched_at=stale.fetched_at,
                )
            raise

        if not rows:
            raise FMCSANotFoundError(f"USDOT {dot_number} was not found in FMCSA public records.")

        resp, _ = self._store_record(rows[0])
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
                    )
                )
            elif dot in fetched_map:
                results.append(fetched_map[dot])
            else:
                not_found.append(dot)

        return results, not_found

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
