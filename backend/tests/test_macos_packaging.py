"""Packaging, workflow, and cross-arch compilation checks for macOS (arm64 & x86_64)."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MACOS_PACKAGING = REPO_ROOT / "packaging" / "macos"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


# ── CloakBrowserManager.spec fail-fast dylib check ──────────────────────────


def _exec_macos_spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, create_dylib: bytes | None) -> dict:
    """Execute packaging/macos/CloakBrowserManager.spec against a synthetic repo root."""
    fake_spec_dir = tmp_path / "packaging" / "macos"
    fake_spec_dir.mkdir(parents=True)
    build_dir = tmp_path / "build" / "macos"
    build_dir.mkdir(parents=True)
    if create_dylib is not None:
        (build_dir / "libcloak_webkit_tabs.dylib").write_bytes(create_dylib)

    hooks_mod = types.ModuleType("PyInstaller.utils.hooks")
    hooks_mod.collect_data_files = lambda _pkg: []
    hooks_mod.collect_submodules = lambda _pkg, **_kw: []
    hooks_mod.copy_metadata = lambda _pkg: []
    utils_mod = types.ModuleType("PyInstaller.utils")
    utils_mod.hooks = hooks_mod
    pyinstaller_mod = types.ModuleType("PyInstaller")
    pyinstaller_mod.utils = utils_mod

    monkeypatch.setitem(sys.modules, "PyInstaller", pyinstaller_mod)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils", utils_mod)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", hooks_mod)

    captured: dict = {}

    def fake_analysis(_scripts, **kwargs):
        captured["analysis"] = kwargs
        return SimpleNamespace(pure=[], scripts=[], binaries=[], datas=kwargs.get("datas", []))

    namespace = {
        "__file__": str(fake_spec_dir / "CloakBrowserManager.spec"),
        "SPECPATH": str(fake_spec_dir),
        "Analysis": fake_analysis,
        "PYZ": lambda pure: pure,
        "EXE": lambda *args, **kwargs: ("EXE", args, kwargs),
        "COLLECT": lambda *args, **kwargs: ("COLLECT", args, kwargs),
        "BUNDLE": lambda *args, **kwargs: ("BUNDLE", args, kwargs),
    }
    spec_source = (MACOS_PACKAGING / "CloakBrowserManager.spec").read_text(encoding="utf-8")
    exec(compile(spec_source, str(MACOS_PACKAGING / "CloakBrowserManager.spec"), "exec"), namespace)
    return captured


def test_macos_spec_fails_loudly_when_webkit_dylib_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(SystemExit) as exc:
        _exec_macos_spec(tmp_path, monkeypatch, create_dylib=None)
    assert "libcloak_webkit_tabs.dylib" in str(exc.value)


def test_macos_spec_fails_loudly_when_webkit_dylib_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(SystemExit) as exc:
        _exec_macos_spec(tmp_path, monkeypatch, create_dylib=b"")
    assert "libcloak_webkit_tabs.dylib" in str(exc.value)


def test_macos_spec_bundles_webkit_dylib_when_present(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    captured = _exec_macos_spec(tmp_path, monkeypatch, create_dylib=b"\xcf\xfa\xed\xfe" + b"\x00" * 64)
    datas = captured["analysis"]["datas"]
    expected = (str(tmp_path / "build" / "macos" / "libcloak_webkit_tabs.dylib"), "backend")
    assert expected in datas


# ── build-dmg.sh CoreText, universal2 & lipo checks ─────────────────────────


def test_build_dmg_script_links_coretext_builds_universal_and_verifies_lipo():
    script = (MACOS_PACKAGING / "build-dmg.sh").read_text(encoding="utf-8")
    assert "-framework Cocoa -framework WebKit -framework CoreText" in script
    assert "-arch arm64 -arch x86_64" in script
    assert '-arch "$ARCH"' in script
    assert "lipo -info" in script
    assert "lipo -archs" in script


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sh syntax check requires sh")
def test_build_dmg_script_valid_posix_sh_syntax():
    res = subprocess.run(
        ["sh", "-n", str(MACOS_PACKAGING / "build-dmg.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


# ── panel_window.py macOS 11.0–11.2 shouldPerformDownload guard ─────────────


def _load_panel_window_module(monkeypatch: pytest.MonkeyPatch):
    """Import packaging/macos/panel_window.py with stubbed PyObjC modules."""
    objc_mod = types.ModuleType("objc")
    objc_mod.registerMetaDataForSelector = lambda *args, **kwargs: None
    objc_mod.python_method = lambda fn: fn
    objc_mod.super = super

    appkit_mod = types.ModuleType("AppKit")
    for name in (
        "NSAlert",
        "NSAlertFirstButtonReturn",
        "NSAppearance",
        "NSAppearanceNameAqua",
        "NSAppearanceNameDarkAqua",
        "NSApplication",
        "NSBackingStoreBuffered",
        "NSColor",
        "NSMakeRect",
        "NSModalResponseOK",
        "NSOpenPanel",
        "NSSavePanel",
        "NSWindow",
        "NSWindowStyleMaskClosable",
        "NSWindowStyleMaskMiniaturizable",
        "NSWindowStyleMaskResizable",
        "NSWindowStyleMaskTitled",
        "NSWorkspace",
    ):
        setattr(appkit_mod, name, object())

    foundation_mod = types.ModuleType("Foundation")
    foundation_mod.NSObject = object
    for name in ("NSURL", "NSURLRequest", "NSFileManager", "NSHomeDirectory"):
        setattr(foundation_mod, name, object())

    webkit_mod = types.ModuleType("WebKit")
    webkit_mod.WKWebView = object()
    webkit_mod.WKWebViewConfiguration = object()

    monkeypatch.setitem(sys.modules, "objc", objc_mod)
    monkeypatch.setitem(sys.modules, "AppKit", appkit_mod)
    monkeypatch.setitem(sys.modules, "Foundation", foundation_mod)
    monkeypatch.setitem(sys.modules, "WebKit", webkit_mod)

    spec = importlib.util.spec_from_file_location(
        "test_panel_window_stubbed",
        MACOS_PACKAGING / "panel_window.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_action(url_str: str, *, main_frame: bool = True, should_download: bool | None = None):
    nsurl = SimpleNamespace(absoluteString=lambda: url_str)
    attrs = {
        "request": lambda: SimpleNamespace(URL=lambda: nsurl),
        "targetFrame": lambda: SimpleNamespace(isMainFrame=lambda: main_frame),
    }
    if should_download is not None:
        attrs["shouldPerformDownload"] = lambda: should_download
    return SimpleNamespace(**attrs)


def test_panel_window_navigation_action_guards_missing_should_perform_download(monkeypatch: pytest.MonkeyPatch):
    panel_window = _load_panel_window_module(monkeypatch)
    opened: list[object] = []
    controller = SimpleNamespace(url="http://127.0.0.1:8080", _open_externally=opened.append)
    decide = panel_window.PanelWindowController.webView_decidePolicyForNavigationAction_decisionHandler_

    # macOS 11.0-11.2 WKNavigationAction has no shouldPerformDownload selector
    decisions: list[int] = []
    decide(controller, None, _fake_action("http://127.0.0.1:8080/profiles", should_download=None), decisions.append)
    assert decisions == [panel_window.POLICY_ALLOW]
    assert opened == []

    # External main-frame link still opens externally without crashing
    decisions.clear()
    decide(controller, None, _fake_action("https://example.com/", should_download=None), decisions.append)
    assert decisions == [panel_window.POLICY_CANCEL]
    assert len(opened) == 1

    # macOS 11.3+ download action routes to POLICY_DOWNLOAD
    decisions.clear()
    decide(controller, None, _fake_action("http://127.0.0.1:8080/backup.zip", should_download=True), decisions.append)
    assert decisions == [panel_window.POLICY_DOWNLOAD]

    # macOS 11.3+ non-download action routes normally
    decisions.clear()
    decide(controller, None, _fake_action("http://127.0.0.1:8080/settings", should_download=False), decisions.append)
    assert decisions == [panel_window.POLICY_ALLOW]


# ── CI & Release workflow parity ────────────────────────────────────────────


def test_ci_workflow_runs_backend_tests_and_smoke_on_intel_and_arm_macos():
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    os_matrix = ci["jobs"]["backend"]["strategy"]["matrix"]["os"]
    assert "macos-15" in os_matrix
    assert "macos-15-intel" in os_matrix
    assert "macos-latest" not in os_matrix

    steps = ci["jobs"]["backend"]["steps"]
    smoke_step = next(s for s in steps if s.get("name") == "Native runtime smoke")
    assert smoke_step["if"] == "matrix.os != 'ubuntu-latest'"
    assert "native_runtime_smoke.py" in smoke_step["run"]

    e2e_step = next(s for s in steps if s.get("name", "").startswith("Agent end-to-end"))
    assert e2e_step["if"] == "matrix.os != 'ubuntu-latest'"


def test_release_workflow_verifies_intel_and_arm_macos_bundle_and_caches_pip():
    rel = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    macos_job = rel["jobs"]["macos"]
    pairs = {(entry["runner"], entry["arch"]) for entry in macos_job["strategy"]["matrix"]["include"]}
    assert ("macos-15", "arm64") in pairs
    assert ("macos-15-intel", "x86_64") in pairs

    setup_py = next(s for s in macos_job["steps"] if str(s.get("uses", "")).startswith("actions/setup-python@"))
    assert setup_py["with"]["cache"] == "pip"
    assert "packaging/constraints.txt" in setup_py["with"]["cache-dependency-path"]

    smoke = next(s for s in macos_job["steps"] if s.get("name") == "Smoke test app bundle")["run"]
    assert "lipo -archs" in smoke
    assert "libcloak_webkit_tabs.dylib" in smoke
    assert "manager.log" in smoke

    constraints = (REPO_ROOT / "packaging" / "constraints.txt").read_text(encoding="utf-8")
    assert "cryptography==50.0.2" in constraints


# ── webkit_tabs.m availability guard & macOS clang cross-compilation ────────


def test_webkit_tabs_has_no_negated_available_guard():
    source = (MACOS_PACKAGING / "webkit_tabs.m").read_text(encoding="utf-8")
    assert "!@available" not in source


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS clang compilation check")
@pytest.mark.parametrize(
    ("arch_flags", "expected_slices"),
    [
        (["-arch", "x86_64"], {"x86_64"}),
        (["-arch", "arm64"], {"arm64"}),
        (["-arch", "arm64", "-arch", "x86_64"], {"arm64", "x86_64"}),
    ],
)
def test_webkit_tabs_compiles_cleanly_for_x86_64_arm64_and_universal(
    tmp_path: Path,
    arch_flags: list[str],
    expected_slices: set[str],
):
    if not shutil.which("clang"):
        pytest.skip("clang not installed")
    out = tmp_path / "libcloak_webkit_tabs.dylib"
    cmd = [
        "clang",
        "-O2",
        "-fobjc-arc",
        "-dynamiclib",
        *arch_flags,
        "-framework",
        "Cocoa",
        "-framework",
        "WebKit",
        "-framework",
        "CoreText",
        "-mmacosx-version-min=11.0",
        "-Wall",
        "-Wextra",
        "-Wunsupported-availability-guard",
        "-Werror",
        str(MACOS_PACKAGING / "webkit_tabs.m"),
        "-o",
        str(out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"clang failed:\n{res.stderr}"
    assert res.stderr.strip() == "", f"unexpected compiler warnings:\n{res.stderr}"
    assert out.is_file() and out.stat().st_size > 0

    lipo = subprocess.run(["lipo", "-archs", str(out)], capture_output=True, text=True, check=True)
    assert set(lipo.stdout.split()) == expected_slices
