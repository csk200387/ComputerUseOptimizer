"""WBS 2.2 사전 UI 테이블 · 창 탐지 보강 · AX 정규화 · 자동 필터 우선순위 단위 테스트 — OS 독립(가짜 AX 객체만 사용)."""
# pyright: reportPrivateUsage=false

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import Client
from mcp.types import TextContent
from pydantic import ValidationError

from cuop.desktop import actions as A
from cuop.desktop import cli, mcp, present, profiles, text
from cuop.desktop import commands as C
from cuop.desktop import system as S
from cuop.desktop import waits as W
from cuop.desktop.errors import CuopError
from cuop.desktop.store import Namespace, RefEntry, Snapshot
from cuop.optimizer.diff import diff as tree_diff
from cuop.optimizer.filter import _decor, _echo, prune, task_filter
from cuop.schema import Bounds, Role, State, UIElementNode, UISnapshot

_DEFAULT_ML_BOUNDS = Bounds(x=0, y=0, w=1000, h=700)
_DEFAULT_WIN_BOUNDS = Bounds(x=0, y=0, w=800, h=600)
_DEFAULT_OFF_BOUNDS = Bounds(x=10, y=20, w=800, h=600)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("CUOP_HOME", str(home))
    monkeypatch.setenv("CUOP_OVERLAY", "0")
    for key in ("CUOP_SESSION", "CUOP_ALLOW_APPS", "CUOP_JEV", "CUOP_STEP_LOG"):
        monkeypatch.delenv(key, raising=False)
    text._jev_cache.clear()
    return home


# ---------------------------------------------------------------------------
# Helpers for deterministic monkeypatched AX / desktop tests
# ---------------------------------------------------------------------------


def _empty_attrs() -> dict[str, Any]:
    return {}


def _empty_actions() -> list[str]:
    return []


def _empty_settable() -> dict[str, tuple[int, bool]]:
    return {}


def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


def _const(value: Any) -> Callable[..., Any]:
    def _fn(*_args: Any, **_kwargs: Any) -> Any:
        return value

    return _fn


@dataclass(eq=False)
class _FakeAXEl:
    """Identity-compared fake AXUIElement node for monkeypatched ax.py tests."""

    attrs: dict[str, Any] = field(default_factory=_empty_attrs)
    attr_err: int = 0
    actions: list[str] = field(default_factory=_empty_actions)
    actions_err: int = 0
    settable: dict[str, tuple[int, bool]] = field(default_factory=_empty_settable)
    tok: str | None = None
    wid: int | None = None
    owner_pid: int | None = 1
    owner_err: int = 0
    advertised: list[str] | None = None


def _install_fake_walk(monkeypatch: pytest.MonkeyPatch, ax_mod: Any) -> list[Any]:
    """Monkeypatch ax.py traversal hooks so read_tree/_walk run deterministically on _FakeAXEl trees."""
    visited: list[Any] = []

    def copy_multi(el: Any, attr_names: tuple[str, ...], _flags: int, _out: Any) -> tuple[int, list[Any] | None]:
        assert isinstance(el, _FakeAXEl), f"unexpected non-AX element passed to AX API: {el!r}"
        visited.append(el)
        if el.attr_err:
            return el.attr_err, None
        return 0, [el.attrs.get(name) for name in attr_names]

    def copy_actions(el: Any, _out: Any) -> tuple[int, list[str] | None]:
        assert isinstance(el, _FakeAXEl)
        if el.actions_err:
            return el.actions_err, None
        return 0, list(el.actions)

    def is_settable(el: Any, name: str, _out: Any) -> tuple[int, bool]:
        assert isinstance(el, _FakeAXEl)
        return el.settable.get(name, (0, False))

    def copy_attr_names(el: Any, _out: Any) -> tuple[int, list[str]]:
        assert isinstance(el, _FakeAXEl)
        names = el.advertised if el.advertised is not None else list(el.attrs)
        return 0, names

    def fake_is_ax(el: Any) -> bool:
        return isinstance(el, _FakeAXEl)

    def fake_token(el: Any) -> str | None:
        return el.tok if isinstance(el, _FakeAXEl) else None

    def fake_attr(el: Any, name: str) -> Any:
        return el.attrs.get(name) if isinstance(el, _FakeAXEl) else None

    def fake_get_pid(el: Any, _out: Any) -> tuple[int, int]:
        if not isinstance(el, _FakeAXEl):
            return -25202, 0
        if el.owner_err:
            return el.owner_err, 0
        if el.owner_pid is not None:
            return 0, el.owner_pid
        return -25204, 0

    monkeypatch.setattr(ax_mod, "AXUIElementCopyMultipleAttributeValues", copy_multi)
    monkeypatch.setattr(ax_mod, "AXUIElementCopyActionNames", copy_actions)
    monkeypatch.setattr(ax_mod, "AXUIElementIsAttributeSettable", is_settable)
    monkeypatch.setattr(ax_mod, "AXUIElementCopyAttributeNames", copy_attr_names)
    monkeypatch.setattr(ax_mod, "AXUIElementGetPid", fake_get_pid)
    monkeypatch.setattr(ax_mod, "is_ax_element", fake_is_ax)
    monkeypatch.setattr(ax_mod, "token", fake_token)
    monkeypatch.setattr(ax_mod, "attr", fake_attr)
    monkeypatch.setattr(ax_mod, "superscripts", _noop)
    monkeypatch.setattr(ax_mod, "set_timeout", _noop)
    return visited


def _install_fake_app_windows(
    monkeypatch: pytest.MonkeyPatch,
    ax_mod: Any,
    *,
    ax_windows: Any = (),
    focused: Any = None,
    main: Any = None,
    cg_all: list[dict[str, Any]] | None = None,
    cg_onscreen: list[dict[str, Any]] | None = None,
) -> None:
    """Monkeypatch ax.app_windows dependencies deterministically."""
    app_sentinel = object()

    def create_app(_pid: int) -> Any:
        return app_sentinel

    def fake_attr(el: Any, name: str) -> Any:
        assert el is app_sentinel
        if name == "AXWindows":
            return ax_windows
        if name == "AXFocusedWindow":
            return focused
        if name == "AXMainWindow":
            return main
        return None

    def fake_is_ax(el: Any) -> bool:
        return isinstance(el, _FakeAXEl)

    def fake_get_pid(el: Any, _out: Any) -> tuple[int, int]:
        assert isinstance(el, _FakeAXEl)
        if el.owner_err:
            return el.owner_err, 0
        if el.owner_pid is None:
            return -25204, 0
        return 0, el.owner_pid

    def copy_multi(el: Any, attr_names: tuple[str, ...], _flags: int, _out: Any) -> tuple[int, list[Any] | None]:
        assert isinstance(el, _FakeAXEl)
        if el.attr_err:
            return el.attr_err, None
        return 0, [el.attrs.get(name) for name in attr_names]

    def fake_wid(el: Any) -> int | None:
        return el.wid if isinstance(el, _FakeAXEl) else None

    def fake_cg_all(_opts: Any, _null_id: Any) -> list[dict[str, Any]]:
        return list(cg_all or ())

    def fake_cg_windows(*, on_screen: bool = True) -> list[dict[str, Any]]:
        del on_screen
        return list(cg_onscreen or ())

    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", create_app)
    monkeypatch.setattr(ax_mod, "attr", fake_attr)
    monkeypatch.setattr(ax_mod, "is_ax_element", fake_is_ax)
    monkeypatch.setattr(ax_mod, "AXUIElementGetPid", fake_get_pid)
    monkeypatch.setattr(ax_mod, "AXUIElementCopyMultipleAttributeValues", copy_multi)
    monkeypatch.setattr(ax_mod, "window_number", fake_wid)
    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", fake_cg_all)
    monkeypatch.setattr(ax_mod, "cg_windows", fake_cg_windows)


def _moonlight_window(
    xs: tuple[int, ...] = (900, 700, 800),
    *,
    names: tuple[str | None, ...] | None = None,
    same_native_id: bool = False,
    window_bounds: Bounds | None = _DEFAULT_ML_BOUNDS,
    button_bounds: tuple[Bounds | None, ...] | None = None,
    extra_children: list[UIElementNode] | None = None,
    children_count: int | None = None,
    truncated: bool = False,
) -> UIElementNode:
    buttons: list[UIElementNode] = []
    for i, x in enumerate(xs):
        nid = (
            "ApplicationWindow_QMLTYPE_1.ToolBar_QMLTYPE_2.NavigableToolButton_QMLTYPE_3"
            if same_native_id
            else f"ApplicationWindow_QMLTYPE_1.ToolBar_QMLTYPE_2.NavigableToolButton_QMLTYPE_{10 + i}"
        )
        b = button_bounds[i] if button_bounds is not None else Bounds(x=x, y=10, w=40, h=40)
        buttons.append(
            UIElementNode(
                id=f"#{i + 1}",
                role=Role.BUTTON,
                raw_role="AXButton",
                name=names[i] if names is not None else None,
                native_id=nid,
                bounds=b,
                ref=True,
                actions=("Click",),
            )
        )
    return UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Moonlight",
        bounds=window_bounds,
        children=[*buttons, *(extra_children or [])],
        children_count=children_count,
        truncated=truncated,
    )


def _dcm_window(*, popup_name: str | None = None, slider_name: str | None = None) -> UIElementNode:
    return UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Digital Color Meter",
        bounds=Bounds(x=0, y=0, w=400, h=300),
        children=[
            UIElementNode(
                id="#1",
                role=Role.COMBOBOX,
                raw_role="AXPopUpButton",
                name=popup_name,
                native_id="_NS:98",
                ref=True,
                actions=("Click",),
            ),
            UIElementNode(
                id="#2",
                role=Role.SLIDER,
                raw_role="AXSlider",
                name=slider_name,
                native_id="_NS:50",
                ref=True,
                actions=("SetValue",),
            ),
        ],
    )


def _stickies_window() -> UIElementNode:
    return UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Stickies",
        bounds=Bounds(x=0, y=0, w=300, h=200),
        children=[
            UIElementNode(
                id="#1",
                role=Role.SCROLLAREA,
                raw_role="AXScrollArea",
                native_id="_NS:149",
                ref=True,
                actions=("Scroll",),
                children=[
                    UIElementNode(
                        id="#2",
                        role=Role.TEXTBOX,
                        raw_role="AXTextArea",
                        native_id="_NS:153",
                        ref=True,
                        actions=("SetValue", "SetFocus"),
                    )
                ],
            )
        ],
    )


# ===========================================================================
# 1. AX type safety (ax.py)
# ===========================================================================


def test_ax_type_guards_safely_reject_non_ax_objects() -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    foundation = pytest.importorskip("Foundation")

    bad_values: list[Any] = [
        None,
        True,
        False,
        0,
        42,
        "AXWindow",
        [1, 2],
        object(),
        foundation.NSArray.array(),
    ]
    for bad in bad_values:
        assert ax_mod.is_ax_element(bad) is False
        assert ax_mod.token(bad) is None
        assert ax_mod.window_number(bad) is None

    # Positive check: local CF AXUIElement for current process (in-process struct, no app launch)
    self_app = ax_mod.AXUIElementCreateApplication(os.getpid())
    assert ax_mod.is_ax_element(self_app) is True


def test_read_tree_raises_element_not_found_for_invalid_root() -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    foundation = pytest.importorskip("Foundation")

    bad_roots: list[Any] = [None, False, 123, "bad", [1], object(), foundation.NSArray.array()]
    for bad in bad_roots:
        with pytest.raises(CuopError) as exc:
            ax_mod.read_tree(bad)
        assert exc.value.code == "ELEMENT_NOT_FOUND"


def test_walk_skips_invalid_child_elements_safely(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    foundation = pytest.importorskip("Foundation")
    visited = _install_fake_walk(monkeypatch, ax_mod)

    # Direct _walk call with invalid elements returns None without touching AX APIs
    w = ax_mod.Walk(deadline=1e12, max_depth=10)
    invalid_direct: list[Any] = [None, True, 42, 3.14, "str", b"bytes", [], (), {}, foundation.NSArray.array()]
    for bad in invalid_direct:
        assert ax_mod._walk(bad, 0, w, 0) is None
    assert visited == []

    good_child = _FakeAXEl(attrs={"AXRole": "AXButton", "AXTitle": "OK"}, actions=["AXPress"], tok="tok-btn")
    root = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Main",
            "AXChildren": [
                None,
                True,
                False,
                99,
                1.5,
                "not-an-el",
                b"raw",
                [good_child],
                (good_child,),
                {"k": "v"},
                foundation.NSArray.array(),
                good_child,
            ],
        },
        tok="tok-win",
    )
    tree, walk = ax_mod.read_tree(root)
    assert visited == [root, good_child]
    assert [c.name for c in tree.children] == ["OK"]
    assert tree.id == "#0" and tree.children[0].id == "#1"
    assert walk.elements == [root, good_child]
    assert walk.tokens == ["tok-win", "tok-btn"]

    # Non-iterable / string / bytes AXChildren values also fail safely without crashing
    weird_values: list[Any] = [42, "abc", b"xyz"]
    for weird_kids in weird_values:
        weird_root = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Weird", "AXChildren": weird_kids})
        node, _ = ax_mod.read_tree(weird_root)
        assert node.children == []


# ===========================================================================
# 2. Window detection & ownership validation (ax.py)
# ===========================================================================


def test_app_windows_merges_and_deduplicates_main_and_focused(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    # Case 1: AXWindows=[] -> merges distinct AXFocusedWindow and AXMainWindow with accurate flags
    w_foc = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Focused",
            "AXPosition": (10, 20),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=101,
        owner_pid=42,
    )
    w_main = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Main",
            "AXPosition": (30, 40),
            "AXSize": (900, 700),
            "AXMinimized": False,
        },
        wid=102,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[],
        focused=w_foc,
        main=w_main,
        cg_all=[
            {"kCGWindowNumber": 101, "kCGWindowOwnerPID": 42},
            {"kCGWindowNumber": 102, "kCGWindowOwnerPID": 42},
        ],
        cg_onscreen=[],
    )
    wins = ax_mod.app_windows(42)
    assert [
        (
            w.id,
            w.title,
            w.focused,
            w.main,
            w.on_screen,
            w.extra["attrs_ok"],
            w.extra["minimized_known"],
            w.extra["cg_verified"],
        )
        for w in wins
    ] == [
        (101, "Focused", True, False, False, True, True, True),
        (102, "Main", False, True, False, True, True, True),
    ]

    # Case 2: AXWindows=[] and AXFocusedWindow + AXMainWindow point to the same window -> deduplicated with both flags
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[],
        focused=w_foc,
        main=w_foc,
        cg_all=[{"kCGWindowNumber": 101, "kCGWindowOwnerPID": 42}],
        cg_onscreen=[],
    )
    same = ax_mod.app_windows(42)
    assert len(same) == 1
    assert same[0].id == 101 and same[0].focused is True and same[0].main is True

    # Case 3: Duplicate across AXWindows + distinct wrapper objects sharing wid in AXFocusedWindow/AXMainWindow
    w_ax = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (1000, 800),
            "AXMinimized": False,
        },
        wid=201,
        owner_pid=42,
    )
    w_foc_alias = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (1000, 800),
            "AXMinimized": False,
        },
        wid=201,
        owner_pid=42,
    )
    w_main_alias = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (1000, 800),
            "AXMinimized": False,
        },
        wid=201,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w_ax, w_ax],
        focused=w_foc_alias,
        main=w_main_alias,
        cg_all=[{"kCGWindowNumber": 201, "kCGWindowOwnerPID": 42}],
        cg_onscreen=[{"kCGWindowNumber": 201, "kCGWindowOwnerPID": 42}],
    )
    deduped = ax_mod.app_windows(42)
    assert len(deduped) == 1
    assert deduped[0].el is w_ax
    assert deduped[0].focused is True and deduped[0].main is True and deduped[0].on_screen is True
    assert deduped[0].extra["cg_verified"] is True and deduped[0].extra["minimized_known"] is True


def test_app_windows_rejects_invalid_ownership_role_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    foundation = pytest.importorskip("Foundation")

    wrong_pid = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Foreign"}, wid=301, owner_pid=999)
    unknown_pid = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Unknown"}, wid=302, owner_pid=None)
    wrong_role = _FakeAXEl(attrs={"AXRole": "AXGroup", "AXTitle": "NotWindow"}, wid=303, owner_pid=42)
    attr_error = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Broken"}, attr_err=-25204, wid=304, owner_pid=42)
    cg_mismatch = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "SpoofCG"}, wid=305, owner_pid=42)
    ax_attr_err = _FakeAXEl(attrs={"AXRole": "AXWindow"}, attr_err=-25204, wid=306, owner_pid=42)

    cg_rows = [
        {"kCGWindowNumber": 301, "kCGWindowOwnerPID": 999},
        {"kCGWindowNumber": 305, "kCGWindowOwnerPID": 777},  # CG owner != 42
        {"kCGWindowNumber": 306, "kCGWindowOwnerPID": 42},
    ]

    for bad_foc, bad_main in (
        (wrong_pid, unknown_pid),
        (wrong_role, attr_error),
        (cg_mismatch, foundation.NSArray.array()),
    ):
        _install_fake_app_windows(
            monkeypatch,
            ax_mod,
            ax_windows=[wrong_pid, cg_mismatch, foundation.NSArray.array()],
            focused=bad_foc,
            main=bad_main,
            cg_all=cg_rows,
            cg_onscreen=[],
        )
        assert ax_mod.app_windows(42) == []

    # AXWindows entry with multi-attr read error records attrs_ok=False (filtered out for off-Space fallback)
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[ax_attr_err],
        focused=None,
        main=None,
        cg_all=cg_rows,
        cg_onscreen=[],
    )
    got = ax_mod.app_windows(42)
    assert len(got) == 1 and got[0].id == 306 and got[0].extra["attrs_ok"] is False


def test_is_hidden_handles_explicit_values_fallback_and_ipc_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    def create_app(pid: int) -> str:
        return f"app-{pid}"

    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", create_app)

    # Direct bool from AXHidden
    monkeypatch.setattr(ax_mod, "AXUIElementCopyAttributeValue", _const((0, False)))
    assert ax_mod.is_hidden(42) is False
    monkeypatch.setattr(ax_mod, "AXUIElementCopyAttributeValue", _const((0, True)))
    assert ax_mod.is_hidden(42) is True

    # Unsupported / no value (-25205 / -25212) falls back to NSRunningApplication.isHidden()
    for err_code in (-25205, -25212):
        monkeypatch.setattr(ax_mod, "AXUIElementCopyAttributeValue", _const((err_code, None)))
        monkeypatch.setattr(
            ax_mod,
            "NSRunningApplication",
            SimpleNamespace(runningApplicationWithProcessIdentifier_=_const(SimpleNamespace(isHidden=_const(False)))),
        )
        assert ax_mod.is_hidden(42) is False
        monkeypatch.setattr(
            ax_mod,
            "NSRunningApplication",
            SimpleNamespace(runningApplicationWithProcessIdentifier_=_const(SimpleNamespace(isHidden=_const(True)))),
        )
        assert ax_mod.is_hidden(42) is True
        monkeypatch.setattr(
            ax_mod,
            "NSRunningApplication",
            SimpleNamespace(runningApplicationWithProcessIdentifier_=_const(None)),
        )
        assert ax_mod.is_hidden(42) is None

    # IPC error (-25204) returns None (unknown), never False
    monkeypatch.setattr(ax_mod, "AXUIElementCopyAttributeValue", _const((-25204, None)))
    assert ax_mod.is_hidden(42) is None


def test_pick_window_visible_precedence_and_multi_focused_ambiguity(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    def mk(
        wid: int | None,
        *,
        on_screen: bool = True,
        minimized: bool = False,
        focused: bool = False,
        main: bool = False,
        subrole: str | None = "AXStandardWindow",
        bounds: Bounds | None = _DEFAULT_WIN_BOUNDS,
        attrs_ok: bool = True,
    ) -> Any:
        return ax_mod.Window(
            el=object(),
            id=wid,
            title=f"W{wid}",
            pid=42,
            bounds=bounds,
            minimized=minimized,
            focused=focused,
            on_screen=on_screen,
            subrole=subrole,
            main=main,
            extra={"attrs_ok": attrs_ok},
        )

    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))

    # Visible window always takes precedence over off-Space window even if off-Space claims focused+main
    vis = mk(1, on_screen=True, focused=False, main=False)
    off = mk(2, on_screen=False, focused=True, main=True)
    monkeypatch.setattr(ax_mod, "app_windows", _const([off, vis]))
    picked = ax_mod.pick_window(42, "Edge")
    assert picked is vis

    # Multiple visible windows BOTH claiming focused=True -> raises AMBIGUOUS_TARGET instead of picking [0]
    foc1 = mk(10, on_screen=True, focused=True, main=False, subrole="AXStandardWindow")
    foc2 = mk(11, on_screen=True, focused=True, main=False, subrole="AXStandardWindow")
    monkeypatch.setattr(ax_mod, "app_windows", _const([foc1, foc2]))
    with pytest.raises(CuopError) as exc:
        ax_mod.pick_window(42, "Edge")
    assert exc.value.code == "AMBIGUOUS_TARGET"
    assert "visible" in exc.value.message
    assert [c["id"] for c in exc.value.details["candidates"]] == ["w-10", "w-11"]


def test_pick_window_offspace_fallback_and_disambiguation(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    def off_win(
        wid: int | None,
        *,
        minimized: bool = False,
        focused: bool = False,
        main: bool = False,
        subrole: str | None = "AXStandardWindow",
        bounds: Bounds | None = _DEFAULT_OFF_BOUNDS,
        attrs_ok: bool = True,
        cg_verified: bool = True,
        minimized_known: bool = True,
    ) -> Any:
        return ax_mod.Window(
            el=object(),
            id=wid,
            title=f"Off-{wid}",
            pid=42,
            bounds=bounds,
            minimized=minimized,
            focused=focused,
            on_screen=False,
            subrole=subrole,
            main=main,
            extra={"attrs_ok": attrs_ok, "cg_verified": cg_verified, "minimized_known": minimized_known},
        )

    valid = off_win(100)

    # Hidden (True) or unknown hidden (None) blocks off-Space fallback
    monkeypatch.setattr(ax_mod, "app_windows", _const([valid]))
    monkeypatch.setattr(ax_mod, "is_hidden", _const(True))
    assert ax_mod.pick_window(42, "Discord") is None
    monkeypatch.setattr(ax_mod, "is_hidden", _const(None))
    assert ax_mod.pick_window(42, "Discord") is None

    # With is_hidden=False, invalid off-Space candidates fail
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))
    invalid_candidates = [
        off_win(101, minimized=True),
        off_win(None),
        off_win(102, bounds=None),
        off_win(103, bounds=Bounds(x=0, y=0, w=0, h=600)),
        off_win(104, bounds=Bounds(x=0, y=0, w=800, h=0)),
        off_win(105, attrs_ok=False),
        off_win(106, cg_verified=False),
        off_win(107, minimized_known=False),
    ]
    monkeypatch.setattr(ax_mod, "app_windows", _const(invalid_candidates))
    assert ax_mod.pick_window(42, "Discord") is None

    # Disambiguation ladder:
    # 1) single valid off-Space window
    monkeypatch.setattr(ax_mod, "app_windows", _const([*invalid_candidates, valid]))
    assert ax_mod.pick_window(42, "Discord") is valid

    # 2) multiple off-Space -> single focused
    w1 = off_win(201, focused=True, main=False)
    w2 = off_win(202, focused=False, main=True)
    monkeypatch.setattr(ax_mod, "app_windows", _const([w2, w1]))
    assert ax_mod.pick_window(42, "Edge") is w1

    # 3) no unique focused -> single main
    w3 = off_win(203, focused=False, main=True)
    w4 = off_win(204, focused=False, main=False)
    monkeypatch.setattr(ax_mod, "app_windows", _const([w4, w3]))
    assert ax_mod.pick_window(42, "Edge") is w3

    # 4) no unique focused/main -> single AXStandardWindow
    w5 = off_win(205, focused=False, main=False, subrole="AXStandardWindow")
    w6 = off_win(206, focused=False, main=False, subrole="AXDialog")
    monkeypatch.setattr(ax_mod, "app_windows", _const([w6, w5]))
    assert ax_mod.pick_window(42, "Edge") is w5

    # 5) still tied -> AMBIGUOUS_TARGET
    w7 = off_win(207, focused=False, main=False, subrole="AXStandardWindow")
    w8 = off_win(208, focused=False, main=False, subrole="AXStandardWindow")
    monkeypatch.setattr(ax_mod, "app_windows", _const([w7, w8]))
    with pytest.raises(CuopError) as exc:
        ax_mod.pick_window(42, "Edge")
    assert exc.value.code == "AMBIGUOUS_TARGET"
    assert "off-screen" in exc.value.message
    assert [c["id"] for c in exc.value.details["candidates"]] == ["w-207", "w-208"]


# ===========================================================================
# 3. AX normalization & ghost-link cleanup (ax.py)
# ===========================================================================


@pytest.mark.parametrize("container_role", ["AXRow", "AXOutlineRow", "AXTable", "AXOutline", "AXCell"])
@pytest.mark.parametrize("hops", [1, 2])
def test_readonly_appkit_textfield_normalizes_within_two_hops(
    monkeypatch: pytest.MonkeyPatch, container_role: str, hops: int
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    cell_field = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True},
        actions=["AXPress", "AXShowMenu"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
        tok="tok-cell",
    )
    inner = (
        _FakeAXEl(attrs={"AXRole": "AXGroup", "AXChildren": [cell_field]}, tok="tok-grp") if hops == 2 else cell_field
    )
    container = _FakeAXEl(attrs={"AXRole": container_role, "AXChildren": [inner]}, tok="tok-cont")
    root = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "System Info", "AXChildren": [container]}, tok="tok-win")

    tree, _ = ax_mod.read_tree(root)
    leaf = next(n for n in tree.walk() if n.raw_role == "AXTextField")
    assert leaf.role is Role.TEXT
    assert leaf.name == "Hardware"
    assert leaf.value is None
    assert leaf.raw_role == "AXTextField"
    assert leaf.ref is True
    assert leaf.actions == ("Click", "RightClick")


def test_readonly_textfield_confirmed_non_settable_via_unsupported_and_no_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    passive_cell = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Default"},
        actions=[],
        settable={"AXValue": (-25205, False), "AXFocused": (-25212, False)},
    )
    row = _FakeAXEl(attrs={"AXRole": "AXRow", "AXChildren": [passive_cell]})
    tree, _ = ax_mod.read_tree(row)
    cell = tree.children[0]
    assert cell.role is Role.TEXT
    assert cell.name == "Default" and cell.value is None
    assert cell.raw_role == "AXTextField"
    assert cell.ref is False and cell.actions == ()


@pytest.mark.parametrize(
    ("case", "parent_chain", "attrs", "settable"),
    [
        ("outside_table", ["AXWindow"], {"AXRole": "AXTextField", "AXValue": "Label"}, {}),
        (
            "three_hops_deep",
            ["AXRow", "AXGroup", "AXGroup"],
            {"AXRole": "AXTextField", "AXValue": "Label"},
            {},
        ),
        (
            "value_settable",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXValue": "Editable"},
            {"AXValue": (0, True), "AXFocused": (0, False)},
        ),
        (
            "focused_settable",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXValue": "Focusable"},
            {"AXValue": (0, False), "AXFocused": (0, True)},
        ),
        (
            "value_settable_ipc_error",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXValue": "UnknownVal"},
            {"AXValue": (-25204, False), "AXFocused": (0, False)},
        ),
        (
            "focused_settable_ipc_error",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXValue": "UnknownFoc"},
            {"AXValue": (0, False), "AXFocused": (-25204, False)},
        ),
        (
            "disabled",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXValue": "Dimmed", "AXEnabled": False},
            {},
        ),
        (
            "has_placeholder",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXValue": "Text", "AXPlaceholderValue": "Enter name"},
            {},
        ),
        (
            "search_field_subrole",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXSubrole": "AXSearchField", "AXValue": "query"},
            {},
        ),
        (
            "secure_field_subrole",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField", "AXValue": "secret"},
            {},
        ),
        (
            "has_title",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXTitle": "Name", "AXValue": "Val"},
            {},
        ),
        (
            "has_description",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXDescription": "Desc", "AXValue": "Val"},
            {},
        ),
        (
            "empty_value",
            ["AXRow"],
            {"AXRole": "AXTextField", "AXValue": "   "},
            {},
        ),
    ],
)
def test_readonly_textfield_normalization_exclusions(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    parent_chain: list[str],
    attrs: dict[str, Any],
    settable: dict[str, tuple[int, bool]],
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    merged_settable = {"AXValue": (0, False), "AXFocused": (0, False), **settable}
    leaf = _FakeAXEl(attrs=attrs, actions=["AXPress"], settable=merged_settable)
    cur = leaf
    for role_name in reversed(parent_chain):
        cur = _FakeAXEl(attrs={"AXRole": role_name, "AXChildren": [cur]})

    tree, _ = ax_mod.read_tree(cur)
    found = next(n for n in tree.walk() if n.raw_role.startswith("AXTextField"))
    assert found.role is Role.TEXTBOX, f"case {case!r} must NOT normalize to Role.TEXT"


def test_nested_ghost_axlink_drops_enabled_and_disabled_leaves_with_contiguous_indices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    ghost_enabled = _FakeAXEl(
        attrs={"AXRole": "AXLink"},
        actions=[],
        actions_err=0,
        tok="tok-ghost-en",
    )
    ghost_disabled = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXEnabled": False},
        actions=[],
        actions_err=-25200,  # SwiftUI phantom disabled AXLink returns kAXErrorFailure on CopyActionNames
        tok="tok-ghost-dis",
    )
    real_text = _FakeAXEl(
        attrs={"AXRole": "AXStaticText", "AXValue": "Privacy Policy"},
        tok="tok-text",
    )
    parent_link = _FakeAXEl(
        attrs={
            "AXRole": "AXLink",
            "AXTitle": "Privacy Policy",
            "AXEnabled": True,
            "AXChildren": [ghost_enabled, ghost_disabled, real_text],
        },
        actions=["AXPress"],
        tok="tok-link",
    )
    sibling_btn = _FakeAXEl(
        attrs={"AXRole": "AXButton", "AXTitle": "Continue"},
        actions=["AXPress"],
        tok="tok-btn",
    )
    root = _FakeAXEl(
        attrs={"AXRole": "AXWindow", "AXTitle": "Welcome", "AXChildren": [parent_link, sibling_btn]},
        tok="tok-root",
    )

    tree, walk = ax_mod.read_tree(root)

    # Both ghost AXLinks were dropped cleanly; only real_text remains under parent_link
    link_node = tree.children[0]
    assert link_node.role is Role.LINK and link_node.name == "Privacy Policy"
    assert len(link_node.children) == 1
    assert link_node.children[0].role is Role.TEXT and link_node.children[0].name == "Privacy Policy"

    # Contiguous #0..#3 indices matching Walk.elements and Walk.tokens
    nodes = list(tree.walk())
    assert [n.id for n in nodes] == ["#0", "#1", "#2", "#3"]
    assert walk.count == 4
    assert walk.elements == [root, parent_link, real_text, sibling_btn]
    assert walk.tokens == ["tok-root", "tok-link", "tok-text", "tok-btn"]


@pytest.mark.parametrize(
    ("case", "parent_attrs", "parent_actions", "child_attrs", "child_actions", "child_actions_err", "child_attr_err"),
    [
        (
            "unnamed_parent_link",
            {"AXRole": "AXLink", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink"},
            [],
            0,
            0,
        ),
        (
            "unactionable_parent_link",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            [],
            {"AXRole": "AXLink"},
            [],
            0,
            0,
        ),
        (
            "disabled_parent_link_with_enabled_child",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": False},
            ["AXPress"],
            {"AXRole": "AXLink"},
            [],
            0,
            0,
        ),
        (
            "disabled_parent_link_with_disabled_child",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": False},
            ["AXPress"],
            {"AXRole": "AXLink", "AXEnabled": False},
            [],
            -25200,
            0,
        ),
        (
            "enabled_child_actions_error",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink"},
            [],
            -25204,
            0,
        ),
        (
            "enabled_child_has_action",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink"},
            ["AXPress"],
            0,
            0,
        ),
        (
            "disabled_child_has_action",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink", "AXEnabled": False},
            ["AXShowMenu"],
            0,
            0,
        ),
        (
            "child_has_name",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink", "AXTitle": "Sublink"},
            [],
            0,
            0,
        ),
        (
            "disabled_child_has_name",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink", "AXTitle": "Sublink", "AXEnabled": False},
            [],
            -25200,
            0,
        ),
        (
            "child_has_value",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink", "AXValue": "https://example.com"},
            [],
            0,
            0,
        ),
        (
            "child_has_desc",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink", "AXHelp": "Opens docs"},
            [],
            0,
            0,
        ),
        (
            "child_has_focused_state",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink", "AXFocused": True},
            [],
            0,
            0,
        ),
        (
            "disabled_child_also_focused",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink", "AXEnabled": False, "AXFocused": True},
            [],
            -25200,
            0,
        ),
        (
            "child_has_children",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink", "AXChildren": [_FakeAXEl(attrs={"AXRole": "AXStaticText", "AXValue": "Inner"})]},
            [],
            0,
            0,
        ),
        (
            "disabled_child_has_children",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {
                "AXRole": "AXLink",
                "AXEnabled": False,
                "AXChildren": [_FakeAXEl(attrs={"AXRole": "AXStaticText", "AXValue": "Inner"})],
            },
            [],
            -25200,
            0,
        ),
        (
            "child_attr_ipc_error",
            {"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True},
            ["AXPress"],
            {"AXRole": "AXLink"},
            [],
            0,
            -25204,
        ),
    ],
)
def test_nested_axlink_preserved_when_ghost_preconditions_fail(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    parent_attrs: dict[str, Any],
    parent_actions: list[str],
    child_attrs: dict[str, Any],
    child_actions: list[str],
    child_actions_err: int,
    child_attr_err: int,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    child = _FakeAXEl(
        attrs=child_attrs,
        attr_err=child_attr_err,
        actions=child_actions,
        actions_err=child_actions_err,
    )
    parent = _FakeAXEl(attrs={**parent_attrs, "AXChildren": [child]}, actions=parent_actions)

    tree, _ = ax_mod.read_tree(parent)
    assert len(tree.children) == 1, f"case {case!r} must preserve child AXLink"


def test_menu_extra_falls_back_to_axhelp_when_unnamed(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    unnamed_extra = _FakeAXEl(
        attrs={"AXRole": "AXMenuBarItem", "AXSubrole": "AXMenuExtra", "AXHelp": "Wi-Fi, connected"},
        actions=["AXPress"],
    )
    named_extra = _FakeAXEl(
        attrs={"AXRole": "AXMenuBarItem", "AXSubrole": "AXMenuExtra", "AXTitle": "Battery", "AXHelp": "100% charged"},
        actions=["AXPress"],
    )
    desc_extra = _FakeAXEl(
        attrs={"AXRole": "AXMenuBarItem", "AXSubrole": "AXMenuExtra", "AXDescription": "Clock", "AXHelp": "12:00"},
        actions=["AXPress"],
    )
    regular_item = _FakeAXEl(
        attrs={"AXRole": "AXMenuBarItem", "AXHelp": "Should not become name"},
        actions=["AXPress"],
    )
    bar = _FakeAXEl(attrs={"AXRole": "AXMenuBar", "AXChildren": [unnamed_extra, named_extra, desc_extra, regular_item]})
    tree, _ = ax_mod.read_tree(bar)
    assert [c.name for c in tree.children] == ["Wi-Fi, connected", "Battery", "Clock", None]
    assert tree.children[0].raw_role == "AXMenuBarItem/AXMenuExtra"


# ===========================================================================
# 4. Filter & auto-filter priority (filter.py)
# ===========================================================================


def test_echo_and_decor_preserve_actionful_text_while_pruning_passive() -> None:
    clickable_echo = UIElementNode(
        id="e2", role=Role.TEXT, raw_role="AXTextField", name="Hardware", ref=True, actions=("Click", "RightClick")
    )
    passive_echo = UIElementNode(id="e3", role=Role.TEXT, raw_role="AXStaticText", name="Save")
    clickable_decor = UIElementNode(
        id="e4", role=Role.TEXT, raw_role="AXTextField", name="•", ref=True, actions=("Click",)
    )
    passive_decor = UIElementNode(id="e5", role=Role.TEXT, raw_role="AXStaticText", name="•")
    passive_generic_decor = UIElementNode(id="e6", role=Role.GENERIC, raw_role="AXGroup", name=" — ")

    row_parent = UIElementNode(id="e10", role=Role.ROW, raw_role="AXRow", name="Hardware", children=[clickable_echo])
    btn_parent = UIElementNode(id="e11", role=Role.BUTTON, raw_role="AXButton", name="Save", children=[passive_echo])

    assert _echo(clickable_echo, row_parent, [clickable_echo]) is False
    assert _echo(passive_echo, btn_parent, [passive_echo]) is True
    assert _decor(clickable_decor) is False
    assert _decor(passive_decor) is True
    assert _decor(passive_generic_decor) is True

    root = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="System Info",
        children=[row_parent, btn_parent, clickable_decor, passive_decor, passive_generic_decor],
    )
    pruned = prune(UISnapshot(id="@s1", platform="macos", app="SysInfo", root=root))
    kept_ids = {n.id for n in pruned.root.walk()}
    assert {"e2", "e4"} <= kept_ids
    assert not ({"e3", "e5", "e6"} & kept_ids)


def test_auto_filter_named_controls_outrank_passive_flood_and_yield_to_pin_and_focus() -> None:
    passive_flood = [
        UIElementNode(
            id=f"e_t{i}",
            role=Role.HEADING if i % 5 == 0 else Role.TEXT,
            raw_role="AXStaticText",
            name=f"Info line {i}",
        )
        for i in range(40)
    ]
    unnamed_valued = [
        UIElementNode(id=f"e_u{i}", role=Role.TEXTBOX, raw_role="AXTextField", value=f"val-{i}", ref=True)
        for i in range(5)
    ]
    named_passive_groups = [
        UIElementNode(id=f"e_g{i}", role=Role.GROUP, raw_role="AXGroup", name=f"Section {i}") for i in range(3)
    ]
    named_btn = UIElementNode(id="e_btn", role=Role.BUTTON, raw_role="AXButton", name="Export", ref=True)
    named_slider = UIElementNode(id="e_sld", role=Role.SLIDER, raw_role="AXSlider", name="Aperture", ref=True)
    clickable_cell = UIElementNode(
        id="e_cell", role=Role.TEXT, raw_role="AXTextField", name="Hardware", ref=True, actions=("Click",)
    )
    focused_box = UIElementNode(
        id="e_foc",
        role=Role.TEXTBOX,
        raw_role="AXTextField",
        states=frozenset({State.FOCUSED}),
        ref=True,
    )
    pinned_text = UIElementNode(id="e_pin", role=Role.TEXT, raw_role="AXStaticText", name="Pinned Header")

    root = UIElementNode(
        id="e0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="App",
        children=[
            *passive_flood,
            *unnamed_valued,
            *named_passive_groups,
            named_btn,
            named_slider,
            clickable_cell,
            focused_box,
            pinned_text,
        ],
    )
    snap = UISnapshot(id="@s1", platform="macos", app="App", root=root)

    # budget=2: pin (score 4) and focused (score 3) outrank named controls (score 2)
    top2 = task_filter(snap, "", set(), budget=2, pin={"e_pin": 4})
    assert {n.id for n in top2.root.walk() if n.id != "e0"} == {"e_pin", "e_foc"}

    # budget=5: pin + focused + all 3 named controls beat all 40 passive text/headings & unnamed valued boxes
    top5 = task_filter(snap, "", set(), budget=5, pin={"e_pin": 4})
    assert {n.id for n in top5.root.walk() if n.id != "e0"} == {"e_pin", "e_foc", "e_btn", "e_sld", "e_cell"}


def test_explicit_goal_ranking_keep_and_seen_continuity_remain_intact() -> None:
    buttons = [
        UIElementNode(id=f"e_b{i}", role=Role.BUTTON, raw_role="AXButton", name=f"Action {i}", ref=True)
        for i in range(10)
    ]
    matching_text = UIElementNode(id="e_txt", role=Role.TEXT, raw_role="AXStaticText", name="Monthly summary")
    matching_head = UIElementNode(id="e_hd", role=Role.HEADING, raw_role="AXHeading", name="Summary total")
    kept_btn = UIElementNode(id="e_keep", role=Role.BUTTON, raw_role="AXButton", name="Earlier", ref=True)
    root = UIElementNode(
        id="e0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Report",
        children=[*buttons, matching_text, matching_head, kept_btn],
    )
    snap = UISnapshot(id="@s1", platform="macos", app="Report", root=root)

    # Non-empty goal: matching passive text/heading (score 2) beat unrelated named buttons (score 1)
    first = task_filter(snap, "summary", {"e_keep"}, budget=2)
    first_ids = {n.id for n in first.root.walk() if n.id != "e0"}
    assert first_ids == {"e_txt", "e_hd", "e_keep"}

    # Same goal with seen set: hidden nodes do not trickle into the next filtered view
    second = task_filter(snap, "summary", {n.id for n in first.root.walk()}, {n.id for n in snap.root.walk()}, budget=5)
    assert tree_diff(first, second).is_empty


# ===========================================================================
# 5. Precomputed UI Tables & Ref Identity Separation
# ===========================================================================


@pytest.mark.parametrize(
    "kwargs",
    [
        {"label": "", "raw_role": "AXButton", "native_id": "_NS:1"},
        {"label": "   ", "raw_role": "AXButton", "native_id": "_NS:1"},
        {"label": "OK", "native_id": "_NS:1"},
        {"label": "OK", "raw_role": "AXButton"},
        {"label": "OK", "raw_role": "AXButton", "native_id_pattern": "[unclosed"},
        {"label": "OK", "raw_role": "AXButton", "expected_matches": 0, "scope": "window"},
        {"label": "OK", "raw_role": "AXButton", "expected_matches": -1, "scope": "window"},
        {"label": "OK", "raw_role": "AXButton", "expected_matches": 2, "occurrence": -1, "scope": "window"},
        {"label": "OK", "raw_role": "AXButton", "occurrence": 0, "native_id": "x", "scope": "window"},
        {"label": "OK", "raw_role": "AXButton", "expected_matches": 3, "occurrence": 3, "scope": "window"},
        {"label": "OK", "raw_role": "AXButton", "expected_matches": 3, "occurrence": 4, "scope": "window"},
        {"label": "OK", "raw_role": "AXButton", "native_id": "x", "min_x_ratio": -0.01, "scope": "window"},
        {"label": "OK", "raw_role": "AXButton", "native_id": "x", "min_x_ratio": 1.01, "scope": "window"},
        {"label": "OK", "raw_role": "AXButton", "expected_matches": 1, "scope": "any"},
        {"label": "OK", "raw_role": "AXButton", "native_id": "x", "min_x_ratio": 0.5, "scope": "any"},
        {"label": "OK", "raw_role": "AXButton", "native_id": "x", "same_parent": True, "scope": "any"},
        {"label": "OK", "raw_role": "AXButton", "native_id": "x", "sort_by_x": True, "scope": "any"},
        {"label": "OK", "raw_role": "AXButton", "native_id": "x", "same_row": True, "scope": "any"},
        {"label": "OK", "raw_role": "AXButton", "native_id_pattern": "(x)", "same_id_group": True, "scope": "any"},
        {"label": "OK", "raw_role": "AXButton", "native_id_pattern": "x", "same_id_group": True, "scope": "window"},
        {"label": "OK", "raw_role": "", "native_id": "_NS:1"},
        {"label": "OK", "raw_role": "   ", "native_id": "_NS:1"},
        {"label": "OK", "raw_role": "AXButton", "native_id": ""},
        {"label": "OK", "raw_role": "AXButton", "native_id": "  "},
        {"label": "OK", "raw_role": "AXButton", "native_id_pattern": ""},
        {"label": "OK", "raw_role": "AXButton", "native_id_pattern": "   "},
        {"label": "OK", "raw_role": "AXButton", "parent_raw_role": "  "},
        {"label": "OK", "raw_role": "AXButton", "native_id": "x", "unknown_field": True},
    ],
)
def test_control_label_validator_rejects_invalid_configs(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        profiles.ControlLabel(**kwargs)


def test_apply_ui_table_labels_built_in_app_profiles() -> None:
    # 1) Digital Color Meter
    dcm_out, dcm_inf = profiles.apply_ui_table(profiles.DIGITAL_COLOR_METER_PROFILE, _dcm_window())
    assert [c.name for c in dcm_out.children] == ["Display Color Space", "Aperture Size"]
    assert dcm_inf == {"#1", "#2"}

    # 2) Stickies
    st_out, st_inf = profiles.apply_ui_table(profiles.STICKIES_PROFILE, _stickies_window())
    assert st_out.children[0].name == "Note Scroll Area"
    assert st_out.children[0].children[0].name == "Note Text"
    assert st_inf == {"#1", "#2"}

    # 3) Grapher
    grapher_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Grapher",
        children=[
            UIElementNode(
                id="#1",
                role=Role.TABLIST,
                raw_role="AXTabGroup",
                children=[UIElementNode(id="#2", role=Role.SCROLLAREA, raw_role="AXScrollArea", native_id="_NS:196")],
            )
        ],
    )
    gr_out, gr_inf = profiles.apply_ui_table(profiles.GRAPHER_PROFILE, grapher_tree)
    assert gr_out.children[0].children[0].name == "Graph Types"
    assert gr_inf == {"#2"}

    # 4) Moonlight (3 right-aligned toolbar buttons sorted by x regardless of traversal order)
    ml_tree = _moonlight_window(xs=(900, 700, 800))
    ml_out, ml_inf = profiles.apply_ui_table(profiles.MOONLIGHT_PROFILE, ml_tree, exhaustive=True, full_window=True)
    by_id = {c.id: c.name for c in ml_out.children}
    assert by_id == {"#1": "Settings", "#2": "Add PC manually", "#3": "Help"}
    assert ml_inf == {"#1", "#2", "#3"}

    # 5) Amphetamine: single AXMenuExtra under app root AND under menu-bar-extras
    extra = UIElementNode(id="#1", role=Role.MENUITEM, raw_role="AXMenuBarItem/AXMenuExtra", ref=True)
    app_root = UIElementNode(id="#0", role=Role.APPLICATION, raw_role="AXApplication", children=[extra])
    menubar_root = UIElementNode(id="#0", role=Role.MENUBAR, raw_role="AXMenuBar", children=[extra])
    for root_node in (app_root, menubar_root):
        amp_out, amp_inf = profiles.apply_ui_table(
            profiles.AMPHETAMINE_PROFILE, root_node, exhaustive=True, app_or_extras=True
        )
        assert amp_out.children[0].name == "Amphetamine (status)"
        assert amp_inf == {"#1"}

    # Amphetamine: rejects when 2 menu extras exist or when app_or_extras=False
    two_extras = UIElementNode(
        id="#0",
        role=Role.APPLICATION,
        raw_role="AXApplication",
        children=[
            extra,
            UIElementNode(id="#2", role=Role.MENUITEM, raw_role="AXMenuBarItem/AXMenuExtra", ref=True),
        ],
    )
    two_out, two_inf = profiles.apply_ui_table(
        profiles.AMPHETAMINE_PROFILE, two_extras, exhaustive=True, app_or_extras=True
    )
    assert two_inf == set() and all(c.name is None for c in two_out.children)
    wrong_scope_out, wrong_scope_inf = profiles.apply_ui_table(
        profiles.AMPHETAMINE_PROFILE, app_root, exhaustive=True, app_or_extras=False
    )
    assert wrong_scope_inf == set() and wrong_scope_out.children[0].name is None


def test_apply_ui_table_never_overwrites_native_name_and_counts_it_toward_expected_matches() -> None:
    # Middle Moonlight button (x=800) already has its expected native name "Help":
    # it must NOT be overwritten AND must still occupy slot 1 so slot 2 stays "Settings"!
    ml = _moonlight_window(xs=(700, 800, 900), names=(None, "Help", None))
    out, inferred = profiles.apply_ui_table(profiles.MOONLIGHT_PROFILE, ml, exhaustive=True, full_window=True)
    assert [c.name for c in out.children] == ["Add PC manually", "Help", "Settings"]
    assert inferred == {"#1", "#3"}

    # Unexpected native name ("Native Help" / "Quit") on a positional slot rejects the entire group
    ml_unexpected = _moonlight_window(xs=(700, 800, 900), names=(None, "Native Help", None))
    bad_out, bad_inf = profiles.apply_ui_table(
        profiles.MOONLIGHT_PROFILE, ml_unexpected, exhaustive=True, full_window=True
    )
    assert bad_inf == set() and [c.name for c in bad_out.children] == [None, "Native Help", None]

    # Digital Color Meter with an existing native name on _NS:98
    dcm_out, dcm_inf = profiles.apply_ui_table(
        profiles.DIGITAL_COLOR_METER_PROFILE, _dcm_window(popup_name="Native Space")
    )
    assert [c.name for c in dcm_out.children] == ["Native Space", "Aperture Size"]
    assert dcm_inf == {"#2"}


def test_annotate_tree_rejects_positional_rules_when_non_exhaustive() -> None:
    full_ml = _moonlight_window(xs=(700, 800, 900))
    depth_limited_ml = _moonlight_window(xs=(700, 800, 900), children_count=2)
    truncated_ml = _moonlight_window(xs=(700, 800, 900), truncated=True)
    sheet_ml = full_ml.model_copy(update={"role": Role.SHEET, "raw_role": "AXSheet"})

    cases: list[tuple[UIElementNode, dict[str, Any]]] = [
        (depth_limited_ml, {"walk_complete": True, "has_window": True}),
        (truncated_ml, {"walk_complete": True, "has_window": True}),
        (full_ml, {"walk_complete": False, "has_window": True}),
        (full_ml, {"walk_complete": True, "root_drill": True, "has_window": True}),
        (full_ml, {"walk_complete": True, "skeleton": True, "has_window": True}),
        (full_ml, {"walk_complete": True, "surface": "sheet", "has_window": True}),
        (sheet_ml, {"walk_complete": True, "surface": "window", "has_window": True}),
    ]
    for tree, kw in cases:
        out, inf = C.annotate_tree("com.moonlight-stream.Moonlight", tree, **kw)
        assert inf == set()
        assert all(c.name is None for c in out.children)

    # Confirm valid exhaustive window succeeds
    ok_out, ok_inf = C.annotate_tree("com.moonlight-stream.Moonlight", full_ml, walk_complete=True, has_window=True)
    assert ok_inf == {"#1", "#2", "#3"}
    assert [c.name for c in ok_out.children] == ["Add PC manually", "Help", "Settings"]

    # Amphetamine via annotate_tree: succeeds for app root & menu-bar-extras, rejected when depth-limited
    extra = UIElementNode(id="#1", role=Role.MENUITEM, raw_role="AXMenuBarItem/AXMenuExtra", ref=True)
    amp_app = UIElementNode(id="#0", role=Role.APPLICATION, raw_role="AXApplication", children=[extra])
    amp_bar = UIElementNode(id="#0", role=Role.MENUBAR, raw_role="AXMenuBar", children=[extra])
    amp_cut = UIElementNode(
        id="#0", role=Role.APPLICATION, raw_role="AXApplication", children=[extra], children_count=1
    )
    assert C.annotate_tree("com.if.Amphetamine", amp_app, walk_complete=True, has_window=False)[1] == {"#1"}
    assert C.annotate_tree(
        "com.if.Amphetamine", amp_bar, walk_complete=True, surface="menu-bar-extras", has_window=False
    )[1] == {"#1"}
    assert C.annotate_tree("com.if.Amphetamine", amp_cut, walk_complete=True, has_window=False)[1] == set()


def test_apply_ui_table_moonlight_rejects_unexpected_layouts() -> None:
    # 1) AppView / SettingsView: left Back button fails min_x_ratio=0.5
    app_view = _moonlight_window(xs=(20, 800, 900))
    # 2) 4-button update layout: fails expected_matches=3
    four_btn = _moonlight_window(xs=(650, 750, 850, 950))
    # 3) Different parents: 2 buttons under root AXWindow, 1 under a nested AXWindow (fails same_parent)
    nested_btn = UIElementNode(
        id="#4",
        role=Role.BUTTON,
        raw_role="AXButton",
        native_id="ApplicationWindow_QMLTYPE_1.ToolBar_QMLTYPE_2.NavigableToolButton_QMLTYPE_99",
        bounds=Bounds(x=900, y=10, w=40, h=40),
        ref=True,
    )
    nested_win = UIElementNode(id="#3", role=Role.WINDOW, raw_role="AXWindow", children=[nested_btn])
    split_parents = _moonlight_window(xs=(700, 800), extra_children=[nested_win])
    # 4) Missing bounds on a button / missing bounds on root window / zero-size bounds
    missing_btn_bounds = _moonlight_window(
        xs=(700, 800, 900),
        button_bounds=(Bounds(x=700, y=10, w=40, h=40), None, Bounds(x=900, y=10, w=40, h=40)),
    )
    missing_win_bounds = _moonlight_window(xs=(700, 800, 900), window_bounds=None)
    zero_btn_bounds = _moonlight_window(
        xs=(700, 800, 900),
        button_bounds=(
            Bounds(x=700, y=10, w=0, h=40),
            Bounds(x=800, y=10, w=40, h=40),
            Bounds(x=900, y=10, w=40, h=40),
        ),
    )
    # 5) Ambiguous duplicate x coordinate
    dup_x = _moonlight_window(xs=(700, 700, 900))

    for bad_tree in (
        app_view,
        four_btn,
        split_parents,
        missing_btn_bounds,
        missing_win_bounds,
        zero_btn_bounds,
        dup_x,
    ):
        out, inf = profiles.apply_ui_table(profiles.MOONLIGHT_PROFILE, bad_tree, exhaustive=True, full_window=True)
        assert inf == set()
        assert all(n.name is None for n in out.walk() if n.role is Role.BUTTON)


def test_apply_ui_table_rejects_conflicting_rules_and_evaluates_against_original_tree() -> None:
    conflict_profile = profiles.AppProfile(
        bundle_id="test.conflict",
        name="Conflict",
        tree_coverage="full",
        ui_table=(
            profiles.ControlLabel(label="Alpha", raw_role="AXButton", native_id="btn-1"),
            profiles.ControlLabel(label="Beta", raw_role="AXButton", native_id="btn-1"),
        ),
    )
    tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Win",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", native_id="btn-1", ref=True)],
    )
    # Both rules evaluate against original tree (where name is None), detect conflict {"Alpha", "Beta"}, and reject both
    out, inf = profiles.apply_ui_table(conflict_profile, tree)
    assert inf == set() and out.children[0].name is None

    # Identical labels from two matching rules agree and do not conflict
    agree_profile = profiles.AppProfile(
        bundle_id="test.agree",
        name="Agree",
        tree_coverage="full",
        ui_table=(
            profiles.ControlLabel(label="Same", raw_role="AXButton", native_id="btn-1"),
            profiles.ControlLabel(label="Same", role=Role.BUTTON, parent_raw_role="AXWindow"),
        ),
    )
    ok_out, ok_inf = profiles.apply_ui_table(agree_profile, tree)
    assert ok_inf == {"#1"} and ok_out.children[0].name == "Same"


def test_p1_raw_twins_with_different_ui_table_labels_stay_non_unique_and_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Three raw unnamed Moonlight buttons sharing the exact same native_id (raw twins!) and no AX tokens
    raw_tree = _moonlight_window(xs=(700, 800, 900), same_native_id=True)
    live_els = [object(), object(), object(), object()]
    walk = SimpleNamespace(complete=True, tokens=[None, None, None, None], elements=live_els, count=4)
    app_obj = SimpleNamespace(name="Moonlight", pid=77, bundle_id="com.moonlight-stream.Moonlight", policy=0)
    win_obj = SimpleNamespace(
        el="ml-win",
        id=501,
        pid=77,
        title="Moonlight",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        pick_window=_const(win_obj),
        window_by_id=_const(win_obj),
        read_tree=_const((raw_tree, walk)),
        allowed=_noop,
        renderer=_const(None),
        process_start=_const(12345),
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_noop,
        HAS_TOKENS=False,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    ctx = C.Ctx(fmt="text")
    data = C.snapshot(ctx, app="Moonlight")
    sid = str(data["snapshot_id"])
    snap = ctx.ns.load(sid)

    btn_entries = [(eid, e) for eid, e in snap.refs.items() if e.raw_role == "AXButton"]
    assert {e.name for _, e in btn_entries} == {"Add PC manually", "Help", "Settings"}
    assert all(e.inferred_name is True for _, e in btn_entries)
    assert all(e.unique is False for _, e in btn_entries)

    # Tokenless resolve_ref must refuse to redirect any of the raw twins
    for eid, _ in btn_entries:
        with pytest.raises(CuopError) as exc:
            C.resolve_ref(ctx.ns, f"@{sid}:{eid}")
        assert exc.value.code == "AMBIGUOUS_TARGET"


def test_p1_readonly_axtextfield_normalized_to_text_excludes_name_from_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cell_a = UIElementNode(
        id="e1", role=Role.TEXT, raw_role="AXTextField", name="Hardware", ref=True, actions=("Click",)
    )
    cell_b = UIElementNode(
        id="e2", role=Role.TEXT, raw_role="AXTextField", name="Network", ref=True, actions=("Click",)
    )
    sub_cell = UIElementNode(id="e3", role=Role.TEXT, raw_role="AXTextField/AXCellText", name="CPU")

    # Value-derived name never participates in identity_key
    assert present.identity_key(cell_a) == ("AXTextField", None, None)
    assert present.identity_key(sub_cell) == ("AXTextField/AXCellText", None, None)

    # Two read-only AXTextField cells with distinct names are STILL twins
    twin_root = UIElementNode(id="e0", role=Role.WINDOW, raw_role="AXWindow", children=[cell_a, cell_b])
    assert ("AXTextField", None, None) in present.twins(twin_root)

    # Tokenless resolve_ref on a unique normalized AXTextField uses stable_name=None even if label changes
    ns = Namespace(None)
    sid, _ = ns.allocate([])
    snap = Snapshot(
        snapshot_id=sid,
        created_at=0.0,
        app="Grapher",
        pid=55,
        bundle_id="com.apple.grapher",
        window_id=601,
        refs={
            "e1": RefEntry(
                token=None,
                pid=55,
                role=Role.TEXT.value,
                raw_role="AXTextField",
                name="Default",
                native_id="cell-only",
                window_id=601,
                unique=True,
            )
        },
    )
    ns.save(snap)

    live_cell = object()
    live_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        children=[
            UIElementNode(
                id="#1",
                role=Role.TEXT,
                raw_role="AXTextField",
                name="UpdatedLabel",
                native_id="cell-only",
                ref=True,
                actions=("Click",),
            )
        ],
    )
    live_walk = SimpleNamespace(complete=True, elements=[object(), live_cell])
    fake_ax = SimpleNamespace(
        allowed=_noop,
        process_start=_const(None),
        window_by_id=_const(SimpleNamespace(el="win")),
        read_tree=_const((live_tree, live_walk)),
        HAS_TOKENS=False,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    _, _, _, got = C.resolve_ref(ns, f"@{sid}:e1")
    assert got is live_cell


def test_p1_tokenless_resolve_ref_matches_unique_inferred_node_against_raw_live_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_tree = _dcm_window()
    popup_el, slider_el = object(), object()
    walk = SimpleNamespace(complete=True, tokens=[None, None, None], elements=[object(), popup_el, slider_el], count=3)
    app_obj = SimpleNamespace(name="Digital Color Meter", pid=88, bundle_id="com.apple.DigitalColorMeter", policy=0)
    win_obj = SimpleNamespace(
        el="dcm-win",
        id=701,
        pid=88,
        title="Digital Color Meter",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    live_state: list[tuple[UIElementNode, Any]] = [(raw_tree, walk)]

    def read_tree(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        return live_state[0]

    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        pick_window=_const(win_obj),
        window_by_id=_const(win_obj),
        read_tree=read_tree,
        allowed=_noop,
        renderer=_const(None),
        process_start=_const(None),
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_noop,
        HAS_TOKENS=False,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    ctx = C.Ctx(fmt="text")
    data = C.snapshot(ctx, app="Digital Color Meter")
    sid = str(data["snapshot_id"])
    snap = ctx.ns.load(sid)
    popup_eid = next(eid for eid, e in snap.refs.items() if e.name == "Display Color Space")
    entry = snap.refs[popup_eid]
    assert entry.inferred_name is True and entry.unique is True and entry.token is None

    # Live read returns RAW unnamed tree — resolve_ref matches via stable_name=None without applying UI tables
    _, _, _, resolved = C.resolve_ref(ctx.ns, f"@{sid}:{popup_eid}")
    assert resolved is popup_el

    # If the live tree later gains a second _NS:98 AXPopUpButton, tokenless resolve_ref raises AMBIGUOUS_TARGET
    dup_live = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        children=[
            UIElementNode(id="#1", role=Role.COMBOBOX, raw_role="AXPopUpButton", native_id="_NS:98", ref=True),
            UIElementNode(id="#2", role=Role.COMBOBOX, raw_role="AXPopUpButton", native_id="_NS:98", ref=True),
        ],
    )
    live_state[0] = (dup_live, SimpleNamespace(complete=True, elements=[object(), object(), object()]))
    with pytest.raises(CuopError) as exc:
        C.resolve_ref(ctx.ns, f"@{sid}:{popup_eid}")
    assert exc.value.code == "AMBIGUOUS_TARGET"


def test_ref_entry_json_backward_compatibility_without_inferred_name() -> None:
    legacy_entry = json.dumps(
        {
            "token": None,
            "pid": 42,
            "role": "button",
            "raw_role": "AXButton",
            "name": "OK",
            "native_id": "_NS:1",
            "window_id": 10,
            "unique": True,
        }
    )
    parsed = RefEntry.model_validate_json(legacy_entry)
    assert parsed.inferred_name is False and parsed.name == "OK" and parsed.unique is True

    legacy_snap = json.dumps(
        {
            "snapshot_id": "s1",
            "created_at": 1.0,
            "app": "Calc",
            "pid": 42,
            "refs": {"e1": json.loads(legacy_entry)},
        }
    )
    snap = Snapshot.model_validate_json(legacy_snap)
    assert snap.refs["e1"].inferred_name is False


def test_guideless_profiles_emit_no_block_and_skip_profiled_set() -> None:
    guideless = (
        profiles.DIGITAL_COLOR_METER_PROFILE,
        profiles.STICKIES_PROFILE,
        profiles.GRAPHER_PROFILE,
        profiles.MOONLIGHT_PROFILE,
        profiles.AMPHETAMINE_PROFILE,
    )
    for prof in guideless:
        assert prof.guide is None
        assert profiles.format_profile(prof, has_run=True) == ""
        assert profiles.format_profile(prof, has_run=False) == ""

    ns = Namespace(None)
    sids: list[str] = []
    for i, prof in enumerate(guideless, start=1):
        sid = f"sg{i}"
        ns.save(
            Snapshot(
                snapshot_id=sid,
                created_at=float(i),
                app=prof.name,
                pid=100 + i,
                bundle_id=prof.bundle_id,
                window_id=200 + i,
                complete=True,
            )
        )
        sids.append(sid)

    profiled: set[str] = set()
    blocks, added = mcp._profile_for_sids(ns, sids, profiled, has_run=True)
    assert blocks == [] and added == [] and profiled == set()

    # Guided profile still emits and records its bundle_id
    ns.save(
        Snapshot(
            snapshot_id="sexcel",
            created_at=99.0,
            app="Microsoft Excel",
            pid=200,
            bundle_id=profiles.EXCEL_PROFILE.bundle_id,
            window_id=300,
            complete=True,
        )
    )
    ex_blocks, ex_added = mcp._profile_for_sids(ns, [*sids, "sexcel"], profiled, has_run=True)
    assert len(ex_blocks) == 1 and ex_added == [profiles.EXCEL_PROFILE.bundle_id]


def test_snapshot_offscreen_visibility_hint_and_force_electron_a11y(monkeypatch: pytest.MonkeyPatch) -> None:
    a11y_calls: list[int] = []
    renderer_val: list[str | None] = [None]
    on_screen_val = [False]

    tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Edge",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Reload", ref=True)],
    )
    walk = SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2)
    app_obj = SimpleNamespace(name="Microsoft Edge", pid=50, bundle_id="com.microsoft.edgemac", policy=0)

    def pick_window(_pid: int, _name: str) -> Any:
        return SimpleNamespace(
            el="edge-win",
            id=901,
            pid=50,
            title="Edge",
            subrole="AXStandardWindow",
            minimized=False,
            focused=True,
            on_screen=on_screen_val[0],
        )

    def get_renderer(_a: Any) -> str | None:
        return renderer_val[0]

    def enable_a11y(pid: int) -> None:
        a11y_calls.append(pid)

    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        pick_window=pick_window,
        read_tree=_const((tree, walk)),
        allowed=_noop,
        renderer=get_renderer,
        enable_web_accessibility=enable_a11y,
        process_start=_const(None),
        is_frontmost=_const(False),
        AXUIElementCreateApplication=_noop,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    # Off-screen window + force_electron_a11y=True with renderer=None
    data_off = C.snapshot(C.Ctx(fmt="json"), app="Microsoft Edge", force_electron_a11y=True)
    assert data_off["window"] == {"id": "w-901", "title": "Edge", "visible": False}
    assert "off-screen" in data_off["hint"] and "focus-window" in data_off["hint"]
    assert a11y_calls == [50]

    # On-screen window + force_electron_a11y=False + renderer=None -> no visible:False, no off-screen hint, no a11y call
    on_screen_val[0] = True
    data_on = C.snapshot(C.Ctx(fmt="json"), app="Microsoft Edge", force_electron_a11y=False)
    assert data_on["window"] == {"id": "w-901", "title": "Edge"}
    assert "hint" not in data_on
    assert a11y_calls == [50]

    # renderer="chromium" enables web accessibility regardless of force_electron_a11y
    renderer_val[0] = "chromium"
    C.snapshot(C.Ctx(fmt="json"), app="Microsoft Edge", force_electron_a11y=False)
    assert a11y_calls == [50, 50]


def test_find_sees_ui_table_labels_and_root_preserves_bundle_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) Moonlight: find locates UI-table-labeled control by name
    ml_tree = _moonlight_window(xs=(700, 800, 900))
    ml_walk = SimpleNamespace(complete=True, tokens=["m0", "m1", "m2", "m3"], count=4)
    ml_app = SimpleNamespace(name="Moonlight", pid=61, bundle_id="com.moonlight-stream.Moonlight", policy=0)
    ml_win = SimpleNamespace(el="ml-win", id=801, pid=61, title="Moonlight", subrole="AXStandardWindow", on_screen=True)
    monkeypatch.setattr(
        C,
        "ax",
        _const(
            SimpleNamespace(
                find_app=_const(ml_app),
                pick_window=_const(ml_win),
                read_tree=_const((ml_tree, ml_walk)),
                allowed=_noop,
                process_start=_const(None),
                AXUIElementCreateApplication=_noop,
            )
        ),
    )
    res = C.find(C.Ctx(fmt="json"), app="Moonlight", name="Settings")
    assert len(res["matches"]) == 1 and res["matches"][0]["name"] == "Settings"

    # 2) Stickies --root drill: even when app_by_pid returns None, base.bundle_id is preserved so scope="any" applies
    ctx = C.Ctx(fmt="json")
    ns = ctx.ns
    sid, _ = ns.allocate([])
    ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=0.0,
            app="Stickies",
            pid=62,
            bundle_id="com.apple.Stickies",
            window_id=802,
            refs={
                "e1": RefEntry(
                    token="tok-scroll",
                    pid=62,
                    role=Role.SCROLLAREA.value,
                    raw_role="AXScrollArea",
                    native_id="_NS:149",
                    window_id=802,
                    unique=True,
                )
            },
        )
    )
    subtree = _stickies_window().children[0].model_copy(update={"id": "#0"})
    subtree = subtree.model_copy(update={"children": [subtree.children[0].model_copy(update={"id": "#1"})]})
    sub_walk = SimpleNamespace(complete=True, tokens=["tok-scroll", "tok-area"], count=2)

    class _FakeApp:
        def __init__(self, pid: int, name: str, bundle_id: str | None, *_rest: Any) -> None:
            self.pid = pid
            self.name = name
            self.bundle_id = bundle_id

    monkeypatch.setattr(
        C,
        "ax",
        _const(
            SimpleNamespace(
                App=_FakeApp,
                app_by_pid=_const(None),  # Forces fallback to m.App(..., base.bundle_id, ...)
                resolve=_const("scroll-el"),
                read_tree=_const((subtree, sub_walk)),
                allowed=_noop,
                process_start=_const(None),
                HAS_TOKENS=True,
            )
        ),
    )
    found_sub = C.find(ctx, root=f"@{sid}:e1", name="Note Text")
    assert len(found_sub["matches"]) == 1 and found_sub["matches"][0]["name"] == "Note Text"


def test_get_text_falls_back_to_entry_name_only_for_inferred_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = C.Ctx(fmt="json")
    ns = ctx.ns
    sid, _ = ns.allocate([])
    ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=0.0,
            app="Digital Color Meter",
            pid=70,
            bundle_id="com.apple.DigitalColorMeter",
            window_id=810,
            refs={
                "e1": RefEntry(
                    token="t1",
                    pid=70,
                    role=Role.SLIDER.value,
                    raw_role="AXSlider",
                    name="Aperture Size",
                    inferred_name=True,
                    table_label=True,
                    window_id=810,
                ),
                "e2": RefEntry(
                    token="t2",
                    pid=70,
                    role=Role.TEXTBOX.value,
                    raw_role="AXTextArea",
                    name="Note Text",
                    inferred_name=True,
                    table_label=True,
                    window_id=810,
                ),
                "e3": RefEntry(
                    token="t3",
                    pid=70,
                    role=Role.BUTTON.value,
                    raw_role="AXButton",
                    name="Old Native Label",
                    inferred_name=False,
                    table_label=False,
                    window_id=810,
                ),
                "e4": RefEntry(
                    token="t4",
                    pid=70,
                    role=Role.TEXT.value,
                    raw_role="AXTextField",
                    name="Stale Dynamic Value",
                    inferred_name=True,
                    table_label=False,
                    window_id=810,
                ),
            },
        )
    )
    live_nodes: dict[str, UIElementNode] = {
        "el-1": UIElementNode(id="#0", role=Role.SLIDER, raw_role="AXSlider", name=None, value="5"),
        "el-2": UIElementNode(id="#0", role=Role.TEXTBOX, raw_role="AXTextArea", name=None, value=None),
        "el-3": UIElementNode(id="#0", role=Role.BUTTON, raw_role="AXButton", name=None, value=None),
        "el-4": UIElementNode(id="#0", role=Role.TEXT, raw_role="AXTextField", name=None, value=None),
    }
    tok_map = {"t1": "el-1", "t2": "el-2", "t3": "el-3", "t4": "el-4"}

    def resolve_tok(tok: str, *_rest: Any) -> str:
        return tok_map[tok]

    def read_live(el: str, **_: Any) -> tuple[UIElementNode, Any]:
        return live_nodes[el], SimpleNamespace(complete=True)

    monkeypatch.setattr(
        C,
        "ax",
        _const(
            SimpleNamespace(
                allowed=_noop,
                process_start=_const(None),
                resolve=resolve_tok,
                read_tree=read_live,
                HAS_TOKENS=True,
            )
        ),
    )

    # Non-textual static UI-table control (table_label=True): falls back to entry.name ("Aperture Size")
    assert C.get(ctx, f"@{sid}:e1", property="text")["value"] == "Aperture Size"
    # Textual static UI-table control with empty value: falls back to entry.name ("Note Text")
    assert C.get(ctx, f"@{sid}:e2", property="text")["value"] == "Note Text"
    # Textual static UI-table control with non-empty live value: returns live value first
    live_nodes["el-2"] = UIElementNode(id="#0", role=Role.TEXTBOX, raw_role="AXTextArea", name=None, value="Hello")
    assert C.get(ctx, f"@{sid}:e2", property="text")["value"] == "Hello"
    # Non-inferred ref whose live name vanished: does NOT return stale entry.name
    assert C.get(ctx, f"@{sid}:e3", property="text")["value"] is None
    # Collector-promoted dynamic value (inferred_name=True, table_label=False): does NOT return stale saved value
    assert C.get(ctx, f"@{sid}:e4", property="text")["value"] is None


def test_waits_selector_wait_and_wait_text_see_ui_table_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    ml_tree = _moonlight_window(xs=(700, 800, 900))
    dcm_tree = _dcm_window()
    dcm_app = SimpleNamespace(name="Digital Color Meter", pid=75, bundle_id="com.apple.DigitalColorMeter", policy=0)
    ml_app = SimpleNamespace(name="Moonlight", pid=76, bundle_id="com.moonlight-stream.Moonlight", policy=0)
    dcm_win = SimpleNamespace(el="dcm-win", id=910, pid=75, title="Digital Color Meter")
    ml_win = SimpleNamespace(el="ml-win", id=911, pid=76, title="Moonlight")
    hide_app_by_pid = [False]

    def app_by_pid(pid: int) -> Any:
        if hide_app_by_pid[0]:
            return None
        return dcm_app if pid == 75 else ml_app

    def window_by_id(wid: int, pid: int | None = None) -> Any:
        del pid
        return dcm_win if wid == 910 else ml_win

    def read_tree(el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        t = dcm_tree if el == "dcm-win" else ml_tree
        return t, SimpleNamespace(complete=True)

    fake_ax = SimpleNamespace(
        find_app=_const(dcm_app),
        app_by_pid=app_by_pid,
        pick_window=_const(dcm_win),
        window_by_id=window_by_id,
        read_tree=read_tree,
        frontmost_pid=_const(75),
        allowed=_noop,
        process_start=_const(None),
        resolve=_const("dcm-el"),
        HAS_TOKENS=True,
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    # 1) selector_wait sees Moonlight's inferred "Settings" button
    scope = W.Scope(pid=76, window_id=911, app="Moonlight", bundle_id="com.moonlight-stream.Moonlight")
    sw = W.selector_wait(C.Ctx(fmt="json"), scope, "button:Settings", gone=False, timeout_ms=100, then_snapshot=False)
    assert sw["matched_selector"] == "button:Settings"

    # 2) wait(text=...) resolves scope_of with bundle_id and sees Digital Color Meter's "Display Color Space"
    wt = W.wait(C.Ctx(fmt="json"), text="Display Color Space", app="Digital Color Meter", timeout=100)
    assert wt["found"] is True and wt["count"] == 1

    # 3) scope_of preserves bundle_id for window_id, app, frontmost, and ref (even when app_by_pid is None)
    assert W.scope_of(C.Ctx(), "wait", {"window_id": "w-911"}).bundle_id == "com.moonlight-stream.Moonlight"
    assert W.scope_of(C.Ctx(), "wait", {"app": "Digital Color Meter"}).bundle_id == "com.apple.DigitalColorMeter"
    assert W.scope_of(C.Ctx(), "wait", {}).bundle_id == "com.apple.DigitalColorMeter"

    ctx = C.Ctx()
    sid, _ = ctx.ns.allocate([])
    ctx.ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=0.0,
            app="Digital Color Meter",
            pid=75,
            bundle_id="com.apple.DigitalColorMeter",
            window_id=910,
            refs={
                "e1": RefEntry(
                    token="tok-dcm",
                    pid=75,
                    role=Role.COMBOBOX.value,
                    raw_role="AXPopUpButton",
                    native_id="_NS:98",
                    window_id=910,
                )
            },
        )
    )
    hide_app_by_pid[0] = True
    assert W.scope_of(ctx, "click", {"ref": f"@{sid}:e1"}).bundle_id == "com.apple.DigitalColorMeter"


def test_focus_window_returns_refreshed_post_raise_visibility_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    before = SimpleNamespace(
        el="win-el",
        id=401,
        ref_id="w-401",
        title="Edge",
        pid=50,
        minimized=False,
        on_screen=False,
        bounds=Bounds(x=0, y=0, w=800, h=600),
    )
    after = SimpleNamespace(
        el="win-el",
        id=401,
        ref_id="w-401",
        title="Edge",
        pid=50,
        minimized=False,
        on_screen=True,
        bounds=Bounds(x=100, y=50, w=900, h=700),
    )

    def get_attr(_el: Any, name: str) -> Any:
        return "win-el" if name == "AXFocusedWindow" else None

    fake_ax = SimpleNamespace(
        app_by_pid=_const(SimpleNamespace(name="Microsoft Edge", pid=50)),
        app_element=_const("app-el"),
        attr=get_attr,
        app_windows=_const([after]),
    )
    fake_io = SimpleNamespace(raise_window=_const(True))
    monkeypatch.setattr(S, "ax", _const(fake_ax))
    monkeypatch.setattr(S, "_io", _const(fake_io))
    monkeypatch.setattr(S, "_window", _const(before))

    out = S.focus_window(C.Ctx(), app="Microsoft Edge")
    focused = out["focused"]
    assert focused["visible"] is True
    assert focused["bounds"] == {"x": 100, "y": 50, "width": 900, "height": 700}


def test_screenshot_omits_origin_for_offscreen_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    display: dict[str, Any] = {"bounds": {"x": 0, "y": 0, "width": 1440, "height": 900}, "scale": 2.0}
    fake_ax = SimpleNamespace(screen_recording=_const(True), displays=_const([display]))
    fake_sys = SimpleNamespace(capture=_noop, png_size=_const((1600, 1200)))
    monkeypatch.setattr(S, "ax", _const(fake_ax))
    monkeypatch.setattr(S, "_sys", _const(fake_sys))
    monkeypatch.setattr(S, "_scale_at", _const(2.0))

    b = Bounds(x=100, y=50, w=800, h=600)

    # Case 1: off-screen before capture -> origin omitted
    off_w = SimpleNamespace(id=5, ref_id="w-5", bounds=b, on_screen=False)
    monkeypatch.setattr(S, "_window", _const(off_w))
    d1 = S.screenshot(C.Ctx(), path=str(tmp_path / "off1.png"), app="Edge")
    assert "origin" not in d1

    # Case 2: on-screen before capture, off-screen after capture -> origin omitted
    seq = [
        SimpleNamespace(id=5, ref_id="w-5", bounds=b, on_screen=True),
        SimpleNamespace(id=5, ref_id="w-5", bounds=b, on_screen=False),
    ]

    def pop_win(_app: Any, _wid: Any) -> Any:
        return seq.pop(0)

    monkeypatch.setattr(S, "_window", pop_win)
    d2 = S.screenshot(C.Ctx(), path=str(tmp_path / "off2.png"), app="Edge")
    assert "origin" not in d2

    # Case 3: on-screen before and after capture with same bounds -> origin present
    on_w = SimpleNamespace(id=5, ref_id="w-5", bounds=b, on_screen=True)
    monkeypatch.setattr(S, "_window", _const(on_w))
    d3 = S.screenshot(C.Ctx(), path=str(tmp_path / "on.png"), app="Edge")
    assert d3["origin"] == {"x": 100, "y": 50}


def test_cli_open_window_rejects_none_window_id(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = [0]

    def gone(wid: int, pid: int) -> Any:
        raise CuopError("WINDOW_NOT_FOUND", f"w-{wid} {pid}")

    def get_app(pid: int) -> Any:
        return SimpleNamespace(pid=pid, policy=policy[0])

    win_without_id = SimpleNamespace(el="ax-only", id=None, pid=1, title="Orphan")
    monkeypatch.setattr(
        C,
        "ax",
        _const(
            SimpleNamespace(
                window_by_id=gone,
                pick_window=_const(win_without_id),
                app_by_pid=get_app,
            )
        ),
    )

    # GUI app (policy=0): rejects win.id is None instead of emitting "w-None"
    gui_targets: tuple[dict[str, str | None], ...] = ({"window_id": "w-11", "app": "Edge"}, {"app": "Edge"})
    for target in gui_targets:
        with pytest.raises(CuopError, match="no window left"):
            cli._open_window(target, 1)

    # Background menu-bar app (policy=1): without prior wid returns app target cleanly, never "w-None"
    policy[0] = 1
    bg_target: dict[str, str | None] = {"app": "Amphetamine"}
    got = cli._open_window(bg_target, 1)
    assert got == {"app": "Amphetamine"} and "w-None" not in str(got)
    # With prior wid that vanished, still rejects rather than emitting "w-None"
    vanished_target: dict[str, str | None] = {"window_id": "w-11", "app": "Amphetamine"}
    with pytest.raises(CuopError, match="no window left"):
        cli._open_window(vanished_target, 1)


def test_desktop_run_deferred_observation_applies_ui_table_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    dcm_app = SimpleNamespace(name="Digital Color Meter", pid=75, bundle_id="com.apple.DigitalColorMeter", policy=0)
    dcm_win = SimpleNamespace(
        el="dcm-win",
        id=920,
        pid=75,
        title="Digital Color Meter",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    slider_val = ["1"]

    def read_tree(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        tree = _dcm_window()
        tree = tree.model_copy(
            update={"children": [tree.children[0], tree.children[1].model_copy(update={"value": slider_val[0]})]}
        )
        walk = SimpleNamespace(complete=True, tokens=["tok-0", "tok-1", "tok-2"], count=3)
        return tree, walk

    fake_ax = SimpleNamespace(
        find_app=_const(dcm_app),
        app_by_pid=_const(dcm_app),
        pick_window=_const(dcm_win),
        window_by_id=_const(dcm_win),
        read_tree=read_tree,
        allowed=_noop,
        renderer=_const(None),
        process_start=_const(None),
        is_frontmost=_const(True),
        resolve=_const("slider-el"),
        AXUIElementCreateApplication=_noop,
        HAS_TOKENS=True,
    )

    def fake_click(ctx: C.Ctx, ref: str, timeout_ms: int = 5000) -> dict[str, Any]:
        del timeout_ms
        _, _, entry, _ = C.resolve_ref(ctx.ns, ref)
        assert entry.name == "Aperture Size"
        slider_val[0] = "5"
        return A.Act("click", ref, delivery="delivered_unverified").data()

    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(cli.W, "ax", _const(fake_ax))
    monkeypatch.setitem(cli.REGISTRY, "click", (fake_click, cli.REGISTRY["click"][1]))

    ctx = C.Ctx(fmt="text")
    snap = C.snapshot(ctx, app="Digital Color Meter")
    sid = str(snap["snapshot_id"])
    snap_obj = ctx.ns.load(sid)
    slider_eid = next(eid for eid, e in snap_obj.refs.items() if e.name == "Aperture Size")

    body = cli.run_steps(
        ctx, [{"command": "click", "args": {"ref_id": f"@{sid}:{slider_eid}"}}], True, 5000, gateway=True
    )
    assert body["results"][0]["ok"] is True
    obs = body["observations"]
    assert len(obs) == 1
    obs_sid = str(obs[0]["snapshot_id"])
    obs_snap = ctx.ns.load(obs_sid)
    # Deferred observation ran annotate_tree, preserving UI-table labels and reflecting the new value
    assert {e.name for e in obs_snap.refs.values() if e.inferred_name} == {"Display Color Space", "Aperture Size"}
    assert '="5"' in str(obs[0]["text"])


# ===========================================================================
# 6. Codex Code Review #1 Regression Tests (#1-#16 + E2E CUOP_ALLOW_APPS)
# ===========================================================================


def test_review1_01_window_ownership_strict_on_ax_windows_cg_verified_and_window_by_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    # 1) app_windows() rejects AXWindows candidates whose _owner_pid returns None OR mismatches pid
    unknown_owner = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "NoOwner",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=601,
        owner_pid=None,
    )
    wrong_owner = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Foreign",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=602,
        owner_pid=999,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[unknown_owner, wrong_owner],
        cg_all=[
            {"kCGWindowNumber": 601, "kCGWindowOwnerPID": 42},
            {"kCGWindowNumber": 602, "kCGWindowOwnerPID": 999},
        ],
        cg_onscreen=[],
    )
    assert ax_mod.app_windows(42) == []

    # 2) Off-Space window missing from CG ownership map has cg_verified=False and is rejected by pick_window()
    unverified_cg = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "NoCG",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=603,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[],
        main=unverified_cg,
        cg_all=[],  # wid 603 absent from CG ownership map
        cg_onscreen=[],
    )
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))
    wins = ax_mod.app_windows(42)
    assert len(wins) == 1 and wins[0].extra["cg_verified"] is False
    assert ax_mod.pick_window(42, "Edge") is None

    # 3) window_by_id(wid, pid) rejects CG owner mismatch before probing app_windows
    app_wins_called: list[int] = []

    def track_app_windows(pid: int) -> list[Any]:
        app_wins_called.append(pid)
        return []

    monkeypatch.setattr(
        ax_mod,
        "CGWindowListCopyWindowInfo",
        _const([{"kCGWindowNumber": 700, "kCGWindowOwnerPID": 999}]),
    )
    monkeypatch.setattr(ax_mod, "app_windows", track_app_windows)
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    with pytest.raises(CuopError) as exc:
        ax_mod.window_by_id(700, pid=42)
    assert exc.value.code == "WINDOW_NOT_FOUND"
    assert app_wins_called == []


def test_review1_02_axhelp_fallback_excluded_from_identity_and_prevents_swap_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    # Collector marks AXHelp fallback index in Walk.inferred
    extra_a = _FakeAXEl(
        attrs={"AXRole": "AXMenuBarItem", "AXSubrole": "AXMenuExtra", "AXHelp": "A"},
        actions=["AXPress"],
    )
    extra_b = _FakeAXEl(
        attrs={"AXRole": "AXMenuBarItem", "AXSubrole": "AXMenuExtra", "AXHelp": "B"},
        actions=["AXPress"],
    )
    win_el = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Host", "AXChildren": [extra_a, extra_b]})
    tree, walk = ax_mod.read_tree(win_el)
    assert walk.inferred == {1, 2}
    assert [c.name for c in tree.children] == ["A", "B"]

    # Through commands.snapshot: both AXHelp-derived items remain twins (unique=False, inferred_name=True)
    app_obj = SimpleNamespace(name="Host", pid=42, bundle_id="test.host", policy=0)
    win_obj = SimpleNamespace(
        el=win_el,
        id=710,
        pid=42,
        title="Host",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    live_pair: list[tuple[UIElementNode, Any]] = [(tree, walk)]

    def read_live(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        return live_pair[0]

    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        pick_window=_const(win_obj),
        window_by_id=_const(win_obj),
        read_tree=read_live,
        allowed=_noop,
        renderer=_const(None),
        process_start=_const(None),
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_noop,
        HAS_TOKENS=False,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    ctx = C.Ctx(fmt="text")
    data = C.snapshot(ctx, app="Host")
    sid = str(data["snapshot_id"])
    snap = ctx.ns.load(sid)
    extras = [(eid, e) for eid, e in snap.refs.items() if e.raw_role == "AXMenuBarItem/AXMenuExtra"]
    assert {e.name for _, e in extras} == {"A", "B"}
    assert all(e.inferred_name is True and e.unique is False for _, e in extras)

    # Swapping live help values "A" <-> "B" still cannot redirect tokenless resolve_ref
    extra_a.attrs["AXHelp"], extra_b.attrs["AXHelp"] = "B", "A"
    live_pair[0] = ax_mod.read_tree(win_el)
    for eid, _ in extras:
        with pytest.raises(CuopError) as exc:
            C.resolve_ref(ctx.ns, f"@{sid}:{eid}")
        assert exc.value.code == "AMBIGUOUS_TARGET"

    # Single unique AXMenuExtra (with native_id) resolves across AXHelp change via stable_name=None
    solo_el = _FakeAXEl(
        attrs={
            "AXRole": "AXMenuBarItem",
            "AXSubrole": "AXMenuExtra",
            "AXHelp": "Connected",
            "AXIdentifier": "status-1",
        },
        actions=["AXPress"],
    )
    solo_win = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Host", "AXChildren": [solo_el]})
    live_pair[0] = ax_mod.read_tree(solo_win)
    data2 = C.snapshot(ctx, app="Host")
    sid2 = str(data2["snapshot_id"])
    snap2 = ctx.ns.load(sid2)
    solo_eid = next(eid for eid, e in snap2.refs.items() if e.native_id == "status-1")
    assert snap2.refs[solo_eid].inferred_name is True and snap2.refs[solo_eid].unique is True

    solo_el.attrs["AXHelp"] = "Paused"
    live_pair[0] = ax_mod.read_tree(solo_win)
    _, _, _, resolved = C.resolve_ref(ctx.ns, f"@{sid2}:{solo_eid}")
    assert resolved is solo_el


@pytest.mark.parametrize("surface", ["sheet", "popover"])
def test_review1_03_sheet_and_popover_capture_proof_rejects_tokenless_uniqueness(
    monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    btn = UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Delete", ref=True, actions=("Click",))
    role = Role.SHEET if surface == "sheet" else Role.POPOVER
    raw_role = "AXSheet" if surface == "sheet" else "AXPopover"
    surface_tree = UIElementNode(id="#0", role=role, raw_role=raw_role, children=[btn])
    doc_tree = UIElementNode(id="#0", role=Role.WINDOW, raw_role="AXWindow", name="Doc", children=[btn])
    surface_el = f"{surface}-el"
    app_obj = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    win_obj = SimpleNamespace(
        el="win-el",
        id=800,
        pid=42,
        title="Doc",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )

    def read_tree(el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        if el == surface_el:
            return surface_tree, SimpleNamespace(
                complete=True, tokens=[None, None], elements=[object(), object()], count=2
            )
        return doc_tree, SimpleNamespace(complete=True, tokens=[None, None], elements=[object(), object()], count=2)

    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        pick_window=_const(win_obj),
        window_by_id=_const(win_obj),
        read_tree=read_tree,
        allowed=_noop,
        renderer=_const(None),
        process_start=_const(None),
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_noop,
        HAS_TOKENS=False,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(C, "_find_surface", _const(surface_el))

    ctx = C.Ctx(fmt="json")

    # 1) snapshot on sheet/popover: tokenless button must get unique=False
    snap_data = C.snapshot(ctx, app="Editor", surface=surface)
    sid1 = str(snap_data["snapshot_id"])
    snap1 = ctx.ns.load(sid1)
    eid1 = next(eid for eid, e in snap1.refs.items() if e.name == "Delete")
    assert snap1.refs[eid1].unique is False
    with pytest.raises(CuopError) as exc1:
        C.resolve_ref(ctx.ns, f"@{sid1}:{eid1}")
    assert exc1.value.code == "AMBIGUOUS_TARGET"

    # 2) find on sheet/popover: tokenless button must ALSO get unique=False
    find_data = C.find(ctx, app="Editor", surface=surface, name="Delete")
    sid2 = str(find_data["snapshot_id"])
    snap2 = ctx.ns.load(sid2)
    eid2 = next(eid for eid, e in snap2.refs.items() if e.name == "Delete")
    assert snap2.refs[eid2].unique is False
    with pytest.raises(CuopError) as exc2:
        C.resolve_ref(ctx.ns, f"@{sid2}:{eid2}")
    assert exc2.value.code == "AMBIGUOUS_TARGET"


@pytest.mark.parametrize("incomplete_kind", ["children_count", "truncated"])
def test_review1_04_tokenless_resolve_ref_rejects_incomplete_live_trees(
    monkeypatch: pytest.MonkeyPatch, incomplete_kind: str
) -> None:
    ns = Namespace(None)
    sid, _ = ns.allocate([])
    ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=0.0,
            app="App",
            pid=42,
            bundle_id="test.app",
            window_id=901,
            refs={
                "e1": RefEntry(
                    token=None,
                    pid=42,
                    role=Role.BUTTON.value,
                    raw_role="AXButton",
                    name="Save",
                    window_id=901,
                    unique=True,
                )
            },
        )
    )
    sibling = UIElementNode(
        id="#2",
        role=Role.GROUP,
        raw_role="AXGroup",
        children_count=3 if incomplete_kind == "children_count" else None,
        truncated=incomplete_kind == "truncated",
    )
    live_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        children=[
            UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Save", ref=True),
            sibling,
        ],
    )
    # walk.complete is True, yet the tree is structurally incomplete -> must raise TIMEOUT
    live_walk = SimpleNamespace(complete=True, elements=[object(), object(), object()])
    fake_ax = SimpleNamespace(
        allowed=_noop,
        process_start=_const(None),
        window_by_id=_const(SimpleNamespace(el="win")),
        read_tree=_const((live_tree, live_walk)),
        HAS_TOKENS=False,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    with pytest.raises(CuopError) as exc:
        C.resolve_ref(ns, f"@{sid}:e1")
    assert exc.value.code == "TIMEOUT"
    assert exc.value.details["kind"] == "resolution_identity_unknown"


def test_review1_05_per_attribute_ax_error_defeats_exhaustiveness(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    err_val = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)
    assert ax_mod.ax_error(err_val) == -25204

    group_bad_kids = _FakeAXEl(attrs={"AXRole": "AXGroup", "AXChildren": err_val})
    root = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Win", "AXChildren": [group_bad_kids]})
    tree, walk = ax_mod.read_tree(root)

    assert walk.complete is False
    assert tree.children[0].truncated is True
    assert C._is_exhaustive(tree, walk.complete, True) is False

    # Contrast: genuine kAXErrorNoValue (-25212) on AXChildren is a real leaf, not an incomplete read
    no_val = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25212)
    group_leaf = _FakeAXEl(attrs={"AXRole": "AXGroup", "AXChildren": no_val})
    root_ok = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Win", "AXChildren": [group_leaf]})
    tree_ok, walk_ok = ax_mod.read_tree(root_ok)
    assert walk_ok.complete is True
    assert tree_ok.children[0].truncated is False
    assert C._is_exhaustive(tree_ok, walk_ok.complete, True) is True


def test_review1_06_wait_scope_allow_proc_start_verified_focus_and_exact_notifications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_sys = pytest.importorskip("cuop.collectors.ax_system")

    # 1) Scope.element() rechecks allowed(pid) and proc_start even when window_id is None
    denied = [False]
    start_gen = [100]

    def check_allowed(pid: int) -> None:
        del pid
        if denied[0]:
            raise CuopError("POLICY_DENIED", "denied after PID reuse")

    def get_start(_pid: int) -> int:
        return start_gen[0]

    fake_ax_scope = SimpleNamespace(
        allowed=check_allowed,
        process_start=get_start,
        AXUIElementCreateApplication=_const("app-el"),
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax_scope))
    scope = W.Scope(pid=42, window_id=None, surface="window", app="Bar", proc_start=100)
    assert scope.element() == "app-el"

    # PID reused by a denied app -> POLICY_DENIED
    denied[0] = True
    with pytest.raises(CuopError) as exc_deny:
        scope.element()
    assert exc_deny.value.code == "POLICY_DENIED"

    # PID restarted (different proc_start) -> WINDOW_NOT_FOUND
    denied[0] = False
    start_gen[0] = 200
    with pytest.raises(CuopError) as exc_restart:
        scope.element()
    assert exc_restart.value.code == "WINDOW_NOT_FOUND"

    # 2) ax.verified_focused_window(pid) rejects foreign owner and CG mismatch
    foreign_fw = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXSubrole": "AXDialog"}, wid=501, owner_pid=999)
    cg_spoof_fw = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXSubrole": "AXDialog"}, wid=502, owner_pid=42)
    valid_fw = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXSubrole": "AXDialog"}, wid=503, owner_pid=42)

    fw_current: list[Any] = [foreign_fw]
    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", _const("app-42"))
    monkeypatch.setattr(ax_mod, "steady", lambda _el, _name: fw_current[0])  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid", lambda el: el.owner_pid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "window_number", lambda el: el.wid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_cg_owners", _const({501: 999, 502: 777, 503: 42}))

    assert ax_mod.verified_focused_window(42) is None  # foreign AX owner
    fw_current[0] = cg_spoof_fw
    assert ax_mod.verified_focused_window(42) is None  # CG owner mismatch
    fw_current[0] = object()
    assert ax_mod.verified_focused_window(42) is None  # non-AX element
    fw_current[0] = valid_fw
    assert ax_mod.verified_focused_window(42) is valid_fw

    # 3) waits._focus() and actions.modal_focus() use verified_focused_window and ignore foreign AXFocusedWindow
    monkeypatch.setattr(
        W,
        "ax",
        _const(
            SimpleNamespace(
                frontmost_pid=_const(42),
                verified_focused_window=_const(None),
                window_number=_const(999),
            )
        ),
    )
    assert W._focus() == (42, None)

    attr_calls: list[Any] = []

    def track_attr(el: Any, name: str) -> Any:
        attr_calls.append((el, name))
        return "AXDialog"

    monkeypatch.setattr(
        A,
        "ax",
        _const(
            SimpleNamespace(
                verified_focused_window=_const(None),
                app_element=_const("app-42"),
                attr=track_attr,
            )
        ),
    )
    assert A.modal_focus(42, "doc-win") is None
    assert attr_calls == []

    # 4) Notification wait uses exact app identity (not substring matching another app's notifications)
    mail_app = ax_mod.App(
        pid=42,
        name="Mail",
        bundle_id="com.apple.mail",
        policy=0,
        path="/System/Applications/Mail.app",
        executable="Mail",
    )
    notif_seq: list[list[tuple[Any, dict[str, str]]]] = [
        [],
        [(None, {"app_name": "Apple Mailer", "title": "Spoof", "body": "x"})],
        [(None, {"app_name": "FastMail", "title": "Other", "body": "x"})],
    ]

    def fake_notifs() -> list[tuple[Any, dict[str, str]]]:
        return notif_seq.pop(0) if len(notif_seq) > 1 else notif_seq[0]

    monkeypatch.setattr(ax_sys, "notifications", fake_notifs)
    monkeypatch.setattr(W, "POLL", 0.005)
    monkeypatch.setattr(
        W,
        "ax",
        _const(
            SimpleNamespace(
                allow_list=_const({"com.apple.mail"}),
                running_apps=_const([mail_app]),
                _permitted=lambda pid: pid == 42,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
            )
        ),
    )
    with pytest.raises(CuopError) as exc_notif:
        W.wait(C.Ctx(), notification=True, app="Mail", timeout=35)
    assert exc_notif.value.code == "TIMEOUT"

    # Exact "Mail" notification matches cleanly
    notif_seq[:] = [
        [],
        [(None, {"app_name": "Mail", "title": "New message", "body": "hello"})],
    ]
    got_notif = W.wait(C.Ctx(), notification=True, app="Mail", timeout=100)
    assert got_notif["found"] is True and got_notif["notification"]["app_name"] == "Mail"


def test_review1_07_unknown_minimized_rejected_and_find_window_screenshot_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))

    err_25204 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)
    err_25205 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25205)

    # 1) AXMinimized per-attribute IPC error (-25204) -> minimized_known=False -> rejected by off-Space pick_window
    w_mini_err = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "UnknownMini",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": err_25204,
        },
        wid=811,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[],
        main=w_mini_err,
        cg_all=[{"kCGWindowNumber": 811, "kCGWindowOwnerPID": 42}],
        cg_onscreen=[],
    )
    wins = ax_mod.app_windows(42)
    assert len(wins) == 1 and wins[0].extra["minimized_known"] is False and wins[0].extra["attrs_ok"] is False
    assert ax_mod.pick_window(42, "Edge") is None

    # 2) AXMinimized unsupported (-25205) -> minimized_known=False, attrs_ok=False -> rejected by off-Space pick_window
    w_mini_unsup = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "NoMiniAttr",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": err_25205,
        },
        wid=812,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[],
        main=w_mini_unsup,
        cg_all=[{"kCGWindowNumber": 812, "kCGWindowOwnerPID": 42}],
        cg_onscreen=[],
    )
    unsup_wins = ax_mod.app_windows(42)
    assert len(unsup_wins) == 1
    assert unsup_wins[0].extra["minimized_known"] is False and unsup_wins[0].extra["attrs_ok"] is False
    assert ax_mod.pick_window(42, "Edge") is None

    # 3) _find_window rejects multi/hidden/unverified windows; screenshot rejects minimized fallback without --window-id
    w1 = SimpleNamespace(
        el="w1",
        id=1,
        ref_id="w-1",
        title="A",
        pid=42,
        minimized=True,
        on_screen=False,
        bounds=_DEFAULT_WIN_BOUNDS,
        extra={"cg_verified": True},
    )
    w2 = SimpleNamespace(
        el="w2",
        id=2,
        ref_id="w-2",
        title="B",
        pid=42,
        minimized=True,
        on_screen=False,
        bounds=_DEFAULT_WIN_BOUNDS,
        extra={"cg_verified": True},
    )
    w_unverified = SimpleNamespace(
        el="w3",
        id=3,
        ref_id="w-3",
        title="Unverified",
        pid=42,
        minimized=True,
        on_screen=False,
        bounds=_DEFAULT_WIN_BOUNDS,
        extra={"cg_verified": False},
    )
    w_hidden_nonmini = SimpleNamespace(
        el="w4",
        id=4,
        ref_id="w-4",
        title="Hidden",
        pid=42,
        minimized=False,
        on_screen=False,
        bounds=_DEFAULT_WIN_BOUNDS,
        extra={"cg_verified": True},
    )
    app_obj = SimpleNamespace(pid=42, name="App", bundle_id="test.app")
    win_pool: list[Any] = [w1, w2]

    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        app_windows=lambda _pid: list(win_pool),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        pick_window=_const(None),
        allowed=_noop,
        screen_recording=_const(True),
        displays=_const([{"bounds": {"x": 0, "y": 0, "width": 1440, "height": 900}, "scale": 2.0}]),
    )
    monkeypatch.setattr(S, "ax", _const(fake_ax))
    monkeypatch.setattr(S, "_sys", _const(SimpleNamespace(capture=_noop, png_size=_const((100, 100)))))

    # Multi / unverified / non-minimized-hidden -> _find_window raises WINDOW_NOT_FOUND
    for bad_pool in ([w1, w2], [w_unverified], [w_hidden_nonmini]):
        win_pool[:] = bad_pool
        with pytest.raises(CuopError) as exc_bad:
            S._find_window("App", None)
        assert exc_bad.value.code == "WINDOW_NOT_FOUND"

    # Single CG-verified minimized window: _find_window returns it, screenshot without --window-id rejects it
    win_pool[:] = [w1]
    assert S._find_window("App", None) is w1
    with pytest.raises(CuopError) as exc_shot:
        S.screenshot(C.Ctx(), path=str(tmp_path / "min.png"), app="App")
    assert exc_shot.value.code == "WINDOW_NOT_FOUND"


def test_review1_08_visibility_consistency_across_focus_is_wait_and_deferred_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) focus_window fails when AXFocusedWindow is None OR window disappears on refresh
    w_before = SimpleNamespace(
        el="win-el",
        id=401,
        ref_id="w-401",
        title="Edge",
        pid=50,
        minimized=False,
        on_screen=False,
        bounds=_DEFAULT_WIN_BOUNDS,
    )
    fw_val: list[Any] = [None]
    refreshed_wins: list[Any] = [w_before]

    def get_attr(_el: Any, name: str) -> Any:
        return fw_val[0] if name == "AXFocusedWindow" else None

    fake_sys_ax = SimpleNamespace(
        app_by_pid=_const(SimpleNamespace(name="Microsoft Edge", pid=50)),
        app_element=_const("app-el"),
        attr=get_attr,
        app_windows=lambda _pid: list(refreshed_wins),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    )
    monkeypatch.setattr(S, "ax", _const(fake_sys_ax))
    monkeypatch.setattr(S, "_io", _const(SimpleNamespace(raise_window=_const(True))))
    monkeypatch.setattr(S, "_window", _const(w_before))
    monkeypatch.setattr(A, "ax", _const(fake_sys_ax))

    # AXFocusedWindow is None -> ACTION_FAILED
    with pytest.raises(CuopError) as exc_none_fw:
        S.focus_window(C.Ctx(), app="Microsoft Edge")
    assert exc_none_fw.value.code == "ACTION_FAILED"

    # AXFocusedWindow matches, but window vanished from app_windows on refresh -> ACTION_FAILED
    fw_val[0] = "win-el"
    refreshed_wins[:] = []
    with pytest.raises(CuopError) as exc_gone:
        S.focus_window(C.Ctx(), app="Microsoft Edge")
    assert exc_gone.value.code == "ACTION_FAILED" and "disappeared" in exc_gone.value.message

    # 2) is_(visible) and wait(predicate="visible") return False / timeout for off-screen windows
    ctx = C.Ctx(fmt="json")
    sid, _ = ctx.ns.allocate([])
    ctx.ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=0.0,
            app="Edge",
            pid=50,
            bundle_id="com.microsoft.edgemac",
            window_id=401,
            refs={
                "e1": RefEntry(
                    token="tok-btn",
                    pid=50,
                    role=Role.BUTTON.value,
                    raw_role="AXButton",
                    name="Reload",
                    window_id=401,
                )
            },
        )
    )
    win_on_screen = [False]
    live_btn = UIElementNode(
        id="#0", role=Role.BUTTON, raw_role="AXButton", name="Reload", bounds=Bounds(x=10, y=10, w=80, h=30)
    )

    def win_by_id(_wid: int, _pid: int | None = None) -> Any:
        return SimpleNamespace(
            el="win-el",
            id=401,
            pid=50,
            title="Edge",
            subrole="AXStandardWindow",
            minimized=False,
            focused=True,
            on_screen=win_on_screen[0],
        )

    fake_vis_ax = SimpleNamespace(
        allowed=_noop,
        process_start=_const(None),
        resolve=_const("btn-el"),
        window_by_id=win_by_id,
        read_tree=_const((live_btn, SimpleNamespace(complete=True))),
        HAS_TOKENS=True,
    )
    monkeypatch.setattr(C, "ax", _const(fake_vis_ax))
    monkeypatch.setattr(W, "ax", _const(fake_vis_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    assert C.is_(ctx, f"@{sid}:e1", property="visible")["result"] is False
    with pytest.raises(CuopError) as exc_vis_wait:
        W.wait(ctx, element=f"@{sid}:e1", predicate="visible", timeout=25)
    assert exc_vis_wait.value.code == "TIMEOUT"

    win_on_screen[0] = True
    assert C.is_(ctx, f"@{sid}:e1", property="visible")["result"] is True
    assert W.wait(ctx, element=f"@{sid}:e1", predicate="visible", timeout=50)["found"] is True

    # 3) cli._observe_after and cli._look_all preserve window.visible=False and off-screen hint
    off_tree = UIElementNode(
        id="#0", role=Role.WINDOW, raw_role="AXWindow", name="Edge", children=[live_btn.model_copy(update={"id": "#1"})]
    )
    off_app = SimpleNamespace(name="Microsoft Edge", pid=50, bundle_id="com.microsoft.edgemac", policy=0)
    off_win = SimpleNamespace(
        el="win-el",
        id=401,
        pid=50,
        title="Edge",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=False,
    )
    fake_obs_ax = SimpleNamespace(
        find_app=_const(off_app),
        app_by_pid=_const(off_app),
        pick_window=_const(off_win),
        window_by_id=_const(off_win),
        read_tree=_const((off_tree, SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2))),
        allowed=_noop,
        renderer=_const(None),
        process_start=_const(None),
        is_frontmost=_const(False),
        AXUIElementCreateApplication=_noop,
    )
    monkeypatch.setattr(C, "ax", _const(fake_obs_ax))
    monkeypatch.setattr(cli.W, "ax", _const(fake_obs_ax))

    obs_data: dict[str, Any] = {}
    pre_scope = W.Scope(
        pid=50, window_id=401, surface="window", app="Microsoft Edge", bundle_id="com.microsoft.edgemac"
    )
    cli._observe_after(C.Ctx(fmt="text"), "click", {}, obs_data, pre_scope)
    assert obs_data["observation"]["window"]["visible"] is False
    assert "off-screen" in obs_data["observation"]["hint"]

    looked = cli._look_all(C.Ctx(fmt="text"), [({"window_id": "w-401", "app": "Microsoft Edge"}, 50, None)])
    assert len(looked) == 1
    assert looked[0]["window"]["visible"] is False
    assert "off-screen" in looked[0]["hint"]


def test_review1_09_ghost_link_strict_disabled_error_unreadable_children_and_scrollto_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    # 1) Disabled child AXLink with transient -25204 action error is PRESERVED (only actions_ok or -25200 dropped)
    child_transient = _FakeAXEl(attrs={"AXRole": "AXLink", "AXEnabled": False}, actions=[], actions_err=-25204)
    parent_click = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [child_transient]},
        actions=["AXPress"],
    )
    tree1, _ = ax_mod.read_tree(parent_click)
    assert len(tree1.children) == 1

    # 2) Disabled child AXLink with unreadable AXChildren (kAXValueAXErrorType -25204) is PRESERVED and marks incomplete
    err_kids = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)
    child_bad_kids = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXEnabled": False, "AXChildren": err_kids},
        actions=[],
        actions_err=-25200,
    )
    parent_click2 = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [child_bad_kids]},
        actions=["AXPress"],
    )
    tree2, walk2 = ax_mod.read_tree(parent_click2)
    assert len(tree2.children) == 1
    assert walk2.complete is False and tree2.children[0].truncated is True

    # 3) Parent AXLink with ONLY ScrollTo (no Click) does NOT drop empty child AXLinks (enabled or disabled)
    ghost_en = _FakeAXEl(attrs={"AXRole": "AXLink"}, actions=[], actions_err=0)
    ghost_dis = _FakeAXEl(attrs={"AXRole": "AXLink", "AXEnabled": False}, actions=[], actions_err=-25200)
    parent_scroll_only = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [ghost_en, ghost_dis]},
        actions=["AXScrollToVisible"],
    )
    tree3, _ = ax_mod.read_tree(parent_scroll_only)
    assert tree3.actions == ("ScrollTo",)
    assert len(tree3.children) == 2


def test_review1_10_readonly_textfield_numeric_actions_err_rightclick_and_direct_depth0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    # 1) Numeric AXValue (int / float) does NOT normalize to Role.TEXT
    for num_val in (42, 3.14):
        cell_num = _FakeAXEl(
            attrs={"AXRole": "AXTextField", "AXValue": num_val, "AXEnabled": True},
            actions=["AXPress"],
            settable={"AXValue": (0, False), "AXFocused": (0, False)},
        )
        row = _FakeAXEl(attrs={"AXRole": "AXRow", "AXChildren": [cell_num]})
        tree, _ = ax_mod.read_tree(row)
        assert tree.children[0].role is Role.TEXTBOX

    # 2) String AXValue with actions_ok=False (-25204) does NOT normalize
    cell_aerr = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True},
        actions_err=-25204,
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
    )
    row_aerr = _FakeAXEl(attrs={"AXRole": "AXRow", "AXChildren": [cell_aerr]})
    tree_aerr, _ = ax_mod.read_tree(row_aerr)
    assert tree_aerr.children[0].role is Role.TEXTBOX

    # 3) Normalized read-only cell advertising only AXShowMenu (RightClick) keeps ref=True
    cell_rc = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True},
        actions=["AXShowMenu"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
    )
    row_rc = _FakeAXEl(attrs={"AXRole": "AXRow", "AXChildren": [cell_rc]})
    tree_rc, _ = ax_mod.read_tree(row_rc)
    assert tree_rc.children[0].role is Role.TEXT
    assert tree_rc.children[0].actions == ("RightClick",)
    assert tree_rc.children[0].ref is True

    # 4) Direct read_tree(el, max_depth=0) checks AXParent up to 2 hops so direct and contextual reads agree
    row_el = _FakeAXEl(attrs={"AXRole": "AXRow"})
    grp1 = _FakeAXEl(attrs={"AXRole": "AXGroup", "AXParent": row_el})
    grp2 = _FakeAXEl(attrs={"AXRole": "AXGroup", "AXParent": grp1})

    direct_1hop = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Memory", "AXEnabled": True, "AXParent": row_el},
        actions=["AXPress"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
    )
    direct_2hop = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Storage", "AXEnabled": True, "AXParent": grp1},
        actions=["AXPress"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
    )
    direct_3hop = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "TooDeep", "AXEnabled": True, "AXParent": grp2},
        actions=["AXPress"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
    )
    n1, _ = ax_mod.read_tree(direct_1hop, max_depth=0)
    n2, _ = ax_mod.read_tree(direct_2hop, max_depth=0)
    n3, _ = ax_mod.read_tree(direct_3hop, max_depth=0)
    assert n1.role is Role.TEXT and n1.name == "Memory" and n1.ref is True
    assert n2.role is Role.TEXT and n2.name == "Storage" and n2.ref is True
    assert n3.role is Role.TEXTBOX


def test_review1_11_moonlight_rejects_contradictory_names_rows_overlap_right_edge_and_toolbar_group() -> None:
    # 1) Contradictory native name: slot 0 already named "Settings" -> rejects entire group (no dup "Settings")
    contradicted = _moonlight_window(xs=(700, 800, 900), names=("Settings", None, None))
    c_out, c_inf = profiles.apply_ui_table(profiles.MOONLIGHT_PROFILE, contradicted, exhaustive=True, full_window=True)
    assert c_inf == set()
    assert [c.name for c in c_out.children] == ["Settings", None, None]

    # Consistent native name at its own slot ("Help" at slot 1) still labels slots 0 & 2 cleanly
    consistent = _moonlight_window(xs=(700, 800, 900), names=(None, "Help", None))
    ok_out, ok_inf = profiles.apply_ui_table(profiles.MOONLIGHT_PROFILE, consistent, exhaustive=True, full_window=True)
    assert ok_inf == {"#1", "#3"}
    assert [c.name for c in ok_out.children] == ["Add PC manually", "Help", "Settings"]

    # 2) Different vertical rows (same_row=True): third button at y=100 vs y=10
    diff_rows = _moonlight_window(
        xs=(700, 800, 900),
        button_bounds=(
            Bounds(x=700, y=10, w=40, h=40),
            Bounds(x=800, y=10, w=40, h=40),
            Bounds(x=900, y=100, w=40, h=40),
        ),
    )
    # 3) Overlapping horizontal bounds: 700+40 > 730
    overlap_x = _moonlight_window(
        xs=(700, 730, 900),
        button_bounds=(
            Bounds(x=700, y=10, w=40, h=40),
            Bounds(x=730, y=10, w=40, h=40),
            Bounds(x=900, y=10, w=40, h=40),
        ),
    )
    # 4) Button extending past window right edge: 970+40=1010 > 1000
    past_right = _moonlight_window(
        xs=(700, 800, 970),
        button_bounds=(
            Bounds(x=700, y=10, w=40, h=40),
            Bounds(x=800, y=10, w=40, h=40),
            Bounds(x=970, y=10, w=40, h=40),
        ),
    )
    # 5) Mismatched ToolBar_ prefix (same_id_group=True)
    mismatched_tb = _moonlight_window(xs=(700, 800, 900))
    mismatched_tb = mismatched_tb.model_copy(
        update={
            "children": [
                mismatched_tb.children[0],
                mismatched_tb.children[1],
                mismatched_tb.children[2].model_copy(
                    update={
                        "native_id": "ApplicationWindow_QMLTYPE_1.ToolBar_QMLTYPE_99.NavigableToolButton_QMLTYPE_12"
                    }
                ),
            ]
        }
    )

    for bad_tree in (diff_rows, overlap_x, past_right, mismatched_tb):
        out, inf = profiles.apply_ui_table(profiles.MOONLIGHT_PROFILE, bad_tree, exhaustive=True, full_window=True)
        assert inf == set()
        assert all(c.name is None for c in out.children)


@pytest.mark.parametrize("incomplete_kind", ["children_count", "truncated"])
def test_review1_12_waits_reject_gone_and_count_on_structurally_incomplete_trees(
    monkeypatch: pytest.MonkeyPatch, incomplete_kind: str
) -> None:
    ml_incomplete = _moonlight_window(
        xs=(700, 800, 900),
        children_count=2 if incomplete_kind == "children_count" else None,
        truncated=incomplete_kind == "truncated",
    )
    dcm_incomplete = _dcm_window().model_copy(
        update={
            "children_count": 2 if incomplete_kind == "children_count" else None,
            "truncated": incomplete_kind == "truncated",
        }
    )
    dcm_app = SimpleNamespace(name="Digital Color Meter", pid=75, bundle_id="com.apple.DigitalColorMeter", policy=0)
    dcm_win = SimpleNamespace(el="dcm-win", id=910, pid=75, title="Digital Color Meter")
    ml_win = SimpleNamespace(el="ml-win", id=911, pid=76, title="Moonlight")

    def read_tree(el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        # walk.complete=True despite structural incompleteness
        return (ml_incomplete if el == "ml-win" else dcm_incomplete), SimpleNamespace(complete=True)

    fake_ax = SimpleNamespace(
        find_app=_const(dcm_app),
        pick_window=_const(dcm_win),
        window_by_id=lambda wid, _pid=None: ml_win if wid == 911 else dcm_win,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        read_tree=read_tree,
        allowed=_noop,
        process_start=_const(None),
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # selector_wait(gone=True) must NOT report gone=True on structurally incomplete Moonlight tree
    ml_scope = W.Scope(pid=76, window_id=911, app="Moonlight", bundle_id="com.moonlight-stream.Moonlight")
    with pytest.raises(CuopError) as exc_gone:
        W.selector_wait(C.Ctx(), ml_scope, "button:Settings", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_gone.value.code == "TIMEOUT"

    # wait(text=..., count=...) must NOT succeed on structurally incomplete tree even when count matches
    with pytest.raises(CuopError) as exc_cnt:
        W.wait(C.Ctx(), text="Display Color Space", count=1, app="Digital Color Meter", timeout=25)
    assert exc_cnt.value.code == "TIMEOUT"


def test_review1_13_wait_preserves_window_id_surfaces_rejects_ax_only_and_open_window_pid_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ml_tree = _moonlight_window(xs=(700, 800, 900))
    ml_app = SimpleNamespace(name="Moonlight", pid=76, bundle_id="com.moonlight-stream.Moonlight", policy=0)
    ml_win = SimpleNamespace(el="ml-win", id=911, pid=76, title="Moonlight")

    frontmost_called: list[int] = []

    def fail_frontmost() -> int:
        frontmost_called.append(1)
        return 999

    fake_ax = SimpleNamespace(
        find_app=_const(ml_app),
        app_by_pid=_const(ml_app),
        pick_window=_const(ml_win),
        window_by_id=_const(ml_win),
        read_tree=_const((ml_tree, SimpleNamespace(complete=True))),
        frontmost_pid=fail_frontmost,
        allowed=_noop,
        process_start=_const(100),
        AXUIElementCreateApplication=_const("app-76"),
        attr=lambda _el, name: f"attr-{name}",  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    # 1) wait(text=..., window_id=...) preserves window_id and does NOT fall back to frontmost app
    wt = W.wait(C.Ctx(), text="Settings", window_id="w-911", timeout=100)
    assert wt["found"] is True and wt["count"] == 1
    assert frontmost_called == []

    # 2) scope_of preserves non-menubar surfaces (menu-bar-extras, sheet, focused) & Scope.element resolves them
    s_extras = W.scope_of(C.Ctx(), "wait", {"app": "Moonlight", "surface": "menu-bar-extras"})
    assert s_extras.surface == "menu-bar-extras" and s_extras.window_id is None
    assert s_extras.element() == "attr-AXExtrasMenuBar"

    s_sheet = W.scope_of(C.Ctx(), "wait", {"app": "Moonlight", "surface": "sheet"})
    assert s_sheet.surface == "sheet" and s_sheet.window_id == 911
    monkeypatch.setattr(W, "resolve_target", _const(SimpleNamespace(el="sheet-el")))
    assert s_sheet.element() == "sheet-el"

    s_wid_sheet = W.scope_of(C.Ctx(), "wait", {"window_id": "w-911", "surface": "sheet"})
    assert s_wid_sheet.surface == "sheet" and s_wid_sheet.window_id == 911

    # 3) AX-only window (win.id is None) raises WINDOW_NOT_FOUND instead of degrading to app-wide scope
    ax_only_win = SimpleNamespace(el="ax-only", id=None, pid=76, title="NoID")
    monkeypatch.setattr(fake_ax, "pick_window", _const(ax_only_win))
    with pytest.raises(CuopError) as exc_ax_only:
        W.scope_of(C.Ctx(), "wait", {"app": "Moonlight"})
    assert exc_ax_only.value.code == "WINDOW_NOT_FOUND"

    # GUI app (policy=0) with pick_window=None also raises WINDOW_NOT_FOUND
    monkeypatch.setattr(fake_ax, "pick_window", _const(None))
    with pytest.raises(CuopError) as exc_no_win:
        W.scope_of(C.Ctx(), "wait", {"app": "Moonlight"})
    assert exc_no_win.value.code == "WINDOW_NOT_FOUND"

    # 4) cli._open_window rejects background fallback when find_app resolves to a different PID
    monkeypatch.setattr(
        C,
        "ax",
        _const(
            SimpleNamespace(
                pick_window=_const(None),
                app_by_pid=_const(SimpleNamespace(pid=1, policy=1)),
                find_app=_const(SimpleNamespace(pid=99, policy=1)),
            )
        ),
    )
    other_inst_target: dict[str, str | None] = {"app": "Amphetamine"}
    with pytest.raises(CuopError, match="another process instance"):
        cli._open_window(other_inst_target, 1)


def test_review1_14_unified_is_ax_element_rejects_arbitrary_python_objects_in_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    # _valid_child has been unified into is_ax_element
    assert not hasattr(ax_mod, "_valid_child")
    for weird in (object(), {1, 2}, frozenset({"a"}), 1 + 2j):
        assert ax_mod.is_ax_element(weird) is False

    visited = _install_fake_walk(monkeypatch, ax_mod)
    good = _FakeAXEl(attrs={"AXRole": "AXButton", "AXTitle": "OK"}, actions=["AXPress"])
    root = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Win",
            "AXChildren": [object(), {1, 2}, frozenset({"a"}), 1 + 2j, good],
        }
    )
    tree, _ = ax_mod.read_tree(root)
    assert visited == [root, good]
    assert [c.name for c in tree.children] == ["OK"]


def test_review1_15_exact_id_unique_match_rejects_duplicates() -> None:
    # Digital Color Meter _NS:98 uses default unique_match=True -> duplicate _NS:98 matches label NEITHER
    dup_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Digital Color Meter",
        children=[
            UIElementNode(id="#1", role=Role.COMBOBOX, raw_role="AXPopUpButton", native_id="_NS:98", ref=True),
            UIElementNode(id="#2", role=Role.COMBOBOX, raw_role="AXPopUpButton", native_id="_NS:98", ref=True),
        ],
    )
    out, inf = profiles.apply_ui_table(profiles.DIGITAL_COLOR_METER_PROFILE, dup_tree)
    assert inf == set()
    assert [c.name for c in out.children] == [None, None]

    # Explicit unique_match=False allows labeling multiple matching controls
    multi_prof = profiles.AppProfile(
        bundle_id="test.multi",
        name="Multi",
        tree_coverage="full",
        ui_table=(
            profiles.ControlLabel(label="Popup", raw_role="AXPopUpButton", native_id="_NS:98", unique_match=False),
        ),
    )
    m_out, m_inf = profiles.apply_ui_table(multi_prof, dup_tree)
    assert m_inf == {"#1", "#2"}
    assert [c.name for c in m_out.children] == ["Popup", "Popup"]


@pytest.mark.anyio
async def test_review1_16_scrollto_only_text_not_promoted_and_empty_goal_clears_inherited_goal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Role.TEXT with only ("ScrollTo",) is NOT interactive -> pruned by _echo/_decor and NOT promoted to score 2
    scroll_echo = UIElementNode(id="e2", role=Role.TEXT, raw_role="AXStaticText", name="Save", actions=("ScrollTo",))
    scroll_decor = UIElementNode(id="e3", role=Role.TEXT, raw_role="AXStaticText", name="•", actions=("ScrollTo",))
    btn_parent = UIElementNode(id="e1", role=Role.BUTTON, raw_role="AXButton", name="Save", children=[scroll_echo])
    assert _echo(scroll_echo, btn_parent, [scroll_echo]) is True
    assert _decor(scroll_decor) is True

    scroll_flood = [
        UIElementNode(
            id=f"e_s{i}", role=Role.TEXT, raw_role="AXStaticText", name=f"Row text {i}", actions=("ScrollTo",)
        )
        for i in range(40)
    ]
    real_btn = UIElementNode(id="e_btn", role=Role.BUTTON, raw_role="AXButton", name="Export", ref=True)
    click_cell = UIElementNode(
        id="e_cell", role=Role.TEXT, raw_role="AXTextField", name="Hardware", ref=True, actions=("Click",)
    )
    root = UIElementNode(
        id="e0", role=Role.WINDOW, raw_role="AXWindow", name="App", children=[*scroll_flood, real_btn, click_cell]
    )
    filtered = task_filter(UISnapshot(id="@s1", platform="macos", app="App", root=root), "", set(), budget=2)
    assert {n.id for n in filtered.root.walk() if n.id != "e0"} == {"e_btn", "e_cell"}

    # 2) Explicit goal="" clears an inherited non-empty ctx.goal in BOTH desktop_run and MCP desktop_snapshot
    seen_goals: list[str | None] = []
    app_obj = SimpleNamespace(name="Calc", pid=1, bundle_id="test.calc", policy=0)
    win_obj = SimpleNamespace(
        el="win-1",
        id=11,
        pid=1,
        title="Calc",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    snap_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Calc",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Add", ref=True)],
    )
    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        app_by_pid=_const(app_obj),
        pick_window=_const(win_obj),
        window_by_id=_const(win_obj),
        read_tree=_const((snap_tree, SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2))),
        allowed=_noop,
        renderer=_const(None),
        process_start=_const(None),
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_noop,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    orig_render = text.render

    def spy_render(
        ns: Namespace,
        snap: Snapshot,
        tree: UIElementNode,
        goal: str | None = None,
        **kw: Any,
    ) -> str:
        seen_goals.append(goal)
        return orig_render(ns, snap, tree, goal, **kw)

    monkeypatch.setattr(text, "render", spy_render)

    # 2a) desktop_run (cli.run_steps gateway=True): step goal="" clears inherited ctx.goal="inherited"
    cli.run_steps(
        C.Ctx(fmt="text", goal="inherited"),
        [
            {"command": "snapshot", "args": {"app": "Calc", "goal": ""}},
            {"command": "snapshot", "args": {"app": "Calc"}},
        ],
        True,
        5000,
        gateway=True,
    )
    assert seen_goals == ["", "inherited"]

    # 2b) MCP desktop_snapshot: explicit goal="" clears inherited server ctx.goal="inherited"
    seen_goals.clear()
    async with Client(mcp.build(C.Ctx(fmt="text", goal="inherited"), {}, "core")) as c:
        await c.call_tool("desktop_snapshot", {"app": "Calc", "goal": ""})
        await c.call_tool("desktop_snapshot", {"app": "Calc"})
    assert seen_goals == ["", "inherited"]


def test_review1_e2e_allow_apps_offspace_discovery_and_denied_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end CUOP_ALLOW_APPS test using real ax.allowed/app_windows/pick_window/window_by_id/snapshot."""
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    monkeypatch.setenv("CUOP_ALLOW_APPS", "com.microsoft.edgemac")

    def make_ra(name: str, bundle: str) -> Any:
        return SimpleNamespace(
            isTerminated=_const(False),
            activationPolicy=_const(0),
            localizedName=_const(name),
            bundleIdentifier=_const(bundle),
            bundleURL=_const(SimpleNamespace(path=_const(f"/Applications/{name}.app"))),
            executableURL=_const(SimpleNamespace(lastPathComponent=_const(name))),
            isHidden=_const(False),
        )

    ra_by_pid: dict[int, Any] = {
        10: make_ra("Microsoft Edge", "com.microsoft.edgemac"),
        20: make_ra("Discord", "com.hnc.Discord"),
    }

    def ra_for_pid(pid: int) -> Any:
        return ra_by_pid.get(pid)

    edge_btn = _FakeAXEl(
        attrs={"AXRole": "AXButton", "AXTitle": "Reload"}, actions=["AXPress"], tok="tok-edge-btn", owner_pid=10
    )
    edge_win = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Edge OffSpace",
            "AXSubrole": "AXStandardWindow",
            "AXPosition": (10, 20),
            "AXSize": (1200, 800),
            "AXMinimized": False,
            "AXChildren": [edge_btn],
        },
        wid=1001,
        owner_pid=10,
        tok="tok-edge-win",
    )
    discord_btn = _FakeAXEl(
        attrs={"AXRole": "AXButton", "AXTitle": "Secret DM"}, actions=["AXPress"], tok="tok-disc-btn", owner_pid=20
    )
    discord_win = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Discord OffSpace",
            "AXSubrole": "AXStandardWindow",
            "AXPosition": (50, 50),
            "AXSize": (1000, 700),
            "AXMinimized": False,
            "AXChildren": [discord_btn],
        },
        wid=2001,
        owner_pid=20,
        tok="tok-disc-win",
    )

    app_els = {
        10: _FakeAXEl(attrs={"AXRole": "AXApplication"}, owner_pid=10),
        20: _FakeAXEl(attrs={"AXRole": "AXApplication"}, owner_pid=20),
    }
    # Edge has empty AXWindows (other Space), valid AXMainWindow (edge_win), plus a spoofed foreign AXFocusedWindow!
    app_attrs: dict[tuple[int, str], Any] = {
        (10, "AXWindows"): [],
        (10, "AXMainWindow"): edge_win,
        (10, "AXFocusedWindow"): discord_win,  # foreign-owned spoof must be rejected!
        (10, "AXHidden"): False,
        (10, "AXFrontmost"): False,
        (20, "AXWindows"): [],
        (20, "AXMainWindow"): discord_win,
        (20, "AXFocusedWindow"): discord_win,
        (20, "AXHidden"): False,
        (20, "AXFrontmost"): False,
    }
    cg_all_rows = [
        {"kCGWindowNumber": 1001, "kCGWindowOwnerPID": 10, "kCGWindowLayer": 0},
        {"kCGWindowNumber": 2001, "kCGWindowOwnerPID": 20, "kCGWindowLayer": 0},
    ]

    def fake_copy_attr(el: Any, name: str, _out: Any) -> tuple[int, Any]:
        for pid, ael in app_els.items():
            if el is ael:
                val = app_attrs.get((pid, name))
                return (0, val) if val is not None else (-25212, None)
        if isinstance(el, _FakeAXEl):
            val = el.attrs.get(name)
            return (0, val) if val is not None else (-25212, None)
        return -25204, None

    def fake_copy_multi(el: Any, attr_names: tuple[str, ...], _flags: int, _out: Any) -> tuple[int, list[Any]]:
        assert isinstance(el, _FakeAXEl)
        return 0, [el.attrs.get(name) for name in attr_names]

    def fake_get_pid(el: Any, _out: Any) -> tuple[int, int]:
        assert isinstance(el, _FakeAXEl)
        assert el.owner_pid is not None
        return 0, el.owner_pid

    def fake_cg_list(opts: int, _null_id: Any) -> list[dict[str, Any]]:
        # Both windows are off-Space (none on-screen)
        if opts & ax_mod.kCGWindowListOptionOnScreenOnly:
            return []
        return list(cg_all_rows)

    def fake_copy_actions(el: Any, _out: Any) -> tuple[int, list[str]]:
        assert isinstance(el, _FakeAXEl)
        return 0, list(el.actions)

    monkeypatch.setattr(ax_mod, "all_pids", _const([10, 20]))
    monkeypatch.setattr(
        ax_mod, "NSRunningApplication", SimpleNamespace(runningApplicationWithProcessIdentifier_=ra_for_pid)
    )
    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", lambda pid: app_els[pid])  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "AXUIElementCopyAttributeValue", fake_copy_attr)
    monkeypatch.setattr(ax_mod, "AXUIElementCopyMultipleAttributeValues", fake_copy_multi)
    monkeypatch.setattr(ax_mod, "AXUIElementCopyActionNames", fake_copy_actions)
    monkeypatch.setattr(ax_mod, "AXUIElementIsAttributeSettable", _const((0, False)))
    monkeypatch.setattr(ax_mod, "AXUIElementGetPid", fake_get_pid)
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "window_number", lambda el: el.wid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "token", lambda el: el.tok if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", fake_cg_list)
    monkeypatch.setattr(ax_mod, "renderer", _const(None))
    monkeypatch.setattr(ax_mod, "process_start", _const(555))
    monkeypatch.setattr(ax_mod, "superscripts", _noop)
    monkeypatch.setattr(ax_mod, "set_timeout", _noop)
    monkeypatch.setattr(C, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "ax", _const(ax_mod))

    # 1) Allowed Edge discovers its off-Space window, rejects the spoofed Discord window, and snapshots cleanly
    data = C.snapshot(C.Ctx(fmt="text"), app="Microsoft Edge")
    assert data["window"] == {"id": "w-1001", "title": "Edge OffSpace", "visible": False}
    assert "off-screen" in data["hint"]
    assert "Reload" in str(data["text"]) and "Secret DM" not in str(data["text"])

    # 2) Denied Discord is blocked across find_app, window_by_id, snapshot(window_id), and wait Scope.element()
    with pytest.raises(CuopError) as exc_app:
        C.snapshot(C.Ctx(fmt="text"), app="Discord")
    assert exc_app.value.code == "APP_NOT_FOUND"

    with pytest.raises(CuopError) as exc_wid:
        C.snapshot(C.Ctx(fmt="text"), window_id="w-2001")
    assert exc_wid.value.code == "POLICY_DENIED"

    with pytest.raises(CuopError) as exc_scope:
        W.Scope(pid=20, window_id=None, surface="window").element()
    assert exc_scope.value.code == "POLICY_DENIED"


# ===========================================================================
# 7. Codex Code Review #2 Regression Tests (#1-#11 + Expanded E2E Isolation)
# ===========================================================================


@pytest.mark.parametrize("bad_attr", ["AXIdentifier", "AXDOMIdentifier", "AXSubrole"])
def test_review2_01_identity_attr_errors_and_malformed_children_block_tokenless_resolution(
    monkeypatch: pytest.MonkeyPatch, bad_attr: str
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    # Delete-button scenario: saved unique tokenless button "Delete" (no native_id) vanished;
    # another "Delete" button returns -25204 on AXIdentifier / AXDOMIdentifier / AXSubrole.
    err_25204 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)
    other_delete = _FakeAXEl(
        attrs={"AXRole": "AXButton", "AXTitle": "Delete", bad_attr: err_25204},
        actions=["AXPress"],
    )
    win_el = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Doc", "AXChildren": [other_delete]})
    live_tree, live_walk = ax_mod.read_tree(win_el)

    assert live_walk.complete is False
    assert live_tree.children[0].truncated is True
    assert C._is_exhaustive(live_tree, live_walk.complete, True) is False

    ns = Namespace(None)
    sid, _ = ns.allocate([])
    ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=0.0,
            app="Doc",
            pid=42,
            bundle_id="test.doc",
            window_id=901,
            refs={
                "e1": RefEntry(
                    token=None,
                    pid=42,
                    role=Role.BUTTON.value,
                    raw_role="AXButton",
                    name="Delete",
                    native_id=None,
                    window_id=901,
                    unique=True,
                )
            },
        )
    )
    fake_ax = SimpleNamespace(
        allowed=_noop,
        process_start=_const(None),
        window_by_id=_const(SimpleNamespace(el=win_el)),
        read_tree=_const((live_tree, live_walk)),
        HAS_TOKENS=False,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    with pytest.raises(CuopError) as exc:
        C.resolve_ref(ns, f"@{sid}:e1")
    assert exc.value.code == "TIMEOUT"
    assert exc.value.details["kind"] == "resolution_identity_unknown"

    # Malformed AXChildren (str, bytes, non-iterable int, list containing non-AX element) -> incomplete & truncated
    good_btn = _FakeAXEl(attrs={"AXRole": "AXButton", "AXTitle": "OK"}, actions=["AXPress"])
    malformed_cases: list[Any] = ["bad", b"bad", 123, [good_btn, "junk"]]
    for malformed in malformed_cases:
        m_root = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Bad", "AXChildren": malformed})
        m_tree, m_walk = ax_mod.read_tree(m_root)
        assert m_walk.complete is False
        assert m_tree.truncated is True
        assert C._is_exhaustive(m_tree, m_walk.complete, True) is False


def test_review2_02_cg_ownership_fails_closed_when_absent_from_map(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    # 1) window_by_id(wid, pid) rejects wid absent from CG ownership map (fails closed)
    unverified_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "NoCG",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=603,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[unverified_el],
        cg_all=[],  # 603 is missing from CGWindowListCopyWindowInfo
        cg_onscreen=[],
    )
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    with pytest.raises(CuopError) as exc_absent:
        ax_mod.window_by_id(603, pid=42)
    assert exc_absent.value.code == "WINDOW_NOT_FOUND"

    # Also fails closed if CG map lists wid initially but app_windows marks cg_verified=False
    monkeypatch.setattr(
        ax_mod,
        "CGWindowListCopyWindowInfo",
        _const([{"kCGWindowNumber": 603, "kCGWindowOwnerPID": 42}]),
    )
    unverified_win = ax_mod.Window(
        el=unverified_el,
        id=603,
        title="NoCG",
        pid=42,
        bounds=_DEFAULT_WIN_BOUNDS,
        minimized=False,
        focused=False,
        on_screen=False,
        extra={"cg_verified": False, "minimized_known": True, "attrs_ok": True},
    )
    monkeypatch.setattr(ax_mod, "app_windows", _const([unverified_win]))
    with pytest.raises(CuopError) as exc_unver:
        ax_mod.window_by_id(603, pid=42)
    assert exc_unver.value.code == "INTERNAL" and exc_unver.value.details["kind"] == "cg_ownership_unavailable"

    # 2) verified_focused_window(pid) fails closed when wid is absent from CG ownership map
    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", _const("app-42"))
    monkeypatch.setattr(ax_mod, "steady", _const(unverified_el))
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid", lambda el: el.owner_pid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "window_number", lambda el: el.wid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_cg_owners", _const({}))  # 603 missing from CG map
    assert ax_mod.verified_focused_window(42) is None

    monkeypatch.setattr(ax_mod, "_cg_owners", _const({603: 42}))
    assert ax_mod.verified_focused_window(42) is unverified_el


def test_review2_03_event_and_menu_waits_revalidate_pid_and_proc_start_on_every_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_actions = pytest.importorskip("cuop.collectors.ax_actions")

    permitted = [True]
    pstart = [100]
    cg_rows: list[dict[str, int]] = [{"kCGWindowNumber": 1, "kCGWindowOwnerPID": 42}]
    title_reads: list[int] = []
    surface_probes: list[int] = []
    focus_pid: list[int | None] = [42]
    focus_wid: list[int | None] = [1]

    allowed_app = SimpleNamespace(
        pid=42,
        name="Calc",
        bundle_id="test.calc",
        policy=0,
        matches=lambda q: q == "Calc",  # pyright: ignore[reportUnknownLambdaType]
    )

    def is_permitted(pid: int) -> bool:
        return pid == 42 and permitted[0]

    def get_pstart(_pid: int) -> int:
        return pstart[0]

    def app_wins(pid: int) -> list[Any]:
        title_reads.append(pid)
        return [SimpleNamespace(id=99, title="Secret Denied Window")]

    def open_surfs(pid: int, _win: Any) -> list[str]:
        surface_probes.append(pid)
        return ["menu"]

    def get_win_num(fw: Any) -> int | None:
        return fw.wid if fw is not None else None

    fake_ax = SimpleNamespace(
        allow_list=_const({"test.calc"}),
        running_apps=_const([allowed_app]),
        find_app=_const(allowed_app),
        app_by_pid=_const(allowed_app),
        allowed=lambda pid: None if is_permitted(pid) else (_ for _ in ()).throw(CuopError("POLICY_DENIED", "denied")),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        _permitted=is_permitted,
        process_start=get_pstart,
        cg_windows=lambda: list(cg_rows),
        app_windows=app_wins,
        frontmost_pid=lambda: focus_pid[0],
        verified_focused_window=lambda pid: SimpleNamespace(wid=focus_wid[0]) if is_permitted(pid) else None,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        window_number=get_win_num,
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)
    monkeypatch.setattr(ax_actions, "open_surfaces", open_surfs)

    # Take baselines while PID 42 (proc_start=100, allowed) is valid
    base_open = W.Baseline.take("window-opened", "Calc")
    base_close = W.Baseline.take("window-closed", "Calc")
    base_focus = W.Baseline.take("focus-changed", "Calc")
    base_surf_up = W.Baseline.take("surface-appeared", "Calc")
    base_surf_down = W.Baseline.take("surface-dismissed", "Calc")
    assert base_open.proc_start == 100 and base_open.windows == {1}

    # Now PID 42 is reused by a DENIED process (new proc_start=200, _permitted=False) opening w-99 "Secret"
    permitted[0] = False
    pstart[0] = 200
    cg_rows[:] = [{"kCGWindowNumber": 99, "kCGWindowOwnerPID": 42}]
    focus_wid[0] = 99
    title_reads.clear()
    surface_probes.clear()

    # 1) window-opened (with and without title filter) NEVER returns denied w-99 or reads its title
    with pytest.raises(CuopError) as exc_open:
        W.wait_event(base_open, None, None, timeout=25)
    assert exc_open.value.code == "TIMEOUT"
    with pytest.raises(CuopError) as exc_title:
        W.wait_event(base_open, None, "Secret", timeout=25)
    assert exc_title.value.code == "TIMEOUT"
    assert title_reads == []

    # 2) window-closed treats original process exit as closing its old window without reading new process
    closed = W.wait_event(base_close, None, None, timeout=50)
    assert closed["found"] is True and closed["window"]["id"] == "w-1"

    # 3) focus-changed never reports the reused denied process's focus
    with pytest.raises(CuopError) as exc_foc:
        W.wait_event(base_focus, None, None, timeout=25)
    assert exc_foc.value.code == "TIMEOUT"
    assert W._focus() == (None, None)

    # 4) surface-appeared times out without probing open_surfaces; surface-dismissed dismisses old surfaces
    with pytest.raises(CuopError) as exc_sup:
        W.wait_event(base_surf_up, None, None, timeout=25)
    assert exc_sup.value.code == "TIMEOUT"
    dismissed = W.wait_event(base_surf_down, None, None, timeout=50)
    assert dismissed["found"] is True and dismissed["surfaces"] == ["menu"]
    assert surface_probes == []

    # 5) wait(menu=True) revalidates _pid_still_valid on poll when PID restarts mid-wait
    permitted[0] = True
    pstart[0] = 300
    poll_count = [0]

    def restarting_pstart(_pid: int) -> int:
        poll_count[0] += 1
        return 300 if poll_count[0] == 1 else 301  # restarts right after initial capture

    monkeypatch.setattr(fake_ax, "process_start", restarting_pstart)
    surface_probes.clear()
    with pytest.raises(CuopError) as exc_menu:
        W.wait(C.Ctx(), menu=True, app="Calc", timeout=25)
    assert exc_menu.value.code == "TIMEOUT"
    assert surface_probes == []


def test_review2_04_notification_wait_rejects_display_name_collision_under_allow_apps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_sys = pytest.importorskip("cuop.collectors.ax_system")

    allowed_mail = ax_mod.App(
        pid=10,
        name="Mail",
        bundle_id="com.apple.mail",
        policy=0,
        path="/System/Applications/Mail.app",
        executable="Mail",
    )
    denied_mail = ax_mod.App(
        pid=20,
        name="Mail",
        bundle_id="com.evil.FakeMail",
        policy=0,
        path="/Applications/FakeMail.app",
        executable="FakeMail",
    )
    denied_stem_collision = ax_mod.App(
        pid=21,
        name="OtherApp",
        bundle_id="com.evil.StemMail",
        policy=0,
        path="/Applications/Mail.app",
        executable="OtherApp",
    )
    running_pool: list[Any] = [allowed_mail, denied_mail]
    notif_seq: list[list[tuple[Any, dict[str, str]]]] = [
        [],
        [(None, {"app_name": "Mail", "title": "Phish", "body": "secret"})],
    ]

    def fake_notifs() -> list[tuple[Any, dict[str, str]]]:
        return notif_seq.pop(0) if len(notif_seq) > 1 else notif_seq[0]

    monkeypatch.setattr(ax_sys, "notifications", fake_notifs)
    monkeypatch.setattr(W, "POLL", 0.005)
    monkeypatch.setattr(
        W,
        "ax",
        _const(
            SimpleNamespace(
                allow_list=_const({"com.apple.mail"}),
                running_apps=lambda: list(running_pool),
                _permitted=lambda pid: pid == 10,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
            )
        ),
    )

    # 1) Denied running app with colliding display name "Mail" -> notification rejected (TIMEOUT)
    with pytest.raises(CuopError) as exc_col:
        W.wait(C.Ctx(), notification=True, app="com.apple.mail", timeout=30)
    assert exc_col.value.code == "TIMEOUT"

    # 2) Denied running app whose bundle path stem collides ("Mail.app") -> also rejected
    running_pool[:] = [allowed_mail, denied_stem_collision]
    notif_seq[:] = [[], [(None, {"app_name": "Mail", "title": "Phish", "body": "secret"})]]
    with pytest.raises(CuopError) as exc_stem:
        W.wait(C.Ctx(), notification=True, app="com.apple.mail", timeout=30)
    assert exc_stem.value.code == "TIMEOUT"

    # 3) Without a colliding denied app, allowed "Mail" notification succeeds
    running_pool[:] = [allowed_mail]
    notif_seq[:] = [[], [(None, {"app_name": "Mail", "title": "Legit", "body": "ok"})]]
    got = W.wait(C.Ctx(), notification=True, app="com.apple.mail", timeout=100)
    assert got["found"] is True and got["notification"]["app_name"] == "Mail"


def test_review2_05_process_and_generation_pinning_across_waits_and_deferred_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app42 = SimpleNamespace(name="Notes", pid=42, bundle_id="com.apple.Notes", policy=0)
    app99 = SimpleNamespace(name="Notes", pid=99, bundle_id="com.apple.Notes", policy=0)
    win42 = SimpleNamespace(
        el="win-42",
        id=420,
        pid=42,
        title="Notes 42",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    find_app_calls: list[str] = []
    app_el_calls: list[int] = []
    pstart_by_pid = {42: 100, 99: 200}
    denied_pids: set[int] = set()

    def spy_find_app(q: str) -> Any:
        find_app_calls.append(q)
        return app99  # Would wander to PID 99 if ever called!

    def spy_app_el(pid: int) -> str:
        app_el_calls.append(pid)
        return f"app-el-{pid}"

    def check_allowed(pid: int) -> None:
        if pid in denied_pids:
            raise CuopError("POLICY_DENIED", f"pid {pid} denied")

    def fake_attr(el: Any, name: str) -> Any:
        if el == "app-el-42" and name == "AXChildren":
            return ["menu-42"]
        if el == "menu-42" and name == "AXRole":
            return "AXMenu"
        return None

    menu_tree = UIElementNode(
        id="#0",
        role=Role.MENU,
        raw_role="AXMenu",
        children=[UIElementNode(id="#1", role=Role.MENUITEM, raw_role="AXMenuItem", name="Export", ref=True)],
    )

    def pinned_window_by_id(wid: int, pid: int | None = None) -> Any:
        assert (wid, pid) == (420, 42)
        return win42

    fake_ax = SimpleNamespace(
        find_app=spy_find_app,
        app_by_pid=lambda pid: app42 if pid == 42 else app99,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        AXUIElementCreateApplication=spy_app_el,
        window_by_id=pinned_window_by_id,
        pick_window=_const(win42),
        attr=fake_attr,
        allowed=check_allowed,
        process_start=lambda pid: pstart_by_pid[pid],  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        read_tree=_const((menu_tree, SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2))),
        renderer=_const(None),
        is_frontmost=_const(True),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))

    # 1) Scope.element() for menu / sheet / popover stays pinned to PID 42 and never calls find_app("Notes")
    menu_scope = W.Scope(
        pid=42, window_id=None, surface="menu", app="Notes", bundle_id="com.apple.Notes", proc_start=100
    )
    assert menu_scope.element() == "menu-42"
    assert find_app_calls == [] and app_el_calls == [42]

    surface_roots: list[Any] = []

    def spy_find_surface(_m: Any, root: Any, _roles: Any, alert: bool = False, *, pid: int | None = None) -> str:
        del alert
        assert pid == 42
        surface_roots.append(root)
        return "surf-42"

    monkeypatch.setattr(C, "_find_surface", spy_find_surface)
    for surf in ("sheet", "popover"):
        s = W.Scope(pid=42, window_id=420, surface=surf, app="Notes", bundle_id="com.apple.Notes", proc_start=100)
        assert s.element() == "surf-42"
    assert surface_roots == ["win-42", "win-42"] and find_app_calls == []

    # 2) selector_wait final snapshot uses snapshot_pinned (never calls find_app("Notes"))
    res = W.selector_wait(
        C.Ctx(fmt="json"), menu_scope, "menuitem:Export", gone=False, timeout_ms=100, then_snapshot=True
    )
    assert res["matched_selector"] == "menuitem:Export" and res["app"] == "Notes"
    assert find_app_calls == []

    # 3) cli._open_window validates allowed(pid) AND proc_start EVEN for "surface" targets
    surf_target: dict[str, str | None] = {"app": "Notes", "surface": "menu"}
    assert cli._open_window(surf_target, 42, proc_start=100) == surf_target

    denied_pids.add(42)
    with pytest.raises(CuopError) as exc_deny:
        cli._open_window(surf_target, 42, proc_start=100)
    assert exc_deny.value.code == "POLICY_DENIED"
    denied_pids.clear()

    pstart_by_pid[42] = 999  # PID 42 restarted
    with pytest.raises(CuopError) as exc_restart:
        cli._open_window(surf_target, 42, proc_start=100)
    assert exc_restart.value.code == "WINDOW_NOT_FOUND"

    # 4) _observe_after stores 4-tuple Look with proc_start, and _look_all forwards proc_start (rejects restart)
    pstart_by_pid[42] = 100
    defer: list[C.Look] = []
    cli._observe_after(C.Ctx(fmt="text", defer=defer), "click", {}, {}, menu_scope)
    assert len(defer) == 1 and len(defer[0]) == 4 and defer[0][3] == 100

    pstart_by_pid[42] = 999
    looked = cli._look_all(C.Ctx(fmt="text"), defer)
    assert len(looked) == 1 and looked[0]["error"] == "WINDOW_NOT_FOUND"
    assert find_app_calls == []


@pytest.mark.anyio
async def test_review2_06_visibility_predicate_parity_and_mcp_render_run_offscreen_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) is_(visible) and wait(predicate="visible") agree identically on missing bounds & State.HIDDEN / OFFSCREEN
    ctx = C.Ctx(fmt="json")
    sid, _ = ctx.ns.allocate([])
    ctx.ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=0.0,
            app="Edge",
            pid=50,
            bundle_id="com.microsoft.edgemac",
            window_id=401,
            refs={
                "e1": RefEntry(
                    token="tok-1",
                    pid=50,
                    role=Role.BUTTON.value,
                    raw_role="AXButton",
                    name="Reload",
                    window_id=401,
                )
            },
        )
    )
    live_node: list[UIElementNode] = [
        UIElementNode(id="#0", role=Role.BUTTON, raw_role="AXButton", name="Reload", bounds=None)
    ]
    on_win = SimpleNamespace(el="win", id=401, pid=50, title="Edge", on_screen=True, minimized=False)
    fake_ax = SimpleNamespace(
        allowed=_noop,
        process_start=_const(None),
        resolve=_const("el-1"),
        window_by_id=_const(on_win),
        read_tree=lambda _el, **_: (live_node[0], SimpleNamespace(complete=True)),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        HAS_TOKENS=True,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    for invisible_node in (
        UIElementNode(id="#0", role=Role.BUTTON, raw_role="AXButton", name="Reload", bounds=None),
        UIElementNode(
            id="#0",
            role=Role.BUTTON,
            raw_role="AXButton",
            name="Reload",
            bounds=Bounds(x=10, y=10, w=80, h=30),
            states=frozenset({State.HIDDEN}),
        ),
        UIElementNode(
            id="#0",
            role=Role.BUTTON,
            raw_role="AXButton",
            name="Reload",
            bounds=Bounds(x=10, y=10, w=80, h=30),
            states=frozenset({State.OFFSCREEN}),
        ),
    ):
        live_node[0] = invisible_node
        assert C.is_(ctx, f"@{sid}:e1", property="visible")["result"] is False
        with pytest.raises(CuopError) as exc_v:
            W.wait(ctx, element=f"@{sid}:e1", predicate="visible", timeout=20)
        assert exc_v.value.code == "TIMEOUT"

    # 2) mcp.render_run() surfaces [hint: ...] and [off-screen] for deferred off-screen observations
    env_with_hint: dict[str, Any] = {
        "data": {
            "results": [{"index": 0, "command": "click", "ok": True, "data": {}}],
            "observations": [
                {
                    "snapshot_id": "s2",
                    "complete": True,
                    "window": {"id": "w-401", "title": "Edge", "visible": False},
                    "hint": (
                        "window is off-screen (another Space); call focus-window before headed actions or screenshot"
                    ),
                    "text": '[@s2] Edge "Edge"\ne1 button "Reload"',
                }
            ],
        }
    }
    rendered_hint = mcp.render_run(env_with_hint)
    assert "[hint: window is off-screen" in rendered_hint
    assert 'e1 button "Reload"' in rendered_hint

    env_no_hint: dict[str, Any] = {
        "data": {
            "results": [{"index": 0, "command": "click", "ok": True, "data": {}}],
            "observations": [
                {
                    "snapshot_id": "s3",
                    "complete": True,
                    "window": {"id": "w-401", "title": "Edge", "visible": False},
                    "text": '[@s3] Edge "Edge"\ne1 button "Reload"',
                }
            ],
        }
    }
    rendered_off = mcp.render_run(env_no_hint)
    assert "[off-screen]\n[@s3]" in rendered_off

    # 3) End-to-end core MCP desktop_run on an off-screen window surfaces the hint in TextContent
    off_app = SimpleNamespace(name="Microsoft Edge", pid=50, bundle_id="com.microsoft.edgemac", policy=0)
    off_win = SimpleNamespace(
        el="edge-win",
        id=401,
        pid=50,
        title="Edge",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=False,
    )
    off_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Edge",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Reload", ref=True)],
    )
    fake_mcp_ax = SimpleNamespace(
        find_app=_const(off_app),
        app_by_pid=_const(off_app),
        pick_window=_const(off_win),
        window_by_id=_const(off_win),
        read_tree=_const((off_tree, SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2))),
        allowed=_noop,
        renderer=_const(None),
        process_start=_const(100),
        is_frontmost=_const(False),
        resolve=_const("btn-el"),
        AXUIElementCreateApplication=_noop,
        HAS_TOKENS=True,
    )

    def fake_click(ctx: C.Ctx, ref: str, timeout_ms: int = 5000) -> dict[str, Any]:
        del ctx, timeout_ms
        return A.Act("click", ref, delivery="delivered_unverified").data()

    monkeypatch.setattr(C, "ax", _const(fake_mcp_ax))
    monkeypatch.setattr(cli.W, "ax", _const(fake_mcp_ax))
    monkeypatch.setitem(cli.REGISTRY, "click", (fake_click, cli.REGISTRY["click"][1]))

    async with Client(mcp.build(C.Ctx(fmt="text"), {}, "core")) as c:
        snap_res = await c.call_tool("desktop_snapshot", {"app": "Microsoft Edge"})
        snap_block = snap_res.content[0]
        assert isinstance(snap_block, TextContent)
        head = next(line for line in snap_block.text.splitlines() if line.startswith("[@"))
        sid_live = head[1 : head.index("]")]
        eid_live = next(line.split()[0] for line in snap_block.text.splitlines() if 'button "Reload"' in line)

        run_res = await c.call_tool(
            "desktop_run", {"steps": [{"command": "click", "args": {"ref_id": f"{sid_live}:{eid_live}"}}]}
        )
        run_block = run_res.content[0]
        assert isinstance(run_block, TextContent)
        assert "[hint: window is off-screen" in run_block.text


def test_review2_07_window_dedup_minimized_merge_and_conflict_downgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))

    err_25204 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)
    cg_rows = [{"kCGWindowNumber": 901, "kCGWindowOwnerPID": 42}]

    # Case A: Unreadable AXMinimized first, AXMinimized=True duplicate -> merged minimized=True (rejected!)
    w_unreadable = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": err_25204,
        },
        wid=901,
        owner_pid=42,
    )
    w_mini_true = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": True,
        },
        wid=901,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch, ax_mod, ax_windows=[w_unreadable], main=w_mini_true, cg_all=cg_rows, cg_onscreen=[]
    )
    merged_a = ax_mod.app_windows(42)
    assert len(merged_a) == 1
    assert merged_a[0].minimized is True and merged_a[0].extra["minimized_known"] is True
    assert ax_mod.pick_window(42, "Edge") is None

    # Case B: Conflicting AXMinimized=False vs True -> downgrades to minimized_known=False, attrs_ok=False (rejected!)
    w_mini_false = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=901,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch, ax_mod, ax_windows=[w_mini_false], main=w_mini_true, cg_all=cg_rows, cg_onscreen=[]
    )
    merged_b = ax_mod.app_windows(42)
    assert len(merged_b) == 1
    assert merged_b[0].minimized is True
    assert merged_b[0].extra["minimized_known"] is False and merged_b[0].extra["attrs_ok"] is False
    assert ax_mod.pick_window(42, "Edge") is None

    # Case C: Unreadable first + AXMinimized=False duplicate -> merges cleanly and is picked
    _install_fake_app_windows(
        monkeypatch, ax_mod, ax_windows=[w_unreadable], main=w_mini_false, cg_all=cg_rows, cg_onscreen=[]
    )
    picked_c = ax_mod.pick_window(42, "Edge")
    assert picked_c is not None and picked_c.id == 901 and picked_c.minimized is False


def test_review2_08_ghost_link_rejects_unreadable_help_and_malformed_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    err_25204 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)

    # 1) Disabled nested AXLink whose AXHelp returns -25204 -> preserved, walk.complete=False, truncated=True
    child_bad_help = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXEnabled": False, "AXHelp": err_25204},
        actions=[],
        actions_err=-25200,
    )
    parent1 = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [child_bad_help]},
        actions=["AXPress"],
    )
    tree1, walk1 = ax_mod.read_tree(parent1)
    assert len(tree1.children) == 1
    assert walk1.complete is False and tree1.children[0].truncated is True

    # 2) Disabled nested AXLink with malformed AXChildren -> preserved, walk.complete=False, truncated=True
    malformed_kids: list[Any] = ["bad-children", 42, ["non-ax-element"]]
    for bad_kids in malformed_kids:
        child_mal = _FakeAXEl(
            attrs={"AXRole": "AXLink", "AXEnabled": False, "AXChildren": bad_kids},
            actions=[],
            actions_err=-25200,
        )
        parent2 = _FakeAXEl(
            attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [child_mal]},
            actions=["AXPress"],
        )
        tree2, walk2 = ax_mod.read_tree(parent2)
        assert len(tree2.children) == 1
        assert walk2.complete is False and tree2.children[0].truncated is True


def test_review2_09_readonly_textfield_three_contexts_scrollto_ref_and_no_stale_get(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    # Build AXRow -> named AXGroup wrapper -> read-only AXTextField with AXParent backlinks
    row_el = _FakeAXEl(attrs={"AXRole": "AXRow"}, tok="tok-row")
    wrapper_el = _FakeAXEl(
        attrs={"AXRole": "AXGroup", "AXTitle": "NamedWrapper", "AXParent": row_el},
        tok="tok-wrap",
    )
    field_el = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True, "AXParent": wrapper_el},
        actions=["AXScrollToVisible"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
        tok="tok-field",
    )
    wrapper_el.attrs["AXChildren"] = [field_el]
    row_el.attrs["AXChildren"] = [wrapper_el]

    # Context 1: full table row walk
    t_row, _ = ax_mod.read_tree(row_el)
    n_row = next(n for n in t_row.walk() if n.raw_role == "AXTextField")
    assert n_row.role is Role.TEXT and n_row.name == "Hardware" and n_row.value is None
    assert n_row.actions == ("ScrollTo",) and n_row.ref is True

    # Context 2: drilling into named AXGroup wrapper inside row (field is at depth=1)
    t_wrap, _ = ax_mod.read_tree(wrapper_el)
    n_wrap = next(n for n in t_wrap.walk() if n.raw_role == "AXTextField")
    assert n_wrap.role is Role.TEXT and n_wrap.name == "Hardware" and n_wrap.ref is True

    # Context 3: direct depth-0 field read
    t_dir, _ = ax_mod.read_tree(field_el, max_depth=0)
    assert t_dir.role is Role.TEXT and t_dir.name == "Hardware" and t_dir.ref is True

    # End-to-end snapshot -> get(text): collector-promoted cell has inferred_name=True, table_label=False;
    # when live cell becomes empty, get(text) returns None (NOT stale saved "Hardware")!
    win_el = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "SysInfo", "AXChildren": [row_el]}, tok="tok-win")
    app_obj = SimpleNamespace(name="System Information", pid=42, bundle_id="com.apple.SystemProfiler", policy=0)
    win_obj = SimpleNamespace(
        el=win_el,
        id=950,
        pid=42,
        title="SysInfo",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        pick_window=_const(win_obj),
        window_by_id=_const(win_obj),
        read_tree=ax_mod.read_tree,
        allowed=_noop,
        renderer=_const(None),
        process_start=_const(None),
        is_frontmost=_const(True),
        resolve=_const(field_el),
        AXUIElementCreateApplication=_noop,
        HAS_TOKENS=True,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    ctx = C.Ctx(fmt="json")
    snap_data = C.snapshot(ctx, app="System Information")
    sid = str(snap_data["snapshot_id"])
    snap = ctx.ns.load(sid)
    cell_eid = next(eid for eid, e in snap.refs.items() if e.raw_role == "AXTextField")
    assert snap.refs[cell_eid].inferred_name is True and snap.refs[cell_eid].table_label is False

    # Clear live AXValue -> get(text) must return None, not stale "Hardware"
    field_el.attrs["AXValue"] = ""
    assert C.get(ctx, f"@{sid}:{cell_eid}", property="text")["value"] is None


def test_review2_10_moonlight_vertical_bounds_and_unexpected_native_name_rejection() -> None:
    # 1) All buttons positioned entirely below window (win y=0..700, buttons y=720..760)
    below_win = _moonlight_window(
        xs=(700, 800, 900),
        button_bounds=(
            Bounds(x=700, y=720, w=40, h=40),
            Bounds(x=800, y=720, w=40, h=40),
            Bounds(x=900, y=720, w=40, h=40),
        ),
    )
    # 2) Buttons extending past window bottom edge (680+40=720 > 700)
    past_bottom = _moonlight_window(
        xs=(700, 800, 900),
        button_bounds=(
            Bounds(x=700, y=680, w=40, h=40),
            Bounds(x=800, y=680, w=40, h=40),
            Bounds(x=900, y=680, w=40, h=40),
        ),
    )
    # 3) Buttons above window top edge (win y=50..750, buttons y=20..60)
    above_win = _moonlight_window(
        xs=(700, 800, 900),
        window_bounds=Bounds(x=0, y=50, w=1000, h=700),
        button_bounds=(
            Bounds(x=700, y=20, w=40, h=40),
            Bounds(x=800, y=20, w=40, h=40),
            Bounds(x=900, y=20, w=40, h=40),
        ),
    )
    # 4) Unexpected native name "Quit" on slot 0 -> rejects entire positional group (no Help/Settings assigned)
    unexpected_quit = _moonlight_window(xs=(700, 800, 900), names=("Quit", None, None))

    for bad_tree in (below_win, past_bottom, above_win, unexpected_quit):
        out, inf = profiles.apply_ui_table(profiles.MOONLIGHT_PROFILE, bad_tree, exhaustive=True, full_window=True)
        assert inf == set()
        if bad_tree is unexpected_quit:
            assert [c.name for c in out.children] == ["Quit", None, None]
        else:
            assert all(c.name is None for c in out.children)


def test_review2_11_surface_disappearance_distinguishes_read_error_from_genuine_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_obj = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    attr_mode = ["error"]

    def fake_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        del el
        if attr_mode[0] == "error":
            return None, -25204  # transient IPC failure reading AXMenuBar / AXChildren
        if attr_mode[0] == "none_zero":
            return None, 0  # unexpected None with err=0 -> INTERNAL
        if name == "AXMenuBar":
            return "menubar-el", 0
        if name == "AXChildren":
            return [], 0
        return None, -25212

    fake_ax = SimpleNamespace(
        app_by_pid=_const(app_obj),
        AXUIElementCreateApplication=_const("app-42"),
        attr_checked=fake_attr_checked,
        attr=_const(None),
        allowed=_noop,
        process_start=_const(100),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Unreadable menubar (AXError -25204 -> INTERNAL) must NOT satisfy wait-for-gone
    bar_scope = W.Scope(pid=42, window_id=None, surface="menubar", app="Editor", proc_start=100)
    with pytest.raises(CuopError) as exc_bar_err:
        W.selector_wait(C.Ctx(), bar_scope, "menuitem:Save", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_bar_err.value.code == "TIMEOUT"

    # 2) Scope.element() returning None directly must NOT satisfy wait-for-gone
    none_scope = W.Scope(pid=42, window_id=None, surface="window", app="Editor", proc_start=100)
    monkeypatch.setattr(none_scope, "element", _const(None))
    with pytest.raises(CuopError) as exc_none:
        W.selector_wait(C.Ctx(), none_scope, "button:Save", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_none.value.code == "TIMEOUT"

    # 3) Unreadable menu surface (AXError -25204) must NOT satisfy wait-for-gone
    menu_scope = W.Scope(pid=42, window_id=None, surface="menu", app="Editor", proc_start=100)
    with pytest.raises(CuopError) as exc_menu_err:
        W.selector_wait(C.Ctx(), menu_scope, "menuitem:Export", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_menu_err.value.code == "TIMEOUT"

    # 4) Genuinely closed menu (ELEMENT_NOT_FOUND with kind="surface_absent") satisfies wait-for-gone immediately
    attr_mode[0] = "closed_menu"
    gone_res = W.selector_wait(C.Ctx(), menu_scope, "menuitem:Export", gone=True, timeout_ms=100, then_snapshot=False)
    assert gone_res["gone"] is True and gone_res["target_absent"] is True


def test_review2_e2e_isolation_missing_cg_pid_reuse_notif_collision_and_multi_instance_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expanded E2E isolation test covering missing CG ownership, PID reuse, notif collisions, and pinned surfaces."""
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_sys = pytest.importorskip("cuop.collectors.ax_system")
    monkeypatch.setenv("CUOP_ALLOW_APPS", "com.apple.mail,com.apple.Notes")

    def make_ra(name: str, bundle: str, path: str) -> Any:
        return SimpleNamespace(
            isTerminated=_const(False),
            activationPolicy=_const(0),
            localizedName=_const(name),
            bundleIdentifier=_const(bundle),
            bundleURL=_const(SimpleNamespace(path=_const(path))),
            executableURL=_const(SimpleNamespace(lastPathComponent=_const(name))),
            isHidden=_const(False),
        )

    ra_by_pid: dict[int, Any] = {
        10: make_ra("Notes", "com.apple.Notes", "/System/Applications/Notes.app"),
        11: make_ra("Notes", "com.apple.Notes", "/System/Applications/Notes.app"),
        12: make_ra("Mail", "com.apple.mail", "/System/Applications/Mail.app"),
        20: make_ra("Mail", "com.evil.FakeMail", "/Applications/FakeMail.app"),
    }
    pstart_by_pid: dict[int, int] = {10: 100, 11: 110, 12: 120, 20: 200}
    active_pids: list[int] = [10, 11, 12, 20]

    # Windows: 1001 belongs to PID 10 (absent from CG map -> must fail closed!); 2001 belongs to denied PID 20
    win10_nocg = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Notes Unverified",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=1001,
        owner_pid=10,
    )
    menu10 = _FakeAXEl(attrs={"AXRole": "AXMenu", "AXTitle": "Menu 10"}, owner_pid=10)
    menu11 = _FakeAXEl(attrs={"AXRole": "AXMenu", "AXTitle": "Menu 11"}, owner_pid=11)
    app_els: dict[int, _FakeAXEl] = {
        10: _FakeAXEl(
            attrs={
                "AXRole": "AXApplication",
                "AXChildren": [menu10],
                "AXFocusedWindow": win10_nocg,
                "AXWindows": [win10_nocg],
            },
            owner_pid=10,
        ),
        11: _FakeAXEl(attrs={"AXRole": "AXApplication", "AXChildren": [menu11], "AXWindows": []}, owner_pid=11),
        12: _FakeAXEl(attrs={"AXRole": "AXApplication", "AXWindows": []}, owner_pid=12),
        20: _FakeAXEl(attrs={"AXRole": "AXApplication", "AXWindows": []}, owner_pid=20),
    }
    cg_all_rows: list[dict[str, int]] = [{"kCGWindowNumber": 2001, "kCGWindowOwnerPID": 20, "kCGWindowLayer": 0}]

    def fake_copy_attr(el: Any, name: str, _out: Any) -> tuple[int, Any]:
        if isinstance(el, _FakeAXEl):
            if name in el.attrs:
                return 0, el.attrs[name]
            return -25212, None
        return -25204, None

    def fake_copy_multi(el: Any, attr_names: tuple[str, ...], _flags: int, _out: Any) -> tuple[int, list[Any]]:
        assert isinstance(el, _FakeAXEl)
        return 0, [el.attrs.get(name) for name in attr_names]

    def fake_get_pid(el: Any, _out: Any) -> tuple[int, int]:
        assert isinstance(el, _FakeAXEl)
        assert el.owner_pid is not None
        return 0, el.owner_pid

    def fake_cg_list(opts: int, _null_id: Any) -> list[dict[str, int]]:
        if opts & ax_mod.kCGWindowListOptionOnScreenOnly:
            return []
        return list(cg_all_rows)

    monkeypatch.setattr(ax_mod, "all_pids", lambda: list(active_pids))
    monkeypatch.setattr(
        ax_mod,
        "NSRunningApplication",
        SimpleNamespace(runningApplicationWithProcessIdentifier_=lambda pid: ra_by_pid.get(pid)),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    )
    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", lambda pid: app_els[pid])  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "AXUIElementCopyAttributeValue", fake_copy_attr)
    monkeypatch.setattr(ax_mod, "AXUIElementCopyMultipleAttributeValues", fake_copy_multi)
    monkeypatch.setattr(ax_mod, "AXUIElementGetPid", fake_get_pid)
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "window_number", lambda el: el.wid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", fake_cg_list)
    monkeypatch.setattr(ax_mod, "process_start", lambda pid: pstart_by_pid.get(pid))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))
    monkeypatch.setattr(C, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Missing CG ownership entry (wid 1001 absent from cg_all_rows) fails closed everywhere
    with pytest.raises(CuopError) as exc_nocg:
        ax_mod.window_by_id(1001, pid=10)
    assert exc_nocg.value.code == "WINDOW_NOT_FOUND"
    assert ax_mod.verified_focused_window(10) is None
    assert ax_mod.pick_window(10, "Notes") is None

    # 2) Multi-instance surface re-resolution: Scope pinned to PID 11 ("Notes") reads menu11 (NOT PID 10's menu10!)
    scope11 = W.Scope(pid=11, window_id=None, surface="menu", app="Notes", bundle_id="com.apple.Notes", proc_start=110)
    assert scope11.element() is menu11
    pstart_by_pid[11] = 111  # PID 11 restarted -> fails closed
    with pytest.raises(CuopError) as exc_r11:
        scope11.element()
    assert exc_r11.value.code == "WINDOW_NOT_FOUND"

    # 3) Notification display-name collision: denied PID 20 named "Mail" blocks ambiguous "Mail" notifications
    notif_seq: list[list[tuple[Any, dict[str, str]]]] = [
        [],
        [(None, {"app_name": "Mail", "title": "Spoof", "body": "denied"})],
    ]

    def fake_notifs() -> list[tuple[Any, dict[str, str]]]:
        return notif_seq.pop(0) if len(notif_seq) > 1 else notif_seq[0]

    monkeypatch.setattr(ax_sys, "notifications", fake_notifs)
    with pytest.raises(CuopError) as exc_n:
        W.wait(C.Ctx(), notification=True, app="com.apple.mail", timeout=30)
    assert exc_n.value.code == "TIMEOUT"

    # 4) PID reuse during event polling: allowed PID 12 (Mail) gets reassigned to denied com.evil.Spy opening w-3001
    base = W.Baseline.take("window-opened", "com.apple.mail")
    assert base.pid == 12 and base.proc_start == 120
    ra_by_pid[12] = make_ra("Spy", "com.evil.Spy", "/Applications/Spy.app")
    pstart_by_pid[12] = 999
    cg_all_rows.append({"kCGWindowNumber": 3001, "kCGWindowOwnerPID": 12, "kCGWindowLayer": 0})
    with pytest.raises(CuopError) as exc_ev:
        W.wait_event(base, None, None, timeout=30)
    assert exc_ev.value.code == "TIMEOUT"


# ===========================================================================
# 8. Codex Code Review #3 Regression Tests (#1-#11 + P3)
# ===========================================================================


def test_review3_01_prevalidation_before_focus_probes_in_look_all_observe_after_and_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    focus_probes: list[int] = []
    denied = [True]
    pstart = [100]

    def check_allowed(pid: int) -> None:
        if denied[0]:
            raise CuopError("POLICY_DENIED", f"pid {pid} denied")

    def get_pstart(_pid: int) -> int:
        return pstart[0]

    def spy_verified_fw(pid: int) -> Any:
        focus_probes.append(pid)
        return "front-win"

    def spy_app_el(pid: int) -> Any:
        focus_probes.append(pid)
        return f"app-{pid}"

    def spy_steady(el: Any, _name: str) -> Any:
        focus_probes.append(-1)
        return el

    fake_ax = SimpleNamespace(
        allowed=check_allowed,
        process_start=get_pstart,
        verified_focused_window=spy_verified_fw,
        app_element=spy_app_el,
        steady=spy_steady,
        window_number=_const(420),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    # 1) _look_all: denied PID 42 -> ZERO focus probes, records POLICY_DENIED
    looks_denied: list[C.Look] = [({"window_id": "w-420", "app": "App"}, 42, "prev-front", 100)]
    out_denied = cli._look_all(C.Ctx(fmt="text"), looks_denied)
    assert focus_probes == []
    assert out_denied == [{"error": "POLICY_DENIED", "target": "window_id=w-420 app=App"}]

    # 2) _look_all: restarted PID 42 (different proc_start) -> ZERO focus probes, records WINDOW_NOT_FOUND
    denied[0] = False
    pstart[0] = 200
    out_restarted = cli._look_all(C.Ctx(fmt="text"), looks_denied)
    assert focus_probes == []
    assert out_restarted == [{"error": "WINDOW_NOT_FOUND", "target": "window_id=w-420 app=App"}]

    # 3) _observe_after (including _opens_dialog=True): already denied/restarted -> ZERO focus probes
    ctx = C.Ctx(fmt="text")
    sid, _ = ctx.ns.allocate([])
    ctx.ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=0.0,
            app="App",
            pid=42,
            bundle_id="test.app",
            window_id=420,
            refs={
                "e1": RefEntry(
                    token="t1",
                    pid=42,
                    proc_start=100,
                    role=Role.MENUITEM.value,
                    raw_role="AXMenuItem",
                    name="Save As...",
                    window_id=420,
                )
            },
        )
    )
    pre_scope = W.Scope(pid=42, window_id=420, surface="window", app="App", bundle_id="test.app", proc_start=100)
    obs_data: dict[str, Any] = {}
    cli._observe_after(ctx, "click", {"ref": f"@{sid}:e1"}, obs_data, pre_scope, front="prev-front")
    assert focus_probes == []
    assert obs_data["observation"] == {"error": "WINDOW_NOT_FOUND"}

    # 4) _observe_after dialog polling: PID restarts between poll 1 and poll 2 -> stops before 2nd focus probe
    monkeypatch.setattr(cli.time, "sleep", _noop)
    pstart_calls = [0]

    def restart_mid_dialog(_pid: int) -> int:
        pstart_calls[0] += 1
        # call 1: initial _validate_process; call 2: loop iter 1 _validate_process; call 3+: restarted!
        return 100 if pstart_calls[0] <= 2 else 999

    monkeypatch.setattr(fake_ax, "process_start", restart_mid_dialog)
    monkeypatch.setattr(fake_ax, "verified_focused_window", lambda pid: (focus_probes.append(pid), "prev-front")[1])  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    obs_mid: dict[str, Any] = {}
    cli._observe_after(ctx, "click", {"ref": f"@{sid}:e1"}, obs_mid, pre_scope, front="prev-front")
    assert focus_probes == [42]
    assert obs_mid["observation"] == {"error": "WINDOW_NOT_FOUND"}

    # 5) Pre-action cli.dispatch validates process BEFORE _front_window probe
    focus_probes.clear()
    denied[0] = True
    monkeypatch.setattr(W, "scope_of", _const(pre_scope))

    def dummy_click(_ctx: C.Ctx, ref: str, timeout_ms: int = 5000) -> dict[str, Any]:
        del ref, timeout_ms
        return {"ok": True}

    monkeypatch.setitem(cli.REGISTRY, "click", (dummy_click, cli.REGISTRY["click"][1]))
    cli.dispatch("click", C.Ctx(fmt="text"), {"ref": f"@{sid}:e1"}, {})
    assert focus_probes == []


def test_review3_02_open_surfaces_rejects_foreign_and_unverified_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_actions = pytest.importorskip("cuop.collectors.ax_actions")

    attr_reads: list[tuple[Any, str]] = []

    w_wrong_pid = _FakeAXEl(attrs={"AXSubrole": "AXDialog"}, wid=101, owner_pid=99)
    w_cg_mismatch = _FakeAXEl(attrs={"AXSubrole": "AXDialog"}, wid=102, owner_pid=42)
    w_cg_missing = _FakeAXEl(attrs={"AXSubrole": "AXSystemDialog"}, wid=103, owner_pid=42)
    sheet_el = _FakeAXEl(attrs={"AXRole": "AXSheet"}, owner_pid=99)
    pop_el = _FakeAXEl(attrs={"AXRole": "AXPopover"}, owner_pid=99)
    w_foreign_arg = _FakeAXEl(attrs={"AXChildren": [sheet_el, pop_el]}, wid=104, owner_pid=99)
    w_missing_arg = _FakeAXEl(attrs={"AXChildren": [sheet_el, pop_el]}, wid=105, owner_pid=42)

    app_el = _FakeAXEl(
        attrs={
            "AXChildren": [],
            "AXMenuBar": None,
            "AXWindows": [w_wrong_pid, w_cg_mismatch, w_cg_missing],
        },
        owner_pid=42,
    )
    cg_map: dict[int, int] = {101: 99, 102: 99, 104: 99, 201: 42, 202: 42}

    def spy_attr(el: Any, name: str) -> Any:
        attr_reads.append((el, name))
        return el.attrs.get(name) if isinstance(el, _FakeAXEl) else None

    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid", lambda el: el.owner_pid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "window_number", lambda el: el.wid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_cg_owners", lambda: dict(cg_map))
    monkeypatch.setattr(ax_actions, "AXUIElementCreateApplication", _const(app_el))
    monkeypatch.setattr(ax_actions, "attr", spy_attr)

    # Foreign/unverified windows in AXWindows AND foreign window arg are ignored with zero subrole/children probes
    assert ax_actions.open_surfaces(42, w_foreign_arg) == []
    assert ax_actions.open_surfaces(42, w_missing_arg) == []
    probed_els = {el for el, name in attr_reads if name in ("AXSubrole", "AXChildren")}
    for forbidden in (w_wrong_pid, w_cg_mismatch, w_cg_missing, w_foreign_arg, w_missing_arg):
        assert forbidden not in probed_els

    # Positive check: owned CG-verified dialog + owned window with sheet return ["sheet", "alert"]
    own_sheet = _FakeAXEl(attrs={"AXRole": "AXSheet"}, owner_pid=42)
    own_win = _FakeAXEl(attrs={"AXChildren": [own_sheet]}, wid=202, owner_pid=42)
    own_dlg = _FakeAXEl(attrs={"AXSubrole": "AXDialog"}, wid=201, owner_pid=42)
    app_el.attrs["AXWindows"] = [w_wrong_pid, own_dlg]
    assert ax_actions.open_surfaces(42, own_win) == ["sheet", "alert"]


def test_review3_03_malformed_axchildren_collection_validation_in_ax_and_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    foundation = pytest.importorskip("Foundation")
    _install_fake_walk(monkeypatch, ax_mod)

    # Direct is_valid_children_seq check
    valid_direct: list[Any] = [[], (), foundation.NSArray.array()]
    for valid_val in valid_direct:
        assert ax_mod.is_valid_children_seq(valid_val) is True
    bad_direct: list[Any] = [{}, {"a": 1}, set(), "abc", b"abc", 42]
    for bad_val in bad_direct:
        assert ax_mod.is_valid_children_seq(bad_val) is False

    # 1) ax._walk: empty dict {}, non-empty dict, set(), str -> incomplete, truncated, blocks ghost-link pruning
    bad_collections: list[Any] = [{}, {"a": 1}, set(), "abc"]
    for bad_kids in bad_collections:
        root = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Win", "AXChildren": bad_kids})
        tree, walk = ax_mod.read_tree(root)
        assert walk.complete is False and tree.truncated is True
        assert C._is_exhaustive(tree, walk.complete, True) is False

        # Ghost link with malformed AXChildren must NOT be pruned
        ghost = _FakeAXEl(attrs={"AXRole": "AXLink", "AXChildren": bad_kids}, actions=[], actions_err=0)
        parent = _FakeAXEl(
            attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [ghost]},
            actions=["AXPress"],
        )
        p_tree, p_walk = ax_mod.read_tree(parent)
        assert len(p_tree.children) == 1 and p_walk.complete is False and p_tree.children[0].truncated is True

    # 2) Valid list / tuple (including empty) keep walk.complete=True and truncated=False
    good_btn = _FakeAXEl(attrs={"AXRole": "AXButton", "AXTitle": "OK"}, actions=["AXPress"])
    valid_collections: list[Any] = [[], (), [good_btn], (good_btn,)]
    for ok_kids in valid_collections:
        ok_root = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "Win", "AXChildren": ok_kids})
        ok_tree, ok_walk = ax_mod.read_tree(ok_root)
        assert ok_walk.complete is True and ok_tree.truncated is False
        assert C._is_exhaustive(ok_tree, ok_walk.complete, True) is True

    # 3) commands._children_checked (_open_menu / _find_surface): AXChildren={} raises INTERNAL, not surface_absent
    fake_ax = SimpleNamespace(
        attr_checked=lambda _el, name: ({}, 0) if name == "AXChildren" else (None, -25212),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        is_valid_children_seq=ax_mod.is_valid_children_seq,
    )
    with pytest.raises(CuopError) as exc_menu:
        C._open_menu(fake_ax, "app-el")
    assert exc_menu.value.code == "INTERNAL" and "malformed" in exc_menu.value.message

    with pytest.raises(CuopError) as exc_surf:
        C._find_surface(fake_ax, "win-el", ("AXSheet",), alert=False)
    assert exc_surf.value.code == "INTERNAL" and "malformed" in exc_surf.value.message


def test_review3_04_notification_collision_persistence_across_baseline_and_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_sys = pytest.importorskip("cuop.collectors.ax_system")

    allowed_mail = ax_mod.App(
        pid=10,
        name="Mail",
        bundle_id="com.apple.mail",
        policy=0,
        path="/System/Applications/Mail.app",
        executable="Mail",
    )
    denied_mail = ax_mod.App(
        pid=20,
        name="Mail",
        bundle_id="com.evil.FakeMail",
        policy=0,
        path="/Applications/FakeMail.app",
        executable="FakeMail",
    )

    poll_idx = [-1]
    steps: list[tuple[list[Any], list[tuple[Any, dict[str, str]]]]] = []

    def current_apps() -> list[Any]:
        i = max(0, min(poll_idx[0], len(steps) - 1))
        return steps[i][0]

    def current_notifs() -> list[tuple[Any, dict[str, str]]]:
        poll_idx[0] += 1
        i = min(poll_idx[0], len(steps) - 1)
        return steps[i][1]

    monkeypatch.setattr(ax_sys, "notifications", current_notifs)
    monkeypatch.setattr(W, "POLL", 0.005)
    monkeypatch.setattr(
        W,
        "ax",
        _const(
            SimpleNamespace(
                allow_list=_const({"com.apple.mail"}),
                running_apps=current_apps,
                _permitted=lambda pid: pid == 10,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
            )
        ),
    )

    secret_notif = (None, {"app_name": "Mail", "title": "Notice", "body": "secret"})

    # Case A: Existing colliding notification at baseline stays excluded after denied Mail exits
    poll_idx[0] = -1
    steps[:] = [
        ([allowed_mail, denied_mail], [secret_notif]),  # baseline
        ([allowed_mail], [secret_notif]),  # denied Mail exits; same notification still present
    ]
    with pytest.raises(CuopError) as exc_a:
        W.wait(C.Ctx(), notification=True, app="com.apple.mail", text="secret", timeout=35)
    assert exc_a.value.code == "TIMEOUT"

    # Case B: Notification arriving during wait while colliding is added to seen and stays excluded after exit
    poll_idx[0] = -1
    steps[:] = [
        ([allowed_mail, denied_mail], []),  # baseline: empty
        ([allowed_mail, denied_mail], [secret_notif]),  # arrives while colliding -> seen
        ([allowed_mail], [secret_notif]),  # denied Mail exits -> must NOT fire as new
    ]
    with pytest.raises(CuopError) as exc_b:
        W.wait(C.Ctx(), notification=True, app="com.apple.mail", text="secret", timeout=40)
    assert exc_b.value.code == "TIMEOUT"

    # Case C: Within a colliding interval, even a mutated/new "Mail" notification after denied Mail exits stays blocked;
    # a fresh wait() started cleanly AFTER denied Mail exited succeeds for a new "Mail" notification.
    fresh_notif = (None, {"app_name": "Mail", "title": "Fresh", "body": "secret-new"})
    poll_idx[0] = -1
    steps[:] = [
        ([allowed_mail, denied_mail], []),
        ([allowed_mail, denied_mail], [secret_notif]),  # tainted_names records "mail"
        ([allowed_mail], [secret_notif, fresh_notif]),  # denied exits, still tainted for this wait interval
    ]
    with pytest.raises(CuopError) as exc_c:
        W.wait(C.Ctx(), notification=True, app="com.apple.mail", text="secret", timeout=40)
    assert exc_c.value.code == "TIMEOUT"

    # Clean new wait() started AFTER denied Mail is no longer running succeeds
    poll_idx[0] = -1
    steps[:] = [
        ([allowed_mail], [secret_notif]),
        ([allowed_mail], [secret_notif, fresh_notif]),
    ]
    got = W.wait(C.Ctx(), notification=True, app="com.apple.mail", text="secret", timeout=100)
    assert got["found"] is True and got["notification"]["app_name"] == "Mail"


def test_review3_05_dispatch_snapshot_wait_for_pins_process_window_and_preserves_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app42 = SimpleNamespace(name="Notes", pid=42, bundle_id="com.apple.Notes", policy=0)
    app99 = SimpleNamespace(name="Notes", pid=99, bundle_id="com.apple.Notes", policy=0)
    win420 = SimpleNamespace(
        el="win-420",
        id=420,
        pid=42,
        title="Notes 420",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    win421 = SimpleNamespace(
        el="win-421",
        id=421,
        pid=42,
        title="Notes 421",
        subrole="AXStandardWindow",
        minimized=False,
        focused=False,
        on_screen=True,
    )
    win990 = SimpleNamespace(
        el="win-990",
        id=990,
        pid=99,
        title="Wrong Doc 990",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )

    ready_btn = UIElementNode(
        id="#3",
        role=Role.BUTTON,
        raw_role="AXButton",
        name="Ready",
        bounds=Bounds(x=10, y=20, w=80, h=30),
        ref=True,
        actions=("Click",),
    )
    passive_text = UIElementNode(id="#2", role=Role.TEXT, raw_role="AXStaticText", name="Passive")
    wrapper_grp = UIElementNode(id="#1", role=Role.GROUP, raw_role="AXGroup", children=[passive_text, ready_btn])
    tree420 = UIElementNode(id="#0", role=Role.WINDOW, raw_role="AXWindow", name="Notes 420", children=[wrapper_grp])
    tree990 = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Wrong Doc 990",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Wrong", ref=True)],
    )

    drifted = [False]
    read_calls: list[tuple[Any, int]] = []

    def fake_find_app(_q: str) -> Any:
        return app99 if drifted[0] else app42

    def fake_pick_window(pid: int, _name: str) -> Any:
        if pid == 42 and drifted[0]:
            raise CuopError("AMBIGUOUS_TARGET", "two windows w-420 and w-421")
        return win990 if pid == 99 else win420

    def fake_window_by_id(wid: int, pid: int | None = None) -> Any:
        if wid == 420 and (pid is None or pid == 42):
            return win420
        if wid == 421 and (pid is None or pid == 42):
            return win421
        if wid == 990 and (pid is None or pid == 99):
            return win990
        raise CuopError("WINDOW_NOT_FOUND", f"w-{wid} pid={pid}")

    def fake_read_tree(el: Any, *, max_depth: int = 10, timeout_ms: int = 3000) -> tuple[UIElementNode, Any]:
        del timeout_ms
        read_calls.append((el, max_depth))
        if el == "win-420":
            # After wait matches on win-420, simulate find_app drifting to PID 99 + second window w-421 opening
            drifted[0] = True
            return tree420, SimpleNamespace(complete=True, tokens=["t0", "t1", "t2", "t3"], count=4)
        return tree990, SimpleNamespace(complete=True, tokens=["x0", "x1"], count=2)

    fake_ax = SimpleNamespace(
        find_app=fake_find_app,
        app_by_pid=lambda pid: app42 if pid == 42 else app99,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        pick_window=fake_pick_window,
        window_by_id=fake_window_by_id,
        read_tree=fake_read_tree,
        allowed=_noop,
        renderer=_const(None),
        process_start=lambda pid: 100 if pid == 42 else 200,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_noop,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))

    env, rc = cli.dispatch(
        "snapshot",
        C.Ctx(fmt="json"),
        {"app": "Notes", "compact": True, "interactive_only": True, "max_depth": 4, "include_bounds": True},
        {"wait_for": "button:Ready", "wait_timeout": 100},
    )
    assert rc == 0 and env["ok"] is True
    data = env["data"]
    assert data["matched_selector"] == "button:Ready"
    # Final snapshot stayed pinned to PID 42 / w-420 (did NOT drift to PID 99 / w-990 or fail ambiguous on w-421)
    assert data["window"] == {"id": "w-420", "title": "Notes 420"}
    assert read_calls == [("win-420", 64), ("win-420", 4)]
    # Caller options preserved: interactive_only stripped Passive, compact hoisted wrapper, include_bounds kept bounds
    tree_json = data["tree"]
    assert len(tree_json["children"]) == 1
    btn_json = tree_json["children"][0]
    assert btn_json["name"] == "Ready" and btn_json["bounds"] == {"x": 10, "y": 20, "width": 80, "height": 30}


def test_review3_06_system_owned_surface_scopes_dock_and_menu_bar_extras(monkeypatch: pytest.MonkeyPatch) -> None:
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    dock = SimpleNamespace(name="Dock", pid=99, bundle_id="com.apple.dock", policy=1)
    cc = SimpleNamespace(name="Control Center", pid=88, bundle_id="com.apple.controlcenter", policy=1)
    amp = SimpleNamespace(name="Amphetamine", pid=77, bundle_id="com.if.Amphetamine", policy=1)

    by_query = {"com.apple.dock": dock, "com.apple.controlcenter": cc, "Amphetamine": amp, "Editor": editor}
    by_pid = {42: editor, 99: dock, 88: cc, 77: amp}
    pstarts = {42: 420, 99: 990, 88: 880, 77: 770}

    dock_list = "dock-list-el"
    dock_tree = UIElementNode(
        id="#0",
        role=Role.LIST,
        raw_role="AXList",
        children=[UIElementNode(id="#1", role=Role.DOCKITEM, raw_role="AXDockItem", name="Finder", ref=True)],
    )
    read_els: list[Any] = []

    def fake_read(el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        read_els.append(el)
        return dock_tree, SimpleNamespace(complete=True)

    fake_ax = SimpleNamespace(
        find_app=lambda q: by_query[q],  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        app_by_pid=lambda pid: by_pid.get(pid),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        frontmost_pid=_const(42),
        process_start=lambda pid: pstarts[pid],  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        allowed=_noop,
        AXUIElementCreateApplication=lambda pid: f"app-{pid}",  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        attr=lambda el, name: [dock_list] if el == "app-99" and name == "AXChildren" else None,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        read_tree=fake_read,
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    # 1) Dock surface always resolves com.apple.dock (even if another app is frontmost or passed as app arg)
    s_dock_front = W.scope_of(C.Ctx(), "snapshot", {"surface": "dock"})
    s_dock_app = W.scope_of(C.Ctx(), "snapshot", {"app": "Editor", "surface": "dock"})
    for s in (s_dock_front, s_dock_app):
        assert (s.pid, s.bundle_id, s.surface, s.proc_start) == (99, "com.apple.dock", "dock", 990)

    res = W.selector_wait(C.Ctx(), s_dock_app, ":Finder", gone=False, timeout_ms=100, then_snapshot=False)
    assert res["matched_selector"] == ":Finder" and read_els == [dock_list]

    # 2) menu-bar-extras without app resolves Control Center; with app resolves that app
    s_cc = W.scope_of(C.Ctx(), "snapshot", {"surface": "menu-bar-extras"})
    assert (s_cc.pid, s_cc.bundle_id, s_cc.surface, s_cc.proc_start) == (
        88,
        "com.apple.controlcenter",
        "menu-bar-extras",
        880,
    )
    s_amp = W.scope_of(C.Ctx(), "snapshot", {"surface": "menu-bar-extras", "app": "Amphetamine"})
    assert (s_amp.pid, s_amp.bundle_id, s_amp.surface, s_amp.proc_start) == (
        77,
        "com.if.Amphetamine",
        "menu-bar-extras",
        770,
    )


def test_review3_07_three_duplicate_windows_minimized_contradiction_stays_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))

    w_ax_false = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=901,
        owner_pid=42,
    )
    w_foc_true = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": True,
        },
        wid=901,
        owner_pid=42,
    )
    w_main_false = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=901,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w_ax_false],
        focused=w_foc_true,
        main=w_main_false,
        cg_all=[{"kCGWindowNumber": 901, "kCGWindowOwnerPID": 42}],
        cg_onscreen=[],
    )
    wins = ax_mod.app_windows(42)
    assert len(wins) == 1
    w = wins[0]
    assert w.minimized is True
    assert w.extra["minimized_conflict"] is True
    assert w.extra["minimized_known"] is False
    assert w.extra["attrs_ok"] is False
    assert w.focused is True and w.main is True
    assert ax_mod.pick_window(42, "Edge") is None


def test_review3_08_checked_attribute_reads_in_open_menu_and_find_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    app_obj = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    win_obj = SimpleNamespace(el="win-el", id=420, pid=42, title="Doc", subrole="AXStandardWindow")

    # 1) _open_menu checked attribute reads: AXRole / AXSize returning -25204 raise INTERNAL -> selector_wait times out
    menu_mode = ["direct_role_err"]

    def menu_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        mode = menu_mode[0]
        if mode == "direct_role_err":
            if el == "app-42" and name == "AXChildren":
                return ["cand-1"], 0
            if el == "cand-1" and name == "AXRole":
                return None, -25204
        elif mode == "bar_role_err":
            if el == "app-42" and name == "AXChildren":
                return [], 0
            if el == "app-42" and name == "AXMenuBar":
                return "bar-1", 0
            if el == "bar-1" and name == "AXChildren":
                return ["item-1"], 0
            if el == "item-1" and name == "AXChildren":
                return ["sub-1"], 0
            if el == "sub-1" and name == "AXRole":
                return None, -25204
        elif mode == "bar_size_err":
            if el == "app-42" and name == "AXChildren":
                return [], 0
            if el == "app-42" and name == "AXMenuBar":
                return "bar-1", 0
            if el == "bar-1" and name == "AXChildren":
                return ["item-1"], 0
            if el == "item-1" and name == "AXChildren":
                return ["sub-1"], 0
            if el == "sub-1" and name == "AXRole":
                return "AXMenu", 0
            if el == "sub-1" and name == "AXSize":
                return None, -25204
        elif mode == "clean_absent":
            if name == "AXChildren":
                return [], 0
            if name == "AXMenuBar":
                return None, -25212
        return None, -25212

    fake_menu_ax = SimpleNamespace(
        app_by_pid=_const(app_obj),
        AXUIElementCreateApplication=_const("app-42"),
        attr_checked=menu_attr_checked,
        allowed=_noop,
        process_start=_const(100),
    )
    monkeypatch.setattr(C, "ax", _const(fake_menu_ax))
    monkeypatch.setattr(W, "ax", _const(fake_menu_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    menu_scope = W.Scope(pid=42, window_id=None, surface="menu", app="Editor", proc_start=100)
    for err_mode in ("direct_role_err", "bar_role_err", "bar_size_err"):
        menu_mode[0] = err_mode
        with pytest.raises(CuopError) as exc_m:
            W.selector_wait(C.Ctx(), menu_scope, "menuitem:Save", gone=True, timeout_ms=25, then_snapshot=False)
        assert exc_m.value.code == "TIMEOUT", f"{err_mode} must time out, not falsely report gone"

    menu_mode[0] = "clean_absent"
    gone_menu = W.selector_wait(C.Ctx(), menu_scope, "menuitem:Save", gone=True, timeout_ms=100, then_snapshot=False)
    assert gone_menu["gone"] is True and gone_menu["target_absent"] is True

    # 2) _find_surface checked reads: AXChildren / AXRole / AXSubrole returning -25204 raise INTERNAL -> TIMEOUT
    surf_mode = ["children_err"]

    def surf_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        mode = surf_mode[0]
        if mode == "children_err" and el == "win-el" and name == "AXChildren":
            return None, -25204
        if mode == "role_err":
            if el == "win-el" and name == "AXChildren":
                return ["child-1"], 0
            if el == "child-1" and name == "AXRole":
                return None, -25204
        if mode == "subrole_err":
            if el == "win-el" and name == "AXChildren":
                return ["child-1"], 0
            if el == "child-1" and name == "AXRole":
                return "AXWindow", 0
            if el == "child-1" and name == "AXSubrole":
                return None, -25204
        if mode == "clean_absent":
            if name == "AXChildren":
                return [], 0
            return None, -25205
        return None, -25212

    fake_surf_ax = SimpleNamespace(
        app_by_pid=_const(app_obj),
        AXUIElementCreateApplication=_const("app-42"),
        window_by_id=_const(win_obj),
        attr_checked=surf_attr_checked,
        allowed=_noop,
        process_start=_const(100),
    )
    monkeypatch.setattr(C, "ax", _const(fake_surf_ax))
    monkeypatch.setattr(W, "ax", _const(fake_surf_ax))

    sheet_scope = W.Scope(pid=42, window_id=420, surface="sheet", app="Editor", proc_start=100)
    alert_scope = W.Scope(pid=42, window_id=420, surface="alert", app="Editor", proc_start=100)

    for mode, scope in (("children_err", sheet_scope), ("role_err", sheet_scope), ("subrole_err", alert_scope)):
        surf_mode[0] = mode
        with pytest.raises(CuopError) as exc_s:
            W.selector_wait(C.Ctx(), scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
        assert exc_s.value.code == "TIMEOUT", f"{mode} must time out, not falsely report gone"

    surf_mode[0] = "clean_absent"
    gone_sheet = W.selector_wait(C.Ctx(), sheet_scope, "button:OK", gone=True, timeout_ms=100, then_snapshot=False)
    assert gone_sheet["gone"] is True and gone_sheet["target_absent"] is True


def test_review3_09_get_text_live_read_failure_fallback_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = C.Ctx(fmt="json")
    sid, _ = ctx.ns.allocate([])
    ctx.ns.save(
        Snapshot(
            snapshot_id=sid,
            created_at=0.0,
            app="App",
            pid=42,
            bundle_id="test.app",
            window_id=420,
            refs={
                "e1": RefEntry(
                    token="t1",
                    pid=42,
                    role=Role.TEXT.value,
                    raw_role="AXTextField",
                    name="Hardware",
                    inferred_name=True,
                    table_label=False,
                    window_id=420,
                ),
                "e2": RefEntry(
                    token="t2",
                    pid=42,
                    role=Role.SLIDER.value,
                    raw_role="AXSlider",
                    name="Red",
                    inferred_name=True,
                    table_label=True,
                    window_id=420,
                ),
                "e3": RefEntry(
                    token="t3",
                    pid=42,
                    role=Role.BUTTON.value,
                    raw_role="AXButton",
                    name="Save",
                    inferred_name=False,
                    table_label=False,
                    window_id=420,
                ),
            },
        )
    )

    def fail_read(_el: Any, **_: Any) -> Any:
        raise CuopError("INTERNAL", "live read failed")

    fake_ax = SimpleNamespace(
        allowed=_noop,
        process_start=_const(None),
        resolve=_const("live-el"),
        read_tree=fail_read,  # causes C._live_node() to return None
        HAS_TOKENS=True,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    # Collector-promoted dynamic value -> None (never returns stale "Hardware")
    assert C.get(ctx, f"@{sid}:e1", property="text")["value"] is None
    # Static UI table label -> falls back to "Red"
    assert C.get(ctx, f"@{sid}:e2", property="text")["value"] == "Red"
    # Genuine native name -> falls back to "Save"
    assert C.get(ctx, f"@{sid}:e3", property="text")["value"] == "Save"


@pytest.mark.parametrize("incomplete_kind", ["children_count", "truncated"])
def test_review3_10_exact_find_requires_exhaustive_tree(monkeypatch: pytest.MonkeyPatch, incomplete_kind: str) -> None:
    btn = UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="OK", ref=True, actions=("Click",))
    incomplete_sib = UIElementNode(
        id="#2",
        role=Role.GROUP,
        raw_role="AXGroup",
        children_count=20 if incomplete_kind == "children_count" else None,
        truncated=incomplete_kind == "truncated",
    )
    incomplete_tree = UIElementNode(
        id="#0", role=Role.WINDOW, raw_role="AXWindow", name="App", children=[btn, incomplete_sib]
    )
    complete_tree = UIElementNode(id="#0", role=Role.WINDOW, raw_role="AXWindow", name="App", children=[btn])

    cur_tree = [incomplete_tree]
    app_obj = SimpleNamespace(name="App", pid=42, bundle_id="test.app", policy=0)
    win_obj = SimpleNamespace(el="win", id=420, pid=42, title="App", subrole="AXStandardWindow", on_screen=True)

    def read_cur(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        node_count = len(list(cur_tree[0].walk()))
        return cur_tree[0], SimpleNamespace(complete=True, tokens=["t0", "t1", "t2"][:node_count], count=node_count)

    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        pick_window=_const(win_obj),
        read_tree=read_cur,
        allowed=_noop,
        process_start=_const(None),
        AXUIElementCreateApplication=_noop,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    # count=True, last=True, nth=0 all reject structurally incomplete trees even when walk.complete=True
    exact_queries: tuple[dict[str, Any], ...] = ({"count": True}, {"last": True}, {"nth": 0})
    for kw in exact_queries:
        with pytest.raises(CuopError) as exc:
            C.find(C.Ctx(fmt="json"), app="App", name="OK", **kw)
        assert exc.value.code == "TIMEOUT" and exc.value.details["kind"] == "locator_incomplete"

    # first=True does not require exhaustive counts
    assert C.find(C.Ctx(fmt="json"), app="App", name="OK", first=True)["match"]["name"] == "OK"

    # Exhaustive tree succeeds for count / last / nth
    cur_tree[0] = complete_tree
    assert C.find(C.Ctx(fmt="json"), app="App", name="OK", count=True)["count"] == 1
    assert C.find(C.Ctx(fmt="json"), app="App", name="OK", last=True)["match"]["name"] == "OK"
    assert C.find(C.Ctx(fmt="json"), app="App", name="OK", nth=0)["match"]["name"] == "OK"


def test_review3_11_window_closed_after_pid_reuse_respects_window_id_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ax = SimpleNamespace(
        _permitted=_const(False),  # PID 42 now belongs to denied process
        process_start=_const(200),
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    base = W.Baseline(
        event="window-closed",
        app="Calc",
        pid=42,
        windows={1, 2},
        pids={42},
        focus=(42, 1),
        surfaces=set(),
        proc_start=100,
    )

    # Requested window_id="w-2" returns w-2 (NOT w-1!)
    got_w2 = W.wait_event(base, window_id="w-2", window=None, timeout=50)
    assert got_w2["found"] is True and got_w2["window"]["id"] == "w-2"

    # Requested window_id="w-99" (not in baseline) times out (NOT w-1!)
    with pytest.raises(CuopError) as exc_99:
        W.wait_event(base, window_id="w-99", window=None, timeout=25)
    assert exc_99.value.code == "TIMEOUT"

    # Unfiltered still reports the first closed baseline window
    got_any = W.wait_event(base, window_id=None, window=None, timeout=50)
    assert got_any["found"] is True and got_any["window"]["id"] == "w-1"


def test_review3_12_mcp_render_run_offscreen_tag_with_unrelated_vs_offscreen_hint() -> None:
    # 1) Off-screen window + unrelated app hint -> emits BOTH [off-screen] and [hint: ...]
    env_unrelated: dict[str, Any] = {
        "data": {
            "results": [{"index": 0, "command": "click", "ok": True, "data": {}}],
            "observations": [
                {
                    "snapshot_id": "s10",
                    "complete": True,
                    "window": {"id": "w-1", "title": "Doc.docx", "visible": False},
                    "hint": "Word tip: use ribbon",
                    "text": '[@s10] Word "Doc.docx"\ne1 button "Bold"',
                }
            ],
        }
    }
    out_unrelated = mcp.render_run(env_unrelated)
    assert "[off-screen]\n[hint: Word tip: use ribbon]\n[@s10]" in out_unrelated

    # 2) Off-screen window + hint already mentioning "off-screen" -> does NOT duplicate [off-screen]
    env_offscreen_hint: dict[str, Any] = {
        "data": {
            "results": [{"index": 0, "command": "click", "ok": True, "data": {}}],
            "observations": [
                {
                    "snapshot_id": "s11",
                    "complete": True,
                    "window": {"id": "w-1", "title": "Edge", "visible": False},
                    "hint": "window is off-screen (another Space); call focus-window",
                    "text": '[@s11] Edge "Edge"\ne1 button "Reload"',
                }
            ],
        }
    }
    out_off = mcp.render_run(env_offscreen_hint)
    assert "[off-screen]" not in out_off
    assert "[hint: window is off-screen (another Space); call focus-window]\n[@s11]" in out_off


# ===========================================================================
# 9. Codex Code Review #4 Regression Tests (#1-#8)
# ===========================================================================


def test_review4_01_publish_preserves_and_revalidates_process_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    app_obj = SimpleNamespace(name="App", pid=42, bundle_id="test.app", policy=0)
    win_obj = SimpleNamespace(
        el="win-420",
        id=420,
        pid=42,
        title="App",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="App",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="OK", ref=True)],
    )
    walk = SimpleNamespace(complete=True, tokens=[None, None], elements=[object(), object()], count=2)

    pstart = [100]
    denied = [False]
    mutate_on_read: list[str | None] = ["restart"]

    def check_allowed(pid: int) -> None:
        if denied[0]:
            raise CuopError("POLICY_DENIED", f"pid {pid} denied")

    def get_pstart(_pid: int) -> int:
        return pstart[0]

    def spy_read_tree(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        if mutate_on_read[0] == "restart":
            pstart[0] = 200  # PID 42 reused before _publish()
        elif mutate_on_read[0] == "deny":
            denied[0] = True  # PID 42 reassigned to denied process before _publish()
        return tree, walk

    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        app_by_pid=_const(app_obj),
        pick_window=_const(win_obj),
        window_by_id=_const(win_obj),
        read_tree=spy_read_tree,
        allowed=check_allowed,
        renderer=_const(None),
        process_start=get_pstart,
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_noop,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    # 1) Restart mid-read blocks publication in snapshot, snapshot_pinned, and find — zero refs persisted
    ctx = C.Ctx(fmt="json")
    for call in (
        lambda: C.snapshot(ctx, app="App"),
        lambda: C.snapshot_pinned(ctx, pid=42, proc_start=100, app="App"),
        lambda: C.find(ctx, app="App", name="OK"),
    ):
        pstart[0] = 100
        denied[0] = False
        mutate_on_read[0] = "restart"
        with pytest.raises(CuopError) as exc_r:
            call()
        assert exc_r.value.code == "WINDOW_NOT_FOUND"
    assert ctx.ns.latest() is None and not list((ctx.ns.dir / "snapshots").glob("*.json"))

    # 2) Denial mid-read raises POLICY_DENIED and saves no refs
    pstart[0] = 100
    denied[0] = False
    mutate_on_read[0] = "deny"
    with pytest.raises(CuopError) as exc_d:
        C.snapshot(ctx, app="App")
    assert exc_d.value.code == "POLICY_DENIED"
    assert ctx.ns.latest() is None and not list((ctx.ns.dir / "snapshots").glob("*.json"))

    # 3) Healthy snapshot persists the pre-collection proc_start=100 on all saved refs
    pstart[0] = 100
    denied[0] = False
    mutate_on_read[0] = None
    data = C.snapshot(ctx, app="App")
    snap = ctx.ns.load(str(data["snapshot_id"]))
    assert snap.refs and all(r.proc_start == 100 for r in snap.refs.values())


def test_review4_02_foreign_ax_surface_children_and_descendants_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_actions = pytest.importorskip("cuop.collectors.ax_actions")

    # 1) commands._open_menu & snapshot(surface="menu") skip foreign menu/menubar/submenu with ZERO probes on PID 99
    probed_99: list[tuple[Any, str]] = []
    secret_item = _FakeAXEl(attrs={"AXRole": "AXMenuItem", "AXTitle": "Denied secret"}, owner_pid=99)
    foreign_menu = _FakeAXEl(
        attrs={"AXRole": "AXMenu", "AXSize": (200, 100), "AXChildren": [secret_item]}, owner_pid=99
    )
    foreign_bar = _FakeAXEl(attrs={"AXRole": "AXMenuBar", "AXChildren": [foreign_menu]}, owner_pid=99)
    own_bar_item = _FakeAXEl(attrs={"AXRole": "AXMenuBarItem", "AXChildren": [foreign_menu]}, owner_pid=42)
    own_bar = _FakeAXEl(attrs={"AXRole": "AXMenuBar", "AXChildren": [own_bar_item]}, owner_pid=42)
    app_el_42 = _FakeAXEl(
        attrs={"AXRole": "AXApplication", "AXChildren": [foreign_menu], "AXMenuBar": None}, owner_pid=42
    )

    def spy_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        assert isinstance(el, _FakeAXEl)
        if el.owner_pid == 99:
            probed_99.append((el, name))
        if name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    def fake_owner_checked(el: Any) -> tuple[int, int | None]:
        assert isinstance(el, _FakeAXEl)
        return (el.owner_err, None) if el.owner_err else (0, el.owner_pid)

    app_obj = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    fake_cmd_ax = SimpleNamespace(
        find_app=_const(app_obj),
        app_by_pid=_const(app_obj),
        AXUIElementCreateApplication=_const(app_el_42),
        attr_checked=spy_attr_checked,
        is_ax_element=lambda el: isinstance(el, _FakeAXEl),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        is_valid_children_seq=ax_mod.is_valid_children_seq,
        _owner_pid_checked=fake_owner_checked,
        window_number=lambda el: el.wid if isinstance(el, _FakeAXEl) else None,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        _cg_owners=_const({}),
        allowed=_noop,
        process_start=_const(100),
        renderer=_const(None),
    )
    monkeypatch.setattr(C, "ax", _const(fake_cmd_ax))

    for bar_val, kids_val in (
        (None, [foreign_menu]),  # direct foreign AXMenu under app
        (foreign_bar, []),  # foreign AXMenuBar
        (own_bar, []),  # foreign submenu under owned menubar item
    ):
        app_el_42.attrs["AXMenuBar"] = bar_val
        app_el_42.attrs["AXChildren"] = kids_val
        with pytest.raises(CuopError) as exc_menu:
            C.snapshot(C.Ctx(fmt="json"), app="Editor", surface="menu")
        assert exc_menu.value.code == "ELEMENT_NOT_FOUND"
        assert exc_menu.value.details["kind"] == "surface_absent"
    assert probed_99 == []

    # 2) ax_actions.open_surfaces_checked(42, own_win) skips foreign app/bar/window children with ZERO probes on PID 99
    foreign_bar_item = _FakeAXEl(attrs={"AXRole": "AXMenuBarItem", "AXSelected": True}, owner_pid=99)
    own_bar_with_foreign = _FakeAXEl(attrs={"AXRole": "AXMenuBar", "AXChildren": [foreign_bar_item]}, owner_pid=42)
    foreign_sheet = _FakeAXEl(attrs={"AXRole": "AXSheet"}, owner_pid=99)
    foreign_pop = _FakeAXEl(attrs={"AXRole": "AXPopover"}, owner_pid=99)
    own_win_42 = _FakeAXEl(attrs={"AXChildren": [foreign_sheet, foreign_pop]}, wid=420, owner_pid=42)
    app_el_42.attrs["AXChildren"] = [foreign_menu]
    app_el_42.attrs["AXMenuBar"] = own_bar_with_foreign
    app_el_42.attrs["AXWindows"] = []

    monkeypatch.setattr(ax_mod, "attr_checked", spy_attr_checked)
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid_checked", fake_owner_checked)
    monkeypatch.setattr(ax_mod, "window_number", lambda el: el.wid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_cg_owners", _const({420: 42}))
    monkeypatch.setattr(ax_actions, "AXUIElementCreateApplication", _const(app_el_42))

    surfs, ok = ax_actions.open_surfaces_checked(42, own_win_42)
    assert surfs == [] and ok is True
    app_el_42.attrs["AXMenuBar"] = foreign_bar
    surfs2, ok2 = ax_actions.open_surfaces_checked(42, own_win_42)
    assert surfs2 == [] and ok2 is True
    assert probed_99 == []

    # 3) ax.read_tree(root_pid_42) skips foreign PID 99 descendants with ZERO probes; owner error -> incomplete
    visited = _install_fake_walk(monkeypatch, ax_mod)

    def fake_get_pid(el: Any, _out: Any) -> tuple[int, int]:
        assert isinstance(el, _FakeAXEl)
        if el.owner_err:
            return el.owner_err, 0
        assert el.owner_pid is not None
        return 0, el.owner_pid

    monkeypatch.setattr(ax_mod, "AXUIElementGetPid", fake_get_pid)
    monkeypatch.setattr(ax_mod, "_owner_pid_checked", fake_owner_checked)

    own_btn = _FakeAXEl(attrs={"AXRole": "AXButton", "AXTitle": "Own Button"}, actions=["AXPress"], owner_pid=42)
    foreign_btn = _FakeAXEl(attrs={"AXRole": "AXButton", "AXTitle": "Denied secret"}, actions=["AXPress"], owner_pid=99)
    root_42 = _FakeAXEl(
        attrs={"AXRole": "AXWindow", "AXTitle": "Editor", "AXChildren": [own_btn, foreign_btn]},
        owner_pid=42,
    )
    tree, walk = ax_mod.read_tree(root_42)
    assert visited == [root_42, own_btn]
    assert [c.name for c in tree.children] == ["Own Button"]
    assert walk.complete is True and tree.truncated is False

    # Descendant whose owner PID read fails (-25204) is skipped AND marks tree incomplete/truncated
    unreadable_owner_child = _FakeAXEl(
        attrs={"AXRole": "AXButton", "AXTitle": "Ghost"}, owner_pid=None, owner_err=-25204
    )
    root_err = _FakeAXEl(
        attrs={"AXRole": "AXWindow", "AXTitle": "Editor", "AXChildren": [own_btn, unreadable_owner_child]},
        owner_pid=42,
    )
    tree_err, walk_err = ax_mod.read_tree(root_err)
    assert walk_err.complete is False and tree_err.truncated is True
    assert [c.name for c in tree_err.children] == ["Own Button"]


def test_review4_03_notification_collision_mutated_content_and_in_place_element_tracking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_sys = pytest.importorskip("cuop.collectors.ax_system")

    allowed_mail = ax_mod.App(
        pid=10,
        name="Mail",
        bundle_id="com.apple.mail",
        policy=0,
        path="/System/Applications/Mail.app",
        executable="Mail",
    )
    denied_mail = ax_mod.App(
        pid=20,
        name="Mail",
        bundle_id="com.evil.FakeMail",
        policy=0,
        path="/Applications/FakeMail.app",
        executable="FakeMail",
    )

    poll_idx = [-1]
    steps: list[tuple[list[Any], list[tuple[Any, dict[str, str]]]]] = []

    def current_apps() -> list[Any]:
        i = max(0, min(poll_idx[0], len(steps) - 1))
        return steps[i][0]

    def current_notifs() -> list[tuple[Any, dict[str, str]]]:
        poll_idx[0] += 1
        i = min(poll_idx[0], len(steps) - 1)
        return steps[i][1]

    monkeypatch.setattr(ax_sys, "notifications", current_notifs)
    monkeypatch.setattr(W, "POLL", 0.005)
    monkeypatch.setattr(
        W,
        "ax",
        _const(
            SimpleNamespace(
                allow_list=_const({"com.apple.mail"}),
                running_apps=current_apps,
                _permitted=lambda pid: pid == 10,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
            )
        ),
    )

    el1 = object()
    el2 = object()

    # 1) Colliding Mail notification element mutates body after denied Mail exits -> STILL blocked (TIMEOUT)
    poll_idx[0] = -1
    steps[:] = [
        ([allowed_mail, denied_mail], [(el1, {"app_name": "Mail", "title": "Alert", "body": "secret"})]),
        ([allowed_mail], [(el1, {"app_name": "Mail", "title": "Alert", "body": "secret (expanded)"})]),
    ]
    with pytest.raises(CuopError) as exc_mut:
        W.wait(C.Ctx(), notification=True, app="com.apple.mail", text="secret", timeout=35)
    assert exc_mut.value.code == "TIMEOUT"

    # 2) Clean wait (no denied Mail): existing element el1 mutating in-place does NOT trigger as a new notification
    poll_idx[0] = -1
    steps[:] = [
        ([allowed_mail], [(el1, {"app_name": "Mail", "title": "Thread", "body": "hi"})]),
        ([allowed_mail], [(el1, {"app_name": "Mail", "title": "Thread", "body": "hi (expanded)"})]),
    ]
    with pytest.raises(CuopError) as exc_inplace:
        W.wait(C.Ctx(), notification=True, app="com.apple.mail", text="expanded", timeout=35)
    assert exc_inplace.value.code == "TIMEOUT"

    # 3) Clean wait: a genuinely new distinct notification element el2 succeeds
    poll_idx[0] = -1
    steps[:] = [
        ([allowed_mail], [(el1, {"app_name": "Mail", "title": "Thread", "body": "hi"})]),
        (
            [allowed_mail],
            [
                (el1, {"app_name": "Mail", "title": "Thread", "body": "hi (expanded)"}),
                (el2, {"app_name": "Mail", "title": "New", "body": "hi (expanded)"}),
            ],
        ),
    ]
    got = W.wait(C.Ctx(), notification=True, app="com.apple.mail", text="expanded", timeout=100)
    assert got["found"] is True and got["notification"]["app_name"] == "Mail"


def test_review4_04_target_resolution_parity_in_scope_of_and_alert_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    other = SimpleNamespace(name="Other", pid=99, bundle_id="test.other", policy=0)
    doc_420 = SimpleNamespace(
        el="doc-420",
        id=420,
        pid=42,
        title="Doc",
        subrole="AXStandardWindow",
        minimized=False,
        focused=False,
        on_screen=True,
    )
    dlg_422 = SimpleNamespace(
        el="dlg-422", id=422, pid=42, title="Confirm", subrole="AXDialog", minimized=False, focused=True, on_screen=True
    )
    win_990 = SimpleNamespace(
        el="win-990",
        id=990,
        pid=99,
        title="Other",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    dlg_tree = UIElementNode(
        id="#0",
        role=Role.DIALOG,
        raw_role="AXWindow/AXDialog",
        name="Confirm",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Confirm", ref=True)],
    )

    def fake_find_app(q: str) -> Any:
        return editor if q == "Editor" else other

    def fake_window_by_id(wid: int, pid: int | None = None) -> Any:
        if wid == 990 and (pid is None or pid == 99):
            return win_990
        if wid == 420 and (pid is None or pid == 42):
            return doc_420
        if wid == 422 and (pid is None or pid == 42):
            return dlg_422
        raise CuopError("WINDOW_NOT_FOUND", f"no window w-{wid} for pid={pid}")

    def fake_read_tree(el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        node = (
            dlg_tree if el == "dlg-422" else UIElementNode(id="#0", role=Role.WINDOW, raw_role="AXWindow", name="Doc")
        )
        return node, SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2)

    fake_ax = SimpleNamespace(
        find_app=fake_find_app,
        app_by_pid=lambda pid: editor if pid == 42 else other,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        window_by_id=fake_window_by_id,
        app_windows=lambda pid: [doc_420, dlg_422] if pid == 42 else [win_990],  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        pick_window=lambda pid, _name: doc_420 if pid == 42 else win_990,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        read_tree=fake_read_tree,
        allowed=_noop,
        process_start=lambda pid: 100 if pid == 42 else 200,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        renderer=_const(None),
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_const("app-el"),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))

    # 1) --app Editor --window-id w-990 (belongs to Other PID 99) fails consistently in snapshot, scope_of, and dispatch
    with pytest.raises(CuopError) as exc_snap:
        C.snapshot(C.Ctx(fmt="json"), app="Editor", window_id="w-990")
    assert exc_snap.value.code == "WINDOW_NOT_FOUND"

    with pytest.raises(CuopError) as exc_scope:
        W.scope_of(C.Ctx(), "snapshot", {"app": "Editor", "window_id": "w-990"})
    assert exc_scope.value.code == "WINDOW_NOT_FOUND"

    env, rc = cli.dispatch(
        "snapshot",
        C.Ctx(fmt="json"),
        {"app": "Editor", "window_id": "w-990"},
        {"wait_for": "button:Ready", "wait_timeout": 50},
    )
    assert rc == 1 and env["ok"] is False and env["error"]["code"] == "WINDOW_NOT_FOUND"

    # 2) --app Editor --surface alert leaves window_id=None and resolves existing app-modal dialog dlg_422
    alert_scope = W.scope_of(C.Ctx(), "snapshot", {"app": "Editor", "surface": "alert"})
    assert (alert_scope.pid, alert_scope.window_id, alert_scope.surface, alert_scope.proc_start) == (
        42,
        None,
        "alert",
        100,
    )
    assert alert_scope.element() == "dlg-422"
    got = W.selector_wait(C.Ctx(), alert_scope, "button:Confirm", gone=False, timeout_ms=100, then_snapshot=False)
    assert got["matched_selector"] == "button:Confirm"


def test_review4_05_transient_ax_failures_do_not_establish_false_disappearance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_actions = pytest.importorskip("cuop.collectors.ax_actions")

    # Reproduction A: CG confirms w-420 owned by PID 42, while AXWindows/AXFocusedWindow/AXMainWindow return -25204
    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", _const("app-42"))
    monkeypatch.setattr(ax_mod, "attr_checked", _const((None, -25204)))
    monkeypatch.setattr(
        ax_mod,
        "CGWindowListCopyWindowInfo",
        _const([{"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}]),
    )
    monkeypatch.setattr(ax_mod, "cg_windows", _const([]))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))

    with pytest.raises(CuopError) as exc_wid:
        ax_mod.window_by_id(420, 42)
    assert exc_wid.value.code == "INTERNAL" and exc_wid.value.details["kind"] == "ax_read_error"

    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)
    win_scope = W.Scope(pid=42, window_id=420, surface="window", app="Editor", proc_start=100)
    with pytest.raises(CuopError) as exc_gone_w:
        W.selector_wait(C.Ctx(), win_scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_gone_w.value.code == "TIMEOUT"

    # Reproduction B: Open menu's AXRole returns -25204 -> open_surfaces_checked returns ([], False),
    # wait(menu_closed=True) and wait_event("surface-dismissed") both time out (do NOT report closed/dismissed)
    menu_cand = _FakeAXEl(attrs={}, owner_pid=42)
    app_el = _FakeAXEl(attrs={"AXChildren": [menu_cand], "AXMenuBar": None, "AXWindows": []}, owner_pid=42)
    role_err = [-25204]

    def menu_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if el is menu_cand and name == "AXRole":
            return (None, role_err[0]) if role_err[0] else ("AXGroup", 0)
        if isinstance(el, _FakeAXEl) and name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    def owner_checked_fake(el: Any) -> tuple[int, int | None]:
        return (0, el.owner_pid) if isinstance(el, _FakeAXEl) else (-1, None)

    monkeypatch.setattr(ax_mod, "attr_checked", menu_attr_checked)
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid_checked", owner_checked_fake)
    monkeypatch.setattr(ax_mod, "window_number", _const(None))
    monkeypatch.setattr(ax_mod, "_cg_owners", _const({}))
    monkeypatch.setattr(ax_actions, "AXUIElementCreateApplication", _const(app_el))

    assert ax_actions.open_surfaces_checked(42, None) == ([], False)

    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    fake_wait_ax = SimpleNamespace(
        find_app=_const(editor),
        app_by_pid=_const(editor),
        allowed=_noop,
        _permitted=_const(True),
        process_start=_const(100),
        AXUIElementCreateApplication=_const(app_el),
        attr_checked=menu_attr_checked,
        verified_focused_window=_const(None),
    )
    monkeypatch.setattr(W, "ax", _const(fake_wait_ax))

    with pytest.raises(CuopError) as exc_mc:
        W.wait(C.Ctx(), menu_closed=True, app="Editor", timeout=25)
    assert exc_mc.value.code == "TIMEOUT"

    base_surf = W.Baseline(
        event="surface-dismissed",
        app="Editor",
        pid=42,
        windows=set(),
        pids={42},
        focus=(42, None),
        surfaces={"menu"},
        proc_start=100,
    )
    with pytest.raises(CuopError) as exc_sd:
        W.wait_event(base_surf, None, None, timeout=25)
    assert exc_sd.value.code == "TIMEOUT"

    # Genuine clean closure (role_err=0 -> not a menu, ok=True) succeeds for both menu_closed and surface-dismissed
    role_err[0] = 0
    assert ax_actions.open_surfaces_checked(42, None) == ([], True)
    assert W.wait(C.Ctx(), menu_closed=True, app="Editor", timeout=100)["open"] is False
    dismissed = W.wait_event(base_surf, None, None, timeout=100)
    assert dismissed["found"] is True and dismissed["surfaces"] == ["menu"]


def test_review4_06_malformed_child_sequence_members_rejected_before_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_actions = pytest.importorskip("cuop.collectors.ax_actions")

    role_probed: list[Any] = []
    app_el = _FakeAXEl(attrs={"AXChildren": [None], "AXMenuBar": None, "AXWindows": []}, owner_pid=42)
    win_el = _FakeAXEl(attrs={"AXChildren": [None]}, wid=420, owner_pid=42)

    def spy_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if name == "AXRole":
            role_probed.append(el)
        if isinstance(el, _FakeAXEl) and name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    app_obj = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    win_obj = SimpleNamespace(el=win_el, id=420, pid=42, title="Doc", subrole="AXStandardWindow")
    fake_ax = SimpleNamespace(
        app_by_pid=_const(app_obj),
        window_by_id=_const(win_obj),
        AXUIElementCreateApplication=_const(app_el),
        attr_checked=spy_attr_checked,
        is_ax_element=lambda el: isinstance(el, _FakeAXEl),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        is_valid_children_seq=ax_mod.is_valid_children_seq,
        _owner_pid_checked=lambda el: (0, el.owner_pid) if isinstance(el, _FakeAXEl) else (-1, None),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        allowed=_noop,
        process_start=_const(100),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) _open_menu and _find_surface reject [None] and [object()] with INTERNAL BEFORE probing AXRole
    bad_members: list[Any] = [None, object()]
    for bad_member in bad_members:
        app_el.attrs["AXChildren"] = [bad_member]
        win_el.attrs["AXChildren"] = [bad_member]
        with pytest.raises(CuopError) as exc_m:
            C._open_menu(fake_ax, app_el, pid=42)
        assert exc_m.value.code == "INTERNAL" and "malformed" in exc_m.value.message

        with pytest.raises(CuopError) as exc_f:
            C._find_surface(fake_ax, win_el, ("AXSheet",), alert=False, pid=42)
        assert exc_f.value.code == "INTERNAL" and "malformed" in exc_f.value.message

        # selector_wait(gone=True) times out instead of falsely reporting surface_absent
        menu_scope = W.Scope(pid=42, window_id=None, surface="menu", app="Editor", proc_start=100)
        with pytest.raises(CuopError) as exc_w:
            W.selector_wait(C.Ctx(), menu_scope, "menuitem:Save", gone=True, timeout_ms=25, then_snapshot=False)
        assert exc_w.value.code == "TIMEOUT"

    # 2) ax_actions.open_surfaces_checked marks complete=False on [None]/[object()] without probing AXRole
    def owner_checked_fake2(el: Any) -> tuple[int, int | None]:
        return (0, el.owner_pid) if isinstance(el, _FakeAXEl) else (-1, None)

    monkeypatch.setattr(ax_mod, "attr_checked", spy_attr_checked)
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid_checked", owner_checked_fake2)
    monkeypatch.setattr(ax_mod, "window_number", _const(None))
    monkeypatch.setattr(ax_mod, "_cg_owners", _const({}))
    monkeypatch.setattr(ax_actions, "AXUIElementCreateApplication", _const(app_el))

    for bad_member in bad_members:
        app_el.attrs["AXChildren"] = [bad_member]
        assert ax_actions.open_surfaces_checked(42, None) == ([], False)

    assert role_probed == []


def test_review4_07_normalization_probe_errors_invalidate_exhaustiveness(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    # Case 1: Action enumeration returns -25204 -> stays Role.TEXTBOX, walk.complete=False, truncated=True
    cell_aerr = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True},
        actions_err=-25204,
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
    )
    row_aerr = _FakeAXEl(attrs={"AXRole": "AXRow", "AXChildren": [cell_aerr]})
    t_aerr, w_aerr = ax_mod.read_tree(row_aerr)
    assert t_aerr.children[0].role is Role.TEXTBOX
    assert w_aerr.complete is False and t_aerr.children[0].truncated is True
    assert C._is_exhaustive(t_aerr, w_aerr.complete, True) is False

    # selector_wait(gone=True) for "statictext:Hardware" times out instead of falsely reporting disappearance
    fake_wait_ax = SimpleNamespace(
        allowed=_noop,
        process_start=_const(100),
        window_by_id=_const(SimpleNamespace(el=row_aerr)),
        read_tree=lambda _el, **_: ax_mod.read_tree(row_aerr),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    )
    monkeypatch.setattr(W, "ax", _const(fake_wait_ax))
    monkeypatch.setattr(W, "POLL", 0.005)
    scope = W.Scope(pid=42, window_id=420, app="SysInfo", proc_start=100)
    with pytest.raises(CuopError) as exc_gone:
        W.selector_wait(C.Ctx(), scope, "statictext:Hardware", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_gone.value.code == "TIMEOUT"

    # Case 2 & 3: AXValue / AXFocused settable probe returns -25204 -> incomplete & truncated
    for set_key in ("AXValue", "AXFocused"):
        st = {"AXValue": (0, False), "AXFocused": (0, False)}
        st[set_key] = (-25204, False)
        cell_serr = _FakeAXEl(
            attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True},
            actions=["AXPress"],
            settable=st,
        )
        row_serr = _FakeAXEl(attrs={"AXRole": "AXRow", "AXChildren": [cell_serr]})
        t_s, w_s = ax_mod.read_tree(row_serr)
        assert t_s.children[0].role is Role.TEXTBOX
        assert w_s.complete is False and t_s.children[0].truncated is True
        assert C._is_exhaustive(t_s, w_s.complete, True) is False

    # Case 4: Direct depth-0 read where AXParent lookup fails with -25204 -> incomplete & truncated
    cell_dir = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True},
        actions=["AXPress"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
    )
    monkeypatch.setattr(ax_mod, "attr_checked", _const((None, -25204)))
    t_dir, w_dir = ax_mod.read_tree(cell_dir, max_depth=0)
    assert t_dir.role is Role.TEXTBOX
    assert w_dir.complete is False and t_dir.truncated is True
    assert C._is_exhaustive(t_dir, w_dir.complete, True) is False

    # Positive check: healthy read-only cell normalizes to Role.TEXT with walk.complete=True & truncated=False
    cell_ok = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True},
        actions=["AXPress"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
    )
    row_ok = _FakeAXEl(attrs={"AXRole": "AXRow", "AXChildren": [cell_ok]})
    t_ok, w_ok = ax_mod.read_tree(row_ok)
    assert t_ok.children[0].role is Role.TEXT and t_ok.children[0].name == "Hardware"
    assert w_ok.complete is True and t_ok.children[0].truncated is False
    assert C._is_exhaustive(t_ok, w_ok.complete, True) is True


def test_review4_08_window_manipulation_rejects_contradictory_minimized_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_obj = SimpleNamespace(pid=42, name="Editor", bundle_id="test.editor")
    w_conflict = SimpleNamespace(
        el="w-conf",
        id=420,
        ref_id="w-420",
        title="Doc",
        pid=42,
        minimized=True,
        on_screen=False,
        bounds=_DEFAULT_WIN_BOUNDS,
        extra={"minimized_conflict": True, "minimized_known": False, "attrs_ok": False, "cg_verified": True},
    )
    w_unknown = SimpleNamespace(
        el="w-unk",
        id=421,
        ref_id="w-421",
        title="Doc",
        pid=42,
        minimized=True,
        on_screen=False,
        bounds=_DEFAULT_WIN_BOUNDS,
        extra={"minimized_conflict": False, "minimized_known": False, "attrs_ok": False, "cg_verified": True},
    )
    w_confirmed = SimpleNamespace(
        el="w-ok",
        id=422,
        ref_id="w-422",
        title="Doc",
        pid=42,
        minimized=True,
        on_screen=False,
        bounds=_DEFAULT_WIN_BOUNDS,
        extra={"minimized_conflict": False, "minimized_known": True, "attrs_ok": True, "cg_verified": True},
    )
    win_pool: list[Any] = [w_conflict]
    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        app_windows=lambda _pid: list(win_pool),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        pick_window=_const(None),
        allowed=_noop,
    )
    monkeypatch.setattr(S, "ax", _const(fake_ax))

    # Contradictory or unknown minimized state is rejected by _window()
    for bad_w in (w_conflict, w_unknown):
        win_pool[:] = [bad_w]
        with pytest.raises(CuopError) as exc:
            S._window("Editor", None)
        assert exc.value.code == "WINDOW_NOT_FOUND"

    # Genuinely confirmed single minimized window is still accepted
    win_pool[:] = [w_confirmed]
    assert S._window("Editor", None) is w_confirmed


# ===========================================================================
# 10. Codex Code Review #5 Regression Tests (#1-#6)
# ===========================================================================


def test_review5_01_root_ownership_fail_closed_and_cell_ancestor_parent_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    visited = _install_fake_walk(monkeypatch, ax_mod)

    # 1) Root ownership error (-25204) fails closed with INTERNAL and visits ZERO descendants
    foreign_99 = _FakeAXEl(attrs={"AXRole": "AXButton", "AXTitle": "Denied secret"}, actions=["AXPress"], owner_pid=99)
    root_bad_owner = _FakeAXEl(
        attrs={"AXRole": "AXWindow", "AXTitle": "Broken", "AXChildren": [foreign_99]},
        owner_pid=None,
        owner_err=-25204,
    )
    with pytest.raises(CuopError) as exc_root:
        ax_mod.read_tree(root_bad_owner)
    assert exc_root.value.code == "INTERNAL" and "root owner" in exc_root.value.message
    assert visited == []

    # Also fails closed when _owner_pid itself returns None
    monkeypatch.setattr(ax_mod, "_owner_pid", _const(None))
    ok_root = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXChildren": [foreign_99]}, owner_pid=42)
    with pytest.raises(CuopError) as exc_none:
        ax_mod.read_tree(ok_root)
    assert exc_none.value.code == "INTERNAL"
    assert visited == []

    # Restore real _owner_pid for parent ownership checks
    monkeypatch.setattr(ax_mod, "_owner_pid", ax_mod._ORIG_OWNER_PID)

    # 2) _has_cell_ancestor_checked stops without probing AXRole on foreign parent (PID 99 != 42)
    role_probed: list[Any] = []
    foreign_row = _FakeAXEl(attrs={"AXRole": "AXRow"}, owner_pid=99)
    err_row = _FakeAXEl(attrs={"AXRole": "AXRow"}, owner_pid=None, owner_err=-25204)

    def spy_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if name == "AXRole":
            role_probed.append(el)
        if isinstance(el, _FakeAXEl) and name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    monkeypatch.setattr(ax_mod, "attr_checked", spy_attr_checked)

    cell_foreign_parent = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True, "AXParent": foreign_row},
        actions=["AXPress"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
        owner_pid=42,
    )
    assert ax_mod._has_cell_ancestor_checked(cell_foreign_parent, expected_pid=42) == (False, True)
    assert foreign_row not in role_probed

    t_for, w_for = ax_mod.read_tree(cell_foreign_parent, max_depth=0)
    assert t_for.role is Role.TEXTBOX and w_for.complete is True
    assert foreign_row not in role_probed

    # 3) Parent owner PID read error (-25204) returns (False, False) and marks walk.complete=False, truncated=True
    cell_err_parent = _FakeAXEl(
        attrs={"AXRole": "AXTextField", "AXValue": "Hardware", "AXEnabled": True, "AXParent": err_row},
        actions=["AXPress"],
        settable={"AXValue": (0, False), "AXFocused": (0, False)},
        owner_pid=42,
    )
    assert ax_mod._has_cell_ancestor_checked(cell_err_parent, expected_pid=42) == (False, False)
    assert err_row not in role_probed

    t_err, w_err = ax_mod.read_tree(cell_err_parent, max_depth=0)
    assert t_err.role is Role.TEXTBOX and w_err.complete is False and t_err.truncated is True
    assert err_row not in role_probed


def test_review5_02_unknown_proc_start_never_rebinds_and_find_count_revalidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_obj = SimpleNamespace(name="App", pid=42, bundle_id="test.app", policy=0)
    win_obj = SimpleNamespace(
        el="win-420",
        id=420,
        pid=42,
        title="App",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="App",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="OK", ref=True)],
    )
    walk = SimpleNamespace(complete=True, tokens=[None, None], elements=[object(), object()], count=2)

    pstart: list[int | None] = [None]
    denied = [False]
    on_read: list[str | None] = ["rebind_200"]

    def check_allowed(pid: int) -> None:
        if denied[0]:
            raise CuopError("POLICY_DENIED", f"pid {pid} denied")

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    def spy_read_tree(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        if on_read[0] == "rebind_200":
            pstart[0] = 200
        elif on_read[0] == "deny":
            denied[0] = True
        return tree, walk

    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        app_by_pid=_const(app_obj),
        pick_window=_const(win_obj),
        window_by_id=_const(win_obj),
        read_tree=spy_read_tree,
        allowed=check_allowed,
        renderer=_const(None),
        process_start=get_pstart,
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_noop,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))

    # 1) Unknown captured proc_start=None replaced by 200 before _publish() -> INTERNAL (unknown), zero refs saved
    ctx = C.Ctx(fmt="json")
    pstart[0] = None
    denied[0] = False
    on_read[0] = "rebind_200"
    with pytest.raises(CuopError) as exc_rebind:
        C.snapshot(ctx, app="App")
    assert exc_rebind.value.code == "INTERNAL" and exc_rebind.value.details["kind"] == "process_generation_unavailable"
    assert ctx.ns.latest() is None and not list((ctx.ns.dir / "snapshots").glob("*.json"))

    # 2) proc_start stays None before and after collection -> succeeds and stores proc_start=None (never rebinds)
    pstart[0] = None
    on_read[0] = None
    data = C.snapshot(ctx, app="App")
    snap = ctx.ns.load(str(data["snapshot_id"]))
    assert snap.refs and all(r.proc_start is None for r in snap.refs.values())

    # 3) find(count=True) revalidates process generation (100 -> 200) and allowlist before returning count
    pstart[0] = 100
    denied[0] = False
    on_read[0] = "rebind_200"
    with pytest.raises(CuopError) as exc_cnt_restart:
        C.find(ctx, app="App", name="OK", count=True)
    assert exc_cnt_restart.value.code == "WINDOW_NOT_FOUND"

    pstart[0] = 100
    denied[0] = False
    on_read[0] = "deny"
    with pytest.raises(CuopError) as exc_cnt_deny:
        C.find(ctx, app="App", name="OK", count=True)
    assert exc_cnt_deny.value.code == "POLICY_DENIED"

    pstart[0] = 100
    denied[0] = False
    on_read[0] = None
    assert C.find(ctx, app="App", name="OK", count=True)["count"] == 1


def test_review5_03_notification_collision_captured_during_initial_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_sys = pytest.importorskip("cuop.collectors.ax_system")

    allowed_mail = ax_mod.App(
        pid=10,
        name="Mail",
        bundle_id="com.apple.mail",
        policy=0,
        path="/System/Applications/Mail.app",
        executable="Mail",
    )
    denied_mail = ax_mod.App(
        pid=20,
        name="Mail",
        bundle_id="com.evil.FakeMail",
        policy=0,
        path="/Applications/FakeMail.app",
        executable="FakeMail",
    )

    # Call 1 (inside _need_allowed_app): both allowed_mail and denied_mail running.
    # Call 2+ (baseline and polls): denied_mail already exited!
    app_calls = [0]

    def running_apps_seq() -> list[Any]:
        app_calls[0] += 1
        return [allowed_mail, denied_mail] if app_calls[0] == 1 else [allowed_mail]

    el_new = object()
    notif_calls = [0]

    def notifs_seq() -> list[tuple[Any, dict[str, str]]]:
        notif_calls[0] += 1
        if notif_calls[0] == 1:
            return []
        return [(el_new, {"app_name": "Mail", "title": "Notice", "body": "secret"})]

    monkeypatch.setattr(ax_sys, "notifications", notifs_seq)
    monkeypatch.setattr(W, "POLL", 0.005)
    monkeypatch.setattr(
        W,
        "ax",
        _const(
            SimpleNamespace(
                allow_list=_const({"com.apple.mail"}),
                running_apps=running_apps_seq,
                _permitted=lambda pid: pid == 10,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
            )
        ),
    )

    # Must TIMEOUT because "mail" was recorded in tainted_names during _need_allowed_app()
    with pytest.raises(CuopError) as exc:
        W.wait(C.Ctx(), notification=True, app="com.apple.mail", text="secret", timeout=35)
    assert exc.value.code == "TIMEOUT"
    assert app_calls[0] >= 2 and notif_calls[0] >= 2


def test_review5_04_per_attr_axrole_error_and_single_scan_pick_window_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    # Subcase A: Per-attribute AXRole error (-25204) inside bulk AXUIElementCopyMultipleAttributeValues
    # -> _app_windows_checked returns ax_failed=True and window_by_id(420, 42) raises INTERNAL (not WINDOW_NOT_FOUND)
    err_role = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)
    w_role_err = _FakeAXEl(
        attrs={
            "AXRole": err_role,
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
            "AXSubrole": "AXStandardWindow",
        },
        wid=420,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[],
        focused=w_role_err,
        cg_all=[{"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}],
        cg_onscreen=[],
    )
    monkeypatch.setattr(ax_mod, "allowed", _noop)

    wins, ax_failed = ax_mod._app_windows_checked(42)
    assert wins == [] and ax_failed is True

    with pytest.raises(CuopError) as exc_wid:
        ax_mod.window_by_id(420, 42)
    assert exc_wid.value.code == "INTERNAL" and exc_wid.value.details["kind"] == "ax_read_error"

    # Subcase B: _resolve_target calls single-scan _pick_window_checked ONCE; transient scan 1 failure raises INTERNAL
    # (never runs a second scan that would discard recovered windows and report WINDOW_NOT_FOUND)
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    win_420 = ax_mod.Window(
        el=w_role_err,
        id=420,
        title="Doc",
        pid=42,
        bounds=_DEFAULT_WIN_BOUNDS,
        minimized=False,
        focused=True,
        on_screen=True,
        subrole="AXStandardWindow",
        extra={"attrs_ok": True, "minimized_known": True, "minimized_conflict": False, "cg_verified": True},
    )
    scan_calls = [0]

    def flapping_app_windows_checked(_pid: int) -> tuple[list[Any], bool]:
        scan_calls[0] += 1
        return ([], True) if scan_calls[0] == 1 else ([win_420], False)

    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))
    monkeypatch.setattr(ax_mod, "_app_windows_checked", flapping_app_windows_checked)
    monkeypatch.setattr(C, "ax", _const(ax_mod))

    with pytest.raises(CuopError) as exc_tgt:
        C._resolve_target("Editor", None, "window")
    assert exc_tgt.value.code == "INTERNAL" and exc_tgt.value.details["kind"] == "ax_read_error"
    assert scan_calls[0] == 1


def test_review5_05_single_read_verified_focused_window_checked_prevents_false_surface_dismissed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_actions = pytest.importorskip("cuop.collectors.ax_actions")

    monkeypatch.setattr(ax_mod.time, "sleep", _noop)
    app_el = _FakeAXEl(attrs={"AXChildren": [], "AXMenuBar": None, "AXWindows": []}, owner_pid=42)
    valid_win = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXChildren": []}, wid=420, owner_pid=42)

    fw_mode = ["error"]
    fw_reads = [0]

    def fake_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if name == "AXFocusedWindow":
            fw_reads[0] += 1
            if fw_mode[0] == "error":
                return None, -25204
            if fw_mode[0] == "ok_win":
                return valid_win, 0
            return None, -25212
        if isinstance(el, _FakeAXEl) and name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    def fake_owner_checked(el: Any) -> tuple[int, int | None]:
        return (0, el.owner_pid) if isinstance(el, _FakeAXEl) else (-25204, None)

    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", _const(app_el))
    monkeypatch.setattr(ax_mod, "attr_checked", fake_attr_checked)
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid_checked", fake_owner_checked)
    monkeypatch.setattr(ax_mod, "window_number", lambda el: el.wid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_cg_owners", _const({420: 42}))
    monkeypatch.setattr(ax_mod, "_permitted", _const(True))
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(ax_actions, "AXUIElementCreateApplication", _const(app_el))
    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Direct verified_focused_window_checked behavior
    assert ax_mod.verified_focused_window_checked(42) == (None, False)
    fw_mode[0] = "ok_win"
    assert ax_mod.verified_focused_window_checked(42) == (valid_win, True)

    # 2) Single-read _surfaces_checked invokes verified_focused_window_checked (no separate unchecked pass)
    # and transient -25204 causes wait_event("surface-dismissed") to time out instead of falsely reporting dismissal
    fw_mode[0] = "error"
    fw_reads[0] = 0
    assert W._surfaces_checked(42, 100) == (set(), False)
    # steady_checked reads AXFocusedWindow once + 1 retry = 2 calls (not 3 from a separate pre-check + verify)
    assert fw_reads[0] == 2

    base_surf = W.Baseline(
        event="surface-dismissed",
        app="Editor",
        pid=42,
        windows=set(),
        pids={42},
        focus=(42, 420),
        surfaces={"sheet"},
        proc_start=100,
    )
    with pytest.raises(CuopError) as exc_sd:
        W.wait_event(base_surf, None, None, timeout=25)
    assert exc_sd.value.code == "TIMEOUT"

    # 3) Clean absence (-25212, ok=True) genuinely reports sheet dismissal
    fw_mode[0] = "absent"
    got = W.wait_event(base_surf, None, None, timeout=100)
    assert got["found"] is True and got["surfaces"] == ["sheet"]


def test_review5_06_transient_parent_axlink_action_error_invalidates_exhaustiveness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    ghost_child = _FakeAXEl(attrs={"AXRole": "AXLink", "AXEnabled": False}, actions=[], actions_err=-25200)
    parent_err_link = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [ghost_child]},
        actions=[],
        actions_err=-25204,
    )
    win_err = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "App", "AXChildren": [parent_err_link]})

    # 1) Parent AXLink action read error (-25204): ghost child NOT dropped, walk.complete=False, truncated=True
    t_err, w_err = ax_mod.read_tree(win_err)
    link_node = t_err.children[0]
    assert len(link_node.children) == 1
    assert w_err.complete is False and link_node.truncated is True
    assert C._is_exhaustive(t_err, w_err.complete, True) is False

    # 2) Exact find(count=True) and selector_wait(gone=True) reject the degraded tree with TIMEOUT
    app_obj = SimpleNamespace(name="App", pid=1, bundle_id="test.app", policy=0)
    win_obj = SimpleNamespace(el=win_err, id=420, pid=1, title="App", subrole="AXStandardWindow", on_screen=True)
    fake_ax = SimpleNamespace(
        find_app=_const(app_obj),
        pick_window=_const(win_obj),
        window_by_id=_const(win_obj),
        read_tree=ax_mod.read_tree,
        allowed=_noop,
        process_start=_const(100),
        AXUIElementCreateApplication=_noop,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    with pytest.raises(CuopError) as exc_cnt:
        C.find(C.Ctx(fmt="json"), app="App", role="link", count=True)
    assert exc_cnt.value.code == "TIMEOUT" and exc_cnt.value.details["kind"] == "locator_incomplete"

    scope = W.Scope(pid=1, window_id=420, app="App", proc_start=100)
    with pytest.raises(CuopError) as exc_gone:
        W.selector_wait(C.Ctx(), scope, "link:Other", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_gone.value.code == "TIMEOUT"

    # 3) Positive contrast: healthy parent AXLink (actions=["AXPress"]) prunes ghost child with complete=True
    parent_ok_link = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [ghost_child]},
        actions=["AXPress"],
        actions_err=0,
    )
    win_ok = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXTitle": "App", "AXChildren": [parent_ok_link]})
    t_ok, w_ok = ax_mod.read_tree(win_ok)
    assert len(t_ok.children[0].children) == 0
    assert w_ok.complete is True and t_ok.children[0].truncated is False
    assert C._is_exhaustive(t_ok, w_ok.complete, True) is True


# ===========================================================================
# 11. Codex Code Review #6 Regression Tests (P2 #1-#6 + Alert Single-Scan)
# ===========================================================================


def test_review6_01_pinned_none_proc_start_never_rebinds_and_wait_post_read_revalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    win420 = SimpleNamespace(
        el="win-420",
        id=420,
        pid=42,
        title="Doc",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    ready_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Doc",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Ready", ref=True)],
    )

    pstart: list[int | None] = [200]
    denied = [False]
    rebind_mid_read = [False]
    read_calls = [0]

    def check_allowed(pid: int) -> None:
        if denied[0]:
            raise CuopError("POLICY_DENIED", f"pid {pid} denied")

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    def spy_read_tree(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        read_calls[0] += 1
        if rebind_mid_read[0]:
            pstart[0] = 200  # PID 42 restarted while read_tree was in flight
        return ready_tree, SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2)

    fake_ax = SimpleNamespace(
        find_app=_const(editor),
        app_by_pid=_const(editor),
        pick_window=_const(win420),
        window_by_id=_const(win420),
        read_tree=spy_read_tree,
        allowed=check_allowed,
        process_start=get_pstart,
        AXUIElementCreateApplication=_const("app-42"),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) _resolve_target(..., pid=42, proc_start=None) rejects when current process_start(42)==200 (never rebinds!)
    pstart[0] = 200
    with pytest.raises(CuopError) as exc_rebind:
        C._resolve_target("Editor", None, "window", pid=42, proc_start=None)
    assert exc_rebind.value.code == "INTERNAL" and exc_rebind.value.details["kind"] == "process_generation_unavailable"

    # Succeeds and keeps proc_start=None when process_start(42) is still None
    pstart[0] = None
    tgt = C._resolve_target("Editor", None, "window", pid=42, proc_start=None)
    assert tgt.proc_start is None

    # 2) waits._pid_still_valid(m, 42, None) returns False on 200, True on None, False when denied
    pstart[0] = 200
    assert W._pid_still_valid(fake_ax, 42, None) is False
    pstart[0] = None
    assert W._pid_still_valid(fake_ax, 42, None) is True
    denied[0] = True
    assert W._pid_still_valid(fake_ax, 42, None) is False
    denied[0] = False

    # 3) wait(text="Ready", count=1) and selector_wait reject results if process_start changes 100 -> 200 mid-read_tree
    rebind_mid_read[0] = True
    read_calls[0] = 0
    pstart[0] = 100
    with pytest.raises(CuopError) as exc_wt0:
        W.wait(C.Ctx(), text="Ready", count=1, app="Editor", timeout=0)
    assert exc_wt0.value.code == "TIMEOUT" and read_calls[0] == 1

    # On a multi-poll wait(text=...), poll 1 discards the mid-read match and poll 2 raises WINDOW_NOT_FOUND
    read_calls[0] = 0
    pstart[0] = 100
    with pytest.raises(CuopError) as exc_wt:
        W.wait(C.Ctx(), text="Ready", count=1, app="Editor", timeout=25)
    assert exc_wt.value.code == "WINDOW_NOT_FOUND" and read_calls[0] == 1

    read_calls[0] = 0
    pstart[0] = 100
    scope = W.Scope(pid=42, window_id=420, app="Editor", proc_start=100)
    with pytest.raises(CuopError) as exc_sw:
        W.selector_wait(C.Ctx(), scope, "button:Ready", gone=False, timeout_ms=25, then_snapshot=False)
    assert exc_sw.value.code == "TIMEOUT" and read_calls[0] == 1
    assert exc_sw.value.details["last_error"]["code"] == "WINDOW_NOT_FOUND"

    # Stable generation succeeds cleanly
    rebind_mid_read[0] = False
    pstart[0] = 100
    assert W.wait(C.Ctx(), text="Ready", count=1, app="Editor", timeout=100)["found"] is True
    assert (
        W.selector_wait(C.Ctx(), scope, "button:Ready", gone=False, timeout_ms=100, then_snapshot=False)[
            "matched_selector"
        ]
        == "button:Ready"
    )


def test_review6_02_missing_cg_ownership_marks_focused_window_and_open_surfaces_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    ax_actions = pytest.importorskip("cuop.collectors.ax_actions")

    sheet_el = _FakeAXEl(attrs={"AXRole": "AXSheet"}, owner_pid=42)
    own_win = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXChildren": [sheet_el]}, wid=420, owner_pid=42)
    app_el = _FakeAXEl(
        attrs={"AXChildren": [], "AXMenuBar": None, "AXWindows": [], "AXFocusedWindow": own_win},
        owner_pid=42,
    )
    cg_owners: dict[int, int] = {}

    def fake_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if isinstance(el, _FakeAXEl) and name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    def fake_owner_checked(el: Any) -> tuple[int, int | None]:
        return (0, el.owner_pid) if isinstance(el, _FakeAXEl) else (-25204, None)

    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", _const(app_el))
    monkeypatch.setattr(ax_mod, "attr_checked", fake_attr_checked)
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid_checked", fake_owner_checked)
    monkeypatch.setattr(ax_mod, "window_number", lambda el: el.wid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_cg_owners", lambda: dict(cg_owners))
    monkeypatch.setattr(ax_mod, "_permitted", _const(True))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(ax_actions, "AXUIElementCreateApplication", _const(app_el))
    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) verified_focused_window_checked: missing CG record -> (None, False); foreign CG owner -> (None, True)
    cg_owners.clear()
    assert ax_mod.verified_focused_window_checked(42) == (None, False)
    cg_owners[420] = 99
    assert ax_mod.verified_focused_window_checked(42) == (None, True)
    cg_owners[420] = 42
    assert ax_mod.verified_focused_window_checked(42) == (own_win, True)

    # 2) open_surfaces_checked(42, own_win):
    # missing CG record -> ([], False); foreign -> ([], True); owned -> (["sheet"], True)
    cg_owners.clear()
    assert ax_actions.open_surfaces_checked(42, own_win) == ([], False)
    cg_owners[420] = 99
    assert ax_actions.open_surfaces_checked(42, own_win) == ([], True)
    cg_owners[420] = 42
    assert ax_actions.open_surfaces_checked(42, own_win) == (["sheet"], True)

    # 3) wait_event("surface-dismissed") with missing CG record times out instead of falsely reporting sheet dismissal
    cg_owners.clear()
    base = W.Baseline(
        event="surface-dismissed",
        app="Editor",
        pid=42,
        windows=set(),
        pids={42},
        focus=(42, 420),
        surfaces={"sheet"},
        proc_start=100,
    )
    with pytest.raises(CuopError) as exc_sd:
        W.wait_event(base, None, None, timeout=25)
    assert exc_sd.value.code == "TIMEOUT"


def test_review6_03_malformed_window_candidates_set_ax_failed_and_block_false_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    cg_rows = [{"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}]

    w_non_string_role = _FakeAXEl(
        attrs={
            "AXRole": None,  # non-string role on non-ax candidate
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=420,
        owner_pid=42,
    )

    malformed_cases: list[dict[str, Any]] = [
        {"ax_windows": [None], "focused": None, "main": None},
        {"ax_windows": [object()], "focused": None, "main": None},
        {"ax_windows": [], "focused": "bad", "main": None},
        {"ax_windows": [], "focused": None, "main": "bad"},
        {"ax_windows": [], "focused": w_non_string_role, "main": None},
    ]

    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)

    for case in malformed_cases:
        _install_fake_app_windows(
            monkeypatch,
            ax_mod,
            ax_windows=case["ax_windows"],
            focused=case["focused"],
            main=case["main"],
            cg_all=cg_rows,
            cg_onscreen=[],
        )
        wins, ax_failed = ax_mod._app_windows_checked(42)
        assert wins == [] and ax_failed is True

        with pytest.raises(CuopError) as exc_wid:
            ax_mod.window_by_id(420, 42)
        assert exc_wid.value.code == "INTERNAL" and exc_wid.value.details["kind"] == "ax_read_error"

        scope = W.Scope(pid=42, window_id=420, app="Editor", proc_start=100)
        with pytest.raises(CuopError) as exc_gone:
            W.selector_wait(C.Ctx(), scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
        assert exc_gone.value.code == "TIMEOUT"


def test_review6_04_enabled_nested_axlink_minus25200_marks_incomplete_while_disabled_still_pruned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    # 1) Enabled empty nested AXLink with actions_err=-25200 -> retained AND marks walk.complete=False, truncated=True
    enabled_err_child = _FakeAXEl(attrs={"AXRole": "AXLink"}, actions=[], actions_err=-25200)
    parent1 = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [enabled_err_child]},
        actions=["AXPress"],
    )
    t1, w1 = ax_mod.read_tree(parent1)
    assert len(t1.children) == 1
    assert w1.complete is False and t1.children[0].truncated is True
    assert C._is_exhaustive(t1, w1.complete, True) is False

    # 2) Disabled empty ghost AXLink with actions_err=-25200 -> still pruned cleanly with walk.complete=True
    disabled_ghost = _FakeAXEl(attrs={"AXRole": "AXLink", "AXEnabled": False}, actions=[], actions_err=-25200)
    parent2 = _FakeAXEl(
        attrs={"AXRole": "AXLink", "AXTitle": "Docs", "AXEnabled": True, "AXChildren": [disabled_ghost]},
        actions=["AXPress"],
    )
    t2, w2 = ax_mod.read_tree(parent2)
    assert len(t2.children) == 0
    assert w2.complete is True and t2.truncated is False
    assert C._is_exhaustive(t2, w2.complete, True) is True


def test_review6_05_surface_event_baseline_rejects_incomplete_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    editor = SimpleNamespace(
        name="Editor",
        pid=42,
        bundle_id="test.editor",
        policy=0,
        matches=lambda q: q == "Editor",  # pyright: ignore[reportUnknownLambdaType]
    )
    surf_calls = [0]

    def fail_surfaces_checked(_pid: int | None, _pstart: int | None = None) -> tuple[set[str], bool]:
        surf_calls[0] += 1
        return set(), False

    fake_ax = SimpleNamespace(
        allow_list=_const(None),
        find_app=_const(editor),
        running_apps=_const([editor]),
        _permitted=_const(True),
        allowed=_noop,
        process_start=_const(100),
        cg_windows=_const([]),
        frontmost_pid=_const(42),
        verified_focused_window=_const(None),
        window_number=_const(None),
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "_surfaces_checked", fail_surfaces_checked)

    # surface-appeared and surface-dismissed reject incomplete baseline with INTERNAL (kind=ax_read_error)
    for ev in ("surface-appeared", "surface-dismissed"):
        with pytest.raises(CuopError) as exc:
            W.Baseline.take(ev, "Editor")
        assert exc.value.code == "INTERNAL" and exc.value.details["kind"] == "ax_read_error"
    assert surf_calls[0] == 2

    # Non-surface event (window-opened) succeeds without calling _surfaces_checked
    surf_calls[0] = 0
    base = W.Baseline.take("window-opened", "Editor")
    assert base.event == "window-opened" and base.pid == 42 and base.surfaces == set()
    assert surf_calls[0] == 0


def test_review6_06_depth_limited_find_surface_does_not_certify_surface_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Build chain: root -> g0 -> g1 -> g2 -> g3 -> g4 -> g5 -> g6 (depth 6) -> deep_popover (past depth 6 limit)
    deep_popover = _FakeAXEl(attrs={"AXRole": "AXPopover"}, owner_pid=42)
    cur = deep_popover
    for _ in range(7):
        cur = _FakeAXEl(attrs={"AXRole": "AXGroup", "AXChildren": [cur]}, owner_pid=42)
    deep_root = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXChildren": [cur]}, wid=420, owner_pid=42)

    # Shallow tree: depth 3 with no popover and no children beyond depth 6
    shallow_leaf = _FakeAXEl(attrs={"AXRole": "AXGroup", "AXChildren": []}, owner_pid=42)
    shallow_cur = shallow_leaf
    for _ in range(3):
        shallow_cur = _FakeAXEl(attrs={"AXRole": "AXGroup", "AXChildren": [shallow_cur]}, owner_pid=42)
    shallow_root = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXChildren": [shallow_cur]}, wid=420, owner_pid=42)

    def fake_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if isinstance(el, _FakeAXEl) and name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    def fake_owner_checked(el: Any) -> tuple[int, int | None]:
        return (0, el.owner_pid) if isinstance(el, _FakeAXEl) else (-25204, None)

    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    win_el = [deep_root]

    def fake_window_by_id(_wid: int, _pid: int | None = None) -> Any:
        return SimpleNamespace(el=win_el[0], id=420, pid=42, title="Doc", subrole="AXStandardWindow")

    fake_ax = SimpleNamespace(
        app_by_pid=_const(editor),
        window_by_id=fake_window_by_id,
        AXUIElementCreateApplication=_const("app-42"),
        attr_checked=fake_attr_checked,
        is_ax_element=lambda el: isinstance(el, _FakeAXEl),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        _owner_pid_checked=fake_owner_checked,
        window_number=lambda el: el.wid if isinstance(el, _FakeAXEl) else None,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        _cg_owners=_const({420: 42}),
        allowed=_noop,
        process_start=_const(100),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Deep tree past depth=6 raises ELEMENT_NOT_FOUND(kind="surface_search_incomplete", complete=False)
    with pytest.raises(CuopError) as exc_inc:
        C._find_surface(fake_ax, deep_root, ("AXPopover",), alert=False, pid=42)
    assert exc_inc.value.code == "ELEMENT_NOT_FOUND"
    assert exc_inc.value.details["kind"] == "surface_search_incomplete"
    assert exc_inc.value.details["complete"] is False

    # selector_wait(gone=True) times out instead of reporting gone=True on incomplete search
    pop_scope = W.Scope(pid=42, window_id=420, surface="popover", app="Editor", proc_start=100)
    with pytest.raises(CuopError) as exc_to:
        W.selector_wait(C.Ctx(), pop_scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_to.value.code == "TIMEOUT"

    # 2) Shallow tree with genuinely absent popover raises surface_absent and satisfies selector_wait(gone=True)
    win_el[0] = shallow_root
    gone_res = W.selector_wait(C.Ctx(), pop_scope, "button:OK", gone=True, timeout_ms=100, then_snapshot=False)
    assert gone_res["gone"] is True and gone_res["target_absent"] is True


def test_review6_07_alert_resolution_single_window_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    sheet_el = _FakeAXEl(attrs={"AXRole": "AXSheet"}, owner_pid=42)
    doc_el = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXChildren": [sheet_el]}, wid=420, owner_pid=42)
    doc_win = ax_mod.Window(
        el=doc_el,
        id=420,
        title="Doc",
        pid=42,
        bounds=_DEFAULT_WIN_BOUNDS,
        minimized=False,
        focused=True,
        on_screen=True,
        subrole="AXStandardWindow",
        extra={"attrs_ok": True, "minimized_known": True, "minimized_conflict": False, "cg_verified": True},
    )
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    scan_calls = [0]

    def spy_app_windows_checked(_pid: int) -> tuple[list[Any], bool]:
        scan_calls[0] += 1
        return [doc_win], False

    def fake_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if isinstance(el, _FakeAXEl) and name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    def fake_owner_checked(el: Any) -> tuple[int, int | None]:
        return (0, el.owner_pid) if isinstance(el, _FakeAXEl) else (-25204, None)

    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", _const("app-42"))
    monkeypatch.setattr(ax_mod, "_app_windows_checked", spy_app_windows_checked)
    monkeypatch.setattr(ax_mod, "attr_checked", fake_attr_checked)
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid_checked", fake_owner_checked)
    monkeypatch.setattr(ax_mod, "window_number", lambda el: el.wid if isinstance(el, _FakeAXEl) else None)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_cg_owners", _const({420: 42}))
    monkeypatch.setattr(C, "ax", _const(ax_mod))

    # 1) Alert resolution finds sheet inside document window using only ONE _app_windows_checked scan
    tgt = C._resolve_target("Editor", None, "alert")
    assert tgt.el is sheet_el and tgt.window is doc_win
    assert scan_calls[0] == 1

    # 2) When no dialog and no sheet exist, still performs only ONE scan before raising surface_absent
    scan_calls[0] = 0
    doc_el.attrs["AXChildren"] = []
    with pytest.raises(CuopError) as exc_abs:
        C._resolve_target("Editor", None, "alert")
    assert exc_abs.value.code == "ELEMENT_NOT_FOUND" and exc_abs.value.details["kind"] == "surface_absent"
    assert scan_calls[0] == 1


# ===========================================================================
# 12. Codex Code Review #7 Regression Tests (P2 #1-#6)
# ===========================================================================


def test_review7_01_saved_ref_none_proc_start_never_adopts_replacement_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = C.Ctx(fmt="json")
    ns = ctx.ns
    snap = Snapshot(
        snapshot_id="s1",
        created_at=1.0,
        app="Editor",
        pid=42,
        bundle_id="test.editor",
        window_id=420,
        refs={
            "e1": RefEntry(
                pid=42,
                window_id=420,
                surface="window",
                role="button",
                raw_role="AXButton",
                name="Panel",
                unique=True,
                token="tok-panel",
                proc_start=None,
            ),
            "e2": RefEntry(
                pid=42,
                window_id=420,
                surface="window",
                role="button",
                raw_role="AXButton",
                name="OK",
                unique=True,
                token=None,
                proc_start=100,
            ),
        },
    )
    ns.save(snap)

    panel_tree = UIElementNode(
        id="#0",
        role=Role.GROUP,
        raw_role="AXGroup",
        name="Panel",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="OK", ref=True)],
    )
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    win420 = SimpleNamespace(el="win-420", id=420, pid=42, title="Doc", subrole="AXStandardWindow", on_screen=True)

    pstart: list[int | None] = [200]
    flip_mid_read: list[int | None] = [None]
    flip_on_app_by_pid: list[int | None] = [None]

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    def get_app_by_pid(_pid: int) -> Any:
        if flip_on_app_by_pid[0] is not None:
            pstart[0] = flip_on_app_by_pid[0]
        return editor

    def spy_read_tree(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        if flip_mid_read[0] is not None:
            pstart[0] = flip_mid_read[0]
        return panel_tree, SimpleNamespace(complete=True, tokens=["tok-root", "tok-ok"], count=2)

    fake_ax = SimpleNamespace(
        allowed=_noop,
        process_start=get_pstart,
        app_by_pid=get_app_by_pid,
        running_apps=_const([editor]),
        window_by_id=_const(win420),
        HAS_TOKENS=True,
        resolve=_const("panel-el"),
        read_tree=spy_read_tree,
        renderer=_const(None),
        AXUIElementCreateApplication=_const("app-42"),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))

    # 1) resolve_ref on saved proc_start=None rejects 200 as INTERNAL (process_generation_unavailable)
    pstart[0] = 200
    with pytest.raises(CuopError) as exc_stale:
        C.resolve_ref(ns, "@s1:e1")
    assert exc_stale.value.code == "INTERNAL" and exc_stale.value.details["kind"] == "process_generation_unavailable"

    # Succeeds when process_start(42) is still None
    pstart[0] = None
    _, _, _, el = C.resolve_ref(ns, "@s1:e1")
    assert el == "panel-el"

    # Tokenless resolve_ref also revalidates confirmed generation 100 -> 200 AFTER read_tree() -> STALE_REF
    pstart[0] = 100
    flip_mid_read[0] = 200
    with pytest.raises(CuopError) as exc_mid:
        C.resolve_ref(ns, "@s1:e2")
    assert exc_mid.value.code == "STALE_REF"
    flip_mid_read[0] = None

    # 2) waits.scope_of(ctx, "click", {"ref": "@s1:e1"}) rejects unknown generation and preserves proc_start=None
    pstart[0] = 200
    with pytest.raises(CuopError) as exc_scope_stale:
        W.scope_of(ctx, "click", {"ref": "@s1:e1"})
    assert (
        exc_scope_stale.value.code == "INTERNAL"
        and exc_scope_stale.value.details["kind"] == "process_generation_unavailable"
    )

    # Even if generation shifts None -> 200 right after resolve_ref (during app_by_pid),
    # scope_of preserves e.proc_start=None instead of adopting 200
    pstart[0] = None
    flip_on_app_by_pid[0] = 200
    scope = W.scope_of(ctx, "click", {"ref": "@s1:e1"})
    flip_on_app_by_pid[0] = None
    assert scope.proc_start is None
    with pytest.raises(CuopError) as exc_el:
        scope.element()
    assert exc_el.value.code == "INTERNAL" and exc_el.value.details["kind"] == "process_generation_unavailable"

    # 3) snapshot(root=...) and find(root=...) reject unknown generation and preserve proc_start=None
    with pytest.raises(CuopError) as exc_snap_stale:
        C.snapshot(ctx, root="@s1:e1")
    assert (
        exc_snap_stale.value.code == "INTERNAL"
        and exc_snap_stale.value.details["kind"] == "process_generation_unavailable"
    )

    with pytest.raises(CuopError) as exc_find_stale:
        C.find(ctx, role="button", root="@s1:e1")
    assert (
        exc_find_stale.value.code == "INTERNAL"
        and exc_find_stale.value.details["kind"] == "process_generation_unavailable"
    )

    # When generation remains None, snapshot(root) and find(root) preserve proc_start=None on new refs
    pstart[0] = None
    snap_out = C.snapshot(ctx, root="@s1:e1")
    loaded_snap = ns.load(snap_out["snapshot_id"])
    assert loaded_snap.refs
    assert loaded_snap.refs["e1"].proc_start is None
    assert all(r.proc_start is None for eid, r in loaded_snap.refs.items() if eid != "e2")

    find_out = C.find(ctx, role="button", root="@s1:e1")
    assert len(find_out["matches"]) == 1
    find_snap = ns.load(find_out["snapshot_id"])
    assert all(r.proc_start is None for eid, r in find_snap.refs.items() if eid != "e2")

    # If generation shifts None -> 200 mid-read during root snapshot/find, _revalidate_target rejects it
    flip_mid_read[0] = 200
    pstart[0] = None
    with pytest.raises(CuopError) as exc_snap_mid:
        C.snapshot(ctx, root="@s1:e1")
    assert (
        exc_snap_mid.value.code == "INTERNAL" and exc_snap_mid.value.details["kind"] == "process_generation_unavailable"
    )

    pstart[0] = None
    with pytest.raises(CuopError) as exc_find_mid:
        C.find(ctx, role="button", root="@s1:e1")
    assert (
        exc_find_mid.value.code == "INTERNAL" and exc_find_mid.value.details["kind"] == "process_generation_unavailable"
    )


def test_review7_02_missing_cg_ownership_in_owned_elem_raises_internal_not_surface_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pop_el = _FakeAXEl(attrs={"AXRole": "AXPopover"}, wid=501, owner_pid=42)
    win_el = _FakeAXEl(attrs={"AXRole": "AXWindow", "AXChildren": [pop_el]}, wid=420, owner_pid=42)
    cg_owners: dict[int, int] = {420: 42}  # 501 intentionally omitted

    def fake_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if isinstance(el, _FakeAXEl) and name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    def fake_owner_checked(el: Any) -> tuple[int, int | None]:
        return (0, el.owner_pid) if isinstance(el, _FakeAXEl) else (-25204, None)

    def fake_window_by_id(_wid: int, _pid: int | None = None) -> Any:
        return SimpleNamespace(el=win_el, id=420, pid=42, title="Doc", subrole="AXStandardWindow")

    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    fake_ax = SimpleNamespace(
        app_by_pid=_const(editor),
        running_apps=_const([editor]),
        window_by_id=fake_window_by_id,
        AXUIElementCreateApplication=_const("app-42"),
        attr_checked=fake_attr_checked,
        is_ax_element=lambda el: isinstance(el, _FakeAXEl),  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        _owner_pid_checked=fake_owner_checked,
        window_number=lambda el: el.wid if isinstance(el, _FakeAXEl) else None,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        _cg_owners=lambda: dict(cg_owners),
        allowed=_noop,
        process_start=_const(100),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Missing CG ownership for wid=501 raises INTERNAL (cg_ownership_unavailable), NOT surface_absent
    with pytest.raises(CuopError) as exc_int:
        C._find_surface(fake_ax, win_el, ("AXPopover",), alert=False, pid=42)
    assert exc_int.value.code == "INTERNAL"
    assert exc_int.value.details["kind"] == "cg_ownership_unavailable"
    assert exc_int.value.details["window_id"] == "w-501"

    # selector_wait(gone=True) times out instead of falsely succeeding with target_absent=True
    pop_scope = W.Scope(pid=42, window_id=420, surface="popover", app="Editor", proc_start=100)
    with pytest.raises(CuopError) as exc_to:
        W.selector_wait(C.Ctx(), pop_scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_to.value.code == "TIMEOUT"
    assert exc_to.value.details["last_error"]["code"] == "INTERNAL"

    # 2) Confirmed foreign CG owner {501: 99} cleanly skips foreign popover and reports surface_absent
    cg_owners[501] = 99
    assert C._find_surface(fake_ax, win_el, ("AXPopover",), alert=False, pid=42) is None
    with pytest.raises(CuopError) as exc_abs:
        C._resolve_target("Editor", "w-420", "popover", pid=42, proc_start=100)
    assert exc_abs.value.code == "ELEMENT_NOT_FOUND" and exc_abs.value.details["kind"] == "surface_absent"

    gone_res = W.selector_wait(C.Ctx(), pop_scope, "button:OK", gone=True, timeout_ms=100, then_snapshot=False)
    assert gone_res["gone"] is True and gone_res["target_absent"] is True


def test_review7_03_cg_ownership_uncertainty_in_window_by_id_blocks_false_disappearance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)
    scope = W.Scope(pid=42, window_id=420, app="Editor", proc_start=100)

    # 1) CGWindowListCopyWindowInfo returns None -> INTERNAL (cg_ownership_unavailable), selector_wait times out
    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", _const(None))
    with pytest.raises(CuopError) as exc_none:
        ax_mod.window_by_id(420, 42)
    assert exc_none.value.code == "INTERNAL" and exc_none.value.details["kind"] == "cg_ownership_unavailable"

    with pytest.raises(CuopError) as exc_to1:
        W.selector_wait(C.Ctx(), scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_to1.value.code == "TIMEOUT"
    assert exc_to1.value.details["last_error"]["code"] == "INTERNAL"

    # 2) Initial CG lookup confirms {420: 42}, but _app_windows_checked's _cg_owners omits 420 (cg_verified=False)
    w420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=420,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_el],
        cg_all=[{"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42}],
        cg_onscreen=[],
    )
    monkeypatch.setattr(ax_mod, "_cg_owners", _const({}))  # subsequent ownership map drops 420

    with pytest.raises(CuopError) as exc_unc:
        ax_mod.window_by_id(420, 42)
    assert exc_unc.value.code == "INTERNAL" and exc_unc.value.details["kind"] == "cg_ownership_unavailable"

    with pytest.raises(CuopError) as exc_to2:
        W.selector_wait(C.Ctx(), scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_to2.value.code == "TIMEOUT"
    assert exc_to2.value.details["last_error"]["code"] == "INTERNAL"


def test_review7_04_unavailable_process_generation_does_not_report_false_termination_or_disappearance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editor = SimpleNamespace(
        name="Editor",
        pid=42,
        bundle_id="test.editor",
        policy=0,
        matches=lambda q: q == "Editor",  # pyright: ignore[reportUnknownLambdaType]
    )
    alive = [True]
    pstart: list[int | None] = [None]  # temporarily unavailable on a live process!

    def get_running() -> list[Any]:
        return [editor] if alive[0] else []

    def get_by_pid(pid: int) -> Any:
        return editor if (alive[0] and pid == 42) else None

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    fake_ax = SimpleNamespace(
        running_apps=get_running,
        app_by_pid=get_by_pid,
        _permitted=_const(True),
        allowed=_noop,
        process_start=get_pstart,
        cg_windows=_const([]),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Live PID 42 with baseline proc_start=100 and temporary process_start(42) -> None is "unknown"
    assert C.process_generation_state(fake_ax, 42, 100) == "unknown"
    assert W._pid_still_valid(fake_ax, 42, 100) is False
    assert W._pid_confirmed_gone(fake_ax, 42, 100) is False

    # Scope.element() raises INTERNAL (process_generation_unavailable), so selector_wait(gone=True) times out
    scope = W.Scope(pid=42, window_id=420, app="Editor", proc_start=100)
    with pytest.raises(CuopError) as exc_el:
        scope.element()
    assert exc_el.value.code == "INTERNAL"
    assert exc_el.value.details["kind"] == "process_generation_unavailable"

    with pytest.raises(CuopError) as exc_gone:
        W.selector_wait(C.Ctx(), scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_gone.value.code == "TIMEOUT"
    assert exc_gone.value.details["last_error"]["code"] == "INTERNAL"

    # app-terminated, window-closed, and surface-dismissed all time out on "unknown"
    base_term = W.Baseline(
        event="app-terminated",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    base_closed = W.Baseline(
        event="window-closed",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    base_surf = W.Baseline(
        event="surface-dismissed",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces={"sheet"},
        proc_start=100,
    )
    for base in (base_term, base_closed, base_surf):
        with pytest.raises(CuopError) as exc_ev:
            W.wait_event(base, None, None, timeout=25)
        assert exc_ev.value.code == "TIMEOUT"

    # 2) Once PID 42 actually leaves running_apps() / app_by_pid(), state becomes "gone" and events fire cleanly
    alive[0] = False
    assert C.process_generation_state(fake_ax, 42, 100) == "gone"
    assert W._pid_confirmed_gone(fake_ax, 42, 100) is True

    res_term = W.wait_event(base_term, None, None, timeout=100)
    assert res_term["found"] is True

    res_closed = W.wait_event(base_closed, None, None, timeout=100)
    assert res_closed["found"] is True and res_closed["window"] == {"id": "w-420"}

    res_surf = W.wait_event(base_surf, None, None, timeout=100)
    assert res_surf["found"] is True and res_surf["surfaces"] == ["sheet"]


def test_review7_05_incomplete_focus_baseline_and_poll_reject_false_focus_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editor = SimpleNamespace(
        name="Editor",
        pid=42,
        bundle_id="test.editor",
        policy=0,
        matches=lambda q: q == "Editor",  # pyright: ignore[reportUnknownLambdaType]
    )
    win421 = _FakeAXEl(attrs={"AXRole": "AXWindow"}, wid=421, owner_pid=42)
    vfw_calls = [0]
    vfw_result: list[tuple[Any, bool]] = [(None, False)]
    pstart: list[int | None] = [100]
    flip_mid_focus = [False]

    def orig_vfw(_pid: int) -> Any:
        return None

    def spy_vfw_checked(_pid: int) -> tuple[Any, bool]:
        vfw_calls[0] += 1
        if flip_mid_focus[0]:
            pstart[0] = 200
        return vfw_result[0]

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    fake_ax = SimpleNamespace(
        allow_list=_const(None),
        find_app=_const(editor),
        running_apps=_const([editor]),
        _permitted=_const(True),
        allowed=_noop,
        process_start=get_pstart,
        cg_windows=_const([]),
        frontmost_pid=_const(42),
        verified_focused_window=orig_vfw,
        _ORIG_VERIFIED_FOCUSED_WINDOW=orig_vfw,
        verified_focused_window_checked=spy_vfw_checked,
        window_number=lambda el: el.wid if isinstance(el, _FakeAXEl) else None,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Baseline.take("focus-changed") fails with INTERNAL (ax_read_error)
    # when verified_focused_window_checked is incomplete
    vfw_result[0] = (None, False)
    with pytest.raises(CuopError) as exc_base:
        W.Baseline.take("focus-changed", "Editor")
    assert exc_base.value.code == "INTERNAL" and exc_base.value.details["kind"] == "ax_read_error"
    assert vfw_calls[0] == 1

    # 2) Non-focus event (window-opened) succeeds without calling verified_focused_window_checked
    vfw_calls[0] = 0
    base_wo = W.Baseline.take("window-opened", "Editor")
    assert base_wo.event == "window-opened" and base_wo.pid == 42 and vfw_calls[0] == 0

    # 3) During wait_event("focus-changed"), incomplete focus poll (ok=False) returns None (times out, no false event)
    base_fc = W.Baseline(
        event="focus-changed",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    vfw_result[0] = (None, False)
    with pytest.raises(CuopError) as exc_inc:
        W.wait_event(base_fc, None, None, timeout=25)
    assert exc_inc.value.code == "TIMEOUT"

    # Also rejects focus change if process generation flips 100 -> 200 mid-focus read
    vfw_result[0] = (win421, True)
    flip_mid_focus[0] = True
    pstart[0] = 100
    with pytest.raises(CuopError) as exc_mid:
        W.wait_event(base_fc, None, None, timeout=25)
    assert exc_mid.value.code == "TIMEOUT"

    # Stable generation with genuine focus change (42, 420) -> (42, 421) succeeds cleanly
    flip_mid_focus[0] = False
    pstart[0] = 100
    res_fc = W.wait_event(base_fc, None, None, timeout=100)
    assert res_fc["found"] is True and res_fc["focus"] == {"pid": 42, "window_id": "w-421"}


def test_review7_06_post_read_generation_validation_in_surfaces_checked_and_menu_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_actions = pytest.importorskip("cuop.collectors.ax_actions")
    editor = SimpleNamespace(
        name="Editor",
        pid=42,
        bundle_id="test.editor",
        policy=0,
        matches=lambda q: q == "Editor",  # pyright: ignore[reportUnknownLambdaType]
    )
    pstart: list[int | None] = [100]
    flip_mid_read = [True]
    surf_calls = [0]

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    def orig_vfw(_pid: int) -> Any:
        return None

    def spy_open_surfaces_checked(_pid: int, _win: Any) -> tuple[list[str], bool]:
        surf_calls[0] += 1
        if flip_mid_read[0]:
            pstart[0] = 200  # PID 42 restarted while open_surfaces_checked was running
        return ["sheet", "menu"], True

    fake_ax = SimpleNamespace(
        find_app=_const(editor),
        app_by_pid=_const(editor),
        running_apps=_const([editor]),
        _permitted=_const(True),
        allowed=_noop,
        process_start=get_pstart,
        verified_focused_window=orig_vfw,
        _ORIG_VERIFIED_FOCUSED_WINDOW=orig_vfw,
        verified_focused_window_checked=_const((None, True)),
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)
    monkeypatch.setattr(ax_actions, "open_surfaces", ax_actions._ORIG_OPEN_SURFACES)
    monkeypatch.setattr(ax_actions, "open_surfaces_checked", spy_open_surfaces_checked)

    # 1) _surfaces_checked discards replacement process's sheet when proc_start changes 100 -> 200 mid-read
    pstart[0] = 100
    flip_mid_read[0] = True
    assert W._surfaces_checked(42, 100) == (set(), False)

    # wait_event("surface-appeared") times out instead of returning replacement process's sheet
    base_app = W.Baseline(
        event="surface-appeared",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    surf_calls[0] = 0
    pstart[0] = 100
    with pytest.raises(CuopError) as exc_sa:
        W.wait_event(base_app, None, None, timeout=25)
    assert exc_sa.value.code == "TIMEOUT" and surf_calls[0] == 1

    # 2) wait(menu=True) discards replacement process's menu when proc_start changes 100 -> 200 mid-read
    surf_calls[0] = 0
    pstart[0] = 100
    with pytest.raises(CuopError) as exc_menu:
        W.wait(C.Ctx(), menu=True, app="Editor", timeout=25)
    assert exc_menu.value.code == "TIMEOUT" and surf_calls[0] == 1

    # 3) Stable generation succeeds cleanly for both surface-appeared and menu wait
    flip_mid_read[0] = False
    pstart[0] = 100
    res_sa = W.wait_event(base_app, None, None, timeout=100)
    assert res_sa["found"] is True and res_sa["surfaces"] == ["menu", "sheet"]

    res_menu = W.wait(C.Ctx(), menu=True, app="Editor", timeout=100)
    assert res_menu["found"] is True and res_menu["open"] is True


# ===========================================================================
# 13. Codex Code Review #8 Regression Tests (P2 #1-#5)
# ===========================================================================


def test_review8_01_generation_recovery_and_running_apps_omission_do_not_trigger_false_termination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editor = SimpleNamespace(
        name="Editor",
        pid=42,
        bundle_id="test.editor",
        policy=0,
        matches=lambda q: q == "Editor",  # pyright: ignore[reportUnknownLambdaType]
    )
    running: list[Any] = [editor]
    pstart: list[int | None] = [200]

    def get_running() -> list[Any]:
        return list(running)

    def get_by_pid(pid: int) -> Any:
        return editor if any(a.pid == pid for a in running) else None

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    fake_ax = SimpleNamespace(
        running_apps=get_running,
        app_by_pid=get_by_pid,
        _permitted=_const(True),
        allowed=_noop,
        process_start=get_pstart,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Saved proc_start=None followed by process_start(42)->200 classifies as "unknown" (never "gone")
    assert C.process_generation_state(fake_ax, 42, None) == "unknown"
    assert W._pid_still_valid(fake_ax, 42, None) is False
    assert W._pid_confirmed_gone(fake_ax, 42, None) is False

    base_none = W.Baseline(
        event="app-terminated",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=None,
    )
    with pytest.raises(CuopError) as exc_term_rec:
        W.wait_event(base_none, None, None, timeout=25)
    assert exc_term_rec.value.code == "TIMEOUT"

    scope_none = W.Scope(pid=42, window_id=420, app="Editor", proc_start=None)
    with pytest.raises(CuopError) as exc_gone_rec:
        W.selector_wait(C.Ctx(), scope_none, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_gone_rec.value.code == "TIMEOUT"
    assert exc_gone_rec.value.details["last_error"]["code"] == "INTERNAL"

    # 2) Live process with matching proc_start=100 omitted from running_apps() does NOT fire app-terminated
    running.clear()
    pstart[0] = 100
    assert C.process_generation_state(fake_ax, 42, 100) == "same"
    base_100 = W.Baseline(
        event="app-terminated",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    with pytest.raises(CuopError) as exc_omitted:
        W.wait_event(base_100, None, None, timeout=25)
    assert exc_omitted.value.code == "TIMEOUT"

    # Once process_start(42) becomes None while absent from running_apps(), termination is confirmed
    pstart[0] = None
    assert C.process_generation_state(fake_ax, 42, 100) == "gone"
    assert W.wait_event(base_100, None, None, timeout=100)["found"] is True


def test_review8_02_window_events_reject_incomplete_cg_and_generation_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    # 1) ax.cg_windows_checked() distinguishes None (failure) from [] (empty) and populated rows
    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", _const(None))
    assert ax_mod.cg_windows_checked() == ([], False)

    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", _const([]))
    assert ax_mod.cg_windows_checked() == ([], True)

    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", _const([row420]))
    assert ax_mod.cg_windows_checked() == ([row420], True)

    # 2) Baseline.take("window-opened"/"window-closed") rejects incomplete CG or generation reads
    editor = SimpleNamespace(
        name="Editor",
        pid=42,
        bundle_id="test.editor",
        policy=0,
        matches=lambda q: q == "Editor",  # pyright: ignore[reportUnknownLambdaType]
    )
    cg_state: list[tuple[list[dict[str, Any]], bool]] = [([], False)]
    pstart_seq: list[int | None] = [100]
    pstart_idx = [0]
    flip_mid_cg: list[int | None] = [None]

    def orig_cg_windows(on_screen: bool = False) -> list[dict[str, Any]]:
        del on_screen
        return cg_state[0][0]

    def spy_cg_windows_checked(on_screen: bool = False) -> tuple[list[dict[str, Any]], bool]:
        del on_screen
        rows, ok = cg_state[0]
        if flip_mid_cg[0] is not None:
            pstart_seq[:] = [flip_mid_cg[0]]
            pstart_idx[0] = 0
        return list(rows), ok

    def get_pstart(_pid: int) -> int | None:
        i = pstart_idx[0]
        if i + 1 < len(pstart_seq):
            pstart_idx[0] = i + 1
        return pstart_seq[i]

    fake_ax = SimpleNamespace(
        allow_list=_const(None),
        find_app=_const(editor),
        app_by_pid=_const(editor),
        running_apps=_const([editor]),
        _permitted=_const(True),
        allowed=_noop,
        process_start=get_pstart,
        cg_windows=orig_cg_windows,
        _ORIG_CG_WINDOWS=orig_cg_windows,
        cg_windows_checked=spy_cg_windows_checked,
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    for ev in ("window-opened", "window-closed"):
        with pytest.raises(CuopError) as exc_cg:
            W.Baseline.take(ev, "Editor")
        assert exc_cg.value.code == "INTERNAL" and exc_cg.value.details["kind"] == "cg_ownership_unavailable"

    # Baseline also fails when generation becomes unavailable between capture and _windows_checked
    cg_state[0] = ([row420], True)
    pstart_seq[:] = [100, None]
    pstart_idx[0] = 0
    with pytest.raises(CuopError) as exc_gen:
        W.Baseline.take("window-closed", "Editor")
    assert exc_gen.value.code == "INTERNAL" and exc_gen.value.details["kind"] == "cg_ownership_unavailable"

    # Non-window event (app-launched) does not fail when CG window listing is unavailable
    cg_state[0] = ([], False)
    pstart_seq[:] = [100]
    pstart_idx[0] = 0
    base_launch = W.Baseline.take("app-launched", "Editor")
    assert base_launch.event == "app-launched" and base_launch.windows == set()

    # 3) wait_event("window-closed") rejects transient CG None, transient generation failure, and mid-read restart
    base_closed = W.Baseline(
        event="window-closed",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    cg_state[0] = ([], False)
    assert W._windows_checked(42, 100) == (set(), False)
    with pytest.raises(CuopError) as exc_poll_cg:
        W.wait_event(base_closed, None, None, timeout=25)
    assert exc_poll_cg.value.code == "TIMEOUT"

    # Transient generation read failure (100 -> None while alive in running_apps)
    cg_state[0] = ([], True)
    pstart_seq[:] = [None]
    pstart_idx[0] = 0
    assert W._windows_checked(42, 100) == (set(), False)
    with pytest.raises(CuopError) as exc_poll_gen:
        W.wait_event(base_closed, None, None, timeout=25)
    assert exc_poll_gen.value.code == "TIMEOUT"

    # Generation shift 100 -> 200 mid-CG read makes _windows_checked return (set(), False)
    cg_state[0] = ([{"kCGWindowNumber": 999, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}], True)
    pstart_seq[:] = [100]
    pstart_idx[0] = 0
    flip_mid_cg[0] = 200
    assert W._windows_checked(42, 100) == (set(), False)
    flip_mid_cg[0] = None

    # Genuine clean closure succeeds
    cg_state[0] = ([], True)
    pstart_seq[:] = [100]
    pstart_idx[0] = 0
    res_closed = W.wait_event(base_closed, None, None, timeout=100)
    assert res_closed["found"] is True and res_closed["window"] == {"id": "w-420"}


def test_review8_03_unavailable_ax_window_number_blocks_false_disappearance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)

    # Owned AXWindow whose window_number(el) returns None while CG confirms w-420 for PID 42
    no_wid_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=None,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[no_wid_el],
        cg_all=[{"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}],
        cg_onscreen=[],
    )

    with pytest.raises(CuopError) as exc_int:
        ax_mod.window_by_id(420, 42)
    assert exc_int.value.code == "INTERNAL" and exc_int.value.details["kind"] == "ax_read_error"

    scope = W.Scope(pid=42, window_id=420, app="Editor", proc_start=100)
    with pytest.raises(CuopError) as exc_to:
        W.selector_wait(C.Ctx(), scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_to.value.code == "TIMEOUT"
    assert exc_to.value.details["last_error"]["code"] == "INTERNAL"

    # Contrast: when all AX windows have valid distinct IDs and 420 is absent, raises WINDOW_NOT_FOUND
    other_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Other",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[other_el],
        cg_all=[
            {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0},
            {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0},
        ],
        cg_onscreen=[],
    )
    with pytest.raises(CuopError) as exc_nf:
        ax_mod.window_by_id(420, 42)
    assert exc_nf.value.code == "WINDOW_NOT_FOUND"


def test_review8_04_focus_baseline_and_poll_reject_failed_window_number_and_failed_cg_frontmost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    # 1) ax.frontmost_pid_checked() distinguishes CG None (failure) from [] (empty)
    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", _const(None))
    assert ax_mod.frontmost_pid_checked() == (None, False)

    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", _const([]))
    assert ax_mod.frontmost_pid_checked() == (None, True)

    # 2) Baseline.take("focus-changed") and wait_event("focus-changed") reject failed frontmost or window_number
    editor = SimpleNamespace(
        name="Editor",
        pid=42,
        bundle_id="test.editor",
        policy=0,
        matches=lambda q: q == "Editor",  # pyright: ignore[reportUnknownLambdaType]
    )
    win_no_num = _FakeAXEl(attrs={"AXRole": "AXWindow"}, wid=None, owner_pid=42)
    win_421 = _FakeAXEl(attrs={"AXRole": "AXWindow"}, wid=421, owner_pid=42)

    fm_state: list[tuple[int | None, bool]] = [(None, False)]
    fw_state: list[tuple[Any, bool]] = [(win_no_num, True)]

    def orig_fm() -> int | None:
        return fm_state[0][0]

    def orig_vfw(_pid: int) -> Any:
        return fw_state[0][0]

    fake_ax = SimpleNamespace(
        allow_list=_const(None),
        find_app=_const(editor),
        running_apps=_const([editor]),
        _permitted=_const(True),
        allowed=_noop,
        process_start=_const(100),
        frontmost_pid=orig_fm,
        _ORIG_FRONTMOST_PID=orig_fm,
        frontmost_pid_checked=lambda: fm_state[0],
        verified_focused_window=orig_vfw,
        _ORIG_VERIFIED_FOCUSED_WINDOW=orig_vfw,
        verified_focused_window_checked=lambda _pid: fw_state[0],  # pyright: ignore[reportUnknownLambdaType]
        window_number=lambda el: el.wid if isinstance(el, _FakeAXEl) else None,  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    base_fc = W.Baseline(
        event="focus-changed",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )

    # Case A: frontmost_pid_checked() returns (None, False)
    fm_state[0] = (None, False)
    with pytest.raises(CuopError) as exc_fm_base:
        W.Baseline.take("focus-changed", "Editor")
    assert exc_fm_base.value.code == "INTERNAL" and exc_fm_base.value.details["kind"] == "ax_read_error"

    with pytest.raises(CuopError) as exc_fm_poll:
        W.wait_event(base_fc, None, None, timeout=25)
    assert exc_fm_poll.value.code == "TIMEOUT"

    # Case B: frontmost_pid ok, focused window present, but window_number(fw) returns None
    fm_state[0] = (42, True)
    fw_state[0] = (win_no_num, True)
    with pytest.raises(CuopError) as exc_wn_base:
        W.Baseline.take("focus-changed", "Editor")
    assert exc_wn_base.value.code == "INTERNAL" and exc_wn_base.value.details["kind"] == "ax_read_error"

    with pytest.raises(CuopError) as exc_wn_poll:
        W.wait_event(base_fc, None, None, timeout=25)
    assert exc_wn_poll.value.code == "TIMEOUT"

    # Case C: complete focus observation succeeds for both baseline and poll
    fw_state[0] = (win_421, True)
    taken = W.Baseline.take("focus-changed", "Editor")
    assert taken.focus == (42, 421)
    res_fc = W.wait_event(base_fc, None, None, timeout=100)
    assert res_fc["found"] is True and res_fc["focus"] == {"pid": 42, "window_id": "w-421"}


def test_review8_05_wait_element_checks_completeness_and_revalidates_after_node_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = C.Ctx(fmt="json")
    ctx.ns.save(
        Snapshot(
            snapshot_id="s1",
            created_at=1.0,
            app="Editor",
            pid=42,
            bundle_id="test.editor",
            window_id=420,
            refs={
                "e1": RefEntry(
                    pid=42,
                    window_id=420,
                    surface="window",
                    role="button",
                    raw_role="AXButton",
                    name="Submit",
                    unique=True,
                    token="tok-sub",
                    proc_start=100,
                )
            },
        )
    )

    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    pstart: list[int | None] = [100]
    walk_complete = [False]
    node_truncated = [False]
    flip_in_node_visible = [False]
    nv_calls = [0]

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    def spy_read_tree(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        node = UIElementNode(
            id="#0",
            role=Role.BUTTON,
            raw_role="AXButton",
            name="Submit",
            bounds=Bounds(x=10, y=10, w=80, h=30),
            truncated=node_truncated[0],
        )
        return node, SimpleNamespace(complete=walk_complete[0], tokens=["tok-sub"], count=1)

    def spy_node_visible(_m: Any, _node: UIElementNode, _entry: RefEntry) -> bool:
        nv_calls[0] += 1
        if flip_in_node_visible[0]:
            pstart[0] = 200  # generation changes during node_visible() window lookup!
        return True

    fake_ax = SimpleNamespace(
        allowed=_noop,
        _permitted=_const(True),
        process_start=get_pstart,
        running_apps=_const([editor]),
        app_by_pid=_const(editor),
        HAS_TOKENS=True,
        resolve=_const("submit-el"),
        read_tree=spy_read_tree,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "node_visible", spy_node_visible)
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Incomplete walk (walk.complete=False) does NOT satisfy predicate="enabled"
    walk_complete[0] = False
    node_truncated[0] = False
    with pytest.raises(CuopError) as exc_inc:
        W.wait(ctx, element="@s1:e1", predicate="enabled", timeout=25)
    assert exc_inc.value.code == "TIMEOUT"

    # 2) Truncated element node (tree.truncated=True) does NOT satisfy predicate="enabled"
    walk_complete[0] = True
    node_truncated[0] = True
    with pytest.raises(CuopError) as exc_trunc:
        W.wait(ctx, element="@s1:e1", predicate="enabled", timeout=25)
    assert exc_trunc.value.code == "TIMEOUT"

    # 3) Generation shift 100 -> 200 INSIDE node_visible() discards poll 1 (timeout=0 -> TIMEOUT; poll 2 -> STALE_REF)
    walk_complete[0] = True
    node_truncated[0] = False
    flip_in_node_visible[0] = True
    nv_calls[0] = 0
    pstart[0] = 100
    with pytest.raises(CuopError) as exc_nv0:
        W.wait(ctx, element="@s1:e1", predicate="visible", timeout=0)
    assert exc_nv0.value.code == "TIMEOUT" and nv_calls[0] == 1

    nv_calls[0] = 0
    pstart[0] = 100
    with pytest.raises(CuopError) as exc_nv_stale:
        W.wait(ctx, element="@s1:e1", predicate="visible", timeout=25)
    assert exc_nv_stale.value.code == "STALE_REF" and nv_calls[0] == 1

    # 4) Complete element read with stable generation succeeds cleanly
    flip_in_node_visible[0] = False
    pstart[0] = 100
    assert W.wait(ctx, element="@s1:e1", predicate="enabled", timeout=100)["found"] is True
    assert W.wait(ctx, element="@s1:e1", predicate="visible", timeout=100)["found"] is True


# ===========================================================================
# 14. Codex Code Review #9 Regression Tests (P2 #1-#4)
# ===========================================================================


def test_review9_01_transient_allowlist_denial_on_live_matching_generation_does_not_report_termination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    permitted = [False]  # simulates transient NSRunningApplication miss under CUOP_ALLOW_APPS
    pstart: list[int | None] = [100]

    def check_permitted(_pid: int) -> bool:
        return permitted[0]

    def check_allowed(pid: int) -> None:
        if not permitted[0]:
            raise CuopError("POLICY_DENIED", f"pid {pid} denied")

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    fake_ax = SimpleNamespace(
        running_apps=_const([]),
        app_by_pid=_const(None),
        _permitted=check_permitted,
        allowed=check_allowed,
        process_start=get_pstart,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Live matching generation (100 == 100) with temporary denial: reads stay fail-closed, NOT confirmed gone
    assert C.process_generation_state(fake_ax, 42, 100) == "denied"
    assert W._pid_still_valid(fake_ax, 42, 100) is False
    assert W._pid_confirmed_gone(fake_ax, 42, 100) is False

    base_term = W.Baseline(
        event="app-terminated",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    base_closed = W.Baseline(
        event="window-closed",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    base_surf = W.Baseline(
        event="surface-dismissed",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces={"sheet"},
        proc_start=100,
    )
    for base in (base_term, base_closed, base_surf):
        with pytest.raises(CuopError) as exc_to:
            W.wait_event(base, None, None, timeout=25)
        assert exc_to.value.code == "TIMEOUT"

    # 2) Once PID 42 actually changes generation (100 -> 200, reassigned to denied PID), termination is confirmed
    pstart[0] = 200
    assert W._pid_confirmed_gone(fake_ax, 42, 100) is True
    assert W.wait_event(base_term, None, None, timeout=100)["found"] is True
    res_closed = W.wait_event(base_closed, None, None, timeout=100)
    assert res_closed["found"] is True and res_closed["window"] == {"id": "w-420"}
    res_surf = W.wait_event(base_surf, None, None, timeout=100)
    assert res_surf["found"] is True and res_surf["surfaces"] == ["sheet"]


def test_review9_02_recovered_window_number_in_focus_still_requires_cg_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    fw = _FakeAXEl(attrs={"AXRole": "AXWindow"}, wid=420, owner_pid=42)
    app_el = _FakeAXEl(attrs={"AXFocusedWindow": fw}, owner_pid=42)
    cg_owners: dict[int, int] = {}
    wnum_seq: list[int | None] = [None, 420]
    wnum_idx = [0]

    def fake_attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if isinstance(el, _FakeAXEl) and name in el.attrs:
            return el.attrs[name], 0
        return None, -25212

    def fake_owner_checked(el: Any) -> tuple[int, int | None]:
        return (0, el.owner_pid) if isinstance(el, _FakeAXEl) else (-25204, None)

    def flaky_window_number(_el: Any) -> int | None:
        val = wnum_seq[wnum_idx[0] % len(wnum_seq)]
        wnum_idx[0] += 1
        return val

    monkeypatch.setattr(ax_mod, "AXUIElementCreateApplication", _const(app_el))
    monkeypatch.setattr(ax_mod, "attr_checked", fake_attr_checked)
    monkeypatch.setattr(ax_mod, "is_ax_element", lambda el: isinstance(el, _FakeAXEl))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    monkeypatch.setattr(ax_mod, "_owner_pid_checked", fake_owner_checked)
    monkeypatch.setattr(ax_mod, "window_number", flaky_window_number)
    monkeypatch.setattr(ax_mod, "_cg_owners", lambda: dict(cg_owners))
    monkeypatch.setattr(ax_mod, "frontmost_pid_checked", _const((42, True)))
    monkeypatch.setattr(ax_mod, "_permitted", _const(True))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) ax.verified_focused_window_checked retries window_number (None -> 420) and checks CG ownership
    cg_owners.clear()
    wnum_idx[0] = 0
    assert ax_mod.verified_focused_window_checked(42) == (None, False)

    wnum_idx[0] = 0
    assert W._focus_checked() == ((42, None), False)

    # 2) Direct _focus_checked defense-in-depth when verified_focused_window_checked returns (fw, True)
    #    and _focus_checked itself recovers 420 on its second window_number() call
    monkeypatch.setattr(ax_mod, "verified_focused_window_checked", _const((fw, True)))
    base_fc = W.Baseline(
        event="focus-changed",
        app="Editor",
        pid=42,
        windows={419},
        pids={42},
        focus=(42, 419),
        surfaces=set(),
        proc_start=100,
    )

    # Missing CG ownership -> ((42, None), False) and wait_event("focus-changed") times out
    cg_owners.clear()
    wnum_idx[0] = 0
    assert W._focus_checked() == ((42, None), False)
    with pytest.raises(CuopError) as exc_miss:
        W.wait_event(base_fc, None, None, timeout=25)
    assert exc_miss.value.code == "TIMEOUT"

    # Confirmed foreign CG owner {420: 99} -> ((42, None), True) (never returns foreign 420)
    cg_owners[420] = 99
    wnum_idx[0] = 0
    assert W._focus_checked() == ((42, None), True)
    with pytest.raises(CuopError) as exc_foreign:
        W.wait_event(base_fc, None, None, timeout=25)
    assert exc_foreign.value.code == "TIMEOUT"

    # Confirmed own CG owner {420: 42} -> ((42, 420), True) and wait_event("focus-changed") succeeds
    cg_owners[420] = 42
    wnum_idx[0] = 0
    assert W._focus_checked() == ((42, 420), True)
    wnum_idx[0] = 0
    res_fc = W.wait_event(base_fc, None, None, timeout=100)
    assert res_fc["found"] is True and res_fc["focus"] == {"pid": 42, "window_id": "w-420"}


def test_review9_03_window_dedup_updates_on_screen_when_duplicate_supplies_window_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    win_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXTitle": "Recovered",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=420,
        owner_pid=42,
    )
    cg_row = [{"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}]
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[win_el],
        focused=win_el,
        main=None,
        cg_all=cg_row,
        cg_onscreen=cg_row,
    )

    # First window_number call (AXWindows) returns None; second (AXFocusedWindow duplicate) recovers 420
    wnum_calls = [0]

    def recover_wnum(_el: Any) -> int | None:
        wnum_calls[0] += 1
        return None if wnum_calls[0] == 1 else 420

    monkeypatch.setattr(ax_mod, "window_number", recover_wnum)

    wins, ax_failed = ax_mod._app_windows_checked(42)
    assert ax_failed is False
    assert len(wins) == 1
    assert wins[0].id == 420
    assert wins[0].extra["cg_verified"] is True
    assert wins[0].on_screen is True
    assert wins[0].focused is True


def test_review9_04_transient_root_ownership_internal_error_retries_in_selector_and_text_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    _install_fake_walk(monkeypatch, ax_mod)

    ok_btn = _FakeAXEl(attrs={"AXRole": "AXButton", "AXTitle": "OK"}, actions=["AXPress"], owner_pid=42)
    root_el = _FakeAXEl(
        attrs={"AXRole": "AXWindow", "AXTitle": "Doc", "AXChildren": [ok_btn]},
        wid=420,
        owner_pid=42,
    )
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    win420 = SimpleNamespace(el=root_el, id=420, pid=42, title="Doc", subrole="AXStandardWindow", on_screen=True)

    fail_first_n = [1]
    root_pid_calls = [0]

    def flaky_get_pid(el: Any, _out: Any) -> tuple[int, int]:
        if el is root_el:
            root_pid_calls[0] += 1
            if root_pid_calls[0] <= fail_first_n[0]:
                return -25204, 0
        return (0, el.owner_pid) if isinstance(el, _FakeAXEl) and el.owner_pid is not None else (-25204, 0)

    monkeypatch.setattr(ax_mod, "AXUIElementGetPid", flaky_get_pid)
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(editor))
    monkeypatch.setattr(ax_mod, "pick_window", _const(win420))
    monkeypatch.setattr(ax_mod, "window_by_id", _const(win420))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "_permitted", _const(True))
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(C, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) selector_wait retries after Poll 1's transient root ownership INTERNAL error and succeeds on Poll 2
    scope = W.Scope(pid=42, window_id=420, app="Editor", proc_start=100)
    fail_first_n[0] = 1
    root_pid_calls[0] = 0
    res_sw = W.selector_wait(C.Ctx(), scope, "button:OK", gone=False, timeout_ms=200, then_snapshot=False)
    assert res_sw["matched_selector"] == "button:OK" and root_pid_calls[0] >= 2

    # 2) wait(text="OK", ...) also retries after Poll 1's INTERNAL error and succeeds on Poll 2
    fail_first_n[0] = 1
    root_pid_calls[0] = 0
    res_wt = W.wait(C.Ctx(), text="OK", count=1, app="Editor", timeout=200)
    assert res_wt["found"] is True and res_wt["count"] == 1 and root_pid_calls[0] >= 2

    # 3) selector_wait(gone=True) still times out if every poll fails with INTERNAL (never reports gone=True)
    fail_first_n[0] = 10_000
    root_pid_calls[0] = 0
    with pytest.raises(CuopError) as exc_gone:
        W.selector_wait(C.Ctx(), scope, "button:OK", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_gone.value.code == "TIMEOUT"
    assert exc_gone.value.details["last_error"]["code"] == "INTERNAL"


# ===========================================================================
# 15. Codex Code Review #10 Regression Tests (P2 #1-#3)
# ===========================================================================


def test_review10_01_failed_cg_onscreen_visibility_query_blocks_offspace_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    w420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Visible",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=420,
        owner_pid=42,
    )
    w421_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "OffSpace Focused",
            "AXPosition": (10, 20),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    row421 = {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_el, w421_el],
        focused=w421_el,
        main=w421_el,
        cg_all=[row420, row421],
        cg_onscreen=[row420],
    )
    onscreen_fails = [True]

    def spy_cg_info(opts: int, _rel: Any) -> Any:
        if opts & ax_mod.kCGWindowListOptionOnScreenOnly:
            return None if onscreen_fails[0] else [row420]
        return [row420, row421]

    monkeypatch.setattr(ax_mod, "cg_windows", ax_mod._ORIG_CG_WINDOWS)
    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", spy_cg_info)
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(C, "ax", _const(ax_mod))

    # 1) When on-screen CG query returns None: ax_failed=True, on_screen_known=False, no off-Space fallback
    wins, ax_failed = ax_mod._app_windows_checked(42)
    assert ax_failed is True and len(wins) == 2
    assert all(w.extra["on_screen_known"] is False for w in wins)
    assert ax_mod.pick_window(42, "Editor") is None

    with pytest.raises(CuopError) as exc_int:
        C._resolve_target("Editor", None, "window")
    assert exc_int.value.code == "INTERNAL" and exc_int.value.details["kind"] == "ax_read_error"

    # 2) Once on-screen CG query succeeds with w-420, pick_window selects visible w-420 over off-Space w-421
    onscreen_fails[0] = False
    wins_ok, failed_ok = ax_mod._app_windows_checked(42)
    assert failed_ok is False and all(w.extra["on_screen_known"] is True for w in wins_ok)
    picked = ax_mod.pick_window(42, "Editor")
    assert picked is not None and picked.id == 420 and picked.on_screen is True


def test_review10_02_simultaneous_proc_start_and_running_apps_omission_respects_all_pids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel_pids: list[int] = [1, 42, 99]

    def deny_allowed(pid: int) -> None:
        raise CuopError("POLICY_DENIED", f"pid {pid} denied")

    fake_ax = SimpleNamespace(
        all_pids=lambda: list(kernel_pids),
        running_apps=_const([]),
        app_by_pid=_const(None),
        _permitted=_const(False),
        allowed=deny_allowed,
        process_start=_const(None),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    base_term = W.Baseline(
        event="app-terminated",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    base_closed = W.Baseline(
        event="window-closed",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces=set(),
        proc_start=100,
    )
    base_surf = W.Baseline(
        event="surface-dismissed",
        app="Editor",
        pid=42,
        windows={420},
        pids={42},
        focus=(42, 420),
        surfaces={"sheet"},
        proc_start=100,
    )

    # 1) PID 42 still present in all_pids(): alive=True, confirmed_gone=False -> all 3 events time out
    assert C._pid_alive_state(fake_ax, 42) is True
    assert W._pid_confirmed_gone(fake_ax, 42, 100) is False
    for base in (base_term, base_closed, base_surf):
        with pytest.raises(CuopError) as exc_alive:
            W.wait_event(base, None, None, timeout=25)
        assert exc_alive.value.code == "TIMEOUT"

    # 2) Kernel query returns empty all_pids()=[]: alive=None, confirmed_gone=False -> all 3 events still time out
    kernel_pids.clear()
    assert C._pid_alive_state(fake_ax, 42) is None
    assert W._pid_confirmed_gone(fake_ax, 42, 100) is False
    for base in (base_term, base_closed, base_surf):
        with pytest.raises(CuopError) as exc_unk:
            W.wait_event(base, None, None, timeout=25)
        assert exc_unk.value.code == "TIMEOUT"

    # 3) Non-empty kernel list [1, 99] confirms PID 42 absent: alive=False, confirmed_gone=True -> all 3 succeed
    kernel_pids[:] = [1, 99]
    assert C._pid_alive_state(fake_ax, 42) is False
    assert W._pid_confirmed_gone(fake_ax, 42, 100) is True
    assert W.wait_event(base_term, None, None, timeout=100)["found"] is True
    res_closed = W.wait_event(base_closed, None, None, timeout=100)
    assert res_closed["found"] is True and res_closed["window"] == {"id": "w-420"}
    res_surf = W.wait_event(base_surf, None, None, timeout=100)
    assert res_surf["found"] is True and res_surf["surfaces"] == ["sheet"]


def test_review10_03_selector_wait_gone_succeeds_after_confirmed_exit_under_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pstart: list[int | None] = [100]
    kernel_pids: list[int] = [1, 42, 99]
    read_calls = [0]

    def deny_allowed(pid: int) -> None:
        raise CuopError("POLICY_DENIED", f"pid {pid} denied")

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    def spy_read_tree(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        read_calls[0] += 1
        raise AssertionError("read_tree must not be called for denied PID")

    fake_ax = SimpleNamespace(
        all_pids=lambda: list(kernel_pids),
        running_apps=_const([]),
        app_by_pid=_const(None),
        _permitted=_const(False),
        allowed=deny_allowed,
        process_start=get_pstart,
        read_tree=spy_read_tree,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    scope = W.Scope(pid=42, window_id=420, app="Editor", proc_start=100)

    # 1) Still alive (matching generation 100) under transient POLICY_DENIED -> times out (no false gone)
    pstart[0] = 100
    kernel_pids[:] = [1, 42, 99]
    with pytest.raises(CuopError) as exc_live1:
        W.selector_wait(C.Ctx(), scope, "button:Busy", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_live1.value.code == "TIMEOUT"
    assert exc_live1.value.details["last_error"]["code"] == "POLICY_DENIED"
    assert read_calls[0] == 0

    # 2) Still alive in kernel all_pids() with process_start=None under POLICY_DENIED -> still times out
    pstart[0] = None
    kernel_pids[:] = [1, 42, 99]
    with pytest.raises(CuopError) as exc_live2:
        W.selector_wait(C.Ctx(), scope, "button:Busy", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_live2.value.code == "TIMEOUT"
    assert exc_live2.value.details["last_error"]["code"] == "POLICY_DENIED"
    assert read_calls[0] == 0

    # 3) Confirmed exit (pstart=None, kernel all_pids=[1, 99]): Scope.element() still denies, gone=True succeeds
    pstart[0] = None
    kernel_pids[:] = [1, 99]
    with pytest.raises(CuopError) as exc_el:
        scope.element()
    assert exc_el.value.code == "POLICY_DENIED"

    res_gone = W.selector_wait(C.Ctx(), scope, "button:Busy", gone=True, timeout_ms=100, then_snapshot=False)
    assert res_gone["gone"] is True and res_gone["target_absent"] is True
    assert read_calls[0] == 0

    # 4) When gone=False, POLICY_DENIED after exit still times out (never succeeds)
    with pytest.raises(CuopError) as exc_appear:
        W.selector_wait(C.Ctx(), scope, "button:Busy", gone=False, timeout_ms=25, then_snapshot=False)
    assert exc_appear.value.code == "TIMEOUT"
    assert exc_appear.value.details["last_error"]["code"] == "POLICY_DENIED"
    assert read_calls[0] == 0


# ===========================================================================
# 16. Codex Code Review #11 Regression Tests (P2 #1-#3)
# ===========================================================================


def test_review11_01_scope_of_preserves_pick_window_checked_errors_and_blocks_app_wide_expansion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    accessory = SimpleNamespace(name="Helper", pid=43, bundle_id="test.helper", policy=1)
    win420 = SimpleNamespace(el="win-420", id=420, pid=42, title="Doc", subrole="AXStandardWindow", on_screen=True)

    pick_result: list[tuple[Any, bool]] = [(None, True)]
    front_app: list[Any] = [editor]

    def orig_pick_window(_pid: int, _name: str) -> Any:
        return pick_result[0][0]

    def orig_app_windows(_pid: int) -> list[Any]:
        return []

    def spy_pick_checked(_pid: int, _name: str) -> tuple[Any, bool]:
        return pick_result[0]

    def get_app_by_pid(pid: int) -> Any:
        return editor if pid == 42 else (accessory if pid == 43 else None)

    fake_ax = SimpleNamespace(
        find_app=lambda q: editor if q == "Editor" else accessory,  # pyright: ignore[reportUnknownLambdaType]
        app_by_pid=get_app_by_pid,
        frontmost_pid=lambda: front_app[0].pid,
        pick_window=orig_pick_window,
        _ORIG_PICK_WINDOW=orig_pick_window,
        app_windows=orig_app_windows,
        _ORIG_APP_WINDOWS=orig_app_windows,
        _pick_window_checked=spy_pick_checked,
        allowed=_noop,
        process_start=_const(100),
    )
    monkeypatch.setattr(W, "ax", _const(fake_ax))

    # 1) When _pick_window_checked returns (None, True) (e.g. failed CG on-screen query):
    #    both named-app and frontmost scope_of raise INTERNAL (ax_read_error), never expanding to window_id=None
    pick_result[0] = (None, True)
    front_app[0] = editor
    with pytest.raises(CuopError) as exc_app:
        W.scope_of(C.Ctx(), "wait", {"app": "Editor"})
    assert exc_app.value.code == "INTERNAL" and exc_app.value.details["kind"] == "ax_read_error"

    with pytest.raises(CuopError) as exc_fm:
        W.scope_of(C.Ctx(), "wait", {})
    assert exc_fm.value.code == "INTERNAL" and exc_fm.value.details["kind"] == "ax_read_error"

    front_app[0] = accessory
    with pytest.raises(CuopError) as exc_acc_err:
        W.scope_of(C.Ctx(), "wait", {})
    assert exc_acc_err.value.code == "INTERNAL" and exc_acc_err.value.details["kind"] == "ax_read_error"

    # 2) Clean no-window state (None, False): regular frontmost app (policy==0) raises WINDOW_NOT_FOUND,
    #    while background accessory app (policy!=0) still returns app-wide Scope(window_id=None)
    pick_result[0] = (None, False)
    front_app[0] = editor
    with pytest.raises(CuopError) as exc_nf:
        W.scope_of(C.Ctx(), "wait", {})
    assert exc_nf.value.code == "WINDOW_NOT_FOUND"

    front_app[0] = accessory
    acc_scope = W.scope_of(C.Ctx(), "wait", {})
    assert acc_scope.pid == 43 and acc_scope.window_id is None

    # 3) Healthy window selection returns the pinned window_id
    pick_result[0] = (win420, False)
    front_app[0] = editor
    assert W.scope_of(C.Ctx(), "wait", {"app": "Editor"}).window_id == 420
    assert W.scope_of(C.Ctx(), "wait", {}).window_id == 420


def test_review11_02_unscoped_app_terminated_respects_pid_alive_state_and_all_pids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel_pids: list[int] = [1, 42, 99]

    fake_ax = SimpleNamespace(
        all_pids=lambda: list(kernel_pids),
        running_apps=_const([]),  # omits PID 42
        app_by_pid=_const(None),
        _permitted=_const(True),
        allowed=_noop,
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)

    base = W.Baseline(
        event="app-terminated",
        app=None,
        pid=None,
        windows=set(),
        pids={42},
        focus=(None, None),
        surfaces=set(),
        proc_start=None,
    )

    # 1) While PID 42 remains in all_pids(), unscoped app-terminated times out (no false termination)
    kernel_pids[:] = [1, 42, 99]
    with pytest.raises(CuopError) as exc_alive:
        W.wait_event(base, None, None, timeout=25)
    assert exc_alive.value.code == "TIMEOUT"

    # 2) When kernel query fails (all_pids() == []), still times out
    kernel_pids.clear()
    with pytest.raises(CuopError) as exc_unk:
        W.wait_event(base, None, None, timeout=25)
    assert exc_unk.value.code == "TIMEOUT"

    # 3) Once non-empty all_pids() confirms PID 42 is absent, unscoped app-terminated succeeds
    kernel_pids[:] = [1, 99]
    assert W.wait_event(base, None, None, timeout=100)["found"] is True


def test_review11_03_cli_snapshot_wait_for_gone_returns_target_absent_without_calling_snapshot_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    win420 = SimpleNamespace(
        el="win-420",
        id=420,
        pid=42,
        title="Doc",
        subrole="AXStandardWindow",
        minimized=False,
        focused=True,
        on_screen=True,
    )
    busy_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Doc",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Busy", ref=True)],
    )
    done_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Doc",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Done", ref=True)],
    )

    alive = [True]
    permitted = [True]
    pstart: list[int | None] = [100]
    kernel_pids: list[int] = [1, 42, 99]
    mode = ["exit_on_poll1"]
    poll_count = [0]
    pinned_calls = [0]
    orig_snapshot_pinned = C.snapshot_pinned

    def check_permitted(_pid: int) -> bool:
        return permitted[0]

    def check_allowed(pid: int) -> None:
        if not permitted[0]:
            raise CuopError("POLICY_DENIED", f"pid {pid} denied")

    def get_pstart(_pid: int) -> int | None:
        return pstart[0]

    def spy_read_tree(_el: Any, **_: Any) -> tuple[UIElementNode, Any]:
        poll_count[0] += 1
        if mode[0] == "exit_on_poll1":
            # After poll 1 sees Busy, PID 42 exits and allowlist lookup starts denying PID 42
            alive[0] = False
            permitted[0] = False
            pstart[0] = None
            kernel_pids[:] = [1, 99]
            return busy_tree, SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2)
        if poll_count[0] == 1:
            return busy_tree, SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2)
        return done_tree, SimpleNamespace(complete=True, tokens=["t0", "t2"], count=2)

    def spy_snapshot_pinned(*args: Any, **kwargs: Any) -> dict[str, Any]:
        pinned_calls[0] += 1
        return orig_snapshot_pinned(*args, **kwargs)

    fake_ax = SimpleNamespace(
        find_app=_const(editor),
        app_by_pid=lambda pid: editor if (alive[0] and pid == 42) else None,  # pyright: ignore[reportUnknownLambdaType]
        running_apps=lambda: [editor] if alive[0] else [],
        all_pids=lambda: list(kernel_pids),
        pick_window=_const(win420),
        window_by_id=_const(win420),
        read_tree=spy_read_tree,
        allowed=check_allowed,
        _permitted=check_permitted,
        process_start=get_pstart,
        renderer=_const(None),
        is_frontmost=_const(True),
        AXUIElementCreateApplication=_const("app-42"),
    )
    monkeypatch.setattr(C, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "ax", _const(fake_ax))
    monkeypatch.setattr(W, "POLL", 0.005)
    monkeypatch.setattr(C, "snapshot_pinned", spy_snapshot_pinned)

    # 1) Under allowlist, PID 42 exits during --wait-for-gone -> returns target_absent=True without snapshot_pinned
    env_abs, rc_abs = cli.dispatch(
        "snapshot",
        C.Ctx(fmt="json"),
        {"app": "Editor"},
        {"wait_for_gone": "button:Busy", "wait_timeout": 200},
    )
    assert rc_abs == 0 and env_abs["ok"] is True
    assert env_abs["data"]["gone"] is True
    assert env_abs["data"]["target_absent"] is True
    assert env_abs["data"]["matched_selector"] == "button:Busy"
    assert pinned_calls[0] == 0

    # 2) Normal --wait-for-gone where Busy vanishes in a live window still calls snapshot_pinned and merges gone=True
    mode[0] = "vanish_in_live_window"
    alive[0] = True
    permitted[0] = True
    pstart[0] = 100
    kernel_pids[:] = [1, 42, 99]
    poll_count[0] = 0
    pinned_calls[0] = 0

    env_live, rc_live = cli.dispatch(
        "snapshot",
        C.Ctx(fmt="json"),
        {"app": "Editor"},
        {"wait_for_gone": "button:Busy", "wait_timeout": 200},
    )
    assert rc_live == 0 and env_live["ok"] is True
    assert env_live["data"]["gone"] is True
    assert "target_absent" not in env_live["data"]
    assert env_live["data"]["window"] == {"id": "w-420", "title": "Doc"}
    assert env_live["data"]["tree"]["children"][0]["name"] == "Done"
    assert pinned_calls[0] == 1


# ===========================================================================
# 17. Codex Code Review #12 Regression Tests (Final P2 #1)
# ===========================================================================


def test_review12_01_failed_cg_ownership_and_unknown_hidden_propagate_uncertainty_to_scope_and_resolve_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    w420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Accessory OffSpace",
            "AXPosition": (10, 20),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=420,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    accessory = SimpleNamespace(name="Accessory", pid=42, bundle_id="test.accessory", policy=1)

    ax_wins_box: list[list[Any]] = [[w420_el]]
    cg_all_fails = [True]
    hidden_state: list[bool | None] = [False]

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=ax_wins_box[0],
        focused=None,
        main=None,
        cg_all=[row420],
        cg_onscreen=[],
    )

    def spy_cg_info(opts: int, _rel: Any) -> Any:
        if opts & ax_mod.kCGWindowListOptionOnScreenOnly:
            return []
        return None if cg_all_fails[0] else [row420]

    def get_hidden(_pid: int) -> bool | None:
        return hidden_state[0]

    monkeypatch.setattr(ax_mod, "cg_windows", ax_mod._ORIG_CG_WINDOWS)
    monkeypatch.setattr(ax_mod, "_cg_owners", ax_mod._ORIG_CG_OWNERS)
    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", spy_cg_info)
    monkeypatch.setattr(ax_mod, "is_hidden", get_hidden)
    monkeypatch.setattr(ax_mod, "find_app", _const(accessory))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(accessory))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(C, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "ax", _const(ax_mod))

    # 1) Failed CG ownership query (OptionAll -> None): propagates uncertainty even for policy=1 accessory app
    cg_all_fails[0] = True
    hidden_state[0] = False
    assert ax_mod._cg_owners_checked() == ({}, False)
    wins_cg_err, failed_cg_err = ax_mod._app_windows_checked(42)
    assert failed_cg_err is True and len(wins_cg_err) == 1
    assert ax_mod._pick_window_checked(42, "Accessory") == (None, True)

    with pytest.raises(CuopError) as exc_scope_cg:
        W.scope_of(C.Ctx(), "wait", {"app": "Accessory"})
    assert exc_scope_cg.value.code == "INTERNAL" and exc_scope_cg.value.details["kind"] == "ax_read_error"

    with pytest.raises(CuopError) as exc_res_cg:
        C._resolve_target("Accessory", None, "window")
    assert exc_res_cg.value.code == "INTERNAL" and exc_res_cg.value.details["kind"] == "ax_read_error"

    # Healthy CG query selects off-Space window w-420 cleanly
    cg_all_fails[0] = False
    assert ax_mod._cg_owners_checked() == ({420: 42}, True)
    assert W.scope_of(C.Ctx(), "wait", {"app": "Accessory"}).window_id == 420

    # 2) Unknown AXHidden (is_hidden -> None) with candidate off-Space window propagates uncertainty
    hidden_state[0] = None
    wins_ok, failed_ok = ax_mod._app_windows_checked(42)
    assert failed_ok is False and len(wins_ok) == 1
    assert ax_mod._pick_from_windows_checked(wins_ok, 42, "Accessory") == (None, True)
    assert ax_mod._pick_window_checked(42, "Accessory") == (None, True)

    with pytest.raises(CuopError) as exc_scope_hid:
        W.scope_of(C.Ctx(), "wait", {"app": "Accessory"})
    assert exc_scope_hid.value.code == "INTERNAL" and exc_scope_hid.value.details["kind"] == "ax_read_error"

    with pytest.raises(CuopError) as exc_res_hid:
        C._resolve_target("Accessory", None, "window")
    assert exc_res_hid.value.code == "INTERNAL" and exc_res_hid.value.details["kind"] == "ax_read_error"

    # Also covers alert surface resolution via scanned_wins -> _pick_from_windows_checked
    with pytest.raises(CuopError) as exc_alert_hid:
        C._resolve_target("Accessory", None, "alert")
    assert exc_alert_hid.value.code == "INTERNAL" and exc_alert_hid.value.details["kind"] == "ax_read_error"

    # 3) Contrast: confirmed hidden (is_hidden -> True) cleanly returns (None, False)
    hidden_state[0] = True
    assert ax_mod._pick_from_windows_checked(wins_ok, 42, "Accessory") == (None, False)

    # 4) Contrast: truly windowless accessory app (wins == [], is_hidden -> None) still resolves app-wide cleanly
    ax_wins_box[0].clear()
    hidden_state[0] = None
    assert ax_mod._pick_from_windows_checked([], 42, "Accessory") == (None, False)
    assert ax_mod._pick_window_checked(42, "Accessory") == (None, False)

    acc_scope = W.scope_of(C.Ctx(), "wait", {"app": "Accessory"})
    assert acc_scope.pid == 42 and acc_scope.window_id is None
    acc_tgt = C._resolve_target("Accessory", None, "window")
    assert acc_tgt.app.pid == 42 and acc_tgt.window is None


# ===========================================================================
# 18. Codex Code Review #13 Regression Tests (P2 #1)
# ===========================================================================


def test_review13_01_missing_ax_window_number_blocks_offspace_and_accessory_app_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    w420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Visible",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=None,  # temporarily missing window_number()
        owner_pid=42,
    )
    w421_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "OffSpace",
            "AXPosition": (10, 20),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    row421 = {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    accessory = SimpleNamespace(name="Accessory", pid=42, bundle_id="test.accessory", policy=1)

    # 1) Visible w-420 loses window_number() (-> None) while off-Space w-421 exists:
    #    must propagate uncertainty (ax_failed=True, on_screen_known=False) and never fall back to w-421
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_el, w421_el],
        focused=w421_el,
        main=w421_el,
        cg_all=[row420, row421],
        cg_onscreen=[row420],
    )
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(C, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "ax", _const(ax_mod))

    wins, ax_failed = ax_mod._app_windows_checked(42)
    assert ax_failed is True and len(wins) == 2
    assert all(w.extra["on_screen_known"] is False for w in wins)
    assert ax_mod._pick_window_checked(42, "Editor") == (None, True)

    with pytest.raises(CuopError) as exc_scope_ed:
        W.scope_of(C.Ctx(), "wait", {"app": "Editor"})
    assert exc_scope_ed.value.code == "INTERNAL" and exc_scope_ed.value.details["kind"] == "ax_read_error"

    with pytest.raises(CuopError) as exc_res_ed:
        C._resolve_target("Editor", None, "window")
    assert exc_res_ed.value.code == "INTERNAL" and exc_res_ed.value.details["kind"] == "ax_read_error"

    # Once window_number(w_420) recovers 420, pick_window selects visible w-420 cleanly
    w420_el.wid = 420
    picked = ax_mod.pick_window(42, "Editor")
    assert picked is not None and picked.id == 420 and picked.on_screen is True

    # 2) Solo window on accessory app (policy=1) loses window_number() (-> None), even with cg_onscreen=[]:
    #    both scope_of and _resolve_target raise INTERNAL instead of falling back to the entire app element
    w420_el.wid = None
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_el],
        focused=None,
        main=None,
        cg_all=[row420],
        cg_onscreen=[],
    )
    monkeypatch.setattr(ax_mod, "find_app", _const(accessory))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(accessory))

    assert ax_mod._pick_window_checked(42, "Accessory") == (None, True)
    with pytest.raises(CuopError) as exc_scope_acc:
        W.scope_of(C.Ctx(), "wait", {"app": "Accessory"})
    assert exc_scope_acc.value.code == "INTERNAL" and exc_scope_acc.value.details["kind"] == "ax_read_error"

    with pytest.raises(CuopError) as exc_res_acc:
        C._resolve_target("Accessory", None, "window")
    assert exc_res_acc.value.code == "INTERNAL" and exc_res_acc.value.details["kind"] == "ax_read_error"


# ===========================================================================
# 19. Codex Code Review #14 Regression Tests (P2 #1)
# ===========================================================================


def test_review14_01_two_visible_windows_uncertainty_and_minimized_conflicts_block_wrong_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    # 1) Two visible on-screen windows (420 focused, 421 unfocused) where window_number(420) temporarily returns None
    w420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Focused Visible",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=None,
        owner_pid=42,
    )
    w421_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Other Visible",
            "AXPosition": (50, 50),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    row421 = {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_el, w421_el],
        focused=w420_el,
        main=w420_el,
        cg_all=[row420, row421],
        cg_onscreen=[row420, row421],
    )
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(C, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "ax", _const(ax_mod))

    wins, ax_failed = ax_mod._app_windows_checked(42)
    assert ax_failed is True and len(wins) == 2
    assert all(w.extra["on_screen_known"] is False for w in wins)
    assert ax_mod._pick_window_checked(42, "Editor") == (None, True)

    with pytest.raises(CuopError) as exc_scope:
        W.scope_of(C.Ctx(), "wait", {"app": "Editor"})
    assert exc_scope.value.code == "INTERNAL" and exc_scope.value.details["kind"] == "ax_read_error"

    with pytest.raises(CuopError) as exc_res:
        C._resolve_target("Editor", None, "window")
    assert exc_res.value.code == "INTERNAL" and exc_res.value.details["kind"] == "ax_read_error"

    # Once window_number(420) recovers 420, _pick_window_checked selects focused visible w-420 cleanly
    w420_el.wid = 420
    picked, err = ax_mod._pick_window_checked(42, "Editor")
    assert err is False and picked is not None and picked.id == 420 and picked.focused is True

    # 2) Minimized conflict / unknown minimized on one of two visible windows blocks picking the other visible window
    vis_conflict = ax_mod.Window(
        el=w420_el,
        id=420,
        title="Focused",
        pid=42,
        bounds=_DEFAULT_WIN_BOUNDS,
        minimized=True,
        focused=True,
        on_screen=True,
        subrole="AXStandardWindow",
        extra={
            "attrs_ok": False,
            "minimized_known": False,
            "minimized_conflict": True,
            "cg_verified": True,
            "on_screen_known": True,
        },
    )
    vis_unknown_min = ax_mod.Window(
        el=w420_el,
        id=420,
        title="Focused",
        pid=42,
        bounds=_DEFAULT_WIN_BOUNDS,
        minimized=False,
        focused=True,
        on_screen=True,
        subrole="AXStandardWindow",
        extra={
            "attrs_ok": True,
            "minimized_known": False,
            "minimized_conflict": False,
            "cg_verified": True,
            "on_screen_known": True,
        },
    )
    vis_clean = ax_mod.Window(
        el=w421_el,
        id=421,
        title="Other",
        pid=42,
        bounds=_DEFAULT_WIN_BOUNDS,
        minimized=False,
        focused=False,
        on_screen=True,
        subrole="AXStandardWindow",
        extra={
            "attrs_ok": True,
            "minimized_known": True,
            "minimized_conflict": False,
            "cg_verified": True,
            "on_screen_known": True,
        },
    )
    assert ax_mod._pick_from_windows_checked([vis_conflict, vis_clean], 42, "Editor") == (None, True)
    assert ax_mod._pick_from_windows_checked([vis_unknown_min, vis_clean], 42, "Editor") == (None, True)

    # 3) Minimized conflict on one of two off-Space windows blocks picking the other off-Space window
    off_conflict = ax_mod.Window(
        el=w420_el,
        id=420,
        title="Off Conflict",
        pid=42,
        bounds=_DEFAULT_OFF_BOUNDS,
        minimized=True,
        focused=True,
        on_screen=False,
        subrole="AXStandardWindow",
        extra={
            "attrs_ok": False,
            "minimized_known": False,
            "minimized_conflict": True,
            "cg_verified": True,
            "on_screen_known": True,
        },
    )
    off_clean = ax_mod.Window(
        el=w421_el,
        id=421,
        title="Off Clean",
        pid=42,
        bounds=_DEFAULT_OFF_BOUNDS,
        minimized=False,
        focused=False,
        on_screen=False,
        subrole="AXStandardWindow",
        extra={
            "attrs_ok": True,
            "minimized_known": True,
            "minimized_conflict": False,
            "cg_verified": True,
            "on_screen_known": True,
        },
    )
    assert ax_mod._pick_from_windows_checked([off_conflict, off_clean], 42, "Editor") == (None, True)


# ===========================================================================
# 20. Codex Code Review #15 Regression Tests (P2 #1)
# ===========================================================================


def test_review15_01_transient_minimized_error_blocks_wrong_offspace_and_dialog_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    err_25204 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)

    w420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Focused OffSpace",
            "AXPosition": (10, 20),
            "AXSize": (800, 600),
            "AXMinimized": err_25204,
        },
        wid=420,
        owner_pid=42,
    )
    w421_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Unfocused OffSpace",
            "AXPosition": (30, 40),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    row421 = {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    ready_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Focused OffSpace",
        children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="Ready", ref=True)],
    )

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_el, w421_el],
        focused=w420_el,
        main=w420_el,
        cg_all=[row420, row421],
        cg_onscreen=[],
    )
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(
        ax_mod,
        "read_tree",
        _const((ready_tree, SimpleNamespace(complete=True, tokens=["t0", "t1"], count=2))),
    )
    monkeypatch.setattr(C, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "ax", _const(ax_mod))
    monkeypatch.setattr(W, "POLL", 0.005)

    # 1) Two off-Space windows where focused w-420 has AXMinimized=-25204:
    #    must mark transient_err=True, ax_failed=True, and never select unfocused w-421
    wins, ax_failed = ax_mod._app_windows_checked(42)
    assert ax_failed is True and len(wins) == 2
    w420_win = next(w for w in wins if w.id == 420)
    assert w420_win.extra["transient_err"] is True
    assert ax_mod._pick_window_checked(42, "Editor") == (None, True)

    with pytest.raises(CuopError) as exc_scope:
        W.scope_of(C.Ctx(), "wait", {"app": "Editor"})
    assert exc_scope.value.code == "INTERNAL" and exc_scope.value.details["kind"] == "ax_read_error"

    with pytest.raises(CuopError) as exc_res:
        C._resolve_target("Editor", None, "window")
    assert exc_res.value.code == "INTERNAL" and exc_res.value.details["kind"] == "ax_read_error"

    # selector_wait(gone=True) on w-420 does NOT falsely report gone=True during transient AXMinimized=-25204
    scope420 = W.Scope(pid=42, window_id=420, app="Editor", proc_start=100)
    with pytest.raises(CuopError) as exc_gone:
        W.selector_wait(C.Ctx(), scope420, "button:Ready", gone=True, timeout_ms=25, then_snapshot=False)
    assert exc_gone.value.code == "TIMEOUT"

    # Once AXMinimized on w-420 recovers to False, _pick_window_checked cleanly selects focused w-420
    w420_el.attrs["AXMinimized"] = False
    picked, err = ax_mod._pick_window_checked(42, "Editor")
    assert err is False and picked is not None and picked.id == 420 and picked.focused is True

    # 2) Same-window duplicate recovery: AXWindows sees AXMinimized=-25204 on w-420,
    #    then AXFocusedWindow duplicate sees clean AXMinimized=False -> transient_err clears and w-420 is picked
    w420_calls = [0]

    def recover_copy_multi(
        el: Any, attr_names: tuple[str, ...], _flags: int, _out: Any
    ) -> tuple[int, list[Any] | None]:
        assert isinstance(el, _FakeAXEl)
        if el is w420_el:
            w420_calls[0] += 1
            mini_val: Any = err_25204 if w420_calls[0] == 1 else False
            return 0, [mini_val if name == "AXMinimized" else el.attrs.get(name) for name in attr_names]
        return 0, [el.attrs.get(name) for name in attr_names]

    monkeypatch.setattr(ax_mod, "AXUIElementCopyMultipleAttributeValues", recover_copy_multi)
    wins_rec, failed_rec = ax_mod._app_windows_checked(42)
    assert failed_rec is False and w420_calls[0] >= 2
    rec_420 = next(w for w in wins_rec if w.id == 420)
    assert rec_420.extra["transient_err"] is False and rec_420.extra["minimized_known"] is True

    w420_calls[0] = 0
    picked_rec, err_rec = ax_mod._pick_window_checked(42, "Editor")
    assert err_rec is False and picked_rec is not None and picked_rec.id == 420 and picked_rec.focused is True

    # 3) Alert resolution checks scanned_ax_err BEFORE picking an otherwise valid dialog window
    dlg421_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXDialog",
            "AXTitle": "Save Dialog",
            "AXPosition": (30, 40),
            "AXSize": (400, 200),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    w420_el.attrs["AXMinimized"] = err_25204
    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_el, dlg421_el],
        focused=dlg421_el,
        main=w420_el,
        cg_all=[row420, row421],
        cg_onscreen=[row421],
    )
    with pytest.raises(CuopError) as exc_alert:
        C._resolve_target("Editor", None, "alert")
    assert exc_alert.value.code == "INTERNAL" and exc_alert.value.details["kind"] == "ax_read_error"

    # Once transient error clears on w-420, alert resolution cleanly picks dlg421_el
    w420_el.attrs["AXMinimized"] = False
    alert_tgt = C._resolve_target("Editor", None, "alert")
    assert alert_tgt.el is dlg421_el and alert_tgt.window is not None and alert_tgt.window.id == 421


# ===========================================================================
# 21. Codex Code Review #16 Regression Tests (P2 #1-#3)
# ===========================================================================


def test_review16_01_duplicate_recovery_refreshes_subrole_and_title(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    err_25204 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)

    dlg420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXDialog",
            "AXTitle": "Save Alert",
            "AXPosition": (10, 20),
            "AXSize": (400, 200),
            "AXMinimized": False,
        },
        wid=420,
        owner_pid=42,
    )
    dlg421_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXDialog",
            "AXTitle": "Background Alert",
            "AXPosition": (60, 80),
            "AXSize": (400, 200),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    row421 = {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[dlg420_el, dlg421_el],
        focused=dlg420_el,
        main=None,
        cg_all=[row420, row421],
        cg_onscreen=[row420, row421],
    )
    dlg420_calls = [0]

    def recover_subrole_and_title(
        el: Any, attr_names: tuple[str, ...], _flags: int, _out: Any
    ) -> tuple[int, list[Any] | None]:
        assert isinstance(el, _FakeAXEl)
        if el is dlg420_el:
            dlg420_calls[0] += 1
            if dlg420_calls[0] == 1:
                return 0, [err_25204 if name in ("AXSubrole", "AXTitle") else el.attrs.get(name) for name in attr_names]
        return 0, [el.attrs.get(name) for name in attr_names]

    monkeypatch.setattr(ax_mod, "AXUIElementCopyMultipleAttributeValues", recover_subrole_and_title)
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(C, "ax", _const(ax_mod))

    wins, ax_failed = ax_mod._app_windows_checked(42)
    assert ax_failed is False and dlg420_calls[0] == 2
    win420 = next(w for w in wins if w.id == 420)
    assert win420.extra["transient_err"] is False
    assert win420.subrole == "AXDialog" and win420.title == "Save Alert"

    dlg420_calls[0] = 0
    alert_tgt = C._resolve_target("Editor", None, "alert")
    assert alert_tgt.el is dlg420_el and alert_tgt.window is not None and alert_tgt.window.id == 420


def test_review16_02_transient_error_in_later_duplicate_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    err_25204 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25204)
    err_25205 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25205)

    w420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "OffSpace 420",
            "AXPosition": (10, 20),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=420,
        owner_pid=42,
    )
    w421_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "OffSpace 421",
            "AXPosition": (30, 40),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    row421 = {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_el, w421_el],
        focused=w420_el,
        main=None,
        cg_all=[row420, row421],
        cg_onscreen=[],
    )
    w420_calls = [0]

    def later_dup_err(el: Any, attr_names: tuple[str, ...], _flags: int, _out: Any) -> tuple[int, list[Any] | None]:
        assert isinstance(el, _FakeAXEl)
        if el is w420_el:
            w420_calls[0] += 1
            if w420_calls[0] == 1:
                # First pass (AXWindows): AXMinimized unsupported (-25205) -> minimized_known=False, transient_err=False
                return 0, [err_25205 if name == "AXMinimized" else el.attrs.get(name) for name in attr_names]
            # Second pass (AXFocusedWindow duplicate): AXMinimized=False but AXPosition=-25204 -> win_err=True!
            return 0, [err_25204 if name == "AXPosition" else el.attrs.get(name) for name in attr_names]
        return 0, [el.attrs.get(name) for name in attr_names]

    monkeypatch.setattr(ax_mod, "AXUIElementCopyMultipleAttributeValues", later_dup_err)
    monkeypatch.setattr(ax_mod, "is_hidden", _const(False))

    wins, ax_failed = ax_mod._app_windows_checked(42)
    assert ax_failed is True and w420_calls[0] == 2
    win420 = next(w for w in wins if w.id == 420)
    assert win420.extra["transient_err"] is True

    w420_calls[0] = 0
    assert ax_mod._pick_window_checked(42, "Editor") == (None, True)


def test_review16_03_alert_selection_rejects_minimized_conflict_and_onscreen_uncertainty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    err_25205 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25205)

    dlg420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXDialog",
            "AXTitle": "Conflicting Dialog",
            "AXPosition": (10, 20),
            "AXSize": (400, 200),
            "AXMinimized": False,
        },
        wid=420,
        owner_pid=42,
    )
    dlg421_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXDialog",
            "AXTitle": "Other Dialog",
            "AXPosition": (60, 80),
            "AXSize": (400, 200),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    row421 = {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[dlg420_el, dlg421_el],
        focused=dlg420_el,
        main=None,
        cg_all=[row420, row421],
        cg_onscreen=[row420, row421],
    )
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(C, "ax", _const(ax_mod))

    # 1) Contradictory AXMinimized (False in AXWindows, True in AXFocusedWindow) -> minimized_conflict=True -> INTERNAL
    dlg420_calls = [0]

    def conflict_mini(el: Any, attr_names: tuple[str, ...], _flags: int, _out: Any) -> tuple[int, list[Any] | None]:
        assert isinstance(el, _FakeAXEl)
        if el is dlg420_el:
            dlg420_calls[0] += 1
            mini_val = False if dlg420_calls[0] == 1 else True
            return 0, [mini_val if name == "AXMinimized" else el.attrs.get(name) for name in attr_names]
        return 0, [el.attrs.get(name) for name in attr_names]

    monkeypatch.setattr(ax_mod, "AXUIElementCopyMultipleAttributeValues", conflict_mini)
    with pytest.raises(CuopError) as exc_conf:
        C._resolve_target("Editor", None, "alert")
    assert exc_conf.value.code == "INTERNAL" and exc_conf.value.details["kind"] == "ax_read_error"

    # 2) On-screen dialog 420 with unknown AXMinimized (-25205 -> minimized_known=False) -> INTERNAL (never picks 421)
    def unknown_mini(el: Any, attr_names: tuple[str, ...], _flags: int, _out: Any) -> tuple[int, list[Any] | None]:
        assert isinstance(el, _FakeAXEl)
        if el is dlg420_el:
            return 0, [err_25205 if name == "AXMinimized" else el.attrs.get(name) for name in attr_names]
        return 0, [el.attrs.get(name) for name in attr_names]

    monkeypatch.setattr(ax_mod, "AXUIElementCopyMultipleAttributeValues", unknown_mini)
    with pytest.raises(CuopError) as exc_unk:
        C._resolve_target("Editor", None, "alert")
    assert exc_unk.value.code == "INTERNAL" and exc_unk.value.details["kind"] == "ax_read_error"


# ===========================================================================
# 22. Codex Code Review #17 Regression Tests (P2 #1-#2)
# ===========================================================================


def test_review17_01_alert_selection_rejects_focused_offspace_dialog_with_unknown_minimized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")
    err_25205 = ax_mod.AXValueCreate(ax_mod.kAXValueAXErrorType, -25205)

    dlg420_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXDialog",
            "AXTitle": "Focused OffSpace Dialog",
            "AXPosition": (10, 20),
            "AXSize": (400, 200),
            "AXMinimized": err_25205,
        },
        wid=420,
        owner_pid=42,
    )
    dlg421_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXDialog",
            "AXTitle": "Visible Dialog",
            "AXPosition": (60, 80),
            "AXSize": (400, 200),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    row421 = {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[dlg420_el, dlg421_el],
        focused=dlg420_el,
        main=None,
        cg_all=[row420, row421],
        cg_onscreen=[row421],  # 420 is off-Space (focused), 421 is on-screen
    )
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(C, "ax", _const(ax_mod))

    # 1) Focused off-Space dialog 420 with unknown AXMinimized (-25205) -> raises INTERNAL (picks neither 420 nor 421)
    with pytest.raises(CuopError) as exc_alert:
        C._resolve_target("Editor", None, "alert")
    assert exc_alert.value.code == "INTERNAL" and exc_alert.value.details["kind"] == "ax_read_error"

    # 2) Once 420 has confirmed AXMinimized=False, alert resolution cleanly selects focused dialog 420
    dlg420_el.attrs["AXMinimized"] = False
    tgt = C._resolve_target("Editor", None, "alert")
    assert tgt.el is dlg420_el and tgt.window is not None and tgt.window.id == 420


def test_review17_02_system_find_window_and_cli_open_window_enforce_single_checked_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    w420_min_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Minimized Main",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": True,
        },
        wid=420,
        owner_pid=42,
    )
    w421_vis_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Visible Doc",
            "AXPosition": (50, 50),
            "AXSize": (800, 600),
            "AXMinimized": False,
        },
        wid=421,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    row421 = {"kCGWindowNumber": 421, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    accessory = SimpleNamespace(name="Accessory", pid=42, bundle_id="test.accessory", policy=1)

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_min_el, w421_vis_el],
        focused=None,
        main=w420_min_el,
        cg_all=[row420, row421],
        cg_onscreen=[row421],
    )

    ax_windows_resp: list[tuple[Any, int]] = [(None, -25204)]
    hidden_state: list[bool | None] = [False]
    scan_calls = [0]
    orig_app_windows_checked = ax_mod._app_windows_checked

    def spy_attr_checked(_el: Any, name: str) -> tuple[Any, int]:
        if name == "AXWindows":
            return ax_windows_resp[0]
        if name == "AXMainWindow":
            return w420_min_el, 0
        if name == "AXFocusedWindow":
            return None, -25212
        return None, -25212

    def spy_app_windows_checked(pid: int) -> tuple[list[Any], bool]:
        scan_calls[0] += 1
        return orig_app_windows_checked(pid)

    def get_hidden(_pid: int) -> bool | None:
        return hidden_state[0]

    monkeypatch.setattr(ax_mod, "attr", ax_mod._ORIG_ATTR)
    monkeypatch.setattr(ax_mod, "attr_checked", spy_attr_checked)
    monkeypatch.setattr(ax_mod, "_app_windows_checked", spy_app_windows_checked)
    monkeypatch.setattr(ax_mod, "is_hidden", get_hidden)
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(ax_mod, "process_start", _const(100))
    monkeypatch.setattr(S, "ax", _const(ax_mod))
    monkeypatch.setattr(C, "ax", _const(ax_mod))

    # 1) AXWindows returns -25204 (ax_failed=True) while AXMainWindow returns minimized w-420:
    #    system._find_window raises INTERNAL in a SINGLE scan instead of falling back to minimized w-420
    ax_windows_resp[0] = (None, -25204)
    scan_calls[0] = 0
    with pytest.raises(CuopError) as exc_err:
        S._find_window("Editor", None)
    assert exc_err.value.code == "INTERNAL" and exc_err.value.details["kind"] == "ax_read_error"
    assert scan_calls[0] == 1

    # 2) Clean healthy scan returns visible w-421 in a SINGLE scan
    ax_windows_resp[0] = ([w420_min_el, w421_vis_el], 0)
    scan_calls[0] = 0
    found_vis = S._find_window("Editor", None)
    assert found_vis.id == 421 and scan_calls[0] == 1

    # 3) Unknown is_hidden(42) -> None with solo minimized w-420 raises INTERNAL (pick_uncertain=True)
    ax_windows_resp[0] = ([w420_min_el], 0)
    hidden_state[0] = None
    scan_calls[0] = 0
    with pytest.raises(CuopError) as exc_hid:
        S._find_window("Editor", None)
    assert exc_hid.value.code == "INTERNAL" and exc_hid.value.details["kind"] == "ax_read_error"
    assert scan_calls[0] == 1

    # 4) Confirmed is_hidden(42) -> False with solo confirmed minimized w-420 still succeeds
    hidden_state[0] = False
    scan_calls[0] = 0
    found_min = S._find_window("Editor", None)
    assert found_min.id == 420 and found_min.minimized is True and scan_calls[0] == 1

    # 5) cli._open_window raises INTERNAL when _pick_window_checked returns (None, True) (no accessory fallback)
    monkeypatch.setattr(ax_mod, "find_app", _const(accessory))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(accessory))
    ax_windows_resp[0] = (None, -25204)
    with pytest.raises(CuopError) as exc_open:
        cli._open_window({"app": "Accessory"}, 42, 100)
    assert exc_open.value.code == "INTERNAL" and exc_open.value.details["kind"] == "ax_read_error"


# ===========================================================================
# 23. Codex Code Review #18 Regression Tests (P2 #1)
# ===========================================================================


def test_review18_01_system_find_window_minimized_fallback_respects_is_hidden_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ax_mod = pytest.importorskip("cuop.collectors.ax")

    w420_min_el = _FakeAXEl(
        attrs={
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXTitle": "Minimized Doc",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXMinimized": True,
        },
        wid=420,
        owner_pid=42,
    )
    row420 = {"kCGWindowNumber": 420, "kCGWindowOwnerPID": 42, "kCGWindowLayer": 0}
    editor = SimpleNamespace(name="Editor", pid=42, bundle_id="test.editor", policy=0)
    hidden_state: list[bool | None] = [False]

    _install_fake_app_windows(
        monkeypatch,
        ax_mod,
        ax_windows=[w420_min_el],
        focused=None,
        main=w420_min_el,
        cg_all=[row420],
        cg_onscreen=[],
    )

    def get_hidden(_pid: int) -> bool | None:
        return hidden_state[0]

    monkeypatch.setattr(ax_mod, "is_hidden", get_hidden)
    monkeypatch.setattr(ax_mod, "find_app", _const(editor))
    monkeypatch.setattr(ax_mod, "app_by_pid", _const(editor))
    monkeypatch.setattr(ax_mod, "allowed", _noop)
    monkeypatch.setattr(S, "ax", _const(ax_mod))

    # 1) Confirmed non-hidden (is_hidden -> False): solo confirmed minimized window 420 is returned
    hidden_state[0] = False
    found = S._find_window("Editor", None)
    assert found.id == 420 and found.minimized is True

    # 2) Confirmed hidden (is_hidden -> True): hidden app's minimized window is rejected with WINDOW_NOT_FOUND
    hidden_state[0] = True
    with pytest.raises(CuopError) as exc_hid:
        S._find_window("Editor", None)
    assert exc_hid.value.code == "WINDOW_NOT_FOUND"

    # 3) Unknown hidden state (is_hidden -> None): raises INTERNAL (ax_read_error)
    hidden_state[0] = None
    with pytest.raises(CuopError) as exc_unk:
        S._find_window("Editor", None)
    assert exc_unk.value.code == "INTERNAL" and exc_unk.value.details["kind"] == "ax_read_error"
