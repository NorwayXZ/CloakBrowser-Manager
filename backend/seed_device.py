"""The Mac device a macOS profile really presents, learned from its reports.

On a Mac the kernel derives one whole Mac identity (GPU, cores, memory) from
the profile's seed and ignores the device template picked in the panel, so a
profile labelled "Mac Pro M2 Ultra" showed sites an M4 Pro. The Manager cannot
compute that mapping, so it records what a profile's own fingerprint report saw
and shows that instead. The identity is fixed for a kernel version, host arch
and seed, which form the cache key.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from .runtime import detect_host_arch

KEY = "seed_device:{kernel}:{seed}"
ARCH_KEY = "seed_device:{arch}:{kernel}:{seed}"
_APPLE_GPU_RE = re.compile(r"Apple (M\d+(?: (?:Pro|Max|Ultra))?)")
_INTEL_GPU_RE = re.compile(
    r"(Intel(?:\(R\))?\s+(?:Iris(?:\(TM\)|\(R\))?\s+(?:Plus|Pro)|Iris(?:\(TM\)|\(R\))?|UHD|HD)\s+Graphics(?:\s+P?\d{3,4}[A-Za-z]?)?)",
    re.I,
)
_AMD_GPU_RE = re.compile(
    r"(AMD\s+Radeon(?:\s+Pro)?(?:\s+(?:Vega(?:\s+(?:II(?:\s+Duo)?|\d{2}))?|RX\s+\d{3,4}[A-Za-z]?(?:\s+XT)?|R\d\s+M\d{3,4}[A-Za-z]?|W\d{4}[A-Za-z]?(?:\s+Duo)?|\d{3,4}[A-Za-z]?(?:\s+XT)?))?)",
    re.I,
)


def _clean_gpu_model(raw: str) -> str:
    cleaned = re.sub(r"\((?:R|TM)\)", "", raw, flags=re.I)
    return " ".join(cleaned.split())


def _extract_gpu_model(renderer: str) -> str | None:
    apple_match = _APPLE_GPU_RE.search(renderer)
    if apple_match:
        return f"Apple {apple_match.group(1)}"
    amd_match = _AMD_GPU_RE.search(renderer)
    if amd_match:
        return _clean_gpu_model(amd_match.group(1))
    intel_match = _INTEL_GPU_RE.search(renderer)
    if intel_match:
        return _clean_gpu_model(intel_match.group(1))
    return None


def _cache_key(kernel: str, seed: Any, host_arch: str | None = None) -> str:
    arch = detect_host_arch(host_arch)
    if arch == "x86_64":
        return ARCH_KEY.format(arch=arch, kernel=kernel, seed=seed)
    return KEY.format(kernel=kernel, seed=seed)


def applies(*, host_os: str, platform: str | None, engine: str) -> bool:
    """Whether the kernel derives this profile's device from its seed."""
    return host_os == "macos" and platform == "macos" and engine == "cloakbrowser"


def from_report(raw: dict[str, Any]) -> dict[str, Any] | None:
    """GPU model, cores and memory a fingerprint report saw, if it saw them."""
    main = raw.get("main") if isinstance(raw.get("main"), dict) else {}
    navigator = main.get("navigator") if isinstance(main.get("navigator"), dict) else {}
    graphics = main.get("graphics") if isinstance(main.get("graphics"), dict) else {}
    webgl = graphics.get("webgl") if isinstance(graphics.get("webgl"), dict) else {}
    renderer = str(webgl.get("renderer") or "")
    model = _extract_gpu_model(renderer)
    cores = navigator.get("hardwareConcurrency")
    memory = navigator.get("deviceMemory")
    if not model and not isinstance(cores, int):
        return None
    return {
        "model": model,
        "cores": cores if isinstance(cores, int) else None,
        "memory_gb": memory if isinstance(memory, (int, float)) else None,
    }


def save(
    set_setting: Callable[[str, str], None],
    kernel: str | None,
    seed: Any,
    device: dict[str, Any],
    *,
    host_arch: str | None = None,
) -> None:
    if kernel and seed is not None:
        set_setting(_cache_key(kernel, seed, host_arch), json.dumps(device))


def load(
    get_setting: Callable[[str], str | None],
    kernel: str | None,
    seed: Any,
    *,
    host_arch: str | None = None,
) -> dict[str, Any] | None:
    if not kernel or seed is None:
        return None
    try:
        data = json.loads(get_setting(_cache_key(kernel, seed, host_arch)) or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def describe(device: dict[str, Any] | None) -> str | None:
    """"Apple M4 Pro · 14 核 · 32 GB" or "AMD Radeon Pro 5500M · 16 核 · 8 GB" for display."""
    if not device:
        return None
    parts = [device.get("model") or "Mac 芯片"]
    if device.get("cores"):
        parts.append(f"{device['cores']} 核")
    if device.get("memory_gb"):
        memory = device["memory_gb"]
        parts.append(f"{int(memory) if float(memory).is_integer() else memory} GB")
    return " · ".join(parts)
