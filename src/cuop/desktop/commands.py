"""명령 구현 — CLI · batch · MCP가 같은 함수를 부른다. 각 명령은 envelope의 data를 돌려주거나 CuopError를 던진다.

OS 종속 호출은 collectors.ax(macOS)로만 한다(지연 import — 다른 OS에서도 import 가능).
"""

import platform
import sys
import time
from dataclasses import dataclass
from importlib.metadata import version as pkg_version
from typing import TYPE_CHECKING, Any, Literal

from cuop.desktop import present
from cuop.desktop.errors import Code, CuopError
from cuop.desktop.present import (
    compact as compact_tree,
)
from cuop.desktop.present import (
    identity_key,
    refs_of,
    relabel,
    to_json,
    twins,
)
from cuop.desktop.store import Namespace, RefEntry, Snapshot, parse_ref, state_root
from cuop.schema import Role, UIElementNode, UISnapshot

if TYPE_CHECKING:
    from cuop.collectors import ax as AX  # noqa: N812

INTERACTIVE_ROLES = frozenset({"button", "cell", "checkbox", "colorwell", "combobox", "dockitem", "incrementor", "link",
    "listbox", "menubutton", "menuitem", "option", "radio", "slider", "switch", "tab", "textbox", "treeitem",
    "scrollarea", "disclosure", "datefield", "timefield"})  # fmt: skip
SURFACES = ("window", "focused", "menu", "menubar", "sheet", "popover", "alert", "dock", "menu-bar-extras")
APP_OWNED = ("menu", "menubar", "menu-bar-extras", "dock")
DIALOGS = ("AXDialog", "AXSystemDialog")  # alert surface가 되는 창 subrole


def _platform() -> Literal["windows", "macos"]:
    return "windows" if sys.platform == "win32" else "macos"


def _shell_app(m: Any, attr_name: str, default: str) -> str:
    if hasattr(m, attr_name):
        return str(getattr(m, attr_name))
    if getattr(m, "__name__", "") == "cuop.collectors.win_uia":
        return "explorer.exe"
    return default


def ax() -> Any:
    if sys.platform == "win32":
        from cuop.collectors import win_uia as mod

        return mod
    from cuop.collectors import ax as mod

    if not mod.trusted():
        raise CuopError(
            "PERM_DENIED",
            "Accessibility permission is not granted to the app that launches cuop",
            details={"permission": "accessibility"},
        )
    return mod


# 나중에 볼 곳: snapshot 인자 · 동작한 앱 pid · 동작 전 그 앱의 포커스 창 · 프로세스 세대 토큰(proc_start)
Look = tuple[dict[str, str | None], int, Any, int | None] | tuple[dict[str, str | None], int, Any]


@dataclass
class Ctx:
    """명령 하나의 실행 문맥 — 전역 플래그."""

    session: str | None = None
    headed: bool = False
    fmt: str = "json"  # json | text (CUOP compact 텍스트)
    goal: str | None = None
    auto: bool = (
        False  # 액션 뒤 자동 관찰 — 그 창에 마지막으로 쓴 goal을 이어 쓴다(필터가 바뀌어 거짓 삭제가 나지 않게)
    )
    deadline: float | None = None  # desktop_run · batch의 마감(time.monotonic) — 느린 입력은 여기서 멈춘다
    defer: list[Look] | None = None  # desktop_run: 자동 관찰 대신 '나중에 볼 곳'만 모은다

    @property
    def ns(self) -> Namespace:
        ns = Namespace(self.session)
        ns.check_open()
        return ns


# --- 대상 해석 ---
@dataclass
class Target:
    el: Any
    app: AX.App
    window: AX.Window | None
    surface: str
    proc_start: int | None = None


def _wid(text: str | None) -> int | None:
    if text is None:
        return None
    raw = text.removeprefix("w-")
    if not raw.isdigit():
        raise CuopError("INVALID_ARGS", f"--window-id must look like w-1234, got {text!r}")
    return int(raw)


def _attr_surface(m: Any, app_el: Any, attr_name: str, surface: str, not_found_msg: str | None = None) -> Any:
    """surface용 AX 속성을 읽어 진짜 부재(-25205/-25212)와 일시적 읽기 오류를 구분한다."""
    if hasattr(m, "attr_checked"):
        val, err = m.attr_checked(app_el, attr_name)
        if err in (-25205, -25212):
            if not_found_msg is not None:
                raise CuopError("WINDOW_NOT_FOUND", not_found_msg)
            raise _absent(surface)
        if err != 0 or val is None:
            raise CuopError("INTERNAL", f"could not read {surface} surface (AXError {err})")
        return val
    val = m.attr(app_el, attr_name)
    if val is None:
        if not_found_msg is not None:
            raise CuopError("WINDOW_NOT_FOUND", not_found_msg)
        raise _absent(surface)
    return val


def resolve_target(
    app: str | None,
    window_id: str | None,
    surface: str = "window",
    *,
    pid: int | None = None,
    proc_start: int | None = None,
) -> Target:
    tgt = _resolve_target(app, window_id, surface, pid=pid, proc_start=proc_start)
    ax().allowed(tgt.app.pid)
    return tgt


def _pid_alive_state(m: Any, pid: int) -> bool | None:
    """프로세스 생존 여부: True(살아 있음) · False(종료 확정) · None(생존/종료 확인 불가)."""
    checked = False
    if hasattr(m, "all_pids"):
        pids = list(m.all_pids())
        if not pids:
            return None  # 커널 PID 목록 조회 자체가 비었으면 종료를 확정할 수 없다
        if pid in pids:
            return True
        checked = True
    if hasattr(m, "running_apps"):
        if pid in {a.pid for a in m.running_apps()}:
            return True
        checked = True
    if hasattr(m, "app_by_pid"):
        if m.app_by_pid(pid) is not None:
            return True
        checked = True
    return False if checked else None


def process_generation_state(m: Any, pid: int, expected_start: int | None) -> str:
    """저장한 PID의 현재 세대 상태: 'same' · 'gone'(종료/재시작 확정) · 'denied' · 'unknown'(생존 중 세대 조회 실패)."""
    if hasattr(m, "_permitted") and not m._permitted(pid):
        return "denied"
    if hasattr(m, "allowed"):
        try:
            m.allowed(pid)
        except CuopError:
            return "denied"
    if not hasattr(m, "process_start"):
        return "same"
    cur = m.process_start(pid)
    if cur == expected_start:
        return "same"
    if expected_start is None:
        return "unknown"  # 원래 세대가 불명(None)이었다가 현재 세대가 읽힘 — 동일 · 교체 모두 확정 불가
    if cur is not None:
        return "gone"  # 서로 다른 두 확정 세대(재시작 · PID 재사용)로 확정됨
    # cur is None while expected_start is not None: 커널 PID 목록 · 앱 목록에서 부재가 확정될 때만 gone
    return "gone" if _pid_alive_state(m, pid) is False else "unknown"


def check_process_generation(
    m: Any,
    pid: int,
    expected_start: int | None,
    *,
    gone_code: Code = "WINDOW_NOT_FOUND",
    gone_msg: str = "the watched process restarted",
    gone_details: dict[str, Any] | None = None,
) -> None:
    """허용 여부와 세대 일치를 검증한다. 세대 조회만 일시 실패('unknown')하면 소멸이 아닌 INTERNAL을 올린다."""
    if hasattr(m, "allowed"):
        m.allowed(pid)
    state = process_generation_state(m, pid, expected_start)
    if state == "same":
        return
    if state == "denied":
        raise CuopError("POLICY_DENIED", f"pid {pid} is not allowed", details={"kind": "app_not_allowed"})
    if state == "unknown":
        raise CuopError(
            "INTERNAL",
            "could not verify process generation",
            details={"kind": "process_generation_unavailable", "pid": pid},
        )
    raise CuopError(gone_code, gone_msg, details=gone_details or {})


def _resolve_target(
    app: str | None,
    window_id: str | None,
    surface: str = "window",
    *,
    pid: int | None = None,
    proc_start: int | None = None,
) -> Target:
    m = ax()
    if surface not in SURFACES:
        raise CuopError("INVALID_ARGS", f"unknown surface {surface!r}", details={"supported_surfaces": list(SURFACES)})
    wid = _wid(window_id)
    if pid is not None:
        check_process_generation(m, pid, proc_start)
        pstart = proc_start
        if surface == "dock":
            dock_bid = _shell_app(m, "DOCK_APP", "com.apple.dock")
            dock_name = "Explorer" if dock_bid == "explorer.exe" else "Dock"
            a = m.app_by_pid(pid) or m.App(pid, app or dock_name, dock_bid, 1, None, None)
            lst = next(iter(_children_checked(m, m.AXUIElementCreateApplication(pid), "dock children", pid=pid)), None)
            if lst is None:
                raise CuopError("WINDOW_NOT_FOUND", "the Dock exposes no list")
            return Target(lst, a, None, surface, proc_start=pstart)
        win = m.window_by_id(wid, pid) if wid is not None else None
        owner_pid = win.pid if win is not None else pid
        a = m.app_by_pid(owner_pid) or m.App(owner_pid, app or str(owner_pid), None, 0, None, None)
    else:
        if surface == "dock":
            dock = m.find_app(_shell_app(m, "DOCK_APP", "com.apple.dock"))
            dstart = m.process_start(dock.pid) if hasattr(m, "process_start") else None
            lst = next(
                iter(_children_checked(m, m.AXUIElementCreateApplication(dock.pid), "dock children", pid=dock.pid)),
                None,
            )
            if lst is None:
                raise CuopError("WINDOW_NOT_FOUND", "the Dock exposes no list")
            return Target(lst, dock, None, surface, proc_start=dstart)
        if surface == "menu-bar-extras" and app is None:
            cc = m.find_app(_shell_app(m, "EXTRAS_APP", "com.apple.controlcenter"))
            cstart = m.process_start(cc.pid) if hasattr(m, "process_start") else None
            bar = _attr_surface(
                m, m.AXUIElementCreateApplication(cc.pid), "AXExtrasMenuBar", surface, "no menu bar extras surface"
            )
            if not _owned_elem(m, bar, cc.pid, reject_invalid=True):
                raise CuopError("WINDOW_NOT_FOUND", "no menu bar extras surface")
            return Target(bar, cc, None, surface, proc_start=cstart)
        if wid is not None and app is None:
            win = m.window_by_id(wid)
            a = m.app_by_pid(win.pid) or m.App(win.pid, str(win.pid), None, 0, None, None)
        else:
            a = m.find_app(app) if app else _front_app(m)
            win = m.window_by_id(wid, a.pid) if wid is not None else None
        pstart = m.process_start(a.pid) if hasattr(m, "process_start") else None
    app_el = m.AXUIElementCreateApplication(a.pid)
    if surface == "menubar":
        bar = _attr_surface(m, app_el, "AXMenuBar", surface)
        if not _owned_elem(m, bar, a.pid, reject_invalid=True):
            raise _absent(surface)
        return Target(bar, a, None, surface, proc_start=pstart)
    if surface == "menu-bar-extras":
        bar = _attr_surface(m, app_el, "AXExtrasMenuBar", surface, f"{a.name} has no menu bar extra")
        if not _owned_elem(m, bar, a.pid, reject_invalid=True):
            raise CuopError("WINDOW_NOT_FOUND", f"{a.name} has no menu bar extra")
        return Target(bar, a, None, surface, proc_start=pstart)
    if surface == "menu":
        menu = _open_menu(m, app_el, pid=a.pid)
        if menu is None:
            raise _absent("menu")
        return Target(menu, a, None, surface, proc_start=pstart)
    if surface == "focused":
        el = _attr_surface(m, app_el, "AXFocusedUIElement", surface, f"{a.name} has no focused element")
        if not _owned_elem(m, el, a.pid, reject_invalid=True):
            raise CuopError("WINDOW_NOT_FOUND", f"{a.name} has no focused element")
        return Target(el, a, None, surface, proc_start=pstart)
    scanned_wins: list[Any] | None = None
    scanned_ax_err = False
    if surface == "alert" and win is None:
        # 앱 모달 대화상자(Excel '이동' · 경고)는 문서 창의 자식이 아니라 앱의 다른 창 — 기본 창을 고르기 전에 본다
        # (문서 창이 둘이면 pick_window가 AMBIGUOUS_TARGET을 낸다). 포커스된 것 먼저
        wins_list, scanned_ax_err = (
            m._app_windows_checked(a.pid)
            if hasattr(m, "_app_windows_checked")
            and getattr(m, "app_windows", None) is getattr(m, "_ORIG_APP_WINDOWS", object())
            else (m.app_windows(a.pid), False)
        )
        scanned_wins = wins_list
        if scanned_ax_err or any(
            not getattr(w, "extra", {}).get("on_screen_known", True)
            or getattr(w, "extra", {}).get("minimized_conflict", False)
            or ((w.on_screen or w.focused) and not getattr(w, "extra", {}).get("minimized_known", True))
            for w in wins_list
        ):
            raise CuopError(
                "INTERNAL",
                f"could not read alert windows for {a.name!r} via AX",
                details={"app": a.name, "pid": a.pid, "kind": "ax_read_error"},
            )
        dlg = [w for w in wins_list if w.subrole in DIALOGS and not w.minimized and (w.focused or w.on_screen)]
        if dlg:
            pick = min(dlg, key=lambda w: (not w.focused, not w.on_screen))
            return Target(pick.el, a, pick, surface, proc_start=pstart)
    if win is None:
        if (
            scanned_wins is not None
            and hasattr(m, "_pick_from_windows_checked")
            and getattr(m, "pick_window", None) is getattr(m, "_ORIG_PICK_WINDOW", object())
        ):
            win, pick_uncertain = m._pick_from_windows_checked(scanned_wins, a.pid, a.name)
            if win is None and pick_uncertain:
                raise CuopError(
                    "INTERNAL",
                    f"could not read windows for {a.name!r} via AX",
                    details={"app": a.name, "pid": a.pid, "kind": "ax_read_error"},
                )
        elif (
            scanned_wins is not None
            and hasattr(m, "_pick_from_windows")
            and getattr(m, "pick_window", None) is getattr(m, "_ORIG_PICK_WINDOW", object())
        ):
            win = m._pick_from_windows(scanned_wins, a.pid, a.name)
        elif (
            hasattr(m, "_pick_window_checked")
            and getattr(m, "pick_window", None) is getattr(m, "_ORIG_PICK_WINDOW", object())
            and getattr(m, "app_windows", None) is getattr(m, "_ORIG_APP_WINDOWS", object())
        ):
            win, pick_ax_err = m._pick_window_checked(a.pid, a.name)
            if win is None and pick_ax_err:
                raise CuopError(
                    "INTERNAL",
                    f"could not read windows for {a.name!r} via AX",
                    details={"app": a.name, "pid": a.pid, "kind": "ax_read_error"},
                )
        else:
            win = m.pick_window(a.pid, a.name)
    if win is None:
        if a.policy != 0:  # 창 없는 백그라운드 앱(메뉴 막대 앱 · Control Center) → 프로세스로 관찰
            return Target(app_el, a, None, surface, proc_start=pstart)
        raise CuopError(
            "WINDOW_NOT_FOUND",
            f"Application {a.name!r} is running but has no matching window",
            details={"app": a.name, "pid": a.pid},
        )
    if surface == "window":
        return Target(win.el, a, win, surface, proc_start=pstart)
    if surface == "alert" and win.subrole in DIALOGS:  # --window-id로 고른 창이 곧 대화상자
        return Target(win.el, a, win, surface, proc_start=pstart)
    want = {"sheet": ("AXSheet",), "popover": ("AXPopover",), "alert": ("AXSheet", "AXWindow")}[surface]
    found = _find_surface(m, win.el, want, alert=surface == "alert", pid=a.pid)
    if found is None:
        raise CuopError("ELEMENT_NOT_FOUND", f"no open {surface}", details=_absent_details(surface))
    return Target(found, a, win, surface, proc_start=pstart)


def _absent_details(surface: str) -> dict[str, Any]:
    return {"kind": "surface_absent", "surface": surface, "complete": True}


def _absent(surface: str) -> CuopError:
    return CuopError("ELEMENT_NOT_FOUND", f"no open {surface} surface", details=_absent_details(surface))


def _front_app(m: Any) -> AX.App:
    pid = m.frontmost_pid()
    a = m.app_by_pid(pid) if pid else None
    if a is None:
        raise CuopError("APP_NOT_FOUND", "no frontmost application with a window")
    m.allowed(a.pid)  # 맨 앞 앱도 허용 목록 안이어야 — 창 목록 · 후보를 만들기 전에
    return a


def _attr_value_checked(m: Any, el: Any, attr_name: str, what: str) -> Any:
    """surface 탐색용 속성 읽기: 진짜 부재(-25205/-25212)는 None, 그 외 AX 오류는 INTERNAL을 올린다."""
    if hasattr(m, "attr_checked"):
        val, err = m.attr_checked(el, attr_name)
        if err not in (0, -25205, -25212):
            raise CuopError("INTERNAL", f"could not read {what} (AXError {err})")
        return val
    return m.attr(el, attr_name)


def _owned_elem(
    m: Any, el: Any, pid: int, owners: dict[int, int] | None = None, *, reject_invalid: bool = False
) -> bool:
    """surface 요소가 실제 AXUIElement이고 pid 소유(창 번호가 있으면 CG 소유자 일치)인지 검증한다."""
    if el is None:
        return False
    is_ax = getattr(m, "is_ax_element", None)
    if callable(is_ax) and not is_ax(el):
        if reject_invalid:
            raise CuopError("INTERNAL", "malformed accessibility surface element")
        return False
    if hasattr(m, "_owner_pid_checked"):
        o_err, owner = m._owner_pid_checked(el)
        if o_err not in (0, -25205, -25212) and owner is None:
            raise CuopError("INTERNAL", f"could not verify surface element owner (AXError {o_err})")
        if owner != pid:
            return False
    elif hasattr(m, "_owner_pid"):
        if m._owner_pid(el) != pid:
            return False
    if hasattr(m, "window_number") and hasattr(m, "_cg_owners"):
        wid = m.window_number(el)
        if wid is not None:
            cg_map = owners if owners is not None else m._cg_owners()
            if wid not in cg_map:
                raise CuopError(
                    "INTERNAL",
                    f"could not verify CG ownership for window w-{wid}",
                    details={"window_id": f"w-{wid}", "kind": "cg_ownership_unavailable"},
                )
            if cg_map[wid] != pid:
                return False
    return True


def _children_checked(
    m: Any, el: Any, what: str, *, pid: int | None = None, owners: dict[int, int] | None = None
) -> list[Any]:
    val = _attr_value_checked(m, el, "AXChildren", what)
    if val is None:
        return []
    check = getattr(m, "is_valid_children_seq", None)
    ok = check(val) if callable(check) else isinstance(val, list | tuple)
    if not ok:
        raise CuopError("INTERNAL", f"malformed {what}")
    is_ax = getattr(m, "is_ax_element", None)
    out: list[Any] = []
    for c in val:
        if c is None or (callable(is_ax) and not is_ax(c)):
            raise CuopError("INTERNAL", f"malformed {what} element")
        if pid is not None and not _owned_elem(m, c, pid, owners):
            continue
        out.append(c)
    return out


def _open_menu(m: Any, app_el: Any, *, pid: int | None = None) -> Any:
    """열린 메뉴: 앱 바로 아래 AXMenu(컨텍스트 메뉴) 또는 메뉴 막대 항목 아래 크기 있는 AXMenu."""
    owners = m._cg_owners() if pid is not None and hasattr(m, "_cg_owners") else None
    for c in _children_checked(m, app_el, "menu children", pid=pid, owners=owners):
        if _attr_value_checked(m, c, "AXRole", "menu candidate role") == "AXMenu":
            return c
    bar = _attr_value_checked(m, app_el, "AXMenuBar", "menubar for menu")
    if bar is not None and (pid is None or _owned_elem(m, bar, pid, owners, reject_invalid=True)):
        for item in _children_checked(m, bar, "menubar items", pid=pid, owners=owners):
            for c in _children_checked(m, item, "menu item children", pid=pid, owners=owners):
                role = _attr_value_checked(m, c, "AXRole", "menu candidate role")
                size = _attr_value_checked(m, c, "AXSize", "menu candidate size")
                if role == "AXMenu" and isinstance(size, tuple) and size[0] and size[1]:
                    return c
    return None


def _find_surface(
    m: Any, root: Any, roles: tuple[str, ...], alert: bool, depth: int = 6, *, pid: int | None = None
) -> Any:
    owners = m._cg_owners() if pid is not None and hasattr(m, "_cg_owners") else None
    queue = [(root, 0)]
    depth_limited = False
    while queue:
        el, d = queue.pop(0)
        for c in _children_checked(m, el, "surface children", pid=pid, owners=owners):
            r = _attr_value_checked(m, c, "AXRole", "surface candidate role")
            if r in roles and (
                not alert or r == "AXSheet" or _attr_value_checked(m, c, "AXSubrole", "surface subrole") in DIALOGS
            ):
                return c
            if d < depth:
                queue.append((c, d + 1))
            elif _children_checked(m, c, "surface children", pid=pid, owners=owners):
                depth_limited = True
    if depth_limited:
        raise CuopError(
            "ELEMENT_NOT_FOUND",
            "surface search reached depth limit before finishing",
            details={"kind": "surface_search_incomplete", "complete": False},
        )
    return None


def _is_exhaustive(tree: UIElementNode, walk_complete: bool, full_scope: bool) -> bool:
    """깊이 제한 · 잘림 없이 대상 전체를 완전히 읽었는지 판별한다(capture proof · 위치 기반 UI 테이블 · 대기 공통)."""
    return full_scope and walk_complete and not any(n.children_count is not None or n.truncated for n in tree.walk())


def _full_window_scope(*, root_drill: bool, skeleton: bool, surface: str, has_window: bool, role: Role) -> bool:
    return not root_drill and not skeleton and surface == "window" and has_window and role in (Role.WINDOW, Role.DIALOG)


def annotate_tree(
    bundle_id: str | None,
    tree: UIElementNode,
    *,
    walk_complete: bool,
    root_drill: bool = False,
    skeleton: bool = False,
    surface: str = "window",
    has_window: bool = False,
) -> tuple[UIElementNode, set[str]]:
    """사전 UI 테이블을 적용해 (표시 트리, 보강된 노드 ID 집합)을 돌려준다(정체성은 원본 트리 기준)."""
    from cuop.desktop.profiles import apply_ui_table, for_bundle

    profile = for_bundle(bundle_id)
    if profile is None or not profile.ui_table:
        return tree, set()
    full_window = _full_window_scope(
        root_drill=root_drill, skeleton=skeleton, surface=surface, has_window=has_window, role=tree.role
    )
    app_or_extras = (
        not root_drill
        and not skeleton
        and (
            (surface == "window" and not has_window and tree.role is Role.APPLICATION)
            or (surface == "menu-bar-extras" and tree.role is Role.MENUBAR)
        )
    )
    exhaustive = _is_exhaustive(tree, walk_complete, full_window or app_or_extras)
    return apply_ui_table(
        profile,
        tree,
        exhaustive=exhaustive,
        full_window=full_window,
        app_or_extras=app_or_extras,
    )


def snapshot_pinned(
    ctx: Ctx,
    *,
    pid: int,
    proc_start: int | None = None,
    app: str | None = None,
    window_id: str | None = None,
    surface: str = "window",
    root: str | None = None,
    max_depth: int = 10,
    interactive_only: bool = False,
    compact: bool = False,
    skeleton: bool = False,
    include_bounds: bool = False,
    timeout_ms: int = 3000,
    force_electron_a11y: bool = False,
    diff: bool = False,
) -> dict[str, Any]:
    """내부 전용: 원래 프로세스(pid · proc_start)에 고정된 스냅샷(대기 완료 · 지연 관찰용)."""
    return _snapshot_impl(
        ctx,
        app=app,
        window_id=window_id,
        surface=surface,
        root=root,
        max_depth=max_depth,
        interactive_only=interactive_only,
        compact=compact,
        skeleton=skeleton,
        include_bounds=include_bounds,
        timeout_ms=timeout_ms,
        force_electron_a11y=force_electron_a11y,
        diff=diff,
        pid=pid,
        proc_start=proc_start,
    )


# --- snapshot ---
def snapshot(
    ctx: Ctx,
    app: str | None = None,
    window_id: str | None = None,
    surface: str = "window",
    root: str | None = None,
    max_depth: int = 10,
    interactive_only: bool = False,
    compact: bool = False,
    skeleton: bool = False,
    include_bounds: bool = False,
    timeout_ms: int = 3000,
    force_electron_a11y: bool = False,
    diff: bool = False,
) -> dict[str, Any]:
    """UI 트리를 읽어 refmap에 등록한다. 감지된 Chromium 앱은 항상 웹 접근성을 켜며, --force-electron-a11y는
    미감지 렌더러 앱에도 AXManualAccessibility · AXEnhancedUserInterface 활성화를 추가로 시도하는 CUOP 확장이다."""
    return _snapshot_impl(
        ctx,
        app=app,
        window_id=window_id,
        surface=surface,
        root=root,
        max_depth=max_depth,
        interactive_only=interactive_only,
        compact=compact,
        skeleton=skeleton,
        include_bounds=include_bounds,
        timeout_ms=timeout_ms,
        force_electron_a11y=force_electron_a11y,
        diff=diff,
    )


def _snapshot_impl(
    ctx: Ctx,
    app: str | None = None,
    window_id: str | None = None,
    surface: str = "window",
    root: str | None = None,
    max_depth: int = 10,
    interactive_only: bool = False,
    compact: bool = False,
    skeleton: bool = False,
    include_bounds: bool = False,
    timeout_ms: int = 3000,
    force_electron_a11y: bool = False,
    diff: bool = False,
    *,
    pid: int | None = None,
    proc_start: int | None = None,
) -> dict[str, Any]:
    m = ax()
    ns = ctx.ns
    if root is not None:
        if surface != "window":
            raise CuopError("INVALID_ARGS", "--root cannot combine with --surface")
        base, _, entry, el = resolve_ref(ns, root)
        tgt = Target(
            el,
            m.app_by_pid(entry.pid) or m.App(entry.pid, base.app, base.bundle_id, 0, None, None),
            None,
            entry.surface,
            proc_start=entry.proc_start,
        )
    else:
        base = None
        tgt = resolve_target(app, window_id, surface, pid=pid, proc_start=proc_start)
    renderer = m.renderer(tgt.app)
    if renderer == "chromium" or force_electron_a11y:
        m.enable_web_accessibility(tgt.app.pid)
    depth = 3 if skeleton else max_depth
    tree, walk = m.read_tree(tgt.el, max_depth=depth, timeout_ms=timeout_ms)
    if root is not None and not walk.complete:
        raise CuopError(
            "TIMEOUT", "drill-down did not finish within --timeout-ms", details={"kind": "drill_incomplete"}
        )
    sid, ids = ns.allocate(walk.tokens) if base is None else (base.snapshot_id, ns.allocate(walk.tokens)[1])
    raw_tree = relabel(tree, ids)
    raw_inferred: Any = getattr(walk, "inferred", ())
    collector_inf: set[str] = {ids[i] for i in raw_inferred if isinstance(i, int) and 0 <= i < len(ids)}
    tree, table_inf = annotate_tree(
        tgt.app.bundle_id,
        raw_tree,
        walk_complete=walk.complete,
        root_drill=root is not None,
        skeleton=skeleton,
        surface=tgt.surface,
        has_window=tgt.window is not None,
    )
    if skeleton:  # 잘린 컨테이너는 drill 대상 → ref
        tree = _mark_drill(tree)
    shown: UIElementNode | None = tree
    if interactive_only:
        shown = present.interactive_only(tree)
    if compact and shown is not None:
        shown = compact_tree(shown)
    shown = shown or tree.model_copy(update={"children": []})
    published = list(shown.walk()) if ctx.fmt == "text" else refs_of(shown)  # 텍스트에 보인 id는 모두 쓸 수 있게
    full_win = _full_window_scope(
        root_drill=root is not None,
        skeleton=skeleton,
        surface=tgt.surface,
        has_window=tgt.window is not None,
        role=raw_tree.role,
    )
    snap = _publish(
        ns,
        tgt,
        tree,
        walk,
        ids,
        published,
        sid,
        base,
        exhaustive=full_win,
        replace_drill=True,  # snapshot --root만 그 root의 지난 drill을 바꾼다(find는 더하기만)
        raw_tree=raw_tree,
        collector_inferred=collector_inf,
        table_inferred=table_inf,
    )
    refs = snap.refs
    data: dict[str, Any] = {
        "app": tgt.app.name,
        "snapshot_id": sid,
        "ref_count": sum(1 for r in refs.values() if r.actions or r.role in INTERACTIVE_ROLES),
        "complete": walk.complete,
    }
    if snap.window_id is not None and tgt.surface not in APP_OWNED:
        win_info: dict[str, Any] = {"id": f"w-{snap.window_id}", "title": snap.window_title}
        if tgt.window is not None and getattr(tgt.window, "on_screen", True) is False:
            win_info["visible"] = False
        data["window"] = win_info
    if not walk.complete:
        data.update(truncated=True, nodes_observed=walk.count)
        if any(r.token is None for r in refs.values()):
            data["identity_unproven"] = True
    if renderer:
        data["renderer"] = renderer
    from cuop.desktop.profiles import for_bundle, resolve_landmarks

    profile = for_bundle(tgt.app.bundle_id)
    if (
        profile is not None
        and profile.background_hint
        and walk.complete
        and any(n.raw_role.startswith("AXLayoutArea") and not n.children and not n.children_count for n in tree.walk())
        and not m.is_frontmost(tgt.app.pid)
    ):  # Word는 한 번 맨 앞에 와야 본문을 만든다(Office 시험) — 에이전트가 빈 문서 영역에서 헤매지 않게
        data["hint"] = profile.background_hint
    elif tgt.window is not None and getattr(tgt.window, "on_screen", True) is False and tgt.surface not in APP_OWNED:
        data["hint"] = "window is off-screen (another Space); call focus-window before headed actions or screenshot"
    if ctx.fmt == "text":
        from cuop.desktop.text import render
        from cuop.optimizer.filter import prune

        pin_ids: dict[str, int] | None = None
        landmarks: dict[str, str] | None = None
        if (
            profile is not None
            and profile.landmarks
            and root is None
            and tgt.surface == "window"
            and not snap.is_dialog
        ):
            pruned = prune(UISnapshot(id=f"@{sid}", platform=_platform(), app=snap.app, root=shown))
            pin_ids, landmarks = resolve_landmarks(profile, tree, {n.id for n in pruned.root.walk()}, refs)
        data["text"] = render(
            ns, snap, shown, ctx.goal, want_diff=diff, inherit=ctx.auto, pin=pin_ids, landmarks=landmarks
        )
    else:
        data["tree"] = to_json(shown, sid, include_bounds)
    return data


def _revalidate_target(m: Any, tgt: Target) -> None:
    """수집 뒤 발행 · 결과 반환 전 대상 프로세스가 여전히 허용된 같은 세대인지 재검증한다."""
    check_process_generation(m, tgt.app.pid, tgt.proc_start)


def _publish(
    ns: Namespace,
    tgt: Target,
    tree: UIElementNode,
    walk: Any,
    ids: list[str],
    nodes: list[UIElementNode],
    sid: str,
    base: Snapshot | None,
    exhaustive: bool,
    replace_drill: bool = False,
    *,
    raw_tree: UIElementNode | None = None,
    collector_inferred: set[str] | None = None,
    table_inferred: set[str] | None = None,
) -> Snapshot:
    """ref를 refmap에 저장. 토큰 없는 ref의 capture proof는 원본 창 전체의 깊이 제한 없는 완전 읽기에서만 성립한다."""
    origin = raw_tree or tree
    col_inf = collector_inferred or set()
    tbl_inf = table_inferred or set()
    all_inf = col_inf | tbl_inf
    proof = _is_exhaustive(origin, walk.complete, exhaustive)
    dup = twins(origin, inferred_ids=col_inf) if proof else set[tuple[str, str | None, str | None]]()
    raw_keys = {n.id: identity_key(n, inferred=n.id in col_inf) for n in origin.walk()} if proof else {}
    pos = {eid: i for i, eid in enumerate(ids)}
    m = ax()
    _revalidate_target(m, tgt)
    start = tgt.proc_start
    win_id = tgt.window.id if tgt.window else base.window_id if base else None
    refs = {
        n.id: RefEntry(
            token=walk.tokens[pos[n.id]],
            pid=tgt.app.pid,
            proc_start=start,
            role=n.role.value,
            raw_role=n.raw_role,
            name=n.name,
            inferred_name=n.id in all_inf,
            table_label=n.id in tbl_inf,
            native_id=n.native_id,
            window_id=win_id,
            surface=tgt.surface,
            bounds=n.bounds,
            actions=list(n.actions),
            unique=proof and raw_keys.get(n.id, identity_key(n, inferred=n.id in all_inf)) not in dup,
        )
        for n in nodes
    }
    if base is not None:
        return ns.save(base.model_copy(update={"refs": refs}), merge=True, drill=tree.id if replace_drill else None)
    return ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=time.time(),
            app=tgt.app.name,
            pid=tgt.app.pid,
            bundle_id=tgt.app.bundle_id,
            window_id=win_id,
            window_title=tgt.window.title if tgt.window else None,
            surface=tgt.surface,
            is_dialog=bool(tgt.window and tgt.window.subrole in DIALOGS),
            complete=walk.complete,
            refs=refs,
        )  # fmt: skip
    )


def _mark_drill(node: UIElementNode) -> UIElementNode:
    kids = [_mark_drill(c) for c in node.children]
    return node.model_copy(update={"children": kids, "ref": node.ref or node.children_count is not None})


# --- 재식별 ---
def resolve_ref(ns: Namespace, ref: str) -> tuple[Snapshot, str, RefEntry, Any]:
    """한정 ref → 살아 있는 AX 요소. 토큰이 있으면 토큰으로(쌍둥이도 각자), 없으면 capture proof로만."""
    snap, eid, entry = ns.resolve(ref)  # 형식 · 스냅샷 검사 먼저(OS 호출 없이)
    m = ax()
    check_process_generation(
        m,
        entry.pid,
        entry.proc_start,
        gone_code="STALE_REF",
        gone_msg=f"{ref}: the app restarted",
        gone_details={"kind": "retained_object_stale", "reason": "pid", "retryable": False},
    )
    if entry.token is not None:  # 토큰이 있으면 토큰으로만 — 못 쓰면 닮은 요소를 찾지 않고 실패한다
        if not m.HAS_TOKENS:
            raise CuopError("STALE_REF", f"{ref}: this macOS cannot restore element addresses",
                            details={"kind": "retained_object_stale", "reason": "dead"})  # fmt: skip
        return snap, eid, entry, m.resolve(entry.token, entry.pid, entry.raw_role, entry.native_id)
    if not entry.unique or entry.window_id is None:
        raise CuopError(
            "AMBIGUOUS_TARGET",
            f"{ref} was not proven unique when it was captured",
            details={"kind": "identity_not_unique", "retryable": False},
        )
    win = m.window_by_id(entry.window_id, entry.pid)
    tree, walk = m.read_tree(win.el, max_depth=64, timeout_ms=5000)
    check_process_generation(
        m,
        entry.pid,
        entry.proc_start,
        gone_code="STALE_REF",
        gone_msg=f"{ref}: the app restarted",
        gone_details={"kind": "retained_object_stale", "reason": "pid", "retryable": False},
    )
    if not _is_exhaustive(tree, walk.complete, True):
        raise CuopError("TIMEOUT", "live read incomplete", details={"kind": "resolution_identity_unknown"})
    non_identifying = (
        entry.inferred_name
        or entry.role in (Role.TEXTBOX.value, Role.COMBOBOX.value, Role.SLIDER.value)
        or entry.raw_role.split("/", 1)[0] in ("AXTextField", "Edit")
    )
    stable_name = None if non_identifying else entry.name
    key = (entry.raw_role, entry.native_id, stable_name)
    raw_live_inf: Any = getattr(walk, "inferred", ())
    live_inf: set[str] = {f"#{i}" for i in raw_live_inf if isinstance(i, int)}
    hits = [walk.elements[int(n.id[1:])] for n in tree.walk() if identity_key(n, inferred=n.id in live_inf) == key]
    if len(hits) != 1:
        kind = "saved_ref_absent" if not hits else "saved_ref_ambiguous"
        code = "STALE_REF" if not hits else "AMBIGUOUS_TARGET"
        raise CuopError(code, f"{ref}: {len(hits)} live matches", details={"kind": kind, "retryable": False})
    return snap, eid, entry, hits[0]


# --- find · get · is ---
def find(
    ctx: Ctx,
    app: str | None = None,
    window_id: str | None = None,
    role: str | None = None,
    name: str | None = None,
    value: str | None = None,
    text: str | None = None,
    description: str | None = None,
    native_id: str | None = None,
    exact: bool = False,
    root: str | None = None,
    surface: str = "window",
    state: list[str] | None = None,
    timeout_ms: int = 5000,
    count: bool = False,
    first: bool = False,
    last: bool = False,
    nth: int | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    m = ax()
    ns = ctx.ns
    picks = sum(bool(x) for x in (count, first, last, nth is not None))
    if picks > 1:  # 트리를 읽기 전에 검사한다(감사 #19)
        raise CuopError("INVALID_ARGS", "--count, --first, --last and --nth are mutually exclusive")
    if picks and limit is not None:
        raise CuopError("INVALID_ARGS", "--limit applies to the match list; drop it with --count/--first/--last/--nth")
    if root is not None and surface != "window":
        raise CuopError("INVALID_ARGS", "--root and --surface cannot combine")
    if root is not None:
        base, _, entry, el = resolve_ref(ns, root)
        tgt = Target(
            el,
            m.app_by_pid(entry.pid) or m.App(entry.pid, base.app, base.bundle_id, 0, None, None),
            None,
            entry.surface,
            proc_start=entry.proc_start,
        )
    else:
        base, tgt = None, resolve_target(app, window_id, surface)
    tree, walk = m.read_tree(tgt.el, max_depth=64, timeout_ms=timeout_ms)
    _revalidate_target(m, tgt)
    sid, ids = ns.allocate(walk.tokens) if base is None else (base.snapshot_id, ns.allocate(walk.tokens)[1])
    raw_tree = relabel(tree, ids)
    raw_inferred: Any = getattr(walk, "inferred", ())
    collector_inf: set[str] = {ids[i] for i in raw_inferred if isinstance(i, int) and 0 <= i < len(ids)}
    tree, table_inf = annotate_tree(
        tgt.app.bundle_id,
        raw_tree,
        walk_complete=walk.complete,
        root_drill=root is not None,
        surface=tgt.surface,
        has_window=tgt.window is not None,
    )
    want_role = _role_query(role) if role else None
    states = [_state_query(s) for s in state or []]

    def match(field_value: str | None, q: str | None) -> bool:
        if q is None:
            return True
        if field_value is None:
            return False
        a, b = field_value.casefold(), q.casefold()
        return a == b if exact else b in a

    def subtree_has(n: UIElementNode, q: str) -> bool:  # 필드마다 따로 — 노드 · 필드 경계를 넘는 매치는 없다
        return any(match(x, q) for d in n.walk() for x in (d.name, d.value, d.description) if x)

    hits: list[UIElementNode] = []
    for n in tree.walk():
        if want_role is not None and n.role not in want_role:
            continue
        if not (match(n.name, name) and match(n.value, value) and match(n.description, description)):
            continue
        if native_id is not None and n.native_id != native_id:
            continue
        if text is not None and not subtree_has(n, text):
            continue
        if any((s in {x.value for x in n.states}) != want for s, want in states):
            continue
        hits.append(n)
    data: dict[str, Any] = {}
    if want_role is not None and not hits:
        data["roles_present"] = sorted({to_json(n, sid, False)["role"] for n in tree.walk()})
    exact_count = count or last or nth is not None
    if exact_count and not _is_exhaustive(
        raw_tree, walk.complete, True
    ):  # 깊이 제한 · 잘림이 있으면 개수 · 끝 · n번째는 근거가 없다
        raise CuopError("TIMEOUT", "search did not finish within --timeout-ms", details={"kind": "locator_incomplete"})
    if count:
        return {**data, "count": len(hits)}
    total = len(hits)
    if first:
        hits = hits[:1]
    elif last:
        hits = hits[-1:]
    elif nth is not None:
        hits = hits[nth : nth + 1]
    lim = 50 if limit is None else limit
    truncated = bool(lim) and len(hits) > lim
    if truncated:
        hits = hits[:lim]
    # 텍스트 모드는 snapshot처럼 보인 매치를 모두 쓸 수 있게 — 아니면 에이전트가 snapshot에서 본 번호로 ref를 지어내
    # STALE_REF가 난다(Office C회차 PowerPoint 슬라이드 편집 영역 layoutitem, 3번)
    # 비조작 매치는 AX 토큰이 있을 때만(토큰 없는 ref는 다시 찾을 때 다른 surface의 닮은 요소로 갈 수 있다 — Codex)
    token = dict(zip(ids, walk.tokens, strict=False))
    usable = [n for n in hits if n.ref or (ctx.fmt == "text" and token.get(n.id) is not None)]
    full_win = _full_window_scope(
        root_drill=root is not None,
        skeleton=False,
        surface=tgt.surface,
        has_window=tgt.window is not None,
        role=raw_tree.role,
    )
    _publish(
        ns,
        tgt,
        tree,
        walk,
        ids,
        usable,
        sid,
        base,
        exhaustive=full_win,
        raw_tree=raw_tree,
        collector_inferred=collector_inf,
        table_inferred=table_inf,
    )
    pub = {n.id for n in usable}
    matches = [_match(n, sid, n.id in pub) for n in hits]
    if first or last or nth is not None:
        if not matches:
            raise CuopError("ELEMENT_NOT_FOUND", "no element matched", details={"kind": "no_match", **data})
        return {**data, "snapshot_id": sid, "match": matches[0], "complete": walk.complete}
    return {**data, "snapshot_id": sid, "matches": matches, "total_matches": total, "truncated": truncated,
            "complete": walk.complete}  # fmt: skip


def _match(n: UIElementNode, sid: str, usable: bool) -> dict[str, Any]:
    j = to_json(
        n.model_copy(update={"children": [], "ref": usable}), sid, bounds=not n.ref
    )  # 조작 요소가 아니면 bounds도
    j["interactive"] = n.ref
    return j


ROLE_ALIASES = {
    "gridcell": "cell", "img": "image", "radio": "radiobutton", "searchbox": "textfield", "searchfield": "textfield",
    "textarea": "textfield", "textbox": "textfield", "spinbutton": "incrementor", "togglebutton": "button",
    "tree": "outline", "text": "statictext",
}  # fmt: skip


def _role_query(role: str) -> set[Role]:
    from cuop.desktop.present import AD_ROLE

    q = ROLE_ALIASES.get(role.strip().lower(), role.strip().lower())
    hits = {r for r in Role if AD_ROLE.get(r, r.value) == q}
    if not hits:
        raise CuopError("INVALID_ARGS", f"unknown role {role!r}", details={"kind": "unknown_role"})
    return hits


def _state_query(s: str) -> tuple[str, bool]:
    token, _, flag = s.partition("=")
    return token.strip().lower(), flag.strip().lower() not in ("false", "0", "no")


GET_PROPS = ("text", "value", "title", "bounds", "role", "states")
IS_PROPS = ("visible", "enabled", "checked", "focused", "expanded", "selected")


def get(ctx: Ctx, ref: str, property: str = "text") -> dict[str, Any]:  # noqa: A002
    if property not in GET_PROPS:
        raise CuopError("INVALID_ARGS", f"--property must be one of {', '.join(GET_PROPS)}")
    m = ax()
    _, _, entry, el = resolve_ref(ctx.ns, ref)
    node = _live_node(m, el)
    out: dict[str, Any] = {"ref": ref, "property": property}
    if property == "bounds":
        live = node is not None and node.bounds is not None
        b = node.bounds if node is not None and node.bounds is not None else entry.bounds
        out["value"] = {"x": b.x, "y": b.y, "width": b.w, "height": b.h} if b else None
        out["live"] = live
    elif property == "role":
        from cuop.desktop.present import AD_ROLE

        r = Role(entry.role)
        out["value"] = AD_ROLE.get(r, r.value)
    elif property == "states":
        out["value"] = sorted(s.value for s in node.states) if node else []
    elif property == "title":
        out["value"] = entry.name
    elif property == "value":
        out["value"] = node.value if node else None
    else:  # text: 동적 값 승격(inferred_name & !table_label)은 live 실패 시 과거 값을 돌려주지 않는다
        textual = node is not None and node.role in (Role.TEXTBOX, Role.COMBOBOX, Role.DATEFIELD, Role.TIMEFIELD)
        saved_static = entry.name if (not entry.inferred_name or entry.table_label) else None
        live_name = (node.name or (entry.name if entry.table_label else None)) if node is not None else saved_static
        a, b = (
            (node.value, live_name) if node and textual else (live_name, node.value) if node else (saved_static, None)
        )
        out["value"] = a or b
    return out


def window_on_screen(m: Any, entry: RefEntry) -> bool:
    """ref가 속한 창이 현재 Space 화면에 있는지 확인한다(창 id 없거나 앱 소유 surface는 True)."""
    if entry.window_id is None or entry.surface in APP_OWNED:
        return True
    if not hasattr(m, "window_by_id"):
        return True
    try:
        win = m.window_by_id(entry.window_id, entry.pid)
    except CuopError:
        return False
    return getattr(win, "on_screen", True) is not False and not getattr(win, "minimized", False)


def node_visible(m: Any, node: UIElementNode, entry: RefEntry) -> bool:
    """is(visible)과 wait(visible/actionable)이 공유하는 단일 가시성 판정."""
    b = node.bounds
    st = {s.value for s in node.states}
    geom_ok = bool(b and b.w > 0 and b.h > 0) and "hidden" not in st and "offscreen" not in st
    return geom_ok and window_on_screen(m, entry)


def is_(ctx: Ctx, ref: str, property: str = "visible") -> dict[str, Any]:  # noqa: A002
    if property not in IS_PROPS:
        raise CuopError("INVALID_ARGS", f"--property must be one of {', '.join(IS_PROPS)}")
    m = ax()
    _, _, entry, el = resolve_ref(ctx.ns, ref)
    node = _live_node(m, el)
    out: dict[str, Any] = {"ref": ref, "property": property}
    if node is None:
        return {**out, "result": False, "applicable": False}
    st = {s.value for s in node.states}
    if property == "visible":
        out["result"] = node_visible(m, node, entry)
        out["applicable"] = node.bounds is not None
    elif property == "checked":
        out["result"] = "checked" in st or (node.role is Role.TAB and "selected" in st)
        out["applicable"] = node.role in (Role.CHECKBOX, Role.SWITCH, Role.RADIO, Role.TAB, Role.MENUITEM, Role.BUTTON)
    elif property == "expanded":
        out["result"] = "expanded" in st
        out["applicable"] = bool({"expanded", "collapsed"} & st)
    elif property == "enabled":
        out["result"] = "disabled" not in st
        out["applicable"] = True
    else:
        out["result"] = property in st
        out["applicable"] = True
    return out


def _live_node(m: Any, el: Any) -> UIElementNode | None:
    try:
        tree, _ = m.read_tree(el, max_depth=0, timeout_ms=1000)
    except Exception:  # noqa: BLE001 — 읽기 실패 = 저장한 값으로
        return None
    return tree.model_copy(update={"children": []})


# --- 시스템 ---
def permissions(ctx: Ctx, request: bool = False, guide: bool = False) -> dict[str, Any]:
    del ctx
    if request or guide:  # 권한 창 · 설정 창을 띄우는 경로는 사람이 눌러야 한다 → 열지 않는다
        raise CuopError(
            "PLATFORM_NOT_SUPPORTED",
            "cuop never opens permission prompts; grant Accessibility and Screen Recording in System Settings",
        )
    if sys.platform == "win32":
        mod = ax()
    else:
        from cuop.collectors import ax as mod

    def st(ok: bool, what: str) -> dict[str, Any]:
        return {"state": "granted"} if ok else {"state": "denied", "suggestion": f"Grant {what} to the launching app"}

    return {
        "accessibility": st(mod.trusted(), "Accessibility"),
        "screen_recording": st(mod.screen_recording(), "Screen Recording"),
        "automation": {"state": "granted" if sys.platform == "win32" else "unknown"},
    }


def version(ctx: Ctx) -> dict[str, Any]:
    del ctx
    mach = platform.machine()
    arch = {"arm64": "aarch64", "amd64": "x86_64", "x86_64": "x86_64"}.get(
        mach.lower(), mach
    )  # Rust target_arch 이름(agent-desktop과 같게)
    return {"version": pkg_version("cuop"), "target": arch, "os": _platform()}


def status(ctx: Ctx) -> dict[str, Any]:
    ns = ctx.ns
    latest = ns.latest() or {}
    m = ns.manifest
    return {
        "platform": _platform(),
        "version": pkg_version("cuop"),
        "permissions": permissions(ctx),
        "supported_surfaces": list(SURFACES),
        "snapshot_id": latest.get("snapshot_id"),
        "ref_count": latest.get("ref_count"),
        "session_id": ctx.session,
        "tracing": bool(m and m.get("trace") == "on" and not m.get("ended_at")),
        "state_root": str(state_root()),
    }


__all__ = ["Ctx", "find", "get", "is_", "parse_ref", "permissions", "snapshot", "status", "version"]


# --- 목록 ---
def list_apps(ctx: Ctx, app: str | None = None, timeout_ms: int = 5000) -> dict[str, Any]:
    del ctx, timeout_ms
    m = ax()
    rows: list[dict[str, Any]] = []
    for a in m.running_apps():
        if a.policy == 2 and not a.bundle_id:
            continue  # UI 없는 도우미
        if app and app.lower() not in a.name.lower():
            continue
        row: dict[str, Any] = {"name": a.name, "pid": a.pid, "bundle_id": a.bundle_id}
        if a.presentation:
            row["presentation"] = a.presentation
        rows.append(row)
    return {"apps": rows}


def list_windows(ctx: Ctx, app: str | None = None, timeout_ms: int = 5000) -> list[dict[str, Any]]:
    """CG 창 목록(layer 0)을 AX 창과 짝짓는다. AX 요소가 없는 창은 accessible: false (좌표 입력 · 캡처만)."""
    del ctx, timeout_ms
    m = ax()
    apps = {a.pid: a for a in m.running_apps()}
    want = {a.pid for a in apps.values() if a.matches(app)} if app else None
    if app and not want:
        want = {a.pid for a in apps.values() if app.lower() in a.name.lower()}
    cg = m.cg_windows()
    onscreen = {int(w["kCGWindowNumber"]) for w in m.cg_windows(on_screen=True)}
    front = m.frontmost_pid()
    rows: list[dict[str, Any]] = []
    for pid in dict.fromkeys(int(w["kCGWindowOwnerPID"]) for w in cg):
        if want is not None and pid not in want or pid not in apps or not m._permitted(pid):  # pyright: ignore[reportPrivateUsage]
            continue
        ax_wins = {w.id: w for w in m.app_windows(pid)}
        for w in (x for x in cg if int(x["kCGWindowOwnerPID"]) == pid):
            wid = int(w["kCGWindowNumber"])
            aw = ax_wins.get(wid)
            app_name = w.get("kCGWindowOwnerName") or apps[pid].name
            row: dict[str, Any] = {
                "id": f"w-{wid}",
                "title": w.get("kCGWindowName") or (aw.title if aw else None) or app_name,
                "app_name": app_name,
                "pid": pid,
                "is_focused": bool(aw and aw.focused and pid == front),
                "visible": wid in onscreen,
                "accessible": aw is not None,
            }
            b: dict[str, float] = dict(w.get("kCGWindowBounds") or {})
            if {"X", "Y", "Width", "Height"} <= b.keys():
                row["bounds"] = {"x": b["X"], "y": b["Y"], "width": b["Width"], "height": b["Height"]}
            if aw is not None:
                row["minimized"] = aw.minimized
            rows.append(row)
    return rows


def list_displays(ctx: Ctx) -> list[dict[str, Any]]:
    del ctx
    displays: list[dict[str, Any]] = ax().displays()
    ordered = sorted(displays, key=lambda d: (not d["is_primary"], int(d["id"])))
    return [{**d, "id": str(d["id"])} for d in ordered]


def session(
    ctx: Ctx,
    action: str,
    id: str | None = None,  # noqa: A002
    name: str | None = None,
    no_trace: bool = False,
    screenshots: bool = False,
    cursor: bool = False,
    older_than: float | None = None,
    ended: bool = False,
    multi_agent: bool = False,
) -> dict[str, Any]:
    from cuop.desktop import store

    if action not in ("start", "end", "list", "gc"):
        raise CuopError("INVALID_ARGS", "session action must be start, end, list or gc")
    if action == "start":
        # D10: trace는 화면을 찍지 않는다(개인 화면이 남지 않게) — --screenshots는 받되 artifacts는 events
        m = store.start_session(name, trace=not no_trace, artifacts="events", overlay=cursor)
        out = {"session_id": m["id"], "name": m["name"], "trace": m["trace"], "artifacts": m["artifacts"],
               "created_at": m["created_at"], "next": f"export CUOP_SESSION={m['id']}"}  # fmt: skip
        if screenshots:
            out["screenshots"] = "not_recorded"
        if multi_agent:
            out["multi_agent"] = "accepted_only"  # HUD는 세션마다 한 줄 — 에이전트별 색 · 커서는 없다(D10)
        return out
    if action == "end":
        sid = id or ctx.session
        if sid is None:
            raise CuopError("INVALID_ARGS", "session end needs an id (or --session / CUOP_SESSION)")
        m = store.end_session(sid)
        from cuop.overlay import client as hud

        if m.get("overlay") or hud.enabled(store.Namespace(sid)):
            hud.send({"kind": "hide", "session": sid}, spawn=False)
        return {"session_id": sid, "ended_at": m["ended_at"]}
    if action == "list":
        return {"sessions": store.list_sessions()}
    return {"removed": store.gc_sessions(ended_only=ended, older_than=older_than)}
