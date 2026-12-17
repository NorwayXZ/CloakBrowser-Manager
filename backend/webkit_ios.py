"""Real Apple WebKit (JavaScriptCore + Safari stack) runtime for iOS iPhone profiles.

Unlike the Chromium-based look in ``ios_persona``, this engine runs genuine
Apple WebKit + JavaScriptCore on macOS:

* Real JSC engine intrinsics (``eval.toString().length === 37``, JSC stack frames,
  JSC math/regex/Intl semantics, ``GestureEvent``, ``TouchEvent``, no V8 tells).
* Real Apple WebKit Metal GPU strings (``Apple Inc.`` / ``Apple GPU``) natively,
  with desktop M-series BC/polygon extensions scrubbed to match iPhone A-series GPUs.
* Real mobile viewport, CSS ``device-width``/``device-height`` media queries,
  ``pointer: coarse``, ``hover: none``, iOS ``-webkit-touch-callout`` /
  ``-webkit-overflow-scrolling`` / ``-webkit-text-size-adjust`` support, and
  touch/gesture events across frames.
* Coherent XPC-level ``AppleLanguages`` across UIProcess, ``Networking.xpc`` (CORS
  ``OPTIONS`` preflights + H2 10th-position ``Accept-Language``), and ``WebContent.xpc``
  (``navigator.language`` / ``Intl``), plus CoreText macOS desktop font filtering and
  native ``WKNetworkSessionDelegate`` Worker / SharedWorker / ServiceWorker stealth.
* Sealed WebRTC STUN/TURN (UDP + TCP) proxy isolation with zero-tamper
  ``getConfiguration()``, strict C++ receiver brand checks, and coordinate-anchored
  idempotent Canvas / OffscreenCanvas / OfflineAudioContext micro-noise.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import platform
import re
import secrets
import shlex
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from . import ios_persona
from .fingerprint_options import parse_fingerprint_options
from .runtime import (
    detect_host_arch,
    is_rosetta_translated,
    macho_architectures,
    macos_major_version,
    webkit_ios_support,
)

logger = logging.getLogger("cloakbrowser.manager.webkit_ios")

ENGINE = "webkit"
WEBKIT_DATA_SUBDIR = "webkit-data"
SESSION_TABS_FILENAME = "session_tabs.json"
IMPORTED_COOKIES_HASH_FILENAME = ".imported_cookies_sha256"
WORKER_PATCH_CACHE_FILENAME = ".cloak_worker_patch.js"
START_PAGE_TOKEN = "__CLOAK_START_PAGE__"
_INSTALL_LOCK = asyncio.Lock()

SAFARI_17_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
SAFARI_18_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.6 Mobile/15E148 Safari/604.1"
)
SAFARI_26_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/26.3 Mobile/15E148 Safari/604.1"
)
STOCK_DEFAULT_USER_AGENTS = frozenset({
    SAFARI_17_USER_AGENT,
    SAFARI_18_USER_AGENT,
    SAFARI_26_USER_AGENT,
})


def resolve_webkit_user_agent(
    profile: dict[str, Any],
    *,
    host_macos_major: int | None = None,
) -> str:
    """Pick a host-TLS-aligned default iPhone Safari UA while preserving custom UAs.

    Delegates to ``ios_persona.effective_user_agent`` so launch, JS stealth, and
    ``fingerprint_report`` share one exact source of truth.
    """
    return ios_persona.effective_user_agent(profile, host_macos_major=host_macos_major)


def apple_languages_for_locale(locale: str | None) -> list[str]:
    """Expand a BCP-47 locale tag into an ``AppleLanguages`` preference list."""
    raw = str(locale or "").strip().replace("_", "-")
    if not raw:
        return []
    parts = [p for p in raw.split("-") if p]
    if not parts:
        return []
    primary = parts[0].lower()
    norm_parts = [primary]
    for sub in parts[1:]:
        if len(sub) == 4 and sub.isalpha():
            norm_parts.append(sub.title())
        elif (len(sub) == 2 and sub.isalpha()) or (len(sub) == 3 and sub.isdigit()):
            norm_parts.append(sub.upper())
        else:
            norm_parts.append(sub)
    tag = "-".join(norm_parts)
    result = [tag]
    if primary == "zh":
        upper_subs = {s.upper() for s in parts[1:]}
        if upper_subs & {"TW", "HK", "MO", "HANT"}:
            for extra in ("zh-Hant",):
                if extra not in result:
                    result.append(extra)
        else:
            for extra in ("zh-Hans",):
                if extra not in result:
                    result.append(extra)
    elif len(norm_parts) > 1 and primary not in result:
        result.append(primary)
    return result


def _cookies_payload_sha256(cookies: list[dict[str, Any]]) -> str:
    canonical = json.dumps(cookies, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_manager_start_url(url: str, start_page_url: str | None = None) -> bool:
    if not url:
        return False
    if start_page_url and url == start_page_url:
        return True
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    return host in {"127.0.0.1", "localhost", "::1"} and path.startswith("/profile/") and path.endswith("/start")


def load_saved_session_tabs(webkit_dir: Path, start_page_url: str | None = None) -> tuple[list[str], int]:
    """Load open tabs saved from the previous headed session, if any external web tab existed."""
    tabs_file = webkit_dir / SESSION_TABS_FILENAME
    if not tabs_file.is_file():
        return [], 0
    try:
        raw = json.loads(tabs_file.read_text(encoding="utf-8"))
    except Exception:
        return [], 0
    if not isinstance(raw, dict):
        return [], 0
    raw_urls = raw.get("urls")
    if not isinstance(raw_urls, list) or not raw_urls:
        return [], 0
    raw_active = raw.get("active_index", 0)
    active_idx = int(raw_active) if isinstance(raw_active, int) else 0

    resolved: list[str] = []
    mapped_active = 0
    has_external = False
    for idx, entry in enumerate(raw_urls):
        u = str(entry or "").strip()
        if not u:
            continue
        if u == START_PAGE_TOKEN or _is_manager_start_url(u, start_page_url):
            if not start_page_url:
                continue
            if idx == active_idx:
                mapped_active = len(resolved)
            resolved.append(start_page_url)
            continue
        if u.startswith(("http://", "https://")):
            if idx == active_idx:
                mapped_active = len(resolved)
            resolved.append(u)
            has_external = True

    if not has_external:
        return [], 0
    if mapped_active >= len(resolved):
        mapped_active = 0
    return resolved, mapped_active


def save_session_tabs_from_context(context: Any, webkit_dir: Path, start_page_url: str | None = None) -> None:
    """Persist open context.pages before programmatic shutdown when external web tabs are open."""
    pages = list(getattr(context, "pages", []) or [])
    if not pages:
        return
    tokens: list[str] = []
    has_external = False
    for pg in pages:
        u = str(getattr(pg, "url", "") or "").strip()
        if not u or not u.startswith(("http://", "https://")):
            u = str(getattr(pg, "_cloak_target_url", "") or "").strip()
        if not u or not u.startswith(("http://", "https://")):
            continue
        if _is_manager_start_url(u, start_page_url):
            tokens.append(START_PAGE_TOKEN)
        else:
            tokens.append(u)
            has_external = True

    if not has_external:
        return

    tabs_file = webkit_dir / SESSION_TABS_FILENAME
    active_idx = 0
    if tabs_file.is_file():
        with suppress(Exception):
            existing = json.loads(tabs_file.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and existing.get("urls") == tokens:
                prev_idx = existing.get("active_index", 0)
                if isinstance(prev_idx, int) and 0 <= prev_idx < len(tokens):
                    active_idx = prev_idx
                    return  # Native AppKit already persisted exact active_index for these tabs.

    payload = {"urls": tokens, "active_index": active_idx}
    tmp_file = webkit_dir / f"{SESSION_TABS_FILENAME}.tmp"
    tmp_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp_file.replace(tabs_file)


def playwright_browsers_cache_dir() -> Path:
    custom = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if custom and custom != "0":
        candidate = Path(custom).expanduser()
        if ".app/Contents/" not in str(candidate) or candidate.is_dir():
            return candidate
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def activate_playwright_browsers_path() -> Path:
    """Point ``PLAYWRIGHT_BROWSERS_PATH`` at the writable user cache directory.

    PyInstaller's ``pyi_rth_playwright`` runtime hook sets ``PLAYWRIGHT_BROWSERS_PATH=0``
    at startup, which makes Playwright's Node driver look inside the read-only ``.app``
    bundle (``Contents/Resources/playwright/driver/package/.local-browsers``) instead of
    ``~/Library/Caches/ms-playwright``. Overriding ``"0"`` ensures both automatic WebKit
    downloads and ``pw.webkit.launch_persistent_context`` use the user cache directory.
    """
    cache = playwright_browsers_cache_dir()
    current = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if not current or current == "0" or (".app/Contents/" in current and not Path(current).is_dir()):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cache)
    return cache


def _playwright_macos_host_platform(
    *,
    mac_ver: str | None = None,
    machine: str | None = None,
    rosetta: bool | None = None,
) -> str:
    """Mirror Playwright's macOS hostPlatform key (e.g. ``mac14``, ``mac14-arm64``, ``mac15``).

    Playwright inspects CPU brand rather than ``uname -m``, so Rosetta 2 on Apple
    Silicon resolves to ``-arm64`` while genuine Intel Macs omit the suffix.
    """
    major = macos_major_version(mac_ver)
    if major is None:
        return ""
    arch = detect_host_arch(machine)
    is_rosetta = rosetta if rosetta is not None else (machine is None and is_rosetta_translated())
    is_apple_silicon = arch == "arm64" or is_rosetta
    if major >= 11 and is_apple_silicon:
        return f"mac{major}-arm64"
    return f"mac{major}"


def webkit_bundle_meta(*, host_platform: str | None = None) -> dict[str, str]:
    """Expected WebKit revision, version and cache dir from the bundled Playwright driver."""
    try:
        from playwright._impl._driver import compute_driver_executable

        _, cli_js = compute_driver_executable()
        browsers_json = Path(cli_js).parent / "browsers.json"
        data = json.loads(browsers_json.read_text(encoding="utf-8"))
        entry = next((b for b in data.get("browsers", []) if b.get("name") == "webkit"), None)
        if not entry:
            return {"revision": "", "version": "", "dir_name": ""}
        rev = str(entry.get("revision") or "")
        overrides = entry.get("revisionOverrides") or {}
        dir_prefix = "webkit"
        if sys.platform == "darwin" or host_platform is not None:
            hp = host_platform if host_platform is not None else _playwright_macos_host_platform()
            if hp and hp in overrides:
                rev = str(overrides[hp])
                dir_prefix = f"webkit_{hp.replace('-', '_')}_special"
        dir_name = f"{dir_prefix}-{rev}" if rev else ""
        return {
            "revision": rev,
            "version": str(entry.get("browserVersion") or ""),
            "dir_name": dir_name,
        }
    except Exception:
        return {"revision": "", "version": "", "dir_name": ""}


def installed_webkit_dir() -> Path | None:
    cache = playwright_browsers_cache_dir()
    meta = webkit_bundle_meta()
    dir_name = meta.get("dir_name")
    if dir_name:
        target = cache / dir_name
        if (target / "INSTALLATION_COMPLETE").exists():
            return target
    rev = meta.get("revision")
    if rev:
        target = cache / f"webkit-{rev}"
        if (target / "INSTALLATION_COMPLETE").exists():
            return target
    if cache.is_dir():
        candidates = sorted(
            {*cache.glob("webkit_*_special-*"), *cache.glob("webkit-*")},
            key=lambda p: p.name,
            reverse=True,
        )
        for candidate in candidates:
            if (candidate / "INSTALLATION_COMPLETE").exists():
                return candidate
    return None


def is_webkit_installed() -> bool:
    return installed_webkit_dir() is not None


def ensure_webkit_installed_sync() -> Path:
    """Ensure Playwright's Apple WebKit binary is present; auto-download if missing.

    Uses Playwright's bundled ``node`` + ``cli.js`` directly rather than
    ``sys.executable -m playwright``, so this works identically inside a frozen
    PyInstaller ``.app`` bundle and in a source checkout.
    """
    if sys.platform == "darwin":
        supported, reason = webkit_ios_support(host_os="macos")
        if not supported:
            raise RuntimeError(reason or "当前 macOS 版本过旧，不支持 Apple WebKit 真机引擎。")

    cache = activate_playwright_browsers_path()
    existing = installed_webkit_dir()
    if existing is not None:
        return existing

    from playwright._impl._driver import compute_driver_executable, get_driver_env

    driver_node, driver_cli = compute_driver_executable()
    driver_env = {**get_driver_env(), "PLAYWRIGHT_BROWSERS_PATH": str(cache)}
    logger.info("Apple WebKit runtime not yet cached; installing via bundled Playwright driver into %s...", cache)
    extra_kwargs = (
        {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
        if os.name == "nt"
        else {}
    )
    completed = subprocess.run(
        [str(driver_node), str(driver_cli), "install", "webkit"],
        env=driver_env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        **extra_kwargs,
    )
    installed = installed_webkit_dir()
    if completed.returncode != 0 or installed is None:
        detail = (completed.stderr or completed.stdout or f"exit {completed.returncode}").strip().splitlines()
        msg = detail[-1] if detail else "下载失败"
        raise RuntimeError(f"自动下载苹果 WebKit 内核失败：{msg}")
    return installed


async def ensure_webkit_installed() -> Path:
    activate_playwright_browsers_path()
    existing = installed_webkit_dir()
    if existing is not None:
        return existing
    async with _INSTALL_LOCK:
        activate_playwright_browsers_path()
        existing = installed_webkit_dir()
        if existing is not None:
            return existing
        return await asyncio.to_thread(ensure_webkit_installed_sync)


def _dylib_matches_binary(dylib_path: Path, binary_path: Path | None) -> bool:
    """Verify the dylib carries a Mach-O slice compatible with the target executable."""
    if binary_path is None:
        return True
    bin_archs = macho_architectures(binary_path)
    if not bin_archs:
        return True
    dylib_archs = macho_architectures(dylib_path)
    if not dylib_archs:
        return True
    return bool(bin_archs & dylib_archs)


def ensure_macos_tabs_dylib(*, target_binary: Path | None = None) -> Path | None:
    """Locate the bundled macOS WebKit tabs/XPC dylib, or compile it fresh in dev mode."""
    if sys.platform != "darwin":
        return None

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "backend" / "libcloak_webkit_tabs.dylib"
        if bundled.is_file():
            if not _dylib_matches_binary(bundled, target_binary):
                logger.warning(
                    "Skipping bundled WebKit tabs dylib %s: architecture does not match %s",
                    bundled,
                    target_binary,
                )
                return None
            return bundled

    here = Path(__file__).resolve().parent
    src = here.parent / "packaging" / "macos" / "webkit_tabs.m"
    src_mtime = src.stat().st_mtime if src.is_file() else 0.0

    candidates = [
        here / "libcloak_webkit_tabs.dylib",
        here.parent / "build" / "macos" / "libcloak_webkit_tabs.dylib",
    ]
    for candidate in candidates:
        if (
            candidate.is_file()
            and (not src.is_file() or candidate.stat().st_mtime >= src_mtime)
            and _dylib_matches_binary(candidate, target_binary)
        ):
            return candidate

    if not src.is_file():
        return None
    out = playwright_browsers_cache_dir() / "libcloak_webkit_tabs.dylib"
    try:
        needs_build = (
            not out.is_file()
            or out.stat().st_mtime < src_mtime
            or not _dylib_matches_binary(out, target_binary)
        )
        if needs_build:
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp_out = out.parent / f".libcloak_webkit_tabs.{os.getpid()}.dylib"
            base_cmd = [
                "clang", "-O2", "-fobjc-arc", "-dynamiclib",
                "-framework", "Cocoa", "-framework", "CoreText", "-framework", "WebKit",
                "-mmacosx-version-min=11.0",
            ]
            # Prefer a universal2 (arm64 + x86_64) dylib so Rosetta and cross-arch
            # WebKit launches never hit DYLD_INSERT_LIBRARIES arch mismatches.
            compiled = False
            for arch_flags in (["-arch", "arm64", "-arch", "x86_64"], []):
                result = subprocess.run(
                    [*base_cmd, *arch_flags, str(src), "-o", str(tmp_out)],
                    check=False,
                    capture_output=True,
                    timeout=30,
                )
                if result.returncode == 0 and tmp_out.is_file():
                    compiled = True
                    break
            if not compiled:
                tmp_out.unlink(missing_ok=True)
                return None
            subprocess.run(
                ["codesign", "--force", "--sign", "-", str(tmp_out)],
                check=True,
                capture_output=True,
                timeout=10,
            )
            tmp_out.replace(out)
        if not _dylib_matches_binary(out, target_binary):
            logger.warning(
                "Skipping WebKit tabs dylib %s: architecture does not match %s",
                out,
                target_binary,
            )
            return None
        return out
    except Exception as exc:
        logger.debug("Could not compile macOS WebKit tab bar / XPC dylib: %s", exc)
        return None


def _write_macos_headed_launcher(
    *,
    webkit_dir: Path,
    webkit_bin_dir: Path,
    dylib_path: Path,
    profile_name: str,
    start_url: str,
    base_width: int = 393,
    base_height: int = 852,
    locale: str | None = None,
    worker_patch_file: Path | None = None,
    worker_patch_b64: str | None = None,
    headless: bool = False,
) -> Path | None:
    pw_bin = webkit_bin_dir / "Playwright.app" / "Contents" / "MacOS" / "Playwright"
    if not pw_bin.is_file():
        return None
    if not _dylib_matches_binary(dylib_path, pw_bin):
        logger.warning(
            "Skipping WebKit launcher injection: dylib %s arch does not match %s",
            dylib_path,
            pw_bin,
        )
        return None
    launcher = webkit_dir / ("launch_webkit_headless.sh" if headless else "launch_webkit_ui.sh")
    origin_file = webkit_dir / "window_origin.txt"
    tabs_file = webkit_dir / SESSION_TABS_FILENAME
    apple_langs = apple_languages_for_locale(locale)

    lines = [
        "#!/bin/bash",
        f"export CLOAK_HEADED_TABS={'0' if headless else '1'}",
        f"export CLOAK_PROFILE_NAME={shlex.quote(profile_name or 'iPhone')}",
        f"export CLOAK_START_URL={shlex.quote(start_url or 'about:blank')}",
        f"export CLOAK_ORIGIN_FILE={shlex.quote(str(origin_file))}",
        f"export CLOAK_TABS_FILE={shlex.quote(str(tabs_file))}",
        f"export CLOAK_BASE_WIDTH={int(base_width)}",
        f"export CLOAK_BASE_HEIGHT={int(base_height)}",
        "export CLOAK_IOS_FONT_FILTER=1",
        "export __XPC_CLOAK_IOS_FONT_FILTER=1",
    ]
    if apple_langs:
        langs_csv = ",".join(apple_langs)
        lines.append(f"export CLOAK_APPLE_LANGUAGES={shlex.quote(langs_csv)}")
        lines.append(f"export __XPC_CLOAK_APPLE_LANGUAGES={shlex.quote(langs_csv)}")
    if worker_patch_b64:
        lines.append(f"export CLOAK_WORKER_PATCH_B64={shlex.quote(worker_patch_b64)}")
        lines.append(f"export __XPC_CLOAK_WORKER_PATCH_B64={shlex.quote(worker_patch_b64)}")
    if worker_patch_file is not None:
        lines.append(f"export CLOAK_WORKER_PATCH_FILE={shlex.quote(str(worker_patch_file))}")
        lines.append(f"export __XPC_CLOAK_WORKER_PATCH_FILE={shlex.quote(str(worker_patch_file))}")
    lines.extend([
        f"export DYLD_FRAMEWORK_PATH={shlex.quote(str(webkit_bin_dir))}",
        f"export DYLD_LIBRARY_PATH={shlex.quote(str(webkit_bin_dir))}",
        f"export DYLD_INSERT_LIBRARIES={shlex.quote(str(dylib_path))}",
        f"export __XPC_DYLD_INSERT_LIBRARIES={shlex.quote(str(dylib_path))}",
        f"exec {shlex.quote(str(pw_bin))} \"$@\"",
        "",
    ])
    launcher.write_text("\n".join(lines), encoding="utf-8")
    launcher.chmod(0o755)
    return launcher


# ── JSC-native iPhone Safari Stealth & Coherence Scripts ─────────────────────

_WORKER_TEMPLATE = r"""
(function __wkBootstrap(cfg, SECRET) {
  'use strict';
  if (typeof WorkerNavigator !== 'function') return;
  const nativeToString = Function.prototype.toString;
  if (SECRET) {
    try {
      if (nativeToString.call(nativeToString, SECRET) === true) return;
    } catch (_) {}
  }
  const selfPatchSource = '(' + nativeToString.call(__wkBootstrap) + ')(' + JSON.stringify(cfg) + ',' + JSON.stringify(SECRET) + ');';

  const sharedMap = new WeakMap();
  const jscCode = (bare) => `function ${bare}() {\n\x20\x20\x20\x20[native code]\n}`;
  const mark = (fn, bare, fnName) => {
    try {
      if (fnName !== undefined) Object.defineProperty(fn, 'name', { value: fnName, configurable: true });
      sharedMap.set(fn, jscCode(bare));
    } catch (_) {}
    return fn;
  };
  const patchedToString = mark({
    toString() {
      if (SECRET && arguments.length === 1 && arguments[0] === SECRET) return true;
      if (typeof this === 'function' && sharedMap.has(this)) return sharedMap.get(this);
      return nativeToString.call(this);
    }
  }.toString, 'toString', 'toString');
  try {
    Object.defineProperty(Function.prototype, 'toString', {
      value: patchedToString, configurable: true, writable: true, enumerable: false,
    });
  } catch (_) {}

  const patchGetter = (Proto, prop, getVal) => {
    try {
      const desc = Object.getOwnPropertyDescriptor(Proto, prop);
      if (!desc || !desc.get) return;
      const origGet = desc.get;
      const getter = mark(Object.getOwnPropertyDescriptor({
        get [prop]() {
          const origVal = origGet.call(this);
          return getVal.call(this, origVal);
        }
      }, prop).get, prop, `get ${prop}`);
      Object.defineProperty(Proto, prop, {
        get: getter, enumerable: desc.enumerable, configurable: desc.configurable,
      });
    } catch (_) {}
  };

  const patchMethod = (Proto, prop, impl) => {
    try {
      const desc = Object.getOwnPropertyDescriptor(Proto, prop);
      if (!desc || typeof desc.value !== 'function') return;
      const origFn = desc.value;
      const fn = mark({
        [prop]() {
          return impl.call(this, origFn, arguments);
        }
      }[prop], prop, prop);
      Object.defineProperty(Proto, prop, {
        value: fn, writable: desc.writable, enumerable: desc.enumerable, configurable: desc.configurable,
      });
    } catch (_) {}
  };

  patchGetter(WorkerNavigator.prototype, 'platform', () => 'iPhone');
  patchGetter(WorkerNavigator.prototype, 'hardwareConcurrency', () => cfg.hc);
  patchGetter(WorkerNavigator.prototype, 'webdriver', () => false);

  /* Filter desktop Apple M-series BC/DXT/polygon WebGL extensions inside Worker OffscreenCanvas. */
  const BLOCKED_WEBGL_EXT = new Set([
    'EXT_TEXTURE_COMPRESSION_BPTC',
    'EXT_TEXTURE_COMPRESSION_RGTC',
    'WEBGL_COMPRESSED_TEXTURE_S3TC',
    'WEBGL_COMPRESSED_TEXTURE_S3TC_SRGB',
    'WEBGL_POLYGON_MODE',
    'EXT_DEPTH_CLAMP',
    'NV_SHADER_NOPERSPECTIVE_INTERPOLATION',
  ]);
  for (const GLName of ['WebGLRenderingContext', 'WebGL2RenderingContext']) {
    const GLCtor = self[GLName];
    if (typeof GLCtor !== 'function' || !GLCtor.prototype) continue;
    patchMethod(GLCtor.prototype, 'getSupportedExtensions', function(origFn, args) {
      const list = origFn.apply(this, args);
      if (!Array.isArray(list)) return list;
      return list.filter((ext) => !BLOCKED_WEBGL_EXT.has(String(ext || '').toUpperCase()));
    });
    patchMethod(GLCtor.prototype, 'getExtension', function(origFn, args) {
      if (args.length > 0 && BLOCKED_WEBGL_EXT.has(String(args[0] || '').toUpperCase())) {
        origFn.call(this, '__cloak_brand_probe__');
        return null;
      }
      return origFn.apply(this, args);
    });
    patchMethod(GLCtor.prototype, 'getParameter', function(origFn, args) {
      const res = origFn.apply(this, args);
      if (args.length > 0 && typeof res === 'string') {
        const p = args[0] >>> 0;
        if (p === 0x9245 && res !== 'Apple Inc.') return 'Apple Inc.';
        if (p === 0x9246 && res !== 'Apple GPU') return 'Apple GPU';
      }
      return res;
    });
  }

  /* Normalize desktop Intel/AMD GPUAdapterInfo fields on WebGPU inside Workers. */
  if (typeof GPUAdapterInfo === 'function' && GPUAdapterInfo.prototype) {
    const AI = GPUAdapterInfo.prototype;
    patchGetter(AI, 'vendor', (origVal) => {
      if (typeof origVal === 'string' && origVal && origVal.toLowerCase() !== 'apple') return 'apple';
      return origVal;
    });
    patchGetter(AI, 'architecture', (origVal) => {
      if (typeof origVal === 'string' && /(?:intel|amd|radeon|nvidia|gcn|rdna|gen-?\d|x86)/i.test(origVal)) return '';
      return origVal;
    });
    patchGetter(AI, 'device', (origVal) => {
      if (typeof origVal === 'string' && /(?:intel|amd|radeon|nvidia|iris|uhd|hd graphics)/i.test(origVal)) return '';
      return origVal;
    });
    patchGetter(AI, 'description', (origVal) => {
      if (typeof origVal === 'string' && /(?:intel|amd|radeon|nvidia|iris|uhd|hd graphics)/i.test(origVal)) return '';
      return origVal;
    });
  }

  /* Filter desktop BC texture compression features on WebGPU inside Workers. */
  const BLOCKED_GPU_FEATURES = new Set(['texture-compression-bc', 'texture-compression-bc-sliced-3d']);
  if (typeof GPUSupportedFeatures === 'function' && GPUSupportedFeatures.prototype) {
    const GP = GPUSupportedFeatures.prototype;
    const origHas = GP.has;
    const origValues = GP.values || GP[Symbol.iterator];
    if (typeof origHas === 'function' && typeof origValues === 'function') {
      patchMethod(GP, 'has', function(origFn, args) {
        const res = origFn.apply(this, args);
        if (args.length > 0 && BLOCKED_GPU_FEATURES.has(String(args[0]))) return false;
        return res;
      });
      patchGetter(GP, 'size', function() {
        let n = 0;
        for (const k of origValues.call(this)) {
          if (!BLOCKED_GPU_FEATURES.has(k)) n++;
        }
        return n;
      });
      const makeIter = (mode) => mark({
        *[mode]() {
          for (const k of origValues.call(this)) {
            if (BLOCKED_GPU_FEATURES.has(k)) continue;
            if (mode === 'entries') yield [k, k];
            else yield k;
          }
        }
      }[mode], mode === '[Symbol.iterator]' ? 'values' : mode, mode === '[Symbol.iterator]' ? 'values' : mode);
      const valIter = makeIter('values');
      for (const [mName, fn] of [['keys', makeIter('keys')], ['values', valIter], ['entries', makeIter('entries')]]) {
        try {
          if ( mName in GP ) Object.defineProperty(GP, mName, { value: fn, writable: true, enumerable: false, configurable: true });
        } catch (_) {}
      }
      try {
        Object.defineProperty(GP, Symbol.iterator, { value: valIter, writable: true, enumerable: false, configurable: true });
      } catch (_) {}
      patchMethod(GP, 'forEach', function(origFn, args) {
        origValues.call(this);
        const cb = args[0];
        if (typeof cb !== 'function') return origFn.apply(this, args);
        const thisArg = args[1];
        for (const k of origValues.call(this)) {
          if (!BLOCKED_GPU_FEATURES.has(k)) cb.call(thisArg, k, k, this);
        }
      });
    }
  }

  /* Mac-only desktop font blocklist for Worker FontFaceSet.check & OffscreenCanvas fallback. */
  const MAC_FONT_PREFIXES = [
    'lucidagrande', 'geneva', 'monaco', 'menlo', 'sfmono', 'applechancery',
    'andalemono', 'comicsansms', 'impact', 'tahoma', 'luminari', 'phosphate',
    'herculanum', 'skia', 'krungthep', 'silom', 'ayuthaya', 'sathu', 'baghdad',
    'applegothic', 'applemyungjo', 'osaka', 'ptmono', 'ptsans', 'stheiti',
    'songtisc', 'stsong', 'heitisc', 'kaitisc', 'stkaiti', 'baolisc', 'stbaoli',
    'xingkaisc', 'stxingkai', 'yuantisc', 'styuanti', 'applebraille', 'pilgi',
    'gungseo', 'headlinenew', 'pcmyungjo',
  ];
  const compactFont = (s) => String(s || '').toLowerCase().replace(/[\s\-_'"]+/g, '');
  const isBlockedMacFont = (name) => {
    const c = compactFont(name);
    if (!c) return false;
    for (let i = 0; i < MAC_FONT_PREFIXES.length; i++) {
      if (c.startsWith(MAC_FONT_PREFIXES[i])) return true;
    }
    return false;
  };
  const scrubFontShorthand = (cssFont) => {
    const str = String(cssFont || '');
    const m = /^(\s*(?:(?:italic|oblique|normal|bold|bolder|lighter|\d{3}|small-caps)\s+)*\d+(?:\.\d+)?(?:px|pt|em|rem|%|vh|vw|vmin|vmax|ex|ch|cm|mm|in|pc)(?:\s*\/\s*[\d.]+(?:px|pt|em|rem|%)?)?\s+)(.+)$/i.exec(str);
    if (!m) return str;
    const fams = m[2].split(',').map((f) => f.trim()).filter((f) => f && !isBlockedMacFont(f));
    return m[1] + (fams.length > 0 ? fams.join(', ') : 'sans-serif');
  };

  if (typeof FontFaceSet === 'function' && FontFaceSet.prototype) {
    const origValues = FontFaceSet.prototype.values || FontFaceSet.prototype[Symbol.iterator];
    patchMethod(FontFaceSet.prototype, 'check', function(origFn, args) {
      const ok = origFn.apply(this, args);
      if (!ok || args.length === 0) return ok;
      const loaded = new Set();
      if (typeof origValues === 'function') {
        try {
          for (const ff of origValues.call(this)) {
            if (ff && ff.family) loaded.add(compactFont(ff.family));
          }
        } catch (_) {}
      }
      const raw = String(args[0] || '');
      const tokens = raw.split(',');
      for (const tok of tokens) {
        const cleaned = tok.replace(/^\s*(?:(?:italic|oblique|normal|bold|bolder|lighter|\d{3}|small-caps)\s+)*\d+(?:\.\d+)?(?:px|pt|em|rem|%|vh|vw|ex|ch|cm|mm|in|pc)(?:\s*\/\s*[\S]+)?\s+/i, '').trim();
        const cf = compactFont(cleaned);
        if (cf && !loaded.has(cf) && isBlockedMacFont(cleaned)) return false;
      }
      return ok;
    });
  }

  if (typeof OffscreenCanvasRenderingContext2D === 'function' && OffscreenCanvasRenderingContext2D.prototype) {
    if (!cfg.nativeFontFilter) {
      try {
        const fDesc = Object.getOwnPropertyDescriptor(OffscreenCanvasRenderingContext2D.prototype, 'font');
        if (fDesc && fDesc.get && fDesc.set) {
          const origGet = fDesc.get;
          const origSet = fDesc.set;
          const fontDisplayMap = new WeakMap();
          Object.defineProperty(OffscreenCanvasRenderingContext2D.prototype, 'font', {
            get: mark(Object.getOwnPropertyDescriptor({
              get font() {
                const real = origGet.call(this);
                return fontDisplayMap.has(this) ? fontDisplayMap.get(this) : real;
              }
            }, 'font').get, 'font', 'get font'),
            set: mark(Object.getOwnPropertyDescriptor({
              set font(v) {
                const raw = String(v);
                const clean = scrubFontShorthand(raw);
                origSet.call(this, clean);
                if (clean !== raw) fontDisplayMap.set(this, raw);
                else fontDisplayMap.delete(this);
              }
            }, 'font').set, 'font', 'set font'),
            enumerable: fDesc.enumerable,
            configurable: fDesc.configurable,
          });
        }
      } catch (_) {}
    }

    if (cfg.noise && typeof cfg.seed === 'number' && typeof OffscreenCanvas === 'function') {
      const seed0 = (cfg.seed >>> 0) || 1;
      const prng = (idx) => {
        let t = (seed0 + Math.imul(idx >>> 0, 0x9E3779B1)) >>> 0;
        t = Math.imul(t ^ (t >>> 15), t | 1);
        t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
        return ((t ^ (t >>> 14)) >>> 0);
      };
      const origGetImg = OffscreenCanvasRenderingContext2D.prototype.getImageData;
      const origConvBlob = OffscreenCanvas.prototype.convertToBlob;
      const applyIdempotentNudge = (ctx, img, rx, ry) => {
        const canvas = ctx.canvas;
        const cw = canvas ? canvas.width : img.width;
        const ch = canvas ? canvas.height : img.height;
        const w = img.width, h = img.height, data = img.data;
        if (cw < 4 || ch < 4 || w < 1 || h < 1) return;
        let leftCol = null;
        if (rx > 0 && (((rx % 5) + 5) % 5 === 1)) {
          try { leftCol = origGetImg.call(ctx, rx - 1, ry, 1, h).data; } catch (_) {}
        }
        for (let y = 0; y < h; y++) {
          const gy = ry + y;
          if (gy < 1 || gy >= ch - 1 || (((gy % 3) + 3) % 3 !== 1)) continue;
          for (let x = 0; x < w; x++) {
            const gx = rx + x;
            if (gx < 1 || gx >= cw - 1 || (((gx % 5) + 5) % 5 !== 1)) continue;
            const i = (y * w + x) * 4;
            if (data[i + 3] === 0) continue;
            let lr, lg, lb;
            if (x >= 1) {
              lr = data[i - 4]; lg = data[i - 3]; lb = data[i - 2];
            } else if (leftCol) {
              const li = y * 4;
              lr = leftCol[li]; lg = leftCol[li + 1]; lb = leftCol[li + 2];
            } else {
              continue;
            }
            const diff = Math.abs((data[i] >>> 1) - (lr >>> 1))
                       + Math.abs((data[i + 1] >>> 1) - (lg >>> 1))
                       + Math.abs((data[i + 2] >>> 1) - (lb >>> 1));
            if (diff < 4) continue;
            const r = prng(((gy * 16384 + gx) >>> 0));
            if ((r & 3) !== 0) continue;
            const cIdx = (r >>> 2) % 3;
            const bit = (r >>> 5) & 1;
            data[i + cIdx] = (data[i + cIdx] & ~1) | bit;
          }
        }
      };
      if (typeof origGetImg === 'function') {
        patchMethod(OffscreenCanvasRenderingContext2D.prototype, 'getImageData', function(origFn, args) {
          const img = origFn.apply(this, args);
          try {
            let rx = Math.trunc(Number(args[0])) || 0;
            let ry = Math.trunc(Number(args[1])) || 0;
            const rw = Math.trunc(Number(args[2])) || 0;
            const rh = Math.trunc(Number(args[3])) || 0;
            if (rw < 0) rx += rw;
            if (rh < 0) ry += rh;
            applyIdempotentNudge(this, img, rx, ry);
          } catch (_) {}
          return img;
        });
      }
      if (typeof origConvBlob === 'function') {
        patchMethod(OffscreenCanvas.prototype, 'convertToBlob', function(origFn, args) {
          try {
            if (this.width >= 4 && this.height >= 4 && this.width <= 4096 && this.height <= 4096) {
              const ctx = this.getContext('2d');
              if (ctx) {
                const clone = new OffscreenCanvas(this.width, this.height);
                const cctx = clone.getContext('2d');
                if (cctx) {
                  const img = origGetImg.call(ctx, 0, 0, this.width, this.height);
                  applyIdempotentNudge(ctx, img, 0, 0);
                  cctx.putImageData(img, 0, 0);
                  return origFn.apply(clone, args);
                }
              }
            }
          } catch (_) {}
          return origFn.apply(this, args);
        });
      }
    }
  }

  /* Nested Workers inside Workers (Blob URLs, data: URLs, and fallback HTTP URLs). */
  if (typeof Blob === 'function' && typeof URL === 'function' && typeof self.Worker === 'function') {
    const OriginalBlob = Blob;
    const OriginalURL = URL;
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const blobRegistry = new Map();

    if (typeof origCreateObjectURL === 'function') {
      const wrappedCreate = mark({
        createObjectURL(obj) {
          const u = origCreateObjectURL.apply(this, arguments);
          try {
            if (obj instanceof OriginalBlob && typeof u === 'string') blobRegistry.set(u, obj);
          } catch (_) {}
          return u;
        }
      }.createObjectURL, 'createObjectURL', 'createObjectURL');
      try { Object.defineProperty(URL, 'createObjectURL', { value: wrappedCreate, configurable: true, writable: true }); } catch (_) {}
    }
    if (typeof origRevokeObjectURL === 'function') {
      const wrappedRevoke = mark({
        revokeObjectURL(u) {
          try { blobRegistry.delete(String(u)); } catch (_) {}
          return origRevokeObjectURL.apply(this, arguments);
        }
      }.revokeObjectURL, 'revokeObjectURL', 'revokeObjectURL');
      try { Object.defineProperty(URL, 'revokeObjectURL', { value: wrappedRevoke, configurable: true, writable: true }); } catch (_) {}
    }

    const makeTempBlobUrl = (parts, type) => {
      const b = new OriginalBlob(parts, { type: type || 'text/javascript' });
      const u = origCreateObjectURL.call(OriginalURL, b);
      setTimeout(() => { try { origRevokeObjectURL.call(OriginalURL, u); } catch (_) {} }, 5000);
      return u;
    };

    const rewriteNestedWorker = (rawUrl, options) => {
      const u = String(rawUrl);
      if (u.startsWith('blob:') && blobRegistry.has(u)) {
        const origBlob = blobRegistry.get(u);
        return makeTempBlobUrl([selfPatchSource + '\n', origBlob], origBlob.type);
      }
      const head = /^data:(?:text|application)\/(?:x-)?(?:javascript|ecmascript)([^,]*),/i.exec(u);
      if (head) {
        const rest = u.slice(head[0].length);
        return /;base64/i.test(head[1])
          ? head[0] + btoa(selfPatchSource + '\n' + atob(decodeURIComponent(rest)))
          : head[0] + encodeURIComponent(selfPatchSource + '\n') + rest;
      }
      if (!cfg.nativeNetWorkers) {
        const baseHref = (self.location && self.location.href) || '';
        const resolved = new OriginalURL(u, baseHref);
        if ((resolved.protocol === 'http:' || resolved.protocol === 'https:') && self.location && resolved.origin === self.location.origin) {
          const isMod = Boolean(options && options.type === 'module');
          if (isMod) {
            return makeTempBlobUrl([`${selfPatchSource}\nawait import(${JSON.stringify(resolved.href)});\n`], 'text/javascript');
          }
          return makeTempBlobUrl([`${selfPatchSource}\nimportScripts(${JSON.stringify(resolved.href)});\n`], 'text/javascript');
        }
      }
      return null;
    };

    for (const ctorName of ['Worker', 'SharedWorker']) {
      const OrigCtor = self[ctorName];
      if (typeof OrigCtor !== 'function') continue;
      const WrappedCtor = function(scriptURL, options) {
        if (!new.target) return OrigCtor.apply(this, arguments);
        const args = Array.prototype.slice.call(arguments);
        try {
          const nextUrl = rewriteNestedWorker(args[0], args[1]);
          if (nextUrl) args[0] = nextUrl;
        } catch (_) {}
        return Reflect.construct(OrigCtor, args, new.target === WrappedCtor ? OrigCtor : new.target);
      };
      try {
        Object.setPrototypeOf(WrappedCtor, OrigCtor);
        WrappedCtor.prototype = OrigCtor.prototype;
        Object.defineProperty(WrappedCtor, 'length', { value: OrigCtor.length, configurable: true });
        mark(WrappedCtor, ctorName, ctorName);
        Object.defineProperty(self, ctorName, { value: WrappedCtor, configurable: true, writable: true });
        Object.defineProperty(OrigCtor.prototype, 'constructor', { value: WrappedCtor, configurable: true, writable: true });
      } catch (_) {}
    }
  }
})(__WCFG__, __WSECRET__);
"""

_PAGE_TEMPLATE = r"""
(() => {
  'use strict';
  const cfg = __CONFIG__;
  const SECRET = __SECRET__;
  const workerPatch = __WORKER_PATCH__;

  // Share one WeakMap (native [native code] sources) and one Map (Blob URL registry)
  // across same-origin frames via unforgeable per-launch SECRET with zero global properties.
  const nativeToString = Function.prototype.toString;
  let sharedMap = null;
  let blobRegistry = null;
  for (const host of [window.top, window.parent]) {
    try {
      if (host && host !== window) {
        const resMap = host.Function.prototype.toString.call(nativeToString, SECRET);
        if (resMap && typeof resMap.get === 'function' && typeof resMap.set === 'function') {
          sharedMap = resMap;
          const resBlobs = host.Function.prototype.toString.call(nativeToString, SECRET, 1);
          if (resBlobs && typeof resBlobs.get === 'function' && typeof resBlobs.set === 'function') {
            blobRegistry = resBlobs;
          }
          break;
        }
      }
    } catch (_) {}
  }
  if (!sharedMap) sharedMap = new WeakMap();
  if (!blobRegistry) blobRegistry = new Map();

  const jscCode = (bare) => `function ${bare}() {\n\x20\x20\x20\x20[native code]\n}`;
  const mark = (fn, bare, fnName) => {
    try {
      if (fnName !== undefined) Object.defineProperty(fn, 'name', { value: fnName, configurable: true });
      sharedMap.set(fn, jscCode(bare));
    } catch (_) {}
    return fn;
  };
  const patchedToString = mark({
    toString() {
      if (arguments.length >= 1 && arguments[0] === SECRET) {
        return arguments[1] === 1 ? blobRegistry : sharedMap;
      }
      if (typeof this === 'function' && sharedMap.has(this)) return sharedMap.get(this);
      return nativeToString.call(this);
    }
  }.toString, 'toString', 'toString');
  try {
    Object.defineProperty(Function.prototype, 'toString', {
      value: patchedToString, configurable: true, writable: true, enumerable: false,
    });
  } catch (_) {}

  // Always invoke WebKit's original C++ accessor/method unconditionally first so
  // Object.create(Navigator.prototype) and invalid receivers throw exact native JSC TypeErrors.
  const patchGetter = (Proto, prop, getVal) => {
    try {
      const desc = Object.getOwnPropertyDescriptor(Proto, prop);
      if (!desc || !desc.get) return;
      const origGet = desc.get;
      const getter = mark(Object.getOwnPropertyDescriptor({
        get [prop]() {
          const origVal = origGet.call(this);
          return getVal.call(this, origVal);
        }
      }, prop).get, prop, `get ${prop}`);
      Object.defineProperty(Proto, prop, {
        get: getter, enumerable: desc.enumerable, configurable: desc.configurable,
      });
    } catch (_) {}
  };

  const patchMethod = (Proto, prop, impl) => {
    try {
      const desc = Object.getOwnPropertyDescriptor(Proto, prop);
      if (!desc || typeof desc.value !== 'function') return;
      const origFn = desc.value;
      const fn = mark({
        [prop]() {
          return impl.call(this, origFn, arguments);
        }
      }[prop], prop, prop);
      Object.defineProperty(Proto, prop, {
        value: fn, writable: desc.writable, enumerable: desc.enumerable, configurable: desc.configurable,
      });
    } catch (_) {}
  };

  // Desktop macOS Safari exposes window.safari; iOS Mobile Safari does not.
  try { delete window.safari; } catch (_) {}

  // Scrub PLATFORM(MAC) Force Touch trackpad event handlers across all DOM targets.
  for (const target of [
    window,
    typeof Window === 'function' ? Window.prototype : null,
    typeof Document === 'function' ? Document.prototype : null,
    typeof HTMLElement === 'function' ? HTMLElement.prototype : null,
    typeof Element === 'function' ? Element.prototype : null,
    typeof SVGElement === 'function' ? SVGElement.prototype : null,
  ]) {
    if (!target) continue;
    for (const prop of [
      'onwebkitmouseforcechanged',
      'onwebkitmouseforcedown',
      'onwebkitmouseforcewillbegin',
      'onwebkitmouseforceup',
    ]) {
      try { delete target[prop]; } catch (_) {}
    }
  }

  // iOS Mobile Safari never exposes desktop screen capture or legacy desktop MediaSource
  // on iPhone (iPhone exposes ManagedMediaSource only).
  if (typeof MediaDevices === 'function' && MediaDevices.prototype) {
    try { delete MediaDevices.prototype.getDisplayMedia; } catch (_) {}
  }
  if ('ManagedMediaSource' in window) {
    for (const msProp of ['MediaSource', 'SourceBuffer', 'SourceBufferList']) {
      try { delete window[msProp]; } catch (_) {}
    }
  }

  // Real iOS 13-26 Safari exposes static DeviceMotionEvent.requestPermission &
  // DeviceOrientationEvent.requestPermission plus ongesturestart/change/end handlers.
  for (const EvCtor of [
    typeof DeviceMotionEvent === 'function' ? DeviceMotionEvent : null,
    typeof DeviceOrientationEvent === 'function' ? DeviceOrientationEvent : null,
  ]) {
    if (EvCtor && typeof EvCtor.requestPermission !== 'function') {
      try {
        const reqPerm = mark({
          async requestPermission() {
            return 'denied';
          }
        }.requestPermission, 'requestPermission', 'requestPermission');
        Object.defineProperty(EvCtor, 'requestPermission', {
          value: reqPerm, writable: true, enumerable: true, configurable: true,
        });
      } catch (_) {}
    }
  }

  if (typeof EventTarget === 'function') {
    const gestureHandlers = new WeakMap();
    const getHandlerMap = (obj) => {
      let m = gestureHandlers.get(obj);
      if (!m) {
        m = Object.create(null);
        gestureHandlers.set(obj, m);
      }
      return m;
    };
    for (const [Proto, Ctor] of [
      [typeof Window === 'function' ? Window.prototype : null, typeof Window === 'function' ? Window : null],
      [typeof Document === 'function' ? Document.prototype : null, typeof Document === 'function' ? Document : null],
      [typeof HTMLElement === 'function' ? HTMLElement.prototype : null, typeof HTMLElement === 'function' ? HTMLElement : null],
      [typeof SVGElement === 'function' ? SVGElement.prototype : null, typeof SVGElement === 'function' ? SVGElement : null],
    ]) {
      if (!Proto || !Ctor) continue;
      const touchDesc = Object.getOwnPropertyDescriptor(Proto, 'ontouchstart');
      const brandCheck = touchDesc && touchDesc.get ? touchDesc.get : null;
      for (const gProp of ['ongesturestart', 'ongesturechange', 'ongestureend']) {
        if (gProp in Proto) continue;
        const evType = gProp.slice(2);
        try {
          const gGet = mark(Object.getOwnPropertyDescriptor({
            get [gProp]() {
              if (brandCheck) brandCheck.call(this);
              else if (!(this instanceof Ctor)) throw new TypeError('Illegal invocation');
              const entry = gestureHandlers.get(this);
              return (entry && entry[gProp]) || null;
            }
          }, gProp).get, gProp, `get ${gProp}`);
          const gSet = mark(Object.getOwnPropertyDescriptor({
            set [gProp](fn) {
              if (brandCheck) brandCheck.call(this);
              else if (!(this instanceof Ctor)) throw new TypeError('Illegal invocation');
              const m = getHandlerMap(this);
              if (m[gProp]) {
                try { this.removeEventListener(evType, m[gProp]); } catch (_) {}
              }
              if (typeof fn === 'function' || (typeof fn === 'object' && fn !== null)) {
                m[gProp] = fn;
                if (typeof fn === 'function') {
                  try { this.addEventListener(evType, fn); } catch (_) {}
                }
              } else {
                m[gProp] = null;
              }
            }
          }, gProp).set, gProp, `set ${gProp}`);
          Object.defineProperty(Proto, gProp, {
            get: gGet, set: gSet, enumerable: true, configurable: true,
          });
        } catch (_) {}
      }
    }
  }

  // Fix portrait-primary screen.orientation.angle reporting desktop 90 instead of 0.
  if (typeof ScreenOrientation === 'function' && ScreenOrientation.prototype) {
    patchGetter(ScreenOrientation.prototype, 'angle', function(origVal) {
      return String(this.type || '').startsWith('portrait') ? 0 : origVal;
    });
  }

  // Polyfill PLATFORM(IOS_FAMILY)-exclusive CSS properties (-webkit-touch-callout,
  // -webkit-overflow-scrolling, -webkit-text-size-adjust) in CSS.supports & CSSStyleDeclaration.
  const IOS_CSS_GLOBALS = new Set(['inherit', 'initial', 'unset', 'revert', 'revert-layer']);
  const isValidIosCss = (rawProp, rawVal) => {
    const p = String(rawProp || '').trim().toLowerCase();
    const v = String(rawVal || '').replace(/\s*!important\s*$/i, '').trim().toLowerCase();
    if (!v) return false;
    if (IOS_CSS_GLOBALS.has(v)) return true;
    if (p === '-webkit-touch-callout') return v === 'none' || v === 'default';
    if (p === '-webkit-overflow-scrolling') return v === 'touch' || v === 'auto';
    if (p === '-webkit-text-size-adjust') return v === 'none' || v === 'auto' || /^(?:\d+|\d*\.\d+)%$/.test(v);
    return null;
  };

  if (typeof CSS !== 'undefined' && CSS && typeof CSS.supports === 'function') {
    const origSupports = CSS.supports;
    const wrappedSupports = mark({
      supports() {
        if (arguments.length === 0) return origSupports.apply(this, arguments);
        if (arguments.length >= 2) {
          const check = isValidIosCss(arguments[0], arguments[1]);
          if (check !== null) return check;
          return origSupports.apply(this, arguments);
        }
        const cond = String(arguments[0]);
        if (/-webkit-(?:touch-callout|overflow-scrolling|text-size-adjust)/i.test(cond)) {
          const bare = /^\s*(-webkit-(?:touch-callout|overflow-scrolling|text-size-adjust))\s*:\s*([^()]+?)\s*$/i.exec(cond);
          if (bare) {
            const check = isValidIosCss(bare[1], bare[2]);
            if (check !== null) return check;
          }
          const rewritten = cond.replace(
            /\(\s*(-webkit-(?:touch-callout|overflow-scrolling|text-size-adjust))\s*:\s*([^()]+?)\s*\)/gi,
            (full, prop, val) => {
              const check = isValidIosCss(prop, val);
              if (check === null) return full;
              return check ? '(display: block)' : '(display: __cloak_invalid__)';
            }
          );
          return origSupports.call(this, rewritten);
        }
        return origSupports.apply(this, arguments);
      }
    }.supports, 'supports', 'supports');
    try {
      Object.defineProperty(CSS, 'supports', {
        value: wrappedSupports, writable: true, enumerable: true, configurable: true,
      });
    } catch (_) {}
  }

  // Mac-only desktop font blocklist (JS defense-in-depth alongside XPC CoreText hook).
  const MAC_FONT_PREFIXES = [
    'lucidagrande', 'geneva', 'monaco', 'menlo', 'sfmono', 'applechancery',
    'andalemono', 'comicsansms', 'impact', 'tahoma', 'luminari', 'phosphate',
    'herculanum', 'skia', 'krungthep', 'silom', 'ayuthaya', 'sathu', 'baghdad',
    'applegothic', 'applemyungjo', 'osaka', 'ptmono', 'ptsans', 'stheiti',
    'songtisc', 'stsong', 'heitisc', 'kaitisc', 'stkaiti', 'baolisc', 'stbaoli',
    'xingkaisc', 'stxingkai', 'yuantisc', 'styuanti', 'applebraille', 'pilgi',
    'gungseo', 'headlinenew', 'pcmyungjo',
  ];
  const compactFont = (s) => String(s || '').toLowerCase().replace(/[\s\-_'"]+/g, '');
  const isBlockedMacFont = (name) => {
    const c = compactFont(name);
    if (!c) return false;
    for (let i = 0; i < MAC_FONT_PREFIXES.length; i++) {
      if (c.startsWith(MAC_FONT_PREFIXES[i])) return true;
    }
    return false;
  };
  const scrubFontFamilyList = (rawList) => {
    const parts = String(rawList || '').split(',');
    const kept = parts.map((f) => f.trim()).filter((f) => f && !isBlockedMacFont(f));
    return kept.length > 0 ? kept.join(', ') : 'sans-serif';
  };
  const scrubFontShorthand = (cssFont) => {
    const str = String(cssFont || '');
    const m = /^(\s*(?:(?:italic|oblique|normal|bold|bolder|lighter|\d{3}|small-caps)\s+)*\d+(?:\.\d+)?(?:px|pt|em|rem|%|vh|vw|vmin|vmax|ex|ch|cm|mm|in|pc)(?:\s*\/\s*[\d.]+(?:px|pt|em|rem|%)?)?\s+)(.+)$/i.exec(str);
    if (!m) return str;
    return m[1] + scrubFontFamilyList(m[2]);
  };

  if (typeof CSSStyleDeclaration === 'function' && CSSStyleDeclaration.prototype) {
    const CSD = CSSStyleDeclaration.prototype;
    const origGetPropVal = CSD.getPropertyValue;
    const origSetProp = CSD.setProperty;
    const origRemProp = CSD.removeProperty;
    const iosStyleStore = new WeakMap();
    const getIosStore = (decl) => {
      let s = iosStyleStore.get(decl);
      if (!s) {
        s = Object.create(null);
        iosStyleStore.set(decl, s);
      }
      return s;
    };
    const IOS_STYLE_PROPS = [
      ['-webkit-touch-callout', 'webkitTouchCallout'],
      ['-webkit-overflow-scrolling', 'webkitOverflowScrolling'],
      ['-webkit-text-size-adjust', 'webkitTextSizeAdjust'],
    ];
    if (typeof origGetPropVal === 'function') {
      for (const [dashed, camel] of IOS_STYLE_PROPS) {
        const makeGetter = (propLabel) => mark(Object.getOwnPropertyDescriptor({
          get [propLabel]() {
            origGetPropVal.call(this, 'display');
            const s = iosStyleStore.get(this);
            return (s && s[dashed]) || '';
          }
        }, propLabel).get, propLabel, `get ${propLabel}`);
        const makeSetter = (propLabel) => mark(Object.getOwnPropertyDescriptor({
          set [propLabel](val) {
            origGetPropVal.call(this, 'display');
            const str = val === null || val === undefined ? '' : String(val).trim();
            const s = getIosStore(this);
            if (!str) {
              delete s[dashed];
            } else if (isValidIosCss(dashed, str) === true) {
              s[dashed] = str.replace(/\s*!important\s*$/i, '').trim();
            }
          }
        }, propLabel).set, propLabel, `set ${propLabel}`);
        for (const propName of [camel, dashed]) {
          if (!(propName in CSD)) {
            try {
              Object.defineProperty(CSD, propName, {
                get: makeGetter(propName),
                set: makeSetter(propName),
                enumerable: true,
                configurable: true,
              });
            } catch (_) {}
          }
        }
      }
      patchMethod(CSD, 'getPropertyValue', function(origFn, args) {
        const res = origFn.apply(this, args);
        const p = String(args[0] || '').trim().toLowerCase();
        if (p === '-webkit-touch-callout' || p === '-webkit-overflow-scrolling' || p === '-webkit-text-size-adjust') {
          const s = iosStyleStore.get(this);
          return (s && s[p]) || res || '';
        }
        return res;
      });
      if (typeof origSetProp === 'function') {
        patchMethod(CSD, 'setProperty', function(origFn, args) {
          const p = String(args[0] || '').trim().toLowerCase();
          if (p === '-webkit-touch-callout' || p === '-webkit-overflow-scrolling' || p === '-webkit-text-size-adjust') {
            origGetPropVal.call(this, 'display');
            const str = args[1] === null || args[1] === undefined ? '' : String(args[1]).trim();
            const s = getIosStore(this);
            if (!str) delete s[p];
            else if (isValidIosCss(p, str) === true) s[p] = str;
            return undefined;
          }
          if (!cfg.nativeFontFilter && (p === 'font-family' || p === 'font')) {
            const nextArgs = Array.prototype.slice.call(args);
            nextArgs[1] = p === 'font-family' ? scrubFontFamilyList(args[1]) : scrubFontShorthand(args[1]);
            return origFn.apply(this, nextArgs);
          }
          return origFn.apply(this, args);
        });
      }
      if (typeof origRemProp === 'function') {
        patchMethod(CSD, 'removeProperty', function(origFn, args) {
          const res = origFn.apply(this, args);
          const p = String(args[0] || '').trim().toLowerCase();
          if (p === '-webkit-touch-callout' || p === '-webkit-overflow-scrolling' || p === '-webkit-text-size-adjust') {
            const s = iosStyleStore.get(this);
            const prev = (s && s[p]) || '';
            if (s) delete s[p];
            return prev;
          }
          return res;
        });
      }
    }
    if (!cfg.nativeFontFilter) {
      for (const [fProp, scrubber] of [['fontFamily', scrubFontFamilyList], ['font', scrubFontShorthand]]) {
        try {
          const d = Object.getOwnPropertyDescriptor(CSD, fProp);
          if (d && d.get && d.set) {
            const oGet = d.get, oSet = d.set;
            Object.defineProperty(CSD, fProp, {
              get: oGet,
              set: mark(Object.getOwnPropertyDescriptor({
                set [fProp](v) { return oSet.call(this, scrubber(v)); }
              }, fProp).set, fProp, `set ${fProp}`),
              enumerable: d.enumerable,
              configurable: d.configurable,
            });
          }
        } catch (_) {}
      }
    }
  }

  // FontFaceSet.prototype.check returns true for unknown non-@font-face families per W3C spec,
  // so explicitly reject macOS-only desktop font names unless registered in document.fonts.
  if (typeof FontFaceSet === 'function' && FontFaceSet.prototype) {
    const origValues = FontFaceSet.prototype.values || FontFaceSet.prototype[Symbol.iterator];
    patchMethod(FontFaceSet.prototype, 'check', function(origFn, args) {
      const ok = origFn.apply(this, args);
      if (!ok || args.length === 0) return ok;
      const loaded = new Set();
      if (typeof origValues === 'function') {
        try {
          for (const ff of origValues.call(this)) {
            if (ff && ff.family) loaded.add(compactFont(ff.family));
          }
        } catch (_) {}
      }
      const raw = String(args[0] || '');
      const tokens = raw.split(',');
      for (const tok of tokens) {
        const cleaned = tok.replace(/^\s*(?:(?:italic|oblique|normal|bold|bolder|lighter|\d{3}|small-caps)\s+)*\d+(?:\.\d+)?(?:px|pt|em|rem|%|vh|vw|ex|ch|cm|mm|in|pc)(?:\s*\/\s*[\S]+)?\s+/i, '').trim();
        const cf = compactFont(cleaned);
        if (cf && !loaded.has(cf) && isBlockedMacFont(cleaned)) return false;
      }
      return ok;
    });
  }

  if (!cfg.nativeFontFilter) {
    for (const CtxName of ['CanvasRenderingContext2D', 'OffscreenCanvasRenderingContext2D']) {
      const CtxCtor = window[CtxName];
      if (typeof CtxCtor !== 'function' || !CtxCtor.prototype) continue;
      try {
        const fDesc = Object.getOwnPropertyDescriptor(CtxCtor.prototype, 'font');
        if (fDesc && fDesc.get && fDesc.set) {
          const origGet = fDesc.get, origSet = fDesc.set;
          const fontMap = new WeakMap();
          Object.defineProperty(CtxCtor.prototype, 'font', {
            get: mark(Object.getOwnPropertyDescriptor({
              get font() {
                const real = origGet.call(this);
                return fontMap.has(this) ? fontMap.get(this) : real;
              }
            }, 'font').get, 'font', 'get font'),
            set: mark(Object.getOwnPropertyDescriptor({
              set font(v) {
                const raw = String(v);
                const clean = scrubFontShorthand(raw);
                origSet.call(this, clean);
                if (clean !== raw) fontMap.set(this, raw);
                else fontMap.delete(this);
              }
            }, 'font').set, 'font', 'set font'),
            enumerable: fDesc.enumerable,
            configurable: fDesc.configurable,
          });
        }
      } catch (_) {}
    }
  }

  // Filter desktop Apple M-series BC/DXT/polygon WebGL extensions on WebGL1 & WebGL2.
  const BLOCKED_WEBGL_EXT = new Set([
    'EXT_TEXTURE_COMPRESSION_BPTC',
    'EXT_TEXTURE_COMPRESSION_RGTC',
    'WEBGL_COMPRESSED_TEXTURE_S3TC',
    'WEBGL_COMPRESSED_TEXTURE_S3TC_SRGB',
    'WEBGL_POLYGON_MODE',
    'EXT_DEPTH_CLAMP',
    'NV_SHADER_NOPERSPECTIVE_INTERPOLATION',
  ]);
  for (const GLName of ['WebGLRenderingContext', 'WebGL2RenderingContext']) {
    const GLCtor = window[GLName];
    if (typeof GLCtor !== 'function' || !GLCtor.prototype) continue;
    patchMethod(GLCtor.prototype, 'getSupportedExtensions', function(origFn, args) {
      const list = origFn.apply(this, args);
      if (!Array.isArray(list)) return list;
      return list.filter((ext) => !BLOCKED_WEBGL_EXT.has(String(ext || '').toUpperCase()));
    });
    patchMethod(GLCtor.prototype, 'getExtension', function(origFn, args) {
      if (args.length > 0 && BLOCKED_WEBGL_EXT.has(String(args[0] || '').toUpperCase())) {
        origFn.call(this, '__cloak_brand_probe__');
        return null;
      }
      return origFn.apply(this, args);
    });
    patchMethod(GLCtor.prototype, 'getParameter', function(origFn, args) {
      const res = origFn.apply(this, args);
      if (args.length > 0 && typeof res === 'string') {
        const p = args[0] >>> 0;
        if (p === 0x9245 && res !== 'Apple Inc.') return 'Apple Inc.';
        if (p === 0x9246 && res !== 'Apple GPU') return 'Apple GPU';
      }
      return res;
    });
  }

  // Normalize desktop Intel/AMD WebGPU GPUAdapterInfo fields to iPhone Apple GPU.
  if (typeof GPUAdapterInfo === 'function' && GPUAdapterInfo.prototype) {
    const AI = GPUAdapterInfo.prototype;
    patchGetter(AI, 'vendor', (origVal) => {
      if (typeof origVal === 'string' && origVal && origVal.toLowerCase() !== 'apple') return 'apple';
      return origVal;
    });
    patchGetter(AI, 'architecture', (origVal) => {
      if (typeof origVal === 'string' && /(?:intel|amd|radeon|nvidia|gcn|rdna|gen-?\d|x86)/i.test(origVal)) return '';
      return origVal;
    });
    patchGetter(AI, 'device', (origVal) => {
      if (typeof origVal === 'string' && /(?:intel|amd|radeon|nvidia|iris|uhd|hd graphics)/i.test(origVal)) return '';
      return origVal;
    });
    patchGetter(AI, 'description', (origVal) => {
      if (typeof origVal === 'string' && /(?:intel|amd|radeon|nvidia|iris|uhd|hd graphics)/i.test(origVal)) return '';
      return origVal;
    });
  }

  // Filter desktop BC texture compression features on WebGPU (GPUSupportedFeatures).
  const BLOCKED_GPU_FEATURES = new Set(['texture-compression-bc', 'texture-compression-bc-sliced-3d']);
  if (typeof GPUSupportedFeatures === 'function' && GPUSupportedFeatures.prototype) {
    const GP = GPUSupportedFeatures.prototype;
    const origHas = GP.has;
    const origValues = GP.values || GP[Symbol.iterator];
    if (typeof origHas === 'function' && typeof origValues === 'function') {
      patchMethod(GP, 'has', function(origFn, args) {
        const res = origFn.apply(this, args);
        if (args.length > 0 && BLOCKED_GPU_FEATURES.has(String(args[0]))) return false;
        return res;
      });
      patchGetter(GP, 'size', function() {
        let n = 0;
        for (const k of origValues.call(this)) {
          if (!BLOCKED_GPU_FEATURES.has(k)) n++;
        }
        return n;
      });
      const makeIter = (mode) => mark({
        *[mode]() {
          for (const k of origValues.call(this)) {
            if (BLOCKED_GPU_FEATURES.has(k)) continue;
            if (mode === 'entries') yield [k, k];
            else yield k;
          }
        }
      }[mode], mode, mode);
      const valIter = makeIter('values');
      for (const [mName, fn] of [['keys', makeIter('keys')], ['values', valIter], ['entries', makeIter('entries')]]) {
        try {
          if (mName in GP) Object.defineProperty(GP, mName, { value: fn, writable: true, enumerable: false, configurable: true });
        } catch (_) {}
      }
      try {
        Object.defineProperty(GP, Symbol.iterator, { value: valIter, writable: true, enumerable: false, configurable: true });
      } catch (_) {}
      patchMethod(GP, 'forEach', function(origFn, args) {
        origValues.call(this);
        const cb = args[0];
        if (typeof cb !== 'function') return origFn.apply(this, args);
        const thisArg = args[1];
        for (const k of origValues.call(this)) {
          if (!BLOCKED_GPU_FEATURES.has(k)) cb.call(thisArg, k, k, this);
        }
      });
    }
  }

  // Strip macOS-only MacinTalk novelty voices from speechSynthesis.getVoices().
  if (typeof SpeechSynthesis === 'function' && SpeechSynthesis.prototype) {
    const MAC_NOVELTY_VOICES = new Set([
      'albert', 'bad news', 'badnews', 'bahh', 'bells', 'boing', 'bubbles',
      'cellos', 'fred', 'wobble', 'jester', 'organ', 'trinoids', 'whisper',
      'zarvox', 'good news', 'goodnews', 'pipe organ', 'pipeorgan', 'princess',
      'junior', 'kathy', 'ralph', 'deranged', 'hysterical', 'superstar',
    ]);
    const isMacNoveltyVoice = (v) => {
      if (!v) return false;
      const name = String(v.name || '').trim().toLowerCase().replace(/\s*\([^)]*\)\s*$/g, '');
      if (MAC_NOVELTY_VOICES.has(name) || MAC_NOVELTY_VOICES.has(name.replace(/\s+/g, ''))) return true;
      const uri = String(v.voiceURI || '').trim().toLowerCase();
      const tail = uri.split('.').pop() || '';
      if (MAC_NOVELTY_VOICES.has(tail)) return true;
      return false;
    };
    patchMethod(SpeechSynthesis.prototype, 'getVoices', function(origFn, args) {
      const list = origFn.apply(this, args);
      if (!Array.isArray(list)) return list;
      return list.filter((v) => !isMacNoveltyVoice(v));
    });
  }

  // iOS Mobile Safari reports 0 plugins and 0 mimeTypes on real PluginArray / MimeTypeArray
  // prototypes, while still throwing exact native TypeError on arbitrary Object.create(PluginArray.prototype).
  if (typeof PluginArray === 'function' && typeof MimeTypeArray === 'function' && typeof Navigator === 'function') {
    try {
      const emptyPlugins = Object.create(PluginArray.prototype);
      const emptyMimeTypes = Object.create(MimeTypeArray.prototype);

      const patchEmptyCollection = (Proto, singleton, hasRefresh) => {
        const lenDesc = Object.getOwnPropertyDescriptor(Proto, 'length');
        if (lenDesc && lenDesc.get) {
          const origLen = lenDesc.get;
          const g = mark(Object.getOwnPropertyDescriptor({
            get length() {
              if (this !== singleton) return origLen.call(this);
              return 0;
            }
          }, 'length').get, 'length', 'get length');
          Object.defineProperty(Proto, 'length', { get: g, enumerable: lenDesc.enumerable, configurable: lenDesc.configurable });
        }
        for (const [mName, retVal] of [['item', null], ['namedItem', null], ...(hasRefresh ? [['refresh', undefined]] : [])]) {
          const d = Object.getOwnPropertyDescriptor(Proto, mName);
          if (d && typeof d.value === 'function') {
            const origM = d.value;
            const fn = mark({
              [mName]() {
                if (this !== singleton) return origM.apply(this, arguments);
                return retVal;
              }
            }[mName], mName, mName);
            Object.defineProperty(Proto, mName, { value: fn, writable: d.writable, enumerable: d.enumerable, configurable: d.configurable });
          }
        }
        const origIter = Proto[Symbol.iterator];
        const iterFn = mark({
          *[Symbol.iterator]() {
            if (this !== singleton && typeof origIter === 'function') {
              yield* origIter.call(this);
            }
          }
        }[Symbol.iterator], '[Symbol.iterator]', '[Symbol.iterator]');
        Object.defineProperty(Proto, Symbol.iterator, {
          value: iterFn, writable: true, enumerable: false, configurable: true,
        });
      };

      patchEmptyCollection(PluginArray.prototype, emptyPlugins, true);
      patchEmptyCollection(MimeTypeArray.prototype, emptyMimeTypes, false);
      patchGetter(Navigator.prototype, 'plugins', () => emptyPlugins);
      patchGetter(Navigator.prototype, 'mimeTypes', () => emptyMimeTypes);
    } catch (_) {}
  }

  if (typeof Navigator === 'function') {
    patchGetter(Navigator.prototype, 'webdriver', () => false);
    patchGetter(Navigator.prototype, 'platform', () => 'iPhone');
    patchGetter(Navigator.prototype, 'maxTouchPoints', () => cfg.maxTouchPoints);
    patchGetter(Navigator.prototype, 'hardwareConcurrency', () => cfg.hc);
    patchGetter(Navigator.prototype, 'pdfViewerEnabled', () => false);
  }

  // Real iOS Safari always reports phone screen geometry for outerWidth/outerHeight
  // (even when the macOS host window is zoomed) and 0 for desktop screenX/screenY.
  if (typeof Window === 'function') {
    for (const [prop, fixedVal] of [
      ['outerWidth', cfg.width],
      ['outerHeight', cfg.height],
      ['screenX', 0],
      ['screenY', 0],
      ['screenLeft', 0],
      ['screenTop', 0],
    ]) {
      try {
        const owner = Object.getOwnPropertyDescriptor(window, prop) ? window : Window.prototype;
        const desc = Object.getOwnPropertyDescriptor(owner, prop);
        if (desc && desc.get) {
          const origGet = desc.get;
          const getter = mark(Object.getOwnPropertyDescriptor({
            get [prop]() {
              origGet.call(this);
              return fixedVal;
            }
          }, prop).get, prop, `get ${prop}`);
          Object.defineProperty(owner, prop, {
            get: getter, enumerable: desc.enumerable, configurable: desc.configurable,
          });
        }
      } catch (_) {}
    }
  }

  // Playwright attaches WebKit's InspectorConsoleAgent, which eagerly evaluates getters on
  // objects and Errors passed to console methods (including warn & error!).
  if (typeof console === 'object' && console !== null) {
    for (const name of ['debug', 'log', 'info', 'warn', 'error', 'assert', 'dir', 'dirxml', 'table', 'trace', 'group', 'groupCollapsed']) {
      try {
        const owner = Object.getOwnPropertyDescriptor(console, name) ? console : Object.getPrototypeOf(console);
        if (!owner) continue;
        const desc = Object.getOwnPropertyDescriptor(owner, name);
        if (!desc || typeof desc.value !== 'function') continue;
        const origFn = desc.value;
        const wrapped = mark({
          [name]() {
            const safe = [];
            for (let i = 0; i < arguments.length; i++) {
              const a = arguments[i];
              safe.push((a !== null && (typeof a === 'object' || typeof a === 'function')) ? '' : a);
            }
            return origFn.apply(this, safe);
          }
        }[name], name, name);
        Object.defineProperty(owner, name, {
          value: wrapped, writable: desc.writable, enumerable: desc.enumerable, configurable: desc.configurable,
        });
      } catch (_) {}
    }
  }

  // Keep normal unmodified taps inside the single phone window when native tabs are inactive.
  if (cfg.sameWindowLinks && typeof document === 'object' && document !== null) {
    try {
      document.addEventListener('click', (e) => {
        try {
          if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
          const el = e.target && typeof e.target.closest === 'function' ? e.target.closest('a[target]') : null;
          if (!el) return;
          if (String(el.getAttribute('target') || '').toLowerCase() === '_blank' && el.href && !/^javascript:/i.test(el.href)) {
            el.removeAttribute('target');
          }
        } catch (_) {}
      }, true);
    } catch (_) {}
  }

  // Seal all 4 WebRTC STUN/TURN (UDP + TCP) proxy bypasses while returning a fresh clone
  // of the caller's normalized config from pc.getConfiguration().
  if (cfg.hasProxy && typeof RTCPeerConnection === 'function') {
    const OrigRTC = RTCPeerConnection;
    const rtcOriginalConfigs = new WeakMap();
    const BLOCKED_ICE_SCHEME_RE = /^\s*(?:stuns?|turns?):/i;

    const cloneIceServers = (servers) => servers.map((srv) => {
      const copy = { ...srv };
      if (Array.isArray(srv.urls)) copy.urls = srv.urls.slice();
      return copy;
    });

    const sanitizeRtcConfig = (rawCfg) => {
      if (rawCfg === undefined || rawCfg === null) {
        return { passThrough: false, origServers: [], engineCfg: rawCfg };
      }
      if (typeof rawCfg !== 'object') {
        return { passThrough: true, origServers: null, engineCfg: rawCfg };
      }
      // Read each WebIDL RTCConfiguration dictionary field AT MOST ONCE so stateful getters cannot bypass.
      const cleanBase = {};
      for (const key of ['iceTransportPolicy', 'bundlePolicy', 'rtcpMuxPolicy', 'certificates', 'iceCandidatePoolSize']) {
        if (key in rawCfg) {
          const val = rawCfg[key];
          if (val !== undefined) cleanBase[key] = val;
        }
      }
      const hasIceServers = 'iceServers' in rawCfg;
      const rawServers = hasIceServers ? rawCfg.iceServers : undefined;
      if (rawServers === undefined) {
        return { passThrough: false, origServers: [], engineCfg: cleanBase };
      }
      if (rawServers === null || typeof rawServers[Symbol.iterator] !== 'function') {
        // Invalid WebIDL sequence<RTCIceServer>: pass a frozen non-getter snapshot so native C++ throws exact TypeError.
        return { passThrough: true, origServers: null, engineCfg: { ...cleanBase, iceServers: rawServers } };
      }
      const serverItems = Array.from(rawServers);
      const origServers = [];
      const engineServers = [];
      for (let i = 0; i < serverItems.length; i++) {
        const srv = serverItems[i];
        if (!srv || typeof srv !== 'object') {
          return { passThrough: true, origServers: null, engineCfg: { ...cleanBase, iceServers: serverItems } };
        }
        const hasUrls = 'urls' in srv;
        const rawUrls = hasUrls ? srv.urls : srv.url;
        let urlList;
        if (typeof rawUrls === 'string') {
          urlList = [rawUrls];
        } else if (rawUrls !== null && rawUrls !== undefined && typeof rawUrls[Symbol.iterator] === 'function') {
          urlList = Array.from(rawUrls, (u) => String(u));
        } else {
          return {
            passThrough: true,
            origServers: null,
            engineCfg: { ...cleanBase, iceServers: [{ urls: rawUrls }] },
          };
        }
        const entry = { urls: hasUrls && typeof rawUrls === 'string' ? rawUrls : urlList.slice() };
        for (const optKey of ['username', 'credential', 'credentialType']) {
          if (optKey in srv) {
            const optVal = srv[optKey];
            if (optVal !== undefined) entry[optKey] = optVal;
          }
        }
        origServers.push({
          ...entry,
          urls: Array.isArray(entry.urls) ? entry.urls.slice() : [entry.urls],
        });
        const safeUrls = urlList.filter((u) => typeof u === 'string' && !BLOCKED_ICE_SCHEME_RE.test(u));
        if (safeUrls.length > 0) {
          engineServers.push({ ...entry, urls: safeUrls });
        }
      }
      return {
        passThrough: false,
        origServers,
        engineCfg: { ...cleanBase, iceServers: engineServers },
      };
    };

    const WrappedRTC = function RTCPeerConnection() {
      if (!new.target) return OrigRTC.apply(this, arguments);
      const args = Array.prototype.slice.call(arguments);
      let sanitized = null;
      if (args.length > 0) {
        sanitized = sanitizeRtcConfig(args[0]);
        args[0] = sanitized.engineCfg;
      }
      const pc = Reflect.construct(OrigRTC, args, new.target === WrappedRTC ? OrigRTC : new.target);
      if (sanitized && !sanitized.passThrough && sanitized.origServers) {
        rtcOriginalConfigs.set(pc, sanitized.origServers);
      } else {
        rtcOriginalConfigs.set(pc, []);
      }
      return pc;
    };

    try {
      Object.setPrototypeOf(WrappedRTC, OrigRTC);
      WrappedRTC.prototype = OrigRTC.prototype;
      Object.defineProperty(WrappedRTC, 'length', { value: OrigRTC.length, configurable: true });
      mark(WrappedRTC, 'RTCPeerConnection', 'RTCPeerConnection');
      Object.defineProperty(window, 'RTCPeerConnection', { value: WrappedRTC, configurable: true, writable: true });
      Object.defineProperty(OrigRTC.prototype, 'constructor', { value: WrappedRTC, configurable: true, writable: true });
      if ('webkitRTCPeerConnection' in window) {
        Object.defineProperty(window, 'webkitRTCPeerConnection', { value: WrappedRTC, configurable: true, writable: true });
      }
      patchMethod(OrigRTC.prototype, 'setConfiguration', function(origFn, args) {
        if (args.length === 0) {
          const res = origFn.call(this);
          rtcOriginalConfigs.set(this, []);
          return res;
        }
        const sanitized = sanitizeRtcConfig(args[0]);
        const res = origFn.call(this, sanitized.engineCfg);
        if (!sanitized.passThrough && sanitized.origServers) {
          rtcOriginalConfigs.set(this, sanitized.origServers);
        }
        return res;
      });
      patchMethod(OrigRTC.prototype, 'getConfiguration', function(origFn, args) {
        const nativeCfg = origFn.apply(this, args);
        if (!nativeCfg || typeof nativeCfg !== 'object' || !rtcOriginalConfigs.has(this)) {
          return nativeCfg;
        }
        return {
          ...nativeCfg,
          iceServers: cloneIceServers(rtcOriginalConfigs.get(this)),
        };
      });
    } catch (_) {}
  }

  // Coordinate-anchored idempotent Canvas / OffscreenCanvas & smooth per-sample Audio micro-noise.
  if (cfg.noise && typeof cfg.seed === 'number') {
    const seed0 = (cfg.seed >>> 0) || 1;
    const prng = (idx) => {
      let t = (seed0 + Math.imul(idx >>> 0, 0x9E3779B1)) >>> 0;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0);
    };

    const makeCanvasNoiseApplier = (origGetImg) => (ctx, img, rx, ry) => {
      const canvas = ctx.canvas;
      const cw = canvas ? canvas.width : img.width;
      const ch = canvas ? canvas.height : img.height;
      const w = img.width, h = img.height, data = img.data;
      if (cw < 4 || ch < 4 || w < 1 || h < 1) return;
      let leftCol = null;
      if (rx > 0 && (((rx % 5) + 5) % 5 === 1)) {
        try { leftCol = origGetImg.call(ctx, rx - 1, ry, 1, h).data; } catch (_) {}
      }
      for (let y = 0; y < h; y++) {
        const gy = ry + y;
        if (gy < 1 || gy >= ch - 1 || (((gy % 3) + 3) % 3 !== 1)) continue;
        for (let x = 0; x < w; x++) {
          const gx = rx + x;
          if (gx < 1 || gx >= cw - 1 || (((gx % 5) + 5) % 5 !== 1)) continue;
          const i = (y * w + x) * 4;
          if (data[i + 3] === 0) continue;
          let lr, lg, lb;
          if (x >= 1) {
            lr = data[i - 4]; lg = data[i - 3]; lb = data[i - 2];
          } else if (leftCol) {
            const li = y * 4;
            lr = leftCol[li]; lg = leftCol[li + 1]; lb = leftCol[li + 2];
          } else {
            continue;
          }
          // Upper 7 bits (>>> 1) are invariant under LSB snapping, making the nudge
          // strictly idempotent across putImageData and PNG toDataURL -> drawImage round-trips.
          const diff = Math.abs((data[i] >>> 1) - (lr >>> 1))
                     + Math.abs((data[i + 1] >>> 1) - (lg >>> 1))
                     + Math.abs((data[i + 2] >>> 1) - (lb >>> 1));
          if (diff < 4) continue;
          const r = prng(((gy * 16384 + gx) >>> 0));
          if ((r & 3) !== 0) continue;
          const cIdx = (r >>> 2) % 3;
          const bit = (r >>> 5) & 1;
          data[i + cIdx] = (data[i + cIdx] & ~1) | bit;
        }
      }
    };

    if (typeof CanvasRenderingContext2D === 'function' && typeof HTMLCanvasElement === 'function') {
      const origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
      const applyNudge2D = makeCanvasNoiseApplier(origGetImageData);

      const cloneNoisyCanvas = (canvas) => {
        try {
          if (!canvas || canvas.width < 4 || canvas.height < 4 || canvas.width > 4096 || canvas.height > 4096) return null;
          const ctx = canvas.getContext('2d');
          if (!ctx) return null;
          const copy = document.createElement('canvas');
          copy.width = canvas.width;
          copy.height = canvas.height;
          const copyCtx = copy.getContext('2d');
          if (!copyCtx) return null;
          const img = origGetImageData.call(ctx, 0, 0, canvas.width, canvas.height);
          applyNudge2D(ctx, img, 0, 0);
          copyCtx.putImageData(img, 0, 0);
          return copy;
        } catch (_) {
          return null;
        }
      };

      patchMethod(CanvasRenderingContext2D.prototype, 'getImageData', function(origFn, args) {
        const img = origFn.apply(this, args);
        try {
          let rx = Math.trunc(Number(args[0])) || 0;
          let ry = Math.trunc(Number(args[1])) || 0;
          const rw = Math.trunc(Number(args[2])) || 0;
          const rh = Math.trunc(Number(args[3])) || 0;
          if (rw < 0) rx += rw;
          if (rh < 0) ry += rh;
          applyNudge2D(this, img, rx, ry);
        } catch (_) {}
        return img;
      });
      patchMethod(HTMLCanvasElement.prototype, 'toDataURL', function(origFn, args) {
        if (!(this instanceof HTMLCanvasElement)) return origFn.apply(this, args);
        const noisy = cloneNoisyCanvas(this);
        return origFn.apply(noisy || this, args);
      });
      patchMethod(HTMLCanvasElement.prototype, 'toBlob', function(origFn, args) {
        if (!(this instanceof HTMLCanvasElement)) return origFn.apply(this, args);
        const noisy = cloneNoisyCanvas(this);
        return origFn.apply(noisy || this, args);
      });
    }

    if (typeof OffscreenCanvasRenderingContext2D === 'function' && typeof OffscreenCanvas === 'function') {
      const origOffGetImg = OffscreenCanvasRenderingContext2D.prototype.getImageData;
      const applyNudgeOff = makeCanvasNoiseApplier(origOffGetImg);
      patchMethod(OffscreenCanvasRenderingContext2D.prototype, 'getImageData', function(origFn, args) {
        const img = origFn.apply(this, args);
        try {
          let rx = Math.trunc(Number(args[0])) || 0;
          let ry = Math.trunc(Number(args[1])) || 0;
          const rw = Math.trunc(Number(args[2])) || 0;
          const rh = Math.trunc(Number(args[3])) || 0;
          if (rw < 0) rx += rw;
          if (rh < 0) ry += rh;
          applyNudgeOff(this, img, rx, ry);
        } catch (_) {}
        return img;
      });
      patchMethod(OffscreenCanvas.prototype, 'convertToBlob', function(origFn, args) {
        if (!(this instanceof OffscreenCanvas)) return origFn.apply(this, args);
        try {
          if (this.width >= 4 && this.height >= 4 && this.width <= 4096 && this.height <= 4096) {
            const ctx = this.getContext('2d');
            if (ctx) {
              const copy = new OffscreenCanvas(this.width, this.height);
              const cctx = copy.getContext('2d');
              if (cctx) {
                const img = origOffGetImg.call(ctx, 0, 0, this.width, this.height);
                applyNudgeOff(ctx, img, 0, 0);
                cctx.putImageData(img, 0, 0);
                return origFn.apply(copy, args);
              }
            }
          }
        } catch (_) {}
        return origFn.apply(this, args);
      });
    }

    // Per-sample deterministic low-amplitude audio dither (eliminating modulo-13 comb).
    const OAC = window.OfflineAudioContext || window.webkitOfflineAudioContext;
    if (typeof OAC === 'function' && OAC.prototype && typeof OAC.prototype.startRendering === 'function') {
      patchMethod(OAC.prototype, 'startRendering', function(origFn, args) {
        return origFn.apply(this, args).then((buf) => {
          try {
            const amp = ((seed0 % 61) + 19) * 1e-7;
            for (let ch = 0; ch < buf.numberOfChannels; ch++) {
              const arr = buf.getChannelData(ch);
              const chSalt = Math.imul(ch + 1, 0x85EBCA6B) >>> 0;
              for (let i = 0; i < arr.length; i++) {
                const v = arr[i];
                if (v !== 0) {
                  const h = prng(((i + 1) ^ chSalt) >>> 0);
                  arr[i] = v + (((h & 0xFFFF) - 32767.5) / 32768.0) * amp;
                }
              }
            }
          } catch (_) {}
          return buf;
        });
      });
    }
  }

  // Workers (Blob URLs across frames via SECRET, data: URLs, and JS fallback for same-origin
  // HTTP workers when native XPC WKNetworkSessionDelegate patching is inactive).
  if (typeof Blob === 'function' && typeof URL === 'function' && typeof Worker === 'function') {
    const OriginalBlob = Blob;
    const OriginalURL = URL;
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;

    if (typeof origCreateObjectURL === 'function') {
      const wrappedCreate = mark({
        createObjectURL(obj) {
          const url = origCreateObjectURL.apply(this, arguments);
          try {
            if (obj instanceof OriginalBlob && typeof url === 'string') {
              blobRegistry.set(url, obj);
            }
          } catch (_) {}
          return url;
        }
      }.createObjectURL, 'createObjectURL', 'createObjectURL');
      try {
        Object.defineProperty(URL, 'createObjectURL', {
          value: wrappedCreate, configurable: true, writable: true,
        });
      } catch (_) {}
    }
    if (typeof origRevokeObjectURL === 'function') {
      const wrappedRevoke = mark({
        revokeObjectURL(url) {
          try { blobRegistry.delete(String(url)); } catch (_) {}
          return origRevokeObjectURL.apply(this, arguments);
        }
      }.revokeObjectURL, 'revokeObjectURL', 'revokeObjectURL');
      try {
        Object.defineProperty(URL, 'revokeObjectURL', {
          value: wrappedRevoke, configurable: true, writable: true,
        });
      } catch (_) {}
    }

    const makeTempBlobUrl = (parts, type) => {
      const b = new OriginalBlob(parts, { type: type || 'text/javascript' });
      const u = origCreateObjectURL.call(OriginalURL, b);
      setTimeout(() => { try { origRevokeObjectURL.call(OriginalURL, u); } catch (_) {} }, 5000);
      return u;
    };

    const metaCspBlocksBlobWorkers = () => {
      try {
        const metas = document.querySelectorAll('meta[http-equiv="Content-Security-Policy" i]');
        for (const m of metas) {
          const content = String(m.getAttribute('content') || '');
          if (!content) continue;
          const directives = Object.create(null);
          for (const rawDir of content.split(';')) {
            const tokens = rawDir.trim().split(/\s+/).filter(Boolean);
            if (tokens.length > 0) directives[tokens[0].toLowerCase()] = tokens.slice(1).map((t) => t.toLowerCase());
          }
          const chain = directives['worker-src'] || directives['child-src'] || directives['script-src'] || directives['default-src'];
          if (chain && !chain.includes('blob:') && !chain.includes('*')) return true;
        }
      } catch (_) {}
      return false;
    };

    const buildJsRelFix = (absUrl) => `(() => {
      'use strict';
      const __b = ${JSON.stringify(absUrl)};
      const __OrigURL = self.URL;
      const __rawHref = self.location ? self.location.href : '';
      const __parsed = new __OrigURL(__b);
      const __natTS = Function.prototype.toString;
      const __wMap = new WeakMap();
      const __mark = (fn, bare, fnName) => {
        try {
          if (fnName !== undefined) Object.defineProperty(fn, 'name', { value: fnName, configurable: true });
          __wMap.set(fn, 'function ' + bare + '() {\\n    [native code]\\n}');
        } catch (_) {}
        return fn;
      };
      const __ts = __mark({
        toString() {
          if (typeof this === 'function' && __wMap.has(this)) return __wMap.get(this);
          return __natTS.call(this);
        }
      }.toString, 'toString', 'toString');
      try { Object.defineProperty(Function.prototype, 'toString', { value: __ts, configurable: true, writable: true, enumerable: false }); } catch (_) {}
      if (typeof WorkerLocation === 'function' && WorkerLocation.prototype) {
        for (const k of ['href', 'origin', 'protocol', 'host', 'hostname', 'port', 'pathname', 'search', 'hash']) {
          const d = Object.getOwnPropertyDescriptor(WorkerLocation.prototype, k);
          if (d && d.get) {
            const og = d.get;
            const g = __mark(Object.getOwnPropertyDescriptor({
              get [k]() { og.call(this); return __parsed[k]; }
            }, k).get, k, 'get ' + k);
            try { Object.defineProperty(WorkerLocation.prototype, k, { get: g, enumerable: d.enumerable, configurable: d.configurable }); } catch (_) {}
          }
        }
        const td = Object.getOwnPropertyDescriptor(WorkerLocation.prototype, 'toString');
        if (td && typeof td.value === 'function') {
          const ots = td.value;
          const fn = __mark({ toString() { ots.call(this); return __parsed.href; } }.toString, 'toString', 'toString');
          try { Object.defineProperty(WorkerLocation.prototype, 'toString', { value: fn, writable: td.writable, enumerable: td.enumerable, configurable: td.configurable }); } catch (_) {}
        }
      }
      if (typeof __OrigURL === 'function') {
        const WrappedURL = function URL(url, base) {
          if (!new.target) return __OrigURL.apply(this, arguments);
          const args = Array.prototype.slice.call(arguments);
          if (args.length >= 2 && String(args[1]) === __rawHref) args[1] = __b;
          return Reflect.construct(__OrigURL, args, new.target === WrappedURL ? __OrigURL : new.target);
        };
        try {
          Object.setPrototypeOf(WrappedURL, __OrigURL);
          WrappedURL.prototype = __OrigURL.prototype;
          Object.defineProperty(WrappedURL, 'length', { value: __OrigURL.length, configurable: true });
          __mark(WrappedURL, 'URL', 'URL');
          Object.defineProperty(self, 'URL', { value: WrappedURL, configurable: true, writable: true });
          Object.defineProperty(__OrigURL.prototype, 'constructor', { value: WrappedURL, configurable: true, writable: true });
        } catch (_) {}
      }
      if (typeof WorkerGlobalScope === 'function' && WorkerGlobalScope.prototype) {
        const fd = Object.getOwnPropertyDescriptor(WorkerGlobalScope.prototype, 'fetch');
        if (fd && typeof fd.value === 'function') {
          const ofn = fd.value;
          const wFetch = __mark({
            fetch(input, init) {
              const args = Array.prototype.slice.call(arguments);
              if (typeof args[0] === 'string') {
                try { args[0] = new __OrigURL(args[0], __b).href; } catch (_) {}
              }
              return ofn.apply(this, args);
            }
          }.fetch, 'fetch', 'fetch');
          try { Object.defineProperty(WorkerGlobalScope.prototype, 'fetch', { value: wFetch, writable: fd.writable, enumerable: fd.enumerable, configurable: fd.configurable }); } catch (_) {}
        }
        for (const ScopeCtor of [
          typeof DedicatedWorkerGlobalScope === 'function' ? DedicatedWorkerGlobalScope : null,
          WorkerGlobalScope,
        ]) {
          if (!ScopeCtor || !ScopeCtor.prototype) continue;
          const id = Object.getOwnPropertyDescriptor(ScopeCtor.prototype, 'importScripts');
          if (id && typeof id.value === 'function') {
            const ois = id.value;
            const wImport = __mark({
              importScripts() {
                const mapped = [];
                for (let i = 0; i < arguments.length; i++) {
                  mapped.push(new __OrigURL(String(arguments[i]), __b).href);
                }
                return ois.apply(this, mapped);
              }
            }.importScripts, 'importScripts', 'importScripts');
            try { Object.defineProperty(ScopeCtor.prototype, 'importScripts', { value: wImport, writable: id.writable, enumerable: id.enumerable, configurable: id.configurable }); } catch (_) {}
            break;
          }
        }
      }
    })();`;

    const buildNetworkBootstrap = (absUrl, isModule) => {
      const relFix = buildJsRelFix(absUrl);
      if (isModule) {
        // Dynamic await import() guarantees workerPatch & relFix run BEFORE module evaluation.
        return makeTempBlobUrl([`${workerPatch}${relFix}\nawait import(${JSON.stringify(absUrl)});\n`], 'text/javascript');
      }
      return makeTempBlobUrl([`${workerPatch}${relFix}\nimportScripts(${JSON.stringify(absUrl)});\n`], 'text/javascript');
    };

    const rewriteWorkerScript = (rawUrl, options) => {
      const url = String(rawUrl);
      if (url.startsWith('blob:') && blobRegistry.has(url)) {
        const origBlob = blobRegistry.get(url);
        return makeTempBlobUrl([`${workerPatch}\n`, origBlob], origBlob.type);
      }
      const head = /^data:(?:text|application)\/(?:x-)?(?:javascript|ecmascript)([^,]*),/i.exec(url);
      if (head) {
        const rest = url.slice(head[0].length);
        return /;base64/i.test(head[1])
          ? head[0] + btoa(workerPatch + '\n' + atob(decodeURIComponent(rest)))
          : head[0] + encodeURIComponent(workerPatch + '\n') + rest;
      }
      if (!cfg.nativeNetWorkers && !metaCspBlocksBlobWorkers()) {
        const resolved = new OriginalURL(url, document.baseURI);
        if ((resolved.protocol === 'http:' || resolved.protocol === 'https:') && resolved.origin === window.location.origin) {
          const isModule = Boolean(options && options.type === 'module');
          return buildNetworkBootstrap(resolved.href, isModule);
        }
      }
      return null;
    };

    for (const ctorName of ['Worker', 'SharedWorker']) {
      const OriginalCtor = window[ctorName];
      if (typeof OriginalCtor !== 'function') continue;
      const WrappedCtor = function(scriptURL, options) {
        if (!new.target) return OriginalCtor.apply(this, arguments);
        const args = Array.prototype.slice.call(arguments);
        try {
          const nextUrl = rewriteWorkerScript(args[0], args[1]);
          if (nextUrl) args[0] = nextUrl;
        } catch (_) {}
        return Reflect.construct(OriginalCtor, args, new.target === WrappedCtor ? OriginalCtor : new.target);
      };
      try {
        Object.setPrototypeOf(WrappedCtor, OriginalCtor);
        WrappedCtor.prototype = OriginalCtor.prototype;
        Object.defineProperty(WrappedCtor, 'length', { value: OriginalCtor.length, configurable: true });
        mark(WrappedCtor, ctorName, ctorName);
        Object.defineProperty(window, ctorName, { value: WrappedCtor, configurable: true, writable: true });
        Object.defineProperty(OriginalCtor.prototype, 'constructor', { value: WrappedCtor, configurable: true, writable: true });
      } catch (_) {}
    }
  }
})();
"""


def _build_worker_cfg(
    profile: dict[str, Any],
    *,
    native_net_workers: bool = False,
    native_font_filter: bool = False,
) -> dict[str, Any]:
    filled = ios_persona.with_defaults(profile)
    options = parse_fingerprint_options(filled)
    seed = filled.get("fingerprint_seed")
    return {
        "hc": int(filled.get("hardware_concurrency") or ios_persona.HARDWARE_CONCURRENCY),
        "noise": options.noise is not False and isinstance(seed, int),
        "seed": int(seed) if isinstance(seed, int) else None,
        "nativeNetWorkers": bool(native_net_workers),
        "nativeFontFilter": bool(native_font_filter),
    }


def worker_patch_bytes(
    profile: dict[str, Any],
    *,
    secret: str | None = None,
    native_net_workers: bool = False,
    native_font_filter: bool = False,
) -> bytes:
    wcfg = _build_worker_cfg(
        profile,
        native_net_workers=native_net_workers,
        native_font_filter=native_font_filter,
    )
    script = (
        _WORKER_TEMPLATE
        .replace("__WCFG__", json.dumps(wcfg))
        .replace("__WSECRET__", json.dumps(secret or ""))
    )
    return (" ".join(script.split()) + ";").encode("utf-8")


def patch_webkit_worker_source(source: bytes, profile: dict[str, Any]) -> bytes:
    patch = worker_patch_bytes(profile)
    strict = ios_persona._LEADING_STRICT.match(source)
    if not strict:
        return patch + source
    end = strict.end()
    separator = b"" if source[:end].rstrip().endswith(b";") else b";"
    return source[:end] + separator + patch + source[end:]


def init_script(
    profile: dict[str, Any],
    *,
    has_proxy: bool = False,
    same_window_links: bool = False,
    secret: str | None = None,
    native_net_workers: bool = False,
    native_font_filter: bool = False,
) -> str:
    filled = ios_persona.with_defaults(profile)
    options = parse_fingerprint_options(filled)
    seed = filled.get("fingerprint_seed")
    effective_secret = secret or secrets.token_hex(16)
    cfg = {
        "width": int(filled["screen_width"]),
        "height": int(filled["screen_height"]),
        "hc": int(filled.get("hardware_concurrency") or ios_persona.HARDWARE_CONCURRENCY),
        "maxTouchPoints": ios_persona.MAX_TOUCH_POINTS,
        "hasProxy": bool(has_proxy or bool(filled.get("proxy")) or options.webrtc in {"proxy", "disable", "custom"}),
        "sameWindowLinks": bool(same_window_links),
        "noise": options.noise is not False and isinstance(seed, int),
        "seed": int(seed) if isinstance(seed, int) else None,
        "nativeNetWorkers": bool(native_net_workers),
        "nativeFontFilter": bool(native_font_filter),
    }
    patch_str = worker_patch_bytes(
        filled,
        secret=effective_secret,
        native_net_workers=native_net_workers,
        native_font_filter=native_font_filter,
    ).decode("utf-8")
    return (
        _PAGE_TEMPLATE
        .replace("__CONFIG__", json.dumps(cfg))
        .replace("__SECRET__", json.dumps(effective_secret))
        .replace("__WORKER_PATCH__", json.dumps(patch_str))
    )


async def install_worker_route(context: Any, profile: dict[str, Any]) -> None:
    """No-op kept for API compatibility.

    HTTP/HTTPS DedicatedWorkers, Module Workers, SharedWorkers, and ServiceWorkers
    are patched natively inside ``com.apple.WebKit.Networking.xpc`` via
    ``WKNetworkSessionDelegate`` (keeping 100% of fetches on Apple's CoreTLS/Safari
    stack with authentic ``Sec-Fetch-Dest``, ``Referer``, ``self.location``, and
    ``CSP: worker-src 'self'`` compatibility), while Blob and ``data:`` workers are
    patched in ``_PAGE_TEMPLATE`` / ``_WORKER_TEMPLATE``.
    """
    _ = (context, profile)


async def launch_webkit_ios_context(
    *,
    profile: dict[str, Any],
    user_data_dir: Path,
    headless: bool,
    browser_proxy: str | None,
    locale: str | None,
    timezone: str | None,
    geo_coords: dict[str, float] | None,
    geo_mode: str,
    profile_cookies: list[dict[str, Any]],
    startup_urls: list[str],
    start_page_url: str | None = None,
    humanize: bool = False,
    human_preset: str = "default",
    on_all_windows_closed: Callable[[], Any] | None = None,
) -> Any:
    """Launch a persistent Apple WebKit iPhone context and configure its tabs."""
    from playwright.async_api import async_playwright

    _ = (humanize, human_preset)  # CDP-only cloakbrowser.human.patch_context_async must never run on WebKit.
    webkit_bin_dir = await ensure_webkit_installed()
    activate_playwright_browsers_path()

    effective_ua = resolve_webkit_user_agent(profile)
    filled = ios_persona.with_defaults(profile)
    filled["user_agent"] = effective_ua
    width = int(filled["screen_width"])
    height = int(filled["screen_height"])
    dpr = ios_persona.pixel_ratio(filled)
    webkit_dir = Path(user_data_dir) / WEBKIT_DATA_SUBDIR
    webkit_dir.mkdir(parents=True, exist_ok=True)

    launch_secret = secrets.token_hex(16)
    kwargs: dict[str, Any] = {
        "headless": headless,
        "viewport": {"width": width, "height": height},
        "screen": {"width": width, "height": height},
        "device_scale_factor": dpr,
        "is_mobile": True,
        "has_touch": True,
        "user_agent": effective_ua,
    }
    native_tabs_active = False
    native_xpc_active = False
    if sys.platform == "darwin":
        pw_bin = webkit_bin_dir / "Playwright.app" / "Contents" / "MacOS" / "Playwright"
        dylib = ensure_macos_tabs_dylib(target_binary=pw_bin if pw_bin.is_file() else None)
        if dylib is not None:
            raw_worker_patch = worker_patch_bytes(
                filled,
                secret=launch_secret,
                native_net_workers=True,
                native_font_filter=True,
            )
            patch_cache = webkit_dir / WORKER_PATCH_CACHE_FILENAME
            patch_cache.write_bytes(raw_worker_patch)
            patch_b64 = base64.b64encode(raw_worker_patch).decode("ascii")
            launcher = _write_macos_headed_launcher(
                webkit_dir=webkit_dir,
                webkit_bin_dir=webkit_bin_dir,
                dylib_path=dylib,
                profile_name=str(filled.get("name") or "iPhone"),
                start_url=str(start_page_url or (startup_urls[0] if startup_urls else "about:blank")),
                base_width=width,
                base_height=height,
                locale=locale,
                worker_patch_file=patch_cache,
                worker_patch_b64=patch_b64,
                headless=headless,
            )
            if launcher is not None:
                kwargs["executable_path"] = str(launcher)
                native_xpc_active = True
                native_tabs_active = not headless
    if "executable_path" not in kwargs and sys.platform != "win32" and (webkit_bin_dir / "pw_run.sh").is_file():
        kwargs["executable_path"] = str(webkit_bin_dir / "pw_run.sh")

    # When native XPC AppleLanguages injection is active, omit Playwright's `locale`
    # option so Playwright does not inject page-only Accept-Language custom headers
    # (which skip CORS OPTIONS preflights, shift H2 header order from 10th to 8th,
    # and cause ja-JP/ru-RU wire-vs-JS tearing).
    if locale and not native_xpc_active:
        kwargs["locale"] = locale
    if timezone:
        kwargs["timezone_id"] = timezone
    color_scheme = filled.get("color_scheme")
    if color_scheme in {"light", "dark", "no-preference"}:
        kwargs["color_scheme"] = color_scheme
    if browser_proxy:
        kwargs["proxy"] = {"server": browser_proxy, "bypass": "127.0.0.1,localhost,[::1]"}
    if geo_mode == "ip" and geo_coords:
        kwargs["geolocation"] = geo_coords
        kwargs["permissions"] = ["geolocation"]
    elif geo_mode == "block":
        kwargs["permissions"] = []

    pw = await async_playwright().start()
    context: Any | None = None
    closing = False
    try:
        context = await pw.webkit.launch_persistent_context(str(webkit_dir), **kwargs)
        script = init_script(
            filled,
            has_proxy=bool(browser_proxy),
            same_window_links=(not headless and not native_tabs_active),
            secret=launch_secret,
            native_net_workers=native_xpc_active,
            native_font_filter=native_xpc_active,
        )
        await context.add_init_script(script)
        await install_worker_route(context, filled)
        effective_webkit_locale: str | None = None
        for existing_page in list(context.pages):
            with suppress(Exception):
                await existing_page.evaluate(script)
                if not effective_webkit_locale:
                    lang = await existing_page.evaluate("navigator.language")
                    if isinstance(lang, str) and lang.strip():
                        effective_webkit_locale = lang.strip()
        if not effective_webkit_locale and locale:
            temp_page = None
            try:
                temp_page = await context.new_page()
                lang = await temp_page.evaluate("navigator.language")
                if isinstance(lang, str) and lang.strip():
                    effective_webkit_locale = lang.strip()
            except Exception:
                pass
            finally:
                if temp_page is not None and headless:
                    with suppress(Exception):
                        await temp_page.close()
        context._cloak_effective_locale = effective_webkit_locale or locale
        context._cloak_effective_user_agent = effective_ua

        if profile_cookies:
            hash_file = webkit_dir / IMPORTED_COOKIES_HASH_FILENAME
            cookie_db = webkit_dir / "cookie.db"
            payload_hash = _cookies_payload_sha256(profile_cookies)
            prev_hash = ""
            if hash_file.is_file():
                with suppress(Exception):
                    prev_hash = hash_file.read_text(encoding="utf-8").strip()
            has_live_cookie_db = cookie_db.is_file() and cookie_db.stat().st_size > 16
            if payload_hash != prev_hash or not has_live_cookie_db:
                try:
                    await context.add_cookies(profile_cookies)
                    with suppress(Exception):
                        hash_file.write_text(payload_hash, encoding="utf-8")
                except Exception as exc:
                    logger.warning("WebKit cookie import failed for %s: %s", filled.get("id"), exc)

        # Restore open tabs from the previous headed session (or open initial startup URLs).
        if not headless:
            restored_urls, restored_active_idx = load_saved_session_tabs(webkit_dir, start_page_url)
            initial_urls = restored_urls if restored_urls else list(startup_urls or [])
            focus_idx = restored_active_idx if restored_urls else 0
            if initial_urls:
                context._cloak_restoring_session = True
                context._cloak_restored_session = bool(restored_urls)
                pages = list(context.pages)
                tab_pages: list[Any] = []
                for idx, url in enumerate(initial_urls):
                    pg = pages[0] if (idx == 0 and pages) else await context.new_page()
                    pg._cloak_target_url = url
                    pg._cloak_restored_tab = True
                    tab_pages.append(pg)
                focus_idx = max(0, min(len(tab_pages) - 1, focus_idx))
                with suppress(Exception):
                    await tab_pages[focus_idx].bring_to_front()

                async def _nav_tab(target_page: Any, target_url: str) -> None:
                    try:
                        await target_page.goto(target_url, wait_until="domcontentloaded", timeout=15_000)
                    except Exception as exc:
                        logger.debug("WebKit tab URL %s load warning: %s", target_url, exc)

                nav_tasks = [asyncio.create_task(_nav_tab(pg, url)) for pg, url in zip(tab_pages, initial_urls)]
                context._cloak_restore_tasks = nav_tasks

                async def _clear_restoring_when_done() -> None:
                    with suppress(Exception):
                        await asyncio.gather(*nav_tasks, return_exceptions=True)
                    if context is not None:
                        context._cloak_restoring_session = False

                asyncio.create_task(_clear_restoring_when_done())
                await asyncio.wait(nav_tasks, timeout=3.0)
                with suppress(Exception):
                    await tab_pages[focus_idx].bring_to_front()

        # macOS keeps Playwright.app running with 0 windows after the user closes the
        # last tab; detect empty context.pages and trigger clean profile shutdown.
        if not headless and on_all_windows_closed is not None:
            watch_tasks: set[asyncio.Task[Any]] = set()

            async def _check_last_window_closed() -> None:
                await asyncio.sleep(0.25)
                if closing or context is None:
                    return
                if len(context.pages) == 0:
                    res = on_all_windows_closed()
                    if asyncio.iscoroutine(res):
                        await res

            def _attach_page_close(page: Any) -> None:
                def _on_close(*_: Any) -> None:
                    if closing:
                        return
                    t = asyncio.create_task(_check_last_window_closed())
                    watch_tasks.add(t)
                    t.add_done_callback(watch_tasks.discard)

                page.on("close", _on_close)

            context.on("page", _attach_page_close)
            for pg in list(context.pages):
                _attach_page_close(pg)
    except BaseException:
        if context is not None:
            with suppress(Exception):
                await context.close()
        with suppress(Exception):
            await pw.stop()
        raise

    original_close = context.close

    async def close_with_cleanup(*, reason: str | None = None) -> None:
        nonlocal closing
        if closing:
            return
        if not headless and context is not None:
            with suppress(Exception):
                save_session_tabs_from_context(context, webkit_dir, start_page_url)
        closing = True
        try:
            if reason is None:
                await original_close()
            else:
                await original_close(reason=reason)
        except Exception as exc:
            logger.debug("WebKit context close failed: %s", exc)
        finally:
            with suppress(Exception):
                await pw.stop()

    context.close = close_with_cleanup
    context._cloak_playwright = pw
    return context
