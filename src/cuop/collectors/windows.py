# pyright: basic
"""Windows 수집기 — `Collector` 프로토콜 구현 (`win_uia` · `win_actions` · `win_system` 기반).

COM/UIA 호출은 블로킹 IPC이므로 전용 워커 스레드 1개에서 직렬로 실행한다.
"""

from __future__ import annotations

import asyncio
import importlib
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from cuop.collectors import win_uia
from cuop.desktop.errors import CuopError
from cuop.schema import Bounds, Role, UIElementNode, UISnapshot

MAX_DEPTH = 60
SETTLE = 0.2


def _actions() -> Any:
    return importlib.import_module("cuop.collectors.win_actions")


def _system() -> Any:
    return importlib.import_module("cuop.collectors.win_system")


def _relabel_tree(node: UIElementNode, id_map: dict[str, str]) -> UIElementNode:
    return node.model_copy(
        update={
            "id": id_map.get(node.id, node.id),
            "children": [_relabel_tree(c, id_map) for c in node.children],
        }
    )


def _find_option(root: Any, option: str, limit: int = 2000) -> Any:
    queue: list[Any] = [root]
    want = win_uia.plain(option).strip()
    while queue and limit > 0:
        cur = queue.pop(0)
        limit -= 1
        for child in win_uia.attr(cur, "AXChildren") or ():
            labels = [win_uia.text(win_uia.attr(child, k)) for k in ("AXTitle", "AXDescription", "AXValue")]
            if want in labels:
                return child
            queue.append(child)
    return None


class WindowsCollector:
    """세션 동안 UIA 요소(RuntimeId 토큰) ↔ element_id(eN)를 안정적으로 유지하는 Windows 수집기."""

    def __init__(self) -> None:
        self._tok_ids: dict[str, str] = {}
        self._el_ids: dict[Any, str] = {}
        self._els: dict[str, Any] = {}
        self._seq = 0
        self._next_id = 1
        self._last_pid: int | None = None
        self._last_win: win_uia.Window | None = None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="uia")

    async def _run[T](self, fn: Callable[..., T], *args: object) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    async def snapshot(self, app: str | None = None) -> UISnapshot:
        return await self._run(self._snapshot, app)

    async def click(self, element_id: str) -> None:
        await self._run(self._click, element_id)

    async def type_text(self, element_id: str | None, text: str, submit: bool = False) -> None:
        await self._run(self._type_text, element_id, text, submit)

    async def select(self, element_id: str, option: str) -> None:
        await self._run(self._select, element_id, option)

    async def window_title(self, app: str) -> str | None:
        return await self._run(self._window_title, app)

    async def capture(self, region: Bounds, width: int, height: int, only_target: bool = False) -> bytes:
        return await self._run(self._capture, region, width, height, only_target)

    async def click_at(self, x: int, y: int) -> None:
        await self._run(self._click_at, x, y)

    async def owner(self, element_id: str) -> str | None:
        return await self._run(self._owner, element_id)

    async def display(self) -> Bounds:
        return await self._run(self._display)

    async def type_keys(self, text: str, submit: bool = False) -> None:
        await self._run(self._type_keys, text, submit)

    def _alloc_id(self, el: Any, tok: str | None) -> str:
        if tok is not None:
            eid = self._tok_ids.get(tok)
            if eid is None:
                eid = f"e{self._next_id}"
                self._next_id += 1
                self._tok_ids[tok] = eid
            self._els[eid] = el
            return eid
        eid = self._el_ids.get(el)
        if eid is None:
            eid = f"e{self._next_id}"
            self._next_id += 1
            self._el_ids[el] = eid
        self._els[eid] = el
        return eid

    def _el(self, element_id: str) -> Any:
        el = self._els.get(element_id)
        if el is None:
            raise LookupError(f"unknown element id {element_id!r}; call observe first")
        return el

    def _resolve_app(self, app: str | None) -> win_uia.App:
        if app is not None:
            try:
                found = win_uia.find_app(app)
            except CuopError as exc:
                raise LookupError(exc.message) from exc
            win_uia.allowed(found.pid)
            return found
        pid = win_uia.frontmost_pid()
        if pid is None:
            raise LookupError("no frontmost application with a window")
        win_uia.allowed(pid)
        found = win_uia.app_by_pid(pid)
        if found is None:
            return win_uia.App(pid=pid, name=str(pid), bundle_id=None, policy=0, path=None, executable=None)
        return found

    def _snapshot(self, app: str | None) -> UISnapshot:
        target_app = self._resolve_app(app)
        try:
            win = win_uia.pick_window(target_app.pid, target_app.name)
        except CuopError as exc:
            raise LookupError(exc.message) from exc
        root_el: Any = win.el if win is not None else win_uia.app_element(target_app.pid)
        tree, walk = win_uia.read_tree(root_el, max_depth=MAX_DEPTH, timeout_ms=5000)
        id_map: dict[str, str] = {}
        for idx, (el, tok) in enumerate(zip(walk.elements, walk.tokens, strict=True)):
            id_map[f"#{idx}"] = self._alloc_id(el, tok)
        root = _relabel_tree(tree, id_map)
        self._last_pid = target_app.pid
        self._last_win = win
        self._seq += 1
        win_title = win.title if win is not None else next(
            (c.name for c in root.children if c.role in (Role.WINDOW, Role.DIALOG)), None
        )
        label = target_app.bundle_id or target_app.name
        return UISnapshot(id=f"s{self._seq}", platform="windows", app=label, window=win_title, root=root)

    def _window_title(self, app: str) -> str | None:
        try:
            found = win_uia.find_app(app)
            win = win_uia.pick_window(found.pid, found.name)
        except CuopError:
            return None
        return win.title if win is not None else None

    def _owner(self, element_id: str) -> str | None:
        el = self._el(element_id)
        pid = win_uia.pid_of(el)
        if not pid:
            return None
        app = win_uia.app_by_pid(pid)
        return (app.bundle_id or app.name) if app is not None else None

    def _display(self) -> Bounds:
        rows = win_uia.displays()
        if not rows:
            return Bounds(x=0, y=0, w=0, h=0)
        b = rows[0]["bounds"]
        return Bounds(x=int(b["x"]), y=int(b["y"]), w=int(b["width"]), h=int(b["height"]))

    def _front(self, el: Any = None) -> int:
        io = _actions()
        if el is not None:
            pid = win_uia.pid_of(el)
            win_el = None
            hwnd = win_uia.window_number(el)
            if hwnd:
                try:
                    win_el = win_uia.window_by_id(hwnd, pid).el
                except CuopError:
                    win_el = None
        elif self._last_pid is not None:
            pid = self._last_pid
            win_el = self._last_win.el if self._last_win is not None else None
        else:
            raise LookupError("call observe first")
        io.guard(pid)
        win_uia.allowed(pid)
        io.raise_window(win_el, pid)
        return pid

    def _click(self, element_id: str) -> None:
        el = self._el(element_id)
        io = _actions()
        pid = win_uia.pid_of(el)
        io.guard(pid)
        win_uia.allowed(pid)
        for action in ("AXPress", "AXOpen", "AXConfirm", "AXPick"):
            if io.perform(el, action) == 0:
                return
        if io.set_attr(el, "AXSelected", True) == 0 or io.set_attr(el, "AXFocused", True) == 0:
            return
        raise RuntimeError(f"cannot click {element_id}")

    def _type_text(self, element_id: str | None, text: str, submit: bool) -> None:
        io = _actions()
        if element_id is None:
            if self._last_pid is None:
                raise LookupError("no focused element; pass target")
            el = win_uia.attr(win_uia.app_element(self._last_pid), "AXFocusedUIElement")
            if el is None:
                raise LookupError("no focused element; pass target")
        else:
            el = self._el(element_id)
        pid = win_uia.pid_of(el)
        io.guard(pid)
        win_uia.allowed(pid)
        if win_uia.attr(el, "AXRole") == "AXComboBox" and element_id is not None:
            self._select(element_id, text)
            return
        if io.set_attr(el, "AXValue", text) != 0:
            self._front(el)
            io.set_attr(el, "AXFocused", True)
            n, total = io.type_unicode(text, pid)
            if n < total:
                raise RuntimeError(f"cannot set text of {element_id or 'focused element'}")
        if submit:
            self._front(el)
            io.key_combo("return", pid)

    def _select(self, element_id: str, option: str) -> None:
        el = self._el(element_id)
        io = _actions()
        sys_mod = _system()
        pid = self._front(el)
        del pid
        combo = win_uia.attr(el, "AXRole") == "AXComboBox"
        item = _find_option(el, option)
        if item is None:
            io.set_attr(el, "AXExpanded", True)
            sys_mod.wait_until(lambda: _find_option(el, option) is not None, 1.0)
            item = _find_option(el, option)
        if item is None and combo:
            io.set_attr(el, "AXExpanded", False)
            if io.set_attr(el, "AXValue", option) != 0:
                raise RuntimeError(f"cannot set {element_id} to {option!r}")
            return
        if item is None:
            raise LookupError(f"no option {option!r} in {element_id}")
        if io.set_attr(item, "AXSelected", True) != 0 and io.perform(item, "AXPress") != 0:
            raise RuntimeError(f"cannot choose option {option!r}")
        if combo:
            io.set_attr(el, "AXExpanded", False)

    def _capture(self, region: Bounds, width: int, height: int, only_target: bool) -> bytes:
        sys_mod = _system()
        self._front()
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "v.png")
            if only_target and self._last_win is not None and self._last_win.id:
                sys_mod.capture(png, window_id=self._last_win.id)
            else:
                sys_mod.capture(png, rect=(region.x, region.y, region.w, region.h))
            sys_mod.shrink(png, width, height)
            return Path(png).read_bytes()

    def _click_at(self, x: int, y: int) -> None:
        io = _actions()
        pid = self._front()
        owner = io.owner_at(x, y)
        if owner != pid:
            raise RuntimeError(f"point ({x}, {y}) is covered by another app; nothing clicked")
        io.mouse_click(x, y, expect=pid)
        time.sleep(SETTLE)

    def _type_keys(self, text: str, submit: bool) -> None:
        io = _actions()
        pid = self._front()
        io.type_unicode(text, pid)
        if submit:
            io.key_combo("return", pid)
        time.sleep(SETTLE)
