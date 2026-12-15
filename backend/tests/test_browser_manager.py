"""Tests for browser_manager pure functions — proxy parsing, fingerprint args, profile defaults."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from backend.browser_manager import (
    _build_locale_timezone_env,
    _browser_exit_reason,
    _chrome_proxy_args,
    _build_fingerprint_init_script,
    _build_worker_fingerprint_patch,
    _clean_startup_urls,
    _append_unpacked_extension_arg,
    _init_profile_defaults,
    _launch_cloakbrowser_manual_process,
    _launch_system_chrome_manual_process,
    _launch_system_chrome_persistent_context_async,
    _locale_fallbacks,
    _normalize_proxy,
    _parse_profile_cookies,
    _playwright_proxy,
    _quarantine_macos_cloak_sync_data,
    _startup_urls_for_profile,
    _sync_profile_locale,
    _sync_macos_window_after_launch,
    _sync_native_window_placement,
    _sync_session_restore,
    _sync_cookie_import_extension,
    _validate_proxy,
    BrowserManager,
    RunningProfile,
)
from backend.runtime import RuntimeConfig

DOCKER_RUNTIME = RuntimeConfig(
    host_os="linux",
    runtime_mode="docker",
    viewer_mode="vnc",
    data_dir=Path("/data"),
)
NATIVE_RUNTIME = RuntimeConfig(
    host_os="windows",
    runtime_mode="native",
    viewer_mode="native-window",
    data_dir=Path("C:/manager-data"),
)


@pytest.fixture(autouse=True)
def _disable_live_geo_lookups(monkeypatch: pytest.MonkeyPatch):
    from backend import browser_manager as module

    lookup = AsyncMock(side_effect=RuntimeError("GeoIP unavailable in unit test"))
    monkeypatch.setattr(module, "fetch_proxy_geo", lookup)
    return lookup


# ── _normalize_proxy ─────────────────────────────────────────────────────────


def test_normalize_already_http():
    assert _normalize_proxy("http://user:pass@host:8080") == "http://user:pass@host:8080"


def test_normalize_already_https():
    assert _normalize_proxy("https://host:443") == "https://host:443"


def test_normalize_already_socks5():
    assert _normalize_proxy("socks5://host:1080") == "socks5://host:1080"


def test_normalize_preserves_xray_share_link():
    link = "vless://11111111-1111-1111-1111-111111111111@example.com:443"
    assert _normalize_proxy(link) == link


def test_normalize_host_port_user_pass():
    assert _normalize_proxy("proxy.com:8080:myuser:mypass") == "http://myuser:mypass@proxy.com:8080"


def test_normalize_host_port_only():
    assert _normalize_proxy("proxy.com:8080") == "http://proxy.com:8080"


def test_normalize_three_parts():
    # 3 parts doesn't match any pattern — returned as-is
    assert _normalize_proxy("a:b:c") == "a:b:c"


def test_normalize_five_parts():
    # 5 parts doesn't match — returned as-is
    assert _normalize_proxy("a:b:c:d:e") == "a:b:c:d:e"


def test_normalize_empty_parts():
    # host:port:user:pass with empty parts
    result = _normalize_proxy(":8080:user:pass")
    assert result == "http://user:pass@:8080"


# ── _validate_proxy ──────────────────────────────────────────────────────────


def test_validate_valid_http():
    _validate_proxy("http://proxy.com:8080")  # should not raise


def test_validate_valid_socks5():
    _validate_proxy("socks5://proxy.com:1080")  # should not raise


def test_validate_valid_with_auth():
    _validate_proxy("http://user:pass@proxy.com:8080")  # should not raise


def test_validate_vless_share_link():
    _validate_proxy("vless://11111111-1111-1111-1111-111111111111@example.com:443")


def test_validate_bad_scheme():
    with pytest.raises(ValueError, match="Invalid proxy scheme 'ftp'"):
        _validate_proxy("ftp://host:80")


def test_validate_no_hostname():
    with pytest.raises(ValueError, match="missing hostname"):
        _validate_proxy("http://:8080")


def test_validate_no_port():
    with pytest.raises(ValueError, match="missing port"):
        _validate_proxy("http://host")


def test_playwright_proxy_bypasses_manager_loopback():
    settings = _playwright_proxy("http://proxy.example:8080")

    assert settings == {
        "server": "http://proxy.example:8080",
        "bypass": "127.0.0.1,localhost,[::1]",
    }


def test_chrome_proxy_dns_policy_keeps_manager_loopback_reachable():
    args = _chrome_proxy_args("socks5://192.0.2.10:10911")

    bypass = next(arg for arg in args if arg.startswith("--proxy-bypass-list="))
    resolver = next(arg for arg in args if arg.startswith("--host-resolver-rules="))
    assert "127.0.0.1" in bypass
    assert "EXCLUDE 127.0.0.1" in resolver
    assert "EXCLUDE localhost" in resolver
    assert "EXCLUDE ::1" in resolver
    assert "cloakbrowser.dev" not in bypass
    assert "cloakbrowser.dev" not in resolver


def test_chrome_proxy_dns_policy_hides_the_unsupported_flag_bar():
    args = _chrome_proxy_args("socks5://192.0.2.10:10911")

    assert "--test-type" in args


@pytest.mark.asyncio
async def test_wait_until_running_waits_for_an_in_flight_launch():
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._launching.add("p1")
    running = MagicMock()

    async def finish_launch():
        await asyncio.sleep(0.2)
        manager.running["p1"] = running
        manager._launching.discard("p1")

    task = asyncio.create_task(finish_launch())
    assert await manager.wait_until_running("p1", timeout=5) is running
    await task


@pytest.mark.asyncio
async def test_wait_until_running_gives_up_after_timeout():
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._launching.add("p1")

    assert await manager.wait_until_running("p1", timeout=0.2) is None
    assert await manager.wait_until_running("never-launched") is None


def test_chrome_proxy_args_are_empty_for_direct_connection():
    assert _chrome_proxy_args(None) == []


def test_cloak_proxy_bypasses_license_host():
    args = _chrome_proxy_args(
        "socks5://192.0.2.10:10911",
        bypass_license_host=True,
    )

    bypass = next(arg for arg in args if arg.startswith("--proxy-bypass-list="))
    resolver = next(arg for arg in args if arg.startswith("--host-resolver-rules="))
    assert "cloakbrowser.dev" in bypass
    assert "EXCLUDE cloakbrowser.dev" in resolver


def test_license_exit_code_has_actionable_reason():
    assert _browser_exit_reason(76) == (
        "启动失败：授权并发已满，请先关闭其他伪装画像（免费版仅支持 1 个）"
    )
    assert _browser_exit_reason(42) == "异常退出（代码 42）"


# ── startup URLs ─────────────────────────────────────────────────────────────


def test_clean_startup_urls_keeps_web_urls_and_normalizes_domains():
    assert _clean_startup_urls([
        "https://ip.skk.moe/",
        "example.com/path",
        "chrome://settings",
        "--bad-flag",
        "",
    ]) == ["https://ip.skk.moe/", "https://example.com/path"]


def test_startup_urls_for_profile_falls_back_to_local_status_page():
    assert _startup_urls_for_profile({"startup_urls": []}, "profile-1") == [
        "http://127.0.0.1:8080/profile/profile-1/start",
    ]


# ── _build_fingerprint_args ──────────────────────────────────────────────────

# Use the BrowserManager instance to call the method
_mgr = BrowserManager(DOCKER_RUNTIME)


def test_build_args_always_includes_base():
    args = _mgr._build_fingerprint_args({})
    assert "--use-angle=swiftshader" in args
    assert "--disable-infobars" not in args
    assert "--test-type" not in args


def test_build_args_seed():
    args = _mgr._build_fingerprint_args({"fingerprint_seed": 42})
    assert "--fingerprint=42" in args


def test_build_args_no_seed():
    args = _mgr._build_fingerprint_args({"fingerprint_seed": None})
    assert not any(a.startswith("--fingerprint=") for a in args)


def test_build_args_platform():
    args = _mgr._build_fingerprint_args({"platform": "macos"})
    assert "--fingerprint-platform=macos" in args


def test_build_args_gpu():
    args = _mgr._build_fingerprint_args({
        "gpu_vendor": "NVIDIA Corporation",
        "gpu_renderer": "NVIDIA GeForce RTX 3070",
    })
    assert "--fingerprint-gpu-vendor=NVIDIA Corporation" in args
    assert "--fingerprint-gpu-renderer=NVIDIA GeForce RTX 3070" in args


def test_build_args_hardware_concurrency():
    args = _mgr._build_fingerprint_args({"hardware_concurrency": 8})
    assert "--fingerprint-hardware-concurrency=8" in args


def test_build_args_device_memory():
    args = _mgr._build_fingerprint_args({"device_memory": 8})
    assert "--fingerprint-device-memory=8" in args


def test_build_args_screen():
    args = _mgr._build_fingerprint_args({"screen_width": 2560, "screen_height": 1440})
    assert "--fingerprint-screen-width=2560" in args
    assert "--fingerprint-screen-height=1440" in args


def test_build_args_empty_profile():
    args = _mgr._build_fingerprint_args({})
    assert args == ["--use-angle=swiftshader"]


def test_native_build_args_do_not_force_software_gl():
    args = BrowserManager(NATIVE_RUNTIME)._build_fingerprint_args({})
    assert "--use-angle=swiftshader" not in args


def test_native_macos_uses_seed_derived_hardware_profile(tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    args = manager._build_fingerprint_args({
        "fingerprint_seed": 89168,
        "platform": "macos",
        "gpu_vendor": "Google Inc. (Apple)",
        "gpu_renderer": "ANGLE (Apple, Apple M1 Max)",
        "hardware_concurrency": 10,
        "device_memory": 8,
        "screen_width": 1512,
        "screen_height": 982,
    })

    assert args == [
        "--fingerprint=89168",
        "--fingerprint-platform=macos",
        "--fingerprint-noise=false",
        "--fingerprint-screen-width=1512",
        "--fingerprint-screen-height=982",
    ]


def test_preflight_blocks_cross_platform_profile(tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    result = manager.preflight({
        "platform": "windows",
        "browser_engine": "cloakbrowser",
        "screen_width": 1920,
        "screen_height": 1080,
    })

    assert result["can_launch"] is False
    assert any(issue["code"] == "host_platform_mismatch" for issue in result["issues"])


def test_preflight_blocks_headless_native_profile(tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    result = manager.preflight({
        "platform": "macos",
        "browser_engine": "cloakbrowser",
        "screen_width": 1470,
        "screen_height": 956,
        "headless": True,
    })

    assert result["can_launch"] is False
    assert any(issue["code"] == "native_headless_unsupported" for issue in result["issues"])


def test_preflight_describes_system_chrome_limits(tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    result = manager.preflight({
        "platform": "macos",
        "browser_engine": "system_chrome",
        "device_profile": "mbp_14_m4_2024",
        "screen_width": 1512,
        "screen_height": 982,
        "gpu_vendor": "Google Inc. (Apple)",
    })

    assert result["can_launch"] is True
    assert any(issue["code"] == "system_chrome_native_only" for issue in result["issues"])


def test_docker_system_chrome_profile_uses_cloakbrowser_runtime():
    manager = BrowserManager(DOCKER_RUNTIME)

    assert manager._browser_engine({"browser_engine": "system_chrome"}) == "cloakbrowser"


def test_native_windows_auto_uses_system_chrome():
    manager = BrowserManager(NATIVE_RUNTIME)

    assert manager._browser_engine({}) == "system_chrome"


def test_native_macos_auto_uses_system_chrome(tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))

    assert manager._browser_engine({"browser_engine": "auto"}) == "system_chrome"


# ── launch_args appended to extra_args ────────────────────────────────────────


def test_launch_args_appended_to_fingerprint_args():
    """launch_args from profile should appear in the args list after fingerprint args."""
    profile = {
        "fingerprint_seed": 42,
        "platform": "windows",
        "launch_args": ["--load-extension=/tmp/ext", "--disable-features=Foo"],
    }
    args = _mgr._build_fingerprint_args(profile)
    args += profile.get("launch_args") or []
    assert "--load-extension=/tmp/ext" in args
    assert "--disable-features=Foo" in args
    # Fingerprint args still present
    assert "--fingerprint=42" in args


def test_launch_args_empty_no_effect():
    profile = {"launch_args": []}
    args = _mgr._build_fingerprint_args(profile)
    base_count = len(args)
    args += profile.get("launch_args") or []
    assert len(args) == base_count


def test_launch_args_none_no_effect():
    profile = {"launch_args": None}
    args = _mgr._build_fingerprint_args(profile)
    base_count = len(args)
    args += profile.get("launch_args") or []
    assert len(args) == base_count


# ── runtime-specific launch behavior ─────────────────────────────────────────


def _launch_profile(tmp_path: Path) -> dict:
    return {
        "id": "profile-1",
        "name": "Native",
        "user_data_dir": str(tmp_path / "profile-1"),
        "screen_width": 1920,
        "screen_height": 1080,
        "browser_engine": "cloakbrowser",
        "launch_args": [],
    }


@pytest.mark.asyncio
async def test_native_launch_skips_vnc_and_display(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    manager = BrowserManager(NATIVE_RUNTIME)
    manager.vnc.allocate = AsyncMock()
    manager.vnc.start_vnc = AsyncMock()
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())
    running = await manager.launch(_launch_profile(tmp_path))

    assert running.display is None
    assert running.ws_port is None
    assert running.context is None
    assert running.cdp_port is None
    assert running.launch_mode == "manual"
    manager.vnc.allocate.assert_not_awaited()
    manager.vnc.start_vnc.assert_not_awaited()
    options = manual_launch.call_args.kwargs
    assert "env" not in options
    assert options["viewport"] == {"width": 1920, "height": 1080}
    assert "--use-angle=swiftshader" not in options["args"]
    assert "--restore-last-session" in options["args"]
    assert not any(arg.startswith("--remote-debugging") for arg in options["args"])


@pytest.mark.asyncio
async def test_native_launch_follows_the_real_display(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    monkeypatch.setattr(module, "primary_screen_size", lambda: (2560, 1440))
    manager = BrowserManager(NATIVE_RUNTIME)
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())

    running = await manager.launch(_launch_profile(tmp_path))

    options = manual_launch.call_args.kwargs
    assert options["viewport"] == {"width": 2560, "height": 1440}
    assert "--fingerprint-screen-width=2560" in options["args"]
    assert "--fingerprint-screen-height=1440" in options["args"]
    assert running.screen == (2560, 1440)


@pytest.mark.asyncio
async def test_native_launch_keeps_a_custom_screen(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    monkeypatch.setattr(module, "primary_screen_size", lambda: (2560, 1440))
    manager = BrowserManager(NATIVE_RUNTIME)
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())
    profile = {
        **_launch_profile(tmp_path),
        "fingerprint_options": {"screen": "custom"},
    }

    running = await manager.launch(profile)

    assert manual_launch.call_args.kwargs["viewport"] == {"width": 1920, "height": 1080}
    assert "--fingerprint-screen-width=1920" in manual_launch.call_args.kwargs["args"]
    assert running.screen == (1920, 1080)


def test_follow_real_screen_only_for_native_cloakbrowser(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    monkeypatch.setattr(module, "primary_screen_size", lambda: (2560, 1440))
    profile = {"browser_engine": "cloakbrowser", "screen_width": 1512, "screen_height": 982}

    native = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    docker = BrowserManager(RuntimeConfig("linux", "docker", "vnc", tmp_path))

    assert native.follow_real_screen(profile)["screen_width"] == 2560
    assert native.follow_real_screen({**profile, "browser_engine": "system_chrome"}) == {
        **profile, "browser_engine": "system_chrome",
    }
    assert docker.follow_real_screen(profile) == profile
    monkeypatch.setattr(module, "primary_screen_size", lambda: None)
    assert native.follow_real_screen(profile) == profile


@pytest.mark.asyncio
async def test_fixed_language_overrides_exit_ip_locale(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    async def japan_geo(_proxy):
        return {"ip": "153.224.77.139", "timezone": "Asia/Tokyo", "suggested_locale": "ja-JP"}

    monkeypatch.setattr(module, "fetch_proxy_geo", japan_geo)
    manager = BrowserManager(NATIVE_RUNTIME)
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())
    profile = {
        **_launch_profile(tmp_path),
        "geoip": True,
        "fingerprint_options": {"language": "zh-CN"},
    }

    running = await manager.launch(profile)

    options = manual_launch.call_args.kwargs
    assert options["locale"] == "zh-CN"
    assert options["timezone"] == "Asia/Tokyo"
    assert "--lang=zh-CN" in options["args"]
    assert "--fingerprint-locale=zh-CN" in options["args"]
    assert not any(arg.startswith("--accept-lang") for arg in options["args"])
    assert running.effective_locale == "zh-CN"
    prefs = json.loads((tmp_path / "profile-1" / "Default" / "Preferences").read_text(encoding="utf-8"))
    assert prefs["intl"]["accept_languages"] == "zh-CN,zh"


@pytest.mark.asyncio
async def test_language_put_first_in_settings_drives_the_whole_browser(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    async def japan_geo(_proxy):
        return {"ip": "153.224.77.139", "timezone": "Asia/Tokyo", "suggested_locale": "ja-JP"}

    monkeypatch.setattr(module, "fetch_proxy_geo", japan_geo)
    manager = BrowserManager(NATIVE_RUNTIME)
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())
    profile = {**_launch_profile(tmp_path), "geoip": True}
    user_data_dir = tmp_path / "profile-1"

    await manager.launch(profile)
    assert manual_launch.call_args.kwargs["locale"] == "ja-JP"
    manager.running.clear()

    # The user puts Chinese first under Settings > Languages.
    _set_web_languages(user_data_dir, "zh-CN,ja")
    running = await manager.launch(profile)

    options = manual_launch.call_args.kwargs
    assert options["locale"] == "zh-CN"
    assert options["timezone"] == "Asia/Tokyo"
    assert "--lang=zh-CN" in options["args"]
    assert "--fingerprint-locale=zh-CN" in options["args"]
    assert running.effective_locale == "zh-CN"
    prefs = json.loads((user_data_dir / "Default" / "Preferences").read_text(encoding="utf-8"))
    assert prefs["intl"]["accept_languages"] == "zh-CN,ja-JP,ja"


@pytest.mark.parametrize(("raw", "expected"), [("zh_cn", "zh-CN"), ("en-us", "en-US"), ("ja", "ja"), ("", None)])
def test_fixed_language_is_normalized(raw, expected):
    from backend.models import FingerprintOptions

    assert FingerprintOptions(language=raw).language == expected


def test_fixed_language_rejects_garbage():
    from pydantic import ValidationError

    from backend.models import FingerprintOptions

    with pytest.raises(ValidationError):
        FingerprintOptions(language="chinese please")


def test_preflight_warns_when_custom_screen_differs_from_display(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    monkeypatch.setattr(module, "primary_screen_size", lambda: (2560, 1440))
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    base = {
        "platform": "macos",
        "browser_engine": "cloakbrowser",
        "screen_width": 1512,
        "screen_height": 982,
    }

    custom = manager.preflight({**base, "fingerprint_options": {"screen": "custom"}})
    following = manager.preflight(base)

    assert any(issue["code"] == "screen_differs_from_display" for issue in custom["issues"])
    assert not any(issue["code"] == "screen_differs_from_display" for issue in following["issues"])


@pytest.mark.asyncio
async def test_manual_launch_adds_profile_local_cookie_importer(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    manager = BrowserManager(NATIVE_RUNTIME)
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())
    profile = {
        **_launch_profile(tmp_path),
        "cookies_json": '[{"name":"sid","value":"abc","domain":"example.com","path":"/"}]',
    }

    await manager.launch(profile)

    args = manual_launch.call_args.kwargs["args"]
    importer_args = [arg for arg in args if arg.startswith("--load-extension=")]
    assert len(importer_args) == 1
    ext_dir = tmp_path / "profile-1" / "manager-cookie-importer"
    assert (ext_dir / "runtime_config.json").exists()
    assert not (ext_dir / "cookies.json").exists()


@pytest.mark.asyncio
async def test_system_chrome_native_window_uses_direct_chrome_launch(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module
    import playwright.async_api

    class FakeProcess:
        returncode: int | None = None

        def __init__(self) -> None:
            self.terminated = False
            self.killed = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = 0

        def kill(self):
            self.killed = True
            self.returncode = -9

        def wait(self, timeout=None):
            self.returncode = 0 if self.returncode is None else self.returncode
            return self.returncode

    context = MagicMock()
    context.close = AsyncMock()
    browser = MagicMock(contexts=[context])
    browser.close = AsyncMock()
    chromium = MagicMock()
    chromium.connect_over_cdp = AsyncMock(return_value=browser)
    playwright_runtime = MagicMock(chromium=chromium)
    playwright_runtime.stop = AsyncMock()
    playwright_controller = MagicMock()
    playwright_controller.start = AsyncMock(return_value=playwright_runtime)
    fake_process = FakeProcess()
    popen_calls = []

    def fake_popen(command, **kwargs):
        popen_calls.append((command, kwargs))
        return fake_process

    monkeypatch.setattr(
        module,
        "_resolve_system_chrome_executable",
        lambda: Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    )
    monkeypatch.setattr(module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        playwright.async_api,
        "async_playwright",
        MagicMock(return_value=playwright_controller),
    )

    returned = await _launch_system_chrome_persistent_context_async(
        user_data_dir=tmp_path / "profile",
        headless=False,
        args=["--restore-last-session", "--remote-debugging-port=53123"],
    )

    assert returned is context
    chromium.connect_over_cdp.assert_awaited_once_with("http://127.0.0.1:53123")
    command = popen_calls[0][0]
    assert command[0].endswith("Google Chrome")
    assert f"--user-data-dir={tmp_path / 'profile'}" in command
    assert "--remote-debugging-port=53123" in command
    assert "--remote-debugging-address=127.0.0.1" in command
    assert "--no-first-run" in command
    assert "--no-default-browser-check" in command
    assert "--use-mock-keychain" in command
    assert not any("--remote-debugging-pipe" in arg for arg in command)
    assert not any("AutomationControlled" in arg for arg in command)

    await context.close()

    browser.close.assert_awaited_once()
    playwright_runtime.stop.assert_awaited_once()
    assert fake_process.terminated is True


def test_system_chrome_manual_process_has_no_cdp_flags(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    popen_calls = []
    fake_process = MagicMock()

    def fake_popen(command, **kwargs):
        popen_calls.append((command, kwargs))
        return fake_process

    monkeypatch.setattr(
        module,
        "_resolve_system_chrome_executable",
        lambda: Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    )
    monkeypatch.setattr(module.subprocess, "Popen", fake_popen)

    returned = _launch_system_chrome_manual_process(
        user_data_dir=tmp_path / "profile",
        args=["--restore-last-session"],
        proxy="socks5://127.0.0.1:1080",
        locale="zh-TW",
        start_url="http://127.0.0.1:8080/profile/profile-1/start",
    )

    assert returned is fake_process
    command = popen_calls[0][0]
    assert command[0].endswith("Google Chrome")
    assert f"--user-data-dir={tmp_path / 'profile'}" in command
    assert "--remote-debugging-address=127.0.0.1" not in command
    assert not any(arg.startswith("--remote-debugging-port") for arg in command)
    assert "--proxy-server=socks5://127.0.0.1:1080" in command
    assert "--lang=zh-TW" in command
    assert command[-1] == "http://127.0.0.1:8080/profile/profile-1/start"


def test_cloakbrowser_manual_process_injects_license_env(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module
    import sys
    import types

    cloakbrowser_package = sys.modules["cloakbrowser"]
    download_module = types.ModuleType("cloakbrowser.download")
    license_module = types.ModuleType("cloakbrowser.license")

    popen_calls = []
    fake_process = MagicMock()

    def fake_popen(command, **kwargs):
        popen_calls.append((command, kwargs))
        return fake_process

    download_module.ensure_binary = lambda: str(tmp_path / "Chromium")
    license_module.resolve_license_key = lambda: "test-license"
    license_module.mint_denial_file = lambda: None
    license_module.build_launch_env = lambda **kwargs: {
        **kwargs["user_env"],
        "CLOAKBROWSER_LICENSE_KEY": "test-license",
    }
    monkeypatch.setattr(
        cloakbrowser_package,
        "build_args",
        lambda _stealth, extra_args, **_: list(extra_args or []),
        raising=False,
    )
    monkeypatch.setattr(
        sys.modules["cloakbrowser.config"],
        "binary_supports_maximized_window",
        lambda: False,
        raising=False,
    )
    monkeypatch.setitem(sys.modules, "cloakbrowser.download", download_module)
    monkeypatch.setitem(sys.modules, "cloakbrowser.license", license_module)
    monkeypatch.setattr(module.subprocess, "Popen", fake_popen)
    (tmp_path / "Chromium").touch()

    returned = _launch_cloakbrowser_manual_process(
        user_data_dir=tmp_path / "profile",
        env={"HOME": str(tmp_path)},
    )

    assert returned is fake_process
    assert popen_calls[0][1]["env"]["CLOAKBROWSER_LICENSE_KEY"] == "test-license"
    assert "--use-mock-keychain" in popen_calls[0][0]


def test_macos_window_normalizer_targets_launched_process(monkeypatch):
    from backend import browser_manager as module

    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return MagicMock(returncode=0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(module.sys, "platform", "darwin")
    process = MagicMock(pid=12345)

    _sync_macos_window_after_launch(process, {"width": 1512, "height": 982})

    assert calls
    assert calls[0][0][:2] == ["/usr/bin/osascript", "-e"]
    assert "unix id is 12345" in calls[0][0][2]
    assert "set size of front window of targetProcess to {1512, 982}" in calls[0][0][2]


@pytest.mark.asyncio
async def test_system_chrome_manual_launch_does_not_reserve_cdp(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    fake_process = MagicMock()
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))

    async def idle_watch(*_args, **_kwargs):
        await asyncio.sleep(60)

    monkeypatch.setattr(module, "_launch_system_chrome_manual_process", MagicMock(return_value=fake_process))
    monkeypatch.setattr(manager, "_watch_process", idle_watch)

    running = await manager.launch({
        **_launch_profile(tmp_path),
        "browser_engine": "system_chrome",
    })

    assert running.context is None
    assert running.cdp_port is None
    assert running.launch_mode == "manual"
    assert running.browser_process is fake_process
    assert manager._cdp_ports == set()

    await manager.stop("profile-1")


@pytest.mark.asyncio
async def test_manual_launch_adds_self_check_tab_when_restoring_session(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    user_data_dir = tmp_path / "profile-1"
    sessions_dir = user_data_dir / "Default" / "Sessions"
    sessions_dir.mkdir(parents=True)
    (sessions_dir / "Session_1").write_bytes(b"restorable")
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())

    await manager.launch({
        **_launch_profile(tmp_path),
        "user_data_dir": str(user_data_dir),
        "startup_urls": ["https://example.com/should-not-duplicate"],
    })

    assert manual_launch.call_args.kwargs["start_urls"] == [
        "http://127.0.0.1:8080/profile/profile-1/start"
    ]


@pytest.mark.asyncio
async def test_native_system_chrome_keeps_restored_tabs(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    blank_page = MagicMock(url="about:blank")
    blank_page.goto = AsyncMock()
    blank_page.bring_to_front = AsyncMock()
    restored_page = MagicMock(url="https://example.com/")
    context = MagicMock(pages=[blank_page, restored_page])
    context.add_init_script = AsyncMock()
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    manager._wait_for_cdp = AsyncMock()
    launch = AsyncMock(return_value=context)
    monkeypatch.setattr(module, "_launch_system_chrome_persistent_context_async", launch)

    await manager.launch({
        **_launch_profile(tmp_path),
        "browser_engine": "system_chrome",
    }, launch_mode="debug")

    assert "--restore-last-session" in launch.await_args.kwargs["args"]
    blank_page.goto.assert_not_awaited()
    blank_page.bring_to_front.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_system_chrome_replaces_blank_start_page(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    page = MagicMock(url="about:blank")
    page.goto = AsyncMock()
    page.bring_to_front = AsyncMock()
    context = MagicMock(pages=[page])
    context.add_init_script = AsyncMock()
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    manager._wait_for_cdp = AsyncMock()
    launch = AsyncMock(return_value=context)
    monkeypatch.setattr(module, "_launch_system_chrome_persistent_context_async", launch)

    await manager.launch({
        **_launch_profile(tmp_path),
        "browser_engine": "system_chrome",
    }, launch_mode="debug")

    page.goto.assert_awaited_once_with(
        "http://127.0.0.1:8080/profile/profile-1/start",
        wait_until="domcontentloaded",
    )
    page.bring_to_front.assert_awaited_once()


@pytest.mark.asyncio
async def test_macos_cloak_debug_uses_direct_process_launcher(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    context = MagicMock(pages=[])
    context.add_init_script = AsyncMock()
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    manager._wait_for_cdp = AsyncMock()
    launch = AsyncMock(return_value=context)
    package_launch = AsyncMock()
    monkeypatch.setattr(module, "_launch_cloakbrowser_persistent_context_async", launch)
    monkeypatch.setattr(module, "launch_persistent_context_async", package_launch)

    await manager.launch({
        **_launch_profile(tmp_path),
        "locale": "en-US",
    }, launch_mode="debug")

    launch.assert_awaited_once()
    package_launch.assert_not_awaited()
    args = launch.await_args.kwargs["args"]
    assert "--lang=en-US" in args
    assert "--fingerprint-locale=en-US" in args
    assert not any(arg.startswith(("-AppleLanguages", "-AppleLocale")) for arg in args)
    assert "(en-US)" not in args
    assert "en_US" not in args


@pytest.mark.asyncio
async def test_native_close_event_releases_session(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    context = MagicMock(pages=[])
    context.add_init_script = AsyncMock()
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._wait_for_cdp = AsyncMock()
    monkeypatch.setattr(
        module,
        "launch_persistent_context_async",
        AsyncMock(return_value=context),
    )
    running = await manager.launch(_launch_profile(tmp_path), launch_mode="debug")
    close_callback = context.on.call_args.args[1]

    await close_callback(context)

    assert "profile-1" not in manager.running
    assert running.cdp_port not in manager._cdp_ports


@pytest.mark.asyncio
async def test_launch_rejects_user_debugging_flags(tmp_path: Path):
    manager = BrowserManager(NATIVE_RUNTIME)
    profile = _launch_profile(tmp_path)
    profile["launch_args"] = ["--remote-debugging-address=0.0.0.0"]

    with pytest.raises(ValueError, match="Manager owns remote debugging"):
        await manager.launch(profile)

    assert "profile-1" not in manager._launching
    assert manager._cdp_ports == set()


@pytest.mark.asyncio
async def test_docker_launch_keeps_vnc_display(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    context = MagicMock()
    context.pages = []
    context.add_init_script = AsyncMock()
    manager = BrowserManager(DOCKER_RUNTIME)
    manager.vnc.allocate = AsyncMock(return_value=(100, 6100))
    manager.vnc.start_vnc = AsyncMock()
    manager._wait_for_cdp = AsyncMock()
    launch = AsyncMock(return_value=context)
    monkeypatch.setattr(module, "launch_persistent_context_async", launch)

    running = await manager.launch(_launch_profile(tmp_path), launch_mode="debug")

    assert running.display == 100
    assert running.ws_port == 6100
    manager.vnc.start_vnc.assert_awaited_once()
    options = launch.await_args.kwargs
    assert options["env"]["DISPLAY"] == ":100"
    assert options["viewport"] == {"width": 1920, "height": 947}
    assert "--use-angle=swiftshader" in options["args"]


@pytest.mark.asyncio
async def test_launch_retries_failed_cdp_and_closes_first_context(
    monkeypatch,
    tmp_path: Path,
):
    from backend import browser_manager as module

    first_context = MagicMock(pages=[])
    first_context.close = AsyncMock()
    second_context = MagicMock(pages=[])
    second_context.add_init_script = AsyncMock()
    second_context.close = AsyncMock()
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._wait_for_cdp = AsyncMock(side_effect=[TimeoutError("busy"), None])
    launch = AsyncMock(side_effect=[first_context, second_context])
    monkeypatch.setattr(module, "launch_persistent_context_async", launch)

    running = await manager.launch(_launch_profile(tmp_path), launch_mode="debug")

    assert launch.await_count == 2
    first_context.close.assert_awaited_once()
    assert running.cdp_port in manager._cdp_ports


@pytest.mark.asyncio
async def test_stop_releases_native_cdp_port():
    manager = BrowserManager(NATIVE_RUNTIME)
    context = MagicMock()
    context.close = AsyncMock()
    port = manager._reserve_cdp_port()
    manager.running["profile-1"] = module_running = RunningProfile(
        "profile-1", context, port
    )

    await manager.stop("profile-1")

    context.close.assert_awaited_once()
    assert module_running.cdp_port not in manager._cdp_ports
    assert "profile-1" not in manager.running


# ── CDP reservation and verification ─────────────────────────────────────────


def test_reserve_cdp_port_tracks_unique_ports():
    manager = BrowserManager(NATIVE_RUNTIME)
    first = manager._reserve_cdp_port()
    second = manager._reserve_cdp_port()
    assert first != second
    assert manager._cdp_ports == {first, second}


def test_release_cdp_port_is_idempotent():
    manager = BrowserManager(NATIVE_RUNTIME)
    port = manager._reserve_cdp_port()
    manager._release_cdp_port(port)
    manager._release_cdp_port(port)
    assert port not in manager._cdp_ports


@pytest.mark.asyncio
async def test_wait_for_cdp_verifies_debugger_port(monkeypatch):
    manager = BrowserManager(NATIVE_RUNTIME)
    fetch = AsyncMock(return_value={
        "webSocketDebuggerUrl": "ws://127.0.0.1:53123/devtools/browser/test",
    })
    monkeypatch.setattr(manager, "_fetch_cdp_version", fetch)
    await manager._wait_for_cdp(53123, timeout=0.1)


@pytest.mark.asyncio
async def test_wait_for_cdp_rejects_wrong_debugger_port(monkeypatch):
    manager = BrowserManager(NATIVE_RUNTIME)
    fetch = AsyncMock(return_value={
        "webSocketDebuggerUrl": "ws://127.0.0.1:53124/devtools/browser/test",
    })
    monkeypatch.setattr(manager, "_fetch_cdp_version", fetch)
    with pytest.raises(TimeoutError, match="was not ready"):
        await manager._wait_for_cdp(53123, timeout=0.01)


# ── _init_profile_defaults ───────────────────────────────────────────────────


def test_init_creates_bookmarks(tmp_path: Path):
    _init_profile_defaults(tmp_path)
    bookmarks_path = tmp_path / "Default" / "Bookmarks"
    assert bookmarks_path.exists()
    data = json.loads(bookmarks_path.read_text())
    children = data["roots"]["bookmark_bar"]["children"]
    assert len(children) == 4  # 4 folders
    folder_names = {f["name"] for f in children}
    assert folder_names == {"Detection Tests", "Fingerprint", "Headers & TLS", "reCAPTCHA"}


def test_init_leaves_the_search_engine_to_the_browser(tmp_path: Path):
    _init_profile_defaults(tmp_path)
    prefs_path = tmp_path / "Default" / "Preferences"
    data = json.loads(prefs_path.read_text()) if prefs_path.exists() else {}
    assert "default_search_provider_data" not in data


def test_locale_fallbacks_add_base_language():
    assert _locale_fallbacks("en-US") == ["en-US", "en"]
    assert _locale_fallbacks("zh-HK") == ["zh-HK", "zh"]


def test_macos_sigtrap_quarantines_only_sync_metadata(tmp_path: Path):
    user_data_dir = tmp_path / "profile"
    sync_data_dir = user_data_dir / "Default" / "Sync Data"
    sync_data_dir.mkdir(parents=True)
    (sync_data_dir / "LevelDB").write_text("sync-state")
    cookies = user_data_dir / "Default" / "Cookies"
    cookies.write_text("cookies")
    history = user_data_dir / "Default" / "History"
    history.write_text("history")

    destination = _quarantine_macos_cloak_sync_data(
        user_data_dir,
        "异常退出（代码 -5）",
    )

    assert destination is not None
    assert destination.parent == user_data_dir / ".manager-recovery"
    assert (destination / "LevelDB").read_text() == "sync-state"
    assert not sync_data_dir.exists()
    assert cookies.read_text() == "cookies"
    assert history.read_text() == "history"


def test_normal_exit_does_not_quarantine_sync_metadata(tmp_path: Path):
    user_data_dir = tmp_path / "profile"
    sync_data_dir = user_data_dir / "Default" / "Sync Data"
    sync_data_dir.mkdir(parents=True)

    assert _quarantine_macos_cloak_sync_data(user_data_dir, "正常关闭") is None
    assert sync_data_dir.exists()


def test_sync_native_window_placement_preserves_profile_data(tmp_path: Path):
    user_data_dir = tmp_path / "profile"
    prefs_path = user_data_dir / "Default" / "Preferences"
    _init_profile_defaults(user_data_dir)
    prefs = {}
    prefs["browser"] = {
        "window_placement": {
            "left": 297,
            "top": 30,
            "right": 1943,
            "bottom": 1318,
            "maximized": True,
        },
    }
    prefs["profile"] = {"keep": "history"}
    prefs_path.write_text(json.dumps(prefs))

    _sync_native_window_placement(user_data_dir, 1512, 982)

    updated = json.loads(prefs_path.read_text())
    assert updated["browser"]["window_placement"] == {
        "left": 297,
        "top": 30,
        "right": 1809,
        "bottom": 1012,
        "maximized": False,
    }
    assert updated["profile"] == {"keep": "history"}


@pytest.mark.asyncio
async def test_macos_cloak_launch_does_not_turn_locale_into_startup_urls(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())

    await manager.launch({
        **_launch_profile(tmp_path),
        "locale": "en-US",
    })

    args = manual_launch.call_args.kwargs["args"]
    assert "--lang=en-US" in args
    assert "--fingerprint-locale=en-US" in args
    assert not any(arg.startswith(("-AppleLanguages", "-AppleLocale")) for arg in args)
    assert "(en-US)" not in args
    assert "en_US" not in args


@pytest.mark.asyncio
async def test_native_manual_launch_passes_profile_window_size(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())

    await manager.launch({
        **_launch_profile(tmp_path),
        "screen_width": 1440,
        "screen_height": 900,
        "platform": "macos",
    })

    assert manual_launch.call_args.kwargs["viewport"] == {
        "width": 1440,
        "height": 900,
    }


def test_cookie_import_extension_is_profile_local_and_static_without_plaintext_cookies(tmp_path: Path):
    from backend.cookie_pull import CookiePullChannel

    raw = json.dumps([{
        "name": "sid",
        "value": "secret-cookie-val",
        "domain": ".example.com",
        "path": "/",
        "hostOnly": True,
        "secure": True,
        "httpOnly": True,
    }])
    channel = CookiePullChannel()
    token = channel.register_token("p1")
    pull_config = {
        "apiBase": "http://127.0.0.1:8080",
        "profileId": "p1",
        "token": token,
        "portableCookies": True,
    }
    # Pre-seed a legacy plaintext cookies.json to ensure upgrade wipes it
    legacy_dir = tmp_path / "manager-cookie-importer"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "cookies.json").write_text('{"legacy":true}')

    extension = _sync_cookie_import_extension(
        tmp_path, raw, pull_config=pull_config, cookie_pulls=channel
    )

    assert extension == tmp_path / "manager-cookie-importer"
    assert not (extension / "cookies.json").exists()
    manifest = json.loads((extension / "manifest.json").read_text())
    assert manifest["permissions"] == ["cookies", "storage", "alarms"]
    assert manifest["version"] == "2.1.0"
    runtime_cfg = json.loads((extension / "runtime_config.json").read_text())
    assert runtime_cfg == pull_config

    worker = (extension / "service_worker.js").read_text()
    assert "chrome.cookies.set" in worker
    assert token not in worker
    assert "secret-cookie-val" not in worker

    bootstrap = channel.consume_bootstrap("p1", token)
    assert bootstrap is not None
    assert bootstrap["cookies_payload"]["cookies"][0]["name"] == "sid"
    assert bootstrap["cookies_payload"]["cookies"][0]["hostOnly"] is True

    args = ["--load-extension=/tmp/existing"]
    _append_unpacked_extension_arg(args, extension)
    assert args[0].endswith(f",{extension}")
    unchanged_worker = (extension / "service_worker.js").read_text()
    _sync_cookie_import_extension(tmp_path, raw, pull_config={**pull_config, "token": "tok-next"})
    assert (extension / "service_worker.js").read_text() == unchanged_worker


def test_cookie_extension_without_cookies_or_pull_config_is_removed(tmp_path: Path):
    extension = _sync_cookie_import_extension(tmp_path, "[]")
    assert extension is None
    assert not (tmp_path / "manager-cookie-importer").exists()


def test_cookie_extension_with_pull_config_answers_pull_requests(tmp_path: Path):
    pull_config = {
        "apiBase": "http://127.0.0.1:8080",
        "profileId": "p1",
        "token": "tok-123",
    }
    # No seed cookies: the extension is still installed for the pull channel.
    extension = _sync_cookie_import_extension(tmp_path, None, pull_config=pull_config)

    assert extension == tmp_path / "manager-cookie-importer"
    assert not (extension / "cookies.json").exists()
    runtime_cfg = json.loads((extension / "runtime_config.json").read_text())
    assert runtime_cfg["token"] == "tok-123"
    assert runtime_cfg["portableCookies"] is False
    worker = (extension / "service_worker.js").read_text()
    assert "chrome.cookies.set" in worker  # one-time import still there
    assert "chrome.cookies.getAll" in worker
    assert "/ext/cookie-pull/" in worker
    assert "tok-123" not in worker
    assert 'chrome.runtime.getURL("runtime_config.json")' in worker
    assert "alarms" in json.loads((extension / "manifest.json").read_text())["permissions"]


def test_cookie_parser_strips_host_only_only_for_playwright():
    raw = '[{"name":"sid","value":"x","domain":"127.0.0.1","hostOnly":true}]'

    assert "hostOnly" not in _parse_profile_cookies(raw)[0]
    assert _parse_profile_cookies(raw, preserve_host_only=True)[0]["hostOnly"] is True


def test_sync_profile_locale_updates_chrome_preferences(tmp_path: Path):
    _init_profile_defaults(tmp_path)
    _sync_profile_locale(tmp_path, "en-US")

    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text())
    assert prefs["intl"]["accept_languages"] == "en-US,en"
    assert prefs["intl"]["selected_languages"] == "en-US,en"
    assert prefs["translate"]["enabled"] is False

    local_state = json.loads((tmp_path / "Local State").read_text())
    assert local_state["intl"]["app_locale"] == "en-US"


def _set_web_languages(user_data_dir: Path, languages: str, **extra) -> None:
    prefs_path = user_data_dir / "Default" / "Preferences"
    prefs = json.loads(prefs_path.read_text())
    prefs["intl"]["accept_languages"] = languages
    prefs.update(extra)
    prefs_path.write_text(json.dumps(prefs))


def test_sync_profile_locale_keeps_languages_added_in_settings(tmp_path: Path):
    _sync_profile_locale(tmp_path, "ja-JP")
    # The settings page collapses ja-JP,ja to ja when Chinese is added.
    _set_web_languages(tmp_path, "ja,zh-CN")

    _sync_profile_locale(tmp_path, "ja-JP")

    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text())
    assert prefs["intl"]["accept_languages"] == "ja-JP,ja,zh-CN"
    assert prefs["intl"]["selected_languages"] == "ja-JP,ja,zh-CN"


def test_sync_profile_locale_replaces_the_previous_exit_languages(tmp_path: Path):
    _sync_profile_locale(tmp_path, "ja-JP")
    _set_web_languages(tmp_path, "ja-JP,ja,zh-CN")

    _sync_profile_locale(tmp_path, "en-US")

    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text())
    assert prefs["intl"]["accept_languages"] == "en-US,en,zh-CN"


def test_sync_profile_locale_resets_languages_without_a_marker(tmp_path: Path):
    _init_profile_defaults(tmp_path)
    _sync_profile_locale(tmp_path, "ja-JP")
    (tmp_path / ".cloakbrowser-manager-languages").unlink()
    _set_web_languages(tmp_path, "ko-KR,ko")

    _sync_profile_locale(tmp_path, "ja-JP")

    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text())
    assert prefs["intl"]["accept_languages"] == "ja-JP,ja"


def test_settings_preferred_language_is_a_language_the_user_put_first(tmp_path: Path):
    from backend.browser_manager import settings_preferred_language

    _sync_profile_locale(tmp_path, "ja-JP")
    assert settings_preferred_language(tmp_path) is None

    _set_web_languages(tmp_path, "ja,zh-CN")
    assert settings_preferred_language(tmp_path) is None

    _set_web_languages(tmp_path, "zh-CN,ja")
    assert settings_preferred_language(tmp_path) == "zh-CN"


def test_settings_preferred_language_needs_the_marker(tmp_path: Path):
    from backend.browser_manager import settings_preferred_language

    _sync_profile_locale(tmp_path, "ja-JP")
    (tmp_path / ".cloakbrowser-manager-languages").unlink()
    _set_web_languages(tmp_path, "zh-CN,ja")

    assert settings_preferred_language(tmp_path) is None


def test_sync_profile_locale_keeps_the_preferred_language_first(tmp_path: Path):
    from backend.browser_manager import settings_preferred_language

    _sync_profile_locale(tmp_path, "ja-JP")
    _set_web_languages(tmp_path, "zh-CN,ja")

    _sync_profile_locale(tmp_path, "ja-JP", preferred="zh-CN")

    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text())
    assert prefs["intl"]["accept_languages"] == "zh-CN,ja-JP,ja"
    local_state = json.loads((tmp_path / "Local State").read_text())
    assert local_state["intl"]["app_locale"] == "zh-CN"
    # Still the user's choice at the following launch.
    assert settings_preferred_language(tmp_path) == "zh-CN"


def test_language_switch_target_follows_the_first_language(tmp_path: Path):
    from backend.browser_manager import language_switch_target

    _sync_profile_locale(tmp_path, "ja-JP")
    assert language_switch_target(tmp_path, "ja-JP") is None

    # Adding Chinese below Japanese: the settings page collapses ja-JP to ja.
    _set_web_languages(tmp_path, "ja,zh-CN")
    assert language_switch_target(tmp_path, "ja-JP") is None

    _set_web_languages(tmp_path, "zh-CN,ja")
    assert language_switch_target(tmp_path, "ja-JP") == "zh-CN"
    assert language_switch_target(tmp_path, "zh-CN") is None

    # Japanese moved back to the top while running in Chinese.
    _set_web_languages(tmp_path, "ja,zh-CN")
    assert language_switch_target(tmp_path, "zh-CN") == "ja-JP"


def _running_for(locale: str) -> MagicMock:
    running = MagicMock()
    running.effective_locale = locale
    return running


@pytest.mark.asyncio
async def test_language_watch_restarts_once_the_new_first_language_settles(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    monkeypatch.setattr(module, "LANGUAGE_WATCH_INTERVAL_SECONDS", 0.01)
    _sync_profile_locale(tmp_path, "ja-JP")
    manager = BrowserManager(NATIVE_RUNTIME)
    manager.running["profile-1"] = _running_for("ja-JP")
    restart = AsyncMock()
    monkeypatch.setattr(manager, "_restart_for_language", restart)
    process = MagicMock()
    process.poll.return_value = None

    watcher = asyncio.create_task(manager._watch_language_choice("profile-1", process, tmp_path))
    await asyncio.sleep(0.05)
    restart.assert_not_awaited()
    _set_web_languages(tmp_path, "zh-CN,ja")
    await asyncio.wait_for(watcher, timeout=2)

    restart.assert_awaited_once_with("profile-1", "zh-CN")


@pytest.mark.asyncio
async def test_language_watch_ignores_a_backup_language(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    monkeypatch.setattr(module, "LANGUAGE_WATCH_INTERVAL_SECONDS", 0.01)
    _sync_profile_locale(tmp_path, "ja-JP")
    manager = BrowserManager(NATIVE_RUNTIME)
    manager.running["profile-1"] = _running_for("ja-JP")
    restart = AsyncMock()
    monkeypatch.setattr(manager, "_restart_for_language", restart)
    process = MagicMock()
    process.poll.return_value = None

    watcher = asyncio.create_task(manager._watch_language_choice("profile-1", process, tmp_path))
    _set_web_languages(tmp_path, "ja,zh-CN")
    await asyncio.sleep(0.1)
    process.poll.return_value = 0
    await asyncio.wait_for(watcher, timeout=2)

    restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_for_language_stops_and_reopens(monkeypatch, tmp_path: Path):
    from backend import database as db

    manager = BrowserManager(NATIVE_RUNTIME)
    profile = {"id": "profile-1", "name": "JP"}
    monkeypatch.setattr(db, "get_profile", lambda _id: profile)
    opened = MagicMock()
    monkeypatch.setattr(db, "mark_profile_opened", opened)
    order: list[str] = []
    manager.stop = AsyncMock(side_effect=lambda *a, **k: order.append("stop"))
    relaunched = MagicMock(proxy_geo={"ip": "1.2.3.4"})

    async def launch(p, launch_mode):
        order.append(f"launch:{launch_mode}")
        assert p is profile
        return relaunched

    manager.launch = launch

    await manager._restart_for_language("profile-1", "zh-CN")

    assert order == ["stop", "launch:manual"]
    assert "zh-CN" in manager.stop.call_args.kwargs["reason"]
    opened.assert_called_once_with("profile-1", {"ip": "1.2.3.4"})


@pytest.mark.asyncio
async def test_manual_launch_watches_the_language_unless_it_is_fixed(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    manager = BrowserManager(NATIVE_RUNTIME)
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())
    watch = AsyncMock()
    monkeypatch.setattr(manager, "_watch_language_choice", watch)

    running = await manager.launch(_launch_profile(tmp_path))
    assert running.language_watch_task is not None
    await running.language_watch_task
    manager.running.clear()

    fixed = {**_launch_profile(tmp_path), "fingerprint_options": {"language": "zh-CN"}}
    running = await manager.launch(fixed)
    assert running.language_watch_task is None


def test_sync_profile_locale_keeps_google_translate_once_turned_on(tmp_path: Path):
    _sync_profile_locale(tmp_path, "ja-JP")
    _set_web_languages(tmp_path, "ja-JP,ja", translate={"enabled": True})

    _sync_profile_locale(tmp_path, "ja-JP")

    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text())
    assert prefs["translate"]["enabled"] is True


def test_sync_session_restore_updates_chrome_preferences(tmp_path: Path):
    _init_profile_defaults(tmp_path)
    _sync_session_restore(tmp_path)

    prefs_path = tmp_path / "Default" / "Preferences"
    prefs = json.loads(prefs_path.read_text())
    assert prefs["session"]["restore_on_startup"] == 1


def test_sync_session_restore_preserves_existing_preferences(tmp_path: Path):
    _init_profile_defaults(tmp_path)
    prefs_path = tmp_path / "Default" / "Preferences"
    prefs = {"profile": {"keep": "history"}}
    prefs["session"] = {
        "restore_on_startup": 5,
        "startup_urls": ["https://example.com"],
    }
    prefs_path.write_text(json.dumps(prefs))

    _sync_session_restore(tmp_path)

    updated = json.loads(prefs_path.read_text())
    assert updated["session"] == {
        "restore_on_startup": 1,
        "startup_urls": ["https://example.com"],
    }


def test_build_locale_timezone_env_sets_process_time_and_language():
    env = _build_locale_timezone_env(
        locale="en-US",
        timezone="America/New_York",
        display=None,
    )

    assert env is not None
    assert env["TZ"] == "America/New_York"
    assert env["LANG"] == "en_US.UTF-8"
    assert env["LC_ALL"] == "en_US.UTF-8"
    assert env["LC_CTYPE"] == "en_US.UTF-8"
    assert env["LANGUAGE"] == "en_US:en"


@pytest.mark.parametrize("mode", ["init", "worker"])
def test_timezone_patch_keeps_invalid_dates_native(mode: str):
    if mode == "init":
        script = _build_fingerprint_init_script(
            locale=None,
            timezone="America/New_York",
            platform="macos",
        )
    else:
        script = _build_worker_fingerprint_patch({
            "locale": None,
            "languages": [],
            "timezone": "America/New_York",
            "platform": "macos",
        })

    assert script is not None
    node_code = f"""
const patch = {json.dumps(script)};
eval(patch);
const value = new Date(NaN);
value.getTime = () => 0;
console.log(JSON.stringify({{
  toString: value.toString(),
  toDateString: value.toDateString(),
  toTimeString: value.toTimeString(),
  toLocaleString: value.toLocaleString(),
}}));
"""
    result = subprocess.run(
        ["node", "-"],
        input=node_code,
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(result.stdout) == {
        "toString": "Invalid Date",
        "toDateString": "Invalid Date",
        "toTimeString": "Invalid Date",
        "toLocaleString": "Invalid Date",
    }


def test_init_idempotent(tmp_path: Path):
    _init_profile_defaults(tmp_path)
    bookmarks_path = tmp_path / "Default" / "Bookmarks"
    original = bookmarks_path.read_text()

    # Write a sentinel to the file
    bookmarks_path.write_text("SENTINEL")

    # Second call should NOT overwrite (file already exists)
    _init_profile_defaults(tmp_path)
    assert bookmarks_path.read_text() == "SENTINEL"


@pytest.mark.asyncio
async def test_launch_applies_locale_timezone_to_process_and_page(
    monkeypatch,
    tmp_path: Path,
):
    from backend import browser_manager as module

    page = MagicMock()
    session = MagicMock()
    session.send = AsyncMock()
    session.detach = AsyncMock()
    context = MagicMock()
    context.pages = [page]
    context.add_init_script = AsyncMock()
    context.on = MagicMock()
    context.new_cdp_session = AsyncMock(return_value=session)
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._wait_for_cdp = AsyncMock()
    launch = AsyncMock(return_value=context)
    monkeypatch.setattr(module, "launch_persistent_context_async", launch)

    profile = _launch_profile(tmp_path)
    profile["locale"] = "en-US"
    profile["timezone"] = "America/New_York"

    await manager.launch(profile, launch_mode="debug")

    options = launch.await_args.kwargs
    assert options["locale"] == "en-US"
    assert options["timezone"] == "America/New_York"
    assert "--lang=en-US" in options["args"]
    assert not any(arg.startswith("--accept-lang") for arg in options["args"])
    assert options["env"]["TZ"] == "America/New_York"
    assert options["env"]["LANG"] == "en_US.UTF-8"
    assert "--fingerprint-locale=en-US" in options["args"]
    assert "--fingerprint-timezone=America/New_York" in options["args"]
    assert context.new_cdp_session.await_count == 0
    assert context.on.called
    assert session.send.await_args_list == []

    init_scripts = [item.args[0] for item in context.add_init_script.await_args_list]
    assert not any("Navigator.prototype" in script for script in init_scripts)
    assert not any("Date.prototype.getTimezoneOffset" in script for script in init_scripts)


@pytest.mark.asyncio
async def test_system_chrome_manual_launch_stays_native_without_debug_when_spoofing_is_requested(
    monkeypatch,
    tmp_path: Path,
):
    from backend import browser_manager as module

    manager = BrowserManager(NATIVE_RUNTIME)
    fake_process = MagicMock()
    manual_launch = MagicMock(return_value=fake_process)
    monkeypatch.setattr(module, "_launch_system_chrome_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())

    profile = _launch_profile(tmp_path)
    profile["browser_engine"] = "system_chrome"
    profile["timezone"] = "America/New_York"

    running = await manager.launch(profile, launch_mode="manual")

    assert running.launch_mode == "manual"
    manual_launch.assert_called_once()
    assert running.context is None


@pytest.mark.asyncio
async def test_launch_uses_proxy_geo_when_geoip_off(
    monkeypatch,
    tmp_path: Path,
):
    from backend import browser_manager as module

    context = MagicMock()
    context.pages = []
    context.add_init_script = AsyncMock()
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._wait_for_cdp = AsyncMock()
    launch = AsyncMock(return_value=context)
    geo = {
        "ip": "68.77.201.34",
        "country_code": "US",
        "country": "United States",
        "timezone": "America/Chicago",
        "suggested_locale": "en-US",
        "source": "test",
    }
    monkeypatch.setattr(module, "launch_persistent_context_async", launch)
    monkeypatch.setattr(module, "fetch_proxy_geo", AsyncMock(return_value=geo))

    profile = _launch_profile(tmp_path)
    profile["proxy"] = "http://proxy.example:8080"
    profile["geoip"] = False

    running = await manager.launch(profile, launch_mode="debug")

    assert running.proxy_geo == {**geo, "connection_mode": "proxy"}
    options = launch.await_args.kwargs
    assert options["timezone"] == "America/Chicago"
    assert options["locale"] == "en-US"
    assert running.effective_timezone == "America/Chicago"
    assert running.effective_locale == "en-US"


@pytest.mark.asyncio
async def test_direct_launch_uses_exit_geo_when_timezone_and_locale_are_empty(
    monkeypatch,
    tmp_path: Path,
):
    from backend import browser_manager as module

    context = MagicMock()
    context.pages = []
    context.add_init_script = AsyncMock()
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._wait_for_cdp = AsyncMock()
    launch = AsyncMock(return_value=context)
    geo = {
        "ip": "203.0.113.20",
        "country_code": "HK",
        "country": "Hong Kong",
        "timezone": "Asia/Hong_Kong",
        "suggested_locale": "zh-HK",
        "source": "test",
    }
    lookup = AsyncMock(return_value=geo)
    monkeypatch.setattr(module, "launch_persistent_context_async", launch)
    monkeypatch.setattr(module, "fetch_proxy_geo", lookup)

    profile = _launch_profile(tmp_path)
    profile["proxy"] = None
    profile["geoip"] = False

    running = await manager.launch(profile, launch_mode="debug")

    lookup.assert_awaited_once_with(None)
    assert running.proxy_geo == {**geo, "connection_mode": "direct"}
    options = launch.await_args.kwargs
    assert options["proxy"] is None
    assert options["timezone"] == "Asia/Hong_Kong"
    assert options["locale"] == "zh-HK"
    assert running.effective_timezone == "Asia/Hong_Kong"
    assert running.effective_locale == "zh-HK"


async def _debug_launch_options(monkeypatch, tmp_path: Path, runtime: RuntimeConfig, launcher_name: str) -> dict:
    """Run a debug launch whose launcher records its options and then fails."""
    from backend import browser_manager as module

    seen: list[dict] = []

    async def recording_launcher(**kwargs):
        seen.append(kwargs)
        raise RuntimeError("stop after recording options")

    monkeypatch.setattr(module, launcher_name, recording_launcher)
    monkeypatch.setattr(module, "CDP_START_ATTEMPTS", 1)
    manager = BrowserManager(runtime)
    with pytest.raises(Exception):
        await manager.launch(_launch_profile(tmp_path), launch_mode="debug")
    assert seen
    return seen[0]


@pytest.mark.asyncio
async def test_debug_launch_stops_at_a_license_refusal_and_keeps_its_reason(monkeypatch, tmp_path: Path):
    # Exit 76 (license seat taken) used to be retried three times and end as
    # "Unable to start verified CDP", which hid the reason from people and agents.
    from backend import browser_manager as module

    calls = 0

    async def seat_taken(**_kwargs):
        nonlocal calls
        calls += 1
        raise module.BrowserLaunchError(module.LICENSE_EXIT_REASONS[76])

    monkeypatch.setattr(module, "_launch_cloakbrowser_persistent_context_async", seat_taken)
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    with pytest.raises(module.BrowserLaunchError, match="授权并发已满"):
        await manager.launch(_launch_profile(tmp_path), launch_mode="debug")
    assert calls == 1


@pytest.mark.asyncio
async def test_cdp_wait_turns_a_license_exit_into_its_reason():
    from backend import browser_manager as module

    process = MagicMock()
    process.poll.return_value = 76
    process.returncode = 76
    with pytest.raises(module.BrowserLaunchError, match="授权并发已满"):
        await module._connect_over_cdp_when_ready(MagicMock(), 9222, process, timeout=1)

    process.poll.return_value = 1
    process.returncode = 1
    with pytest.raises(RuntimeError, match="code 1"):
        await module._connect_over_cdp_when_ready(MagicMock(), 9222, process, timeout=1)


@pytest.mark.asyncio
async def test_macos_debug_launch_sets_window_size(monkeypatch, tmp_path: Path):
    # Without it the window opened maximized: a 2560px content area inside a
    # spoofed 1920px screen, which the fingerprint self-check flagged.
    options = await _debug_launch_options(
        monkeypatch,
        tmp_path,
        RuntimeConfig("macos", "native", "native-window", tmp_path),
        "_launch_cloakbrowser_persistent_context_async",
    )
    assert options["viewport"] == {"width": 1920, "height": 1080}


@pytest.mark.asyncio
async def test_windows_playwright_debug_launch_keeps_default_viewport(monkeypatch, tmp_path: Path):
    options = await _debug_launch_options(
        monkeypatch,
        tmp_path,
        RuntimeConfig("windows", "native", "native-window", tmp_path),
        "launch_persistent_context_async",
    )
    assert "viewport" not in options


# ── Headless override for automation launches ────────────────────────────


@pytest.mark.asyncio
async def test_debug_launch_headless_override_keeps_stored_setting(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    context = MagicMock(pages=[])
    context.add_init_script = AsyncMock()
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._wait_for_cdp = AsyncMock()
    package_launch = AsyncMock(return_value=context)
    monkeypatch.setattr(module, "launch_persistent_context_async", package_launch)

    profile = _launch_profile(tmp_path)  # no stored headless preference
    running = await manager.launch(profile, launch_mode="debug", headless=True)

    assert package_launch.await_args.kwargs["headless"] is True
    assert running.headless is True
    # The override applies to this launch only; the profile dict (and thus
    # the stored setting) is never rewritten.
    assert not profile.get("headless")


@pytest.mark.asyncio
async def test_debug_launch_without_override_uses_stored_preference(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    context = MagicMock(pages=[])
    context.add_init_script = AsyncMock()
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._wait_for_cdp = AsyncMock()
    package_launch = AsyncMock(return_value=context)
    monkeypatch.setattr(module, "launch_persistent_context_async", package_launch)

    running = await manager.launch(_launch_profile(tmp_path), launch_mode="debug")

    assert package_launch.await_args.kwargs["headless"] is False
    assert running.headless is False


@pytest.mark.asyncio
async def test_macos_cloak_debug_headless_stays_on_process_launcher(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    context = MagicMock(pages=[])
    context.add_init_script = AsyncMock()
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    manager._wait_for_cdp = AsyncMock()
    launch = AsyncMock(return_value=context)
    package_launch = AsyncMock()
    monkeypatch.setattr(module, "_launch_cloakbrowser_persistent_context_async", launch)
    monkeypatch.setattr(module, "launch_persistent_context_async", package_launch)

    running = await manager.launch({
        **_launch_profile(tmp_path),
        "locale": "en-US",
    }, launch_mode="debug", headless=True)

    # Even headless, macOS debug launches keep the direct-process path
    # (Cocoa locale handling); the launcher itself adds --headless=new.
    launch.assert_awaited_once()
    assert launch.await_args.kwargs["headless"] is True
    package_launch.assert_not_awaited()
    assert running.headless is True


def _fake_cloak_package(monkeypatch, calls: dict, binary: Path) -> None:
    def fake_build_args(humanize, extra_args, **kwargs):
        calls["build_kwargs"] = kwargs
        return ["--fingerprint=1", *extra_args]

    monkeypatch.setitem(sys.modules, "cloakbrowser", SimpleNamespace(build_args=fake_build_args))
    monkeypatch.setitem(
        sys.modules, "cloakbrowser.download",
        SimpleNamespace(ensure_binary=lambda: str(binary)),
    )
    monkeypatch.setitem(
        sys.modules, "cloakbrowser.license",
        SimpleNamespace(
            build_launch_env=lambda user_env=None, status_file=None: {},
            mint_denial_file=lambda: None,
            resolve_license_key=lambda: None,
        ),
    )


def _run_manual_process(monkeypatch, tmp_path: Path, *, headless: bool):
    from backend import browser_manager as module

    binary = tmp_path / "chrome"
    binary.write_bytes(b"fake")
    calls: dict = {}
    _fake_cloak_package(monkeypatch, calls, binary)

    def fake_popen(cmd, **_kwargs):
        calls["cmd"] = cmd
        return SimpleNamespace(pid=4321)

    monkeypatch.setattr(module.subprocess, "Popen", fake_popen)
    window_sync = MagicMock()
    monkeypatch.setattr(module, "_sync_macos_window_after_launch", window_sync)

    process = _launch_cloakbrowser_manual_process(
        user_data_dir=tmp_path / "data",
        proxy=None,
        args=[],
        timezone=None,
        locale=None,
        headless=headless,
        viewport={"width": 1440, "height": 900},
    )
    return process, calls, window_sync


def test_manual_process_headless_adds_switch_and_skips_window_sync(monkeypatch, tmp_path: Path):
    process, calls, window_sync = _run_manual_process(monkeypatch, tmp_path, headless=True)

    assert process.pid == 4321
    assert "--headless=new" in calls["cmd"]
    assert calls["build_kwargs"]["headless"] is True
    window_sync.assert_not_called()


def test_manual_process_headed_has_no_headless_switch(monkeypatch, tmp_path: Path):
    _process, calls, window_sync = _run_manual_process(monkeypatch, tmp_path, headless=False)

    assert not any(arg.startswith("--headless") for arg in calls["cmd"])
    assert calls["build_kwargs"]["headless"] is False
    window_sync.assert_called_once()


# ── Page-visible traces of a debug launch ────────────────────────────────────


@pytest.mark.asyncio
async def test_native_debug_launch_adds_no_script_to_pages(monkeypatch, tmp_path: Path):
    # The clipboard helper left `window.__clipboardText` on every page; only
    # the VNC viewer ever reads it.
    from backend import browser_manager as module

    context = MagicMock(pages=[])
    context.add_init_script = AsyncMock()
    manager = BrowserManager(NATIVE_RUNTIME)
    manager._wait_for_cdp = AsyncMock()
    monkeypatch.setattr(module, "launch_persistent_context_async", AsyncMock(return_value=context))

    await manager.launch(_launch_profile(tmp_path), launch_mode="debug")

    context.add_init_script.assert_not_awaited()


@pytest.mark.asyncio
async def test_vnc_debug_launch_keeps_the_clipboard_helper(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    context = MagicMock(pages=[])
    context.add_init_script = AsyncMock()
    manager = BrowserManager(DOCKER_RUNTIME)
    manager.vnc.allocate = AsyncMock(return_value=(100, 6100))
    manager.vnc.start_vnc = AsyncMock()
    manager._wait_for_cdp = AsyncMock()
    monkeypatch.setattr(module, "launch_persistent_context_async", AsyncMock(return_value=context))

    await manager.launch(_launch_profile(tmp_path), launch_mode="debug")

    scripts = [call.args[0] for call in context.add_init_script.await_args_list]
    assert any("__clipboardText" in script for call_script in [scripts] for script in call_script)


def test_cookies_for_playwright_preserves_host_prefix_without_domain():
    from backend.browser_manager import _cookies_for_playwright

    raw = json.dumps([
        {
            "name": "__Host-GAPS",
            "value": "gaps-secret",
            "domain": "accounts.google.com",
            "path": "/v3",
            "secure": False,
            "httpOnly": True,
            "hostOnly": False,
            "sameSite": "lax",
            "expirationDate": 1900000000,
        },
        {
            "name": "LSID",
            "value": "lsid-secret",
            "domain": "accounts.google.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
            "hostOnly": True,
        },
        {
            "name": "SID",
            "value": "sid-secret",
            "domain": ".google.com",
            "path": "/",
            "secure": True,
            "httpOnly": False,
            "hostOnly": False,
            "sameSite": "no_restriction",
        },
    ])
    formatted = _cookies_for_playwright(raw)
    assert len(formatted) == 3

    gaps, lsid, sid = formatted
    assert gaps["url"] == "https://accounts.google.com/"
    assert gaps["secure"] is True
    assert "domain" not in gaps
    assert "path" not in gaps
    assert "hostOnly" not in gaps

    assert lsid["url"] == "https://accounts.google.com/"
    assert "domain" not in lsid
    assert "path" not in lsid

    assert sid["domain"] == ".google.com"
    assert sid["path"] == "/"
    assert "url" not in sid
    assert sid["sameSite"] == "None"
    assert sid["secure"] is True


@pytest.mark.asyncio
async def test_relaunch_skips_duplicate_start_page_when_session_restorable(monkeypatch, tmp_path: Path):
    from backend import browser_manager as module

    user_data_dir = tmp_path / "profile-1"
    sessions_dir = user_data_dir / "Default" / "Sessions"
    sessions_dir.mkdir(parents=True)
    (sessions_dir / "Session_1").write_bytes(b"restorable")

    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())

    await manager.launch(
        {**_launch_profile(tmp_path), "user_data_dir": str(user_data_dir)},
        is_relaunch=True,
    )
    assert manual_launch.call_args.kwargs["start_urls"] == []


@pytest.mark.asyncio
async def test_cloakbrowser_proxied_launch_syncs_webrtc_policy_and_falls_back_to_cached_geo(
    monkeypatch, tmp_path: Path
):
    from backend import browser_manager as module

    manager = BrowserManager(NATIVE_RUNTIME)
    manual_launch = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", manual_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())

    # Note: autouse _disable_live_geo_lookups raises RuntimeError on fetch_proxy_geo!
    profile = {
        **_launch_profile(tmp_path),
        "proxy": "socks5://127.0.0.1:1080",
        "geoip": True,
        "proxy_geo": {
            "ip": "96.250.88.99",
            "country_code": "US",
            "timezone": "America/New_York",
            "suggested_locale": "en-US",
            "connection_mode": "proxy",
        },
    }
    running = await manager.launch(profile)
    try:
        args = manual_launch.call_args.kwargs["args"]
        assert "--fingerprint-webrtc-ip=96.250.88.99" in args
        assert "--fingerprint-timezone=America/New_York" in args
        assert "--fingerprint-locale=en-US" in args
        assert running.effective_timezone == "America/New_York"
        assert running.effective_locale == "en-US"

        prefs = json.loads((tmp_path / "profile-1" / "Default" / "Preferences").read_text(encoding="utf-8"))
        assert prefs["webrtc"]["ip_handling_policy"] == "disable_non_proxied_udp"
        assert prefs["webrtc"]["nonproxied_udp_enabled"] is False
    finally:
        await manager.stop("profile-1")


@pytest.mark.asyncio
async def test_cdp_vault_restore_requires_on_disk_history_or_kernel_migration_and_preserves_host_cookies(
    monkeypatch, tmp_db: Path
):
    import sqlite3
    from backend import browser_manager as module
    from backend import database as db

    profile = db.create_profile(name="Vault Guard", browser_engine="cloakbrowser", platform="windows")
    pid = profile["id"]
    user_data_dir = Path(profile["user_data_dir"])
    db.save_cookie_vault(
        pid,
        json.dumps([
            {
                "name": "__Host-GAPS",
                "value": "vault-gaps",
                "domain": "accounts.google.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "hostOnly": True,
                "expirationDate": 1999999999,
            }
        ]),
    )

    context = MagicMock(pages=[])
    context.add_init_script = AsyncMock()
    context.cookies = AsyncMock(return_value=[])
    context.add_cookies = AsyncMock()
    context.close = AsyncMock()

    manager = BrowserManager(RuntimeConfig("windows", "native", "native-window", tmp_db))
    manager._wait_for_cdp = AsyncMock()
    monkeypatch.setattr(module, "launch_persistent_context_async", AsyncMock(return_value=context))

    # 1. No Default/Cookies on disk and no kernel migration -> vault MUST NOT resurrect cleared cookies!
    await manager.launch(profile, launch_mode="debug")
    context.add_cookies.assert_not_awaited()
    await manager.stop(pid)

    # 2. Default/Cookies has persistent rows on disk while live browser decrypted 0 -> restores __Host-GAPS via url=
    cookies_db = user_data_dir / "Default" / "Cookies"
    cookies_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(cookies_db))
    conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, path TEXT, is_persistent INTEGER, expires_utc INTEGER)")
    conn.execute("INSERT INTO cookies VALUES ('accounts.google.com', '__Host-GAPS', '/', 1, 13400000000000000)")
    conn.commit()
    conn.close()

    await manager.launch(profile, launch_mode="debug")
    context.add_cookies.assert_awaited_once()
    added = context.add_cookies.await_args.args[0]
    assert len(added) == 1
    assert added[0]["name"] == "__Host-GAPS"
    assert added[0]["url"] == "https://accounts.google.com/"
    assert "domain" not in added[0]
    await manager.stop(pid)


def test_worker_fingerprint_patch_runs_without_window_navigator_global():
    script = _build_worker_fingerprint_patch({
        "locale": "ja-JP",
        "languages": ["ja-JP", "ja"],
        "timezone": "Asia/Tokyo",
        "platform": "windows",
    })
    node_code = f"""
try {{ delete globalThis.Navigator; }} catch (_) {{ Object.defineProperty(globalThis, 'Navigator', {{ value: undefined, configurable: true }}); }}
Object.defineProperty(globalThis, 'isSecureContext', {{ value: true, configurable: true }});
class WorkerNavigator {{}}
WorkerNavigator.prototype.userAgent = 'Mozilla/5.0 Chrome/145.0.0.0';
WorkerNavigator.prototype.platform = 'MacIntel';
Object.defineProperty(WorkerNavigator.prototype, 'userAgentData', {{ get() {{ return {{ platform: 'macOS' }}; }}, configurable: true }});
Object.defineProperty(globalThis, 'WorkerNavigator', {{ value: WorkerNavigator, configurable: true }});
Object.defineProperty(globalThis, 'navigator', {{ value: Object.create(WorkerNavigator.prototype), configurable: true }});
eval({json.dumps(script)});
console.log(JSON.stringify({{
  language: globalThis.navigator.language,
  languages: globalThis.navigator.languages,
  uaPlatform: globalThis.navigator.userAgentData.platform,
  fnStr: Function.prototype.toString.call(Object.getOwnPropertyDescriptor(WorkerNavigator.prototype, 'language').get),
}}));
"""
    result = subprocess.run(["node", "-"], input=node_code, text=True, capture_output=True, check=True)
    out = json.loads(result.stdout.strip())
    assert out["language"] == "ja-JP"
    assert out["languages"] == ["ja-JP", "ja"]
    assert out["uaPlatform"] == "Windows"
    assert "[native code]" in out["fnStr"]


@pytest.mark.asyncio
async def test_cdp_locale_timezone_override_keeps_session_alive_until_page_closes():
    from backend.browser_manager import _apply_cdp_locale_timezone_overrides

    close_handlers = []
    page = MagicMock()
    page.on = MagicMock(side_effect=lambda ev, fn: close_handlers.append((ev, fn)))
    session = MagicMock()
    session.send = AsyncMock()
    session.detach = AsyncMock()
    context = MagicMock()
    context.pages = [page]
    context.on = MagicMock()
    context.new_cdp_session = AsyncMock(return_value=session)

    await _apply_cdp_locale_timezone_overrides(context, profile_id="p1", locale="ja-JP", timezone="Asia/Tokyo")

    session.send.assert_any_await("Emulation.setTimezoneOverride", {"timezoneId": "Asia/Tokyo"})
    session.send.assert_any_await("Emulation.setLocaleOverride", {"locale": "ja_JP"})
    session.detach.assert_not_awaited()
    assert session in context._cdp_locale_timezone_sessions

    assert close_handlers and close_handlers[0][0] == "close"
    close_handlers[0][1](page)
    assert session not in context._cdp_locale_timezone_sessions


def test_create_ios_profile_does_not_force_desktop_noise_false(app_client):
    res_ios = app_client.post("/api/profiles", json={"name": "iOS 1", "platform": "ios"})
    assert res_ios.status_code == 201
    assert res_ios.json()["fingerprint_options"].get("noise") is None

    res_mac = app_client.post("/api/profiles", json={"name": "Mac 1", "platform": "macos"})
    assert res_mac.status_code == 201
    assert res_mac.json()["fingerprint_options"].get("noise") is False
