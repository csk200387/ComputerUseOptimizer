# pyright: basic
"""Windows UIA + Win32 어댑터 — 순수 ctypes 구현 (외부 의존성 없음).

macOS `collectors/ax.py`와 동일한 계약을 제공하여 desktop CLI · MCP · Collector가
Windows에서 동일한 refmap, diff, 안정 ID, 창/앱 관리 흐름으로 동작한다.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import os
import struct
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from cuop.desktop.errors import CuopError
from cuop.desktop.store import allow_list as allow_list
from cuop.desktop.store import allowed_bundle
from cuop.schema import Bounds, Role, State, UIElementNode

# --- 상수 · 역할/상태 어휘 ---
HAS_TOKENS = True
MAX_NODES = 20000
MAX_PHYSICAL = 200

DIALOGS = ("AXDialog", "AXSystemDialog")
WINDOW_BUTTONS = {
    "AXCloseButton": "Close",
    "AXMinimizeButton": "Minimize",
    "AXZoomButton": "Zoom",
    "AXFullScreenButton": "Full Screen",
}
INTERACTIVE = frozenset({
    Role.BUTTON, Role.CELL, Role.CHECKBOX, Role.COLORWELL, Role.COMBOBOX, Role.DOCKITEM, Role.INCREMENTOR,
    Role.LINK, Role.LISTBOX, Role.MENUBUTTON, Role.MENUITEM, Role.OPTION, Role.RADIO, Role.SLIDER, Role.SWITCH,
    Role.TAB, Role.TEXTBOX, Role.TREEITEM, Role.SCROLLAREA, Role.DISCLOSURE, Role.DATEFIELD, Role.TIMEFIELD,
})  # fmt: skip
EXPANDABLE = frozenset({Role.COMBOBOX, Role.DISCLOSURE, Role.TREEITEM, Role.ROW, Role.MENUBUTTON, Role.CELL})
TEXT_ROLES = frozenset({Role.TEXTBOX, Role.COMBOBOX, Role.DATEFIELD, Role.TIMEFIELD})

_REAL_MISSING = frozenset({-25205, -25212})
_ERR_UNSUPPORTED = -25205
_ERR_NO_VALUE = -25212
_ERR_TIMEOUT = -25204
_ERR_FAILURE = -25200

# UIA ControlType ID -> (Role, UIA name, canonical AXRole name)
_CONTROL_TYPES: dict[int, tuple[Role, str, str]] = {
    50000: (Role.BUTTON, "Button", "AXButton"),
    50001: (Role.GROUP, "Calendar", "AXGroup"),
    50002: (Role.CHECKBOX, "CheckBox", "AXCheckBox"),
    50003: (Role.COMBOBOX, "ComboBox", "AXComboBox"),
    50004: (Role.TEXTBOX, "Edit", "AXTextField"),
    50005: (Role.LINK, "Hyperlink", "AXLink"),
    50006: (Role.IMAGE, "Image", "AXImage"),
    50007: (Role.LISTITEM, "ListItem", "AXRow"),
    50008: (Role.LIST, "List", "AXList"),
    50009: (Role.MENU, "Menu", "AXMenu"),
    50010: (Role.MENUBAR, "MenuBar", "AXMenuBar"),
    50011: (Role.MENUITEM, "MenuItem", "AXMenuItem"),
    50012: (Role.PROGRESSBAR, "ProgressBar", "AXProgressIndicator"),
    50013: (Role.RADIO, "RadioButton", "AXRadioButton"),
    50014: (Role.SCROLLBAR, "ScrollBar", "AXScrollBar"),
    50015: (Role.SLIDER, "Slider", "AXSlider"),
    50016: (Role.INCREMENTOR, "Spinner", "AXIncrementor"),
    50017: (Role.STATUS, "StatusBar", "AXStatus"),
    50018: (Role.TABLIST, "Tab", "AXTabGroup"),
    50019: (Role.TAB, "TabItem", "AXTab"),
    50020: (Role.TEXT, "Text", "AXStaticText"),
    50021: (Role.TOOLBAR, "ToolBar", "AXToolbar"),
    50022: (Role.TOOLTIP, "ToolTip", "AXToolTip"),
    50023: (Role.TREE, "Tree", "AXOutline"),
    50024: (Role.TREEITEM, "TreeItem", "AXOutlineRow"),
    50025: (Role.GENERIC, "Custom", "AXGenericElement"),
    50026: (Role.GROUP, "Group", "AXGroup"),
    50027: (Role.HANDLE, "Thumb", "AXHandle"),
    50028: (Role.TABLE, "DataGrid", "AXTable"),
    50029: (Role.ROW, "DataItem", "AXRow"),
    50030: (Role.DOCUMENT, "Document", "AXDocument"),
    50031: (Role.MENUBUTTON, "SplitButton", "AXMenuButton"),
    50032: (Role.WINDOW, "Window", "AXWindow"),
    50033: (Role.GROUP, "Pane", "AXGroup"),
    50034: (Role.GROUP, "Header", "AXGroup"),
    50035: (Role.COLUMN, "HeaderItem", "AXColumn"),
    50036: (Role.TABLE, "Table", "AXTable"),
    50037: (Role.GROUP, "TitleBar", "AXGroup"),
    50038: (Role.SEPARATOR, "Separator", "AXSeparator"),
    50039: (Role.GROUP, "SemanticZoom", "AXGroup"),
    50040: (Role.TOOLBAR, "AppBar", "AXToolbar"),
}

# UIA Property IDs
UIA_RUNTIME_ID = 30000
UIA_BOUNDING_RECT = 30001
UIA_PROCESS_ID = 30002
UIA_CONTROL_TYPE = 30003
UIA_NAME = 30005
UIA_HAS_KEYBOARD_FOCUS = 30008
UIA_IS_KEYBOARD_FOCUSABLE = 30009
UIA_IS_ENABLED = 30010
UIA_AUTOMATION_ID = 30011
UIA_CLASS_NAME = 30012
UIA_HELP_TEXT = 30013
UIA_IS_PASSWORD = 30019
UIA_NATIVE_WINDOW_HANDLE = 30020
UIA_IS_OFFSCREEN = 30022
UIA_IS_REQUIRED_FOR_FORM = 30025
UIA_IS_EXPAND_COLLAPSE_AVAIL = 30028
UIA_IS_INVOKE_AVAIL = 30031
UIA_IS_RANGE_VALUE_AVAIL = 30033
UIA_IS_SELECTION_ITEM_AVAIL = 30036
UIA_IS_SCROLL_AVAIL = 30037
UIA_IS_SCROLL_ITEM_AVAIL = 30038
UIA_IS_TOGGLE_AVAIL = 30041
UIA_IS_VALUE_AVAIL = 30043
UIA_IS_WINDOW_AVAIL = 30044
UIA_VALUE_VALUE = 30045
UIA_VALUE_IS_READONLY = 30046
UIA_RANGE_VALUE = 30047
UIA_RANGE_IS_READONLY = 30048
UIA_SCROLL_H_SCROLLABLE = 30057
UIA_SCROLL_V_SCROLLABLE = 30058
UIA_EXPAND_COLLAPSE_STATE = 30070
UIA_WINDOW_IS_MODAL = 30077
UIA_SELECTION_ITEM_IS_SELECTED = 30079
UIA_TOGGLE_STATE = 30086
UIA_IS_LEGACY_AVAIL = 30090
UIA_LEGACY_DEFAULT_ACTION = 30100
UIA_ARIA_ROLE = 30101
UIA_FULL_DESCRIPTION = 30159

_CACHE_PROPS = (
    UIA_RUNTIME_ID,
    UIA_BOUNDING_RECT,
    UIA_PROCESS_ID,
    UIA_CONTROL_TYPE,
    UIA_NAME,
    UIA_HAS_KEYBOARD_FOCUS,
    UIA_IS_KEYBOARD_FOCUSABLE,
    UIA_IS_ENABLED,
    UIA_AUTOMATION_ID,
    UIA_CLASS_NAME,
    UIA_HELP_TEXT,
    UIA_IS_PASSWORD,
    UIA_NATIVE_WINDOW_HANDLE,
    UIA_IS_OFFSCREEN,
    UIA_IS_REQUIRED_FOR_FORM,
    UIA_IS_EXPAND_COLLAPSE_AVAIL,
    UIA_IS_INVOKE_AVAIL,
    UIA_IS_RANGE_VALUE_AVAIL,
    UIA_IS_SELECTION_ITEM_AVAIL,
    UIA_IS_SCROLL_AVAIL,
    UIA_IS_SCROLL_ITEM_AVAIL,
    UIA_IS_TOGGLE_AVAIL,
    UIA_IS_VALUE_AVAIL,
    UIA_IS_WINDOW_AVAIL,
    UIA_VALUE_VALUE,
    UIA_VALUE_IS_READONLY,
    UIA_RANGE_VALUE,
    UIA_RANGE_IS_READONLY,
    UIA_SCROLL_H_SCROLLABLE,
    UIA_SCROLL_V_SCROLLABLE,
    UIA_EXPAND_COLLAPSE_STATE,
    UIA_WINDOW_IS_MODAL,
    UIA_SELECTION_ITEM_IS_SELECTED,
    UIA_TOGGLE_STATE,
    UIA_IS_LEGACY_AVAIL,
    UIA_LEGACY_DEFAULT_ACTION,
    UIA_ARIA_ROLE,
    UIA_FULL_DESCRIPTION,
)

# Pattern IDs
PAT_INVOKE = 10000
PAT_VALUE = 10002
PAT_RANGE_VALUE = 10003
PAT_SCROLL = 10004
PAT_EXPAND_COLLAPSE = 10005
PAT_WINDOW = 10009
PAT_SELECTION_ITEM = 10010
PAT_TOGGLE = 10015
PAT_SCROLL_ITEM = 10017
PAT_LEGACY = 10018

# TreeScope
TREESCOPE_ELEMENT = 1
TREESCOPE_CHILDREN = 2
TREESCOPE_ELEMENT_AND_CHILDREN = 3
TREESCOPE_SUBTREE = 7

# VARIANT types
VT_EMPTY = 0
VT_NULL = 1
VT_I2 = 2
VT_I4 = 3
VT_R4 = 4
VT_R8 = 5
VT_BSTR = 8
VT_BOOL = 11
VT_I8 = 20
VT_UI4 = 19
VT_ARRAY = 0x2000

# Win32 constants
_COINIT_MULTITHREADED = 0x0
_CLSCTX_INPROC_SERVER = 0x1
_RPC_E_CHANGED_MODE = -2147417850
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_GWL_EXSTYLE = -20
_WS_EX_DLGMODALFRAME = 0x00000001
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_WS_EX_NOACTIVATE = 0x08000000
_GW_OWNER = 4
_GA_ROOT = 2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002
_MONITORINFOF_PRIMARY = 0x00000001
_FILETIME_EPOCH_DIFF = 116444736000000000
_SHELL_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "DV2ControlHost"})
_SHELL_EXES = frozenset({
    "explorer.exe",
    "shellexperiencehost.exe",
    "startmenuexperiencehost.exe",
    "searchhost.exe",
})
_CHROMIUM_EXES = frozenset({
    "chrome.exe",
    "msedge.exe",
    "brave.exe",
    "electron.exe",
    "code.exe",
    "slack.exe",
    "discord.exe",
})


# --- COM / Win32 구조체 ---
class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def guid_from_str(s: str) -> GUID:
    cleaned = s.strip().strip("{}")
    parts = cleaned.split("-")
    d1 = int(parts[0], 16)
    d2 = int(parts[1], 16)
    d3 = int(parts[2], 16)
    tail = bytes.fromhex(parts[3] + parts[4])
    return GUID(d1, d2, d3, (ctypes.c_ubyte * 8)(*tail))


CLSID_CUIAutomation8 = guid_from_str("{E22AD333-B25F-460C-83D0-0581107395C9}")
CLSID_CUIAutomation = guid_from_str("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
IID_IUIAutomation = guid_from_str("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")
IID_IUIAutomation2 = guid_from_str("{34723AFF-0C9D-49D0-9896-7AB52DF8CD8A}")
IID_IUIAutomationInvokePattern = guid_from_str("{FB377FBE-8EA6-46D5-9C73-6499642D3059}")
IID_IUIAutomationValuePattern = guid_from_str("{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}")
IID_IUIAutomationTogglePattern = guid_from_str("{94CF8058-9B8D-4AB9-8BFD-4CD0A33C8C70}")
IID_IUIAutomationExpandCollapsePattern = guid_from_str("{619BE086-1F4E-4EE4-BAFA-210128738730}")
IID_IUIAutomationSelectionItemPattern = guid_from_str("{A8EFA66A-0FDA-421A-9194-38021F3578EA}")
IID_IUIAutomationRangeValuePattern = guid_from_str("{59213F4F-7346-49E5-B120-80555987A148}")
IID_IUIAutomationScrollPattern = guid_from_str("{88F4D42A-E881-459D-A77C-73BBBB7E02DC}")
IID_IUIAutomationScrollItemPattern = guid_from_str("{B488300F-D015-4F19-9C29-BB595E3645EF}")
IID_IUIAutomationWindowPattern = guid_from_str("{0FAEF453-9208-43EF-BBB2-3B485177864F}")
IID_IUIAutomationLegacyIAccessiblePattern = guid_from_str("{828055AD-355B-4435-86D5-3B51C14A9B1B}")


class _VARIANT_UNION(ctypes.Union):
    _fields_ = [
        ("lVal", ctypes.c_long),
        ("bVal", ctypes.c_ubyte),
        ("iVal", ctypes.c_short),
        ("fltVal", ctypes.c_float),
        ("dblVal", ctypes.c_double),
        ("boolVal", ctypes.c_short),
        ("bstrVal", ctypes.c_void_p),
        ("punkVal", ctypes.c_void_p),
        ("parray", ctypes.c_void_p),
        ("llVal", ctypes.c_longlong),
        ("_pad", ctypes.c_byte * (16 if ctypes.sizeof(ctypes.c_void_p) == 8 else 8)),
    ]


class VARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.c_uint16),
        ("wReserved1", ctypes.c_uint16),
        ("wReserved2", ctypes.c_uint16),
        ("wReserved3", ctypes.c_uint16),
        ("val", _VARIANT_UNION),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", ctypes.c_uint32),
    ]


# --- Windows DLL 로드 및 DPI 인식 초기화 ---
_IS_WIN = sys.platform == "win32"
_user32: Any = None
_kernel32: Any = None
_dwmapi: Any = None
_ole32: Any = None
_oleaut32: Any = None

if _IS_WIN:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    _oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)

    # Per-Monitor V2 DPI Awareness — 모든 좌표계(UIA · Win32 · GDI · SendInput)를 물리 픽셀로 통일
    try:
        _user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        _user32.SetProcessDpiAwarenessContext.restype = wt.BOOL
        _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass

    _ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _ole32.CoInitializeEx.restype = ctypes.c_long
    _ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _ole32.CoCreateInstance.restype = ctypes.c_long

    _oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    _oleaut32.SysFreeString.restype = None
    _oleaut32.VariantClear.argtypes = [ctypes.POINTER(VARIANT)]
    _oleaut32.VariantClear.restype = ctypes.c_long
    _oleaut32.SafeArrayDestroy.argtypes = [ctypes.c_void_p]
    _oleaut32.SafeArrayDestroy.restype = ctypes.c_long
    _oleaut32.SafeArrayGetLBound.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_long)]
    _oleaut32.SafeArrayGetLBound.restype = ctypes.c_long
    _oleaut32.SafeArrayGetUBound.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_long)]
    _oleaut32.SafeArrayGetUBound.restype = ctypes.c_long
    _oleaut32.SafeArrayAccessData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _oleaut32.SafeArrayAccessData.restype = ctypes.c_long
    _oleaut32.SafeArrayUnaccessData.argtypes = [ctypes.c_void_p]
    _oleaut32.SafeArrayUnaccessData.restype = ctypes.c_long
    _oleaut32.SafeArrayCreateVector.argtypes = [ctypes.c_uint16, ctypes.c_long, ctypes.c_uint32]
    _oleaut32.SafeArrayCreateVector.restype = ctypes.c_void_p

    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindow.restype = wt.BOOL
    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = wt.BOOL
    _user32.IsIconic.argtypes = [wt.HWND]
    _user32.IsIconic.restype = wt.BOOL
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wt.HWND
    _user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.GetWindowRect.restype = wt.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(ctypes.c_uint32)]
    _user32.GetWindowThreadProcessId.restype = ctypes.c_uint32
    _user32.GetClassNameW.argtypes = [wt.HWND, ctypes.c_wchar_p, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wt.HWND, ctypes.c_wchar_p, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.GetWindow.argtypes = [wt.HWND, ctypes.c_uint]
    _user32.GetWindow.restype = wt.HWND
    _user32.GetAncestor.argtypes = [wt.HWND, ctypes.c_uint]
    _user32.GetAncestor.restype = wt.HWND
    _user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    _user32.FindWindowW.restype = wt.HWND
    _user32.FindWindowExW.argtypes = [wt.HWND, wt.HWND, ctypes.c_wchar_p, ctypes.c_wchar_p]
    _user32.FindWindowExW.restype = wt.HWND
    _user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wt.BOOL
    _user32.GetGuiResources.argtypes = [wt.HANDLE, ctypes.c_uint32]
    _user32.GetGuiResources.restype = ctypes.c_uint32

    _dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    _kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    _kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    _kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wt.BOOL
    _kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wt.BOOL
    _kernel32.OpenProcess.argtypes = [ctypes.c_uint32, wt.BOOL, ctypes.c_uint32]
    _kernel32.OpenProcess.restype = wt.HANDLE
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]
    _kernel32.CloseHandle.restype = wt.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wt.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wt.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE,
        ctypes.c_uint32,
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    _kernel32.ProcessIdToSessionId.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
    _kernel32.ProcessIdToSessionId.restype = wt.BOOL


# --- COM vtable 호출 및 스레드별 UIA 관리 ---
_tls = threading.local()
_timeout_ms = 2000


def _raw_ptr(obj: Any) -> int:
    if isinstance(obj, WinElement):
        return int(obj.ptr.value or 0) if isinstance(obj.ptr, ctypes.c_void_p) else int(obj.ptr or 0)
    if isinstance(obj, ctypes.c_void_p):
        return int(obj.value or 0)
    return int(obj or 0)


def vcall(obj: Any, idx: int, restype: Any, *argtypes: Any) -> Any:
    """COM 인터페이스 포인터의 vtable[idx] 함수를 ctypes WINFUNCTYPE으로 호출 가능한 객체로 반환한다."""
    ptr = _raw_ptr(obj)
    if not ptr:
        raise ValueError("null COM pointer")
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))[idx]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    fn = proto(fn_addr)

    def _invoke(*args: Any) -> Any:
        return fn(ptr, *args)

    return _invoke


def release(ptr: Any) -> None:
    """COM 객체 참조 카운트 감소(IUnknown::Release)."""
    raw = _raw_ptr(ptr)
    if not raw or not _IS_WIN:
        return
    try:
        vcall(raw, 2, ctypes.c_ulong)()
    except Exception:  # noqa: BLE001
        pass


def _addref(ptr: Any) -> None:
    raw = _raw_ptr(ptr)
    if raw and _IS_WIN:
        vcall(raw, 1, ctypes.c_ulong)()


def _ensure_com() -> None:
    if not _IS_WIN:
        raise CuopError("PLATFORM_NOT_SUPPORTED", "Windows UI Automation requires Windows")
    if getattr(_tls, "com_init", False):
        return
    hr = _ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
    if hr in (0, 1, _RPC_E_CHANGED_MODE):
        _tls.com_init = True
    else:
        raise CuopError("INTERNAL", f"CoInitializeEx failed (HRESULT 0x{hr & 0xFFFFFFFF:08X})")


def _apply_uia_timeout(uia_ptr: int, is_v2: bool, ms: int) -> None:
    if not is_v2 or not uia_ptr:
        return
    clamped = max(50, min(30000, int(ms)))
    try:
        vcall(uia_ptr, 61, ctypes.c_long, ctypes.c_ulong)(clamped)  # put_ConnectionTimeout
        vcall(uia_ptr, 63, ctypes.c_long, ctypes.c_ulong)(clamped)  # put_TransactionTimeout
    except Exception:  # noqa: BLE001
        pass


def get_uia() -> ctypes.c_void_p:
    """현재 스레드용 IUIAutomation2(폴백 IUIAutomation) COM 포인터를 반환한다."""
    _ensure_com()
    cached = getattr(_tls, "uia", None)
    if cached:
        if getattr(_tls, "uia_timeout", None) != _timeout_ms:
            _apply_uia_timeout(int(cached.value), bool(getattr(_tls, "uia_v2", False)), _timeout_ms)
            _tls.uia_timeout = _timeout_ms
        return cached
    out = ctypes.c_void_p(0)
    is_v2 = True
    hr = _ole32.CoCreateInstance(
        ctypes.byref(CLSID_CUIAutomation8),
        None,
        _CLSCTX_INPROC_SERVER,
        ctypes.byref(IID_IUIAutomation2),
        ctypes.byref(out),
    )
    if hr != 0 or not out.value:
        is_v2 = False
        hr = _ole32.CoCreateInstance(
            ctypes.byref(CLSID_CUIAutomation),
            None,
            _CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_IUIAutomation),
            ctypes.byref(out),
        )
    if hr != 0 or not out.value:
        raise CuopError("INTERNAL", f"could not instantiate IUIAutomation (HRESULT 0x{hr & 0xFFFFFFFF:08X})")
    _tls.uia = out
    _tls.uia_v2 = is_v2
    _apply_uia_timeout(int(out.value), is_v2, _timeout_ms)
    _tls.uia_timeout = _timeout_ms
    return out


def set_timeout(seconds: float) -> None:
    global _timeout_ms
    _timeout_ms = max(50, min(30000, int(seconds * 1000)))
    cached = getattr(_tls, "uia", None)
    if cached:
        _apply_uia_timeout(int(cached.value), bool(getattr(_tls, "uia_v2", False)), _timeout_ms)
        _tls.uia_timeout = _timeout_ms


def _get_walker() -> ctypes.c_void_p:
    walker = getattr(_tls, "walker", None)
    if walker:
        return walker
    uia = get_uia()
    out = ctypes.c_void_p(0)
    hr = vcall(uia, 14, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(out))
    if hr != 0 or not out.value:
        raise CuopError("INTERNAL", f"get_ControlViewWalker failed (0x{hr & 0xFFFFFFFF:08X})")
    _tls.walker = out
    return out


def _get_count_cache_request() -> ctypes.c_void_p:
    req = getattr(_tls, "cache_req_count", None)
    if req:
        return req
    uia = get_uia()
    out = ctypes.c_void_p(0)
    hr = vcall(uia, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(out))
    if hr != 0 or not out.value:
        raise CuopError("INTERNAL", f"CreateCacheRequest failed (0x{hr & 0xFFFFFFFF:08X})")
    vcall(out, 3, ctypes.c_long, ctypes.c_int)(UIA_PROCESS_ID)
    vcall(out, 7, ctypes.c_long, ctypes.c_int)(TREESCOPE_CHILDREN)
    cond = ctypes.c_void_p(0)
    if vcall(uia, 18, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(cond)) == 0 and cond.value:
        vcall(out, 9, ctypes.c_long, ctypes.c_void_p)(cond)
        release(cond)
    _tls.cache_req_count = out
    return out


def _count_children(el: WinElement, allowed_pids: set[int]) -> int:
    req = _get_count_cache_request()
    updated = ctypes.c_void_p(0)
    hr = vcall(el, 9, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(req, ctypes.byref(updated))
    if hr != 0 or not updated.value:
        return 0
    try:
        kids = _cached_children(
            int(updated.value), top_hwnd=el.top_hwnd, host_pid=el.host_pid, owner_pid=el.owner_pid
        )
        if not allowed_pids:
            return len(kids)
        n = 0
        for c in kids:
            cpid = _cached_prop(_raw_ptr(c), UIA_PROCESS_ID)
            if not isinstance(cpid, int) or cpid <= 0 or cpid in allowed_pids:
                n += 1
        return n
    finally:
        release(updated)


def _get_cache_request(with_children: bool) -> ctypes.c_void_p:
    attr_name = "cache_req_children" if with_children else "cache_req_elem"
    req = getattr(_tls, attr_name, None)
    if req:
        return req
    uia = get_uia()
    out = ctypes.c_void_p(0)
    hr = vcall(uia, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(out))
    if hr != 0 or not out.value:
        raise CuopError("INTERNAL", f"CreateCacheRequest failed (0x{hr & 0xFFFFFFFF:08X})")
    add_prop = vcall(out, 3, ctypes.c_long, ctypes.c_int)
    for pid in _CACHE_PROPS:
        add_prop(pid)
    scope = TREESCOPE_ELEMENT_AND_CHILDREN if with_children else TREESCOPE_ELEMENT
    vcall(out, 7, ctypes.c_long, ctypes.c_int)(scope)  # put_TreeScope
    cond = ctypes.c_void_p(0)
    if vcall(uia, 18, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(cond)) == 0 and cond.value:
        vcall(out, 9, ctypes.c_long, ctypes.c_void_p)(cond)  # put_TreeFilter = ControlViewCondition
        release(cond)
    setattr(_tls, attr_name, out)
    return out


def get_pattern(el: Any, pattern_id: int, iid: GUID | str) -> ctypes.c_void_p | None:
    """요소에서 지정된 UIA 패턴 COM 포인터를 얻는다(호출자가 release() 책임)."""
    raw = _raw_ptr(el)
    if not raw or not _IS_WIN:
        return None
    guid = guid_from_str(iid) if isinstance(iid, str) else iid
    out = ctypes.c_void_p(0)
    hr = vcall(raw, 14, ctypes.c_long, ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))(
        pattern_id, ctypes.byref(guid), ctypes.byref(out)
    )
    if hr == 0 and out.value:
        return out
    return None


def _read_bstr_out(fn: Any) -> tuple[str | None, int]:
    ptr = ctypes.c_void_p(0)
    hr = fn(ctypes.byref(ptr))
    if hr != 0:
        return None, hr
    if not ptr.value:
        return None, 0
    try:
        return ctypes.wstring_at(ptr.value), 0
    finally:
        _oleaut32.SysFreeString(ptr)


def _read_int_safearray(psa: Any) -> tuple[int, ...] | None:
    raw = int(psa.value or 0) if isinstance(psa, ctypes.c_void_p) else int(psa or 0)
    if not raw:
        return None
    lb, ub = ctypes.c_long(0), ctypes.c_long(0)
    if _oleaut32.SafeArrayGetLBound(raw, 1, ctypes.byref(lb)) != 0:
        return None
    if _oleaut32.SafeArrayGetUBound(raw, 1, ctypes.byref(ub)) != 0:
        return None
    count = ub.value - lb.value + 1
    if count <= 0:
        return ()
    data = ctypes.c_void_p(0)
    if _oleaut32.SafeArrayAccessData(raw, ctypes.byref(data)) != 0 or not data.value:
        return None
    try:
        arr = ctypes.cast(data, ctypes.POINTER(ctypes.c_int32))
        return tuple(int(arr[i]) for i in range(count))
    finally:
        _oleaut32.SafeArrayUnaccessData(raw)


def _decode_variant(var: VARIANT) -> Any:
    vt = var.vt
    if vt in (VT_EMPTY, VT_NULL):
        return None
    if vt == VT_BOOL:
        return bool(var.val.boolVal != 0)
    if vt == VT_I4:
        return int(var.val.lVal)
    if vt == VT_I2:
        return int(var.val.iVal)
    if vt == VT_UI4:
        return int(ctypes.c_uint32(var.val.lVal).value)
    if vt == VT_I8:
        return int(var.val.llVal)
    if vt == VT_R8:
        return float(var.val.dblVal)
    if vt == VT_R4:
        return float(var.val.fltVal)
    if vt == VT_BSTR:
        return ctypes.wstring_at(var.val.bstrVal) if var.val.bstrVal else ""
    if vt == (VT_ARRAY | VT_I4):
        return _read_int_safearray(var.val.parray)
    return None


def _cached_prop(ptr: int, prop_id: int) -> Any:
    var = VARIANT()
    hr = vcall(ptr, 12, ctypes.c_long, ctypes.c_int, ctypes.POINTER(VARIANT))(prop_id, ctypes.byref(var))
    if hr != 0:
        return None
    try:
        return _decode_variant(var)
    finally:
        _oleaut32.VariantClear(ctypes.byref(var))


def _current_prop(ptr: int, prop_id: int) -> tuple[Any, int]:
    var = VARIANT()
    hr = vcall(ptr, 10, ctypes.c_long, ctypes.c_int, ctypes.POINTER(VARIANT))(prop_id, ctypes.byref(var))
    if hr != 0:
        return None, _hr_to_ax_err(hr)
    try:
        return _decode_variant(var), 0
    finally:
        _oleaut32.VariantClear(ctypes.byref(var))


def _hr_to_ax_err(hr: int) -> int:
    u = hr & 0xFFFFFFFF
    if hr == 0:
        return 0
    if u in (0x80040201, 0x80070005):  # UIA_E_ELEMENTNOTAVAILABLE / E_ACCESSDENIED
        return _ERR_NO_VALUE
    if u in (0x80040202, 0x80004001):  # UIA_E_NOTSUPPORTED / E_NOTIMPL
        return _ERR_UNSUPPORTED
    if u in (0x80040205, 0x800705B4, 0x8001010E):  # UIA_E_TIMEOUT / ERROR_TIMEOUT
        return _ERR_TIMEOUT
    return _ERR_FAILURE


# --- Win32 창/프로세스 헬퍼 ---
def _hwnd_class(hwnd: int) -> str:
    if not _IS_WIN or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = _user32.GetClassNameW(hwnd, buf, 256)
    return buf.value[:n] if n > 0 else ""


def _hwnd_title(hwnd: int) -> str | None:
    if not _IS_WIN or not hwnd:
        return None
    n = _user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return None
    buf = ctypes.create_unicode_buffer(n + 1)
    got = _user32.GetWindowTextW(hwnd, buf, n + 1)
    return text(buf.value[:got]) if got > 0 else None


def _hwnd_pid(hwnd: int) -> int:
    if not _IS_WIN or not hwnd:
        return 0
    pid = ctypes.c_uint32(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def is_cloaked(hwnd: int) -> bool:
    """DWM 클로킹 여부 — 일시 중단된 UWP 앱 및 다른 가상 데스크톱 창을 걸러낸다."""
    if not _IS_WIN or not hwnd:
        return False
    cloaked = ctypes.c_uint32(0)
    hr = _dwmapi.DwmGetWindowAttribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return hr == 0 and cloaked.value != 0


def window_rect(hwnd: int, *, extended: bool = False) -> Bounds | None:
    """창 사각형(물리 픽셀). extended=True이면 DWMWA_EXTENDED_FRAME_BOUNDS를 우선한다."""
    if not _IS_WIN or not hwnd:
        return None
    rc = wt.RECT()
    ok = False
    if extended:
        ok = _dwmapi.DwmGetWindowAttribute(hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rc), ctypes.sizeof(rc)) == 0
    if not ok:
        ok = bool(_user32.GetWindowRect(hwnd, ctypes.byref(rc)))
    if not ok:
        return None
    return Bounds(x=int(rc.left), y=int(rc.top), w=int(rc.right - rc.left), h=int(rc.bottom - rc.top))


_ENUM_PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM) if _IS_WIN else None


def effective_pid(hwnd: int) -> int:
    """UWP `ApplicationFrameWindow`의 경우 내부 `Windows.UI.Core.CoreWindow`의 실제 앱 PID를 돌려준다."""
    if not _IS_WIN or not hwnd:
        return 0
    pid = _hwnd_pid(hwnd)
    if not pid or _hwnd_class(hwnd) != "ApplicationFrameWindow":
        return pid
    core_pid = 0
    alt_pid = 0

    def _cb(child: int, _lp: int) -> bool:
        nonlocal core_pid, alt_pid
        cpid = _hwnd_pid(child)
        if cpid and cpid != pid:
            if _hwnd_class(child) == "Windows.UI.Core.CoreWindow":
                core_pid = cpid
                return False
            if not alt_pid:
                alt_pid = cpid
        return True

    assert _ENUM_PROC is not None
    _user32.EnumChildWindows(hwnd, _ENUM_PROC(_cb), 0)
    return core_pid or alt_pid or pid


def _is_modal_hwnd(hwnd: int) -> bool:
    if not _IS_WIN or not hwnd:
        return False
    cls = _hwnd_class(hwnd)
    if cls == "#32770":
        return True
    ex = int(_user32.GetWindowLongW(hwnd, _GWL_EXSTYLE))
    return bool(ex & _WS_EX_DLGMODALFRAME)


def _top_hwnd_for(hwnd: int) -> int:
    if not _IS_WIN or not hwnd:
        return 0
    root = int(_user32.GetAncestor(hwnd, _GA_ROOT) or 0)
    return root or hwnd


def _process_path(pid: int) -> str | None:
    if not _IS_WIN or pid <= 0:
        return None
    h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        size = ctypes.c_uint32(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value[: size.value]
        return None
    finally:
        _kernel32.CloseHandle(h)


def _process_session(pid: int) -> int | None:
    if not _IS_WIN or pid <= 0:
        return None
    sid = ctypes.c_uint32(0)
    if _kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid)):
        return int(sid.value)
    return None


def _has_gui_resources(pid: int) -> bool:
    if not _IS_WIN or pid <= 0:
        return False
    h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        return bool(_user32.GetGuiResources(h, 0) or _user32.GetGuiResources(h, 1))
    finally:
        _kernel32.CloseHandle(h)


def _snapshot_processes() -> list[tuple[int, str]]:
    if not _IS_WIN:
        return []
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    out: list[tuple[int, str]] = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                if pe.th32ProcessID > 0:
                    out.append((int(pe.th32ProcessID), str(pe.szExeFile)))
                if not _kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        _kernel32.CloseHandle(snap)
    return out


# --- 요소 래퍼 ---
class WinElement:
    """COM `IUIAutomationElement` 수명 관리 래퍼."""

    __slots__ = ("ptr", "top_hwnd", "runtime_id", "host_pid", "owner_pid")

    def __init__(
        self,
        ptr: ctypes.c_void_p | int,
        top_hwnd: int | None = None,
        runtime_id: tuple[int, ...] | None = None,
        host_pid: int | None = None,
        owner_pid: int | None = None,
    ) -> None:
        self.ptr = ptr if isinstance(ptr, ctypes.c_void_p) else ctypes.c_void_p(int(ptr or 0))
        self.top_hwnd = top_hwnd
        self.runtime_id = runtime_id
        self.host_pid = host_pid
        self.owner_pid = owner_pid

    def __del__(self) -> None:
        ptr = getattr(self, "ptr", None)
        if ptr and getattr(ptr, "value", None):
            release(ptr)
            self.ptr = ctypes.c_void_p(0)

    def _ensure_rid(self) -> tuple[int, ...] | None:
        if self.runtime_id is not None:
            return self.runtime_id
        raw = _raw_ptr(self)
        if not raw or not _IS_WIN:
            return None
        psa = ctypes.c_void_p(0)
        hr = vcall(raw, 4, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(psa))
        if hr != 0 or not psa.value:
            return None
        try:
            self.runtime_id = _read_int_safearray(psa)
            return self.runtime_id
        finally:
            _oleaut32.SafeArrayDestroy(psa)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, WinElement):
            return False
        if self is other:
            return True
        if _raw_ptr(self) and _raw_ptr(self) == _raw_ptr(other):
            return True
        r1 = self._ensure_rid()
        r2 = other._ensure_rid()
        if r1 is not None and r2 is not None:
            if self.top_hwnd and other.top_hwnd and self.top_hwnd != other.top_hwnd:
                return False
            return r1 == r2
        if _IS_WIN and _raw_ptr(self) and _raw_ptr(other):
            try:
                uia = get_uia()
                same = ctypes.c_int(0)
                hr = vcall(uia, 3, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
                    self.ptr, other.ptr, ctypes.byref(same)
                )
                if hr == 0:
                    return bool(same.value)
            except Exception:  # noqa: BLE001
                pass
        return False

    def __hash__(self) -> int:
        rid = self._ensure_rid()
        if rid is not None:
            return hash((self.top_hwnd or 0, rid))
        return hash(_raw_ptr(self))


class WinApp:
    """프로세스 단위 경량 핸들 (`AXUIElementCreateApplication` 대응)."""

    __slots__ = ("pid",)

    def __init__(self, pid: int) -> None:
        self.pid = int(pid)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, WinApp) and self.pid == other.pid

    def __hash__(self) -> int:
        return hash(("WinApp", self.pid))

    def __repr__(self) -> str:
        return f"WinApp(pid={self.pid})"


class WinScrollbar:
    """`ScrollPattern` 백분율(0..100)을 AX 스크롤바 값(0.0..1.0)으로 연결하는 프록시."""

    __slots__ = ("el", "axis")

    def __init__(self, el: WinElement, axis: Literal["v", "h"]) -> None:
        self.el = el
        self.axis = axis


# --- 문자열 · 좌표 유틸 ---
def plain(s: str) -> str:
    return "".join(ch for ch in s if unicodedata.category(ch) != "Cf")


def text(v: Any) -> str | None:
    if isinstance(v, str):
        s = plain(v).strip()
        return s or None
    return None


def value_text(v: Any) -> str | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        return f"{v:g}" if isinstance(v, float) else str(v)
    return text(v)


def bounds_of(pos: Any, size: Any) -> Bounds | None:
    if isinstance(pos, tuple) and isinstance(size, tuple) and all(math.isfinite(v) for v in (*pos, *size)):
        return Bounds(x=round(pos[0]), y=round(pos[1]), w=round(size[0]), h=round(size[1]))
    return None


# --- 권한 · 디스플레이 ---
def trusted() -> bool:
    return True


def screen_recording() -> bool:
    return True


def displays() -> list[dict[str, Any]]:
    """주 디스플레이 먼저. 모든 좌표가 물리 픽셀이므로 scale=1.0을 보고한다."""
    if not _IS_WIN:
        return []
    rows: list[dict[str, Any]] = []
    mon_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

    def _cb(hmon: int, _hdc: int, _lprc: Any, _data: int) -> bool:
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            rc = mi.rcMonitor
            rows.append({
                "id": int(hmon),
                "is_primary": bool(mi.dwFlags & _MONITORINFOF_PRIMARY),
                "scale": 1.0,
                "bounds": {
                    "x": int(rc.left),
                    "y": int(rc.top),
                    "width": int(rc.right - rc.left),
                    "height": int(rc.bottom - rc.top),
                },
            })
        return True

    _user32.EnumDisplayMonitors(None, None, mon_proc(_cb), 0)
    return sorted(rows, key=lambda d: (not d["is_primary"], int(d["id"])))


# --- 프로세스 · 앱 ---
@dataclass
class App:
    pid: int
    name: str
    bundle_id: str | None
    policy: int  # 0 regular · 1 accessory/shell · 2 prohibited/background
    path: str | None
    executable: str | None

    @property
    def presentation(self) -> str | None:
        return {0: "foreground", 1: "background"}.get(self.policy)

    def matches(self, query: str) -> bool:
        q = query.strip().lower()
        if not q:
            return False
        bid = self.bundle_id or ""
        exe = self.executable or ""
        names = {
            self.name,
            bid,
            bid.removesuffix(".exe"),
            bid.rsplit(".", 1)[-1] if "." in bid and not bid.endswith(".exe") else "",
            exe,
            exe.removesuffix(".exe") if exe.lower().endswith(".exe") else "",
        }
        if self.path:
            names.add(Path(self.path).stem)
        return q in {n.lower() for n in names if n}


def all_pids() -> list[int]:
    return [pid for pid, _ in _snapshot_processes()]


def process_start(pid: int) -> int | None:
    """프로세스 시작 시각(Unix epoch ms) — PID 재사용 감지용 세대 토큰."""
    if not _IS_WIN or pid <= 0:
        return None
    h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if not _kernel32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            return None
        ft = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
        if ft < _FILETIME_EPOCH_DIFF:
            return None
        return (ft - _FILETIME_EPOCH_DIFF) // 10000
    finally:
        _kernel32.CloseHandle(h)


def _exe_for_pid(pid: int) -> tuple[str | None, str | None]:
    path = _process_path(pid)
    if path:
        return path, Path(path).name
    for p, exe in _snapshot_processes():
        if p == pid:
            return None, exe
    return None, None


def running_apps() -> list[App]:
    """실행 중인 Windows 앱 목록. 창을 가진 앱은 policy=0, 셸/GUI 배경 앱은 policy=1, 나머지는 policy=2."""
    if not _IS_WIN:
        return []
    wins = cg_windows(on_screen=False)
    win_pids = {int(w["kCGWindowOwnerPID"]) for w in wins}
    my_session = _process_session(os.getpid())
    out: list[App] = []
    seen_pids: set[int] = set()
    for pid, exe in _snapshot_processes():
        if pid in seen_pids or pid <= 4:
            continue
        seen_pids.add(pid)
        exe_low = exe.lower()
        path = _process_path(pid)
        stem = Path(path).stem if path else Path(exe).stem
        if pid in win_pids:
            policy = 0
            bid: str | None = exe_low
        elif exe_low in _SHELL_EXES:
            policy = 1
            bid = exe_low
        else:
            sess = _process_session(pid)
            if my_session is not None and sess == my_session and _has_gui_resources(pid):
                policy = 1
                bid = exe_low
            else:
                policy = 2
                bid = None
        out.append(App(pid=pid, name=stem, bundle_id=bid, policy=policy, path=path, executable=exe))
    return sorted(out, key=lambda a: (a.policy, a.name.lower(), a.pid))


def allowed(pid: int) -> None:
    """`CUOP_ALLOW_APPS` 허용 목록 검사 — 번들 ID(소문자 exe 이름) 또는 stem 기준."""
    allow = allow_list()
    if allow is None:
        return
    _, exe = _exe_for_pid(pid)
    if exe:
        low = exe.lower()
        stem = Path(exe).stem.lower()
        allow_low = {x.lower() for x in allow}
        if low in allow_low or stem in allow_low:
            return
    allowed_bundle(exe.lower() if exe else "")


def _permitted(pid: int) -> bool:
    try:
        allowed(pid)
    except CuopError:
        return False
    return True


def find_app(query: str) -> App:
    hits = [a for a in running_apps() if a.matches(query) and _permitted(a.pid)]
    if not hits:
        raise CuopError("APP_NOT_FOUND", f"no running application matches {query!r}", details={"app": query})
    regular = [a for a in hits if a.policy == 0] or [a for a in hits if a.policy == 1] or hits
    keys = {(a.bundle_id or (a.executable or "").lower()) for a in regular}
    if len(regular) > 1 and len(keys) == 1:
        return min(regular, key=lambda a: a.pid)
    if len(regular) > 1:
        raise CuopError(
            "AMBIGUOUS_TARGET",
            f"{len(regular)} applications match {query!r}",
            details={"candidates": [{"name": a.name, "pid": a.pid, "bundle_id": a.bundle_id} for a in regular]},
        )
    return regular[0]


def app_by_pid(pid: int) -> App | None:
    return next((a for a in running_apps() if a.pid == pid), None)


# --- 요소/앱 핸들 ---
def AXUIElementCreateApplication(pid: int) -> WinApp:
    return WinApp(pid)


def app_element(pid: int) -> WinApp:
    return WinApp(pid)


def is_ax_element(el: Any) -> bool:
    return isinstance(el, WinElement | WinApp)


def is_valid_children_seq(val: Any) -> bool:
    return isinstance(val, list | tuple)


def _element_top_hwnd(el: WinElement) -> int | None:
    if el.top_hwnd:
        return el.top_hwnd
    raw = _raw_ptr(el)
    if not raw or not _IS_WIN:
        return None
    hwnd = ctypes.c_void_p(0)
    if vcall(raw, 36, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(hwnd)) == 0 and hwnd.value:
        el.top_hwnd = _top_hwnd_for(int(hwnd.value))
        return el.top_hwnd
    return None


def window_number(el: Any) -> int | None:
    if isinstance(el, WinElement):
        return _element_top_hwnd(el)
    return None


def _owner_pid_checked(el: Any) -> tuple[int, int | None]:
    if _owner_pid is not _ORIG_OWNER_PID:
        p = _owner_pid(el)
        return (0, int(p)) if p is not None else (_ERR_TIMEOUT, None)
    if isinstance(el, WinApp):
        return 0, el.pid
    if isinstance(el, WinScrollbar):
        return _owner_pid_checked(el.el)
    if not isinstance(el, WinElement):
        return _ERR_TIMEOUT, None
    if el.owner_pid is not None:
        return 0, el.owner_pid
    raw = _raw_ptr(el)
    if not raw or not _IS_WIN:
        return _ERR_TIMEOUT, None
    pid = ctypes.c_int(0)
    hr = vcall(raw, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(pid))
    if hr != 0:
        return _hr_to_ax_err(hr), None
    p = int(pid.value)
    top = _element_top_hwnd(el)
    if top and (el.host_pid == p or _hwnd_class(top) == "ApplicationFrameWindow"):
        eff = effective_pid(top)
        if eff:
            p = eff
    return 0, p


def _owner_pid(el: Any) -> int | None:
    if isinstance(el, WinApp):
        return el.pid
    if isinstance(el, WinScrollbar):
        return _owner_pid(el.el)
    if not isinstance(el, WinElement):
        return None
    if el.owner_pid is not None:
        return el.owner_pid
    raw = _raw_ptr(el)
    if not raw or not _IS_WIN:
        return None
    pid = ctypes.c_int(0)
    hr = vcall(raw, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(pid))
    if hr != 0:
        return None
    p = int(pid.value)
    top = _element_top_hwnd(el)
    if top and (el.host_pid == p or _hwnd_class(top) == "ApplicationFrameWindow"):
        eff = effective_pid(top)
        if eff:
            p = eff
    return p


_ORIG_OWNER_PID = _owner_pid


def pid_of(el: Any) -> int:
    p = _owner_pid(el)
    return int(p) if p is not None else 0


# --- 창 목록 (EnumWindows + DWMWA_CLOAKED + UWP effective_pid) ---
def _is_real_window(hwnd: int, *, on_screen: bool) -> bool:
    if not _user32.IsWindow(hwnd) or not _user32.IsWindowVisible(hwnd):
        return False
    cls = _hwnd_class(hwnd)
    if cls in _SHELL_CLASSES:
        return False
    if is_cloaked(hwnd):
        return False
    ex = int(_user32.GetWindowLongW(hwnd, _GWL_EXSTYLE))
    if (ex & _WS_EX_TOOLWINDOW) and not (ex & _WS_EX_APPWINDOW):
        return False
    if (ex & _WS_EX_NOACTIVATE) and not _hwnd_title(hwnd):
        return False
    iconic = bool(_user32.IsIconic(hwnd))
    if iconic:
        return not on_screen
    b = window_rect(hwnd)
    return b is not None and b.w > 0 and b.h > 0


def cg_windows_checked(on_screen: bool = False) -> tuple[list[dict[str, Any]], bool]:
    """EnumWindows front-to-back Z-order 창 목록(macOS CGWindowList 호환 키)."""
    if not _IS_WIN:
        return [], True
    rows: list[dict[str, Any]] = []
    proc_names = dict(_snapshot_processes())

    def _cb(hwnd: int, _lp: int) -> bool:
        if not _is_real_window(hwnd, on_screen=on_screen):
            return True
        eff = effective_pid(hwnd)
        if not eff:
            return True
        b = window_rect(hwnd)
        exe = proc_names.get(eff, "")
        owner_name = Path(exe).stem if exe else str(eff)
        title = _hwnd_title(hwnd) or ""
        layer = 8 if _is_modal_hwnd(hwnd) else 0
        row: dict[str, Any] = {
            "kCGWindowNumber": int(hwnd),
            "kCGWindowOwnerPID": int(eff),
            "kCGWindowOwnerName": owner_name,
            "kCGWindowName": title,
            "kCGWindowLayer": layer,
        }
        if b is not None and not _user32.IsIconic(hwnd):
            row["kCGWindowBounds"] = {"X": b.x, "Y": b.y, "Width": b.w, "Height": b.h}
        rows.append(row)
        return True

    assert _ENUM_PROC is not None
    ok = bool(_user32.EnumWindows(_ENUM_PROC(_cb), 0))
    return rows, ok


def cg_windows(on_screen: bool = False) -> list[dict[str, Any]]:
    return cg_windows_checked(on_screen=on_screen)[0]


_ORIG_CG_WINDOWS = cg_windows


def _cg_owners_checked() -> tuple[dict[int, int], bool]:
    if _cg_owners is not _ORIG_CG_OWNERS:
        return _cg_owners(), True
    if not _IS_WIN:
        return {}, True
    owners: dict[int, int] = {}

    def _cb(hwnd: int, _lp: int) -> bool:
        if not _user32.IsWindow(hwnd):
            return True
        eff = effective_pid(hwnd)
        if eff:
            owners[int(hwnd)] = int(eff)
        return True

    assert _ENUM_PROC is not None
    ok = bool(_user32.EnumWindows(_ENUM_PROC(_cb), 0))
    if not ok:
        return {}, False
    if cg_windows is not _ORIG_CG_WINDOWS:
        for w in cg_windows(on_screen=False):
            owners[int(w["kCGWindowNumber"])] = int(w["kCGWindowOwnerPID"])
    return owners, True


def _cg_owners() -> dict[int, int]:
    return _cg_owners_checked()[0]


_ORIG_CG_OWNERS = _cg_owners


def frontmost_pid_checked() -> tuple[int | None, bool]:
    if cg_windows is not _ORIG_CG_WINDOWS:
        wins = cg_windows(on_screen=True)
        for w in wins:
            if w.get("kCGWindowLayer", 0) == 0:
                return int(w["kCGWindowOwnerPID"]), True
        return None, True
    if not _IS_WIN:
        return None, True
    fg = int(_user32.GetForegroundWindow() or 0)
    if fg and _is_real_window(fg, on_screen=True):
        eff = effective_pid(fg)
        if eff:
            return eff, True
    wins, ok = cg_windows_checked(on_screen=True)
    if not ok:
        return None, False
    for w in wins:
        if w.get("kCGWindowLayer", 0) == 0:
            return int(w["kCGWindowOwnerPID"]), True
    return None, True


def frontmost_pid() -> int | None:
    return frontmost_pid_checked()[0]


_ORIG_FRONTMOST_PID = frontmost_pid


def is_frontmost(pid: int) -> bool:
    if not _IS_WIN:
        return False
    fg = int(_user32.GetForegroundWindow() or 0)
    if fg and _user32.IsWindow(fg):
        if effective_pid(fg) == pid:
            return True
    return frontmost_pid() == pid


def is_hidden(pid: int) -> bool | None:
    wins = cg_windows(on_screen=False)
    mine = [w for w in wins if int(w["kCGWindowOwnerPID"]) == pid]
    if not mine:
        return False
    return False


# --- Window 모델 및 창 탐색 ---
@dataclass
class Window:
    el: Any
    id: int | None
    title: str | None
    pid: int
    bounds: Bounds | None
    minimized: bool
    focused: bool
    on_screen: bool
    subrole: str | None = None
    main: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ref_id(self) -> str | None:
        return f"w-{self.id}" if self.id else None


def _element_from_hwnd(hwnd: int, *, owner_pid: int | None = None) -> WinElement | None:
    if not _IS_WIN or not hwnd or not _user32.IsWindow(hwnd):
        return None
    uia = get_uia()
    out = ctypes.c_void_p(0)
    hr = vcall(uia, 6, ctypes.c_long, wt.HWND, ctypes.POINTER(ctypes.c_void_p))(hwnd, ctypes.byref(out))
    if hr != 0 or not out.value:
        return None
    top = _top_hwnd_for(hwnd)
    raw_pid = _hwnd_pid(top)
    eff = owner_pid or effective_pid(top)
    host = raw_pid if raw_pid and raw_pid != eff else None
    return WinElement(out, top_hwnd=top, host_pid=host, owner_pid=eff or None)


def verified_focused_window_checked(pid: int) -> tuple[WinElement | None, bool]:
    if not _IS_WIN:
        return None, True
    fg = int(_user32.GetForegroundWindow() or 0)
    if not fg or not _user32.IsWindow(fg):
        return None, True
    if effective_pid(fg) != pid:
        return None, True
    el = _element_from_hwnd(fg, owner_pid=pid)
    return (el, True) if el is not None else (None, False)


def verified_focused_window(pid: int) -> WinElement | None:
    return verified_focused_window_checked(pid)[0]


_ORIG_VERIFIED_FOCUSED_WINDOW = verified_focused_window


def _window_subrole(hwnd: int, el: WinElement) -> str:
    if _is_modal_hwnd(hwnd):
        return "AXDialog"
    pat = get_pattern(el, PAT_WINDOW, IID_IUIAutomationWindowPattern)
    if pat:
        try:
            modal = ctypes.c_int(0)
            if vcall(pat, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(modal)) == 0 and modal.value:
                return "AXDialog"
        finally:
            release(pat)
    return "AXStandardWindow"


def _app_windows_checked(pid: int) -> tuple[list[Window], bool]:
    if not _IS_WIN:
        return [], True
    wins_all, ok_all = (
        cg_windows_checked(on_screen=False) if cg_windows is _ORIG_CG_WINDOWS else (cg_windows(on_screen=False), True)
    )
    if not ok_all:
        return [], True
    fg = int(_user32.GetForegroundWindow() or 0)
    out: list[Window] = []
    first_visible = True
    for w in wins_all:
        if int(w["kCGWindowOwnerPID"]) != pid:
            continue
        hwnd = int(w["kCGWindowNumber"])
        el = _element_from_hwnd(hwnd, owner_pid=pid)
        if el is None:
            continue  # UIPI 접근 거부 등은 accessible: false로 graceful 강등
        iconic = bool(_user32.IsIconic(hwnd))
        on_screen = not iconic and not is_cloaked(hwnd) and bool(_user32.IsWindowVisible(hwnd))
        b = None if iconic else window_rect(hwnd)
        is_foc = hwnd == fg
        is_main = is_foc or (on_screen and first_visible)
        if on_screen:
            first_visible = False
        title = _hwnd_title(hwnd) or text(w.get("kCGWindowName"))
        subrole = _window_subrole(hwnd, el)
        out.append(
            Window(
                el=el,
                id=hwnd,
                title=title,
                pid=pid,
                bounds=b,
                minimized=iconic,
                focused=is_foc,
                on_screen=on_screen,
                subrole=subrole,
                main=is_main,
                extra={
                    "attrs_ok": True,
                    "minimized_known": True,
                    "minimized_conflict": False,
                    "cg_verified": True,
                    "on_screen_known": True,
                    "transient_err": False,
                },
            )
        )
    return out, False


def app_windows(pid: int) -> list[Window]:
    return _app_windows_checked(pid)[0]


_ORIG_APP_WINDOWS = app_windows


def _pick_from(pool: list[Window], app_name: str, label: str) -> Window:
    if len(pool) == 1:
        return pool[0]
    if len(focused := [w for w in pool if w.focused]) == 1:
        return focused[0]
    if len(mains := [w for w in pool if w.main]) == 1:
        return mains[0]
    if len(docs := [w for w in pool if w.subrole == "AXStandardWindow"]) == 1:
        return docs[0]
    raise CuopError(
        "AMBIGUOUS_TARGET",
        f"{app_name} has {len(pool)} {label} windows; pass --window-id",
        details={"candidates": [{"id": w.ref_id, "title": w.title} for w in pool]},
    )


def _pick_from_windows_checked(wins: list[Window], pid: int, app_name: str) -> tuple[Window | None, bool]:
    del pid
    visible = [w for w in wins if w.on_screen and not w.minimized]
    if visible:
        return _pick_from(visible, app_name, "visible"), False
    offscreen = [
        w
        for w in wins
        if w.id is not None and not w.minimized and w.bounds is not None and w.bounds.w > 0 and w.bounds.h > 0
    ]
    if not offscreen:
        return None, False
    return _pick_from(offscreen, app_name, "off-screen"), False


def _pick_from_windows(wins: list[Window], pid: int, app_name: str) -> Window | None:
    return _pick_from_windows_checked(wins, pid, app_name)[0]


def _pick_window_checked(pid: int, app_name: str) -> tuple[Window | None, bool]:
    wins, ax_failed = _app_windows_checked(pid) if app_windows is _ORIG_APP_WINDOWS else (app_windows(pid), False)
    if ax_failed:
        return None, True
    return _pick_from_windows_checked(wins, pid, app_name)


def pick_window(pid: int, app_name: str) -> Window | None:
    return _pick_window_checked(pid, app_name)[0]


_ORIG_PICK_WINDOW = pick_window


def window_by_id(wid: int, pid: int | None = None) -> Window:
    if not _IS_WIN or not _user32.IsWindow(wid):
        raise CuopError("WINDOW_NOT_FOUND", f"no accessible window w-{wid}", details={"window_id": f"w-{wid}"})
    eff = effective_pid(wid)
    if not eff:
        raise CuopError("WINDOW_NOT_FOUND", f"no accessible window w-{wid}", details={"window_id": f"w-{wid}"})
    if pid is not None and eff != pid:
        raise CuopError("WINDOW_NOT_FOUND", f"no accessible window w-{wid}", details={"window_id": f"w-{wid}"})
    allowed(eff)
    wins = app_windows(eff)
    for w in wins:
        if w.id == wid:
            return w
    # 최소화된 창이나 특수 창도 직접 HWND에서 열어준다
    el = _element_from_hwnd(wid, owner_pid=eff)
    if el is None:
        raise CuopError("WINDOW_NOT_FOUND", f"no accessible window w-{wid}", details={"window_id": f"w-{wid}"})
    iconic = bool(_user32.IsIconic(wid))
    on_screen = not iconic and not is_cloaked(wid) and bool(_user32.IsWindowVisible(wid))
    return Window(
        el=el,
        id=wid,
        title=_hwnd_title(wid),
        pid=eff,
        bounds=None if iconic else window_rect(wid),
        minimized=iconic,
        focused=wid == int(_user32.GetForegroundWindow() or 0),
        on_screen=on_screen,
        subrole=_window_subrole(wid, el),
        main=True,
        extra={
            "attrs_ok": True,
            "minimized_known": True,
            "minimized_conflict": False,
            "cg_verified": True,
            "on_screen_known": True,
            "transient_err": False,
        },
    )


# --- Chromium / Electron 감지 ---
def renderer(app: App) -> str | None:
    exe = (app.executable or app.bundle_id or "").lower()
    if exe in _CHROMIUM_EXES:
        return "chromium"
    if not app.path:
        return None
    base = Path(app.path).parent
    for marker in ("chrome_elf.dll", "libcef.dll", "electron.exe"):
        if (base / marker).exists():
            return "chromium"
    if (base / "resources" / "app.asar").exists():
        return "chromium"
    return None


def enable_web_accessibility(pid: int) -> str | None:
    """Chromium/Electron은 UIA 클라이언트가 창을 질의하면 자동으로 UIA 트리를 활성화한다."""
    del pid
    return None


# --- 속성 읽기 (`AX*` 어휘 번역) ---
def _is_explorer_pid(pid: int) -> bool:
    _, exe = _exe_for_pid(pid)
    return bool(exe and exe.lower() == "explorer.exe")


def _shell_tray_el(pid: int) -> WinElement | None:
    if not _IS_WIN:
        return None
    hwnd = int(_user32.FindWindowW("Shell_TrayWnd", None) or 0)
    return _element_from_hwnd(hwnd, owner_pid=pid) if hwnd else None


def _tray_notify_el(pid: int) -> WinElement | None:
    if not _IS_WIN:
        return None
    tray = int(_user32.FindWindowW("Shell_TrayWnd", None) or 0)
    if not tray:
        return None
    notify = int(_user32.FindWindowExW(tray, 0, "TrayNotifyWnd", None) or 0)
    return _element_from_hwnd(notify or tray, owner_pid=pid)


def _walker_children(el: WinElement) -> tuple[list[WinElement], int]:
    walker = _get_walker()
    child = ctypes.c_void_p(0)
    hr = vcall(walker, 4, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(el.ptr, ctypes.byref(child))
    if hr != 0:
        return [], _hr_to_ax_err(hr)
    out: list[WinElement] = []
    cur = child
    while cur.value:
        out.append(WinElement(cur, top_hwnd=el.top_hwnd, host_pid=el.host_pid, owner_pid=el.owner_pid))
        nxt = ctypes.c_void_p(0)
        hr_n = vcall(walker, 6, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            cur, ctypes.byref(nxt)
        )
        if hr_n != 0 or not nxt.value:
            break
        cur = nxt
    return out, 0


def _walker_parent(el: WinElement) -> tuple[WinElement | None, int]:
    walker = _get_walker()
    parent = ctypes.c_void_p(0)
    hr = vcall(walker, 3, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(el.ptr, ctypes.byref(parent))
    if hr != 0:
        return None, _hr_to_ax_err(hr)
    if not parent.value:
        return None, _ERR_NO_VALUE
    # 데스크톱 루트 요소이면 None 반환
    uia = get_uia()
    root = ctypes.c_void_p(0)
    if vcall(uia, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(root)) == 0 and root.value:
        try:
            same = ctypes.c_int(0)
            if (
                vcall(uia, 3, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(
                    parent, root, ctypes.byref(same)
                )
                == 0
                and same.value
            ):
                release(parent)
                return None, _ERR_NO_VALUE
        finally:
            release(root)
    return WinElement(parent, top_hwnd=el.top_hwnd, host_pid=el.host_pid, owner_pid=el.owner_pid), 0


def _find_menubar(win_el: WinElement) -> WinElement | None:
    uia = get_uia()
    var = VARIANT()
    var.vt = VT_I4
    var.val.lVal = 50010  # MenuBar
    cond = ctypes.c_void_p(0)
    hr = vcall(uia, 23, ctypes.c_long, ctypes.c_int, VARIANT, ctypes.POINTER(ctypes.c_void_p))(
        UIA_CONTROL_TYPE, var, ctypes.byref(cond)
    )
    if hr != 0 or not cond.value:
        return None
    try:
        found = ctypes.c_void_p(0)
        hr2 = vcall(win_el, 5, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            TREESCOPE_SUBTREE, cond, ctypes.byref(found)
        )
        if hr2 == 0 and found.value:
            return WinElement(found, top_hwnd=win_el.top_hwnd, host_pid=win_el.host_pid, owner_pid=win_el.owner_pid)
        return None
    finally:
        release(cond)


def _app_attr_checked(app_obj: WinApp, name: str) -> tuple[Any, int]:
    pid = app_obj.pid
    if name == "AXRole":
        return "AXApplication", 0
    if name == "AXFrontmost":
        return is_frontmost(pid), 0
    if name == "AXHidden":
        h = is_hidden(pid)
        return (h, 0) if h is not None else (None, _ERR_NO_VALUE)
    if name == "AXWindows":
        return [w.el for w in app_windows(pid)], 0
    if name == "AXFocusedWindow":
        fw, ok = verified_focused_window_checked(pid)
        if not ok:
            return None, _ERR_TIMEOUT
        return (fw, 0) if fw is not None else (None, _ERR_NO_VALUE)
    if name == "AXMainWindow":
        fw = verified_focused_window(pid)
        if fw is not None:
            return fw, 0
        wins = app_windows(pid)
        first = next((w.el for w in wins if w.on_screen and not w.minimized), wins[0].el if wins else None)
        return (first, 0) if first is not None else (None, _ERR_NO_VALUE)
    if name == "AXFocusedUIElement":
        if not _IS_WIN:
            return None, _ERR_NO_VALUE
        uia = get_uia()
        out = ctypes.c_void_p(0)
        hr = vcall(uia, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(out))
        if hr != 0 or not out.value:
            return None, _hr_to_ax_err(hr) if hr else _ERR_NO_VALUE
        fg = int(_user32.GetForegroundWindow() or 0)
        top = fg if fg and effective_pid(fg) == pid else None
        raw_fg_pid = _hwnd_pid(top) if top else 0
        host = raw_fg_pid if raw_fg_pid and raw_fg_pid != pid else None
        cand = WinElement(out, top_hwnd=top, host_pid=host)
        o_err, owner = _owner_pid_checked(cand)
        if o_err != 0 or owner != pid:
            return None, _ERR_NO_VALUE
        cand.owner_pid = pid
        return cand, 0
    if name == "AXMenuBar":
        win = _app_attr_checked(app_obj, "AXMainWindow")[0]
        if isinstance(win, WinElement):
            bar = _find_menubar(win)
            if bar is not None:
                return bar, 0
        return None, _ERR_NO_VALUE
    if name == "AXExtrasMenuBar":
        if _is_explorer_pid(pid):
            el = _tray_notify_el(pid)
            return (el, 0) if el is not None else (None, _ERR_NO_VALUE)
        return None, _ERR_NO_VALUE
    if name == "AXChildren":
        if _is_explorer_pid(pid):
            tray = _shell_tray_el(pid)
            return ([tray] if tray is not None else []), 0
        return [w.el for w in app_windows(pid)], 0
    return None, _ERR_UNSUPPORTED


def _scrollbar_attr_checked(sb: WinScrollbar, name: str) -> tuple[Any, int]:
    if name == "AXRole":
        return "AXScrollBar", 0
    if name == "AXValue":
        pat = get_pattern(sb.el, PAT_SCROLL, IID_IUIAutomationScrollPattern)
        if not pat:
            return None, _ERR_UNSUPPORTED
        try:
            pct = ctypes.c_double(-1.0)
            slot = 6 if sb.axis == "v" else 5  # CurrentVerticalScrollPercent / CurrentHorizontalScrollPercent
            hr = vcall(pat, slot, ctypes.c_long, ctypes.POINTER(ctypes.c_double))(ctypes.byref(pct))
            if hr != 0:
                return None, _hr_to_ax_err(hr)
            if pct.value < 0.0:
                return None, _ERR_NO_VALUE
            return max(0.0, min(1.0, pct.value / 100.0)), 0
        finally:
            release(pat)
    return None, _ERR_UNSUPPORTED


def _elem_value_checked(el: WinElement) -> tuple[Any, int]:
    raw = _raw_ptr(el)
    has_toggle, _ = _current_prop(raw, UIA_IS_TOGGLE_AVAIL)
    if has_toggle:
        ts, err = _current_prop(raw, UIA_TOGGLE_STATE)
        if err == 0 and isinstance(ts, int):
            return ts, 0
    pat_v = get_pattern(el, PAT_VALUE, IID_IUIAutomationValuePattern)
    if pat_v:
        try:
            val, hr = _read_bstr_out(vcall(pat_v, 4, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)))
            if hr == 0:
                return (val if val is not None else ""), 0
        finally:
            release(pat_v)
    pat_r = get_pattern(el, PAT_RANGE_VALUE, IID_IUIAutomationRangeValuePattern)
    if pat_r:
        try:
            rv = ctypes.c_double(0.0)
            if vcall(pat_r, 4, ctypes.c_long, ctypes.POINTER(ctypes.c_double))(ctypes.byref(rv)) == 0:
                return float(rv.value), 0
        finally:
            release(pat_r)
    pat_l = get_pattern(el, PAT_LEGACY, IID_IUIAutomationLegacyIAccessiblePattern)
    if pat_l:
        try:
            val, hr = _read_bstr_out(vcall(pat_l, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)))
            if hr == 0 and val is not None:
                return val, 0
        finally:
            release(pat_l)
    return None, _ERR_NO_VALUE


def _elem_attr_checked(el: WinElement, name: str) -> tuple[Any, int]:
    raw = _raw_ptr(el)
    if not raw or not _IS_WIN:
        return None, _ERR_FAILURE
    if name == "AXRole":
        ct = ctypes.c_int(0)
        hr = vcall(raw, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(ct))
        if hr != 0:
            return None, _hr_to_ax_err(hr)
        if ct.value == 50033:  # Pane -> AXScrollArea if scrollable
            sh, _ = _current_prop(raw, UIA_SCROLL_H_SCROLLABLE)
            sv, _ = _current_prop(raw, UIA_SCROLL_V_SCROLLABLE)
            if sh or sv:
                return "AXScrollArea", 0
        if ct.value == 50030:  # Document -> AXTextArea if writable ValuePattern
            hv, _ = _current_prop(raw, UIA_IS_VALUE_AVAIL)
            ro, _ = _current_prop(raw, UIA_VALUE_IS_READONLY)
            if hv and not ro:
                return "AXTextArea", 0
        return _CONTROL_TYPES.get(ct.value, (Role.GENERIC, "Custom", "AXGenericElement"))[2], 0
    if name == "AXSubrole":
        ct = ctypes.c_int(0)
        if vcall(raw, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(ct)) != 0:
            return None, _ERR_NO_VALUE
        if ct.value == 50032:
            hwnd = window_number(el)
            return (_window_subrole(hwnd, el) if hwnd else "AXStandardWindow"), 0
        if ct.value == 50000:
            ht, _ = _current_prop(raw, UIA_IS_TOGGLE_AVAIL)
            if ht:
                return "AXToggle", 0
        return None, _ERR_NO_VALUE
    if name == "AXTitle":
        s, hr = _read_bstr_out(vcall(raw, 23, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)))
        if hr != 0:
            return None, _hr_to_ax_err(hr)
        return s, 0
    if name == "AXDescription":
        s, hr = _read_bstr_out(vcall(raw, 31, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)))
        if hr == 0 and s:
            return s, 0
        fd, err = _current_prop(raw, UIA_FULL_DESCRIPTION)
        if err == 0 and isinstance(fd, str) and fd:
            return fd, 0
        return (None, _hr_to_ax_err(hr)) if hr else (None, _ERR_NO_VALUE)
    if name == "AXValue":
        return _elem_value_checked(el)
    if name == "AXEnabled":
        v = ctypes.c_int(0)
        hr = vcall(raw, 28, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(v))
        return (bool(v.value), 0) if hr == 0 else (None, _hr_to_ax_err(hr))
    if name == "AXFocused":
        v = ctypes.c_int(0)
        hr = vcall(raw, 26, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(v))
        return (bool(v.value), 0) if hr == 0 else (None, _hr_to_ax_err(hr))
    if name == "AXSelected":
        has_si, err = _current_prop(raw, UIA_IS_SELECTION_ITEM_AVAIL)
        if err != 0:
            return None, err
        if not has_si:
            return None, _ERR_UNSUPPORTED
        return _current_prop(raw, UIA_SELECTION_ITEM_IS_SELECTED)
    if name == "AXExpanded":
        has_ec, err = _current_prop(raw, UIA_IS_EXPAND_COLLAPSE_AVAIL)
        if err != 0:
            return None, err
        if not has_ec:
            return None, _ERR_UNSUPPORTED
        st, err2 = _current_prop(raw, UIA_EXPAND_COLLAPSE_STATE)
        if err2 != 0:
            return None, err2
        if st in (1, 2):
            return True, 0
        if st == 0:
            return False, 0
        return None, _ERR_NO_VALUE
    if name == "AXMinimized":
        hwnd = window_number(el)
        if hwnd and _user32.IsWindow(hwnd):
            return bool(_user32.IsIconic(hwnd)), 0
        pat_w = get_pattern(el, PAT_WINDOW, IID_IUIAutomationWindowPattern)
        if pat_w:
            try:
                vs = ctypes.c_int(0)
                if vcall(pat_w, 10, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(vs)) == 0:
                    return vs.value == 2, 0
            finally:
                release(pat_w)
        return None, _ERR_UNSUPPORTED
    if name in ("AXPosition", "AXSize"):
        rc = wt.RECT()
        hr = vcall(raw, 43, ctypes.c_long, ctypes.POINTER(wt.RECT))(ctypes.byref(rc))
        if hr != 0:
            return None, _hr_to_ax_err(hr)
        if name == "AXPosition":
            return (float(rc.left), float(rc.top)), 0
        return (float(rc.right - rc.left), float(rc.bottom - rc.top)), 0
    if name == "AXChildren":
        return _walker_children(el)
    if name == "AXParent":
        return _walker_parent(el)
    if name == "AXIdentifier":
        s, hr = _read_bstr_out(vcall(raw, 29, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)))
        if hr != 0:
            return None, _hr_to_ax_err(hr)
        return (s or None), (0 if s else _ERR_NO_VALUE)
    if name in ("AXMain", "AXFrontmost"):
        hwnd = window_number(el)
        if hwnd:
            return hwnd == int(_user32.GetForegroundWindow() or 0), 0
        return is_frontmost(pid_of(el)), 0
    if name in ("AXFocusedWindow", "AXMainWindow", "AXFocusedUIElement", "AXMenuBar", "AXExtrasMenuBar", "AXWindows"):
        return _app_attr_checked(WinApp(pid_of(el)), name)
    return None, _ERR_UNSUPPORTED


def attr_checked(el: Any, name: str) -> tuple[Any, int]:
    """(속성 값, AXError 호환 코드): 0=성공, -25205/-25212=진짜 부재/미지원, 그 밖=읽기 오류."""
    if attr is not _ORIG_ATTR:
        return attr(el, name), 0
    if isinstance(el, WinApp):
        return _app_attr_checked(el, name)
    if isinstance(el, WinScrollbar):
        return _scrollbar_attr_checked(el, name)
    if isinstance(el, WinElement):
        return _elem_attr_checked(el, name)
    return None, _ERR_UNSUPPORTED


def attr(el: Any, name: str) -> Any:
    val, err = attr_checked(el, name)
    return None if err else val


_ORIG_ATTR = attr


def steady_checked(el: Any, name: str) -> tuple[Any, int]:
    if steady is not _ORIG_STEADY:
        return steady(el, name), 0
    val, err = attr_checked(el, name)
    if err and err not in _REAL_MISSING:
        time.sleep(0.05)
        val, err = attr_checked(el, name)
    return val, err


def steady(el: Any, name: str) -> Any:
    val, err = steady_checked(el, name)
    return None if err else val


_ORIG_STEADY = steady


# --- RuntimeId 토큰 인코딩 · 복원 · 재식별 ---
def pack_runtime_token(top_hwnd: int, rid: tuple[int, ...]) -> str:
    return struct.pack(f"<QH{len(rid)}i", int(top_hwnd), len(rid), *rid).hex()


def unpack_runtime_token(hexstr: str) -> tuple[int, tuple[int, ...]] | None:
    try:
        raw = bytes.fromhex(hexstr)
    except ValueError:
        return None
    if len(raw) < 10:
        return None
    top_hwnd, count = struct.unpack_from("<QH", raw, 0)
    if count <= 0 or len(raw) != 10 + 4 * count:
        return None
    rid = struct.unpack_from(f"<{count}i", raw, 10)
    return int(top_hwnd), tuple(int(x) for x in rid)


def token(el: Any) -> str | None:
    if not HAS_TOKENS or not isinstance(el, WinElement):
        return None
    rid = el._ensure_rid()  # noqa: SLF001
    if not rid:
        return None
    top = _element_top_hwnd(el) or 0
    return pack_runtime_token(top, rid)


def from_token(hexstr: str) -> WinElement | None:
    if not HAS_TOKENS or not _IS_WIN:
        return None
    parsed = unpack_runtime_token(hexstr)
    if parsed is None:
        return None
    top_hwnd, rid = parsed
    uia = get_uia()
    if top_hwnd:
        if not _user32.IsWindow(top_hwnd):
            return None
        root = ctypes.c_void_p(0)
        hr = vcall(uia, 6, ctypes.c_long, wt.HWND, ctypes.POINTER(ctypes.c_void_p))(top_hwnd, ctypes.byref(root))
        if hr != 0 or not root.value:
            return None
    else:
        root = ctypes.c_void_p(0)
        hr = vcall(uia, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(root))
        if hr != 0 or not root.value:
            return None
    try:
        psa = _oleaut32.SafeArrayCreateVector(VT_I4, 0, len(rid))
        if not psa:
            return None
        data = ctypes.c_void_p(0)
        if _oleaut32.SafeArrayAccessData(psa, ctypes.byref(data)) != 0 or not data.value:
            _oleaut32.SafeArrayDestroy(psa)
            return None
        try:
            arr = ctypes.cast(data, ctypes.POINTER(ctypes.c_int32))
            for i, v in enumerate(rid):
                arr[i] = v
        finally:
            _oleaut32.SafeArrayUnaccessData(psa)
        var = VARIANT()
        var.vt = VT_ARRAY | VT_I4
        var.val.parray = psa
        cond = ctypes.c_void_p(0)
        try:
            hr_c = vcall(uia, 23, ctypes.c_long, ctypes.c_int, VARIANT, ctypes.POINTER(ctypes.c_void_p))(
                UIA_RUNTIME_ID, var, ctypes.byref(cond)
            )
        finally:
            _oleaut32.VariantClear(ctypes.byref(var))
        if hr_c != 0 or not cond.value:
            return None
        try:
            found = ctypes.c_void_p(0)
            hr_f = vcall(root, 5, ctypes.c_long, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
                TREESCOPE_SUBTREE, cond, ctypes.byref(found)
            )
            if hr_f != 0 or not found.value:
                return None
            eff = effective_pid(top_hwnd) if top_hwnd else None
            raw_top_pid = _hwnd_pid(top_hwnd) if top_hwnd else 0
            host = raw_top_pid if eff and raw_top_pid and raw_top_pid != eff else None
            return WinElement(found, top_hwnd=top_hwnd or None, runtime_id=rid, host_pid=host, owner_pid=eff or None)
        finally:
            release(cond)
    finally:
        release(root)


def _stale(reason: str) -> dict[str, Any]:
    return {"kind": "retained_object_stale", "reason": reason, "retryable": False}


def resolve(tok: str | None, pid: int, raw_role: str, native_id: str | None) -> WinElement | None:
    """저장한 RuntimeId 토큰으로 요소를 복원하고 pid · role · AutomationId 일치 여부를 검증한다."""
    if tok is None:
        return None
    el = from_token(tok)
    if el is None:
        raise CuopError("STALE_REF", "the element's recorded address is gone", details=_stale("dead"))
    raw = _raw_ptr(el)
    ct = ctypes.c_int(0)
    if vcall(raw, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(ct)) != 0:
        raise CuopError("STALE_REF", "the element's recorded address is dead", details=_stale("dead"))
    raw_pid_c = ctypes.c_int(0)
    hr_p = vcall(raw, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(raw_pid_c))
    eff_pid = _owner_pid(el)
    if hr_p != 0 or (eff_pid != pid and int(raw_pid_c.value) != pid):
        raise CuopError("STALE_REF", "the element now belongs to another process", details=_stale("pid"))
    ct_name = _CONTROL_TYPES.get(ct.value, (Role.GENERIC, "Custom", "AXGenericElement"))[1]
    if ct_name != raw_role.split("/", 1)[0]:
        raise CuopError("STALE_REF", f"the element's role changed to {ct_name}", details=_stale("role"))
    if native_id is not None:
        aid, hr_a = _read_bstr_out(vcall(raw, 29, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)))
        if hr_a != 0 or text(aid) != native_id:
            raise CuopError("STALE_REF", "the element's identifier changed", details=_stale("native_identifier"))
    return el


# --- 트리 읽기 (CacheRequest 일괄 수집) ---
@dataclass
class Walk:
    deadline: float
    max_depth: int
    count: int = 0
    complete: bool = True
    seen: set[str] = field(default_factory=lambda: set[str]())
    elements: list[Any] = field(default_factory=list)
    tokens: list[str | None] = field(default_factory=list)
    inferred: set[int] = field(default_factory=set)


def map_control_props(
    control_type: int,
    *,
    name: str | None = None,
    help_text: str | None = None,
    full_desc: str | None = None,
    automation_id: str | None = None,
    enabled: bool | None = True,
    focused: bool | None = False,
    focusable: bool | None = False,
    is_password: bool | None = False,
    is_offscreen: bool | None = False,
    is_required: bool | None = False,
    has_invoke: bool = False,
    has_toggle: bool = False,
    toggle_state: int | None = None,
    has_value: bool = False,
    val_str: str | None = None,
    val_ro: bool | None = None,
    has_range: bool = False,
    range_val: float | None = None,
    range_ro: bool | None = None,
    has_sel_item: bool = False,
    is_selected: bool | None = None,
    has_expand: bool = False,
    exp_state: int | None = None,
    has_scroll: bool = False,
    scroll_h: bool = False,
    scroll_v: bool = False,
    has_scroll_item: bool = False,
    has_window: bool = False,
    win_modal: bool = False,
    has_legacy: bool = False,
    legacy_action: str | None = None,
) -> tuple[Role, str, str | None, str | None, str | None, frozenset[State], list[str], bool]:
    """UIA 속성 묶음을 CUOP (role, raw_role, name, value, description, states, caps, is_ref)로 매핑한다."""
    role, uia_name, _ = _CONTROL_TYPES.get(control_type, (Role.GENERIC, "Custom", "AXGenericElement"))
    raw_role = uia_name

    if control_type == 50030 and has_value and not val_ro:
        role = Role.TEXTBOX
    elif control_type == 50032 and win_modal:
        role = Role.DIALOG
        raw_role = "Window/Dialog"
    elif control_type == 50033 and has_scroll and (scroll_h or scroll_v):
        role = Role.SCROLLAREA
    elif control_type == 50000 and has_toggle:
        raw_role = "Button/Toggle"

    states: set[State] = set()
    if enabled is False:
        states.add(State.DISABLED)
    if focused is True:
        states.add(State.FOCUSED)
    if is_password is True:
        states.add(State.SECURE)
    if is_offscreen is True:
        states.add(State.OFFSCREEN)
    if is_required is True:
        states.add(State.REQUIRED)
    if has_toggle:
        if toggle_state == 1:
            states.add(State.PRESSED if raw_role == "Button/Toggle" else State.CHECKED)
        elif toggle_state == 2:
            states.add(State.INDETERMINATE)
    if has_sel_item and is_selected is True:
        states.add(State.SELECTED)
    if has_expand:
        if exp_state in (1, 2):
            states.add(State.EXPANDED)
        elif exp_state == 0:
            states.add(State.COLLAPSED)
    if (has_value and val_ro is True) or (has_range and range_ro is True):
        states.add(State.READONLY)
    if has_window and win_modal:
        states.add(State.MODAL)

    clean_name = text(name)
    desc_parts = [p for p in (text(help_text), text(full_desc)) if p and p != clean_name]
    desc = " · ".join(dict.fromkeys(desc_parts)) or None

    val: str | None = None
    if State.SECURE not in states:
        if has_value and val_str is not None and role not in (Role.CHECKBOX, Role.SWITCH, Role.RADIO, Role.TAB):
            val = value_text(val_str)
        elif has_range and range_val is not None:
            val = value_text(range_val)
    if role is Role.TEXT and not clean_name and val is not None:
        clean_name, val = val, None

    caps: list[str] = []
    if has_invoke or has_toggle or has_sel_item or (has_legacy and bool(text(legacy_action))):
        caps.append("Click")
        if role in (Role.CHECKBOX, Role.SWITCH, Role.RADIO) or raw_role == "Button/Toggle":
            caps.append("Toggle")
    if (has_value and not val_ro) or (has_range and not range_ro):
        caps.append("SetValue")
    if focusable and role in TEXT_ROLES:
        caps.append("SetFocus")
    if has_scroll_item:
        caps.append("ScrollTo")
    if has_scroll and (scroll_h or scroll_v):
        caps.append("Scroll")
    if has_expand and exp_state != 3:
        caps.extend(("Expand", "Collapse"))
    if role in (Role.COMBOBOX, Role.LISTBOX, Role.LIST, Role.TABLE, Role.TREE):
        caps.append("Select")

    is_ref = role in INTERACTIVE or "Click" in caps or "SetValue" in caps
    del automation_id
    return role, raw_role, clean_name, val, (desc if role is not Role.TEXT else None), frozenset(states), caps, is_ref


def _transparent(role: Role, name: str | None, value: str | None, native: str | None, caps: list[str]) -> bool:
    return role in (Role.GROUP, Role.GENERIC) and not (
        name or value or native or set(caps) - {"ScrollTo", "RightClick"}
    )


def _cached_children(
    ptr: int, *, top_hwnd: int | None, host_pid: int | None, owner_pid: int | None
) -> list[WinElement]:
    arr = ctypes.c_void_p(0)
    hr = vcall(ptr, 19, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(arr))
    if hr != 0 or not arr.value:
        return []
    out: list[WinElement] = []
    try:
        length = ctypes.c_int(0)
        if vcall(arr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(ctypes.byref(length)) != 0:
            return []
        get_el = vcall(arr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
        for i in range(length.value):
            child = ctypes.c_void_p(0)
            if get_el(i, ctypes.byref(child)) == 0 and child.value:
                out.append(WinElement(child, top_hwnd=top_hwnd, host_pid=host_pid, owner_pid=owner_pid))
    finally:
        release(arr)
    return out


def _build_updated_cache(el: WinElement, *, with_children: bool) -> WinElement | None:
    req = _get_cache_request(with_children)
    updated = ctypes.c_void_p(0)
    hr = vcall(el, 9, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(req, ctypes.byref(updated))
    if hr != 0 or not updated.value:
        return None
    return WinElement(
        updated,
        top_hwnd=el.top_hwnd,
        runtime_id=el.runtime_id,
        host_pid=el.host_pid,
        owner_pid=el.owner_pid,
    )


def read_tree(root: Any, *, max_depth: int = 10, timeout_ms: int = 3000) -> tuple[UIElementNode, Walk]:
    """root부터 UIA 트리를 전위 순회해 정규화된 `UIElementNode`와 `Walk`를 돌려준다."""
    if not is_ax_element(root):
        raise CuopError("ELEMENT_NOT_FOUND", "accessibility root is not a valid UIA element")
    walk = Walk(deadline=time.monotonic() + timeout_ms / 1000, max_depth=max_depth)
    set_timeout(min(1.5, max(0.05, timeout_ms / 1000)))
    if isinstance(root, WinApp):
        app = app_by_pid(root.pid)
        walk.count = 1
        walk.elements.append(root)
        walk.tokens.append(None)
        kids_el: list[WinElement] = []
        if _is_explorer_pid(root.pid):
            tray = _shell_tray_el(root.pid)
            if tray is not None:
                kids_el.append(tray)
        else:
            kids_el = [w.el for w in app_windows(root.pid) if isinstance(w.el, WinElement)]
        children: list[UIElementNode] = []
        for kel in kids_el:
            if time.monotonic() > walk.deadline or walk.count >= MAX_NODES:
                walk.complete = False
                break
            cached = _build_updated_cache(kel, with_children=max_depth > 0)
            if cached is None:
                walk.complete = False
                continue
            allowed_pids = {root.pid} | ({kel.host_pid} if kel.host_pid else set())
            node = _walk_cached(cached, 1, walk, 1, allowed_pids=allowed_pids, has_children_cached=max_depth > 0)
            if node is not None:
                children.append(node)
        app_node = UIElementNode(
            id="#0",
            role=Role.APPLICATION,
            raw_role="Application",
            name=app.name if app else str(root.pid),
            children=children,
            truncated=not walk.complete,
        )
        return app_node, walk

    assert isinstance(root, WinElement)
    root_err, expected_pid = _owner_pid_checked(root)
    if root_err != 0 or expected_pid is None:
        raise CuopError("INTERNAL", f"could not verify accessibility root owner (AXError {root_err})")
    top = _element_top_hwnd(root)
    allowed_pids = {expected_pid}
    if root.host_pid:
        allowed_pids.add(root.host_pid)
    if top and _hwnd_class(top) == "ApplicationFrameWindow":
        allowed_pids.add(_hwnd_pid(top))
    cached_root = _build_updated_cache(root, with_children=True)
    if cached_root is None:
        raise CuopError("ELEMENT_NOT_FOUND", "could not read UIA element properties")
    node = _walk_cached(cached_root, 0, walk, 0, allowed_pids=allowed_pids, has_children_cached=True)
    assert node is not None
    return node, walk


def _cached_bounds(ptr: int) -> Bounds | None:
    rc = wt.RECT()
    if vcall(ptr, 75, ctypes.c_long, ctypes.POINTER(wt.RECT))(ctypes.byref(rc)) != 0:
        return None
    w = int(rc.right - rc.left)
    h = int(rc.bottom - rc.top)
    if w == 0 and h == 0 and rc.left == 0 and rc.top == 0:
        return None
    return Bounds(x=int(rc.left), y=int(rc.top), w=w, h=h)


def _walk_cached(
    el: WinElement,
    depth: int,
    w: Walk,
    physical: int,
    *,
    allowed_pids: set[int],
    has_children_cached: bool,
) -> UIElementNode | None:
    ptr = _raw_ptr(el)
    if not ptr:
        return None
    ct_val = _cached_prop(ptr, UIA_CONTROL_TYPE)
    ct = int(ct_val) if isinstance(ct_val, int) else 50025
    pid_val = _cached_prop(ptr, UIA_PROCESS_ID)
    if isinstance(pid_val, int) and pid_val > 0 and allowed_pids and pid_val not in allowed_pids:
        return None

    rid = _cached_prop(ptr, UIA_RUNTIME_ID)
    if isinstance(rid, tuple) and rid:
        el.runtime_id = rid
    tok = token(el)
    if tok is not None and tok in w.seen:
        return None
    if tok is not None:
        w.seen.add(tok)

    name_raw = _cached_prop(ptr, UIA_NAME)
    help_raw = _cached_prop(ptr, UIA_HELP_TEXT)
    full_desc_raw = _cached_prop(ptr, UIA_FULL_DESCRIPTION)
    auto_id_raw = _cached_prop(ptr, UIA_AUTOMATION_ID)
    enabled_raw = _cached_prop(ptr, UIA_IS_ENABLED)
    focused_raw = _cached_prop(ptr, UIA_HAS_KEYBOARD_FOCUS)
    focusable_raw = _cached_prop(ptr, UIA_IS_KEYBOARD_FOCUSABLE)
    password_raw = _cached_prop(ptr, UIA_IS_PASSWORD)
    offscreen_raw = _cached_prop(ptr, UIA_IS_OFFSCREEN)
    required_raw = _cached_prop(ptr, UIA_IS_REQUIRED_FOR_FORM)

    has_invoke = bool(_cached_prop(ptr, UIA_IS_INVOKE_AVAIL))
    has_toggle = bool(_cached_prop(ptr, UIA_IS_TOGGLE_AVAIL))
    toggle_state = _cached_prop(ptr, UIA_TOGGLE_STATE) if has_toggle else None
    has_value = bool(_cached_prop(ptr, UIA_IS_VALUE_AVAIL))
    val_str = _cached_prop(ptr, UIA_VALUE_VALUE) if has_value else None
    val_ro = _cached_prop(ptr, UIA_VALUE_IS_READONLY) if has_value else None
    has_range = bool(_cached_prop(ptr, UIA_IS_RANGE_VALUE_AVAIL))
    range_val = _cached_prop(ptr, UIA_RANGE_VALUE) if has_range else None
    range_ro = _cached_prop(ptr, UIA_RANGE_IS_READONLY) if has_range else None
    has_sel_item = bool(_cached_prop(ptr, UIA_IS_SELECTION_ITEM_AVAIL))
    is_selected = _cached_prop(ptr, UIA_SELECTION_ITEM_IS_SELECTED) if has_sel_item else None
    has_expand = bool(_cached_prop(ptr, UIA_IS_EXPAND_COLLAPSE_AVAIL))
    exp_state = _cached_prop(ptr, UIA_EXPAND_COLLAPSE_STATE) if has_expand else None
    has_scroll = bool(_cached_prop(ptr, UIA_IS_SCROLL_AVAIL))
    scroll_h = bool(_cached_prop(ptr, UIA_SCROLL_H_SCROLLABLE)) if has_scroll else False
    scroll_v = bool(_cached_prop(ptr, UIA_SCROLL_V_SCROLLABLE)) if has_scroll else False
    has_scroll_item = bool(_cached_prop(ptr, UIA_IS_SCROLL_ITEM_AVAIL))
    has_window = bool(_cached_prop(ptr, UIA_IS_WINDOW_AVAIL))
    win_modal = bool(_cached_prop(ptr, UIA_WINDOW_IS_MODAL)) if has_window else False
    has_legacy = bool(_cached_prop(ptr, UIA_IS_LEGACY_AVAIL))
    legacy_action = _cached_prop(ptr, UIA_LEGACY_DEFAULT_ACTION) if has_legacy else None

    role, raw_role, clean_name, val, desc, states, caps, is_ref = map_control_props(
        ct,
        name=name_raw if isinstance(name_raw, str) else None,
        help_text=help_raw if isinstance(help_raw, str) else None,
        full_desc=full_desc_raw if isinstance(full_desc_raw, str) else None,
        automation_id=auto_id_raw if isinstance(auto_id_raw, str) else None,
        enabled=enabled_raw if isinstance(enabled_raw, bool) else True,
        focused=focused_raw if isinstance(focused_raw, bool) else False,
        focusable=focusable_raw if isinstance(focusable_raw, bool) else False,
        is_password=password_raw if isinstance(password_raw, bool) else False,
        is_offscreen=offscreen_raw if isinstance(offscreen_raw, bool) else False,
        is_required=required_raw if isinstance(required_raw, bool) else False,
        has_invoke=has_invoke,
        has_toggle=has_toggle,
        toggle_state=toggle_state if isinstance(toggle_state, int) else None,
        has_value=has_value,
        val_str=val_str if isinstance(val_str, str) else None,
        val_ro=val_ro if isinstance(val_ro, bool) else None,
        has_range=has_range,
        range_val=float(range_val) if isinstance(range_val, int | float) else None,
        range_ro=range_ro if isinstance(range_ro, bool) else None,
        has_sel_item=has_sel_item,
        is_selected=is_selected if isinstance(is_selected, bool) else None,
        has_expand=has_expand,
        exp_state=exp_state if isinstance(exp_state, int) else None,
        has_scroll=has_scroll,
        scroll_h=scroll_h,
        scroll_v=scroll_v,
        has_scroll_item=has_scroll_item,
        has_window=has_window,
        win_modal=win_modal,
        has_legacy=has_legacy,
        legacy_action=legacy_action if isinstance(legacy_action, str) else None,
    )
    native = text(auto_id_raw)
    bounds = _cached_bounds(ptr)

    w.count += 1
    idx = len(w.elements)
    w.elements.append(el)
    w.tokens.append(tok)

    logical = depth if _transparent(role, clean_name, val, native, caps) else depth + 1
    children: list[UIElementNode] = []
    truncated = False
    count: int | None = None

    if has_children_cached:
        raw_kids = _cached_children(ptr, top_hwnd=el.top_hwnd, host_pid=el.host_pid, owner_pid=el.owner_pid)
        if raw_kids and (logical > w.max_depth or physical >= MAX_PHYSICAL):
            count = len(raw_kids)
            raw_kids = []
    elif logical > w.max_depth or physical >= MAX_PHYSICAL:
        raw_kids = []
        if time.monotonic() <= w.deadline:
            c = _count_children(el, allowed_pids)
            if c > 0:
                count = c
        else:
            truncated, w.complete = True, False
    else:
        refreshed = _build_updated_cache(el, with_children=True)
        raw_kids = (
            _cached_children(_raw_ptr(refreshed), top_hwnd=el.top_hwnd, host_pid=el.host_pid, owner_pid=el.owner_pid)
            if refreshed is not None
            else []
        )

    for child in raw_kids:
        if time.monotonic() > w.deadline or w.count >= MAX_NODES:
            truncated, w.complete = True, False
            break
        if (
            node := _walk_cached(
                child,
                logical,
                w,
                physical + 1,
                allowed_pids=allowed_pids,
                has_children_cached=False,
            )
        ) is not None:
            children.append(node)

    return UIElementNode(
        id=f"#{idx}",
        role=role,
        raw_role=raw_role,
        name=clean_name,
        value=val,
        description=desc,
        bounds=bounds,
        states=states,
        children=children,
        ref=is_ref,
        actions=tuple(caps),
        native_id=native,
        children_count=count,
        truncated=truncated,
    )
