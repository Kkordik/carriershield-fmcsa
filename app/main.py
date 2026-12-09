"""FastAPI application for CarrierShield by VelaGrid (SSR Web UI + REST API + pSEO)."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import posixpath
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import jinja2
from fastapi import FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from pydantic import ValidationError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import __version__
from app.config import Settings, get_settings
from app.db import Database, TokenBucketRateLimiter, hash_ip
from app.fmcsa import (
    DOT_RE,
    FMCSAClient,
    FMCSANotFoundError,
    FMCSAUpstreamError,
    FMCSAValidationError,
    validate_dot_number,
)
from app.models import (
    BatchRequest,
    BatchResponse,
    CarrierProfile,
    CarrierResponse,
    HealthDatabaseInfo,
    HealthFMCSAInfo,
    HealthResponse,
    LeadRequest,
    LeadResponse,
    SearchResponse,
)
from app.risk_engine import RISK_DISCLAIMER

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

US_STATES: tuple[str, ...] = (
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
    "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
    "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
    "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI",
    "WY",
)

DOT_PREFIX_RE = re.compile(r"(?i)^(?:US)?DOT[\s#:.\-]*([0-9]{1,9})$")

# Largest legitimate request is a 20-number batch or a lead form.
MAX_REQUEST_BODY_BYTES = 64 * 1024

STRICT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)

# Swagger UI and ReDoc load their assets from CDNs and use inline bootstrap code.
DOCS_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
    "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com; "
    "worker-src 'self' blob:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


# Browsers' built-in XML viewer injects inline styles; the sitemap has no active content.
XML_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'"


def _safe_jsonld_filter(value: Any) -> Markup:
    """Serialize an object to JSON safe for embedding inside <script type='application/ld+json'>."""
    dumped = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    escaped = (
        dumped.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return Markup(escaped)


def _hash_static_files() -> dict[str, str]:
    """Map each file under STATIC_DIR (relative POSIX path) to its 10-char SHA-256 prefix."""
    root = STATIC_DIR.resolve()
    return {
        path.relative_to(STATIC_DIR).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()[:10]
        for path in sorted(STATIC_DIR.rglob("*"))
        if path.is_file() and path.resolve().is_relative_to(root)
    }


def _build_templates() -> Jinja2Templates:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=jinja2.select_autoescape(
            enabled_extensions=("html", "htm", "xml"),
            default_for_string=True,
            default=True,
        ),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["safe_jsonld"] = _safe_jsonld_filter
    static_hashes = _hash_static_files()

    def static_url(path: str) -> str:
        # Normalizing against "/" collapses ".." so the URL cannot climb out of /static/.
        clean = posixpath.normpath("/" + path.lstrip("/")).lstrip("/")
        digest = static_hashes.get(clean)
        return f"/static/{clean}?v={digest}" if digest else f"/static/{clean}"

    env.globals["static_url"] = static_url
    return Jinja2Templates(env=env)


def _is_trusted_proxy_peer(host: str | None) -> bool:
    if not host:
        return False
    if host in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return True
    try:
        ip_obj = ipaddress.ip_address(host)
        return ip_obj.is_loopback or ip_obj.is_private
    except ValueError:
        return False


def _get_client_ip(request: Request, settings: Settings) -> str:
    """Resolve the client IP, trusting only what our own reverse proxy appended.

    X-Forwarded-For is client-controlled on the left and proxy-appended on the right,
    so walk it right-to-left and stop at the first non-internal address.
    """
    peer = request.client.host if request.client else "unknown"
    if not (settings.trust_proxy_headers and _is_trusted_proxy_peer(peer)):
        return peer
    resolved = peer
    hops = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
    for hop in reversed(hops):
        try:
            address = ipaddress.ip_address(hop.strip())
        except ValueError:
            break
        resolved = str(address)
        if not (address.is_private or address.is_loopback):
            break
    return resolved


def _rate_limit_key(client_ip: str) -> str:
    """Group IPv6 clients by /64, since one host controls that entire range."""
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return client_ip
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return client_ip


class BodySizeLimitMiddleware:
    """Reject oversized request bodies before any parser buffers them into memory."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        too_large = PlainTextResponse("Request body too large.", status_code=413)
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.max_bytes:
            await too_large(scope, receive, send)
            return

        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] != "http.request":
                return
            body.extend(message.get("body", b""))
            more_body = message.get("more_body", False)
            if len(body) > self.max_bytes:
                await too_large(scope, receive, send)
                return

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


def _build_carrier_jsonld(carrier: CarrierProfile, canonical_url: str) -> dict[str, Any]:
    org: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "Organization",
        "name": carrier.legal_name,
        "url": canonical_url,
        "identifier": {
            "@type": "PropertyValue",
            "propertyID": "USDOT",
            "value": carrier.dot_number,
        },
    }
    if carrier.dba_name:
        org["alternateName"] = carrier.dba_name
    if carrier.phone:
        org["telephone"] = carrier.phone
    if carrier.phy_street or carrier.phy_city or carrier.phy_state:
        org["address"] = {
            "@type": "PostalAddress",
            "streetAddress": carrier.phy_street or "",
            "addressLocality": carrier.phy_city or "",
            "addressRegion": carrier.phy_state or "",
            "postalCode": carrier.phy_zip or "",
            "addressCountry": carrier.phy_country or "US",
        }
    return org


def _extract_web_dot_redirect(raw_q: str) -> str | None:
    cleaned = raw_q.strip()
    if DOT_RE.match(cleaned):
        normalized = cleaned.lstrip("0")
        return normalized or None
    match = DOT_PREFIX_RE.match(cleaned)
    if match:
        normalized = match.group(1).lstrip("0")
        return normalized or None
    return None


def _parse_batch_textarea(raw_text: str) -> list[str]:
    # Join "USDOT# 264184" before splitting so the label is not read as a number.
    joined = re.sub(r"(?i)\b(?:US)?DOT[ \t#:.\-]*(?=[0-9])", "", raw_text)
    tokens = [tok.strip() for tok in re.split(r"[\s,;]+", joined) if tok.strip()]
    cleaned: list[str] = []
    for tok in tokens:
        match = DOT_PREFIX_RE.match(tok)
        cleaned.append(match.group(1) if match else tok)
    return cleaned


def create_app(
    *,
    settings: Settings | None = None,
    db: Database | None = None,
    fmcsa_client: FMCSAClient | None = None,
    rate_limiter: TokenBucketRateLimiter | None = None,
) -> FastAPI:
    cfg = settings or get_settings()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    database = db or Database(cfg.database_path)
    owns_client = fmcsa_client is None
    client = fmcsa_client or FMCSAClient(cfg, database)
    limiter = rate_limiter or TokenBucketRateLimiter()
    if cfg.ip_hash_salt in {Settings().ip_hash_salt, "change-me-in-production"}:
        logging.getLogger(__name__).warning(
            "IP_HASH_SALT is a public default; set a random value so stored IP hashes cannot be reversed."
        )
    templates = _build_templates()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if owns_client:
            await client.aclose()
        if db is None:
            database.close()

    app = FastAPI(
        title="CarrierShield by VelaGrid API",
        description=(
            "Instant U.S. DOT / FMCSA motor carrier verification, deterministic "
            "double-brokering & compliance risk scoring (0-100), and batch screening API."
        ),
        version=__version__,
        docs_url="/docs",
        redoc_url="/redoc",
        # The default validator badge calls validator.swagger.io, which the CSP blocks.
        swagger_ui_parameters={"validatorUrl": None},
        lifespan=lifespan,
    )

    # Expose internals on app.state for clean inspection/testing
    app.state.settings = cfg
    app.state.db = database
    app.state.fmcsa = client
    app.state.rate_limiter = limiter

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    # Added first so the security-headers middleware below also wraps its 413 responses.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.url.path.startswith(("/docs", "/redoc")):
            response.headers["Content-Security-Policy"] = DOCS_CSP
        elif request.url.path == "/sitemap.xml":
            response.headers["Content-Security-Policy"] = XML_CSP
        else:
            response.headers["Content-Security-Policy"] = STRICT_CSP
        if request.url.path.startswith("/static/") and response.status_code == 200:
            # Versioned URLs and font files can be cached forever; bare URLs must revalidate soon.
            if request.query_params.get("v") or request.url.path.startswith("/static/fonts/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=300"
        return response

    def _enforce_rate_limit(request: Request, bucket: str, rpm: int) -> None:
        client_ip = _get_client_ip(request, cfg)
        allowed, _remaining, retry_after = limiter.check(bucket, _rate_limit_key(client_ip), rpm)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please wait briefly before retrying.",
                headers={"Retry-After": str(retry_after)},
            )

    def _render_error(
        request: Request,
        *,
        status_code: int,
        title: str,
        message: str,
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "status_code": status_code,
                "error_title": title,
                "error_message": message,
                "canonical_url": None,
            },
            status_code=status_code,
        )

    # =========================================================================
    # REST API v1
    # =========================================================================

    @app.get("/api/v1/health", response_model=HealthResponse, tags=["System"])
    async def api_health(response: Response) -> HealthResponse:
        db_ok, cached_count = database.health_check()
        if not db_ok:
            response.status_code = 503  # lets the container healthcheck fail
        return HealthResponse(
            status="ok" if db_ok else "degraded",
            service="carriershield",
            version=__version__,
            database=HealthDatabaseInfo(
                status="ok" if db_ok else "error",
                cached_carriers=cached_count,
            ),
            fmcsa=HealthFMCSAInfo(
                dataset="data.transportation.gov/resource/az4n-8mr2.json",
                socrata_token_configured=bool(cfg.socrata_app_token),
                supplemental_datasets=(
                    ["c5y8-a4uz", "wb4f-neki", "aayw-vxb3"] if cfg.supplemental_enabled else []
                ),
            ),
        )

    @app.get("/api/v1/carrier/{dot_number}", response_model=CarrierResponse, tags=["Carriers"])
    async def api_get_carrier(dot_number: str, request: Request) -> CarrierResponse:
        _enforce_rate_limit(request, "api_carrier", cfg.rate_limit_api_rpm)
        try:
            return await client.get_carrier(dot_number)
        except FMCSAValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except FMCSANotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FMCSAUpstreamError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/v1/search", response_model=SearchResponse, tags=["Carriers"])
    async def api_search_carriers(
        request: Request,
        q: str = Query(..., min_length=2, max_length=80, description="USDOT # or carrier name"),
        state: str | None = Query(default=None, max_length=2, description="Optional 2-letter state code"),
        limit: int = Query(default=20, ge=1, le=50, description="Max results (1-50)"),
    ) -> SearchResponse:
        _enforce_rate_limit(request, "api_search", cfg.rate_limit_api_rpm)
        try:
            items, cached = await client.search_carriers(q, state=state, limit=limit)
            return SearchResponse(
                query=q.strip(),
                state=state.strip().upper() if state and state.strip() else None,
                count=len(items),
                cached=cached,
                results=items,
                disclaimer=RISK_DISCLAIMER,
            )
        except FMCSAValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except FMCSAUpstreamError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/v1/batch", response_model=BatchResponse, tags=["Carriers"])
    async def api_batch_carriers(payload: BatchRequest, request: Request) -> BatchResponse:
        _enforce_rate_limit(request, "api_batch", cfg.rate_limit_batch_rpm)
        try:
            results, not_found = await client.get_carriers_batch(payload.dot_numbers)
            return BatchResponse(
                requested=len(results) + len(not_found),
                found=len(results),
                not_found=not_found,
                results=results,
                disclaimer=RISK_DISCLAIMER,
            )
        except FMCSAValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except FMCSAUpstreamError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/v1/leads", response_model=LeadResponse, tags=["Leads"])
    async def api_create_lead(request: Request) -> LeadResponse:
        _enforce_rate_limit(request, "api_leads", cfg.rate_limit_leads_rpm)

        content_type = request.headers.get("content-type", "").lower()
        try:
            if "application/json" in content_type:
                raw_data = await request.json()
            else:
                form_data = await request.form()
                raw_data = dict(form_data)
            lead = LeadRequest.model_validate(raw_data)
        except ValidationError as exc:
            first_msg = exc.errors()[0].get("msg", "Invalid lead payload.") if exc.errors() else "Invalid lead payload."
            raise HTTPException(status_code=422, detail=first_msg) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Malformed request body.") from exc

        # Silently acknowledge honeypot bot submissions without saving to DB
        if lead.website:
            return LeadResponse(
                message="Thank you. Your CarrierShield Pro request has been received.",
                checkout_url=cfg.pro_checkout_url or None,
            )

        client_ip = _get_client_ip(request, cfg)
        ip_digest = hash_ip(client_ip, cfg.ip_hash_salt)
        database.insert_pro_lead(
            email=lead.email,
            company=lead.company,
            fleet_volume=lead.fleet_volume,
            source=lead.source,
            dot_number=lead.dot_number,
            ip_hash=ip_digest,
        )

        msg = (
            f"Watchlist request logged for USDOT {lead.dot_number}. We will reach out shortly with Pro activation details."
            if lead.dot_number
            else "Early access request received! Our team at VelaGrid will follow up with your CarrierShield Pro API credentials."
        )
        return LeadResponse(
            message=msg,
            checkout_url=cfg.pro_checkout_url or None,
        )

    # =========================================================================
    # SSR Web UI & Programmatic SEO Routes
    # =========================================================================

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def page_home(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "canonical_url": f"{cfg.public_base_url}/",
                "public_base_url": cfg.public_base_url,
                "pro_checkout_url": cfg.pro_checkout_url,
                "us_states": US_STATES,
                "disclaimer": RISK_DISCLAIMER,
            },
        )

    @app.get("/search", response_class=HTMLResponse, include_in_schema=False)
    async def page_search(
        request: Request,
        q: str = Query(default="", max_length=100),
        state: str | None = Query(default=None, max_length=4),
    ) -> Response:
        cleaned_q = q.strip()
        if not cleaned_q:
            return RedirectResponse(url="/", status_code=302)

        # Direct USDOT shortcut -> canonical pSEO carrier page
        direct_dot = _extract_web_dot_redirect(cleaned_q)
        if direct_dot:
            return RedirectResponse(url=f"/carrier/{direct_dot}", status_code=302)

        _enforce_rate_limit(request, "web_search", cfg.rate_limit_api_rpm)
        error_message: str | None = None
        search_response: SearchResponse | None = None
        status_code = 200
        try:
            items, cached = await client.search_carriers(cleaned_q, state=state, limit=20)
            search_response = SearchResponse(
                query=cleaned_q,
                state=state.strip().upper() if state and state.strip() else None,
                count=len(items),
                cached=cached,
                results=items,
                disclaimer=RISK_DISCLAIMER,
            )
        except FMCSAValidationError as exc:
            error_message = str(exc)
            status_code = 422
        except FMCSAUpstreamError as exc:
            error_message = str(exc)
            status_code = 503

        return templates.TemplateResponse(
            request=request,
            name="search.html",
            context={
                "canonical_url": f"{cfg.public_base_url}/search",
                "query": cleaned_q,
                "state": state.strip().upper() if state else "",
                "us_states": US_STATES,
                "search_response": search_response,
                "error_message": error_message,
                "disclaimer": RISK_DISCLAIMER,
            },
            status_code=status_code,
        )

    @app.get("/carrier/{dot_number}", response_class=HTMLResponse, include_in_schema=False)
    async def page_carrier(dot_number: str, request: Request) -> Response:
        _enforce_rate_limit(request, "web_carrier", cfg.rate_limit_api_rpm)
        try:
            normalized_dot = validate_dot_number(dot_number)
            if dot_number != normalized_dot:
                return RedirectResponse(url=f"/carrier/{normalized_dot}", status_code=301)
            result = await client.get_carrier(normalized_dot)
        except FMCSAValidationError as exc:
            return _render_error(
                request,
                status_code=422,
                title="Invalid USDOT Number",
                message=str(exc),
            )
        except FMCSANotFoundError as exc:
            return _render_error(
                request,
                status_code=404,
                title=f"USDOT {dot_number} Not Found",
                message=str(exc),
            )
        except FMCSAUpstreamError as exc:
            return _render_error(
                request,
                status_code=503,
                title="FMCSA Public Data Temporarily Unavailable",
                message=str(exc),
            )

        database.record_carrier_view(result.carrier.dot_number)
        canonical_url = f"{cfg.public_base_url}/carrier/{result.carrier.dot_number}"
        jsonld_org = _build_carrier_jsonld(result.carrier, canonical_url)

        return templates.TemplateResponse(
            request=request,
            name="carrier.html",
            context={
                "canonical_url": canonical_url,
                "carrier": result.carrier,
                "risk": result.risk,
                "cached": result.cached,
                "stale": result.stale,
                "fetched_at": result.fetched_at,
                "insurance": result.insurance,
                "revocations": result.revocations,
                "crashes": result.crashes,
                "jsonld_org": jsonld_org,
                "pro_checkout_url": cfg.pro_checkout_url,
            },
        )

    @app.get("/batch", response_class=HTMLResponse, include_in_schema=False)
    async def page_batch_get(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="batch.html",
            context={
                "canonical_url": f"{cfg.public_base_url}/batch",
                "public_base_url": cfg.public_base_url,
                "raw_input": "",
                "batch_response": None,
                "error_message": None,
                "disclaimer": RISK_DISCLAIMER,
            },
        )

    @app.post("/batch", response_class=HTMLResponse, include_in_schema=False)
    async def page_batch_post(
        request: Request,
        dot_numbers: str = Form(default=""),
    ) -> HTMLResponse:
        _enforce_rate_limit(request, "web_batch", cfg.rate_limit_batch_rpm)
        parsed = _parse_batch_textarea(dot_numbers)
        error_message: str | None = None
        batch_response: BatchResponse | None = None
        status_code = 200

        if not parsed:
            error_message = "Please enter at least 1 USDOT number to screen."
            status_code = 422
        elif len(parsed) > 20:
            error_message = (
                f"You submitted {len(parsed)} USDOT numbers. Free batch screening is limited to 20 per run."
            )
            status_code = 422
        else:
            try:
                results, not_found = await client.get_carriers_batch(parsed)
                batch_response = BatchResponse(
                    requested=len(results) + len(not_found),
                    found=len(results),
                    not_found=not_found,
                    results=results,
                    disclaimer=RISK_DISCLAIMER,
                )
            except FMCSAValidationError as exc:
                error_message = str(exc)
                status_code = 422
            except FMCSAUpstreamError as exc:
                error_message = str(exc)
                status_code = 503

        return templates.TemplateResponse(
            request=request,
            name="batch.html",
            context={
                "canonical_url": f"{cfg.public_base_url}/batch",
                "public_base_url": cfg.public_base_url,
                "raw_input": dot_numbers,
                "batch_response": batch_response,
                "error_message": error_message,
                "disclaimer": RISK_DISCLAIMER,
            },
            status_code=status_code,
        )

    @app.get("/privacy", response_class=HTMLResponse, include_in_schema=False)
    async def page_privacy(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="legal.html",
            context={
                "canonical_url": f"{cfg.public_base_url}/privacy",
                "public_base_url": cfg.public_base_url,
                "page_kind": "privacy",
                "page_title": "Privacy Policy",
                "page_description": "Privacy Policy for CarrierShield by VelaGrid Labs.",
                "effective_date": "December 2026",
            },
        )

    @app.get("/terms", response_class=HTMLResponse, include_in_schema=False)
    async def page_terms(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="legal.html",
            context={
                "canonical_url": f"{cfg.public_base_url}/terms",
                "public_base_url": cfg.public_base_url,
                "page_kind": "terms",
                "page_title": "Terms of Service & Verification Disclaimer",
                "page_description": "Terms of Service and FMCSA compliance verification disclaimer for CarrierShield by VelaGrid Labs.",
                "effective_date": "December 2026",
            },
        )

    # =========================================================================
    # SEO & AI-Agent Discovery (/robots.txt, /sitemap.xml, /llms.txt)
    # =========================================================================

    @app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
    async def robots_txt() -> PlainTextResponse:
        body = (
            "User-agent: *\n"
            "Allow: /\n"
            "Disallow: /api/v1/leads\n"
            f"\nSitemap: {cfg.public_base_url}/sitemap.xml\n"
        )
        return PlainTextResponse(body, media_type="text/plain; charset=utf-8")

    @app.get("/sitemap.xml", include_in_schema=False)
    async def sitemap_xml() -> Response:
        today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        static_entries = [
            (f"{cfg.public_base_url}/", today_iso, "daily", "1.0"),
            (f"{cfg.public_base_url}/batch", today_iso, "weekly", "0.9"),
            (f"{cfg.public_base_url}/docs", today_iso, "weekly", "0.8"),
            (f"{cfg.public_base_url}/llms.txt", today_iso, "weekly", "0.7"),
            (f"{cfg.public_base_url}/privacy", today_iso, "monthly", "0.3"),
            (f"{cfg.public_base_url}/terms", today_iso, "monthly", "0.3"),
        ]
        url_nodes: list[str] = []
        for loc, lastmod, freq, priority in static_entries:
            url_nodes.append(
                "  <url>\n"
                f"    <loc>{xml_escape(loc)}</loc>\n"
                f"    <lastmod>{lastmod}</lastmod>\n"
                f"    <changefreq>{freq}</changefreq>\n"
                f"    <priority>{priority}</priority>\n"
                "  </url>"
            )

        cached_carriers = database.get_sitemap_carriers(limit=5000)
        for entry in cached_carriers:
            dot = entry["dot_number"]
            ts = entry["last_viewed_at"] or entry["fetched_at"]
            lastmod = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
            loc = f"{cfg.public_base_url}/carrier/{dot}"
            priority = "0.8" if entry["view_count"] > 0 else "0.6"
            url_nodes.append(
                "  <url>\n"
                f"    <loc>{xml_escape(loc)}</loc>\n"
                f"    <lastmod>{lastmod}</lastmod>\n"
                "    <changefreq>daily</changefreq>\n"
                f"    <priority>{priority}</priority>\n"
                "  </url>"
            )

        xml_doc = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "\n".join(url_nodes)
            + "\n</urlset>\n"
        )
        return Response(content=xml_doc, media_type="application/xml; charset=utf-8")

    @app.get("/llms.txt", response_class=PlainTextResponse, include_in_schema=False)
    async def llms_txt() -> PlainTextResponse:
        content = f"""# CarrierShield by VelaGrid

> Instant U.S. DOT / FMCSA motor carrier verification, deterministic double-brokering risk scoring (0-100), batch USDOT screening, and REST API.

## Canonical Base URL
{cfg.public_base_url}

## Web Pages
- Carrier Lookup Home: {cfg.public_base_url}/
- Programmatic Carrier Report: {cfg.public_base_url}/carrier/{{dot_number}}
- Batch USDOT Screener (up to 20 DOTs + CSV export): {cfg.public_base_url}/batch
- OpenAPI Documentation: {cfg.public_base_url}/docs
- Privacy Policy: {cfg.public_base_url}/privacy
- Terms of Service: {cfg.public_base_url}/terms

## REST API v1 (JSON)
- Health Check: `GET {cfg.public_base_url}/api/v1/health`
- Single Carrier Lookup & Risk Score: `GET {cfg.public_base_url}/api/v1/carrier/{{dot_number}}`
- Carrier Search by Name or USDOT: `GET {cfg.public_base_url}/api/v1/search?q={{query}}&state={{ST}}&limit=20`
- Batch Carrier Screening (up to 20 DOTs): `POST {cfg.public_base_url}/api/v1/batch` with JSON body `{{"dot_numbers": ["264184", "239039"]}}`

## Risk Scoring Methodology (Deterministic 0-100)
- `INACTIVE_STATUS` (+45): FMCSA `status_code != 'A'`
- `UNSATISFACTORY_SAFETY_RATING` (+45): FMCSA `safety_rating == 'U'` (also withholds positive credits)
- `NEW_AUTHORITY_90D` (+25) / `YOUNG_AUTHORITY_180D` (+12) / `ESTABLISHED_AUTHORITY` (-8 for active >3 years)
- `ZERO_POWER_UNITS` (+25 on active carrier) / `DRIVER_UNIT_ANOMALY` (+15 when `total_drivers > power_units * 4`) / `LARGE_STABLE_FLEET` (-6 for active >=10 power units)
- `OVERDUE_MCS150` (+18 when >24 months old) / `MISSING_MCS150` (+12)
- `FREE_WEBMAIL_DOMAIN` (+8 for personal webmail domains such as gmail.com, yahoo.com, hotmail.com, outlook.com, aol.com)
- `ADDRESS_OR_PHONE_GAP` (+10 for PO Box, undeliverable/missing physical address, or missing phone)
- Supplemental rules (each applies only when its dataset was fetched successfully; an unavailable dataset never adds points):
  - Insurance `c5y8-a4uz` (for-hire carriers only): `BIPD_INSURANCE_CANCELLED` (+25, BMC-35 notice in effect with no replacement filing) / `BIPD_CANCELLATION_PENDING` (+10) / `BIPD_BELOW_FEDERAL_MINIMUM` (+20, highest BIPD limit < $300,000) / `BIPD_BELOW_750K` (+6)
  - Authority orders `wb4f-neki`: `INVOLUNTARY_SUSPENSION_ACTIVE` (+25, served <=12 months, in effect, no later BIPD filing) / `INVOLUNTARY_SUSPENSION_PENDING` (+15) / `INVOLUNTARY_SUSPENSION_REFILED` (+8) / `INVOLUNTARY_SUSPENSION_HISTORICAL` (+6, 12-24 months) / `VOLUNTARY_SUSPENSION_RECENT` (+5)
  - Crashes `aayw-vxb3` (24 months, per 100 power units): `FATAL_CRASH_24M` (+15, >= 1.0 fatal crashes per 100 units) / `ELEVATED_CRASH_RATE_24M` (+12, >= 25 per 100 units, min 3 crashes) / `ABOVE_AVERAGE_CRASH_RATE_24M` (+6, >= 15 per 100 units)
  - Cancelled insurance, BIPD below every federal minimum, or an active involuntary suspension withhold positive credits.
- Tiers: `LOW` (0-24), `MODERATE` (25-44), `HIGH` (45-69), `CRITICAL` (70-100)

## Data Source & Disclaimer
Data is sourced from public U.S. DOT / FMCSA Socrata Open Data (`data.transportation.gov/resource/az4n-8mr2.json`, with insurance `c5y8-a4uz`, authority orders `wb4f-neki` and crashes `aayw-vxb3`) and cached for 12 hours. Scores are an automated verification aid only and not legal advice or insurance verification.
"""
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    return app


def __getattr__(name: str) -> Any:
    if name == "app":
        instance = create_app()
        globals()["app"] = instance
        return instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
