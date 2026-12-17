"""Entry point of the packaged Windows app (CloakBrowser Manager.exe).

Starting the app runs the Manager server in-process, opens the panel in a
Chrome/Edge app window and puts an icon in the notification area. The tray menu
reopens the panel, checks for updates, toggles start-at-login and quits;
quitting stops every running browser first so cookies and session state flush
cleanly. Profile data stays in %LOCALAPPDATA%\\CloakBrowser Manager, shared
with source-checkout installs.
"""

from __future__ import annotations

import io
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import TextIO

os.environ.setdefault("CLOAKBROWSER_MANAGER_RUNTIME", "native")


def _use_bundled_certificates() -> None:
    """The bundled Python has no system CA store; point OpenSSL at certifi's."""
    try:
        import certifi
    except ImportError:
        return
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())


_use_bundled_certificates()

from backend.desktop_app import (  # noqa: E402
    app_version,
    bundle_root,
    check_for_app_update,
    handle_existing_manager,
    log_dir,
    manager_is_running,
    open_panel,
    panel_url,
    port_is_free,
    register_exit_hook,
    request_update_from_panel,
    set_windows_login_item,
    windows_login_item_enabled,
)
from backend.log_rotation import rotate_log, start_rotation  # noqa: E402
from backend.runtime import resolve_runtime, server_port  # noqa: E402

APP_NAME = "CloakBrowser Manager"
READY_TIMEOUT_SECONDS = 60
SHUTDOWN_TIMEOUT_SECONDS = 45
UPDATE_CHECK_DELAY_SECONDS = 15

MB_OK = 0x0
MB_YESNO = 0x4
MB_ICONINFORMATION = 0x40
MB_ICONWARNING = 0x30
MB_SETFOREGROUND = 0x10000
IDYES = 6

logger = logging.getLogger("cloakbrowser.desktop")


class _WindowsLogStream(io.TextIOBase):
    """UTF-8 file-backed stream safe for PyInstaller console=False on Windows.

    Libraries such as uvicorn, click, httpx and mcp inspect ``sys.stdout`` /
    ``sys.stderr`` for ``.isatty()``, ``.encoding`` and ``.fileno()``. In a
    windowed Windows executable ``sys.stdout`` and ``sys.stderr`` start as
    ``None``; wrapping ``manager.log`` guarantees ``isatty()`` always returns
    ``False`` and writes never crash on unencodable bytes or closed handles.
    """

    def __init__(self, target: TextIO) -> None:
        self._target = target

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return getattr(self._target, "encoding", "utf-8") or "utf-8"

    @property
    def errors(self) -> str:  # type: ignore[override]
        return getattr(self._target, "errors", "replace") or "replace"

    @property
    def closed(self) -> bool:
        return bool(getattr(self._target, "closed", False))

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def fileno(self) -> int:
        return self._target.fileno()

    def write(self, s: str) -> int:
        if not s or self.closed:
            return 0
        try:
            written = self._target.write(s)
            return written if isinstance(written, int) else len(s)
        except OSError:
            return 0

    def flush(self) -> None:
        if self.closed:
            return
        try:
            self._target.flush()
        except OSError:
            pass


def _redirect_valid_std_fds(log_fd: int) -> None:
    """Redirect CRT fds 1/2 to manager.log only when valid handles exist.

    A Windows GUI process (PyInstaller ``console=False``) launched from
    Explorer or Start Menu has no standard handles (CRT handle ``-2``). Calling
    ``os.dup2`` unconditionally either raises ``OSError`` or binds an inheritable
    handle where none was attached; checking ``msvcrt.get_osfhandle`` first
    keeps console/CI launches captured while leaving pure GUI launches safe.
    """
    for target_fd in (1, 2):
        try:
            if sys.platform == "win32":
                import msvcrt

                osf_handle = msvcrt.get_osfhandle(target_fd)
                if osf_handle in (-1, -2, 0):
                    continue
            os.dup2(log_fd, target_fd)
        except (ImportError, OSError, ValueError):
            continue


def _message_box(text: str, title: str = APP_NAME, flags: int = MB_OK | MB_ICONINFORMATION) -> int:
    try:
        import ctypes

        return int(ctypes.windll.user32.MessageBoxW(None, text, title, flags | MB_SETFOREGROUND))
    except Exception as exc:
        logger.warning("MessageBoxW unavailable (%s): %s - %s", exc, title, text)
        return 0


def _configure_logging() -> _WindowsLogStream:
    """A windowed app has no console: send all output to a UTF-8 log file."""
    directory = log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / "manager.log"
    rotate_log(log_path)  # a log that grew past the limit while the app was off
    log_file = open(log_path, "a", buffering=1, encoding="utf-8", errors="replace")
    try:
        _redirect_valid_std_fds(log_file.fileno())
    except (OSError, ValueError):
        pass
    stream = _WindowsLogStream(log_file)
    sys.stdout = stream
    sys.stderr = stream
    if sys.__stdout__ is None:
        sys.__stdout__ = stream  # type: ignore[assignment]
    if sys.__stderr__ is None:
        sys.__stderr__ = stream  # type: ignore[assignment]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=stream,
        force=True,
    )
    start_rotation(log_path)
    logger.info("---- %s starting (pid %s) ----", APP_NAME, os.getpid())
    return stream


def _reveal(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(str(path))  # type: ignore[attr-defined]
    except OSError as exc:
        logger.warning("Could not reveal %s: %s", path, exc)


def _tray_image():
    from PIL import Image

    root = bundle_root()
    candidates = [root / "app_icon.png"] if root else []
    candidates.append(Path(__file__).resolve().parents[2] / "build" / "windows" / "app_icon.png")
    for icon in candidates:
        if icon.is_file():
            try:
                with Image.open(icon) as loaded:
                    return loaded.copy()
            except OSError:
                continue
    return Image.new("RGBA", (64, 64), (60, 110, 230, 255))


def main() -> int:
    background = "--background" in sys.argv[1:]
    log_stream = _configure_logging()
    url = panel_url()
    port = server_port()
    version = app_version()

    outcome, message = handle_existing_manager(url, port, version)
    if outcome == "reuse":
        logger.info("Manager already running at %s; opening panel", url)
        if not background:
            open_panel(url)
        return 0
    if outcome in {"busy", "failed"}:
        logger.warning("Another Manager release is running at %s: %s (%s)", url, outcome, message)
        if not background:
            _message_box(message or "", f"{APP_NAME} 无法启动", MB_OK | MB_ICONWARNING)
        return 1
    if outcome == "replaced":
        logger.info("Stopped an older Manager at %s; starting %s", url, version)
    if not port_is_free(port):
        port_msg = f"端口 {port} 已被其他程序占用。请先关闭占用该端口的程序后再打开。"
        logger.error("Cannot bind 127.0.0.1:%s — port already in use", port)
        if not background:
            _message_box(port_msg, f"{APP_NAME} 无法启动", MB_OK | MB_ICONWARNING)
        return 1

    import pystray
    import uvicorn

    from backend.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False)
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, name="manager-server", daemon=True)
    server_thread.start()
    logger.info("Starting Manager at %s (data: %s)", url, resolve_runtime().data_dir)

    main_thread = threading.current_thread()
    shutdown_lock = threading.Lock()
    state = {"shutting_down": False, "shutdown_done": False}

    def open_panel_async(*_args) -> None:
        threading.Thread(target=open_panel, args=(url,), name="open-panel", daemon=True).start()

    def stop_server() -> None:
        """Stop uvicorn cleanly so FastAPI lifespan flushes all browser cookies."""
        with shutdown_lock:
            if state["shutdown_done"]:
                return
            already_requested = state["shutting_down"]
            state["shutting_down"] = True
        if not already_requested:
            logger.info("Stopping Manager (closing all running browsers)...")
            server.should_exit = True
        if threading.current_thread() is not server_thread:
            server_thread.join(timeout=SHUTDOWN_TIMEOUT_SECONDS)
            if server_thread.is_alive():
                logger.warning("Manager did not stop within %ss", SHUTDOWN_TIMEOUT_SECONDS)
        with shutdown_lock:
            state["shutdown_done"] = True
        log_stream.flush()

    def quit_app(icon, *_args) -> None:
        def _shutdown_and_stop_tray() -> None:
            stop_server()
            try:
                icon.stop()
            except Exception:
                logger.debug("Tray icon stop raised during shutdown", exc_info=True)

        # Never block the Win32 tray message pump or uvicorn request handler thread.
        if threading.current_thread() is main_thread or threading.current_thread() is server_thread:
            threading.Thread(target=_shutdown_and_stop_tray, name="manager-quit", daemon=False).start()
        else:
            _shutdown_and_stop_tray()

    def fail(icon, message: str) -> None:
        logger.error("Startup failed: %s", message)
        if not background:
            _message_box(
                f"{message}\n\n日志：{log_dir() / 'manager.log'}",
                f"{APP_NAME} 启动失败",
                MB_OK | MB_ICONWARNING,
            )
        quit_app(icon)

    def wait_until_ready(icon) -> None:
        icon.visible = True
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if state["shutting_down"]:
                return
            if not server_thread.is_alive():
                fail(icon, "管理服务意外退出。")
                return
            if manager_is_running(url):
                logger.info("Manager ready at %s", url)
                if not background:
                    open_panel_async()
                if version:
                    threading.Thread(target=check_updates, args=(False,), name="auto-update-check", daemon=True).start()
                return
            time.sleep(0.2)
        fail(icon, f"管理服务在 {READY_TIMEOUT_SECONDS} 秒内没有就绪。")

    def check_updates(manual: bool) -> None:
        if not manual:
            time.sleep(UPDATE_CHECK_DELAY_SECONDS)
        if state["shutting_down"]:
            return
        try:
            info = check_for_app_update(version)
        except Exception as exc:
            logger.info("Update check failed: %s", exc)
            if manual:
                _message_box(f"连接 GitHub 失败：{exc}", "暂时无法检查更新", MB_OK | MB_ICONWARNING)
            return
        if info.get("newer"):
            answer = _message_box(
                f"发现新版本 {info['latest']}（当前 {version or '未知'}）。\n\n"
                "现在自动更新吗？会先完整备份，下载校验后自动安装并重启，画像、Cookie 等数据不受影响。"
                "请先关闭所有浏览器。",
                "发现新版本",
                MB_YESNO | MB_ICONINFORMATION,
            )
            if answer == IDYES:
                ok, message = request_update_from_panel(url)
                if ok:
                    open_panel_async()
                else:
                    _message_box(message, "暂时不能更新", MB_OK | MB_ICONWARNING)
        elif manual:
            _message_box(f"当前版本 {version or '开发版'} 已是最新。", "检查更新")

    def toggle_login_item(_icon, _item) -> None:
        try:
            set_windows_login_item(not windows_login_item_enabled(), Path(sys.executable))
        except OSError as exc:
            _message_box(str(exc), "无法修改开机启动", MB_OK | MB_ICONWARNING)

    menu = pystray.Menu(
        pystray.MenuItem("打开管理面板", open_panel_async, default=True),
        pystray.MenuItem(f"版本 {version or '开发版'}", None, enabled=False),
        pystray.MenuItem(
            "检查更新…",
            lambda *_: threading.Thread(target=check_updates, args=(True,), name="manual-update-check", daemon=True).start(),
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("打开画像数据目录", lambda *_: _reveal(resolve_runtime().data_dir)),
        pystray.MenuItem("打开日志目录", lambda *_: _reveal(log_dir())),
        pystray.MenuItem(
            "开机自动启动（不弹出面板）",
            toggle_login_item,
            checked=lambda _item: windows_login_item_enabled(),
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出（关闭所有浏览器）", quit_app),
    )
    icon = pystray.Icon("cloakbrowser-manager", _tray_image(), APP_NAME, menu)
    # One-click update quits through the normal path; quit_app joins the server
    # thread on its own worker thread, so it never deadlocks the HTTP handler.
    register_exit_hook(lambda: threading.Thread(target=quit_app, args=(icon,), name="update-exit", daemon=False).start())
    try:
        icon.run(setup=wait_until_ready)
    finally:
        # Also covers external WM_CLOSE (Inno Setup CloseApplications / taskkill).
        stop_server()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
