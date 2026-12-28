"""CloakBrowser Manager — FastAPI application.

Serves the React dashboard (static files) and provides a REST API
for browser profile management with live VNC viewing.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import subprocess
import shutil
import time
import sqlite3
import uuid
from datetime import datetime
from contextlib import AsyncExitStack, asynccontextmanager
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
import starlette.requests
from starlette.background import BackgroundTask
from starlette.types import ASGIApp, Receive, Scope, Send

from . import agent_api, agent_auth, agent_lease, vault_api
from . import auto_backup
from . import client_logs
from . import backup as backups
from . import database as db
from . import device_templates
from .fingerprint_options import RECOMMENDED_NEW_PROFILE_OPTIONS, parse_fingerprint_options
from .host_display import primary_screen_size
from .page_control import PageController
from .cookie_formats import (
    CookieFormatError,
    extension_cookies_to_profile,
    merge_cookies,
    normalize_cookie_text,
    parse_cookie_text,
    to_cookie_editor_json,
    to_netscape,
)
from . import proxy_rotation
from . import automation_window
from . import evolution
from . import kernel
from . import google_isolation
from . import linkability
from . import secrets_crypto
from .browser_manager import BrowserLaunchError, BrowserManager, CookiePullError, _normalize_proxy, _validate_proxy
from .cloak_runtime import (
    get_effective_chromium_version,
    read_profile_last_version,
    resolve_cached_kernel_binary,
)
from . import desktop_app, profile_reset, seed_device, self_update, site_checks
from . import behavior_traces, llm_client, mailbox, sentence_profile, warmup, warmup_script
from .behavior_traces import BehaviorRecorder
from .site_check_job import SiteCheckJob, describe_environment
from .desktop_app import app_version as desktop_app_version
from .update_job import UpdateEnv, UpdateJob, platform_name
from .fingerprint_report import DEFAULT_NETWORK_PROBE_URL, DIAGNOSTIC_SCRIPT
from .proxy_bridge import HttpProxyBridge
from .proxy_geo import fetch_proxy_geo, suggested_locale, suggested_timezone
from .ip_quality import check_ip_quality
from .proxy_probe import probe_proxy
from .request_guard import RequestGuardMiddleware
from .runtime import detect_host_arch, is_rosetta_translated, server_port, webkit_ios_support
from .rfb import _RFB_MSG_SIZE, _build_server_cut_text, _filter_rfb_client_messages, _parse_kasmvnc_clipboard
from .updater import UpdateError, update_from_git
from .xray_runtime import is_xray_link, start_xray_proxy
from .models import (
    RelayNodeCreate, RelayNodeResponse, ProxyRotationSettings, ProxyRotationRequest, ProxyExitCheckRequest,
    ApplyDeviceTemplateRequest,
    AuthAccountUpdate,
    AutoBackupSettingsModel,
    AutoBackupStatusResponse,
    AutomationHoursRequest,
    AutomationHoursResponse,
    AutomationStatusResponse,
    BrowserUpdateResponse,
    BurnRequest,
    BurnResponse,
    ProfileResetRequest,
    ProfileResetResponse,
    CookieMergeRequest,
    CookieMergeResponse,
    CookiePullResponse,
    DeviceTemplateResponse,
    DisposableCreateRequest,
    SentenceCreateRequest,
    SentenceDraftRequest,
    EvolutionLogResponse,
    EvolutionProposalResponse,
    EvolutionStatusResponse,
    KernelCheckResponse,
    KernelLicenseKeyRequest,
    KernelOverviewResponse,
    KernelSettingsModel,
    KernelUpgradeProfilesRequest,
    KernelUpgradeProfilesResponse,
    LicenseSeatStatusResponse,
    LlmSettingsModel,
    MailAddressCreate,
    MailSettingsModel,
    MailWaitRequest,
    ClipboardRequest,
    GroupCreate,
    GroupResponse,
    LaunchRequest,
    LaunchResponse,
    LinkabilityResponse,
    LoginRequest,
    ManagerUpdateResponse,
    McpAuditIn,
    McpAuditResponse,
    McpSettingsModel,
    UiPreferencesModel,
    ClientLogBatch,
    ClientLogResult,
    ProfileCreate,
    ProfileResponse,
    ProfileStatusResponse,
    PreflightResponse,
    ProxyPresetBulkCreate,
    ProxyPresetCreate,
    ProxyPresetResponse,
    ProxyTestRequest,
    ProxyTestResponse,
    ProfileUpdate,
    StatusResponse,
    SwitchProxyRequest,
    SwitchProxyResponse,
    TagResponse,
)

logger = logging.getLogger("cloakbrowser.manager")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("websockets").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)

# Optional authentication. Local installs can run without auth. Hosted installs
# can set ADMIN_USERNAME + ADMIN_PASSWORD for browser login, and/or AUTH_TOKEN
# for API/Bearer-token compatibility.
AUTH_TOKEN: str | None = os.environ.get("AUTH_TOKEN") or None
ADMIN_USERNAME_ENV: str | None = os.environ.get("ADMIN_USERNAME") or None
ADMIN_PASSWORD_ENV: str | None = os.environ.get("ADMIN_PASSWORD") or None

_AUTH_USERNAME_KEY = "auth.username"
_AUTH_PASSWORD_KEY = "auth.password_hash"
_AUTH_COOKIE_NAME = "auth_token"
_AUTH_SESSION_TTL = 30 * 24 * 60 * 60
_PBKDF2_ITERATIONS = 260_000

# Paths that bypass authentication even when AUTH_TOKEN is set
_AUTH_EXEMPT = frozenset({"/api/auth/status", "/api/auth/login", "/api/status"})


def _setting(key: str) -> str | None:
    try:
        return db.get_setting(key)
    except Exception as exc:
        logger.debug("Auth setting read skipped for %s: %s", key, exc)
        return None


def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("ascii"), _PBKDF2_ITERATIONS
    ).hex()
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${salt}${digest}"


def _verify_password(password: str, stored: str | None) -> bool:
    if not password or not stored:
        return False
    try:
        algo, rounds_raw, salt, expected = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        rounds = int(rounds_raw)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode("ascii"), rounds
        ).hex()
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)


def _auth_username() -> str:
    return _setting(_AUTH_USERNAME_KEY) or ADMIN_USERNAME_ENV or "admin"


def _auth_required() -> bool:
    return bool(AUTH_TOKEN or _setting(_AUTH_PASSWORD_KEY))


def _ensure_auth_bootstrap() -> None:
    """Create the first admin account from env vars, without overwriting edits."""
    if _setting(_AUTH_PASSWORD_KEY):
        if not _setting(_AUTH_USERNAME_KEY):
            db.set_setting(_AUTH_USERNAME_KEY, ADMIN_USERNAME_ENV or "admin")
        return

    password = ADMIN_PASSWORD_ENV or AUTH_TOKEN
    if not password:
        return

    db.set_setting(_AUTH_USERNAME_KEY, ADMIN_USERNAME_ENV or "admin")
    db.set_setting(_AUTH_PASSWORD_KEY, _hash_password(password))


def _verify_admin_password(password: str) -> bool:
    if _verify_password(password, _setting(_AUTH_PASSWORD_KEY)):
        return True
    return bool(AUTH_TOKEN and hmac.compare_digest(password or "", AUTH_TOKEN))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _session_secret() -> bytes:
    seed = "\0".join((
        os.environ.get("SESSION_SECRET", ""),
        _setting(_AUTH_PASSWORD_KEY) or "",
        AUTH_TOKEN or "",
    ))
    return hashlib.sha256(seed.encode("utf-8")).digest()


def _make_session_cookie(username: str) -> str:
    payload = _b64url(json.dumps(
        {"u": username, "iat": int(time.time())},
        separators=(",", ":"),
    ).encode("utf-8"))
    sig = _b64url(hmac.new(_session_secret(), payload.encode("ascii"), hashlib.sha256).digest())
    return f"v1.{payload}.{sig}"


def _verify_session_cookie(value: str) -> bool:
    if AUTH_TOKEN and hmac.compare_digest(value, AUTH_TOKEN):
        return True
    try:
        version, payload, sig = value.split(".", 2)
        if version != "v1":
            return False
        expected = _b64url(hmac.new(
            _session_secret(), payload.encode("ascii"), hashlib.sha256
        ).digest())
        if not hmac.compare_digest(sig, expected):
            return False
        data = json.loads(_b64url_decode(payload))
        if not isinstance(data, dict):
            return False
        issued_at = int(data.get("iat", 0))
        if issued_at <= 0 or time.time() - issued_at > _AUTH_SESSION_TTL:
            return False
        return data.get("u") == _auth_username()
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return False


# Random per process, never sent anywhere: lets the Manager's own agent tool
# runner (in-process ASGI client) call its API whatever authentication is on.
AGENT_INTERNAL_TOKEN = secrets.token_urlsafe(32)


def _bearer_token(scope: Scope) -> str:
    for key, val in scope.get("headers", []):
        if key == b"authorization":
            auth_value = val.decode("latin-1")
            if auth_value.startswith("Bearer "):
                return auth_value[7:]
            break
    return ""


def _check_auth(scope: Scope) -> bool:
    """Check if the request has a valid auth token (header or cookie)."""
    if not _auth_required():
        return True

    # Check Authorization: Bearer <token> header
    token = _bearer_token(scope)
    if token:
        if AUTH_TOKEN and hmac.compare_digest(token, AUTH_TOKEN):
            return True
        if hmac.compare_digest(token, AGENT_INTERNAL_TOKEN):
            return True

    # Check signed session cookie, or legacy AUTH_TOKEN cookie
    for key, val in scope.get("headers", []):
        if key == b"cookie":
            cookies = SimpleCookie()
            cookies.load(val.decode())
            if _AUTH_COOKIE_NAME in cookies:
                cookie_val = cookies[_AUTH_COOKIE_NAME].value
                if cookie_val and _verify_session_cookie(cookie_val):
                    return True
            break

    return False


def _is_https(request: Request) -> bool:
    """Check if the original client connection was HTTPS (via reverse proxy header)."""
    proto = request.headers.get("x-forwarded-proto", "")
    return "https" in proto


# Hosts considered "local" — these start-page endpoints are only ever opened by
# a browser that Manager launched on the same machine, so remote/hosted clients
# must never be allowed to read proxy exit IPs or push fake fingerprint reports.
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _require_local(request: Request) -> None:
    """Reject non-local access to locally-opened profile pages.

    Guards /profile/* endpoints that are intentionally unauthenticated (the
    launched browser has no auth cookie) but must not be reachable by remote
    attackers when the Manager is exposed beyond localhost.
    """
    if getattr(request, "client", None) and request.client.host in _LOCAL_HOSTS:
        return
    # Also accept requests already proxied from localhost (common in dev/reverse setups).
    forwarded = request.headers.get("x-forwarded-for", "")
    if any(h.strip() in _LOCAL_HOSTS for h in forwarded.split(",")):
        return
    raise HTTPException(status_code=403, detail="仅允许本地浏览器访问")


async def _check_websocket_origin(websocket: WebSocket) -> bool:
    """Reject cross-origin WebSocket connections (CSWSH protection).

    Browsers always send an Origin header on WebSocket upgrades.
    Non-browser clients (Playwright, curl) typically don't — those are allowed.
    If Origin is present, its host must match the request Host header.
    """
    origin = None
    host = None
    for key, val in websocket.scope.get("headers", []):
        if key == b"origin":
            origin = val.decode("latin-1")
        elif key == b"host":
            host = val.decode("latin-1")

    # No Origin header → non-browser client (Playwright, Puppeteer) → allow
    if not origin:
        return True

    # Parse origin to extract host:port
    try:
        parsed = urlparse(origin)
        origin_host = parsed.hostname or ""
        origin_port = parsed.port
    except ValueError:
        logger.warning("WebSocket origin malformed: %s", origin)
        await websocket.close(code=4403, reason="Origin not allowed")
        return False
    # Build origin netloc (host:port or just host if default port)
    if origin_port and origin_port not in (80, 443):
        origin_netloc = f"{origin_host}:{origin_port}"
    else:
        origin_netloc = origin_host

    if not host:
        return True  # no Host header to compare against

    # Strip default port from Host too (some proxies send "example.com:443")
    host_normalized = host
    if host.endswith(":80") or host.endswith(":443"):
        host_normalized = host.rsplit(":", 1)[0]

    if origin_netloc == host_normalized:
        return True

    logger.warning("WebSocket origin mismatch: origin=%s host=%s", origin, host)
    await websocket.close(code=4403, reason="Origin not allowed")
    return False


class AuthMiddleware:
    """Raw ASGI middleware for optional token auth.

    Uses raw ASGI instead of BaseHTTPMiddleware because the latter
    breaks WebSocket routes (wraps request body, preventing WS upgrade).
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        # Pass through non-HTTP/WS scopes (e.g. lifespan)
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = scope["path"]

        # Skip auth for exempt endpoints and non-API paths (static frontend)
        if path in _AUTH_EXEMPT or not path.startswith("/api/"):
            await self.app(scope, receive, send)
            return

        if not _auth_required():
            await self.app(scope, receive, send)
            return

        if _check_auth(scope):
            await self.app(scope, receive, send)
            return

        # A scoped agent token: allowed on the agent API (and CDP for the cdp
        # scope) only; the scope rides along so the tools can cap their mode.
        record = agent_token_store.verify(_bearer_token(scope))
        if record is not None:
            method = "WS" if scope["type"] == "websocket" else scope.get("method", "GET")
            if agent_auth.path_allowed(record["scope"], method, path):
                scope["state"] = {
                    **(scope.get("state") or {}),
                    "agent_scope": record["scope"],
                    "agent_name": record["name"],
                }
                await self.app(scope, receive, send)
                return
            if scope["type"] == "websocket":
                await receive()
                await send({"type": "websocket.close", "code": 4403, "reason": "Token scope"})
            else:
                response = JSONResponse(
                    {"detail": "这个 agent token 不能访问该接口（只开放 /api/agent/*，cdp 档另开 CDP）。"},
                    status_code=403,
                )
                await response(scope, receive, send)
            return

        # Reject — unauthenticated
        if scope["type"] == "websocket":
            # ASGI requires receiving websocket.connect before sending close
            await receive()
            await send({"type": "websocket.close", "code": 4401, "reason": "Unauthorized"})
        else:
            response = JSONResponse({"detail": "Unauthorized"}, status_code=401)
            await response(scope, receive, send)


# Singleton browser manager
browser_mgr = BrowserManager()

# Agent surface: control leases, page control, scoped tokens (see agent_api.py).
agent_leases = agent_lease.LeaseRegistry()
agent_pages = PageController(files_dir=db.DATA_DIR / "agent-files")
agent_cdp = agent_api.CdpConnections()
agent_token_store = agent_auth.TokenStore(
    lambda key: db.get_setting(key), lambda key, value: db.set_setting(key, value)
)

# Frontend build directory (React production build)
FRONTEND_DIR = Path(__file__).parent.parent / "frontend" / "dist"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def lifespan(app: FastAPI):
    browser_mgr.vnc.validate_available()
    db.init_db()
    _settle_last_update()
    if kernel.has_saved_settings(db.get_setting):
        kernel.apply_settings(kernel.read_settings(db.get_setting))
    try:
        backups.snapshot_database(db.DATA_DIR)
    except Exception:
        logger.exception("Automatic database snapshot failed")
    proxy_rotation.recover()
    _ensure_auth_bootstrap()
    await browser_mgr.cleanup_stale()
    browser_mgr._auto_launch_task = asyncio.create_task(browser_mgr.auto_launch_all())
    auto_backup_task = asyncio.create_task(_auto_backup_loop())
    warmup_task = asyncio.create_task(_warmup_loop())
    evolution_task = asyncio.create_task(_evolution_loop())
    logger.info("CloakBrowser Manager started")
    async with AsyncExitStack() as stack:
        if agent_http_mcp is not None:
            await stack.enter_async_context(agent_http_mcp.run())
        yield
    pending_rotations = tuple(proxy_rotation.TASKS)
    for task in pending_rotations: task.cancel()
    if pending_rotations: await asyncio.gather(*pending_rotations,return_exceptions=True)
    logger.info("Shutting down — stopping all browsers...")
    auto_backup_task.cancel()
    warmup_task.cancel()
    evolution_task.cancel()
    await asyncio.gather(auto_backup_task, warmup_task, evolution_task, return_exceptions=True)
    if browser_mgr._auto_launch_task and not browser_mgr._auto_launch_task.done():
        browser_mgr._auto_launch_task.cancel()
        await asyncio.gather(browser_mgr._auto_launch_task, return_exceptions=True)
    await browser_mgr.cleanup_all()


agent_http_mcp: agent_api.HttpMcp | None = None  # set by agent_api.install below

app = FastAPI(title="CloakBrowser Manager", lifespan=lifespan)
app.add_middleware(AuthMiddleware)
# Added last so it runs first: reject DNS-rebinding and cross-site requests
# before auth (local installs usually run without a password).
app.add_middleware(RequestGuardMiddleware, local_only=lambda: browser_mgr.runtime.is_native)


# ── Authentication ────────────────────────────────────────────────────────────


@app.get("/api/auth/status")
async def auth_status(request: starlette.requests.Request):
    """Check if auth is enabled and if the current request is authenticated.

    Exempt from auth middleware so the frontend can always call it.
    """
    required = _auth_required()
    authenticated = _check_auth(request.scope) if required else False
    return {
        "auth_required": required,
        "authenticated": authenticated,
        "username": _auth_username() if required else None,
    }


@app.post("/api/auth/login")
async def auth_login(body: LoginRequest, request: Request, response: Response):
    if not _auth_required():
        return {"ok": True}

    is_https = _is_https(request)

    if body.token and AUTH_TOKEN and hmac.compare_digest(body.token, AUTH_TOKEN):
        response.set_cookie(
            key=_AUTH_COOKIE_NAME,
            value=AUTH_TOKEN,
            httponly=True,
            samesite="strict",
            secure=is_https,
            path="/",
            max_age=_AUTH_SESSION_TTL,
        )
        return {"ok": True, "username": _auth_username()}

    username = (body.username or "").strip()
    password = body.password or ""
    if username != _auth_username() or not _verify_admin_password(password):
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    response.set_cookie(
        key=_AUTH_COOKIE_NAME,
        value=_make_session_cookie(username),
        httponly=True,
        samesite="strict",
        secure=is_https,
        path="/",
        max_age=_AUTH_SESSION_TTL,
    )
    return {"ok": True, "username": username}


@app.get("/api/auth/account")
async def auth_account():
    if not _auth_required():
        return {"username": None}
    return {"username": _auth_username()}


@app.put("/api/auth/account")
async def auth_account_update(body: AuthAccountUpdate, request: Request, response: Response):
    if not _auth_required():
        raise HTTPException(status_code=400, detail="当前没有开启登录保护")
    if not _verify_admin_password(body.current_password):
        raise HTTPException(status_code=401, detail="当前密码错误")

    username = (body.username or _auth_username()).strip()
    if not username:
        raise HTTPException(status_code=400, detail="用户名不能为空")

    db.set_setting(_AUTH_USERNAME_KEY, username)
    if body.new_password:
        db.set_setting(_AUTH_PASSWORD_KEY, _hash_password(body.new_password))

    is_https = _is_https(request)
    response.set_cookie(
        key=_AUTH_COOKIE_NAME,
        value=_make_session_cookie(username),
        httponly=True,
        samesite="strict",
        secure=is_https,
        path="/",
        max_age=_AUTH_SESSION_TTL,
    )
    return {"ok": True, "username": username}


@app.post("/api/auth/logout")
async def auth_logout(request: Request, response: Response):
    is_https = _is_https(request)
    response.delete_cookie(
        key=_AUTH_COOKIE_NAME, path="/", secure=is_https, samesite="strict",
    )
    return {"ok": True}


# ── Profile CRUD ──────────────────────────────────────────────────────────────


def _profile_response(
    profile: dict,
    *,
    get_setting_fn: Any = None,
    default_effective_version: str | None = None,
    prefer_pro: bool | None = None,
) -> ProfileResponse:
    status = browser_mgr.get_status(profile["id"], profile)
    stored_geo = profile.get("proxy_geo")
    if not status.get("proxy_geo") and stored_geo and (
        profile.get("proxy") or stored_geo.get("connection_mode") == "direct"
    ):
        status["proxy_geo"] = stored_geo
    payload = {**profile, **status}
    payload["agent_lease"] = (
        agent_leases.describe(profile["id"]) if status.get("status") == "running" else None
    )
    payload["tags"] = [TagResponse(**tag) for tag in profile.get("tags", [])]
    payload["fingerprint_options"] = parse_fingerprint_options(profile)
    google_count, google_binding = google_isolation.inspect_google_cookies(
        profile.get("user_data_dir")
    )
    payload["google_account_count"] = google_count
    payload["has_google_session_binding"] = google_binding
    if seed_device.applies(
        host_os=browser_mgr.runtime.host_os,
        platform=profile.get("platform"),
        engine=browser_mgr._browser_engine(profile),
    ):
        bound_ver = (profile.get("kernel_version") or "").strip() or read_profile_last_version(
            profile.get("user_data_dir")
        )
        resolved_ver = (
            resolve_cached_kernel_binary(bound_ver, prefer_pro=prefer_pro)[1]
            if bound_ver
            else None
        )
        seed_ver = (
            resolved_ver
            or bound_ver
            or (default_effective_version if default_effective_version is not None else get_effective_chromium_version())
        )
        setting_lookup = get_setting_fn if get_setting_fn is not None else db.get_setting
        device = seed_device.load(
            setting_lookup,
            seed_ver,
            profile.get("fingerprint_seed"),
            host_arch=detect_host_arch(),
        ) or {}
        payload["seed_device"] = {
            "applies": True,
            "model": device.get("model"),
            "cores": device.get("cores"),
            "memory_gb": device.get("memory_gb"),
            "label": seed_device.describe(device),
        }
    return ProfileResponse(**payload)


def _safe_prefer_pro() -> bool | None:
    try:
        return kernel.license_key_stored()
    except Exception:
        return None


@app.get("/api/profiles", response_model=list[ProfileResponse])
async def list_profiles():
    profiles = db.list_profiles()
    if not profiles:
        return []
    seed_settings = db.get_settings_by_prefix("seed_device:")
    default_ver = get_effective_chromium_version()
    prefer_pro = _safe_prefer_pro()
    return [
        _profile_response(
            profile,
            get_setting_fn=seed_settings.get,
            default_effective_version=default_ver,
            prefer_pro=prefer_pro,
        )
        for profile in profiles
    ]


@app.get("/api/profiles/trash", response_model=list[ProfileResponse])
async def list_deleted_profiles():
    profiles = db.list_deleted_profiles()
    if not profiles:
        return []
    seed_settings = db.get_settings_by_prefix("seed_device:")
    default_ver = get_effective_chromium_version()
    prefer_pro = _safe_prefer_pro()
    return [
        _profile_response(
            profile,
            get_setting_fn=seed_settings.get,
            default_effective_version=default_ver,
            prefer_pro=prefer_pro,
        )
        for profile in profiles
    ]


def _normalize_profile_cookies(data: dict) -> None:
    if "cookies_json" not in data:
        return
    try:
        data["cookies_json"] = normalize_cookie_text(data["cookies_json"])
    except CookieFormatError as exc:
        raise HTTPException(status_code=422, detail=f"Cookie：{exc}") from exc


@app.post("/api/profiles", response_model=ProfileResponse, status_code=201)
async def create_profile(req: ProfileCreate):
    data = req.model_dump()
    _normalize_profile_cookies(data)
    if "fingerprint_options" not in req.model_fields_set:
        # New-profile default preset (2026-10-21): noise off + 50 GB storage
        # quota for desktop Chromium profiles; iOS WebKit profiles keep noise
        # unset (auto) so per-seed subtle micro-noise isolates multiple iPhones.
        preset = (
            {k: v for k, v in RECOMMENDED_NEW_PROFILE_OPTIONS.items() if k != "noise"}
            if data.get("platform") == "ios" or data.get("browser_engine") == "webkit"
            else RECOMMENDED_NEW_PROFILE_OPTIONS
        )
        data["fingerprint_options"] = {
            **data.get("fingerprint_options", {}),
            **preset,
        }
    tags = data.pop("tags", None)
    if tags:
        data["tags"] = [t.model_dump() if hasattr(t, "model_dump") else t for t in tags]
    else:
        data["tags"] = []
    try:
        return _profile_response(db.create_profile(**data))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/profiles/disposable", response_model=ProfileResponse, status_code=201)
async def create_disposable_profile(req: DisposableCreateRequest):
    """One-click throwaway identity: an unused device template, the
    recommended new-profile defaults, and a coherent timezone/locale pair
    for the chosen region — flagged disposable so it can be burned."""
    region = (req.region or "US").strip().upper() or "US"
    locale = req.locale or suggested_locale(region) or "en-US"
    timezone = req.timezone or suggested_timezone(region) or "America/New_York"
    name = (req.name or "").strip() or (
        f"一次性身份 {region} {datetime.now().strftime('%m-%d %H:%M')}-{secrets.token_hex(2)}"
    )

    used_template_ids = {
        profile.get("device_profile")
        for profile in db.list_profiles()
        if profile.get("device_profile")
    }
    candidates = [
        tpl for tpl in device_templates.list_templates()
        if tpl["id"] not in used_template_ids
    ]
    tpl = secrets.choice(candidates) if candidates else device_templates.random_template()

    profile = db.create_profile(
        name=name,
        platform="windows",
        device_profile=tpl["id"],
        screen_width=tpl["screen_width"],
        screen_height=tpl["screen_height"],
        gpu_vendor=tpl["gpu_vendor"],
        gpu_renderer=tpl["gpu_renderer"],
        hardware_concurrency=tpl["hardware_concurrency"],
        device_memory=tpl["device_memory"],
        timezone=timezone,
        locale=locale,
        fingerprint_options={**RECOMMENDED_NEW_PROFILE_OPTIONS},
        disposable=1,
    )
    return _profile_response(profile)


# ── One-sentence profile creation （一句话建号） ─────────────────────────────
# Two-step: draft parses + assembles without creating anything; confirm
# re-validates the previewed assembly server-side before creating.


def _used_template_ids() -> set:
    return {
        profile.get("device_profile")
        for profile in db.list_profiles()
        if profile.get("device_profile")
    }


@app.get("/api/profiles/from-sentence/options")
async def sentence_profile_options():
    """Static choice lists the one-sentence preview dialog edits against."""
    return sentence_profile.options_payload()


@app.post("/api/profiles/from-sentence/draft")
async def draft_profile_from_sentence(req: SentenceDraftRequest):
    """Parse a sentence and assemble a profile draft — creates nothing,
    reserves no template; the original sentence is not stored anywhere."""
    sentence = (req.sentence or "").strip()
    if not sentence:
        raise HTTPException(
            status_code=422,
            detail="请先输入一句话，例如「建个美国号，西雅图，平时喜欢露营和摄影」",
        )
    if len(sentence) > sentence_profile.MAX_SENTENCE_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"一句话最长 {sentence_profile.MAX_SENTENCE_LEN} 字，请精简后再试",
        )
    try:
        parsed = await sentence_profile.parse_sentence(sentence, get_setting=db.get_setting)
    except sentence_profile.SentenceParseError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result = sentence_profile.assemble_spec(
        parsed["spec"], sentence=sentence, used_template_ids=_used_template_ids(),
    )
    return {
        "source": parsed["source"],
        "spec": parsed["spec"],
        "assembled": result["assembled"],
        "warnings": [*parsed["warnings"], *result["warnings"]],
    }


@app.post("/api/profiles/from-sentence", status_code=201)
async def create_profile_from_sentence(req: SentenceCreateRequest):
    """Confirm-create from a previewed assembly. The client payload is
    re-validated field by field (see sentence_profile.validate_assembled);
    the response is the created profile plus any assembly warnings."""
    sentence = (req.sentence or "").strip()
    try:
        fields, warnings = sentence_profile.validate_assembled(
            req.assembled.model_dump(),
            sentence=sentence,
            used_template_ids=_used_template_ids(),
        )
    except sentence_profile.SentenceValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    profile = db.create_profile(**fields)
    payload = _profile_response(profile).model_dump(mode="json")
    payload["warnings"] = warnings
    return JSONResponse(status_code=201, content=payload)


@app.get("/api/profiles/{profile_id}", response_model=ProfileResponse)
async def get_profile(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    return _profile_response(profile)


@app.put("/api/profiles/{profile_id}", response_model=ProfileResponse)
async def update_profile(profile_id: str, req: ProfileUpdate):
    existing = db.get_profile(profile_id)
    if not existing or existing.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")

    # Only pass fields that were explicitly set
    data = req.model_dump(exclude_unset=True)
    _normalize_profile_cookies(data)
    tags = data.pop("tags", None)
    if tags is not None:
        data["tags"] = [t.model_dump() if hasattr(t, "model_dump") else t for t in tags]

    proxy_changed = any(
        key in data and data[key] != existing.get(key)
        for key in ("proxy", "proxy_id", "proxy_connection_mode", "relay_id")
    )
    switch_res: dict | None = None
    if proxy_changed and profile_id in browser_mgr.running:
        candidate = {**existing, **data}
        try:
            switch_res = await browser_mgr.switch_running_proxy(profile_id, candidate)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except BrowserLaunchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        for synced_key in ("timezone", "locale"):
            if synced_key not in data and candidate.get(synced_key) != existing.get(synced_key):
                data[synced_key] = candidate.get(synced_key)

    try:
        profile = db.update_profile(profile_id, **data)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")

    if (
        switch_res
        and (switch_res.get("applied_live") or switch_res.get("relaunched"))
        and switch_res.get("proxy_geo")
    ):
        db.mark_profile_opened(profile_id, switch_res["proxy_geo"])
        profile = db.get_profile(profile_id) or profile

    return _profile_response(profile)


@app.post("/api/profiles/{profile_id}/switch-proxy", response_model=SwitchProxyResponse)
async def switch_profile_proxy(profile_id: str, req: SwitchProxyRequest):
    """Switch a profile's proxy — prechecking losslessly and syncing browser fingerprint."""
    existing = db.get_profile(profile_id)
    if not existing or existing.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")

    raw_proxy = (req.proxy or "").strip() or None
    proxy_id = (req.proxy_id or "").strip() or None
    if proxy_id:
        preset = db.get_proxy_preset(proxy_id)
        if not preset:
            raise HTTPException(status_code=404, detail="未找到所选的已保存代理")
        if raw_proxy is None or _normalize_proxy(raw_proxy) == _normalize_proxy(preset["proxy"]):
            raw_proxy = preset["proxy"]

    if raw_proxy:
        normalized_check = _normalize_proxy(raw_proxy)
        try:
            _validate_proxy(normalized_check)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        stored_proxy = raw_proxy if proxy_id else normalized_check
    else:
        stored_proxy = None

    mode = req.proxy_connection_mode or "direct"
    relay_id = (req.relay_id or "").strip() or None if mode == "relay" else None
    preset_name = (req.save_preset_name or "").strip() or None
    if preset_name and stored_proxy:
        scheme = stored_proxy.split("://", 1)[0].lower() if "://" in stored_proxy else "socks5"
        try:
            saved_preset = db.create_proxy_preset(preset_name, stored_proxy, scheme)
            proxy_id = saved_preset["id"]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        db.validate_profile_route(stored_proxy, mode, relay_id)
        resolved_proxy_id = db.resolve_proxy_binding(stored_proxy, proxy_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    update_fields: dict = {
        "proxy": stored_proxy,
        "proxy_id": resolved_proxy_id,
        "proxy_connection_mode": mode,
        "relay_id": relay_id,
    }

    candidate = {**existing, **update_fields}
    try:
        switch_res = await browser_mgr.switch_running_proxy(
            profile_id,
            candidate,
            reset_identity=bool(req.reset_identity),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except BrowserLaunchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if switch_res.get("was_reset"):
        agent_leases.clear_profile(profile_id)
        agent_pages.forget(profile_id)

    if switch_res.get("relaunched") or switch_res.get("proxy_geo"):
        for synced_key in ("timezone", "locale"):
            if candidate.get(synced_key) != existing.get(synced_key):
                update_fields[synced_key] = candidate.get(synced_key)

    try:
        profile = db.update_profile(profile_id, **update_fields)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")

    if (switch_res.get("applied_live") or switch_res.get("relaunched")) and switch_res.get("proxy_geo"):
        db.mark_profile_opened(profile_id, switch_res["proxy_geo"])
        profile = db.get_profile(profile_id) or profile
    elif switch_res.get("proxy_geo"):
        db.set_profile_proxy_geo(profile_id, switch_res["proxy_geo"])
        profile = db.get_profile(profile_id) or profile

    return SwitchProxyResponse(
        ok=True,
        applied_live=bool(switch_res.get("applied_live")),
        relaunched=bool(switch_res.get("relaunched")),
        was_reset=bool(switch_res.get("was_reset")),
        region_changed=bool(switch_res.get("region_changed")),
        requires_restart=bool(switch_res.get("requires_restart")),
        proxy_geo=switch_res.get("proxy_geo"),
        profile=_profile_response(profile),
    )


@app.delete("/api/profiles/{profile_id}")
async def delete_profile(profile_id: str):
    # Stop browser if running
    if profile_id in browser_mgr.running:
        await browser_mgr.stop(profile_id)

    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")

    if not db.delete_profile(profile_id):
        raise HTTPException(status_code=404, detail="Profile not found")

    return {"ok": True}


@app.post("/api/profiles/{profile_id}/restore", response_model=ProfileResponse)
async def restore_profile(profile_id: str):
    profile = db.restore_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    return _profile_response(profile)


@app.delete("/api/profiles/{profile_id}/purge")
async def purge_profile(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    if profile_id in browser_mgr.running:
        await browser_mgr.stop(profile_id)

    user_data_dir = Path(profile["user_data_dir"])
    if not db.purge_profile(profile_id):
        raise HTTPException(status_code=404, detail="Profile not found")
    if user_data_dir.exists():
        # Guard against arbitrary directory deletion: only remove directories
        # that live under the Manager's profiles root.
        try:
            resolved = user_data_dir.resolve()
            profiles_root = (db.DATA_DIR / "profiles").resolve()
            if not resolved.is_relative_to(profiles_root):
                logger.error(
                    "Refusing to purge %s: outside profiles root", user_data_dir
                )
            else:
                shutil.rmtree(resolved, ignore_errors=True)
        except ValueError:
            logger.error("Refusing to purge %s: invalid path", user_data_dir)
    return {"ok": True}


async def _burn_profile_now(profile: dict) -> dict:
    """The physical destruction itself, shared by the burn endpoint and
    the evolution loop (which burns its experiment clones). The caller
    has already decided this profile may be burned."""
    profile_id = profile["id"]
    was_running = profile_id in browser_mgr.running
    if was_running:
        await browser_mgr.stop(profile_id)
    # The cookie pull-back channel keeps per-profile tokens in memory only;
    # drop them so nothing of this profile survives in the Manager either.
    browser_mgr.cookie_pulls.drop(profile_id)

    user_data_dir = Path(profile["user_data_dir"])
    files_removed = 0
    resolved: Path | None = None
    profiles_root = (db.DATA_DIR / "profiles").resolve()
    if user_data_dir.exists():
        try:
            resolved = user_data_dir.resolve()
        except ValueError:
            resolved = None
        if resolved is not None and resolved != profiles_root and resolved.is_relative_to(profiles_root):
            try:
                files_removed = sum(1 for path in resolved.rglob("*") if path.is_file())
            except OSError:
                files_removed = 0

    db.purge_profile(profile_id)
    if resolved is not None and resolved.exists():
        # Only a profile's own folder inside profiles/, never the root itself.
        if resolved != profiles_root and resolved.is_relative_to(profiles_root):
            shutil.rmtree(resolved, ignore_errors=True)
        else:
            logger.error("Refusing to burn %s: outside profiles root", user_data_dir)
    return {
        "user_data_dir": str(user_data_dir),
        "files_removed": files_removed,
        "was_running": was_running,
    }


@app.post("/api/profiles/{profile_id}/burn", response_model=BurnResponse)
async def burn_profile(profile_id: str, req: BurnRequest):
    """Physically destroy a disposable profile — no trash, no restore.

    Unlike the normal delete (soft, recoverable for 7 days), burn removes
    the database row and the whole user data directory at once. Only
    profiles flagged disposable can be burned, and only with an explicit
    {"confirm": true} in the request body.
    """
    if req.confirm is not True:
        raise HTTPException(status_code=400, detail="焚毁不可恢复，请带上 confirm=true 明确确认")
    profile = db.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    if not profile.get("disposable"):
        raise HTTPException(status_code=400, detail="只有一次性画像可以焚毁；普通画像请用删除（进回收站）")

    result = await _burn_profile_now(profile)
    return BurnResponse(ok=True, profile_id=profile_id, **result)


@app.post("/api/profiles/{profile_id}/reset", response_model=ProfileResetResponse)
async def reset_profile(profile_id: str, req: ProfileResetRequest):
    """Turn a profile into a brand-new browser in place (一键重置环境).

    Deletes all of its browser data (cookies, storage, history, cache,
    service workers, saved logins) and rolls a new seed and device, while
    name, group, notes, tags and the proxy binding stay. A running profile
    is stopped the normal way first. Needs {"confirm": true}; ``bindings``
    says what happens to its mail addresses and vault entries.
    """
    if req.confirm is not True:
        raise HTTPException(status_code=400, detail="重置会删除这个环境的全部浏览器数据，不可恢复，请带上 confirm=true 明确确认")
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    data_dir = profile_reset.owned_data_dir(profile, db.DATA_DIR / "profiles")
    if data_dir is None:
        raise HTTPException(status_code=409, detail="这个环境的数据目录不在 Manager 的 profiles 目录里，为安全起见没有清空")

    was_running = profile_id in browser_mgr.running
    if was_running:
        await browser_mgr.stop(profile_id, "重置环境")
    agent_leases.clear_profile(profile_id)
    agent_pages.forget(profile_id)
    try:
        async with browser_mgr.held_stopped(profile_id):
            browser_mgr.cookie_pulls.drop(profile_id)
            try:
                files_removed = await asyncio.to_thread(profile_reset.wipe_data_dir, data_dir)
            except OSError as exc:
                logger.error("Reset of %s could not clear %s: %s", profile_id, data_dir, exc)
                raise HTTPException(status_code=409, detail=f"数据目录清不掉（可能有文件被占用），环境没有改动：{exc}") from exc
            fields = profile_reset.fresh_identity(
                profile,
                host_os=browser_mgr.runtime.host_os,
                native=browser_mgr._browser_engine(profile) == "system_chrome",
                host_arch=detect_host_arch(),
            )
            updated = db.update_profile(profile_id, **fields)
            db.clear_cookie_vault(profile_id)
            mail_count, vault_count = db.release_profile_bindings(profile_id, req.bindings)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail="环境正在启动，等它启动完或关掉后再重置") from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Profile not found")
    logger.info(
        "Reset profile %s: %d files removed, seed %s -> %s, device %s, bindings=%s",
        profile_id, files_removed, profile.get("fingerprint_seed"), fields["fingerprint_seed"],
        fields["device_profile"], req.bindings,
    )
    return ProfileResetResponse(
        ok=True,
        profile=_profile_response(updated),
        was_running=was_running,
        files_removed=files_removed,
        old_fingerprint_seed=profile.get("fingerprint_seed"),
        new_fingerprint_seed=fields["fingerprint_seed"],
        device_profile=fields["device_profile"],
        bindings=req.bindings,
        mail_addresses=mail_count,
        vault_entries=vault_count,
    )


@app.get("/api/device-templates", response_model=list[DeviceTemplateResponse])
async def list_device_templates(q: str | None = None, family: str | None = None):
    """List the Windows device template library, with optional filters."""
    items = device_templates.list_templates()
    if family:
        items = [t for t in items if t["family"] == family]
    if q:
        needle = q.strip().lower()
        items = [
            t for t in items
            if needle in t["name"].lower()
            or needle in t["id"].lower()
            or needle in t["gpu_renderer"].lower()
            or needle in t["cpu"].lower()
        ]
    return [DeviceTemplateResponse(**t) for t in items]


@app.get("/api/device-templates/{template_id}", response_model=DeviceTemplateResponse)
async def get_device_template(template_id: str):
    tpl = device_templates.get_template(template_id)
    if not tpl:
        raise HTTPException(status_code=404, detail="设备模板不存在")
    return DeviceTemplateResponse(**tpl)


@app.post("/api/profiles/{profile_id}/apply-device-template", response_model=ProfileResponse)
async def apply_device_template(profile_id: str, req: ApplyDeviceTemplateRequest):
    """Pin a Windows device template onto a profile (screen/GPU/CPU/memory).

    The template id is recorded in the profile's device_profile field so the
    applied persona stays traceable.
    """
    tpl = device_templates.get_template(req.template_id)
    if not tpl:
        raise HTTPException(status_code=404, detail="设备模板不存在")
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    updated = db.update_profile(
        profile_id,
        platform="windows",
        screen_width=tpl["screen_width"],
        screen_height=tpl["screen_height"],
        gpu_vendor=tpl["gpu_vendor"],
        gpu_renderer=tpl["gpu_renderer"],
        hardware_concurrency=tpl["hardware_concurrency"],
        device_memory=tpl["device_memory"],
        device_profile=tpl["id"],
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Profile not found")
    return _profile_response(updated)


@app.get("/api/linkability", response_model=LinkabilityResponse)
async def get_linkability():
    """Which stored profiles look correlatable as the same person, and why.

    Pure analysis over stored records — no browser is launched and no
    profile is modified.
    """
    return linkability.analyze(db.list_profiles())


@app.post("/api/cookies/merge", response_model=CookieMergeResponse)
async def merge_profile_cookies(req: CookieMergeRequest):
    """Convert pasted cookies to JSON and merge them into a profile's existing list."""
    try:
        fmt, incoming = parse_cookie_text(req.text, req.domain)
        _, existing = parse_cookie_text(req.existing)
    except CookieFormatError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if fmt == "empty" or not incoming:
        raise HTTPException(status_code=422, detail="没有读到任何 Cookie")
    merged = merge_cookies(existing, incoming)
    return CookieMergeResponse(
        cookies_json=json.dumps(merged, ensure_ascii=False, indent=2),
        format=fmt,
        added=len(incoming),
        total=len(merged),
    )


@app.get("/api/groups", response_model=list[GroupResponse])
async def list_groups():
    return [GroupResponse(**group) for group in db.list_groups()]


@app.post("/api/groups", response_model=GroupResponse, status_code=201)
async def create_group(req: GroupCreate):
    try:
        group = db.create_group(req.name.strip(), req.color)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return GroupResponse(**group)


@app.delete("/api/groups/{group_id}")
async def delete_group(group_id: str):
    if not db.delete_group(group_id):
        raise HTTPException(status_code=404, detail="Group not found")
    return {"ok": True}


@app.get("/api/proxy-presets", response_model=list[ProxyPresetResponse])
async def list_proxy_presets():
    return [ProxyPresetResponse(**preset) for preset in db.list_proxy_presets()]


@app.get("/api/relay-nodes", response_model=list[RelayNodeResponse])
async def list_relay_nodes():
    return db.list_relay_nodes()


@app.post("/api/relay-nodes", response_model=RelayNodeResponse, status_code=201)
async def create_relay_node(req: RelayNodeCreate):
    try:
        return db.create_relay_node(req.name.strip(), req.proxy.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/relay-nodes/{relay_id}", response_model=RelayNodeResponse)
async def update_relay_node(relay_id: str, req: RelayNodeCreate):
    try:
        item = db.update_relay_node(relay_id, req.name.strip(), req.proxy.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=400, detail="中转服务器名称已存在") from exc
    if item is None:
        raise HTTPException(status_code=404, detail="中转服务器不存在")
    return item


@app.delete("/api/relay-nodes/{relay_id}")
async def delete_relay_node(relay_id: str):
    try:
        deleted = db.delete_relay_node(relay_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="中转服务器不存在")
    return {"ok": True}


@app.post("/api/relay-nodes/{relay_id}/test", response_model=ProxyTestResponse)
async def test_relay_node(relay_id: str):
    item = db.get_relay_node(relay_id)
    if item is None:
        raise HTTPException(status_code=404, detail="中转服务器不存在")
    return await test_proxy(ProxyTestRequest(proxy=item["proxy"]))


def _normalize_proxy_preset(raw_proxy: str, mode: str) -> str:
    raw = raw_proxy.strip()
    selected_mode = mode.strip().lower()
    if "://" in raw:
        return _normalize_proxy(raw)
    if selected_mode in {"http", "https", "socks5"}:
        parts = raw.split(":")
        if len(parts) == 4:
            host, port, user, passwd = parts
            return f"{selected_mode}://{user}:{passwd}@{host}:{port}"
        if len(parts) == 2:
            return f"{selected_mode}://{raw}"
    return _normalize_proxy(raw)


@app.post("/api/proxy-presets", response_model=ProxyPresetResponse, status_code=201)
async def create_proxy_preset(req: ProxyPresetCreate):
    proxy = _normalize_proxy_preset(req.proxy, req.mode)
    _validate_proxy(proxy)
    try:
        preset = db.create_proxy_preset(req.name.strip(), proxy, req.mode.strip())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ProxyPresetResponse(**preset)


@app.post("/api/proxy-presets/bulk", response_model=list[ProxyPresetResponse], status_code=201)
async def create_proxy_presets_bulk(req: ProxyPresetBulkCreate):
    created: list[ProxyPresetResponse] = []
    for item in req.items:
        proxy = _normalize_proxy_preset(item.proxy, item.mode)
        _validate_proxy(proxy)
        try:
            preset = db.create_proxy_preset(item.name.strip(), proxy, item.mode.strip())
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        created.append(ProxyPresetResponse(**preset))
    return created


@app.delete("/api/proxy-presets/{preset_id}")
async def delete_proxy_preset(preset_id: str):
    try:
        deleted = db.delete_proxy_preset(preset_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Proxy preset not found")
    return {"ok": True}


@app.get("/api/proxy-presets/{proxy_id}/rotation-settings", response_model=ProxyRotationSettings)
async def rotation_settings(proxy_id: str):
    if not db.get_proxy_preset(proxy_id): raise HTTPException(404,"代理不存在")
    return db.get_proxy_rotation_settings(proxy_id) or {}


@app.put("/api/proxy-presets/{proxy_id}/rotation-settings")
async def save_rotation_settings(proxy_id: str, req: ProxyRotationSettings):
    try:
        preset = db.get_proxy_preset(proxy_id)
        if not preset: raise HTTPException(404,"代理不存在")
        if req.url and not preset["proxy"].lower().startswith("socks5://"): raise ValueError("目前仅 SOCKS5 支持 IP 切换链接")
        db.save_proxy_rotation_settings(proxy_id,req.model_dump())
        return {"ok":True,"configured":bool(req.url)}
    except ValueError as exc: raise HTTPException(400,str(exc)) from exc


@app.get("/api/proxy-presets/{proxy_id}/capabilities")
async def proxy_capabilities(proxy_id: str):
    try: return proxy_rotation.capabilities(proxy_id)
    except ValueError as exc: raise HTTPException(400,str(exc)) from exc


@app.get("/api/profiles/{profile_id}/proxy-capabilities")
async def profile_proxy_capabilities(profile_id: str):
    try: return proxy_rotation.profile_capabilities(profile_id)
    except ValueError as exc: raise HTTPException(409,str(exc)) from exc


@app.post("/api/profiles/{profile_id}/ensure-proxy-preset")
async def ensure_profile_proxy_preset(profile_id: str):
    """Ensure a SOCKS5 profile is bound to a saved proxy_preset so rotation settings can be edited in place."""
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="环境不存在")
    raw_proxy = str(profile.get("proxy") or "").strip()
    if not raw_proxy.lower().startswith("socks5://"):
        raise HTTPException(status_code=400, detail="当前环境未配置 SOCKS5 代理，暂不支持一键换 IP")
    try:
        bound_id = db.resolve_proxy_binding(raw_proxy, profile.get("proxy_id"))
    except ValueError:
        bound_id = None
    if not bound_id:
        presets = db.list_proxy_presets()
        exact = next((p for p in presets if p.get("proxy") == raw_proxy), None)
        if exact:
            bound_id = exact["id"]
        else:
            existing_names = {p["name"] for p in presets}
            base = f"{str(profile.get('name') or '环境').strip()[:40]} · SOCKS5"
            candidate = base
            idx = 2
            while candidate in existing_names:
                candidate = f"{base} ({idx})"
                idx += 1
            created = db.create_proxy_preset(candidate, raw_proxy, "socks5")
            bound_id = created["id"]
        with db.get_db() as conn:
            conn.execute("UPDATE profiles SET proxy_id=? WHERE id=?", (bound_id, profile_id))
            conn.commit()
    try:
        return proxy_rotation.profile_capabilities(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/proxy-presets/{proxy_id}/check", response_model=ProxyTestResponse)
async def check_proxy_exit(proxy_id: str, req: ProxyExitCheckRequest):
    try:
        proxy_rotation.capabilities(proxy_id,req.profile_id)
        preset = db.get_proxy_preset(proxy_id)
        profile = db.get_profile(req.profile_id) if req.profile_id else None
        return await _test_proxy(ProxyTestRequest(proxy=preset["proxy"],
            proxy_connection_mode=profile.get("proxy_connection_mode","direct") if profile else "direct",
            relay_id=profile.get("relay_id") if profile else None),include_quality=False)
    except ValueError as exc: raise HTTPException(409,str(exc)) from exc


@app.post("/api/proxy-presets/{proxy_id}/rotate", status_code=202)
async def rotate_proxy(proxy_id: str, req: ProxyRotationRequest):
    try:
        job, created = proxy_rotation.reserve(proxy_id,req.request_id,req.profile_id)
        if created:
            async def probe(route): return await _test_proxy(ProxyTestRequest(**route),include_quality=False)
            task = asyncio.create_task(proxy_rotation.execute(job["id"],probe))
            proxy_rotation.TASKS.add(task)
            task.add_done_callback(proxy_rotation.TASKS.discard)
        return job
    except ValueError as exc: raise HTTPException(409,str(exc)) from exc


@app.get("/api/proxy-rotations/{job_id}")
async def rotation_result(job_id: str):
    job = db.get_rotation_job(job_id)
    if not job: raise HTTPException(404,"切换记录不存在")
    return job


@app.post("/api/proxy-rotations/{job_id}/recheck")
async def recheck_rotation_result(job_id: str):
    try:
        async def probe(route): return await _test_proxy(ProxyTestRequest(**route), include_quality=False)
        return await proxy_rotation.recheck(job_id, probe)
    except ValueError as exc:
        status = 404 if "不存在" in str(exc) else 409
        raise HTTPException(status, str(exc)) from exc


@app.get("/api/proxy-presets/{proxy_id}/rotations")
async def rotation_history(proxy_id: str):
    config = db.get_proxy_rotation_settings(proxy_id)
    key = proxy_rotation.rotation_key(config) if config else ""
    with db.get_db() as conn:
        ids = conn.execute("SELECT id FROM proxy_rotation_jobs WHERE proxy_id=? OR rotation_key=? ORDER BY created_at DESC LIMIT 50",(proxy_id,key)).fetchall()
    return [db.get_rotation_job(row[0]) for row in ids]


# ── Full data backups ─────────────────────────────────────────────────────────


def _require_no_running_browsers(action: str) -> None:
    if proxy_rotation.TASKS:
        raise HTTPException(status_code=409, detail=f"{action}前请等待 IP 切换任务结束")
    if browser_mgr.running:
        raise HTTPException(status_code=409, detail=f"{action}前请先关闭所有浏览器")


def _backup_http_error(exc: backups.BackupError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


# ── One-click app update ─────────────────────────────────────────────────────

SETTING_LAST_UPDATE = "last_update_result"
update_job = UpdateJob()


def _settle_last_update() -> None:
    """On start, turn a pending update note into a success/failure for the panel."""
    try:
        result = self_update.settle_pending(db.DATA_DIR, desktop_app_version())
    except Exception:
        logger.exception("Could not read the pending update note")
        return
    if result:
        logger.info("Update to %s %s", result["to"], "succeeded" if result["ok"] else "did not land")
        db.set_setting(SETTING_LAST_UPDATE, json.dumps(result, ensure_ascii=False))


def _self_update_supported() -> bool:
    return desktop_app.is_frozen() and platform_name() in {"darwin", "win32"} and desktop_app.can_request_exit()


def _pre_update_backup() -> None:
    settings = auto_backup.read_settings(db.get_setting)
    settings.keep = 3
    result = auto_backup.run_backup(db.DATA_DIR, settings, origin="pre-update", app_version=desktop_app_version())
    if result.copy_error:
        logger.warning("Pre-update backup copy: %s", result.copy_error)


@app.get("/api/app/update")
async def get_app_update():
    current = desktop_app_version()
    raw = db.get_setting(SETTING_LAST_UPDATE)
    try:
        last_result = json.loads(raw) if raw else None
    except ValueError:
        last_result = None
    if isinstance(last_result, dict) and current:
        recorded = str(last_result.get("running") or last_result.get("to") or "").lstrip("v")
        if recorded and recorded != str(current).lstrip("v"):
            db.delete_setting(SETTING_LAST_UPDATE)
            last_result = None
    return {
        **update_job.snapshot(),
        "supported": _self_update_supported(),
        "current_version": current,
        "last_result": last_result,
        "asset_keyword": desktop_app.asset_keyword(),
    }


@app.post("/api/app/update")
async def start_app_update():
    if not _self_update_supported():
        raise HTTPException(status_code=409, detail="只有安装包版本支持一键更新；源码版请用 git 拉取更新。")
    _require_no_running_browsers("一键更新")
    if browser_mgr._launching:
        raise HTTPException(status_code=409, detail="有浏览器正在启动，请稍后再更新")
    env = UpdateEnv(
        data_dir=db.DATA_DIR,
        current_version=desktop_app_version(),
        port=server_port(),
        platform=platform_name(),
        keyword=desktop_app.asset_keyword(),
        fetch_release=desktop_app.fetch_latest_release,
        backup=_pre_update_backup,
        request_exit=desktop_app.request_app_exit,
        running_app=desktop_app.current_app_path(),
    )
    if not update_job.start(env):
        raise HTTPException(status_code=409, detail="已经在更新中")
    return update_job.snapshot()


@app.delete("/api/app/update/result")
async def dismiss_app_update_result():
    db.delete_setting(SETTING_LAST_UPDATE)
    return {"ok": True}


# ── Fingerprint check against public detection sites ─────────────────────────

site_check_job = SiteCheckJob()


def _site_check_environment(profile: dict, running) -> dict:
    return describe_environment(
        profile,
        running,
        app_version=desktop_app_version(),
        kernel_version=get_effective_chromium_version(),
        host_os=browser_mgr.runtime.host_os,
    )


@app.get("/api/site-checks/sites")
async def list_site_check_sites():
    return [{"id": s.id, "name": s.name, "url": s.url, "criteria": s.criteria} for s in site_checks.SITES]


@app.post("/api/profiles/{profile_id}/site-check")
async def start_site_check(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    if profile_id in browser_mgr.running or profile_id in browser_mgr._launching:
        raise HTTPException(status_code=409, detail="请先关闭这个浏览器；检测会用调试模式重新打开它，测完自动关闭。")
    if site_check_job.busy:
        raise HTTPException(status_code=409, detail="已经有一个检测在进行，请等它结束。")
    if not evolution.AUTOMATION_LOCK.try_acquire("site_check"):
        raise HTTPException(
            status_code=409,
            detail=f"另一个自动化（{evolution.AUTOMATION_LOCK.owner}）正在运行，请等它结束。",
        )
    started = site_check_job.start(
        profile, browser_mgr=browser_mgr, data_dir=db.DATA_DIR,
        environment=_site_check_environment,
        on_finish=lambda: evolution.AUTOMATION_LOCK.release("site_check"),
    )
    if not started:
        evolution.AUTOMATION_LOCK.release("site_check")
        raise HTTPException(status_code=409, detail="已经有一个检测在进行，请等它结束。")
    return site_check_job.snapshot()


@app.get("/api/site-checks/current")
async def current_site_check():
    return site_check_job.snapshot()


@app.get("/api/site-checks")
async def list_site_check_reports():
    return await asyncio.to_thread(site_checks.list_reports, db.DATA_DIR)


@app.get("/api/site-checks/{report_id}")
async def get_site_check_report(report_id: str):
    try:
        report = await asyncio.to_thread(site_checks.load_report, db.DATA_DIR, report_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="找不到这份报告") from exc
    # Attach the diff against the previous report of the same profile; it is
    # computed on read so stored reports stay exactly what the run wrote.
    previous = await asyncio.to_thread(site_checks.previous_report, db.DATA_DIR, report)
    report["diff"] = site_checks.diff_reports(previous, report) if previous else None
    return report


@app.get("/api/site-checks/{report_id}/files/{name}")
async def get_site_check_file(report_id: str, name: str):
    try:
        return FileResponse(site_checks.report_file(db.DATA_DIR, report_id, name), media_type="image/png")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="找不到这张截图") from exc


@app.get("/api/site-checks/{report_id}/download")
async def download_site_check_report(report_id: str):
    import tempfile

    try:
        site_checks.load_report(db.DATA_DIR, report_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="找不到这份报告") from exc
    tmp_dir = Path(tempfile.mkdtemp(prefix="cbm-report-"))
    target = tmp_dir / f"fingerprint-check-{report_id}.zip"
    await asyncio.to_thread(site_checks.zip_report, db.DATA_DIR, report_id, target)
    return FileResponse(
        target,
        media_type="application/zip",
        filename=target.name,
        background=BackgroundTask(shutil.rmtree, tmp_dir, True),
    )


@app.delete("/api/site-checks/{report_id}")
async def delete_site_check_report(report_id: str):
    try:
        await asyncio.to_thread(site_checks.delete_report, db.DATA_DIR, report_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="找不到这份报告") from exc
    return {"ok": True}


# ── Behavior traces: opt-in rhythm recording on a running debug session ────
# Only mouse/scroll geometry and event *timings* are captured — never key
# values, field contents or page text (see behavior_traces.RECORDER_SCRIPT).

_behavior_recorders: dict[str, BehaviorRecorder] = {}


@app.post("/api/profiles/{profile_id}/behavior-traces/start")
async def start_behavior_trace(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    if profile_id in _behavior_recorders:
        raise HTTPException(status_code=409, detail="这个画像已经在录制行为了。")
    running = browser_mgr.running.get(profile_id)
    if running is None or getattr(running, "context", None) is None:
        raise HTTPException(
            status_code=409,
            detail="请先用调试模式打开这个浏览器，再开始录制行为轨迹。",
        )
    context = running.context
    pages = list(getattr(context, "pages", []) or [])
    page = pages[0] if pages else await context.new_page()
    recorder = BehaviorRecorder(profile_id)
    try:
        await recorder.start(page)
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"录制启动失败：{type(exc).__name__}: {exc}") from exc
    _behavior_recorders[profile_id] = recorder
    return {"ok": True, "recording": True, "profile_id": profile_id}


@app.post("/api/profiles/{profile_id}/behavior-traces/stop")
async def stop_behavior_trace(profile_id: str):
    recorder = _behavior_recorders.pop(profile_id, None)
    if recorder is None:
        raise HTTPException(status_code=409, detail="这个画像没有在录制行为。")
    events = recorder.stop()
    meta = await asyncio.to_thread(
        behavior_traces.save_trace, db.DATA_DIR, profile_id, events,
        started_at=recorder.started_at,
    )
    return {"ok": True, "recording": False, "trace": meta}


@app.get("/api/profiles/{profile_id}/behavior-traces")
async def list_behavior_traces(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    return {
        "recording": profile_id in _behavior_recorders,
        "traces": await asyncio.to_thread(behavior_traces.list_traces, db.DATA_DIR, profile_id),
    }


AUTO_BACKUP_FIRST_CHECK_SECONDS = 120
AUTO_BACKUP_CHECK_SECONDS = 30 * 60
_auto_backup_waiting = False


def _browsers_busy() -> bool:
    return bool(browser_mgr.running or browser_mgr._launching)


def _run_auto_backup(*, force: bool) -> dict | None:
    """One scheduled (or forced) automatic backup; None when nothing was due."""
    global _auto_backup_waiting
    settings = auto_backup.read_settings(db.get_setting)
    last_at = db.get_setting(auto_backup.SETTING_LAST_AT)
    if not force and not auto_backup.is_due(settings, last_at):
        _auto_backup_waiting = False
        return None
    if _browsers_busy():
        # Chrome keeps cookies open while running; wait for a quiet moment.
        _auto_backup_waiting = True
        return None
    _auto_backup_waiting = False
    try:
        result = auto_backup.run_backup(db.DATA_DIR, settings, app_version=desktop_app_version())
    except Exception as exc:
        db.set_setting(auto_backup.SETTING_LAST_ERROR, f"自动备份失败：{exc}")
        raise
    db.set_setting(auto_backup.SETTING_LAST_AT, datetime.now().astimezone().isoformat(timespec="seconds"))
    db.set_setting(auto_backup.SETTING_LAST_COPY, str(result.copy) if result.copy else "")
    if result.copy_error:
        db.set_setting(auto_backup.SETTING_LAST_ERROR, result.copy_error)
    else:
        db.delete_setting(auto_backup.SETTING_LAST_ERROR)
    return {"name": result.path.name, "copy": str(result.copy) if result.copy else None, "copy_error": result.copy_error}


async def _auto_backup_loop() -> None:
    await asyncio.sleep(AUTO_BACKUP_FIRST_CHECK_SECONDS)
    while True:
        try:
            result = await asyncio.to_thread(_run_auto_backup, force=False)
            if result:
                logger.info("Automatic backup saved: %s (copy: %s)", result["name"], result["copy"])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Automatic backup failed")
        await asyncio.sleep(AUTO_BACKUP_CHECK_SECONDS)


# ── Automation hours + live automation status ────────────────────────────────
#
# Scheduled automation (warm-up ticks, evolution cycles) only runs inside
# the user's allowed-hours window; outside it, a run defers — recorded,
# but never advancing its cadence clock. Manual triggers ignore the
# window. All automation also runs headless (see BrowserManager.launch),
# so even an in-window run never opens a window on the user's desktop.


def _automation_window() -> automation_window.Window | None:
    return automation_window.read_window(db.get_setting)


def _automation_window_open() -> bool:
    return automation_window.is_open(datetime.now().astimezone(), _automation_window())


def _automation_hours_payload() -> AutomationHoursResponse:
    window = _automation_window()
    return AutomationHoursResponse(
        hours=automation_window.format_window(window) if window else None,
        open_now=automation_window.is_open(datetime.now().astimezone(), window),
    )


@app.get("/api/automation/hours", response_model=AutomationHoursResponse)
async def get_automation_hours():
    return _automation_hours_payload()


@app.put("/api/automation/hours", response_model=AutomationHoursResponse)
async def update_automation_hours(body: AutomationHoursRequest):
    raw = (body.hours or "").strip()
    if raw and not automation_window.is_valid_window_text(raw):
        raise HTTPException(
            status_code=422,
            detail="时段格式不对，请用 HH-HH，例如 09-18 或 23-07；留空表示不限制。",
        )
    window = automation_window.parse_window(raw)
    db.set_setting(
        automation_window.SETTING_KEY,
        automation_window.format_window(window) if window else "",
    )
    return _automation_hours_payload()


_AUTOMATION_LABELS = {"site_check": "指纹检测", "warmup": "养号", "evolution": "进化实验"}


def _automation_activity() -> AutomationStatusResponse:
    """Which automation is running right now, for the panel's indicator.

    Evolution is checked first: its cycles drive the site-check job
    internally, and the cycle is the meaningful unit to display.
    """
    if _evolution_busy():
        return AutomationStatusResponse(
            active=True, kind="evolution", label=_AUTOMATION_LABELS["evolution"],
            profile_id=_evolution_current.get("profile_id"),
            profile_name=_evolution_current.get("profile_name"),
        )
    if _warmup_busy():
        return AutomationStatusResponse(
            active=True, kind="warmup", label=_AUTOMATION_LABELS["warmup"],
            profile_id=_warmup_current.get("profile_id"),
            profile_name=_warmup_current.get("profile_name"),
        )
    if site_check_job.busy:
        snap = site_check_job.snapshot()
        return AutomationStatusResponse(
            active=True, kind="site_check", label=_AUTOMATION_LABELS["site_check"],
            profile_id=snap.get("profile_id"),
            profile_name=snap.get("profile_name"),
        )
    return AutomationStatusResponse()


@app.get("/api/automation/status", response_model=AutomationStatusResponse)
async def get_automation_status():
    return _automation_activity()


# ── Warm-up （养号） scheduler ────────────────────────────────────────────────

WARMUP_FIRST_CHECK_SECONDS = 240
WARMUP_CHECK_SECONDS = 15 * 60
_warmup_current: dict[str, Any] = {"task": None, "profile_id": None, "profile_name": None}


def _record_warmup(rec: dict) -> None:
    db.record_warmup_run(
        rec["profile_id"],
        started_at=rec["started_at"],
        finished_at=rec["finished_at"],
        duration_s=rec["duration_s"],
        pages_visited=rec["pages_visited"],
        status=rec["status"],
        reason=rec["reason"],
        detail=rec["detail"],
    )


def _approved_script_plan(
    profile: dict, targets_done: set
) -> tuple[list[dict], str] | None:
    """Today's plan from the profile's approved AI script batch, if any.

    Any failure — no batch, malformed rows, storage hiccup — returns None
    and the run falls back to the template pool, exactly as before AI
    scripts existed. AI plans are an enhancement, never a dependency.
    """
    try:
        batch = db.get_approved_warmup_batch(profile["id"])
        return warmup_script.select_plan(
            batch,
            on_date=datetime.now().astimezone().date(),
            targets_done=targets_done,
        )
    except Exception:
        logger.exception("Approved script lookup failed for %s", profile.get("id"))
        return None


def _start_warmup_task(profile: dict, targets_done: set) -> bool:
    if not evolution.AUTOMATION_LOCK.try_acquire("warmup"):
        return False
    selected = _approved_script_plan(profile, targets_done)
    plan_override, script_id = selected if selected else (None, None)

    async def _run() -> None:
        try:
            await warmup.run_warmup(
                profile,
                browser_mgr=browser_mgr,
                record_run=_record_warmup,
                targets_done=targets_done,
                plan_override=plan_override,
                script_id=script_id,
            )
        finally:
            evolution.AUTOMATION_LOCK.release("warmup")

    task = asyncio.create_task(_run())
    _warmup_current.update(
        task=task, profile_id=profile["id"], profile_name=profile.get("name")
    )
    return True


def _warmup_busy() -> bool:
    task = _warmup_current.get("task")
    return task is not None and not task.done()


def _record_warmup_window_deferred(profile: dict, recent: list, now: datetime) -> None:
    """Leave one deferred marker per outside-window stretch.

    The marker is a skipped run, not an attempt: the cadence math below
    ignores it, so the first in-window tick runs the warm-up right away
    instead of three hours after the window opens.
    """
    if recent and (recent[0].get("detail") or {}).get("deferred") == "automation_hours":
        return
    window = _automation_window()
    if window is None:
        return
    stamp = now.isoformat(timespec="seconds")
    _record_warmup({
        "profile_id": profile["id"],
        "started_at": stamp,
        "finished_at": stamp,
        "duration_s": 0.0,
        "pages_visited": 0,
        "status": "skipped",
        "reason": f"不在自动化允许时段内（{automation_window.describe_window(window)}），本轮推迟",
        "detail": {"deferred": "automation_hours", "targets": [], "urls": []},
    })


def _visible_cloak_running() -> bool:
    return any(
        getattr(r, "browser_engine", "cloakbrowser") == "cloakbrowser"
        and not getattr(r, "headless", False)
        and getattr(r, "uses_pro_seat", True)
        for r in browser_mgr.running.values()
    )


WARMUP_MAX_DAILY_FAILURES = 2


async def _warmup_tick() -> None:
    if _warmup_busy() or _visible_cloak_running():
        return
    now = datetime.now().astimezone()
    today = warmup.start_of_today(now)
    for profile in await asyncio.to_thread(db.list_profiles):
        if not profile.get("warmup_enabled"):
            continue
        profile_id = profile["id"]
        runs_today = await asyncio.to_thread(
            db.count_warmup_runs_since, profile_id, today, status="ok"
        )
        recent = await asyncio.to_thread(db.list_warmup_runs, profile_id, 50)
        todays_attempts = [
            r for r in recent
            if (r.get("started_at") or "") >= today
            and (r.get("detail") or {}).get("deferred") != "automation_hours"
        ]
        failed_today = sum(1 for r in todays_attempts if r.get("status") == "failed")
        if failed_today >= WARMUP_MAX_DAILY_FAILURES:
            # Circuit breaker: stop hammering a dead proxy port every 3 hours all day
            # and let healthy profiles behind it take their turn.
            continue
        last_run_at = None
        for run in recent:
            # Window-deferred markers are not attempts; they must not
            # push the cadence clock forward.
            if (run.get("detail") or {}).get("deferred") == "automation_hours":
                continue
            try:
                last_run_at = datetime.fromisoformat(str(run["started_at"]))
            except (ValueError, KeyError):
                last_run_at = None
            break
        if not warmup.is_due(profile, runs_today=runs_today, last_run_at=last_run_at, now=now):
            continue
        if not _automation_window_open():
            _record_warmup_window_deferred(profile, recent, now)
            continue
        todays = [r for r in recent if (r.get("started_at") or "") >= today]
        if _start_warmup_task(profile, warmup.targets_done_today(todays)):
            return  # one profile at a time


async def _warmup_loop() -> None:
    await asyncio.sleep(WARMUP_FIRST_CHECK_SECONDS)
    while True:
        try:
            await _warmup_tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Warm-up scheduler tick failed")
        await asyncio.sleep(WARMUP_CHECK_SECONDS)


@app.get("/api/warmup/targets")
async def list_warmup_targets():
    return warmup.catalog_public()


@app.get("/api/profiles/{profile_id}/warmup")
async def get_profile_warmup(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    stats = await asyncio.to_thread(db.warmup_stats, profile_id)
    runs = await asyncio.to_thread(db.list_warmup_runs, profile_id, 20)
    return {
        "enabled": bool(profile.get("warmup_enabled")),
        "daily_max": int(profile.get("warmup_daily_max") or 1),
        "targets": profile.get("warmup_targets") or [],
        "age": warmup.identity_age(profile, stats, now=datetime.now().astimezone()),
        "runs": runs,
        "warming": _warmup_busy() and _warmup_current.get("profile_id") == profile_id,
    }


@app.post("/api/profiles/{profile_id}/warmup/run")
async def run_profile_warmup_now(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    if _warmup_busy():
        raise HTTPException(status_code=409, detail="已经有一个画像在养号中，请等它结束。")
    now = datetime.now().astimezone()
    today = warmup.start_of_today(now)
    recent = await asyncio.to_thread(db.list_warmup_runs, profile_id, 50)
    todays = [r for r in recent if (r.get("started_at") or "") >= today]
    if not _start_warmup_task(profile, warmup.targets_done_today(todays)):
        raise HTTPException(
            status_code=409,
            detail=f"另一个自动化（{evolution.AUTOMATION_LOCK.owner}）正在运行，请等它结束。",
        )
    return {"ok": True, "started": True}


# ── AI warm-up scripts (AI 养号编排） ─────────────────────────────────────────
#
# Generation is user-triggered and offline: the LLM writes intent scripts,
# trusted code compiles them (warmup_script), a human approves a batch,
# and only then does plan selection (_approved_script_plan) pick them up.

_script_gen_tasks: dict[str, asyncio.Task] = {}
_script_gen_status: dict[str, dict[str, Any]] = {}


def _script_generating(profile_id: str) -> bool:
    task = _script_gen_tasks.get(profile_id)
    return task is not None and not task.done()


def _script_step_public(step: dict) -> dict:
    platform = step.get("platform")
    entry = warmup.TARGET_CATALOG.get(platform) if isinstance(platform, str) else None
    return {
        "kind": step.get("kind"),
        "platform": platform,
        "platform_name": entry["name"] if entry else None,
        "search_query": step.get("search_query"),
        "dwell": step.get("dwell") or "medium",
        "follow_link": bool(step.get("follow_link")),
    }


def _script_batches_public(rows: list[dict]) -> list[dict]:
    batches: list[dict] = []
    by_id: dict[str, dict] = {}
    statuses: dict[str, set] = {}
    for row in rows:
        batch = by_id.get(row["batch_id"])
        if batch is None:
            batch = {
                "batch_id": row["batch_id"],
                "created_at": row["created_at"],
                "status": row["status"],
                "model": row.get("model"),
                "persona": row.get("persona"),
                "scripts": [],
            }
            by_id[row["batch_id"]] = batch
            statuses[row["batch_id"]] = set()
            batches.append(batch)
        statuses[row["batch_id"]].add(row["status"])
        batch["scripts"].append({
            "id": row["id"],
            "theme": row.get("theme") or "",
            "steps": [_script_step_public(s) for s in row.get("steps") or []],
        })
    for batch in batches:
        seen = statuses[batch["batch_id"]]
        for status in ("draft", "approved", "rejected", "archived"):
            if status in seen:
                batch["status"] = status
                break
    return batches


@app.get("/api/profiles/{profile_id}/warmup/scripts")
async def list_profile_warmup_scripts(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    rows = await asyncio.to_thread(db.list_warmup_scripts, profile_id)
    return {
        "llm_configured": llm_client.read_config(db.get_setting) is not None,
        "generating": _script_generating(profile_id),
        "last_generation": _script_gen_status.get(profile_id),
        "batches": _script_batches_public(rows),
    }


@app.post("/api/profiles/{profile_id}/warmup/scripts/generate")
async def generate_profile_warmup_scripts(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    if llm_client.read_config(db.get_setting) is None:
        raise HTTPException(
            status_code=400,
            detail="尚未配置 LLM：请先在设置里填写接口地址、模型和 API 密钥。",
        )
    if _script_generating(profile_id):
        raise HTTPException(status_code=409, detail="这个画像的剧本正在生成中，请稍候。")

    async def _generate() -> None:
        try:
            result = await llm_client.generate_batch(profile, get_setting=db.get_setting)
            batch_id = str(uuid.uuid4())
            await asyncio.to_thread(
                db.create_warmup_script_batch,
                profile_id,
                batch_id=batch_id,
                model=result["model"],
                persona=result["persona"],
                scripts=result["scripts"],
            )
            _script_gen_status[profile_id] = {
                "status": "done",
                "batch_id": batch_id,
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "error": None,
            }
        except Exception as exc:
            _script_gen_status[profile_id] = {
                "status": "error",
                "batch_id": None,
                "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "error": str(exc)[:300],
            }
            logger.info("Warm-up script generation failed for %s: %s", profile_id, exc)

    _script_gen_tasks[profile_id] = asyncio.create_task(_generate())
    return {"ok": True, "started": True}


@app.post("/api/profiles/{profile_id}/warmup/scripts/batches/{batch_id}/approve")
async def approve_profile_warmup_script_batch(profile_id: str, batch_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    changed = await asyncio.to_thread(
        db.set_warmup_batch_status, profile_id, batch_id, "approved"
    )
    if not changed:
        raise HTTPException(status_code=404, detail="没有找到待审的该批次剧本。")
    return {"ok": True, "batch_id": batch_id, "status": "approved", "count": changed}


@app.post("/api/profiles/{profile_id}/warmup/scripts/batches/{batch_id}/reject")
async def reject_profile_warmup_script_batch(profile_id: str, batch_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    changed = await asyncio.to_thread(
        db.set_warmup_batch_status, profile_id, batch_id, "rejected"
    )
    if not changed:
        raise HTTPException(status_code=404, detail="没有找到待审的该批次剧本。")
    return {"ok": True, "batch_id": batch_id, "status": "rejected", "count": changed}


# ── LLM settings (AI 功能共用，BYOK) ──────────────────────────────────────────


@app.get("/api/settings/llm")
async def get_llm_settings():
    return llm_client.config_status(db.get_setting)


@app.put("/api/settings/llm")
async def update_llm_settings(body: LlmSettingsModel):
    llm_client.save_config(
        db.set_setting,
        base_url=body.base_url,
        model=body.model,
        api_key=body.api_key,
        executor_model=body.executor_model,
        executor_effort=body.executor_effort,
        clear_api_key=body.clear_api_key,
    )
    return llm_client.config_status(db.get_setting)


# ── Mail (邮箱：给 agent 发地址、收验证码) ─────────────────────────────────────


def _mail_http_error(exc: mailbox.MailError) -> HTTPException:
    if isinstance(exc, mailbox.MailNotConfiguredError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, mailbox.MailServerError):
        return HTTPException(status_code=502, detail=f"邮箱服务器：{exc}")
    return HTTPException(status_code=400, detail=str(exc))


def _mail_client() -> mailbox.CloudMailClient:
    try:
        return mailbox.client_for(db.get_setting)
    except mailbox.MailError as exc:
        raise _mail_http_error(exc) from exc


def _known_mail_address(address: str) -> dict:
    record = db.get_mail_address(address.strip())
    if record is None:
        raise HTTPException(status_code=404, detail=f"{address} 不是 Manager 发出的地址：先在「邮箱」页或用 mail_get_address 创建")
    return record


@app.get("/api/settings/mail")
async def get_mail_settings():
    return mailbox.config_status(db.get_setting)


@app.put("/api/settings/mail")
async def update_mail_settings(body: MailSettingsModel):
    mailbox.save_config(
        db.set_setting,
        base_url=body.base_url,
        admin_email=body.admin_email,
        password=body.password,
        clear_password=body.clear_password,
        domains=body.domains,
    )
    return mailbox.config_status(db.get_setting)


@app.post("/api/mail/check")
async def check_mail_server():
    """Log in with the saved admin account and list the server's domains."""
    try:
        return await _mail_client().check()
    except mailbox.MailError as exc:
        raise _mail_http_error(exc) from exc


@app.get("/api/mail/addresses")
async def list_mail_addresses(profile_id: str | None = None):
    return db.list_mail_addresses(profile_id)


@app.post("/api/mail/addresses", status_code=201)
async def create_mail_address(body: MailAddressCreate):
    if body.profile_id and not db.get_profile(body.profile_id):
        raise HTTPException(status_code=404, detail="Profile not found")
    client = _mail_client()
    try:
        domain = await mailbox.choose_domain(client, body.domain)
        chosen = mailbox.validate_local_part(body.local_part) if body.local_part else None
        for _attempt in range(5):
            address = f"{chosen or mailbox.random_local_part()}@{domain}"
            if db.get_mail_address(address):
                if chosen:
                    raise mailbox.MailError(f"{address} 已经发出过了")
                continue
            try:
                await client.create_address(address)
            except mailbox.MailServerError as exc:
                taken = any(word in str(exc).lower() for word in ("存在", "exist", "占用"))
                if chosen or not taken:
                    raise
                continue
            return db.add_mail_address(address, body.profile_id)
        raise mailbox.MailError("连续几个随机地址都被占用了，请再试一次或自己指定前缀")
    except mailbox.MailError as exc:
        raise _mail_http_error(exc) from exc


@app.delete("/api/mail/addresses/{address}")
async def forget_mail_address(address: str):
    """Forget an address here; the mailbox on the server is left alone."""
    if not db.delete_mail_address(address):
        raise HTTPException(status_code=404, detail="没有这个地址")
    return {"ok": True}


@app.get("/api/mail/messages")
async def list_mail_messages(address: str, limit: int = 20):
    record = _known_mail_address(address)
    try:
        messages = await _mail_client().messages(record["address"], limit=limit)
    except mailbox.MailError as exc:
        raise _mail_http_error(exc) from exc
    return {"address": record["address"], "last_delivered_id": record["last_delivered_id"], "messages": messages}


@app.post("/api/mail/wait")
async def wait_for_mail(body: MailWaitRequest):
    """Long-poll for a new message to an address; the code and link come extracted."""
    record = _known_mail_address(body.address)
    try:
        message = await mailbox.wait_for_message(
            _mail_client(),
            record["address"],
            after_id=0 if body.include_delivered else int(record["last_delivered_id"] or 0),
            timeout=body.timeout_s,
            from_contains=body.from_contains.strip(),
            subject_contains=body.subject_contains.strip(),
        )
    except mailbox.MailError as exc:
        raise _mail_http_error(exc) from exc
    if message is None:
        return {"found": False, "address": record["address"], "waited_s": body.timeout_s}
    db.set_mail_delivered(record["address"], message["id"])
    return {"found": True, "address": record["address"], "message": message}


# ── MCP bridge (stdio MCP 接口） ─────────────────────────────────────────────
# The bridge (backend/mcp_server.py) is a separate process the user's MCP
# client launches; it reads its mode here and reports every tool call to the
# audit endpoint below. The default tier is the unrestricted one: this is a
# single-user local tool, so agents get everything unless the user narrows it.

MCP_MODE_SETTING_KEY = "mcp.mode"
MCP_MODES = ("off", "read-only", "full", "automation")
MCP_DEFAULT_MODE = "automation"


def _mcp_mode() -> str:
    mode = db.get_setting(MCP_MODE_SETTING_KEY)
    return mode if mode in MCP_MODES else MCP_DEFAULT_MODE


@app.get("/api/settings/mcp", response_model=McpSettingsModel)
async def get_mcp_settings():
    return McpSettingsModel(mode=_mcp_mode())


@app.put("/api/settings/mcp", response_model=McpSettingsModel)
async def update_mcp_settings(body: McpSettingsModel):
    db.set_setting(MCP_MODE_SETTING_KEY, body.mode)
    return McpSettingsModel(mode=body.mode)


UI_PREFERENCES_SETTING_KEY = "ui.preferences"


@app.get("/api/settings/ui", response_model=UiPreferencesModel)
async def get_ui_preferences():
    raw = db.get_setting(UI_PREFERENCES_SETTING_KEY)
    if raw:
        try:
            return UiPreferencesModel.model_validate_json(raw)
        except ValueError:
            logger.warning("Ignoring unreadable UI preferences: %r", raw[:200])
    return UiPreferencesModel()


@app.put("/api/settings/ui", response_model=UiPreferencesModel)
async def update_ui_preferences(body: UiPreferencesModel):
    db.set_setting(UI_PREFERENCES_SETTING_KEY, body.model_dump_json())
    return body


@app.post("/api/client-logs", response_model=ClientLogResult)
async def receive_client_logs(body: ClientLogBatch):
    accepted, dropped = client_logs.write_entries([entry.model_dump() for entry in body.entries])
    return ClientLogResult(accepted=accepted, dropped=dropped)


@app.post("/api/mcp/audit", status_code=201)
async def create_mcp_audit(body: McpAuditIn):
    audit_id = await asyncio.to_thread(
        db.record_mcp_audit,
        client_name=body.client_name,
        client_version=body.client_version,
        tool=body.tool,
        args_summary=body.args_summary,
        ok=body.ok,
        reason=body.reason,
        duration_ms=body.duration_ms,
    )
    return {"id": audit_id, "ok": True}


@app.get("/api/mcp/audit", response_model=list[McpAuditResponse])
async def list_mcp_audit(limit: int = 100):
    return await asyncio.to_thread(db.list_mcp_audit, limit)


# ── Self-adversarial evolution （自对抗进化闭环） ──────────────────────────────
#
# Detection failures are attributed to Manager-layer knobs, each candidate
# is proven on a disposable clone, and only wins reach the real profile —
# as proposals the user approves. Experiments never mutate real profiles.

EVOLUTION_FIRST_CHECK_SECONDS = 300
EVOLUTION_CHECK_SECONDS = 30 * 60
_evolution_current: dict[str, Any] = {"task": None, "profile_id": None, "profile_name": None}


def _evolution_busy() -> bool:
    task = _evolution_current.get("task")
    return task is not None and not task.done()


def _automation_truth() -> str | None:
    """Which browser automation is actually running (the lock's ground truth)."""
    if site_check_job.busy:
        return "site_check"
    if _warmup_busy():
        return "warmup"
    if _evolution_busy():
        return "evolution"
    return None


evolution.AUTOMATION_LOCK.truth = _automation_truth


async def _evo_run_check(profile: dict) -> evolution.CheckOutcome:
    profile_id = profile["id"]
    if profile_id in browser_mgr.running or profile_id in browser_mgr._launching:
        return evolution.CheckOutcome(None, "画像正在运行，请先关闭")
    started = site_check_job.start(
        profile, browser_mgr=browser_mgr, data_dir=db.DATA_DIR,
        environment=_site_check_environment,
    )
    if not started:
        return evolution.CheckOutcome(None, "已有检测在进行")
    if site_check_job._task is not None:
        await site_check_job._task
    state = site_check_job.snapshot()
    if state.get("phase") == "failed":
        return evolution.CheckOutcome(None, state.get("error") or "检测失败")
    report_id = state.get("report_id")
    if not report_id:
        return evolution.CheckOutcome(None, "检测没有生成报告")
    report = await asyncio.to_thread(site_checks.load_report, db.DATA_DIR, report_id)
    return evolution.CheckOutcome(report)


_CLONE_COPY_FIELDS = (
    "browser_engine", "device_profile", "fingerprint_seed", "proxy", "proxy_connection_mode", "relay_id", "proxy_id", "timezone", "locale",
    "platform", "user_agent", "screen_width", "screen_height", "gpu_vendor", "gpu_renderer",
    "hardware_concurrency", "device_memory", "humanize", "human_preset", "headless", "geoip",
    "clipboard_sync", "color_scheme", "group_name", "account_platform",
    "launch_args", "fingerprint_options",
)
# cookies_json is deliberately absent: a clone only runs the detection
# battery, which never needs the account's login cookies, and copying them
# would put live sessions into a throwaway profile driven by automation.


def _evo_make_clone(source: dict) -> dict:
    """A disposable twin of the source profile — same seed, same persona —
    so a clone experiment isolates the one knob being tested."""
    fields = {key: source.get(key) for key in _CLONE_COPY_FIELDS}
    fields["proxy_connection_mode"] = source.get("proxy_connection_mode", "direct")
    fields["name"] = f"{source.get('name') or '画像'} · 进化实验"
    fields["disposable"] = 1
    fields["startup_urls"] = []
    fields["notes"] = "自对抗进化实验克隆：实验结束自动焚毁，不要手动使用。"
    return db.create_profile(**fields)


def _evo_apply_change(profile: dict, candidate: evolution.Candidate) -> dict:
    kwargs = evolution.update_kwargs(profile, candidate.knob, candidate.to_value)
    return db.update_profile(profile["id"], **kwargs) or profile


async def _evo_burn(profile: dict) -> None:
    await _burn_profile_now(profile)


def _evo_record_log(entry: dict) -> str:
    row = db.record_evolution_log(
        profile_id=entry.get("profile_id"),
        profile_name=entry.get("profile_name"),
        started_at=entry["started_at"],
        finished_at=entry.get("finished_at"),
        trigger=entry.get("trigger") or "manual",
        outcome=entry.get("outcome") or "running",
        summary=entry.get("summary"),
        detail=entry.get("detail"),
    )
    return row["id"]


def _evo_update_log(log_id: str, fields: dict) -> None:
    db.update_evolution_log(log_id, **fields)


def _evo_file_proposal(payload: dict) -> str:
    row = db.create_evolution_proposal(
        payload["profile_id"],
        profile_name=payload.get("profile_name"),
        knob=payload["knob"],
        label=payload.get("label"),
        from_value=payload.get("from_value"),
        to_value=payload.get("to_value"),
        targets=payload.get("targets") or [],
        evidence=payload.get("evidence"),
    )
    return row["id"]


def _evolution_window_defer() -> str | None:
    """Scheduled-cycle gate: outside the automation hours, defer."""
    window = _automation_window()
    if window is None or automation_window.is_open(datetime.now().astimezone(), window):
        return None
    return f"不在自动化允许时段内（{automation_window.describe_window(window)}），本轮推迟"


def _evolution_engine() -> evolution.EvolutionEngine:
    return evolution.EvolutionEngine(evolution.EngineDeps(
        run_check=_evo_run_check,
        make_clone=_evo_make_clone,
        apply_change=_evo_apply_change,
        burn=_evo_burn,
        record_log=_evo_record_log,
        update_log=_evo_update_log,
        file_proposal=_evo_file_proposal,
    ), scheduled_defer=_evolution_window_defer)


def _start_evolution_task(profile: dict, trigger: str) -> bool:
    if _evolution_busy():
        return False
    task = asyncio.create_task(_evolution_engine().run_cycle(profile, trigger=trigger))
    _evolution_current.update(
        task=task, profile_id=profile["id"], profile_name=profile.get("name"),
    )
    return True


async def _evolution_tick() -> None:
    if _evolution_busy() or evolution.AUTOMATION_LOCK.owner is not None or _visible_cloak_running():
        return
    if not _automation_window_open():
        return
    now = datetime.now().astimezone()
    for profile in await asyncio.to_thread(db.list_profiles):
        if not profile.get("evolution_enabled"):
            continue
        if profile["id"] in browser_mgr.running:
            continue
        last = await asyncio.to_thread(db.last_evolution_cycle_at, profile["id"])
        if not evolution.is_due(profile, last_cycle_at=last, now=now):
            continue
        _start_evolution_task(profile, "scheduled")
        return  # one profile at a time


async def _evolution_loop() -> None:
    await asyncio.sleep(EVOLUTION_FIRST_CHECK_SECONDS)
    while True:
        try:
            await _evolution_tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Evolution scheduler tick failed")
        await asyncio.sleep(EVOLUTION_CHECK_SECONDS)


@app.get("/api/evolution/status", response_model=EvolutionStatusResponse)
async def get_evolution_status():
    busy = _evolution_busy()
    pending = await asyncio.to_thread(db.list_evolution_proposals, status="pending", limit=500)
    return EvolutionStatusResponse(
        busy=busy,
        profile_id=_evolution_current.get("profile_id") if busy else None,
        profile_name=_evolution_current.get("profile_name") if busy else None,
        lock_owner=evolution.AUTOMATION_LOCK.owner,
        pending_proposals=len(pending),
    )


@app.get("/api/evolution/proposals", response_model=list[EvolutionProposalResponse])
async def list_evolution_proposals(status: str | None = None, profile_id: str | None = None):
    return await asyncio.to_thread(
        db.list_evolution_proposals, status=status, profile_id=profile_id
    )


@app.post("/api/evolution/proposals/{proposal_id}/approve", response_model=EvolutionProposalResponse)
async def approve_evolution_proposal(proposal_id: str):
    proposal = db.get_evolution_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="提案不存在")
    if proposal["status"] != "pending":
        raise HTTPException(status_code=409, detail="这条提案已经处理过了")
    profile = db.get_profile(proposal["profile_id"])
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="提案对应的画像已不存在")
    try:
        kwargs = evolution.update_kwargs(profile, proposal["knob"], proposal["to_value"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # The normal profile-update path — the same one the panel's save uses.
    db.update_profile(profile["id"], **kwargs)
    decided = db.decide_evolution_proposal(proposal_id, "applied")
    if not decided:
        raise HTTPException(status_code=409, detail="这条提案已经处理过了")
    return decided


@app.post("/api/evolution/proposals/{proposal_id}/dismiss", response_model=EvolutionProposalResponse)
async def dismiss_evolution_proposal(proposal_id: str):
    proposal = db.get_evolution_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="提案不存在")
    decided = db.decide_evolution_proposal(proposal_id, "dismissed")
    if not decided:
        raise HTTPException(status_code=409, detail="这条提案已经处理过了")
    return decided


@app.get("/api/evolution/logs", response_model=list[EvolutionLogResponse])
async def list_evolution_logs(profile_id: str | None = None, limit: int = 50):
    return await asyncio.to_thread(db.list_evolution_logs, profile_id=profile_id, limit=limit)


@app.post("/api/profiles/{profile_id}/evolution/run")
async def run_profile_evolution_now(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    if _evolution_busy():
        raise HTTPException(status_code=409, detail="已经有一个进化周期在运行，请等它结束。")
    if not _start_evolution_task(profile, "manual"):
        raise HTTPException(status_code=409, detail="已经有一个进化周期在运行，请等它结束。")
    return {"ok": True, "started": True}


def _auto_backup_status() -> AutoBackupStatusResponse:
    settings = auto_backup.read_settings(db.get_setting)
    last_at = db.get_setting(auto_backup.SETTING_LAST_AT)
    due = auto_backup.next_due(settings, last_at)
    return AutoBackupStatusResponse(
        enabled=settings.enabled,
        interval_days=settings.interval_days,
        keep=settings.keep,
        copy_dir=settings.copy_dir,
        default_copy_dir=str(auto_backup.default_copy_dir()),
        last_at=last_at,
        next_due_at=due.isoformat(timespec="seconds") if due else None,
        last_error=db.get_setting(auto_backup.SETTING_LAST_ERROR),
        last_copy=db.get_setting(auto_backup.SETTING_LAST_COPY) or None,
        waiting_for_browsers=_auto_backup_waiting and _browsers_busy(),
    )


@app.get("/api/backups/auto", response_model=AutoBackupStatusResponse)
async def get_auto_backup():
    return _auto_backup_status()


@app.put("/api/backups/auto", response_model=AutoBackupStatusResponse)
async def update_auto_backup(body: AutoBackupSettingsModel):
    copy_dir = (body.copy_dir or "").strip()
    if copy_dir and not Path(copy_dir).expanduser().is_absolute():
        raise HTTPException(status_code=422, detail="备份复制目录要填完整路径，例如 /Users/你的用户名/备份")
    auto_backup.save_settings(db.set_setting, auto_backup.AutoBackupSettings(
        enabled=body.enabled,
        interval_days=body.interval_days,
        keep=body.keep,
        copy_dir=copy_dir or None,
    ))
    return _auto_backup_status()


@app.post("/api/backups/auto/run")
async def run_auto_backup_now():
    _require_no_running_browsers("自动备份")
    try:
        result = await asyncio.to_thread(_run_auto_backup, force=True)
    except backups.BackupError as exc:
        raise _backup_http_error(exc) from exc
    return {"ok": True, **(result or {}), "status": _auto_backup_status().model_dump()}


@app.get("/api/backups")
async def list_backups():
    items = await asyncio.to_thread(backups.list_backups, db.DATA_DIR)
    return {
        "backups": [backups.describe(item) for item in items],
        "location": str(backups.backups_dir(db.DATA_DIR)),
    }


@app.post("/api/backups")
async def create_backup():
    _require_no_running_browsers("完整备份")
    try:
        path = await asyncio.to_thread(backups.create_full_backup, db.DATA_DIR)
    except backups.BackupError as exc:
        raise _backup_http_error(exc) from exc
    item = next(b for b in backups.list_backups(db.DATA_DIR) if b.name == path.name)
    return backups.describe(item)


@app.get("/api/backups/full/{name}/download")
async def download_backup(name: str):
    try:
        path = backups.resolve_backup(db.DATA_DIR, "full", name)
    except backups.BackupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(path, media_type="application/zip", filename=name)


@app.delete("/api/backups/{kind}/{name}")
async def delete_backup(kind: str, name: str):
    try:
        path = backups.resolve_backup(db.DATA_DIR, kind, name)
    except backups.BackupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    path.unlink(missing_ok=True)
    Path(f"{path}-wal").unlink(missing_ok=True)
    Path(f"{path}-shm").unlink(missing_ok=True)
    return {"ok": True}


def _after_restore(result: dict) -> dict:
    secrets_crypto.reset_key_cache()
    # A backup from an older release lacks newer columns; startup migrations
    # only run once, so bring the restored database up to date right away.
    db.init_db()
    profiles = db.list_profiles()
    return {"ok": True, **result, "profiles": len(profiles)}


@app.post("/api/backups/{kind}/{name}/restore")
async def restore_backup(kind: str, name: str):
    _require_no_running_browsers("恢复备份")
    try:
        path = backups.resolve_backup(db.DATA_DIR, kind, name)
        if kind == "full":
            result = await asyncio.to_thread(backups.restore_full_backup, db.DATA_DIR, path)
        else:
            result = await asyncio.to_thread(backups.restore_database_snapshot, db.DATA_DIR, path)
    except backups.BackupError as exc:
        raise _backup_http_error(exc) from exc
    return _after_restore(result)


@app.post("/api/backups/restore-upload")
async def restore_uploaded_backup(request: Request):
    """Restore from a zip sent as the raw request body (no multipart needed)."""
    _require_no_running_browsers("恢复备份")
    backups.backups_dir(db.DATA_DIR).mkdir(parents=True, exist_ok=True)
    upload = backups.backups_dir(db.DATA_DIR) / f"upload-{secrets.token_hex(8)}.zip"
    try:
        with open(upload, "wb") as handle:
            async for chunk in request.stream():
                handle.write(chunk)
        result = await asyncio.to_thread(backups.restore_full_backup, db.DATA_DIR, upload)
    except backups.BackupError as exc:
        raise _backup_http_error(exc) from exc
    finally:
        upload.unlink(missing_ok=True)
    return _after_restore(result)


@app.post("/api/backups/reveal")
async def reveal_backups():
    if not browser_mgr.runtime.is_native:
        raise HTTPException(status_code=409, detail="只有本地版可以打开备份文件夹")
    folder = backups.backups_dir(db.DATA_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    opener = ["explorer", str(folder)] if os.name == "nt" else ["open", str(folder)]
    await asyncio.to_thread(subprocess.run, opener, check=False)
    return {"ok": True, "location": str(folder)}


@app.get("/api/configuration/export")
async def export_configuration():
    return db.export_configuration()


@app.post("/api/configuration/import")
async def import_configuration(payload: dict = Body(...)):
    if browser_mgr.running:
        raise HTTPException(status_code=409, detail="导入配置前请先关闭所有浏览器")
    try:
        return {"ok": True, **db.import_configuration(payload)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ── Launch / Stop ─────────────────────────────────────────────────────────────


async def _preempt_headless_cloak_for_user(exclude_profile_id: str) -> None:
    """Stop any background headless Pro-seat CloakBrowser session so a manual user launch gets the seat."""
    headless_ids = [
        pid
        for pid, r in list(browser_mgr.running.items())
        if pid != exclude_profile_id
        and getattr(r, "browser_engine", "cloakbrowser") == "cloakbrowser"
        and getattr(r, "headless", False)
        and getattr(r, "uses_pro_seat", True)
    ]
    if not headless_ids:
        return
    for holder in (_warmup_current, _evolution_current):
        task = holder.get("task")
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=3.0)
    for pid in headless_ids:
        if pid in browser_mgr.running:
            logger.info("Preempting headless CloakBrowser %s for manual user launch", pid)
            await browser_mgr.stop(pid, reason="自动让位给手动打开的浏览器", profile_closed=True)


@app.get("/api/profiles/{profile_id}/preflight", response_model=PreflightResponse)
async def profile_preflight(profile_id: str, launch_mode: str = "manual"):
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    if browser_mgr.running:
        await browser_mgr.reap_closed_windows()
    mode = "debug" if launch_mode == "debug" else "manual"
    return PreflightResponse(**browser_mgr.preflight(profile, mode))


@app.post("/api/profiles/{profile_id}/launch", response_model=LaunchResponse)
async def launch_profile(
    profile_id: str,
    req: LaunchRequest | None = Body(default=None),
):
    profile = db.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    if browser_mgr.running:
        await browser_mgr.reap_closed_windows()
    if profile_id in browser_mgr.running:
        raise HTTPException(status_code=409, detail="Profile is already running")
    if browser_mgr._browser_engine(profile) == "cloakbrowser" and not bool(profile.get("headless", False)):
        bin_path, _, _ = browser_mgr._resolve_profile_kernel(profile)
        target_uses_pro = ("-pro" in os.fspath(bin_path)) if bin_path is not None else True
        if target_uses_pro:
            await _preempt_headless_cloak_for_user(profile_id)

    try:
        preflight = browser_mgr.preflight(profile, req.launch_mode if req else "manual")
        if not preflight["can_launch"]:
            messages = "\n".join(issue["message"] for issue in preflight["issues"] if issue["severity"] == "error")
            raise HTTPException(status_code=409, detail=f"启动前检查未通过：{messages}")
        running = await browser_mgr.launch(
            profile,
            launch_mode=(req.launch_mode if req else "manual"),
        )
    except BrowserLaunchError as exc:
        db.mark_profile_exit(profile_id, str(exc))
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Failed to launch profile %s: %s", profile_id, exc)
        if isinstance(exc, HTTPException):
            raise exc
        raise HTTPException(status_code=500, detail="Failed to launch browser")

    db.mark_profile_opened(profile_id, running.proxy_geo)

    return LaunchResponse(
        profile_id=profile_id,
        status="running",
        runtime_mode=browser_mgr.runtime.runtime_mode,
        viewer_mode=browser_mgr.runtime.viewer_mode,
        vnc_ws_port=running.ws_port,
        display=f":{running.display}" if running.display is not None else None,
        cdp_url=(
            f"/api/profiles/{profile_id}/cdp"
            if running.cdp_port is not None
            else None
        ),
        browser_engine=running.browser_engine,
        launch_mode=running.launch_mode,
    )


@app.post("/api/profiles/{profile_id}/stop")
async def stop_profile(profile_id: str):
    if profile_id not in browser_mgr.running:
        raise HTTPException(status_code=404, detail="Profile is not running")
    await browser_mgr.stop(profile_id)
    agent_leases.clear_profile(profile_id)
    agent_pages.forget(profile_id)
    return {"ok": True}


@app.get("/api/profiles/{profile_id}/status", response_model=ProfileStatusResponse)
async def get_profile_status(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    status = browser_mgr.get_status(profile_id, profile)
    if status.get("status") == "running":
        status["agent_lease"] = agent_leases.describe(profile_id)
    return ProfileStatusResponse(**status)


async def _pull_cookies_or_409(profile_id: str) -> list[dict]:
    """Live cookies for the pull/export endpoints, with readable failures."""
    try:
        return await browser_mgr.pull_profile_cookies(profile_id)
    except CookiePullError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Cookie pull failed for %s: %s", profile_id, exc)
        raise HTTPException(status_code=500, detail="读取 Cookie 失败") from exc


@app.post("/api/profiles/{profile_id}/cookies/pull", response_model=CookiePullResponse)
async def pull_profile_cookies(profile_id: str):
    """Read the running browser's current cookies back into the edit form.

    The stored profile config is deliberately NOT updated here: the panel
    fills the form with the result, and saving stays an explicit user act.
    """
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    cookies = await _pull_cookies_or_409(profile_id)
    return CookiePullResponse(
        cookies=cookies,
        cookies_json=json.dumps(cookies, ensure_ascii=False, indent=2),
        count=len(cookies),
    )


def _cookie_export_filename(profile_name: str | None, extension: str) -> str:
    raw = (profile_name or "").strip()
    safe = "".join(ch if (ch.isalnum() or ch in "-_ ") else "_" for ch in raw).strip()
    return f"{safe or 'profile'}-cookies.{extension}"


@app.get("/api/profiles/{profile_id}/cookies/export")
async def export_profile_cookies(profile_id: str, format: str = "json"):
    """Download the running browser's cookies as JSON or a cookies.txt."""
    profile = db.get_profile(profile_id)
    if not profile or profile.get("deleted_at"):
        raise HTTPException(status_code=404, detail="Profile not found")
    fmt = format.strip().lower()
    if fmt not in {"json", "netscape"}:
        raise HTTPException(status_code=422, detail="format 只支持 json 或 netscape")
    cookies = await _pull_cookies_or_409(profile_id)
    if fmt == "json":
        body, media_type, extension = to_cookie_editor_json(cookies), "application/json", "json"
    else:
        body, media_type, extension = to_netscape(cookies), "text/plain; charset=utf-8", "txt"
    filename = _cookie_export_filename(profile.get("name"), extension)
    ascii_fallback = filename.encode("ascii", "ignore").decode() or f"profile-cookies.{extension}"
    disposition = (
        f'attachment; filename="{ascii_fallback}"; '
        f"filename*=UTF-8''{quote(filename)}"
    )
    return Response(content=body, media_type=media_type, headers={"Content-Disposition": disposition})


# ── Cookie pull-back channel for manual (no-CDP) launches ───────────────────
# Spoken only by the profile's own local extension, which carries the
# per-launch token the Manager embedded in it. Deliberately outside /api/:
# the launched browser has no panel session, and the token is the credential.


@app.get("/ext/cookie-pull/{profile_id}/pending", include_in_schema=False)
async def cookie_pull_pending(profile_id: str, request: Request):
    """The extension's poll: is a cookie pull waiting for this profile?"""
    _require_local(request)
    token = request.headers.get("x-profile-token")
    return {"request_id": browser_mgr.cookie_pulls.pending_request(profile_id, token)}


@app.post("/ext/cookie-pull/{profile_id}/result", include_in_schema=False)
async def cookie_pull_result(profile_id: str, request: Request, raw: dict = Body(...)):
    """The extension's post-back: the cookies for a pending pull."""
    _require_local(request)
    token = request.headers.get("x-profile-token")
    accepted = browser_mgr.cookie_pulls.submit_result(
        profile_id,
        token,
        raw.get("request_id"),
        raw.get("cookies"),
    )
    if not accepted:
        raise HTTPException(status_code=403, detail="导回请求无效或已过期")
    return {"ok": True}


@app.get("/ext/cookie-pull/{profile_id}/bootstrap", include_in_schema=False)
async def cookie_pull_bootstrap(profile_id: str, request: Request):
    """Single-use in-memory cookie bootstrap for the profile's MV3 importer."""
    _require_local(request)
    token = request.headers.get("x-profile-token")
    if not browser_mgr.cookie_pulls.token_valid(profile_id, token):
        raise HTTPException(status_code=403, detail="无效的运行令牌")
    payload = browser_mgr.cookie_pulls.consume_bootstrap(profile_id, token)
    if payload is None:
        return {"cookies_payload": None, "vault_cookies": []}
    return payload


@app.post("/ext/cookie-pull/{profile_id}/autosave", include_in_schema=False)
async def cookie_pull_autosave(profile_id: str, request: Request, raw: dict = Body(...)):
    """Background live-cookie vault backup from the profile's own extension."""
    _require_local(request)
    token = request.headers.get("x-profile-token")
    if not browser_mgr.cookie_pulls.token_valid(profile_id, token):
        raise HTTPException(status_code=403, detail="无效的运行令牌")
    if raw.get("explicit_clear") is True:
        db.clear_cookie_vault(profile_id)
        return {"ok": True, "saved": 0, "cleared": True}
    raw_cookies = raw.get("cookies")
    if not isinstance(raw_cookies, list):
        return {"ok": True, "saved": 0}
    cookies = extension_cookies_to_profile(raw_cookies)
    now_ts = time.time()
    persistent = [
        c for c in cookies
        if not c.get("session")
        and isinstance((exp := c.get("expirationDate", c.get("expires"))), (int, float))
        and float(exp) > now_ts
    ]
    if persistent:
        db.save_cookie_vault(profile_id, json.dumps(persistent, ensure_ascii=False))
    return {"ok": True, "saved": len(persistent)}


@app.get("/api/profiles/{profile_id}/fingerprint-report")
async def get_fingerprint_report(profile_id: str):
    profile = db.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    if profile_id not in browser_mgr.running:
        raise HTTPException(status_code=409, detail="请先启动浏览器，再运行指纹自检")
    try:
        return await browser_mgr.fingerprint_report(profile)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Fingerprint report failed for %s: %s", profile_id, exc)
        raise HTTPException(status_code=500, detail="指纹自检失败") from exc


@app.post("/profile/{profile_id}/fingerprint-report", include_in_schema=False)
async def receive_passive_fingerprint_report(
    profile_id: str,
    request: Request,
    raw: dict = Body(...),
):
    """Receive a same-origin report from a browser launched without CDP."""
    _require_local(request)
    profile = db.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")
    if await browser_mgr.wait_until_running(profile_id) is None:
        raise HTTPException(status_code=409, detail="Profile is not running")
    try:
        return browser_mgr.record_fingerprint_report(profile, raw, collection="passive")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# Links at the bottom of a profile's start page: every detection site the
# fingerprint check uses, plus the cloud consoles the user works in.
START_PAGE_LINK_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "指纹检测网站",
        tuple((site.name, site.url) for site in site_checks.SITES)
        + (("Whoer", "https://whoer.net/"), ("BrowserLeaks", "https://browserleaks.com/")),
    ),
    (
        "云平台",
        (
            ("阿里云国际", "https://www.alibabacloud.com/"),
            ("亚马逊云 AWS", "https://aws.amazon.com/"),
            ("谷歌云 Google Cloud", "https://cloud.google.com/"),
        ),
    ),
)


def _start_page_links_html(*, same_window: bool = False) -> str:
    sections = []
    target_attr = "" if same_window else ' target="_blank" rel="noreferrer"'
    for title, links in START_PAGE_LINK_GROUPS:
        anchors = "\n".join(
            f'        <a href="{html.escape(url)}"{target_attr}>{html.escape(name)}</a>'
            for name, url in links
        )
        sections.append(
            f'    <section class="links">\n      <h2>{html.escape(title)}</h2>\n'
            f'      <div class="actions">\n{anchors}\n      </div>\n    </section>'
        )
    return "\n".join(sections)


@app.get("/profile/{profile_id}/start", response_class=HTMLResponse, include_in_schema=False)
async def profile_start_page(profile_id: str, request: Request):
    """Show proxy and browser time details when a native profile opens."""
    _require_local(request)
    profile = db.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    running = await browser_mgr.wait_until_running(profile_id)
    geo = running.proxy_geo if running and running.proxy_geo else {}
    effective_timezone = (
        running.effective_timezone if running else None
    ) or profile.get("timezone") or geo.get("timezone") or "未设置"
    effective_locale = (
        running.effective_locale if running else None
    ) or profile.get("locale") or geo.get("suggested_locale") or "未设置"

    profile_name = html.escape(str(profile.get("name") or "未命名画像"))
    ip = html.escape(str(geo.get("ip") or "未获取"))
    location = html.escape(
        " / ".join(
            str(value)
            for value in (geo.get("country"), geo.get("region"), geo.get("city"))
            if value
        )
        or "地区信息未获取"
    )
    ip_timezone = html.escape(str(geo.get("timezone") or "未获取"))
    browser_timezone = html.escape(str(effective_timezone))
    browser_locale = html.escape(str(effective_locale))
    raw_engine = str(running.browser_engine if running else profile.get("browser_engine") or "auto")
    browser_engine = html.escape(raw_engine)
    proxy_state = "已配置" if profile.get("proxy") else "直连（本地网络）"
    status = "运行中" if running else "未启动"
    source = html.escape(str(geo.get("source") or "Manager"))
    diagnostic_script = DIAGNOSTIC_SCRIPT.strip()
    report_url = json.dumps(f"/profile/{profile_id}/fingerprint-report")
    network_probe_url = json.dumps(
        os.environ.get("CLOAKBROWSER_NETWORK_PROBE_URL")
        or DEFAULT_NETWORK_PROBE_URL
    )
    links_html = _start_page_links_html()

    return HTMLResponse(
        f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{profile_name} · CloakBrowser 起始页</title>
  <style>
    :root {{
      color-scheme: dark;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: #101417;
      color: #edf2f4;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-width: 320px;
      background: #101417;
    }}
    main {{ width: min(1120px, calc(100% - 40px)); margin: 0 auto; padding: 48px 0 64px; }}
    header {{ display: flex; align-items: flex-end; justify-content: space-between; gap: 24px; margin-bottom: 28px; }}
    .eyebrow {{ color: #76e4a3; font-size: 13px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; }}
    h1 {{ margin: 8px 0 0; font-size: clamp(30px, 5vw, 56px); line-height: 1; }}
    .subtitle {{ margin: 12px 0 0; color: #9aa8ad; }}
    .status {{ border: 1px solid rgba(118, 228, 163, .32); border-radius: 999px; color: #76e4a3; padding: 8px 12px; white-space: nowrap; font-size: 13px; }}
    .hero, .panel {{ border: 1px solid #293338; background: #192023; border-radius: 10px; }}
    .hero {{ padding: 28px; margin-bottom: 16px; }}
    .label {{ color: #9aa8ad; font-size: 13px; }}
    .ip {{ margin: 8px 0; color: #76e4a3; font-size: clamp(34px, 7vw, 72px); font-weight: 750; }}
    .location {{ color: #dce5e8; font-size: 16px; }}
    .grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }}
    .panel {{ padding: 20px; }}
    .panel h2 {{ margin: 0 0 16px; font-size: 16px; }}
    dl {{ display: grid; grid-template-columns: minmax(120px, .7fr) minmax(0, 1.3fr); gap: 12px 16px; margin: 0; }}
    dt {{ color: #8c9aa0; font-size: 13px; }}
    dd {{ margin: 0; color: #f2f6f7; overflow-wrap: anywhere; }}
    .muted {{ color: #8c9aa0; font-size: 12px; margin-top: 12px; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 24px; }}
    .links {{ margin-top: 24px; }}
    .links h2 {{ margin: 0; color: #9aa8ad; font-size: 13px; font-weight: 600; }}
    .links .actions {{ margin-top: 10px; }}
    a {{ border: 1px solid #3a494f; border-radius: 7px; color: #dce5e8; padding: 10px 14px; text-decoration: none; font-size: 13px; }}
    a:hover {{ border-color: #76e4a3; color: #76e4a3; }}
    @media (max-width: 700px) {{
      main {{ width: min(100% - 24px, 1120px); padding-top: 28px; }}
      header {{ align-items: flex-start; flex-direction: column; }}
      .grid {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <div class="eyebrow">CloakBrowser Manager</div>
        <h1>{profile_name}</h1>
        <p class="subtitle">启动信息页：先确认代理出口、浏览器时区和语言是否和代理地区一致。System 时区不会被修改。</p>
      </div>
      <div class="status">{html.escape(status)}</div>
    </header>

    <section class="hero">
      <div class="label">代理出口 IP</div>
      <div class="ip">{ip}</div>
      <div class="location">{location}</div>
      <div class="muted">IP 信息来源：{source}</div>
    </section>

    <div class="grid">
      <section class="panel">
        <h2>IP 地区与浏览器设置</h2>
        <dl>
          <dt>IP 时区</dt><dd>{ip_timezone}</dd>
          <dt>浏览器时区</dt><dd id="browser-timezone">{browser_timezone}</dd>
          <dt>浏览器语言</dt><dd id="browser-locale">{browser_locale}</dd>
          <dt>浏览器引擎</dt><dd>{browser_engine}</dd>
          <dt>代理状态</dt><dd>{proxy_state}</dd>
        </dl>
      </section>

      <section class="panel">
        <h2>当前浏览器实际信息</h2>
        <dl>
          <dt>浏览器时间</dt><dd id="browser-time">读取中...</dd>
          <dt>语言列表</dt><dd id="browser-languages">读取中...</dd>
          <dt>屏幕尺寸</dt><dd id="screen-size">读取中...</dd>
          <dt>页面视口</dt><dd id="viewport-size">读取中...</dd>
          <dt>设备像素比</dt><dd id="device-scale">读取中...</dd>
          <dt>启动自检</dt><dd id="fingerprint-check">采集中...</dd>
        </dl>
      </section>
    </div>

{links_html}

    <div class="actions">
      <a href="/">返回 Manager</a>
    </div>
  </main>
  <script>
    window.__CLOAK_NETWORK_PROBE_URL = {network_probe_url};
    const updateBrowserValues = () => {{
      document.querySelector("#browser-time").textContent = new Date().toString();
      document.querySelector("#browser-timezone").textContent =
        Intl.DateTimeFormat().resolvedOptions().timeZone || "未读取";
      document.querySelector("#browser-locale").textContent =
        navigator.language || "未读取";
      document.querySelector("#browser-languages").textContent =
        (navigator.languages || []).join(", ") || "未读取";
      document.querySelector("#screen-size").textContent =
        `${{screen.width}} × ${{screen.height}}`;
      document.querySelector("#viewport-size").textContent =
        `${{window.innerWidth}} × ${{window.innerHeight}}`;
      document.querySelector("#device-scale").textContent =
        String(window.devicePixelRatio || 1);
    }};
    updateBrowserValues();
    window.setInterval(updateBrowserValues, 1000);

    const collectFingerprint = {diagnostic_script};
    const submitFingerprintReport = async () => {{
      const statusNode = document.querySelector("#fingerprint-check");
      try {{
        const raw = await collectFingerprint();
        const response = await fetch({report_url}, {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify(raw),
        }});
        const result = await response.json();
        if (!response.ok) throw new Error(result.detail || "自检提交失败");
        const analysis = result.analysis;
        statusNode.textContent = analysis.status === "pass"
          ? `通过 · ${{analysis.score}} 分`
          : `${{analysis.status === "fail" ? "未通过" : "有警告"}} · ${{analysis.score}} 分`;
        statusNode.style.color = analysis.status === "pass" ? "#76e4a3" : "#f6c177";
      }} catch (error) {{
        statusNode.textContent = `采集失败：${{String(error)}}`;
        statusNode.style.color = "#ff8a8a";
      }}
    }};
    // Restored macOS windows may need a moment to settle before their geometry
    // is observable by the page. Report after the native launch normalizer runs.
    window.setTimeout(() => {{ void submitFingerprintReport(); }}, 1000);
  </script>
</body>
</html>"""
    )


# ── System Status ─────────────────────────────────────────────────────────────


@app.get("/api/status", response_model=StatusResponse)
async def get_system_status():
    wk_supported, wk_reason = webkit_ios_support(host_os=browser_mgr.runtime.host_os)
    return StatusResponse(
        running_count=len(browser_mgr.running),
        app_version=desktop_app_version(),
        binary_version=get_effective_chromium_version(),
        profiles_total=db.count_profiles(),
        host_os=browser_mgr.runtime.host_os,
        host_arch=detect_host_arch(),
        rosetta=is_rosetta_translated(),
        webkit_ios_supported=wk_supported,
        webkit_ios_reason=wk_reason,
        runtime_mode=browser_mgr.runtime.runtime_mode,
        viewer_mode=browser_mgr.runtime.viewer_mode,
        host_screen=list(primary_screen_size() or []) or None,
        data_newer_than_app=db.data_is_newer_than_program(),
    )


@app.post("/api/update", response_model=ManagerUpdateResponse)
async def update_manager():
    try:
        result = await asyncio.to_thread(update_from_git, PROJECT_ROOT)
        payload = dict(result.__dict__)
        if desktop_app.is_frozen():
            kw = desktop_app.asset_keyword()
            payload["asset_keyword"] = kw
            dl = payload.get("download_url")
            if isinstance(dl, str) and dl:
                payload["asset_matched"] = kw.lower() in dl.lower()
            elif payload.get("after") and desktop_app.is_newer(payload.get("after"), payload.get("before")):
                payload["asset_matched"] = False
        return ManagerUpdateResponse(**payload)
    except UpdateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Manager update failed")
        raise HTTPException(status_code=500, detail=f"升级失败：{exc}") from exc


def _kernel_settings() -> kernel.KernelSettings:
    return kernel.read_settings(db.get_setting)


def _kernel_overview_response() -> KernelOverviewResponse:
    info = kernel.overview(_kernel_settings())
    return KernelOverviewResponse(
        **{
            **dataclasses.asdict(info),
            "license": {
                **dataclasses.asdict(info.license),
                "can_pin": info.license.can_pin,
                "key_stored": kernel.license_key_stored(),
            },
        },
        running_count=len(browser_mgr.running),
    )


_seat_cache_lock = asyncio.Lock()
_seat_cache: dict[str, Any] = {
    "mono": 0.0,
    "seq": -1,
    "cloud": None,
    "releasing": False,
}


@app.get("/api/license/seat", response_model=LicenseSeatStatusResponse)
async def get_license_seat_status(force: bool = False):
    """Real-time CloakBrowser seat availability combining local running windows and cloud lease."""
    if browser_mgr.running:
        await browser_mgr.reap_closed_windows()

    now_mono = time.monotonic()
    seq = getattr(browser_mgr, "seat_change_seq", 0)
    recent_watch = (
        (now_mono - getattr(browser_mgr, "last_cloak_close_mono", 0.0) < 30.0)
        or (now_mono - getattr(browser_mgr, "last_seat_denial_mono", 0.0) < 260.0)
    )
    async with _seat_cache_lock:
        age = now_mono - float(_seat_cache["mono"] or 0.0)
        ttl = 2.8 if (_seat_cache["releasing"] or recent_watch) else 30.0
        need_fetch = (
            _seat_cache["cloud"] is None
            or _seat_cache["seq"] != seq
            or age >= ttl
            or (force and age >= 1.2)
        )
        if need_fetch:
            try:
                cloud = await asyncio.to_thread(kernel.query_cloud_seats)
            except Exception as exc:
                logger.debug("License seat lookup failed: %s", exc)
                cloud = {
                    "tier": "unknown",
                    "plan": None,
                    "active": None,
                    "limit": None,
                    "cloud_state": "unreachable",
                    "reason": None,
                }
            _seat_cache["cloud"] = cloud
            _seat_cache["mono"] = time.monotonic()
            _seat_cache["seq"] = getattr(browser_mgr, "seat_change_seq", 0)
        else:
            cloud = _seat_cache["cloud"]

    raw_tier = str(cloud.get("tier") or "unknown")
    tier: Any = raw_tier if raw_tier in {"none", "free", "paid", "invalid", "unknown"} else "unknown"
    plan = cloud.get("plan")
    active = cloud.get("active") if isinstance(cloud.get("active"), int) else None
    limit = cloud.get("limit") if isinstance(cloud.get("limit"), int) else None
    cloud_state = str(cloud.get("cloud_state") or "unknown")

    local_visible = [
        r for r in browser_mgr.running.values()
        if getattr(r, "browser_engine", "cloakbrowser") == "cloakbrowser"
        and not getattr(r, "headless", False)
        and getattr(r, "uses_pro_seat", True)
    ]
    local_headless = [
        r for r in browser_mgr.running.values()
        if getattr(r, "browser_engine", "cloakbrowser") == "cloakbrowser"
        and getattr(r, "headless", False)
        and getattr(r, "uses_pro_seat", True)
    ]
    local_running_count = len(local_visible)
    local_headless_count = len(local_headless)

    if tier == "none":
        _seat_cache["releasing"] = False
        return LicenseSeatStatusResponse(
            tier="none",
            plan=plan,
            active=local_running_count,
            limit=None,
            local_running=local_running_count,
            local_headless=local_headless_count,
            releasing=False,
            can_open_now=True,
            state="keyless",
            label="开源内核 · 不限窗口数",
            detail="当前使用无并发名额限制的开源内核，可随时同时打开多个窗口。",
        )

    if local_running_count > 0:
        _seat_cache["releasing"] = False
        eff_active = max(local_running_count, active or 0)
        if limit is not None and local_running_count >= limit:
            holder_profile = db.get_profile(local_visible[0].profile_id)
            holder_name = (holder_profile or {}).get("name") or local_visible[0].profile_id[:8]
            return LicenseSeatStatusResponse(
                tier=tier,
                plan=plan,
                active=eff_active,
                limit=limit,
                local_running=local_running_count,
                local_headless=local_headless_count,
                releasing=False,
                can_open_now=False,
                state="occupied_local",
                label=f"名额占用 {local_running_count}/{limit} · {holder_name}",
                detail="关闭当前浏览器窗口后名额会立即释放；也可以直接点击新浏览器的「打开 → 接力打开」一键关旧开新。",
            )
        cap_text = f"{eff_active}/{limit}" if limit is not None else f"{eff_active}"
        return LicenseSeatStatusResponse(
            tier=tier,
            plan=plan,
            active=eff_active,
            limit=limit,
            local_running=local_running_count,
            local_headless=local_headless_count,
            releasing=False,
            can_open_now=True,
            state="ready",
            label=f"名额可用 {cap_text} · 可继续开窗",
            detail="当前授权还有剩余并发名额，可以直接继续打开新窗口。",
        )

    if local_headless_count > 0:
        _seat_cache["releasing"] = False
        eff_active = max(local_headless_count, active or 0)
        cap_text = f"{eff_active}/{limit}" if limit is not None else f"{eff_active}"
        return LicenseSeatStatusResponse(
            tier=tier,
            plan=plan,
            active=eff_active,
            limit=limit,
            local_running=0,
            local_headless=local_headless_count,
            releasing=False,
            can_open_now=True,
            state="occupied_headless",
            label=f"后台任务借用名额 {cap_text} · 点打开自动让位",
            detail="后台静默养号或检测正在运行；你点击任意浏览器的「打开」时，后台任务会自动让位并立即开窗。",
        )

    if cloud_state == "ok" and limit is not None and active is not None and active >= limit:
        _seat_cache["releasing"] = True
        return LicenseSeatStatusResponse(
            tier=tier,
            plan=plan,
            active=active,
            limit=limit,
            local_running=0,
            local_headless=0,
            releasing=True,
            can_open_now=False,
            state="releasing_cloud",
            label=f"云端名额释放中 {active}/{limit} · 自动检测中…",
            detail="本地窗口已全部关闭，正在等待 CloakBrowser 云端归还名额（每 3 秒自动检测，指示灯变绿即可立即打开新窗口）。",
        )

    _seat_cache["releasing"] = False
    if cloud_state == "ok":
        cap_text = f" {active if active is not None else 0}/{limit}" if limit is not None else ""
        return LicenseSeatStatusResponse(
            tier=tier,
            plan=plan,
            active=active if active is not None else 0,
            limit=limit,
            local_running=0,
            local_headless=0,
            releasing=False,
            can_open_now=True,
            state="ready",
            label=f"名额空闲{cap_text} · 可立即开窗",
            detail="本地与云端授权名额均已空闲，现在点击任意浏览器即可立即打开。",
        )

    return LicenseSeatStatusResponse(
        tier=tier,
        plan=plan,
        active=active,
        limit=limit,
        local_running=0,
        local_headless=0,
        releasing=False,
        can_open_now=True,
        state="unknown",
        label="本地名额空闲 · 可打开窗口",
        detail="本地没有任何运行中的浏览器；暂未连上授权服务器读取云端计数。",
    )


@app.get("/api/kernel", response_model=KernelOverviewResponse)
async def get_kernel_overview():
    try:
        return await asyncio.to_thread(_kernel_overview_response)
    except Exception as exc:
        logger.exception("Kernel overview failed")
        raise HTTPException(status_code=502, detail=f"读取内核信息失败：{exc}") from exc


@app.post("/api/kernel/check", response_model=KernelCheckResponse)
async def check_kernel_update():
    try:
        return KernelCheckResponse(**await asyncio.to_thread(kernel.check_latest, _kernel_settings()))
    except kernel.KernelError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Kernel update check failed")
        raise HTTPException(status_code=502, detail=f"检查内核版本失败：{exc}") from exc


@app.put("/api/kernel/settings", response_model=KernelOverviewResponse)
async def update_kernel_settings(body: KernelSettingsModel):
    try:
        license_state = await asyncio.to_thread(kernel.resolve_license)
        pinned = kernel.validate_pin(body.pinned_version, license_state)
    except kernel.KernelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    settings = kernel.KernelSettings(
        auto_update=body.auto_update,
        release_channel=body.release_channel,
        pinned_version=pinned,
    )
    db.set_setting(kernel.SETTING_AUTO_UPDATE, "true" if settings.auto_update else "false")
    db.set_setting(kernel.SETTING_RELEASE_CHANNEL, settings.release_channel)
    if settings.pinned_version:
        db.set_setting(kernel.SETTING_PINNED_VERSION, settings.pinned_version)
    else:
        db.delete_setting(kernel.SETTING_PINNED_VERSION)
    kernel.apply_settings(settings)
    return await asyncio.to_thread(_kernel_overview_response)


@app.post("/api/kernel/license", response_model=KernelOverviewResponse)
async def save_kernel_license_key(body: KernelLicenseKeyRequest):
    """Save a CloakBrowser license key where the wrapper resolves it.

    The key is only ever written to the wrapper's license.key file; it is
    never logged or echoed back. An invalid key rolls back (see kernel.py).
    """
    try:
        await asyncio.to_thread(kernel.save_license_key, body.license_key)
    except kernel.KernelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    browser_mgr.clear_retired_pro_kernels()
    browser_mgr._note_cloak_seat_event()
    return await asyncio.to_thread(_kernel_overview_response)


@app.delete("/api/kernel/license", response_model=KernelOverviewResponse)
async def remove_kernel_license_key():
    try:
        await asyncio.to_thread(kernel.remove_license_key)
    except kernel.KernelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    browser_mgr.clear_retired_pro_kernels()
    browser_mgr._note_cloak_seat_event()
    return await asyncio.to_thread(_kernel_overview_response)


@app.delete("/api/kernel/versions/{name}")
async def delete_kernel_version(name: str):
    if browser_mgr.running:
        raise HTTPException(status_code=409, detail="请先关闭所有运行中的浏览器，再删除旧内核。")
    try:
        freed = await asyncio.to_thread(kernel.delete_kernel, name)
    except kernel.KernelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "freed_bytes": freed}


@app.post("/api/kernel/upgrade-profiles", response_model=KernelUpgradeProfilesResponse)
async def upgrade_kernel_profiles(req: KernelUpgradeProfilesRequest | None = None):
    payload = req or KernelUpgradeProfilesRequest()
    running_ids = set(browser_mgr.running.keys())
    try:
        result = await asyncio.to_thread(
            kernel.upgrade_bound_profiles,
            from_version=payload.from_version,
            target_version=payload.target_version,
            running_profile_ids=running_ids,
        )
    except kernel.KernelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    overview = await asyncio.to_thread(_kernel_overview_response)
    return KernelUpgradeProfilesResponse(**result, overview=overview)


@app.post("/api/kernel/update", response_model=BrowserUpdateResponse)
@app.post("/api/browser/update", response_model=BrowserUpdateResponse)
async def update_browser_binary():
    """Check/download the CloakBrowser binary this license launches."""
    try:
        result = await asyncio.to_thread(kernel.update, _kernel_settings())
        return BrowserUpdateResponse(ok=True, **result)
    except Exception as exc:
        logger.exception("CloakBrowser binary update failed")
        raise HTTPException(status_code=502, detail=f"浏览器内核检查失败：{exc}") from exc


# The whole "check proxy" lookup; each request in it has its own cap too.
PROXY_TEST_SECONDS = 30.0


@app.post("/api/proxy/test", response_model=ProxyTestResponse)
async def test_proxy(req: ProxyTestRequest):
    return await _test_proxy(req)


async def _test_proxy(req: ProxyTestRequest, *, include_quality: bool = True):
    started_at = time.monotonic()
    raw_proxy = (req.proxy or "").strip()
    proxy = None
    if raw_proxy:
        try:
            proxy = _normalize_proxy(raw_proxy)
            _validate_proxy(proxy)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"代理格式无效：{exc}") from exc

    try:
        relay = db.validate_profile_route(proxy, req.proxy_connection_mode, req.relay_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    xray_process = None
    proxy_bridge = None
    effective_proxy = proxy
    test_dir = db.DATA_DIR / "proxy-tests" / secrets.token_hex(8)
    try:
        if relay:
            xray_process = await start_xray_proxy(
                proxy, user_data_dir=test_dir, data_dir=browser_mgr.runtime.data_dir,
                relay_link=relay["proxy"],
            )
            effective_proxy = xray_process.browser_proxy
        elif is_xray_link(proxy):
            xray_process = await start_xray_proxy(
                proxy,
                user_data_dir=test_dir,
                data_dir=browser_mgr.runtime.data_dir,
            )
            effective_proxy = xray_process.browser_proxy
        elif proxy and urlparse(proxy).scheme == "socks5" and (
            urlparse(proxy).username or urlparse(proxy).password
        ):
            proxy_bridge = HttpProxyBridge(proxy)
            effective_proxy = await proxy_bridge.start()
        # A few-second health check first: a dead proxy is reported with the
        # step that failed instead of after every lookup has timed out.
        probe_target = effective_proxy if xray_process is not None else proxy
        if probe_target:
            probe = await asyncio.to_thread(probe_proxy, probe_target)
            if not probe.ok:
                raise HTTPException(status_code=400, detail=f"代理不可用：{probe.message}")
        data = await asyncio.wait_for(fetch_proxy_geo(effective_proxy), PROXY_TEST_SECONDS)
        data["connection_mode"] = "proxy" if effective_proxy else "direct"
        data["proxy_connection_mode"] = req.proxy_connection_mode
        data["relay_name"] = relay["name"] if relay else None
        data["elapsed_ms"] = round((time.monotonic() - started_at) * 1000)
        data["handshake_ms"] = round(probe.seconds * 1000) if probe_target else None
        try:
            data["ip_quality"] = await check_ip_quality(effective_proxy, data.get("ip")) if include_quality else None
        except Exception as exc:  # the geo result stands without it
            logger.warning("IP quality check failed: %s", exc)
    except asyncio.TimeoutError as exc:
        label = "代理测试" if proxy else "直连出口检测"
        detail = f"{label}失败：{PROXY_TEST_SECONDS:.0f} 秒内没有响应。"
        if proxy:
            detail += "代理端口能连上却不转发请求时就是这样，通常是代理那一端的出口断了。"
        raise HTTPException(status_code=400, detail=detail) from exc
    except HTTPException:
        raise
    except Exception as exc:
        label = "代理测试" if proxy else "直连出口检测"
        raise HTTPException(status_code=400, detail=f"{label}失败：{exc}") from exc
    finally:
        if proxy_bridge is not None:
            await proxy_bridge.close()
        if xray_process is not None:
            await xray_process.close()
        shutil.rmtree(test_dir, ignore_errors=True)

    return ProxyTestResponse(**data)


# ── Clipboard Relay ──────────────────────────────────────────────────────────

_CLIPBOARD_MAX_READ = 1_048_576  # 1MB cap on GET response

# Track xclip processes per display so we can kill the old one before spawning new
_xclip_procs: dict[int, asyncio.subprocess.Process] = {}


@app.post("/api/profiles/{profile_id}/clipboard")
async def set_clipboard(profile_id: str, body: ClipboardRequest):
    """Push text into the VNC session's X clipboard via xclip."""
    running = browser_mgr.running.get(profile_id)
    if not running:
        raise HTTPException(status_code=404, detail="Profile not running")
    if browser_mgr.runtime.viewer_mode != "vnc" or running.display is None:
        raise HTTPException(
            status_code=409,
            detail="Clipboard relay is available only in Docker/VNC mode",
        )

    import os

    # Kill previous xclip for this display (it stays alive to serve paste)
    old = _xclip_procs.pop(running.display, None)
    if old and old.returncode is None:
        old.kill()
        await old.wait()

    env = {**os.environ, "DISPLAY": f":{running.display}"}
    proc = await asyncio.create_subprocess_exec(
        "xclip", "-selection", "clipboard",
        stdin=asyncio.subprocess.PIPE,
        env=env,
    )
    # xclip reads stdin then stays alive to serve paste requests.
    proc.stdin.write(body.text.encode())  # type: ignore[union-attr]
    await proc.stdin.drain()  # type: ignore[union-attr]
    proc.stdin.close()  # type: ignore[union-attr]

    _xclip_procs[running.display] = proc

    return {"ok": True}


@app.get("/api/profiles/{profile_id}/clipboard")
async def get_clipboard(profile_id: str):
    """Read the VNC session's clipboard.

    Chrome doesn't write to X11 clipboard under KasmVNC, so xclip can't read it.
    Instead, read via Playwright's CDP connection to Chrome (navigator.clipboard.readText).
    Falls back to xclip for non-Chrome clipboard owners.
    """
    running = browser_mgr.running.get(profile_id)
    if not running:
        raise HTTPException(status_code=404, detail="Profile not running")
    if browser_mgr.runtime.viewer_mode != "vnc" or running.display is None:
        raise HTTPException(
            status_code=409,
            detail="Clipboard relay is available only in Docker/VNC mode",
        )

    # Read Chrome's current text selection via Playwright.
    # Chrome's native copy (via VNC Ctrl+C) doesn't write to X11 clipboard
    # and doesn't fire DOM events, so we read the visible selection instead.
    # The init script also captures copy events when they do fire.
    # Check all pages — user may have copied in any tab
    try:
        for page in running.context.pages:
            try:
                text = await page.evaluate("window.__clipboardText || ''")
                if text:
                    return {"text": text[:_CLIPBOARD_MAX_READ]}
            except Exception as exc:
                logger.debug("Clipboard read failed on page: %s", exc)
                continue
    except Exception as exc:
        logger.debug("Playwright clipboard read failed: %s", exc)

    # Fallback: xclip for non-Chrome clipboard owners
    import os

    env = {**os.environ, "DISPLAY": f":{running.display}"}
    proc = await asyncio.create_subprocess_exec(
        "xclip", "-selection", "clipboard", "-o",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"text": ""}

    if proc.returncode != 0:
        return {"text": ""}

    text = stdout[:_CLIPBOARD_MAX_READ].decode("utf-8", errors="replace")
    return {"text": text}


# ── VNC WebSocket Proxy ──────────────────────────────────────────────────────


@app.websocket("/api/profiles/{profile_id}/vnc")
async def vnc_proxy(websocket: WebSocket, profile_id: str):
    """Proxy WebSocket frames between the frontend and a profile's KasmVNC."""
    if not await _check_websocket_origin(websocket):
        return

    running = browser_mgr.running.get(profile_id)
    if not running:
        await websocket.close(code=4004, reason="Profile not running")
        return
    if (
        browser_mgr.runtime.viewer_mode != "vnc"
        or running.display is None
        or running.ws_port is None
    ):
        await websocket.close(code=4005, reason="VNC unavailable in native-window mode")
        return

    # Accept with client's requested subprotocol (if any) — RFC 6455 requires
    # the server must not respond with a subprotocol the client didn't request.
    requested = websocket.scope.get("subprotocols", [])
    subprotocol = "binary" if "binary" in requested else None
    await websocket.accept(subprotocol=subprotocol)

    import websockets

    vnc_url = f"ws://127.0.0.1:{running.ws_port}/websockify"

    try:
        async with websockets.connect(
            vnc_url,
            subprotocols=["binary"],
            origin=f"http://127.0.0.1:{running.ws_port}",
            max_size=None,  # VNC frames can be large (1920x1080 framebuffer)
            ping_interval=None,  # KasmVNC doesn't respond to WS pings
            ping_timeout=None,
            compression=None,  # KasmVNC can't handle permessage-deflate
        ) as vnc_ws:
            logger.info(
                "VNC proxy: connected to KasmVNC for %s (subprotocol=%s)",
                profile_id, vnc_ws.subprotocol,
            )

            # noVNC v1.4 sends extension message types (150=ContinuousUpdates,
            # 248=QEMUKey, etc.) that KasmVNC 1.3.3 doesn't support, causing
            # "unknown message type" → disconnect.
            #
            # noVNC batches multiple RFB messages into a single WebSocket frame,
            # so we must parse the RFB stream to find message boundaries and strip
            # unsupported types before forwarding. Standard client→server types
            # have known fixed sizes (except SetEncodings and ClientCutText which
            # encode their length).

            async def client_to_vnc():
                count = 0
                handshake = 0  # first 3 messages are RFB handshake
                dropped = 0
                try:
                    while True:
                        msg = await websocket.receive()
                        msg_type = msg.get("type", "")
                        if msg_type == "websocket.disconnect":
                            logger.info("VNC proxy [c->v]: client disconnect (code=%s) after %d msgs (%d dropped)", msg.get("code"), count, dropped)
                            break
                        if "bytes" in msg and msg["bytes"]:
                            count += 1
                            data = msg["bytes"]
                            handshake += 1

                            # First 3 messages are RFB handshake — forward as-is
                            if handshake <= 3:
                                logger.debug("VNC handshake #%d: %d bytes hex=%s", handshake, len(data), data[:20].hex())
                                await vnc_ws.send(data)
                                continue

                            # Parse RFB messages and strip unsupported types
                            filtered = _filter_rfb_client_messages(data)
                            if filtered:
                                # Safety: verify first byte is a valid RFB client type
                                if filtered[0] not in _RFB_MSG_SIZE:
                                    logger.error("RFB SAFETY: refusing to send data with invalid first byte=%d hex=%s",
                                                 filtered[0], filtered[:20].hex())
                                    dropped += 1
                                    continue
                                logger.debug("VNC send: %d bytes first_type=%d hex=%s", len(filtered), filtered[0], filtered[:100].hex())
                                await vnc_ws.send(filtered)
                            else:
                                dropped += 1

                        elif "text" in msg and msg["text"]:
                            # noVNC only sends binary frames — text frames are unexpected
                            # and would bypass the RFB filter, so drop them.
                            count += 1
                            logger.warning("VNC proxy [c->v]: DROPPING text frame len=%d (noVNC should only send binary)", len(msg["text"]))
                            dropped += 1
                        else:
                            logger.warning("VNC proxy [c->v]: unhandled msg keys=%s type=%s", list(msg.keys()), msg_type)
                except WebSocketDisconnect as exc:
                    logger.info("VNC proxy [c->v]: WebSocketDisconnect code=%s after %d msgs (%d dropped)", exc.code, count, dropped)
                except Exception as exc:
                    logger.warning("VNC proxy [c->v]: %s: %s (after %d msgs)", type(exc).__name__, exc, count)

            async def vnc_to_client():
                count = 0
                try:
                    async for msg in vnc_ws:
                        count += 1
                        if isinstance(msg, bytes) and len(msg) > 0:
                            msg_type = msg[0]
                            if msg_type == 180:
                                # KasmVNC BinaryClipboard → convert to standard
                                # ServerCutText (type 3) so noVNC can handle it
                                text = _parse_kasmvnc_clipboard(msg)
                                if text:
                                    logger.info("VNC proxy [v->c]: clipboard %d chars", len(text))
                                    await websocket.send_bytes(_build_server_cut_text(text))
                                else:
                                    logger.info("VNC proxy [v->c]: dropped type 180 (no text/plain)")
                                continue
                            await websocket.send_bytes(msg)
                        elif isinstance(msg, bytes):
                            await websocket.send_bytes(msg)
                        else:
                            await websocket.send_text(msg)
                    logger.info("VNC proxy [v->c]: KasmVNC stream ended after %d msgs (close_code=%s)", count, vnc_ws.close_code)
                except WebSocketDisconnect as exc:
                    logger.info("VNC proxy [v->c]: client disconnect code=%s after %d msgs", exc.code, count)
                except Exception as exc:
                    logger.warning("VNC proxy [v->c]: %s: %s (after %d msgs)", type(exc).__name__, exc, count)

            c2v = asyncio.create_task(client_to_vnc(), name="c2v")
            v2c = asyncio.create_task(vnc_to_client(), name="v2c")

            done, pending = await asyncio.wait(
                [c2v, v2c],
                return_when=asyncio.FIRST_COMPLETED,
            )
            finished = [t.get_name() for t in done]
            still_running = [t.get_name() for t in pending]

            # Check if Xvnc is still alive
            vnc_instance = browser_mgr.vnc._allocated.get(running.display)
            xvnc_alive = vnc_instance and vnc_instance.process and vnc_instance.process.poll() is None
            logger.info(
                "VNC proxy: finished=%s pending=%s xvnc_alive=%s display=:%d for %s",
                finished, still_running, xvnc_alive, running.display, profile_id,
            )

            # Dump Xvnc log on disconnect
            import os
            xvnc_log = f"/tmp/xvnc-{running.display}.log"
            if os.path.exists(xvnc_log):
                with open(xvnc_log) as f:
                    log_content = f.read()
                if log_content.strip():
                    for line in log_content.strip().split("\n")[-20:]:
                        logger.info("Xvnc[:%d] %s", running.display, line)

            for task in pending:
                task.cancel()

    except Exception as exc:
        logger.error("VNC proxy connect error for %s: %s: %s", profile_id, type(exc).__name__, exc)
    finally:
        try:
            await websocket.close()
        except Exception as exc:
            logger.debug("VNC proxy: websocket.close() failed: %s", exc)


# ── CDP WebSocket Proxy ──────────────────────────────────────────────────────
# Simple bidirectional passthrough — CDP is standard JSON over WebSocket,
# no protocol translation needed (unlike VNC which requires RFB filtering).


@app.get("/api/profiles/{profile_id}/cdp")
async def cdp_info(profile_id: str):
    """Return CDP connection info. Prevents SPA catch-all from serving index.html."""
    running = browser_mgr.running.get(profile_id)
    if not running:
        raise HTTPException(status_code=404, detail="Profile not running")
    if running.cdp_port is None:
        raise HTTPException(status_code=409, detail="CDP unavailable in manual launch mode")
    return {
        "cdp_url": f"/api/profiles/{profile_id}/cdp",
        "usage": "playwright.chromium.connect_over_cdp('http://<host>/api/profiles/"
        + profile_id + "/cdp')",
    }


@app.get("/api/profiles/{profile_id}/cdp/json/version/")
@app.get("/api/profiles/{profile_id}/cdp/json/version")
async def cdp_json_version(profile_id: str, request: Request):
    """Proxy Chrome's /json/version, rewriting WS URLs to go through our proxy."""
    running = browser_mgr.running.get(profile_id)
    if not running:
        raise HTTPException(status_code=404, detail="Profile not running")
    if running.cdp_port is None:
        raise HTTPException(status_code=409, detail="CDP unavailable in manual launch mode")

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"http://127.0.0.1:{running.cdp_port}/json/version", timeout=5
            )
            data = resp.json()
    except Exception as exc:
        logger.error("CDP proxy: failed to reach Chrome CDP for %s: %s", profile_id, exc)
        raise HTTPException(status_code=502, detail="CDP endpoint unreachable")

    # Rewrite webSocketDebuggerUrl to point through our proxy
    host = request.headers.get("host", "localhost:8080")
    ws_scheme = "wss" if _is_https(request) else "ws"
    data["webSocketDebuggerUrl"] = f"{ws_scheme}://{host}/api/profiles/{profile_id}/cdp"
    return data


@app.get("/api/profiles/{profile_id}/cdp/json/list/")
@app.get("/api/profiles/{profile_id}/cdp/json/list")
@app.get("/api/profiles/{profile_id}/cdp/json/")
@app.get("/api/profiles/{profile_id}/cdp/json")
async def cdp_json_list(profile_id: str, request: Request):
    """Proxy Chrome's /json/list, rewriting WS URLs."""
    running = browser_mgr.running.get(profile_id)
    if not running:
        raise HTTPException(status_code=404, detail="Profile not running")
    if running.cdp_port is None:
        raise HTTPException(status_code=409, detail="CDP unavailable in manual launch mode")

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"http://127.0.0.1:{running.cdp_port}/json/list", timeout=5
            )
            data = resp.json()
    except Exception as exc:
        logger.error("CDP proxy: failed to reach Chrome CDP for %s: %s", profile_id, exc)
        raise HTTPException(status_code=502, detail="CDP endpoint unreachable")

    host = request.headers.get("host", "localhost:8080")
    ws_scheme = "wss" if _is_https(request) else "ws"
    for entry in data:
        if "webSocketDebuggerUrl" in entry:
            ws_path = entry["webSocketDebuggerUrl"].split("/devtools/")[-1]
            entry["webSocketDebuggerUrl"] = (
                f"{ws_scheme}://{host}/api/profiles/{profile_id}/cdp/devtools/{ws_path}"
            )
    return data


async def _proxy_cdp_websocket(
    websocket: WebSocket, target_url: str, label: str, profile_id: str | None = None,
) -> None:
    """Bidirectional WebSocket proxy between a FastAPI client and a CDP target.

    Used by both browser-level and page-level CDP proxy endpoints. With a
    ``profile_id`` the socket is tracked so a takeover can cut it off.
    """
    import websockets

    if profile_id is not None:
        agent_cdp.add(profile_id, websocket)
    try:
        async with websockets.connect(
            target_url, max_size=None, ping_interval=None, ping_timeout=None
        ) as cdp_ws:
            logger.info("%s: connected to %s", label, target_url)

            async def client_to_cdp():
                try:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if "text" in msg and msg["text"]:
                            await cdp_ws.send(msg["text"])
                        elif "bytes" in msg and msg["bytes"]:
                            await cdp_ws.send(msg["bytes"])
                except WebSocketDisconnect:
                    pass
                except Exception as exc:
                    logger.warning("%s [c->cdp]: %s: %s", label, type(exc).__name__, exc)

            async def cdp_to_client():
                try:
                    async for msg in cdp_ws:
                        if isinstance(msg, str):
                            await websocket.send_text(msg)
                        else:
                            await websocket.send_bytes(msg)
                except WebSocketDisconnect:
                    pass
                except Exception as exc:
                    logger.warning("%s [cdp->c]: %s: %s", label, type(exc).__name__, exc)

            c2d = asyncio.create_task(client_to_cdp(), name="c2d")
            d2c = asyncio.create_task(cdp_to_client(), name="d2c")
            done, pending = await asyncio.wait(
                [c2d, d2c], return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            logger.info("%s: disconnected", label)

    except Exception as exc:
        logger.error("%s error: %s", label, exc)
    finally:
        if profile_id is not None:
            agent_cdp.remove(profile_id, websocket)
        try:
            await websocket.close()
        except Exception as exc:
            logger.debug("%s: websocket.close() failed: %s", label, exc)


@app.websocket("/api/profiles/{profile_id}/cdp")
async def cdp_proxy(websocket: WebSocket, profile_id: str):
    """Proxy WebSocket frames between external tools and Chrome's CDP."""
    if not await _check_websocket_origin(websocket):
        return

    running = browser_mgr.running.get(profile_id)
    if not running:
        await websocket.close(code=4004, reason="Profile not running")
        return
    if running.cdp_port is None:
        await websocket.close(code=4005, reason="CDP unavailable in manual launch mode")
        return

    await websocket.accept()

    # Get browser-level CDP WebSocket URL from Chrome
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"http://127.0.0.1:{running.cdp_port}/json/version", timeout=5
            )
            ws_url = resp.json()["webSocketDebuggerUrl"]
    except Exception as exc:
        logger.error("CDP proxy: failed to get WS URL for %s: %s", profile_id, exc)
        await websocket.close(code=4005, reason="CDP not available")
        return

    await _proxy_cdp_websocket(websocket, ws_url, f"CDP proxy [{profile_id}]", profile_id)


@app.websocket("/api/profiles/{profile_id}/cdp/devtools/{path:path}")
async def cdp_page_proxy(websocket: WebSocket, profile_id: str, path: str):
    """Proxy page-specific CDP WebSocket connections (e.g. /devtools/page/GUID)."""
    if not await _check_websocket_origin(websocket):
        return

    running = browser_mgr.running.get(profile_id)
    if not running:
        await websocket.close(code=4004, reason="Profile not running")
        return
    if running.cdp_port is None:
        await websocket.close(code=4005, reason="CDP unavailable in manual launch mode")
        return

    await websocket.accept()

    target_url = f"ws://127.0.0.1:{running.cdp_port}/devtools/{path}"
    await _proxy_cdp_websocket(websocket, target_url, f"CDP page proxy [{profile_id}]", profile_id)


# ── Agent surface (tool API, HTTP MCP, leases, page control, tokens) ──────────

agent_http_mcp = agent_api.install(
    app,
    agent_api.AgentDeps(
        app=app,
        browser_mgr=browser_mgr,
        get_profile=lambda profile_id: db.get_profile(profile_id),
        get_mode=_mcp_mode,
        token_store=agent_token_store,
        leases=agent_leases,
        pages=agent_pages,
        cdp=agent_cdp,
        internal_token=AGENT_INTERNAL_TOKEN,
        auth_required=_auth_required,
    ),
)


vault_api.install(app, lambda profile_id: bool((p := db.get_profile(profile_id)) and not p.get("deleted_at")))


# ── Static Frontend ───────────────────────────────────────────────────────────

def _ui_interface() -> str:
    """"new" or "legacy": which panel "/" opens, from the saved UI preferences."""
    raw = db.get_setting(UI_PREFERENCES_SETTING_KEY)
    if raw:
        try:
            return UiPreferencesModel.model_validate_json(raw).interface
        except ValueError:
            pass
    return "new"


def _spa_page(full_path: str, interface: str = "new") -> Path:
    """The HTML page for a client-side route.

    The redesigned panel is the root page. The previous panel is built as a
    second page under /legacy/ and is also what "/" opens while the saved
    preference says "legacy". When the legacy page was not built, the new one
    is served instead so a stale preference can never leave a blank window.
    """
    legacy_page = FRONTEND_DIR / "legacy" / "index.html"
    wants_legacy = full_path == "legacy" or full_path.startswith("legacy/") or (full_path == "" and interface == "legacy")
    if wants_legacy and legacy_page.is_file():
        return legacy_page
    return FRONTEND_DIR / "index.html"


# Serve React build. Must be AFTER API routes so /api/* isn't caught by the SPA.
if FRONTEND_DIR.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIR / "assets"), name="assets")


# The page must be revalidated: a stale cached index.html keeps loading the
# previous release's bundle after the app is upgraded.
_NO_CACHE = {"Cache-Control": "no-cache"}


@app.get("/{full_path:path}")
async def serve_spa(full_path: str, request: Request):
    """Serve the React panel: every route that is not an API call returns a page."""
    # .well-known/* is probed by MCP / OAuth clients: answering with the panel's HTML
    # makes them think discovery succeeded and fail on parsing, so it must be a plain 404.
    if full_path.startswith(("api/", ".well-known/")) or not FRONTEND_DIR.exists():
        raise HTTPException(status_code=404, detail="Not found")
    if full_path == "next" or full_path.startswith("next/"):
        # The redesigned panel used to live here while it was in preview.
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse("/" + full_path[len("next/"):] + query, status_code=307)
    if full_path:
        # Prevent path traversal: resolve and ensure the target stays inside
        # FRONTEND_DIR. Without this, encoded `..` segments could escape the
        # web root and read arbitrary local files (the route also bypasses
        # the auth middleware because it is not under /api/).
        try:
            file_path = (FRONTEND_DIR / full_path).resolve()
            if not file_path.is_relative_to(FRONTEND_DIR.resolve()):
                raise HTTPException(status_code=404, detail="Not found")
        except (ValueError, HTTPException):
            raise HTTPException(status_code=404, detail="Not found")
        if file_path.exists() and file_path.is_file():
            return FileResponse(file_path, headers=_NO_CACHE if file_path.suffix == ".html" else None)
    interface = _ui_interface() if full_path == "" else "new"
    return FileResponse(_spa_page(full_path, interface), headers=_NO_CACHE)
