"""The computer's own screen size, for profiles whose screen follows it.

Detection sites compare ``screen.width``/``height`` with CSS media queries
(``device-width``/``device-height``). The kernel only spoofs the former, so a
screen that differs from the real display is reported as an inconsistent
fingerprint. Profiles that follow the real display avoid the mismatch.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import logging
import platform
import sys
from typing import Any

logger = logging.getLogger(__name__)

COREGRAPHICS_PATH = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
MIN_WIDTH = 320
MIN_HEIGHT = 240


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


class _WinPoint(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _WinMonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _WinRect),
        ("rcWork", _WinRect),
        ("dwFlags", wintypes.DWORD),
    ]


_MONITOR_DEFAULTTOPRIMARY = 1
_SPI_GETWORKAREA = 0x0030
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_MDT_EFFECTIVE_DPI = 0
_LOGPIXELSX = 88


def _get_win32_display_libs() -> tuple[Any, Any | None, Any | None]:
    windll = getattr(ctypes, "windll", None)
    if windll is None or not hasattr(windll, "user32"):
        raise OSError("Win32 user32 is unavailable")
    user32 = windll.user32
    shcore = getattr(windll, "shcore", None)
    gdi32 = getattr(windll, "gdi32", None)
    return user32, shcore, gdi32


def _windows_dpi_scale(user32: Any, shcore: Any | None, gdi32: Any | None, hmon: Any | None) -> float:
    """Scale factor dividing Win32 coordinates into 96-DPI CSS logical pixels.

    * DPI-unaware thread/process (awareness == 0): DWM already virtualizes
      ``GetMonitorInfoW`` / ``GetSystemMetrics`` / ``SPI_GETWORKAREA`` into
      96-DPI CSS logical pixels, so ``scale == 1.0``.
    * System-DPI-aware (awareness == 1): coordinates are in system-DPI physical
      pixels, so ``scale == system_dpi / 96.0``.
    * Per-Monitor-DPI-aware (awareness == 2): coordinates are in the target
      monitor's physical pixels, so ``scale == monitor_dpi / 96.0``.
    """
    awareness: int | None = None
    try:
        if hasattr(user32, "GetThreadDpiAwarenessContext") and hasattr(
            user32, "GetAwarenessFromDpiAwarenessContext"
        ):
            user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
            user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
            ctx = user32.GetThreadDpiAwarenessContext()
            if ctx:
                val = int(user32.GetAwarenessFromDpiAwarenessContext(ctx))
                if val in (0, 1, 2):
                    awareness = val
    except (AttributeError, OSError, TypeError, ValueError):
        awareness = None

    if awareness is None:
        try:
            awareness = 1 if (hasattr(user32, "IsProcessDPIAware") and bool(user32.IsProcessDPIAware())) else 0
        except (AttributeError, OSError):
            awareness = 0

    if awareness <= 0:
        return 1.0

    dpi = 0
    if awareness == 2 and hmon and shcore is not None and hasattr(shcore, "GetDpiForMonitor"):
        try:
            dpi_x = wintypes.UINT(0)
            dpi_y = wintypes.UINT(0)
            shcore.GetDpiForMonitor.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.POINTER(wintypes.UINT),
                ctypes.POINTER(wintypes.UINT),
            ]
            shcore.GetDpiForMonitor.restype = ctypes.c_long
            if shcore.GetDpiForMonitor(hmon, _MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
                dpi = int(dpi_x.value)
        except (AttributeError, OSError, TypeError):
            dpi = 0

    if dpi <= 0 and hasattr(user32, "GetDpiForSystem"):
        try:
            user32.GetDpiForSystem.restype = wintypes.UINT
            dpi = int(user32.GetDpiForSystem())
        except (AttributeError, OSError):
            dpi = 0

    if dpi <= 0 and gdi32 is not None and hasattr(user32, "GetDC") and hasattr(gdi32, "GetDeviceCaps"):
        hdc = None
        try:
            user32.GetDC.argtypes = [ctypes.c_void_p]
            user32.GetDC.restype = ctypes.c_void_p
            hdc = user32.GetDC(None)
            if hdc:
                dpi = int(gdi32.GetDeviceCaps(hdc, _LOGPIXELSX))
        except (AttributeError, OSError):
            dpi = 0
        finally:
            if hdc and hasattr(user32, "ReleaseDC"):
                try:
                    user32.ReleaseDC(None, hdc)
                except OSError:
                    pass

    return (dpi / 96.0) if dpi >= 96 else 1.0


def _windows_primary_display() -> tuple[float, float, float, float, float, float]:
    """Return ``(screen_w, screen_h, work_left, work_top, work_w, work_h)`` in CSS logical pixels."""
    user32, shcore, gdi32 = _get_win32_display_libs()
    hmon: Any | None = None
    mon_rect: _WinRect | None = None
    work_rect: _WinRect | None = None

    if hasattr(user32, "MonitorFromPoint") and hasattr(user32, "GetMonitorInfoW"):
        try:
            user32.MonitorFromPoint.argtypes = [_WinPoint, wintypes.DWORD]
            user32.MonitorFromPoint.restype = ctypes.c_void_p
            user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WinMonitorInfo)]
            user32.GetMonitorInfoW.restype = wintypes.BOOL
            hmon = user32.MonitorFromPoint(_WinPoint(0, 0), _MONITOR_DEFAULTTOPRIMARY)
            if hmon:
                info = _WinMonitorInfo()
                info.cbSize = ctypes.sizeof(_WinMonitorInfo)
                if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                    mon_rect = info.rcMonitor
                    work_rect = info.rcWork
        except (AttributeError, OSError, TypeError):
            mon_rect = None
            work_rect = None

    scale = _windows_dpi_scale(user32, shcore, gdi32, hmon)

    if mon_rect is not None and work_rect is not None:
        raw_w = mon_rect.right - mon_rect.left
        raw_h = mon_rect.bottom - mon_rect.top
        raw_left = work_rect.left - mon_rect.left
        raw_top = work_rect.top - mon_rect.top
        raw_work_w = work_rect.right - work_rect.left
        raw_work_h = work_rect.bottom - work_rect.top
    else:
        raw_w = int(user32.GetSystemMetrics(_SM_CXSCREEN))
        raw_h = int(user32.GetSystemMetrics(_SM_CYSCREEN))
        rect = _WinRect()
        if hasattr(user32, "SystemParametersInfoW") and user32.SystemParametersInfoW(
            _SPI_GETWORKAREA, 0, ctypes.byref(rect), 0
        ):
            raw_left = rect.left
            raw_top = rect.top
            raw_work_w = rect.right - rect.left
            raw_work_h = rect.bottom - rect.top
        else:
            raw_left, raw_top, raw_work_w, raw_work_h = 0, 0, raw_w, raw_h

    return (
        raw_w / scale,
        raw_h / scale,
        raw_left / scale,
        raw_top / scale,
        raw_work_w / scale,
        raw_work_h / scale,
    )


def _macos_primary_screen() -> tuple[float, float]:
    cg = ctypes.CDLL(COREGRAPHICS_PATH)
    cg.CGMainDisplayID.restype = ctypes.c_uint32
    cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
    cg.CGDisplayBounds.restype = _CGRect
    # The main display carries the menu bar; new browser windows open on it.
    # Its bounds are in points, which is what the browser reports as screen size.
    rect = cg.CGDisplayBounds(cg.CGMainDisplayID())
    return rect.size.width, rect.size.height


def primary_screen_size() -> tuple[int, int] | None:
    """Logical CSS size of the screen new browser windows open on, if known."""
    try:
        if sys.platform == "darwin":
            width, height = _macos_primary_screen()
        elif sys.platform == "win32":
            width, height, *_ = _windows_primary_display()
        else:
            return None
    except (OSError, AttributeError, ValueError) as exc:
        logger.warning("Could not read the screen size: %s", exc)
        return None
    size = int(round(width)), int(round(height))
    if size[0] < MIN_WIDTH or size[1] < MIN_HEIGHT:
        return None
    return size


def _macos_primary_visible_frame() -> tuple[float, float, float, float, float]:
    """(screen height, visible x, visible y from the bottom, visible width, visible height).

    NSScreen's visibleFrame is the area left after the menu bar and the Dock.
    The first screen in NSScreen.screens is the one with the menu bar.
    """
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    send = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    send_index = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(
        ("objc_msgSend", objc)
    )
    # Structs this size come back through a hidden pointer on Intel, which
    # objc_msgSend_stret handles; Apple silicon returns them directly.
    rect_symbol = "objc_msgSend_stret" if platform.machine() == "x86_64" else "objc_msgSend"
    send_rect = ctypes.CFUNCTYPE(_CGRect, ctypes.c_void_p, ctypes.c_void_p)((rect_symbol, objc))

    def sel(name: bytes) -> int:
        return objc.sel_registerName(name)

    pool = send(send(objc.objc_getClass(b"NSAutoreleasePool"), sel(b"alloc")), sel(b"init"))
    try:
        screens = send(objc.objc_getClass(b"NSScreen"), sel(b"screens"))
        if not screens:
            raise ValueError("no screens")
        screen = send_index(screens, sel(b"objectAtIndex:"), 0)
        frame = send_rect(screen, sel(b"frame"))
        visible = send_rect(screen, sel(b"visibleFrame"))
        return (frame.size.height, visible.origin.x - frame.origin.x, visible.origin.y - frame.origin.y,
                visible.size.width, visible.size.height)
    finally:
        send(pool, sel(b"drain"))


def primary_visible_frame() -> tuple[int, int, int, int] | None:
    """Area of the primary screen left by the menu bar / Dock / Windows taskbar, if known.

    Returned as (left, top, width, height) in CSS logical points/DIPs from the
    top-left corner, the way browsers place windows and report screen.avail*.
    """
    try:
        if sys.platform == "darwin":
            screen_height, x, y_from_bottom, width, height = _macos_primary_visible_frame()
            left = int(round(x))
            top = int(round(screen_height - (y_from_bottom + height)))
        elif sys.platform == "win32":
            _sw, _sh, w_left, w_top, width, height = _windows_primary_display()
            left = int(round(w_left))
            top = int(round(w_top))
        else:
            return None
    except (OSError, AttributeError, ValueError) as exc:
        logger.warning("Could not read the screen's visible area: %s", exc)
        return None
    frame = left, top, int(round(width)), int(round(height))
    if frame[2] < MIN_WIDTH or frame[3] < MIN_HEIGHT or top < 0 or left < 0:
        return None
    return frame
