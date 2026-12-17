"""Host runtime policy and platform-specific Manager paths."""

from __future__ import annotations

import ctypes
import os
import platform
import re
import struct
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

HostOS = Literal["windows", "macos", "linux"]
RuntimeMode = Literal["native", "docker"]
ViewerMode = Literal["native-window", "vnc"]

_CPU_TYPE_X86_64 = 0x01000007
_CPU_TYPE_ARM64 = 0x0100000C
_MACHO_CPU_NAMES: dict[int, str] = {
    _CPU_TYPE_X86_64: "x86_64",
    _CPU_TYPE_ARM64: "arm64",
}
_MIN_WEBKIT_MACOS_MAJOR = 14

_RUNTIME_ENV = "CLOAKBROWSER_MANAGER_RUNTIME"
_DATA_DIR_ENV = "CLOAKBROWSER_MANAGER_DATA_DIR"
_PORT_ENV = "CLOAKBROWSER_MANAGER_PORT"
_LEGACY_DATA_DIR_ENVS = ("CLOAKBROWSER_DATA_DIR",)

DEFAULT_SERVER_PORT = 8080


@dataclass(frozen=True)
class RuntimeConfig:
    host_os: HostOS
    runtime_mode: RuntimeMode
    viewer_mode: ViewerMode
    data_dir: Path

    @property
    def is_native(self) -> bool:
        return self.runtime_mode == "native"


def detect_host_os(platform_name: str | None = None) -> HostOS:
    """Map Python's platform identifier to Manager's supported hosts."""
    value = platform_name or sys.platform
    if value == "win32":
        return "windows"
    if value == "darwin":
        return "macos"
    if value.startswith("linux"):
        return "linux"
    raise RuntimeError(f"Unsupported operating system: {value}")


def detect_host_arch(machine: str | None = None) -> str:
    """Normalized host CPU architecture (``arm64`` / ``x86_64`` / raw)."""
    raw = (machine if machine is not None else platform.machine()).strip().lower()
    if raw in {"arm64", "aarch64"}:
        return "arm64"
    if raw in {"x86_64", "amd64", "x64"}:
        return "x86_64"
    return raw or "unknown"


def is_rosetta_translated() -> bool:
    """True when this process is running under macOS Rosetta 2 translation (zero-fork)."""
    if sys.platform != "darwin":
        return False
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        libc.sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        libc.sysctlbyname.restype = ctypes.c_int
        translated = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(translated))
        ret = libc.sysctlbyname(
            b"sysctl.proc_translated",
            ctypes.byref(translated),
            ctypes.byref(size),
            None,
            0,
        )
        return ret == 0 and translated.value == 1
    except (OSError, AttributeError):
        return False


def macho_architectures(path: Path) -> set[str]:
    """Read Mach-O thin or universal (fat) CPU architectures in pure Python."""
    try:
        with Path(path).open("rb") as fh:
            header = fh.read(8)
            if len(header) < 8:
                return set()
            magic_be = struct.unpack_from(">I", header, 0)[0]
            if magic_be == 0xCFFAEDFE:  # MH_MAGIC_64 (little-endian)
                cputype = struct.unpack_from("<I", header, 4)[0]
                name = _MACHO_CPU_NAMES.get(cputype)
                return {name} if name else set()
            if magic_be == 0xFEEDFACF:  # MH_CIGAM_64 (big-endian)
                cputype = struct.unpack_from(">I", header, 4)[0]
                name = _MACHO_CPU_NAMES.get(cputype)
                return {name} if name else set()
            if magic_be in (0xCAFEBABE, 0xBEBAFECA, 0xCAFEBABF, 0xBFBAFECA):
                endian = ">" if magic_be in (0xCAFEBABE, 0xCAFEBABF) else "<"
                entry_size = 20 if magic_be in (0xCAFEBABE, 0xBEBAFECA) else 32
                nfat = struct.unpack_from(f"{endian}I", header, 4)[0]
                if not 1 <= nfat <= 32:
                    return set()
                table = fh.read(nfat * entry_size)
                if len(table) < nfat * entry_size:
                    return set()
                archs: set[str] = set()
                for idx in range(nfat):
                    cputype = struct.unpack_from(f"{endian}I", table, idx * entry_size)[0]
                    name = _MACHO_CPU_NAMES.get(cputype)
                    if name:
                        archs.add(name)
                return archs
    except OSError:
        return set()
    return set()


def binary_matches_arch(
    path: Path,
    expected_arch: str | None = None,
    *,
    system: str | None = None,
) -> bool:
    """True unless ``path`` is a macOS Mach-O binary lacking the expected CPU slice."""
    if (system or sys.platform) != "darwin":
        return True
    archs = macho_architectures(path)
    if not archs:
        return True
    target = detect_host_arch(expected_arch) if expected_arch is not None else detect_host_arch()
    return target in archs


def macos_major_version(mac_ver: str | None = None) -> int | None:
    """Leading major version of macOS (e.g. ``14`` for Sonoma, ``15`` for Sequoia, ``26`` for Tahoe)."""
    raw = (mac_ver if mac_ver is not None else platform.mac_ver()[0] or "").strip()
    match = re.match(r"(\d+)", raw)
    return int(match.group(1)) if match else None


def webkit_ios_support(
    *,
    host_os: str | None = None,
    mac_ver: str | None = None,
) -> tuple[bool, str | None]:
    """Whether Playwright's Apple WebKit iOS engine is supported on this host."""
    resolved_os = host_os if host_os is not None else detect_host_os()
    if resolved_os != "macos":
        return False, "iPhone Apple WebKit 引擎仅支持 macOS 14 及以上系统。"
    major = macos_major_version(mac_ver)
    if major is not None and major < _MIN_WEBKIT_MACOS_MAJOR:
        return (
            False,
            f"当前 macOS {major} 版本过旧，Apple WebKit 真机引擎需要 macOS {_MIN_WEBKIT_MACOS_MAJOR}（Sonoma）及以上系统；"
            "请升级 macOS，或在编辑页将浏览器引擎切换为「防检测浏览器（Chromium）」继续使用。",
        )
    return True, None


def default_data_dir(
    host_os: HostOS,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the Manager state directory without creating it."""
    env = os.environ if environ is None else environ
    configured = env.get(_DATA_DIR_ENV)
    if configured:
        return Path(configured).expanduser()

    for legacy_name in _LEGACY_DATA_DIR_ENVS:
        legacy_value = env.get(legacy_name)
        if legacy_value:
            return Path(legacy_value).expanduser()

    user_home = home or Path.home()
    if host_os == "windows":
        local_app_data = env.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else user_home / "AppData" / "Local"
        return base / "CloakBrowser Manager"
    if host_os == "macos":
        return user_home / "Library" / "Application Support" / "CloakBrowser Manager"
    return Path("/data")


def resolve_runtime(
    platform_name: str | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> RuntimeConfig:
    """Resolve the only supported runtime for the current host."""
    env = os.environ if environ is None else environ
    host_os = detect_host_os(platform_name)
    default_mode: RuntimeMode = "docker" if host_os == "linux" else "native"
    requested_mode = env.get(_RUNTIME_ENV, default_mode).strip().lower()
    if requested_mode not in {"native", "docker"}:
        raise RuntimeError(
            f"{_RUNTIME_ENV} must be 'native' or 'docker', got {requested_mode!r}"
        )

    runtime_mode = cast(RuntimeMode, requested_mode)
    if host_os == "linux" and runtime_mode != "docker":
        raise RuntimeError(
            "Native Linux desktop mode is not supported; run Manager with Docker/KasmVNC"
        )
    if host_os != "linux" and runtime_mode != "native":
        raise RuntimeError(
            f"Docker runtime is supported only on Linux, not {host_os}"
        )

    viewer_mode: ViewerMode = "vnc" if runtime_mode == "docker" else "native-window"
    return RuntimeConfig(
        host_os=host_os,
        runtime_mode=runtime_mode,
        viewer_mode=viewer_mode,
        data_dir=default_data_dir(host_os, env, home),
    )


def server_port(environ: Mapping[str, str] | None = None) -> int:
    """Manager HTTP port. Shared by the uvicorn launcher and any URL the
    launched browser is told to open, so custom-port deployments stay consistent."""
    env = os.environ if environ is None else environ
    raw = env.get(_PORT_ENV)
    if not raw:
        return DEFAULT_SERVER_PORT
    try:
        port = int(raw)
    except ValueError:
        return DEFAULT_SERVER_PORT
    if not 1 <= port <= 65535:
        return DEFAULT_SERVER_PORT
    return port
