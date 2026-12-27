# pyright: basic
"""Windows 조작 원시 연산 — UIA 패턴 의미 액션(Invoke · Value · Toggle …)과 Win32 물리 입력(SendInput).

macOS `collectors/ax_actions.py`와 동일한 계약을 제공하며, 정책 · actionability · 사후 검증은
`desktop/actions.py`가 맡는다. 외부 의존성 없이 순수 `ctypes`만 사용한다.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import functools
import importlib
import math
import os
import struct
import sys
import time
from typing import Any

from cuop.desktop.errors import CuopError

_IS_WIN = sys.platform == "win32"

# --- Win32 / COM 상수 ---
SETTLE = 0.15
# 없음이 증명된 AX 호환 오류(속성 · 액션 미지원, 미구현)만 다음 수단으로. 그 밖(-25204 등)은 이미 반영됐을 수 있다
ABSENT = frozenset({-25205, -25206, -25208})

_ERR_FAILURE = -25200
_ERR_TIMEOUT = -25204
_ERR_ATTR_UNSUPPORTED = -25205
_ERR_ACTION_UNSUPPORTED = -25206

# HRESULT 판별 집합 (unsigned 32-bit)
_HR_ACCESS_DENIED = 0x80070005
_HR_ELEMENT_NOT_AVAILABLE = 0x80040201
_HR_UNSUPPORTED = frozenset({
    0x80040204,  # UIA_E_INVALIDOPERATION / not supported
    0x80040202,  # UIA_E_NOCLICKABLEPOINT / unsupported in some providers
    0x80004001,  # E_NOTIMPL
    0x80004002,  # E_NOINTERFACE
    0x80020003,  # DISP_E_MEMBERNOTFOUND
})
_HR_TIMEOUT = frozenset({
    0x80131505,  # UIA_E_TIMEOUT
    0x80040205,  # UIA timeout variant
    0x800705B4,  # ERROR_TIMEOUT
    0x8001011F,  # RPC_E_TIMEOUT
    0x8001010A,  # RPC_E_SERVERCALL_RETRYLATER
    0x8001010B,  # RPC_E_SERVERCALL_REJECTED
    0x80010002,  # RPC_E_CALL_CANCELED
    0x80010108,  # RPC_E_DISCONNECTED
    0x800706BA,  # RPC_S_SERVER_UNAVAILABLE
    0x800706BE,  # RPC_S_CALL_FAILED
    0x80080005,  # CO_E_SERVER_EXEC_FAILURE
    0x8000000A,  # E_PENDING
})

# UIA Pattern IDs & IIDs (UIAutomationCore.dll TypeLib 검증 완료)
_PAT_INVOKE = 10000
_PAT_VALUE = 10002
_PAT_RANGE_VALUE = 10003
_PAT_SCROLL = 10004
_PAT_EXPAND_COLLAPSE = 10005
_PAT_WINDOW = 10009
_PAT_SELECTION_ITEM = 10010
_PAT_TOGGLE = 10015
_PAT_SCROLL_ITEM = 10017
_PAT_LEGACY = 10018

_IID_INVOKE = "{FB377FBE-8EA6-46D5-9C73-6499642D3059}"
_IID_VALUE = "{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}"
_IID_RANGE_VALUE = "{59213F4F-7346-49E5-B120-80555987A148}"
_IID_SCROLL = "{88F4D42A-E881-459D-A77C-73BBBB7E02DC}"
_IID_EXPAND_COLLAPSE = "{619BE086-1F4E-4EE4-BAFA-210128738730}"
_IID_WINDOW = "{0FAEF453-9208-43EF-BBB2-3B485177864F}"
_IID_SELECTION_ITEM = "{A8EFA66A-0FDA-421A-9194-38021F3578EA}"
_IID_TOGGLE = "{94CF8058-9B8D-4AB9-8BFD-4CD0A33C8C70}"
_IID_SCROLL_ITEM = "{B488300F-D015-4F19-9C29-BB595E3645EF}"
_IID_LEGACY = "{828055AD-355B-4435-86D5-3B51C14A9B1B}"

# ScrollAmount enum
_SCROLL_LARGE_DEC = 0
_SCROLL_NO_AMOUNT = 2
_SCROLL_LARGE_INC = 3
_SCROLL_NO_PERCENT = -1.0

# ExpandCollapseState enum
_EC_COLLAPSED = 0
_EC_EXPANDED = 1
_EC_PARTIAL = 2
_EC_LEAF = 3

# WindowVisualState enum
_WVS_NORMAL = 0
_WVS_MINIMIZED = 2

# SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

SW_SHOW = 5
SW_MINIMIZE = 6
SW_RESTORE = 9
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040
ASFW_ANY = 0xFFFFFFFF
TH32CS_SNAPPROCESS = 0x00000002
ERROR_ACCESS_DENIED = 5
_DWMWA_CLOAKED = 14
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080

# 호스트 프로세스 탐색 시 제외할 Windows 데스크톱 셸(모든 사용자 앱의 공통 조상)
_SHELL_ANCESTORS = frozenset({"explorer.exe", "svchost.exe", "services.exe", "wininit.exe", "csrss.exe", "smss.exe"})

# Modifier bitmask flags
MOD_ALT = 0x0001
MOD_CTRL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008

VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12  # Alt
VK_PAUSE = 0x13
VK_CAPITAL = 0x14
VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_PRIOR = 0x21  # PageUp
VK_NEXT = 0x22  # PageDown
VK_END = 0x23
VK_HOME = 0x24
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_SNAPSHOT = 0x2C  # PrintScreen
VK_INSERT = 0x2D
VK_DELETE = 0x2E
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_APPS = 0x5D
VK_NUMLOCK = 0x90
VK_SCROLL = 0x91

# 확장 키(SendInput 시 KEYEVENTF_EXTENDEDKEY 필요)
_EXTENDED_VKS = frozenset({
    VK_INSERT, VK_DELETE, VK_HOME, VK_END, VK_PRIOR, VK_NEXT,
    VK_LEFT, VK_UP, VK_RIGHT, VK_DOWN, VK_LWIN, VK_RWIN, VK_APPS,
    VK_SNAPSHOT, VK_NUMLOCK,
})  # fmt: skip

# Windows Virtual-Key 코드 — 단축키용(글자 입력은 KEYEVENTF_UNICODE로 IME를 우회한다)
KEYS: dict[str, int] = {
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    **{str(d): 0x30 + d for d in range(10)},
    "=": 0xBB, "-": 0xBD, "[": 0xDB, "]": 0xDD, "'": 0xDE, ";": 0xBA, "\\": 0xDC,
    ",": 0xBC, "/": 0xBF, ".": 0xBE, "`": 0xC0,
    "return": VK_RETURN, "enter": VK_RETURN,
    "tab": VK_TAB, "space": VK_SPACE,
    "backspace": VK_BACK, "delete": VK_DELETE, "forwarddelete": VK_DELETE,
    "escape": VK_ESCAPE, "esc": VK_ESCAPE,
    "insert": VK_INSERT, "home": VK_HOME, "end": VK_END,
    "pageup": VK_PRIOR, "pagedown": VK_NEXT,
    "left": VK_LEFT, "right": VK_RIGHT, "up": VK_UP, "down": VK_DOWN,
    "win": VK_LWIN, "lwin": VK_LWIN, "rwin": VK_RWIN, "apps": VK_APPS, "menu": VK_APPS,
    "printscreen": VK_SNAPSHOT, "capslock": VK_CAPITAL, "numlock": VK_NUMLOCK,
    "scrolllock": VK_SCROLL, "pause": VK_PAUSE,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
}  # fmt: skip

ALIASES: dict[str, str] = {
    "comma": ",", "period": ".", "slash": "/", "semicolon": ";", "quote": "'",
    "leftbracket": "[", "rightbracket": "]", "backslash": "\\", "minus": "-",
    "equal": "=", "grave": "`", "del": "delete", "bs": "backspace", "ret": "return",
    "ins": "insert", "pgup": "pageup", "pgdn": "pagedown", "prtsc": "printscreen",
}  # fmt: skip

MODS: dict[str, int] = {
    "ctrl": MOD_CTRL, "control": MOD_CTRL,
    "alt": MOD_ALT, "option": MOD_ALT, "opt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN, "windows": MOD_WIN, "super": MOD_WIN,
    "cmd": MOD_WIN, "command": MOD_WIN, "meta": MOD_WIN,
}  # fmt: skip

_MOD_CANON: dict[str, str] = {
    "control": "ctrl",
    "option": "alt",
    "opt": "alt",
    "windows": "win",
    "super": "win",
    "cmd": "win",
    "command": "win",
    "meta": "win",
}

_MOD_FLAG_TO_VK: tuple[tuple[int, int], ...] = (
    (MOD_CTRL, VK_CONTROL),
    (MOD_ALT, VK_MENU),
    (MOD_SHIFT, VK_SHIFT),
    (MOD_WIN, VK_LWIN),
)

# 창 강제 종료 · SAS · 화면 잠금 — --force 없이는 거부
BLOCKED: frozenset[frozenset[str]] = frozenset({
    frozenset({"alt", "f4"}),
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"ctrl", "alt", "del"}),
    frozenset({"ctrl", "alt", "forwarddelete"}),
    frozenset({"win", "l"}),
})
DANGEROUS = BLOCKED

BUTTONS: dict[str, tuple[int, int]] = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


# --- Win32 ctypes 구조체 (x64 정렬 일치: sizeof(INPUT) == 40) ---
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_ulong),
        ("wParamL", ctypes.c_ushort),
        ("wParamH", ctypes.c_ushort),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUT_UNION)]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_ulong),
        ("cntUsage", ctypes.c_ulong),
        ("th32ProcessID", ctypes.c_ulong),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_ulong),
        ("cntThreads", ctypes.c_ulong),
        ("th32ParentProcessID", ctypes.c_ulong),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_ulong),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


# --- Win32 DLL 바인딩 및 Per-Monitor V2 DPI 인식 ---
_user32: Any = None
_kernel32: Any = None
_oleaut32: Any = None
_dwmapi: Any = None

if _IS_WIN:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

    # Per-Monitor V2 DPI awareness (프로세스당 1회)
    try:
        _user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        _user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:  # noqa: BLE001
        try:
            ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
        except Exception:  # noqa: BLE001
            pass

    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int

    _user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int]
    _user32.SendInput.restype = ctypes.c_uint

    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindow.restype = ctypes.c_bool

    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = ctypes.c_bool

    _user32.IsIconic.argtypes = [wt.HWND]
    _user32.IsIconic.restype = ctypes.c_bool

    _user32.IsHungAppWindow.argtypes = [wt.HWND]
    _user32.IsHungAppWindow.restype = ctypes.c_bool

    _user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = ctypes.c_bool

    _user32.BringWindowToTop.argtypes = [wt.HWND]
    _user32.BringWindowToTop.restype = ctypes.c_bool

    _user32.SetWindowPos.argtypes = [
        wt.HWND,
        wt.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    _user32.SetWindowPos.restype = ctypes.c_bool

    _user32.AllowSetForegroundWindow.argtypes = [ctypes.c_ulong]
    _user32.AllowSetForegroundWindow.restype = ctypes.c_bool

    _user32.SetForegroundWindow.argtypes = [wt.HWND]
    _user32.SetForegroundWindow.restype = ctypes.c_bool

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wt.HWND

    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(ctypes.c_ulong)]
    _user32.GetWindowThreadProcessId.restype = ctypes.c_ulong

    _user32.AttachThreadInput.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_bool]
    _user32.AttachThreadInput.restype = ctypes.c_bool

    _user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.GetWindowRect.restype = ctypes.c_bool

    _user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t

    _user32.GetClassNameW.argtypes = [wt.HWND, ctypes.c_wchar_p, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int

    _WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, ctypes.c_ssize_t)
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, ctypes.c_ssize_t]
    _user32.EnumWindows.restype = ctypes.c_bool

    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = ctypes.c_ulong

    _kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_ulong, ctypes.c_ulong]
    _kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p

    _kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = ctypes.c_bool

    _kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = ctypes.c_bool

    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = ctypes.c_bool

    _oleaut32.SysAllocString.argtypes = [ctypes.c_wchar_p]
    _oleaut32.SysAllocString.restype = ctypes.c_void_p

    _oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    _oleaut32.SysFreeString.restype = None

    _dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong]
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


def _uia() -> Any:
    return importlib.import_module("cuop.collectors.win_uia")


# --- 정책 · 호스트 가드 ---
def blocked(names: frozenset[str]) -> bool:
    """위험 단축키에 수식키를 더 붙여도 막는다(상위 집합)."""
    return any(b <= names for b in BLOCKED)


def _process_tree() -> dict[int, tuple[int, str]]:
    """CreateToolhelp32Snapshot으로 {pid: (ppid, exe_name)} 테이블을 읽는다."""
    if not _IS_WIN:
        return {}
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return {}
    out: dict[int, tuple[int, str]] = {}
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                out[int(pe.th32ProcessID)] = (int(pe.th32ParentProcessID), str(pe.szExeFile))
                if not _kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        _kernel32.CloseHandle(snap)
    return out


def _visible_gui_pids() -> set[int]:
    """실제 보이는 최상위 GUI 창을 소유한 PID 집합(클로킹 · 크기 0 · 도구 창 제외)."""
    if not _IS_WIN:
        return set()
    pids: set[int] = set()

    def _cb(hwnd: int, _lp: int) -> bool:
        if not _user32.IsWindowVisible(hwnd):
            return True
        cloaked = ctypes.c_uint32(0)
        if _dwmapi.DwmGetWindowAttribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0:
            if cloaked.value != 0:
                return True
        ex = int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE))
        if ex & _WS_EX_TOOLWINDOW:
            return True
        rc = wt.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return True
        if rc.right <= rc.left or rc.bottom <= rc.top:
            return True
        pid = ctypes.c_ulong(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            pids.add(int(pid.value))
        return True

    cb = _WNDENUMPROC(_cb)
    _user32.EnumWindows(cb, 0)
    return pids


@functools.cache
def host_pid() -> int | None:
    """이 프로세스를 띄운 GUI 앱(터미널 · IDE · 에이전트 호스트) — PPID 체인을 올라가 처음 만나는 GUI 창 소유 앱."""
    tree = _process_tree()
    if not tree:
        return None
    gui_pids = _visible_gui_pids()
    pid = os.getpid()
    seen: set[int] = {pid}
    for _ in range(40):
        info = tree.get(pid)
        if info is None:
            return None
        ppid, _ = info
        if ppid <= 0 or ppid in seen:
            return None
        seen.add(ppid)
        pid = ppid
        parent_info = tree.get(pid)
        exe = parent_info[1].lower() if parent_info else ""
        if exe in _SHELL_ANCESTORS:
            continue
        if pid in gui_pids:
            return pid
    return None


def guard(pid: int) -> None:
    """호스트 앱(이 에이전트를 돌리는 터미널 · IDE 등)은 조작하지 않는다 — 입력이 에이전트 세션으로 들어가지 않게."""
    host = host_pid()
    if (host is not None and pid == host) or pid == os.getpid():
        raise CuopError(
            "POLICY_DENIED",
            "refusing to operate the app that runs this agent (host terminal)",
            details={"kind": "host_app", "pid": pid},
        )


# --- COM / UIA 패턴 헬퍼 ---
def _hwnd_of(el: Any) -> int | None:
    """WinElement · 정수 HWND 등에서 Win32 HWND를 추출한다."""
    if el is None:
        return None
    if isinstance(el, int) and not isinstance(el, bool):
        return el if el > 0 else None
    top = getattr(el, "top_hwnd", None)
    if isinstance(top, int) and top > 0:
        return top
    ptr = getattr(el, "ptr", None)
    raw = int(ptr.value or 0) if isinstance(ptr, ctypes.c_void_p) else int(ptr or 0) if isinstance(ptr, int) else 0
    if raw and _IS_WIN:
        try:
            uia = _uia()
            out = ctypes.c_void_p(0)
            hr = uia.vcall(raw, 36, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(out))
            if hr == 0 and out.value:
                return int(out.value)
        except Exception:  # noqa: BLE001
            pass
    return None


def _is_hung(el: Any) -> bool:
    if not _IS_WIN:
        return False
    hwnd = _hwnd_of(el)
    if not hwnd:
        return False
    try:
        return bool(_user32.IsHungAppWindow(hwnd))
    except Exception:  # noqa: BLE001
        return False


def _raise_uipi(hr: int | None = None, *, started: bool = False) -> None:
    details: dict[str, Any] = {"kind": "uipi_access_denied", "physical_delivery_started": started}
    if hr is not None:
        details["hresult"] = f"0x{hr & 0xFFFFFFFF:08X}"
    raise CuopError(
        "PERM_DENIED",
        "access denied by Windows UIPI (target window may be elevated); nothing was delivered"
        if not started
        else "access denied by Windows UIPI during input delivery",
        details=details,
        delivery="not_delivered" if not started else "delivery_uncertain",
    )


def _hr_to_ax(hr: int, el: Any = None, *, absent: int = _ERR_ACTION_UNSUPPORTED) -> int:
    """COM HRESULT → AXError 호환 코드. UIPI ACCESS_DENIED는 즉시 PERM_DENIED(not_delivered)로 올린다."""
    if hr >= 0:
        return 0
    u = hr & 0xFFFFFFFF
    if u == _HR_ACCESS_DENIED:
        _raise_uipi(hr, started=False)
    if u in _HR_TIMEOUT:
        return _ERR_TIMEOUT
    if u in _HR_UNSUPPORTED:
        return absent
    if _is_hung(el):
        return _ERR_TIMEOUT
    return _ERR_FAILURE


def _acquire_pattern(el: Any, pattern_id: int, iid: str) -> tuple[ctypes.c_void_p | None, int]:
    """IUIAutomationElement::GetCurrentPatternAs(slot 14). 반환: (pattern_ptr | None, hr)."""
    if not _IS_WIN or el is None:
        return None, -1
    ptr = getattr(el, "ptr", None)
    raw = int(ptr.value or 0) if isinstance(ptr, ctypes.c_void_p) else int(ptr or 0) if isinstance(ptr, int) else 0
    if not raw:
        return None, -1
    uia = _uia()
    guid = uia.guid_from_str(iid)
    out = ctypes.c_void_p(0)
    hr = int(
        uia.vcall(raw, 14, ctypes.c_long, ctypes.c_int, ctypes.POINTER(uia.GUID), ctypes.POINTER(ctypes.c_void_p))(
            pattern_id, ctypes.byref(guid), ctypes.byref(out)
        )
    )
    if hr < 0:
        u = hr & 0xFFFFFFFF
        if u == _HR_ACCESS_DENIED:
            _raise_uipi(hr, started=False)
        return None, hr
    if not out.value:
        return None, 0
    return out, 0


def _absent_or_timeout(hr: int, el: Any, absent: int) -> int:
    if hr < 0 and ((hr & 0xFFFFFFFF) in _HR_TIMEOUT or _is_hung(el)):
        return _ERR_TIMEOUT
    return absent


def _call_pattern_void(el: Any, pattern_id: int, iid: str, slot: int) -> int:
    """인자 없는 UIA 패턴 메서드 호출. 미지원이면 -25206, 타임아웃이면 -25204, 성공이면 0."""
    pat, hr = _acquire_pattern(el, pattern_id, iid)
    if pat is None:
        return _absent_or_timeout(hr, el, _ERR_ACTION_UNSUPPORTED)
    uia = _uia()
    try:
        call_hr = int(uia.vcall(pat, slot, ctypes.c_long)())
        return _hr_to_ax(call_hr, el, absent=_ERR_ACTION_UNSUPPORTED)
    finally:
        uia.release(pat)


def _call_expand_collapse_toggle(el: Any) -> int:
    """ExpandCollapsePattern으로 펼침/접힘 토글(LeafNode면 미지원으로 넘김)."""
    pat, hr = _acquire_pattern(el, _PAT_EXPAND_COLLAPSE, _IID_EXPAND_COLLAPSE)
    if pat is None:
        return _absent_or_timeout(hr, el, _ERR_ACTION_UNSUPPORTED)
    uia = _uia()
    try:
        state = ctypes.c_int(_EC_LEAF)
        st_hr = int(uia.vcall(pat, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(state)))
        if st_hr < 0:
            return _hr_to_ax(st_hr, el, absent=_ERR_ACTION_UNSUPPORTED)
        if state.value == _EC_COLLAPSED:
            call_hr = int(uia.vcall(pat, 3, ctypes.c_long)())  # Expand
        elif state.value in (_EC_EXPANDED, _EC_PARTIAL):
            call_hr = int(uia.vcall(pat, 4, ctypes.c_long)())  # Collapse
        else:
            return _ERR_ACTION_UNSUPPORTED
        return _hr_to_ax(call_hr, el, absent=_ERR_ACTION_UNSUPPORTED)
    finally:
        uia.release(pat)


def _call_scroll_page(el: Any, h_amount: int, v_amount: int) -> int:
    pat, hr = _acquire_pattern(el, _PAT_SCROLL, _IID_SCROLL)
    if pat is None:
        return _absent_or_timeout(hr, el, _ERR_ACTION_UNSUPPORTED)
    uia = _uia()
    try:
        call_hr = int(uia.vcall(pat, 3, ctypes.c_long, ctypes.c_int, ctypes.c_int)(h_amount, v_amount))
        return _hr_to_ax(call_hr, el, absent=_ERR_ACTION_UNSUPPORTED)
    finally:
        uia.release(pat)


def _call_set_scroll_percent(el: Any, axis: str, fraction: float) -> int:
    pat, hr = _acquire_pattern(el, _PAT_SCROLL, _IID_SCROLL)
    if pat is None:
        return _absent_or_timeout(hr, el, _ERR_ATTR_UNSUPPORTED)
    uia = _uia()
    pct = max(0.0, min(100.0, float(fraction) * 100.0))
    h_pct = pct if axis == "h" else _SCROLL_NO_PERCENT
    v_pct = pct if axis == "v" else _SCROLL_NO_PERCENT
    try:
        call_hr = int(uia.vcall(pat, 4, ctypes.c_long, ctypes.c_double, ctypes.c_double)(h_pct, v_pct))
        return _hr_to_ax(call_hr, el, absent=_ERR_ATTR_UNSUPPORTED)
    finally:
        uia.release(pat)


def _call_set_range_value(el: Any, val: float) -> int:
    pat, hr = _acquire_pattern(el, _PAT_RANGE_VALUE, _IID_RANGE_VALUE)
    if pat is None:
        return _absent_or_timeout(hr, el, _ERR_ATTR_UNSUPPORTED)
    uia = _uia()
    try:
        ro = ctypes.c_int(0)
        if int(uia.vcall(pat, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(ro))) == 0 and ro.value:
            return _ERR_ATTR_UNSUPPORTED
        call_hr = int(uia.vcall(pat, 3, ctypes.c_long, ctypes.c_double)(float(val)))
        return _hr_to_ax(call_hr, el, absent=_ERR_ATTR_UNSUPPORTED)
    finally:
        uia.release(pat)


def _call_set_value(el: Any, text: str) -> int:
    pat, hr = _acquire_pattern(el, _PAT_VALUE, _IID_VALUE)
    if pat is not None:
        uia = _uia()
        try:
            ro = ctypes.c_int(0)
            if int(uia.vcall(pat, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(ro))) == 0 and ro.value:
                return _ERR_ATTR_UNSUPPORTED
            bstr = _oleaut32.SysAllocString(text)
            if not bstr and text:
                return _ERR_FAILURE
            try:
                call_hr = int(uia.vcall(pat, 3, ctypes.c_long, ctypes.c_void_p)(bstr))
            finally:
                if bstr:
                    _oleaut32.SysFreeString(bstr)
            err = _hr_to_ax(call_hr, el, absent=_ERR_ATTR_UNSUPPORTED)
            if err not in ABSENT:
                return err
        finally:
            uia.release(pat)
    elif _absent_or_timeout(hr, el, _ERR_ATTR_UNSUPPORTED) == _ERR_TIMEOUT:
        return _ERR_TIMEOUT

    # 폴백: LegacyIAccessible.SetValue (slot 5, LPCWSTR)
    leg, lhr = _acquire_pattern(el, _PAT_LEGACY, _IID_LEGACY)
    if leg is None:
        return _absent_or_timeout(lhr, el, _ERR_ATTR_UNSUPPORTED)
    uia = _uia()
    try:
        call_hr = int(uia.vcall(leg, 5, ctypes.c_long, ctypes.c_wchar_p)(text))
        return _hr_to_ax(call_hr, el, absent=_ERR_ATTR_UNSUPPORTED)
    finally:
        uia.release(leg)


def _call_set_focus(el: Any) -> int:
    if not _IS_WIN or el is None:
        return _ERR_ATTR_UNSUPPORTED
    ptr = getattr(el, "ptr", None)
    raw = int(ptr.value or 0) if isinstance(ptr, ctypes.c_void_p) else int(ptr or 0) if isinstance(ptr, int) else 0
    if not raw:
        return _ERR_ATTR_UNSUPPORTED
    uia = _uia()
    hr = int(uia.vcall(raw, 3, ctypes.c_long)())  # IUIAutomationElement::SetFocus
    return _hr_to_ax(hr, el, absent=_ERR_ATTR_UNSUPPORTED)


def _call_set_selected(el: Any, want: bool) -> int:
    slot = 3 if want else 5  # Select / RemoveFromSelection
    err = _call_pattern_void(el, _PAT_SELECTION_ITEM, _IID_SELECTION_ITEM, slot)
    return _ERR_ATTR_UNSUPPORTED if err == _ERR_ACTION_UNSUPPORTED else err


def _call_set_expanded(el: Any, want: bool) -> int:
    pat, hr = _acquire_pattern(el, _PAT_EXPAND_COLLAPSE, _IID_EXPAND_COLLAPSE)
    if pat is None:
        return _absent_or_timeout(hr, el, _ERR_ATTR_UNSUPPORTED)
    uia = _uia()
    try:
        state = ctypes.c_int(_EC_LEAF)
        st_hr = int(uia.vcall(pat, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(state)))
        if st_hr == 0 and state.value == _EC_LEAF:
            return _ERR_ATTR_UNSUPPORTED
        slot = 3 if want else 4  # Expand / Collapse
        call_hr = int(uia.vcall(pat, slot, ctypes.c_long)())
        return _hr_to_ax(call_hr, el, absent=_ERR_ATTR_UNSUPPORTED)
    finally:
        uia.release(pat)


def _call_set_minimized(el: Any, want: bool) -> int:
    hwnd = _hwnd_of(el)
    if hwnd and _IS_WIN:
        if not _user32.IsWindow(hwnd):
            return _ERR_ATTR_UNSUPPORTED
        _user32.ShowWindow(hwnd, SW_MINIMIZE if want else SW_RESTORE)
        return 0
    pat, hr = _acquire_pattern(el, _PAT_WINDOW, _IID_WINDOW)
    if pat is None:
        return _absent_or_timeout(hr, el, _ERR_ATTR_UNSUPPORTED)
    uia = _uia()
    try:
        call_hr = int(uia.vcall(pat, 5, ctypes.c_long, ctypes.c_int)(_WVS_MINIMIZED if want else _WVS_NORMAL))
        return _hr_to_ax(call_hr, el, absent=_ERR_ATTR_UNSUPPORTED)
    finally:
        uia.release(pat)


# --- 의미 액션 (ax_actions.py 동일 시그니처) ---
def perform(el: Any, action: str) -> int:
    """UIA 패턴으로 의미 액션 실행. 0=성공, ABSENT=미지원, -25204=응답없음/타임아웃."""
    if el is None:
        return _ERR_ACTION_UNSUPPORTED
    if action in ("AXPress", "AXOpen", "AXConfirm", "AXPick"):
        for step in (
            lambda: _call_pattern_void(el, _PAT_INVOKE, _IID_INVOKE, 3),
            lambda: _call_pattern_void(el, _PAT_TOGGLE, _IID_TOGGLE, 3),
            lambda: _call_pattern_void(el, _PAT_SELECTION_ITEM, _IID_SELECTION_ITEM, 3),
            lambda: _call_expand_collapse_toggle(el),
            lambda: _call_pattern_void(el, _PAT_LEGACY, _IID_LEGACY, 4),
        ):
            err = step()
            if err not in ABSENT:
                return err
        return _ERR_ACTION_UNSUPPORTED
    if action == "AXScrollToVisible":
        return _call_pattern_void(el, _PAT_SCROLL_ITEM, _IID_SCROLL_ITEM, 3)
    if action == "AXScrollUpByPage":
        return _call_scroll_page(el, _SCROLL_NO_AMOUNT, _SCROLL_LARGE_DEC)
    if action == "AXScrollDownByPage":
        return _call_scroll_page(el, _SCROLL_NO_AMOUNT, _SCROLL_LARGE_INC)
    if action == "AXScrollLeftByPage":
        return _call_scroll_page(el, _SCROLL_LARGE_DEC, _SCROLL_NO_AMOUNT)
    if action == "AXScrollRightByPage":
        return _call_scroll_page(el, _SCROLL_LARGE_INC, _SCROLL_NO_AMOUNT)
    if action == "AXRaise":
        hwnd = _hwnd_of(el)
        if not hwnd or not _IS_WIN or not _user32.IsWindow(hwnd):
            return _ERR_ACTION_UNSUPPORTED
        _user32.BringWindowToTop(hwnd)
        _user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        return 0
    if action == "AXDismiss":
        return _call_pattern_void(el, _PAT_WINDOW, _IID_WINDOW, 3)
    if action == "AXShowMenu":
        return _ERR_ACTION_UNSUPPORTED
    return _ERR_ACTION_UNSUPPORTED


def set_attr(el: Any, name: str, value: Any) -> int:
    """UIA 패턴으로 속성 변경. 0=성공, ABSENT=미지원, -25204=응답없음/타임아웃."""
    if el is None:
        return _ERR_ATTR_UNSUPPORTED
    if name == "AXValue":
        # WinScrollbar 프록시 (axis + el 보유)
        if hasattr(el, "axis") and hasattr(el, "el"):
            return _call_set_scroll_percent(el.el, str(el.axis), float(value))
        if isinstance(value, int | float) and not isinstance(value, bool):
            err = _call_set_range_value(el, float(value))
            if err not in ABSENT:
                return err
            return _call_set_value(el, str(value))
        return _call_set_value(el, str(value))
    if name == "AXSelectedText":
        return _ERR_ATTR_UNSUPPORTED  # actions.py가 빈 칸일 때 AXValue로 폴백하고, 그 외엔 명확히 거부한다
    if name == "AXFocused":
        return _call_set_focus(el) if bool(value) else _ERR_ATTR_UNSUPPORTED
    if name == "AXSelected":
        return _call_set_selected(el, bool(value))
    if name == "AXExpanded":
        return _call_set_expanded(el, bool(value))
    if name == "AXMinimized":
        return _call_set_minimized(el, bool(value))
    if name in ("AXFrontmost", "AXMain"):
        if not bool(value):
            return _ERR_ATTR_UNSUPPORTED
        pid = getattr(el, "pid", None)
        if isinstance(pid, int) and not hasattr(el, "ptr"):
            return 0 if raise_window(None, pid) else _ERR_FAILURE
        hwnd = _hwnd_of(el)
        if hwnd and _IS_WIN and _user32.IsWindow(hwnd):
            _activate_hwnd(hwnd)
            return 0
        return _ERR_ATTR_UNSUPPORTED
    return _ERR_ATTR_UNSUPPORTED


# --- 창 활성화 ---
def _until(done: Any, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if done():
            return True
        time.sleep(0.05)
    return bool(done())


def _activate_hwnd(hwnd: int, *, attach_fallback: bool = False) -> None:
    if not _IS_WIN or not hwnd:
        return
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    _user32.AllowSetForegroundWindow(ASFW_ANY)
    if not attach_fallback:
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
        return
    fg = _user32.GetForegroundWindow()
    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
    target_tid = _user32.GetWindowThreadProcessId(hwnd, None)
    attached_fg = bool(fg_tid and fg_tid != cur_tid and _user32.AttachThreadInput(cur_tid, fg_tid, True))
    attached_target = bool(
        target_tid and target_tid != cur_tid and target_tid != fg_tid
        and _user32.AttachThreadInput(cur_tid, target_tid, True)
    )
    try:
        if not _user32.IsWindowVisible(hwnd):
            _user32.ShowWindow(hwnd, SW_SHOW)
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
    finally:
        if attached_target:
            _user32.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            _user32.AttachThreadInput(cur_tid, fg_tid, False)


def _first_hwnd_for_pid(pid: int) -> int | None:
    uia = _uia()
    for on_screen in (True, False):
        for w in uia.cg_windows(on_screen=on_screen):
            if int(w.get("kCGWindowOwnerPID", 0)) == pid:
                wid = int(w.get("kCGWindowNumber", 0))
                if wid:
                    return wid
    return None


def raise_window(win: Any, pid: int) -> bool:
    """창을 맨 앞으로: 최소화 복원 + AllowSetForegroundWindow + SetForegroundWindow(AttachThreadInput 폴백)."""
    guard(pid)
    uia = _uia()
    hwnd = _hwnd_of(win) if win is not None else _first_hwnd_for_pid(pid)
    if hwnd is None:
        return bool(uia.is_frontmost(pid))
    if _IS_WIN and not _user32.IsWindow(hwnd):
        return False

    def is_front() -> bool:
        if not uia.is_frontmost(pid):
            return False
        if win is not None and _IS_WIN:
            return int(_user32.GetForegroundWindow() or 0) == hwnd
        return True

    _activate_hwnd(hwnd, attach_fallback=False)
    if _until(is_front, 0.35):
        return True
    _activate_hwnd(hwnd, attach_fallback=True)
    return _until(is_front, 1.5)


# --- 좌표 · 히트 테스트 ---
def _virtual_screen() -> tuple[int, int, int, int]:
    """가상 데스크톱 (left, top, width, height) — 음수 보조 모니터 좌표 포함."""
    if not _IS_WIN:
        return (0, 0, 1920, 1080)
    vx = int(_user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(_user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = int(_user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = int(_user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    return (vx, vy, max(1, vw), max(1, vh))


def normalize_point(
    x: float, y: float, virtual_screen: tuple[int, int, int, int] | None = None
) -> tuple[int, int]:
    """물리 픽셀 (x, y) → SendInput MOUSEEVENTF_ABSOLUTE|MOUSEEVENTF_VIRTUALDESK [0..65535].

    픽셀 중심 오프셋(+0.5)을 적용해 음수 다중 모니터 좌표를 포함한 모든 정수 픽셀이 역변환 시 정확히 복원된다.
    """
    vx, vy, vw, vh = virtual_screen if virtual_screen is not None else _virtual_screen()
    nx = 0 if vw <= 1 else math.floor(((math.floor(x) - vx) + 0.5) * 65536 / vw)
    ny = 0 if vh <= 1 else math.floor(((math.floor(y) - vy) + 0.5) * 65536 / vh)
    return (max(0, min(65535, nx)), max(0, min(65535, ny)))


def element_at(x: float, y: float) -> tuple[Any, int | None]:
    """화면 좌표 (x, y)의 UIA 요소와 소유 PID(ElementFromPoint)."""
    if not _IS_WIN:
        return (None, None)
    uia = _uia()
    try:
        u = uia.get_uia()
        pt = wt.POINT(int(round(x)), int(round(y)))
        out = ctypes.c_void_p(0)
        hr = int(uia.vcall(u, 7, ctypes.c_long, wt.POINT, ctypes.POINTER(ctypes.c_void_p))(pt, ctypes.byref(out)))
        if hr != 0 or not out.value:
            return (None, None)
        el = uia.WinElement(out)
        pid = uia.pid_of(el)
        return (el, pid if pid else None)
    except Exception:  # noqa: BLE001
        return (None, None)


def window_info_at(x: float, y: float) -> tuple[int, int] | None:
    """그 점을 품은 맨 앞 창의 (HWND, 소유 PID)(앞→뒤 Z-order 목록)."""
    for w in _uia().cg_windows(on_screen=True):
        b = w.get("kCGWindowBounds") or {}
        if b.get("X", 0) <= x < b.get("X", 0) + b.get("Width", 0) and b.get("Y", 0) <= y < b.get("Y", 0) + b.get(
            "Height", 0
        ):
            return int(w["kCGWindowNumber"]), int(w["kCGWindowOwnerPID"])
    return None


def window_at(x: float, y: float) -> int | None:
    """그 점을 품은 맨 앞 창의 HWND."""
    info = window_info_at(x, y)
    return info[0] if info is not None else None


def owner_at(x: float, y: float) -> int | None:
    """그 점의 주인 앱: UIA hit test, 실패하면 화면 앞→뒤 창 목록에서 첫 창의 소유 PID."""
    _, owner = element_at(x, y)
    if owner is not None:
        return owner
    info = window_info_at(x, y)
    return info[1] if info is not None else None


def check_point(x: float, y: float) -> int | None:
    """그 점의 주인 앱 — 호스트 앱이면 거부(모든 물리 포인터 경로)."""
    owner = owner_at(x, y)
    if owner is not None:
        guard(owner)
    return owner


# --- SendInput 조립 및 전송 ---
def _mouse_input(dx: int, dy: int, flags: int, mouse_data: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.u.mi = MOUSEINPUT(
        dx=dx,
        dy=dy,
        mouseData=ctypes.c_ulong(mouse_data).value,
        dwFlags=flags,
        time=0,
        dwExtraInfo=0,
    )
    return inp


def _key_input(vk: int, *, down: bool) -> INPUT:
    flags = 0 if down else KEYEVENTF_KEYUP
    if vk in _EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _unicode_input(code_unit: int, *, down: bool) -> INPUT:
    flags = KEYEVENTF_UNICODE | (0 if down else KEYEVENTF_KEYUP)
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki = KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _send_inputs(inputs: list[INPUT], *, started: bool = False) -> int:
    """Win32 SendInput 호출 + UIPI ERROR_ACCESS_DENIED / 부분 전달 판별."""
    if not inputs:
        return 0
    if not _IS_WIN:
        raise CuopError("PLATFORM_NOT_SUPPORTED", "SendInput requires Windows")
    arr = (INPUT * len(inputs))(*inputs)
    ctypes.set_last_error(0)
    sent = int(_user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))
    if sent == len(inputs):
        return sent
    err = int(ctypes.get_last_error())
    if sent == 0:
        if err in (0, ERROR_ACCESS_DENIED):
            raise CuopError(
                "PERM_DENIED",
                "SendInput blocked by Windows UIPI or access denied (target window may be elevated)",
                details={
                    "kind": "uipi_access_denied",
                    "win32_error": err,
                    "physical_delivery_started": started,
                },
                delivery="not_delivered" if not started else "delivery_uncertain",
            )
        raise CuopError(
            "ACTION_FAILED",
            f"SendInput failed with Win32 error {err}",
            details={"kind": "send_input_failed", "win32_error": err, "physical_delivery_started": started},
            delivery="not_delivered" if not started else "delivery_uncertain",
        )
    raise CuopError(
        "ACTION_FAILED",
        f"SendInput delivered only {sent} of {len(inputs)} events (Win32 error {err})",
        details={
            "kind": "partial_send_input",
            "sent": sent,
            "expected": len(inputs),
            "win32_error": err,
            "physical_delivery_started": True,
        },
        delivery="delivery_uncertain",
    )


def _modifier_vks(modifiers: list[str] | None) -> list[int]:
    flags = 0
    for m in modifiers or []:
        low = m.lower()
        if low not in MODS:
            raise CuopError("INVALID_ARGS", f"unknown modifier {m!r}", details={"kind": "unknown_modifier"})
        flags |= MODS[low]
    return [vk for bit, vk in _MOD_FLAG_TO_VK if flags & bit]


# --- 물리 마우스 입력 ---
def mouse_click(
    x: float,
    y: float,
    button: str = "left",
    count: int = 1,
    modifiers: list[str] | None = None,
    expect: int | None = None,
    expect_window: int | None = None,
    deadline: float | None = None,
) -> None:
    """물리 마우스 클릭 — 전송 직전까지 마감 · 가림 · 창 일치 여부를 다시 확인한다."""
    if deadline is not None and time.monotonic() >= deadline:
        raise CuopError(
            "ACTION_FAILED",
            "the run's time is up; nothing was clicked",
            details={"kind": "deadline", "physical_delivery_started": False},
        )
    if button not in BUTTONS:
        raise CuopError("INVALID_ARGS", f"unknown mouse button {button!r}")
    owner = check_point(x, y)
    if expect is not None and owner != expect:
        raise CuopError(
            "ACTION_FAILED",
            "the window under the point changed; nothing was clicked",
            details={"kind": "focus_verification", "physical_delivery_started": False},
        )
    cg = window_info_at(x, y)
    if cg is not None:
        guard(cg[1])
        if expect is not None and cg[1] != expect:
            raise CuopError(
                "ACTION_FAILED",
                "the window under the point changed; nothing was clicked",
                details={"kind": "focus_verification", "physical_delivery_started": False},
            )
    if expect_window is not None and (cg is None or cg[0] != expect_window):
        raise CuopError(
            "ACTION_FAILED",
            "the window under the point changed; nothing was clicked",
            details={"kind": "focus_verification", "physical_delivery_started": False},
        )
    mod_vks = _modifier_vks(modifiers)
    down_f, up_f = BUTTONS[button]
    nx, ny = normalize_point(x, y)
    abs_flags = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK

    inputs: list[INPUT] = [_mouse_input(nx, ny, MOUSEEVENTF_MOVE | abs_flags)]
    inputs.extend(_key_input(vk, down=True) for vk in mod_vks)
    for _ in range(count):
        inputs.append(_mouse_input(nx, ny, down_f | abs_flags))
        inputs.append(_mouse_input(nx, ny, up_f | abs_flags))
    inputs.extend(_key_input(vk, down=False) for vk in reversed(mod_vks))

    if deadline is not None and time.monotonic() >= deadline:
        raise CuopError(
            "ACTION_FAILED",
            "the run's time is up; nothing was clicked",
            details={"kind": "deadline", "physical_delivery_started": False},
        )
    _send_inputs(inputs)
    time.sleep(SETTLE)


def mouse_move(x: float, y: float) -> None:
    check_point(x, y)
    nx, ny = normalize_point(x, y)
    _send_inputs([_mouse_input(nx, ny, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK)])


def mouse_wheel(x: float, y: float, dx: int, dy: int, modifiers: list[str] | None = None) -> None:
    check_point(x, y)
    mod_vks = _modifier_vks(modifiers)
    nx, ny = normalize_point(x, y)
    abs_flags = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK

    inputs: list[INPUT] = [_mouse_input(nx, ny, MOUSEEVENTF_MOVE | abs_flags)]
    inputs.extend(_key_input(vk, down=True) for vk in mod_vks)
    if dy:
        inputs.append(_mouse_input(nx, ny, MOUSEEVENTF_WHEEL, int(dy) * WHEEL_DELTA))
    if dx:
        # Windows HWHEEL: 양수=오른쪽, 음수=왼쪽 (cuop/macOS dx는 양수=왼쪽 → 부호 반전)
        inputs.append(_mouse_input(nx, ny, MOUSEEVENTF_HWHEEL, -int(dx) * WHEEL_DELTA))
    inputs.extend(_key_input(vk, down=False) for vk in reversed(mod_vks))

    _send_inputs(inputs)
    time.sleep(SETTLE)


def drag(a: tuple[float, float], b: tuple[float, float], duration_ms: int, drop_delay_ms: int) -> None:
    """누르고 → 보간 이동 → 놓기. 경로 위 점을 미리 확인하고, 실패해도 마지막 도달점에서 반드시 놓는다."""
    steps = max(4, duration_ms // 16)
    path = [(a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps) for i in range(steps + 1)]
    for p in path[:: max(1, steps // 8)] + [b]:
        check_point(*p)

    abs_flags = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    ax0, ay0 = normalize_point(*a)
    _send_inputs([
        _mouse_input(ax0, ay0, MOUSEEVENTF_MOVE | abs_flags),
        _mouse_input(ax0, ay0, MOUSEEVENTF_LEFTDOWN | abs_flags),
    ])
    last_n = (ax0, ay0)
    try:
        for p in path[1:]:
            nx, ny = normalize_point(*p)
            _send_inputs([_mouse_input(nx, ny, MOUSEEVENTF_MOVE | abs_flags)], started=True)
            last_n = (nx, ny)
            if duration_ms > 0:
                time.sleep(duration_ms / 1000 / steps)
        if drop_delay_ms > 0:
            time.sleep(drop_delay_ms / 1000)
    finally:
        try:
            _send_inputs([_mouse_input(last_n[0], last_n[1], MOUSEEVENTF_LEFTUP | abs_flags)], started=True)
        except Exception:  # noqa: BLE001 — 해제 시도 실패가 원래 예외를 가리지 않게
            pass
    time.sleep(SETTLE)


# --- 물리 키보드 입력 ---
def parse_combo(combo: str) -> tuple[int, int, frozenset[str]]:
    """`ctrl+shift+s` → (VK 코드, 수식키 비트마스크, 정규화 이름 집합). 대문자 한 글자는 shift를 더한다."""
    stripped = combo.strip()
    if not stripped:
        raise CuopError("INVALID_ARGS", f"empty key combo {combo!r}", details={"kind": "unknown_key"})
    parts = [p for p in stripped.split("+") if p] or [stripped]
    *mods, key = parts
    if len(key) == 1 and key.isupper():
        mods, key = [*mods, "shift"], key.lower()
    key_norm = ALIASES.get(key.lower(), key.lower())
    if key_norm not in KEYS:
        raise CuopError("INVALID_ARGS", f"unknown key {key_norm!r} in {combo!r}", details={"kind": "unknown_key"})
    flags = 0
    names: set[str] = {key_norm}
    for m in mods:
        ml = m.lower()
        if ml not in MODS:
            raise CuopError("INVALID_ARGS", f"unknown modifier {m!r}", details={"kind": "unknown_modifier"})
        flags |= MODS[ml]
        names.add(_MOD_CANON.get(ml, ml))
    if key_norm == "esc":
        names.add("escape")
    elif key_norm == "forwarddelete":
        names.add("delete")
    return KEYS[key_norm], flags, frozenset(names)


def key_combo(combo: str, pid: int | None) -> None:
    """단축키 전송(SendInput). 호스트 가드 · 허용 목록 · 대상 앱 전면 확인 후 전송한다."""
    vk, flags, _ = parse_combo(combo)
    uia = _uia()
    target = pid if pid is not None else uia.frontmost_pid()
    if target is None:
        raise CuopError("APP_NOT_FOUND", "no frontmost application to receive the key")
    guard(target)
    uia.allowed(target)
    if pid is not None and not uia.is_frontmost(target):
        raise CuopError(
            "ACTION_FAILED",
            "target application is not frontmost; Windows SendInput cannot deliver keys in the background",
            details={"kind": "focus_verification", "physical_delivery_started": False, "pid": target},
        )
    mod_vks = [mvk for bit, mvk in _MOD_FLAG_TO_VK if flags & bit]
    inputs: list[INPUT] = [_key_input(mvk, down=True) for mvk in mod_vks]
    inputs.append(_key_input(vk, down=True))
    inputs.append(_key_input(vk, down=False))
    inputs.extend(_key_input(mvk, down=False) for mvk in reversed(mod_vks))
    _send_inputs(inputs)
    time.sleep(SETTLE)


def _unicode_chunks(text: str, interval_ms: int) -> list[str]:
    """유니코드 문자열을 코드 포인트 경계로 자른다. 줄바꿈(\\r\\n, \\n, \\r)은 단독 '\\n' 조각으로 분리한다."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if interval_ms:
        return list(normalized)
    chunks: list[str] = []
    for i, part in enumerate(normalized.split("\n")):
        if i > 0:
            chunks.append("\n")
        for j in range(0, len(part), 20):
            chunks.append(part[j : j + 20])
    return chunks


def _chunk_inputs(chunk: str) -> list[INPUT]:
    """조각 하나를 KEYEVENTF_UNICODE(또는 개행 시 VK_RETURN) INPUT 배열로 변환한다.

    한글은 IME 조합을 우회하여 그대로 전달되며, BMP 밖 문자(이모지 등)는 UTF-16 대리쌍
    [high_down, low_down, high_up, low_up]으로 안전하게 묶어 보낸다.
    """
    if chunk in ("\n", "\r"):
        return [_key_input(VK_RETURN, down=True), _key_input(VK_RETURN, down=False)]
    inputs: list[INPUT] = []
    for ch in chunk:
        raw = ch.encode("utf-16-le")
        units = struct.unpack(f"<{len(raw) // 2}H", raw)
        if len(units) == 1:
            inputs.append(_unicode_input(units[0], down=True))
            inputs.append(_unicode_input(units[0], down=False))
        else:
            # UTF-16 surrogate pair: high down, low down, high up, low up
            inputs.append(_unicode_input(units[0], down=True))
            inputs.append(_unicode_input(units[1], down=True))
            inputs.append(_unicode_input(units[0], down=False))
            inputs.append(_unicode_input(units[1], down=False))
    return inputs


def type_unicode(
    text: str,
    pid: int,
    interval_ms: int = 0,
    still_focused: Any = None,
    deadline: float | None = None,
) -> tuple[int, int]:
    """한글 IME 안전 KEYEVENTF_UNICODE 입력 → (보낸 조각 수, 전체 조각 수)."""
    guard(pid)
    if os.environ.get("CUOP_ALLOW_APPS"):
        _uia().allowed(pid)
    chunks = _unicode_chunks(text, interval_ms)
    sent = 0
    for chunk in chunks:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if still_focused is not None and not still_focused():
            break
        _send_inputs(_chunk_inputs(chunk), started=sent > 0)
        sent += 1
        if interval_ms and sent < len(chunks):
            sleep_s = interval_ms / 1000
            if deadline is not None:
                sleep_s = min(sleep_s, max(0.0, deadline - time.monotonic()))
            if sleep_s > 0:
                time.sleep(sleep_s)
    if sent > 0:
        time.sleep(SETTLE)
    return sent, len(chunks)


# --- 열린 overlay · 스크롤바 · 숫자 헬퍼 ---
def _has_open_popup_menu(pid: int) -> bool:
    """해당 프로세스의 표시 중인 Win32 팝업 메뉴(#32768) 존재 여부."""
    if not _IS_WIN:
        return False
    found = False
    uia = _uia()

    def _cb(hwnd: int, _lp: int) -> bool:
        nonlocal found
        if not _user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(64)
        n = _user32.GetClassNameW(hwnd, buf, 64)
        if n > 0 and buf.value[:n] == "#32768":
            if uia.effective_pid(hwnd) == pid:
                found = True
                return False
        return True

    cb = _WNDENUMPROC(_cb)
    _user32.EnumWindows(cb, 0)
    return found


def open_surfaces_checked(pid: int, window: Any) -> tuple[list[str], bool]:
    """액션 뒤 열린 surface(menu · sheet · popover · alert)와 읽기 완전성 여부를 돌려준다."""
    uia = _uia()
    complete = True

    def _read(el: Any, name: str) -> Any:
        nonlocal complete
        val, err = uia.attr_checked(el, name)
        if err not in (0, -25205, -25212):
            complete = False
            return None
        return val

    out: list[str] = []
    if _has_open_popup_menu(pid):
        out.append("menu")

    app = uia.AXUIElementCreateApplication(pid)
    owners, cg_ok = uia._cg_owners_checked()  # pyright: ignore[reportPrivateUsage]
    if not cg_ok:
        complete = False

    def _owned_by_pid(el: Any) -> bool:
        nonlocal complete
        if not uia.is_ax_element(el):
            complete = False
            return False
        o_err, owner = uia._owner_pid_checked(el)  # pyright: ignore[reportPrivateUsage]
        if o_err not in (0, -25205, -25212) and owner is None:
            complete = False
            return False
        if owner != pid:
            return False
        wid = uia.window_number(el)
        if wid is not None:
            if wid not in owners:
                complete = False
                return False
            return owners[wid] == pid
        return True

    def _owned_seq(el: Any, attr_name: str) -> list[Any]:
        nonlocal complete
        val = _read(el, attr_name)
        if val is None:
            return []
        if not uia.is_valid_children_seq(val):
            complete = False
            return []
        return [c for c in val if _owned_by_pid(c)]

    for c in _owned_seq(app, "AXChildren"):
        if _read(c, "AXRole") == "AXMenu" and "menu" not in out:
            out.append("menu")

    if window is not None and _owned_by_pid(window):
        for c in _owned_seq(window, "AXChildren"):
            role = _read(c, "AXRole")
            if role == "AXMenu" and "menu" not in out:
                out.append("menu")
            if role == "AXSheet" and "sheet" not in out:
                out.append("sheet")
            if role == "AXPopover" and "popover" not in out:
                out.append("popover")

    for w in _owned_seq(app, "AXWindows"):
        if _read(w, "AXSubrole") in ("AXDialog", "AXSystemDialog") and "alert" not in out:
            out.append("alert")

    return out, complete


def open_surfaces(pid: int, window: Any) -> list[str]:
    """액션 뒤 열린 surface(menu · sheet · popover · alert)."""
    return open_surfaces_checked(pid, window)[0]


_ORIG_OPEN_SURFACES = open_surfaces


def scrollbars(el: Any) -> tuple[Any, Any]:
    """ScrollPattern 가능 여부를 확인해 (수직 WinScrollbar | None, 수평 WinScrollbar | None) 반환."""
    pat, _ = _acquire_pattern(el, _PAT_SCROLL, _IID_SCROLL)
    if pat is None:
        return (None, None)
    uia = _uia()
    try:
        v_ok = ctypes.c_int(0)
        h_ok = ctypes.c_int(0)
        uia.vcall(pat, 10, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(v_ok))
        uia.vcall(pat, 9, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(h_ok))
        return (
            uia.WinScrollbar(el, "v") if v_ok.value else None,
            uia.WinScrollbar(el, "h") if h_ok.value else None,
        )
    finally:
        uia.release(pat)


def number(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None
