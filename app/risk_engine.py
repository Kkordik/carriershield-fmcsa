"""Deterministic Double-Brokering & Compliance Risk Scoring Engine.

Evaluates public U.S. DOT / FMCSA registration attributes to produce an explainable
0-100 risk score and tier (LOW / MODERATE / HIGH / CRITICAL).
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from app.models import RiskAssessment, RiskFactor

RISK_DISCLAIMER = (
    "CarrierShield risk scores are computed deterministically from public U.S. DOT / FMCSA "
    "registration records (dataset az4n-8mr2) as an automated verification aid only. They do not "
    "constitute legal advice, a credit rating, insurance verification, or a definitive finding of "
    "fraud or double-brokering. Always verify active operating authority, BOC-3, and Certificate of "
    "Insurance (COI) directly before tendering freight."
)

FREE_WEBMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "yahoo.com",
        "hotmail.com",
        "outlook.com",
        "aol.com",
        "live.com",
        "msn.com",
        "icloud.com",
        "ymail.com",
        "protonmail.com",
        "proton.me",
        "mail.com",
        "gmx.com",
    }
)

PO_BOX_RE = re.compile(
    r"(?i)(?:^|[\s,/#])(?:P\.?\s*O\.?\s*BOX|POST\s+OFFICE\s+BOX|POB\s+\d|PMB\s+\d)(?:\b|$)"
)


def parse_fmcsa_date(raw: Any) -> date | None:
    """Parse FMCSA dates stored as YYYYMMDD or YYYY-MM-DD."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text in {"0", "00000000", "NONE", "NULL"}:
        return None
    digits = re.sub(r"[^0-9]", "", text)
    if len(digits) == 8:
        try:
            year = int(digits[0:4])
            month = int(digits[4:6])
            day = int(digits[6:8])
            if 1900 <= year <= 2100:
                return date(year, month, day)
        except ValueError:
            return None
    return None


def _safe_int(raw: Any, default: int = 0) -> int:
    if raw is None:
        return default
    text = str(raw).strip().replace(",", "")
    if not text:
        return default
    try:
        return max(0, int(float(text)))
    except ValueError:
        return default


def _extract_email_domain(email: Any) -> str | None:
    if not email:
        return None
    text = str(email).strip().lower()
    if "@" not in text:
        return None
    domain = text.rsplit("@", 1)[-1].strip()
    return domain or None


def _is_po_box(street: str) -> bool:
    return bool(PO_BOX_RE.search(street))


def _score_to_level(score: int) -> str:
    if score >= 70:
        return "CRITICAL"
    if score >= 45:
        return "HIGH"
    if score >= 25:
        return "MODERATE"
    return "LOW"


def _level_summary(level: str) -> str:
    summaries = {
        "LOW": "Standard FMCSA compliance posture with no elevated double-brokering flags detected.",
        "MODERATE": "Moderate risk signals detected. Verify authority, COI, and dispatch contact before booking.",
        "HIGH": "Elevated compliance or double-brokering risk. Require manual authority, identity, and insurance verification.",
        "CRITICAL": "Critical compliance alert. Do not tender freight without direct manual verification and compliance sign-off.",
    }
    return summaries[level]


def evaluate_carrier_risk(
    record: dict[str, Any],
    *,
    as_of: date | None = None,
) -> RiskAssessment:
    """Compute deterministic Double-Brokering & Compliance Risk Score (0-100).

    Accepts either a raw FMCSA Socrata dictionary or a normalized carrier dict.
    """
    today = as_of or date.today()
    factors: list[RiskFactor] = []
    raw_points = 0

    status_code = str(record.get("status_code") or "").strip().upper()
    is_active = status_code == "A"
    is_unsatisfactory = str(record.get("safety_rating") or "").strip().upper() == "U"
    # Stability credits must never offset an inactive or Unsatisfactory-rated registration.
    credit_eligible = is_active and not is_unsatisfactory

    # Rule 1: Inactive / Non-Active FMCSA status (+45, critical)
    if not is_active:
        status_desc = {
            "I": "Inactive (I)",
            "O": "Out of Service (O)",
            "P": "Pending (P)",
            "": "Missing / Unverified",
        }.get(status_code, f"Non-Active ({status_code})")
        factors.append(
            RiskFactor(
                code="INACTIVE_STATUS",
                severity="critical",
                points=45,
                label="Inactive FMCSA Operating Status",
                detail=(
                    f"FMCSA status code is '{status_desc}' instead of Active ('A'). "
                    "Tendering freight to an inactive or out-of-service USDOT carries severe legal and cargo liability."
                ),
            )
        )
        raw_points += 45

    if is_unsatisfactory:
        factors.append(
            RiskFactor(
                code="UNSATISFACTORY_SAFETY_RATING",
                severity="critical",
                points=45,
                label="Unsatisfactory FMCSA Safety Rating",
                detail=(
                    "FMCSA lists an 'Unsatisfactory' safety rating. Under 49 CFR 385.13, carriers with a "
                    "final Unsatisfactory rating are prohibited from operating commercial motor vehicles."
                ),
            )
        )
        raw_points += 45

    # Rule 2: Authority age from add_date (<90d: +25, <180d: +12, >3y active: -8)
    add_dt = parse_fmcsa_date(record.get("add_date"))
    if add_dt is not None:
        age_days = max(0, (today - add_dt).days)
        if age_days < 90:
            factors.append(
                RiskFactor(
                    code="NEW_AUTHORITY_90D",
                    severity="high",
                    points=25,
                    label="Newly Registered Authority (< 90 Days)",
                    detail=(
                        f"Authority added on {add_dt.isoformat()} ({age_days} days ago). "
                        "Authorities under 90 days old represent the highest concentration of double-brokering and chameleon schemes."
                    ),
                )
            )
            raw_points += 25
        elif age_days < 180:
            factors.append(
                RiskFactor(
                    code="YOUNG_AUTHORITY_180D",
                    severity="moderate",
                    points=12,
                    label="Young Operating Authority (< 180 Days)",
                    detail=(
                        f"Authority added on {add_dt.isoformat()} ({age_days} days ago). "
                        "Many freight brokers require 6+ months of active operating history before granting credit."
                    ),
                )
            )
            raw_points += 12
        elif age_days > 1095 and credit_eligible:
            years = age_days // 365
            factors.append(
                RiskFactor(
                    code="ESTABLISHED_AUTHORITY",
                    severity="positive",
                    points=-8,
                    label="Established Operating History (> 3 Years)",
                    detail=(
                        f"Active authority registered on {add_dt.isoformat()} ({years}+ years on file with FMCSA)."
                    ),
                )
            )
            raw_points -= 8

    # Rule 3: Fleet anomaly (0 power units while active: +25; drivers > units * 4: +15; >= 10 units active: -6)
    power_units = _safe_int(record.get("power_units"), 0)
    total_drivers = _safe_int(record.get("total_drivers"), 0)

    if power_units == 0 and is_active:
        factors.append(
            RiskFactor(
                code="ZERO_POWER_UNITS",
                severity="high",
                points=25,
                label="Zero Power Units on Active Carrier",
                detail=(
                    "FMCSA census lists 0 power units on an active registration. "
                    "Active carriers with no registered equipment are a primary red flag for unauthorized re-brokering."
                ),
            )
        )
        raw_points += 25
    elif power_units > 0 and total_drivers > power_units * 4:
        ratio = total_drivers / power_units
        factors.append(
            RiskFactor(
                code="DRIVER_UNIT_ANOMALY",
                severity="high",
                points=15,
                label="Abnormal Driver-to-Truck Ratio",
                detail=(
                    f"Carrier reports {total_drivers:,} drivers for {power_units:,} power units "
                    f"({ratio:.1f} drivers per unit, exceeding the 4.0x threshold)."
                ),
            )
        )
        raw_points += 15
    elif power_units >= 10 and credit_eligible:
        factors.append(
            RiskFactor(
                code="LARGE_STABLE_FLEET",
                severity="positive",
                points=-6,
                label="Substantial Active Fleet (10+ Power Units)",
                detail=(
                    f"Carrier operates {power_units:,} registered power units and {total_drivers:,} drivers."
                ),
            )
        )
        raw_points -= 6

    # Rule 4: MCS-150 biennial update compliance (>24 months overdue: +18; missing: +12)
    mcs150_dt = parse_fmcsa_date(record.get("mcs150_date"))
    if mcs150_dt is None:
        factors.append(
            RiskFactor(
                code="MISSING_MCS150",
                severity="moderate",
                points=12,
                label="Missing MCS-150 Biennial Filing Date",
                detail=(
                    "No MCS-150 update date is recorded in FMCSA public census data. "
                    "Carriers must file Form MCS-150 biennially to maintain accurate fleet and safety records."
                ),
            )
        )
        raw_points += 12
    else:
        mcs_age_days = (today - mcs150_dt).days
        if mcs_age_days > 730:
            months_old = mcs_age_days // 30
            factors.append(
                RiskFactor(
                    code="OVERDUE_MCS150",
                    severity="high",
                    points=18,
                    label="Overdue MCS-150 Filing (> 24 Months)",
                    detail=(
                        f"Last MCS-150 update was {mcs150_dt.isoformat()} (~{months_old} months ago), "
                        "exceeding the mandatory 24-month FMCSA biennial update cycle."
                    ),
                )
            )
            raw_points += 18

    # Rule 5: Free consumer webmail domain on a commercial carrier (+8)
    email_domain = _extract_email_domain(record.get("email_address"))
    if email_domain and email_domain in FREE_WEBMAIL_DOMAINS:
        factors.append(
            RiskFactor(
                code="FREE_WEBMAIL_DOMAIN",
                severity="moderate",
                points=8,
                label="Free Personal Webmail Domain",
                detail=(
                    f"Registered contact uses consumer email provider '@{email_domain}' rather than a "
                    "verified corporate domain, increasing impersonation and credential-spoofing risk."
                ),
            )
        )
        raw_points += 8

    # Rule 6: PO Box / Missing or undeliverable physical address or missing phone (+10)
    phy_street = str(record.get("phy_street") or "").strip()
    phy_city = str(record.get("phy_city") or "").strip()
    phy_state = str(record.get("phy_state") or "").strip()
    phone = str(record.get("phone") or "").strip()
    cell_phone = str(record.get("cell_phone") or "").strip()
    undeliv_raw = record.get("undeliv_phy")
    undeliv_phy = (
        undeliv_raw is True
        or str(undeliv_raw or "").strip().upper() in {"U", "Y", "YES", "TRUE", "1"}
    )

    address_phone_issues: list[str] = []
    if not phy_street or not phy_city or not phy_state:
        address_phone_issues.append("incomplete physical business address")
    elif _is_po_box(phy_street):
        address_phone_issues.append(f"PO Box / mail-drop street address ('{phy_street}')")
    if undeliv_phy:
        address_phone_issues.append("FMCSA-flagged undeliverable physical address")
    if not phone and not cell_phone:
        address_phone_issues.append("no registered telephone number")

    if address_phone_issues:
        factors.append(
            RiskFactor(
                code="ADDRESS_OR_PHONE_GAP",
                severity="moderate",
                points=10,
                label="Physical Address or Contact Phone Anomaly",
                detail=(
                    "Detected " + "; ".join(address_phone_issues) + ". "
                    "FMCSA requires a verifiable physical principal place of business and active contact phone."
                ),
            )
        )
        raw_points += 10

    # Supplemental non-scoring transparency flags from FMCSA data (0 points, informational)
    prior_revoke = record.get("prior_revoke_flag")
    if prior_revoke is True or str(prior_revoke or "").strip().upper() == "Y":
        factors.append(
            RiskFactor(
                code="PRIOR_REVOCATION_HISTORY",
                severity="info",
                points=0,
                label="Prior Revocation Flag on File",
                detail="FMCSA indicates a prior revocation flag associated with this carrier record.",
            )
        )

    docket_statuses = [
        value
        for value in (
            str(record.get(f"docket{n}_status_code") or "").strip().upper() for n in (1, 2, 3)
        )
        if value
    ]
    if is_active and docket_statuses and all(value == "I" for value in docket_statuses):
        factors.append(
            RiskFactor(
                code="DOCKET_AUTHORITY_INACTIVE",
                severity="info",
                points=0,
                label="No Active MC / MX / FF Docket",
                detail=(
                    "The USDOT registration is active, but every docket number on file is marked Inactive. "
                    "Verify for-hire operating authority in FMCSA Licensing & Insurance before tendering freight."
                ),
            )
        )

    score = max(0, min(100, raw_points))
    level = _score_to_level(score)

    return RiskAssessment(
        score=score,
        level=level,
        summary=_level_summary(level),
        factors=factors,
        disclaimer=RISK_DISCLAIMER,
    )
