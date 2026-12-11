# CarrierShield by VelaGrid

> **Public Beta:** Verify critical outputs independently while active hardening is underway.

Instant U.S. DOT / FMCSA motor carrier verification, deterministic **Double-Brokering & Compliance Risk Scoring (0–100)**, batch USDOT screening with CSV export, programmatic SEO carrier pages, and a FastAPI REST API.

Grounded in authoritative U.S. DOT / FMCSA federal compliance registries (census, federal out-of-service orders, operating-authority status, BIPD insurance filings, authority suspension orders, and 24-month crash records) — delivering auditable, zero-hallucination carrier verdicts through a zero-maintenance hosted web UI, REST API, batch screener, and MCP server.

## What is live vs planned

| Live now (Public Beta, free) | Planned (Pro waitlist, not built, not billed) |
|---|---|
| Instant USDOT / MC lookup with rule-by-rule risk score | 500-carrier batches (planned) |
| 20-row batch with full supplemental screening + CSV export | Automated watchlist monitoring and alerts (planned) |
| Free public REST API (`/api/v1`, 60 req/min per IP) | Paid Pro API keys with an SLA (planned) |
| Open-source MCP server ([`carriershield-mcp`](https://github.com/velagridlabs/carriershield-mcp)) | |

Pro copy on the site, in `llms.txt` and here must keep the planned items labelled as Waitlist / Planned until they ship (`tests/test_positioning_honesty.py`).

## Features

- **SSR B2B Web UI (`/`)**: Instant USDOT or carrier name search, 3 live USDOT examples, a Live-now vs Planned plan comparison, and a Pro waitlist form (Pro is planned, not live; nothing is billed).
- **Programmatic SEO Carrier Pages (`/carrier/{dot_number}`)**: Dynamic `<title>`, meta description, canonical URL, `Organization` JSON-LD, deterministic Risk Score breakdown, complete FMCSA authority/fleet/cargo profile, Export JSON, and a waitlist form for the planned watchlist alerts.
- **Batch USDOT Screener (`/batch`)**: Paste or upload (CSV/TSV, header optional) up to 20 USDOT or MC numbers for one-shot batch FMCSA screening and RFC-4180 CSV export (with spreadsheet formula-injection neutralization). Lines without a valid number are skipped and named, never fatal.
- **Messy identifiers everywhere (`app/identifiers.py`)**: search, `/carrier/*`, `/api/v1/carrier/*`, `/batch` and `/api/v1/batch` share one grammar: `USDOT#264184`, `USDOT 264184`, `DOT: 264184`, `US DOT 264184`, `000264184`, `264184.0`, `264,184`, and dockets `MC-133655` / `MC#133655` / `MC - 133655` / `MX-…` / `FF-…` (resolved to the USDOT through census `docket1-3`, ranked like the Actor). Pasted CSV rows (`"264184","ACME LLC"`, `ACME LLC,264184`, `USDOT#264184, MC-133655`) pick one carrier per row. Bare digits in the search box are also tried as an MC docket; they open a carrier only when they match a USDOT, and a docket-only match is listed with a "No carrier has USDOT …" note. Every value is re-checked as 1-9 (USDOT) / 1-8 (docket) ASCII digits before any SoQL query.
- **Production REST API (`/docs`)**:
  - `GET /api/v1/health` — Database and Socrata configuration health (never exposes secrets)
  - `GET /api/v1/carrier/{dot_number}` — Single carrier profile + risk breakdown, enriched in parallel with FMCSA insurance filings (`c5y8-a4uz`), authority suspension orders (`wb4f-neki`), 24-month crash history (`aayw-vxb3`), federal out-of-service orders (`p2mt-9ige`) and operating-authority status (`inys-ebih`). `operating_status` gives one broker-facing status that is never "Active" while an out-of-service order is in effect. Per-dataset status is in `datasets`; a failing dataset is reported `unavailable`, never fails the lookup and never adds risk points. Schemas and rule calibration: [`docs/SOCRATA_SCHEMAS.md`](docs/SOCRATA_SCHEMAS.md)
  - `GET /api/v1/search?q=...&state=...&limit=20` — Hardened carrier search by name, USDOT or MC docket (identifier results carry `matched_on`)
  - `POST /api/v1/batch` — Up to 20 distinct carriers per request: `dot_numbers` (strings or integers, any messy form, MC dockets included) and/or `text` (pasted lines or a CSV table). The response adds `invalid` (skipped inputs), `resolved_dockets` and `duplicates_removed`. Every row, cold or cached, runs the full supplemental suite like a single lookup: OOS orders and operating authority in two bulk queries (per-USDOT fallback if a bulk query fails), plus insurance, suspensions and crashes per USDOT, at most `BATCH_SUPPLEMENTAL_CONCURRENCY` (default 5) carriers at a time, each dataset bounded by `SUPPLEMENTAL_TIMEOUT_SECONDS` and the whole batch by `BATCH_SUPPLEMENTAL_DEADLINE_SECONDS` (default 20). Results are written through to the SQLite cache, so repeat lookups make no Socrata calls. Each row carries `screening_status` (`complete` / `incomplete`), `checks_status` (`checked` / `not_checked` per dataset) and `missing_checks`; the response totals `screening_complete` / `screening_incomplete`
  - `POST /api/v1/leads` — Rate-limited Pro and watchlist waitlist signup (nothing is billed; Pro is planned)
- **SEO & AI Discovery**: `/robots.txt`, dynamic `/sitemap.xml` (populated from cached/viewed carriers), and `/llms.txt`.
- **Programmatic SEO**: `/carriers` state directory and `/carriers/{ST}` hubs (active carriers, largest fleets first, 50 per page), a sharded `/sitemap-index.xml` → `/sitemaps/core.xml` + `/sitemaps/carriers-{n}.xml` (5,000 URLs per shard, ordered by USDOT), and IndexNow support (`/{INDEXNOW_KEY}.txt`).
- **Security Hardening**: Strict SoQL input whitelisting & escaping, Jinja2 `autoescape=True`, safe JSON-LD serialization, strict CSP (`script-src 'self'`), security headers, token-bucket rate limiting, salted IP hashing, and non-root Docker runtime.

## Risk Engine Rules (Deterministic 0–100)

| Rule Code | Condition | Points | Severity |
|---|---|---:|---|
| `INACTIVE_STATUS` | `status_code != 'A'` | +45 | Critical |
| `NEW_AUTHORITY_90D` | `add_date` < 90 days ago | +25 | High |
| `YOUNG_AUTHORITY_180D` | `add_date` 90–179 days ago | +12 | Moderate |
| `UNSATISFACTORY_SAFETY_RATING` | `safety_rating == 'U'` (also withholds positive credits) | +45 | Critical |
| `DOCKET_AUTHORITY_INACTIVE` | Active USDOT & every MC/MX/FF docket Inactive | 0 | Info |
| `ESTABLISHED_AUTHORITY` | Active & `add_date` > 3 years ago | -8 | Positive |
| `ZERO_POWER_UNITS` | Active & `power_units == 0` | +25 | High |
| `DRIVER_UNIT_ANOMALY` | `power_units > 0` & `total_drivers > power_units * 4` | +15 | High |
| `LARGE_STABLE_FLEET` | Active & `power_units >= 10` (no anomaly) | -6 | Positive |
| `OVERDUE_MCS150` | `mcs150_date` > 24 months ago | +18 | High |
| `MISSING_MCS150` | `mcs150_date` missing | +12 | Moderate |
| `FREE_WEBMAIL_DOMAIN` | Commercial contact uses personal webmail (`gmail.com`, `yahoo.com`, `hotmail.com`, `outlook.com`, `aol.com`, etc.) | +8 | Moderate |
| `ADDRESS_OR_PHONE_GAP` | PO Box, missing/undeliverable physical address, or no phone | +10 | Moderate |
| `FMCSA_OUT_OF_SERVICE_ORDER` | Any `p2mt-9ige` order with no `rescind_date` — forces `CRITICAL` (score ≥ 85) and voids credits | +85 | Critical |
| `OOS_ORDER_RESCINDED` | Only rescinded OOS orders on file (shown as history) | 0 | Info |
| `OPERATING_AUTHORITY_INACTIVE` | For-hire carrier or broker, every `inys-ebih` authority Inactive/Withdrawn (voids credits) | +45 | Critical |
| `OPERATING_AUTHORITY_PENDING` | For-hire carrier or broker, only Pending authority (voids credits) | +45 | High |

Insurance, suspension and crash rules are listed in [`docs/SOCRATA_SCHEMAS.md`](docs/SOCRATA_SCHEMAS.md) and `/llms.txt`. A dataset that does not answer adds no points and is reported `unavailable`; for out-of-service orders the status then reads "USDOT Active · OOS not checked", never "Active".

Scores are clamped to `0–100`: `LOW` (0–24), `MODERATE` (25–44), `HIGH` (45–69), `CRITICAL` (70–100).

**Incomplete screening never reads LOW.** If any supplemental dataset failed, timed out or was not queried, `risk.complete` is `false` and `risk.missing_checks` lists it. A score that would be `LOW` is reported as `risk.level = "INCOMPLETE"` (the score's own tier stays in `risk.score_level`). `MODERATE` / `HIGH` / `CRITICAL` are kept as floors, so a confirmed finding such as a live OOS order or cancelled insurance still surfaces while another dataset is down.

## Local Development

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
cp .env.example .env
# Optional: set SOCRATA_APP_TOKEN in .env
.venv/bin/uvicorn app.main:app --reload --port 8000
```

## Running Tests

```bash
.venv/bin/pytest -v
```

## Programmatic SEO Seeding & IndexNow

```bash
# Seed active interstate carriers from FMCSA az4n-8mr2 (keyset paging, one SQLite
# transaction per page; cached insurance/revocation/crash enrichment is preserved).
# Each page is also checked for unrescinded out-of-service orders (p2mt-9ige) so state
# hubs never list a carrier under a live order as LOW; --skip-oos turns that off.
python -m app.seed_pseo --limit 25000 --batch-size 1000
python -m app.seed_pseo --limit 2000 --state TX --min-power-units 5 --dry-run

# Ping IndexNow after seeding (needs INDEXNOW_KEY; the app serves /{key}.txt).
python -m app.ping_indexnow --from-db --limit 10000 --dry-run
python -m app.ping_indexnow --urls https://carriershield.velagridlabs.com/carriers/TX
```

Both CLIs read `SOCRATA_APP_TOKEN`, `DATABASE_PATH` and `INDEXNOW_KEY` from the environment or a local `.env`; key values are never printed.
In Docker: `docker compose exec carriershield python -m app.seed_pseo --limit 25000`.

## Docker Deployment (Behind Caddy)

```bash
cp .env.example .env
# Configure SOCRATA_APP_TOKEN, PUBLIC_BASE_URL=https://carriershield.velagridlabs.com, IP_HASH_SALT
mkdir -p data && chown 10001:10001 data
docker compose up -d --build
```

Container listens on `8000` and maps to `127.0.0.1:3300` on the host for reverse proxying via Caddy:

```caddyfile
carriershield.velagridlabs.com {
    reverse_proxy 127.0.0.1:3300
}
```

### Production (`hel1`, https://carriershield.velagridlabs.com)

Production runs on `hel1` behind the shared Caddy container (`deploy-caddy-1`,
Caddyfile at `/opt/deckme/deploy/Caddyfile`). The `docker-compose.prod.yml`
override names the container `carriershield-app` and joins it to the external
`deploy_default` network so Caddy proxies to `carriershield-app:8000` directly.
DNS is a proxied Cloudflare `A` record in the `velagridlabs.com` zone (SSL mode
Full (strict); Caddy obtains the origin certificate via ACME HTTP-01).

```bash
cd /opt/carriershield
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```
