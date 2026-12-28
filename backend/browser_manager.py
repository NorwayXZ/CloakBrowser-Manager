"""Launch/stop/track CloakBrowser instances per profile."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from cloakbrowser import launch_persistent_context_async

from .cookie_formats import extension_cookies_to_profile, live_cookies_to_profile
from .cookie_pull import (
    PULL_TIMEOUT_SECONDS,
    CookiePullChannel,
    CookiePullTimeout,
    CookiePullUnavailable,
)
from .fingerprint_options import (
    NOISE_OFF_ARG,
    apply_noise_preference,
    build_fingerprint_option_args,
    geolocation_plan,
    parse_fingerprint_options,
    unsupported_option_labels,
    webrtc_ip_arg,
)
from . import chrome_versions, ios_persona, seed_device, webkit_ios
from .google_isolation import (
    has_persistent_cookies_on_disk,
    has_webkit_persistent_cookies_on_disk,
    inspect_google_cookies,
)
from .host_display import primary_screen_size, primary_visible_frame
from .linkability import parse_proxy_endpoint
from .fingerprint_report import DEFAULT_NETWORK_PROBE_URL, analyze_fingerprint, run_fingerprint_probe
from .cloak_runtime import (
    _cached_binary_version,
    _version_core,
    get_effective_chromium_version,
    read_profile_last_version,
    resolve_cached_kernel_binary,
)
from .proxy_geo import fetch_proxy_geo
from .proxy_probe import probe_proxy

_REAL_FETCH_PROXY_GEO = fetch_proxy_geo
from .database import validate_profile_route
from .proxy_bridge import HttpProxyBridge, Socks5ProxySwitch
from .runtime import (
    RuntimeConfig,
    detect_host_arch,
    is_rosetta_translated,
    macos_major_version,
    resolve_runtime,
    server_port,
    webkit_ios_support,
)
from .session_keeper import (
    profile_files_open,
    remove_session_keeper_extension,
    request_app_quit,
    sync_session_keeper_extension,
    window_name_arg,
)
from .vnc_manager import VNCManager
from .xray_runtime import XrayProcess, is_xray_link, parse_xray_link, start_xray_proxy

logger = logging.getLogger("cloakbrowser.manager.browser")

BROWSER_ENGINE_ENV = "CLOAKBROWSER_MANAGER_ENGINE"
SYSTEM_CHROME_PATH_ENV = "CLOAKBROWSER_SYSTEM_CHROME_PATH"
SESSION_RESTORE_ARG = "--restore-last-session"
# macOS window watch: wait briefly for startup, then poll quickly so closing
# the last window via red ✕ / ⌘W releases the 1-seat Pro license within ~0.6s.
MAC_WINDOW_WATCH_START_SECONDS = 0.3
MAC_WINDOW_WATCH_INTERVAL_SECONDS = 0.3
# How long a macOS/Windows browser asked to quit gets to close its profile
# before it is sent SIGTERM / TerminateProcess.
MAC_GRACEFUL_QUIT_SECONDS = 15.0
WIN_GRACEFUL_QUIT_SECONDS = 15.0
PROCESS_WATCH_POLL_SECONDS = 0.2
# How often a running profile's Preferences are checked for a new first
# language, and how many identical reads in a row count as settled.
LANGUAGE_WATCH_INTERVAL_SECONDS = 2.0
LANGUAGE_WATCH_STABLE_READS = 2
MAC_WINDOW_CLOSED_CHECKS = 2
SYSTEM_CHROME_BASE_ARGS = [
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    SESSION_RESTORE_ARG,
]
# Disconnect macOS CoreLocationProvider in manual/no-CDP mode while keeping
# navigator.permissions.query({name:'geolocation'}) at authentic "prompt".
SAFE_NO_CORELOCATION_FEATURE = "LocationProviderManager:LocationProviderManagerMode/NetworkOnly"
BLANK_PAGE_URLS = {
    "",
    "about:blank",
    "chrome://newtab/",
    "chrome://new-tab-page/",
}
COOKIE_IMPORTER_DIRNAME = "manager-cookie-importer"
MACOS_CHROMIUM_DEFAULTS_DOMAIN = "org.chromium.Chromium"
CLOAKBROWSER_LICENSE_HOST = "cloakbrowser.dev"
CLOAKBROWSER_LICENSE_STARTUP_GRACE = 0.5
# A Pro kernel verifies its license online before it opens the profile; when
# cloakbrowser.dev cannot be reached it shows no window and exits with code
# 78 after ~25 s. macOS manual launches therefore wait until the profile is
# really open (or the process exits) before reporting success.
MAC_STARTUP_OPEN_TIMEOUT_SECONDS = 45.0
MAC_STARTUP_POLL_SECONDS = 0.12
MAC_STARTUP_SETTLE_SECONDS = 0.18
MACOS_LOCALE_HOLD_SECONDS = 0.10
# Route the license check through the profile's proxy when the direct path to
# cloakbrowser.dev is down (kernel switch, Chromium 148+).
LICENSE_THROUGH_PROXY_ARG = "--license-through-proxy"
# Launch-time only (never stored): the screen's real visible area, set when
# the screen follows this computer's display.
VISIBLE_FRAME_KEY = "_visible_frame"
LICENSE_THROUGH_PROXY_MIN_MAJOR = 148
LICENSE_PROBE_TIMEOUT_SECONDS = 4.0
_MACOS_LOCALE_LAUNCH_LOCK = threading.Lock()

LICENSE_EXIT_REASONS = {
    76: "启动失败：授权并发已满，请先关闭其他伪装画像（免费版仅支持 1 个）",
    77: "启动失败：CloakBrowser 授权无效、已过期或缺失",
    78: "启动失败：无法连接 CloakBrowser 授权服务器，请检查网络",
    79: "启动失败：本地授权配置异常，请检查 ~/.cloakbrowser 目录权限",
}


class BrowserLaunchError(RuntimeError):
    """Browser process exited during its startup handshake."""

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code


RETIRED_KERNEL_RECOVERY_WINDOW_SECONDS = 25.0


_LICENSE_HOST_CACHE: tuple[float, bool] | None = None
LICENSE_REACHABLE_TTL_SECONDS = 300.0
LICENSE_UNREACHABLE_TTL_SECONDS = 15.0


def license_host_reachable(timeout: float = LICENSE_PROBE_TIMEOUT_SECONDS) -> bool:
    """Whether cloakbrowser.dev answers on 443 over the direct network path."""
    global _LICENSE_HOST_CACHE
    now = time.monotonic()
    if _LICENSE_HOST_CACHE is not None:
        cached_at, cached_ok = _LICENSE_HOST_CACHE
        ttl = LICENSE_REACHABLE_TTL_SECONDS if cached_ok else LICENSE_UNREACHABLE_TTL_SECONDS
        if (now - cached_at) < ttl:
            return cached_ok

    reachable = False
    try:
        infos = socket.getaddrinfo(CLOAKBROWSER_LICENSE_HOST, 443, type=socket.SOCK_STREAM)
    except OSError:
        _LICENSE_HOST_CACHE = (now, False)
        return False
    for family, socktype, proto, _canonname, address in infos[:4]:
        try:
            with socket.socket(family, socktype, proto) as sock:
                sock.settimeout(timeout)
                sock.connect(address)
                reachable = True
                break
        except OSError:
            continue
    _LICENSE_HOST_CACHE = (time.monotonic(), reachable)
    return reachable


def _version_tuple(version: str | None) -> tuple[int, ...] | None:
    core = _version_core((version or "").strip())
    if not core or not re.fullmatch(r"\d+(?:\.\d+){1,4}", core):
        return None
    return tuple(int(part) for part in core.split("."))


def _retired_pro_kernel_reason(
    kernel_version: str | None,
    *,
    host_reachable: bool | None = None,
) -> str | None:
    """When exit 78 hits an older Pro kernel while cloakbrowser.dev is reachable,
    explain that CloakBrowser retired that older Pro build instead of blaming
    the user's network."""
    bound_core = _version_core((kernel_version or "").strip())
    bound_tuple = _version_tuple(bound_core)
    if not bound_core or bound_tuple is None or bound_tuple[0] < 150:
        return None
    try:
        active_core = _version_core(get_effective_chromium_version())
    except Exception:
        active_core = None
    active_tuple = _version_tuple(active_core)
    if not active_core or active_tuple is None or bound_tuple >= active_tuple:
        return None
    reachable = host_reachable if host_reachable is not None else license_host_reachable(timeout=1.5)
    if not reachable:
        return None
    return (
        f"启动失败：当前环境绑定的旧版 Pro 内核（{bound_core}）已被 CloakBrowser 官方停用（退出码 78）；"
        f"请到「编辑环境」或「设置 › 浏览器内核」一键升级到最新内核（{active_core}），升级会保留登录态和 Cookie"
    )


def _raise_if_exited(
    process: subprocess.Popen[Any],
    *,
    kernel_version: str | None = None,
) -> None:
    returncode = process.poll()
    if isinstance(returncode, int):
        reason = _browser_exit_reason(returncode, kernel_version=kernel_version)
        if returncode == 0:
            reason = "启动失败：浏览器在启动阶段已关闭"
        raise BrowserLaunchError(reason, exit_code=returncode)


def _kernel_major(version: str | None) -> int | None:
    match = re.match(r"(\d+)", version or "")
    return int(match.group(1)) if match else None


class CookiePullError(RuntimeError):
    """A running browser's cookies cannot be read right now; say why."""


def _browser_exit_reason(
    returncode: int | None,
    *,
    kernel_version: str | None = None,
    host_reachable: bool | None = None,
) -> str:
    if returncode in (0, None):
        return "正常关闭"
    if returncode == 78:
        retired = _retired_pro_kernel_reason(kernel_version, host_reachable=host_reachable)
        if retired:
            return retired
    return LICENSE_EXIT_REASONS.get(returncode, f"异常退出（代码 {returncode}）")


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        # Chromium writes its JSON files (Preferences, Local State, Bookmarks)
        # as UTF-8. Reading with the locale default encoding crashes on
        # non-ASCII Windows locales (e.g. GBK on zh-CN): UnicodeDecodeError is
        # not a JSONDecodeError, so it used to escape and fail profile launch.
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Could not read Chrome JSON file %s: %s", path, exc)
        return {}


def _write_json_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def _locale_to_posix(locale: str) -> str:
    return f"{locale.replace('-', '_')}.UTF-8"


def _locale_fallbacks(locale: str) -> list[str]:
    parts = [p for p in locale.replace("_", "-").split("-") if p]
    if not parts:
        return []
    normalized = parts[0].lower()
    if len(parts) > 1:
        normalized = f"{normalized}-{parts[1].upper()}"
    languages = [normalized]
    base = parts[0].lower()
    if base not in languages:
        languages.append(base)
    return languages


LANGUAGES_MARKER = ".cloakbrowser-manager-languages"
_SETTINGS_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,4})?$")


def _languages_written_before(user_data_dir: Path) -> list[str] | None:
    """Languages the Manager itself wrote at the last launch, if recorded."""
    try:
        languages = json.loads((user_data_dir / LANGUAGES_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return [str(language) for language in languages] if isinstance(languages, list) else None


def _web_languages(prefs: dict[str, Any]) -> list[str]:
    intl = prefs.get("intl")
    current = intl.get("accept_languages") if isinstance(intl, dict) else None
    if not isinstance(current, str):
        return []
    return [language.strip() for language in current.split(",") if language.strip()]


def settings_preferred_language(user_data_dir: Path) -> str | None:
    """A language the user moved to the top in the browser's settings page.

    The browser itself only applies it to web pages; the Manager makes the
    whole browser (interface, navigator, Intl) use it from the next launch.
    """
    written_before = _languages_written_before(user_data_dir)
    current = _web_languages(_read_json_file(user_data_dir / "Default" / "Preferences"))
    if written_before is None or not current or current[0] in written_before:
        return None
    return current[0] if _SETTINGS_LANGUAGE_RE.match(current[0]) else None


def first_web_language(user_data_dir: Path) -> str | None:
    """The language at the top of the settings page's list right now."""
    current = _web_languages(_read_json_file(user_data_dir / "Default" / "Preferences"))
    return current[0] if current else None


def language_switch_target(user_data_dir: Path, running_locale: str | None) -> str | None:
    """The language a running browser should restart into, if the user changed
    the first language in its settings page; None when nothing changes."""
    if not running_locale:
        return None
    written_before = _languages_written_before(user_data_dir)
    first = first_web_language(user_data_dir)
    if not written_before or not first:
        return None
    if first in written_before:
        # The profile's own language (exit IP or configured) is first again.
        target = written_before[0]
    elif _SETTINGS_LANGUAGE_RE.match(first):
        target = first
    else:
        return None
    return None if target.lower() == running_locale.lower() else target


def _profile_languages(
    user_data_dir: Path,
    current: list[str],
    locale: str,
    preferred: str | None,
) -> str:
    """The profile's languages, plus any the user added in the settings page.

    The marker remembers which languages the Manager wrote last time, so a
    language the user added (say Chinese as a backup) survives restarts while
    the previous exit IP's languages are replaced. A language the user put
    first stays first.
    """
    primary = _locale_fallbacks(locale)
    written_before = _languages_written_before(user_data_dir)
    added: list[str] = []
    if written_before is not None:
        for language in current:
            if language not in written_before and language not in primary and language not in added:
                added.append(language)
    (user_data_dir / LANGUAGES_MARKER).write_text(json.dumps(primary), encoding="utf-8")
    if preferred and preferred not in primary:
        return ",".join([preferred, *primary, *(language for language in added if language != preferred)])
    return ",".join([*primary, *added])


def _sync_profile_locale(user_data_dir: Path, locale: str | None, *, preferred: str | None = None) -> None:
    """Persist Chrome language preferences so renderer processes follow locale.

    ``locale`` is the profile's own language (exit IP or configured);
    ``preferred`` is a language the user put first in the settings page,
    which then also drives the interface. Languages go only into
    Preferences, never as --accept-lang: that switch pins the list, so
    languages added in the settings page were dropped.
    """
    if not locale or not _locale_fallbacks(locale):
        return

    default_dir = user_data_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)

    prefs_path = default_dir / "Preferences"
    prefs = _read_json_file(prefs_path)
    languages = _profile_languages(user_data_dir, _web_languages(prefs), locale, preferred)
    intl = prefs.setdefault("intl", {})
    if isinstance(intl, dict):
        intl["accept_languages"] = languages
        intl["selected_languages"] = languages
    else:
        prefs["intl"] = {
            "accept_languages": languages,
            "selected_languages": languages,
        }
    # Off for new profiles; a user who turns Google Translate on keeps it.
    translate = prefs.setdefault("translate", {})
    if isinstance(translate, dict):
        translate.setdefault("enabled", False)
    else:
        prefs["translate"] = {"enabled": False}
    _write_json_file(prefs_path, prefs)

    local_state_path = user_data_dir / "Local State"
    local_state = _read_json_file(local_state_path)
    state_intl = local_state.setdefault("intl", {})
    if isinstance(state_intl, dict):
        state_intl["app_locale"] = preferred or locale
    else:
        local_state["intl"] = {"app_locale": preferred or locale}
    _write_json_file(local_state_path, local_state)


GEOLOCATION_BLOCK_MARKER = ".cloakbrowser-manager-geolocation-blocked"


def _sync_geolocation_permission(user_data_dir: Path, *, block: bool) -> None:
    """Block navigator.geolocation by default, or undo a block the Manager set.

    A marker file records that the Manager owns the setting, so a block the
    user chose inside Chrome is never lifted here.
    """
    marker = user_data_dir / GEOLOCATION_BLOCK_MARKER
    if not block and not marker.exists():
        return
    default_dir = user_data_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    prefs_path = default_dir / "Preferences"
    prefs = _read_json_file(prefs_path)
    profile_prefs = prefs.get("profile")
    if not isinstance(profile_prefs, dict):
        profile_prefs = prefs["profile"] = {}
    defaults = profile_prefs.get("default_content_setting_values")
    if not isinstance(defaults, dict):
        defaults = profile_prefs["default_content_setting_values"] = {}
    if block:
        defaults["geolocation"] = 2
        _write_json_file(prefs_path, prefs)
        marker.write_text("1", encoding="utf-8")
    else:
        defaults.pop("geolocation", None)
        _write_json_file(prefs_path, prefs)
        marker.unlink(missing_ok=True)


def _sync_webrtc_policy(user_data_dir: Path) -> None:
    """Prefer proxied WebRTC routes so direct public IPs are not exposed."""
    default_dir = user_data_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    prefs_path = default_dir / "Preferences"
    prefs = _read_json_file(prefs_path)
    webrtc = prefs.setdefault("webrtc", {})
    if isinstance(webrtc, dict):
        webrtc["ip_handling_policy"] = "disable_non_proxied_udp"
        webrtc["multiple_routes_enabled"] = False
        webrtc["nonproxied_udp_enabled"] = False
    else:
        prefs["webrtc"] = {
            "ip_handling_policy": "disable_non_proxied_udp",
            "multiple_routes_enabled": False,
            "nonproxied_udp_enabled": False,
        }
    _write_json_file(prefs_path, prefs)


def _sync_session_restore(user_data_dir: Path) -> None:
    """Keep Chrome's last tabs available when a persistent profile restarts."""
    default_dir = user_data_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    prefs_path = default_dir / "Preferences"
    prefs = _read_json_file(prefs_path)
    session = prefs.setdefault("session", {})
    if isinstance(session, dict):
        session["restore_on_startup"] = 1
    else:
        prefs["session"] = {"restore_on_startup": 1}
    _write_json_file(prefs_path, prefs)


def _sync_native_window_placement(
    user_data_dir: Path,
    width: int,
    height: int,
    *,
    left: int | None = None,
    top: int | None = None,
) -> None:
    """Keep Chromium's saved headed window bounds aligned with the profile screen.

    With ``left``/``top`` (the screen's real visible area) the window is put
    exactly there; otherwise its last position is kept.
    """
    if width <= 0 or height <= 0:
        return

    default_dir = user_data_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    prefs_path = default_dir / "Preferences"
    prefs = _read_json_file(prefs_path)
    browser = prefs.setdefault("browser", {})
    if not isinstance(browser, dict):
        browser = {}
        prefs["browser"] = browser
    placement = browser.setdefault("window_placement", {})
    if not isinstance(placement, dict):
        placement = {}
        browser["window_placement"] = placement

    if left is None:
        left = placement.get("left", 0)
        if not isinstance(left, int):
            left = 0
    if top is None:
        top = placement.get("top", 30)
        if not isinstance(top, int):
            top = 30
    placement.update({
        "left": left,
        "top": top,
        "right": left + width,
        "bottom": top + height,
        "maximized": False,
    })
    _write_json_file(prefs_path, prefs)


def _quarantine_macos_cloak_sync_data(
    user_data_dir: Path,
    last_exit_reason: str | None,
) -> Path | None:
    """Preserve incompatible Chromium sync metadata after a macOS SIGTRAP."""
    if not last_exit_reason or not re.search(r"(?:代码\s*-5|SIGTRAP)", last_exit_reason, re.I):
        return None

    sync_data_dir = user_data_dir / "Default" / "Sync Data"
    if not sync_data_dir.exists():
        return None

    recovery_dir = user_data_dir / ".manager-recovery"
    recovery_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    destination = recovery_dir / f"Sync Data-{stamp}"
    suffix = 1
    while destination.exists():
        destination = recovery_dir / f"Sync Data-{stamp}-{suffix}"
        suffix += 1

    shutil.move(os.fspath(sync_data_dir), os.fspath(destination))
    logger.warning(
        "Quarantined incompatible Chromium sync metadata after macOS SIGTRAP: %s",
        destination,
    )
    return destination


def _parse_profile_cookies(
    raw: str | None,
    *,
    preserve_host_only: bool = False,
) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("Invalid cookies_json ignored: %s", exc)
        return []
    if isinstance(data, dict):
        data = data.get("cookies", [])
    if not isinstance(data, list):
        return []
    cookies: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        value = item.get("value")
        domain = item.get("domain")
        if not isinstance(name, str) or not isinstance(value, str) or not isinstance(domain, str):
            continue
        cookie = dict(item)
        if "expirationDate" in cookie and "expires" not in cookie:
            cookie["expires"] = cookie.pop("expirationDate")
        if not preserve_host_only:
            cookie.pop("hostOnly", None)
        cookies.append(cookie)
    return cookies


_PLAYWRIGHT_SAMESITE_MAP = {
    "strict": "Strict",
    "lax": "Lax",
    "none": "None",
    "no_restriction": "None",
}


def _cookies_for_playwright(raw: str | None) -> list[dict[str, Any]]:
    """Format stored/vault cookies for Playwright ``context.add_cookies``.

    Host-only cookies and ``__Host-`` cookies (RFC 6265bis) MUST be passed with
    ``url=https://<host><path>`` and WITHOUT a ``domain`` key so Chromium does
    not reject ``__Host-GAPS`` / ``__Host-1PLSID`` or widen host-only scope.
    """
    parsed = _parse_profile_cookies(raw, preserve_host_only=True)
    result: list[dict[str, Any]] = []
    for item in parsed:
        name = str(item.get("name") or "")
        value = str(item.get("value") or "")
        raw_domain = str(item.get("domain") or "").strip()
        host = raw_domain.lstrip(".")
        if not name or not host:
            continue
        is_host_prefix = name.startswith("__Host-")
        is_secure_prefix = is_host_prefix or name.startswith("__Secure-")
        is_host_only = bool(item.get("hostOnly")) or is_host_prefix
        raw_path = str(item.get("path") or "/")
        path = "/" if is_host_prefix else (raw_path if raw_path.startswith("/") else f"/{raw_path}")

        entry: dict[str, Any] = {
            "name": name,
            "value": value,
        }
        if is_host_only:
            entry["url"] = f"https://{host}{path}"
        else:
            entry["domain"] = raw_domain
            entry["path"] = path

        samesite_raw = str(item.get("sameSite") or "").strip().lower().replace("-", "_")
        samesite = _PLAYWRIGHT_SAMESITE_MAP.get(samesite_raw)
        if samesite:
            entry["sameSite"] = samesite

        if is_secure_prefix or samesite == "None":
            entry["secure"] = True
        elif "secure" in item:
            entry["secure"] = bool(item.get("secure"))

        if "httpOnly" in item:
            entry["httpOnly"] = bool(item.get("httpOnly"))

        if not item.get("session"):
            exp = item.get("expires")
            if isinstance(exp, (int, float)) and float(exp) > 0:
                entry["expires"] = float(exp)

        result.append(entry)
    return result


def _playwright_cookie_key(cookie: dict[str, Any]) -> tuple[str, str, str]:
    name = str(cookie.get("name") or "")
    url = str(cookie.get("url") or "")
    if url:
        parsed = urlparse(url)
        return (name, f"url:{(parsed.hostname or '').lower()}", parsed.path or "/")
    return (
        name,
        f"dom:{str(cookie.get('domain') or '').lower()}",
        str(cookie.get("path") or "/"),
    )


def _merge_playwright_cookies(
    primary: list[dict[str, Any]],
    fallback: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not fallback:
        return list(primary)
    if not primary:
        return list(fallback)
    seen = {_playwright_cookie_key(c) for c in primary}
    merged = list(primary)
    for cookie in fallback:
        key = _playwright_cookie_key(cookie)
        if key not in seen:
            seen.add(key)
            merged.append(cookie)
    return merged


COOKIE_IMPORTER_WORKER_JS = r"""
const PULL_POLL_MS = 15000;
const AUTOSAVE_DEBOUNCE_MS = 8000;
const EXPLICIT_CLEAR_DEBOUNCE_MS = 400;

let runtimeConfig = null;
let startupReady = false;
let pullInFlight = false;
let autosaveTimer = null;
let explicitClearTimer = null;
let autosaveDisabled = false;
let listenersAttached = false;

const loadRuntimeConfig = async () => {
  try {
    const resp = await fetch(chrome.runtime.getURL("runtime_config.json"), { cache: "no-store" });
    if (!resp || !resp.ok) return runtimeConfig;
    const cfg = await resp.json();
    if (cfg && cfg.apiBase && cfg.profileId && cfg.token) {
      if (runtimeConfig && runtimeConfig.token !== cfg.token) {
        autosaveDisabled = false;
      }
      runtimeConfig = cfg;
    }
  } catch (_) {}
  return runtimeConfig;
};

const normalizeSameSite = (value) => {
  const normalized = String(value || "").toLowerCase().replaceAll("-", "_");
  if (normalized === "strict") return "strict";
  if (normalized === "lax") return "lax";
  if (["none", "no_restriction", "unspecified"].includes(normalized)) {
    return normalized === "none" ? "no_restriction" : normalized;
  }
  return undefined;
};

const cookieDetails = (cookie) => {
  const domain = String(cookie.domain || "").trim();
  const host = domain.replace(/^\./, "");
  const name = String(cookie.name || "");
  if (!host || !name) return null;
  const isHostPrefix = name.startsWith("__Host-");
  const isHostOnly = Boolean(cookie.hostOnly) || isHostPrefix;
  const rawPath = String(cookie.path || "/");
  const path = isHostPrefix ? "/" : (rawPath.startsWith("/") ? rawPath : "/");
  const secure = Boolean(cookie.secure) || isHostPrefix || name.startsWith("__Secure-");
  const details = {
    url: `${secure ? "https" : "http"}://${host}${path}`,
    name,
    value: String(cookie.value || ""),
    path,
    secure,
    httpOnly: Boolean(cookie.httpOnly),
  };
  if (!isHostOnly) details.domain = domain;
  const sameSite = normalizeSameSite(cookie.sameSite);
  if (sameSite) details.sameSite = sameSite;
  const expires = Number(cookie.expires ?? cookie.expirationDate);
  if (Number.isFinite(expires) && expires > 0) details.expirationDate = expires;
  return details;
};

const fetchBootstrap = async (cfg) => {
  if (!cfg) return null;
  const send = (c) => fetch(
    `${c.apiBase}/ext/cookie-pull/${encodeURIComponent(c.profileId)}/bootstrap`,
    {
      method: "GET",
      headers: { "X-Profile-Token": c.token },
      cache: "no-store",
    },
  );
  try {
    let resp = await send(cfg);
    if (resp.status === 401 || resp.status === 403) {
      const refreshed = await loadRuntimeConfig();
      if (refreshed && refreshed.token !== cfg.token) {
        resp = await send(refreshed);
      }
    }
    if (!resp.ok) return null;
    return await resp.json();
  } catch (_) {
    return null;
  }
};

const postAutosave = async (body) => {
  if (autosaveDisabled) return;
  const cfg = runtimeConfig || (await loadRuntimeConfig());
  if (!cfg) return;
  const send = (c) => fetch(
    `${c.apiBase}/ext/cookie-pull/${encodeURIComponent(c.profileId)}/autosave`,
    {
      method: "POST",
      headers: {
        "X-Profile-Token": c.token,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(body),
    },
  );
  try {
    let resp = await send(cfg);
    if (resp.status === 401 || resp.status === 403) {
      const refreshed = await loadRuntimeConfig();
      if (refreshed && refreshed.token !== cfg.token) {
        resp = await send(refreshed);
      }
      if (resp.status === 401 || resp.status === 403) {
        autosaveDisabled = true;
      }
    }
  } catch (_) {}
};

const autosaveVault = async () => {
  if (autosaveDisabled || !startupReady) return;
  const cfg = runtimeConfig || (await loadRuntimeConfig());
  if (!cfg || cfg.portableCookies !== true) return;
  try {
    const all = await chrome.cookies.getAll({});
    const nowSec = Date.now() / 1000;
    const persistent = all.filter((c) => !c.session && Number(c.expirationDate) > nowSec);
    if (persistent.length === 0) return;
    await postAutosave({ cookies: persistent });
  } catch (_) {}
};

const checkExplicitClear = async () => {
  if (autosaveDisabled || !startupReady) return;
  try {
    const all = await chrome.cookies.getAll({});
    const nowSec = Date.now() / 1000;
    const persistent = all.filter((c) => !c.session && Number(c.expirationDate) > nowSec);
    if (persistent.length === 0) {
      await postAutosave({ cookies: [], explicit_clear: true });
    }
  } catch (_) {}
};

const scheduleAutosave = () => {
  if (autosaveDisabled || !runtimeConfig || runtimeConfig.portableCookies !== true) return;
  clearTimeout(autosaveTimer);
  autosaveTimer = setTimeout(() => { void autosaveVault(); }, AUTOSAVE_DEBOUNCE_MS);
};

const scheduleExplicitClearCheck = () => {
  if (autosaveDisabled) return;
  clearTimeout(explicitClearTimer);
  explicitClearTimer = setTimeout(() => { void checkExplicitClear(); }, EXPLICIT_CLEAR_DEBOUNCE_MS);
};

const checkPullRequest = async () => {
  if (pullInFlight) return;
  pullInFlight = true;
  try {
    const cfg = await loadRuntimeConfig();
    if (!cfg) return;
    const headers = { "X-Profile-Token": cfg.token };
    const base = `${cfg.apiBase}/ext/cookie-pull/${encodeURIComponent(cfg.profileId)}`;
    const pendingResponse = await fetch(`${base}/pending`, { headers, cache: "no-store" });
    if (!pendingResponse.ok) return;
    const pending = await pendingResponse.json();
    if (!pending || !pending.request_id) return;
    const cookies = await chrome.cookies.getAll({});
    await fetch(`${base}/result`, {
      method: "POST",
      headers: { ...headers, "Content-Type": "application/json" },
      body: JSON.stringify({ request_id: pending.request_id, cookies }),
    });
  } catch (_) {
    // Manager not reachable yet (or restarting); the next tick retries.
  } finally {
    pullInFlight = false;
  }
};

const attachRuntimeLoops = () => {
  if (listenersAttached) return;
  listenersAttached = true;

  chrome.cookies.onChanged.addListener((changeInfo) => {
    if (changeInfo && changeInfo.removed && changeInfo.cause === "explicit") {
      scheduleExplicitClearCheck();
      return;
    }
    scheduleAutosave();
  });

  const schedulePullPoll = () => {
    setTimeout(() => { void checkPullRequest().then(schedulePullPoll); }, PULL_POLL_MS);
  };
  if (runtimeConfig && runtimeConfig.portableCookies === true) {
    setTimeout(() => { void autosaveVault(); }, AUTOSAVE_DEBOUNCE_MS);
  }
  chrome.alarms.create("cookiePullPoll", { periodInMinutes: 0.5 });
  chrome.alarms.onAlarm.addListener(() => { void checkPullRequest(); });
  void checkPullRequest();
  schedulePullPoll();
};

let initPromise = null;
const importCookies = async () => {
  if (initPromise) return initPromise;
  initPromise = (async () => {
    const cfg = await loadRuntimeConfig();
    if (cfg) {
      const bootstrap = await fetchBootstrap(cfg);
      const payload = bootstrap && bootstrap.cookies_payload;
      if (payload && Array.isArray(payload.cookies) && payload.cookies.length > 0) {
        const state = await chrome.storage.local.get("payloadHash");
        if (state.payloadHash !== payload.hash) {
          let imported = 0;
          let failed = 0;
          for (const cookie of payload.cookies) {
            const details = cookieDetails(cookie);
            if (!details) { failed += 1; continue; }
            try {
              await chrome.cookies.set(details);
              imported += 1;
            } catch (_) {
              failed += 1;
            }
          }
          await chrome.storage.local.set({
            payloadHash: payload.hash,
            imported,
            failed,
            completedAt: new Date().toISOString(),
          });
        }
      }

      const vaultCookies = bootstrap && bootstrap.vault_cookies;
      if (Array.isArray(vaultCookies) && vaultCookies.length > 0) {
        try {
          const live = await chrome.cookies.getAll({});
          const livePersistent = live.filter((c) => !c.session);
          if (livePersistent.length === 0) {
            const nowSec = Date.now() / 1000;
            for (const cookie of vaultCookies) {
              const exp = Number(cookie.expires ?? cookie.expirationDate);
              if (Number.isFinite(exp) && exp > 0 && exp <= nowSec) continue;
              const details = cookieDetails(cookie);
              if (!details) continue;
              try { await chrome.cookies.set(details); } catch (_) {}
            }
          }
        } catch (_) {}
      }
      attachRuntimeLoops();
    }
    startupReady = true;
  })();
  return initPromise;
};

chrome.runtime.onInstalled.addListener(() => { initPromise = null; void importCookies(); });
chrome.runtime.onStartup.addListener(() => { initPromise = null; void importCookies(); });
void importCookies();
""".strip()


def _sync_cookie_import_extension(
    user_data_dir: Path,
    raw: str | None,
    *,
    pull_config: dict[str, Any] | None = None,
    vault_raw: str | None = None,
    portable_cookies: bool = False,
    cookie_pulls: CookiePullChannel | None = None,
) -> Path | None:
    """Create the profile-local MV3 extension for no-CDP cookie handling.

    ``service_worker.js`` is completely static so Chromium's Service Worker
    ScriptCache can never freeze stale per-launch tokens or cookie payloads.
    Per-launch connection settings live in ``runtime_config.json`` (no plaintext
    cookies on disk), while startup cookies and optional vault recovery entries
    are served once from memory via ``GET /ext/cookie-pull/{id}/bootstrap``.
    """
    extension_dir = user_data_dir / COOKIE_IMPORTER_DIRNAME
    cookies = _parse_profile_cookies(raw, preserve_host_only=True)
    vault_cookies = _parse_profile_cookies(vault_raw, preserve_host_only=True)
    if not cookies and not vault_cookies and pull_config is None:
        shutil.rmtree(extension_dir, ignore_errors=True)
        return None

    extension_dir.mkdir(parents=True, exist_ok=True)
    # Remove any legacy plaintext cookie dump from older Manager versions.
    (extension_dir / "cookies.json").unlink(missing_ok=True)

    serialized = json.dumps(cookies, ensure_ascii=False, separators=(",", ":"))
    payload_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    payload = {"hash": payload_hash, "cookies": cookies}

    effective_portable = bool(
        pull_config["portableCookies"]
        if isinstance(pull_config, dict) and "portableCookies" in pull_config
        else portable_cookies
    )
    runtime_config = {
        "apiBase": pull_config.get("apiBase") if isinstance(pull_config, dict) else None,
        "profileId": pull_config.get("profileId") if isinstance(pull_config, dict) else None,
        "token": pull_config.get("token") if isinstance(pull_config, dict) else None,
        "portableCookies": effective_portable,
    }
    if (
        cookie_pulls is not None
        and isinstance(pull_config, dict)
        and pull_config.get("profileId")
    ):
        cookie_pulls.set_bootstrap(
            str(pull_config["profileId"]),
            cookies_payload=payload if cookies else None,
            vault_cookies=vault_cookies,
        )

    manifest = {
        "manifest_version": 3,
        "name": "CloakBrowser Cookie Importer",
        "version": "2.1.0",
        "description": "Imports this profile's saved Cookie JSON and keeps an encrypted login-cookie vault across kernel updates.",
        "permissions": ["cookies", "storage", "alarms"],
        "host_permissions": ["<all_urls>"],
        "background": {"service_worker": "service_worker.js"},
    }
    _write_json_file(extension_dir / "manifest.json", manifest)
    _write_json_file(extension_dir / "runtime_config.json", runtime_config)
    (extension_dir / "service_worker.js").write_text(COOKIE_IMPORTER_WORKER_JS, encoding="utf-8")
    return extension_dir


def _append_enable_feature(args: list[str], feature_spec: str) -> None:
    """Append a Chromium ``--enable-features`` entry, merging if the flag already exists."""
    feature_name = feature_spec.split(":", 1)[0]
    for index, arg in enumerate(args):
        if arg.startswith("--enable-features="):
            existing = [item for item in arg.split("=", 1)[1].split(",") if item]
            if not any(item.split(":", 1)[0] == feature_name for item in existing):
                existing.append(feature_spec)
                args[index] = f"--enable-features={','.join(existing)}"
            return
    args.append(f"--enable-features={feature_spec}")


def _append_unpacked_extension_arg(args: list[str], extension_dir: Path) -> None:
    extension = os.fspath(extension_dir)
    for index, arg in enumerate(args):
        if arg.startswith("--load-extension="):
            paths = [value for value in arg.split("=", 1)[1].split(",") if value]
            if extension not in paths:
                paths.append(extension)
            args[index] = f"--load-extension={','.join(paths)}"
            return
    args.append(f"--load-extension={extension}")


def _clean_startup_urls(raw_urls: Any) -> list[str]:
    """Return only web URLs that can be passed to Chrome as startup tabs."""
    if not isinstance(raw_urls, list):
        return []
    urls: list[str] = []
    for raw in raw_urls:
        url = str(raw or "").strip()
        if not url:
            continue
        if "://" in url and not url.startswith(("http://", "https://")):
            continue
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"
        parsed = urlparse(url)
        hostname = parsed.hostname or ""
        if parsed.scheme in {"http", "https"} and parsed.netloc and not hostname.startswith("-"):
            urls.append(url)
    return urls


def _startup_urls_for_profile(profile: dict[str, Any], profile_id: str) -> list[str]:
    urls = _clean_startup_urls(profile.get("startup_urls"))
    if urls:
        return urls
    return [native_start_page_url(profile_id)]


def native_start_page_url(profile_id: str) -> str:
    """Local report page the launched browser opens. Uses the Manager's actual
    bound port so custom-port deployments stay consistent."""
    return f"http://127.0.0.1:{server_port()}/profile/{profile_id}/start"


def _playwright_proxy(proxy: str | None) -> dict[str, str] | None:
    if not proxy:
        return None
    parsed = urlparse(proxy)
    if not parsed.scheme or not parsed.hostname or not parsed.port:
        return None
    settings: dict[str, str] = {
        "server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}",
        "bypass": "127.0.0.1,localhost,[::1]",
    }
    if parsed.username:
        settings["username"] = unquote(parsed.username)
    if parsed.password:
        settings["password"] = unquote(parsed.password)
    return settings


def _build_locale_timezone_env(
    *,
    locale: str | None,
    timezone: str | None,
    display: int | None,
) -> dict[str, str] | None:
    env_updates: dict[str, str] = {}
    if display is not None:
        env_updates["DISPLAY"] = f":{display}"
    if timezone:
        env_updates["TZ"] = timezone
    if locale:
        posix_locale = _locale_to_posix(locale)
        env_updates.update({
            "LANG": posix_locale,
            "LC_ALL": posix_locale,
            "LC_CTYPE": posix_locale,
            "LC_MESSAGES": posix_locale,
            "LANGUAGE": ":".join(lang.replace("-", "_") for lang in _locale_fallbacks(locale)),
        })
    if not env_updates:
        return None
    return {**os.environ, **env_updates}


def _read_macos_default(key: str) -> str | list[str] | None:
    result = subprocess.run(
        ["/usr/bin/defaults", "read", MACOS_CHROMIUM_DEFAULTS_DOMAIN, key],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None

    raw = result.stdout.strip()
    if key != "AppleLanguages":
        return raw or None

    quoted = re.findall(r'"([^"\\]*(?:\\.[^"\\]*)*)"', raw)
    if quoted:
        return [bytes(value, "utf-8").decode("unicode_escape") for value in quoted]
    values = [
        value.strip().strip('"')
        for value in raw.strip("()\n ").split(",")
        if value.strip()
    ]
    return values or None


def _write_macos_default(key: str, value: str | list[str] | None) -> None:
    if value is None:
        subprocess.run(
            ["/usr/bin/defaults", "delete", MACOS_CHROMIUM_DEFAULTS_DOMAIN, key],
            capture_output=True,
            check=False,
        )
        return

    command = ["/usr/bin/defaults", "write", MACOS_CHROMIUM_DEFAULTS_DOMAIN, key]
    if isinstance(value, list):
        command.extend(["-array", *value])
    else:
        command.extend(["-string", value])
    subprocess.run(command, capture_output=True, check=True)


@contextmanager
def _macos_application_locale(locale: str | None):
    """Apply Cocoa's locale while Chromium initializes, then restore defaults."""
    if sys.platform != "darwin" or not locale:
        yield
        return

    with _MACOS_LOCALE_LAUNCH_LOCK:
        previous_languages = _read_macos_default("AppleLanguages")
        previous_locale = _read_macos_default("AppleLocale")
        try:
            _write_macos_default("AppleLanguages", [locale])
            _write_macos_default("AppleLocale", locale.replace("-", "_"))
            yield
        finally:
            _write_macos_default("AppleLanguages", previous_languages)
            _write_macos_default("AppleLocale", previous_locale)


def _has_chrome_arg(args: list[str], flag: str) -> bool:
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in args)


def _append_chrome_arg_once(args: list[str], flag: str, value: str | None = None) -> None:
    if _has_chrome_arg(args, flag):
        return
    args.append(flag if value is None else f"{flag}={value}")


def _format_proxy_endpoint(parsed: Any) -> str:
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{parsed.scheme}://{host}:{parsed.port}"


def _chrome_proxy_args(
    proxy: str | None,
    *,
    bypass_license_host: bool = False,
) -> list[str]:
    if not proxy:
        return []
    parsed = urlparse(proxy)
    if not parsed.scheme or not parsed.hostname or not parsed.port:
        return []
    proxy_host = parsed.hostname
    bypass_hosts = ["127.0.0.1", "localhost", "[::1]"]
    resolver_exclusions = [proxy_host, "localhost", "127.0.0.1", "::1"]
    if bypass_license_host:
        bypass_hosts.append(CLOAKBROWSER_LICENSE_HOST)
        resolver_exclusions.append(CLOAKBROWSER_LICENSE_HOST)
    rules = "MAP * ~NOTFOUND, " + ", ".join(
        f"EXCLUDE {host}" for host in resolver_exclusions
    )
    return [
        f"--proxy-server={_format_proxy_endpoint(parsed)}",
        f"--proxy-bypass-list={';'.join(bypass_hosts)}",
        f"--host-resolver-rules={rules}",
        # Chromium lists --host-resolver-rules as an "unsupported flag" and shows
        # a warning bar that shrinks innerHeight by ~52px. --test-type hides that
        # bar only; page-visible properties are identical with and without it.
        "--test-type",
    ]


def _extract_remote_debugging_port(args: list[str]) -> int | None:
    for arg in args:
        if arg.startswith("--remote-debugging-port="):
            raw = arg.split("=", 1)[1]
            return int(raw)
    return None


def _resolve_system_chrome_executable() -> Path:
    configured = os.environ.get(SYSTEM_CHROME_PATH_ENV)
    if configured:
        path = Path(configured).expanduser()
        if path.exists():
            return path
        raise RuntimeError(f"{SYSTEM_CHROME_PATH_ENV} points to a missing file: {path}")

    candidates: list[Path] = []
    if os.name == "nt":
        for base in (
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ):
            if base:
                candidates.append(
                    Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
                )
        for name in ("chrome.exe", "chrome"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    elif sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ])
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))

    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise RuntimeError(
        "Google Chrome was not found. Install Chrome or set "
        f"{SYSTEM_CHROME_PATH_ENV} to the Chrome executable path."
    )


def _build_system_chrome_command_args(
    *,
    user_data_dir: str | os.PathLike[str],
    cdp_port: int | None,
    headless: bool,
    proxy: str | None,
    args: list[str] | None,
    user_agent: str | None,
    viewport: Any,
    locale: str | None,
) -> list[str]:
    chrome_args = [f"--user-data-dir={os.fspath(user_data_dir)}"]
    chrome_args.extend(args or [])

    if cdp_port is not None:
        _append_chrome_arg_once(chrome_args, "--remote-debugging-address", "127.0.0.1")
        _append_chrome_arg_once(chrome_args, "--remote-debugging-port", str(cdp_port))
    _append_chrome_arg_once(chrome_args, "--no-first-run")
    _append_chrome_arg_once(chrome_args, "--no-default-browser-check")
    # Playwright adds this itself; launches that bypass it must too, or macOS
    # asks for the login keychain password on every start.
    _append_chrome_arg_once(chrome_args, "--use-mock-keychain")

    if headless:
        _append_chrome_arg_once(chrome_args, "--headless", "new")
        if viewport and isinstance(viewport, dict):
            width = viewport.get("width")
            height = viewport.get("height")
            if width and height:
                _append_chrome_arg_once(chrome_args, "--window-size", f"{width},{height}")

    if proxy and not _has_chrome_arg(chrome_args, "--proxy-server"):
        chrome_args.extend(_chrome_proxy_args(proxy))
    if user_agent:
        _append_chrome_arg_once(chrome_args, "--user-agent", user_agent)
    if locale:
        _append_chrome_arg_once(chrome_args, "--lang", locale)

    return chrome_args


def _chrome_popen_kwargs(
    env: dict[str, str] | None = None,
    *,
    disable_google_api_keys: bool = False,
) -> dict[str, Any]:
    resolved_env = dict(env) if env is not None else os.environ.copy()
    if disable_google_api_keys:
        resolved_env.setdefault("GOOGLE_API_KEY", "no")
        resolved_env.setdefault("GOOGLE_DEFAULT_CLIENT_ID", "no")
        resolved_env.setdefault("GOOGLE_DEFAULT_CLIENT_SECRET", "no")
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": resolved_env,
    }
    if os.name == "nt" or sys.platform == "win32":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    else:
        popen_kwargs["start_new_session"] = True
    return popen_kwargs


def _sync_macos_window_after_launch(
    process: subprocess.Popen[Any],
    viewport: Any,
    *,
    background: bool = False,
) -> None:
    """Normalize a restored macOS window without opening a DevTools channel."""
    if sys.platform != "darwin" or not isinstance(viewport, dict):
        return
    width = viewport.get("width")
    height = viewport.get("height")
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        return

    left = viewport["x"] if isinstance(viewport.get("x"), int) else 30
    top = viewport["y"] if isinstance(viewport.get("y"), int) else 30
    script = f'''tell application "System Events"
  set targetProcess to first application process whose unix id is {process.pid}
  set frontmost of targetProcess to true
  repeat 30 times
    if (count of windows of targetProcess) > 0 then
      set position of front window of targetProcess to {{{left}, {top}}}
      set size of front window of targetProcess to {{{width}, {height}}}
      exit repeat
    end if
    delay 0.1
  end repeat
end tell'''

    def _run_osascript() -> None:
        try:
            subprocess.run(
                ["/usr/bin/osascript", "-e", script],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Could not normalize macOS browser window: %s", exc)

    if background:
        threading.Thread(
            target=_run_osascript,
            daemon=True,
            name=f"cloak-win-sync-{getattr(process, 'pid', 'unknown')}",
        ).start()
        return
    _run_osascript()


def _has_restorable_chrome_session(user_data_dir: Path) -> bool:
    default_dir = user_data_dir / "Default"
    session_candidates = [
        default_dir / "Current Session",
        default_dir / "Current Tabs",
        default_dir / "Last Session",
        default_dir / "Last Tabs",
    ]
    sessions_dir = default_dir / "Sessions"
    if sessions_dir.exists():
        session_candidates.extend(sessions_dir.glob("Session_*"))
        session_candidates.extend(sessions_dir.glob("Tabs_*"))

    for path in session_candidates:
        try:
            if path.is_file() and path.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def _launch_system_chrome_manual_process(
    *,
    user_data_dir: str | os.PathLike[str],
    headless: bool = False,
    proxy: str | None = None,
    args: list[str] | None = None,
    user_agent: str | None = None,
    viewport: Any = None,
    locale: str | None = None,
    env: dict[str, str] | None = None,
    start_url: str | None = None,
    start_urls: list[str] | None = None,
    **_: Any,
) -> subprocess.Popen[Any]:
    """Launch installed Chrome without opening a DevTools/CDP control channel."""
    if headless:
        raise ValueError("Manual system Chrome launch does not support headless mode")

    chrome_path = _resolve_system_chrome_executable()
    chrome_args = _build_system_chrome_command_args(
        user_data_dir=user_data_dir,
        cdp_port=None,
        headless=headless,
        proxy=proxy,
        args=args,
        user_agent=user_agent,
        viewport=viewport,
        locale=locale,
    )
    if start_url:
        chrome_args.append(start_url)
    for url in start_urls or []:
        chrome_args.append(url)
    process = subprocess.Popen(
        [os.fspath(chrome_path), *chrome_args],
        **_chrome_popen_kwargs(
            env,
            disable_google_api_keys=any(SAFE_NO_CORELOCATION_FEATURE in arg for arg in chrome_args),
        ),
    )
    _sync_macos_window_after_launch(process, viewport, background=True)
    return process


def _launch_cloakbrowser_manual_process(
    *,
    user_data_dir: str | os.PathLike[str],
    headless: bool = False,
    proxy: str | None = None,
    args: list[str] | None = None,
    user_agent: str | None = None,
    viewport: Any = None,
    locale: str | None = None,
    timezone: str | None = None,
    env: dict[str, str] | None = None,
    start_urls: list[str] | None = None,
    binary_path: str | os.PathLike[str] | None = None,
    kernel_version: str | None = None,
    **_: Any,
) -> subprocess.Popen[Any]:
    """Launch the patched CloakBrowser binary without Playwright or CDP.

    Headless is supported for the debug-attach path (Manager automation):
    the binary gets ``--headless=new`` and no window is ever created.
    Plain manual launches never pass it — BrowserManager routes those to
    a visible window.
    """
    from cloakbrowser import build_args
    from cloakbrowser.download import ensure_binary
    from cloakbrowser.license import build_launch_env, mint_denial_file, resolve_license_key

    browser_path = Path(binary_path) if binary_path else Path(ensure_binary())
    if not browser_path.exists():
        raise RuntimeError(f"CloakBrowser binary was not found: {browser_path}")

    extra_args = list(args or [])
    is_non_pro_binary = _is_non_pro_cloak_binary(binary_path, browser_path)
    if proxy and not _has_chrome_arg(extra_args, "--proxy-server"):
        # By default the Pro license check goes direct, so cloakbrowser.dev must
        # bypass the proxy; open-source non-Pro kernels (e.g. 145) have no online
        # license check at all and keep all traffic behind the profile proxy.
        extra_args.extend(_chrome_proxy_args(
            proxy,
            bypass_license_host=(
                not is_non_pro_binary
                and not _has_chrome_arg(extra_args, LICENSE_THROUGH_PROXY_ARG)
            ),
        ))
    if user_agent:
        _append_chrome_arg_once(extra_args, "--user-agent", user_agent)
    _append_chrome_arg_once(extra_args, "--user-data-dir", os.fspath(user_data_dir))
    _append_chrome_arg_once(extra_args, "--no-first-run")
    _append_chrome_arg_once(extra_args, "--no-default-browser-check")
    _append_chrome_arg_once(extra_args, "--use-mock-keychain")
    if viewport and isinstance(viewport, dict):
        width = viewport.get("width")
        height = viewport.get("height")
        if width and height:
            _append_chrome_arg_once(extra_args, "--window-size", f"{width},{height}")

    if sys.platform == "darwin":
        if kernel_version:
            major = _kernel_major(kernel_version)
            start_maximized = bool(major and major >= 148) and not headless
        else:
            from cloakbrowser.config import binary_supports_maximized_window

            start_maximized = binary_supports_maximized_window() and not headless
    else:
        start_maximized = False

    chrome_args = build_args(
        sys.platform != "darwin",
        extra_args,
        timezone=timezone,
        locale=locale,
        headless=headless,
        start_maximized=start_maximized,
    )
    if headless:
        # build_args only *configures* headless (arg selection); the
        # Playwright flows get the switch from Playwright itself. A direct
        # process launch must add it explicitly.
        _append_chrome_arg_once(chrome_args, "--headless", "new")
    chrome_args.extend(start_urls or [])
    # The Playwright wrapper injects the Pro license key before launching the
    # binary. Manual native launches bypass Playwright, so they must do the
    # same explicitly; otherwise the binary can exit with a license denial.
    base_env = dict(env) if env is not None else os.environ.copy()
    if any(SAFE_NO_CORELOCATION_FEATURE in arg for arg in chrome_args):
        base_env.setdefault("GOOGLE_API_KEY", "no")
        base_env.setdefault("GOOGLE_DEFAULT_CLIENT_ID", "no")
        base_env.setdefault("GOOGLE_DEFAULT_CLIENT_SECRET", "no")
    if is_non_pro_binary:
        launch_env: dict[str, str] | None = base_env
    else:
        denial_path = mint_denial_file() if resolve_license_key() else None
        launch_env = build_launch_env(
            user_env=base_env,
            status_file=denial_path,
        )

    with _macos_application_locale(locale):
        process = subprocess.Popen(
            [os.fspath(browser_path), *chrome_args],
            **_chrome_popen_kwargs(launch_env),
        )
        process._cloak_binary_path = browser_path  # type: ignore[attr-defined]
        if sys.platform == "darwin" and locale:
            # Cocoa reads per-app language defaults during early startup. Keep
            # them in place until the browser process has initialized them.
            time.sleep(MACOS_LOCALE_HOLD_SECONDS)
        if not headless:
            _sync_macos_window_after_launch(process, viewport, background=True)
        return process


def _is_non_pro_cloak_binary(
    binary_path: str | os.PathLike[str] | None,
    resolved_path: Path | None = None,
) -> bool:
    """Whether a CloakBrowser executable belongs to an open-source non-Pro build (e.g. 145/146)."""
    if binary_path is not None:
        return "-pro" not in os.fspath(binary_path)
    if resolved_path is not None:
        cached_ver = _cached_binary_version(resolved_path)
        if cached_ver is not None:
            return not cached_ver.endswith("-pro")
    return False


_REAL_CHROME_MANUAL_LAUNCHER = _launch_system_chrome_manual_process
_REAL_CLOAK_MANUAL_LAUNCHER = _launch_cloakbrowser_manual_process


async def _terminate_process_async(
    process: subprocess.Popen[Any] | None,
    *,
    ask_to_quit: bool = True,
) -> None:
    """End a browser: on macOS/Windows ask it to quit first, then terminate, then kill.

    ``ask_to_quit=False`` is for a browser whose profile has already closed
    (its last window is gone): everything is saved, and SIGTERM / TerminateProcess
    frees its license seat at once, which a quit request at that point does not.
    """
    if process is None:
        return
    if process.poll() is not None:
        try:
            await asyncio.to_thread(process.wait, 0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return
    pid = getattr(process, "pid", None)
    graceful_seconds = (
        min(MAC_GRACEFUL_QUIT_SECONDS, WIN_GRACEFUL_QUIT_SECONDS)
        if sys.platform == "win32" or os.name == "nt"
        else MAC_GRACEFUL_QUIT_SECONDS
    )
    if ask_to_quit and isinstance(pid, int) and await asyncio.to_thread(request_app_quit, pid):
        try:
            await asyncio.to_thread(process.wait, graceful_seconds)
            return
        except subprocess.TimeoutExpired:
            logger.warning(
                "Browser %s did not quit within %.0f s; forcing termination", pid, graceful_seconds,
            )
    try:
        process.terminate()
    except OSError:
        return
    try:
        await asyncio.to_thread(process.wait, 5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            return
        try:
            await asyncio.to_thread(process.wait, 5)
        except (OSError, subprocess.TimeoutExpired):
            pass


async def _connect_over_cdp_when_ready(
    playwright_runtime: Any,
    cdp_port: int,
    process: subprocess.Popen[Any],
    *,
    timeout: float | None = None,
    kernel_version: str | None = None,
) -> Any:
    timeout = CDP_READY_TIMEOUT if timeout is None else timeout
    endpoint = f"http://127.0.0.1:{cdp_port}"
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            # The kernel's license exits (76 = seat taken, …) are final: say so in
            # the user's words instead of a bare code that the caller would retry.
            if process.returncode in LICENSE_EXIT_REASONS:
                raise BrowserLaunchError(
                    _browser_exit_reason(process.returncode, kernel_version=kernel_version),
                    exit_code=process.returncode,
                )
            raise RuntimeError(
                f"System Chrome exited before CDP became ready (code {process.returncode})"
            )
        try:
            return await playwright_runtime.chromium.connect_over_cdp(endpoint)
        except Exception as exc:
            last_error = exc
            await asyncio.sleep(0.2)
    raise TimeoutError(f"System Chrome CDP endpoint was not ready at {endpoint}") from last_error


async def _launch_system_chrome_persistent_context_async(
    *,
    user_data_dir: str | os.PathLike[str],
    headless: bool = False,
    proxy: str | None = None,
    args: list[str] | None = None,
    user_agent: str | None = None,
    viewport: Any = None,
    locale: str | None = None,
    timezone: str | None = None,
    color_scheme: str | None = None,
    env: dict[str, str] | None = None,
    humanize: bool = False,
    human_preset: str = "default",
    **_: Any,
) -> Any:
    """Launch installed Chrome as a normal process, then attach over CDP."""
    from playwright.async_api import async_playwright

    raw_args = args or []
    cdp_port = _extract_remote_debugging_port(raw_args)
    if cdp_port is None:
        raise ValueError("System Chrome launch requires --remote-debugging-port")

    chrome_path = _resolve_system_chrome_executable()
    chrome_args = _build_system_chrome_command_args(
        user_data_dir=user_data_dir,
        cdp_port=cdp_port,
        headless=headless,
        proxy=proxy,
        args=raw_args,
        user_agent=user_agent,
        viewport=viewport,
        locale=locale,
    )

    process: subprocess.Popen[Any] | None = None
    pw = await async_playwright().start()
    browser: Any | None = None
    try:
        process = subprocess.Popen(
            [os.fspath(chrome_path), *chrome_args],
            **_chrome_popen_kwargs(env),
        )
        browser = await _connect_over_cdp_when_ready(pw, cdp_port, process)
        if not browser.contexts:
            raise RuntimeError("System Chrome did not expose a default browser context")
        context = browser.contexts[0]
    except Exception:
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        await _terminate_process_async(process)
        await pw.stop()
        raise

    original_close = context.close
    closed = False

    async def close_with_cleanup(*, reason: str | None = None) -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            try:
                if reason is None:
                    await original_close()
                else:
                    await original_close(reason=reason)
            except Exception as exc:
                logger.debug("Native Chrome context close failed: %s", exc)
            if browser is not None:
                try:
                    await browser.close()
                except Exception as exc:
                    logger.debug("Native Chrome CDP close failed: %s", exc)
        finally:
            await _terminate_process_async(process)
            await pw.stop()

    context.close = close_with_cleanup
    context._cloak_browser_process = process
    context._cloak_browser = browser
    context._cloak_playwright = pw

    if humanize:
        try:
            from cloakbrowser.human import patch_context_async
            from cloakbrowser.human.config import resolve_config

            patch_context_async(context, resolve_config(human_preset))
        except Exception as exc:
            logger.debug("Humanize patch skipped for system Chrome: %s", exc)

    return context


async def _launch_cloakbrowser_persistent_context_async(
    *,
    user_data_dir: str | os.PathLike[str],
    headless: bool = False,
    proxy: str | None = None,
    args: list[str] | None = None,
    user_agent: str | None = None,
    viewport: Any = None,
    locale: str | None = None,
    timezone: str | None = None,
    env: dict[str, str] | None = None,
    humanize: bool = False,
    human_preset: str = "default",
    binary_path: str | os.PathLike[str] | None = None,
    kernel_version: str | None = None,
    **_: Any,
) -> Any:
    """Launch CloakBrowser directly, then attach CDP for explicit debug mode."""
    from playwright.async_api import async_playwright

    raw_args = args or []
    cdp_port = _extract_remote_debugging_port(raw_args)
    if cdp_port is None:
        raise ValueError("CloakBrowser debug launch requires --remote-debugging-port")

    process: subprocess.Popen[Any] | None = None
    pw = await async_playwright().start()
    browser: Any | None = None
    try:
        process = _launch_cloakbrowser_manual_process(
            user_data_dir=user_data_dir,
            headless=headless,
            proxy=proxy,
            args=raw_args,
            user_agent=user_agent,
            viewport=viewport,
            locale=locale,
            timezone=timezone,
            env=env,
            binary_path=binary_path,
            kernel_version=kernel_version,
        )
        browser = await _connect_over_cdp_when_ready(
            pw, cdp_port, process, kernel_version=kernel_version,
        )
        if not browser.contexts:
            raise RuntimeError("CloakBrowser did not expose a default browser context")
        context = browser.contexts[0]
    except Exception:
        if browser is not None:
            with suppress(Exception):
                await browser.close()
        await _terminate_process_async(process, ask_to_quit=False)
        await pw.stop()
        raise

    original_close = context.close
    closed = False

    async def close_with_cleanup(*, reason: str | None = None) -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            try:
                if reason is None:
                    await original_close()
                else:
                    await original_close(reason=reason)
            except Exception as exc:
                logger.debug("Native CloakBrowser context close failed: %s", exc)
            if browser is not None:
                with suppress(Exception):
                    await browser.close()
        finally:
            await _terminate_process_async(process, ask_to_quit=not headless)
            await pw.stop()

    context.close = close_with_cleanup
    context._cloak_browser_process = process
    context._cloak_browser = browser
    context._cloak_playwright = pw

    if humanize:
        try:
            from cloakbrowser.human import patch_context_async
            from cloakbrowser.human.config import resolve_config

            patch_context_async(context, resolve_config(human_preset))
        except Exception as exc:
            logger.debug("Humanize patch skipped for CloakBrowser: %s", exc)

    return context


async def _open_native_start_page(
    context: Any,
    profile_id: str,
    startup_urls: list[str] | None = None,
) -> None:
    """Open startup pages only when no real tab was restored."""
    try:
        if (
            getattr(context, "_cloak_restored_session", None) is True
            or getattr(context, "_cloak_restoring_session", None) is True
            or (
                isinstance(getattr(context, "_cloak_restore_tasks", None), (list, tuple, set))
                and bool(context._cloak_restore_tasks)
            )
        ):
            return
        pages = list(getattr(context, "pages", []) or [])
        if any(
            str(getattr(page, "url", "") or "") not in BLANK_PAGE_URLS
            or (isinstance(getattr(page, "_cloak_target_url", None), str) and bool(page._cloak_target_url))
            for page in pages
        ):
            return
        urls = startup_urls or [native_start_page_url(profile_id)]
        first_page = pages[0] if pages else await context.new_page()
        for idx, url in enumerate(urls):
            page = first_page if idx == 0 else await context.new_page()
            if idx == 0 and str(getattr(page, "url", "") or "") not in BLANK_PAGE_URLS:
                continue
            await page.goto(url, wait_until="domcontentloaded")
        try:
            await first_page.bring_to_front()
        except Exception:
            pass
    except Exception as exc:
        logger.warning("Could not open native start page for %s: %s", profile_id, exc)


def _host_macos_ua_ch_arch() -> str:
    return "x86" if detect_host_arch() == "x86_64" else "arm"


def _host_macos_platform_version() -> str:
    major = macos_major_version()
    return f"{major}.0.0" if major is not None else "15.0.0"


_MACOS_GPU_FORBIDDEN_RE = re.compile(
    r"(?:direct3d|d3d11|d3d9|nvidia|geforce|quadro|\brtx\b|\bgtx\b|qualcomm|adreno|swiftshader|llvmpipe|mesa|virgl)",
    re.I,
)
_MACOS_GPU_VENDOR_ALLOWED_RE = re.compile(r"(?:apple|intel|amd|ati)", re.I)
_MACOS_GPU_RENDERER_ALLOWED_RE = re.compile(r"(?:apple|intel|amd|ati|radeon)", re.I)


def _is_valid_macos_gpu(vendor: str, renderer: str) -> bool:
    if vendor:
        if _MACOS_GPU_FORBIDDEN_RE.search(vendor) or not _MACOS_GPU_VENDOR_ALLOWED_RE.search(vendor):
            return False
    if renderer:
        if _MACOS_GPU_FORBIDDEN_RE.search(renderer) or not _MACOS_GPU_RENDERER_ALLOWED_RE.search(renderer):
            return False
    return True


def _build_worker_fingerprint_patch(payload: dict[str, Any]) -> str:
    """Patch locale/timezone surfaces inside classic dedicated workers."""
    return r"""
        (() => {
            const cfg = __PAYLOAD__;
            const locale = cfg.locale;
            const languages = cfg.languages || [];
            const timezone = cfg.timezone;
            const profilePlatform = cfg.platform;
            const nativeToString = Function.prototype.toString;
            const nativeSources = new WeakMap();

            const markNative = (fn, name) => {
                try {
                    nativeSources.set(fn, `function ${name}() { [native code] }`);
                } catch (_) {}
                return fn;
            };

            const patchedFunctionToString = function toString() {
                if (nativeSources.has(this)) return nativeSources.get(this);
                return nativeToString.call(this);
            };
            markNative(patchedFunctionToString, 'toString');
            try {
                Object.defineProperty(Function.prototype, 'toString', {
                    value: patchedFunctionToString,
                    configurable: true,
                    writable: true,
                });
            } catch (_) {}

            const defineGetter = (proto, name, getter) => {
                try {
                    Object.defineProperty(proto, name, {
                        get: markNative(getter, `get ${name}`),
                        configurable: true,
                    });
                } catch (_) {}
            };

            const clientHintsPlatform = () => {
                if (profilePlatform === 'macos') return 'macOS';
                if (profilePlatform === 'windows') return 'Windows';
                if (profilePlatform === 'linux') return 'Linux';
                if (/Mac/.test(navigator.platform || '')) return 'macOS';
                if (/Win/.test(navigator.platform || '')) return 'Windows';
                if (/Linux/.test(navigator.platform || '')) return 'Linux';
                return 'Unknown';
            };

            const buildUserAgentData = () => {
                const match = String(navigator.userAgent || '').match(/Chrome\/(\d+)(?:\.([0-9.]+))?/);
                const major = match ? match[1] : '145';
                const full = match ? `${major}.${match[2] || '0.0.0'}` : '145.0.0.0';
                const brands = [
                    { brand: 'Not:A-Brand', version: '99' },
                    { brand: 'Google Chrome', version: major },
                    { brand: 'Chromium', version: major },
                ];
                const fullVersionList = brands.map((brand) => ({
                    brand: brand.brand,
                    version: brand.brand === 'Not:A-Brand' ? '99.0.0.0' : full,
                }));
                const platform = clientHintsPlatform();
                const macosArch = cfg.macos_arch || 'arm';
                const macosPlatformVersion = cfg.macos_platform_version || '15.0.0';
                return {
                    brands,
                    mobile: false,
                    platform,
                    getHighEntropyValues: markNative(async function getHighEntropyValues(hints) {
                        const values = {
                            brands,
                            mobile: false,
                            platform,
                            architecture: platform === 'macOS' ? macosArch : 'x86',
                            bitness: '64',
                            model: '',
                            platformVersion: platform === 'macOS' ? macosPlatformVersion : '10.0.0',
                            uaFullVersion: full,
                            fullVersionList,
                            wow64: false,
                        };
                        const result = { brands, mobile: false, platform };
                        for (const hint of hints || []) {
                            if (hint in values) result[hint] = values[hint];
                        }
                        return result;
                    }, 'getHighEntropyValues'),
                    toJSON: markNative(function toJSON() {
                        return { brands, mobile: false, platform };
                    }, 'toJSON'),
                };
            };

            const defaultLocales = (locales) => {
                if (!locale) return locales;
                if (locales === undefined || locales === null) return locale;
                if (Array.isArray(locales) && locales.length === 0) return locale;
                return locales;
            };

            const patchIntlConstructor = (name, configureOptions) => {
                const Original = Intl[name];
                if (typeof Original !== 'function') return;

                const Patched = function(locales, options) {
                    const nextOptions = Object.assign({}, options || {});
                    if (configureOptions) configureOptions(nextOptions);
                    return new Original(defaultLocales(locales), nextOptions);
                };

                try {
                    Object.setPrototypeOf(Patched, Original);
                    Patched.prototype = Original.prototype;
                    if (typeof Original.supportedLocalesOf === 'function') {
                        Object.defineProperty(Patched, 'supportedLocalesOf', {
                            value: markNative(function supportedLocalesOf(locales, options) {
                                return Original.supportedLocalesOf(defaultLocales(locales), options);
                            }, 'supportedLocalesOf'),
                            configurable: true,
                        });
                    }
                    Object.defineProperty(Patched, 'name', { value: name });
                    Object.defineProperty(Patched, 'length', { value: Original.length });
                    Object.defineProperty(Intl, name, {
                        value: markNative(Patched, name),
                        configurable: true,
                        writable: true,
                    });
                } catch (_) {}
            };

            if (locale && typeof navigator === 'object') {
                const navProto = Object.getPrototypeOf(navigator);
                defineGetter(navProto, 'language', function language() {
                    return locale;
                });
                defineGetter(navProto, 'languages', function languagesGetter() {
                    return languages.slice();
                });
                if (navProto && typeof isSecureContext === 'boolean' && isSecureContext && (Boolean(profilePlatform) || !Object.getOwnPropertyDescriptor(navProto, 'userAgentData'))) {
                    defineGetter(navProto, 'userAgentData', function userAgentData() {
                        return buildUserAgentData();
                    });
                }

                patchIntlConstructor('NumberFormat');
                patchIntlConstructor('Collator');
                patchIntlConstructor('PluralRules');
                patchIntlConstructor('RelativeTimeFormat');
                patchIntlConstructor('ListFormat');
                patchIntlConstructor('DisplayNames');
                patchIntlConstructor('Segmenter');
            }

            if (timezone) {
                const OriginalDateTimeFormat = Intl.DateTimeFormat;
                const originalGetTimezoneOffset = Date.prototype.getTimezoneOffset;
                const originalToString = Date.prototype.toString;
                const originalToDateString = Date.prototype.toDateString;
                const originalToTimeString = Date.prototype.toTimeString;
                const originalToLocaleString = Date.prototype.toLocaleString;
                const originalToLocaleDateString = Date.prototype.toLocaleDateString;
                const originalToLocaleTimeString = Date.prototype.toLocaleTimeString;
                const originalGetTime = Date.prototype.getTime;
                const isValidDate = (date) => {
                    try {
                        return Number.isFinite(originalGetTime.call(date));
                    } catch (_) {
                        return false;
                    }
                };

                patchIntlConstructor('DateTimeFormat', (nextOptions) => {
                    if (!nextOptions.timeZone) nextOptions.timeZone = timezone;
                });

                const offsetFormatter = new OriginalDateTimeFormat('en-US', {
                    timeZone: timezone,
                    hour12: false,
                    year: 'numeric',
                    month: '2-digit',
                    day: '2-digit',
                    hour: '2-digit',
                    minute: '2-digit',
                    second: '2-digit',
                });

                const offsetFor = (date) => {
                    if (!isValidDate(date)) {
                        return originalGetTimezoneOffset.call(date);
                    }
                    try {
                        const parts = Object.fromEntries(
                            offsetFormatter.formatToParts(date)
                                .filter((part) => part.type !== 'literal')
                                .map((part) => [part.type, part.value])
                        );
                        const hour = Number(parts.hour === '24' ? '0' : parts.hour);
                        const localAsUtc = Date.UTC(
                            Number(parts.year),
                            Number(parts.month) - 1,
                            Number(parts.day),
                            hour,
                            Number(parts.minute),
                            Number(parts.second)
                        );
                        return Math.round((date.getTime() - localAsUtc) / 60000);
                    } catch (_) {
                        return originalGetTimezoneOffset.call(date);
                    }
                };

                Date.prototype.getTimezoneOffset = markNative(function getTimezoneOffset() {
                    return offsetFor(this);
                }, 'getTimezoneOffset');

                const englishPartsFormatter = new OriginalDateTimeFormat('en-US', {
                    timeZone: timezone,
                    hour12: false,
                    weekday: 'short',
                    year: 'numeric',
                    month: 'short',
                    day: '2-digit',
                    hour: '2-digit',
                    minute: '2-digit',
                    second: '2-digit',
                });
                const timezoneNameFormatter = new OriginalDateTimeFormat(locale || 'en-US', {
                    timeZone: timezone,
                    timeZoneName: 'long',
                });

                const partsFor = (date) => {
                    if (!isValidDate(date)) {
                        return null;
                    }
                    try {
                        return Object.fromEntries(
                            englishPartsFormatter.formatToParts(date)
                                .filter((part) => part.type !== 'literal')
                                .map((part) => [part.type, part.value])
                        );
                    } catch (_) {
                        return null;
                    }
                };
                const gmtOffsetFor = (date) => {
                    const offset = offsetFor(date);
                    const sign = offset <= 0 ? '+' : '-';
                    const abs = Math.abs(offset);
                    return `GMT${sign}${String(Math.floor(abs / 60)).padStart(2, '0')}${String(abs % 60).padStart(2, '0')}`;
                };
                const timezoneNameFor = (date) => {
                    try {
                        const found = timezoneNameFormatter
                            .formatToParts(date)
                            .find((part) => part.type === 'timeZoneName');
                        return found ? found.value : timezone;
                    } catch (_) {
                        return timezone;
                    }
                };
                const nativeLikeDateString = (date) => {
                    if (!isValidDate(date)) {
                        return originalToDateString.call(date);
                    }
                    const p = partsFor(date);
                    if (!p) {
                        return originalToDateString.call(date);
                    }
                    return `${p.weekday} ${p.month} ${p.day} ${p.year}`;
                };
                const nativeLikeTimeString = (date) => {
                    if (!isValidDate(date)) {
                        return originalToTimeString.call(date);
                    }
                    const p = partsFor(date);
                    if (!p) {
                        return originalToTimeString.call(date);
                    }
                    const hour = p.hour === '24' ? '00' : p.hour;
                    return `${hour}:${p.minute}:${p.second} ${gmtOffsetFor(date)} (${timezoneNameFor(date)})`;
                };

                Date.prototype.toDateString = markNative(function toDateString() {
                    return nativeLikeDateString(this);
                }, 'toDateString');
                Date.prototype.toTimeString = markNative(function toTimeString() {
                    return nativeLikeTimeString(this);
                }, 'toTimeString');
                Date.prototype.toString = markNative(function toString() {
                    if (!isValidDate(this)) {
                        return originalToString.call(this);
                    }
                    return `${nativeLikeDateString(this)} ${nativeLikeTimeString(this)}`;
                }, 'toString');
                Date.prototype.toLocaleString = markNative(function toLocaleString(locales, options) {
                    if (!isValidDate(this)) {
                        return originalToLocaleString.call(this, locales, options);
                    }
                    const nextOptions = Object.assign({}, options || {});
                    if (!nextOptions.timeZone) nextOptions.timeZone = timezone;
                    return originalToLocaleString.call(this, defaultLocales(locales), nextOptions);
                }, 'toLocaleString');
                Date.prototype.toLocaleDateString = markNative(function toLocaleDateString(locales, options) {
                    if (!isValidDate(this)) {
                        return originalToLocaleDateString.call(this, locales, options);
                    }
                    const nextOptions = Object.assign({}, options || {});
                    if (!nextOptions.timeZone) nextOptions.timeZone = timezone;
                    return originalToLocaleDateString.call(this, defaultLocales(locales), nextOptions);
                }, 'toLocaleDateString');
                Date.prototype.toLocaleTimeString = markNative(function toLocaleTimeString(locales, options) {
                    if (!isValidDate(this)) {
                        return originalToLocaleTimeString.call(this, locales, options);
                    }
                    const nextOptions = Object.assign({}, options || {});
                    if (!nextOptions.timeZone) nextOptions.timeZone = timezone;
                    return originalToLocaleTimeString.call(this, defaultLocales(locales), nextOptions);
                }, 'toLocaleTimeString');
            }
        })();
    """.replace("__PAYLOAD__", json.dumps(payload))


def _build_fingerprint_init_script(
    *,
    locale: str | None,
    timezone: str | None,
    platform: str | None = None,
) -> str | None:
    """Patch common JS locale/timezone surfaces when a profile pins them."""
    languages = _locale_fallbacks(locale) if locale else []
    if not languages and not timezone:
        return None

    payload = {
        "locale": languages[0] if languages else None,
        "languages": languages,
        "timezone": timezone,
        "platform": platform,
        "macos_arch": _host_macos_ua_ch_arch(),
        "macos_platform_version": _host_macos_platform_version(),
    }
    worker_patch = _build_worker_fingerprint_patch(payload)
    secret = hashlib.sha256(f"{locale}:{timezone}:{platform}:{time.monotonic_ns()}".encode("utf-8")).hexdigest()[:32]
    return f"""
        (() => {{
            const cfg = {json.dumps(payload)};
            const SECRET = {json.dumps(secret)};
            const workerPatch = {json.dumps(worker_patch)};
            const locale = cfg.locale;
            const languages = cfg.languages || [];
            const timezone = cfg.timezone;
            const profilePlatform = cfg.platform;
            const root = typeof window !== 'undefined' ? window : globalThis;
            const OriginalDateTimeFormat = Intl.DateTimeFormat;
            const nativeToString = Function.prototype.toString;
            let nativeSources = null;
            if (typeof window !== 'undefined') {{
                for (const host of [window.top, window.parent]) {{
                    try {{
                        if (host && host !== window) {{
                            const shared = host.Function.prototype.toString.call(nativeToString, SECRET);
                            if (shared && typeof shared.get === 'function' && typeof shared.set === 'function') {{
                                nativeSources = shared;
                                break;
                            }}
                        }}
                    }} catch (_) {{}}
                }}
            }}
            if (!nativeSources) nativeSources = new WeakMap();

            const markNative = (fn, name) => {{
                try {{
                    nativeSources.set(fn, `function ${{name}}() {{ [native code] }}`);
                }} catch (_) {{}}
                return fn;
            }};

            const patchedFunctionToString = function toString() {{
                if (arguments.length === 1 && arguments[0] === SECRET) return nativeSources;
                if (nativeSources.has(this)) return nativeSources.get(this);
                return nativeToString.call(this);
            }};
            markNative(patchedFunctionToString, 'toString');
            try {{
                Object.defineProperty(Function.prototype, 'toString', {{
                    value: patchedFunctionToString,
                    configurable: true,
                    writable: true,
                }});
            }} catch (_) {{}}

            const defineGetter = (proto, name, getter) => {{
                try {{
                    Object.defineProperty(proto, name, {{
                        get: markNative(getter, `get ${{name}}`),
                        configurable: true,
                    }});
                }} catch (_) {{}}
            }};

            const defaultLocales = (locales) => {{
                if (!locale) return locales;
                if (locales === undefined || locales === null) return locale;
                if (Array.isArray(locales) && locales.length === 0) return locale;
                return locales;
            }};

            const clientHintsPlatform = () => {{
                if (profilePlatform === 'macos') return 'macOS';
                if (profilePlatform === 'windows') return 'Windows';
                if (profilePlatform === 'linux') return 'Linux';
                if (/Mac/.test(navigator.platform || '')) return 'macOS';
                if (/Win/.test(navigator.platform || '')) return 'Windows';
                if (/Linux/.test(navigator.platform || '')) return 'Linux';
                return 'Unknown';
            }};

            const buildUserAgentData = () => {{
                const match = String(navigator.userAgent || '').match(/Chrome\\/(\\d+)(?:\\.([0-9.]+))?/);
                const major = match ? match[1] : '145';
                const full = match ? `${{major}}.${{match[2] || '0.0.0'}}` : '145.0.0.0';
                const brands = [
                    {{ brand: 'Not:A-Brand', version: '99' }},
                    {{ brand: 'Google Chrome', version: major }},
                    {{ brand: 'Chromium', version: major }},
                ];
                const fullVersionList = brands.map((brand) => ({{
                    brand: brand.brand,
                    version: brand.brand === 'Not:A-Brand' ? '99.0.0.0' : full,
                }}));
                const platform = clientHintsPlatform();
                const macosArch = cfg.macos_arch || 'arm';
                const macosPlatformVersion = cfg.macos_platform_version || '15.0.0';
                return {{
                    brands,
                    mobile: false,
                    platform,
                    getHighEntropyValues: markNative(async function getHighEntropyValues(hints) {{
                        const values = {{
                            brands,
                            mobile: false,
                            platform,
                            architecture: platform === 'macOS' ? macosArch : 'x86',
                            bitness: '64',
                            model: '',
                            platformVersion: platform === 'macOS' ? macosPlatformVersion : '10.0.0',
                            uaFullVersion: full,
                            fullVersionList,
                            wow64: false,
                        }};
                        const result = {{ brands, mobile: false, platform }};
                        for (const hint of hints || []) {{
                            if (hint in values) result[hint] = values[hint];
                        }}
                        return result;
                    }}, 'getHighEntropyValues'),
                    toJSON: markNative(function toJSON() {{
                        return {{ brands, mobile: false, platform }};
                    }}, 'toJSON'),
                }};
            }};

            const patchIntlConstructor = (name, configureOptions) => {{
                const Original = Intl[name];
                if (typeof Original !== 'function') return;

                const Patched = function(locales, options) {{
                    const nextOptions = Object.assign({{}}, options || {{}});
                    if (configureOptions) configureOptions(nextOptions);
                    return new Original(defaultLocales(locales), nextOptions);
                }};

                try {{
                    Object.setPrototypeOf(Patched, Original);
                    Patched.prototype = Original.prototype;
                    if (typeof Original.supportedLocalesOf === 'function') {{
                        Object.defineProperty(Patched, 'supportedLocalesOf', {{
                            value: markNative(function supportedLocalesOf(locales, options) {{
                                return Original.supportedLocalesOf(defaultLocales(locales), options);
                            }}, 'supportedLocalesOf'),
                            configurable: true,
                        }});
                    }}
                    Object.defineProperty(Patched, 'name', {{ value: name }});
                    Object.defineProperty(Patched, 'length', {{ value: Original.length }});
                    Object.defineProperty(Intl, name, {{
                        value: markNative(Patched, name),
                        configurable: true,
                        writable: true,
                    }});
                }} catch (_) {{}}
            }};

            const installWorkerPatch = () => {{
                if (!workerPatch || typeof Blob !== 'function' || typeof URL !== 'function') return;
                const OriginalBlob = Blob;
                const origCreateObjectURL = URL.createObjectURL;
                const origRevokeObjectURL = URL.revokeObjectURL;
                const blobRegistry = new Map();

                if (typeof origCreateObjectURL === 'function') {{
                    const patchedCreate = markNative(function createObjectURL(obj) {{
                        const url = origCreateObjectURL.apply(this, arguments);
                        try {{
                            if (obj instanceof OriginalBlob && typeof url === 'string') {{
                                blobRegistry.set(url, obj);
                            }}
                        }} catch (_) {{}}
                        return url;
                    }}, 'createObjectURL');
                    Object.defineProperty(URL, 'createObjectURL', {{
                        value: patchedCreate, configurable: true, writable: true,
                    }});
                }}
                if (typeof origRevokeObjectURL === 'function') {{
                    const patchedRevoke = markNative(function revokeObjectURL(url) {{
                        try {{ blobRegistry.delete(String(url)); }} catch (_) {{}}
                        return origRevokeObjectURL.apply(this, arguments);
                    }}, 'revokeObjectURL');
                    Object.defineProperty(URL, 'revokeObjectURL', {{
                        value: patchedRevoke, configurable: true, writable: true,
                    }});
                }}

                const rewriteWorkerUrl = (rawUrl) => {{
                    const url = String(rawUrl);
                    if (url.startsWith('blob:') && blobRegistry.has(url)) {{
                        const origBlob = blobRegistry.get(url);
                        const wrapped = new OriginalBlob([`${{workerPatch}}\\n`, origBlob], {{
                            type: origBlob.type || 'text/javascript',
                        }});
                        const tempUrl = origCreateObjectURL.call(URL, wrapped);
                        setTimeout(() => {{ try {{ origRevokeObjectURL.call(URL, tempUrl); }} catch (_) {{}} }}, 5000);
                        return tempUrl;
                    }}
                    const head = /^data:(?:text|application)\\/(?:x-)?(?:javascript|ecmascript)([^,]*),/i.exec(url);
                    if (head) {{
                        const rest = url.slice(head[0].length);
                        return /;base64/i.test(head[1])
                            ? head[0] + btoa(workerPatch + '\\n' + atob(decodeURIComponent(rest)))
                            : head[0] + encodeURIComponent(workerPatch + '\\n') + rest;
                    }}
                    return null;
                }};

                for (const ctorName of ['Worker', 'SharedWorker']) {{
                    const OriginalCtor = root[ctorName];
                    if (typeof OriginalCtor !== 'function') continue;
                    const WrappedCtor = function(scriptURL) {{
                        if (!new.target) return OriginalCtor.apply(this, arguments);
                        const args = Array.prototype.slice.call(arguments);
                        try {{
                            const rewritten = rewriteWorkerUrl(args[0]);
                            if (rewritten) args[0] = rewritten;
                        }} catch (_) {{}}
                        return Reflect.construct(OriginalCtor, args, new.target === WrappedCtor ? OriginalCtor : new.target);
                    }};
                    try {{
                        Object.setPrototypeOf(WrappedCtor, OriginalCtor);
                        WrappedCtor.prototype = OriginalCtor.prototype;
                        Object.defineProperty(WrappedCtor, 'name', {{ value: ctorName }});
                        Object.defineProperty(WrappedCtor, 'length', {{ value: OriginalCtor.length }});
                        Object.defineProperty(root, ctorName, {{
                            value: markNative(WrappedCtor, ctorName),
                            configurable: true,
                            writable: true,
                        }});
                        Object.defineProperty(OriginalCtor.prototype, 'constructor', {{
                            value: WrappedCtor, configurable: true, writable: true,
                        }});
                    }} catch (_) {{}}
                }}
            }};

            installWorkerPatch();

            if (locale) {{
                defineGetter(Navigator.prototype, 'language', function language() {{
                    return locale;
                }});
                defineGetter(Navigator.prototype, 'languages', function languagesGetter() {{
                    return languages.slice();
                }});
                if (typeof isSecureContext === 'boolean' && isSecureContext && (Boolean(profilePlatform) || !Object.getOwnPropertyDescriptor(Navigator.prototype, 'userAgentData'))) {{
                    defineGetter(Navigator.prototype, 'userAgentData', function userAgentData() {{
                        return buildUserAgentData();
                    }});
                }}

                patchIntlConstructor('NumberFormat');
                patchIntlConstructor('Collator');
                patchIntlConstructor('PluralRules');
                patchIntlConstructor('RelativeTimeFormat');
                patchIntlConstructor('ListFormat');
                patchIntlConstructor('DisplayNames');
                patchIntlConstructor('Segmenter');
            }}

            if (timezone) {{
                const originalGetTimezoneOffset = Date.prototype.getTimezoneOffset;
                const originalToString = Date.prototype.toString;
                const originalToDateString = Date.prototype.toDateString;
                const originalToTimeString = Date.prototype.toTimeString;
                const originalToLocaleString = Date.prototype.toLocaleString;
                const originalToLocaleDateString = Date.prototype.toLocaleDateString;
                const originalToLocaleTimeString = Date.prototype.toLocaleTimeString;
                const originalGetTime = Date.prototype.getTime;
                const isValidDate = (date) => {{
                    try {{
                        return Number.isFinite(originalGetTime.call(date));
                    }} catch (_) {{
                        return false;
                    }}
                }};

                patchIntlConstructor('DateTimeFormat', (nextOptions) => {{
                    if (!nextOptions.timeZone) nextOptions.timeZone = timezone;
                }});

                const offsetFormatter = new OriginalDateTimeFormat('en-US', {{
                    timeZone: timezone,
                    hour12: false,
                    year: 'numeric',
                    month: '2-digit',
                    day: '2-digit',
                    hour: '2-digit',
                    minute: '2-digit',
                    second: '2-digit',
                }});

                const offsetFor = (date) => {{
                    if (!isValidDate(date)) {{
                        return originalGetTimezoneOffset.call(date);
                    }}
                    try {{
                        const parts = Object.fromEntries(
                            offsetFormatter.formatToParts(date)
                                .filter((part) => part.type !== 'literal')
                                .map((part) => [part.type, part.value])
                        );
                        const hour = Number(parts.hour === '24' ? '0' : parts.hour);
                        const localAsUtc = Date.UTC(
                            Number(parts.year),
                            Number(parts.month) - 1,
                            Number(parts.day),
                            hour,
                            Number(parts.minute),
                            Number(parts.second)
                        );
                        return Math.round((date.getTime() - localAsUtc) / 60000);
                    }} catch (_) {{
                        return originalGetTimezoneOffset.call(date);
                    }}
                }};

                Date.prototype.getTimezoneOffset = markNative(function getTimezoneOffset() {{
                    return offsetFor(this);
                }}, 'getTimezoneOffset');

                const englishPartsFormatter = new OriginalDateTimeFormat('en-US', {{
                    timeZone: timezone,
                    hour12: false,
                    weekday: 'short',
                    year: 'numeric',
                    month: 'short',
                    day: '2-digit',
                    hour: '2-digit',
                    minute: '2-digit',
                    second: '2-digit',
                }});
                const timezoneNameFormatter = new OriginalDateTimeFormat(locale || 'en-US', {{
                    timeZone: timezone,
                    timeZoneName: 'long',
                }});

                const partsFor = (date) => {{
                    if (!isValidDate(date)) {{
                        return null;
                    }}
                    try {{
                        return Object.fromEntries(
                            englishPartsFormatter.formatToParts(date)
                                .filter((part) => part.type !== 'literal')
                                .map((part) => [part.type, part.value])
                        );
                    }} catch (_) {{
                        return null;
                    }}
                }};
                const gmtOffsetFor = (date) => {{
                    const offset = offsetFor(date);
                    const sign = offset <= 0 ? '+' : '-';
                    const abs = Math.abs(offset);
                    return `GMT${{sign}}${{String(Math.floor(abs / 60)).padStart(2, '0')}}${{String(abs % 60).padStart(2, '0')}}`;
                }};
                const timezoneNameFor = (date) => {{
                    try {{
                        const found = timezoneNameFormatter
                            .formatToParts(date)
                            .find((part) => part.type === 'timeZoneName');
                        return found ? found.value : timezone;
                    }} catch (_) {{
                        return timezone;
                    }}
                }};
                const nativeLikeDateString = (date) => {{
                    if (!isValidDate(date)) {{
                        return originalToDateString.call(date);
                    }}
                    const p = partsFor(date);
                    if (!p) {{
                        return originalToDateString.call(date);
                    }}
                    return `${{p.weekday}} ${{p.month}} ${{p.day}} ${{p.year}}`;
                }};
                const nativeLikeTimeString = (date) => {{
                    if (!isValidDate(date)) {{
                        return originalToTimeString.call(date);
                    }}
                    const p = partsFor(date);
                    if (!p) {{
                        return originalToTimeString.call(date);
                    }}
                    const hour = p.hour === '24' ? '00' : p.hour;
                    return `${{hour}}:${{p.minute}}:${{p.second}} ${{gmtOffsetFor(date)}} (${{timezoneNameFor(date)}})`;
                }};

                Date.prototype.toDateString = markNative(function toDateString() {{
                    return nativeLikeDateString(this);
                }}, 'toDateString');
                Date.prototype.toTimeString = markNative(function toTimeString() {{
                    return nativeLikeTimeString(this);
                }}, 'toTimeString');
                Date.prototype.toString = markNative(function toString() {{
                    if (!isValidDate(this)) {{
                        return originalToString.call(this);
                    }}
                    return `${{nativeLikeDateString(this)}} ${{nativeLikeTimeString(this)}}`;
                }}, 'toString');
                Date.prototype.toLocaleString = markNative(function toLocaleString(locales, options) {{
                    if (!isValidDate(this)) {{
                        return originalToLocaleString.call(this, locales, options);
                    }}
                    const nextOptions = Object.assign({{}}, options || {{}});
                    if (!nextOptions.timeZone) nextOptions.timeZone = timezone;
                    return originalToLocaleString.call(this, defaultLocales(locales), nextOptions);
                }}, 'toLocaleString');
                Date.prototype.toLocaleDateString = markNative(function toLocaleDateString(locales, options) {{
                    if (!isValidDate(this)) {{
                        return originalToLocaleDateString.call(this, locales, options);
                    }}
                    const nextOptions = Object.assign({{}}, options || {{}});
                    if (!nextOptions.timeZone) nextOptions.timeZone = timezone;
                    return originalToLocaleDateString.call(this, defaultLocales(locales), nextOptions);
                }}, 'toLocaleDateString');
                Date.prototype.toLocaleTimeString = markNative(function toLocaleTimeString(locales, options) {{
                    if (!isValidDate(this)) {{
                        return originalToLocaleTimeString.call(this, locales, options);
                    }}
                    const nextOptions = Object.assign({{}}, options || {{}});
                    if (!nextOptions.timeZone) nextOptions.timeZone = timezone;
                    return originalToLocaleTimeString.call(this, defaultLocales(locales), nextOptions);
                }}, 'toLocaleTimeString');
            }}
        }})();
    """


def _normalize_proxy(raw: str) -> str:
    """Convert common proxy formats while preserving Xray share links.

    Accepts:
      - http://user:pass@host:port  (already valid)
      - host:port:user:pass
      - host:port
      - ss://, vmess://, vless://, trojan:// (Xray share links)
    """
    raw = raw.strip()
    if raw.lower().startswith((
        "http://",
        "https://",
        "socks5://",
        "ss://",
        "vmess://",
        "vless://",
        "trojan://",
    )):
        return raw
    parts = raw.split(":")
    if len(parts) == 4:
        host, port, user, passwd = parts
        return f"http://{user}:{passwd}@{host}:{port}"
    if len(parts) == 2:
        return f"http://{raw}"
    return raw


def _validate_proxy(url: str) -> None:
    """Validate a direct proxy URL or a supported Xray share link."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme.lower() in {"ss", "vmess", "vless", "trojan"}:
        parse_xray_link(url)
        return
    if parsed.scheme not in ("http", "https", "socks5"):
        raise ValueError(
            "Invalid proxy scheme "
            f"'{parsed.scheme}'. Must be http, https, socks5, ss, vmess, vless, or trojan."
        )
    if not parsed.hostname:
        raise ValueError(f"Proxy URL missing hostname: {url}")
    if not parsed.port:
        raise ValueError(f"Proxy URL missing port: {url}")


def _init_profile_defaults(user_data_dir: Path) -> None:
    """Set up bookmarks on first launch.

    The search engine is not written here: Chromium resets a default search
    engine changed outside the browser and shows a dialog. The Manager's
    extension sets Google instead (see session_keeper).
    """
    default_dir = user_data_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)

    # --- Bookmarks (only on first launch) ---
    bookmarks_path = default_dir / "Bookmarks"
    if not bookmarks_path.exists():
        ts = str(int(time.time() * 1_000_000))  # Chrome timestamp format
        _id = 1

        def bm(name: str, url: str) -> dict:
            nonlocal _id
            _id += 1
            return {"type": "url", "id": str(_id), "name": name, "url": url, "date_added": ts}

        def folder(name: str, children: list) -> dict:
            nonlocal _id
            _id += 1
            return {"type": "folder", "id": str(_id), "name": name, "children": children, "date_added": ts, "date_modified": ts}

        bookmarks = {
            "checksum": "",
            "roots": {
                "bookmark_bar": {
                    "type": "folder", "id": "1", "name": "Bookmarks bar",
                    "date_added": ts, "date_modified": ts,
                    "children": [
                        folder("Detection Tests", [
                            bm("Rebrowser Bot Detector", "https://bot-detector.rebrowser.net/"),
                            bm("Incolumitas", "https://bot.incolumitas.com/"),
                            bm("SannySort", "https://bot.sannysoft.com/"),
                            bm("BrowserScan Bot", "https://www.browserscan.net/bot-detection"),
                            bm("FingerprintJS Demo", "https://demo.fingerprint.com/web-scraping"),
                            bm("Pixelscan", "https://pixelscan.net/fingerprint-check"),
                            bm("CreepJS", "https://abrahamjuliot.github.io/creepjs/"),
                            bm("fingerprint-scan", "https://fingerprint-scan.com/"),
                            bm("DeviceInfo Bot", "https://deviceandbrowserinfo.com/are_you_a_bot"),
                        ]),
                        folder("Fingerprint", [
                            bm("BrowserLeaks Canvas", "https://browserleaks.com/canvas"),
                            bm("BrowserLeaks WebGL", "https://browserleaks.com/webgl"),
                            bm("BrowserLeaks Fonts", "https://browserleaks.com/fonts"),
                            bm("BrowserLeaks JS", "https://browserleaks.com/javascript"),
                            bm("FingerprintJS OSS", "https://fingerprintjs.github.io/fingerprintjs/"),
                            bm("Audio FP", "https://audiofingerprint.openwpm.com/"),
                            bm("DeviceInfo", "https://deviceandbrowserinfo.com/info_device"),
                        ]),
                        folder("Headers & TLS", [
                            bm("httpbin headers", "https://httpbin.org/headers"),
                            bm("httpbin IP", "https://httpbin.org/ip"),
                            bm("TLS Fingerprint", "https://tls.browserleaks.com/"),
                        ]),
                        folder("reCAPTCHA", [
                            bm("Google v3 Demo", "https://recaptcha-demo.appspot.com/recaptcha-v3-request-scores.php"),
                            bm("2captcha v3", "https://2captcha.com/demo/recaptcha-v3"),
                            bm("Turnstile", "https://peet.ws/turnstile-test/non-interactive.html"),
                        ]),
                    ],
                },
                "other": {"type": "folder", "id": "2", "name": "Other bookmarks", "children": []},
                "synced": {"type": "folder", "id": "3", "name": "Mobile bookmarks", "children": []},
            },
            "version": 1,
        }
        bookmarks_path.write_text(json.dumps(bookmarks, indent=2), encoding="utf-8")
        logger.info("Created default bookmarks for %s", user_data_dir.name)


CDP_START_ATTEMPTS = 3
CDP_READY_TIMEOUT = 10.0


async def _apply_cdp_locale_timezone_overrides(
    context: Any,
    *,
    profile_id: str,
    locale: str | None,
    timezone: str | None,
) -> None:
    """Apply browser-level locale/timezone overrides to a CDP-backed context."""
    if not locale and not timezone:
        return

    new_cdp_session = getattr(context, "new_cdp_session", None)
    if not callable(new_cdp_session):
        return

    cdp_locale = _locale_to_posix(locale).split(".", 1)[0] if locale else None
    # Emulation overrides stay active only while the CDP session that set them
    # remains attached; keep live sessions on the context until pages close.
    sessions: list[Any] = []
    try:
        context._cdp_locale_timezone_sessions = sessions
    except Exception:
        pass

    async def patch_page(page: Any) -> None:
        session = None
        try:
            session = await new_cdp_session(page)
            if timezone:
                await session.send("Emulation.setTimezoneOverride", {"timezoneId": timezone})
            if cdp_locale:
                await session.send("Emulation.setLocaleOverride", {"locale": cdp_locale})
            sessions.append(session)
            try:
                page.on("close", lambda *_: sessions.remove(session) if session in sessions else None)
            except Exception:
                pass
        except Exception as exc:
            logger.debug("CDP locale/timezone override skipped for %s: %s", profile_id, exc)
            if session is not None:
                with suppress(Exception):
                    await session.detach()

    for page in list(getattr(context, "pages", []) or []):
        await patch_page(page)

    try:
        context.on("page", lambda page: asyncio.create_task(patch_page(page)))
    except Exception as exc:
        logger.debug("Could not register CDP page hook for %s: %s", profile_id, exc)


@dataclass
class RunningProfile:
    profile_id: str
    context: Any | None  # Playwright BrowserContext when debug/CDP is enabled
    cdp_port: int | None
    browser_process: subprocess.Popen[Any] | None = None
    display: int | None = None
    ws_port: int | None = None
    effective_timezone: str | None = None
    effective_locale: str | None = None
    proxy_geo: dict[str, Any] | None = None
    browser_engine: str = "cloakbrowser"
    launch_mode: str = "debug"
    proxy_bridge: HttpProxyBridge | None = None
    proxy_switch: Socks5ProxySwitch | None = None
    xray_process: XrayProcess | None = None
    monitor_task: asyncio.Task | None = None
    fingerprint_report: dict[str, Any] | None = None
    # Screen the browser was launched with; differs from the stored profile
    # when the screen follows the computer's display.
    screen: tuple[int, int] | None = None
    # macOS: ends the browser once its last window is closed.
    window_watch_task: asyncio.Task | None = None
    # Restarts the browser when the user changes its first language.
    language_watch_task: asyncio.Task | None = None
    # True when this instance runs headless (automation launches force it).
    headless: bool = False
    kernel_version: str | None = None
    user_data_dir: Path | None = None
    uses_pro_seat: bool = True
    seen_profile_open: bool = True
    started_mono: float = field(default_factory=time.monotonic)
    recovered_from_retired_kernel: bool = False


class BrowserManager:
    def __init__(self, runtime_config: RuntimeConfig | None = None):
        self.runtime = runtime_config or resolve_runtime()
        self.running: dict[str, RunningProfile] = {}
        self.cookie_pulls = CookiePullChannel()
        self._launching: set[str] = set()  # profile IDs currently being launched
        self.vnc = VNCManager(self.runtime.viewer_mode == "vnc")
        self._lock = asyncio.Lock()
        self._cdp_ports: set[int] = set()
        self._auto_launch_task: asyncio.Task | None = None
        self.last_cloak_close_mono: float = 0.0
        self.last_seat_denial_mono: float = 0.0
        self.seat_change_seq: int = 0
        self._retired_pro_kernels: set[str] = set()

    def clear_retired_pro_kernels(self) -> None:
        """Forget previously observed retired Pro kernels (e.g. after a license change)."""
        self._retired_pro_kernels.clear()

    def _find_newer_pro_kernel(self, current_version: str | None) -> str | None:
        from . import kernel as kernel_mod

        return kernel_mod.resolve_newer_pro_kernel(current_version, allow_download=True)

    def _note_cloak_seat_event(self, *, closed: bool = False, denied: bool = False) -> None:
        now_mono = time.monotonic()
        if closed:
            self.last_cloak_close_mono = now_mono
        if denied:
            self.last_seat_denial_mono = now_mono
        self.seat_change_seq += 1

    async def reap_closed_windows(self) -> list[str]:
        """Harvest any running profile whose process exited or whose macOS windows already closed.

        Ensures closing Browser A via red ✕ and immediately clicking Open on Browser B
        frees Browser A's 1-seat Pro license via SIGTERM right away instead of waiting
        for the background window-watch polling interval.
        """
        reaped: list[str] = []
        for pid, running in list(self.running.items()):
            if not isinstance(running, RunningProfile):
                continue
            proc = running.browser_process
            if proc is None:
                continue
            returncode = proc.poll()
            if isinstance(returncode, int):
                await self._on_browser_closed(
                    pid,
                    exit_reason=_browser_exit_reason(returncode, kernel_version=running.kernel_version),
                )
                reaped.append(pid)
                continue
            if (
                not running.headless
                and running.seen_profile_open
                and self.runtime.host_os in {"macos", "windows"}
                and self.runtime.runtime_mode == "native"
                and isinstance(running.user_data_dir, Path)
                and isinstance(getattr(proc, "pid", None), int)
            ):
                files_open = await asyncio.to_thread(
                    profile_files_open, proc.pid, running.user_data_dir,
                )
                if files_open is False:
                    logger.info(
                        "Reaping already-closed %s window for profile %s immediately",
                        self.runtime.host_os,
                        pid,
                    )
                    await self.stop(pid, reason="关闭了浏览器窗口", profile_closed=True)
                    reaped.append(pid)
        return reaped

    def _browser_engine(self, profile: dict[str, Any] | None = None) -> str:
        profile_engine = str((profile or {}).get("browser_engine") or "auto").strip().lower()
        if profile and ios_persona.is_ios(profile):
            if profile_engine in {"cloak", "cloakbrowser", "cloak-browser"}:
                return "cloakbrowser"
            if profile_engine in {"webkit", "safari", "auto", ""}:
                return "webkit"
            return "cloakbrowser"
        if profile_engine in {"webkit", "safari"}:
            return "webkit"
        if profile_engine in {"chrome", "system-chrome", "system_chrome"}:
            if self.runtime.runtime_mode == "docker":
                logger.info(
                    "Profile requested system Chrome in Docker; using CloakBrowser runtime"
                )
                return "cloakbrowser"
            return "system_chrome"
        if profile_engine in {"cloak", "cloakbrowser", "cloak-browser"}:
            return "cloakbrowser"

        configured = os.environ.get(BROWSER_ENGINE_ENV, "auto").strip().lower()
        if configured in {"chrome", "system-chrome", "system_chrome"}:
            if self.runtime.runtime_mode == "docker":
                logger.info(
                    "%s requests system Chrome in Docker; using CloakBrowser runtime",
                    BROWSER_ENGINE_ENV,
                )
                return "cloakbrowser"
            return "system_chrome"
        if configured in {"cloak", "cloakbrowser", "cloak-browser"}:
            return "cloakbrowser"
        if configured != "auto":
            logger.warning(
                "Unknown %s=%r; using auto browser engine",
                BROWSER_ENGINE_ENV,
                configured,
            )
        if self.runtime.runtime_mode == "native" and self.runtime.host_os in {"macos", "windows"}:
            return "system_chrome"
        return "cloakbrowser"

    def follow_real_screen(self, profile: dict[str, Any]) -> dict[str, Any]:
        """The profile with its screen set to this computer's display, if it follows it."""
        if (
            self.runtime.runtime_mode != "native"
            or self.runtime.viewer_mode == "vnc"
            or self._browser_engine(profile) != "cloakbrowser"
            or parse_fingerprint_options(profile).screen != "real"
            or ios_persona.is_ios(profile)
        ):
            return profile
        size = primary_screen_size()
        if size is None:
            return profile
        followed = {**profile, "screen_width": size[0], "screen_height": size[1]}
        visible = primary_visible_frame()
        if visible is not None and visible[3] <= size[1]:
            followed[VISIBLE_FRAME_KEY] = visible
            options = parse_fingerprint_options(profile)
            if options.taskbar_height is None:
                # screen.availHeight = height - taskbar: the kernel's fixed
                # 95 px left a window reaching past the real Dock. Use what
                # the menu bar and Dock really take on this screen.
                followed["fingerprint_options"] = {
                    **options.model_dump(), "taskbar_height": size[1] - visible[3],
                }
        return followed

    def _resolve_profile_kernel(
        self,
        profile: dict[str, Any],
    ) -> tuple[Path | None, str | None, str]:
        """Resolve (cached_binary_path, bound_version, effective_version) for CloakBrowser.

        Existing profiles stay pinned to the kernel they were created/opened with
        (stored ``kernel_version`` or Chromium's ``Last Version`` file), while
        new profiles with neither use the newest active kernel and bind to it on
        first launch.
        """
        bound = (profile.get("kernel_version") or "").strip() or read_profile_last_version(
            profile.get("user_data_dir")
        )
        try:
            active = get_effective_chromium_version()
        except (ImportError, AttributeError):
            active = ""
        if bound:
            bound_core = _version_core(bound)
            bound_tuple = _version_tuple(bound_core)
            active_core = _version_core(active)
            active_tuple = _version_tuple(active_core)
            if (
                bound_core
                and bound_core in self._retired_pro_kernels
                and bound_tuple is not None
                and bound_tuple[0] >= 150
                and active_tuple is not None
                and active_tuple > bound_tuple
            ):
                logger.info(
                    "Profile %s was pinned to retired Pro kernel %s; switching automatically to %s",
                    profile.get("id"),
                    bound_core,
                    active_core,
                )
                return None, None, active
            exe, resolved = resolve_cached_kernel_binary(bound)
            if exe is not None and resolved:
                return exe, resolved, resolved
        return None, None, active

    def preflight(self, profile: dict[str, Any], launch_mode: str = "manual") -> dict[str, Any]:
        """Check compatibility before a process is started.

        This is deliberately a compatibility report, not an anti-bot score. It
        prevents profiles from silently mixing host OS and device families and
        calls out features that only exist in the managed debug context.
        """
        engine = self._browser_engine(profile)
        mode = "debug" if launch_mode == "debug" else "manual"
        issues: list[dict[str, str]] = []
        host = self.runtime.host_os
        platform = str(profile.get("platform") or "").lower()

        if engine == "webkit" and platform != ios_persona.PLATFORM:
            issues.append({
                "severity": "error",
                "code": "webkit_ios_only",
                "message": "苹果原生 WebKit 内核专用于 iOS（iPhone 手机）环境；桌面环境请选择系统 Chrome 或防检测浏览器。",
            })
        if platform == ios_persona.PLATFORM:
            if host != "macos":
                issues.append({
                    "severity": "error",
                    "code": "ios_needs_macos_host",
                    "message": "iPhone 环境目前只支持 macOS 电脑（需要苹果原生的 WebKit 内核、字体和显卡环境）。",
                })
            elif engine != "webkit":
                issues.append({
                    "severity": "warning",
                    "code": "ios_look_only",
                    "message": (
                        "当前选的是 Chromium 仅外观模式：底层仍是 Chrome（V8/Blink/BoringSSL 易被风控识破，且占用 1 个防检测名额）；"
                        "建议将浏览器切换为「Apple WebKit（苹果原生 Safari 真机引擎 · 不占名额）」。"
                    ),
                })
            else:
                wk_supported, wk_reason = webkit_ios_support(host_os=host)
                if not wk_supported:
                    issues.append({
                        "severity": "error",
                        "code": "webkit_needs_macos_14",
                        "message": wk_reason or "当前 macOS 版本过旧，Apple WebKit 真机引擎需要 macOS 14（Sonoma）及以上系统。",
                    })
        elif host in {"macos", "windows"} and platform and platform != host:
            issues.append({
                "severity": "error",
                "code": "host_platform_mismatch",
                "message": f"当前电脑是 {host}，不能启动 {platform or '未设置'} 设备画像。请在编辑页选择本机平台画像。",
            })
        if host == "macos" and is_rosetta_translated():
            issues.append({
                "severity": "warning",
                "code": "macos_rosetta_mismatch",
                "message": (
                    "当前正在 Apple Silicon 芯片上通过 Rosetta 2 运行 Intel 版应用，"
                    "建议改用原生 Apple Silicon（arm64）安装包以获得最佳性能与指纹一致性。"
                ),
            })
        if self.runtime.runtime_mode == "native" and profile.get("headless"):
            issues.append({
                "severity": "error",
                "code": "native_headless_unsupported",
                "message": "macOS/Windows 本地版只支持可见浏览器窗口；请关闭旧配置中的无界面模式后再启动。",
            })

        if engine == "system_chrome":
            spoofed = any(profile.get(key) for key in (
                "gpu_vendor", "gpu_renderer", "hardware_concurrency", "device_memory",
            ))
            device_profile = str(profile.get("device_profile") or "")
            if spoofed or device_profile.startswith(("mba_", "mbp_", "imac_", "mac_", "win_")):
                issues.append({
                    "severity": "warning",
                    "code": "system_chrome_native_only",
                    "message": "稳定原生模式使用本机 Chrome 和真实硬件；GPU、CPU、内存、屏幕和 Canvas 画像参数不会写入系统 Chrome。",
                })
        ua = str(profile.get("user_agent") or "")
        if ua:
            if platform == "macos" and ("Macintosh" not in ua or "Mac OS X" not in ua):
                issues.append({
                    "severity": "error", "code": "ua_platform_mismatch",
                    "message": "自定义 User-Agent 没有 macOS 标识，和当前 macOS 画像不一致。",
                })
            if platform == ios_persona.PLATFORM and "iPhone" not in ua:
                issues.append({
                    "severity": "error", "code": "ua_platform_mismatch",
                    "message": "自定义 User-Agent 没有 iPhone 标识，和当前 iOS 画像不一致。",
                })
            if platform == "windows" and "Windows NT" not in ua:
                issues.append({
                    "severity": "error", "code": "ua_platform_mismatch",
                    "message": "自定义 User-Agent 没有 Windows 标识，和当前 Windows 画像不一致。",
                })
            if engine == "cloakbrowser":
                ua_major = re.search(r"(?:Chrome|Chromium)/(\d+)", ua)
                _, _, eff_ver = self._resolve_profile_kernel(profile)
                binary_major = (eff_ver or "").split(".", 1)[0]
                if ua_major and binary_major and ua_major.group(1) != binary_major:
                    issues.append({
                        "severity": "error", "code": "ua_binary_version_mismatch",
                        "message": f"自定义 UA 是 Chrome {ua_major.group(1)}，当前 CloakBrowser 内核是 {binary_major}；请清空 UA 跟随内核。",
                    })

        if engine == "cloakbrowser":
            _, _, kernel_version = self._resolve_profile_kernel(profile)
            too_new = unsupported_option_labels(profile, kernel_version or None)
            if too_new:
                issues.append({
                    "severity": "warning", "code": "fingerprint_option_needs_newer_kernel",
                    "message": f"当前内核 {kernel_version} 不支持：{'、'.join(too_new)}；这些选项会被忽略，可到「内核」页更新。",
                })

        vendor = str(profile.get("gpu_vendor") or "")
        renderer = str(profile.get("gpu_renderer") or "")
        if platform == "macos" and not _is_valid_macos_gpu(vendor, renderer):
            issues.append({
                "severity": "error", "code": "gpu_platform_mismatch",
                "message": "macOS 画像的 GPU 厂商/渲染器必须是 Apple、Intel 或 AMD 的 macOS Metal/OpenGL 显卡，不能使用 Windows Direct3D 或 NVIDIA 渲染器。",
            })
        if platform == ios_persona.PLATFORM and (
            (vendor and vendor != ios_persona.GPU_VENDOR) or (renderer and renderer != ios_persona.GPU_RENDERER)
        ):
            issues.append({
                "severity": "error", "code": "gpu_platform_mismatch",
                "message": f"iPhone 画像的显卡必须是 {ios_persona.GPU_VENDOR} / {ios_persona.GPU_RENDERER}，现在的显卡和 iPhone 对不上。",
            })
        if platform == "windows" and ("apple" in vendor.lower() or "apple" in renderer.lower()):
            issues.append({
                "severity": "error", "code": "gpu_platform_mismatch",
                "message": "Windows 画像不能使用 Apple GPU 渲染器。",
            })

        width = profile.get("screen_width")
        height = profile.get("screen_height")
        if not isinstance(width, int) or not isinstance(height, int) or width < 320 or height < 240:
            issues.append({
                "severity": "error", "code": "invalid_screen",
                "message": "屏幕尺寸必须是至少 320×240 的有效逻辑分辨率。",
            })
        elif (
            engine == "cloakbrowser"
            and self.runtime.runtime_mode == "native"
            and parse_fingerprint_options(profile).screen == "custom"
        ):
            real = primary_screen_size()
            if real and real != (width, height):
                issues.append({
                    "severity": "warning", "code": "screen_differs_from_display",
                    "message": (
                        f"自定义分辨率 {width}×{height} 和这台电脑的屏幕 {real[0]}×{real[1]} 不同。"
                        "检测网站能通过 CSS 媒体查询读到真实屏幕，会判为指纹不一致；建议改回「跟随电脑屏幕」。"
                    ),
                })

        if (
            engine == "cloakbrowser"
            and mode == "manual"
            and parse_fingerprint_options(profile).geolocation == "ip"
        ):
            issues.append({
                "severity": "info", "code": "geolocation_asks",
                "message": (
                    "日常启动改不了定位坐标：网站要位置时浏览器会询问，请点「禁止」；"
                    "点允许会给出这台电脑的真实位置。需要假坐标时用调试启动，或把地理位置设为「禁止」。"
                ),
            })
        if engine == "cloakbrowser" and NOISE_OFF_ARG in self._build_fingerprint_args(profile):
            issues.append({
                "severity": "info", "code": "noise_off_linkable",
                "message": (
                    "指纹噪声关闭：这台电脑上所有噪声关闭的画像 Canvas 指纹相同，网站能据此把它们关联成同一台设备。"
                    "同一平台的多个账号不要都用噪声关闭的画像。"
                ),
            })
        fixed_language = parse_fingerprint_options(profile).language
        if fixed_language and engine == "cloakbrowser":
            issues.append({
                "severity": "info", "code": "fixed_browser_language",
                "message": (
                    f"浏览器语言固定为 {fixed_language}：界面、网页语言和日期格式都用它，时区仍按出口 IP。"
                    "网站能看出这是该语言的浏览器，但语言之间不会互相矛盾。"
                ),
            })
        saved_geo = profile.get("proxy_geo") if isinstance(profile.get("proxy_geo"), dict) else {}
        if saved_geo.get("rotating_ip"):
            issues.append({
                "severity": "warning", "code": "rotating_exit_ip",
                "message": (
                    "上次检测时这个代理的出口 IP 在变（" + "、".join(saved_geo.get("exit_ips") or []) + "）。"
                    "时区和语言按启动时的 IP 设定，IP 一换就对不上，网站会报时区不一致；请在代理商那里改用固定会话。"
                ),
            })
        if profile.get("geoip") and not profile.get("proxy_geo"):
            connection_label = "代理" if profile.get("proxy") else "直连出口"
            issues.append({
                "severity": "warning", "code": "proxy_geo_pending",
                "message": f"已开启按出口 IP 匹配语言/时区，但当前还没有保存的{connection_label} GeoIP 结果；启动时会重新检测。",
            })
        if profile.get("cookies_json") and mode == "manual":
            issues.append({
                "severity": "info", "code": "manual_cookie_importer",
                "message": "日常无 CDP 启动会通过当前画像专用的本地扩展导入 Cookie JSON，并继续使用同一用户数据目录保存登录状态。",
            })
        if profile.get("humanize") and mode == "manual":
            issues.append({
                "severity": "info", "code": "manual_humanize_limit",
                "message": "无 CDP 手动启动不会由 Manager 自动操控鼠标键盘；你亲自使用浏览器时该选项不改变真实输入。",
            })

        google_account_count, _ = inspect_google_cookies(profile.get("user_data_dir"))
        if google_account_count >= 2:
            issues.append({
                "severity": "warning",
                "code": "google_multi_account_linked",
                "message": (
                    f"检测到当前浏览器同时登录了 {google_account_count} 个 Gmail 账号"
                    "（共用同一枚 Google LSID 会话袋与设备指纹），极易引发约 90% 账号连坐触发手机号码验证或批量掉线！"
                    "强烈建议遵循『一环境一账号』。"
                ),
            })

        my_endpoint = parse_proxy_endpoint(profile.get("proxy"))
        my_ip = (
            str(saved_geo.get("ip") or "").strip() or None
            if (profile.get("proxy") or saved_geo.get("connection_mode") != "direct")
            else None
        )
        if my_endpoint or my_ip:
            shared_count = 0
            try:
                from . import database as db

                if db.DB_PATH.exists():
                    current_id = profile.get("id")
                    for other in db.list_profile_proxy_summaries():
                        if current_id and other.get("id") == current_id:
                            continue
                        other_endpoint = parse_proxy_endpoint(other.get("proxy"))
                        other_geo = other.get("proxy_geo") if isinstance(other.get("proxy_geo"), dict) else {}
                        other_ip = (
                            str(other_geo.get("ip") or "").strip() or None
                            if (other.get("proxy") or other_geo.get("connection_mode") != "direct")
                            else None
                        )
                        if (my_endpoint and other_endpoint == my_endpoint) or (my_ip and other_ip == my_ip):
                            shared_count += 1
            except Exception:
                shared_count = 0
            if shared_count >= 1:
                issues.append({
                    "severity": "warning",
                    "code": "shared_proxy_endpoint",
                    "message": (
                        f"当前代理出口正与另外 {shared_count} 个浏览器环境共用；"
                        "同一 IP 加上同机画布连续登录多个账号，容易触发平台同源批量风控。"
                    ),
                })

        error_count = sum(1 for issue in issues if issue["severity"] == "error")
        warning_count = sum(1 for issue in issues if issue["severity"] == "warning")
        return {
            "status": "fail" if error_count else "warning" if warning_count else "pass",
            "browser_engine": engine,
            "launch_mode": mode,
            "can_launch": error_count == 0,
            "issues": issues,
            "capabilities": {
                "external_cdp": mode == "debug" and engine != "webkit",
                "fingerprint_args": engine == "cloakbrowser",
                "native_system_chrome": engine == "system_chrome",
                "native_webkit": engine == "webkit",
                "proxy_dns_policy": "proxy_host_resolver" if profile.get("proxy") else "direct",
                "webrtc_policy": "disable_non_proxied_udp",
                "tls_transport": "browser_native",
                "tls_externally_verified": False,
                "storage_persistence": True,
                "cookie_import": "profile_extension" if profile.get("cookies_json") and mode == "manual" and engine != "webkit" else "browser_storage",
            },
        }

    async def wait_until_running(self, profile_id: str, timeout: float = 10.0) -> RunningProfile | None:
        """Running entry for a profile, waiting while its launch is still in flight.

        The browser can request its start page before launch() registers it.
        """
        deadline = time.monotonic() + timeout
        while profile_id in self._launching and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        return self.running.get(profile_id)

    @asynccontextmanager
    async def held_stopped(self, profile_id: str):
        """Keep a stopped profile from launching while its data is rewritten.

        Uses the launch reservation, so a launch meanwhile fails as "already
        running". Raises RuntimeError when it is running or launching now.
        """
        async with self._lock:
            if profile_id in self.running or profile_id in self._launching:
                raise RuntimeError(f"Profile {profile_id} is running")
            self._launching.add(profile_id)
        try:
            yield
        finally:
            self._launching.discard(profile_id)

    def _should_allow_vault_restore(
        self,
        profile: dict[str, Any],
        user_data_dir: Path,
        browser_engine: str,
    ) -> bool:
        """Allow Cookie Vault recovery only when disk cookies exist or kernel changed.

        Prevents resurrecting stale Google LSID/__Host-GAPS tokens after an
        explicit clear or fresh reset where ``Default/Cookies`` has zero rows.
        """
        if has_persistent_cookies_on_disk(user_data_dir):
            return True
        if browser_engine == "webkit" and bool(profile.get("last_opened_at")):
            return True
        stored_kv = (profile.get("kernel_version") or "").strip()
        last_ver = (read_profile_last_version(user_data_dir) or "").strip()
        effective_kv = (
            self._resolve_profile_kernel(profile)[2] if browser_engine == "cloakbrowser" else ""
        )
        majors = {
            m for v in (stored_kv, last_ver, effective_kv)
            if v and (m := _kernel_major(v)) is not None
        }
        if len(majors) >= 2:
            return True
        if stored_kv and last_ver and stored_kv != last_ver:
            return True
        return False

    async def launch(
        self,
        profile: dict[str, Any],
        launch_mode: str = "manual",
        *,
        headless: bool | None = None,
        is_relaunch: bool = False,
        _skip_preflight: bool = False,
        _allow_kernel_recovery: bool = True,
    ) -> RunningProfile:
        """Launch a browser instance using the configured host runtime.

        ``headless`` overrides the profile's stored preference for this
        launch only (the stored setting is never changed). Manager
        automation (site checks, warm-up, evolution) passes True so its
        sessions never open a window on the user's desktop; user-initiated
        launches pass None and behave exactly as the profile says.
        """
        profile_id = profile["id"]
        requested_launch_mode = "debug" if launch_mode == "debug" else "manual"
        effective_headless = (
            bool(profile.get("headless", False)) if headless is None else bool(headless)
        )

        async with self._lock:
            if profile_id in self.running or profile_id in self._launching:
                raise RuntimeError(f"Profile {profile_id} is already running")
            self._launching.add(profile_id)

        display: int | None = None
        ws_port: int | None = None
        cdp_port: int | None = None
        context: Any | None = None
        browser_process: subprocess.Popen[Any] | None = None
        proxy_bridge: HttpProxyBridge | None = None
        proxy_switch: Socks5ProxySwitch | None = None
        xray_process: XrayProcess | None = None
        attempted_pro_kernel: str | None = None
        try:
            profile = self.follow_real_screen(profile)
            if ios_persona.is_ios(profile):
                profile = ios_persona.with_defaults(profile)
                # The phone look is applied through the managed (CDP) session; a
                # plain manual process would show the desktop's own values.
                requested_launch_mode = "debug"
                _skip_preflight = False
            if not _skip_preflight:
                preflight = self.preflight(profile, requested_launch_mode)
                if not preflight["can_launch"]:
                    messages = "；".join(issue["message"] for issue in preflight["issues"] if issue["severity"] == "error")
                    raise RuntimeError(f"启动前检查未通过：{messages}")
            if self.runtime.viewer_mode == "vnc":
                display, ws_port = await self.vnc.allocate()

            user_data_dir = Path(profile["user_data_dir"])

            browser_engine = self._browser_engine(profile)
            user_data_dir.mkdir(parents=True, exist_ok=True)

            # Docker can leave stale locks after an unclean container exit. Native
            # mode must let Chromium arbitrate profile ownership itself.
            if self.runtime.runtime_mode == "docker" and browser_engine != "webkit":
                for lock_file in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                    (user_data_dir / lock_file).unlink(missing_ok=True)

            if browser_engine != "webkit":
                _init_profile_defaults(user_data_dir)
                _sync_session_restore(user_data_dir)
            if (
                browser_engine != "webkit"
                and requested_launch_mode == "manual"
                and self.runtime.runtime_mode == "native"
                and not effective_headless
            ):
                visible = profile.get(VISIBLE_FRAME_KEY)
                if visible:
                    # The window fills the area the menu bar and Dock leave,
                    # like a real maximized window: never past the Dock.
                    _sync_native_window_placement(
                        user_data_dir, visible[2], visible[3], left=visible[0], top=visible[1],
                    )
                else:
                    _sync_native_window_placement(
                        user_data_dir,
                        int(profile.get("screen_width", 1440)),
                        int(profile.get("screen_height", 900)),
                    )

            if display is not None and ws_port is not None:
                await self.vnc.start_vnc(
                    display,
                    ws_port,
                    width=profile.get("screen_width", 1920),
                    height=profile.get("screen_height", 1080),
                )

            vault_raw: str | None = None
            if self._should_allow_vault_restore(profile, user_data_dir, browser_engine):
                try:
                    from . import database as db
                    vault_raw = db.get_cookie_vault(profile_id)
                except Exception:
                    vault_raw = None

            user_launch_args = list(profile.get("launch_args") or [])
            if requested_launch_mode == "manual" and browser_engine != "webkit":
                # Every manual launch carries the cookie extension: it imports
                # the saved cookies and, with this per-launch token, can answer
                # pull-back requests for browsers the Manager cannot drive.
                portable_cookies_enabled = parse_fingerprint_options(profile).portable_cookies
                pull_config = {
                    "apiBase": f"http://127.0.0.1:{server_port()}",
                    "profileId": profile_id,
                    "token": self.cookie_pulls.register_token(profile_id),
                    "portableCookies": portable_cookies_enabled,
                }
                cookie_importer = _sync_cookie_import_extension(
                    user_data_dir,
                    profile.get("cookies_json"),
                    pull_config=pull_config,
                    vault_raw=vault_raw,
                    portable_cookies=portable_cookies_enabled,
                    cookie_pulls=self.cookie_pulls,
                )
                if cookie_importer is not None:
                    _append_unpacked_extension_arg(user_launch_args, cookie_importer)
            conflicting_debug_args = [
                arg for arg in user_launch_args
                if arg.startswith(("--remote-debugging-port", "--remote-debugging-address"))
            ]
            if conflicting_debug_args:
                raise ValueError(
                    "Manager owns remote debugging configuration; remove: "
                    + ", ".join(conflicting_debug_args)
                )

            raw_proxy = profile.get("proxy") or None
            proxy = _normalize_proxy(raw_proxy) if raw_proxy else None
            if proxy:
                _validate_proxy(proxy)

            relay = validate_profile_route(proxy, profile.get("proxy_connection_mode", "direct"), profile.get("relay_id"))
            if relay:
                overrides = {"--no-proxy-server", "--proxy-server", "--proxy-pac-url", "--proxy-auto-detect", "--proxy-bypass-list"}
                if any(arg.split("=", 1)[0].lower() in overrides for arg in user_launch_args):
                    raise ValueError("中转模式不能用高级启动参数覆盖代理连接")
                user_launch_args.append("--disable-quic")

            if self.runtime.host_os == "macos" and browser_engine == "cloakbrowser":
                _quarantine_macos_cloak_sync_data(
                    user_data_dir,
                    profile.get("last_exit_reason"),
                )
            if browser_engine != "webkit" and self.runtime.host_os == "macos" and self.runtime.runtime_mode == "native":
                name_arg = window_name_arg(profile.get("name"))
                if name_arg and not any(arg.startswith("--window-name") for arg in user_launch_args):
                    user_launch_args.append(name_arg)
                if requested_launch_mode == "manual" and browser_engine == "cloakbrowser":
                    keeper = sync_session_keeper_extension(user_data_dir, port=server_port())
                    _append_unpacked_extension_arg(user_launch_args, keeper)
                else:
                    remove_session_keeper_extension(user_data_dir)
            upstream_proxy = proxy
            if relay:
                xray_process = await start_xray_proxy(
                    proxy, user_data_dir=user_data_dir, data_dir=self.runtime.data_dir,
                    relay_link=relay["proxy"],
                )
                upstream_proxy = xray_process.browser_proxy
            elif proxy and is_xray_link(proxy):
                xray_process = await start_xray_proxy(
                    proxy,
                    user_data_dir=user_data_dir,
                    data_dir=self.runtime.data_dir,
                )
                upstream_proxy = xray_process.browser_proxy
                logger.info(
                    "Using Xray local SOCKS5 for profile %s: %s",
                    profile_id,
                    upstream_proxy,
                )

            profile_binary_path: Path | None = None
            profile_kernel_version: str | None = None
            effective_kernel_ver = ""
            if browser_engine == "cloakbrowser":
                profile_binary_path, profile_kernel_version, effective_kernel_ver = (
                    self._resolve_profile_kernel(profile)
                )
            is_non_pro_launch = (
                browser_engine == "cloakbrowser"
                and profile_binary_path is not None
                and "-pro" not in os.fspath(profile_binary_path)
            )
            if browser_engine == "cloakbrowser" and not is_non_pro_launch:
                attempted_pro_kernel = _version_core(profile_kernel_version or effective_kernel_ver or None)

            browser_proxy = upstream_proxy
            if upstream_proxy and not _has_chrome_arg(user_launch_args, "--proxy-server"):
                proxy_switch = Socks5ProxySwitch(upstream_proxy)
                browser_proxy = await proxy_switch.start()
                if browser_engine != "webkit" and "--disable-quic" not in user_launch_args:
                    user_launch_args.append("--disable-quic")

            # Overlap proxy liveness probe, fast GeoIP race, license host check,
            # and Chrome brand-version alignment in one parallel round-trip
            # (~0.35s max instead of ~4.7s sequential sum).
            probe_task = (
                asyncio.create_task(
                    asyncio.to_thread(
                        probe_proxy, upstream_proxy if xray_process is not None else proxy
                    )
                )
                if upstream_proxy
                else None
            )

            async def _run_geo_lookup() -> dict[str, Any]:
                coro = (
                    fetch_proxy_geo(browser_proxy, fast=True)
                    if fetch_proxy_geo is _REAL_FETCH_PROXY_GEO
                    else fetch_proxy_geo(browser_proxy)
                )
                return await asyncio.wait_for(coro, timeout=15)

            geo_task = asyncio.create_task(_run_geo_lookup())
            license_route_task = (
                asyncio.create_task(
                    self._license_route_args(
                        browser_proxy,
                        user_launch_args,
                        kernel_version=effective_kernel_ver or None,
                    )
                )
                if browser_engine == "cloakbrowser" and not is_non_pro_launch
                else None
            )
            brand_ver_task = (
                asyncio.create_task(
                    self._brand_version_args(
                        profile,
                        user_launch_args,
                        kernel_version=effective_kernel_ver or None,
                    )
                )
                if browser_engine == "cloakbrowser"
                else None
            )

            if probe_task is not None:
                probe = await probe_task
                if not probe.ok:
                    for bg_task in (geo_task, license_route_task, brand_ver_task):
                        if bg_task is not None:
                            bg_task.cancel()
                            with suppress(BaseException):
                                await bg_task
                    raise BrowserLaunchError(f"启动失败：代理不可用，{probe.message}")

            resolved_timezone = profile.get("timezone") or None
            resolved_locale = profile.get("locale") or None
            proxy_geo: dict[str, Any] | None = None
            try:
                connection_mode = "proxy" if browser_proxy else "direct"
                geo = await geo_task
                cached_geo = profile.get("proxy_geo")
                if (
                    geo.get("single_sample")
                    and not geo.get("rotating_ip")
                    and isinstance(cached_geo, dict)
                    and cached_geo.get("rotating_ip")
                    and (
                        (browser_proxy and cached_geo.get("connection_mode") != "direct")
                        or (not browser_proxy and cached_geo.get("connection_mode") == "direct")
                    )
                ):
                    merged_ips = sorted(
                        {
                            *(str(ip) for ip in (cached_geo.get("exit_ips") or []) if ip),
                            *(str(ip) for ip in (geo.get("exit_ips") or []) if ip),
                            *([str(geo["ip"])] if geo.get("ip") else []),
                        }
                    )
                    geo = {**geo, "rotating_ip": True, "exit_ips": merged_ips}
                geo.pop("single_sample", None)
                proxy_geo = {**geo, "connection_mode": connection_mode}
                exit_timezone = geo.get("timezone") or None
                exit_locale = geo.get("suggested_locale") or None
                applied_timezone = False
                applied_locale = False
                if exit_timezone and (profile.get("geoip") or not resolved_timezone):
                    resolved_timezone = exit_timezone
                    applied_timezone = True
                if exit_locale and (profile.get("geoip") or not resolved_locale):
                    resolved_locale = exit_locale
                    applied_locale = True
                logger.info(
                    (
                        "GeoIP detected for %s: connection=%s ip=%s country=%s "
                        "exit_timezone=%s exit_locale=%s resolved_timezone=%s "
                        "resolved_locale=%s applied_timezone=%s applied_locale=%s "
                        "geoip_enabled=%s source=%s"
                    ),
                    profile_id,
                    connection_mode,
                    geo.get("ip"),
                    geo.get("country_code") or geo.get("country"),
                    exit_timezone,
                    exit_locale,
                    resolved_timezone,
                    resolved_locale,
                    applied_timezone,
                    applied_locale,
                    bool(profile.get("geoip")),
                    geo.get("source"),
                )
            except Exception as exc:
                logger.warning("GeoIP lookup failed for %s: %s", profile_id, exc)
                cached_geo = profile.get("proxy_geo")
                connection_mode = "proxy" if browser_proxy else "direct"
                if isinstance(cached_geo, dict) and cached_geo:
                    cached_mode = cached_geo.get("connection_mode")
                    if (browser_proxy and cached_mode != "direct") or (not browser_proxy and cached_mode == "direct"):
                        proxy_geo = {**cached_geo, "connection_mode": connection_mode}
                        exit_timezone = cached_geo.get("timezone") or None
                        exit_locale = cached_geo.get("suggested_locale") or None
                        if exit_timezone and (profile.get("geoip") or not resolved_timezone):
                            resolved_timezone = exit_timezone
                        if exit_locale and (profile.get("geoip") or not resolved_locale):
                            resolved_locale = exit_locale

            if (
                profile.get("geoip")
                and proxy_geo is None
                and (browser_proxy or not resolved_timezone or not resolved_locale)
            ):
                raise BrowserLaunchError(
                    "启动失败：无法查询当前出口 IP 与所属地区，已自动拦停开窗以防暴露本机中国时区和真实环境；请检查代理网络后重试"
                )

            fixed_language = parse_fingerprint_options(profile).language
            if fixed_language:
                resolved_locale = fixed_language
                if browser_engine != "webkit":
                    _sync_profile_locale(user_data_dir, resolved_locale)
            elif browser_engine != "webkit":
                # A language put first in the browser's settings page becomes
                # the whole browser's language, interface included.
                preferred_language = settings_preferred_language(user_data_dir)
                _sync_profile_locale(user_data_dir, resolved_locale, preferred=preferred_language)
                if preferred_language and resolved_locale:
                    resolved_locale = preferred_language
            if browser_engine in {"system_chrome", "cloakbrowser"} and proxy:
                _sync_webrtc_policy(user_data_dir)
            geo_mode, geo_coords = (
                geolocation_plan(
                    profile,
                    proxy_geo,
                    can_override=(requested_launch_mode == "debug" or browser_engine == "webkit"),
                )
                if browser_engine in {"cloakbrowser", "webkit", "system_chrome"}
                else ("real", None)
            )
            if browser_engine != "webkit":
                _sync_geolocation_permission(user_data_dir, block=geo_mode == "block")

            if browser_engine == "webkit":
                extra_args = []
            elif browser_engine == "system_chrome":
                extra_args = list(SYSTEM_CHROME_BASE_ARGS)
            else:
                extra_args = self._build_fingerprint_args(profile)
                if resolved_locale and not any(arg.startswith("--lang") for arg in user_launch_args):
                    extra_args.append(f"--lang={resolved_locale}")
                if resolved_locale and not any(arg.startswith("--fingerprint-locale") for arg in user_launch_args):
                    extra_args.append(f"--fingerprint-locale={resolved_locale}")
                if resolved_timezone and not any(arg.startswith("--fingerprint-timezone") for arg in user_launch_args):
                    extra_args.append(f"--fingerprint-timezone={resolved_timezone}")
                webrtc_arg = webrtc_ip_arg(profile, (proxy_geo or {}).get("ip"))
                if webrtc_arg and not any(arg.startswith("--fingerprint-webrtc-ip") for arg in user_launch_args):
                    extra_args.append(webrtc_arg)
                if SESSION_RESTORE_ARG not in extra_args:
                    extra_args.append(SESSION_RESTORE_ARG)
                if license_route_task is not None:
                    extra_args += await license_route_task
                if brand_ver_task is not None:
                    extra_args += await brand_ver_task
            extra_args += user_launch_args
            if browser_engine in {"cloakbrowser", "system_chrome"} and geo_mode == "ask":
                # Keep permission state at authentic "prompt", while disconnecting
                # macOS CoreLocationProvider so an accidental click on "Allow"
                # returns POSITION_UNAVAILABLE instead of real Wi-Fi street GPS.
                _append_enable_feature(extra_args, SAFE_NO_CORELOCATION_FEATURE)

            launch_env = _build_locale_timezone_env(
                locale=resolved_locale,
                timezone=resolved_timezone,
                display=display,
            )

            launch_options: dict[str, Any] = {
                "user_data_dir": profile["user_data_dir"],
                "headless": effective_headless,
                "proxy": browser_proxy,
                "args": extra_args,
                "timezone": resolved_timezone,
                "locale": resolved_locale,
                "humanize": bool(profile.get("humanize", False)),
                "human_preset": profile.get("human_preset", "default"),
                "geoip": False,
                "color_scheme": profile.get("color_scheme") or None,
                "user_agent": profile.get("user_agent") or None,
            }
            if launch_env is not None:
                launch_options["env"] = launch_env
            if display is not None:
                launch_options["viewport"] = {
                    "width": profile.get("screen_width", 1920),
                    "height": profile.get("screen_height", 1080) - 133,
                }
            elif (
                self.runtime.runtime_mode == "native"
                and (
                    requested_launch_mode == "manual"
                    # Debug mode also starts these browsers as a plain process
                    # (then attaches CDP), so it needs the same --window-size.
                    # Playwright-owned launches would read viewport as page
                    # emulation instead, so they keep their own defaults.
                    or browser_engine == "system_chrome"
                    or self.runtime.host_os == "macos"
                )
            ):
                # Native process launches need an explicit outer window size
                # (in headless mode it becomes the headless window size).
                # Without it, older macOS CloakBrowser builds can report
                # outerWidth/outerHeight as zero and create a content area
                # larger than the profile's screen geometry.
                launch_options["viewport"] = {
                    "width": profile.get("screen_width", 1440),
                    "height": profile.get("screen_height", 900),
                }
                visible = profile.get(VISIBLE_FRAME_KEY)
                if visible:
                    launch_options["viewport"] = {
                        "width": visible[2], "height": visible[3], "x": visible[0], "y": visible[1],
                    }

            use_manual_system_chrome = (
                requested_launch_mode == "manual"
                and self.runtime.runtime_mode == "native"
                and browser_engine == "system_chrome"
                and display is None
                and not effective_headless
            )
            use_manual_cloakbrowser = (
                requested_launch_mode == "manual"
                and self.runtime.runtime_mode == "native"
                and browser_engine == "cloakbrowser"
                and display is None
                and not effective_headless
            )

            effective_launch_mode = (
                "manual"
                if use_manual_system_chrome or use_manual_cloakbrowser
                else "debug"
            )
            startup_urls = _startup_urls_for_profile(profile, profile_id)

            manual_confirmed_open = False
            if browser_engine == "webkit":
                profile_cookies = _cookies_for_playwright(profile.get("cookies_json"))
                webkit_has_disk_cookies = has_webkit_persistent_cookies_on_disk(user_data_dir)
                vault_cookies = _cookies_for_playwright(vault_raw) if vault_raw else []
                if vault_cookies and not webkit_has_disk_cookies:
                    profile_cookies = _merge_playwright_cookies(profile_cookies, vault_cookies)
                try:
                    context = await webkit_ios.launch_webkit_ios_context(
                        profile=profile,
                        user_data_dir=user_data_dir,
                        headless=effective_headless,
                        browser_proxy=browser_proxy,
                        locale=resolved_locale,
                        timezone=resolved_timezone,
                        geo_coords=geo_coords,
                        geo_mode=geo_mode,
                        profile_cookies=profile_cookies,
                        startup_urls=startup_urls,
                        start_page_url=native_start_page_url(profile_id),
                        humanize=bool(profile.get("humanize", False)),
                        human_preset=str(profile.get("human_preset") or "default"),
                        on_all_windows_closed=lambda: self.stop(profile_id, reason="关闭了浏览器窗口"),
                    )
                except BrowserLaunchError:
                    raise
                except Exception as exc:
                    detail = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
                    raise BrowserLaunchError(f"启动苹果 WebKit 浏览器失败：{detail}") from exc
                if vault_cookies and webkit_has_disk_cookies and context is not None:
                    try:
                        live_c = await context.cookies()
                        if isinstance(live_c, list) and not any(
                            isinstance(c, dict) and float(c.get("expires") or -1) > 0 for c in live_c
                        ):
                            await context.add_cookies(vault_cookies)
                    except Exception as exc:
                        logger.debug("WebKit cookie vault restore skipped for %s: %s", profile_id, exc)
                actual_webkit_locale = getattr(context, "_cloak_effective_locale", None)
                if actual_webkit_locale and (
                    not resolved_locale
                    or actual_webkit_locale.split("-", 1)[0].lower() == str(resolved_locale).split("-", 1)[0].lower()
                ):
                    resolved_locale = actual_webkit_locale
            elif use_manual_system_chrome or use_manual_cloakbrowser:
                if _has_restorable_chrome_session(user_data_dir):
                    if is_relaunch:
                        manual_start_urls = []
                    else:
                        # Keep restored tabs and add one local report tab so manual,
                        # no-CDP launches are still checked on every startup.
                        manual_start_urls = [
                            native_start_page_url(profile_id)
                        ]
                else:
                    manual_start_urls = startup_urls
                manual_launcher = (
                    _launch_system_chrome_manual_process
                    if use_manual_system_chrome
                    else _launch_cloakbrowser_manual_process
                )
                manual_extra: dict[str, Any] = {}
                if use_manual_cloakbrowser and profile_binary_path is not None:
                    manual_extra["binary_path"] = profile_binary_path
                    manual_extra["kernel_version"] = profile_kernel_version
                if manual_launcher in (_REAL_CLOAK_MANUAL_LAUNCHER, _REAL_CHROME_MANUAL_LAUNCHER):
                    browser_process = await asyncio.to_thread(
                        lambda: manual_launcher(
                            **launch_options,
                            start_urls=manual_start_urls,
                            **manual_extra,
                        )
                    )
                else:
                    browser_process = manual_launcher(
                        **launch_options,
                        start_urls=manual_start_urls,
                        **manual_extra,
                    )
                if use_manual_cloakbrowser:
                    manual_confirmed_open = bool(
                        await self._wait_for_manual_start(
                            browser_process,
                            user_data_dir,
                            settle_seconds=0.0 if is_non_pro_launch else None,
                            kernel_version=profile_kernel_version or effective_kernel_ver or None,
                        )
                    )
            else:
                debug_args = [*extra_args, "--remote-debugging-address=127.0.0.1"]
                last_cdp_error: Exception | None = None
                for attempt in range(1, CDP_START_ATTEMPTS + 1):
                    cdp_port = self._reserve_cdp_port()
                    launch_options["args"] = [
                        *debug_args,
                        f"--remote-debugging-port={cdp_port}",
                    ]
                    try:
                        if browser_engine == "system_chrome":
                            launcher = _launch_system_chrome_persistent_context_async
                        elif self.runtime.host_os == "macos":
                            # Playwright rejects Cocoa's two-part locale values
                            # before launching. Direct process startup preserves
                            # them, then debug mode attaches to the requested CDP.
                            # The process launcher supports headless as well, so
                            # macOS stays on this path in both modes.
                            launcher = _launch_cloakbrowser_persistent_context_async
                        else:
                            launcher = launch_persistent_context_async
                        if (
                            browser_engine == "cloakbrowser"
                            and profile_binary_path is not None
                            and launcher is _launch_cloakbrowser_persistent_context_async
                        ):
                            context = await launcher(
                                **launch_options,
                                binary_path=profile_binary_path,
                                kernel_version=profile_kernel_version,
                            )
                        elif (
                            browser_engine == "cloakbrowser"
                            and profile_binary_path is not None
                            and launcher is launch_persistent_context_async
                        ):
                            prev_override = os.environ.get("CLOAKBROWSER_BINARY_PATH")
                            os.environ["CLOAKBROWSER_BINARY_PATH"] = os.fspath(profile_binary_path)
                            try:
                                context = await launcher(**launch_options)
                            finally:
                                if prev_override is None:
                                    os.environ.pop("CLOAKBROWSER_BINARY_PATH", None)
                                else:
                                    os.environ["CLOAKBROWSER_BINARY_PATH"] = prev_override
                        else:
                            context = await launcher(**launch_options)
                        await self._wait_for_cdp(cdp_port)
                        break
                    except (asyncio.CancelledError, BrowserLaunchError):
                        # Cancelled, or refused for a reason another attempt cannot
                        # fix (license seat, bad license): stop here, keep the reason.
                        if context is not None:
                            await self._close_context(context, profile_id)
                        self._release_cdp_port(cdp_port)
                        context = None
                        cdp_port = None
                        raise
                    except Exception as exc:
                        last_cdp_error = exc
                        if context is not None:
                            await self._close_context(context, profile_id)
                        self._release_cdp_port(cdp_port)
                        context = None
                        cdp_port = None
                        logger.warning(
                            "Browser/CDP startup attempt %d/%d failed for %s: %s",
                            attempt,
                            CDP_START_ATTEMPTS,
                            profile_id,
                            exc,
                        )
                else:
                    raise RuntimeError(
                        f"Unable to start verified CDP for profile {profile_id}"
                    ) from last_cdp_error

                if context is None or cdp_port is None:
                    raise RuntimeError(f"Browser startup did not complete for profile {profile_id}")

                # Capture copied text so the Manager clipboard endpoint can read it.
                clipboard_init_js = """
                    window.__clipboardText = '';
                    document.addEventListener('copy', () => {
                        const sel = window.getSelection();
                        if (sel) window.__clipboardText = sel.toString();
                    });
                    document.addEventListener('keydown', (e) => {
                        if ((e.ctrlKey || e.metaKey) && e.key === 'c' && !e.altKey && !e.shiftKey) {
                            const sel = window.getSelection();
                            if (sel && sel.toString()) window.__clipboardText = sel.toString();
                        }
                    });
                """
                # Only the VNC viewer reads it (the clipboard endpoint refuses
                # other modes). Elsewhere it was a `window.__clipboardText`
                # global on every page of a debug launch: one line of page
                # script tells it apart from a stock Chrome.
                init_scripts = [clipboard_init_js] if self.runtime.viewer_mode == "vnc" else []
                fingerprint_init_js = ""
                if browser_engine == "system_chrome":
                    fingerprint_init_js = _build_fingerprint_init_script(
                        locale=resolved_locale,
                        timezone=resolved_timezone,
                        platform=profile.get("platform"),
                    )
                if browser_engine == "system_chrome":
                    await _apply_cdp_locale_timezone_overrides(
                        context,
                        profile_id=profile_id,
                        locale=resolved_locale,
                        timezone=resolved_timezone,
                    )
                if fingerprint_init_js:
                    init_scripts.append(fingerprint_init_js)
                if ios_persona.is_ios(profile):
                    await ios_persona.apply_emulation(context, profile)
                    init_scripts.append(ios_persona.init_script(profile))
                for script in init_scripts:
                    await context.add_init_script(script)
                for page in context.pages:
                    for script in init_scripts:
                        try:
                            await page.evaluate(script)
                        except Exception as exc:
                            logger.debug("Init script failed on existing page: %s", exc)
                if geo_coords:
                    try:
                        await context.set_geolocation(geo_coords)
                    except Exception as exc:
                        logger.warning("Geolocation override failed for %s: %s", profile_id, exc)
                profile_cookies = _cookies_for_playwright(profile.get("cookies_json"))
                if profile_cookies:
                    try:
                        await context.add_cookies(profile_cookies)
                    except Exception as exc:
                        logger.warning("Profile cookies import failed for %s: %s", profile_id, exc)
                elif vault_raw:
                    try:
                        live_c = await context.cookies()
                        if isinstance(live_c, list) and not any(
                            isinstance(c, dict) and float(c.get("expires") or -1) > 0 for c in live_c
                        ):
                            vault_c = _cookies_for_playwright(vault_raw)
                            if vault_c:
                                await context.add_cookies(vault_c)
                    except Exception as exc:
                        logger.debug("Cookie vault restore skipped for %s: %s", profile_id, exc)
                browser_process = getattr(context, "_cloak_browser_process", None)

            launched_kernel_ver: str | None = None
            uses_pro_seat = False
            if browser_engine == "cloakbrowser":
                launched_bin = getattr(browser_process, "_cloak_binary_path", None)
                bin_ref = launched_bin if isinstance(launched_bin, Path) else profile_binary_path
                if profile_binary_path is not None:
                    uses_pro_seat = "-pro" in os.fspath(profile_binary_path)
                elif isinstance(bin_ref, Path) and _cached_binary_version(bin_ref) is not None:
                    uses_pro_seat = "-pro" in os.fspath(bin_ref)
                else:
                    try:
                        from cloakbrowser.license import resolve_license_key

                        uses_pro_seat = bool(resolve_license_key())
                    except Exception:
                        uses_pro_seat = True
                launched_kernel_ver = (
                    profile_kernel_version
                    or (_version_core(_cached_binary_version(launched_bin)) if isinstance(launched_bin, Path) else None)
                    or _version_core(effective_kernel_ver)
                )
                stored_kv = (profile.get("kernel_version") or "").strip()
                stored_core = _version_core(stored_kv)
                should_persist_kv = (
                    not stored_kv
                    or not _allow_kernel_recovery
                    or (stored_core is not None and stored_core in self._retired_pro_kernels)
                )
                if launched_kernel_ver and re.match(r"^\d+(?:\.\d+){1,4}$", launched_kernel_ver) and stored_kv != launched_kernel_ver:
                    if should_persist_kv:
                        try:
                            from . import database as db

                            db.set_profile_kernel_version(profile_id, launched_kernel_ver)
                            profile["kernel_version"] = launched_kernel_ver
                        except Exception as exc:
                            logger.debug("Could not persist initial kernel_version for %s: %s", profile_id, exc)

            running = RunningProfile(
                profile_id=profile_id,
                context=context,
                cdp_port=cdp_port,
                display=display,
                ws_port=ws_port,
                effective_timezone=resolved_timezone,
                effective_locale=resolved_locale,
                proxy_geo=proxy_geo,
                browser_engine=browser_engine,
                launch_mode=effective_launch_mode,
                proxy_bridge=proxy_bridge,
                proxy_switch=proxy_switch,
                xray_process=xray_process,
                browser_process=browser_process,
                screen=(int(profile.get("screen_width") or 0), int(profile.get("screen_height") or 0)),
                headless=effective_headless,
                kernel_version=launched_kernel_ver,
                user_data_dir=user_data_dir,
                uses_pro_seat=uses_pro_seat,
                seen_profile_open=bool(manual_confirmed_open),
                recovered_from_retired_kernel=not _allow_kernel_recovery,
            )
            if context is not None:
                context.on(
                    "close",
                    lambda *_: asyncio.ensure_future(self._on_browser_closed(profile_id)),
                )
            elif browser_process is not None:
                running.monitor_task = asyncio.create_task(
                    self._watch_process(profile_id, browser_process),
                    name=f"cloakbrowser-watch-{profile_id}",
                )
                if (
                    effective_launch_mode == "manual"
                    and browser_engine == "cloakbrowser"
                    and self.runtime.runtime_mode == "native"
                    and not fixed_language
                ):
                    running.language_watch_task = asyncio.create_task(
                        self._watch_language_choice(profile_id, browser_process, user_data_dir),
                        name=f"cloakbrowser-language-{profile_id}",
                    )
            if (
                browser_process is not None
                and not effective_headless
                and self.runtime.host_os == "macos"
                and self.runtime.runtime_mode == "native"
            ):
                # Manual and debug launches alike: a headless one has no window.
                if manual_confirmed_open:
                    running.window_watch_task = asyncio.create_task(
                        self._watch_macos_windows(
                            profile_id,
                            browser_process,
                            user_data_dir,
                            already_open=True,
                        ),
                        name=f"cloakbrowser-windows-{profile_id}",
                    )
                else:
                    running.window_watch_task = asyncio.create_task(
                        self._watch_macos_windows(profile_id, browser_process, user_data_dir),
                        name=f"cloakbrowser-windows-{profile_id}",
                    )

            async with self._lock:
                self.running[profile_id] = running
                self._launching.discard(profile_id)

            if (
                self.runtime.runtime_mode == "native"
                and browser_engine in {"system_chrome", "webkit"}
                and not effective_headless
                and context is not None
            ):
                await _open_native_start_page(context, profile_id, startup_urls)

            logger.info(
                "Launched profile %s (runtime=%s, mode=%s, display=%s, ws_port=%s, cdp_port=%s)",
                profile_id,
                self.runtime.runtime_mode,
                effective_launch_mode,
                f":{display}" if display is not None else "native",
                ws_port,
                cdp_port if cdp_port is not None else "none",
            )
            if browser_engine == "cloakbrowser" and uses_pro_seat:
                self._note_cloak_seat_event()
            return running

        except BaseException as exc:
            async with self._lock:
                self._launching.discard(profile_id)
            self.cookie_pulls.drop(profile_id)
            if context is not None:
                await self._close_context(context, profile_id)
            elif browser_process is not None:
                await _terminate_process_async(browser_process, ask_to_quit=False)
            if proxy_bridge is not None:
                await proxy_bridge.close()
            if proxy_switch is not None:
                await proxy_switch.close()
            if xray_process is not None:
                await xray_process.close()
            if cdp_port is not None:
                self._release_cdp_port(cdp_port)
            if display is not None:
                await self.vnc.stop_vnc(display)
            if isinstance(exc, BrowserLaunchError) and "授权并发已满" in str(exc):
                self._note_cloak_seat_event(denied=True)
                other_cloak = [
                    r for r in self.running.values()
                    if r.browser_engine == "cloakbrowser" and getattr(r, "uses_pro_seat", True)
                ]
                if not other_cloak:
                    raise BrowserLaunchError(
                        "启动失败：授权并发已满 —— 本地浏览器窗口已全部关闭，但云端免费名额（1/1）仍在冷却释放中"
                        "（上次异常中断后云端最长约 4 分钟自动归还），请看顶部名额指示灯变绿后即可打开",
                        exit_code=76,
                    ) from exc
            if (
                _allow_kernel_recovery
                and isinstance(exc, BrowserLaunchError)
                and exc.exit_code == 78
                and attempted_pro_kernel
                and (_version_tuple(attempted_pro_kernel) or (0,))[0] >= 150
            ):
                reachable = await asyncio.to_thread(license_host_reachable, timeout=2.0)
                if reachable:
                    newer_ver = await asyncio.to_thread(self._find_newer_pro_kernel, attempted_pro_kernel)
                    if newer_ver:
                        self._retired_pro_kernels.add(attempted_pro_kernel)
                        logger.warning(
                            "Pro kernel %s exited with code 78 while cloakbrowser.dev is reachable; "
                            "auto-upgrading profile %s to %s and relaunching",
                            attempted_pro_kernel,
                            profile_id,
                            newer_ver,
                        )
                        try:
                            from . import database as db

                            db.set_profile_kernel_version(profile_id, newer_ver)
                        except Exception as persist_exc:
                            logger.debug("Could not persist upgraded kernel_version for %s: %s", profile_id, persist_exc)
                        upgraded_profile = {**profile, "kernel_version": newer_ver}
                        return await self.launch(
                            upgraded_profile,
                            launch_mode=requested_launch_mode,
                            headless=headless,
                            is_relaunch=True,
                            _skip_preflight=_skip_preflight,
                            _allow_kernel_recovery=False,
                        )
            raise

    async def _close_context(self, context: Any, profile_id: str) -> None:
        try:
            await context.close()
        except Exception as exc:
            logger.warning("Error closing context for %s: %s", profile_id, exc)

    async def _watch_process(self, profile_id: str, process: subprocess.Popen[Any]) -> None:
        window_misses = 0
        returncode: int | None = None
        try:
            while True:
                polled = process.poll()
                if isinstance(polled, int):
                    returncode = polled
                    with suppress(OSError, subprocess.TimeoutExpired):
                        await asyncio.to_thread(process.wait, 0)
                    break
                if (
                    self.runtime.host_os == "windows"
                    and self.runtime.runtime_mode == "native"
                ):
                    live_entry = self.running.get(profile_id)
                    proc_pid = getattr(process, "pid", None)
                    if (
                        isinstance(live_entry, RunningProfile)
                        and not live_entry.headless
                        and isinstance(live_entry.user_data_dir, Path)
                        and isinstance(proc_pid, int)
                    ):
                        win_open = await asyncio.to_thread(
                            profile_files_open, proc_pid, live_entry.user_data_dir,
                        )
                        if win_open is True:
                            live_entry.seen_profile_open = True
                            window_misses = 0
                        elif win_open is False and live_entry.seen_profile_open:
                            window_misses += 1
                            if window_misses >= MAC_WINDOW_CLOSED_CHECKS:
                                logger.info(
                                    "Last window closed for profile %s on Windows; closing its browser",
                                    profile_id,
                                )
                                await self.stop(profile_id, reason="关闭了浏览器窗口", profile_closed=True)
                                return
                        else:
                            window_misses = 0
                await asyncio.sleep(PROCESS_WATCH_POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Process watcher failed for %s: %s", profile_id, exc)
            return
        if returncode is None:
            raw_rc = getattr(process, "returncode", None)
            returncode = raw_rc if isinstance(raw_rc, int) else None
        running_entry = self.running.get(profile_id)
        running_kv = running_entry.kernel_version if isinstance(running_entry, RunningProfile) else None
        if (
            returncode == 78
            and isinstance(running_entry, RunningProfile)
            and running_entry.browser_process is process
            and running_entry.browser_engine == "cloakbrowser"
            and running_entry.uses_pro_seat
            and not running_entry.recovered_from_retired_kernel
            and (time.monotonic() - running_entry.started_mono) <= RETIRED_KERNEL_RECOVERY_WINDOW_SECONDS
            and running_kv
            and (_version_tuple(running_kv) or (0,))[0] >= 150
        ):
            recovered = await self._recover_post_launch_exit_78(profile_id, running_entry)
            if recovered:
                return
        await self._on_browser_closed(
            profile_id,
            exit_reason=_browser_exit_reason(returncode, kernel_version=running_kv),
        )

    async def _recover_post_launch_exit_78(
        self,
        profile_id: str,
        running_entry: RunningProfile,
    ) -> bool:
        """Auto-upgrade and relaunch when an old Pro binary exits 78 right after opening."""
        bound_core = _version_core(running_entry.kernel_version)
        if not bound_core:
            return False
        reachable = await asyncio.to_thread(license_host_reachable, timeout=2.0)
        if not reachable:
            return False
        newer_ver = await asyncio.to_thread(self._find_newer_pro_kernel, bound_core)
        if not newer_ver:
            return False
        self._retired_pro_kernels.add(bound_core)
        logger.warning(
            "Pro kernel %s exited with code 78 %.1fs after launch while cloakbrowser.dev is reachable; "
            "auto-upgrading profile %s to %s and relaunching",
            bound_core,
            max(0.0, time.monotonic() - running_entry.started_mono),
            profile_id,
            newer_ver,
        )
        async with self._lock:
            current = self.running.get(profile_id)
            if current is not running_entry:
                return False
            self.running.pop(profile_id, None)
        await self._dispose_running(running_entry, close_context=True)
        try:
            from . import database as db

            db.set_profile_kernel_version(profile_id, newer_ver)
            fresh_profile = db.get_profile(profile_id)
        except Exception as exc:
            logger.debug("Could not reload profile %s for retired-kernel recovery: %s", profile_id, exc)
            fresh_profile = None
        if not fresh_profile:
            return False
        fresh_profile["kernel_version"] = newer_ver
        try:
            await self.launch(
                fresh_profile,
                launch_mode=running_entry.launch_mode,
                headless=running_entry.headless,
                is_relaunch=True,
                _allow_kernel_recovery=False,
            )
            return True
        except Exception as exc:
            logger.warning("Auto-recovery relaunch for profile %s on %s failed: %s", profile_id, newer_ver, exc)
            try:
                from . import database as db

                db.mark_profile_exit(profile_id, str(exc))
            except Exception:
                pass
            return True

    async def _license_route_args(
        self,
        browser_proxy: str | None,
        user_launch_args: list[str],
        *,
        kernel_version: str | None = None,
    ) -> list[str]:
        """``--license-through-proxy`` when a proxied Pro launch cannot reach
        cloakbrowser.dev directly; the proxy was just checked by the geo
        lookup, so the license check goes the way that works."""
        if not browser_proxy or _has_chrome_arg(user_launch_args, LICENSE_THROUGH_PROXY_ARG):
            return []
        ver = kernel_version if kernel_version is not None else get_effective_chromium_version()
        major = _kernel_major(ver)
        if major is None or major < LICENSE_THROUGH_PROXY_MIN_MAJOR:
            return []
        try:
            from cloakbrowser.license import resolve_license_key

            if not resolve_license_key():
                return []  # free kernel: no license check at all
        except Exception:
            return []
        try:
            reachable = await asyncio.wait_for(
                asyncio.to_thread(license_host_reachable),
                timeout=LICENSE_PROBE_TIMEOUT_SECONDS + 2,
            )
        except (asyncio.TimeoutError, TimeoutError):
            reachable = False
        if reachable:
            return []
        logger.warning(
            "cloakbrowser.dev is unreachable directly; routing the license check through the profile proxy"
        )
        return [LICENSE_THROUGH_PROXY_ARG]

    async def _brand_version_args(
        self,
        profile: dict[str, Any],
        user_launch_args: list[str],
        *,
        kernel_version: str | None = None,
    ) -> list[str]:
        """Report the current stable patch of the kernel's Chrome major.

        Only for Chrome-branded profiles that did not set a version
        themselves; the kernel applies a version only with a brand set.
        """
        options = parse_fingerprint_options(profile)
        if options.brand_version or options.brand not in (None, "Chrome"):
            return []
        if _has_chrome_arg(user_launch_args, "--fingerprint-brand-version"):
            return []
        resolved_kv = kernel_version if kernel_version is not None else get_effective_chromium_version()
        if not re.match(r"^\d+\.\d+\.\d+\.\d+", resolved_kv or ""):
            return []  # unknown kernel version: nothing to align
        from . import database as db

        try:
            versions = await asyncio.wait_for(
                chrome_versions.stable_versions(str(profile.get("platform") or ""), db.get_setting, db.set_setting),
                timeout=chrome_versions.FETCH_SECONDS + 1,
            )
        except Exception:
            return []
        target = chrome_versions.aligned_patch(resolved_kv, versions)
        if target is None:
            return []
        args = [f"--fingerprint-brand-version={target}"]
        if not options.brand and not _has_chrome_arg(user_launch_args, "--fingerprint-brand"):
            args.insert(0, "--fingerprint-brand=Chrome")
        return args

    async def _wait_for_manual_start(
        self,
        process: subprocess.Popen[Any],
        user_data_dir: Path,
        *,
        settle_seconds: float | None = None,
        kernel_version: str | None = None,
    ) -> bool:
        """Return once the browser has opened its profile; raise if it exits first.

        Returns True when ``lsof`` positively observed open profile files, False
        otherwise. Without this a launch reported success at once, and a Pro
        kernel that could not verify its license showed no window and quietly exited.
        Outside macOS (no lsof check) only a quick early-exit check is made.
        """
        if not (self.runtime.host_os in {"macos", "windows"} and self.runtime.runtime_mode == "native"):
            await asyncio.sleep(CLOAKBROWSER_LICENSE_STARTUP_GRACE)
            _raise_if_exited(process, kernel_version=kernel_version)
            return False
        effective_settle = MAC_STARTUP_SETTLE_SECONDS if settle_seconds is None else settle_seconds
        deadline = time.monotonic() + MAC_STARTUP_OPEN_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            _raise_if_exited(process, kernel_version=kernel_version)
            opened = await asyncio.to_thread(profile_files_open, process.pid, user_data_dir)
            if opened is None or opened:
                if MAC_STARTUP_POLL_SECONDS > 0 and effective_settle > 0:
                    await asyncio.sleep(effective_settle)
                    _raise_if_exited(process, kernel_version=kernel_version)
                return bool(opened)  # open, or lsof cannot tell: never hold a launch on a guess
            await asyncio.sleep(MAC_STARTUP_POLL_SECONDS)
        _raise_if_exited(process, kernel_version=kernel_version)
        await _terminate_process_async(process)
        raise BrowserLaunchError(
            f"启动失败：浏览器 {int(MAC_STARTUP_OPEN_TIMEOUT_SECONDS)} 秒内没有打开窗口"
            "（可能在等授权校验或网络），已结束这个进程，请检查网络后重试"
        )

    async def _watch_macos_windows(
        self,
        profile_id: str,
        process: subprocess.Popen[Any],
        user_data_dir: Path,
        *,
        already_open: bool = False,
    ) -> None:
        """macOS keeps a browser running after its last window closes; end it then.

        Chromium releases every file in the profile folder as soon as the last
        window closes (a minimized or hidden window keeps them), so two checks
        in a row without any open profile file mean the windows are gone.
        """
        await asyncio.sleep(MAC_WINDOW_WATCH_START_SECONDS)
        misses = 0
        # A browser that has not opened its profile yet (a Pro kernel still
        # verifying its license, a slow start) holds no profile files either:
        # only a profile seen open and then released means the windows closed.
        # When _wait_for_manual_start already confirmed open files, start with
        # seen_open=True so a quick close within the initial delay is never missed.
        seen_open = already_open
        while process.poll() is None:
            files_open = await asyncio.to_thread(profile_files_open, process.pid, user_data_dir)
            if files_open is None or not seen_open and not files_open:
                misses = 0
            elif files_open:
                seen_open = True
                live_entry = self.running.get(profile_id)
                if isinstance(live_entry, RunningProfile):
                    live_entry.seen_profile_open = True
                misses = 0
            else:
                misses += 1
                if misses >= MAC_WINDOW_CLOSED_CHECKS:
                    logger.info("Last window closed for profile %s; closing its browser", profile_id)
                    await self.stop(profile_id, reason="关闭了浏览器窗口", profile_closed=True)
                    return
            await asyncio.sleep(MAC_WINDOW_WATCH_INTERVAL_SECONDS)

    async def _watch_language_choice(
        self,
        profile_id: str,
        process: subprocess.Popen[Any],
        user_data_dir: Path,
    ) -> None:
        """Restart the browser once the user moves another language to the top.

        Chromium on macOS cannot switch its interface while running, so the
        Manager relaunches it; the next launch reads the new first language.
        Only a change from what was first at launch counts, and only once it
        has settled, so adding a language and then moving it is one restart.
        """
        initial = await asyncio.to_thread(first_web_language, user_data_dir)
        seen: str | None = None
        reads = 0
        while process.poll() is None:
            await asyncio.sleep(LANGUAGE_WATCH_INTERVAL_SECONDS)
            running = self.running.get(profile_id)
            if running is None:
                return
            first = await asyncio.to_thread(first_web_language, user_data_dir)
            if first == initial:
                seen, reads = None, 0
                continue
            reads = reads + 1 if first == seen else 1
            seen = first
            if reads < LANGUAGE_WATCH_STABLE_READS:
                continue
            target = await asyncio.to_thread(
                language_switch_target, user_data_dir, running.effective_locale,
            )
            if target is None:
                initial, seen, reads = first, None, 0
                continue
            await self._restart_for_language(profile_id, target)
            return

    async def _restart_for_language(self, profile_id: str, language: str) -> None:
        from . import database as db

        profile = db.get_profile(profile_id)
        if not profile or profile.get("deleted_at"):
            return
        logger.info("Restarting profile %s to switch its language to %s", profile_id, language)
        await self.stop(profile_id, reason=f"切换浏览器语言为 {language}")
        try:
            running = await self.launch(profile, launch_mode="manual")
        except Exception as exc:
            logger.warning("Could not reopen profile %s after a language change: %s", profile_id, exc)
            db.mark_profile_exit(profile_id, f"切换语言后重新打开失败：{exc}")
            return
        db.mark_profile_opened(profile_id, running.proxy_geo)

    async def _dispose_running(
        self,
        running: RunningProfile,
        *,
        close_context: bool,
        profile_closed: bool = False,
    ) -> None:
        # The extension's pull token dies with the browser; a pull still
        # waiting on it fails at once instead of running out its timeout.
        self.cookie_pulls.drop(running.profile_id)
        if (
            running.language_watch_task is not None
            and running.language_watch_task is not asyncio.current_task()
        ):
            running.language_watch_task.cancel()
            with suppress(asyncio.CancelledError):
                await running.language_watch_task
        if (
            running.window_watch_task is not None
            and running.window_watch_task is not asyncio.current_task()
        ):
            running.window_watch_task.cancel()
            with suppress(asyncio.CancelledError):
                await running.window_watch_task
        if (
            running.monitor_task is not None
            and running.monitor_task is not asyncio.current_task()
        ):
            running.monitor_task.cancel()
            with suppress(asyncio.CancelledError):
                await running.monitor_task
        effective_profile_closed = profile_closed or running.headless
        if (
            not effective_profile_closed
            and running.seen_profile_open
            and self.runtime.host_os in {"macos", "windows"}
            and self.runtime.runtime_mode == "native"
            and running.browser_process is not None
            and running.browser_process.poll() is None
            and running.user_data_dir is not None
        ):
            files_open = await asyncio.to_thread(
                profile_files_open,
                running.browser_process.pid,
                running.user_data_dir,
            )
            if files_open is False:
                logger.info(
                    "Profile %s windows already closed before dispose; terminating to free license seat immediately",
                    running.profile_id,
                )
                effective_profile_closed = True
        if not profile_closed and running.context is not None:
            try:
                raw_c = await running.context.cookies()
                if isinstance(raw_c, list):
                    now_ts = time.time()
                    persistent = [
                        c for c in live_cookies_to_profile(raw_c)
                        if not c.get("session")
                        and isinstance((exp := c.get("expirationDate", c.get("expires"))), (int, float))
                        and float(exp) > now_ts
                    ]
                    if persistent:
                        from . import database as db
                        db.save_cookie_vault(running.profile_id, json.dumps(persistent, ensure_ascii=False))
            except Exception as exc:
                logger.debug("Cookie vault snapshot before close skipped for %s: %s", running.profile_id, exc)
        if effective_profile_closed:
            # Before a debug context's own cleanup, which would ask it to quit.
            await _terminate_process_async(running.browser_process, ask_to_quit=False)
        if close_context and running.context is not None:
            await self._close_context(running.context, running.profile_id)
        await _terminate_process_async(running.browser_process)
        if running.proxy_bridge is not None:
            await running.proxy_bridge.close()
        if running.proxy_switch is not None:
            await running.proxy_switch.close()
        if running.xray_process is not None:
            await running.xray_process.close()
        if running.display is not None:
            await self.vnc.stop_vnc(running.display)
        if running.cdp_port is not None:
            self._release_cdp_port(running.cdp_port)
        if running.browser_engine == "cloakbrowser" and getattr(running, "uses_pro_seat", True):
            self._note_cloak_seat_event(closed=True)

    async def _on_browser_closed(self, profile_id: str, *, exit_reason: str = "浏览器关闭"):
        """Release resources after a browser crash or user-initiated close."""
        async with self._lock:
            running = self.running.pop(profile_id, None)

        if running:
            logger.info("Browser closed for profile %s, cleaning up", profile_id)
            await self._dispose_running(running, close_context=True)
            try:
                from . import database as db
                db.mark_profile_exit(profile_id, exit_reason)
            except Exception as exc:
                logger.debug("Could not persist exit status for %s: %s", profile_id, exc)

    async def stop(self, profile_id: str, reason: str = "用户关闭", *, profile_closed: bool = False):
        """Stop a running browser instance and release all owned resources.

        ``profile_closed`` means its last window is already gone (see
        ``_terminate_process_async``).
        """
        # Pop before close so the close event observes an already-clean state.
        async with self._lock:
            running = self.running.pop(profile_id, None)

        if not running:
            return

        logger.info("Stopping profile %s", profile_id)
        await self._dispose_running(running, close_context=True, profile_closed=profile_closed)
        try:
            from . import database as db
            db.mark_profile_exit(profile_id, reason)
        except Exception as exc:
            logger.debug("Could not persist stop status for %s: %s", profile_id, exc)

    def _expected_timezone_and_locale(
        self,
        profile: dict[str, Any],
        geo: dict[str, Any] | None,
    ) -> tuple[str | None, str | None]:
        """Compute expected ``(timezone, locale)`` using the exact rules of ``launch()``."""
        resolved_timezone = profile.get("timezone") or None
        resolved_locale = profile.get("locale") or None
        if isinstance(geo, dict):
            exit_timezone = geo.get("timezone") or None
            exit_locale = geo.get("suggested_locale") or None
            if exit_timezone and (profile.get("geoip") or not resolved_timezone):
                resolved_timezone = exit_timezone
            if exit_locale and (profile.get("geoip") or not resolved_locale):
                resolved_locale = exit_locale

        fixed_language = parse_fingerprint_options(profile).language
        if fixed_language:
            resolved_locale = fixed_language
        elif self._browser_engine(profile) != "webkit" and profile.get("user_data_dir"):
            preferred = settings_preferred_language(Path(profile["user_data_dir"]))
            if preferred and resolved_locale:
                resolved_locale = preferred
        return resolved_timezone, resolved_locale

    async def _reset_profile_identity(
        self,
        profile_id: str,
        updated_profile: dict[str, Any],
    ) -> dict[str, Any]:
        """Wipe ``user_data_dir``, clear Cookie Vault, and roll a fresh seed/persona."""
        from . import database as db
        from . import profile_reset

        self.cookie_pulls.drop(profile_id)
        data_dir = (
            profile_reset.owned_data_dir(updated_profile, db.DATA_DIR / "profiles")
            or profile_reset.owned_data_dir(updated_profile, self.runtime.data_dir / "profiles")
        )
        if data_dir is None and updated_profile.get("user_data_dir"):
            try:
                candidate_dir = Path(updated_profile["user_data_dir"]).resolve()
                runtime_root = self.runtime.data_dir.resolve()
                if candidate_dir != runtime_root and candidate_dir.is_relative_to(runtime_root):
                    data_dir = candidate_dir
            except (OSError, ValueError):
                data_dir = None

        if data_dir is not None:
            await asyncio.to_thread(profile_reset.wipe_data_dir, data_dir)

        with suppress(Exception):
            db.clear_cookie_vault(profile_id)

        fresh_fields = profile_reset.fresh_identity(
            updated_profile,
            host_os=self.runtime.host_os,
            native=self._browser_engine(updated_profile) == "system_chrome",
            host_arch=detect_host_arch(),
        )
        updated_profile.update(fresh_fields)
        db_fields = {
            **{
                k: updated_profile[k]
                for k in ("proxy", "proxy_id", "proxy_connection_mode", "relay_id")
                if k in updated_profile
            },
            **fresh_fields,
        }
        with suppress(Exception):
            if db.DB_PATH.exists():
                db.update_profile(profile_id, **db_fields)
        return fresh_fields

    async def _probe_stopped_proxy_geo(
        self,
        profile_id: str,
        updated_profile: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Best-effort exit GeoIP probe when changing a stopped profile's proxy on the homepage."""
        raw_proxy = updated_profile.get("proxy") or None
        if not raw_proxy:
            return None
        try:
            proxy = _normalize_proxy(raw_proxy)
            _validate_proxy(proxy)
            relay = validate_profile_route(
                proxy,
                updated_profile.get("proxy_connection_mode", "direct"),
                updated_profile.get("relay_id"),
            )
        except Exception:
            return None

        user_data_dir = Path(updated_profile["user_data_dir"])
        temp_xray: XrayProcess | None = None
        temp_switch: Socks5ProxySwitch | None = None
        try:
            upstream = proxy
            if relay:
                temp_xray = await start_xray_proxy(
                    proxy,
                    user_data_dir=user_data_dir,
                    data_dir=self.runtime.data_dir,
                    relay_link=relay["proxy"],
                )
                upstream = temp_xray.browser_proxy
            elif is_xray_link(proxy):
                temp_xray = await start_xray_proxy(
                    proxy,
                    user_data_dir=user_data_dir,
                    data_dir=self.runtime.data_dir,
                )
                upstream = temp_xray.browser_proxy

            probe = await asyncio.to_thread(
                probe_proxy,
                upstream if temp_xray is not None else proxy,
            )
            if not probe.ok:
                return None
            temp_switch = Socks5ProxySwitch(upstream)
            geo_proxy = await temp_switch.start()
            geo = await asyncio.wait_for(fetch_proxy_geo(geo_proxy), timeout=8)
            if isinstance(geo, dict) and geo.get("ip"):
                return {**geo, "connection_mode": "proxy"}
            return None
        except Exception as exc:
            logger.debug("Best-effort GeoIP probe on stopped profile %s skipped: %s", profile_id, exc)
            return None
        finally:
            if temp_switch is not None:
                with suppress(Exception):
                    await temp_switch.close()
            if temp_xray is not None:
                with suppress(Exception):
                    await temp_xray.close()

    async def switch_running_proxy(
        self,
        profile_id: str,
        updated_profile: dict[str, Any],
        *,
        reset_identity: bool = False,
    ) -> dict[str, Any]:
        """Switch a profile's proxy with lossless preflight and fingerprint sync.

        1. Pre-validates and probes the new proxy (and resolves its GeoIP) BEFORE
           touching the running window or existing tunnel; a dead proxy raises
           ``BrowserLaunchError`` (HTTP 400) while leaving the current browser intact.
        2. Only hot-swaps ``Socks5ProxySwitch`` in-place when exit IP, timezone, and
           locale are all unchanged and ``reset_identity`` is False.
        3. Otherwise gracefully stops the browser first (saving tabs and freeing the
           single free-tier concurrency seat, plus destroying stale TLS 1.3 tickets /
           HTTP/2 pools) and seamlessly relaunches with synchronized CLI fingerprint
           flags (``--fingerprint-webrtc-ip``, ``--fingerprint-timezone``,
           ``--fingerprint-locale``, ``Preferences.intl``).
        """
        running = self.running.get(profile_id)
        if running is None:
            if reset_identity:
                await self._reset_profile_identity(profile_id, updated_profile)
            stopped_geo = await self._probe_stopped_proxy_geo(profile_id, updated_profile)
            if stopped_geo and updated_profile.get("geoip"):
                if stopped_geo.get("timezone"):
                    updated_profile["timezone"] = stopped_geo["timezone"]
                if stopped_geo.get("suggested_locale"):
                    updated_profile["locale"] = stopped_geo["suggested_locale"]
            return {
                "applied_live": False,
                "relaunched": False,
                "was_reset": bool(reset_identity),
                "region_changed": False,
                "requires_restart": False,
                "proxy_geo": stopped_geo,
            }

        raw_proxy = updated_profile.get("proxy") or None
        proxy = _normalize_proxy(raw_proxy) if raw_proxy else None
        if proxy:
            _validate_proxy(proxy)

        relay = validate_profile_route(
            proxy,
            updated_profile.get("proxy_connection_mode", "direct"),
            updated_profile.get("relay_id"),
        )
        user_data_dir = Path(updated_profile["user_data_dir"])
        new_xray: XrayProcess | None = None
        temp_switch: Socks5ProxySwitch | None = None
        new_upstream: str | None = proxy
        connection_mode = "proxy" if proxy else "direct"
        new_geo: dict[str, Any] = {"connection_mode": connection_mode}

        try:
            if relay:
                new_xray = await start_xray_proxy(
                    proxy,
                    user_data_dir=user_data_dir,
                    data_dir=self.runtime.data_dir,
                    relay_link=relay["proxy"],
                )
                new_upstream = new_xray.browser_proxy
            elif proxy and is_xray_link(proxy):
                new_xray = await start_xray_proxy(
                    proxy,
                    user_data_dir=user_data_dir,
                    data_dir=self.runtime.data_dir,
                )
                new_upstream = new_xray.browser_proxy

            connection_mode = "proxy" if new_upstream else "direct"
            new_geo = {"connection_mode": connection_mode}

            if new_upstream:
                probe = await asyncio.to_thread(
                    probe_proxy,
                    new_upstream if new_xray is not None else proxy,
                )
                if not probe.ok:
                    raise BrowserLaunchError(f"切换代理失败：新代理不可用，{probe.message}")
                temp_switch = Socks5ProxySwitch(new_upstream)
                geo_proxy = await temp_switch.start()
            else:
                geo_proxy = None

            try:
                geo = await asyncio.wait_for(fetch_proxy_geo(geo_proxy), timeout=12)
                if isinstance(geo, dict):
                    new_geo = {**geo, "connection_mode": connection_mode}
            except Exception as exc:
                logger.warning("GeoIP lookup during proxy switch precheck failed for %s: %s", profile_id, exc)
        except BaseException:
            if temp_switch is not None:
                with suppress(Exception):
                    await temp_switch.close()
            if new_xray is not None:
                with suppress(Exception):
                    await new_xray.close()
            raise
        finally:
            if temp_switch is not None:
                with suppress(Exception):
                    await temp_switch.close()
                temp_switch = None

        old_geo = running.proxy_geo if isinstance(running.proxy_geo, dict) else {}
        old_ip = old_geo.get("ip") or None
        old_country = old_geo.get("country_code") or None
        old_tz = running.effective_timezone
        old_locale = running.effective_locale

        next_ip = new_geo.get("ip") or None
        next_country = new_geo.get("country_code") or None
        next_tz, next_locale = self._expected_timezone_and_locale(updated_profile, new_geo)
        region_changed = bool(
            (old_country and next_country and old_country != next_country)
            or (old_tz and next_tz and old_tz != next_tz)
        )

        can_swap_live = (
            not reset_identity
            and running.proxy_switch is not None
            and bool(next_ip)
            and next_ip == old_ip
            and next_tz == old_tz
            and next_locale == old_locale
        )
        if can_swap_live:
            old_xray = running.xray_process
            running.proxy_switch.switch_upstream(new_upstream)
            running.xray_process = new_xray
            if old_xray is not None:
                with suppress(Exception):
                    await old_xray.close()
            running.proxy_geo = new_geo
            if running.context is not None and running.browser_engine in {"cloakbrowser", "webkit"}:
                _, geo_coords = geolocation_plan(updated_profile, new_geo, can_override=True)
                if geo_coords:
                    with suppress(Exception):
                        await running.context.set_geolocation(geo_coords)
            try:
                from . import database as db
                if db.DB_PATH.exists():
                    db.mark_profile_opened(profile_id, new_geo)
            except Exception as exc:
                logger.debug("Could not persist proxy_geo after live switch for %s: %s", profile_id, exc)

            return {
                "applied_live": True,
                "relaunched": False,
                "was_reset": False,
                "region_changed": region_changed,
                "requires_restart": False,
                "proxy_geo": new_geo,
            }

        # Close temporary precheck Xray before relaunching so launch() starts clean.
        if new_xray is not None:
            with suppress(Exception):
                await new_xray.close()
            new_xray = None

        prev_mode = running.launch_mode or "manual"
        prev_headless = running.headless
        await self.stop(profile_id, reason="切换代理并同步浏览器指纹")

        if reset_identity:
            await self._reset_profile_identity(profile_id, updated_profile)

        if updated_profile.get("geoip"):
            if new_geo.get("timezone"):
                updated_profile["timezone"] = new_geo["timezone"]
            if new_geo.get("suggested_locale"):
                updated_profile["locale"] = new_geo["suggested_locale"]
        if new_geo.get("ip"):
            updated_profile["proxy_geo"] = new_geo

        try:
            from . import database as db
            if db.DB_PATH.exists():
                persist_cols = {
                    k: updated_profile[k]
                    for k in ("proxy", "proxy_id", "proxy_connection_mode", "relay_id", "timezone", "locale")
                    if k in updated_profile
                }
                if persist_cols:
                    db.update_profile(profile_id, **persist_cols)
        except Exception as exc:
            logger.debug("Could not pre-persist profile fields before relaunch for %s: %s", profile_id, exc)

        relaunched = await self.launch(
            updated_profile,
            launch_mode=prev_mode,
            headless=prev_headless,
            is_relaunch=not reset_identity,
        )
        final_geo = (
            self.running[profile_id].proxy_geo
            if profile_id in self.running and self.running[profile_id].proxy_geo
            else (
                relaunched.proxy_geo
                if relaunched is not None and getattr(relaunched, "proxy_geo", None)
                else new_geo
            )
        )
        try:
            from . import database as db
            if db.DB_PATH.exists() and final_geo:
                db.mark_profile_opened(profile_id, final_geo)
        except Exception as exc:
            logger.debug("Could not persist proxy_geo after relaunch for %s: %s", profile_id, exc)

        return {
            "applied_live": False,
            "relaunched": True,
            "was_reset": bool(reset_identity),
            "region_changed": region_changed,
            "requires_restart": False,
            "proxy_geo": final_geo,
        }

    def get_status(self, profile_id: str, profile: dict[str, Any] | None = None) -> dict[str, Any]:
        """Get running status and viewer capabilities for a profile."""
        running = self.running.get(profile_id)
        running_engine = getattr(running, "browser_engine", None) if running else None
        browser_engine = (
            running_engine
            if isinstance(running_engine, str)
            else self._browser_engine(profile)
        )
        running_launch_mode = getattr(running, "launch_mode", None) if running else None
        launch_mode = (
            running_launch_mode
            if running_launch_mode in {"manual", "debug"}
            else ("debug" if running else None)
        )
        running_proxy_geo = getattr(running, "proxy_geo", None) if running else None
        proxy_geo = running_proxy_geo if isinstance(running_proxy_geo, dict) else None
        status = {
            "status": "running" if running else "stopped",
            "runtime_mode": self.runtime.runtime_mode,
            "viewer_mode": self.runtime.viewer_mode,
            "vnc_ws_port": running.ws_port if running else None,
            "display": (
                f":{running.display}"
                if running and running.display is not None
                else None
            ),
            "browser_engine": browser_engine,
            "cdp_url": (
                f"/api/profiles/{profile_id}/cdp"
                if running and running.cdp_port is not None
                else None
            ),
            "launch_mode": launch_mode,
            "proxy_geo": proxy_geo,
        }
        return status

    async def pull_profile_cookies(self, profile_id: str) -> list[dict[str, Any]]:
        """Current cookies of a running profile, in the panel's stored shape.

        Two read channels, same result. Debug-mode launches (and the
        Docker/VNC/headless paths) hand the Manager a Playwright context —
        the fast path, the same channel that writes cookies at launch via
        ``add_cookies``. Manual native launches are plain processes with no
        CDP on purpose, so the pull goes through the profile's local
        extension instead: the Manager leaves a pending request and the
        extension posts its ``chrome.cookies`` back (see ``cookie_pull``).
        A stopped profile's on-disk store is OS-crypt encrypted and is not
        read either way. Cookie values are never logged, only counts.
        """
        running = self.running.get(profile_id)
        if running is None:
            raise CookiePullError(
                "浏览器没有在运行：请先启动这个浏览器，再导回它的 Cookie"
            )
        if running.context is not None:
            try:
                raw_cookies = await running.context.cookies()
            except Exception as exc:
                raise CookiePullError(f"从浏览器读取 Cookie 失败：{exc}") from exc
            cookies = live_cookies_to_profile(raw_cookies)
            logger.info("Pulled %d cookies from running profile %s", len(cookies), profile_id)
            return cookies
        if running.browser_engine == "system_chrome":
            # Branded Chrome ignores --load-extension, so the pull-back
            # extension never loads there and a pull would only time out.
            raise CookiePullError(
                "系统 Chrome 的日常启动加载不了 Manager 的扩展，读不到 Cookie："
                "请用调试模式打开这个画像，再导回 Cookie"
            )
        if not self.cookie_pulls.has_token(profile_id):
            raise CookiePullError(
                "这个浏览器启动时没有带上导回通道：请先关闭它，重新启动一次，再导回 Cookie"
            )
        try:
            raw_cookies = await self.cookie_pulls.request_cookies(
                profile_id, timeout=PULL_TIMEOUT_SECONDS
            )
        except CookiePullTimeout as exc:
            raise CookiePullError(
                "浏览器没有响应导回请求：请确认该浏览器已打开，稍等几秒后重试"
            ) from exc
        except CookiePullUnavailable as exc:
            raise CookiePullError(f"导回没有完成：{exc}") from exc
        cookies = extension_cookies_to_profile(raw_cookies)
        logger.info(
            "Pulled %d cookies from manual profile %s via its extension",
            len(cookies),
            profile_id,
        )
        return cookies

    async def fingerprint_report(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Run a local consistency probe in an already running profile."""
        profile_id = profile["id"]
        running = self.running.get(profile_id)
        if not running:
            raise RuntimeError(f"Profile {profile_id} is not running")
        if running.context is None:
            if running.fingerprint_report is not None:
                return running.fingerprint_report
            raise RuntimeError("起始页尚未完成自动自检，请先打开该浏览器的起始页后重试")

        raw = await run_fingerprint_probe(running.context)
        return self.record_fingerprint_report(profile, raw, collection="active")

    def record_fingerprint_report(
        self,
        profile: dict[str, Any],
        raw: dict[str, Any],
        *,
        collection: str = "passive",
    ) -> dict[str, Any]:
        """Analyze and cache a report collected by the profile itself or Manager."""
        profile_id = profile["id"]
        running = self.running.get(profile_id)
        if not running:
            raise RuntimeError(f"Profile {profile_id} is not running")

        effective_profile = ios_persona.with_defaults(profile) if ios_persona.is_ios(profile) else profile
        expected_locale = running.effective_locale or effective_profile.get("locale")
        expected_timezone = running.effective_timezone or effective_profile.get("timezone")
        seed_derived_macos = (
            running.browser_engine == "cloakbrowser"
            and self.runtime.host_os == "macos"
            and effective_profile.get("platform") == "macos"
        )
        native_or_seed_derived = running.browser_engine == "system_chrome" or seed_derived_macos
        launched_width, launched_height = running.screen or (
            effective_profile.get("screen_width"),
            effective_profile.get("screen_height"),
        )
        expected_screen_width = None if running.browser_engine == "system_chrome" else launched_width
        expected_screen_height = None if running.browser_engine == "system_chrome" else launched_height
        expected_hardware_concurrency = (
            None if native_or_seed_derived else effective_profile.get("hardware_concurrency")
        )
        expected_device_memory = (
            None if native_or_seed_derived else effective_profile.get("device_memory")
        )
        analysis = analyze_fingerprint(
            raw,
            expected_locale=expected_locale,
            expected_timezone=expected_timezone,
            expected_platform=effective_profile.get("platform"),
            expected_screen_width=expected_screen_width,
            expected_screen_height=expected_screen_height,
            expected_hardware_concurrency=expected_hardware_concurrency,
            expected_device_memory=expected_device_memory,
            expected_gpu_vendor=None if native_or_seed_derived else effective_profile.get("gpu_vendor"),
            expected_gpu_renderer=None if native_or_seed_derived else effective_profile.get("gpu_renderer"),
            expected_user_agent=effective_profile.get("user_agent"),
            proxy_configured=bool(effective_profile.get("proxy")),
            expected_proxy_ip=(running.proxy_geo or {}).get("ip") if isinstance(running.proxy_geo, dict) else None,
        )
        main_values = raw.get("main") if isinstance(raw.get("main"), dict) else {}
        network_values = main_values.get("network") if isinstance(main_values.get("network"), dict) else {}
        external_probe = network_values.get("externalProbe") if isinstance(network_values.get("externalProbe"), dict) else None
        probe_transport = external_probe.get("transport") if external_probe and isinstance(external_probe.get("transport"), dict) else {}
        tls_externally_verified = bool(
            external_probe
            and not external_probe.get("error")
            and probe_transport.get("tls_version")
        )
        report = {
            "profile_id": profile_id,
            "expected": {
                "browser_engine": running.browser_engine,
                "launch_mode": running.launch_mode,
                "external_cdp": running.cdp_port is not None,
                "locale": expected_locale,
                "timezone": expected_timezone,
                "platform": profile.get("platform"),
                "screen_width": expected_screen_width,
                "screen_height": expected_screen_height,
                "hardware_concurrency": expected_hardware_concurrency,
                "device_memory": expected_device_memory,
                "gpu_vendor": None if native_or_seed_derived else profile.get("gpu_vendor"),
                "gpu_renderer": None if native_or_seed_derived else profile.get("gpu_renderer"),
                "hardware_profile_source": "seed" if seed_derived_macos else "configured",
            },
            "proxy_geo": running.proxy_geo,
            "network": {
                "proxy_configured": bool(profile.get("proxy")),
                "dns_policy": "proxy_host_resolver" if profile.get("proxy") else "direct",
                "webrtc_policy": "disable_non_proxied_udp",
                "tls_transport": "browser_native",
                "tls_externally_verified": tls_externally_verified,
                "dns_externally_verified": False,
                "external_probe_configured": bool(
                    os.environ.get("CLOAKBROWSER_NETWORK_PROBE_URL")
                    or DEFAULT_NETWORK_PROBE_URL
                ),
            },
            "collection": collection,
            "analysis": analysis,
            "raw": raw,
        }
        running.fingerprint_report = report
        if seed_derived_macos:
            # Remember which Apple device the kernel built from this seed, so
            # the panel can show it instead of the ignored device template.
            device = seed_device.from_report(raw)
            if device:
                try:
                    from . import database as db

                    seed_kv = running.kernel_version or self._resolve_profile_kernel(profile)[2]
                    seed_device.save(
                        db.set_setting,
                        seed_kv,
                        profile.get("fingerprint_seed"),
                        device,
                        host_arch=detect_host_arch(),
                    )
                except Exception as exc:
                    logger.debug("Could not store the seed device for %s: %s", profile_id, exc)
        return report

    async def cleanup_all(self):
        """Stop all running profiles. Called on shutdown."""
        async with self._lock:
            profile_ids = list(self.running.keys())

        for pid in profile_ids:
            await self.stop(pid)

        if self.runtime.viewer_mode == "vnc":
            await self.vnc.cleanup_all()

    async def cleanup_stale(self):
        """Kill orphan display processes in the Docker runtime only."""
        if self.runtime.viewer_mode == "vnc":
            await self.vnc.cleanup_stale()

    async def auto_launch_all(self):
        """Launch all profiles with auto_launch=True. Called on startup."""
        from . import database as db

        profiles = db.list_profiles()
        auto_profiles = [p for p in profiles if p.get("auto_launch")]
        if not auto_profiles:
            logger.info("No profiles configured for auto-launch")
            return

        logger.info("Auto-launching %d profile(s)...", len(auto_profiles))
        for profile in auto_profiles:
            try:
                await asyncio.wait_for(self.launch(profile), timeout=60)
                logger.info("Auto-launched profile %s (%s)", profile["name"], profile["id"])
            except Exception as exc:
                logger.error(
                    "Auto-launch failed for profile %s (%s): %s",
                    profile["name"], profile["id"], exc,
                )
        logger.info("Auto-launch complete: %d running", len(self.running))

    def _reserve_cdp_port(self) -> int:
        """Reserve an OS-selected loopback port for one managed browser."""
        for _ in range(20):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            if port not in self._cdp_ports:
                self._cdp_ports.add(port)
                return port
        raise RuntimeError("Unable to reserve a unique CDP port")

    def _release_cdp_port(self, port: int) -> None:
        self._cdp_ports.discard(port)

    @staticmethod
    async def _fetch_cdp_version(port: int) -> dict[str, Any]:
        def fetch() -> dict[str, Any]:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version",
                timeout=1,
            ) as response:
                payload = json.load(response)
            if not isinstance(payload, dict):
                raise RuntimeError("CDP version response is not an object")
            return payload

        return await asyncio.to_thread(fetch)

    async def _wait_for_cdp(
        self,
        port: int,
        timeout: float = CDP_READY_TIMEOUT,
    ) -> None:
        """Wait for and verify Chromium's debugger endpoint on the reserved port."""
        deadline = asyncio.get_running_loop().time() + timeout
        last_error: Exception | None = None
        while asyncio.get_running_loop().time() < deadline:
            try:
                version = await self._fetch_cdp_version(port)
                websocket_url = str(version.get("webSocketDebuggerUrl") or "")
                if f":{port}/" not in websocket_url:
                    raise RuntimeError(
                        f"CDP endpoint returned an unexpected debugger URL: {websocket_url!r}"
                    )
                return
            except Exception as exc:
                last_error = exc
                await asyncio.sleep(0.1)
        raise TimeoutError(f"CDP endpoint on 127.0.0.1:{port} was not ready") from last_error

    def _build_fingerprint_args(self, profile: dict[str, Any]) -> list[str]:
        """Build extra Chromium args from profile fingerprint settings."""
        return apply_noise_preference(
            [*self._build_persona_args(profile), *build_fingerprint_option_args(profile)],
            profile,
        )

    def _build_persona_args(self, profile: dict[str, Any]) -> list[str]:
        """Seed, platform and device-hardware switches for the persona."""
        if ios_persona.is_ios(profile):
            return ios_persona.persona_args(profile)
        args: list[str] = []
        if self.runtime.viewer_mode == "vnc":
            args.append("--use-angle=swiftshader")

        seed = profile.get("fingerprint_seed")
        if seed is not None:
            args.append(f"--fingerprint={seed}")

        p = profile.get("platform")
        if p:
            args.append(f"--fingerprint-platform={p}")

        if (
            p == "macos"
            and self.runtime.host_os == "macos"
            and self.runtime.runtime_mode == "native"
        ):
            # Let the binary derive one complete Apple Silicon identity from
            # the fixed seed. Screen geometry is kept explicit because it must
            # also match the headed window that Chromium restores on macOS.
            args.append("--fingerprint-noise=false")
            sw = profile.get("screen_width")
            sh = profile.get("screen_height")
            if sw:
                args.append(f"--fingerprint-screen-width={sw}")
            if sh:
                args.append(f"--fingerprint-screen-height={sh}")
            return args

        vendor = profile.get("gpu_vendor")
        if vendor:
            args.append(f"--fingerprint-gpu-vendor={vendor}")

        renderer = profile.get("gpu_renderer")
        if renderer:
            args.append(f"--fingerprint-gpu-renderer={renderer}")

        hw = profile.get("hardware_concurrency")
        if hw is not None:
            args.append(f"--fingerprint-hardware-concurrency={hw}")

        memory = profile.get("device_memory")
        if memory is not None:
            args.append(f"--fingerprint-device-memory={memory}")

        sw = profile.get("screen_width")
        sh = profile.get("screen_height")
        if sw:
            args.append(f"--fingerprint-screen-width={sw}")
        if sh:
            args.append(f"--fingerprint-screen-height={sh}")

        return args
