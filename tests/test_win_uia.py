"""Windows UIA + Win32 어댑터(`win_uia`) 및 `WindowsCollector` 단위 + 라이브 테스트."""

from __future__ import annotations

import asyncio
import ctypes
import sys
import types
from pathlib import Path
from typing import Any, cast

import pytest

from cuop.collectors import win_uia, windows
from cuop.collectors.windows import WindowsCollector
from cuop.desktop.errors import CuopError
from cuop.schema import Bounds, Role, State, UIElementNode


# --- 단위 테스트 (OS 독립적) ---
def test_app_matches_and_presentation() -> None:
    app = win_uia.App(
        pid=1234,
        name="Notepad",
        bundle_id="notepad.exe",
        policy=0,
        path=r"C:\Windows\System32\notepad.exe",
        executable="notepad.exe",
    )
    assert app.presentation == "foreground"
    assert app.matches("Notepad")
    assert app.matches("notepad")
    assert app.matches("notepad.exe")
    assert app.matches("NOTEPAD.EXE")
    assert not app.matches("calc")
    assert not app.matches("")

    bg = win_uia.App(pid=5, name="explorer", bundle_id="explorer.exe", policy=1, path=None, executable="explorer.exe")
    assert bg.presentation == "background"
    prohibited = win_uia.App(pid=9, name="svchost", bundle_id=None, policy=2, path=None, executable="svchost.exe")
    assert prohibited.presentation is None
    assert prohibited.matches("svchost.exe")
    assert prohibited.matches("svchost")


def test_runtime_token_pack_unpack_roundtrip() -> None:
    rid = (42, 123456, 4, -7)
    tok = win_uia.pack_runtime_token(0x000A1234, rid)
    assert isinstance(tok, str)
    assert win_uia.unpack_runtime_token(tok) == (0x000A1234, rid)
    assert win_uia.pack_runtime_token(0x000A1234, rid) == tok
    assert win_uia.unpack_runtime_token("not-hex") is None
    assert win_uia.unpack_runtime_token("0011") is None
    assert win_uia.unpack_runtime_token("00" * 10) is None


def test_map_control_props_roles_states_caps() -> None:
    role, raw, name, val, desc, states, caps, is_ref = win_uia.map_control_props(
        50000,
        name="Bold",
        help_text="Toggle bold",
        has_invoke=True,
        has_toggle=True,
        toggle_state=1,
    )
    assert role is Role.BUTTON
    assert raw == "Button/Toggle"
    assert name == "Bold"
    assert val is None
    assert desc == "Toggle bold"
    assert State.PRESSED in states
    assert "Click" in caps and "Toggle" in caps
    assert is_ref

    role, raw, _, _, _, states, caps, _ = win_uia.map_control_props(
        50002,
        name="Select all",
        enabled=False,
        has_toggle=True,
        toggle_state=2,
    )
    assert role is Role.CHECKBOX
    assert raw == "CheckBox"
    assert State.DISABLED in states
    assert State.INDETERMINATE in states
    assert "Toggle" in caps

    role, raw, _, val, _, states, caps, is_ref = win_uia.map_control_props(
        50004,
        name="Password",
        focusable=True,
        is_password=True,
        is_required=True,
        has_value=True,
        val_str="secret123",
        val_ro=False,
    )
    assert role is Role.TEXTBOX
    assert raw == "Edit"
    assert val is None
    assert State.SECURE in states and State.REQUIRED in states
    assert "SetValue" in caps and "SetFocus" in caps
    assert is_ref

    r_edit, _, _, v_edit, _, st_edit, caps_edit, _ = win_uia.map_control_props(
        50030, has_value=True, val_str="hello", val_ro=False
    )
    assert r_edit is Role.TEXTBOX and v_edit == "hello" and "SetValue" in caps_edit and State.READONLY not in st_edit
    r_ro, _, _, _, _, st_ro, caps_ro, _ = win_uia.map_control_props(50030, has_value=True, val_str="doc", val_ro=True)
    assert r_ro is Role.DOCUMENT and State.READONLY in st_ro and "SetValue" not in caps_ro

    r_dlg, raw_dlg, _, _, _, st_dlg, _, _ = win_uia.map_control_props(50032, has_window=True, win_modal=True)
    assert r_dlg is Role.DIALOG and raw_dlg == "Window/Dialog" and State.MODAL in st_dlg

    r_scr, _, _, _, _, _, caps_scr, is_ref_scr = win_uia.map_control_props(50033, has_scroll=True, scroll_v=True)
    assert r_scr is Role.SCROLLAREA and "Scroll" in caps_scr and is_ref_scr

    r_ti, _, _, _, _, st_ti, caps_ti, _ = win_uia.map_control_props(
        50024,
        name="Folder",
        is_offscreen=True,
        has_expand=True,
        exp_state=0,
        has_sel_item=True,
        is_selected=True,
        has_scroll_item=True,
    )
    assert r_ti is Role.TREEITEM
    assert {State.COLLAPSED, State.SELECTED, State.OFFSCREEN} <= st_ti
    assert {"Expand", "Collapse", "ScrollTo", "Click"} <= set(caps_ti)


def test_exports_and_constants() -> None:
    assert win_uia.HAS_TOKENS is True
    assert win_uia.trusted() is True
    assert win_uia.screen_recording() is True
    assert "AXDialog" in win_uia.DIALOGS
    assert "AXCloseButton" in win_uia.WINDOW_BUTTONS
    assert Role.BUTTON in win_uia.INTERACTIVE
    assert Role.COMBOBOX in win_uia.EXPANDABLE
    assert Role.TEXTBOX in win_uia.TEXT_ROLES
    assert win_uia.is_ax_element(win_uia.WinApp(10)) is True
    assert win_uia.is_ax_element(win_uia.WinElement(0)) is True
    assert win_uia.is_ax_element(None) is False
    assert win_uia.is_ax_element("nope") is False
    assert win_uia.WinApp(42) == win_uia.WinApp(42)
    assert win_uia.WinApp(42) != win_uia.WinApp(43)
    e1 = win_uia.WinElement(0, top_hwnd=100, runtime_id=(42, 7))
    e2 = win_uia.WinElement(0, top_hwnd=100, runtime_id=(42, 7))
    e3 = win_uia.WinElement(0, top_hwnd=200, runtime_id=(42, 7))
    assert e1 == e2 and hash(e1) == hash(e2)
    assert e1 != e3
    sb = win_uia.WinScrollbar(e1, "v")
    assert win_uia.attr(sb, "AXRole") == "AXScrollBar"
    assert win_uia.bounds_of((10.4, 20.6), (100.0, 50.0)) == Bounds(x=10, y=21, w=100, h=50)
    assert win_uia.bounds_of((float("nan"), 0.0), (10.0, 10.0)) is None
    assert win_uia.text("  hello\u200e ") == "hello"
    assert win_uia.text("   ") is None
    assert win_uia.value_text(True) is None
    assert win_uia.value_text(3.5) == "3.5"
    assert win_uia.value_text(7) == "7"


def test_renderer_chromium_detection(tmp_path: Path) -> None:
    chrome = win_uia.App(pid=1, name="chrome", bundle_id="chrome.exe", policy=0, path=None, executable="chrome.exe")
    assert win_uia.renderer(chrome) == "chromium"

    asar_dir = tmp_path / "app"
    (asar_dir / "resources").mkdir(parents=True)
    (asar_dir / "resources" / "app.asar").write_bytes(b"")
    exe = asar_dir / "MyElectronApp.exe"
    exe.write_bytes(b"")
    electron = win_uia.App(
        pid=2,
        name="MyElectronApp",
        bundle_id="myelectronapp.exe",
        policy=0,
        path=str(exe),
        executable=exe.name,
    )
    assert win_uia.renderer(electron) == "chromium"

    plain_exe = tmp_path / "notepad.exe"
    plain_exe.write_bytes(b"")
    native = win_uia.App(
        pid=3,
        name="notepad",
        bundle_id="notepad.exe",
        policy=0,
        path=str(plain_exe),
        executable="notepad.exe",
    )
    assert win_uia.renderer(native) is None


def test_cloaked_and_uwp_filtering_mocked(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_cloaked(hwnd: int) -> bool:
        return hwnd == 100

    monkeypatch.setattr(win_uia, "is_cloaked", fake_cloaked)
    assert win_uia.is_cloaked(100) is True
    assert win_uia.is_cloaked(200) is False

    # UWP ApplicationFrameHost 요소는 owner_pid를 실제 앱 PID로 반환
    uwp_el = win_uia.WinElement(0, top_hwnd=999, runtime_id=(42, 1), host_pid=1000, owner_pid=2000)
    assert win_uia.pid_of(uwp_el) == 2000
    assert win_uia.window_number(uwp_el) == 999

    w_min = win_uia.Window(
        el=object(), id=1, title="Min", pid=50, bounds=None, minimized=True, focused=False, on_screen=False
    )
    w_vis = win_uia.Window(
        el=object(),
        id=2,
        title="Vis",
        pid=50,
        bounds=Bounds(x=0, y=0, w=800, h=600),
        minimized=False,
        focused=True,
        on_screen=True,
    )
    picked = win_uia._pick_from_windows([w_min, w_vis], 50, "TestApp")  # pyright: ignore[reportPrivateUsage]
    assert picked is w_vis
    assert picked is not None and picked.ref_id == "w-2"

    w_vis2 = win_uia.Window(
        el=object(),
        id=3,
        title="Vis2",
        pid=50,
        bounds=Bounds(x=10, y=10, w=500, h=400),
        minimized=False,
        focused=False,
        on_screen=True,
    )
    w_vis_nf = win_uia.Window(
        el=object(),
        id=2,
        title="Vis",
        pid=50,
        bounds=Bounds(x=0, y=0, w=800, h=600),
        minimized=False,
        focused=False,
        on_screen=True,
    )
    with pytest.raises(CuopError) as exc_info:
        win_uia._pick_from_windows([w_vis_nf, w_vis2], 50, "TestApp")  # pyright: ignore[reportPrivateUsage]
    assert exc_info.value.code == "AMBIGUOUS_TARGET"


def test_allowed_env_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_exe(pid: int) -> tuple[str | None, str | None]:
        return (None, "notepad.exe" if pid == 10 else "calc.exe")

    monkeypatch.setenv("CUOP_ALLOW_APPS", "notepad.exe")
    monkeypatch.setattr(win_uia, "_exe_for_pid", fake_exe)
    win_uia.allowed(10)
    assert win_uia._permitted(10) is True  # pyright: ignore[reportPrivateUsage]
    assert win_uia._permitted(20) is False  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(CuopError) as exc_info:
        win_uia.allowed(20)
    assert exc_info.value.code == "POLICY_DENIED"


def test_resolve_dead_token_raises_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_from_token(_tok: str) -> win_uia.WinElement | None:
        return None

    monkeypatch.setattr(win_uia, "from_token", fake_from_token)
    with pytest.raises(CuopError) as exc_info:
        win_uia.resolve("deadbeef", 123, "Button", None)
    assert exc_info.value.code == "STALE_REF"
    assert (exc_info.value.details or {}).get("kind") == "retained_object_stale"
    assert (exc_info.value.details or {}).get("retryable") is False


def test_windows_collector_snapshot_and_actions_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_app = win_uia.App(pid=777, name="Demo", bundle_id="demo.exe", policy=0, path=None, executable="demo.exe")
    fake_el = win_uia.WinElement(0, top_hwnd=555, runtime_id=(42, 1), owner_pid=777)
    fake_btn = win_uia.WinElement(0, top_hwnd=555, runtime_id=(42, 2), owner_pid=777)
    fake_win = win_uia.Window(
        el=fake_el,
        id=555,
        title="Demo Window",
        pid=777,
        bounds=Bounds(x=0, y=0, w=400, h=300),
        minimized=False,
        focused=True,
        on_screen=True,
    )

    def fake_read_tree(
        _root: Any, *, max_depth: int = 10, timeout_ms: int = 3000
    ) -> tuple[UIElementNode, win_uia.Walk]:
        del max_depth, timeout_ms
        w = win_uia.Walk(deadline=0.0, max_depth=10)
        w.elements = [fake_el, fake_btn]
        w.tokens = [win_uia.pack_runtime_token(555, (42, 1)), win_uia.pack_runtime_token(555, (42, 2))]
        w.count = 2
        tree = UIElementNode(
            id="#0",
            role=Role.WINDOW,
            raw_role="Window",
            name="Demo Window",
            children=[
                UIElementNode(id="#1", role=Role.BUTTON, raw_role="Button", name="OK", ref=True, actions=("Click",))
            ],
        )
        return tree, w

    def fake_find_app(_q: str) -> win_uia.App:
        return fake_app

    def fake_app_by_pid(pid: int) -> win_uia.App | None:
        return fake_app if pid == 777 else None

    def fake_allowed(_pid: int) -> None:
        return None

    def fake_pick_window(_pid: int, _name: str) -> win_uia.Window:
        return fake_win

    def fake_displays() -> list[dict[str, Any]]:
        return [{"id": 1, "is_primary": True, "scale": 1.0, "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1080}}]

    calls: list[tuple[str, Any]] = []

    def io_guard(pid: int) -> None:
        calls.append(("guard", pid))

    def io_perform(_el: Any, action: str) -> int:
        calls.append(("perform", action))
        return 0

    def io_set_attr(_el: Any, name: str, val: Any) -> int:
        calls.append(("set_attr", (name, val)))
        return 0

    def io_raise_window(_win: Any, pid: int) -> bool:
        calls.append(("raise", pid))
        return True

    def io_owner_at(_x: float, _y: float) -> int:
        return 777

    def io_mouse_click(x: float, y: float, expect: int | None = None) -> None:
        calls.append(("mouse_click", (x, y, expect)))

    def io_type_unicode(txt: str, _pid: int) -> tuple[int, int]:
        calls.append(("type_unicode", txt))
        return len(txt), len(txt)

    def io_key_combo(combo: str, _pid: int | None) -> None:
        calls.append(("key_combo", combo))

    def fake_attr(_el: Any, _name: str) -> str:
        return "AXTextField"

    fake_io = types.SimpleNamespace(
        guard=io_guard,
        perform=io_perform,
        set_attr=io_set_attr,
        raise_window=io_raise_window,
        owner_at=io_owner_at,
        mouse_click=io_mouse_click,
        type_unicode=io_type_unicode,
        key_combo=io_key_combo,
    )

    def fake_actions_mod() -> Any:
        return fake_io

    monkeypatch.setattr(win_uia, "find_app", fake_find_app)
    monkeypatch.setattr(win_uia, "app_by_pid", fake_app_by_pid)
    monkeypatch.setattr(win_uia, "allowed", fake_allowed)
    monkeypatch.setattr(win_uia, "pick_window", fake_pick_window)
    monkeypatch.setattr(win_uia, "read_tree", fake_read_tree)
    monkeypatch.setattr(win_uia, "displays", fake_displays)
    monkeypatch.setattr(win_uia, "attr", fake_attr)
    monkeypatch.setattr(windows, "_actions", fake_actions_mod)

    col = WindowsCollector()
    s1 = asyncio.run(col.snapshot("Demo"))
    s2 = asyncio.run(col.snapshot("Demo"))
    assert s1.platform == "windows"
    assert s1.app == "demo.exe"
    assert s1.window == "Demo Window"
    btn_id = s1.root.children[0].id
    assert btn_id == s2.root.children[0].id
    assert asyncio.run(col.owner(btn_id)) == "demo.exe"
    assert asyncio.run(col.window_title("Demo")) == "Demo Window"
    assert asyncio.run(col.display()) == Bounds(x=0, y=0, w=1920, h=1080)

    asyncio.run(col.click(btn_id))
    asyncio.run(col.type_text(btn_id, "hello", submit=True))
    asyncio.run(col.click_at(100, 120))
    asyncio.run(col.type_keys("world", submit=False))
    assert ("perform", "AXPress") in calls
    assert ("set_attr", ("AXValue", "hello")) in calls
    assert ("key_combo", "return") in calls
    assert ("mouse_click", (100, 120, 777)) in calls
    assert ("type_unicode", "world") in calls


# --- 라이브 Windows 테스트 ---
@pytest.mark.skipif(sys.platform != "win32", reason="Windows live UIA tests")
class TestLiveWindowsUIA:
    def test_displays_primary_first_and_scale_one(self) -> None:
        ds = win_uia.displays()
        assert len(ds) >= 1
        assert ds[0]["is_primary"] is True
        assert ds[0]["scale"] == 1.0
        assert ds[0]["bounds"]["width"] > 0
        assert ds[0]["bounds"]["height"] > 0

    def test_running_apps_and_process_start(self) -> None:
        apps = win_uia.running_apps()
        assert len(apps) >= 1
        me = win_uia.process_start(ctypes.windll.kernel32.GetCurrentProcessId())
        assert isinstance(me, int) and me > 1_500_000_000_000

    def test_cg_windows_and_app_windows(self) -> None:
        wins = win_uia.cg_windows(on_screen=False)
        assert isinstance(wins, list)
        for w in wins:
            assert int(w["kCGWindowNumber"]) > 0
            assert int(w["kCGWindowOwnerPID"]) > 0
            assert not win_uia.is_cloaked(int(w["kCGWindowNumber"]))
        if wins:
            pid = int(wins[0]["kCGWindowOwnerPID"])
            aw = win_uia.app_windows(pid)
            assert isinstance(aw, list)

    def test_shell_tray_read_tree_and_runtime_id_roundtrip(self) -> None:
        hwnd = int(ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None) or 0)
        if not hwnd:
            pytest.skip("Shell_TrayWnd not present in this session")
        eff = win_uia.effective_pid(hwnd)
        el = win_uia._element_from_hwnd(hwnd, owner_pid=eff)  # pyright: ignore[reportPrivateUsage]
        assert el is not None
        tree, walk = win_uia.read_tree(el, max_depth=4, timeout_ms=3000)
        assert walk.count >= 1
        assert tree.role in (Role.GROUP, Role.WINDOW, Role.TOOLBAR, Role.GENERIC)
        target_idx = next((i for i, t in enumerate(walk.tokens) if t is not None), None)
        assert target_idx is not None
        tok = walk.tokens[target_idx]
        assert tok is not None
        restored = win_uia.from_token(tok)
        assert restored is not None
        assert restored == walk.elements[target_idx]
        node_map = {n.id: n for n in tree.walk()}
        node = node_map[f"#{target_idx}"]
        resolved = win_uia.resolve(tok, eff, node.raw_role, node.native_id)
        assert resolved is not None
        assert resolved == walk.elements[target_idx]

    def test_explorer_surface_attrs(self) -> None:
        explorer = win_uia.find_app("explorer.exe")
        app_el = win_uia.app_element(explorer.pid)
        kids_raw: Any = win_uia.attr(app_el, "AXChildren")
        assert isinstance(kids_raw, list)
        kids = cast(list[Any], kids_raw)
        hwnd = int(ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None) or 0)
        if hwnd:
            assert len(kids) >= 1
            assert win_uia.attr(app_el, "AXExtrasMenuBar") is not None

    def test_resolve_target_dock_and_menu_bar_extras(self) -> None:
        from cuop.desktop import commands

        hwnd = int(ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None) or 0)
        if not hwnd:
            pytest.skip("Shell_TrayWnd not present in this session")
        owners = win_uia._cg_owners()  # pyright: ignore[reportPrivateUsage]
        assert hwnd in owners

        dock_tgt = commands.resolve_target(None, None, "dock")
        assert dock_tgt.surface == "dock"
        assert win_uia.window_number(dock_tgt.el) == hwnd

        extras_tgt = commands.resolve_target(None, None, "menu-bar-extras")
        assert extras_tgt.surface == "menu-bar-extras"
        assert win_uia.window_number(extras_tgt.el) == hwnd
