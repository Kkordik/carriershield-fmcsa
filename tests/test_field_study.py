"""Field Study redesign: engine-backed presets, strict CSP, self-hosted fonts, honest copy."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest

from app.field_study import RULES, build_presets, tiers_attr, void_codes_attr
from app.risk_engine import CREDIT_VOIDING_CODES
from tests.test_app import _build_test_client
from tests.test_pseo import _assert_strict_page, assert_no_forbidden

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static"
TEMPLATES = ROOT / "app" / "templates"

SAIL_LEFT = "M21 12 L30.8 29.86 L30.8 50.81 Q22.78 29.96 9.5 12 Z"
SAIL_RIGHT = "M43 12 L33.2 29.86 L33.2 50.81 Q41.22 29.96 54.5 12 Z"
BANNED_PHRASES = (
    "reads live from",
    "free open api",
    "official open api",
    "no browser, no proxies",
    "lightweight wrapper",
    "thin wrapper",
    "simple wrapper",
)
FONT_FILES = (
    "archivo-latin-wdth-wght.woff2",
    "inter-tight-latin-wght.woff2",
    "jetbrains-mono-latin-wght.woff2",
)


def _engine_rule_points() -> dict[str, int]:
    """Read every rule code and its points straight from risk_engine.py."""
    src = (ROOT / "app" / "risk_engine.py").read_text()
    points = {m[0]: int(m[1]) for m in re.findall(r'code="([A-Z0-9_]+)",\s*severity="[a-z]+",\s*points=(-?\d+)', src)}
    points.update({m[0]: int(m[1]) for m in re.findall(r'"([A-Z0-9_]+)", "[a-z]+", (-?\d+), "', src)})
    return points


# -----------------------------------------------------------------------------
# Presets and rule table are derived from the real engine
# -----------------------------------------------------------------------------


def test_rules_table_matches_risk_engine_points_exactly() -> None:
    engine = _engine_rule_points()
    assert len(engine) >= 28
    table = {code: pts for _group, code, _desc, pts in RULES}
    assert table == engine


@pytest.mark.parametrize("as_of", [date(2026, 12, 10), date(2027, 6, 1), date(2030, 2, 28)])
def test_synthetic_presets_are_scored_by_the_engine_and_stable_over_time(as_of: date) -> None:
    presets = build_presets(as_of)
    assert {k: (p.risk.score, p.risk.level) for k, p in presets.items()} == {
        "alpha": (0, "LOW"),
        "bravo": (68, "HIGH"),
        "charlie": (85, "CRITICAL"),
    }
    assert [f.code for f in presets["bravo"].risk.factors] == [
        "NEW_AUTHORITY_90D", "ZERO_POWER_UNITS", "FREE_WEBMAIL_DOMAIN", "ADDRESS_OR_PHONE_GAP", "NO_BIPD_FILING_IN_DATASET",
    ]
    codes = {f.code for f in presets["charlie"].risk.factors}
    assert {"BIPD_INSURANCE_CANCELLED", "INVOLUNTARY_SUSPENSION_ACTIVE"} <= codes
    for p in presets.values():
        # Synthetic USDOTs sit far above the real FMCSA range, so no real carrier is implied.
        assert int(p.dot_number) >= 9_900_000
        assert p.name.startswith("Example Carrier")


def test_what_if_data_attributes_mirror_engine_constants() -> None:
    assert set(void_codes_attr().split()) == set(CREDIT_VOIDING_CODES)
    assert tiers_attr() == "70:CRITICAL 45:HIGH 25:MODERATE 0:LOW"


# -----------------------------------------------------------------------------
# Homepage Field Study markup
# -----------------------------------------------------------------------------


def test_homepage_field_study_hero_and_sections() -> None:
    client, _ = _build_test_client()
    with client:
        html = _assert_strict_page(client.get("/"))
    assert 'class="fs-hero" id="field"' in html
    assert re.search(r'<canvas class="fs-cv" data-field-canvas role="img" aria-label="[^"]+"></canvas>', html)
    assert 'data-field-mode="preset"' in html
    assert f'data-void-codes="{void_codes_attr()}"' in html
    assert re.search(r'<script src="/static/field\.js\?v=[0-9a-f]{10}" defer></script>', html)
    assert "See the <em>forces</em> behind every carrier." in html
    assert html.count("data-field-preset-tpl=") == 3
    assert "SYNTHETIC EXAMPLE" in html
    # SSR fallback shows the default preset with engine points.
    assert '<b data-field-score>68</b>' in html
    assert 'data-code="ZERO_POWER_UNITS" data-pts="25" data-sev="high"' in html
    # Truthful metrics only.
    assert "4,541,497" in html and "~150<small> ms</small>" in html
    # The hero lookup is a real search form.
    assert re.search(r'<form class="fs-form" action="/search" method="get"', html)
    # Pro is framed as a waitlist, not as a live product.
    assert "Pro · planned · waitlist" in html and 'action="/api/v1/leads"' in html
    lowered = html.lower()
    for phrase in BANNED_PHRASES:
        assert phrase not in lowered, phrase
    # The hero copy block and the API copy button must not share a class (the button's
    # border once leaked onto the headline).
    assert '<div class="fs-copy">' in html and 'class="fs-copybtn"' in html
    css = (STATIC / "styles.css").read_text()
    assert not re.search(r"\.fs-copy\s*\{[^}]*border:", css)


@pytest.mark.parametrize(("preset", "score", "dot"), [("alpha", 0, "9900101"), ("charlie", 85, "9900303"), ("nope", 68, "9900202")])
def test_preset_links_render_server_side_without_js(preset: str, score: int, dot: str) -> None:
    client, _ = _build_test_client()
    with client:
        html = _assert_strict_page(client.get(f"/?preset={preset}"))
    assert f"<b data-field-score>{score}</b>" in html
    assert f"<span data-field-dot>USDOT {dot}</span>" in html
    assert '<link rel="canonical" href="https://carriershield.velagridlabs.com/">' in html


def test_carrier_page_field_uses_real_engine_factors() -> None:
    client, _ = _build_test_client()
    with client:
        risky = _assert_strict_page(client.get("/carrier/5841326"))
        clean = _assert_strict_page(client.get("/carrier/264184"))
    assert 'data-field-mode="record"' in risky
    assert 'data-code="NEW_AUTHORITY_90D" data-pts="25"' in risky
    assert "Engine score · deterministic" in risky
    assert "Orders, authority, insurance &amp; crashes" in risky
    assert "Risk score breakdown" in risky
    assert 'data-code="ESTABLISHED_AUTHORITY" data-pts="-8" data-sev="positive"' in clean
    assert "<b data-field-score>0</b>" in clean
    assert "SYNTHETIC EXAMPLE" not in risky + clean
    assert "gauge" not in risky


# -----------------------------------------------------------------------------
# Banner, footer, CSP and assets on every HTML page
# -----------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/carrier/264184", "/search?q=schneider", "/batch", "/carriers", "/privacy", "/terms"])
def test_every_page_has_beta_banner_velagrid_footer_and_strict_markup(path: str) -> None:
    client, _ = _build_test_client()
    with client:
        resp = client.get(path)
    assert resp.status_code == 200
    html = resp.text
    assert resp.headers["content-security-policy"].startswith("default-src 'self'")
    assert not re.search(r"\sstyle\s*=", html, re.I)
    assert not re.search(r"<style\b", html, re.I)
    for tag in re.findall(r"<script\b[^>]*>", html):
        assert " src=" in tag or 'type="application/ld+json"' in tag, tag
    assert '<div class="beta-banner" role="status" aria-label="Public Beta notice">' in html
    assert SAIL_LEFT in html and SAIL_RIGHT in html and "VELAGRID LABS" in html
    # Only same-origin assets: no external stylesheet, script, font or image.
    for attr in re.findall(r'<(?:link|script|img)\b[^>]*(?:href|src)="([^"]+)"', html):
        assert attr.startswith("/") or attr.startswith("https://carriershield.velagridlabs.com"), attr
    for url in re.findall(r'(?:href|src)="(/static/[^"?]+\.(?:css|js|svg))', html):
        assert re.search(re.escape(url) + r'\?v=[0-9a-f]{10}"', html), url
    assert_no_forbidden(html)


def test_fonts_are_self_hosted_and_served() -> None:
    css = (STATIC / "styles.css").read_text()
    for family in ('"Archivo"', '"Inter Tight"', '"JetBrains Mono"'):
        assert f"font-family: {family};" in css
    for name in FONT_FILES:
        assert (STATIC / "fonts" / name).read_bytes()[:4] == b"wOF2"
        assert f'url("fonts/{name}")' in css
    assert "@import" not in css and "googleapis" not in css and "gstatic" not in css
    client, _ = _build_test_client()
    with client:
        html = client.get("/").text
        for name in FONT_FILES:
            assert f'<link rel="preload" href="/static/fonts/{name}" as="font" type="font/woff2" crossorigin>' in html
            resp = client.get(f"/static/fonts/{name}")
            assert resp.status_code == 200 and "immutable" in resp.headers["cache-control"]


def test_static_sources_have_no_external_urls_or_forbidden_refs() -> None:
    for path in [*STATIC.glob("*.css"), *STATIC.glob("*.js"), *STATIC.glob("*.svg"), *TEMPLATES.glob("*.html")]:
        text = path.read_text()
        assert_no_forbidden(text)
        for host in ("fonts.googleapis", "fonts.gstatic", "cdn.jsdelivr", "unpkg.com", "cdnjs"):
            assert host not in text, (path.name, host)
        if path.suffix in {".js", ".css"}:
            assert "http://" not in text and "https://" not in text, path.name
    js = (STATIC / "field.js").read_text()
    assert ".innerHTML" not in js and ".style." not in js and "setAttribute(\"style\"" not in js
