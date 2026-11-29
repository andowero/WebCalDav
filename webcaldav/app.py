import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.middleware.base import RequestResponseEndpoint

from .config import settings
from .db import create_tables, get_session_factory, init_engine
from .deps import (
    get_login_rate_limiter,
    get_session_store,
    init_login_rate_limiter,
    init_session_store,
)
from .header_auth import client_ip, resolve_idle_timeout_for_user, try_header_auth
from .i18n import load_catalog, resolve_language
from .metrics import active_sessions, http_requests_total
from .models import User, UserSettings
from .routers import (
    api_tokens,
    auth,
    caldav_accounts,
    calendar_data,
    calendars,
    events,
    holidays,
    journals,
    ops,
    shares,
    tasks,
)
from .routers import (
    settings as settings_router,
)

_PKG = Path(__file__).parent


def _static_version() -> str:
    """Hash of static assets, used to cache-bust /static includes on rebuild."""
    import hashlib

    h = hashlib.sha256()
    static_dir = _PKG / "static"
    paths = [static_dir / "app.js", static_dir / "app.css", static_dir / "sw.js"]
    paths += sorted((static_dir / "vendor").glob("*.js"))
    for p in paths:
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:12]


STATIC_VERSION = _static_version()

structlog.configure(
    wrapper_class=structlog.make_filtering_bound_logger(
        getattr(logging, settings.log_level.upper(), logging.INFO)
    ),
    processors=[
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
)

logger = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if settings.header_authentication and not settings.header_auth_secret:
        raise RuntimeError(
            "HEADER_AUTHENTICATION is enabled but HEADER_AUTH_SECRET is not set"
        )
    init_engine(settings.database_url)
    init_session_store(settings.session_idle_timeout)
    init_login_rate_limiter(
        settings.login_rate_limit_attempts,
        settings.login_rate_limit_window_seconds,
    )
    await create_tables()
    if settings.mcp_server_enabled:
        # The MCP app is mounted as a sub-app, so its lifespan is not run by the
        # parent; start the Streamable-HTTP session manager here instead.
        from .mcp_server import mcp

        async with mcp.session_manager.run():
            yield
    else:
        yield


app = FastAPI(title="WebCalDav", lifespan=lifespan)

templates = Jinja2Templates(directory=str(_PKG / "templates"))
app.mount("/static", StaticFiles(directory=str(_PKG / "static")), name="static")

app.include_router(auth.router)
app.include_router(caldav_accounts.router)
app.include_router(calendars.router)
app.include_router(events.router)
app.include_router(tasks.router)
app.include_router(journals.router)
app.include_router(calendar_data.router)
app.include_router(settings_router.router)
app.include_router(holidays.router)
app.include_router(api_tokens.router)
app.include_router(shares.router)
app.include_router(ops.router)


_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@app.middleware("http")
async def csrf_header_check(request: Request, call_next: RequestResponseEndpoint) -> Response:
    # CSRF defense-in-depth on top of SameSite=Lax: cross-site HTML forms
    # cannot set custom headers, so requiring one blocks forged requests. The
    # MCP endpoint uses bearer-token auth (no ambient cookie), so it is not
    # subject to CSRF and its clients don't send the header — exempt it.
    if (
        request.method in _MUTATING_METHODS
        and not request.url.path.startswith("/mcp")
        and request.headers.get("x-requested-with") != "fetch"
    ):
        return JSONResponse({"detail": "Missing CSRF header"}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def metrics_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
    response = await call_next(request)
    route = request.url.path
    http_requests_total.labels(route=route, method=request.method, status=str(response.status_code)).inc()
    return response


@app.get("/", response_class=HTMLResponse)
async def root(request: Request) -> HTMLResponse:
    session_id = request.cookies.get("session_id")
    new_session_id: str | None = None
    state = "anonymous"
    user_email = None
    user_settings_tz = "UTC"
    user_settings_fdow = 1
    user_settings_timefmt = "24h"
    user_settings_datefmt = "YYYY-MM-DD"
    user_settings_default_view = "dayGridMonth"
    user_settings_auto_logout_enabled = True
    user_settings_auto_logout_timeout = 3600
    user_settings_notifications_enabled = False
    user_settings_completed_task_display = "hidden"
    user_settings_undated_task_display = "agenda"
    user_settings_theme = "system"
    user_settings_language = "autodetect"
    user_settings_double_click_to_create_events = False
    user_settings_holidays_enabled = False
    user_settings_holidays_country = "none"

    entry = None
    if session_id:
        try:
            entry = get_session_store().get(session_id)
        except Exception:
            logger.warning("root_session_lookup_failed", exc_info=True)
            entry = None

    # No cookie at all, *or* a cookie whose session is gone (idle-timeout expiry,
    # process restart — sessions are in-memory): either way, give header auth a
    # chance before falling back to the anonymous login form.
    if entry is None:
        try:
            # Same throttle as /auth/login and /auth/header-login: a header-auth
            # attempt still costs a full argon2id derivation.
            ip = client_ip(request)
            limiter = get_login_rate_limiter()
            if limiter.check(ip) is None:
                limiter.record(ip)
                async with get_session_factory()() as db:
                    result = await try_header_auth(request, db)
                    if result.user is not None and result.dek is not None:
                        limiter.reset(ip)
                        idle_timeout = await resolve_idle_timeout_for_user(result.user.id, db)
                        store = get_session_store()
                        new_session_id = store.create(
                            result.user.id,
                            result.dek,
                            restricted=False,
                            idle_timeout=idle_timeout,
                        )
                        session_id = new_session_id
                        entry = store.get(new_session_id)
                        active_sessions.set(store.active_count)
                        logger.info(
                            "header_root_login",
                            user_id=result.user.id,
                            created_user=result.created_user,
                        )
                    elif result.reason == "incompatible_user":
                        logger.warning(
                            "header_root_login_incompatible_user",
                            user_id=result.user.id if result.user else None,
                            principal=result.principal,
                        )
        except Exception:
            logger.warning("header_root_login_failed", exc_info=True)

    if entry is not None:
        try:
            state = "restricted" if entry.restricted else "authenticated"
            async with get_session_factory()() as db:
                user = (
                    await db.execute(select(User).where(User.id == entry.user_id))
                ).scalar_one_or_none()
                if user:
                    user_email = user.email
                s = (
                    await db.execute(
                        select(UserSettings).where(UserSettings.user_id == entry.user_id)
                    )
                ).scalar_one_or_none()
                if s:
                    user_settings_tz = s.timezone
                    user_settings_fdow = s.first_day_of_week
                    user_settings_timefmt = s.time_format
                    user_settings_datefmt = s.date_format
                    user_settings_default_view = s.default_view
                    user_settings_auto_logout_enabled = s.auto_logout_enabled
                    user_settings_auto_logout_timeout = s.auto_logout_timeout_seconds
                    user_settings_notifications_enabled = s.notifications_enabled
                    user_settings_completed_task_display = s.completed_task_display
                    user_settings_undated_task_display = s.undated_task_display
                    user_settings_theme = s.theme
                    user_settings_language = s.language
                    user_settings_double_click_to_create_events = (
                        s.double_click_to_create_events
                    )
                    user_settings_holidays_enabled = s.holidays_enabled
                    user_settings_holidays_country = s.holidays_country
        except Exception:
            logger.warning("root_session_lookup_failed", exc_info=True)

    lang = resolve_language(
        user_settings_language, request.headers.get("accept-language")
    )
    catalog = load_catalog(lang)

    response = templates.TemplateResponse(
        request,
        "index.html",
        context={
            "state": state,
            "user_email": user_email,
            "tz": user_settings_tz,
            "fdow": user_settings_fdow,
            "timefmt": user_settings_timefmt,
            "datefmt": user_settings_datefmt,
            "default_view": user_settings_default_view,
            "auto_logout_enabled": user_settings_auto_logout_enabled,
            "auto_logout_timeout": user_settings_auto_logout_timeout,
            "notifications_enabled": user_settings_notifications_enabled,
            "completed_task_display": user_settings_completed_task_display,
            "undated_task_display": user_settings_undated_task_display,
            "theme": user_settings_theme,
            "language": user_settings_language,
            "double_click_to_create_events": user_settings_double_click_to_create_events,
            "holidays_enabled": user_settings_holidays_enabled,
            "holidays_country": user_settings_holidays_country,
            "mcp_enabled": settings.mcp_server_enabled,
            "sharing_enabled": settings.sharing_enabled,
            "lang": lang,
            "i18n": catalog,
            "notification_horizon_days": settings.notification_horizon_days,
            "notification_lookback_days": settings.notification_lookback_days,
            "static_v": STATIC_VERSION,
        },
    )
    if new_session_id:
        response.set_cookie(
            "session_id",
            new_session_id,
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )
    return response


@app.get("/s/{share_id}", response_class=HTMLResponse)
async def share_page(request: Request, share_id: int) -> HTMLResponse:
    """Serve the share-view page. It reuses the main app (index.html + app.js) in
    "share mode" so the editing/viewing modal, markdown rendering, type symbols,
    recurrence editor, i18n and date/time formatting are identical to the normal
    calendar. The secret stays in the URL fragment (never reaches this route);
    app.js reads it and POSTs to /shares/resolve.

    The sharer's display settings (timezone, first day, formats, theme, language)
    are looked up by share id — without the secret — so the view renders exactly
    as the sharer sees it. These are low-sensitivity UI prefs, not the credentials
    the secret protects."""
    from .models import Share

    tz = "UTC"
    fdow = 1
    timefmt = "24h"
    datefmt = "YYYY-MM-DD"
    completed_task_display = "hidden"
    undated_task_display = "agenda"
    theme = "system"
    language = "autodetect"
    holidays_enabled = False
    holidays_country = "none"
    try:
        async with get_session_factory()() as db:
            share = (
                await db.execute(select(Share).where(Share.id == share_id))
            ).scalar_one_or_none()
            if share is not None:
                s = (
                    await db.execute(
                        select(UserSettings).where(UserSettings.user_id == share.user_id)
                    )
                ).scalar_one_or_none()
                if s:
                    tz = s.timezone
                    fdow = s.first_day_of_week
                    timefmt = s.time_format
                    datefmt = s.date_format
                    completed_task_display = s.completed_task_display
                    undated_task_display = s.undated_task_display
                    theme = s.theme
                    language = s.language
                    holidays_enabled = s.holidays_enabled
                    holidays_country = s.holidays_country
    except Exception:
        logger.warning("share_page_settings_lookup_failed", exc_info=True)

    lang = resolve_language(language, request.headers.get("accept-language"))
    catalog = load_catalog(lang)
    return templates.TemplateResponse(
        request,
        "index.html",
        context={
            "state": "share",
            "user_email": None,
            "tz": tz,
            "fdow": fdow,
            "timefmt": timefmt,
            "datefmt": datefmt,
            "default_view": "dayGridMonth",
            "auto_logout_enabled": False,
            "auto_logout_timeout": 3600,
            "notifications_enabled": False,
            "completed_task_display": completed_task_display,
            "undated_task_display": undated_task_display,
            "theme": theme,
            "language": language,
            "double_click_to_create_events": False,
            "holidays_enabled": holidays_enabled,
            "holidays_country": holidays_country,
            "mcp_enabled": False,
            "sharing_enabled": settings.sharing_enabled,
            "lang": lang,
            "i18n": catalog,
            "notification_horizon_days": settings.notification_horizon_days,
            "notification_lookback_days": settings.notification_lookback_days,
            "static_v": STATIC_VERSION,
            "share_id": share_id,
        },
    )


if settings.mcp_server_enabled:
    from starlette.routing import Mount

    from .mcp_server import build_mcp_app

    # Mounted at the root (not "/mcp") so the inner app's own "/mcp" route is
    # reached with the path unstripped — avoids the trailing-slash 307 redirect
    # that "/mcp" -> "/mcp/" would otherwise cause. Appended LAST (after every
    # router, the /static mount, and the "/" route are registered) so it is a
    # pure fallback: real routes match first, only /mcp falls through to it.
    app.router.routes.append(Mount("/", app=build_mcp_app()))
