"""Windows 1:1 parity tests across browser lifecycle, cookies, console suppression, HiDPI, kernels, and updates."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import types
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend import (
    backup as backups,
    browser_manager as bm_mod,
    cloak_runtime,
    database as db,
    desktop_app,
    google_isolation,
    host_display,
    kernel,
    profile_reset,
    self_update,
    session_keeper,
    updater,
    xray_runtime,
)
from backend.browser_manager import BrowserManager, RunningProfile
from backend.runtime import RuntimeConfig
from backend.update_job import UpdateEnv, UpdateJob


def _write_cookies_sqlite(
    cookies_db: Path,
    rows: list[tuple[str, str, str, int, int]],
) -> Path:
    cookies_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(cookies_db))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cookies (
                host_key TEXT NOT NULL,
                name TEXT NOT NULL,
                path TEXT NOT NULL,
                is_persistent INTEGER NOT NULL DEFAULT 1,
                expires_utc INTEGER NOT NULL DEFAULT 13400000000000000
            )
            """
        )
        conn.execute("DELETE FROM cookies")
        conn.executemany(
            "INSERT INTO cookies (host_key, name, path, is_persistent, expires_utc) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return cookies_db


class _FakeWin32User32:
    """Mock Win32 user32 matching EnumWindows / IsWindowVisible / IsIconic / PostMessageW semantics."""

    def __init__(self, windows: list[dict]):
        # Each entry: {"hwnd": int, "pid": int, "owner": int, "visible": bool, "iconic": bool}
        self.windows = list(windows)
        self.by_hwnd = {w["hwnd"]: w for w in windows}
        self.posted: list[tuple[int, int, int, int]] = []

    def EnumWindows(self, callback, lparam):  # noqa: N802
        for w in list(self.windows):
            if not callback(w["hwnd"], lparam):
                break
        return 1

    def GetWindowThreadProcessId(self, hwnd, lpdw_process_id):  # noqa: N802
        info = self.by_hwnd.get(int(hwnd) if hwnd else 0, {})
        pid_val = int(info.get("pid", 0))
        ctypes.cast(lpdw_process_id, ctypes.POINTER(ctypes.c_uint32)).contents.value = pid_val
        return 1

    def GetWindow(self, hwnd, cmd):  # noqa: N802
        assert cmd == 4  # GW_OWNER
        info = self.by_hwnd.get(int(hwnd) if hwnd else 0, {})
        return int(info.get("owner", 0)) or None

    def IsWindowVisible(self, hwnd):  # noqa: N802
        info = self.by_hwnd.get(int(hwnd) if hwnd else 0, {})
        return 1 if info.get("visible") else 0

    def IsIconic(self, hwnd):  # noqa: N802
        info = self.by_hwnd.get(int(hwnd) if hwnd else 0, {})
        return 1 if info.get("iconic") else 0

    def PostMessageW(self, hwnd, msg, wparam, lparam):  # noqa: N802
        self.posted.append((int(hwnd), int(msg), int(wparam), int(lparam)))
        return 1


# ── 1. Graceful WM_CLOSE & Closed-Window / Instant Seat Release on Windows ──


def test_windows_request_app_quit_posts_wm_close_only_to_toplevel_browser_windows(
    monkeypatch: pytest.MonkeyPatch,
):
    fake_u32 = _FakeWin32User32([
        # Target browser's main visible window -> MUST receive WM_CLOSE (0x0010)
        {"hwnd": 0x1001, "pid": 8888, "owner": 0, "visible": True, "iconic": False},
        # Target browser's minimized window -> MUST also receive WM_CLOSE
        {"hwnd": 0x1002, "pid": 8888, "owner": 0, "visible": False, "iconic": True},
        # Target browser's hidden internal helper (IME / Chrome_MessageWindow) -> MUST NOT receive WM_CLOSE
        {"hwnd": 0x1003, "pid": 8888, "owner": 0, "visible": False, "iconic": False},
        # Owned modal child window -> skipped (closing owner closes it)
        {"hwnd": 0x1004, "pid": 8888, "owner": 0x1001, "visible": True, "iconic": False},
        # Another browser profile's PID -> MUST NOT be touched
        {"hwnd": 0x2001, "pid": 9999, "owner": 0, "visible": True, "iconic": False},
    ])
    monkeypatch.setattr(session_keeper.sys, "platform", "win32")
    monkeypatch.setattr(session_keeper, "_get_win32_user32", lambda: fake_u32)
    monkeypatch.setattr(session_keeper, "_win32_process_alive", lambda *_a, **_k: True)

    assert session_keeper.request_app_quit(8888) is True
    assert fake_u32.posted == [
        (0x1001, 0x0010, 0, 0),
        (0x1002, 0x0010, 0, 0),
    ]


@pytest.mark.asyncio
async def test_windows_terminate_process_waits_for_graceful_wm_close_before_hard_kill(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(bm_mod.sys, "platform", "win32")

    events: list[str] = []

    class WinChromiumProcess:
        pid = 7777
        returncode: int | None = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            if "wm_close" in events:
                events.append("flushed_cookies_and_exited_0")
                self.returncode = 0
                return 0
            raise subprocess.TimeoutExpired("chrome.exe", timeout)

        def terminate(self):
            events.append("HARD_TERMINATE_PROCESS")
            self.returncode = 1

    proc = WinChromiumProcess()
    monkeypatch.setattr(bm_mod, "request_app_quit", lambda pid: events.append("wm_close") or (pid == 7777))

    await bm_mod._terminate_process_async(proc)
    assert events == ["wm_close", "flushed_cookies_and_exited_0"]
    assert "HARD_TERMINATE_PROCESS" not in events


def test_windows_profile_files_open_never_spawns_lsof_and_preserves_minimized_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    def forbid_subprocess(*_a, **_kw):
        raise AssertionError("profile_files_open must NEVER invoke lsof on Windows")

    monkeypatch.setattr(session_keeper.sys, "platform", "win32")
    monkeypatch.setattr(session_keeper.subprocess, "run", forbid_subprocess)
    monkeypatch.setattr(session_keeper, "_win32_process_alive", lambda *_a, **_k: True)

    # Minimized window (IsIconic=True, IsWindowVisible=True or False) -> True (still open!)
    u32_minimized = _FakeWin32User32([
        {"hwnd": 0x3001, "pid": 5150, "owner": 0, "visible": False, "iconic": True},
    ])
    monkeypatch.setattr(session_keeper, "_get_win32_user32", lambda: u32_minimized)
    assert session_keeper.profile_files_open(5150, tmp_path) is True

    # Only hidden background helper window left -> False (all user windows closed!)
    u32_closed = _FakeWin32User32([
        {"hwnd": 0x3002, "pid": 5150, "owner": 0, "visible": False, "iconic": False},
    ])
    monkeypatch.setattr(session_keeper, "_get_win32_user32", lambda: u32_closed)
    assert session_keeper.profile_files_open(5150, tmp_path) is False

    # Exited / non-existent process -> None
    monkeypatch.setattr(session_keeper, "_win32_process_alive", lambda *_a, **_k: False)
    assert session_keeper.profile_files_open(5150, tmp_path) is None


@pytest.mark.asyncio
async def test_windows_watch_process_guards_startup_then_releases_seat_within_sub_half_second(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    manager = BrowserManager(RuntimeConfig("windows", "native", "native-window", tmp_path))
    monkeypatch.setattr(bm_mod, "PROCESS_WATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr("backend.database.mark_profile_exit", lambda *_a: None)

    # Simulate: 3 startup polls before first window opens (False, False, False),
    # then window visible (True), minimized (True), then user closes window (False, False)
    # while background chrome.exe lingers (poll() is None).
    readings = [False, False, False, True, True, False, False]
    proc = MagicMock(pid=6060)
    proc.poll.return_value = None
    monkeypatch.setattr(bm_mod, "profile_files_open", lambda *_a: readings.pop(0) if readings else False)
    monkeypatch.setattr(bm_mod, "_terminate_process_async", AsyncMock())

    manager.running["win-p1"] = RunningProfile(
        profile_id="win-p1",
        context=None,
        cdp_port=None,
        browser_process=proc,
        browser_engine="cloakbrowser",
        user_data_dir=tmp_path,
        uses_pro_seat=True,
        seen_profile_open=False,
    )
    prev_seq = manager.seat_change_seq

    await manager._watch_process("win-p1", proc)

    # Must NOT have killed during the 3 startup False polls, and MUST have reaped after True -> False, False!
    assert readings == []
    assert "win-p1" not in manager.running
    assert manager.seat_change_seq > prev_seq


@pytest.mark.asyncio
async def test_windows_watch_process_releases_seat_immediately_on_process_exit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    manager = BrowserManager(RuntimeConfig("windows", "native", "native-window", tmp_path))
    monkeypatch.setattr(bm_mod, "PROCESS_WATCH_POLL_SECONDS", 0.01)
    monkeypatch.setattr("backend.database.mark_profile_exit", lambda *_a: None)
    monkeypatch.setattr(bm_mod, "_terminate_process_async", AsyncMock())

    polls = [None, 0]
    proc = MagicMock(pid=6161)
    proc.poll.side_effect = lambda: polls.pop(0) if polls else 0
    proc.wait.return_value = 0

    manager.running["win-p2"] = RunningProfile(
        profile_id="win-p2",
        context=None,
        cdp_port=None,
        browser_process=proc,
        browser_engine="cloakbrowser",
        user_data_dir=tmp_path,
        uses_pro_seat=True,
        seen_profile_open=True,
    )
    before_seq = manager.seat_change_seq

    await manager._watch_process("win-p2", proc)

    assert "win-p2" not in manager.running
    assert manager.seat_change_seq == before_seq + 1
    assert manager.last_cloak_close_mono > 0


# ── 2. Windows Default\Network\Cookies, File Locks, Cookie Vault, & Backups ─


def test_google_isolation_and_cookie_vault_read_windows_network_cookies_and_survive_share_deny_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    google_isolation.clear_cache()
    profile_dir = tmp_path / "win-profile"
    net_cookies = profile_dir / "Default" / "Network" / "Cookies"

    _write_cookies_sqlite(
        net_cookies,
        [
            ("mail.google.com", "GMAIL_AT", "/mail/u/0/", 1, 13400000000000000),
            ("mail.google.com", "GMAIL_AT", "/mail/u/1/", 1, 13400000000000000),
            ("accounts.google.com", "LSID", "/", 1, 13400000000000000),
        ],
    )

    assert google_isolation.inspect_google_cookies(profile_dir) == (2, True)
    assert google_isolation.has_persistent_cookies_on_disk(profile_dir) is True

    # Cookie Vault eligibility on Windows profile with Default/Network/Cookies ONLY (no Default/Cookies!)
    manager = BrowserManager(RuntimeConfig("windows", "native", "native-window", tmp_path))
    assert manager._should_allow_vault_restore({"id": "w1"}, profile_dir, "cloakbrowser") is True

    # Simulate Chromium running on Windows: mtime advances AND Network Service holds WinError 32 share-deny lock
    st = net_cookies.stat()
    os.utime(net_cookies, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

    def win32_share_deny_lock(*_a, **_kw):
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")

    monkeypatch.setattr(google_isolation, "_query_readonly", win32_share_deny_lock)

    # Pre-launch cached multi-account warning (2, True) MUST be preserved instead of wiping to (0, False)!
    assert google_isolation.inspect_google_cookies(profile_dir) == (2, True)


def test_google_isolation_prefers_newer_windows_network_cookies_over_stale_legacy_cookies(
    tmp_path: Path,
):
    google_isolation.clear_cache()
    profile_dir = tmp_path / "migrated-profile"
    legacy = _write_cookies_sqlite(
        profile_dir / "Default" / "Cookies",
        [("mail.google.com", "GMAIL_AT", "/mail/u/0/", 1, 13400000000000000)],
    )
    win_net = _write_cookies_sqlite(
        profile_dir / "Default" / "Network" / "Cookies",
        [
            ("mail.google.com", "GMAIL_AT", "/mail/u/0/", 1, 13400000000000000),
            ("mail.google.com", "GMAIL_AT", "/mail/u/1/", 1, 13400000000000000),
            ("mail.google.com", "GMAIL_AT", "/mail/u/2/", 1, 13400000000000000),
        ],
    )
    st = legacy.stat()
    os.utime(win_net, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))

    assert google_isolation.inspect_google_cookies(profile_dir) == (3, True)


def test_backup_and_slim_preserve_windows_network_cookies_and_exclude_windows_caches(
    tmp_db: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    profile = db.create_profile(name="Win Backup", platform="windows", fingerprint_seed=42424)
    pid = profile["id"]
    pdir = tmp_db / "profiles" / pid

    # Essential Windows state (Default/Network/Cookies MUST NOT be confused with NetworkCache!)
    (pdir / "Default" / "Network").mkdir(parents=True)
    (pdir / "Default" / "Network" / "Cookies").write_bytes(b"win-dpapi-cookies")
    (pdir / "Default" / "Network" / "TransportSecurity").write_bytes(b"hsts")
    (pdir / "Default" / "Preferences").write_text('{"exit_type":"Normal"}', encoding="utf-8")
    (pdir / "Local State").write_text('{"os_crypt":{"encrypted_key":"dpapi"}}', encoding="utf-8")

    # Windows Chromium caches & ephemeral files that MUST be excluded
    for rel in (
        "Default/Cache/Cache_Data/f_000001",
        "Default/Code Cache/js/index",
        "Default/GPUCache/data_1",
        "Default/DawnCache/data_1",
        "Default/DawnGraphiteCache/data_1",
        "Default/DawnWebGPUCache/data_1",
        "Default/Service Worker/CacheStorage/sw1/blob",
        "Default/Service Worker/ScriptCache/index",
        "Default/NetworkCache/entry",
        "GrShaderCache/GPUCache/data_0",
        "ShaderCache/data_0",
        "Safe Browsing/UrlSoceng",
        "WasmTtsEngine/model.bin",
        "Crashpad/reports/ crash.dmp",
        "BrowserMetrics/BrowserMetrics-65A.pma",
        "xray/xray.log",
        "lockfile",
    ):
        target = pdir / Path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"cache-bytes" * 20)

    zip_path = backups.create_full_backup(tmp_db)
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())

    prefix = f"profiles/{pid}/"
    assert prefix + "Default/Network/Cookies" in names
    assert prefix + "Default/Network/TransportSecurity" in names
    assert prefix + "Default/Preferences" in names
    assert prefix + "Local State" in names

    for excluded in (
        "Default/Cache/Cache_Data/f_000001",
        "Default/Code Cache/js/index",
        "Default/GPUCache/data_1",
        "Default/DawnCache/data_1",
        "Default/DawnGraphiteCache/data_1",
        "Default/DawnWebGPUCache/data_1",
        "Default/Service Worker/CacheStorage/sw1/blob",
        "Default/Service Worker/ScriptCache/index",
        "Default/NetworkCache/entry",
        "GrShaderCache/GPUCache/data_0",
        "ShaderCache/data_0",
        "Safe Browsing/UrlSoceng",
        "WasmTtsEngine/model.bin",
        "Crashpad/reports/ crash.dmp",
        "BrowserMetrics/BrowserMetrics-65A.pma",
        "xray/xray.log",
        "lockfile",
    ):
        assert prefix + excluded not in names

    # Inject legacy Windows Cache_Data into zip and verify slim_backup_archive strips it while keeping Network/Cookies
    with zipfile.ZipFile(zip_path, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(prefix + "System Profile/Cache_Data/huge_win_cache.bin", b"Z" * 100_000)

    before, after = backups.slim_backup_archive(zip_path)
    assert after < before
    with zipfile.ZipFile(zip_path, "r") as zf:
        slimmed_names = set(zf.namelist())
    assert prefix + "Default/Network/Cookies" in slimmed_names
    assert prefix + "System Profile/Cache_Data/huge_win_cache.bin" not in slimmed_names


def test_backup_tolerates_transient_non_core_permission_error_but_protects_core_cookies(
    tmp_db: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    profile = db.create_profile(name="Win Lock Test", platform="windows", fingerprint_seed=51515)
    pid = profile["id"]
    pdir = tmp_db / "profiles" / pid
    (pdir / "Default" / "Network").mkdir(parents=True)
    (pdir / "Default" / "Network" / "Cookies").write_bytes(b"cookies")
    (pdir / "Default" / "Visited Links").write_bytes(b"transient-lock")

    orig_write = zipfile.ZipFile.write

    def lock_non_core(self, filename, arcname=None, compress_type=None, compresslevel=None):
        if Path(filename).name == "Visited Links":
            raise PermissionError(13, "WinError 32 transient lock")
        return orig_write(self, filename, arcname, compress_type, compresslevel)

    monkeypatch.setattr(backups.time, "sleep", lambda _s: None)
    monkeypatch.setattr(zipfile.ZipFile, "write", lock_non_core)
    zpath = backups.create_full_backup(tmp_db)
    with zipfile.ZipFile(zpath) as zf:
        assert f"profiles/{pid}/Default/Network/Cookies" in zf.namelist()
        assert f"profiles/{pid}/Default/Visited Links" not in zf.namelist()

    def lock_core_cookies(self, filename, arcname=None, compress_type=None, compresslevel=None):
        if Path(filename).name == "Cookies":
            raise PermissionError(13, "WinError 32 Cookies locked")
        return orig_write(self, filename, arcname, compress_type, compresslevel)

    monkeypatch.setattr(zipfile.ZipFile, "write", lock_core_cookies)
    with pytest.raises(backups.BackupError, match="Cookies"):
        backups.create_full_backup(tmp_db)


def test_profile_reset_wipe_falls_back_to_inplace_rmtree_when_windows_rename_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir = tmp_path / "p-win"
    (data_dir / "Default" / "Network").mkdir(parents=True)
    (data_dir / "Default" / "Network" / "Cookies").write_bytes(b"secret")

    monkeypatch.setattr(profile_reset.time, "sleep", lambda _s: None)
    monkeypatch.setattr(Path, "rename", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("WinError 5")))

    removed_count = profile_reset.wipe_data_dir(data_dir)
    assert removed_count == 1
    assert not data_dir.exists()


# ── 3. Zero Black Console Window Flash (CREATE_NO_WINDOW) & App-Mode Panel ──


@pytest.mark.asyncio
async def test_windows_background_subprocesses_pass_create_no_window_while_gui_browsers_do_not(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    CREATE_NO_WINDOW = 0x08000000  # noqa: N806
    monkeypatch.setattr(sys, "platform", "win32")

    # 1. Xray background proxy subprocess -> MUST pass CREATE_NO_WINDOW
    xray_dir = tmp_path / "xray"
    xray_dir.mkdir()
    binary = xray_dir / "xray.exe"
    binary.write_text("xray")
    (xray_dir / "geoip.dat").write_bytes(b"g")
    (xray_dir / "geosite.dat").write_bytes(b"s")

    xray_kwargs: dict = {}

    class DummyAsyncProc:
        returncode = None

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = 0

        async def wait(self):
            return 0

    async def fake_exec(*_a, **kw):
        xray_kwargs.update(kw)
        return DummyAsyncProc()

    monkeypatch.setattr(xray_runtime, "ensure_xray_runtime", AsyncMock(return_value=(binary, xray_dir)))
    monkeypatch.setattr(xray_runtime.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(xray_runtime, "_wait_for_xray", AsyncMock())
    monkeypatch.setattr(xray_runtime, "_free_port", lambda: 45678)

    xp = await xray_runtime.start_xray_proxy(
        "vless://11111111-1111-1111-1111-111111111111@example.com:443",
        user_data_dir=tmp_path / "udd",
        data_dir=tmp_path,
    )
    assert xray_kwargs["creationflags"] & CREATE_NO_WINDOW == CREATE_NO_WINDOW
    await xp.close()

    # 2. desktop_app CLI probes (netstat, tasklist, taskkill) -> MUST pass CREATE_NO_WINDOW
    cli_flags: list[int] = []

    def recording_runner(cmd, **kw):
        cli_flags.append(int(kw.get("creationflags", 0)))
        out = {
            "netstat": "  TCP    127.0.0.1:8080   0.0.0.0:0   LISTENING   4242\n",
            "tasklist": '"CloakBrowser Manager.exe","4242","Console","1","80,000 K"',
        }.get(cmd[0], "")
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    assert desktop_app.listening_pid(8080, system="Windows", runner=recording_runner) == 4242
    assert "CloakBrowser" in desktop_app.process_command(4242, system="Windows", runner=recording_runner)
    assert desktop_app.stop_existing_manager(
        8080,
        system="Windows",
        runner=recording_runner,
        port_free=lambda _p: True,
        sleep=lambda _s: None,
    )
    assert all(flag & CREATE_NO_WINDOW == CREATE_NO_WINDOW for flag in cli_flags)

    # 3. updater._run_command -> MUST pass CREATE_NO_WINDOW
    updater_kw: dict = {}
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda cmd, **kw: updater_kw.update(kw) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    updater._run_command(["git", "status"], tmp_path, 10)
    assert updater_kw["creationflags"] & CREATE_NO_WINDOW == CREATE_NO_WINDOW

    # 4. self_update.launch_detached -> MUST pass CREATE_NO_WINDOW and NEVER combine DETACHED_PROCESS (0x08)
    detached_kw: dict = {}
    monkeypatch.setattr(self_update.subprocess, "Popen", lambda cmd, **kw: detached_kw.update(kw) or MagicMock())
    self_update.launch_detached(["cmd.exe", "/c", "install.cmd"])
    assert detached_kw["creationflags"] & CREATE_NO_WINDOW == CREATE_NO_WINDOW
    assert detached_kw["creationflags"] & 0x00000008 == 0  # DETACHED_PROCESS must NOT be combined!

    # 5. Headed GUI browser launches (_chrome_popen_kwargs & open_panel) -> MUST NOT pass CREATE_NO_WINDOW
    gui_kw = bm_mod._chrome_popen_kwargs({"PATH": ""})
    assert int(gui_kw.get("creationflags", 0)) & CREATE_NO_WINDOW == 0

    panel_kw: dict = {}
    monkeypatch.setattr(desktop_app.sys, "platform", "win32")
    monkeypatch.setattr(desktop_app.subprocess, "Popen", lambda cmd, **kw: panel_kw.update(kw) or MagicMock())
    edge_exe = tmp_path / "msedge.exe"
    edge_exe.touch()
    desktop_app.open_panel("http://127.0.0.1:8080", chrome_app=edge_exe)
    assert int(panel_kw.get("creationflags", 0)) & CREATE_NO_WINDOW == 0


def test_windows_app_mode_panel_handles_mixed_case_env_and_edge_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(desktop_app.sys, "platform", "win32")
    pf = tmp_path / "Program Files"
    pfx86 = tmp_path / "Program Files (x86)"
    local = tmp_path / "AppData" / "Local"
    edge = pfx86 / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    edge.parent.mkdir(parents=True)
    edge.touch()

    cands = desktop_app.windows_chrome_candidates({
        "ProgramFiles": str(pf),
        "ProgramFiles(x86)": str(pfx86),
        "LocalAppData": str(local),
    })
    assert desktop_app.find_chrome(cands) == edge
    assert desktop_app.open_panel_command("http://127.0.0.1:8080", edge, "win32") == [
        str(edge),
        "--app=http://127.0.0.1:8080",
    ]


# ── 4. Windows HiDPI Screen Resolution, Multi-Kernel Discovery, & Self-Update


def _mock_win_display_libs(
    *,
    awareness: int,
    phys_w: int,
    phys_h: int,
    work_h: int,
    work_left: int = 0,
    work_top: int = 0,
    dpi: int = 96,
):
    u32 = MagicMock()
    shcore = MagicMock()
    u32.GetThreadDpiAwarenessContext.return_value = 0xCAFE
    u32.GetAwarenessFromDpiAwarenessContext.return_value = awareness
    u32.GetDpiForSystem.return_value = dpi
    u32.MonitorFromPoint.return_value = 0xBEEF

    def fill_monitor_info(_hmon, info_ptr):
        info = ctypes.cast(info_ptr, ctypes.POINTER(host_display._WinMonitorInfo)).contents
        info.rcMonitor.left = 0
        info.rcMonitor.top = 0
        info.rcMonitor.right = phys_w
        info.rcMonitor.bottom = phys_h
        info.rcWork.left = work_left
        info.rcWork.top = work_top
        info.rcWork.right = phys_w
        info.rcWork.bottom = work_top + work_h
        return 1

    u32.GetMonitorInfoW.side_effect = fill_monitor_info

    def fill_monitor_dpi(_hmon, _mdt, dx_ptr, dy_ptr):
        ctypes.cast(dx_ptr, ctypes.POINTER(ctypes.c_uint)).contents.value = dpi
        ctypes.cast(dy_ptr, ctypes.POINTER(ctypes.c_uint)).contents.value = dpi
        return 0

    shcore.GetDpiForMonitor.side_effect = fill_monitor_dpi
    return u32, shcore, None


@pytest.mark.parametrize(
    ("awareness", "raw_w", "raw_h", "raw_work_h", "dpi", "expected_screen", "expected_frame"),
    [
        # DPI-unaware process on 150% laptop: DWM already returns 1920x1200 logical CSS pixels
        (0, 1920, 1200, 1152, 96, (1920, 1200), (0, 0, 1920, 1152)),
        # System-DPI-aware process on 150% (144 DPI) 2880x1800 laptop -> 1920x1200 CSS pixels!
        (1, 2880, 1800, 1728, 144, (1920, 1200), (0, 0, 1920, 1152)),
        # Per-Monitor-DPI-aware process on 200% (192 DPI) 4K 3840x2160 monitor -> 1920x1080 CSS pixels!
        (2, 3840, 2160, 2064, 192, (1920, 1080), (0, 0, 1920, 1032)),
    ],
)
def test_windows_hidpi_screen_and_work_area_normalize_to_css_logical_pixels(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    awareness: int,
    raw_w: int,
    raw_h: int,
    raw_work_h: int,
    dpi: int,
    expected_screen: tuple[int, int],
    expected_frame: tuple[int, int, int, int],
):
    libs = _mock_win_display_libs(
        awareness=awareness,
        phys_w=raw_w,
        phys_h=raw_h,
        work_h=raw_work_h,
        dpi=dpi,
    )
    monkeypatch.setattr(host_display.sys, "platform", "win32")
    monkeypatch.setattr(host_display, "_get_win32_display_libs", lambda: libs)

    assert host_display.primary_screen_size() == expected_screen
    assert host_display.primary_visible_frame() == expected_frame

    # Verify BrowserManager.follow_real_screen on a Windows host computes exact taskbar_height
    monkeypatch.setattr(bm_mod, "primary_screen_size", host_display.primary_screen_size)
    monkeypatch.setattr(bm_mod, "primary_visible_frame", host_display.primary_visible_frame)
    mgr = BrowserManager(RuntimeConfig("windows", "native", "native-window", tmp_path))
    followed = mgr.follow_real_screen({
        "id": "win-real-screen",
        "platform": "windows",
        "browser_engine": "cloakbrowser",
        "screen_width": 1440,
        "screen_height": 900,
        "fingerprint_options": {"screen": "real"},
    })
    assert (followed["screen_width"], followed["screen_height"]) == expected_screen
    assert followed[bm_mod.VISIBLE_FRAME_KEY] == expected_frame
    assert followed["fingerprint_options"]["taskbar_height"] == expected_screen[1] - expected_frame[3]


def test_windows_kernel_discovery_spans_home_and_localappdata_for_145_oss_and_158_pro(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    cloak_runtime._KERNEL_SCAN_CACHE.clear()
    home_cache = tmp_path / "home" / ".cloakbrowser"
    local_app_data = tmp_path / "AppData" / "Local"
    alt_cache = local_app_data / "cloakbrowser"

    oss_exe = alt_cache / "chromium-145.0.7632.109.2" / "chrome.exe"
    pro_exe = home_cache / "chromium-158.0.8127.36.1-pro" / "chrome.exe"
    oss_exe.parent.mkdir(parents=True)
    pro_exe.parent.mkdir(parents=True)
    oss_exe.write_bytes(b"MZ-145-oss")
    pro_exe.write_bytes(b"MZ-158-pro")

    monkeypatch.setattr(cloak_runtime.sys, "platform", "win32")
    monkeypatch.delenv("CLOAKBROWSER_CACHE_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    resolved_145, ver_145 = cloak_runtime.resolve_cached_kernel_binary(
        "145.0.7632.109.2", cache_dir=home_cache, prefer_pro=True, use_cache=False
    )
    assert resolved_145 == oss_exe
    assert ver_145 == "145.0.7632.109.2"
    assert bm_mod._is_non_pro_cloak_binary(resolved_145, resolved_145) is True

    resolved_158, ver_158 = cloak_runtime.resolve_cached_kernel_binary(
        "158.0.8127.36.1", cache_dir=home_cache, prefer_pro=True, use_cache=False
    )
    assert resolved_158 == pro_exe
    assert ver_158 == "158.0.8127.36.1"
    assert bm_mod._is_non_pro_cloak_binary(resolved_158, resolved_158) is False

    installed = kernel.list_installed(home_cache, str(pro_exe.parent))
    assert [(k.name, k.pro, k.in_use) for k in installed] == [
        ("chromium-158.0.8127.36.1-pro", True, True),
        ("chromium-145.0.7632.109.2", False, False),
    ]


@pytest.mark.asyncio
async def test_windows_stealth_launch_flags_geoip_fail_closed_and_geolocation_circuit_breaker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    manager = BrowserManager(RuntimeConfig("windows", "native", "native-window", tmp_path))
    win_profile = {
        "id": "win-stealth",
        "name": "Win Stealth",
        "platform": "windows",
        "browser_engine": "cloakbrowser",
        "fingerprint_seed": 73571,
        "gpu_vendor": "Google Inc. (NVIDIA)",
        "gpu_renderer": "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 (0x00002882) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "hardware_concurrency": 16,
        "device_memory": 8,
        "screen_width": 1920,
        "screen_height": 1080,
        "proxy": "socks5://127.0.0.1:1080",
        "geoip": True,
        "user_data_dir": str(tmp_path / "win-stealth-udd"),
        "fingerprint_options": {"geolocation": "ip", "webrtc": "spoof"},
    }

    # 1. Fail-closed GeoIP on Windows when proxy GeoIP lookup fails and no cache exists
    monkeypatch.setattr(bm_mod, "fetch_proxy_geo", AsyncMock(side_effect=RuntimeError("proxy timeout")))
    with pytest.raises(bm_mod.BrowserLaunchError, match="无法查询当前出口 IP"):
        await manager.launch(win_profile, launch_mode="manual")

    # 2. Successful GeoIP -> full Windows stealth flags + NetworkOnly geolocation circuit breaker
    monkeypatch.setattr(
        bm_mod,
        "fetch_proxy_geo",
        AsyncMock(
            return_value={
                "ip": "198.51.100.44",
                "country_code": "US",
                "timezone": "America/New_York",
                "suggested_locale": "en-US",
                "latitude": 40.7128,
                "longitude": -74.0060,
            }
        ),
    )
    captured: dict = {}

    def fake_win_cloak_launch(**kwargs):
        captured.update(kwargs)
        return MagicMock(pid=9191, poll=MagicMock(return_value=None))

    monkeypatch.setattr(bm_mod, "_launch_cloakbrowser_manual_process", fake_win_cloak_launch)
    monkeypatch.setattr(manager, "_watch_process", AsyncMock())
    monkeypatch.setattr(manager, "_watch_language_choice", AsyncMock())

    await manager.launch(win_profile, launch_mode="manual")
    args = captured["args"]
    assert "--fingerprint=73571" in args
    assert "--fingerprint-platform=windows" in args
    assert "--fingerprint-gpu-vendor=Google Inc. (NVIDIA)" in args
    assert any("Direct3D11" in a and "0x00002882" in a for a in args)
    assert "--fingerprint-timezone=America/New_York" in args
    assert "--fingerprint-locale=en-US" in args
    assert "--lang=en-US" in args
    assert "--fingerprint-webrtc-ip=198.51.100.44" in args
    assert any(bm_mod.SAFE_NO_CORELOCATION_FEATURE in a for a in args)


def test_windows_one_click_self_update_verifies_sha256_backs_up_and_writes_stdin_safe_script(
    tmp_path: Path,
):
    installer_bytes = b"MZ-InnoSetup-Installer-Payload" * 500
    sha = hashlib.sha256(installer_bytes).hexdigest()
    asset_name = "CloakBrowser-Manager-0.10.53-windows-x64-setup.exe"
    release = {
        "tag_name": "v0.10.53",
        "assets": [
            {
                "name": asset_name,
                "size": len(installer_bytes),
                "browser_download_url": f"https://example.invalid/{asset_name}",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://example.invalid/SHA256SUMS.txt",
            },
        ],
    }

    plan = self_update.plan_update(
        release,
        "windows",
        fetch_text=lambda _u: f"{sha}  *{asset_name}\n",
    )
    assert plan.version == "0.10.53"
    assert plan.sha256 == sha

    backed_up: list[bool] = []
    launched_cmds: list[list[str]] = []
    exit_requested: list[bool] = []
    installed_exe = tmp_path / "Programs" / "CloakBrowser Manager" / "CloakBrowser Manager.exe"

    class _BytesResp:
        def __init__(self, data: bytes):
            self._buf = data
            self._pos = 0

        def read(self, n: int = -1) -> bytes:
            if self._pos >= len(self._buf):
                return b""
            end = len(self._buf) if n < 0 else min(len(self._buf), self._pos + n)
            chunk = self._buf[self._pos : end]
            self._pos = end
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

    orig_plan_update = self_update.plan_update
    job = UpdateJob()
    env = UpdateEnv(
        data_dir=tmp_path / "data",
        current_version="0.10.41",
        port=8080,
        platform="win32",
        keyword="windows",
        fetch_release=lambda: {
            **release,
            "assets": [{**release["assets"][0], "digest": f"sha256:{sha}"}],
        },
        backup=lambda: backed_up.append(True),
        request_exit=lambda: exit_requested.append(True) or True,
        running_app=installed_exe,
        pid=31337,
        download=lambda p, work, progress=None: self_update.download_verified(
            p, work, progress=progress, opener=lambda _u: _BytesResp(installer_bytes)
        ),
        launch=lambda cmd: launched_cmds.append(cmd),
    )
    assert orig_plan_update is not None
    job.run(env)

    assert backed_up == [True]
    assert exit_requested == [True]
    assert len(launched_cmds) == 1
    assert launched_cmds[0][0] == "cmd.exe" and launched_cmds[0][1] == "/c"
    script_path = Path(launched_cmds[0][2])
    script_text = script_path.read_text(encoding="utf-8")
    # Must NOT use timeout.exe (fails immediately when stdin=DEVNULL)
    assert "timeout " not in script_text.lower()
    assert "ping 127.0.0.1 -n 2 >nul" in script_text
    assert "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS" in script_text
    assert str(installed_exe) in script_text
    pending = json.loads((tmp_path / "data" / "updates" / "pending.json").read_text(encoding="utf-8"))
    assert pending["from"] == "0.10.41" and pending["to"] == "0.10.53"
