"""Pydantic models for CarrierShield REST API and internal domain objects."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,63}$")


class RiskFactor(BaseModel):
    code: str
    severity: Literal["critical", "high", "moderate", "low", "positive", "info"]
    points: int
    label: str
    detail: str


class RiskAssessment(BaseModel):
    score: int = Field(..., ge=0, le=100)
    level: Literal["LOW", "MODERATE", "HIGH", "CRITICAL"]
    summary: str
    factors: list[RiskFactor] = Field(default_factory=list)
    disclaimer: str


class CarrierProfile(BaseModel):
    dot_number: str
    legal_name: str
    dba_name: str | None = None
    status_code: str = ""
    status_label: str = "Unknown"
    carrier_operation: str | None = None
    carrier_operation_label: str | None = None
    classdef: str | None = None
    business_org_desc: str | None = None
    docket_number: str | None = None
    docket_status_code: str | None = None
    phy_street: str | None = None
    phy_city: str | None = None
    phy_state: str | None = None
    phy_zip: str | None = None
    phy_country: str | None = None
    undeliv_phy: bool = False
    mailing_address: str | None = None
    phone: str | None = None
    cell_phone: str | None = None
    email_address: str | None = None
    company_officer_1: str | None = None
    company_officer_2: str | None = None
    power_units: int = 0
    truck_units: int = 0
    bus_units: int = 0
    total_drivers: int = 0
    total_cdl: int = 0
    mcs150_date: str | None = None
    mcs150_mileage: int | None = None
    mcs150_mileage_year: str | None = None
    add_date: str | None = None
    authority_age_days: int | None = None
    hm_ind: bool = False
    safety_rating: str | None = None
    safety_rating_label: str | None = None
    safety_rating_date: str | None = None
    prior_revoke_flag: bool = False
    prior_revoke_dot_number: str | None = None
    cargo_carried: list[str] = Field(default_factory=list)


# -----------------------------------------------------------------------------
# Supplemental FMCSA datasets (Insurance c5y8-a4uz, Revocations wb4f-neki,
# Crashes aayw-vxb3). Every summary carries its own fetch status so a single
# failing dataset never hides the others or fails the carrier lookup.
# -----------------------------------------------------------------------------

DatasetStatus = Literal["ok", "unavailable", "not_queried"]


class InsuranceFiling(BaseModel):
    docket_number: str | None = None
    form_code: str | None = None
    form_label: str = "Insurance filing"
    type_code: str | None = None
    class_code: str | None = None
    category: Literal["bipd", "bipd_cancellation", "cargo", "bond", "trust_fund", "other"] = "other"
    max_coverage_usd: int | None = None
    underlying_limit_usd: int | None = None
    policy_number: str | None = None
    effective_date: str | None = None
    transaction_date: str | None = None
    insurer_name: str | None = None


class InsuranceSummary(BaseModel):
    status: DatasetStatus = "not_queried"
    dataset: str = "c5y8-a4uz"
    total_filings: int = 0
    bipd_filings: int = 0
    max_bipd_coverage_usd: int | None = None
    cargo_filings: int = 0
    bond_filings: int = 0
    cancellation_notices: int = 0
    latest_transaction_date: str | None = None
    truncated: bool = False
    filings: list[InsuranceFiling] = Field(default_factory=list)


class RevocationOrder(BaseModel):
    docket_number: str | None = None
    authority_type: str | None = None
    order_type: str = "Unspecified order"
    kind: Literal["involuntary", "voluntary", "revocation", "other"] = "other"
    serve_date: str | None = None
    effective_date: str | None = None
    duplicate_rows: int = 1


class RevocationSummary(BaseModel):
    status: DatasetStatus = "not_queried"
    dataset: str = "wb4f-neki"
    total_orders: int = 0
    involuntary_orders: int = 0
    voluntary_orders: int = 0
    latest_serve_date: str | None = None
    truncated: bool = False
    orders: list[RevocationOrder] = Field(default_factory=list)


class CrashRecord(BaseModel):
    crash_id: str
    report_date: str | None = None
    report_state: str | None = None
    city: str | None = None
    location: str | None = None
    report_number: str | None = None
    fatalities: int = 0
    injuries: int = 0
    tow_away: bool = False
    federal_recordable: bool = False
    hazmat_released: bool = False
    vehicles_in_accident: int | None = None


class CrashSummary(BaseModel):
    status: DatasetStatus = "not_queried"
    dataset: str = "aayw-vxb3"
    window_months: int = 24
    window_start: str | None = None
    window_end: str | None = None
    total_crashes: int = 0
    fatal_crashes: int = 0
    injury_crashes: int = 0
    nonfatal_injury_crashes: int = 0
    tow_away_crashes: int = 0
    fatalities: int = 0
    injuries: int = 0
    crashes_per_100_power_units: float | None = None
    recent: list[CrashRecord] = Field(default_factory=list)


class SupplementalData(BaseModel):
    """Cached bundle of the three supplemental datasets for one USDOT number."""

    insurance: InsuranceSummary = Field(default_factory=InsuranceSummary)
    revocations: RevocationSummary = Field(default_factory=RevocationSummary)
    crashes: CrashSummary = Field(default_factory=CrashSummary)
    fetched_at: float | None = None


class DatasetFetchStatus(BaseModel):
    census: DatasetStatus = "ok"
    insurance: DatasetStatus = "not_queried"
    revocations: DatasetStatus = "not_queried"
    crashes: DatasetStatus = "not_queried"


class CarrierResponse(BaseModel):
    carrier: CarrierProfile
    risk: RiskAssessment
    cached: bool = False
    stale: bool = False
    fetched_at: str | None = None
    source: str = "US DOT / FMCSA (data.transportation.gov)"
    # Supplemental enrichment (additive, defaults keep older clients compatible).
    insurance: InsuranceSummary = Field(default_factory=InsuranceSummary)
    revocations: RevocationSummary = Field(default_factory=RevocationSummary)
    crashes: CrashSummary = Field(default_factory=CrashSummary)
    datasets: DatasetFetchStatus = Field(default_factory=DatasetFetchStatus)
    supplemental_fetched_at: str | None = None


class SearchResultItem(BaseModel):
    dot_number: str
    legal_name: str
    dba_name: str | None = None
    status_code: str
    status_label: str
    phy_city: str | None = None
    phy_state: str | None = None
    power_units: int = 0
    total_drivers: int = 0
    add_date: str | None = None
    risk_score: int
    risk_level: Literal["LOW", "MODERATE", "HIGH", "CRITICAL"]


class SearchResponse(BaseModel):
    query: str
    state: str | None = None
    count: int
    cached: bool = False
    results: list[SearchResultItem] = Field(default_factory=list)
    disclaimer: str


class BatchRequest(BaseModel):
    dot_numbers: list[str] = Field(..., min_length=1, max_length=20)


class BatchResponse(BaseModel):
    requested: int
    found: int
    not_found: list[str] = Field(default_factory=list)
    results: list[CarrierResponse] = Field(default_factory=list)
    disclaimer: str


class LeadRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    company: str = Field(default="", max_length=120)
    fleet_volume: str = Field(default="", max_length=60)
    source: str = Field(default="homepage", max_length=40)
    dot_number: str = Field(default="", max_length=12)
    website: str = Field(default="", max_length=200)  # Honeypot anti-spam field

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not EMAIL_RE.match(cleaned):
            raise ValueError("Please enter a valid work email address.")
        return cleaned

    @field_validator("company", "fleet_volume", "source")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("dot_number")
    @classmethod
    def validate_optional_dot(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if not re.fullmatch(r"[0-9]{1,9}", cleaned):
            raise ValueError("USDOT number must contain digits only.")
        return cleaned.lstrip("0") or "0"


class LeadResponse(BaseModel):
    status: Literal["ok"] = "ok"
    message: str
    checkout_url: str | None = None


class HealthDatabaseInfo(BaseModel):
    status: Literal["ok", "error"]
    cached_carriers: int


class HealthFMCSAInfo(BaseModel):
    dataset: str
    socrata_token_configured: bool
    supplemental_datasets: list[str] = Field(default_factory=list)


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    service: str
    version: str
    database: HealthDatabaseInfo
    fmcsa: HealthFMCSAInfo
