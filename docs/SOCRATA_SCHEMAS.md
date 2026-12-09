# FMCSA Supplemental Socrata Datasets — Verified Schemas & Query Patterns

Verified live against `https://data.transportation.gov` on **2026-12-08** with an app token
(`X-App-Token`), using both `/resource/{id}.json` queries and `/api/views/{id}.json` column
metadata. The census dataset (`az4n-8mr2`) is unchanged and remains the primary record.

| Dataset | Socrata title | Rows (2026-12-08) | DOT field | Used for |
|---|---|---|---|---|
| `c5y8-a4uz` | Motus Insur – All With History | 192,768 | `usdot_number` | Insurance panel + insurance rules |
| `wb4f-neki` | Motus RevokeSuspend – All With History | 58,708 | `usdot_number` | Revocations panel + authority rules |
| `aayw-vxb3` | Crash File | 5,039,256 | `dot_number` | 24-month crash panel + crash rules |

## Shared facts

- **Every column is `text` except** `c5y8-a4uz.max_cov_amount` / `underl_lim_amount` (`number`,
  returned as `"750000.00"`), `aayw-vxb3.crash_id` and `no_id_flag` (`number`). JSON values are
  always strings.
- **Dates are 8-digit `YYYYMMDD` text** (`"20260613"`). Zero rows have a non-8-character
  `effective_date`, `trans_date` or `order1_serve_date`. Crash `change_date` / `add_date` /
  `upload_date` use `"YYYYMMDD HHMM"`; only `report_date` is used and it is plain `YYYYMMDD`.
  Lexical comparison on `report_date` is therefore exact (`report_date >= '20241208'`).
- **USDOT numbers are stored unpadded**: lengths 3–7 in insurance and revocations, 1–7 in
  crashes. No row starts with `0`. Because the field is text, equality is a string match:
  `usdot_number=264184` returns 12 rows, `usdot_number=00264184` returns **0**. The client
  therefore always queries the normalized form from `validate_dot_number()` (digits only,
  leading zeros stripped, max 9 digits). When parsing, it also tolerates padded or whitespace
  values and drops rows for any other DOT.
- **`usdot_number` is never null** in insurance or revocations (`usdot_number is null` → 0 rows),
  so no docket-number fallback is needed. Docket formats also differ between datasets
  (`MC1548612` in insurance, `MC-424836` in revocations, `docket1prefix` + `docket1` in
  census). They are displayed but never used as a join key.
- **Rows repeat.** Identical insurance rows appear up to 4×, and identical revocation orders up
  to **51×** (USDOT 3336264). Both parsers deduplicate. Revocation orders keep a
  `duplicate_rows` count.

## `c5y8-a4uz` — Insurance filings

Columns: `docket_number`, `usdot_number`, `ins_form_code`, `ins_type_code`, `ins_class_code`,
`max_cov_amount`, `underl_lim_amount`, `policy_no`, `effective_date`,
`insurance_company_name`, `trans_date`.

Observed `ins_form_code` / `ins_type_code` pairs (row counts):

| Form | Type | Rows | Meaning | Category in CarrierShield |
|---|---|---|---|---|
| BMC-91X | 1 | 168,937 | BIPD liability (multiple/excess insurers) | `bipd` |
| BMC-91 | 1 | 5,443 | BIPD liability | `bipd` |
| BMC-35 | 1 | 1,248 | Notice of cancellation of a BIPD policy | `bipd_cancellation` |
| BMC-34 | 2 | 7,098 | Cargo insurance | `cargo` |
| BMC-83 | 2 | 36 | Cargo surety bond | `cargo` |
| BMC-84 | 3 | 9,459 | Property broker surety bond ($75K) | `bond` |
| BMC-82 | 3 | 254 | Surety bond | `bond` |
| BMC-85 | 4 | 293 | Broker trust fund | `trust_fund` |

`ins_class_code`: `P` (181,841), `E` (2,341), blank (8,583), `2` (3).

**Critical caveats (these drove the rule calibration):**

1. **Coverage is partial.** Of 40-carrier samples of *active, for-hire, interstate carriers with
   an active MC docket* drawn at three offsets, only **12–16 of 40 (30–40%)** had any BMC-91/91X
   row. Schneider National (264184, about 9.9K power units, self-insured) has **no** BMC-91/91X
   row. Its rows are BMC-82, BMC-84 and BMC-34. 119,368 of 192,768 rows were transmitted in 2026,
   which is consistent with a Motus-era subset. **A missing BIPD filing is therefore never scored.**
   It surfaces as the 0-point informational factor `NO_BIPD_FILING_IN_DATASET`.
2. **No cancellation date column.** When a BMC-35 notice exists, the carrier's previous
   BMC-91X row is no longer present (e.g. 4432465, 4290522, 871751 each have only the BMC-35
   row). A BMC-35 `effective_date` is the cancellation date (30 days after `trans_date`).
3. Some carriers hold multiple BIPD layers (e.g. J.B. Hunt 80806: $1M from 1993 and $2.5M from
   2025). Coverage checks use the **highest** BIPD limit on file.
4. `max_cov_amount` below $750K exists: $300,000 appears on 2,106 BMC-91X rows. That is the legal
   minimum for vehicles under 10,001 lbs GVWR, so it is only lightly scored.

Query (plain equality filter, so Socrata binds the value and no SoQL string is built):

```
GET /resource/c5y8-a4uz.json?usdot_number=264184&$order=trans_date DESC&$limit=200
```

The busiest USDOT has 22 rows, so `$limit=200` never truncates in practice. A `truncated`
flag is set if it ever does.

## `wb4f-neki` — Authority revocation / suspension orders

Columns: `docket_number`, `usdot_number`, `op_auth_type`, `order1_serve_date`,
`order1_type_desc`, `order1_effective_date`. **There are no `order2_*` columns** (checked
across many rows and the view metadata).

- `order1_type_desc` has exactly two live values:
  `Operating Authority Involuntary Suspension Notice` (52,960) and
  `Notice Of Operating Authority Voluntary Suspension` (5,748).
  The parser also classifies future `…Revocation…` text as adverse, and anything else as `other`.
- Voluntary rows carry no `docket_number`, `op_auth_type` or `order1_effective_date`.
- Involuntary notices normally have `order1_effective_date` = serve date + 30 days (284 have
  none).
- **Coverage window:** every `order1_serve_date` is between **2026-05-18 and 2026-12-08**. The
  dataset holds Motus-era orders only, so "no orders" means no published order in that window.
- `op_auth_type` spans carrier, broker, freight-forwarder, household-goods and Mexico-domiciled
  authorities (5,773 blank).
- Real example (TIMEWISE TRUCKING, 1006607): involuntary notice served 2026-05-21, effective
  2026-06-20. A BMC-91X was transmitted 2026-06-12 (insurance cured before the effective date),
  then a voluntary suspension followed on 2026-08-27.

```
GET /resource/wb4f-neki.json?usdot_number=3336264&$order=order1_serve_date DESC&$limit=200
```

## `aayw-vxb3` — Crash file

60 columns. CarrierShield uses `crash_id`, `report_date`, `report_state`, `report_number`,
`city`, `location`, `dot_number`, `fatalities`, `injuries`, `tow_away`,
`federal_recordable`, `hazmat_released`, `vehicles_in_accident`.

- `fatalities` / `injuries` are **text**, so `sum()` is rejected server-side
  (`query.soql.type-mismatch`). Counting works.
- `tow_away` / `federal_recordable` are `Y`/`N`. In the last 24 months, 312,850 rows are Y/Y,
  23,882 are N/Y (injury or fatal without tow) and 3 are Y/N.
- `count(*) = count(distinct crash_id)` per carrier (697 = 697 for Schneider), so one row is one
  carrier crash.
- Data-entry outliers exist (`fatalities` = `970`, `99`, `80`). Per-crash values are bounded
  to 0–999, and rules use *fatal crash counts*, not fatality sums.
- Latest `report_date` on 2026-12-08: `20261203`. In the 24-month window there are 336,735
  crashes nationwide.

Two parallel queries per lookup:

```
# exact 24-month aggregates (tiny response even for fleets with 1,500+ crashes)
GET /resource/aayw-vxb3.json?dot_number=264184&$where=report_date >= '20241208'
    &$select=fatalities,injuries,tow_away,federal_recordable,count(*) AS crash_count
    &$group=fatalities,injuries,tow_away,federal_recordable&$limit=500
# newest 25 crash records for the drill-down table
GET /resource/aayw-vxb3.json?dot_number=264184&$where=report_date >= '20241208'
    &$select=crash_id,report_date,...&$order=report_date DESC, crash_id DESC&$limit=25
```

The only interpolated SoQL is the `report_date` literal, built server-side from `date.today()`
as 8 digits. The USDOT value always travels as a bound equality parameter.

## Live calibration results (2026-12-08)

| USDOT | Carrier | PU | Supplemental findings | Score |
|---|---|---|---|---|
| 264184 | Schneider National | 9,866 | 0 BIPD rows (self-insured), 697 crashes / 10 fatal in 24 mo = 7.06 per 100 PU | **0 LOW** (unchanged) |
| 239039 | FedEx Freight | 17,633 | $5M BMC-91X; involuntary notice cured by refiling; 609 crashes (3.45/100) | 0 LOW |
| 80806 | J.B. Hunt | 25,280 | $2.5M BIPD; 1,536 crashes / 45 fatal (6.08/100) | 0 LOW |
| 1006607 | Timewise Trucking | 1 | `INVOLUNTARY_SUSPENSION_REFILED` +8, `VOLUNTARY_SUSPENSION_RECENT` +5 | 13 LOW |
| 3336264 | AKA Express | 4 | `INVOLUNTARY_SUSPENSION_ACTIVE` +25 (credits voided) | 33 MODERATE |
| 871751 | Showcase Carriers | 1 | `BIPD_INSURANCE_CANCELLED` +25 (BMC-35 eff. 2026-06-13) | 25 MODERATE |
| 4290522 | Kenwolf Logistics | 10 | `BIPD_INSURANCE_CANCELLED` +25 | 33 MODERATE |
| 1599620 | Black Jungle Ent. | 3 | 1 fatal crash → `FATAL_CRASH_24M` +15 | 25 MODERATE |
| 1597108 | A W P Inc | 582 | 2 fatal / 34 crashes → fleet-adjusted, not scored | 0 LOW |

## Fetch architecture & failure semantics

- `FMCSAClient.get_carrier()` starts `fetch_supplemental()` as a task **concurrently with**
  the census request. Inside it, insurance, revocations and crashes run under
  `asyncio.gather(..., return_exceptions=True)`, each wrapped in `asyncio.wait_for`
  (`SUPPLEMENTAL_TIMEOUT_SECONDS`, default 6s, plus 1s budget).
- A single attempt per request, with one immediate retry for connection-setup errors only.
  Any non-200 (429, 5xx, 4xx, a redirect, because `follow_redirects=False`), a bad payload or a
  timeout marks **that dataset** `unavailable`. The lookup never fails because of it, and the
  risk engine ignores datasets whose status is not `ok`.
- Census not found or a census error cancels the enrichment task. With a stale census fallback,
  cached enrichment is merged with whatever the live refresh returned.
- SQLite: `carrier_cache.supplemental_json` + `supplemental_fetched_at`, added by idempotent
  `ALTER TABLE … ADD COLUMN`. Legacy rows (NULL) are **hydrated on first view** without
  refetching the census. Unavailable datasets are retried after `SUPPLEMENTAL_RETRY_SECONDS`
  (300s). A failed refresh keeps the previous `ok` data, and search warming (`supplemental=None`)
  never wipes enrichment (`COALESCE`).
- Batch screening (`/api/v1/batch`, `/batch`) reuses fresh cached enrichment but does not fetch
  it (that would be up to 80 extra Socrata calls per batch). Uncached carriers report
  `not_queried`.
