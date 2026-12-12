"""T-041: messy carrier identifiers (field benchmark 2026-12-09, fix #9).

Every input from the benchmark's messy set (52 with a real target, 8 nonexistent,
7 invalid) is replayed against the parser, the search box, the search API, the carrier
page/API and both batch endpoints. The census mock answers USDOT, IN-list and docket
(docket1-3 prefix/number) queries like data.transportation.gov.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

import pytest

from app.fmcsa import (
    FMCSAClient,
    FMCSAUpstreamError,
    FMCSAValidationError,
    build_docket_params,
    rank_docket_rows,
    validate_dot_number,
)
from app.identifiers import (
    Identifier,
    extract_search_identifier,
    parse_batch_entries,
    parse_batch_text,
    parse_identifier,
)
from tests.test_app import SAMPLE_SCHNEIDER, _build_test_client
from tests.test_pseo import _assert_strict_page

# (kind, input, expected USDOT, MC docket) -- verbatim from fmcsa_messy_inputs.csv
BENCHMARK_CASES: list[tuple[str, str, str | None, str | None]] = [
    ('mc', 'MC-1319767', '3710978', '1319767'),
    ('mc', 'MC1711156', '4369508', '1711156'),
    ('mc', 'MC 192625', '296052', '192625'),
    ('mc', 'mc-520229', '1355325', '520229'),
    ('mc', '738586', '2119082', '738586'),
    ('mc', 'MC-0453646', '1098443', '453646'),
    ('mc', 'MC#781041', '2286796', '781041'),
    ('mc', 'MC# 690507', '1933922', '690507'),
    ('mc', 'MC - 142310', '46811', '142310'),
    ('mc', ' MC-1583431 ', '4133728', '1583431'),
    ('mc', 'MC-451764', '2230370', '451764'),
    ('mc', 'MC572732', '1540868', '572732'),
    ('mc', 'MC 719926', '1873366', '719926'),
    ('mc', 'mc-431090', '994808', '431090'),
    ('mc', '49179586', '7990979', '49179586'),
    ('mc', 'MC-01062566', '3315255', '1062566'),
    ('mc', 'MC#1246754', '357738', '1246754'),
    ('mc', 'MC# 454902', '1133590', '454902'),
    ('mc', 'MC - 71037753', '9047716', '71037753'),
    ('mc', ' MC-849277 ', '1679374', '849277'),
    ('dot_format', 'USDOT#2858856', '2858856', None),
    ('dot_format', 'USDOT 11879', '11879', None),
    ('dot_format', 'USDOT: 3910796', '3910796', None),
    ('dot_format', 'DOT 1781573', '1781573', None),
    ('dot_format', 'DOT#4236003', '4236003', None),
    ('dot_format', 'US DOT 4577759', '4577759', None),
    ('dot_format', 'USDOT5794761', '5794761', None),
    ('dot_format', ' 2876960 ', '2876960', None),
    ('dot_format', '004466890', '4466890', None),
    ('dot_format', '00004300479', '4300479', None),
    ('dot_format', '1870909\t', '1870909', None),
    ('dot_format', '#4137326', '4137326', None),
    ('dot_format', '4398351.0', '4398351', None),
    ('dot_format', '1,451,130', '1451130', None),
    ('dot_format', 'usdot # 2998624', '2998624', None),
    ('nonexistent', '3664758', None, None),
    ('nonexistent', '1347993', None, None),
    ('nonexistent', '1135124', None, None),
    ('nonexistent', '1642583', None, None),
    ('nonexistent', '679116', None, None),
    ('nonexistent', '293447', None, None),
    ('nonexistent', '99999999', None, None),
    ('nonexistent', '999999999', None, None),
    ('invalid', '0', None, None),
    ('invalid', 'abc', None, None),
    ('invalid', '12345678901', None, None),
    ('invalid', '-5', None, None),
    ('invalid', 'N/A', None, None),
    ('invalid', 'TBD', None, None),
    ('invalid', '123-456', None, None),
    ('duplicate', '6617917', '6617917', None),
    ('duplicate', '06617917', '6617917', None),
    ('duplicate', ' 6617917', '6617917', None),
    ('duplicate', '3874788', '3874788', None),
    ('duplicate', '03874788', '3874788', None),
    ('duplicate', ' 3874788', '3874788', None),
    ('duplicate', '1100987', '1100987', None),
    ('duplicate', '01100987', '1100987', None),
    ('duplicate', ' 1100987', '1100987', None),
    ('csv_line', '8383120,WESTNOVA FREIGHT LOGISTICS LLC', '8383120', None),
    ('csv_line', '4491898;EDY TRANS LLC', '4491898', None),
    ('csv_line', '6174183\tAS-SAKB LOGISTICS LLC', '6174183', None),
    ('csv_line', 'USDOT 158348,CHIPMAN MOVING & STORAGE SPOKANE INC', '158348', None),
    ('csv_line', '"4567698","JTV ENTERPRISE LLC"', '4567698', None),
    ('csv_line', 'Q OVER XPRESS LLC,6962850', '6962850', None),
    ('csv_line', '4386640', '4386640', None),
    ('csv_line', 'USDOT#3659243, MC-1264406', '3659243', None),
]

REAL = [c for c in BENCHMARK_CASES if c[2] is not None]
NONEXISTENT = [c for c in BENCHMARK_CASES if c[0] == "nonexistent"]
INVALID = [c for c in BENCHMARK_CASES if c[0] == "invalid"]
# MC numbers typed without a prefix: bare digits are a USDOT number unless told otherwise.
BARE_MC = {c[1] for c in REAL if c[0] == "mc" and c[1].strip().isdigit()}
# 738586 is also a real USDOT (a different carrier): the benchmark's wrong-carrier case.
DECOY_DOT = "738586"


def _record(dot: str, *, name: str | None = None, mc: str | None = None, **extra: Any) -> dict[str, Any]:
    rec = dict(SAMPLE_SCHNEIDER)
    rec.update(
        dot_number=dot,
        legal_name=name or f"MESSY CARRIER {dot} LLC",
        dba_name=None,
        docket1prefix="MC" if mc else None,
        docket1=mc,
        docket1_status_code="A" if mc else None,
    )
    rec.update(extra)
    return rec


def _store() -> dict[str, dict[str, Any]]:
    store: dict[str, dict[str, Any]] = {}
    for kind, raw, dot, mc in REAL:
        if dot is None:
            continue
        if kind == "csv_line" and "MC-" in raw:
            mc = raw.rsplit("MC-", 1)[1].strip()
        store.setdefault(dot, _record(dot, mc=mc))
    store[DECOY_DOT] = _record(DECOY_DOT, name="DECOY USDOT 738586 INC")
    return store


def _client(**kwargs: Any):
    return _build_test_client(_store(), **kwargs)


# =============================================================================
# 1. Parser: every benchmark input
# =============================================================================


@pytest.mark.parametrize("kind,raw,dot,mc", REAL, ids=[repr(c[1]) for c in REAL])
def test_parser_reads_every_real_benchmark_input(kind: str, raw: str, dot: str, mc: str | None) -> None:
    ident = extract_search_identifier(raw)
    assert ident is not None, raw
    if kind == "mc" and raw not in BARE_MC:
        assert (ident.kind, ident.prefix, ident.number) == ("docket", "MC", mc)
    elif raw in BARE_MC:
        assert (ident.kind, ident.number, ident.explicit) == ("dot", mc, False)
    else:
        assert (ident.kind, ident.number) == ("dot", dot)


@pytest.mark.parametrize("raw", [c[1] for c in INVALID])
def test_parser_rejects_invalid_benchmark_input(raw: str) -> None:
    assert parse_identifier(raw) is None
    assert extract_search_identifier(raw) is None
    parsed = parse_batch_entries([raw])
    assert parsed.identifiers == [] and parsed.invalid == [raw]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("USDOT No. 264184", ("dot", None, "264184")),
        ("U.S. DOT # 264184", ("dot", None, "264184")),
        ("US-DOT: 264184", ("dot", None, "264184")),
        ("DOT Number 264184", ("dot", None, "264184")),
        ("dot#000264184", ("dot", None, "264184")),
        ("(264184)", ("dot", None, "264184")),
        ("264184;", ("dot", None, "264184")),
        ("\ufeff264184", ("dot", None, "264184")),
        ("264184\u00a0", ("dot", None, "264184")),
        ("MX-12345", ("docket", "MX", "12345")),
        ("ff 0012", ("docket", "FF", "12")),
        ("MC No. 133655", ("docket", "MC", "133655")),
        ("MC:133655", ("docket", "MC", "133655")),
        ("MC.133655", ("docket", "MC", "133655")),
    ],
)
def test_parser_extra_label_forms(raw: str, expected: tuple[str, str | None, str]) -> None:
    ident = parse_identifier(raw)
    assert ident is not None
    assert (ident.kind, ident.prefix, ident.number) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "٢٦٤١٨٤", "２６４１８４", "MC-١٢٣", "264184 OR 1=1", "264184' OR '1'='1", "MC-123456789",
        "USDOT 1234567890", "MCX123", "DOTS 123", "264184.5", "1,23,456", "MC-", "USDOT#", "0000",
        "MC-0000", "264184/1", "x" * 300,
    ],
)
def test_parser_rejects_unsafe_or_malformed(raw: str) -> None:
    assert parse_identifier(raw) is None


def test_numbers_inside_company_names_are_not_identifiers() -> None:
    assert extract_search_identifier("A1 TRUCKING 24 LLC") is None
    assert extract_search_identifier("SMITH TRUCKING, INC") is None
    assert extract_search_identifier("3M COMPANY") is None
    assert parse_batch_text("ACME 24 HOUR TRUCKING").identifiers == []


def test_validate_dot_number_accepts_labels_and_rejects_dockets() -> None:
    assert validate_dot_number("USDOT#264184") == "264184"
    assert validate_dot_number("00004300479") == "4300479"
    with pytest.raises(FMCSAValidationError, match="docket"):
        validate_dot_number("MC-133655")
    with pytest.raises(FMCSAValidationError, match="greater than zero"):
        validate_dot_number("0000")


# =============================================================================
# 2. Batch text: lists, CSV tables, header detection
# =============================================================================


def test_batch_text_lists_and_record_rows() -> None:
    parsed = parse_batch_text(
        "264184, 239039 223009\n"
        "USDOT# 80806\tMC-1264406\n"  # one carrier: USDOT wins
        "ACME LLC,21800,5\n"  # record row: first number
        "MC-133655; MC-999\n"  # list of dockets
        "TBD\n"
        "264184\n"
    )
    assert [i.label for i in parsed.identifiers] == [
        "264184", "239039", "223009", "80806", "21800", "MC-133655", "MC-999",
    ]
    assert parsed.invalid == ["TBD"]
    assert parsed.duplicates == 1


def test_batch_text_header_aware_columns() -> None:
    text = (
        "Company,Phone,US DOT #,MC Number\n"
        "ACME,555-1234,264184,133655\n"
        "BETA,555-9999,,1264406\n"  # no USDOT: docket column, bare digits mean MC
        "GAMMA,555-0000,n/a,\n"
        "\"DELTA, INC\",555,000239039,MC-77\n"
    )
    parsed = parse_batch_text(text)
    assert parsed.header == ["Company", "Phone", "US DOT #", "MC Number"]
    assert [i.label for i in parsed.identifiers] == ["264184", "MC-1264406", "239039"]
    assert parsed.invalid == ["GAMMA,555-0000,n/a,"]


def test_header_csv_never_reads_a_phone_or_count_when_id_cells_are_empty() -> None:
    parsed = parse_batch_text("Company,Phone,USDOT,MC\nDELTA,555,n/a,\nEPSILON,7,,\nZETA,9,TBD,-\n")
    assert parsed.identifiers == []
    assert parsed.invalid == ["DELTA,555,n/a,", "EPSILON,7,,", "ZETA,9,TBD,-"]


def test_benchmark_csv_with_header_reads_eight_carriers() -> None:
    csv_rows = [c for c in BENCHMARK_CASES if c[0] == "csv_line"]
    parsed = parse_batch_text("USDOT,Company\n" + "\n".join(c[1] for c in csv_rows))
    assert parsed.header == ["USDOT", "Company"]
    assert [i.number for i in parsed.identifiers] == [c[2] for c in csv_rows]
    assert parsed.invalid == []


def test_record_row_pick_order_matches_actor() -> None:
    assert [i.label for i in parse_batch_text("ACME,264184,MC-77\nBETA,USDOT 5,MC-6,7\nGAMMA,8,9").identifiers] == [
        "MC-77", "5", "8",
    ]


def test_thousands_separators_and_bom() -> None:
    assert [i.label for i in parse_batch_text("\ufeff1,451,130\n\"2,119,082\",ACME").identifiers] == [
        "1451130", "2119082",
    ]


def test_api_entries_accept_ints_and_floats() -> None:
    parsed = parse_batch_entries([264184, 4398351.0, "MC#133655", -5, 1.5, True])
    assert [i.label for i in parsed.identifiers] == ["264184", "4398351", "MC-133655"]
    assert len(parsed.invalid) == 3


# =============================================================================
# 3. SoQL safety of docket resolution
# =============================================================================


def test_docket_params_are_quoted_digits_only() -> None:
    params = build_docket_params([Identifier("docket", "133655", prefix="MC"), Identifier("docket", "12", prefix="MX")])
    where = params["$where"]
    assert "(docket1prefix = 'MC' AND docket1 in ('0133655','133655'))" in where
    assert "docket3prefix = 'MX'" in where and "'000012'" in where and "'0000012'" in where
    assert re.fullmatch(r"[A-Za-z0-9_ =(),']+", where)


@pytest.mark.parametrize(
    "ident",
    [
        Identifier("docket", "1' OR '1'='1", prefix="MC"),
        Identifier("docket", "123456789", prefix="MC"),
        Identifier("docket", "123", prefix="XX"),
        Identifier("dot", "123"),
    ],
)
def test_docket_params_reject_unvalidated_values(ident: Identifier) -> None:
    with pytest.raises(FMCSAValidationError):
        build_docket_params([ident])


def test_docket_ranking_matches_actor_order() -> None:
    ident = Identifier("docket", "5000", prefix="MC")
    rows = [
        _record("100", mc="5000", docket1_status_code="I"),
        _record("300", mc="5000", status_code="I", docket1_status_code="I"),
        _record("200", mc="005000", docket1_status_code="A"),
        _record("400", mc="5001"),
        {**_record("500"), "docket2prefix": "MC", "docket2": "5000", "docket2_status_code": "A", "status_code": "I"},
    ]
    assert [r["dot_number"] for r in rank_docket_rows(rows, ident)] == ["200", "500", "100", "300"]


# =============================================================================
# 4. End to end: all 52 benchmark inputs on every surface
# =============================================================================


def _search_web_resolves(client: Any, raw: str, dot: str) -> bool:
    resp = client.get("/search", params={"q": raw}, follow_redirects=False)
    if resp.status_code == 302:
        return resp.headers["location"] == f"/carrier/{dot}"
    return resp.status_code == 200 and f'href="/carrier/{dot}"' in resp.text


@pytest.mark.parametrize("kind,raw,dot,mc", REAL, ids=[repr(c[1]) for c in REAL])
def test_every_real_benchmark_input_resolves_everywhere(kind: str, raw: str, dot: str, mc: str | None) -> None:
    client, _ = _client()
    with client:
        # Web search box: straight to the carrier (the bare-MC decoy lists both).
        web = client.get("/search", params={"q": raw}, follow_redirects=False)
        if raw == DECOY_DOT:
            html = _assert_strict_page(web)
            assert f'href="/carrier/{dot}"' in html and f'href="/carrier/{DECOY_DOT}"' in html
            assert "data-match-note" in html and "Matched on <span class=\"mono\">MC-738586</span>" in html
        elif raw in BARE_MC:
            # Not a USDOT; listed (never auto-opened) as the docket's carrier.
            html = _assert_strict_page(web)
            assert f'href="/carrier/{dot}"' in html
            assert f"No USDOT {raw}; did you mean MC-{raw}?" in html
            assert f'data-did-you-mean="MC-{raw}"' in html
        else:
            assert web.status_code == 302, (raw, web.status_code, web.text[:200])
            assert web.headers["location"] == f"/carrier/{dot}"

        # Search API: the right carrier first (the decoy: USDOT first, then the docket match).
        api = client.get("/api/v1/search", params={"q": raw})
        assert api.status_code == 200, api.text
        hits = [r["dot_number"] for r in api.json()["results"]]
        assert dot in hits
        if raw != DECOY_DOT:
            assert hits[0] == dot

        # Batch API + web batch: bare digits are USDOT numbers, so a bare MC number needs an MC column.
        body = {"text": f"MC\n{raw}"} if raw in BARE_MC else {"dot_numbers": [raw]}
        batch = client.post("/api/v1/batch", json=body)
        assert batch.status_code == 200, batch.text
        assert [r["carrier"]["dot_number"] for r in batch.json()["results"]] == [dot]
        form = f"MC\n{raw}" if raw in BARE_MC else raw
        web_batch = client.post("/batch", data={"dot_numbers": form})
        assert web_batch.status_code == 200 and f'href="/carrier/{dot}"' in web_batch.text

        # Carrier page + carrier API (single identifiers; CSV lines are a search/batch shape).
        if kind != "csv_line" and raw not in BARE_MC:
            path = quote(raw, safe="")
            page = client.get(f"/carrier/{path}", follow_redirects=False)
            if page.status_code in (301, 302):
                assert page.headers["location"] == f"/carrier/{dot}"
            else:
                assert page.status_code == 200 and raw == dot
            api_carrier = client.get(f"/api/v1/carrier/{path}")
            assert api_carrier.status_code == 200, (raw, api_carrier.text)
            assert api_carrier.json()["carrier"]["dot_number"] == dot


def test_benchmark_pass_rate_is_52_of_52() -> None:
    """Benchmark scoring: web box and search API both reach the right carrier (was 26 and 19)."""
    resolved = 0
    for kind, raw, dot, _mc in REAL:
        c, _ = _client()
        with c:
            web = _search_web_resolves(c, raw, dot)
            hits = [r["dot_number"] for r in c.get("/api/v1/search", params={"q": raw}).json()["results"]]
            resolved += int(web and dot in hits)
    assert (resolved, len(REAL)) == (52, 52)


def test_mistyped_usdot_matching_a_docket_is_listed_not_opened() -> None:
    store = {"3773418": _record("3773418", mc="1347993")}
    client, _ = _build_test_client(store)
    with client:
        web = client.get("/search", params={"q": "1347993"}, follow_redirects=False)
        html = _assert_strict_page(web)
        assert "No USDOT 1347993; did you mean MC-1347993?" in html and 'href="/carrier/3773418"' in html
        api = client.get("/api/v1/search", params={"q": "1347993"}).json()
        assert [(r["dot_number"], r["matched_on"]) for r in api["results"]] == [("3773418", "MC-1347993")]
        assert api["did_you_mean"] == "MC-1347993"
        assert api["match_note"].startswith("No USDOT 1347993; did you mean MC-1347993?")
        # Strict surfaces never reinterpret bare digits as a docket.
        assert client.get("/carrier/1347993").status_code == 404
        assert client.get("/api/v1/carrier/1347993").status_code == 404
        assert client.post("/api/v1/batch", json={"dot_numbers": ["1347993"]}).json()["not_found"] == ["1347993"]


@pytest.mark.parametrize("raw", [c[1] for c in NONEXISTENT])
def test_nonexistent_inputs_are_not_found_everywhere(raw: str) -> None:
    client, _ = _client()
    with client:
        web = client.get("/search", params={"q": raw}, follow_redirects=False)
        assert web.status_code == 302 and web.headers["location"] == f"/carrier/{raw}"
        assert client.get(f"/carrier/{raw}").status_code == 404
        assert client.get("/api/v1/search", params={"q": raw}).json()["count"] == 0
        assert client.get(f"/api/v1/carrier/{raw}").status_code == 404
        data = client.post("/api/v1/batch", json={"dot_numbers": [raw]}).json()
        assert data["found"] == 0 and data["not_found"] == [raw]


@pytest.mark.parametrize("raw", [c[1] for c in INVALID])
def test_invalid_inputs_are_named_never_resolved(raw: str) -> None:
    client, _ = _client()
    with client:
        resp = client.post("/api/v1/batch", json={"dot_numbers": [raw]})
        assert resp.status_code == 422
        assert raw in resp.json()["detail"]
        mixed = client.post("/api/v1/batch", json={"dot_numbers": ["2876960", raw]})
        assert mixed.status_code == 200
        assert mixed.json()["invalid"] == [raw] and mixed.json()["found"] == 1
        if "/" not in raw:
            assert client.get(f"/api/v1/carrier/{quote(raw, safe='')}").status_code == 422


# =============================================================================
# 5. Batch flows from the benchmark
# =============================================================================


def test_duplicates_are_screened_once() -> None:
    dups = [c[1] for c in BENCHMARK_CASES if c[0] == "duplicate"]
    client, _ = _client()
    with client:
        data = client.post("/api/v1/batch", json={"dot_numbers": dups}).json()
        assert [r["carrier"]["dot_number"] for r in data["results"]] == ["6617917", "3874788", "1100987"]
        assert data["duplicates_removed"] == 6


def _benchmark_csv() -> str:
    return "USDOT,Company\n" + "\n".join(c[1] for c in BENCHMARK_CASES if c[0] == "csv_line")


def test_csv_with_header_api_text_and_web_upload() -> None:
    expected = [c[2] for c in BENCHMARK_CASES if c[0] == "csv_line"]
    client, _ = _client()
    with client:
        data = client.post("/api/v1/batch", json={"text": _benchmark_csv()}).json()
        assert [r["carrier"]["dot_number"] for r in data["results"]] == expected
        assert data["invalid"] == []
        upload = client.post(
            "/batch",
            data={"dot_numbers": ""},
            files={"csv_file": ("carriers.csv", ("\ufeff" + _benchmark_csv()).encode(), "text/csv")},
        )
        html = _assert_strict_page(upload)
        for dot in expected:
            assert f'href="/carrier/{dot}"' in html


def test_nineteen_good_and_one_typo_screens_nineteen_and_names_typo() -> None:
    good = [c[2] for c in REAL if c[0] == "dot_format"][:15] + ["6617917", "3874788", "1100987", "4386640"]
    client, _ = _client()
    with client:
        resp = client.post("/api/v1/batch", json={"dot_numbers": [*good, "26418x"]})
        assert resp.status_code == 200
        data = resp.json()
        assert data["found"] == 19 and data["invalid"] == ["26418x"]
        html = client.post("/batch", data={"dot_numbers": "\n".join([*good, "26418x"])}).text
        assert "data-invalid-inputs" in html and "26418x" in html


def test_mc_numbers_in_batch_resolve_and_report_docket() -> None:
    mcs = [c[1] for c in REAL if c[0] == "mc" and c[1] not in BARE_MC][:6]
    client, counter = _client()
    with client:
        data = client.post("/api/v1/batch", json={"dot_numbers": mcs}).json()
        assert data["found"] == 6
        assert data["resolved_dockets"]["MC-1319767"] == "3710978"
        # one docket query + no second census query: resolved rows are cached
        assert counter["upstream_calls"] == 1


def test_batch_limits_still_apply_after_dedup() -> None:
    client, _ = _client()
    with client:
        too_many = client.post("/api/v1/batch", json={"dot_numbers": [str(100000 + i) for i in range(21)]})
        assert too_many.status_code == 422 and "21 distinct carriers" in too_many.json()["detail"]
        dup_heavy = client.post("/api/v1/batch", json={"dot_numbers": ["2876960"] * 40})
        assert dup_heavy.status_code == 200 and dup_heavy.json()["found"] == 1
        assert client.post("/api/v1/batch", json={}).status_code == 422
        assert client.post("/api/v1/batch", json={"dot_numbers": [{"x": 1}]}).status_code == 422


def test_web_batch_with_only_junk_names_it() -> None:
    client, _ = _client()
    with client:
        resp = client.post("/batch", data={"dot_numbers": "N/A\nTBD"})
        assert resp.status_code == 422
        assert "Could not read" in resp.text and "TBD" in resp.text


# =============================================================================
# 6. Docket lookups: ambiguity, upstream failure, not found
# =============================================================================


def test_docket_on_several_registrations_lists_them_best_first() -> None:
    store = {
        "100": _record("100", mc="5000", docket1_status_code="I"),
        "200": _record("200", mc="5000"),
    }
    client, _ = _build_test_client(store)
    with client:
        html = _assert_strict_page(client.get("/search", params={"q": "MC-5000"}))
        assert html.index('href="/carrier/200"') < html.index('href="/carrier/100"')
        assert "more than one USDOT registration" in html
        api = client.get("/api/v1/carrier/MC-5000").json()
        assert api["carrier"]["dot_number"] == "200"
        page = client.get("/carrier/MC-5000", follow_redirects=False)
        assert page.status_code == 302 and page.headers["location"] == "/carrier/200"


def test_unknown_docket_is_not_found() -> None:
    client, _ = _client()
    with client:
        assert client.get("/carrier/MC-4242").status_code == 404
        assert "MC-4242 Not Found" in client.get("/carrier/MC-4242").text
        assert client.get("/api/v1/carrier/MC-4242").status_code == 404
        html = _assert_strict_page(client.get("/search", params={"q": "MC-4242"}))
        assert "No carriers matched" in html
        data = client.post("/api/v1/batch", json={"dot_numbers": ["MC-4242", "2876960"]}).json()
        assert data["not_found"] == ["MC-4242"] and data["found"] == 1


def test_bare_digits_docket_fallback_failure_still_finds_usdot(monkeypatch: pytest.MonkeyPatch) -> None:
    async def docket_down(self: FMCSAClient, dockets: list[Identifier]) -> Any:
        raise FMCSAUpstreamError("docket dataset down")

    client, _ = _client()
    with client:
        monkeypatch.setattr(FMCSAClient, "resolve_dockets", docket_down)
        resp = client.get("/search", params={"q": "2876960"}, follow_redirects=False)
        assert resp.status_code == 302 and resp.headers["location"] == "/carrier/2876960"
        api = client.get("/api/v1/search", params={"q": "2876960"}).json()
        assert [r["dot_number"] for r in api["results"]] == ["2876960"]
        mc = client.get("/search", params={"q": "MC-1319767"})
        assert mc.status_code == 503


def test_docket_answers_are_cached() -> None:
    client, counter = _client()
    with client:
        client.get("/api/v1/search", params={"q": "MC-1319767"})
        before = counter["upstream_calls"]
        client.get("/api/v1/search", params={"q": "MC#1319767"})
        client.get("/carrier/MC-1319767", follow_redirects=False)
        assert counter["upstream_calls"] == before


def test_state_filter_applies_to_identifier_search() -> None:
    client, _ = _client()
    with client:
        assert client.get("/api/v1/search", params={"q": "MC-1319767", "state": "WI"}).json()["count"] == 1
        assert client.get("/api/v1/search", params={"q": "MC-1319767", "state": "TX"}).json()["count"] == 0
