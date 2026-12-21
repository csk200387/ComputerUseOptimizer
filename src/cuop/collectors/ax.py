# pyright: basic
# pyright: reportAttributeAccessIssue=false
"""macOS AX 어댑터 — desktop CLI(agent-desktop parity)용 트리 읽기 · 요소 재식별.

기존 collectors/macos.py(비교 실험 MCP 서버용)와 달리 명령마다 새 프로세스에서 돌아도 같은 요소를 되찾는다:
요소마다 AX 원격 토큰(비공개 `_AXUIElementRemoteTokenCreate`)을 만들어 refmap에 저장하고 다음 프로세스가
`_AXUIElementCreateWithRemoteToken`으로 복원한다(DECISIONS D3). 토큰 = pid + 요소 id라 같은 요소면 같은 바이트.
"""

import ctypes
import os
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import objc
from AppKit import NSRunningApplication
from ApplicationServices import (
    AXIsProcessTrusted,
    AXUIElementCopyActionNames,
    AXUIElementCopyAttributeNames,
    AXUIElementCopyAttributeValue,
    AXUIElementCopyMultipleAttributeValues,
    AXUIElementCopyParameterizedAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementCreateSystemWide,
    AXUIElementGetPid,
    AXUIElementGetTypeID,
    AXUIElementIsAttributeSettable,
    AXUIElementSetAttributeValue,
    AXUIElementSetMessagingTimeout,
    AXValueCreate,
    AXValueGetType,
    AXValueGetValue,
    AXValueRef,
    kAXValueAXErrorType,
    kAXValueCFRangeType,
    kAXValueCGPointType,
    kAXValueCGSizeType,
)
from Quartz import (
    CGWindowListCopyWindowInfo,
    kCGNullWindowID,
    kCGWindowListExcludeDesktopElements,
    kCGWindowListOptionAll,
    kCGWindowListOptionOnScreenOnly,
)

from cuop.desktop.errors import CuopError
from cuop.schema import Bounds, Role, State, UIElementNode

_AX = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
try:
    _AX._AXUIElementRemoteTokenCreate.restype = ctypes.c_void_p
    _AX._AXUIElementRemoteTokenCreate.argtypes = [ctypes.c_void_p]
    _AX._AXUIElementCreateWithRemoteToken.restype = ctypes.c_void_p
    _AX._AXUIElementCreateWithRemoteToken.argtypes = [ctypes.c_void_p]
    HAS_TOKENS = True
except AttributeError:  # 비공개 API가 사라진 macOS — capture proof 경로만 남는다
    HAS_TOKENS = False
_AX._AXUIElementGetWindow.restype = ctypes.c_int32
_AX._AXUIElementGetWindow.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
_LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib")

ATTRS = (
    "AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXValue", "AXHelp", "AXPlaceholderValue",
    "AXEnabled", "AXFocused", "AXSelected", "AXExpanded", "AXPosition", "AXSize", "AXIdentifier",
    "AXDOMIdentifier", "AXRequired", "AXChildren",
)  # fmt: skip
MAX_NODES = 20000  # ponytail: 고정 상한 — 넘으면 truncated, 더 큰 트리는 --root로
PRIVATE_MENUS = frozenset(
    {"최근 사용 열기", "서비스", "공유", "Open Recent", "Services", "Share"}
)  # 하위 = 사용자 데이터

ROLES: dict[str, Role] = {
    "AXApplication": Role.APPLICATION, "AXButton": Role.BUTTON, "AXMenuButton": Role.MENUBUTTON,
    "AXTextField": Role.TEXTBOX, "AXTextArea": Role.TEXTBOX, "AXSearchField": Role.TEXTBOX,
    "AXSecureTextField": Role.TEXTBOX, "AXCheckBox": Role.CHECKBOX, "AXSwitch": Role.SWITCH, "AXToggle": Role.SWITCH,
    "AXLink": Role.LINK, "AXMenuItem": Role.MENUITEM, "AXMenuBarItem": Role.MENUITEM, "AXRadioButton": Role.RADIO,
    "AXTab": Role.TAB, "AXTabGroup": Role.TABLIST, "AXSlider": Role.SLIDER, "AXValueIndicator": Role.HANDLE,
    "AXComboBox": Role.COMBOBOX, "AXPopUpButton": Role.COMBOBOX, "AXOutlineRow": Role.TREEITEM, "AXRow": Role.ROW,
    "AXCell": Role.CELL, "AXColumn": Role.COLUMN, "AXWindow": Role.WINDOW, "AXSheet": Role.SHEET,
    "AXDialog": Role.DIALOG, "AXGroup": Role.GROUP, "AXGenericElement": Role.GROUP, "AXSplitGroup": Role.GROUP,
    "AXRadioGroup": Role.RADIOGROUP, "AXToolbar": Role.TOOLBAR, "AXStaticText": Role.TEXT, "AXImage": Role.IMAGE,
    "AXTable": Role.TABLE, "AXList": Role.LIST, "AXOutline": Role.TREE, "AXScrollArea": Role.SCROLLAREA,
    "AXScrollBar": Role.SCROLLBAR, "AXSplitter": Role.SPLITTER, "AXSeparator": Role.SEPARATOR, "AXMenu": Role.MENU,
    "AXMenuBar": Role.MENUBAR, "AXIncrementor": Role.INCREMENTOR, "AXStepper": Role.INCREMENTOR,
    "AXDisclosureTriangle": Role.DISCLOSURE, "AXProgressIndicator": Role.PROGRESSBAR,
    "AXBusyIndicator": Role.PROGRESSBAR, "AXColorWell": Role.COLORWELL, "AXWebArea": Role.WEBAREA,
    "AXBrowser": Role.BROWSER, "AXGrid": Role.GRID, "AXHandle": Role.HANDLE, "AXPopover": Role.POPOVER,
    "AXDockItem": Role.DOCKITEM, "AXRuler": Role.RULER, "AXRulerMarker": Role.RULERMARKER,
    "AXTimeField": Role.TIMEFIELD, "AXDateField": Role.DATEFIELD, "AXHelpTag": Role.HELPTAG, "AXMatte": Role.MATTE,
    "AXDrawer": Role.DRAWER, "AXLayoutArea": Role.LAYOUTITEM, "AXLayoutItem": Role.LAYOUTITEM,
    "AXLevelIndicator": Role.LEVELINDICATOR, "AXRelevanceIndicator": Role.RELEVANCEINDICATOR,
    "AXDocument": Role.DOCUMENT, "AXPage": Role.PAGE, "AXHeading": Role.HEADING, "AXParagraph": Role.PARAGRAPH,
    "AXStatus": Role.STATUS, "AXToolTip": Role.TOOLTIP,
}  # fmt: skip
SUBROLES: dict[str, Role] = {
    "AXApplicationAlert": Role.ALERT, "AXApplicationAlertDialog": Role.ALERTDIALOG,
    "AXApplicationDialog": Role.DIALOG, "AXApplicationLog": Role.LOG, "AXApplicationMarquee": Role.MARQUEE,
    "AXApplicationStatus": Role.STATUS, "AXApplicationTimer": Role.TIMER, "AXDocumentArticle": Role.ARTICLE,
    "AXDocumentMath": Role.MATH, "AXDocumentNote": Role.NOTE, "AXDocumentRegion": Role.REGION,
    "AXLandmarkBanner": Role.BANNER, "AXLandmarkComplementary": Role.COMPLEMENTARY,
    "AXLandmarkContentInfo": Role.CONTENTINFO, "AXLandmarkForm": Role.FORM, "AXLandmarkMain": Role.MAIN,
    "AXLandmarkNavigation": Role.NAVIGATION, "AXLandmarkSearch": Role.SEARCH, "AXDefinition": Role.DEFINITION,
    "AXTerm": Role.TERM, "AXTabPanel": Role.TABPANEL, "AXUserInterfaceTooltip": Role.TOOLTIP,
    "AXOutlineRow": Role.TREEITEM, "AXTableRow": Role.ROW, "AXDialog": Role.DIALOG, "AXSystemDialog": Role.DIALOG,
    "AXToggle": Role.SWITCH, "AXSwitch": Role.SWITCH, "AXContentList": Role.LIST, "AXDefinitionList": Role.LIST,
    "AXDescriptionList": Role.LIST, "AXSeparatorDockItem": Role.SEPARATOR, "AXTabButton": Role.TAB,
}  # fmt: skip
WINDOW_BUTTONS = {
    "AXCloseButton": "Close", "AXMinimizeButton": "Minimize", "AXZoomButton": "Zoom",
    "AXFullScreenButton": "Full Screen",
}  # fmt: skip
# agent-desktop INTERACTIVE_ROLES (+ scrollarea · disclosure: scroll · expand에 ref가 필요)
INTERACTIVE = frozenset({
    Role.BUTTON, Role.CELL, Role.CHECKBOX, Role.COLORWELL, Role.COMBOBOX, Role.DOCKITEM, Role.INCREMENTOR,
    Role.LINK, Role.LISTBOX, Role.MENUBUTTON, Role.MENUITEM, Role.OPTION, Role.RADIO, Role.SLIDER, Role.SWITCH,
    Role.TAB, Role.TEXTBOX, Role.TREEITEM, Role.SCROLLAREA, Role.DISCLOSURE, Role.DATEFIELD, Role.TIMEFIELD,
})  # fmt: skip
PRIMARY = ("AXPress", "AXOpen", "AXConfirm")
EXPANDABLE = frozenset({Role.COMBOBOX, Role.DISCLOSURE, Role.TREEITEM, Role.ROW, Role.MENUBUTTON, Role.CELL})
TEXT_ROLES = frozenset({Role.TEXTBOX, Role.COMBOBOX, Role.DATEFIELD, Role.TIMEFIELD})
# 액션 이름(AXPress 등)을 읽을 가치가 있는 role — 그 밖의 노드는 IPC를 아끼려 건너뛴다
ACTION_PROBE = INTERACTIVE | {Role.ROW, Role.IMAGE, Role.TEXT, Role.GROUP, Role.LISTITEM, Role.HEADING, Role.TABLIST}


def plain(s: str) -> str:
    return "".join(ch for ch in s if unicodedata.category(ch) != "Cf")


_REAL_MISSING = frozenset({-25205, -25212})  # kAXErrorAttributeUnsupported · kAXErrorNoValue


def ax_error(v: Any) -> int | None:
    """AXValueRef가 kAXValueAXErrorType이면 정수 오류 코드를 돌려준다(아니면 None)."""
    if isinstance(v, AXValueRef) and AXValueGetType(v) == kAXValueAXErrorType:
        ok, code = AXValueGetValue(v, kAXValueAXErrorType, None)
        return int(code) if ok else -25200
    return None


def decode(v: Any) -> Any:
    """AXValueRef: 누락 속성(에러 값)은 None, CGPoint/CGSize는 튜플."""
    if not isinstance(v, AXValueRef):
        return v
    kind = AXValueGetType(v)
    if kind not in (kAXValueCGPointType, kAXValueCGSizeType):
        return None
    _, p = AXValueGetValue(v, kind, None)
    return (p.x, p.y) if kind == kAXValueCGPointType else (p.width, p.height)


def attr_checked(el: Any, name: str) -> tuple[Any, int]:
    """(속성 값, AXError 코드): 0=성공, -25205/-25212=진짜 없음/미지원, 그 밖=읽기 오류."""
    if attr is not _ORIG_ATTR:
        return attr(el, name), 0
    err, v = AXUIElementCopyAttributeValue(el, name, None)
    return (None, int(err)) if err else (decode(v), 0)


def attr(el: Any, name: str) -> Any:
    err, v = AXUIElementCopyAttributeValue(el, name, None)
    return None if err else decode(v)


_ORIG_ATTR = attr


def steady_checked(el: Any, name: str) -> tuple[Any, int]:
    """attr_checked와 같지만 '없음'이 아닌 읽기 실패(-25204 등)는 한 번 더 읽어 (값, AXError)를 돌려준다."""
    if steady is not _ORIG_STEADY:
        return steady(el, name), 0
    val, err = attr_checked(el, name)
    if err and err not in _REAL_MISSING:
        time.sleep(0.05)
        val, err = attr_checked(el, name)
    return val, err


def steady(el: Any, name: str) -> Any:
    """attr와 같지만 '없음'이 아닌 읽기 실패(-25204 응답 없음 등)는 한 번 더 읽는다 — 키를 어디로 보낼지 같은 판정용."""
    err, v = AXUIElementCopyAttributeValue(el, name, None)
    if err and err not in (-25205, -25212):  # 속성 미지원 · 값 없음
        time.sleep(0.05)
        err, v = AXUIElementCopyAttributeValue(el, name, None)
    return None if err else decode(v)


_ORIG_STEADY = steady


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


# --- 토큰 · 창 번호 ---
_CF = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_CF.CFRelease.argtypes = [ctypes.c_void_p]
_CF.CFGetTypeID.argtypes = [ctypes.c_void_p]
_CF.CFGetTypeID.restype = ctypes.c_ulong
_AX_TYPE_ID = int(AXUIElementGetTypeID())


def is_ax_element(el: Any) -> bool:
    """el이 실제 AXUIElementRef인지 CFTypeID로 검증한다 — NSArray · bool · None 전달 시 ObjC abort 방지."""
    if el is None:
        return False
    try:
        ptr = objc.pyobjc_id(el)
    except TypeError, ValueError:
        return False
    return bool(ptr) and int(_CF.CFGetTypeID(ptr)) == _AX_TYPE_ID


def _owned(ptr: int) -> Any:
    """Create 함수가 돌려준 +1 참조 → PyObjC 프록시(자기 참조를 잡는다)를 만들고 원래 참조는 놓는다."""
    obj = objc.objc_object(c_void_p=ptr)
    _CF.CFRelease(ptr)
    return obj


def token(el: Any) -> str | None:
    if not HAS_TOKENS or not is_ax_element(el):
        return None
    ptr = _AX._AXUIElementRemoteTokenCreate(objc.pyobjc_id(el))
    return bytes(_owned(ptr)).hex() if ptr else None


def from_token(hexstr: str) -> Any:
    if not HAS_TOKENS:
        return None
    from Foundation import NSData

    raw = bytes.fromhex(hexstr)
    data = NSData.dataWithBytes_length_(raw, len(raw))  # 호출이 끝날 때까지 살아 있게 변수로 잡는다
    ptr = _AX._AXUIElementCreateWithRemoteToken(objc.pyobjc_id(data))
    return _owned(ptr) if ptr else None


class _BSDInfo(ctypes.Structure):  # struct proc_bsdinfo (sys/proc_info.h) — 시작 시각만 쓴다
    _fields_ = [("pad", ctypes.c_uint32 * 30), ("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64)]


def process_start(pid: int) -> int | None:
    """프로세스 세대 토큰(시작 시각 ms) — 재사용된 pid가 다른 앱을 가리키지 않게."""
    info = _BSDInfo()
    n = _LIBPROC.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))  # PROC_PIDTBSDINFO
    return info.start_sec * 1000 + info.start_usec // 1000 if n == ctypes.sizeof(info) else None


def window_number(el: Any) -> int | None:
    if not is_ax_element(el):
        return None
    wid = ctypes.c_uint32(0)
    return wid.value if _AX._AXUIElementGetWindow(objc.pyobjc_id(el), ctypes.byref(wid)) == 0 and wid.value else None


def pid_of(el: Any) -> int:
    return int(AXUIElementGetPid(el, None)[1])


def _owner_pid_checked(el: Any) -> tuple[int, int | None]:
    if _owner_pid is not _ORIG_OWNER_PID:
        p = _owner_pid(el)
        return (0, int(p)) if p is not None else (-25204, None)
    try:
        err, p = AXUIElementGetPid(el, None)
    except TypeError, ValueError:
        return -25204, None
    return int(err), (int(p) if not err and p is not None else None)


def _owner_pid(el: Any) -> int | None:
    try:
        err, p = AXUIElementGetPid(el, None)
    except TypeError, ValueError:
        return None
    return int(p) if not err and p is not None else None


_ORIG_OWNER_PID = _owner_pid


def trusted() -> bool:
    return bool(AXIsProcessTrusted())


def screen_recording() -> bool:
    """권한 창을 띄우지 않고 확인만 한다."""
    from Quartz import CGPreflightScreenCaptureAccess

    return bool(CGPreflightScreenCaptureAccess())


def displays() -> list[dict[str, Any]]:
    """주 디스플레이 먼저. scale = 기기 픽셀 / point (Retina 2.0)."""
    from Quartz import (
        CGDisplayBounds,
        CGDisplayCopyDisplayMode,
        CGDisplayModeGetPixelWidth,
        CGGetActiveDisplayList,
        CGMainDisplayID,
    )

    _, ids, _ = CGGetActiveDisplayList(16, None, None)
    main = CGMainDisplayID()
    rows = []
    for d in sorted(ids or (), key=lambda d: d != main):
        r = CGDisplayBounds(d)
        mode = CGDisplayCopyDisplayMode(d)
        sc = CGDisplayModeGetPixelWidth(mode) / r.size.width if mode and r.size.width else 1.0
        rows.append({
            "id": int(d), "is_primary": d == main, "scale": round(sc, 2),
            "bounds": {"x": round(r.origin.x), "y": round(r.origin.y),
                       "width": round(r.size.width), "height": round(r.size.height)},
        })  # fmt: skip
    return rows


def set_timeout(seconds: float) -> None:
    AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), seconds)


# --- 앱 · 창 목록 ---
@dataclass
class App:
    pid: int
    name: str
    bundle_id: str | None
    policy: int  # 0 regular · 1 accessory · 2 prohibited
    path: str | None
    executable: str | None

    @property
    def presentation(self) -> str | None:
        return {0: "foreground", 1: "background"}.get(self.policy)

    def matches(self, query: str) -> bool:
        q = query.strip().lower()
        names = {self.name, self.bundle_id or "", (self.bundle_id or "").rsplit(".", 1)[-1], self.executable or ""}
        if self.path:
            names.add(Path(self.path).stem)
        return q in {n.lower() for n in names if n}


def all_pids() -> list[int]:
    n = _LIBPROC.proc_listallpids(None, 0)
    buf = (ctypes.c_int * (n + 64))()
    got = _LIBPROC.proc_listallpids(buf, ctypes.sizeof(buf))
    return [p for p in buf[:got] if p > 0]


def running_apps() -> list[App]:
    """LaunchServices에 등록된 GUI 앱(regular · accessory). NSWorkspace 목록은 런루프 없는 프로세스에서 갱신되지
    않아(CLAUDE.md §5) pid마다 NSRunningApplication을 새로 묻는다."""
    out: list[App] = []
    for pid in all_pids():
        ra = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if ra is None or ra.isTerminated():
            continue
        policy = int(ra.activationPolicy())
        url, exe = ra.bundleURL(), ra.executableURL()
        out.append(
            App(
                pid=pid,
                name=str(ra.localizedName() or (exe.lastPathComponent() if exe else pid)),
                bundle_id=str(ra.bundleIdentifier()) if ra.bundleIdentifier() else None,
                policy=policy,
                path=str(url.path()) if url else None,
                executable=str(exe.lastPathComponent()) if exe else None,
            )
        )
    return sorted(out, key=lambda a: (a.policy, a.name.lower(), a.pid))


def _permitted(pid: int) -> bool:
    try:
        allowed(pid)
    except CuopError:
        return False
    return True


def find_app(query: str) -> App:
    # 허용 목록 밖의 앱은 후보에도 넣지 않는다 — AMBIGUOUS_TARGET 후보 이름 · 창 제목으로 새지 않게(Codex 리뷰)
    hits = [a for a in running_apps() if a.matches(query) and _permitted(a.pid)]
    if not hits:
        raise CuopError("APP_NOT_FOUND", f"no running application matches {query!r}", details={"app": query})
    regular = [a for a in hits if a.policy == 0] or hits
    if len(regular) > 1 and len({a.bundle_id for a in regular}) == 1:
        return min(
            regular, key=lambda a: a.pid
        )  # ponytail: 같은 앱 여러 인스턴스 → 가장 오래된 것, --window-id로 고른다
    if len(regular) > 1:
        raise CuopError(
            "AMBIGUOUS_TARGET",
            f"{len(regular)} applications match {query!r}",
            details={"candidates": [{"name": a.name, "pid": a.pid, "bundle_id": a.bundle_id} for a in regular]},
        )
    return regular[0]


def app_by_pid(pid: int) -> App | None:
    return next((a for a in running_apps() if a.pid == pid), None)


WINDOW_LAYERS = (0, 3, 8)  # 일반 창(0) · 떠 있는 보조 창(3) · 모달 패널(8)


def cg_windows_checked(on_screen: bool = False) -> tuple[list[dict[str, Any]], bool]:
    """CG 창 목록과 조회 성공 여부를 함께 돌려준다(None 반환은 빈 창 목록이 아닌 조회 실패)."""
    opts = (
        kCGWindowListOptionOnScreenOnly if on_screen else kCGWindowListOptionAll
    ) | kCGWindowListExcludeDesktopElements
    # 일반 창(0) + 모달 패널(8, kCGModalPanelWindowLevel): 샌드박스 앱(Word)의 열기 · 저장 패널은 레이어 8이라 빠지면
    # AX에는 있는데 '화면에 없음'이 되어 window_id · 캡처 · 기본 창 선택이 모두 못 찾았다(CODEX_CU 시험 run 65334bc1)
    raw = CGWindowListCopyWindowInfo(opts, kCGNullWindowID)
    if raw is None:
        return [], False
    return [dict(w) for w in raw if w.get("kCGWindowLayer") in WINDOW_LAYERS], True


def cg_windows(on_screen: bool = False) -> list[dict[str, Any]]:
    return cg_windows_checked(on_screen=on_screen)[0]


_ORIG_CG_WINDOWS = cg_windows


def frontmost_pid_checked() -> tuple[int | None, bool]:
    """맨 앞 일반 앱 PID와 CG 조회 성공 여부를 함께 돌려준다."""
    wins, ok = (
        cg_windows_checked(on_screen=True) if cg_windows is _ORIG_CG_WINDOWS else (cg_windows(on_screen=True), True)
    )
    if not ok:
        return None, False
    for w in wins:
        if w.get("kCGWindowLayer") != 0:  # 모달 패널(8)은 그 앱의 창 판정에만 — 맨 앞 앱은 일반 창으로
            continue
        pid = int(w["kCGWindowOwnerPID"])
        ra = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if ra is not None and int(ra.activationPolicy()) == 0:
            return pid, True
    return None, True


def frontmost_pid() -> int | None:
    """맨 앞 앱 = 화면에 보이는 layer-0 창 중 첫 창의 주인 중 일반 앱(앞→뒤 순, CLAUDE.md §5).
    액세서리 앱의 투명 오버레이 창(화면 녹화 · 자동화 도구)이 맨 앞에 있어도 건너뛴다."""
    return frontmost_pid_checked()[0]


_ORIG_FRONTMOST_PID = frontmost_pid


def allowed(pid: int) -> None:
    """하네스 허용 목록(`CUOP_ALLOW_APPS` = 번들 ID 쉼표 목록): 정해 두면 그 밖의 앱은 읽지도 조작하지도 않는다 —
    실험 중 화면의 다른 앱(메신저 등)이 관찰로 모델에 가지 않게(M9 Codex 리뷰 #1). 비어 있으면 제한 없음."""
    ra = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
    allowed_bundle(str(ra.bundleIdentifier() or "") if ra is not None else "")


def allow_list() -> set[str] | None:
    raw = os.environ.get("CUOP_ALLOW_APPS", "").strip()
    return {x.strip() for x in raw.split(",")} if raw else None


def allowed_bundle(bid: str | None) -> None:
    allow = allow_list()
    if allow is not None and (bid or "") not in allow:
        raise CuopError("POLICY_DENIED", "this app is outside the allowed apps for this session",
                        details={"kind": "app_not_allowed"})  # fmt: skip


def app_element(pid: int) -> Any:
    return AXUIElementCreateApplication(pid)


def is_frontmost(pid: int) -> bool:
    return attr(AXUIElementCreateApplication(pid), "AXFrontmost") is True


def is_hidden(pid: int) -> bool | None:
    """앱이 ⌘H 등으로 숨겨졌는지 확인한다. 확실히 안 숨겨졌을 때만 False, 읽기 실패는 None."""
    err, v = AXUIElementCopyAttributeValue(AXUIElementCreateApplication(pid), "AXHidden", None)
    if not err:
        val = decode(v)
        if isinstance(val, bool):
            return val
    if err in (-25205, -25212):
        ra = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        return bool(ra.isHidden()) if ra is not None else None
    return None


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


def bounds_of(pos: Any, size: Any) -> Bounds | None:
    import math

    if isinstance(pos, tuple) and isinstance(size, tuple) and all(math.isfinite(v) for v in (*pos, *size)):
        return Bounds(x=round(pos[0]), y=round(pos[1]), w=round(size[0]), h=round(size[1]))
    return None


def _cg_owners_checked() -> tuple[dict[int, int], bool]:
    """CG 창 번호 → 소유 PID 맵과 CG 조회 성공 여부를 함께 돌려준다."""
    if _cg_owners is not _ORIG_CG_OWNERS:
        return _cg_owners(), True
    cg_all = CGWindowListCopyWindowInfo(kCGWindowListOptionAll | kCGWindowListExcludeDesktopElements, kCGNullWindowID)
    if cg_all is None:
        return {}, False
    return {
        int(w["kCGWindowNumber"]): int(w["kCGWindowOwnerPID"])
        for w in cg_all
        if "kCGWindowNumber" in w and "kCGWindowOwnerPID" in w
    }, True


def _cg_owners() -> dict[int, int]:
    return _cg_owners_checked()[0]


_ORIG_CG_OWNERS = _cg_owners


def verified_focused_window_checked(pid: int) -> tuple[Any | None, bool]:
    """AXFocusedWindow를 한 번만 읽어 (소유자 검증된 창, 읽기 완전성)을 돌려준다."""
    fw, err = steady_checked(AXUIElementCreateApplication(pid), "AXFocusedWindow")
    if err not in (0, -25205, -25212):
        return None, False
    if fw is None:
        return None, True
    if not is_ax_element(fw):
        return None, False
    o_err, owner = _owner_pid_checked(fw)
    if o_err not in (0, -25205, -25212) and owner is None:
        return None, False
    if owner != pid:
        return None, True
    wid = window_number(fw) or window_number(fw)
    if wid is not None:
        owners, owners_ok = _cg_owners_checked()
        if not owners_ok or wid not in owners:
            return None, False  # CG 소유권 정보를 얻지 못하면 부재 · 소멸을 확정할 수 없다
        if owners[wid] != pid:
            return None, True
    return fw, True


def verified_focused_window(pid: int) -> Any | None:
    """앱의 AXFocusedWindow가 실제 AXUIElement이고 pid 소유(CG 소유자 확정 포함)인지 검증한 뒤 돌려준다."""
    return verified_focused_window_checked(pid)[0]


_ORIG_VERIFIED_FOCUSED_WINDOW = verified_focused_window


def _app_windows_checked(pid: int) -> tuple[list[Window], bool]:
    """앱의 AX 창 목록과 일시적 AX 읽기 실패 여부를 함께 반환한다."""
    app = AXUIElementCreateApplication(pid)
    ax_failed = False
    raw_wins, wins_err = attr_checked(app, "AXWindows")
    if wins_err not in (0, -25205, -25212):
        ax_failed = True
        ax_list: list[Any] = []
    elif raw_wins is None:
        ax_list = []
    elif is_valid_children_seq(raw_wins):
        try:
            ax_list = list(raw_wins)
        except TypeError:
            ax_list = []
            ax_failed = True
    else:
        ax_list = []
        ax_failed = True
    focused_raw, foc_err = attr_checked(app, "AXFocusedWindow")
    if foc_err not in (0, -25205, -25212):
        ax_failed = True
    main_raw, main_err = attr_checked(app, "AXMainWindow")
    if main_err not in (0, -25205, -25212):
        ax_failed = True
    focused_el = focused_raw if is_ax_element(focused_raw) else None
    if focused_raw is not None and focused_el is None:
        ax_failed = True
    main_el = main_raw if is_ax_element(main_raw) else None
    if main_raw is not None and main_el is None:
        ax_failed = True

    cg_owner, cg_owner_ok = _cg_owners_checked()
    if not cg_owner_ok:
        ax_failed = True
    onscreen_rows, onscreen_ok = (
        cg_windows_checked(on_screen=True) if cg_windows is _ORIG_CG_WINDOWS else (cg_windows(on_screen=True), True)
    )
    if not onscreen_ok:
        ax_failed = True
    onscreen = {int(w["kCGWindowNumber"]) for w in onscreen_rows if int(w["kCGWindowOwnerPID"]) == pid}

    candidates: list[tuple[str, Any]] = [("ax", w) for w in ax_list]
    if focused_el is not None:
        candidates.append(("focused", focused_el))
    if main_el is not None:
        candidates.append(("main", main_el))

    out: list[Window] = []
    for source, w in candidates:
        if not is_ax_element(w):
            ax_failed = True
            continue
        owner_err, owner = _owner_pid_checked(w)
        if owner_err not in (0, -25205, -25212) and owner is None:
            ax_failed = True
            continue
        if owner != pid:  # AXWindows 포함 모든 창은 반드시 pid 소유가 확인돼야 한다
            continue
        err, raw_vals = AXUIElementCopyMultipleAttributeValues(
            w, ("AXRole", "AXTitle", "AXPosition", "AXSize", "AXMinimized", "AXSubrole"), 0, None
        )
        per_attr_err = (
            any(ae is not None and ae not in _REAL_MISSING for ae in (ax_error(v) for v in raw_vals))
            if not err and raw_vals
            else False
        )
        win_err = bool((err and err not in _REAL_MISSING) or per_attr_err)
        vals = [decode(v) for v in raw_vals] if not err and raw_vals else [None] * 6
        role, title, pos, size, mini, sub = vals
        if source != "ax" and (err or role != "AXWindow"):
            if win_err or (not err and not isinstance(role, str)):
                ax_failed = True
            continue
        wid = window_number(w)
        if wid is not None and wid in cg_owner and cg_owner[wid] != pid:
            continue
        cg_verified = wid is not None and cg_owner.get(wid) == pid
        pos_err = ax_error(raw_vals[2]) if not err and raw_vals and len(raw_vals) > 2 else (err or None)
        size_err = ax_error(raw_vals[3]) if not err and raw_vals and len(raw_vals) > 3 else (err or None)
        # AXMinimized가 실제로 불리언(True/False)으로 읽혔을 때만 최소화 여부를 확정한다(-25205 미지원은 불명)
        minimized_known = not err and (mini is True or mini is False)
        attrs_ok = not err and minimized_known and pos_err is None and size_err is None
        is_foc = (focused_el is not None and focused_el == w) or source == "focused"
        is_main = (main_el is not None and main_el == w) or source == "main"
        dup = next((x for x in out if (wid is not None and x.id == wid) or x.el == w), None)
        if dup is not None:
            dup.focused = dup.focused or is_foc
            dup.main = dup.main or is_main
            if dup.id is None and wid is not None:
                dup.id = wid
            if wid is not None and dup.id == wid:
                dup.on_screen = dup.on_screen or (wid in onscreen)
                dup.extra["cg_verified"] = bool(dup.extra.get("cg_verified")) or cg_verified
            if dup.extra.get("minimized_conflict"):
                continue  # 한 번 모순이 감지된 창은 뒤따른 중복 후보로 복구하지 않는다
            dup_mini_known = bool(dup.extra.get("minimized_known"))
            if minimized_known:
                if not dup_mini_known:
                    dup.minimized = mini is True
                    dup.extra["minimized_known"] = True
                    if attrs_ok:
                        dup.bounds = bounds_of(pos, size)
                        dup.extra["attrs_ok"] = True
                        if not win_err:
                            dup.title = text(title)
                            dup.subrole = sub if isinstance(sub, str) else None
                            dup.extra["transient_err"] = False
                        else:
                            dup.extra["transient_err"] = True
                    elif win_err:
                        dup.extra["transient_err"] = True
                elif dup.minimized != (mini is True):
                    # 중복 후보끼리 AXMinimized 값이 모순되면 영구적으로 불명으로 잠근다
                    dup.minimized = True
                    dup.extra["minimized_conflict"] = True
                    dup.extra["minimized_known"] = False
                    dup.extra["attrs_ok"] = False
                elif attrs_ok and not win_err and (not dup.extra.get("attrs_ok") or dup.extra.get("transient_err")):
                    dup.bounds = bounds_of(pos, size)
                    dup.title = text(title)
                    dup.subrole = sub if isinstance(sub, str) else None
                    dup.extra["attrs_ok"] = True
                    dup.extra["transient_err"] = False
                elif win_err and (not dup.extra.get("attrs_ok") or dup.extra.get("transient_err")):
                    dup.extra["transient_err"] = True
            elif win_err and not dup.extra.get("attrs_ok"):
                dup.extra["transient_err"] = True
            continue
        out.append(
            Window(
                el=w,
                id=wid,
                title=text(title),
                pid=pid,
                bounds=bounds_of(pos, size),
                minimized=mini is True,
                focused=is_foc,
                on_screen=wid in onscreen,
                subrole=sub if isinstance(sub, str) else None,
                main=is_main,
                extra={
                    "attrs_ok": attrs_ok,
                    "minimized_known": minimized_known,
                    "minimized_conflict": False,
                    "cg_verified": cg_verified,
                    "on_screen_known": onscreen_ok,
                    "transient_err": win_err,
                },
            )
        )
    if any(w.extra.get("transient_err", False) for w in out):
        ax_failed = True
    if any(w.id is None for w in out):
        matched_ids = {w.id for w in out if w.id is not None}
        unmatched_cg = {wid for wid, owner in cg_owner.items() if owner == pid} - matched_ids
        if (onscreen - matched_ids) or unmatched_cg:
            ax_failed = True
            for w in out:
                w.extra["on_screen_known"] = False
    return out, ax_failed


def app_windows(pid: int) -> list[Window]:
    """앱의 AX 창 목록. 다른 Space로 AXWindows가 비면 AXFocusedWindow · AXMainWindow를 소유자 검증 뒤 병합."""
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
        return docs[0]  # 포커스를 모를 때: 대화상자(모달 패널) 말고 문서 창이 하나뿐이면 그 창
    raise CuopError(
        "AMBIGUOUS_TARGET",
        f"{app_name} has {len(pool)} {label} windows; pass --window-id",
        details={"candidates": [{"id": w.ref_id, "title": w.title} for w in pool]},
    )


def _pick_from_windows_checked(wins: list[Window], pid: int, app_name: str) -> tuple[Window | None, bool]:
    """이미 읽은 창 목록에서 (선택된 창, 창 번호 누락 · 숨김 상태 불명 등으로 인한 판정 불확실 여부)를 함께 돌려준다."""
    # 화면 위 여부(on_screen_known) 또는 화면 위 창의 최소화 상태가 불확실하면 다른 창을 대신 고르지 않는다
    if any(
        not w.extra.get("on_screen_known", True)
        or (w.on_screen and (not w.extra.get("minimized_known", True) or w.extra.get("minimized_conflict", False)))
        for w in wins
    ):
        return None, True
    visible = [w for w in wins if w.on_screen and not w.minimized]
    if visible:
        return _pick_from(visible, app_name, "visible"), False
    hidden = is_hidden(pid)
    if hidden is True:
        return None, False
    if hidden is None:
        # 후보 창이 있는데 앱 숨김 여부(AXHidden)를 읽지 못했으면 부재로 확정하지 않는다
        return None, bool(wins)
    if any(w.extra.get("minimized_conflict", False) for w in wins):
        return None, True
    offspace = [
        w
        for w in wins
        if w.id is not None
        and w.extra.get("cg_verified", False)
        and w.extra.get("on_screen_known", True)
        and not w.minimized
        and w.extra.get("minimized_known", True)
        and w.extra.get("attrs_ok", True)
        and w.bounds is not None
        and w.bounds.w > 0
        and w.bounds.h > 0
    ]
    if not offspace:
        uncertain = any(w.id is None for w in wins)
        return None, uncertain
    return _pick_from(offspace, app_name, "off-screen"), False


def _pick_from_windows(wins: list[Window], pid: int, app_name: str) -> Window | None:
    """이미 읽은 창 목록에서 보이는 창 우선, 없으면 안 숨겨진 앱의 다른 Space 유효 창을 고른다."""
    return _pick_from_windows_checked(wins, pid, app_name)[0]


def _pick_window_checked(pid: int, app_name: str) -> tuple[Window | None, bool]:
    """한 번의 창 목록 스캔으로 (선택된 창, 일시적 AX/CG 읽기 실패 여부)를 함께 돌려준다."""
    wins, ax_failed = _app_windows_checked(pid) if app_windows is _ORIG_APP_WINDOWS else (app_windows(pid), False)
    if ax_failed:
        return None, True  # 창 목록 · 속성 읽기 실패가 섞인 스캔에서는 다른 창을 대신 고르지 않는다
    win, pick_uncertain = _pick_from_windows_checked(wins, pid, app_name)
    return win, pick_uncertain


def pick_window(pid: int, app_name: str) -> Window | None:
    """창 하나 고르기: 현재 Space에 보이는 창을 먼저 고르고, 없고 안 숨겨졌으면 다른 Space의 유효 창을 고른다."""
    return _pick_window_checked(pid, app_name)[0]


_ORIG_PICK_WINDOW = pick_window


def window_by_id(wid: int, pid: int | None = None) -> Window:
    # 주인 찾기는 모든 레이어에서(떠 있는 보조 창은 레이어 3) — CG 소유자가 확정된 창만 허용
    raw_every = CGWindowListCopyWindowInfo(kCGWindowListOptionAll, kCGNullWindowID)
    if raw_every is None:
        raise CuopError(
            "INTERNAL",
            f"could not verify CG ownership for window w-{wid}",
            details={"window_id": f"w-{wid}", "kind": "cg_ownership_unavailable"},
        )
    every = raw_every
    cg_pids = sorted({int(w["kCGWindowOwnerPID"]) for w in every if w.get("kCGWindowNumber") == wid})
    if pid is not None:
        if pid not in cg_pids:
            raise CuopError("WINDOW_NOT_FOUND", f"no accessible window w-{wid}", details={"window_id": f"w-{wid}"})
        pids = [pid]
    else:
        pids = cg_pids
    ax_failed = False
    cg_uncertain = False
    for p in pids:
        allowed(p)  # 허용 목록 밖 창은 AX로 읽기 전에 거부
        wins, failed = _app_windows_checked(p) if app_windows is _ORIG_APP_WINDOWS else (app_windows(p), False)
        ax_failed = ax_failed or failed
        for w in wins:
            if w.id == wid:
                if w.extra.get("cg_verified", True):
                    return w
                cg_uncertain = True  # 초기 CG 조회는 확인했으나 후속 소유권 조회가 누락됨 — 부재로 오인하지 않는다
            elif w.id is None:
                ax_failed = True  # AX 창 번호를 못 읽은 창이 있으면 CG가 확인한 wid와 같은 창인지 알 수 없다
    if pids and cg_uncertain:
        raise CuopError(
            "INTERNAL",
            f"could not verify CG ownership for window w-{wid}",
            details={"window_id": f"w-{wid}", "kind": "cg_ownership_unavailable"},
        )
    if pids and ax_failed:
        raise CuopError(
            "INTERNAL",
            f"could not read window w-{wid} via AX",
            details={"window_id": f"w-{wid}", "kind": "ax_read_error"},
        )
    raise CuopError("WINDOW_NOT_FOUND", f"no accessible window w-{wid}", details={"window_id": f"w-{wid}"})


# --- Chromium / Electron ---
def renderer(app: App) -> str | None:
    """번들 안 프레임워크로 판별: Electron · CEF, 또는 'X Framework'에 Chromium 렌더러 도우미(`… (Renderer).app`)가
    있으면 'chromium'(Chrome · Edge · ChatGPT 등). 없다고 네이티브라는 증거는 아니다."""
    if not app.path:
        return None
    fw = Path(app.path) / "Contents" / "Frameworks"
    try:
        names = [p.name for p in fw.iterdir()]
    except OSError:
        return None
    if any(n.startswith(("Electron Framework", "Chromium Embedded Framework")) for n in names):
        return "chromium"
    for n in names:
        if n.endswith(" Framework.framework") and any((fw / n / "Versions/Current/Helpers").glob("*Renderer*.app")):
            return "chromium"
    return None


def enable_web_accessibility(pid: int) -> str | None:
    """Electron은 AXManualAccessibility, Chrome 계열은 AXEnhancedUserInterface를 켠다(CLAUDE.md §5). 켠 속성 이름."""
    app = AXUIElementCreateApplication(pid)
    for name in ("AXManualAccessibility", "AXEnhancedUserInterface"):
        if attr(app, name) is True:
            return name
        if AXUIElementSetAttributeValue(app, name, True) == 0:
            return name
    return None


# --- 트리 읽기 ---
@dataclass
class Walk:
    """한 번의 트리 읽기 상태. nodes는 전위 순서의 (노드 원본, AX 요소) — ref 발급 · 토큰 계산에 쓴다."""

    deadline: float
    max_depth: int
    count: int = 0
    complete: bool = True
    seen: set[str] = field(default_factory=lambda: set[str]())  # 토큰 — 순환 트리 방지
    elements: list[Any] = field(default_factory=list)  # UIElementNode.id 순서(임시 id = 인덱스)와 같은 순서
    tokens: list[str | None] = field(default_factory=list)
    inferred: set[int] = field(default_factory=set)  # AXHelp · 값 승격 등 수집기 보강 이름 인덱스(정체성 제외)


def _actions_checked(el: Any) -> tuple[list[str], bool, int]:
    """(액션 목록, 성공 여부, AXError 코드): -25205/-25212는 빈 목록으로 확인된 것, 나머지 오류는 미확인(False)."""
    err, names = AXUIElementCopyActionNames(el, None)
    if not err:
        return [str(n) for n in names or ()], True, 0
    return [], err in _REAL_MISSING, int(err)


def _actions(el: Any) -> list[str]:
    return _actions_checked(el)[0]


def _advertises(el: Any, name: str) -> bool:
    err, names = AXUIElementCopyAttributeNames(el, None)
    return bool(err) or name in (names or ())  # 못 읽으면 내놓은 것으로(앱 값을 그대로 믿는다)


def _settable_state(el: Any, name: str) -> bool | None:
    """속성 설정 가능 여부: True/False는 확인됨(-25205/-25212는 설정 불가), IPC 오류 등은 None."""
    err, ok = AXUIElementIsAttributeSettable(el, name, None)
    if not err:
        return bool(ok)
    return False if err in (-25205, -25212) else None


def _settable(el: Any, name: str) -> bool:
    return _settable_state(el, name) is True


def capabilities(
    role: Role,
    ax_actions: list[str],
    el: Any,
    value: Any,
    *,
    val_settable: bool | None = None,
    foc_settable: bool | None = None,
) -> list[str]:
    """agent-desktop capability 어휘(Click · RightClick · Scroll · SetValue · Select · Expand · Collapse …)."""
    caps: list[str] = []
    if any(a in ax_actions for a in PRIMARY):
        caps.append("Click")
        if role in (Role.CHECKBOX, Role.SWITCH, Role.RADIO):
            caps.append("Toggle")
    if "AXShowMenu" in ax_actions and role not in (Role.TEXT, Role.GROUP):
        caps.append("RightClick")
    if "AXScrollToVisible" in ax_actions:
        caps.append("ScrollTo")
    if role is Role.SCROLLAREA:
        caps.append("Scroll")
    if role in TEXT_ROLES | {Role.SLIDER, Role.INCREMENTOR}:
        vset = val_settable if val_settable is not None else _settable(el, "AXValue")
    else:
        vset = False
    if "AXIncrement" in ax_actions or "AXDecrement" in ax_actions or vset:
        caps.append("SetValue")
    if role in (Role.COMBOBOX, Role.LISTBOX, Role.LIST, Role.TABLE, Role.TREE):
        caps.append("Select")
    if role in TEXT_ROLES:
        fset = foc_settable if foc_settable is not None else _settable(el, "AXFocused")
        if fset:
            caps.append("SetFocus")
    if role in (Role.DISCLOSURE, Role.TREEITEM, Role.ROW) and _settable(el, "AXExpanded"):
        caps += ["Expand", "Collapse"]
    del value
    return caps


def _transparent(role: Role, name: str | None, value: str | None, native: str | None, caps: list[str]) -> bool:
    """Web wrapper: 이름 · 값 · 식별자 · (scroll-to · 메뉴 말고) 액션이 없는 group — 논리 깊이를 쓰지 않는다."""
    return role in (Role.GROUP, Role.GENERIC) and not (
        name or value or native or set(caps) - {"ScrollTo", "RightClick"}
    )


CELL_CONTAINERS = frozenset({"AXRow", "AXOutlineRow", "AXCell", "AXTable", "AXOutline"})


def _has_cell_ancestor_checked(el: Any, max_hops: int = 2, *, expected_pid: int | None = None) -> tuple[bool, bool]:
    """직접 읽기(depth=0) · 행 안쪽 래퍼 drill(depth=1)에서 (테이블·아웃라인 조상 여부, 읽기 성공 여부)를 판정한다."""
    cur = el
    for _ in range(max_hops):
        parent, perr = attr_checked(cur, "AXParent")
        if perr not in (0, -25205, -25212):
            return False, False
        if not is_ax_element(parent):
            return False, True
        if expected_pid is not None:
            p_err, p_pid = _owner_pid_checked(parent)
            if p_err != 0 or p_pid is None:
                return False, False
            if p_pid != expected_pid:
                return False, True
        role_val, rerr = attr_checked(parent, "AXRole")
        if rerr not in (0, -25205, -25212):
            return False, False
        if str(role_val or "") in CELL_CONTAINERS:
            return True, True
        cur = parent
    return False, True


def _has_cell_ancestor(el: Any, max_hops: int = 2) -> bool:
    return _has_cell_ancestor_checked(el, max_hops)[0]


def read_tree(root: Any, *, max_depth: int = 10, timeout_ms: int = 3000) -> tuple[UIElementNode, Walk]:
    """root부터 전위 순회. 노드 id는 임시 "#i"(Walk.elements 인덱스) — 호출자가 안정 번호로 바꾼다."""
    if not is_ax_element(root):
        raise CuopError("ELEMENT_NOT_FOUND", "accessibility root is not a valid AXUIElement")
    root_err, expected_pid = _owner_pid_checked(root)
    if root_err != 0 or expected_pid is None:
        raise CuopError("INTERNAL", f"could not verify accessibility root owner (AXError {root_err})")
    walk = Walk(deadline=time.monotonic() + timeout_ms / 1000, max_depth=max_depth)
    set_timeout(min(1.0, max(0.05, timeout_ms / 1000)))  # 무응답 앱의 IPC 하나가 예산을 다 먹지 않게(전역)
    node = _walk(root, 0, walk, 0, expected_pid=expected_pid)
    assert node is not None
    return node, walk


MAX_PHYSICAL = 200  # wrapper는 논리 깊이를 쓰지 않으니 실제 깊이에도 상한


def is_valid_children_seq(val: Any) -> bool:
    """AXChildren 값이 유효한 시퀀스(list · tuple · ObjC NSArray)인지 검사한다."""
    if isinstance(val, list | tuple):
        return True
    if isinstance(val, objc.objc_object):
        from Foundation import NSArray

        return isinstance(val, NSArray)
    return False


def _walk(
    el: Any,
    depth: int,
    w: Walk,
    physical: int,
    *,
    cell_ancestry: int = 0,
    parent_actionable_link: bool = False,
    expected_pid: int | None = None,
) -> UIElementNode | None:
    if not is_ax_element(el):
        return None
    err, raw_values = AXUIElementCopyMultipleAttributeValues(el, ATTRS, 0, None)
    raw_seq = list(raw_values) if not err and raw_values else []
    vals = [decode(v) for v in raw_seq] if len(raw_seq) == len(ATTRS) else [None] * len(ATTRS)
    # 모든 속성(정체성 AXIdentifier/AXSubrole · AXHelp · AXChildren 포함)에서 실제 누락(-25205/-25212) 외 오류를 감지
    attr_read_err = (not err and len(raw_seq) != len(ATTRS)) or any(
        (e := ax_error(v)) is not None and e not in _REAL_MISSING for v in raw_seq
    )
    kids_err = ax_error(raw_seq[16]) if len(raw_seq) > 16 else (err or None)
    if (err and err != -25212) or attr_read_err:
        w.complete = False
    (
        raw,
        sub,
        title,
        desc,
        value,
        help_,
        ph,
        enabled,
        focused,
        selected,
        expanded,
        pos,
        size,
        ident,
        dom_id,
        req,
        kids,
    ) = vals
    if raw == "AXMenuBarItem" and title == "Apple":  # 시스템 메뉴 · 사용자 이름 — 모든 모드에서 뺀다(CLAUDE.md §5)
        return None
    role = SUBROLES[sub] if isinstance(sub, str) and sub in SUBROLES else ROLES.get(str(raw), Role.GENERIC)
    if raw == "AXButton" and role is Role.GENERIC:
        role = Role.BUTTON
    secure = "AXSecureTextField" in (raw, sub)
    desc_text = text(desc)
    help_text = text(help_)
    ph_text = text(ph)
    name = text(title) or desc_text
    desc_parts = [p for p in (ph_text, help_text, desc_text if desc_text and desc_text != name else None) if p]
    extra_desc = " · ".join(dict.fromkeys(desc_parts)) or None
    if role is Role.BUTTON and not name and isinstance(sub, str):
        name = WINDOW_BUTTONS.get(sub)
    collector_inferred = False
    if raw == "AXMenuBarItem" and sub == "AXMenuExtra" and not name and help_text:
        name = help_text
        collector_inferred = True
    val = None if secure else value_text(value)
    if role is Role.TEXT and not name:
        name, val = val, None
    # ponytail: 짧고 숫자가 든 글자만 서식을 본다(노드마다 IPC 1회) — 계산기 2¹⁰이 접근성 텍스트로는 '210'이라
    # 에이전트가 xʸ가 안 눌린 줄 알았다(2026-11-03 · M9 시험 scicalc 33턴, Codex 분석) → 작은 글씨 구간을 ^(…)로
    if role is Role.TEXT and name and len(name) <= 32 and any(ch.isdigit() for ch in name):
        name = superscripts(el, name) or name
    states: set[State] = set()
    if enabled is False:
        states.add(State.DISABLED)
    if focused is True:
        states.add(State.FOCUSED)
    if selected is True:
        states.add(State.SELECTED if role is not Role.TAB else State.SELECTED)
    # Chromium은 거의 모든 노드에 AXExpanded=false를 단다 → collapsed는 펼칠 수 있는 role에만(잡음 방지)
    if expanded is True and role not in (Role.MENUBAR, Role.MENU, Role.MENUITEM):
        states.add(State.EXPANDED)
    elif expanded is False and role in EXPANDABLE:
        states.add(State.COLLAPSED)
    if (
        role in (Role.CHECKBOX, Role.SWITCH, Role.RADIO, Role.TAB)
        and isinstance(value, int)
        and not isinstance(value, bool)
    ):
        if value == 1:
            states.add(State.SELECTED if role is Role.TAB else State.CHECKED)
        elif value == 2:
            states.add(State.INDETERMINATE)
        val = None
    elif role in (Role.CHECKBOX, Role.SWITCH, Role.RADIO) and value is True:
        states.add(State.CHECKED)
    if raw == "AXButton" and sub in ("AXToggle", "AXToggleButton"):
        role = Role.BUTTON  # 토글 버튼은 button + pressed (agent-desktop macOS 매핑)
        if value in (1, True):
            states.add(State.PRESSED)
    if secure:
        states.add(State.SECURE)
    if req is True:
        states.add(State.REQUIRED)
    native = text(ident) or text(dom_id)
    ax_actions, actions_ok, actions_err = _actions_checked(el) if role in ACTION_PROBE else ([], True, 0)
    val_set = _settable_state(el, "AXValue") if role in TEXT_ROLES | {Role.SLIDER, Role.INCREMENTOR} else None
    foc_set = _settable_state(el, "AXFocused") if role in TEXT_ROLES else None
    caps = (
        capabilities(role, ax_actions, el, value, val_settable=val_set, foc_settable=foc_set)
        if ax_actions or role in INTERACTIVE
        else []
    )
    normalized_cell = False
    cell_shape = (
        raw == "AXTextField"
        and sub not in ("AXSearchField", "AXSecureTextField")
        and not secure
        and not name
        and isinstance(value, str)
        and val is not None
        and not ph_text
        and State.DISABLED not in states
    )
    in_cell = cell_ancestry > 0
    cell_probe_ok = True
    if cell_shape and not in_cell and depth <= 1:
        in_cell, cell_probe_ok = _has_cell_ancestor_checked(el, expected_pid=expected_pid)
    if cell_shape and (in_cell or not cell_probe_ok):
        if not actions_ok or val_set is None or foc_set is None or not cell_probe_ok:
            # 읽기 전용 셀 정규화에 필요한 조회가 실패하면 완전 읽기 · exact locator 근거로 쓰지 않는다
            w.complete = False
            attr_read_err = True
        elif val_set is False and foc_set is False and "SetValue" not in caps and "SetFocus" not in caps:
            # AppKit NSTableView/NSOutlineView 읽기 전용 문자열 라벨 셀(System Information · Grapher)
            role = Role.TEXT
            name, val = val, None
            normalized_cell = True
            collector_inferred = True
    if (
        State.DISABLED in states
        and (
            (raw == "AXTextArea" and "SetValue" in caps and "SetFocus" in caps)
            or (raw == "AXLayoutArea" and _settable(el, "AXFocused"))
        )
        and not _advertises(el, "AXEnabled")
    ):  # Office 문서 영역(Word 본문 · PowerPoint 슬라이드): 내놓지 않은 AXEnabled를 false로 주면서 입력은 받는다(D15)
        states.discard(State.DISABLED)
    kids_malformed = False
    if raw == "AXMenuItem" and title in PRIVATE_MENUS:
        kids_seq: list[Any] = []
    elif kids is None:
        kids_seq = []
    elif is_valid_children_seq(kids):
        try:
            kids_seq = list(kids)
        except TypeError:
            kids_seq = []
            kids_malformed = True
    else:
        kids_seq = []
        kids_malformed = True
    raw_kids = [c for c in kids_seq if is_ax_element(c)]
    if kids_malformed or len(raw_kids) != len(kids_seq):
        kids_malformed = True
        w.complete = False
    if expected_pid is not None and raw_kids:
        owned_kids: list[Any] = []
        for c in raw_kids:
            c_err, c_pid = _owner_pid_checked(c)
            if c_err != 0 or c_pid is None:
                kids_malformed = True
                w.complete = False
                continue
            if c_pid == expected_pid:
                owned_kids.append(c)
        raw_kids = owned_kids
    kids_confirmed_empty = (
        (not err or err == -25212)
        and not attr_read_err
        and not kids_malformed
        and (kids_err is None or kids_err in _REAL_MISSING)
        and not kids_seq
    )
    # SwiftUI 인라인 링크가 이름 · 클릭 가능한 활성 부모 AXLink 안에 내놓는 빈 하위 AXLink 제거.
    # 비활성(AXEnabled=False) 유령 링크는 측정된 -25200(kAXErrorFailure)까지만 허용(일시적 -25204 타임아웃 등은 제외).
    # Keynote · Numbers 실측상 유령 스팬은 URL 또는 'pseudo-link'를 AXIdentifier에 넣으므로 native_id는 제외하지 않음.
    if (
        parent_actionable_link
        and raw == "AXLink"
        and not actions_ok
        and not (states == {State.DISABLED} and actions_err == -25200)
    ):
        w.complete = False
        attr_read_err = True
    # 활성 부모 AXLink의 액션 조회 실패(-25204 등)는 하위 유령 링크 제거 여부를 바꾸므로 완전 읽기에서 제외
    if raw == "AXLink" and bool(name) and State.DISABLED not in states and not actions_ok:
        w.complete = False
        attr_read_err = True
    ghost_actions_ok = (not states and actions_ok) or (
        states == {State.DISABLED} and (actions_ok or actions_err == -25200)
    )
    if (
        parent_actionable_link
        and raw == "AXLink"
        and kids_confirmed_empty
        and not name
        and val is None
        and extra_desc is None
        and ghost_actions_ok
        and not ax_actions
    ):
        return None
    tok = token(el)
    if tok is not None and tok in w.seen:
        return None  # 이미 본 요소(순환) — 다시 내려가지 않는다
    if tok is not None:
        w.seen.add(tok)
    w.count += 1
    idx = len(w.elements)
    w.elements.append(el)
    w.tokens.append(tok)
    if collector_inferred:
        w.inferred.add(idx)
    children: list[UIElementNode] = []
    logical = depth if _transparent(role, name, val, native, caps) else depth + 1
    next_cell = 2 if str(raw) in CELL_CONTAINERS else max(0, cell_ancestry - 1)
    next_link = raw == "AXLink" and bool(name) and ("Click" in caps) and State.DISABLED not in states
    truncated, count = False, None
    if raw_kids and (logical > w.max_depth or physical >= MAX_PHYSICAL):
        count = len(raw_kids)  # 깊이 제한 — 몇 개를 건너뛰었는지 안다
    else:
        for child in raw_kids:
            if time.monotonic() > w.deadline or w.count >= MAX_NODES:
                truncated, w.complete = True, False
                break
            if (
                node := _walk(
                    child,
                    logical,
                    w,
                    physical + 1,
                    cell_ancestry=next_cell,
                    parent_actionable_link=next_link,
                    expected_pid=expected_pid,
                )
            ) is not None:
                children.append(node)
    if (err and err != -25212) or attr_read_err or kids_malformed:
        truncated = True
    return UIElementNode(
        id=f"#{idx}",
        role=role,
        raw_role=str(raw or "?") + (f"/{sub}" if isinstance(sub, str) and sub != "AXUnknown" else ""),
        name=name,
        value=val,
        description=extra_desc if role is not Role.TEXT else None,
        bounds=bounds_of(pos, size),
        states=frozenset(states),
        children=children,
        ref=role in INTERACTIVE or any(a in ax_actions for a in PRIMARY) or (normalized_cell and bool(caps)),
        actions=tuple(caps),
        native_id=native,
        children_count=count,
        truncated=truncated,
    )


# --- 재식별 ---
def mark_superscripts(runs: list[tuple[str, float]]) -> str | None:
    """글자 구간 중 눈에 띄게 작은 글씨(가장 큰 글씨의 85% 미만)를 위첨자로 보고 ^(…)로. 구간이 하나면 None."""
    runs = [(seg, size) for seg, size in runs if seg]
    if len(runs) < 2:
        return None
    big = max(size for _, size in runs)
    small = [0 < size < big * 0.85 for _, size in runs]
    return "".join(f"^({seg})" if sm else seg for (seg, _), sm in zip(runs, small, strict=True)) if any(small) else None


def superscripts(el: Any, label: str) -> str | None:
    raw = attr(el, "AXValue")  # 서식 문자(LRM)가 든 원문 — label은 그것을 뺀 글자라 짧아 뒤 구간(지수)이 잘린다
    n = len((raw if isinstance(raw, str) else label).encode("utf-16-le")) // 2  # 범위는 UTF-16 단위
    err, s = AXUIElementCopyParameterizedAttributeValue(el, "AXAttributedStringForRange", AXValueCreate(
        kAXValueCFRangeType, (0, n)), None)  # fmt: skip
    runs: list[tuple[str, float]] = []
    i = 0
    while not err and s is not None and i < s.length():
        attrs, r = s.attributesAtIndex_effectiveRange_(i, None)
        seg = plain(str(s.string().substringWithRange_(r)))  # 오프셋은 UTF-16 단위 — 파이썬 글자로 자르지 않는다
        runs.append((seg, float((attrs.get("AXFont") or {}).get("AXFontSize") or 0)))
        i = r.location + r.length
    return mark_superscripts(runs)


def resolve(tok: str | None, pid: int, raw_role: str, native_id: str | None) -> Any:
    """저장한 토큰으로 요소를 되찾고 pid · role · identifier가 그대로인지 확인한다 — 다르면 STALE_REF."""
    if tok is None:
        return None
    el = from_token(tok)
    if el is None:
        raise CuopError("STALE_REF", "the element's recorded address is gone", details=_stale("dead"))
    err, vals = AXUIElementCopyMultipleAttributeValues(
        el, ("AXRole", "AXSubrole", "AXIdentifier", "AXDOMIdentifier"), 0, None
    )
    role, sub, ident, dom = [decode(v) for v in vals] if not err and vals else [None] * 4
    if role is None:
        raise CuopError("STALE_REF", "the element's recorded address is dead", details=_stale("dead"))
    if pid_of(el) != pid:
        raise CuopError("STALE_REF", "the element now belongs to another process", details=_stale("pid"))
    if str(role) != raw_role.split("/", 1)[0]:
        raise CuopError("STALE_REF", f"the element's role changed to {role}", details=_stale("role"))
    if native_id is not None and native_id not in (text(ident), text(dom)):
        raise CuopError("STALE_REF", "the element's identifier changed", details=_stale("native_identifier"))
    del sub
    return el


def _stale(reason: str) -> dict[str, Any]:
    return {"kind": "retained_object_stale", "reason": reason, "retryable": False}
