"""macOS: closing a profile's last window closes that browser, and keeps its tabs.

On macOS, closing a browser's last window leaves the app running with no
windows. The Manager still showed it as open, its Dock icon stayed, and when
it was quit later Chromium saved an empty session, so every tab was lost.

Three pieces fix that:

* Closing the last window makes Chromium shut that profile down at once —
  it releases every file in the profile folder while the process lives on
  (measured: 108 open files drop to 0 within a second; a minimized window
  keeps them all). The Manager watches for that and ends the browser the
  normal way. An extension cannot report it: it is stopped with the profile.
  Debug launches are watched the same way; their DevTools connection does
  not keep the profile open.
* Ending a browser whose windows are still open asks that one app to quit,
  as ⌘Q does, before any signal. On SIGTERM the 155 kernel takes Chromium's
  end-of-session shortcut, which never closes the profile: measured, a
  cookie set just before was gone on the next start. Once the last window
  has closed the profile is already saved, and SIGTERM is used: a quit
  request then left the kernel's license seat taken for about 4 minutes.
* A small profile-local MV3 extension keeps a snapshot of the open tabs and,
  on the next start, reopens it if Chromium restored no web page itself. It
  never overwrites the snapshot with "no windows" (closing the last window or
  quitting), has no content scripts, no web-accessible resources and no
  network access, so web pages cannot detect it.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

SESSION_KEEPER_DIRNAME = "manager-session-keeper"


WORKER = r"""
const SNAPSHOT_KEY = "managerSessionSnapshot";
// Give Chromium's own session restore time to open its windows first.
const RESTORE_DELAY_MS = 2500;

let cachedConfig = null;
const loadRuntimeConfig = async () => {
  try {
    const resp = await fetch(chrome.runtime.getURL("runtime_config.json"), { cache: "no-store" });
    if (resp && resp.ok) {
      const cfg = await resp.json();
      if (cfg && typeof cfg.managerOrigin === "string") {
        cachedConfig = cfg;
        return cfg;
      }
    }
  } catch (_) {}
  return cachedConfig || { managerOrigin: "" };
};

const isRestorable = (url, managerOrigin) =>
  typeof url === "string" &&
  /^https?:\/\//i.test(url) &&
  (!managerOrigin || !url.startsWith(managerOrigin));

const normalWindows = () => chrome.windows.getAll({ populate: true, windowTypes: ["normal"] });

const saveSnapshot = async () => {
  const { managerOrigin } = await loadRuntimeConfig();
  const windows = await normalWindows();
  // No windows means the last one is closing or the browser is quitting:
  // keep the previous snapshot so those tabs can come back.
  if (windows.length === 0) return;
  const saved = windows
    .map((win) => ({
      tabs: (win.tabs || [])
        .map((tab) => ({ url: tab.url || tab.pendingUrl, pinned: Boolean(tab.pinned), active: Boolean(tab.active) }))
        .filter((tab) => isRestorable(tab.url, managerOrigin)),
    }))
    .filter((win) => win.tabs.length > 0);
  if (saved.length === 0) return;
  await chrome.storage.local.set({ [SNAPSHOT_KEY]: { windows: saved, savedAt: Date.now() } });
};

let snapshotTimer = null;
const scheduleSnapshot = () => {
  clearTimeout(snapshotTimer);
  snapshotTimer = setTimeout(() => { void saveSnapshot(); }, 400);
};

let restoreStarted = false;
const restoreIfNeeded = async () => {
  // The Manager rewrites this extension on every launch, so Chromium may
  // report an "update" (onInstalled) instead of onStartup, or both: run once
  // per worker (both events can arrive together) and once per browser session.
  if (restoreStarted) return;
  restoreStarted = true;
  const session = chrome.storage.session;
  if (session) {
    if ((await session.get("restoreChecked")).restoreChecked) return;
    await session.set({ restoreChecked: true });
  }
  await new Promise((resolve) => setTimeout(resolve, RESTORE_DELAY_MS));
  const { managerOrigin } = await loadRuntimeConfig();
  const stored = (await chrome.storage.local.get(SNAPSHOT_KEY))[SNAPSHOT_KEY];
  if (!stored || !Array.isArray(stored.windows) || stored.windows.length === 0) return;
  const windows = await normalWindows();
  const open = windows.flatMap((win) => win.tabs || []).map((tab) => tab.url || tab.pendingUrl);
  if (open.some((url) => isRestorable(url, managerOrigin))) return;  // Chromium restored the session itself.
  for (const [index, saved] of stored.windows.entries()) {
    if (index === 0 && windows.length > 0) {
      let first = true;
      for (const tab of saved.tabs) {
        await chrome.tabs.create({ windowId: windows[0].id, url: tab.url, pinned: tab.pinned, active: first });
        first = false;
      }
    } else {
      const created = await chrome.windows.create({ url: saved.tabs.map((tab) => tab.url), focused: false });
      for (const [i, tab] of saved.tabs.entries()) {
        if (tab.pinned && created.tabs && created.tabs[i]) await chrome.tabs.update(created.tabs[i].id, { pinned: true });
      }
    }
  }
};

chrome.tabs.onCreated.addListener(scheduleSnapshot);
chrome.tabs.onUpdated.addListener((_id, change) => { if (change.url || change.pinned !== undefined) scheduleSnapshot(); });
chrome.tabs.onMoved.addListener(scheduleSnapshot);
chrome.tabs.onAttached.addListener(scheduleSnapshot);
chrome.tabs.onDetached.addListener(scheduleSnapshot);
chrome.tabs.onRemoved.addListener((_id, info) => { if (!info.isWindowClosing) scheduleSnapshot(); });
chrome.windows.onCreated.addListener(scheduleSnapshot);
chrome.runtime.onStartup.addListener(() => { void restoreIfNeeded(); });
chrome.runtime.onInstalled.addListener(() => { void restoreIfNeeded(); });
""".strip()


GOOGLE_SEARCH_PROVIDER = {
    "name": "Google",
    "keyword": "google.com",
    "is_default": True,
    "encoding": "UTF-8",
    "search_url": "https://www.google.com/search?q={searchTerms}",
    "suggest_url": "https://www.google.com/complete/search?client=chrome&q={searchTerms}",
    "favicon_url": "https://www.google.com/favicon.ico",
}


def sync_session_keeper_extension(user_data_dir: Path, *, port: int) -> Path:
    """Write the tab-keeping extension into the profile folder."""
    extension_dir = user_data_dir / SESSION_KEEPER_DIRNAME
    extension_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "manifest_version": 3,
        "name": "CloakBrowser Manager",
        "version": "1.1.0",
        "description": "关闭最后一个窗口后，下次打开时恢复之前的标签；默认用 Google 搜索。",
        "permissions": ["tabs", "storage"],
        "background": {"service_worker": "service_worker.js"},
        # This kernel ships without Google and defaults to "No Search".
        # Writing the default into Preferences is undone by Chromium's
        # tamper protection (with a "settings were reset" dialog); an
        # extension override is the supported way.
        "chrome_settings_overrides": {"search_provider": GOOGLE_SEARCH_PROVIDER},
    }
    config = {"managerOrigin": f"http://127.0.0.1:{port}"}
    (extension_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (extension_dir / "runtime_config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    (extension_dir / "service_worker.js").write_text(WORKER, encoding="utf-8")
    return extension_dir


def remove_session_keeper_extension(user_data_dir: Path) -> None:
    shutil.rmtree(user_data_dir / SESSION_KEEPER_DIRNAME, ignore_errors=True)


def window_name_arg(profile_name: str | None) -> str | None:
    """Name the first window after the profile, shown in the Dock and Window menus."""
    name = " ".join(str(profile_name or "").split())[:60]
    return f"--window-name={name}" if name else None


_PROC_PIDLISTFDS = 1
_PROX_FDTYPE_VNODE = 1
_PROC_PIDFDVNODEPATHINFO = 2
_VNODE_FDINFOWITHPATH_SIZE = 1200
_VIP_PATH_OFFSET = 176
_MAXPATHLEN = 1024


class _ProcFdInfo(ctypes.Structure):
    _fields_ = [("proc_fd", ctypes.c_int32), ("proc_fdtype", ctypes.c_uint32)]


_DARWIN_LIBPROC: ctypes.CDLL | None = None
_DARWIN_LIBPROC_UNAVAILABLE = False


def _get_darwin_libproc() -> ctypes.CDLL | None:
    global _DARWIN_LIBPROC, _DARWIN_LIBPROC_UNAVAILABLE
    if _DARWIN_LIBPROC is not None:
        return _DARWIN_LIBPROC
    if _DARWIN_LIBPROC_UNAVAILABLE or sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        lib.proc_pidinfo.restype = ctypes.c_int
        lib.proc_pidfdinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        lib.proc_pidfdinfo.restype = ctypes.c_int
        _DARWIN_LIBPROC = lib
        return lib
    except (OSError, AttributeError):
        _DARWIN_LIBPROC_UNAVAILABLE = True
        return None


def _darwin_profile_files_open(pid: int, profile_dir: str) -> bool | None:
    """Zero-fork macOS kernel inspection of open vnode FDs via ``libproc`` (<0.05 ms)."""
    if pid <= 0:
        return None
    lib = _get_darwin_libproc()
    if lib is None:
        return None
    buf_size = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, None, 0)
    if buf_size <= 0:
        return None
    fd_struct_size = ctypes.sizeof(_ProcFdInfo)
    capacity = (buf_size // fd_struct_size) + 32
    fds = (_ProcFdInfo * capacity)()
    used = lib.proc_pidinfo(pid, _PROC_PIDLISTFDS, 0, fds, ctypes.sizeof(fds))
    if used <= 0:
        return None
    prefix = os.fsencode(profile_dir)
    vnode_buf = ctypes.create_string_buffer(_VNODE_FDINFOWITHPATH_SIZE)
    base_addr = ctypes.addressof(vnode_buf) + _VIP_PATH_OFFSET
    n_fds = min(capacity, used // fd_struct_size)
    for idx in range(n_fds):
        if fds[idx].proc_fdtype != _PROX_FDTYPE_VNODE:
            continue
        ret = lib.proc_pidfdinfo(
            pid,
            fds[idx].proc_fd,
            _PROC_PIDFDVNODEPATHINFO,
            vnode_buf,
            _VNODE_FDINFOWITHPATH_SIZE,
        )
        if ret == _VNODE_FDINFOWITHPATH_SIZE:
            raw_path = ctypes.string_at(base_addr, _MAXPATHLEN).split(b"\x00", 1)[0]
            if raw_path.startswith(prefix):
                return True
    return False


_GW_OWNER = 4
_WM_CLOSE = 0x0010
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_WIN32_ENUM_PROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
)


def _get_win32_user32() -> Any | None:
    if sys.platform != "win32":
        return None
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        user32 = getattr(windll, "user32", None)
        if user32 is None:
            return None
    try:
        user32.EnumWindows.argtypes = [_WIN32_ENUM_PROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
    except (AttributeError, TypeError):
        pass
    return user32


def _get_win32_kernel32() -> Any | None:
    if sys.platform != "win32":
        return None
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        kernel32 = getattr(windll, "kernel32", None)
        if kernel32 is None:
            return None
    try:
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
    except (AttributeError, TypeError):
        pass
    return kernel32


def _win32_process_alive(pid: int, *, kernel32: Any | None = None) -> bool | None:
    if pid <= 0:
        return False
    k32 = _get_win32_kernel32() if kernel32 is None else kernel32
    if k32 is None:
        return None
    try:
        handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    except (AttributeError, OSError):
        return None
    if not handle:
        err = ctypes.get_last_error() if hasattr(ctypes, "get_last_error") else 0
        if not err and hasattr(k32, "GetLastError"):
            err = int(k32.GetLastError())
        return True if err == _ERROR_ACCESS_DENIED else False
    try:
        code = wintypes.DWORD(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return int(code.value) == _STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def _win32_toplevel_windows(
    pid: int,
    *,
    user32: Any | None = None,
    kernel32: Any | None = None,
) -> list[Any] | None:
    """Return visible or minimized unowned top-level HWNDs for ``pid`` on Windows.

    Note: ``IsWindowVisible`` remains ``TRUE`` for minimized taskbar windows on
    Win32 (``WS_VISIBLE`` stays set while ``WS_MINIMIZE`` is active), and we
    additionally check ``IsIconic`` so minimized browser windows are never
    misidentified as closed, while hidden helper windows (IME / message-only)
    are excluded.
    """
    if pid <= 0:
        return None
    u32 = _get_win32_user32() if user32 is None else user32
    if u32 is None:
        return None

    matched: list[Any] = []

    def _on_window(hwnd: Any, _lparam: int) -> bool:
        if not hwnd:
            return True
        win_pid = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
        if int(win_pid.value) != pid:
            return True
        owner = u32.GetWindow(hwnd, _GW_OWNER)
        if owner:
            return True
        is_iconic = bool(u32.IsIconic(hwnd)) if hasattr(u32, "IsIconic") else False
        if bool(u32.IsWindowVisible(hwnd)) or is_iconic:
            matched.append(hwnd)
        return True

    cb = _WIN32_ENUM_PROC(_on_window)
    try:
        ok = bool(u32.EnumWindows(cb, 0))
    except (AttributeError, OSError):
        return None
    if not ok and not matched:
        return None
    if matched:
        return matched
    alive = _win32_process_alive(pid, kernel32=kernel32)
    if alive is False:
        return None
    return []


def profile_files_open(
    pid: int,
    user_data_dir: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> bool | None:
    """Whether the browser still has an open profile/window; None if unknown.

    False while the process runs means every window of the profile is closed.
    On macOS, uses in-process ``libproc`` syscalls by default (0 subprocesses,
    <0.05 ms per check instead of spawning ``lsof`` thousands of times an hour).
    On Windows, inspects visible/minimized top-level Win32 windows of ``pid``
    via ``user32.EnumWindows`` and never spawns ``lsof`` or ``libproc``.
    """
    profile_dir = os.path.realpath(user_data_dir / "Default") + os.sep
    if runner is None and sys.platform == "darwin":
        fast = _darwin_profile_files_open(pid, profile_dir)
        if fast is not None:
            return fast
    if runner is None and sys.platform == "win32":
        hwnds = _win32_toplevel_windows(pid)
        return None if hwnds is None else len(hwnds) > 0
    exec_runner = subprocess.run if runner is None else runner
    run_kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 10}
    if runner is None and os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        result = exec_runner(["lsof", "-p", str(pid), "-Fn"], **run_kwargs)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode not in (0, 1):
        return None
    return any(line.startswith("n" + profile_dir) for line in result.stdout.splitlines())


def _request_windows_app_quit(pid: int) -> bool:
    """Post ``WM_CLOSE`` to top-level windows of ``pid`` so Chromium flushes cookies and exits cleanly."""
    u32 = _get_win32_user32()
    if u32 is None:
        return False
    hwnds = _win32_toplevel_windows(pid, user32=u32)
    if not hwnds:
        return False
    posted = 0
    for hwnd in hwnds:
        try:
            if u32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
                posted += 1
        except OSError:
            continue
    return posted > 0


def request_app_quit(pid: int) -> bool:
    """Ask the browser with this PID to quit gracefully; False if it cannot be asked.

    On macOS, sends ``[NSRunningApplication terminate]`` (as ⌘Q does).
    On Windows, posts ``WM_CLOSE`` to ``pid``'s top-level browser windows so
    Chromium flushes ``Default\\Network\\Cookies``, ``Local Storage``, and
    ``Preferences`` (``exit_type: "Normal"``) instead of being hard-killed by
    Win32 ``TerminateProcess``.
    """
    if sys.platform == "win32":
        return _request_windows_app_quit(pid)
    if sys.platform != "darwin":
        return False
    try:
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    except OSError:
        return False
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    send = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    send_int = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)(("objc_msgSend", objc))
    send_bool = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))

    def sel(name: bytes) -> int:
        return objc.sel_registerName(name)

    pool = send(send(objc.objc_getClass(b"NSAutoreleasePool"), sel(b"alloc")), sel(b"init"))
    try:
        app = send_int(
            objc.objc_getClass(b"NSRunningApplication"),
            sel(b"runningApplicationWithProcessIdentifier:"),
            pid,
        )
        return bool(app) and bool(send_bool(app, sel(b"terminate")))
    finally:
        send(pool, sel(b"drain"))
