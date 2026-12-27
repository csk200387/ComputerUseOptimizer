# pyright: basic
"""Windows 앱 · 창 · 클립보드 · 화면 캡처 원시 연산 (desktop/system.py가 정책 · 결과 모양을 맡는다)."""

from __future__ import annotations

import atexit
import ctypes
import importlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any

from cuop.desktop.errors import CuopError

# 끄면 데스크톱 세션이나 OS 핵심 기능이 깨지는 프로세스 — close-app 거부
PROTECTED = frozenset(
    {
        "explorer.exe",
        "dwm.exe",
        "csrss.exe",
        "winlogon.exe",
        "lsass.exe",
        "services.exe",
        "smss.exe",
        "wininit.exe",
        "svchost.exe",
        "sihost.exe",
        "ctfmon.exe",
        "taskmgr.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "searchhost.exe",
        "system",
        "system idle process",
        "registry",
        "memory compression",
        "ntoskrnl.exe",
        "fontdrvhost.exe",
        "lsaiso.exe",
    }
)
CLOSE_NAMES = frozenset({"close", "clear", "dismiss", "닫기", "지우기", "삭제", "알림 지우기", "clear notification"})

# 표준 Windows 앱의 일반 이름 · 현지화 별칭 → 실행 파일
_APP_ALIASES: dict[str, str] = {
    "calculator": "calc.exe",
    "계산기": "calc.exe",
    "메모장": "notepad.exe",
    "그림판": "mspaint.exe",
    "paint": "mspaint.exe",
    "명령 프롬프트": "cmd.exe",
    "파일 탐색기": "explorer.exe",
    "탐색기": "explorer.exe",
    "작업 관리자": "taskmgr.exe",
}
# 런처 스텁 → 실제 UWP 프로세스 번들 ID
_UWP_STUB_BIDS: dict[str, tuple[str, ...]] = {
    "calc.exe": ("calculatorapp.exe",),
}

_NC_TITLES = frozenset({"notification center", "action center", "알림 센터"})
_TOAST_TITLES = frozenset({"new notification", "새 알림"})

# Win32 상수
_SW_SHOWNORMAL = 1
_SW_MAXIMIZE = 3
_SW_SHOWNOACTIVATE = 4
_SW_RESTORE = 9
_STARTF_USESHOWWINDOW = 0x00000001
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200

_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5

_WM_CLOSE = 0x0010
_GWL_STYLE = -16
_WS_MAXIMIZEBOX = 0x00010000
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SPI_GETWORKAREA = 0x0030
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1

_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14

_CF_BITMAP = 2
_CF_DIB = 8
_CF_UNICODETEXT = 13
_CF_HDROP = 15
_GHND = 0x0042  # GMEM_MOVEABLE | GMEM_ZEROINIT

_SRCCOPY = 0x00CC0020
_CAPTUREBLT = 0x40000000
_PW_RENDERFULLCONTENT = 2

_PIXEL_FORMAT_32BPP_ARGB = 0x0026200A
_INTERPOLATION_HIGH_QUALITY_BICUBIC = 7
_PIXEL_OFFSET_HIGH_QUALITY = 2
_SMOOTHING_HIGH_QUALITY = 2

_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_VK_LWIN = 0x5B
_VK_N = 0x4E

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_MAX_PNG_BYTES = 64 << 20


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _GdiplusStartupInput(ctypes.Structure):
    _fields_ = [
        ("GdiplusVersion", wintypes.UINT),
        ("DebugEventCallback", ctypes.c_void_p),
        ("SuppressBackgroundThread", wintypes.BOOL),
        ("SuppressExternalCodecs", wintypes.BOOL),
    ]


class _DROPFILES(ctypes.Structure):
    _fields_ = [
        ("pFiles", wintypes.DWORD),
        ("pt", wintypes.POINT),
        ("fNC", wintypes.BOOL),
        ("fWide", wintypes.BOOL),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUT_UNION),
    ]


_PNG_CLSID = _GUID(0x557CF406, 0x1A04, 0x11D3, (ctypes.c_ubyte * 8)(0x9A, 0x73, 0x00, 0x00, 0xF8, 0x1E, 0xF3, 0x2E))

_IS_WIN32 = sys.platform == "win32"

_user32: Any = None
_gdi32: Any = None
_kernel32: Any = None
_shell32: Any = None
_dwmapi: Any = None
_ole32: Any = None
_gdiplus: Any = None
_get_win_long: Any = None
_ENUM_PROC: Any = None
_RELEASE_FN: Any = None

if _IS_WIN32:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    _gdiplus = ctypes.WinDLL("gdiplus", use_last_error=True)

    # Per-Monitor V2 DPI awareness (프로세스당 1회)
    try:
        _user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        _user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass

    # user32 signatures
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsZoomed.argtypes = [wintypes.HWND]
    _user32.IsZoomed.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
    _user32.SystemParametersInfoW.restype = wintypes.BOOL
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        _get_win_long = _user32.GetWindowLongPtrW
    else:
        _get_win_long = _user32.GetWindowLongW
    _get_win_long.argtypes = [wintypes.HWND, ctypes.c_int]
    _get_win_long.restype = ctypes.c_ssize_t
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL
    _ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_ENUM_PROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.EnumChildWindows.argtypes = [wintypes.HWND, _ENUM_PROC, wintypes.LPARAM]
    _user32.EnumChildWindows.restype = wintypes.BOOL
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = wintypes.HANDLE
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    _user32.RegisterClipboardFormatW.restype = wintypes.UINT
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.GetDC.restype = wintypes.HDC
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    _user32.PrintWindow.restype = wintypes.BOOL
    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT

    # gdi32 signatures
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL
    _gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.BitBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    _gdi32.BitBlt.restype = wintypes.BOOL

    # kernel32 signatures
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalFree.restype = wintypes.HGLOBAL
    _kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalSize.restype = ctypes.c_size_t

    # shell32 / dwmapi / ole32 signatures
    _shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    _shell32.DragQueryFileW.restype = wintypes.UINT
    _dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    _ole32.CreateStreamOnHGlobal.argtypes = [wintypes.HGLOBAL, wintypes.BOOL, ctypes.POINTER(ctypes.c_void_p)]
    _ole32.CreateStreamOnHGlobal.restype = ctypes.c_long

    # gdiplus signatures
    _gdiplus.GdiplusStartup.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_GdiplusStartupInput),
        ctypes.c_void_p,
    ]
    _gdiplus.GdiplusStartup.restype = ctypes.c_int
    _gdiplus.GdiplusShutdown.argtypes = [ctypes.c_void_p]
    _gdiplus.GdiplusShutdown.restype = None
    _gdiplus.GdipCreateBitmapFromHBITMAP.argtypes = [
        wintypes.HBITMAP,
        wintypes.HPALETTE,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _gdiplus.GdipCreateBitmapFromHBITMAP.restype = ctypes.c_int
    _gdiplus.GdipCreateBitmapFromGdiDib.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _gdiplus.GdipCreateBitmapFromGdiDib.restype = ctypes.c_int
    _gdiplus.GdipCreateBitmapFromStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _gdiplus.GdipCreateBitmapFromStream.restype = ctypes.c_int
    _gdiplus.GdipCreateHBITMAPFromBitmap.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.HBITMAP),
        wintypes.DWORD,
    ]
    _gdiplus.GdipCreateHBITMAPFromBitmap.restype = ctypes.c_int
    _gdiplus.GdipLoadImageFromFile.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    _gdiplus.GdipLoadImageFromFile.restype = ctypes.c_int
    _gdiplus.GdipSaveImageToFile.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
    ]
    _gdiplus.GdipSaveImageToFile.restype = ctypes.c_int
    _gdiplus.GdipDisposeImage.argtypes = [ctypes.c_void_p]
    _gdiplus.GdipDisposeImage.restype = ctypes.c_int
    _gdiplus.GdipCreateBitmapFromScan0.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _gdiplus.GdipCreateBitmapFromScan0.restype = ctypes.c_int
    _gdiplus.GdipGetImageGraphicsContext.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _gdiplus.GdipGetImageGraphicsContext.restype = ctypes.c_int
    _gdiplus.GdipSetInterpolationMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _gdiplus.GdipSetInterpolationMode.restype = ctypes.c_int
    _gdiplus.GdipSetPixelOffsetMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _gdiplus.GdipSetPixelOffsetMode.restype = ctypes.c_int
    _gdiplus.GdipSetSmoothingMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _gdiplus.GdipSetSmoothingMode.restype = ctypes.c_int
    _gdiplus.GdipDrawImageRectI.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    _gdiplus.GdipDrawImageRectI.restype = ctypes.c_int
    _gdiplus.GdipDeleteGraphics.argtypes = [ctypes.c_void_p]
    _gdiplus.GdipDeleteGraphics.restype = ctypes.c_int

    _RELEASE_FN = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

_gdip_lock = threading.Lock()
_gdip_token: ctypes.c_void_p | None = None
_cf_png_cache: int | None = None


def _require_win32() -> None:
    if not _IS_WIN32:
        raise CuopError("PLATFORM_NOT_SUPPORTED", "win_system requires Windows")


def _uia() -> Any:
    return importlib.import_module("cuop.collectors.win_uia")


def _actions() -> Any:
    return importlib.import_module("cuop.collectors.win_actions")


def _ensure_gdiplus() -> None:
    global _gdip_token
    _require_win32()
    if _gdip_token is not None:
        return
    with _gdip_lock:
        if _gdip_token is not None:
            return
        token = ctypes.c_void_p(0)
        si = _GdiplusStartupInput(1, None, False, False)
        status = _gdiplus.GdiplusStartup(ctypes.byref(token), ctypes.byref(si), None)
        if status != 0:
            raise CuopError("INTERNAL", f"GdiplusStartup failed (status={status})")
        _gdip_token = token
        atexit.register(_shutdown_gdiplus)


def _shutdown_gdiplus() -> None:
    global _gdip_token
    if _gdip_token is not None and _gdiplus is not None:
        tok = _gdip_token
        _gdip_token = None
        try:
            _gdiplus.GdiplusShutdown(tok)
        except Exception:  # noqa: BLE001
            pass


def _com_release(ptr: ctypes.c_void_p | int | None) -> None:
    val = ptr.value if isinstance(ptr, ctypes.c_void_p) else ptr
    if not val:
        return
    vtable = ctypes.cast(val, ctypes.POINTER(ctypes.c_void_p))[0]
    release_addr = ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))[2]
    _RELEASE_FN(release_addr)(val)


def _cf_png() -> int:
    global _cf_png_cache
    if _cf_png_cache is None:
        _cf_png_cache = int(_user32.RegisterClipboardFormatW("PNG"))
    return _cf_png_cache


def _window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    n = _user32.GetClassNameW(hwnd, buf, 256)
    return buf.value[:n] if n > 0 else ""


def _window_title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    n = _user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value[:n] if n > 0 else ""


def _window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _is_cloaked(hwnd: int) -> bool:
    cloaked = wintypes.DWORD(0)
    hr = _dwmapi.DwmGetWindowAttribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return hr == 0 and cloaked.value != 0


def _hwnd_of(win: Any) -> int | None:
    if isinstance(win, int) and not isinstance(win, bool):
        return win if win > 0 else None
    for attr_name in ("top_hwnd", "hwnd", "id"):
        v = getattr(win, attr_name, None)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    try:
        wnum = _uia().window_number(win)
        if isinstance(wnum, int) and wnum > 0:
            return wnum
    except Exception:  # noqa: BLE001
        pass
    return None


# --- 앱 탐색 · 실행 · 종료 ---
def _app_paths_registry(names: list[str]) -> str | None:
    if not _IS_WIN32:
        return None
    import winreg

    sub = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for name in names:
            try:
                with winreg.OpenKey(root, f"{sub}\\{name}") as key:
                    raw, _ = winreg.QueryValueEx(key, "")
            except OSError:
                continue
            if not isinstance(raw, str) or not raw.strip():
                continue
            cleaned = os.path.expandvars(raw.strip().strip('"'))
            if Path(cleaned).is_file():
                return str(Path(cleaned).resolve())
    return None


def _common_app_dirs() -> list[Path]:
    dirs: list[Path] = []
    for env_key, suffix in (
        ("SystemRoot", "System32"),
        ("SystemRoot", ""),
        ("ProgramFiles", ""),
        ("ProgramFiles(x86)", ""),
        ("LOCALAPPDATA", "Programs"),
        ("LOCALAPPDATA", r"Microsoft\WindowsApps"),
    ):
        base = os.environ.get(env_key)
        if not base:
            continue
        p = Path(base) / suffix if suffix else Path(base)
        if p.is_dir() and p not in dirs:
            dirs.append(p)
    return dirs


def app_path(query: str) -> str:
    """실행 파일 경로 · 이름 · App Paths 레지스트리 · 공통 폴더 → 실행 파일 절대 경로."""
    q = query.strip().strip('"')
    if not q:
        raise CuopError("APP_NOT_FOUND", f"no application named {query!r}")

    # 1) 직접 경로
    p = Path(q)
    if p.is_file():
        return str(p.resolve())
    if not q.lower().endswith(".exe"):
        p_exe = Path(f"{q}.exe")
        if p_exe.is_file():
            return str(p_exe.resolve())

    # 별칭(예: calculator / 계산기 → calc.exe) 포함 후보 목록
    alias = _APP_ALIASES.get(q.lower())
    candidates = [q] if alias is None else [q, alias]

    # 2) PATH 탐색 (shutil.which)
    for cand in candidates:
        names = [cand] if cand.lower().endswith(".exe") else [cand, f"{cand}.exe"]
        for name in names:
            found = shutil.which(name)
            if found and Path(found).is_file():
                return str(Path(found).resolve())

    # 3) HKCU / HKLM App Paths 레지스트리
    reg_names: list[str] = []
    for cand in candidates:
        base = Path(cand).name
        if base.lower().endswith(".exe"):
            reg_names.append(base)
        else:
            reg_names.extend([f"{base}.exe", base])
    if reg_hit := _app_paths_registry(reg_names):
        return reg_hit

    # 4) 공통 설치 디렉터리
    for cand in candidates:
        stem = Path(cand).stem
        exe_name = cand if cand.lower().endswith(".exe") else f"{cand}.exe"
        for d in _common_app_dirs():
            direct = d / exe_name
            if direct.is_file():
                return str(direct.resolve())
            nested = d / stem / exe_name
            if nested.is_file():
                return str(nested.resolve())

    raise CuopError("APP_NOT_FOUND", f"no application named {query!r}")


def bundle_id(path: str) -> str | None:
    name = Path(path).name.lower() if path else ""
    return name or None


def instances(bid: str | None, path: str) -> list[Any]:
    bid_l = (bid or "").lower()
    is_stub = bid_l in _UWP_STUB_BIDS
    target_bids = set(_UWP_STUB_BIDS[bid_l]) if is_stub else ({bid_l} if bid_l else set())
    norm_path = "" if is_stub else (os.path.normcase(os.path.abspath(path)) if path else "")
    out: list[Any] = []
    for a in _uia().running_apps():
        if getattr(a, "policy", 0) != 0:
            continue
        a_bid = (getattr(a, "bundle_id", None) or "").lower()
        a_exe = (getattr(a, "executable", None) or "").lower()
        a_path = getattr(a, "path", None)
        if target_bids and (a_bid in target_bids or a_exe in target_bids):
            out.append(a)
        elif a_path and norm_path and os.path.normcase(os.path.abspath(a_path)) == norm_path:
            out.append(a)
    return out


def open_app(
    path: str,
    *,
    activate: bool,
    new: bool,
    args: list[str],
    env: dict[str, str],
    cwd: str | None,
    timeout: float = 30,
) -> None:
    """Windows 앱을 띄운다. 기본은 앞으로 가져오지 않음(SW_SHOWNOACTIVATE)."""
    _require_win32()
    if timeout <= 0:
        raise CuopError(
            "TIMEOUT",
            "launch did not start within --timeout",
            delivery="unknown",
            details={"kind": "launch_timeout"},
        )
    # 이미 떠 있는 인스턴스에 --activate만으로 붙는 경우(desktop/system.py attach+activate)는 기존 창을 올린다
    if activate and not new and not args and not env and cwd is None:
        try:
            existing = instances(bundle_id(path), path)
        except Exception:  # noqa: BLE001
            existing = []
        if existing:
            pid = existing[0].pid
            try:
                wins = _uia().app_windows(pid)
                if wins:
                    _actions().raise_window(wins[0].el, pid)
                    return
            except Exception:  # noqa: BLE001
                pass

    si = subprocess.STARTUPINFO()
    si.dwFlags |= _STARTF_USESHOWWINDOW
    si.wShowWindow = _SW_SHOWNORMAL if activate else _SW_SHOWNOACTIVATE
    child_env = {**os.environ, **env} if env else None
    creationflags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(
            [path, *args],
            cwd=cwd,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            startupinfo=si,
            creationflags=creationflags,
            close_fds=True,
        )
    except (OSError, ValueError) as e:
        raise CuopError("ACTION_FAILED", f"failed to launch {path!r}: {e}", delivery="unknown") from None


def protected(app: Any) -> bool:
    if getattr(app, "pid", None) in (0, 4):
        return True
    keys: set[str] = set()
    for val in (
        getattr(app, "name", None),
        getattr(app, "executable", None),
        getattr(app, "bundle_id", None),
        Path(app.path).name if getattr(app, "path", None) else None,
    ):
        if isinstance(val, str) and val.strip():
            low = val.strip().lower()
            keys.add(low)
            if not low.endswith(".exe"):
                keys.add(f"{low}.exe")
    return bool(keys & PROTECTED)


def alive(pid: int) -> bool:
    _require_win32()
    if pid <= 0:
        return False
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD(0)
        ok = _kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok and code.value == _STILL_ACTIVE)
    finally:
        _kernel32.CloseHandle(handle)


def _windows_for_pid(pid: int) -> list[int]:
    """해당 PID(및 ApplicationFrameHost에 호스팅된 UWP 자식 PID)의 최상위 HWND 목록."""
    hits: list[int] = []
    hidden_hits: list[int] = []

    def _has_child_pid(parent: int) -> bool:
        found = False

        def _child_cb(ch: int, _lp: int) -> bool:
            nonlocal found
            if _window_pid(ch) == pid:
                found = True
                return False
            return True

        _user32.EnumChildWindows(parent, _ENUM_PROC(_child_cb), 0)
        return found

    def _top_cb(hwnd: int, _lp: int) -> bool:
        if _window_pid(hwnd) == pid or (
            _window_class(hwnd) == "ApplicationFrameWindow" and _has_child_pid(hwnd)
        ):
            if _user32.IsWindowVisible(hwnd):
                hits.append(hwnd)
            else:
                hidden_hits.append(hwnd)
        return True

    _user32.EnumWindows(_ENUM_PROC(_top_cb), 0)
    return hits or hidden_hits


def terminate(pid: int, force: bool) -> bool:
    _require_win32()
    _actions().guard(pid)
    if not alive(pid):
        return False
    if force:
        handle = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
        if not handle:
            return False
        try:
            return bool(_kernel32.TerminateProcess(handle, 1))
        finally:
            _kernel32.CloseHandle(handle)
    sent = False
    for hwnd in _windows_for_pid(pid):
        if _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
            sent = True
    return sent


# --- 창 ---
def window_geometry(win: Any) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
    _require_win32()
    hwnd = _hwnd_of(win)
    if not hwnd or not _user32.IsWindow(hwnd):
        return None, None
    rect = wintypes.RECT()
    # 최대화된 창은 Win10/11의 화면 밖 크기 조절 테두리(-8px)를 빼야 visible_frame()과 일치한다
    if _user32.IsZoomed(hwnd):
        hr = _dwmapi.DwmGetWindowAttribute(
            hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return (float(rect.left), float(rect.top)), (float(rect.right - rect.left), float(rect.bottom - rect.top))
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None, None
    return (float(rect.left), float(rect.top)), (float(rect.right - rect.left), float(rect.bottom - rect.top))


def set_geometry(
    win: Any,
    *,
    pos: tuple[float, float] | None = None,
    size: tuple[float, float] | None = None,
) -> int:
    _require_win32()
    hwnd = _hwnd_of(win)
    if not hwnd or not _user32.IsWindow(hwnd):
        return -25205
    if pos is None and size is None:
        return 0
    flags = _SWP_NOZORDER | _SWP_NOACTIVATE
    if pos is None:
        flags |= _SWP_NOMOVE
        x = y = 0
    else:
        x, y = round(pos[0]), round(pos[1])
    if size is None:
        flags |= _SWP_NOSIZE
        w = h = 0
    else:
        w, h = round(size[0]), round(size[1])
    ok = _user32.SetWindowPos(hwnd, 0, x, y, w, h, flags)
    return 0 if ok else -25205


def visible_frame() -> tuple[float, float, float, float]:
    """주 모니터의 작업 영역(작업 표시줄 제외, 물리 픽셀)."""
    _require_win32()
    rect = wintypes.RECT()
    if _user32.SystemParametersInfoW(_SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        return float(rect.left), float(rect.top), float(rect.right - rect.left), float(rect.bottom - rect.top)
    return 0.0, 0.0, float(_user32.GetSystemMetrics(_SM_CXSCREEN)), float(_user32.GetSystemMetrics(_SM_CYSCREEN))


def window_button(win: Any, subrole: str) -> Any:
    _require_win32()
    hwnd = _hwnd_of(win)
    if subrole == "AXZoomButton" and hwnd and _user32.IsWindow(hwnd):
        style = _get_win_long(hwnd, _GWL_STYLE)
        if style & _WS_MAXIMIZEBOX:
            return ("win_zoom", hwnd)
    return None


def press_button(el: Any) -> int:
    _require_win32()
    if isinstance(el, tuple) and len(el) == 2 and el[0] == "win_zoom":
        hwnd = int(el[1])
        if not _user32.IsWindow(hwnd):
            return -25205
        cmd = _SW_RESTORE if _user32.IsZoomed(hwnd) else _SW_MAXIMIZE
        _user32.ShowWindow(hwnd, cmd)
        return 0
    return int(_actions().perform(el, "AXPress"))


# --- 클립보드 ---
@contextmanager
def _open_clipboard(timeout: float = 0.2) -> Iterator[bool]:
    _require_win32()
    deadline = time.monotonic() + timeout
    opened = False
    while True:
        if _user32.OpenClipboard(None):
            opened = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.01)
    try:
        yield opened
    finally:
        if opened:
            _user32.CloseClipboard()


def _set_clipboard_bytes(fmt: int, data: bytes) -> bool:
    hmem = _kernel32.GlobalAlloc(_GHND, max(len(data), 1))
    if not hmem:
        return False
    ptr = _kernel32.GlobalLock(hmem)
    if not ptr:
        _kernel32.GlobalFree(hmem)
        return False
    try:
        if data:
            ctypes.memmove(ptr, data, len(data))
    finally:
        _kernel32.GlobalUnlock(hmem)
    if not _user32.SetClipboardData(fmt, hmem):
        _kernel32.GlobalFree(hmem)
        return False
    return True


def _read_clipboard_text_locked() -> str | None:
    if not _user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
        return None
    h = _user32.GetClipboardData(_CF_UNICODETEXT)
    if not h:
        return None
    ptr = _kernel32.GlobalLock(h)
    if not ptr:
        return None
    try:
        return ctypes.wstring_at(ptr)
    finally:
        _kernel32.GlobalUnlock(h)


def _read_clipboard_files_locked() -> list[str]:
    if not _user32.IsClipboardFormatAvailable(_CF_HDROP):
        return []
    hdrop = _user32.GetClipboardData(_CF_HDROP)
    if not hdrop:
        return []
    count = int(_shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0))
    paths: list[str] = []
    for i in range(count):
        n = int(_shell32.DragQueryFileW(hdrop, i, None, 0))
        if n <= 0:
            continue
        buf = ctypes.create_unicode_buffer(n + 1)
        _shell32.DragQueryFileW(hdrop, i, buf, n + 1)
        paths.append(buf.value)
    return paths


def _save_gp_image_png(gp_img: ctypes.c_void_p, dest: str) -> bool:
    status = _gdiplus.GdipSaveImageToFile(gp_img, dest, ctypes.byref(_PNG_CLSID), None)
    return status == 0 and png_size(dest) != (0, 0)


def _read_clipboard_image_locked(out: str | None) -> dict[str, Any] | None:
    cf_png = _cf_png()
    raw_png: bytes | None = None
    dib_bytes: bytes | None = None
    hbmp: int = 0

    if _user32.IsClipboardFormatAvailable(cf_png):
        h = _user32.GetClipboardData(cf_png)
        if h:
            size = int(_kernel32.GlobalSize(h))
            ptr = _kernel32.GlobalLock(h)
            if ptr and size >= 24:
                try:
                    cand = ctypes.string_at(ptr, size)
                    if cand.startswith(_PNG_MAGIC):
                        raw_png = cand
                finally:
                    _kernel32.GlobalUnlock(h)
            elif ptr:
                _kernel32.GlobalUnlock(h)

    if raw_png is None and _user32.IsClipboardFormatAvailable(_CF_DIB):
        h = _user32.GetClipboardData(_CF_DIB)
        if h:
            size = int(_kernel32.GlobalSize(h))
            ptr = _kernel32.GlobalLock(h)
            if ptr and size >= 40:
                try:
                    dib_bytes = ctypes.string_at(ptr, size)
                finally:
                    _kernel32.GlobalUnlock(h)
            elif ptr:
                _kernel32.GlobalUnlock(h)

    if raw_png is None and dib_bytes is None and _user32.IsClipboardFormatAvailable(_CF_BITMAP):
        hbmp = int(_user32.GetClipboardData(_CF_BITMAP) or 0)

    if raw_png is None and dib_bytes is None and not hbmp:
        return None

    created_tmp = False
    if out:
        path = Path(out)
    else:
        fd, tmp_name = tempfile.mkstemp(prefix="cuop-clip-", suffix=".png")
        os.close(fd)
        path = Path(tmp_name)
        created_tmp = True

    try:
        if raw_png is not None:
            path.write_bytes(raw_png)
            w, h_px = png_size(str(path))
            if (w, h_px) == (0, 0):
                raise OSError("invalid PNG in clipboard")
            return {"type": "image", "path": str(path), "width": w, "height": h_px}

        _ensure_gdiplus()
        gp_bmp = ctypes.c_void_p(0)
        try:
            if dib_bytes is not None:
                bi_size = struct.unpack_from("<I", dib_bytes, 0)[0]
                bi_bit_count = struct.unpack_from("<H", dib_bytes, 14)[0]
                bi_compression = struct.unpack_from("<I", dib_bytes, 16)[0]
                bi_clr_used = struct.unpack_from("<I", dib_bytes, 32)[0]
                if bi_size == 40 and bi_compression == 3:  # BI_BITFIELDS
                    palette_bytes = 12
                elif bi_bit_count <= 8:
                    palette_bytes = (bi_clr_used or (1 << bi_bit_count)) * 4
                else:
                    palette_bytes = bi_clr_used * 4
                bits_offset = bi_size + palette_bytes
                buf = ctypes.create_string_buffer(dib_bytes, len(dib_bytes))
                base_addr = ctypes.addressof(buf)
                status = _gdiplus.GdipCreateBitmapFromGdiDib(
                    ctypes.c_void_p(base_addr),
                    ctypes.c_void_p(base_addr + bits_offset),
                    ctypes.byref(gp_bmp),
                )
                if status != 0:
                    gp_bmp = ctypes.c_void_p(0)

            if not gp_bmp.value and hbmp:
                status = _gdiplus.GdipCreateBitmapFromHBITMAP(hbmp, 0, ctypes.byref(gp_bmp))
                if status != 0:
                    gp_bmp = ctypes.c_void_p(0)

            if not gp_bmp.value or not _save_gp_image_png(gp_bmp, str(path)):
                if created_tmp:
                    path.unlink(missing_ok=True)
                return None
        finally:
            if gp_bmp.value:
                _gdiplus.GdipDisposeImage(gp_bmp)

        w, h_px = png_size(str(path))
        return {"type": "image", "path": str(path), "width": w, "height": h_px}
    except Exception:
        if created_tmp:
            path.unlink(missing_ok=True)
        raise


def _set_clipboard_bitmap_from_png(png: bytes) -> None:
    """PNG 버퍼를 CF_BITMAP으로도 넣어 일반 Windows 앱이 붙여넣을 수 있게 한다(실패해도 무시)."""
    try:
        _ensure_gdiplus()
        hmem = _kernel32.GlobalAlloc(_GHND, len(png))
        if not hmem:
            return
        ptr = _kernel32.GlobalLock(hmem)
        if not ptr:
            _kernel32.GlobalFree(hmem)
            return
        try:
            ctypes.memmove(ptr, png, len(png))
        finally:
            _kernel32.GlobalUnlock(hmem)
        stream = ctypes.c_void_p(0)
        hr = _ole32.CreateStreamOnHGlobal(hmem, True, ctypes.byref(stream))
        if hr != 0 or not stream.value:
            _kernel32.GlobalFree(hmem)
            return
        gp_bmp = ctypes.c_void_p(0)
        try:
            if _gdiplus.GdipCreateBitmapFromStream(stream, ctypes.byref(gp_bmp)) != 0 or not gp_bmp.value:
                return
            hbmp = wintypes.HBITMAP(0)
            if _gdiplus.GdipCreateHBITMAPFromBitmap(gp_bmp, ctypes.byref(hbmp), 0xFFFFFFFF) != 0 or not hbmp.value:
                return
            if not _user32.SetClipboardData(_CF_BITMAP, hbmp):
                _gdi32.DeleteObject(hbmp)
        finally:
            if gp_bmp.value:
                _gdiplus.GdipDisposeImage(gp_bmp)
            _com_release(stream)
    except Exception:  # noqa: BLE001
        pass


def clipboard_read(fmt: str, out: str | None) -> dict[str, Any]:
    order = ["file-urls", "image", "text"] if fmt == "auto" else [fmt]
    with _open_clipboard() as opened:
        if opened:
            for kind in order:
                if kind == "text":
                    s = _read_clipboard_text_locked()
                    if s is not None:
                        return {"type": "text", "text": s}
                elif kind == "file-urls":
                    urls = _read_clipboard_files_locked()
                    if urls:
                        return {"type": "file_urls", "file_urls": urls}
                elif kind == "image":
                    img = _read_clipboard_image_locked(out)
                    if img is not None:
                        return img
    return {"type": {"file-urls": "file_urls"}.get(fmt, fmt), "found": False}


def clipboard_write(
    text: str | None = None,
    image: str | None = None,
    files: list[str] | None = None,
) -> bool:
    png: bytes | None = None
    if image:  # 지우기 전에 한 번 읽어 검사하고 그 버퍼를 쓴다 — 파일이 그사이 바뀌어도 클립보드만 비지 않게
        with Path(image).open("rb") as f:
            png = f.read(_MAX_PNG_BYTES + 1)
        if len(png) > _MAX_PNG_BYTES or not png.startswith(_PNG_MAGIC) or len(png) < 24:
            raise CuopError("INVALID_ARGS", "--image must be a PNG file of at most 64 MiB")
    with _open_clipboard() as opened:
        if not opened or not _user32.EmptyClipboard():
            return False
        if files:
            df = _DROPFILES(pFiles=ctypes.sizeof(_DROPFILES), pt=wintypes.POINT(0, 0), fNC=False, fWide=True)
            joined = "\0".join(str(Path(f).resolve()) for f in files) + "\0\0"
            payload = bytes(df) + joined.encode("utf-16-le")
            return _set_clipboard_bytes(_CF_HDROP, payload)
        if png is not None:
            ok = _set_clipboard_bytes(_cf_png(), png)
            if ok:
                _set_clipboard_bitmap_from_png(png)
            return ok
        if text is not None:
            data = (text + "\0").encode("utf-16-le")
            return _set_clipboard_bytes(_CF_UNICODETEXT, data)
        return True


def clipboard_text() -> str | None:
    with _open_clipboard() as opened:
        if not opened:
            return None
        return _read_clipboard_text_locked()


# --- 화면 캡처 ---
def capture(
    path: str,
    *,
    window_id: int | None = None,
    rect: tuple[int, int, int, int] | None = None,
) -> None:
    """GDI(PrintWindow/BitBlt) + GDI+로 PNG 저장."""
    _ensure_gdiplus()
    hwnd = int(window_id) if window_id is not None else None
    if hwnd is not None:
        if not _user32.IsWindow(hwnd):
            raise CuopError("WINDOW_NOT_FOUND", f"window {hwnd} does not exist")
        wr = wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(wr)):
            raise CuopError("ACTION_FAILED", f"GetWindowRect failed for window {hwnd}")
        x, y, w, h = wr.left, wr.top, wr.right - wr.left, wr.bottom - wr.top
        if w <= 0 or h <= 0:
            raise CuopError("ACTION_FAILED", f"window {hwnd} has empty bounds ({w}x{h})")
    elif rect is not None:
        x, y, w, h = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
        if w <= 0 or h <= 0:
            raise CuopError("INVALID_ARGS", "capture rect must have positive width and height")
    else:
        x, y = 0, 0
        w = int(_user32.GetSystemMetrics(_SM_CXSCREEN))
        h = int(_user32.GetSystemMetrics(_SM_CYSCREEN))
        if w <= 0 or h <= 0:
            raise CuopError("ACTION_FAILED", "primary display has empty dimensions")

    hdc_screen = _user32.GetDC(0)
    if not hdc_screen:
        raise CuopError("ACTION_FAILED", "GetDC(0) failed")
    hdc_mem = 0
    hbmp = 0
    old_obj = 0
    gp_bmp = ctypes.c_void_p(0)
    try:
        hdc_mem = _gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            raise CuopError("ACTION_FAILED", "CreateCompatibleDC failed")
        hbmp = _gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        if not hbmp:
            raise CuopError("ACTION_FAILED", "CreateCompatibleBitmap failed")
        old_obj = _gdi32.SelectObject(hdc_mem, hbmp)

        captured = False
        if hwnd is not None:
            captured = bool(_user32.PrintWindow(hwnd, hdc_mem, _PW_RENDERFULLCONTENT))
            if not captured:
                captured = bool(_user32.PrintWindow(hwnd, hdc_mem, 0))
        if not captured:
            captured = bool(_gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, x, y, _SRCCOPY | _CAPTUREBLT))
        if not captured:
            raise CuopError("ACTION_FAILED", "screen capture failed")

        # GDI+ 비트맵으로 넘기기 전에 반드시 DC에서 선택 해제한다
        if old_obj:
            _gdi32.SelectObject(hdc_mem, old_obj)
            old_obj = 0

        status = _gdiplus.GdipCreateBitmapFromHBITMAP(hbmp, 0, ctypes.byref(gp_bmp))
        if status != 0 or not gp_bmp.value:
            raise CuopError("ACTION_FAILED", f"GdipCreateBitmapFromHBITMAP failed (status={status})")
        save_status = _gdiplus.GdipSaveImageToFile(gp_bmp, str(path), ctypes.byref(_PNG_CLSID), None)
        if save_status != 0 or png_size(path) == (0, 0):
            raise CuopError("ACTION_FAILED", f"GdipSaveImageToFile failed (status={save_status})")
    finally:
        if gp_bmp.value:
            _gdiplus.GdipDisposeImage(gp_bmp)
        if old_obj and hdc_mem:
            _gdi32.SelectObject(hdc_mem, old_obj)
        if hbmp:
            _gdi32.DeleteObject(hbmp)
        if hdc_mem:
            _gdi32.DeleteDC(hdc_mem)
        _user32.ReleaseDC(0, hdc_screen)


def shrink(path: str, width: int, height: int) -> None:
    """GDI+ HighQualityBicubic으로 PNG 크기를 줄이고 원자적으로 교체한다."""
    _ensure_gdiplus()
    if width <= 0 or height <= 0:
        raise CuopError("INVALID_ARGS", "shrink width and height must be positive")
    target = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix=".cuop-shrink-", suffix=".png", dir=str(target.parent))
    os.close(fd)
    src_img = ctypes.c_void_p(0)
    dst_bmp = ctypes.c_void_p(0)
    gfx = ctypes.c_void_p(0)
    try:
        st = _gdiplus.GdipLoadImageFromFile(str(target), ctypes.byref(src_img))
        if st != 0 or not src_img.value:
            raise CuopError("ACTION_FAILED", f"GdipLoadImageFromFile failed (status={st})")
        st = _gdiplus.GdipCreateBitmapFromScan0(
            width, height, 0, _PIXEL_FORMAT_32BPP_ARGB, None, ctypes.byref(dst_bmp)
        )
        if st != 0 or not dst_bmp.value:
            raise CuopError("ACTION_FAILED", f"GdipCreateBitmapFromScan0 failed (status={st})")
        st = _gdiplus.GdipGetImageGraphicsContext(dst_bmp, ctypes.byref(gfx))
        if st != 0 or not gfx.value:
            raise CuopError("ACTION_FAILED", f"GdipGetImageGraphicsContext failed (status={st})")
        _gdiplus.GdipSetInterpolationMode(gfx, _INTERPOLATION_HIGH_QUALITY_BICUBIC)
        _gdiplus.GdipSetPixelOffsetMode(gfx, _PIXEL_OFFSET_HIGH_QUALITY)
        _gdiplus.GdipSetSmoothingMode(gfx, _SMOOTHING_HIGH_QUALITY)
        st = _gdiplus.GdipDrawImageRectI(gfx, src_img, 0, 0, width, height)
        if st != 0:
            raise CuopError("ACTION_FAILED", f"GdipDrawImageRectI failed (status={st})")
        st = _gdiplus.GdipSaveImageToFile(dst_bmp, tmp_name, ctypes.byref(_PNG_CLSID), None)
        if st != 0:
            raise CuopError("ACTION_FAILED", f"GdipSaveImageToFile failed (status={st})")
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    finally:
        # Windows에서는 원본 파일 핸들을 먼저 풀어야 os.replace가 성공한다
        if gfx.value:
            _gdiplus.GdipDeleteGraphics(gfx)
        if dst_bmp.value:
            _gdiplus.GdipDisposeImage(dst_bmp)
        if src_img.value:
            _gdiplus.GdipDisposeImage(src_img)

    try:
        os.replace(tmp_name, str(target))
    except OSError as e:
        Path(tmp_name).unlink(missing_ok=True)
        raise CuopError("ACTION_FAILED", f"atomic replace failed during shrink: {e}") from None

    if png_size(path) != (width, height):
        raise CuopError("ACTION_FAILED", "gdiplus resize failed")


def png_size(path: str) -> tuple[int, int]:
    """PNG 머리(시그니처 + IHDR)의 가로 · 세로. PNG가 아니면 (0, 0)."""
    try:
        with Path(path).open("rb") as f:
            head = f.read(24)
    except OSError:
        return 0, 0
    if not head.startswith(_PNG_MAGIC) or len(head) < 24:
        return 0, 0
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


def wait_until(done: Any, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if done():
            return True
        time.sleep(0.1)
    return bool(done())


# --- 알림 센터 ---
def _notification_windows(titles: frozenset[str]) -> list[int]:
    if not _IS_WIN32:
        return []
    found: list[int] = []

    def _cb(hwnd: int, _lp: int) -> bool:
        if not _user32.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
            return True
        title = _window_title(hwnd).strip().lower()
        if title in titles:
            r = wintypes.RECT()
            if _user32.GetWindowRect(hwnd, ctypes.byref(r)) and r.right > r.left and r.bottom > r.top:
                found.append(hwnd)
        return True

    _user32.EnumWindows(_ENUM_PROC(_cb), 0)
    return found


def center_open() -> bool:
    return bool(_notification_windows(_NC_TITLES))


def toggle_center() -> int:
    """Win+N으로 Windows 알림 센터를 열고 닫는다."""
    _require_win32()
    events = (_INPUT * 4)()
    seq = ((_VK_LWIN, 0), (_VK_N, 0), (_VK_N, _KEYEVENTF_KEYUP), (_VK_LWIN, _KEYEVENTF_KEYUP))
    for i, (vk, flags) in enumerate(seq):
        events[i].type = _INPUT_KEYBOARD
        events[i].u.ki.wVk = vk
        events[i].u.ki.dwFlags = flags
    sent = int(_user32.SendInput(4, events, ctypes.sizeof(_INPUT)))
    return 0 if sent == 4 else -1


def _collect_notif_texts(uia: Any, el: Any) -> tuple[list[str], list[str]]:
    texts: list[str] = []
    actions: list[str] = []
    queue = list(uia.attr(el, "AXChildren") or ())
    seen = 0
    while queue and seen < 200:
        child = queue.pop(0)
        seen += 1
        role = str(uia.attr(child, "AXRole") or "")
        title = str(uia.attr(child, "AXTitle") or "").strip()
        if role in ("Text", "AXStaticText"):
            if title:
                texts.append(title)
        elif role in ("Button", "AXButton"):
            if title and title.lower() not in CLOSE_NAMES:
                actions.append(title)
        else:
            queue.extend(uia.attr(child, "AXChildren") or ())
    return texts, actions


def notifications() -> list[tuple[Any, dict[str, Any]]]:
    """화면에 떠 있는 Windows 알림 배너 및 열려 있는 알림 센터 항목."""
    hwnds = _notification_windows(_TOAST_TITLES | _NC_TITLES)
    if not hwnds:
        return []
    try:
        uia = _uia()
    except Exception:  # noqa: BLE001
        return []

    out: list[tuple[Any, dict[str, Any]]] = []
    for hwnd in hwnds:
        try:
            win = uia.window_by_id(hwnd)
            root = win.el
        except Exception:  # noqa: BLE001
            continue
        queue = [root]
        visited = 0
        while queue and visited < 500:
            el = queue.pop(0)
            visited += 1
            role = str(uia.attr(el, "AXRole") or "")
            aid = str(uia.attr(el, "AXIdentifier") or "").lower()
            if role in ("ListItem", "AXRow") or "toast" in aid or "notificationitem" in aid:
                texts, actions = _collect_notif_texts(uia, el)
                if texts:
                    desc = str(uia.attr(el, "AXDescription") or uia.attr(el, "AXTitle") or "")
                    app_name = desc.split(",", 1)[0].strip() if desc else None
                    row = {
                        "app_name": app_name or texts[0],
                        "title": texts[0] if texts else None,
                        "body": " ".join(texts[1:]) or None,
                        "actions": actions,
                    }
                    out.append((el, row))
                    continue
            queue.extend(uia.attr(el, "AXChildren") or ())
    return out


def perform_custom(el: Any, names: frozenset[str] | str) -> int | None:
    """표시 이름이 맞는 알림 버튼 액션을 실행한다. 없으면 None."""
    want = {names.lower()} if isinstance(names, str) else {n.lower() for n in names}
    try:
        uia = _uia()
        actions = _actions()
    except Exception:  # noqa: BLE001
        return None
    queue = list(uia.attr(el, "AXChildren") or ())
    visited = 0
    while queue and visited < 200:
        child = queue.pop(0)
        visited += 1
        role = str(uia.attr(child, "AXRole") or "")
        if role in ("Button", "AXButton"):
            title = str(uia.attr(child, "AXTitle") or "").strip().lower()
            desc = str(uia.attr(child, "AXDescription") or "").strip().lower()
            if title in want or desc in want or any(w in title for w in want if len(w) >= 2):
                return int(actions.perform(child, "AXPress"))
        else:
            queue.extend(uia.attr(child, "AXChildren") or ())
    return None
