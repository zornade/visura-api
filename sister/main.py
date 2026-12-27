# ruff: noqa: E402  # Environment variables must load before app modules.
import asyncio  # noqa: F401 (used by tests via main_module.asyncio)
import inspect
import json
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from uuid import uuid4

# Load configuration before importing modules that read environment variables at import time.
from .environment import load_environment

load_environment()

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler as fastapi_http_exception_handler
from fastapi.exception_handlers import (
    request_validation_exception_handler as fastapi_request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from rich.logging import RichHandler
from starlette.exceptions import HTTPException as StarletteHTTPException

# Re-export for tests using main_module.*
from .database import (  # noqa: F401
    cleanup_old_responses,
    count_responses,
    find_responses,
    init_db,
    save_request,
    save_requests_batch,
    save_response,
)
from .database import get_response as load_stored_response  # noqa: F401
from .models import (  # noqa: F401
    ElencoImmobiliInput,
    IspezioneIpotecariaInput,
    IspezioneIpotecariaRequest,
    SezioniExtractionRequest,
    VisuraInput,
    VisuraIntestatiInput,
    VisuraPersonaGiuridicaInput,
    VisuraRequest,
    VisuraResponse,
    VisuraSoggettoInput,
)
from .provinces import province_code
from .routes import (
    cancel_section_extraction,
    download_documents,
    extract_sezioni,
    get_section_extraction,
    graceful_shutdown_endpoint,
    health_check,
    list_section_extractions,
    ottieni_visura,
    resume_section_extraction,
    richiedi_elenco_immobili,
    richiedi_generic_sister,
    richiedi_intestati_immobile,
    richiedi_ispezione_ipotecaria,
    richiedi_visura,
    richiedi_visura_persona_giuridica,
    richiedi_visura_soggetto,
    visura_history,
)
from .services import PageLogger, VisuraService
from .territory import (
    get_conservatoria,
    get_conservatoria_sections,
    get_court,
    get_province,
    list_conservatoria_municipalities,
    list_conservatorie,
    list_court_municipalities,
    list_courts,
    list_municipalities,
    list_provinces,
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log_level = os.getenv("LOG_LEVEL", "INFO").upper()

# Tracebacks with local variables are opt-in (SISTER_TRACEBACK_LOCALS=true): they copy personal and property data into the
# logs, and on Cloud Run formatting them for one template error took 53 s and 5000 log lines before the 500 was sent.
_traceback_locals = os.getenv("SISTER_TRACEBACK_LOCALS", "").strip().lower() in {"1", "true", "yes"}

log_handlers: list[logging.Handler] = [
    RichHandler(
        rich_tracebacks=True,
        tracebacks_show_locals=_traceback_locals,
        show_time=True,
        show_path=False,
        markup=True,
    ),
]

try:
    if not os.path.exists("./logs"):
        os.makedirs("./logs", exist_ok=True)
    file_handler = logging.FileHandler("./logs/visura.log")
    file_handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    log_handlers.append(file_handler)
except (PermissionError, OSError):
    pass

logging.basicConfig(
    level=getattr(logging, log_level),
    format="%(message)s",
    datefmt="[%X]",
    handlers=log_handlers,
)
logger = logging.getLogger("sister")


# ---------------------------------------------------------------------------
# Global state and dependencies
# ---------------------------------------------------------------------------

visura_service: Optional[VisuraService] = None
api_key = os.getenv("API_KEY")
shutdown_api_key = os.getenv("SHUTDOWN_API_KEY")

if not shutdown_api_key:
    logger.warning("SHUTDOWN_API_KEY non configurata: endpoint /api/v1/shutdown disabilitato")
if not api_key:
    logger.warning("API_KEY non configurata: endpoint operativi accessibili senza autenticazione")


async def get_visura_service() -> VisuraService:
    """Dependency to get the visura service"""
    if visura_service is None:
        raise HTTPException(status_code=503, detail="Servizio non inizializzato")
    return visura_service


def require_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    """Verifica API key per endpoint operativi (se API_KEY è configurata)."""
    if not api_key:
        return
    if not x_api_key or not secrets.compare_digest(x_api_key, api_key):
        raise HTTPException(status_code=401, detail="API key non valida")


async def require_api_key_dependency(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> None:
    """Async FastAPI adapter; keep the sync helper callable by existing tests/tools."""
    require_api_key(x_api_key)


def require_shutdown_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    """Verifica API key per endpoint amministrativi sensibili."""
    if not shutdown_api_key:
        raise HTTPException(status_code=503, detail="Endpoint disabilitato: SHUTDOWN_API_KEY non configurata")
    if not x_api_key or not secrets.compare_digest(x_api_key, shutdown_api_key):
        raise HTTPException(status_code=401, detail="API key non valida")


# ---------------------------------------------------------------------------
# Lifespan helpers
# ---------------------------------------------------------------------------


def _chrome_cdp_cmd(port: int) -> list[str]:
    """Build the Chrome launch command for CDP mode.

    Uses a dedicated user-data-dir so it starts as an independent process
    even when a regular Chrome is already running (Chrome is single-instance
    per profile; a separate dir bypasses that constraint).
    """
    from pathlib import Path as _Path

    profile_dir = os.getenv("SISTER_CHROME_PROFILE", str(_Path.home() / ".local/share/sister/chrome-profile"))
    return [
        "google-chrome",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]


async def _ensure_chrome_cdp() -> None:
    """If BROWSER_CDP_ENDPOINT is configured, check it is reachable and launch Chrome if not."""
    import httpx

    cdp_endpoint = os.getenv("BROWSER_CDP_ENDPOINT", "").strip()
    if not cdp_endpoint:
        return

    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(f"{cdp_endpoint}/json/version")
            if resp.status_code == 200:
                info = resp.json()
                logger.info("Chrome CDP già attivo: %s", info.get("Browser", cdp_endpoint))
                return
    except Exception:
        pass

    from urllib.parse import urlparse

    port = urlparse(cdp_endpoint).port or 9222
    cmd = _chrome_cdp_cmd(port)
    logger.info("Chrome CDP non raggiungibile su %s — avvio: %s", cdp_endpoint, " ".join(cmd))
    try:
        await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        # Wait up to 5 s for Chrome to start accepting connections
        for _ in range(5):
            await asyncio.sleep(1)
            try:
                async with httpx.AsyncClient(timeout=1.0) as client:
                    resp = await client.get(f"{cdp_endpoint}/json/version")
                    if resp.status_code == 200:
                        info = resp.json()
                        logger.info("Chrome avviato: %s", info.get("Browser", "ok"))
                        return
            except Exception:
                pass
        logger.warning("Chrome avviato ma CDP non ancora raggiungibile su %s", cdp_endpoint)
    except FileNotFoundError:
        logger.error("google-chrome non trovato in PATH — impossibile avviare CDP")
    except Exception as e:
        logger.error("Errore avvio Chrome: %s", e)


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    global visura_service
    await init_db()
    from . import prices as price_list

    await price_list.refresh()
    price_list.start()
    is_production = os.getenv("ENVIRONMENT", "development").strip().lower() == "production"
    app.state.query_catalog_usable = False if is_production else None
    if is_production:
        try:
            from .omi_quotes import omi_dsn

            if not omi_dsn():
                logger.error(
                    "Stime OMI non disponibili: configurare OMI_POSTGRES_DSN o il DSN catastale/statistico di produzione"
                )
        except Exception as exc:  # noqa: BLE001 - optional valuation diagnostics must not block startup
            logger.warning("Preflight OMI di produzione non riuscito: %s", type(exc).__name__)
        try:
            from . import purchases_billing
            from .web import _query_product_prices

            query_prices = await _query_product_prices()
            has_visura_price = bool(query_prices) and any(
                path == "/visura" or path.startswith("/visura/") for path in query_prices
            )
            app.state.query_catalog_usable = bool(
                has_visura_price
                and purchases_billing.wallet_backend() != "none"
                and (os.getenv("SISTER_LINK_SECRET") or os.getenv("SECRET_KEY"))
            )
            if not has_visura_price:
                logger.error("Query disabilitate: listino di produzione assente o senza prodotti /visura*")
            if purchases_billing.wallet_backend() == "none":
                logger.error("Query disabilitate: backend del portafoglio non configurato")
            if not (os.getenv("SISTER_LINK_SECRET") or os.getenv("SECRET_KEY")):
                logger.error("Consultazione dei risultati disabilitata: SISTER_LINK_SECRET/SECRET_KEY assente")
        except Exception as exc:  # noqa: BLE001 - diagnostics must never prevent service startup
            logger.warning("Preflight query di produzione non riuscito: %s", type(exc).__name__)
    _directory = getattr(app.state, "local_user_directory", None)
    if _directory is not None:
        # Offer the table's accounts (not only the file's) in the admin purchase form.
        _names = await _directory.usernames()
        app.state.local_user_keys = sorted(
            set(getattr(app.state, "local_user_keys", []) or []) | {f"id:{name.casefold()}" for name in _names}
        )
    PageLogger.reset_session()
    if os.getenv("SISTER_NO_QUERY"):
        logger.info("No-query mode (SISTER_NO_QUERY set) — browser service skipped")
    else:
        await _ensure_chrome_cdp()
        try:
            visura_service = VisuraService()
            # No login at startup: only attach to a session created by sister app login
            await visura_service.initialize(attach_only=True)
            logger.info("Servizio visure avviato (aggancio sessione SISTER esistente in background)")
        except Exception as e:
            logger.warning("Browser service unavailable — web UI will run in read-only mode: %s", e)
            visura_service = None

    try:
        yield
    finally:
        await price_list.stop()
        logger.info("Shutdown in corso, eseguendo logout...")
        if visura_service:
            try:
                await visura_service.graceful_shutdown()
            except Exception as e:
                logger.error("Errore durante graceful shutdown: %s", e)
                try:
                    await visura_service.browser_manager.close()
                except Exception:
                    pass
        logger.info("Servizio visure fermato con graceful shutdown")


# ---------------------------------------------------------------------------
# App + route registration
# ---------------------------------------------------------------------------


# The interactive API docs are served by the routes below (behind the same authentication as the web UI), not by
# FastAPI's built-in public ones.
async def _reuse_previous(request: Request) -> None:
    """``?reuse_previous=true``: an identical query answered before the cache window is returned (stale), not re-run."""
    from .services import reuse_previous_var

    reuse_previous_var.set(request.query_params.get("reuse_previous", "").lower() in {"1", "true", "yes"})


app = FastAPI(
    title="Sister by AECS4U - Cadastral Data Service",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    dependencies=[Depends(_reuse_previous)],
)

# Machine-facing Catasto operations have a stable versioned namespace. HTML pages and their
# browser-only endpoints remain on the web router (including /api/ui/*).
api_v1_router = APIRouter(prefix="/api/v1")


@app.middleware("http")
async def noindex_non_public_responses(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.rstrip("/") != "/landing":
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    return response


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    """Keep authenticated routes out of search indexes while allowing the public service landing page."""
    return PlainTextResponse(
        "User-agent: *\nDisallow: /\nAllow: /landing\nSitemap: https://sister.aecs4u.com/sitemap.xml\n",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml():
    """Index only the public landing page; authenticated routes and account data stay private."""
    return PlainTextResponse(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://sister.aecs4u.com/landing</loc></url>"
        "</urlset>\n",
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    from fastapi.responses import FileResponse

    return FileResponse(Path(__file__).parent / "static" / "icons" / "favicon.ico", media_type="image/x-icon")


@app.get("/.well-known/security.txt", include_in_schema=False)
async def security_txt(request: Request):
    """Publish a current security contact through SISTER's public contact page."""
    from datetime import datetime, timedelta, timezone

    expires = (datetime.now(timezone.utc) + timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
    contact = request.url_for("web_contact")
    return PlainTextResponse(
        f"Contact: {contact}\nExpires: {expires}\nPreferred-Languages: it, en\n",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# Delivery: compress HTML/JSON; exclude SSE and, where the installed Starlette supports the option, already-compressed
# formats. Versioned theme and SISTER assets (?v=) are immutable; unversioned assets are revalidated through their ETag.
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware  # noqa: E402

_gzip_options: dict[str, object] = {"minimum_size": 1024}
if "exclude_content_types" in inspect.signature(GZipMiddleware).parameters:
    _gzip_options["exclude_content_types"] = (
        *DEFAULT_EXCLUDED_CONTENT_TYPES,
        "application/pdf",
        "image/",
        "application/zip",
    )
else:
    logger.warning(
        "Installed Starlette does not support custom GZip content-type exclusions; "
        "using its built-in exclusions only"
    )
app.add_middleware(GZipMiddleware, **_gzip_options)


class StaticCacheMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            if response.status_code < 400:
                cache_busted = bool(request.query_params.get("v"))
                versioned_vendor = request.url.path.startswith("/static/vendor/") and any(
                    re.match(r"^[^/]+-\d+(?:\.\d+)+(?:[-+][^/]*)?$", part)
                    for part in request.url.path.removeprefix("/static/vendor/").split("/")
                )
                versioned_theme_asset = cache_busted and request.url.path.startswith(
                    ("/static/aecs4u-theme/", "/static/aecs4u-auth/")
                )
                versioned_sister_asset = cache_busted and not request.url.path.startswith(
                    ("/static/vendor/", "/static/aecs4u-theme/", "/static/aecs4u-auth/")
                )
                long_lived = versioned_vendor or versioned_theme_asset or versioned_sister_asset
                # Unversioned files (sister.css, sister_forms.js...) are revalidated via ETag so edits show up at once.
                response.headers.setdefault(
                    "Cache-Control", "public, max-age=31536000, immutable" if long_lived else "no-cache"
                )
            else:
                response.headers["Cache-Control"] = "no-store"
        return response


app.add_middleware(StaticCacheMiddleware)


async def _docs_auth(request: Request):
    """Same fail-closed check as the web UI (imported lazily: sister.web is loaded after the app is created)."""
    from .web import _require_auth

    return await _require_auth(request)


@app.get("/openapi.json", include_in_schema=False)
async def openapi_schema(_user=Depends(_docs_auth)):
    return JSONResponse(app.openapi())


@app.get("/docs", include_in_schema=False)
async def swagger_ui(_user=Depends(_docs_auth)):
    from fastapi.openapi.docs import get_swagger_ui_html

    response = get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} - Swagger UI")
    html = response.body.decode("utf-8")
    html = html.replace("    <html>", '    <html lang="it">', 1)
    html = html.replace(
        "    </head>",
        '    <link rel="stylesheet" href="/static/css/swagger_ui.css?v=20261030c">\n    </head>',
        1,
    )
    html = html.replace(
        "    <body>",
        """    <body>
    <a class="sister-swagger-skip" href="#main-content">Salta alla documentazione API</a>
    <header class="sister-swagger-header">
      <nav aria-label="Navigazione SISTER"><a href="/">SISTER</a></nav>
      <div><h1>Documentazione API</h1><p>Esplora le operazioni disponibili in SISTER.</p></div>
      <button id="sister-swagger-theme" type="button" aria-pressed="false">Tema scuro</button>
    </header>
    <main id="main-content" class="sister-swagger-main">""",
        1,
    )
    html = html.replace('    <script src="', '    </main>\n    <script src="', 1)
    html = html.replace(
        "    </body>",
        '    <script src="/static/js/swagger_ui.js?v=20261030c" defer></script>\n    </body>',
        1,
    )
    return HTMLResponse(
        content=html,
        status_code=response.status_code,
        headers={
            key: value
            for key, value in response.headers.items()
            if key.lower() not in {"content-length", "content-type"}
        },
    )


@app.get("/redoc", include_in_schema=False)
async def redoc_ui(_user=Depends(_docs_auth)):
    from fastapi.openapi.docs import get_redoc_html

    response = get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")
    html = response.body.decode("utf-8")
    html = html.replace("<html>", '<html lang="it">', 1)
    html = html.replace(
        "<body>",
        """<body>
    <header style="padding:1rem 2rem;background:#17324d;color:#fff">
      <a href="/" style="color:inherit">SISTER</a>
      <h1 style="margin:.75rem 0 0">Documentazione API</h1>
      <p style="margin:.25rem 0 0">Esplora le operazioni disponibili in SISTER.</p>
    </header>
    <main id="redoc-container">""",
        1,
    )
    html = html.replace("    <script", "    </main>\n    <script", 1)
    return HTMLResponse(
        content=html,
        status_code=response.status_code,
        headers={
            key: value
            for key, value in response.headers.items()
            if key.lower() not in {"content-length", "content-type"}
        },
    )


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Browsers get a themed HTML error page; API clients keep the JSON body."""
    wants_html = "text/html" in request.headers.get("accept", "") and not request.url.path.startswith(
        ("/auth", "/api", "/health")
    )
    theme = getattr(request.app.state, "theme_setup", None)
    if exc.status_code == 500:
        request_id = _error_request_id(request)
        logger.error("HTTP 500 response id=%s path=%s", request_id, request.url.path)
        if wants_html and theme is not None:
            try:
                response = theme.render(
                    "error.html",
                    request,
                    user=getattr(request.state, "user", None),
                    status_code=500,
                    detail="",
                    request_id=request_id,
                )
                response.status_code = 500
                response.headers["X-Request-ID"] = request_id
                response.headers["Cache-Control"] = "no-store"
                return response
            except Exception:  # never let the error page itself fail the request
                logger.exception("Rendering error.html failed for request id=%s", request_id)
        return JSONResponse(
            {"detail": "Internal Server Error", "request_id": request_id},
            status_code=500,
            headers={"X-Request-ID": request_id, "Cache-Control": "no-store"},
        )
    if wants_html and theme is not None and 400 <= exc.status_code < 600:
        try:
            user = getattr(request.state, "user", None)
            if user is None and exc.status_code in (403, 404):
                try:
                    from .web import _optional_user

                    user = await _optional_user(request)
                except Exception:  # an auth outage must not prevent a useful error page
                    user = None
            response = theme.render(
                "error.html",
                request,
                user=user,
                status_code=exc.status_code,
                detail=exc.detail if isinstance(exc.detail, str) else "",
            )
            response.status_code = exc.status_code
            return response
        except Exception:  # never let the error page itself fail the request
            logger.exception("Rendering error.html failed")
    return await fastapi_http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    """Render browser form validation failures with the app shell; preserve JSON for API clients."""
    wants_html = "text/html" in request.headers.get("accept", "") and not request.url.path.startswith(
        ("/auth", "/api", "/health")
    )
    theme = getattr(request.app.state, "theme_setup", None)
    if wants_html and theme is not None:
        try:
            user = getattr(request.state, "user", None)
            if user is None:
                try:
                    from .web import _optional_user

                    user = await _optional_user(request)
                except Exception:  # an auth outage must not prevent a useful error page
                    user = None
            response = theme.render(
                "error.html",
                request,
                user=user,
                status_code=422,
                detail="",
            )
            response.status_code = 422
            return response
        except Exception:  # never let the error page itself fail the request
            logger.exception("Rendering validation error page failed")
    return await fastapi_request_validation_exception_handler(request, exc)


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    """Render generic server failures safely and give operators a correlation id."""
    request_id = _error_request_id(request)
    logger.exception("Unhandled request error id=%s path=%s", request_id, request.url.path)
    wants_html = "text/html" in request.headers.get("accept", "") and not request.url.path.startswith(
        ("/auth", "/api", "/health")
    )
    theme = getattr(request.app.state, "theme_setup", None)
    if wants_html and theme is not None:
        try:
            response = theme.render(
                "error.html",
                request,
                user=getattr(request.state, "user", None),
                status_code=500,
                detail="",
                request_id=request_id,
            )
            response.status_code = 500
            response.headers["X-Request-ID"] = request_id
            response.headers["Cache-Control"] = "no-store"
            return response
        except Exception:
            logger.exception("Rendering error.html failed for request id=%s", request_id)
    return JSONResponse(
        {"detail": "Internal Server Error", "request_id": request_id},
        status_code=500,
        headers={"X-Request-ID": request_id, "Cache-Control": "no-store"},
    )


def _error_request_id(request: Request) -> str:
    """Reuse the tracing middleware ID so the user-facing support code matches the server log."""
    request_id = getattr(request.state, "request_id", None)
    return request_id if isinstance(request_id, str) and request_id else uuid4().hex[:16]


# ---------------------------------------------------------------------------
# Theme, static files, and web UI
# ---------------------------------------------------------------------------
# Pages a signed-in user may email a link to. The link only opens after the recipient signs in (the web UI fails closed), so
# this is a whitelist of page families, not an access grant; the admin area is never shareable.
SHAREABLE_PREFIXES = (
    "/documents/",
    "/persons/",
    "/companies/",
    "/results/",
    "/dossiers/",
    "/omi/valuation",
    "/valuation",
    "/reports/",
)


def _public_base_url() -> str:
    """The externally visible URL of this app, put in the emailed links (``SISTER_PUBLIC_URL``, else ``APP_BASE_URL``).

    ``aecs4u-email`` 2.x accepts only https (or http on localhost) and checks it when a link is sent, so a wrong value
    fails that request with a clear error instead of stopping the service.
    """
    configured = os.getenv("SISTER_PUBLIC_URL") or os.getenv("APP_BASE_URL")
    return (configured or f"http://localhost:{os.getenv('PORT', '8025')}").strip()


def _authorize_report_path(user, path: str) -> bool:
    """May this signed-in user email a link to ``path``? SISTER has no per-user ownership of pages: any signed-in user
    sees the same archive, so the path only has to be one of the shareable page families (never ``/admin``, ``/api``).
    """
    return any(path == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/") for prefix in SHAREABLE_PREFIXES)


def _mount_report_sharing(app: FastAPI, auth_dependency) -> bool:
    """Add the e-mail report-sharing routes of ``aecs4u-email``; True when mounted.

    The package's API changed: 2.x requires ``public_base_url`` and ``authorize_report_path`` (it used to take neither), and an
    older install may not have the module at all. The routes are an add-on: whatever is wrong, the rest of the web UI stays up.
    """
    try:
        import inspect

        from aecs4u_email import create_report_sharing_router

        accepted = inspect.signature(create_report_sharing_router).parameters
        options: dict = {"auth_dependency": auth_dependency, "app_name": "Sister by AECS4U"}
        if "public_base_url" in accepted:
            options["public_base_url"] = _public_base_url
        if "authorize_report_path" in accepted:
            options["authorize_report_path"] = _authorize_report_path
        if "allowed_path_prefixes" in accepted:
            options["allowed_path_prefixes"] = SHAREABLE_PREFIXES
        app.include_router(create_report_sharing_router(**options))
        return True
    except ImportError as e:
        logger.warning("Email report-sharing routes non disponibili: %s", e)
    except Exception as e:  # noqa: BLE001 (an API mismatch must not take the service down)
        logger.error("Email report-sharing routes non montate: %s", e)
    return False


try:
    from aecs4u_theme import ThemeConfig, setup_theme

    _sister_dir = Path(__file__).parent
    _templates_dir = _sister_dir / "templates"
    _static_dir = _sister_dir / "static"

    # --- Auth setup (before theme) ---
    require_auth = os.getenv("REQUIRE_AUTHENTICATION", "true").lower() not in ("false", "0", "no")
    try:
        import aecs4u_auth
        from aecs4u_auth import AuthConfig, setup_auth

        # Like crowdaction: Clerk SSO next to the local (file-backed) accounts when the Clerk keys are configured
        # (CLERK_PUBLISHABLE_KEY, or its deprecated NEXT_PUBLIC_ alias, and CLERK_SECRET_KEY are read from the
        # environment), local only otherwise.
        _clerk_publishable_key = (
            os.getenv("CLERK_PUBLISHABLE_KEY") or os.getenv("NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY") or ""
        )
        _clerk_configured = bool(_clerk_publishable_key.strip() and os.getenv("CLERK_SECRET_KEY", "").strip())
        auth_config = AuthConfig(
            AECS4U_SITE_ID="sister",
            AECS4U_SITE_NAME="Sister by AECS4U",
            AUTH_MODE="clerk_and_local" if _clerk_configured else "local",
            CLERK_AFTER_SIGN_IN_URL="/",
            CLERK_AFTER_SIGN_UP_URL="/",
            # Cookies are not scoped by port: every aecs4u app on localhost used ``aecs4u_session`` with its own secret,
            # so signing in to one app (or any request that refreshed its cookie) replaced SISTER's session with one
            # SISTER could not verify, and the next request was sent back to the login.
            SESSION_COOKIE_NAME=os.getenv("SESSION_COOKIE_NAME", "sister_session"),
        )
        # Per-path rate limits: /auth/* (login brute force) is much stricter than normal browsing/polling. The client
        # is the socket peer, not X-Forwarded-For (spoofable); behind a trusted proxy supply the real address instead.
        from aecs4u_auth.middleware import FixedWindowRateLimiter, FixedWindowRateLimitMiddleware, RateLimitPolicy

        app.add_middleware(
            FixedWindowRateLimitMiddleware,
            rate_limiter=FixedWindowRateLimiter(
                policies={
                    "default": RateLimitPolicy(int(os.getenv("SISTER_RATE_LIMIT_PER_MIN", "600")), 60),
                    "auth": RateLimitPolicy(int(os.getenv("SISTER_AUTH_RATE_LIMIT_PER_MIN", "20")), 60),
                }
            ),
            client_id_func=lambda request: request.client.host if request.client else "unknown",
        )
        # CSRF for the signed-in browser UI (JWT-in-cookie auth, so the token is derived from that cookie; see
        # sister/csrf.py). API-key/bearer clients, the login itself and tests carry no auth cookie: untouched.
        from .csrf import CookieCSRFMiddleware

        app.add_middleware(
            CookieCSRFMiddleware,
            cookie_name=auth_config.session_cookie_name,
            secret_getter=lambda: auth_config.effective_session_secret,
        )
        from sister.cookie_consent_store import cookie_consent_store
        auth_setup = setup_auth(
            app,
            config=auth_config,
            include_oidc_routes=True,
            # The default auth mount exposes the package's internal static/
            # directory, which only contains clerk-auth.js. The auth page
            # templates reference the complete demo/static bundle instead.
            mount_static=False,
            setup_exception_handlers=False,
            consent_store=cookie_consent_store,
        )
        _auth_static_dir = Path(aecs4u_auth.__file__).parent / "demo" / "static"
        if _auth_static_dir.is_dir():
            app.mount(
                "/static/aecs4u-auth",
                StaticFiles(directory=str(_auth_static_dir)),
                name="aecs4u_auth_static",
            )
        from urllib.parse import quote as _urlquote

        from aecs4u_auth.dependencies import RedirectToLogin
        from aecs4u_auth.routers.auth import router as auth_router
        from fastapi.responses import RedirectResponse

        from .auth_pages import router as auth_pages_router

        app.include_router(auth_pages_router)  # SISTER's own sign-in/out pages win over the package's (same paths)
        if _clerk_configured:
            # The package's demo callback page has no CSP nonce on its inline script; the nonce-aware one from
            # aecs4u_auth.routers.clerk wins (same path). Only its page router: the session sync stays the package's.
            from aecs4u_auth.routers.clerk import create_clerk_router

            app.include_router(create_clerk_router(prefix="/auth", session_url="/auth/clerk/session").page_router)
        app.include_router(auth_router)

        if require_auth:

            @app.exception_handler(RedirectToLogin)
            async def _redirect_to_login(request: Request, exc: RedirectToLogin):
                url = "/auth/login"
                if exc.return_url:
                    # The login page reads ?next= and only accepts relative targets: pass path + query.
                    from urllib.parse import urlsplit as _urlsplit

                    _target = _urlsplit(exc.return_url)
                    _next = _target.path + (f"?{_target.query}" if _target.query else "")
                    url = f"{url}?next={_urlquote(_next, safe='')}"
                return RedirectResponse(url=url, status_code=302)

        # Register local password authentication against the canonical users table.
        from aecs4u_auth import set_password_verify_callback, set_user_by_id_callback
        from aecs4u_auth.dependencies import set_user_by_username_callback

        from .local_users import LocalUserDirectory

        # Environment overrides supplement the role stored on canonical user rows.
        _admin_usernames = {name.strip().casefold() for name in os.getenv("ADMIN_USERS", "").split(",") if name.strip()}
        _local_directory = LocalUserDirectory(
            admin_usernames=_admin_usernames,
            cache_seconds=float(os.getenv("SISTER_LOCAL_USERS_CACHE_SECONDS", "30")),
        )
        app.state.local_user_directory = _local_directory
        app.state.local_user_keys = []
        logger.info("Local authentication source: aecs4u-auth users table")

        async def _get_local_user(username: str, _db=None):
            return await _local_directory.get(username)

        async def _verify_local_password(username: str, password: str):
            return await _local_directory.verify(username, password)

        set_password_verify_callback(_verify_local_password)
        set_user_by_username_callback(_get_local_user)
        set_user_by_id_callback(_get_local_user)

        app.state.auth_setup = auth_setup
        from .security import CspNonceMiddleware

        app.add_middleware(CspNonceMiddleware)  # added after setup_auth => wraps (rewrites) the CSP header it sets

        from .security import SecureCookieMiddleware

        app.add_middleware(
            SecureCookieMiddleware,
            cookie_names=(auth_config.session_cookie_name,),
            force=os.getenv("SISTER_COOKIE_SECURE", "auto").lower() == "always",
        )
        app.state.auth_config = auth_config
        auth_mode = getattr(auth_config, "AUTH_MODE", getattr(auth_config, "auth_mode", "unknown"))
        logger.info("Autenticazione configurata (mode=%s)", auth_mode)
    except ImportError as exc:
        if require_auth:
            raise RuntimeError("Authentication setup failed; refusing startup") from exc
        logger.warning("aecs4u-auth non disponibile: autenticazione disabilitata")
    except Exception as e:
        if require_auth:
            raise RuntimeError("Authentication setup failed; refusing startup") from e
        logger.warning("Errore configurazione auth: %s", e)

    # --- Theme setup --- read the theme settings from env and provide Sister by AECS4U's logo.
    theme_config = ThemeConfig()
    theme_config.site_name = "Sister · AECS4U"
    # Self-hosted vendor assets (sister/static/vendor): no render-blocking third-party CDN requests for the core UI.
    theme_config.bootstrap_css_url = "/static/vendor/bootstrap-5.3.2/css/bootstrap.min.css"
    theme_config.bootstrap_css_integrity = ""
    theme_config.bootstrap_js_url = "/static/vendor/bootstrap-5.3.2/js/bootstrap.bundle.min.js"
    theme_config.bootstrap_js_integrity = ""
    theme_config.fontawesome_css_url = "/static/vendor/fontawesome-6.5.0/css/all.min.css"
    theme_config.fontawesome_css_integrity = ""
    theme_config.fonts_css_url = "/static/vendor/fonts/fonts.css"  # Inter + Lexend, self-hosted
    if not theme_config.site_logo:
        theme_config.site_logo = "/static/images/sister-logo.svg?v=20261219-brand"
    if not theme_config.favicon:
        theme_config.favicon = "/static/icons/favicon.ico?v=20261219-brand"
    theme_setup = setup_theme(
        app,
        config=theme_config,
        templates_dir=str(_templates_dir),
    )
    app.state.theme_setup = theme_setup
    from .display import register as _register_display_filters

    _register_display_filters(theme_setup.templates.env)
    from jinja2 import pass_context
    from markupsafe import Markup

    from .csrf import FORM_FIELD as _CSRF_FIELD
    from .csrf import token_for_request
    from .web import _is_admin as _web_is_admin

    def _csrf_token(request) -> str:
        cfg = getattr(app.state, "auth_config", None)
        if request is None or cfg is None:
            return ""
        return token_for_request(request, secret=cfg.effective_session_secret, cookie_name=cfg.session_cookie_name)

    @pass_context
    def _csrf_input(ctx) -> Markup:
        token = _csrf_token(ctx.get("request"))
        return Markup(f'<input type="hidden" name="{_CSRF_FIELD}" value="{token}">') if token else Markup("")

    # Theme pages (catasto/forms.html, catasto/results.html) extend this shell, which carries the SISTER sidebar.
    theme_setup.templates.env.globals["base_template"] = "_base.html"
    theme_setup.templates.env.globals["csrf_token"] = _csrf_token
    theme_setup.templates.env.globals["csrf_input"] = _csrf_input
    # Templates hide operator-only controls with the same explicit role check used by protected routes.
    theme_setup.templates.env.globals["can_admin"] = _web_is_admin
    # Defensive fallback: inject_jinja2 (called by setup_theme_from_env) should
    # register get_locale, but guard against running under the wrong venv where
    # the registration might fail silently.
    if "get_locale" not in theme_setup.templates.env.globals:
        theme_setup.templates.env.globals["get_locale"] = lambda req: getattr(
            getattr(req, "state", None), "locale", "it"
        )

    # Mount sister-specific static files
    if _static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

    # aecs4u-auth's unified login page, extended by SISTER's auth_login.html exactly as OpenData does it.
    try:
        import aecs4u_auth
        from jinja2 import ChoiceLoader, FileSystemLoader, PrefixLoader

        _auth_templates = Path(aecs4u_auth.__file__).resolve().parent / "templates"
        if _auth_templates.is_dir():
            _env = theme_setup.templates.env
            _env.loader = ChoiceLoader(
                [PrefixLoader({"aecs4u-auth": FileSystemLoader(str(_auth_templates))}), _env.loader]
            )
    except ImportError:
        pass

    # Cadastral map assets and tile/identify API used by /documents?view=cadastral-map
    try:
        from jinja2 import ChoiceLoader, FileSystemLoader, PrefixLoader
        from land_registry import consumer as land_registry_consumer
        from land_registry.consumer import install_land_registry_consumer

        # Keep Land Registry's reusable map components beside the map engine,
        # while exposing them to SISTER templates through a namespaced loader.
        land_registry_templates = Path(land_registry_consumer.__file__).resolve().parent / "templates"
        template_env = theme_setup.templates.env
        template_env.loader = ChoiceLoader(
            [
                PrefixLoader({"land_registry": FileSystemLoader(land_registry_templates)}),
                template_env.loader,
            ]
        )
        # The installed land_registry (0.1.4) still places a parcel without outline at the map centre, which shows
        # a Palermo parcel in Milan, and has no marker clustering. Until a release carries both, SISTER serves its
        # copy of the two files (sister/static/land_registry/, from ../land-registry) at the package's URLs;
        # these routes come first, so they win over the package's static mount.
        from fastapi.responses import FileResponse

        def _land_registry_override(name: str, media_type: str):
            path = _static_dir / "land_registry" / name

            async def serve(request: Request):
                cache_control = "public, max-age=31536000, immutable" if request.query_params.get("v") else "no-cache"
                return FileResponse(path, media_type=media_type, headers={"Cache-Control": cache_control})

            return serve

        for override_name, override_type in (
            ("document_parcel_map.js", "text/javascript"),
            ("document_parcel_map.css", "text/css"),
        ):
            app.add_api_route(
                f"/land-registry/static/{override_name}",
                _land_registry_override(override_name, override_type),
                methods=["GET"],
                include_in_schema=False,
            )
        install_land_registry_consumer(app, prefix="/land-registry")
    except ImportError as e:
        logger.warning("land_registry consumer non disponibile: %s", e)

    # Mount outputs directory for screenshots
    from .database import OUTPUTS_DIR

    _outputs_dir = Path(OUTPUTS_DIR)
    _outputs_dir.mkdir(exist_ok=True)
    app.mount("/outputs", StaticFiles(directory=str(_outputs_dir)), name="outputs")

    # Include web routes
    from .web import _require_auth
    from .web import router as web_router

    # Register these before the web router's /api/ui/{path} proxy.
    _mount_report_sharing(app, _require_auth)

    app.include_router(web_router)

    from .google_drive_oauth import router as google_drive_oauth_router

    app.include_router(google_drive_oauth_router)

    try:
        from .purchases_billing import mount_billing

        mount_billing(app)  # enabled when the Stripe keys are set (prices load later, in the lifespan)
    except Exception as exc:  # noqa: BLE001 - a payment setup problem must not take the rest of the UI down
        logger.error("Pagamenti non attivati: %s", exc)

    try:
        from .feedback_admin import router as feedback_admin_router

        app.include_router(feedback_admin_router)
        logger.info("Feedback admin router registrato")
    except ImportError as e:
        logger.warning("Feedback admin router non disponibile: %s", e)

    logger.info("Web UI inizializzata")
except ImportError as exc:
    # A missing import used to switch the whole web UI off silently (every page 404 while /health stayed green).
    logger.error("Web UI non disponibile: %s", exc)
    if os.getenv("SISTER_ALLOW_NO_WEB_UI", "").strip().lower() not in {"1", "true", "yes"}:
        raise


def _reference_response(data):
    """Use the familiar OpenAPI Catasto response envelope for reference lookups."""
    return {"data": data, "success": True, "message": "", "error": None}


def _validate_cadastre_type(tipo_catasto: str) -> str:
    value = tipo_catasto.upper()
    if value not in {"F", "T"}:
        raise HTTPException(status_code=422, detail="tipo_catasto deve essere 'F' (fabbricati) o 'T' (terreni)")
    return value


async def _resolve_territory_province(provincia_or_name: str):
    code = province_code(provincia_or_name)
    if not code:
        raise HTTPException(status_code=404, detail="Provincia non trovata")
    province = await get_province(code)
    if province is None:
        raise HTTPException(status_code=404, detail="Provincia non trovata")
    return province


def _province_payload(province, municipalities):
    return {
        "provincia": province.code,
        "nome_provincia": province.name.upper(),
        "comuni": municipalities,
        # SISTER uses the province code as a stable local ID. It is not Openapi's opaque resource ID.
        "id": province.code,
    }


def _office_id(office) -> str:
    return office.source_id or office.code or str(office.id)


def _court_payload(court):
    return {
        "id": _office_id(court),
        "local_id": court.id,
        "codice": court.code,
        "ufficio": court.name.upper(),
        "tipo": court.court_type,
        "provincia": court.province_code,
        "comune_istat": court.municipality_code,
        "indirizzo": court.address,
        "source_id": court.source_id,
        "source_url": court.source_url,
        "source_updated_at": court.source_updated_at,
    }


@api_v1_router.get("/territorio", tags=["Territory"])
async def _territory_provinces(
    tipo_catasto: str = "F",
    _: None = Depends(require_api_key_dependency),
):
    _validate_cadastre_type(tipo_catasto)
    provinces = await list_provinces()
    return _reference_response(
        [{"provincia": row.code, "nome_provincia": row.name.upper(), "id": row.code} for row in provinces]
    )


@api_v1_router.get("/territorio/conservatorie", tags=["Territory"])
async def _list_conservatorie(_: None = Depends(require_api_key_dependency)):
    offices = await list_conservatorie()
    return _reference_response([{"conservatoria": office.name.upper(), "id": _office_id(office)} for office in offices])


@api_v1_router.get("/territorio/conservatorie/{conservatoria_or_id}", tags=["Territory"])
async def _conservatoria_detail(
    conservatoria_or_id: str,
    comune: str | None = None,
    _: None = Depends(require_api_key_dependency),
):
    office = await get_conservatoria(conservatoria_or_id)
    if office is None:
        raise HTTPException(status_code=404, detail="Conservatoria non trovata")

    municipalities = await list_conservatoria_municipalities(office.id, municipality=comune)
    if comune and not municipalities:
        raise HTTPException(status_code=404, detail="Comune non associato alla Conservatoria")

    if comune:
        municipality = municipalities[0]
        terreni = await get_conservatoria_sections(office.id, municipality["municipality_code"], "T")
        fabbricati = await get_conservatoria_sections(office.id, municipality["municipality_code"], "F")
        data = {
            "conservatoria": office.name.upper(),
            "comune": municipality["comune"],
            "codice_catastale": municipality["codice_catastale"],
            "catasto": {
                "terreni": {"sezioni": terreni or None},
                "fabbricati": {"sezioni": fabbricati or None},
            },
        }
        return _reference_response(data)

    data = [
        {
            "conservatoria": office.name.upper(),
            "comuni": [
                {"comune": row["comune"], "codice_catastale": row["codice_catastale"]} for row in municipalities
            ],
        }
    ]
    return _reference_response(data)


@api_v1_router.get("/territorio/{provincia_or_nome_provincia_or_id}", tags=["Territory"])
async def _territory_province_detail(
    provincia_or_nome_provincia_or_id: str,
    tipo_catasto: str = "F",
    _: None = Depends(require_api_key_dependency),
):
    province = await _resolve_territory_province(provincia_or_nome_provincia_or_id)
    municipalities = await list_municipalities(province.code, cadastre_type=_validate_cadastre_type(tipo_catasto))
    return _reference_response(_province_payload(province, municipalities))


@api_v1_router.get("/territorio/{provincia_or_nome_provincia_or_id}/{comune}", tags=["Territory"])
async def _territory_municipality_detail(
    provincia_or_nome_provincia_or_id: str,
    comune: str,
    tipo_catasto: str = "F",
    _: None = Depends(require_api_key_dependency),
):
    province = await _resolve_territory_province(provincia_or_nome_provincia_or_id)
    municipalities = await list_municipalities(
        province.code,
        cadastre_type=_validate_cadastre_type(tipo_catasto),
        municipality=comune,
    )
    if not municipalities:
        raise HTTPException(status_code=404, detail="Comune non trovato nella provincia indicata")
    return _reference_response(_province_payload(province, municipalities))


@api_v1_router.get("/courts", tags=["Territory"])
async def _list_courts(_: None = Depends(require_api_key_dependency)):
    return _reference_response([_court_payload(court) for court in await list_courts()])


@api_v1_router.get("/courts/{court_id}", tags=["Territory"])
async def _court_detail(court_id: str, _: None = Depends(require_api_key_dependency)):
    court = await get_court(court_id)
    if court is None:
        raise HTTPException(status_code=404, detail="Ufficio giudiziario non trovato")
    data = _court_payload(court)
    data["comuni"] = await list_court_municipalities(court.id)
    return _reference_response(data)


@api_v1_router.post("/visura")
async def _richiedi_visura(
    request: VisuraInput,
    force: bool = False,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await richiedi_visura(request, service, force=force)


@api_v1_router.post("/visura/intestati")
async def _richiedi_intestati_immobile(
    request: VisuraIntestatiInput,
    force: bool = False,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await richiedi_intestati_immobile(request, service, force=force)


@api_v1_router.post("/visura/soggetto")
async def _richiedi_visura_soggetto(
    request: VisuraSoggettoInput,
    force: bool = False,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await richiedi_visura_soggetto(request, service, force=force)


@api_v1_router.post("/visura/persona-giuridica")
async def _richiedi_visura_persona_giuridica(
    request: VisuraPersonaGiuridicaInput,
    force: bool = False,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await richiedi_visura_persona_giuridica(request, service, force=force)


@api_v1_router.post("/visura/elenco-immobili")
async def _richiedi_elenco_immobili(
    request: ElencoImmobiliInput,
    force: bool = False,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await richiedi_elenco_immobili(request, service, force=force)


@api_v1_router.post("/visura/download-documents")
async def _download_documents(
    since: str = "",
    skip_known: bool = False,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await download_documents(service, since=since, skip_known=skip_known)


@api_v1_router.post("/visura/ispezione-ipotecaria")
async def _richiedi_ispezione_ipotecaria(
    request: IspezioneIpotecariaInput,
    force: bool = False,
    reuse_cached: bool = False,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await richiedi_ispezione_ipotecaria(request, service, force=force, reuse_cached=reuse_cached)


@api_v1_router.post("/mortgage-searches", status_code=202)
async def _start_mortgage_search(
    request: IspezioneIpotecariaInput,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    """Start the free preview stage of a guarded persona-fisica mortgage search."""
    if request.search_type != "persona_fisica" or not request.fiscal_code:
        raise HTTPException(
            status_code=422, detail="The guarded flow requires tipo_ricerca=persona_fisica and codice_fiscale"
        )
    from .mortgage_flow import MortgageFlowError

    request_id = f"mortgage_flow_{uuid4().hex}"
    portal_request = IspezioneIpotecariaRequest(
        request_id=request_id,
        search_type="persona_fisica",
        province=request.province,
        cadastre_type=request.cadastre_type or "T",
        fiscal_code=request.fiscal_code.upper(),
        auto_confirm=False,
    )
    try:
        flow = await service.add_mortgage_flow_request(portal_request, started_by="service-api")
    except (MortgageFlowError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "flow_id": flow["id"],
        "request_id": request_id,
        "status": flow["state"],
        "current_step": flow["current_step"],
        "queue_position": flow["queue_position"],
        "message": "Free preview queued; no paid step is confirmed by this operation.",
    }


@api_v1_router.get("/mortgage-searches/{flow_id}")
async def _mortgage_search_status(
    flow_id: int,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    from .mortgage_flow import MortgageFlowError, flow_status

    try:
        result = await flow_status(flow_id)
    except MortgageFlowError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if result.get("request_ref"):
        response = await service.get_response(result["request_ref"])
        if response is not None:
            result["preview"] = {
                "success": response.success,
                "data": response.data,
                "error": response.error,
                "timestamp": response.timestamp.isoformat() if response.timestamp else None,
            }
    return result


@api_v1_router.post("/mortgage-searches/{flow_id}/quote")
async def _mortgage_search_quote(
    flow_id: int,
    body: dict,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    from decimal import Decimal, InvalidOperation

    from .mortgage_flow import MortgageFlowError, flow_status, issue_confirmation_token

    try:
        flow = await flow_status(flow_id)
    except MortgageFlowError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    step = str(body.get("step") or "").strip()
    if step == "accept":
        response = await service.get_response(flow.get("request_ref") or "")
        data = response.data if response and isinstance(response.data, dict) else {}
        cost = data.get("cost") if isinstance(data.get("cost"), dict) else {}
        try:
            amount = Decimal(str(cost.get("value"))).quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail="preview_amount_unavailable") from exc
        if not response or not response.success or data.get("confirmed") is not False or amount < 0:
            raise HTTPException(status_code=409, detail="paid_accept_quote_requires_current_unaccepted_preview")
        quote = {
            "step": "accept",
            "amount": str(amount),
            "currency": "EUR",
            "source": "cost_page",
            "display": str(cost.get("text") or ""),
        }
    elif step == "richieste_save":
        if flow.get("search_id") is None or flow.get("state") not in {"accepted", "running"}:
            raise HTTPException(status_code=409, detail="accepted_search_required")
        if flow.get("current_step") not in {"formalita", "richieste_list"}:
            raise HTTPException(status_code=409, detail="flow_not_at_richieste_step")
        portal_request_id = str(body.get("portal_request_id") or "").strip()
        if not portal_request_id or len(portal_request_id) > 64:
            raise HTTPException(status_code=422, detail="richieste_save_quote_requires_portal_request_id")
        if not service.auth_ready:
            raise HTTPException(status_code=503, detail="SISTER browser session unavailable for Richieste quote")
        observed = await service.browser_manager.inspect_mortgage_request_row(portal_request_id)
        portal_row = observed.get("row")
        if not isinstance(portal_row, dict) or observed.get("ambiguous"):
            raise HTTPException(status_code=409, detail="richieste_request_row_not_found_or_ambiguous")
        from .ade_tariff import quote_richieste_save

        try:
            quote = await quote_richieste_save(flow["search_id"], portal_request_id, portal_row)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not observed.get("page_restored") and flow.get("current_step") == "formalita":
            from .mortgage_flow import update_flow_state

            await update_flow_state(
                flow_id,
                state="running",
                current_step="richieste_list",
                state_payload={**(flow.get("state_payload") or {}), "last_richieste_quote_page_restored": False},
            )
        try:
            token = issue_confirmation_token(flow_id, step, quote)
        except (MortgageFlowError, RuntimeError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {
            "flow_id": flow_id,
            "quote": quote,
            "executor_available": True,
            "confirmable": True,
            **token,
        }
    elif step in {"notes", "title"}:
        if flow.get("search_id") is None:
            raise HTTPException(status_code=409, detail="accepted_search_required")
        if flow.get("state") not in {"accepted", "running"} or flow.get("current_step") != "formalita":
            raise HTTPException(status_code=409, detail="flow_not_at_formalita_step")
        from .ade_tariff import get_formality_portal_items, quote_note_request, quote_title_request

        fmt = str(body.get("format") or "PDF").upper()
        if step == "notes":
            ordinals = body.get("ordinals")
            if (
                not isinstance(ordinals, list)
                or not ordinals
                or len(ordinals) > 100
                or any(type(value) is not int or value <= 0 for value in ordinals)
            ):
                raise HTTPException(status_code=422, detail="notes_quote_requires_1_to_100_positive_integer_ordinals")
            paid_quote = await quote_note_request(flow["search_id"], ordinals, fmt)
        else:
            ordinal = body.get("ordinal")
            if type(ordinal) is not int or ordinal <= 0:
                raise HTTPException(status_code=422, detail="title_quote_requires_a_positive_integer_ordinal")
            paid_quote = await quote_title_request(flow["search_id"], ordinal, fmt)
        public_quote = paid_quote.public_dict()
        payable_ordinals = [ordinal for line in paid_quote.lines for ordinal in line.ordinals]
        portal_items = await get_formality_portal_items(flow["search_id"], payable_ordinals)
        if payable_ordinals and len(portal_items) != len(payable_ordinals):
            public_quote["blocked"] = [
                *public_quote["blocked"],
                {"reason": "portal_selection_value_missing", "ordinals": payable_ordinals},
            ]
        public_quote["portal_items"] = portal_items
        public_quote["amount"] = public_quote.get("new_cost")
        quote = {"step": step, **public_quote}
        token = None
        if (
            payable_ordinals
            and len(portal_items) == len(payable_ordinals)
            and not paid_quote.blocked
            and paid_quote.new_cost is not None
            and paid_quote.new_cost > 0
        ):
            try:
                token = issue_confirmation_token(flow_id, step, quote)
            except (MortgageFlowError, RuntimeError) as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {
            "flow_id": flow_id,
            "quote": quote,
            "executor_available": True,
            "confirmable": token is not None,
            **(token or {"token": None}),
        }
    else:
        raise HTTPException(status_code=422, detail="unsupported_paid_step")
    try:
        token = issue_confirmation_token(flow_id, step, quote)
    except (MortgageFlowError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"flow_id": flow_id, "quote": quote, **token}


async def _workflow_backend_request(method: str, path: str, **kwargs):
    """Forward workflow lifecycle calls to OpenData, the owner of persisted runs."""
    import httpx

    base_url = os.getenv("OPENDATA_API_URL", "http://localhost:8024").rstrip("/")
    headers = {}
    if api_key := os.getenv("OPENDATA_API_KEY"):
        headers["X-API-Key"] = api_key
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(4.0, connect=1.0)) as client:
            response = await client.request(method, f"{base_url}{path}", headers=headers, **kwargs)
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail=f"Workflow service unavailable: {exc}") from exc
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail", response.text)
        except Exception:
            detail = response.text
        raise HTTPException(status_code=response.status_code, detail=detail)
    if not response.content:
        return {}
    return response.json()


async def _run_workflow_backend(payload: dict):
    return await _workflow_backend_request("POST", "/catasto/workflow/run", json=payload)


@api_v1_router.post("/catasto/workflow/run")
async def _workflow_run(
    body: dict,
    resume: bool = False,
    workflow_id: Optional[str] = None,
    _: None = Depends(require_api_key_dependency),
):
    if resume:
        if not workflow_id:
            raise HTTPException(status_code=422, detail="workflow_id is required to resume a run")
        return await _workflow_backend_request(
            "POST",
            "/catasto/workflow/run",
            params={"resume": "true", "workflow_id": workflow_id},
            json=body,
        )
    return await _run_workflow_backend(body)


@api_v1_router.get("/catasto/workflow/runs/{workflow_id}")
async def _workflow_status(workflow_id: str, _: None = Depends(require_api_key_dependency)):
    return await _workflow_backend_request("GET", f"/catasto/workflow/runs/{workflow_id}")


@api_v1_router.post("/catasto/workflow/runs/{workflow_id}/cancel")
async def _workflow_cancel(workflow_id: str, _: None = Depends(require_api_key_dependency)):
    return await _workflow_backend_request("POST", f"/catasto/workflow/runs/{workflow_id}/cancel")


@api_v1_router.post("/visura/workflow")
async def _execute_workflow(body: dict, _: None = Depends(require_api_key_dependency)):
    """Compatibility route for existing SISTER workflow clients."""
    return await _run_workflow_backend(body)


@api_v1_router.post("/visura/{search_type}")
async def _richiedi_generic(
    request: Request,
    search_type: str,
    provincia: str,
    force: bool = False,
    comune: Optional[str] = None,
    tipo_catasto: Optional[str] = None,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    """Single-step query by search type (indirizzo, partita, nota, mappa, ...).

    Every other query parameter is an input of the SISTER form: the accepted ones are listed per query in
    ``sister.query_forms`` (the same spec that generates ``sister query <command>`` and ``/forms``).
    """
    from .query_forms import QUERY_FORMS

    known_types = {q.search_type for q in QUERY_FORMS.values() if q.method == "generic_search"}
    name = search_type.replace("_", "-")
    name = {"ispezioni-cart": "ispezioni-cartacee"}.get(name, name)  # the CLI/older clients say ispezioni_cart
    if name not in known_types:
        raise HTTPException(status_code=404, detail=f"Search type '{search_type}' not found")

    params = {
        key: value
        for key, value in request.query_params.items()
        if key not in {"provincia", "force", "reuse_previous", "comune", "tipo_catasto"} and value != ""
    }
    internal = {"ispezioni-cartacee": "ispezioni_cart"}.get(name, name.replace("-", "_"))
    # a subject search covers Fabbricati and Terreni ("E"); it used to fall back to "T" and listed only the Terreni
    tipo_catasto = (tipo_catasto or ("E" if internal in {"soggetto_immobili", "soggetto_documento"} else "T")).upper()
    return await richiedi_generic_sister(
        search_type=internal,
        provincia=provincia,
        service=service,
        comune=comune,
        tipo_catasto=tipo_catasto,
        params=params,
        force=force,
    )


async def _health_is_privileged(request: Request, x_api_key: Optional[str]) -> bool:
    """Detail (queue sizes, DB totals, auth mode) only for the API key or a signed-in admin; probes get the status."""
    configured = os.getenv("API_KEY") or ""
    if configured and x_api_key and secrets.compare_digest(x_api_key, configured):
        return True
    try:
        from .web import _is_admin, _optional_user

        user = await _optional_user(request)
        return bool(user) and _is_admin(user)
    except Exception:  # noqa: BLE001 - a broken auth backend must not take the probe down
        return False


def _process_resource_usage() -> dict[str, int | None]:
    """Return best-effort process and container resource counters for privileged health checks."""
    usage: dict[str, int | None] = {
        "process_rss_bytes": None,
        "process_peak_rss_bytes": None,
        "process_user_cpu_microseconds": None,
        "process_system_cpu_microseconds": None,
        "container_used_bytes": None,
        "container_limit_bytes": None,
        "container_oom_events": None,
        "container_oom_kill_events": None,
        "container_memory_fail_count": None,
    }
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                usage["process_rss_bytes"] = int(line.split()[1]) * 1024
                break
    except (OSError, ValueError, IndexError):
        pass
    try:
        import resource

        # Linux reports ru_maxrss in KiB; the service runs on Linux in production.
        stats = resource.getrusage(resource.RUSAGE_SELF)
        usage["process_peak_rss_bytes"] = int(stats.ru_maxrss) * 1024
        usage["process_user_cpu_microseconds"] = int(stats.ru_utime * 1_000_000)
        usage["process_system_cpu_microseconds"] = int(stats.ru_stime * 1_000_000)
    except (ImportError, OSError, ValueError):
        pass

    for key, candidates in {
        "container_used_bytes": ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
        "container_limit_bytes": ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"),
    }.items():
        for path in candidates:
            try:
                value = Path(path).read_text().strip()
                if value != "max":
                    usage[key] = int(value)
                    break
            except (OSError, ValueError):
                continue
    # cgroup v2 reports OOM activity separately from the memory limit; cgroup v1 exposes failcnt.
    try:
        events = {}
        for line in Path("/sys/fs/cgroup/memory.events").read_text().splitlines():
            name, value = line.split(maxsplit=1)
            events[name] = int(value)
        usage["container_oom_events"] = events.get("oom")
        usage["container_oom_kill_events"] = events.get("oom_kill")
    except (OSError, ValueError):
        for path in ("/sys/fs/cgroup/memory/memory.failcnt", "/sys/fs/cgroup/memory.failcnt"):
            try:
                usage["container_memory_fail_count"] = int(Path(path).read_text().strip())
                break
            except (OSError, ValueError):
                continue
    return usage


@app.api_route("/health/live", methods=["GET", "HEAD"], include_in_schema=False)
async def _health_liveness():
    """Minimal process liveness used by Cloud Run while optional browser services are absent."""
    return JSONResponse({"status": "ok"})


@app.api_route("/health", methods=["GET", "HEAD"])
async def _health_check(request: Request, x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")):
    """Sanitized readiness for public callers; component and resource details require an API key or admin session."""
    privileged = await _health_is_privileged(request, x_api_key)
    if visura_service is not None:
        response = await health_check(visura_service)
        payload = json.loads(response.body)
        if not privileged:
            healthy = response.status_code == 200 and payload.get("status") == "ok"
            return JSONResponse({"status": "ok" if healthy else "unavailable"}, status_code=200 if healthy else 503)
        payload["resource_usage"] = _process_resource_usage()
        return JSONResponse(
            payload,
            status_code=response.status_code,
            headers={
                key: value
                for key, value in response.headers.items()
                if key.lower() not in {"content-length", "content-type"}
            },
        )
    # Web-only deployment (Cloud Run): no SISTER browser service by design. Ready means the web app can reach its
    # database; a permanent 503 here made every uptime check report the service as down.
    try:
        db_stats = await count_responses()
    except Exception as exc:  # noqa: BLE001 - readiness must answer, not raise
        logger.warning("Health check: database unavailable: %s", type(exc).__name__)
        db_stats = None
    status_code = 200 if db_stats is not None else 503
    if not privileged:
        return JSONResponse({"status": "ok" if db_stats is not None else "unavailable"}, status_code=status_code)
    return JSONResponse(
        {
            "status": "web_only" if db_stats is not None else "unavailable",
            "auth": {"state": "unavailable", "message": "Browser service not initialized"},
            "auth_ready": False,
            "authenticated": False,
            "queue_size": 0,
            "pending_requests": 0,
            "database": db_stats,
            "resource_usage": _process_resource_usage(),
        },
        status_code=status_code,
    )


@api_v1_router.get("/visura/history")
async def _visura_history(
    provincia: Optional[str] = None,
    comune: Optional[str] = None,
    foglio: Optional[str] = None,
    particella: Optional[str] = None,
    tipo_catasto: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    status: Optional[str] = None,
    _: None = Depends(require_api_key_dependency),
):
    return await visura_history(provincia, comune, foglio, particella, tipo_catasto, limit, offset, status)


LONG_POLL_MAX_SECONDS = 30.0


@api_v1_router.get("/visura/{request_id}")
async def _ottieni_visura(
    request_id: str,
    wait: float = 0,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    """``?wait=N`` (at most 30): hold the call until a queued request has its answer, instead of answering "processing"."""
    if wait > 0:
        await service.wait_for_response(request_id, min(wait, LONG_POLL_MAX_SECONDS))
    return await ottieni_visura(request_id, service)


@api_v1_router.post("/visura/queue/clear")
async def _clear_queue(
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    """Drain all pending requests from the queue without stopping the worker."""
    drained = 0
    while not service.request_queue.empty():
        try:
            service.request_queue.get_nowait()
            service.request_queue.task_done()
            drained += 1
        except Exception:
            break
    service.pending_request_ids.clear()
    logger.info("Queue cleared: %d requests drained", drained)
    return {"drained": drained, "queue_size": service.request_queue.qsize()}


@api_v1_router.post("/shutdown")
async def _graceful_shutdown_endpoint(
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_shutdown_api_key),
):
    return await graceful_shutdown_endpoint(service)


@api_v1_router.post("/sezioni/extract")
async def _extract_sezioni(
    request: SezioniExtractionRequest,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await extract_sezioni(request, service)


@api_v1_router.get("/sezioni/extract")
async def _list_section_extractions(
    limit: int = 50,
    _: None = Depends(require_api_key_dependency),
):
    return await list_section_extractions(limit)


@api_v1_router.get("/sezioni/extract/{job_id}")
async def _get_section_extraction(
    job_id: str,
    _: None = Depends(require_api_key_dependency),
):
    return await get_section_extraction(job_id)


@api_v1_router.post("/sezioni/extract/{job_id}/cancel")
async def _cancel_section_extraction(
    job_id: str,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await cancel_section_extraction(job_id, service)


@api_v1_router.post("/sezioni/extract/{job_id}/resume")
async def _resume_section_extraction(
    job_id: str,
    service: VisuraService = Depends(get_visura_service),
    _: None = Depends(require_api_key_dependency),
):
    return await resume_section_extraction(job_id, service)


app.include_router(api_v1_router)
