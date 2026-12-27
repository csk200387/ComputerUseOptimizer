"""`wait` 명령 · 전역 `--wait-for/--wait-for-gone` · `batch` (agent-desktop commands-system.md)."""

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cuop.desktop.commands import (
    SURFACES,
    Ctx,
    _is_exhaustive,  # pyright: ignore[reportPrivateUsage]
    _pid_alive_state,  # pyright: ignore[reportPrivateUsage]
    _role_query,  # pyright: ignore[reportPrivateUsage]
    _shell_app,  # pyright: ignore[reportPrivateUsage]
    annotate_tree,
    ax,
    check_process_generation,
    node_visible,
    process_generation_state,
    resolve_ref,
    resolve_target,
    snapshot,
    snapshot_pinned,
)
from cuop.desktop.errors import CuopError
from cuop.schema import Role, State, UIElementNode

POLL = 0.2
_ORIG_SNAPSHOT = snapshot


def _io() -> Any:
    if sys.platform == "win32":
        from cuop.collectors import win_actions

        return win_actions
    from cuop.collectors import ax_actions

    return ax_actions


def _sys() -> Any:
    if sys.platform == "win32":
        from cuop.collectors import win_system

        return win_system
    from cuop.collectors import ax_system

    return ax_system
EVENTS = ("window-opened", "window-closed", "app-launched", "app-terminated", "focus-changed", "surface-appeared",
          "surface-dismissed")  # fmt: skip


@dataclass
class Selector:
    raw: str
    roles: set[Role] | None
    text: str | None

    @classmethod
    def parse(cls, raw: str) -> Selector:
        role, sep, text = raw.partition(":")
        roles = _role_query(role) if role.strip() else None
        t = text.strip() if sep else None
        if roles is None and not t:
            raise CuopError("INVALID_ARGS", f"empty selector {raw!r}; use role:text, role, or :text")
        return cls(raw, roles, t or None)

    def matches(self, n: UIElementNode) -> bool:
        if self.roles is not None and n.role not in self.roles:
            return False
        if self.text is None:
            return True
        q = self.text.casefold()
        return any(q in x.casefold() for x in (n.name, n.value, n.description) if x)


@dataclass
class Scope:
    """기다리며 다시 읽을 곳: 원래 프로세스(세대 검증 포함)의 고정된 창(또는 앱 소유 surface)."""

    pid: int
    window_id: int | None
    surface: str = "window"
    app: str | None = None
    bundle_id: str | None = None
    proc_start: int | None = None

    def element(self) -> Any:
        m = ax()
        check_process_generation(m, self.pid, self.proc_start)
        if self.surface == "window":
            if self.window_id is not None:
                return m.window_by_id(self.window_id, self.pid).el
            return m.AXUIElementCreateApplication(self.pid)
        wid = f"w-{self.window_id}" if self.window_id is not None else None
        return resolve_target(self.app, wid, self.surface, pid=self.pid, proc_start=self.proc_start).el


def _poll(check: Callable[[], Any], timeout_ms: int) -> tuple[Any, int]:
    start = time.monotonic()
    deadline = start + timeout_ms / 1000
    while True:
        got = check()
        if got is not None or time.monotonic() >= deadline:
            return got, round((time.monotonic() - start) * 1000)
        time.sleep(POLL)


def selector_wait(
    ctx: Ctx, scope: Scope, selector: str, gone: bool, timeout_ms: int, then_snapshot: bool = True
) -> dict[str, Any]:
    """scope 트리를 다시 읽으며 selector가 나타날 때(gone이면 사라질 때)까지 기다린 뒤 스냅샷을 돌려준다."""
    sel = Selector.parse(selector)
    m = ax()
    last_error: dict[str, str] | None = None

    def check() -> Any:
        nonlocal last_error
        try:
            el = scope.element()
            if el is None:
                # 원인이 확인되지 않은 None(읽기 오류 등)은 gone 확정 근거로 쓰지 않는다
                return None
            tree, walk = m.read_tree(el, max_depth=64, timeout_ms=3000)
        except CuopError as e:
            surface_absent = e.code == "ELEMENT_NOT_FOUND" and (e.details or {}).get("kind") == "surface_absent"
            if gone and (
                e.code == "WINDOW_NOT_FOUND"
                or surface_absent
                or (e.code == "POLICY_DENIED" and _pid_confirmed_gone(m, scope.pid, scope.proc_start))
            ):
                return {"gone": True, "target_absent": True}
            last_error = {"code": e.code, "message": e.message}
            return None
        if not _pid_still_valid(m, scope.pid, scope.proc_start):
            return None
        tree, _ = annotate_tree(
            scope.bundle_id,
            tree,
            walk_complete=walk.complete,
            surface=scope.surface,
            has_window=scope.window_id is not None,
        )
        hit = any(sel.matches(n) for n in tree.walk())
        if gone and not hit and _is_exhaustive(tree, walk.complete, True):
            return {"gone": True}
        if not gone and hit:
            return {}
        return None

    got, elapsed = _poll(check, timeout_ms)
    if got is None:
        details: dict[str, Any] = {"kind": "wait_timeout", "selector": selector, "timeout_ms": timeout_ms}
        if last_error:
            details["last_error"] = last_error
        raise CuopError("TIMEOUT", f"{'gone ' if gone else ''}wait for {selector!r} timed out", details=details)
    if got.get("target_absent") or not then_snapshot:
        return {**got, "matched_selector": selector, "elapsed_ms": elapsed}
    wid = f"w-{scope.window_id}" if scope.window_id is not None else None
    if snapshot is not _ORIG_SNAPSHOT:
        snap = (
            snapshot(ctx, window_id=wid, surface=scope.surface, interactive_only=True, compact=True)
            if wid is not None
            else snapshot(ctx, app=scope.app, surface=scope.surface, interactive_only=True, compact=True)
        )
    else:
        snap = snapshot_pinned(
            ctx,
            pid=scope.pid,
            proc_start=scope.proc_start,
            app=scope.app,
            window_id=wid,
            surface=scope.surface,
            interactive_only=True,
            compact=True,
        )
    return {**snap, **got, "matched_selector": selector, "elapsed_ms": elapsed}


def _pick_scope_window(m: Any, pid: int, app_name: str, policy: int) -> Any:
    """scope_of용 창 선택: 일시적 AX/CG 실패는 INTERNAL을 올려 앱 전체 범위로 넓어지지 않게 한다."""
    if (
        hasattr(m, "_pick_window_checked")
        and getattr(m, "pick_window", None) is getattr(m, "_ORIG_PICK_WINDOW", object())
        and getattr(m, "app_windows", None) is getattr(m, "_ORIG_APP_WINDOWS", object())
    ):
        win, ax_err = m._pick_window_checked(pid, app_name)
        if win is None and ax_err:
            raise CuopError(
                "INTERNAL",
                f"could not read windows for {app_name!r} via AX",
                details={"app": app_name, "pid": pid, "kind": "ax_read_error"},
            )
    else:
        win = m.pick_window(pid, app_name)
    if win is not None and win.id is None:
        raise CuopError("WINDOW_NOT_FOUND", f"{app_name!r} window has no stable window id to watch")
    if win is None and policy == 0:
        raise CuopError("WINDOW_NOT_FOUND", f"Application {app_name!r} has no matching window to watch")
    return win


def scope_of(ctx: Ctx, command: str, args: dict[str, Any]) -> Scope:
    """명령이 다룬 곳 — ref 액션은 ref의 원래 창, press는 --app/--window-id, snapshot은 그 대상."""
    del command
    m = ax()
    ref = args.get("ref") or (args.get("to") if args.get("wait_for_scope", "to") == "to" else args.get("from_"))
    if ref:
        snap, _, e, _ = resolve_ref(ctx.ns, ref)
        app = m.app_by_pid(e.pid)
        return Scope(
            e.pid,
            e.window_id,
            e.surface,
            app.name if app else None,
            app.bundle_id if app else snap.bundle_id,
            e.proc_start,
        )
    surface = str(args.get("surface") or "window")
    if surface not in SURFACES:
        raise CuopError("INVALID_ARGS", f"unknown surface {surface!r}", details={"supported_surfaces": list(SURFACES)})
    if surface == "dock":
        dock = m.find_app(_shell_app(m, "DOCK_APP", "com.apple.dock"))
        return Scope(dock.pid, None, "dock", dock.name, dock.bundle_id, m.process_start(dock.pid))
    if surface == "menu-bar-extras" and not args.get("app"):
        cc = m.find_app(_shell_app(m, "EXTRAS_APP", "com.apple.controlcenter"))
        return Scope(cc.pid, None, "menu-bar-extras", cc.name, cc.bundle_id, m.process_start(cc.pid))
    if wid := args.get("window_id"):
        wid_num = int(str(wid).removeprefix("w-"))
        if a := args.get("app"):
            app_obj = m.find_app(a)
            w = m.window_by_id(wid_num, app_obj.pid)
            return Scope(
                app_obj.pid,
                w.id,
                surface,
                app=app_obj.name,
                bundle_id=app_obj.bundle_id,
                proc_start=m.process_start(app_obj.pid),
            )
        w = m.window_by_id(wid_num)
        app = m.app_by_pid(w.pid)
        return Scope(
            w.pid,
            w.id,
            surface,
            app=app.name if app else None,
            bundle_id=app.bundle_id if app else None,
            proc_start=m.process_start(w.pid),
        )
    if a := args.get("app"):
        app = m.find_app(a)
        pstart = m.process_start(app.pid)
        if surface in ("menubar", "menu", "menu-bar-extras", "focused", "dock", "alert"):
            return Scope(app.pid, None, surface, app.name, app.bundle_id, pstart)
        win = _pick_scope_window(m, app.pid, app.name, app.policy)
        return Scope(
            app.pid, win.id if win else None, surface, app=app.name, bundle_id=app.bundle_id, proc_start=pstart
        )
    pid = m.frontmost_pid()
    if pid is None:
        raise CuopError("APP_NOT_FOUND", "no frontmost app to wait on")
    m.allowed(pid)
    app = m.app_by_pid(pid)
    pstart = m.process_start(pid)
    if surface in ("menubar", "menu", "menu-bar-extras", "focused", "dock", "alert"):
        return Scope(pid, None, surface, app.name if app else None, app.bundle_id if app else None, pstart)
    win = _pick_scope_window(m, pid, app.name if app else str(pid), app.policy if app is not None else 0)
    return Scope(
        pid,
        win.id if win else None,
        surface,
        app=app.name if app else None,
        bundle_id=app.bundle_id if app else None,
        proc_start=pstart,
    )


def _need_allowed_app(app: str | None, running: bool = False) -> list[Any]:
    """허용 목록이 있으면 이벤트 · 알림은 허용된 앱을 지정해야 한다(다른 앱의 이름 · 창 · 포커스가 새지 않게)."""
    m = ax()
    if m.allow_list() is None:
        return []
    apps = list(m.running_apps())
    hits = [m._permitted(a.pid) for a in apps if app and a.matches(app)]  # pyright: ignore[reportPrivateUsage]
    if app is None or not (any(hits) or (not hits and not running)):  # 아직 안 뜬 앱은 결과를 낼 때 다시 거른다
        raise CuopError("POLICY_DENIED", "name an allowed app: this session is limited to allowed apps",
                        details={"kind": "app_not_allowed"})  # fmt: skip
    return apps


# --- wait 명령 ---
def wait(
    ctx: Ctx,
    ms: int | None = None,
    element: str | None = None,
    predicate: str = "exists",
    value: str | None = None,
    action: str = "click",
    window: str | None = None,
    text: str | None = None,
    count: int | None = None,
    menu: bool = False,
    menu_closed: bool = False,
    notification: bool = False,
    event: str | None = None,
    window_id: str | None = None,
    app: str | None = None,
    timeout: int = 30000,
) -> dict[str, Any]:
    # --notification --text = 그 글자가 든 새 알림(모드 둘이 아니라 필터, 감사 #20)
    modes = [ms is not None, element is not None, window is not None and event is None,
             text is not None and not notification, menu or menu_closed, notification, event is not None]  # fmt: skip
    if sum(modes) != 1:
        raise CuopError("INVALID_ARGS", "give exactly one wait mode: MS, --element, --window, --text, --menu, --event")
    if ms is not None:
        time.sleep(ms / 1000)
        return {"waited_ms": ms}
    m = ax()
    if notification:  # 시작 시점에 보이던 알림을 기준선으로, 새 알림(배너 포함)이 나타날 때까지
        init_running = _need_allowed_app(app, running=True)
        from pathlib import Path

        sys_mod = _sys()

        tainted_names: set[str] = set()

        def _record_denied(running: list[Any]) -> None:
            if m.allow_list() is None:
                return
            for a in running:
                if not m._permitted(a.pid):  # pyright: ignore[reportPrivateUsage]
                    tainted_names.add(a.name.casefold())
                    if a.path:
                        tainted_names.add(Path(a.path).stem.casefold())

        # 초기 허용 검사 시점에 실행 중이던 비허용 앱도 바로 오염 목록에 잠근다
        _record_denied(init_running)

        def _app_ok(notif_app: str) -> bool:
            if not app:
                return True
            cand = notif_app.strip().casefold()
            if not cand:
                return False
            running = m.running_apps()
            matched_apps = [a for a in running if a.matches(app) and m._permitted(a.pid)]  # pyright: ignore[reportPrivateUsage]
            if m.allow_list() is not None:
                # 허용 목록 세션: 대기 구간 중 비허용 앱과 표시 이름이 한 번이라도 겹치면 계속 차단
                _record_denied(running)
                if cand in tainted_names:
                    return False
                allowed_names = {a.name.casefold() for a in matched_apps} if matched_apps else {app.strip().casefold()}
                return cand in allowed_names
            names = {app.strip().casefold()}
            for a in matched_apps:
                names.add(a.name.casefold())
                if a.bundle_id:
                    names.add(a.bundle_id.casefold())
                    names.add(a.bundle_id.rsplit(".", 1)[-1].casefold())
                if a.path:
                    names.add(Path(a.path).stem.casefold())
            return cand in names

        def all_raw() -> list[tuple[Any, tuple[str, str, str]]]:
            return [(el, (r["app_name"] or "", r["title"] or "", r["body"] or "")) for el, r in sys_mod.notifications()]

        seen_rows: set[tuple[str, str, str]] = set()
        seen_els: list[Any] = []

        def _el_seen(el: Any) -> bool:
            return el is not None and any(x == el for x in seen_els)

        def _remember(el: Any, row: tuple[str, str, str]) -> None:
            seen_rows.add(row)
            if el is not None and not _el_seen(el):
                seen_els.append(el)

        # 기준선(요소 정체성 + 내용) + 시작 시 비허용 앱 표시 이름을 모두 잠근다
        for el, row in all_raw():
            _remember(el, row)
        _record_denied(m.running_apps())
        q = (text or "").casefold()

        def note_check() -> Any:
            raw_items = all_raw()
            _record_denied(m.running_apps())
            new: list[tuple[str, str, str]] = []
            for el, item in raw_items:
                if not _app_ok(item[0]):
                    _remember(el, item)
                    continue
                if item in seen_rows or _el_seen(el):
                    continue
                if not q or q in item[1].casefold() or q in item[2].casefold():
                    new.append(item)
            return {"found": True, "notification": {"app_name": new[0][0]}} if new else None

        got, elapsed = _poll(note_check, timeout)
        if got is None:
            raise CuopError("TIMEOUT", "no new notification", details={"kind": "wait_timeout", "timeout_ms": timeout})
        return {**got, "elapsed_ms": elapsed}
    if element is not None:
        return _wait_element(ctx, element, predicate, value, action, timeout)
    if window is not None and event is None:

        def win_check() -> Any:
            for a in (
                [m.find_app(app)] if app else [x for x in m.running_apps() if x.policy == 0 and m._permitted(x.pid)]
            ):  # pyright: ignore[reportPrivateUsage]
                for w in m.app_windows(a.pid):
                    if w.title and window.casefold() in w.title.casefold():
                        return {"found": True, "window": {"id": w.ref_id, "title": w.title, "app": a.name}}
            return None

        got, elapsed = _poll(win_check, timeout)
        if got is None:
            raise CuopError(
                "TIMEOUT", f"no window titled {window!r}", details={"kind": "wait_timeout", "timeout_ms": timeout}
            )
        return {**got, "elapsed_ms": elapsed}
    if text is not None:
        scope = scope_of(ctx, "wait", {"app": app, "window_id": window_id})

        def text_check() -> Any:
            try:
                tree, walk = m.read_tree(scope.element(), max_depth=64, timeout_ms=3000)
            except CuopError as e:
                if e.code == "INTERNAL":
                    return None
                raise
            if not _pid_still_valid(m, scope.pid, scope.proc_start):
                return None
            tree, _ = annotate_tree(
                scope.bundle_id,
                tree,
                walk_complete=walk.complete,
                surface=scope.surface,
                has_window=scope.window_id is not None,
            )
            n = sum(1 for x in tree.walk() if any(text.casefold() in (f or "").casefold() for f in (x.name, x.value)))
            if count is None and n:
                return {"found": True, "count": n}
            if count is not None and n == count and _is_exhaustive(tree, walk.complete, True):
                return {"found": True, "count": n}
            return None

        got, elapsed = _poll(text_check, timeout)
        if got is None:
            raise CuopError(
                "TIMEOUT", f"text {text!r} not seen", details={"kind": "wait_timeout", "timeout_ms": timeout}
            )
        return {**got, "elapsed_ms": elapsed}
    if menu or menu_closed:
        a = m.find_app(app) if app else m.app_by_pid(m.frontmost_pid() or -1)
        if a is None:
            raise CuopError("APP_NOT_FOUND", "no app to watch for menus")
        m.allowed(a.pid)  # 대상을 안 주면 맨 앞 앱 — 허용 목록 밖이면 메뉴 상태도 읽지 않는다
        pstart = m.process_start(a.pid)
        io = _io()

        def menu_check() -> Any:
            if not _pid_still_valid(m, a.pid, pstart):
                return None
            if hasattr(io, "open_surfaces_checked") and getattr(io, "open_surfaces", None) is getattr(
                io, "_ORIG_OPEN_SURFACES", object()
            ):
                surfs, ok = io.open_surfaces_checked(a.pid, None)
            else:
                surfs, ok = io.open_surfaces(a.pid, None), True
            if not _pid_still_valid(m, a.pid, pstart):
                return None
            is_open = "menu" in surfs
            if menu:
                return {"found": True, "open": True} if is_open else None
            # menu_closed: AX 읽기가 완전할 때만 닫힘으로 확정한다(일시적 오류는 닫힘 증거가 아님)
            return {"found": True, "open": False} if (ok and not is_open) else None

        got, elapsed = _poll(menu_check, timeout)
        if got is None:
            raise CuopError(
                "TIMEOUT", "menu state did not change", details={"kind": "wait_timeout", "timeout_ms": timeout}
            )
        return {**got, "elapsed_ms": elapsed}
    assert event is not None
    return wait_event(Baseline.take(event, app), window_id, window, timeout)


def _wait_element(ctx: Ctx, ref: str, predicate: str, value: str | None, action: str, timeout: int) -> dict[str, Any]:
    if predicate not in ("exists", "enabled", "visible", "actionable", "value"):
        raise CuopError("INVALID_ARGS", "--predicate must be exists, enabled, visible, actionable or value")
    if predicate == "value" and value is None:
        raise CuopError("INVALID_ARGS", "--predicate value needs --value")
    m = ax()

    def check() -> Any:
        try:
            _, _, entry, el = resolve_ref(ctx.ns, ref)
            tree, walk = m.read_tree(el, max_depth=0, timeout_ms=1000)
            if not walk.complete or tree.truncated:
                return None
            visible = node_visible(m, tree, entry)
            if not _pid_still_valid(m, entry.pid, entry.proc_start):
                return None
        except CuopError as e:
            if e.code in ("STALE_REF", "AMBIGUOUS_TARGET"):
                raise
            return None
        enabled = State.DISABLED not in tree.states
        ok = {
            "exists": True,
            "enabled": enabled,
            "visible": visible,
            "actionable": visible
            and enabled
            and (
                action not in ("type", "set-value", "clear") or "SetValue" in tree.actions or tree.role is Role.TEXTBOX
            ),
            "value": (tree.value or tree.name or "") == value,
        }[predicate]
        return {"found": True, "predicate": predicate} if ok else None

    got, elapsed = _poll(check, timeout)
    if got is None:
        raise CuopError("TIMEOUT", f"{ref} did not satisfy {predicate}", details={"kind": "wait_timeout",
                        "predicate": predicate, "timeout_ms": timeout})  # fmt: skip
    return {**got, "elapsed_ms": elapsed}


# --- 이벤트 대기: 시작 시점 기준선과 새로 읽은 값을 비교 ---
def _pid_still_valid(m: Any, pid: int, proc_start: int | None) -> bool:
    """저장한 PID가 아직 같은 세대의 허용 프로세스인지 매 폴링마다 재검증한다(PID 재사용 · 비허용 격리)."""
    return process_generation_state(m, pid, proc_start) == "same"


def _pid_confirmed_gone(m: Any, pid: int, proc_start: int | None) -> bool:
    """원래 프로세스가 실제로 종료 · 재시작됐을 때만 True(일시적 세대 조회 · NSRunningApplication 누락은 False)."""
    st = process_generation_state(m, pid, proc_start)
    if st == "gone":
        return True
    if st != "denied":
        return False
    # allowed/NSRunningApplication 일시 누락으로 denied가 돼도 같은 세대가 살아 있거나 커널에 남아 있으면 종료 아님
    if not hasattr(m, "process_start"):
        return _pid_alive_state(m, pid) is False
    cur = m.process_start(pid)
    if proc_start is not None and cur == proc_start:
        return False
    if proc_start is not None and cur is not None:
        return True
    if cur is None:
        return _pid_alive_state(m, pid) is False
    return False  # proc_start is None and cur is not None -> 세대 불확실


@dataclass
class Baseline:
    event: str
    app: str | None
    pid: int | None
    windows: set[int]
    pids: set[int]
    focus: tuple[int | None, int | None]
    surfaces: set[str]
    proc_start: int | None = None

    @classmethod
    def take(cls, event: str, app: str | None) -> Baseline:
        if event not in EVENTS:
            raise CuopError("INVALID_ARGS", f"--event must be one of {', '.join(EVENTS)}")
        if event.startswith("surface") and app is None:
            raise CuopError("INVALID_ARGS", f"--event {event} needs --app")
        _need_allowed_app(app)  # desktop_run은 wait()를 거치지 않고 여기로 온다
        m = ax()
        pid = None
        pstart = None
        if app is not None:
            try:
                pid = m.find_app(app).pid
                pstart = m.process_start(pid)
            except CuopError as e:
                if e.code != "APP_NOT_FOUND" or event == "focus-changed":
                    raise
        base_windows: set[int] = set()
        if event in ("window-opened", "window-closed"):
            base_windows, wins_ok = _windows_checked(pid, pstart)
            if not wins_ok:
                raise CuopError(
                    "INTERNAL",
                    "could not establish complete window baseline via CG",
                    details={"kind": "cg_ownership_unavailable"},
                )
        base_focus: tuple[int | None, int | None] = (None, None)
        if event == "focus-changed":
            base_focus, focus_ok = _focus_checked()
            if not focus_ok:
                raise CuopError(
                    "INTERNAL",
                    "could not establish complete focus baseline via AX",
                    details={"kind": "ax_read_error"},
                )
        base_surfaces: set[str] = set()
        if event.startswith("surface") and pid is not None:
            base_surfaces, surfs_ok = _surfaces_checked(pid, pstart)
            if not surfs_ok:
                raise CuopError(
                    "INTERNAL",
                    "could not establish complete baseline surfaces via AX",
                    details={"kind": "ax_read_error"},
                )
        return cls(
            event,
            app,
            pid,
            base_windows,
            {a.pid for a in m.running_apps()},
            base_focus,
            base_surfaces,
            pstart,
        )


def _windows_checked(pid: int | None, proc_start: int | None = None) -> tuple[set[int], bool]:
    if _windows is not _ORIG_WINDOWS:
        return set(_windows(pid, proc_start)), True
    m = ax()
    if pid is not None and not _pid_still_valid(m, pid, proc_start):
        return set(), False
    if hasattr(m, "cg_windows_checked") and getattr(m, "cg_windows", None) is getattr(m, "_ORIG_CG_WINDOWS", object()):
        rows, cg_ok = m.cg_windows_checked()
    else:
        rows, cg_ok = m.cg_windows(), True
    if not cg_ok:
        return set(), False
    if pid is not None and not _pid_still_valid(m, pid, proc_start):
        return set(), False
    return {
        int(w["kCGWindowNumber"])
        for w in rows
        if (pid is None and m._permitted(int(w["kCGWindowOwnerPID"])))  # pyright: ignore[reportPrivateUsage]
        or (pid is not None and int(w["kCGWindowOwnerPID"]) == pid)
    }, True


def _windows(pid: int | None, proc_start: int | None = None) -> set[int]:
    return _windows_checked(pid, proc_start)[0]


_ORIG_WINDOWS = _windows


def _focus_checked() -> tuple[tuple[int | None, int | None], bool]:
    if _focus is not _ORIG_FOCUS:
        return _focus(), True
    m = ax()
    if hasattr(m, "frontmost_pid_checked") and getattr(m, "frontmost_pid", None) is getattr(
        m, "_ORIG_FRONTMOST_PID", object()
    ):
        pid, fm_ok = m.frontmost_pid_checked()
    else:
        pid, fm_ok = m.frontmost_pid(), True
    if not fm_ok:
        return (None, None), False
    if pid is None or (hasattr(m, "_permitted") and not m._permitted(pid)):  # pyright: ignore[reportPrivateUsage]
        return (None, None), True
    if hasattr(m, "verified_focused_window_checked") and getattr(m, "verified_focused_window", None) is getattr(
        m, "_ORIG_VERIFIED_FOCUSED_WINDOW", object()
    ):
        fw, fw_ok = m.verified_focused_window_checked(pid)
    else:
        verify = getattr(m, "verified_focused_window", None)
        fw = verify(pid) if callable(verify) else m.steady(m.AXUIElementCreateApplication(pid), "AXFocusedWindow")
        fw_ok = True
    if not fw_ok:
        return (pid, None), False
    if fw is not None:
        wnum = m.window_number(fw) or m.window_number(fw)
        if wnum is None:
            return (pid, None), False  # 포커스 창은 읽었으나 창 번호를 못 읽으면 불완전
        if hasattr(m, "_cg_owners"):
            owners = m._cg_owners()
            if wnum not in owners:
                return (pid, None), False  # 재시도로 복구된 창 번호도 CG 소유권이 확인돼야 한다
            if owners[wnum] != pid:
                return (pid, None), True
        return (pid, wnum), True
    return (pid, None), True


def _focus() -> tuple[int | None, int | None]:
    return _focus_checked()[0]


_ORIG_FOCUS = _focus


def _surfaces_checked(pid: int | None, proc_start: int | None = None) -> tuple[set[str], bool]:
    if _surfaces is not _ORIG_SURFACES:
        return set(_surfaces(pid, proc_start)), True
    if pid is None:
        return set(), True
    m = ax()
    if not _pid_still_valid(m, pid, proc_start):
        return set(), False
    io = _io()

    if hasattr(m, "verified_focused_window_checked") and getattr(m, "verified_focused_window", None) is getattr(
        m, "_ORIG_VERIFIED_FOCUSED_WINDOW", object()
    ):
        win, fw_ok = m.verified_focused_window_checked(pid)
    else:
        verify = getattr(m, "verified_focused_window", None)
        win = verify(pid) if callable(verify) else m.attr(m.AXUIElementCreateApplication(pid), "AXFocusedWindow")
        fw_ok = True
    if hasattr(io, "open_surfaces_checked") and getattr(io, "open_surfaces", None) is getattr(
        io, "_ORIG_OPEN_SURFACES", object()
    ):
        surfs, s_ok = io.open_surfaces_checked(pid, win)
    else:
        surfs, s_ok = io.open_surfaces(pid, win), True
    if not _pid_still_valid(m, pid, proc_start):
        return set(), False
    return set(surfs), fw_ok and s_ok


def _surfaces(pid: int | None, proc_start: int | None = None) -> set[str]:
    return _surfaces_checked(pid, proc_start)[0]


_ORIG_SURFACES = _surfaces


def wait_event(base: Baseline, window_id: str | None, window: str | None, timeout: int) -> dict[str, Any]:
    m = ax()
    if base.pid is None and base.app and base.event in ("app-terminated", "window-closed", "surface-dismissed"):
        return {"found": True, "event": base.event, "target_unresolved": True}

    def check() -> Any:
        ev = base.event
        if ev == "app-launched":
            new = [a for a in m.running_apps() if a.pid not in base.pids and (not base.app or a.matches(base.app))
                   and m._permitted(a.pid)]  # fmt: skip  # pyright: ignore[reportPrivateUsage]
            return {"found": True, "app": {"name": new[0].name, "pid": new[0].pid}} if new else None
        if ev == "app-terminated":
            if base.pid is not None:
                st = process_generation_state(m, base.pid, base.proc_start)
                if st in ("gone", "denied"):
                    gone = _pid_confirmed_gone(m, base.pid, base.proc_start)
                elif st == "unknown":
                    gone = False
                else:  # st == "same": 확정 세대 일치 시 생존 확정, 세대 None일 때만 커널 · 앱 부재 확정 시 종료
                    gone = base.proc_start is None and _pid_alive_state(m, base.pid) is False
            else:
                alive = {a.pid for a in m.running_apps()}
                gone = any(_pid_alive_state(m, p) is False for p in base.pids - alive)
            return {"found": True} if gone else None
        if ev in ("window-opened", "window-closed"):
            pid = base.pid
            pstart = base.proc_start
            if pid is not None and not _pid_still_valid(m, pid, pstart):
                if ev == "window-closed" and _pid_confirmed_gone(m, pid, pstart):
                    closed = set(base.windows)
                    if window_id:
                        closed &= {int(window_id.removeprefix("w-"))}
                    return {"found": True, "window": {"id": f"w-{sorted(closed)[0]}"}} if closed else None
                return None  # 원래 프로세스 종료(재사용) 또는 일시적 세대 조회 실패
            if pid is None and base.app:  # 기다리는 동안 앱이 뜬 경우
                hits = [a for a in m.running_apps() if a.matches(base.app) and m._permitted(a.pid)]  # pyright: ignore[reportPrivateUsage]
                if not hits:
                    return None
                pid = hits[0].pid
                pstart = m.process_start(pid)
            now, now_ok = _windows_checked(pid, pstart)
            if not now_ok:
                return None
            diff = (now - base.windows) if ev == "window-opened" else (base.windows - now)
            if window_id:
                diff &= {int(window_id.removeprefix("w-"))}
            if window and ev == "window-opened":
                diff = {w for w in diff if (x := _title(pid, w, pstart)) and window.casefold() in x.casefold()}
                if pid is not None and not _pid_still_valid(m, pid, pstart):
                    return None
            return {"found": True, "window": {"id": f"w-{sorted(diff)[0]}"}} if diff else None
        if ev == "focus-changed":
            if base.pid is not None and not _pid_still_valid(m, base.pid, base.proc_start):
                return None
            now, now_ok = _focus_checked()
            if not now_ok:
                return None
            if base.pid is not None and not _pid_still_valid(m, base.pid, base.proc_start):
                return None
            if now[0] == base.focus[0] and now[1] is None:
                return None  # 같은 앱의 창을 못 읽은 것은 바뀐 증거가 아니다
            if base.pid is not None and now[0] != base.pid:
                return None  # 앱을 지정했으면 그 앱이 포커스를 받거나 창을 바꾼 것만(허용 목록이면 항상 지정된다)
            return (
                {"found": True, "focus": {"pid": now[0], "window_id": f"w-{now[1]}" if now[1] else None}}
                if now != base.focus
                else None
            )
        if base.pid is not None and not _pid_still_valid(m, base.pid, base.proc_start):
            return (
                {"found": True, "surfaces": sorted(base.surfaces)}
                if ev == "surface-dismissed" and base.surfaces and _pid_confirmed_gone(m, base.pid, base.proc_start)
                else None
            )
        now_s, now_ok = _surfaces_checked(base.pid, base.proc_start)
        if not now_ok:
            return None  # 일시적 AX 오류 · 수집 중 세대 변경은 surface 변화 증거로 쓰지 않는다
        diff_s = (now_s - base.surfaces) if ev == "surface-appeared" else (base.surfaces - now_s)
        return {"found": True, "surfaces": sorted(diff_s)} if diff_s else None

    got, elapsed = _poll(check, timeout)
    if got is None:
        raise CuopError("TIMEOUT", f"no {base.event} event", details={"kind": "wait_timeout", "timeout_ms": timeout,
                        "baseline_counts": {"windows": len(base.windows), "apps": len(base.pids)}})  # fmt: skip
    return {**got, "event": base.event, "elapsed_ms": elapsed}


def _title(pid: int | None, wid: int, proc_start: int | None = None) -> str | None:
    if pid is None:
        return None
    m = ax()
    if not _pid_still_valid(m, pid, proc_start):
        return None
    return next((w.title for w in m.app_windows(pid) if w.id == wid), None)
