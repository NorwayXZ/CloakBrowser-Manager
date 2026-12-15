"""Real Apple WebKit (JavaScriptCore + Safari stack) runtime for iOS iPhone profiles.

Unlike the Chromium-based look in ``ios_persona``, this engine runs genuine
Apple WebKit + JavaScriptCore on macOS:

* Real JSC engine intrinsics (``eval.toString().length === 37``, JSC stack frames,
  JSC math/regex/Intl semantics, ``GestureEvent``, ``TouchEvent``, no V8 tells).
* Real Apple WebKit Metal GPU strings (``Apple Inc.`` / ``Apple GPU``) natively.
* Real mobile viewport, CSS ``device-width``/``device-height`` media queries,
  ``pointer: coarse``, ``hover: none`` and touch events across frames.
* Real WebKit ICU ``timezone_id`` and ``locale`` across main frame, iframes and
  Workers, plus native HTTP/SOCKS5 proxy routing.
* A JSC-native init script (matching JSC's multi-line ``[native code]`` format
  and exact DOM ``TypeError`` messages) removes the remaining macOS-desktop /
  Playwright-automation tells: ``navigator.webdriver -> false``, ``delete window.safari``,
  ``navigator.platform -> 'iPhone'``, ``maxTouchPoints -> 5``, ``pdfViewerEnabled -> false``,
  empty ``PluginArray``/``MimeTypeArray``, phone ``outerHeight``, Worker parity,
  proxy WebRTC STUN suppression, and optional per-seed Canvas/Audio micro-noise.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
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

logger = logging.getLogger("cloakbrowser.manager.webkit_ios")

ENGINE = "webkit"
WEBKIT_DATA_SUBDIR = "webkit-data"
SESSION_TABS_FILENAME = "session_tabs.json"
START_PAGE_TOKEN = "__CLOAK_START_PAGE__"
_INSTALL_LOCK = asyncio.Lock()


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
    return host in {"127.0.0.1", "localhost"} and path.startswith("/profile/") and path.endswith("/start")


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


def webkit_bundle_meta() -> dict[str, str]:
    """Expected WebKit revision and version from the bundled Playwright driver."""
    try:
        from playwright._impl._driver import compute_driver_executable

        _, cli_js = compute_driver_executable()
        browsers_json = Path(cli_js).parent / "browsers.json"
        data = json.loads(browsers_json.read_text(encoding="utf-8"))
        entry = next((b for b in data.get("browsers", []) if b.get("name") == "webkit"), None)
        if not entry:
            return {"revision": "", "version": ""}
        rev = str(entry.get("revision") or "")
        overrides = entry.get("revisionOverrides") or {}
        if sys.platform == "darwin":
            mac_major = platform.mac_ver()[0].split(".", 1)[0]
            if mac_major == "14":
                key = "mac14-arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "mac14"
                rev = str(overrides.get(key) or rev)
        return {"revision": rev, "version": str(entry.get("browserVersion") or "")}
    except Exception:
        return {"revision": "", "version": ""}


def installed_webkit_dir() -> Path | None:
    cache = playwright_browsers_cache_dir()
    meta = webkit_bundle_meta()
    rev = meta.get("revision")
    if rev:
        target = cache / f"webkit-{rev}"
        if (target / "INSTALLATION_COMPLETE").exists():
            return target
    if cache.is_dir():
        for candidate in sorted(cache.glob("webkit-*"), reverse=True):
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
    cache = activate_playwright_browsers_path()
    existing = installed_webkit_dir()
    if existing is not None:
        return existing

    from playwright._impl._driver import compute_driver_executable, get_driver_env

    driver_node, driver_cli = compute_driver_executable()
    driver_env = {**get_driver_env(), "PLAYWRIGHT_BROWSERS_PATH": str(cache)}
    logger.info("Apple WebKit runtime not yet cached; installing via bundled Playwright driver into %s...", cache)
    completed = subprocess.run(
        [str(driver_node), str(driver_cli), "install", "webkit"],
        env=driver_env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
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


def ensure_macos_tabs_dylib() -> Path | None:
    """Locate the bundled macOS titlebar-tab dylib, or compile it once in dev mode."""
    if sys.platform != "darwin":
        return None

    meipass = getattr(sys, "_MEIPASS", None)
    candidates: list[Path] = []
    if meipass:
        candidates.append(Path(meipass) / "backend" / "libcloak_webkit_tabs.dylib")
    here = Path(__file__).resolve().parent
    candidates.append(here / "libcloak_webkit_tabs.dylib")
    candidates.append(here.parent / "build" / "macos" / "libcloak_webkit_tabs.dylib")

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    src = here.parent / "packaging" / "macos" / "webkit_tabs.m"
    if not src.is_file():
        return None
    out = playwright_browsers_cache_dir() / "libcloak_webkit_tabs.dylib"
    try:
        if not out.is_file() or out.stat().st_mtime < src.stat().st_mtime:
            out.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [
                    "clang", "-O2", "-fobjc-arc", "-dynamiclib",
                    "-framework", "Cocoa", "-framework", "WebKit",
                    "-mmacosx-version-min=11.0",
                    str(src), "-o", str(out),
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            subprocess.run(["codesign", "--force", "--sign", "-", str(out)], check=True, capture_output=True, timeout=10)
        return out
    except Exception as exc:
        logger.debug("Could not compile macOS WebKit tab bar dylib: %s", exc)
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
) -> Path | None:
    pw_bin = webkit_bin_dir / "Playwright.app" / "Contents" / "MacOS" / "Playwright"
    if not pw_bin.is_file():
        return None
    launcher = webkit_dir / "launch_webkit_ui.sh"
    origin_file = webkit_dir / "window_origin.txt"
    tabs_file = webkit_dir / SESSION_TABS_FILENAME
    script = (
        "#!/bin/bash\n"
        f"export CLOAK_PROFILE_NAME={shlex.quote(profile_name or 'iPhone')}\n"
        f"export CLOAK_START_URL={shlex.quote(start_url or 'about:blank')}\n"
        f"export CLOAK_ORIGIN_FILE={shlex.quote(str(origin_file))}\n"
        f"export CLOAK_TABS_FILE={shlex.quote(str(tabs_file))}\n"
        f"export CLOAK_BASE_WIDTH={int(base_width)}\n"
        f"export CLOAK_BASE_HEIGHT={int(base_height)}\n"
        f"export DYLD_FRAMEWORK_PATH={shlex.quote(str(webkit_bin_dir))}\n"
        f"export DYLD_LIBRARY_PATH={shlex.quote(str(webkit_bin_dir))}\n"
        f"export DYLD_INSERT_LIBRARIES={shlex.quote(str(dylib_path))}\n"
        f"exec {shlex.quote(str(pw_bin))} \"$@\"\n"
    )
    launcher.write_text(script, encoding="utf-8")
    launcher.chmod(0o755)
    return launcher


# ── JSC-native iPhone Safari Stealth & Coherence Script ──────────────────────

_WORKER_TEMPLATE = r"""
(() => {
  'use strict';
  if (typeof WorkerNavigator !== 'function') return;
  const hc = __HC__;
  const nativeToString = Function.prototype.toString;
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
      if (typeof this === 'function' && sharedMap.has(this)) return sharedMap.get(this);
      return nativeToString.call(this);
    }
  }.toString, 'toString', 'toString');
  try {
    Object.defineProperty(Function.prototype, 'toString', {
      value: patchedToString, configurable: true, writable: true, enumerable: false,
    });
  } catch (_) {}

  const patchWorkerGetter = (prop, getVal) => {
    try {
      const desc = Object.getOwnPropertyDescriptor(WorkerNavigator.prototype, prop);
      if (!desc || !desc.get) return;
      const origGet = desc.get;
      const getter = mark(Object.getOwnPropertyDescriptor({
        get [prop]() {
          if (!(this instanceof WorkerNavigator)) return origGet.call(this);
          return getVal.call(this);
        }
      }, prop).get, prop, `get ${prop}`);
      Object.defineProperty(WorkerNavigator.prototype, prop, {
        get: getter, enumerable: desc.enumerable, configurable: desc.configurable,
      });
    } catch (_) {}
  };

  patchWorkerGetter('platform', () => 'iPhone');
  patchWorkerGetter('hardwareConcurrency', () => hc);
  patchWorkerGetter('webdriver', () => false);
})();
"""

_PAGE_TEMPLATE = r"""
(() => {
  'use strict';
  const cfg = __CONFIG__;
  const SECRET = __SECRET__;
  const workerPatch = __WORKER_PATCH__;

  // Share one WeakMap across same-origin frames (via unforgeable per-launch SECRET)
  // so fresh phantom iframes calling iframe.Function.prototype.toString.call(fn)
  // see exact JSC [native code] sources without exposing any global property.
  const nativeToString = Function.prototype.toString;
  let sharedMap = null;
  for (const host of [window.top, window.parent]) {
    try {
      if (host && host !== window) {
        const res = host.Function.prototype.toString.call(nativeToString, SECRET);
        if (res && typeof res.get === 'function' && typeof res.set === 'function') {
          sharedMap = res;
          break;
        }
      }
    } catch (_) {}
  }
  if (!sharedMap) sharedMap = new WeakMap();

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
      if (arguments.length === 1 && arguments[0] === SECRET) return sharedMap;
      if (typeof this === 'function' && sharedMap.has(this)) return sharedMap.get(this);
      return nativeToString.call(this);
    }
  }.toString, 'toString', 'toString');
  try {
    Object.defineProperty(Function.prototype, 'toString', {
      value: patchedToString, configurable: true, writable: true, enumerable: false,
    });
  } catch (_) {}

  // Concise getters/methods have no .prototype descriptor and delegate invalid
  // receivers back to WebKit's original C++ accessor for exact TypeError & stack depth.
  const patchGetter = (Proto, Ctor, prop, getVal) => {
    try {
      const desc = Object.getOwnPropertyDescriptor(Proto, prop);
      if (!desc || !desc.get) return;
      const origGet = desc.get;
      const getter = mark(Object.getOwnPropertyDescriptor({
        get [prop]() {
          if (!(this instanceof Ctor)) return origGet.call(this);
          return getVal.call(this);
        }
      }, prop).get, prop, `get ${prop}`);
      Object.defineProperty(Proto, prop, {
        get: getter, enumerable: desc.enumerable, configurable: desc.configurable,
      });
    } catch (_) {}
  };

  const patchMethod = (Proto, Ctor, prop, impl) => {
    try {
      const desc = Object.getOwnPropertyDescriptor(Proto, prop);
      if (!desc || typeof desc.value !== 'function') return;
      const origFn = desc.value;
      const fn = mark({
        [prop]() {
          if (!(this instanceof Ctor)) return origFn.apply(this, arguments);
          return impl.apply(this, arguments);
        }
      }[prop], prop, prop);
      Object.defineProperty(Proto, prop, {
        value: fn, writable: desc.writable, enumerable: desc.enumerable, configurable: desc.configurable,
      });
    } catch (_) {}
  };

  // Desktop macOS Safari exposes window.safari; iOS Mobile Safari does not.
  try { delete window.safari; } catch (_) {}

  // iOS Mobile Safari reports 0 plugins and 0 mimeTypes on real PluginArray / MimeTypeArray
  // prototypes (no ES6 Proxy so Object.getOwnPropertyNames & spread never trip Proxy invariants).
  if (typeof PluginArray === 'function' && typeof MimeTypeArray === 'function' && typeof Navigator === 'function') {
    try {
      const emptyIter = mark({ *[Symbol.iterator]() {} }[Symbol.iterator], '[Symbol.iterator]', '[Symbol.iterator]');
      patchGetter(PluginArray.prototype, PluginArray, 'length', () => 0);
      patchMethod(PluginArray.prototype, PluginArray, 'item', (index) => null);
      patchMethod(PluginArray.prototype, PluginArray, 'namedItem', (name) => null);
      patchMethod(PluginArray.prototype, PluginArray, 'refresh', () => undefined);
      Object.defineProperty(PluginArray.prototype, Symbol.iterator, {
        value: emptyIter, writable: true, enumerable: false, configurable: true,
      });

      patchGetter(MimeTypeArray.prototype, MimeTypeArray, 'length', () => 0);
      patchMethod(MimeTypeArray.prototype, MimeTypeArray, 'item', (index) => null);
      patchMethod(MimeTypeArray.prototype, MimeTypeArray, 'namedItem', (name) => null);
      Object.defineProperty(MimeTypeArray.prototype, Symbol.iterator, {
        value: emptyIter, writable: true, enumerable: false, configurable: true,
      });

      const emptyPlugins = Object.create(PluginArray.prototype);
      const emptyMimeTypes = Object.create(MimeTypeArray.prototype);
      patchGetter(Navigator.prototype, Navigator, 'plugins', () => emptyPlugins);
      patchGetter(Navigator.prototype, Navigator, 'mimeTypes', () => emptyMimeTypes);
    } catch (_) {}
  }

  if (typeof Navigator === 'function') {
    patchGetter(Navigator.prototype, Navigator, 'webdriver', () => false);
    patchGetter(Navigator.prototype, Navigator, 'platform', () => 'iPhone');
    patchGetter(Navigator.prototype, Navigator, 'maxTouchPoints', () => cfg.maxTouchPoints);
    patchGetter(Navigator.prototype, Navigator, 'hardwareConcurrency', () => cfg.hc);
    patchGetter(Navigator.prototype, Navigator, 'pdfViewerEnabled', () => false);
  }

  // Real iOS Safari always reports phone screen geometry for outerWidth/outerHeight
  // (even when the macOS host window is zoomed down to 85%) and 0 for desktop screenX/screenY.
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
              if (!(this instanceof Window)) return origGet.call(this);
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
  // objects passed to console.debug/log/dir/table (triggering FingerprintJS developer_tools: true).
  // Sanitize non-primitive arguments before forwarding to WebKit's native console methods.
  if (typeof console === 'object' && console !== null) {
    for (const name of ['debug', 'log', 'info', 'dir', 'dirxml', 'table', 'trace', 'group', 'groupCollapsed']) {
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

  // Playwright's macOS WebKit MiniBrowser has no multi-tab bar, so <a target="_blank"> spawns
  // extra floating windows. Keep normal unmodified taps inside the single phone window.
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

  // Prevent unproxied UDP STUN leaks when the profile routes through a proxy.
  if (cfg.hasProxy && typeof RTCPeerConnection === 'function') {
    const OrigRTC = RTCPeerConnection;
    const stripStun = (rtcCfg) => {
      if (!rtcCfg || typeof rtcCfg !== 'object' || !Array.isArray(rtcCfg.iceServers)) return rtcCfg;
      const filtered = [];
      for (const srv of rtcCfg.iceServers) {
        if (!srv || typeof srv !== 'object') continue;
        const raw = srv.urls ?? srv.url;
        const list = (Array.isArray(raw) ? raw : raw ? [raw] : []).filter(
          (u) => typeof u === 'string' && !/^\s*stuns?:/i.test(u)
        );
        if (list.length > 0) filtered.push({ ...srv, urls: list });
      }
      return { ...rtcCfg, iceServers: filtered };
    };
    const WrappedRTC = function RTCPeerConnection() {
      if (!new.target) return OrigRTC.apply(this, arguments);
      const args = Array.prototype.slice.call(arguments);
      if (args.length > 0) args[0] = stripStun(args[0]);
      return Reflect.construct(OrigRTC, args, new.target === WrappedRTC ? OrigRTC : new.target);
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
    } catch (_) {}
  }

  // Deterministic per-seed Canvas & OfflineAudioContext micro-noise so multiple iPhone profiles do not link.
  if (cfg.noise && typeof cfg.seed === 'number') {
    const seed0 = (cfg.seed >>> 0) || 1;
    const prng = (idx) => {
      let t = (seed0 + Math.imul(idx >>> 0, 0x9E3779B1)) >>> 0;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0);
    };

    if (typeof CanvasRenderingContext2D === 'function' && typeof HTMLCanvasElement === 'function') {
      const origGetImageData = CanvasRenderingContext2D.prototype.getImageData;
      const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
      const origToBlob = HTMLCanvasElement.prototype.toBlob;

      const nudgePixels = (data, width, height) => {
        const len = data.length;
        if (len < 64 || width < 4 || height < 4) return;
        const stride = width * 4;
        for (let y = 1; y < height - 1; y += 3) {
          for (let x = 1; x < width - 1; x += 5) {
            const i = y * stride + x * 4;
            if (data[i + 3] === 0) continue;
            // Only touch edge pixels where neighbours already differ (never flat fills).
            if (data[i] === data[i - 4] && data[i + 1] === data[i - 3] && data[i + 2] === data[i - 2]) continue;
            const r = prng(i);
            if ((r & 7) !== 0) continue;
            const ch = (r >>> 3) % 3;
            const delta = (r & 64) ? 1 : -1;
            const next = data[i + ch] + delta;
            if (next >= 0 && next <= 255) data[i + ch] = next;
          }
        }
      };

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
          nudgePixels(img.data, canvas.width, canvas.height);
          copyCtx.putImageData(img, 0, 0);
          return copy;
        } catch (_) {
          return null;
        }
      };

      patchMethod(CanvasRenderingContext2D.prototype, CanvasRenderingContext2D, 'getImageData', function(sx, sy, sw, sh) {
        const img = origGetImageData.apply(this, arguments);
        try { nudgePixels(img.data, img.width, img.height); } catch (_) {}
        return img;
      });
      patchMethod(HTMLCanvasElement.prototype, HTMLCanvasElement, 'toDataURL', function() {
        const noisy = cloneNoisyCanvas(this);
        return origToDataURL.apply(noisy || this, arguments);
      });
      patchMethod(HTMLCanvasElement.prototype, HTMLCanvasElement, 'toBlob', function(callback) {
        const noisy = cloneNoisyCanvas(this);
        return origToBlob.apply(noisy || this, arguments);
      });
    }

    // Nudge rendered OfflineAudioContext buffers once on completion so AudioBuffer.getChannelData
    // and AudioBuffer.copyFromChannel remain 100% native and sample-identical.
    const OAC = window.OfflineAudioContext || window.webkitOfflineAudioContext;
    if (typeof OAC === 'function' && OAC.prototype && typeof OAC.prototype.startRendering === 'function') {
      const origStart = OAC.prototype.startRendering;
      patchMethod(OAC.prototype, OAC, 'startRendering', function() {
        return origStart.apply(this, arguments).then((buf) => {
          try {
            const eps = ((seed0 % 97) - 48) * 1e-8;
            for (let ch = 0; ch < buf.numberOfChannels; ch++) {
              const arr = buf.getChannelData(ch);
              for (let i = 0; i < arr.length; i += 13) {
                if (arr[i] !== 0) arr[i] += eps * (((prng(i + ch * 997) & 1) === 0) ? 1 : -1);
              }
            }
          } catch (_) {}
          return buf;
        });
      });
    }
  }

  // Workers (network URLs, Blob URLs with or without MIME type, and data: URLs) receive the
  // JSC WorkerNavigator patch while keeping window.Blob 100% native (zero blob.text() leak)
  // and keeping all HTTP worker script fetches on WebKit's native CoreTLS network stack.
  if (typeof Blob === 'function' && typeof URL === 'function' && typeof Worker === 'function') {
    const OriginalBlob = Blob;
    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const blobRegistry = new Map();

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
      const u = origCreateObjectURL.call(URL, b);
      setTimeout(() => { try { origRevokeObjectURL.call(URL, u); } catch (_) {} }, 5000);
      return u;
    };

    const buildNetworkBootstrap = (absUrl, isModule) => {
      if (isModule) {
        return makeTempBlobUrl([`${workerPatch}\nimport ${JSON.stringify(absUrl)};\n`], 'text/javascript');
      }
      const relFix = `(() => { const __b = ${JSON.stringify(absUrl)}; if (typeof importScripts === 'function') { const __ois = importScripts; self.importScripts = function(...urls) { return __ois(...urls.map(u => new URL(String(u), __b).href)); }; } if (typeof fetch === 'function') { const __of = fetch; self.fetch = function(input, init) { if (typeof input === 'string') { try { input = new URL(input, __b).href; } catch (_) {} } return __of.call(this, input, init); }; } })();`;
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
      const resolved = new URL(url, document.baseURI);
      if ((resolved.protocol === 'http:' || resolved.protocol === 'https:') && resolved.origin === window.location.origin) {
        const isModule = Boolean(options && options.type === 'module');
        return buildNetworkBootstrap(resolved.href, isModule);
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


def worker_patch_bytes(profile: dict[str, Any]) -> bytes:
    hc = int(profile.get("hardware_concurrency") or ios_persona.HARDWARE_CONCURRENCY)
    script = _WORKER_TEMPLATE.replace("__HC__", str(hc))
    return (" ".join(script.split()) + ";").encode("utf-8")


def patch_webkit_worker_source(source: bytes, profile: dict[str, Any]) -> bytes:
    patch = worker_patch_bytes(profile)
    strict = ios_persona._LEADING_STRICT.match(source)
    if not strict:
        return patch + source
    end = strict.end()
    separator = b"" if source[:end].rstrip().endswith(b";") else b";"
    return source[:end] + separator + patch + source[end:]


def init_script(profile: dict[str, Any], *, has_proxy: bool = False, same_window_links: bool = False) -> str:
    filled = ios_persona.with_defaults(profile)
    options = parse_fingerprint_options(filled)
    seed = filled.get("fingerprint_seed")
    cfg = {
        "width": int(filled["screen_width"]),
        "height": int(filled["screen_height"]),
        "hc": int(filled.get("hardware_concurrency") or ios_persona.HARDWARE_CONCURRENCY),
        "maxTouchPoints": ios_persona.MAX_TOUCH_POINTS,
        "hasProxy": bool(has_proxy),
        "sameWindowLinks": bool(same_window_links),
        "noise": options.noise is not False and isinstance(seed, int),
        "seed": int(seed) if isinstance(seed, int) else None,
    }
    patch_str = worker_patch_bytes(filled).decode("utf-8")
    secret = secrets.token_hex(16)
    return (
        _PAGE_TEMPLATE
        .replace("__CONFIG__", json.dumps(cfg))
        .replace("__SECRET__", json.dumps(secret))
        .replace("__WORKER_PATCH__", json.dumps(patch_str))
    )


async def install_worker_route(context: Any, profile: dict[str, Any]) -> None:
    """No-op kept for API compatibility.

    Same-origin HTTP, Blob, and data: Workers are now bootstrapped directly inside
    ``_PAGE_TEMPLATE`` via ``importScripts`` / module ``import``, keeping 100% of
    network requests on Apple WebKit's native CoreTLS/Safari stack instead of
    Playwright's Node.js ``route.fetch()`` OpenSSL client.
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

    webkit_bin_dir = await ensure_webkit_installed()
    activate_playwright_browsers_path()
    filled = ios_persona.with_defaults(profile)
    width = int(filled["screen_width"])
    height = int(filled["screen_height"])
    dpr = ios_persona.pixel_ratio(filled)
    ua = str(filled.get("user_agent") or ios_persona.USER_AGENT)
    webkit_dir = Path(user_data_dir) / WEBKIT_DATA_SUBDIR
    webkit_dir.mkdir(parents=True, exist_ok=True)

    kwargs: dict[str, Any] = {
        "headless": headless,
        "viewport": {"width": width, "height": height},
        "screen": {"width": width, "height": height},
        "device_scale_factor": dpr,
        "is_mobile": True,
        "has_touch": True,
        "user_agent": ua,
    }
    native_tabs_active = False
    if not headless and sys.platform == "darwin":
        dylib = ensure_macos_tabs_dylib()
        if dylib is not None:
            launcher = _write_macos_headed_launcher(
                webkit_dir=webkit_dir,
                webkit_bin_dir=webkit_bin_dir,
                dylib_path=dylib,
                profile_name=str(filled.get("name") or "iPhone"),
                start_url=str(start_page_url or (startup_urls[0] if startup_urls else "about:blank")),
                base_width=width,
                base_height=height,
            )
            if launcher is not None:
                kwargs["executable_path"] = str(launcher)
                native_tabs_active = True
    if "executable_path" not in kwargs and sys.platform != "win32" and (webkit_bin_dir / "pw_run.sh").is_file():
        kwargs["executable_path"] = str(webkit_bin_dir / "pw_run.sh")
    if locale:
        kwargs["locale"] = locale
    if timezone:
        kwargs["timezone_id"] = timezone
    color_scheme = filled.get("color_scheme")
    if color_scheme in {"light", "dark", "no-preference"}:
        kwargs["color_scheme"] = color_scheme
    if browser_proxy:
        kwargs["proxy"] = {"server": browser_proxy, "bypass": "127.0.0.1,localhost"}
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
        script = init_script(filled, has_proxy=bool(browser_proxy), same_window_links=(not headless and not native_tabs_active))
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

        if profile_cookies:
            try:
                await context.add_cookies(profile_cookies)
            except Exception as exc:
                logger.warning("WebKit cookie import failed for %s: %s", filled.get("id"), exc)

        if humanize:
            try:
                from cloakbrowser.human import patch_context_async
                from cloakbrowser.human.config import resolve_config

                patch_context_async(context, resolve_config(human_preset))
            except Exception as exc:
                logger.debug("Humanize patch skipped for WebKit: %s", exc)

        # Restore open tabs from the previous headed session (or open initial startup URLs).
        if not headless:
            restored_urls, restored_active_idx = load_saved_session_tabs(webkit_dir, start_page_url)
            initial_urls = restored_urls if restored_urls else list(startup_urls or [])
            focus_idx = restored_active_idx if restored_urls else 0
            if initial_urls:
                pages = list(context.pages)
                tab_pages: list[Any] = []
                for idx, url in enumerate(initial_urls):
                    pg = pages[0] if (idx == 0 and pages) else await context.new_page()
                    pg._cloak_target_url = url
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
