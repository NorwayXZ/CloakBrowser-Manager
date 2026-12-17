"""Authoritative CloakBrowser wrapper and binary version information."""

from __future__ import annotations

import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .runtime import binary_matches_arch

logger = logging.getLogger(__name__)

_INSTALLED_KERNEL_RE = re.compile(r"^chromium-(\d+(?:\.\d+){3,4})(-pro)?$")
_LAST_VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,4}$")
_KERNEL_SCAN_CACHE: dict[tuple[str, bool], tuple[float, list[tuple[int, tuple[int, ...], str, Path]]]] = {}
_KERNEL_SCAN_TTL = 2.0
_LAST_VERSION_CACHE: dict[str, tuple[int, int, str | None]] = {}


@dataclass(frozen=True)
class CloakRuntimeInfo:
    wrapper_version: str | None
    configured_version: str
    effective_version: str
    platform: str | None
    binary_path: Path | None = None
    binary_version: str | None = None
    binary_verified: bool = False


def _configured_chromium_version() -> str:
    from cloakbrowser import config

    resolver = getattr(config, "get_chromium_version", None)
    if callable(resolver):
        return str(resolver())
    return str(config.CHROMIUM_VERSION)


def get_effective_chromium_version() -> str:
    """Return the selected update-marker version, not only the bundled default."""
    from cloakbrowser import config
    try:
        from cloakbrowser.license import resolve_license_key
    except ImportError:
        resolve_license_key = lambda: None  # type: ignore[assignment]

    resolver = getattr(config, "get_effective_version", None)
    if callable(resolver):
        try:
            resolved = resolver(pro=bool(resolve_license_key()))
        except TypeError:
            resolved = resolver()
        if resolved:
            return str(resolved)
    return _configured_chromium_version()


def _cached_binary_version(binary_path: Path) -> str | None:
    for parent in (binary_path, *binary_path.parents):
        if parent.name.startswith("chromium-"):
            return parent.name.removeprefix("chromium-") or None
    return None


def _version_core(version: str | None) -> str | None:
    """Drop the channel suffix Pro builds add to their cache folder ("-pro")."""
    if not version:
        return version
    return re.sub(r"-[A-Za-z]+$", "", version)


def inspect_cloak_runtime(*, ensure_binary: bool = False) -> CloakRuntimeInfo:
    import cloakbrowser
    from cloakbrowser import config

    configured = _configured_chromium_version()
    effective = get_effective_chromium_version()
    platform_resolver = getattr(config, "get_platform_tag", None)
    platform = str(platform_resolver()) if callable(platform_resolver) else None
    wrapper = getattr(cloakbrowser, "__version__", None)
    binary_path: Path | None = None
    binary_version: str | None = None
    binary_verified = False

    if ensure_binary:
        from cloakbrowser.download import ensure_binary as download_binary

        binary_path = Path(download_binary()).resolve()
        effective = get_effective_chromium_version()
        binary_version = _cached_binary_version(binary_path)
        file_ready = binary_path.is_file() and binary_path.stat().st_size > 0
        local_override = bool(os.environ.get("CLOAKBROWSER_BINARY_PATH"))
        version_matches = local_override or _version_core(binary_version) == _version_core(effective)
        binary_verified = file_ready and version_matches

    return CloakRuntimeInfo(
        wrapper_version=str(wrapper) if wrapper else None,
        configured_version=configured,
        effective_version=effective,
        platform=platform,
        binary_path=binary_path,
        binary_version=binary_version,
        binary_verified=binary_verified,
    )


def read_profile_last_version(user_data_dir: str | os.PathLike[str] | None) -> str | None:
    """Read Chromium's ``Last Version`` marker from an existing profile folder."""
    if not user_data_dir:
        return None
    marker = Path(user_data_dir) / "Last Version"
    key = os.fspath(marker)
    try:
        st = marker.stat()
    except OSError:
        _LAST_VERSION_CACHE.pop(key, None)
        return None
    cached = _LAST_VERSION_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    try:
        raw = marker.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    parsed = raw if _LAST_VERSION_RE.fullmatch(raw) else None
    _LAST_VERSION_CACHE[key] = (st.st_mtime_ns, st.st_size, parsed)
    return parsed


def _executable_inside_kernel_dir(kernel_dir: Path) -> Path | None:
    if sys.platform == "darwin":
        candidates = (
            kernel_dir / "Chromium.app" / "Contents" / "MacOS" / "Chromium",
            kernel_dir / "chrome",
        )
    elif sys.platform == "win32":
        candidates = (
            kernel_dir / "chrome.exe",
            kernel_dir / "chrome-win64" / "chrome.exe",
            kernel_dir / "chrome-win" / "chrome.exe",
            kernel_dir / "chrome",
        )
    else:
        candidates = (kernel_dir / "chrome",)
    for exe in candidates:
        try:
            if exe.is_file() and exe.stat().st_size > 0:
                if not binary_matches_arch(exe):
                    logger.warning(
                        "Ignoring cached CloakBrowser binary with incompatible CPU architecture: %s",
                        exe,
                    )
                    continue
                return exe
        except OSError:
            continue
    return None


def candidate_kernel_cache_dirs(cache_dir: Path) -> list[Path]:
    """Return kernel cache roots to scan (primary ``cache_dir`` plus ``%LOCALAPPDATA%\\cloakbrowser`` on Windows)."""
    roots = [cache_dir]
    if (sys.platform == "win32" or os.name == "nt") and not os.environ.get("CLOAKBROWSER_CACHE_DIR"):
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            alt = Path(local_app_data) / "cloakbrowser"
            try:
                if alt.is_dir() and alt.resolve() != cache_dir.resolve():
                    roots.append(alt)
            except OSError:
                pass
    return roots


def _scan_installed_kernels(
    cache_dir: Path,
    prefer_pro: bool,
    *,
    use_cache: bool = True,
) -> list[tuple[int, tuple[int, ...], str, Path]]:
    roots = candidate_kernel_cache_dirs(cache_dir)
    cache_key = ("|".join(os.fspath(r) for r in roots), prefer_pro)
    now = time.monotonic()
    if use_cache:
        cached = _KERNEL_SCAN_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _KERNEL_SCAN_TTL:
            return cached[1]

    installed: list[tuple[int, tuple[int, ...], str, Path]] = []
    seen_names: set[str] = set()
    for root in roots:
        try:
            entries = list(root.iterdir())
        except OSError:
            continue

        for entry in entries:
            if entry.name in seen_names:
                continue
            match = _INSTALLED_KERNEL_RE.fullmatch(entry.name)
            if not match or not entry.is_dir():
                continue
            exe = _executable_inside_kernel_dir(entry)
            if exe is None:
                continue
            seen_names.add(entry.name)
            ver_str = match.group(1)
            is_pro = bool(match.group(2))
            pro_rank = 1 if is_pro == prefer_pro else 0
            ver_tuple = tuple(int(p) for p in ver_str.split("."))
            installed.append((pro_rank, ver_tuple, ver_str, exe))

    installed.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _KERNEL_SCAN_CACHE[cache_key] = (now, installed)
    return installed


def resolve_cached_kernel_binary(
    requested_version: str | None,
    *,
    cache_dir: Path | None = None,
    prefer_pro: bool | None = None,
    use_cache: bool = True,
) -> tuple[Path | None, str | None]:
    """Find an already-installed CloakBrowser kernel matching ``requested_version``.

    Existing profiles keep the kernel they were created/opened with so automatic
    updates for new profiles never invalidate old OS-encrypted cookies or mutate
    an established account's TLS / User-Agent / device fingerprint.

    Matches in decreasing specificity:
    1. Exact version (``156.0.8078.47.1``);
    2. First 4 segments (``156.0.8078.47`` -> ``156.0.8078.47.1``);
    3. First 3 segments (``156.0.8078.80`` brand patch -> ``156.0.8078.47.1``);
    4. Major version (``156.*`` -> newest cached ``156.*``).
    """
    target = _version_core((requested_version or "").strip())
    if not target or not _LAST_VERSION_RE.fullmatch(target):
        return None, None

    if cache_dir is None:
        try:
            from cloakbrowser.config import get_cache_dir
            cache_dir = get_cache_dir()
        except Exception:
            return None, None
    if not any(r.is_dir() for r in candidate_kernel_cache_dirs(cache_dir)):
        return None, None

    if prefer_pro is None:
        try:
            from cloakbrowser.license import resolve_license_key
            prefer_pro = bool(resolve_license_key())
        except Exception:
            prefer_pro = True

    installed = _scan_installed_kernels(cache_dir, prefer_pro, use_cache=use_cache)
    if not installed:
        return None, None

    target_parts = target.split(".")

    for tier in ("exact", "four", "three", "major"):
        for _rank, _vtuple, ver_str, exe in installed:
            cand_parts = ver_str.split(".")
            if tier == "exact" and ver_str == target:
                return exe, ver_str
            if tier == "four" and len(target_parts) >= 4 and cand_parts[:4] == target_parts[:4]:
                return exe, ver_str
            if tier == "three" and len(target_parts) >= 3 and cand_parts[:3] == target_parts[:3]:
                return exe, ver_str
            if tier == "major" and cand_parts[0] == target_parts[0]:
                return exe, ver_str

    return None, None


def effective_profile_kernel_version(
    profile: dict[str, Any],
    *,
    cache_dir: Path | None = None,
) -> str:
    """The Chromium kernel version a profile will actually run with."""
    bound = (profile.get("kernel_version") or "").strip() or read_profile_last_version(
        profile.get("user_data_dir")
    )
    if bound:
        _, resolved = resolve_cached_kernel_binary(bound, cache_dir=cache_dir)
        if resolved:
            return resolved
    return get_effective_chromium_version()
