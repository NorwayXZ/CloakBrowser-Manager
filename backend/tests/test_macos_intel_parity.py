"""Unit tests for macOS Intel (x86_64) runtime, stealth, updater, and API parity."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from backend import (
    browser_manager,
    cloak_runtime,
    desktop_app,
    fingerprint_report,
    ios_persona,
    main,
    profile_reset,
    runtime,
    seed_device,
    webkit_ios,
    xray_runtime,
)
from backend.browser_manager import BrowserManager
from backend.runtime import RuntimeConfig
from backend.updater import UpdateResult


def _thin_macho(cputype: int) -> bytes:
    """Minimal little-endian 64-bit Mach-O header."""
    return struct.pack("<II", 0xFEEDFACF, cputype) + b"\x00" * 24


def _fat_macho(cputypes: list[int]) -> bytes:
    """Minimal big-endian universal (fat) Mach-O header."""
    header = struct.pack(">II", 0xCAFEBABE, len(cputypes))
    entries = b"".join(struct.pack(">IIIII", ct, 0, 4096, 64, 12) for ct in cputypes)
    return header + entries


# ── Runtime arch / Rosetta / Mach-O / WebKit support ────────────────────────


def test_detect_host_arch_normalizes_variants():
    assert runtime.detect_host_arch("arm64") == "arm64"
    assert runtime.detect_host_arch("aarch64") == "arm64"
    assert runtime.detect_host_arch("x86_64") == "x86_64"
    assert runtime.detect_host_arch("AMD64") == "x86_64"
    assert runtime.detect_host_arch("x64") == "x86_64"


def test_macho_architectures_and_binary_matches_arch(tmp_path: Path):
    arm_bin = tmp_path / "arm_bin"
    x64_bin = tmp_path / "x64_bin"
    fat_bin = tmp_path / "fat_bin"
    script = tmp_path / "script.sh"

    arm_bin.write_bytes(_thin_macho(runtime._CPU_TYPE_ARM64))
    x64_bin.write_bytes(_thin_macho(runtime._CPU_TYPE_X86_64))
    fat_bin.write_bytes(_fat_macho([runtime._CPU_TYPE_ARM64, runtime._CPU_TYPE_X86_64]))
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

    assert runtime.macho_architectures(arm_bin) == {"arm64"}
    assert runtime.macho_architectures(x64_bin) == {"x86_64"}
    assert runtime.macho_architectures(fat_bin) == {"arm64", "x86_64"}
    assert runtime.macho_architectures(script) == set()
    assert runtime.macho_architectures(tmp_path / "missing") == set()

    assert runtime.binary_matches_arch(x64_bin, "x86_64", system="darwin") is True
    assert runtime.binary_matches_arch(arm_bin, "x86_64", system="darwin") is False
    assert runtime.binary_matches_arch(fat_bin, "x86_64", system="darwin") is True
    assert runtime.binary_matches_arch(fat_bin, "arm64", system="darwin") is True
    assert runtime.binary_matches_arch(script, "x86_64", system="darwin") is True
    assert runtime.binary_matches_arch(arm_bin, "x86_64", system="linux") is True


def test_is_rosetta_translated_non_darwin(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(runtime.sys, "platform", "linux")
    assert runtime.is_rosetta_translated() is False


def test_webkit_ios_support_gates_older_macos():
    ok_14, reason_14 = runtime.webkit_ios_support(host_os="macos", mac_ver="14.7.1")
    assert ok_14 is True and reason_14 is None

    ok_15, reason_15 = runtime.webkit_ios_support(host_os="macos", mac_ver="15.3.1")
    assert ok_15 is True and reason_15 is None

    ok_26, reason_26 = runtime.webkit_ios_support(host_os="macos", mac_ver="26.0")
    assert ok_26 is True and reason_26 is None

    ok_13, reason_13 = runtime.webkit_ios_support(host_os="macos", mac_ver="13.6.9")
    assert ok_13 is False and reason_13 and "macOS 14" in reason_13

    ok_win, reason_win = runtime.webkit_ios_support(host_os="windows", mac_ver="")
    assert ok_win is False and reason_win


# ── Updater / Rosetta self-heal / Xray & CloakRuntime Mach-O validation ─────


def test_desktop_app_asset_keyword_rosetta_self_heal(monkeypatch: pytest.MonkeyPatch):
    assert desktop_app.asset_keyword("darwin", "x86_64") == "x86_64.dmg"
    assert desktop_app.asset_keyword("darwin", "x86_64", rosetta=True) == "arm64.dmg"

    monkeypatch.setattr(desktop_app.sys, "platform", "darwin")
    monkeypatch.setattr(desktop_app.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(desktop_app, "is_rosetta_translated", lambda: True)
    assert desktop_app.asset_keyword() == "arm64.dmg"

    monkeypatch.setattr(desktop_app, "is_rosetta_translated", lambda: False)
    assert desktop_app.asset_keyword() == "x86_64.dmg"


def test_check_for_app_update_reports_asset_matched():
    release_with_x64 = {
        "tag_name": "v0.10.53",
        "html_url": "https://github.com/NorwayXZ/CloakBrowser-Manager/releases/tag/v0.10.53",
        "assets": [
            {
                "name": "CloakBrowser-Manager-0.10.53-x86_64.dmg",
                "browser_download_url": "https://dl/CloakBrowser-Manager-0.10.53-x86_64.dmg",
            }
        ],
    }
    matched = desktop_app.check_for_app_update(
        "0.10.52",
        fetch=lambda: release_with_x64,
        keyword="x86_64.dmg",
    )
    assert matched["newer"] is True
    assert matched["asset_keyword"] == "x86_64.dmg"
    assert matched["asset_matched"] is True
    assert matched["download_url"].endswith("x86_64.dmg")

    missing = desktop_app.check_for_app_update(
        "0.10.52",
        fetch=lambda: release_with_x64,
        keyword="arm64.dmg",
    )
    assert missing["newer"] is True
    assert missing["asset_keyword"] == "arm64.dmg"
    assert missing["asset_matched"] is False
    assert missing["download_url"] == release_with_x64["html_url"]


def test_xray_find_binary_rejects_wrong_macho_arch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bad_xray = tmp_path / "xray" / "xray"
    bad_xray.parent.mkdir(parents=True)
    bad_xray.write_bytes(_thin_macho(runtime._CPU_TYPE_ARM64))

    monkeypatch.setattr(xray_runtime, "_candidate_binary_paths", lambda _d: [bad_xray])
    monkeypatch.setattr(xray_runtime, "binary_matches_arch", lambda p: runtime.binary_matches_arch(p, "x86_64", system="darwin"))
    assert xray_runtime.find_xray_binary(tmp_path) is None

    bad_xray.write_bytes(_thin_macho(runtime._CPU_TYPE_X86_64))
    assert xray_runtime.find_xray_binary(tmp_path) == bad_xray


def test_cloak_runtime_rejects_wrong_macho_kernel_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    kdir = tmp_path / "chromium-156.0.8078.47.1-pro"
    exe = kdir / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(_thin_macho(runtime._CPU_TYPE_ARM64))

    monkeypatch.setattr(cloak_runtime.sys, "platform", "darwin")
    monkeypatch.setattr(cloak_runtime, "binary_matches_arch", lambda p: runtime.binary_matches_arch(p, "x86_64", system="darwin"))
    cloak_runtime._KERNEL_SCAN_CACHE.clear()
    assert cloak_runtime._executable_inside_kernel_dir(kdir) is None

    exe.write_bytes(_fat_macho([runtime._CPU_TYPE_ARM64, runtime._CPU_TYPE_X86_64]))
    assert cloak_runtime._executable_inside_kernel_dir(kdir) == exe


# ── WebKit iOS macOS 14 special-dir, macOS 13 gate, Mach-O dylib & GPU stealth ──


def test_webkit_macos14_special_directory_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_pkg = tmp_path / "pw-driver"
    fake_pkg.mkdir()
    (fake_pkg / "browsers.json").write_text(
        json.dumps({
            "browsers": [{
                "name": "webkit",
                "revision": "2370",
                "browserVersion": "27.2",
                "revisionOverrides": {
                    "mac14": "2251",
                    "mac14-arm64": "2251",
                },
            }]
        }),
        encoding="utf-8",
    )
    import playwright._impl._driver as pw_driver

    monkeypatch.setattr(pw_driver, "compute_driver_executable", lambda: (fake_pkg / "node", fake_pkg / "cli.js"))
    monkeypatch.setattr(webkit_ios.sys, "platform", "darwin")

    # Intel macOS 14 -> webkit_mac14_special-2251
    monkeypatch.setattr(webkit_ios, "_playwright_macos_host_platform", lambda: "mac14")
    meta_intel14 = webkit_ios.webkit_bundle_meta()
    assert meta_intel14["revision"] == "2251"
    assert meta_intel14["dir_name"] == "webkit_mac14_special-2251"

    cache = tmp_path / "ms-playwright"
    special_dir = cache / "webkit_mac14_special-2251"
    special_dir.mkdir(parents=True)
    (special_dir / "INSTALLATION_COMPLETE").write_text("", encoding="utf-8")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cache))
    assert webkit_ios.installed_webkit_dir() == special_dir

    # ARM64 macOS 14 -> webkit_mac14_arm64_special-2251
    monkeypatch.setattr(webkit_ios, "_playwright_macos_host_platform", lambda: "mac14-arm64")
    meta_arm14 = webkit_ios.webkit_bundle_meta()
    assert meta_arm14["dir_name"] == "webkit_mac14_arm64_special-2251"

    # Fallback glob also discovers webkit_*_special-* even when meta has no match
    monkeypatch.setattr(webkit_ios, "webkit_bundle_meta", lambda: {"revision": "", "version": "", "dir_name": ""})
    assert webkit_ios.installed_webkit_dir() == special_dir


def test_playwright_macos_host_platform_rosetta_vs_intel():
    assert webkit_ios._playwright_macos_host_platform(mac_ver="14.7.1", machine="x86_64", rosetta=False) == "mac14"
    assert webkit_ios._playwright_macos_host_platform(mac_ver="14.5", machine="x86_64", rosetta=True) == "mac14-arm64"
    assert webkit_ios._playwright_macos_host_platform(mac_ver="15.3.0", machine="x86_64", rosetta=False) == "mac15"
    assert webkit_ios._playwright_macos_host_platform(mac_ver="14.7.1", machine="arm64") == "mac14-arm64"
    assert webkit_ios._playwright_macos_host_platform(mac_ver="14.7.1", rosetta=True) == "mac14-arm64"


def test_ensure_webkit_installed_sync_blocks_macos_13_early(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(webkit_ios.sys, "platform", "darwin")
    monkeypatch.setattr(webkit_ios, "webkit_ios_support", lambda **_kw: (False, "需要 macOS 14 及以上"))
    with pytest.raises(RuntimeError, match="macOS 14"):
        webkit_ios.ensure_webkit_installed_sync()


def test_webkit_launcher_rejects_mismatched_macho_dylib(tmp_path: Path):
    wk_bin = tmp_path / "webkit"
    pw_exec = wk_bin / "Playwright.app" / "Contents" / "MacOS" / "Playwright"
    pw_exec.parent.mkdir(parents=True)
    pw_exec.write_bytes(_thin_macho(runtime._CPU_TYPE_X86_64))

    arm_dylib = tmp_path / "arm_only.dylib"
    arm_dylib.write_bytes(_thin_macho(runtime._CPU_TYPE_ARM64))

    assert webkit_ios._write_macos_headed_launcher(
        webkit_dir=tmp_path,
        webkit_bin_dir=wk_bin,
        dylib_path=arm_dylib,
        profile_name="iPhone",
        start_url="about:blank",
    ) is None

    fat_dylib = tmp_path / "universal.dylib"
    fat_dylib.write_bytes(_fat_macho([runtime._CPU_TYPE_ARM64, runtime._CPU_TYPE_X86_64]))
    launcher = webkit_ios._write_macos_headed_launcher(
        webkit_dir=tmp_path,
        webkit_bin_dir=wk_bin,
        dylib_path=fat_dylib,
        profile_name="iPhone",
        start_url="about:blank",
    )
    assert launcher is not None and launcher.is_file()


def test_webkit_ios_scripts_clamp_intel_amd_webgl_and_webgpu():
    profile = ios_persona.with_defaults({
        "id": "wk-intel",
        "platform": "ios",
        "browser_engine": "webkit",
        "fingerprint_seed": 12345,
    })
    page_js = webkit_ios.init_script(profile)
    worker_js = webkit_ios.worker_patch_bytes(profile).decode("utf-8")

    for src in (page_js, worker_js):
        assert "0x9245" in src and "'Apple Inc.'" in src
        assert "0x9246" in src and "'Apple GPU'" in src
        assert "GPUAdapterInfo" in src

    node_bin = shutil.which("node")
    if node_bin:
        probe = r"""
        const fs = require('fs');
        const vm = require('vm');
        const script = fs.readFileSync(0, 'utf8');
        function WebGLRenderingContext() {}
        WebGLRenderingContext.prototype.getSupportedExtensions = function() { return ['WEBGL_compressed_texture_s3tc', 'OES_standard_derivatives']; };
        WebGLRenderingContext.prototype.getExtension = function(n) { return n === '__cloak_brand_probe__' ? null : {}; };
        WebGLRenderingContext.prototype.getParameter = function(p) {
          if (!(this instanceof WebGLRenderingContext)) throw new TypeError('Illegal invocation');
          const u = p >>> 0;
          if (u === 0x9245) return 'Intel Inc.';
          if (u === 0x9246) return 'ANGLE (ATI Technologies Inc., AMD Radeon Pro 5500M)';
          if (u === 0x1F00) return 'WebKit';
          return null;
        };
        function GPUAdapterInfo() {}
        Object.defineProperties(GPUAdapterInfo.prototype, {
          vendor: { get() { if (!(this instanceof GPUAdapterInfo)) throw new TypeError('Illegal'); return 'intel'; }, configurable: true, enumerable: true },
          architecture: { get() { if (!(this instanceof GPUAdapterInfo)) throw new TypeError('Illegal'); return 'gen-9'; }, configurable: true, enumerable: true },
          device: { get() { if (!(this instanceof GPUAdapterInfo)) throw new TypeError('Illegal'); return 'Intel(R) UHD Graphics 630'; }, configurable: true, enumerable: true },
          description: { get() { if (!(this instanceof GPUAdapterInfo)) throw new TypeError('Illegal'); return 'Intel UHD 630'; }, configurable: true, enumerable: true },
        });
        const ctx = {
          window: null,
          WebGLRenderingContext,
          GPUAdapterInfo,
          console,
          setTimeout,
        };
        ctx.window = ctx;
        ctx.self = ctx;
        vm.runInNewContext(script, ctx);
        const gl = new ctx.WebGLRenderingContext();
        const info = new ctx.GPUAdapterInfo();
        let badThrew = false;
        try { ctx.WebGLRenderingContext.prototype.getParameter.call({}, 0x9245); } catch (e) { badThrew = e instanceof TypeError; }
        console.log(JSON.stringify({
          vendor: gl.getParameter(0x9245),
          renderer: gl.getParameter(0x9246),
          vendorStrCoerced: gl.getParameter('37445'),
          rendererStrCoerced: gl.getParameter('37446'),
          rendererUint32Wrapped: gl.getParameter(0x100009246),
          glVendor: gl.getParameter(0x1F00),
          unenabled: gl.getParameter(0x9999),
          badThrew,
          gpuVendor: info.vendor,
          gpuArch: info.architecture,
          gpuDevice: info.device,
          gpuDesc: info.description,
          toStr: ctx.WebGLRenderingContext.prototype.getParameter.toString(),
        }));
        """
        res = subprocess.run(
            [node_bin, "-e", probe],
            input=page_js,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        out = json.loads(res.stdout.strip())
        assert out["vendor"] == "Apple Inc."
        assert out["renderer"] == "Apple GPU"
        assert out["vendorStrCoerced"] == "Apple Inc."
        assert out["rendererStrCoerced"] == "Apple GPU"
        assert out["rendererUint32Wrapped"] == "Apple GPU"
        assert out["glVendor"] == "WebKit"
        assert out["unenabled"] is None
        assert out["badThrew"] is True
        assert out["gpuVendor"] == "apple"
        assert out["gpuArch"] == ""
        assert out["gpuDevice"] == ""
        assert out["gpuDesc"] == ""
        assert "[native code]" in out["toStr"]


# ── macOS Desktop stealth, preflight, seed_device, profile_reset, report ────


def test_system_chrome_init_script_uses_host_intel_arch_and_version(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(browser_manager, "detect_host_arch", lambda: "x86_64")
    monkeypatch.setattr(browser_manager, "macos_major_version", lambda: 14)

    script = browser_manager._build_fingerprint_init_script(
        locale="en-US",
        timezone="America/New_York",
        platform="macos",
    )
    assert script is not None
    assert '"macos_arch": "x86"' in script
    assert '"macos_platform_version": "14.0.0"' in script

    monkeypatch.setattr(browser_manager, "detect_host_arch", lambda: "arm64")
    monkeypatch.setattr(browser_manager, "macos_major_version", lambda: 15)
    script_arm = browser_manager._build_fingerprint_init_script(
        locale="en-US",
        timezone="America/New_York",
        platform="macos",
    )
    assert script_arm is not None
    assert '"macos_arch": "arm"' in script_arm
    assert '"macos_platform_version": "15.0.0"' in script_arm


def test_preflight_macos_intel_gpu_rosetta_and_webkit_macos13(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mgr = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    monkeypatch.setattr(browser_manager, "is_rosetta_translated", lambda: False)
    monkeypatch.setattr(browser_manager, "webkit_ios_support", lambda **_kw: (True, None))

    # Intel & AMD macOS Metal GPUs pass preflight
    for vendor, renderer in (
        ("Google Inc. (Intel)", "ANGLE (Intel Inc., ANGLE Metal Renderer: Intel(R) Iris(TM) Plus Graphics, Unspecified Version)"),
        ("Google Inc. (AMD)", "ANGLE (ATI Technologies Inc., ANGLE Metal Renderer: AMD Radeon Pro 5500M, Unspecified Version)"),
        ("Google Inc. (Apple)", "ANGLE (Apple, ANGLE Metal Renderer: Apple M4, Unspecified Version)"),
    ):
        rep = mgr.preflight({
            "id": "p-mac",
            "platform": "macos",
            "browser_engine": "cloakbrowser",
            "screen_width": 1440,
            "screen_height": 900,
            "gpu_vendor": vendor,
            "gpu_renderer": renderer,
        })
        assert not any(i["code"] == "gpu_platform_mismatch" for i in rep["issues"]), (vendor, renderer)
        assert rep["can_launch"] is True

    # Windows D3D11 and NVIDIA GPUs are still rejected on macOS
    for vendor, renderer in (
        ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics (0x00009A49) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
        ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ):
        rep = mgr.preflight({
            "id": "p-bad",
            "platform": "macos",
            "browser_engine": "cloakbrowser",
            "screen_width": 1440,
            "screen_height": 900,
            "gpu_vendor": vendor,
            "gpu_renderer": renderer,
        })
        assert any(i["code"] == "gpu_platform_mismatch" for i in rep["issues"])
        assert rep["can_launch"] is False

    # WebKit blocked on macOS < 14
    monkeypatch.setattr(browser_manager, "webkit_ios_support", lambda **_kw: (False, "当前 macOS 13 版本过旧"))
    wk_rep = mgr.preflight({
        "id": "p-ios",
        "platform": "ios",
        "browser_engine": "webkit",
        "screen_width": 393,
        "screen_height": 852,
    })
    assert wk_rep["can_launch"] is False
    assert any(i["code"] == "webkit_needs_macos_14" for i in wk_rep["issues"])

    # Rosetta warning
    monkeypatch.setattr(browser_manager, "is_rosetta_translated", lambda: True)
    ros_rep = mgr.preflight({
        "id": "p-ros",
        "platform": "macos",
        "browser_engine": "cloakbrowser",
        "screen_width": 1440,
        "screen_height": 900,
    })
    assert any(i["code"] == "macos_rosetta_mismatch" and i["severity"] == "warning" for i in ros_rep["issues"])


def test_seed_device_parses_intel_and_amd_mac_gpus_and_arch_scopes_keys():
    def _rep(renderer: str, cores: int = 12, mem: int = 8) -> dict:
        return {
            "main": {
                "navigator": {"hardwareConcurrency": cores, "deviceMemory": mem},
                "graphics": {"webgl": {"renderer": renderer}},
            }
        }

    iris = seed_device.from_report(
        _rep("ANGLE (Intel Inc., ANGLE Metal Renderer: Intel(R) Iris(TM) Plus Graphics, Unspecified Version)", 8, 8)
    )
    assert iris == {"model": "Intel Iris Plus Graphics", "cores": 8, "memory_gb": 8}
    assert seed_device.describe(iris) == "Intel Iris Plus Graphics · 8 核 · 8 GB"

    uhd = seed_device.from_report(
        _rep("ANGLE (Intel Inc., ANGLE Metal Renderer: Intel(R) UHD Graphics 630, Unspecified Version)", 12, 8)
    )
    assert uhd["model"] == "Intel UHD Graphics 630"

    amd = seed_device.from_report(
        _rep("ANGLE (ATI Technologies Inc., ANGLE Metal Renderer: AMD Radeon Pro 5500 XT, Unspecified Version)", 16, 8)
    )
    assert amd["model"] == "AMD Radeon Pro 5500 XT"

    # Regression coverage for real Intel Mac Vega, RX, and OpenGL Engine strings
    assert seed_device.from_report(_rep("AMD Radeon Pro Vega 20 OpenGL Engine"))["model"] == "AMD Radeon Pro Vega 20"
    assert seed_device.from_report(_rep("AMD Radeon Pro Vega 48 OpenGL Engine"))["model"] == "AMD Radeon Pro Vega 48"
    assert seed_device.from_report(_rep("AMD Radeon Pro Vega II Duo"))["model"] == "AMD Radeon Pro Vega II Duo"
    assert seed_device.from_report(_rep("AMD Radeon RX 580 OpenGL Engine"))["model"] == "AMD Radeon RX 580"
    assert seed_device.from_report(_rep("Intel(R) Iris(TM) Plus Graphics OpenGL Engine"))["model"] == "Intel Iris Plus Graphics"
    assert seed_device.from_report(_rep("Intel(R) Iris(TM) Plus Graphics 655 OpenGL Engine"))["model"] == "Intel Iris Plus Graphics 655"

    assert seed_device.describe({"model": None, "cores": 8, "memory_gb": 8}) == "Mac 芯片 · 8 核 · 8 GB"

    store: dict[str, str] = {}
    seed_device.save(store.__setitem__, "156.0.8078.47.1", 4242, {"model": "Apple M4", "cores": 10, "memory_gb": 8}, host_arch="arm64")
    seed_device.save(store.__setitem__, "156.0.8078.47.1", 4242, {"model": "AMD Radeon Pro 5500M", "cores": 16, "memory_gb": 8}, host_arch="x86_64")
    assert "seed_device:156.0.8078.47.1:4242" in store
    assert "seed_device:x86_64:156.0.8078.47.1:4242" in store
    assert seed_device.load(store.get, "156.0.8078.47.1", 4242, host_arch="arm64")["model"] == "Apple M4"
    assert seed_device.load(store.get, "156.0.8078.47.1", 4242, host_arch="x86_64")["model"] == "AMD Radeon Pro 5500M"


def test_profile_reset_picks_intel_presets_on_x86_64_and_apple_on_arm64():
    expected_intel_ids = {
        "mba_13_intel_2020",
        "mbp_13_intel_2020",
        "mbp_16_intel_2019",
        "mbp_16_intel_i9_2019",
        "imac_27_intel_2020",
        "imac_21_intel_2019",
        "mac_mini_intel_2018",
        "mac_pro_intel_2019",
    }
    present_intel_ids = {p["id"] for p in profile_reset.DEVICE_PRESETS if p.get("arch") == "x86_64"}
    assert present_intel_ids == expected_intel_ids

    for _ in range(15):
        intel_fields = profile_reset.fresh_identity(
            {"platform": "macos", "device_profile": "mba_13_intel_2020", "fingerprint_seed": 11111},
            host_os="macos",
            native=False,
            host_arch="x86_64",
        )
        assert intel_fields["device_profile"] in expected_intel_ids
        assert intel_fields["device_profile"] != "mba_13_intel_2020"
        assert "Apple M" not in str(intel_fields["gpu_renderer"])

        arm_fields = profile_reset.fresh_identity(
            {"platform": "macos", "device_profile": "mba_13_m1_2020", "fingerprint_seed": 11111},
            host_os="macos",
            native=False,
            host_arch="arm64",
        )
        assert arm_fields["device_profile"] not in expected_intel_ids
        assert "Apple M" in str(arm_fields["gpu_renderer"])


def test_fingerprint_report_flags_macos_arch_gpu_mismatch_and_ios_gpu_leak():
    def _base_mac(arch: str, renderer: str) -> dict:
        return {
            "main": {
                "page": {"secureContext": True},
                "navigator": {
                    "userAgent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/156.0.0.0 Safari/537.36",
                    "platform": "MacIntel",
                    "language": "en-US",
                    "languages": ["en-US"],
                    "webdriver": False,
                    "userAgentData": {
                        "brands": [{"brand": "Google Chrome", "version": "156"}],
                        "mobile": False,
                        "platform": "macOS",
                        "highEntropy": {"architecture": arch},
                    },
                },
                "intl": {
                    "dateTime": {"locale": "en-US"},
                    "number": {"locale": "en-US"},
                    "collator": {"locale": "en-US"},
                },
                "date": {"timezone": "America/New_York"},
                "screen": {"width": 1440, "height": 900, "availWidth": 1440, "outerWidth": 1440, "outerHeight": 850, "innerWidth": 1440, "innerHeight": 800},
                "graphics": {"webgl": {"vendor": "Google Inc.", "renderer": renderer}, "canvasHashA": "a", "canvasHashB": "a", "audioHashA": "b", "audioHashB": "b"},
            }
        }

    bad_x86 = fingerprint_report.analyze_fingerprint(
        _base_mac("x86", "ANGLE (Apple, ANGLE Metal Renderer: Apple M4, Unspecified Version)"),
        expected_locale="en-US", expected_timezone="America/New_York", expected_platform="macos",
        expected_screen_width=1440, expected_screen_height=900, expected_hardware_concurrency=None,
    )
    assert any(i["signal"] == "macos.arch_gpu_mismatch" for i in bad_x86["issues"])

    bad_arm = fingerprint_report.analyze_fingerprint(
        _base_mac("arm", "ANGLE (Intel Inc., ANGLE Metal Renderer: Intel(R) UHD Graphics 630, Unspecified Version)"),
        expected_locale="en-US", expected_timezone="America/New_York", expected_platform="macos",
        expected_screen_width=1440, expected_screen_height=900, expected_hardware_concurrency=None,
    )
    assert any(i["signal"] == "macos.arch_gpu_mismatch" for i in bad_arm["issues"])

    good_x86 = fingerprint_report.analyze_fingerprint(
        _base_mac("x86", "ANGLE (Intel Inc., ANGLE Metal Renderer: Intel(R) UHD Graphics 630, Unspecified Version)"),
        expected_locale="en-US", expected_timezone="America/New_York", expected_platform="macos",
        expected_screen_width=1440, expected_screen_height=900, expected_hardware_concurrency=None,
    )
    assert not any(i["signal"] == "macos.arch_gpu_mismatch" for i in good_x86["issues"])

    ios_leak = fingerprint_report.analyze_fingerprint(
        {
            "main": {
                "page": {"secureContext": True},
                "navigator": {
                    "userAgent": ios_persona.USER_AGENT_IOS_18,
                    "platform": "iPhone",
                    "language": "en-US",
                    "languages": ["en-US"],
                    "webdriver": False,
                    "maxTouchPoints": 5,
                },
                "intl": {"dateTime": {"locale": "en-US"}, "number": {"locale": "en-US"}, "collator": {"locale": "en-US"}},
                "date": {"timezone": "America/New_York"},
                "screen": {"width": 393, "height": 852, "availWidth": 393, "outerWidth": 393, "outerHeight": 852, "innerWidth": 393, "innerHeight": 852},
                "graphics": {
                    "webgl": {"vendor": "Intel Inc.", "renderer": "Intel(R) UHD Graphics 630"},
                    "canvasHashA": "a", "canvasHashB": "a", "audioHashA": "b", "audioHashB": "b",
                },
            }
        },
        expected_locale="en-US", expected_timezone="America/New_York", expected_platform="ios",
        expected_screen_width=393, expected_screen_height=852, expected_hardware_concurrency=None,
    )
    assert any(i["signal"] == "ios.desktop_gpu_leak" for i in ios_leak["issues"])


# ── API contract: /api/status and /api/update ───────────────────────────────


def test_api_status_exposes_host_arch_rosetta_and_webkit_support(
    app_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(main, "detect_host_arch", lambda: "x86_64")
    monkeypatch.setattr(main, "is_rosetta_translated", lambda: True)
    monkeypatch.setattr(main, "webkit_ios_support", lambda **_kw: (False, "需要 macOS 14"))

    res = app_client.get("/api/status")
    assert res.status_code == 200
    body = res.json()
    assert body["host_arch"] == "x86_64"
    assert body["rosetta"] is True
    assert body["webkit_ios_supported"] is False
    assert body["webkit_ios_reason"] == "需要 macOS 14"


def test_api_update_reports_asset_keyword_and_matched_for_packaged_app(
    app_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(main.desktop_app, "is_frozen", lambda: True)
    monkeypatch.setattr(main.desktop_app, "asset_keyword", lambda: "x86_64.dmg")
    monkeypatch.setattr(
        main,
        "update_from_git",
        lambda _root: UpdateResult(
            ok=True,
            updated=False,
            before="0.10.52",
            after="0.10.53",
            branch=None,
            restart_required=False,
            message="发现新版本",
            log=[],
            download_url="https://github.com/NorwayXZ/CloakBrowser-Manager/releases/tag/v0.10.53",
        ),
    )

    res = app_client.post("/api/update")
    assert res.status_code == 200
    body = res.json()
    assert body["asset_keyword"] == "x86_64.dmg"
    assert body["asset_matched"] is False
