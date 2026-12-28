"""Kernel center: which CloakBrowser binary launches, what is cached, updates.

Wraps the cloakbrowser wrapper's own resolution (license tier, release channel,
version pin) so the panel reports exactly what the next launch will run.
"""

from __future__ import annotations

import importlib
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .cloak_runtime import (
    _version_core,
    candidate_kernel_cache_dirs,
    inspect_cloak_runtime,
    read_profile_last_version,
    resolve_cached_kernel_binary,
)

KERNEL_DIR_RE = re.compile(r"^chromium-(\d+(?:\.\d+){3,4})(-pro)?$")

SETTING_AUTO_UPDATE = "kernel_auto_update"
SETTING_RELEASE_CHANNEL = "kernel_release_channel"
SETTING_PINNED_VERSION = "kernel_pinned_version"

ENV_AUTO_UPDATE = "CLOAKBROWSER_AUTO_UPDATE"
ENV_RELEASE_CHANNEL = "CLOAKBROWSER_RELEASE_CHANNEL"
ENV_PINNED_VERSION = "CLOAKBROWSER_VERSION"


class KernelError(Exception):
    """A kernel action the user asked for cannot be done as requested."""


@dataclass
class LicenseState:
    tier: str  # none | free | paid | invalid | unknown
    plan: str | None = None
    expires: str | None = None
    entitled_pro: bool = False

    @property
    def can_pin(self) -> bool:
        # A free GitHub key always receives the latest build; the wrapper drops pins.
        return self.tier in {"none", "paid"}


@dataclass
class KernelSettings:
    auto_update: bool = True
    release_channel: str = "stable"
    pinned_version: str | None = None


@dataclass
class InstalledKernel:
    name: str
    version: str
    pro: bool
    size_bytes: int
    in_use: bool
    profiles_count: int = 0


@dataclass
class KernelOverview:
    wrapper_version: str | None
    platform: str | None
    cache_dir: str
    license: LicenseState
    settings: KernelSettings
    version: str | None
    installed: bool
    pinned: bool
    bundled_version: str | None
    installed_kernels: list[InstalledKernel] = field(default_factory=list)


def _cli() -> Any:
    return importlib.import_module("cloakbrowser.__main__")


def resolve_license() -> LicenseState:
    """License tier the way ensure_binary sees it; the key itself never leaves here."""
    section, entitled = _cli()._resolve_license()
    raw_tier = str(section.get("tier") or "unknown")
    if not entitled:
        # The wrapper reports a keyless run as tier "free" without entitlement.
        tier = "none" if raw_tier == "free" else raw_tier
    else:
        tier = "free" if raw_tier == "free" else "paid"
    return LicenseState(
        tier=tier,
        plan=raw_tier if entitled else None,
        expires=section.get("expires"),
        entitled_pro=entitled,
    )


def query_cloud_seats() -> dict[str, Any]:
    """Query cloakbrowser.dev for real-time active/limit seat usage; never exposes the key."""
    license_state = resolve_license()
    if not license_state.entitled_pro:
        return {
            "tier": license_state.tier,
            "plan": license_state.plan,
            "active": None,
            "limit": None,
            "cloud_state": "not_applicable",
            "reason": None,
        }
    from cloakbrowser.license import get_session_seats, resolve_license_key

    key = resolve_license_key(None)
    if not key:
        return {
            "tier": license_state.tier,
            "plan": license_state.plan,
            "active": None,
            "limit": None,
            "cloud_state": "not_applicable",
            "reason": None,
        }
    seats = get_session_seats(key)
    return {
        "tier": license_state.tier,
        "plan": license_state.plan,
        "active": seats.active,
        "limit": seats.limit,
        "cloud_state": seats.state,
        "reason": seats.reason,
    }


LICENSE_KEY_FILENAME = "license.key"
ENV_LICENSE_KEY = "CLOAKBROWSER_LICENSE_KEY"


def license_key_path() -> Path:
    """Where the wrapper reads a saved license key: its cache dir / license.key.

    Matches cloakbrowser.license resolution (param > env var > this file);
    the cache dir honours CLOAKBROWSER_CACHE_DIR, defaulting to ~/.cloakbrowser.
    """
    from cloakbrowser.config import get_cache_dir

    return get_cache_dir() / LICENSE_KEY_FILENAME


def license_key_source() -> str:
    """How the wrapper finds a key right now: "env", "file" or "none".

    Mirrors the wrapper's resolution order without ever returning the key.
    """
    if os.environ.get(ENV_LICENSE_KEY, "").strip():
        return "env"
    try:
        if license_key_path().read_text(encoding="utf-8").strip():
            return "file"
    except OSError:
        pass
    return "none"


def license_key_stored() -> bool:
    """True when a key is saved in the license.key file the panel manages."""
    return license_key_source() == "file"


def _restore_license_key_file(path: Path, previous: bytes | None) -> None:
    try:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(previous)
    except OSError:
        pass


def save_license_key(raw_key: str) -> LicenseState:
    """Save a key where the wrapper resolves it, then report the new state.

    A key the server rejects (tier "invalid") is rolled back to whatever was
    saved before, so a typo never replaces a working key. An env-provided key
    outranks the file, so saving is refused while one is set — otherwise the
    panel would report a failure that has nothing to do with the typed key.
    """
    key = (raw_key or "").strip()
    if not key:
        raise KernelError("授权密钥是空的。")
    if license_key_source() == "env":
        raise KernelError(
            f"当前授权密钥由环境变量 {ENV_LICENSE_KEY} 提供，面板保存的密钥不会生效；"
            "请先移除该环境变量并重启 Manager，再在这里保存。"
        )
    path = license_key_path()
    previous = path.read_bytes() if path.exists() else None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(key + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass  # Windows has no POSIX modes; the profile dir is user-private.
    except OSError as exc:
        raise KernelError("保存授权密钥失败：写不进密钥文件。") from exc
    state = resolve_license()
    if state.tier == "invalid":
        _restore_license_key_file(path, previous)
        raise KernelError("这个授权密钥没有通过官方验证，已恢复之前的设置。请核对密钥后重新输入。")
    return state


def remove_license_key() -> LicenseState:
    """Delete the saved key file and report the state that leaves behind.

    An env-provided key is not the panel's to remove; the file is deleted
    either way and the returned state reflects what still resolves.
    """
    path = license_key_path()
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise KernelError("删除保存的授权密钥失败。") from exc
    return resolve_license()


def effective_binary(license_state: LicenseState, *, network: bool = False) -> dict[str, Any]:
    return _cli()._effective_binary(license_state.entitled_pro, quick=not network)


def read_settings(get_setting: Callable[[str], str | None]) -> KernelSettings:
    channel = get_setting(SETTING_RELEASE_CHANNEL) or "stable"
    return KernelSettings(
        auto_update=(get_setting(SETTING_AUTO_UPDATE) or "true") != "false",
        release_channel="preview" if channel == "preview" else "stable",
        pinned_version=get_setting(SETTING_PINNED_VERSION) or None,
    )


def has_saved_settings(get_setting: Callable[[str], str | None]) -> bool:
    """Until the panel saves kernel settings, env vars set by hand stay in charge."""
    return get_setting(SETTING_AUTO_UPDATE) is not None


def apply_settings(settings: KernelSettings, environ: dict[str, str] | None = None) -> None:
    """Expose the panel's kernel settings to the wrapper through its env vars."""
    env = os.environ if environ is None else environ
    if settings.auto_update:
        env.pop(ENV_AUTO_UPDATE, None)
    else:
        env[ENV_AUTO_UPDATE] = "false"
    if settings.release_channel == "preview":
        env[ENV_RELEASE_CHANNEL] = "preview"
    else:
        env.pop(ENV_RELEASE_CHANNEL, None)
    if settings.pinned_version:
        env[ENV_PINNED_VERSION] = settings.pinned_version
    else:
        env.pop(ENV_PINNED_VERSION, None)


def validate_pin(version: str | None, license_state: LicenseState) -> str | None:
    if not version or not version.strip():
        return None
    from cloakbrowser.config import normalize_requested_version

    if not license_state.can_pin:
        raise KernelError("免费 GitHub 密钥总是使用最新内核，不能锁定版本。")
    try:
        return normalize_requested_version(version)
    except ValueError as exc:
        raise KernelError("版本号格式不对，需要完整版本，例如 154.0.8037.57.1。") from exc


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).lstat().st_size
            except OSError:
                pass
    return total


def _bound_profile_counts(cache_dir: Path, prefer_pro: bool) -> dict[str, int]:
    """How many existing profiles (including soft-deleted ones in Trash) rely on each cached kernel."""
    counts: dict[str, int] = {}
    roots = [r for r in candidate_kernel_cache_dirs(cache_dir) if r.is_dir()]
    if not roots:
        return counts
    try:
        from . import database as db

        profiles = [*db.list_profiles(), *db.list_deleted_profiles()]
    except Exception:
        return counts

    root_set = set(roots)
    for profile in profiles:
        if profile.get("browser_engine") in {"system_chrome", "webkit"}:
            continue
        bound = (profile.get("kernel_version") or "").strip() or read_profile_last_version(
            profile.get("user_data_dir")
        )
        if not bound:
            continue
        exe, _ = resolve_cached_kernel_binary(
            bound, cache_dir=cache_dir, prefer_pro=prefer_pro, use_cache=False
        )
        if exe is None:
            continue
        for parent in (exe, *exe.parents):
            if parent.parent in root_set:
                counts[parent.name] = counts.get(parent.name, 0) + 1
                break
    return counts


def list_installed(
    cache_dir: Path,
    in_use_dir: str | None,
    *,
    profile_counts: dict[str, int] | None = None,
) -> list[InstalledKernel]:
    roots = [r for r in candidate_kernel_cache_dirs(cache_dir) if r.is_dir()]
    if not roots:
        return []
    kernels = []
    seen_names: set[str] = set()
    for root in roots:
        for entry in root.iterdir():
            if entry.name in seen_names:
                continue
            match = KERNEL_DIR_RE.fullmatch(entry.name)
            if not match or not entry.is_dir():
                continue
            seen_names.add(entry.name)
            bound_count = (profile_counts or {}).get(entry.name, 0)
            kernels.append(InstalledKernel(
                name=entry.name,
                version=match.group(1),
                pro=bool(match.group(2)),
                size_bytes=_dir_size(entry),
                in_use=(bool(in_use_dir) and Path(in_use_dir).name == entry.name) or bound_count > 0,
                profiles_count=bound_count,
            ))

    def sort_key(kernel: InstalledKernel) -> tuple[int, ...]:
        return tuple(int(part) for part in kernel.version.split("."))

    return sorted(kernels, key=sort_key, reverse=True)


def overview(settings: KernelSettings) -> KernelOverview:
    import cloakbrowser
    from cloakbrowser.config import get_cache_dir, get_platform_tag

    license_state = resolve_license()
    binary = effective_binary(license_state)
    cache_dir = get_cache_dir()
    counts = _bound_profile_counts(cache_dir, license_state.entitled_pro)
    return KernelOverview(
        wrapper_version=getattr(cloakbrowser, "__version__", None),
        platform=get_platform_tag(),
        cache_dir=str(cache_dir),
        license=license_state,
        settings=settings,
        version=binary.get("version"),
        installed=bool(binary.get("installed")),
        pinned=bool(binary.get("pinned")),
        bundled_version=binary.get("bundled_version"),
        installed_kernels=list_installed(cache_dir, binary.get("cache_dir"), profile_counts=counts),
    )


def _version_newer(a: str, b: str | None) -> bool:
    from cloakbrowser.config import _version_newer as newer

    return not b or newer(a, b)


def check_latest(settings: KernelSettings) -> dict[str, Any]:
    """Ask the release server for the newest build this license would get."""
    license_state = resolve_license()
    current = effective_binary(license_state).get("version")
    if license_state.entitled_pro:
        from cloakbrowser.license import get_pro_latest_release

        release = get_pro_latest_release(settings.release_channel)
        latest = release.version if release else None
    else:
        from cloakbrowser import download

        latest = download._get_latest_chromium_version()
    if latest is None:
        raise KernelError("没有连上内核发布服务器，请检查网络后再试。")
    return {
        "current_version": current,
        "latest_version": latest,
        "update_available": _version_newer(latest, current),
        "pinned": bool(settings.pinned_version),
    }


def update(settings: KernelSettings) -> dict[str, Any]:
    """Download the newest build for this license and verify it launches."""
    license_state = resolve_license()
    before = effective_binary(license_state).get("version")
    if settings.pinned_version:
        latest = None
    elif license_state.entitled_pro:
        from cloakbrowser.download import check_for_pro_update
        from cloakbrowser.license import resolve_license_key

        key = resolve_license_key(None)
        if not key:
            raise KernelError("没有找到 CloakBrowser 授权密钥。")
        latest = check_for_pro_update(key, settings.release_channel)
    else:
        from cloakbrowser.download import check_for_update

        latest = check_for_update()

    runtime = inspect_cloak_runtime(ensure_binary=True)
    after = runtime.binary_version or runtime.effective_version
    if not runtime.binary_verified:
        actual = runtime.binary_version or os.fspath(runtime.binary_path or "未知路径")
        raise KernelError(f"下载后的内核文件未通过版本核对：期望 {runtime.effective_version}，实际 {actual}")
    # Pro cache folders carry a "-pro" suffix the launch version lacks.
    updated = bool(latest) or _version_core(after) != _version_core(before)
    if settings.pinned_version:
        message = f"已锁定内核 {after}，不会自动换到新版本；要更新请先在内核页解除锁定。"
    elif updated:
        message = f"CloakBrowser 内核已更新并验证为 {after}；关闭运行中的浏览器后重新启动画像。"
    else:
        message = f"当前内核 {after} 已是最新，文件和版本核对通过。"
    return {
        "updated": updated,
        "wrapper_version": runtime.wrapper_version,
        "current_version": before,
        "available_version": runtime.effective_version,
        "installed_version": after,
        "platform": runtime.platform,
        "binary_verified": runtime.binary_verified,
        "restart_required": updated,
        "message": message,
    }


def delete_kernel(name: str) -> int:
    """Remove one cached kernel folder that is neither active nor bound by existing profiles."""
    from cloakbrowser.config import get_cache_dir

    if not KERNEL_DIR_RE.fullmatch(name):
        raise KernelError("不是内核目录。")
    license_state = resolve_license()
    cache_dir = get_cache_dir()
    in_use = effective_binary(license_state).get("cache_dir")
    if in_use and Path(in_use).name == name:
        raise KernelError("这是正在使用的内核，不能删除。")
    bound_count = _bound_profile_counts(cache_dir, license_state.entitled_pro).get(name, 0)
    if bound_count > 0:
        raise KernelError(f"还有 {bound_count} 个已创建的环境保持在这个旧内核上（用于保留登录状态与指纹），不能删除。")
    target = next(
        (root / name for root in candidate_kernel_cache_dirs(cache_dir) if (root / name).is_dir()),
        None,
    )
    if target is None:
        raise KernelError("这个内核目录已经不存在。")
    size = _dir_size(target)
    shutil.rmtree(target)
    return size


def _parse_version_tuple(version: str | None) -> tuple[int, ...] | None:
    core = _version_core((version or "").strip())
    if not core:
        return None
    parts = core.split(".")
    if not parts or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _normalize_kernel_version_arg(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    match = KERNEL_DIR_RE.fullmatch(text)
    if match:
        return match.group(1)
    core = _version_core(text)
    if _parse_version_tuple(core) is None:
        raise KernelError(f"无法识别的内核版本号：{text}")
    return core


def upgrade_bound_profiles(
    *,
    from_version: str | None = None,
    target_version: str | None = None,
    running_profile_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Upgrade profiles pinned to older Pro kernels onto a newer installed Pro kernel.

    Never touches open-source (non-Pro, e.g. 145) profiles, system_chrome, webkit,
    or currently running profiles. Cookies, logins and fingerprint seeds remain intact.
    """
    from cloakbrowser.config import get_cache_dir
    from . import database as db

    license_state = resolve_license()
    cache_dir = get_cache_dir()
    binary = effective_binary(license_state)
    installed = list_installed(cache_dir, binary.get("cache_dir"))
    pro_kernels = [item for item in installed if item.pro]

    requested_target = _normalize_kernel_version_arg(target_version)
    if requested_target:
        matched_target = next((item for item in pro_kernels if item.version == requested_target), None)
        if matched_target is None:
            raise KernelError(f"本机未找到目标 Pro 内核 {requested_target}，请先点击“立即更新”下载。")
        resolved_target = matched_target.version
    else:
        active_ver = _version_core(binary.get("version"))
        active_pro = next((item for item in pro_kernels if item.version == active_ver), None)
        chosen = active_pro or (pro_kernels[0] if pro_kernels else None)
        if chosen is None:
            raise KernelError("本机还没有可用的新版 Pro 内核，请先点击“立即更新”下载。")
        resolved_target = chosen.version

    target_tuple = _parse_version_tuple(resolved_target)
    assert target_tuple is not None

    requested_from = _normalize_kernel_version_arg(from_version)
    if requested_from:
        from_tuple = _parse_version_tuple(requested_from)
        assert from_tuple is not None
        if from_tuple >= target_tuple:
            raise KernelError(f"只能向更高版本的 Pro 内核升级（{requested_from} 不能升级到 {resolved_target}）。")
        if from_tuple[0] < 150:
            raise KernelError(f"内核 {requested_from} 是开源免授权版，不支持批量迁移到 Pro 内核。")

    running_ids = set(running_profile_ids or ())
    profiles = [*db.list_profiles(), *db.list_deleted_profiles()]
    upgraded_count = 0
    skipped_running_count = 0

    for profile in profiles:
        if profile.get("browser_engine") in {"system_chrome", "webkit"}:
            continue
        bound = (profile.get("kernel_version") or "").strip() or read_profile_last_version(
            profile.get("user_data_dir")
        )
        if not bound:
            continue
        exe, resolved = resolve_cached_kernel_binary(
            bound,
            cache_dir=cache_dir,
            prefer_pro=license_state.entitled_pro,
            use_cache=False,
        )
        bound_ver = _version_core(resolved or bound)
        bound_tuple = _parse_version_tuple(bound_ver)
        if not bound_ver or bound_tuple is None:
            continue
        is_pro = ("-pro" in os.fspath(exe)) if exe is not None else (bound_tuple[0] >= 150)
        if not is_pro:
            continue
        if bound_tuple >= target_tuple:
            continue
        if requested_from and requested_from not in {bound_ver, _version_core(bound)}:
            continue
        if profile["id"] in running_ids:
            skipped_running_count += 1
            continue
        db.set_profile_kernel_version(profile["id"], resolved_target)
        upgraded_count += 1

    if upgraded_count > 0 and skipped_running_count == 0:
        message = f"已将 {upgraded_count} 个旧版 Pro 环境升级到 {resolved_target}（登录态与 Cookie 均已保留）。"
    elif upgraded_count > 0 and skipped_running_count > 0:
        message = (
            f"已将 {upgraded_count} 个旧版 Pro 环境升级到 {resolved_target}；"
            f"另有 {skipped_running_count} 个运行中的环境已跳过，关闭后再点一次即可升级。"
        )
    elif skipped_running_count > 0:
        message = f"有 {skipped_running_count} 个旧版 Pro 环境正在运行，请先关闭后再升级。"
    else:
        message = f"没有需要升级到 {resolved_target} 的旧版 Pro 环境。"

    return {
        "ok": True,
        "target_version": resolved_target,
        "upgraded_count": upgraded_count,
        "skipped_running_count": skipped_running_count,
        "message": message,
    }


def resolve_newer_pro_kernel(
    current_version: str | None,
    *,
    allow_download: bool = True,
) -> str | None:
    """Return a strictly newer installed Pro kernel version, downloading one if needed.

    Used by automatic recovery when a pinned old Pro binary exits with code 78
    while cloakbrowser.dev is reachable. Never upgrades non-Pro / open-source
    kernels (major < 150) and respects ``auto_update`` / ``pinned_version`` when
    deciding whether to download a brand-new build from the server.
    """
    cur_core = _version_core((current_version or "").strip())
    cur_tuple = _parse_version_tuple(cur_core)
    if not cur_core or cur_tuple is None or cur_tuple[0] < 150:
        return None

    from cloakbrowser.config import get_cache_dir

    license_state = resolve_license()
    if not license_state.entitled_pro:
        return None
    cache_dir = get_cache_dir()
    binary = effective_binary(license_state)
    installed = list_installed(cache_dir, binary.get("cache_dir"))
    pro_kernels = [item for item in installed if item.pro]

    def _pick_newer(items: list[InstalledKernel]) -> str | None:
        active_ver = _version_core(binary.get("version"))
        for candidate in items:
            if candidate.version == active_ver:
                cand_tuple = _parse_version_tuple(candidate.version)
                if cand_tuple is not None and cand_tuple > cur_tuple:
                    return candidate.version
        for candidate in items:
            cand_tuple = _parse_version_tuple(candidate.version)
            if cand_tuple is not None and cand_tuple > cur_tuple:
                return candidate.version
        return None

    local_match = _pick_newer(pro_kernels)
    if local_match:
        return local_match

    if not allow_download:
        return None

    try:
        from . import database as db

        settings = read_settings(db.get_setting)
    except Exception:
        return None
    if not settings.auto_update or settings.pinned_version:
        return None

    try:
        latest_info = check_latest(settings)
        latest_core = _version_core(latest_info.get("latest_version"))
        latest_tuple = _parse_version_tuple(latest_core)
        if not latest_core or latest_tuple is None or latest_tuple <= cur_tuple:
            return None
        update(settings)
        refreshed_binary = effective_binary(license_state)
        refreshed_installed = list_installed(cache_dir, refreshed_binary.get("cache_dir"))
        refreshed_pro = [item for item in refreshed_installed if item.pro]
        for candidate in refreshed_pro:
            cand_tuple = _parse_version_tuple(candidate.version)
            if cand_tuple is not None and cand_tuple > cur_tuple:
                return candidate.version
    except Exception:
        return None
    return None
