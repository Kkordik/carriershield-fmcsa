"""Programmatic SEO helpers: state hub catalog, sitemap XML builders, shard math."""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Iterable
from xml.sax.saxutils import escape as xml_escape

SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"

# Carriers listed per /carriers/{state}?page=N.
HUB_PAGE_SIZE = 50

# 50 states + DC + the five inhabited territories that appear in the FMCSA census.
STATE_NAMES: dict[str, str] = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii",
    "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine",
    "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska",
    "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
    "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico", "VI": "U.S. Virgin Islands", "GU": "Guam",
    "AS": "American Samoa", "MP": "Northern Mariana Islands",
}

TERRITORY_CODES: frozenset[str] = frozenset({"PR", "VI", "GU", "AS", "MP"})

_STATE_CODE_RE = re.compile(r"^[A-Za-z]{2}$")
# Positive integer without leading zeros, bounded so int() stays cheap.
_PAGE_RE = re.compile(r"^[1-9][0-9]{0,5}$")


def normalize_state_code(raw: str) -> str | None:
    """Uppercase 2-letter hub code, or None when it is not a known US state/territory."""
    if not isinstance(raw, str) or not _STATE_CODE_RE.fullmatch(raw):
        return None
    code = raw.upper()
    return code if code in STATE_NAMES else None


def parse_page_number(raw: str | None) -> int | None:
    """1 for a missing value, the page for a canonical positive integer, else None."""
    if raw is None:
        return 1
    return int(raw) if _PAGE_RE.fullmatch(raw) else None


def page_count(total: int, page_size: int) -> int:
    return math.ceil(total / page_size) if total > 0 and page_size > 0 else 0


def hub_url(base_url: str, state: str, page: int = 1) -> str:
    url = f"{base_url}/carriers/{state}"
    return url if page <= 1 else f"{url}?page={page}"


def iso_date(ts: float | None) -> str:
    moment = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else datetime.now(timezone.utc)
    return moment.strftime("%Y-%m-%d")


def build_urlset(entries: Iterable[tuple[str, str | None, str | None, str | None]]) -> str:
    """<urlset> from (loc, lastmod, changefreq, priority) tuples; None fields are omitted."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>\n', f'<urlset xmlns="{SITEMAP_NS}">\n']
    for loc, lastmod, changefreq, priority in entries:
        parts.append(f"  <url>\n    <loc>{xml_escape(loc)}</loc>\n")
        if lastmod:
            parts.append(f"    <lastmod>{lastmod}</lastmod>\n")
        if changefreq:
            parts.append(f"    <changefreq>{changefreq}</changefreq>\n")
        if priority:
            parts.append(f"    <priority>{priority}</priority>\n")
        parts.append("  </url>\n")
    parts.append("</urlset>\n")
    return "".join(parts)


def build_sitemap_index(entries: Iterable[tuple[str, str | None]]) -> str:
    """<sitemapindex> from (loc, lastmod) tuples."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>\n', f'<sitemapindex xmlns="{SITEMAP_NS}">\n']
    for loc, lastmod in entries:
        parts.append(f"  <sitemap>\n    <loc>{xml_escape(loc)}</loc>\n")
        if lastmod:
            parts.append(f"    <lastmod>{lastmod}</lastmod>\n")
        parts.append("  </sitemap>\n")
    parts.append("</sitemapindex>\n")
    return "".join(parts)


def core_sitemap_entries(
    base_url: str, active_states: Iterable[str]
) -> list[tuple[str, str | None, str | None, str | None]]:
    today = iso_date(None)
    entries: list[tuple[str, str | None, str | None, str | None]] = [
        (f"{base_url}/", today, "daily", "1.0"),
        (f"{base_url}/carriers", today, "daily", "0.9"),
        (f"{base_url}/batch", today, "weekly", "0.8"),
        (f"{base_url}/docs", today, "weekly", "0.7"),
        (f"{base_url}/privacy", today, "monthly", "0.3"),
        (f"{base_url}/terms", today, "monthly", "0.3"),
    ]
    for state in sorted(active_states):
        entries.append((hub_url(base_url, state), today, "daily", "0.8"))
    return entries


def carrier_shard_entries(
    base_url: str, rows: Iterable[tuple[str, float]]
) -> Iterable[tuple[str, str | None, str | None, str | None]]:
    for dot, lastmod_ts in rows:
        yield (f"{base_url}/carrier/{dot}", iso_date(lastmod_ts), "weekly", None)
