"""macOS: closing a profile's last window closes its browser and keeps its tabs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend import browser_manager as module
from backend.browser_manager import BrowserManager
from backend.runtime import RuntimeConfig
from backend.session_keeper import (
    SESSION_KEEPER_DIRNAME,
    profile_files_open,
    request_app_quit,
    sync_session_keeper_extension,
    window_name_arg,
)

HARNESS = Path(__file__).parent / "js" / "session_keeper_harness.mjs"


def test_extension_is_invisible_to_pages_and_offline(tmp_path: Path):
    ext = sync_session_keeper_extension(tmp_path, port=18080)

    manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
    assert set(manifest["permissions"]) == {"tabs", "storage"}
    for key in ("host_permissions", "content_scripts", "web_accessible_resources"):
        assert key not in manifest
    runtime_cfg = json.loads((ext / "runtime_config.json").read_text(encoding="utf-8"))
    assert runtime_cfg == {"managerOrigin": "http://127.0.0.1:18080"}
    worker = (ext / "service_worker.js").read_text(encoding="utf-8")
    assert "18080" not in worker
    assert 'chrome.runtime.getURL("runtime_config.json")' in worker


def test_extension_makes_google_the_default_search(tmp_path: Path):
    ext = sync_session_keeper_extension(tmp_path, port=18080)

    provider = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))["chrome_settings_overrides"]["search_provider"]
    assert provider["is_default"] is True
    assert provider["search_url"].startswith("https://www.google.com/search?q={searchTerms}")


def test_window_name_is_one_tidy_line():
    assert window_name_arg("  awsdee@eeaa.xyz \n 日本 ") == "--window-name=awsdee@eeaa.xyz 日本"
    assert window_name_arg("") is None
    assert len(window_name_arg("x" * 200)) == len("--window-name=") + 60


# ── The extension's own logic, run in Node ───────────────────────────────────

node = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")


def _run_worker(tmp_path: Path, scenario: str) -> dict:
    ext = sync_session_keeper_extension(tmp_path, port=18080)
    out = subprocess.run(
        ["node", str(HARNESS), str(ext / "service_worker.js"), scenario],
        capture_output=True, text=True, timeout=60, check=True,
    )
    return json.loads(out.stdout)


@node
def test_closing_the_last_window_keeps_the_tab_snapshot(tmp_path: Path):
    state = _run_worker(tmp_path, "snapshot")

    snapshot = state["storage"]["managerSessionSnapshot"]["windows"]
    assert [t["url"] for t in snapshot[0]["tabs"]] == ["https://mail.example.com/", "https://shop.example.com/a"]
    assert snapshot[0]["tabs"][1]["pinned"] is True


@node
def test_closing_one_of_two_windows_updates_the_snapshot(tmp_path: Path):
    state = _run_worker(tmp_path, "one-of-two")

    assert [w["tabs"][0]["url"] for w in state["storage"]["managerSessionSnapshot"]["windows"]] == ["https://a.example.com/"]


@node
def test_startup_reopens_the_snapshot_once_when_nothing_was_restored(tmp_path: Path):
    state = _run_worker(tmp_path, "restore")

    assert [(c["windowId"], c["url"], c["active"]) for c in state["created"]] == [
        (7, "https://mail.example.com/", True),
        (7, "https://shop.example.com/a", False),
    ]
    assert state["created"][1]["pinned"] is True
    assert [w["url"] for w in state["createdWindows"]] == [["https://docs.example.com/"]]


@node
def test_startup_leaves_a_session_chromium_restored_itself(tmp_path: Path):
    state = _run_worker(tmp_path, "already-restored")
    assert state["created"] == [] and state["createdWindows"] == []


# ── Telling a closed profile from an open one ────────────────────────────────


def _lsof(stdout: str, code: int = 0):
    return lambda *_a, **_k: subprocess.CompletedProcess([], code, stdout=stdout, stderr="")


def test_profile_files_open_reads_lsof(tmp_path: Path):
    default = (tmp_path / "Default").resolve()
    open_files = f"p42\nn/usr/lib/dyld\nn{default}{os.sep}Cookies\n"

    assert profile_files_open(42, tmp_path, runner=_lsof(open_files)) is True
    assert profile_files_open(42, tmp_path, runner=_lsof("p42\nn/usr/lib/dyld\n")) is False
    # Another folder whose name merely starts the same way does not count.
    assert profile_files_open(42, tmp_path, runner=_lsof(f"n{default}-old{os.sep}Cookies\n")) is False
    assert profile_files_open(42, tmp_path, runner=_lsof("", code=2)) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="tests macOS libproc zero-fork FD inspection")
def test_profile_files_open_darwin_libproc_spawns_zero_subprocesses(monkeypatch, tmp_path: Path):
    from backend import session_keeper as sk

    def forbid_subprocess(*_a, **_kw):
        raise AssertionError("profile_files_open must not spawn lsof on macOS default path")

    monkeypatch.setattr(sk.subprocess, "run", forbid_subprocess)
    default_dir = tmp_path / "Default"
    default_dir.mkdir(parents=True)
    cookie_path = default_dir / "Cookies"

    assert profile_files_open(os.getpid(), tmp_path) is False
    fd = os.open(cookie_path, os.O_CREAT | os.O_RDWR)
    try:
        assert profile_files_open(os.getpid(), tmp_path) is True
    finally:
        os.close(fd)
    assert profile_files_open(os.getpid(), tmp_path) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("readings", "stopped"), [
    ([True, False, False], True),            # closed: two empty checks in a row
    ([True, False, True, True], False),      # one blip, then open again
    ([None, None, None], False),             # lsof unavailable: never guess
])
async def test_window_watch_stops_only_after_two_empty_checks(monkeypatch, tmp_path: Path, readings, stopped):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    monkeypatch.setattr(module, "MAC_WINDOW_WATCH_START_SECONDS", 0)
    monkeypatch.setattr(module, "MAC_WINDOW_WATCH_INTERVAL_SECONDS", 0)
    remaining = list(readings)
    process = MagicMock(pid=42)
    process.poll.side_effect = lambda: None if remaining else 0
    monkeypatch.setattr(module, "profile_files_open", lambda *_a: remaining.pop(0))
    stop = AsyncMock()
    monkeypatch.setattr(manager, "stop", stop)

    await manager._watch_macos_windows("p1", process, tmp_path)

    if stopped:
        stop.assert_awaited_once_with("p1", reason="关闭了浏览器窗口", profile_closed=True)
    else:
        stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_window_watch_never_stops_a_browser_whose_profile_never_opened(monkeypatch, tmp_path: Path):
    # A Pro kernel still verifying its license holds no profile files yet:
    # that is not "the last window closed".
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    monkeypatch.setattr(module, "MAC_WINDOW_WATCH_START_SECONDS", 0)
    monkeypatch.setattr(module, "MAC_WINDOW_WATCH_INTERVAL_SECONDS", 0)
    remaining = [False] * 6
    process = MagicMock(pid=42)
    process.poll.side_effect = lambda: None if remaining else 78
    monkeypatch.setattr(module, "profile_files_open", lambda *_a: remaining.pop(0))
    stop = AsyncMock()
    monkeypatch.setattr(manager, "stop", stop)

    await manager._watch_macos_windows("p1", process, tmp_path)

    stop.assert_not_awaited()


# ── Startup: wait for the profile to open ────────────────────────────────────


def _starting_process(exit_after: int | None, code: int = 78) -> MagicMock:
    polls = {"n": 0}

    def poll():
        polls["n"] += 1
        return code if exit_after is not None and polls["n"] > exit_after else None

    return MagicMock(pid=42, poll=poll)


@pytest.mark.asyncio
async def test_start_wait_reports_the_license_failure(monkeypatch, tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    monkeypatch.setattr(module, "MAC_STARTUP_POLL_SECONDS", 0)
    monkeypatch.setattr(module, "profile_files_open", lambda *_a: False)

    with pytest.raises(module.BrowserLaunchError, match="授权服务器"):
        await manager._wait_for_manual_start(_starting_process(exit_after=3), tmp_path)


@pytest.mark.asyncio
async def test_start_wait_reports_retired_old_pro_kernel_on_exit_78(monkeypatch, tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    monkeypatch.setattr(module, "MAC_STARTUP_POLL_SECONDS", 0)
    monkeypatch.setattr(module, "profile_files_open", lambda *_a: False)
    monkeypatch.setattr(module, "get_effective_chromium_version", lambda: "159.0.8154.58.1")
    monkeypatch.setattr(module, "license_host_reachable", lambda **_kw: True)

    with pytest.raises(module.BrowserLaunchError, match=r"旧版 Pro 内核（158\.0\.8127\.36\.1）已被 CloakBrowser 官方停用.*159\.0\.8154\.58\.1"):
        await manager._wait_for_manual_start(
            _starting_process(exit_after=2, code=78),
            tmp_path,
            kernel_version="158.0.8127.36.1",
        )

    # Same exit 78 when already on latest or when license host is unreachable still blames network.
    assert "授权服务器" in module._browser_exit_reason(78, kernel_version="159.0.8154.58.1", host_reachable=True)
    assert "授权服务器" in module._browser_exit_reason(78, kernel_version="158.0.8127.36.1", host_reachable=False)
    assert "授权服务器" in module._browser_exit_reason(78, kernel_version="145.0.7632.109.2", host_reachable=True)


@pytest.mark.asyncio
async def test_start_wait_returns_once_the_profile_is_open(monkeypatch, tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    monkeypatch.setattr(module, "MAC_STARTUP_POLL_SECONDS", 0)
    readings = [False, False, True]
    monkeypatch.setattr(module, "profile_files_open", lambda *_a: readings.pop(0))

    await manager._wait_for_manual_start(_starting_process(exit_after=None), tmp_path)

    assert readings == []


@pytest.mark.asyncio
async def test_start_wait_ends_a_browser_that_never_opens(monkeypatch, tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    monkeypatch.setattr(module, "MAC_STARTUP_POLL_SECONDS", 0)
    monkeypatch.setattr(module, "MAC_STARTUP_OPEN_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(module, "profile_files_open", lambda *_a: False)
    terminate = AsyncMock()
    monkeypatch.setattr(module, "_terminate_process_async", terminate)
    process = _starting_process(exit_after=None)

    with pytest.raises(module.BrowserLaunchError, match="没有打开窗口"):
        await manager._wait_for_manual_start(process, tmp_path)

    terminate.assert_awaited_once_with(process)


@pytest.mark.asyncio
async def test_launch_stops_before_the_browser_when_the_proxy_is_dead(monkeypatch, tmp_path: Path):
    from backend.proxy_probe import ProbeResult

    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    launched = MagicMock()
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", launched)
    monkeypatch.setattr(module, "probe_proxy", lambda *_a: ProbeResult(
        ok=False, message="代理转发了连接，但 6 秒内没有连通外网：代理的出口很可能断了", stage="tls", seconds=6.0,
    ))
    profile = {**_profile(tmp_path, "cloakbrowser", "macos"), "proxy": "socks5://192.168.100.1:19998"}

    with pytest.raises(module.BrowserLaunchError, match="代理不可用"):
        await manager.launch(profile)

    launched.assert_not_called()
    assert "p1" not in manager.running


# ── License route ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("proxy", "version", "reachable", "expected"), [
    ("socks5://127.0.0.1:1080", "155.0.8059.39.1", False, ["--license-through-proxy"]),
    ("socks5://127.0.0.1:1080", "155.0.8059.39.1", True, []),
    (None, "155.0.8059.39.1", False, []),                  # no proxy to route through
    ("socks5://127.0.0.1:1080", "145.0.7632.109.2", False, []),  # kernel too old
])
async def test_license_check_goes_through_the_proxy_only_when_direct_fails(
    monkeypatch, tmp_path: Path, proxy, version, reachable, expected,
):
    import sys
    import types

    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    monkeypatch.setattr(module, "get_effective_chromium_version", lambda: version)
    monkeypatch.setattr(module, "license_host_reachable", lambda *_a, **_k: reachable)
    license_module = types.ModuleType("cloakbrowser.license")
    license_module.resolve_license_key = lambda: "cb_test"
    monkeypatch.setitem(sys.modules, "cloakbrowser.license", license_module)

    assert await manager._license_route_args(proxy, []) == expected


def test_license_host_bypasses_the_proxy_only_on_the_direct_route():
    direct = module._chrome_proxy_args("socks5://127.0.0.1:1080", bypass_license_host=True)
    through = module._chrome_proxy_args("socks5://127.0.0.1:1080", bypass_license_host=False)

    assert any("cloakbrowser.dev" in arg for arg in direct)
    assert not any("cloakbrowser.dev" in arg for arg in through)


# ── Launch wiring ────────────────────────────────────────────────────────────


def _profile(tmp_path: Path, engine: str, platform: str) -> dict:
    return {
        "id": "p1", "name": "awsdee@eeaa.xyz", "browser_engine": engine, "platform": platform,
        "fingerprint_seed": 1, "user_data_dir": str(tmp_path / "profile"),
        "screen_width": 1512, "screen_height": 982, "geoip": False,
    }


async def _manual_launch(monkeypatch, tmp_path: Path, host: str, engine: str = "cloakbrowser"):
    manager = BrowserManager(RuntimeConfig(host, "native", "native-window", tmp_path))
    launched = MagicMock(return_value=MagicMock(pid=4242, poll=MagicMock(return_value=None)))
    monkeypatch.setattr(module, "_launch_cloakbrowser_manual_process", launched)
    monkeypatch.setattr(module, "_launch_system_chrome_manual_process", launched)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())
    monkeypatch.setattr(manager, "_watch_macos_windows", AsyncMock())
    running = await manager.launch(_profile(tmp_path, engine, host), launch_mode="manual")
    return manager, running, launched.call_args.kwargs["args"]


@pytest.mark.asyncio
async def test_macos_launch_keeps_tabs_names_the_window_and_watches_it(monkeypatch, tmp_path: Path):
    manager, running, args = await _manual_launch(monkeypatch, tmp_path, "macos")

    keeper = tmp_path / "profile" / SESSION_KEEPER_DIRNAME
    assert any(a.startswith("--load-extension=") and str(keeper) in a for a in args)
    assert "--window-name=awsdee@eeaa.xyz" in args
    assert running.window_watch_task is not None
    await running.window_watch_task
    manager._watch_macos_windows.assert_awaited_once()


@pytest.mark.asyncio
async def test_system_chrome_on_macos_is_watched_but_gets_no_extension(monkeypatch, tmp_path: Path):
    _manager, running, args = await _manual_launch(monkeypatch, tmp_path, "macos", engine="system_chrome")

    assert "--window-name=awsdee@eeaa.xyz" in args
    assert running.window_watch_task is not None
    assert not (tmp_path / "profile" / SESSION_KEEPER_DIRNAME).exists()


@pytest.mark.asyncio
async def test_windows_launch_has_no_session_keeper(monkeypatch, tmp_path: Path):
    _manager, running, args = await _manual_launch(monkeypatch, tmp_path, "windows")

    assert running.window_watch_task is None
    assert not any(a.startswith("--window-name") for a in args)
    assert not (tmp_path / "profile" / SESSION_KEEPER_DIRNAME).exists()
    # The one extension a Windows manual launch does carry is the cookie
    # importer/pull-back extension, which is platform-independent.
    cookie_extension = tmp_path / "profile" / "manager-cookie-importer"
    assert any(
        a.startswith("--load-extension=") and str(cookie_extension) in a for a in args
    )


async def _debug_launch(monkeypatch, tmp_path: Path, *, headless: bool):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    manager._wait_for_cdp = AsyncMock()
    context = MagicMock(pages=[], _cloak_browser_process=MagicMock(pid=4242, poll=MagicMock(return_value=None)))
    context.add_init_script = AsyncMock()
    monkeypatch.setattr(module, "_launch_cloakbrowser_persistent_context_async", AsyncMock(return_value=context))
    monkeypatch.setattr(manager, "_watch_macos_windows", AsyncMock())
    running = await manager.launch(_profile(tmp_path, "cloakbrowser", "macos"), launch_mode="debug", headless=headless)
    return manager, running


@pytest.mark.asyncio
async def test_macos_debug_launch_is_watched_too(monkeypatch, tmp_path: Path):
    # Debug mode had no watch: its window closed, the browser stayed running.
    manager, running = await _debug_launch(monkeypatch, tmp_path, headless=False)

    assert running.window_watch_task is not None
    await running.window_watch_task
    manager._watch_macos_windows.assert_awaited_once()


@pytest.mark.asyncio
async def test_headless_debug_launch_has_no_window_to_watch(monkeypatch, tmp_path: Path):
    _manager, running = await _debug_launch(monkeypatch, tmp_path, headless=True)

    assert running.window_watch_task is None


# ── Ending a browser ─────────────────────────────────────────────────────────


class _Browser:
    """A running browser process that exits when asked to quit, unless stubborn."""

    def __init__(self, *, quits: bool):
        self.pid = 4242
        self.quits = quits
        self.quit_asked = False
        self.signals: list[str] = []
        self.returncode: int | None = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None and not (self.quit_asked and self.quits) and not self.signals:
            raise subprocess.TimeoutExpired("chromium", timeout)
        self.returncode = 0
        return 0

    def terminate(self):
        self.signals.append("TERM")

    def kill(self):
        self.signals.append("KILL")


@pytest.mark.asyncio
async def test_ending_a_browser_asks_that_app_to_quit_first(monkeypatch):
    browser = _Browser(quits=True)
    asked: list[int] = []

    def quit_app(pid):
        asked.append(pid)
        browser.quit_asked = True
        return True

    monkeypatch.setattr(module, "request_app_quit", quit_app)
    await module._terminate_process_async(browser)

    assert asked == [4242]
    assert browser.signals == []


@pytest.mark.asyncio
async def test_a_browser_that_does_not_quit_still_gets_sigterm(monkeypatch):
    browser = _Browser(quits=False)
    monkeypatch.setattr(module, "MAC_GRACEFUL_QUIT_SECONDS", 0)
    monkeypatch.setattr(module, "request_app_quit", lambda _pid: True)
    await module._terminate_process_async(browser)

    assert browser.signals == ["TERM"]


@pytest.mark.asyncio
async def test_without_an_app_to_ask_sigterm_is_sent_at_once(monkeypatch):
    browser = _Browser(quits=True)
    monkeypatch.setattr(module, "request_app_quit", lambda _pid: False)
    await module._terminate_process_async(browser)

    assert browser.signals == ["TERM"]


def test_request_app_quit_returns_false_on_unsupported_platform(monkeypatch):
    monkeypatch.setattr("backend.session_keeper.sys.platform", "linux")
    assert request_app_quit(os.getpid()) is False


def test_request_app_quit_ignores_windowless_pid_on_windows(monkeypatch):
    monkeypatch.setattr("backend.session_keeper.sys.platform", "win32")
    monkeypatch.setattr("backend.session_keeper._win32_toplevel_windows", lambda *_a, **_k: [])
    assert request_app_quit(os.getpid()) is False


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_request_app_quit_ignores_a_pid_that_is_no_app():
    # This test process is not an app, so there is nothing to ask (and nothing quits).
    assert request_app_quit(os.getpid()) is False


@pytest.mark.asyncio
async def test_a_browser_whose_window_closed_gets_sigterm_not_a_quit_request(monkeypatch):
    # Its profile is saved already; a quit request now would leave the
    # kernel's license seat taken for minutes.
    browser = _Browser(quits=True)
    asked: list[int] = []
    monkeypatch.setattr(module, "request_app_quit", lambda pid: asked.append(pid) or True)
    await module._terminate_process_async(browser, ask_to_quit=False)

    assert asked == []
    assert browser.signals == ["TERM"]


@pytest.mark.asyncio
async def test_stopping_after_the_last_window_closed_sigterms_before_the_context_closes(monkeypatch, tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    order: list[str] = []
    process = MagicMock(pid=4242)

    async def terminate(proc, *, ask_to_quit=True):
        order.append(f"terminate ask_to_quit={ask_to_quit}")

    async def close_context(*_a):
        order.append("close context")

    monkeypatch.setattr(module, "_terminate_process_async", terminate)
    monkeypatch.setattr(manager, "_close_context", close_context)
    manager.running["p1"] = module.RunningProfile(profile_id="p1", context=MagicMock(), cdp_port=None, browser_process=process)
    monkeypatch.setattr("backend.database.mark_profile_exit", lambda *_a: None)

    await manager.stop("p1", reason="关闭了浏览器窗口", profile_closed=True)

    assert order == ["terminate ask_to_quit=False", "close context", "terminate ask_to_quit=True"]


@pytest.mark.asyncio
async def test_window_watch_catches_quick_close_within_initial_delay_when_already_open(monkeypatch, tmp_path: Path):
    """If _wait_for_manual_start already observed open profile files and the user clicked ✕
    before _watch_macos_windows took its first sample, already_open=True prevents a stuck zombie."""
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    monkeypatch.setattr(module, "MAC_WINDOW_WATCH_START_SECONDS", 0)
    monkeypatch.setattr(module, "MAC_WINDOW_WATCH_INTERVAL_SECONDS", 0)
    remaining = [False, False]
    process = MagicMock(pid=42)
    process.poll.side_effect = lambda: None if remaining else 0
    monkeypatch.setattr(module, "profile_files_open", lambda *_a: remaining.pop(0))
    stop = AsyncMock()
    monkeypatch.setattr(manager, "stop", stop)

    await manager._watch_macos_windows("p1", process, tmp_path, already_open=True)

    stop.assert_awaited_once_with("p1", reason="关闭了浏览器窗口", profile_closed=True)


@pytest.mark.asyncio
async def test_stop_auto_detects_already_closed_macos_window_to_avoid_4min_seat_lock(monkeypatch, tmp_path: Path):
    """Clicking Stop/Reset right after closing the browser window via ✕ must use SIGTERM
    (ask_to_quit=False), never request_app_quit on a 0-window process."""
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    browser = _Browser(quits=True)
    asked: list[int] = []
    monkeypatch.setattr(module, "request_app_quit", lambda pid: asked.append(pid) or True)
    monkeypatch.setattr(module, "profile_files_open", lambda *_a: False)
    monkeypatch.setattr("backend.database.mark_profile_exit", lambda *_a: None)
    manager.running["p1"] = module.RunningProfile(
        profile_id="p1",
        context=None,
        cdp_port=None,
        browser_process=browser,
        user_data_dir=tmp_path,
    )

    await manager.stop("p1", reason="重置环境", profile_closed=False)

    assert asked == []
    assert browser.signals == ["TERM"]


@pytest.mark.asyncio
async def test_stop_uses_sigterm_for_headless_browser_to_avoid_seat_lock(monkeypatch, tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    browser = _Browser(quits=True)
    asked: list[int] = []
    monkeypatch.setattr(module, "request_app_quit", lambda pid: asked.append(pid) or True)
    monkeypatch.setattr("backend.database.mark_profile_exit", lambda *_a: None)
    manager.running["p1"] = module.RunningProfile(
        profile_id="p1",
        context=None,
        cdp_port=None,
        browser_process=browser,
        headless=True,
        user_data_dir=tmp_path,
    )

    await manager.stop("p1", reason="养号完成", profile_closed=False)

    assert asked == []
    assert browser.signals == ["TERM"]


@pytest.mark.asyncio
async def test_reap_closed_windows_harvests_windowless_macos_browser_immediately(monkeypatch, tmp_path: Path):
    manager = BrowserManager(RuntimeConfig("macos", "native", "native-window", tmp_path))
    browser = _Browser(quits=True)
    asked: list[int] = []
    monkeypatch.setattr(module, "request_app_quit", lambda pid: asked.append(pid) or True)
    monkeypatch.setattr(module, "profile_files_open", lambda *_a: False)
    monkeypatch.setattr("backend.database.mark_profile_exit", lambda *_a: None)
    manager.running["p1"] = module.RunningProfile(
        profile_id="p1",
        context=None,
        cdp_port=None,
        browser_process=browser,
        headless=False,
        user_data_dir=tmp_path,
    )

    reaped = await manager.reap_closed_windows()

    assert reaped == ["p1"]
    assert "p1" not in manager.running
    assert asked == []
    assert browser.signals == ["TERM"]


@pytest.mark.asyncio
async def test_license_seat_endpoint_tracks_cloud_releasing_and_ready(monkeypatch):
    from backend import main

    cloud_payload = {
        "tier": "free",
        "plan": "free",
        "active": 1,
        "limit": 1,
        "cloud_state": "ok",
        "reason": None,
    }
    monkeypatch.setattr(main.kernel, "query_cloud_seats", lambda: dict(cloud_payload))
    saved_running = dict(main.browser_mgr.running)
    main.browser_mgr.running.clear()
    try:
        main.browser_mgr._note_cloak_seat_event(closed=True)
        releasing_resp = await main.get_license_seat_status(force=True)
        assert releasing_resp.state == "releasing_cloud"
        assert releasing_resp.releasing is True
        assert releasing_resp.can_open_now is False
        assert "1/1" in releasing_resp.label

        cloud_payload["active"] = 0
        main.browser_mgr._note_cloak_seat_event()
        ready_resp = await main.get_license_seat_status(force=True)
        assert ready_resp.state == "ready"
        assert ready_resp.releasing is False
        assert ready_resp.can_open_now is True
        assert "0/1" in ready_resp.label
    finally:
        main.browser_mgr.running.clear()
        main.browser_mgr.running.update(saved_running)
