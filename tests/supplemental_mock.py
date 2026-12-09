"""Socrata mock for the supplemental FMCSA datasets (c5y8-a4uz, wb4f-neki, aayw-vxb3).

Fixtures use the exact live row shapes verified against data.transportation.gov
(all values are strings, dates are YYYYMMDD, USDOT numbers are unpadded text).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

INSURANCE_ID = "c5y8-a4uz"
REVOCATIONS_ID = "wb4f-neki"
CRASHES_ID = "aayw-vxb3"
SUPPLEMENTAL_DATASET_IDS = (INSURANCE_ID, REVOCATIONS_ID, CRASHES_ID)

GROUP_FIELDS = ("fatalities", "injuries", "tow_away", "federal_recordable")


def supplemental_response(request: httpx.Request, config: dict[str, Any]) -> httpx.Response:
    """Serve one supplemental dataset.

    ``config`` keys: ``insurance`` / ``revocations`` / ``crashes`` map USDOT -> rows;
    ``status`` maps a dataset id to an HTTP status to force (e.g. 503 / 429);
    ``raise`` lists dataset ids that should raise a transport error (timeout).
    """
    path = request.url.path
    dataset = next(ds for ds in SUPPLEMENTAL_DATASET_IDS if ds in path)
    if dataset in config.get("raise", ()):
        raise httpx.ReadTimeout("simulated timeout", request=request)
    forced = config.get("status", {}).get(dataset)
    if forced:
        return httpx.Response(forced, json={"message": "simulated upstream failure"})

    qs = parse_qs(urlparse(str(request.url)).query)
    if dataset == INSURANCE_ID:
        dot = qs.get("usdot_number", [""])[0]
        return httpx.Response(200, json=list(config.get("insurance", {}).get(dot, [])))
    if dataset == REVOCATIONS_ID:
        dot = qs.get("usdot_number", [""])[0]
        return httpx.Response(200, json=list(config.get("revocations", {}).get(dot, [])))

    dot = qs.get("dot_number", [""])[0]
    where = qs.get("$where", [""])[0]
    since = where.split("'")[1] if "'" in where else ""
    rows = [
        r for r in config.get("crashes", {}).get(dot, [])
        if str(r.get("report_date", "")) >= since
    ]
    if "$group" in qs:
        groups: dict[tuple[str, ...], int] = {}
        for row in rows:
            key = tuple(str(row.get(f, "")) for f in GROUP_FIELDS)
            groups[key] = groups.get(key, 0) + 1
        return httpx.Response(
            200,
            json=[
                {**dict(zip(GROUP_FIELDS, key)), "crash_count": str(count)}
                for key, count in groups.items()
            ],
        )
    rows = sorted(rows, key=lambda r: str(r.get("report_date", "")), reverse=True)
    limit = int(qs.get("$limit", ["25"])[0])
    return httpx.Response(200, json=rows[:limit])
