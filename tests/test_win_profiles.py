"""Windows 앱 프로필(App Profiles) 및 skills 플랫폼 분기 단위 테스트 — OS 독립(가짜 UIA 노드만 사용)."""
# pyright: reportPrivateUsage=false

import importlib
import sys
from pathlib import Path

import pytest

from cuop.desktop import cli, profiles, text, tools
from cuop.desktop.store import Namespace, RefEntry, Snapshot
from cuop.schema import Role, State, UIElementNode


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("CUOP_HOME", str(home))
    monkeypatch.setenv("CUOP_OVERLAY", "0")
    for key in ("CUOP_SESSION", "CUOP_ALLOW_APPS", "CUOP_JEV", "CUOP_STEP_LOG"):
        monkeypatch.delenv(key, raising=False)
    text._jev_cache.clear()
    return home


def _refs_for(tree: UIElementNode, *, token: str | None = "wtok", unique: bool = True) -> dict[str, RefEntry]:
    return {
        n.id: RefEntry(
            token=f"{token}-{n.id}" if token is not None else None,
            pid=100,
            role=n.role.value,
            raw_role=n.raw_role,
            name=n.name,
            native_id=n.native_id,
            window_id=202,
            unique=unique,
        )
        for n in tree.walk()
    }


# ---------------------------------------------------------------------------
# 1. Case-insensitive .exe lookup & cross-platform raw_role matching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("winword.exe", profiles.WIN_WORD_PROFILE),
        ("WINWORD.EXE", profiles.WIN_WORD_PROFILE),
        ("  WinWord.Exe ", profiles.WIN_WORD_PROFILE),
        ("excel.exe", profiles.WIN_EXCEL_PROFILE),
        ("EXCEL.EXE", profiles.WIN_EXCEL_PROFILE),
        ("powerpnt.exe", profiles.WIN_POWERPOINT_PROFILE),
        ("PowerPnt.exe", profiles.WIN_POWERPOINT_PROFILE),
        ("notepad.exe", profiles.WIN_NOTEPAD_PROFILE),
        ("Notepad.EXE", profiles.WIN_NOTEPAD_PROFILE),
        ("calculatorapp.exe", profiles.WIN_CALCULATOR_PROFILE),
        ("CalculatorApp.exe", profiles.WIN_CALCULATOR_PROFILE),
        ("explorer.exe", profiles.WIN_EXPLORER_PROFILE),
        ("Explorer.EXE", profiles.WIN_EXPLORER_PROFILE),
        ("msedge.exe", profiles.WIN_EDGE_PROFILE),
        ("MsEdge.exe", profiles.WIN_EDGE_PROFILE),
        ("chrome.exe", profiles.WIN_CHROME_PROFILE),
        ("CHROME.EXE", profiles.WIN_CHROME_PROFILE),
        ("code.exe", profiles.WIN_VSCODE_PROFILE),
        ("Code.exe", profiles.WIN_VSCODE_PROFILE),
    ],
)
def test_for_bundle_case_insensitive_windows_exe(query: str, expected: profiles.AppProfile) -> None:
    assert profiles.for_bundle(query) is expected


def test_for_bundle_preserves_macos_and_rejects_unknown() -> None:
    assert profiles.for_bundle("com.microsoft.Excel") is profiles.EXCEL_PROFILE
    assert profiles.for_bundle("com.microsoft.Word") is profiles.WORD_PROFILE
    assert profiles.for_bundle("com.microsoft.Powerpoint") is profiles.POWERPOINT_PROFILE
    assert profiles.for_bundle("com.apple.DigitalColorMeter") is profiles.DIGITAL_COLOR_METER_PROFILE
    # macOS bundle IDs stay exact-case; unknown / empty return None
    assert profiles.for_bundle("com.microsoft.excel") is None
    assert profiles.for_bundle("unknown.exe") is None
    assert profiles.for_bundle("") is None
    assert profiles.for_bundle(None) is None


def test_raw_matches_supports_macos_ax_and_windows_uia_control_types() -> None:
    # macOS AX*
    assert profiles._raw_matches("AXButton", "AXButton")
    assert profiles._raw_matches("AXList/AXCollectionList", "AXList")
    assert not profiles._raw_matches("AXLayoutArea", "AXLayout")

    # Windows UIA control types + subrole suffixes + optional ControlType. prefix
    for ct in ("Edit", "Document", "DataGrid", "Table", "TabItem", "Button", "MenuItem", "TreeItem", "ListItem"):
        assert profiles._raw_matches(ct, ct)
        assert profiles._raw_matches(f"ControlType.{ct}", ct)
    assert profiles._raw_matches("Button/Toggle", "Button")
    assert profiles._raw_matches("Window/Dialog", "Window")

    # Prefix boundary checks: container type must not match item type
    assert not profiles._raw_matches("TabItem", "Tab")
    assert not profiles._raw_matches("ListItem", "List")
    assert not profiles._raw_matches("TreeItem", "Tree")
    assert not profiles._raw_matches("MenuItem", "Menu")
    assert not profiles._raw_matches("MenuBar", "Menu")


# ---------------------------------------------------------------------------
# 2. Windows Office profiles (Word / Excel / PowerPoint)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("doc_name", "nav_name", "ribbon_name"),
    [
        ("페이지 1", "탐색 창", "리본 탭"),
        ("Page 1", "Navigation", "Ribbon Tabs"),
    ],
)
def test_win_word_landmarks_and_exclusions(doc_name: str, nav_name: str, ribbon_name: str) -> None:
    nav_doc = UIElementNode(id="e2", role=Role.DOCUMENT, raw_role="Document", name=nav_name, ref=True)
    body_doc = UIElementNode(id="e3", role=Role.TEXTBOX, raw_role="Document", name=doc_name, ref=True)
    tabs = [
        UIElementNode(
            id=f"e{10 + i}",
            role=Role.TAB,
            raw_role="TabItem",
            name=lbl,
            states=frozenset({State.SELECTED}) if i == 1 else frozenset(),
            ref=True,
        )
        for i, lbl in enumerate(("홈", "삽입", "레이아웃", "참조", "검토", "보기", "도움말", "개발 도구"))
    ]
    ribbon = UIElementNode(id="e9", role=Role.TABLIST, raw_role="Tab", name=ribbon_name, children=tabs)
    status = UIElementNode(id="e30", role=Role.STATUS, raw_role="StatusBar", name="상태 표시줄")
    tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="Window", name="Doc1.docx", children=[nav_doc, body_doc, ribbon, status]
    )
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(profiles.WIN_WORD_PROFILE, tree, shown_ids, _refs_for(tree))

    assert advertised == {"document": "e3"}
    assert pins["e3"] == profiles.PIN_PRIMARY
    assert "e2" not in pins
    assert pins["e9"] == profiles.PIN_SECONDARY
    assert pins["e30"] == profiles.PIN_SECONDARY
    # Ribbon tabs capped at 6 with selected tab prioritized
    pinned_tabs = {t.id for t in tabs} & pins.keys()
    assert len(pinned_tabs) == 6
    assert pins["e11"] == profiles.PIN_SELECTED


@pytest.mark.parametrize(
    ("nb_name", "fb_name", "grid_raw", "sheet_tab_name", "status_name"),
    [
        ("이름 상자", "수식 입력줄", "DataGrid", "시트 탭", "합계: 42"),
        ("Name Box", "Formula Bar", "Table", "Sheet Tabs", "Average: 10.5"),
    ],
)
def test_win_excel_landmarks_localized_and_native_id(
    nb_name: str, fb_name: str, grid_raw: str, sheet_tab_name: str, status_name: str
) -> None:
    nb = UIElementNode(id="e2", role=Role.TEXTBOX, raw_role="Edit", name=nb_name, ref=True)
    fb = UIElementNode(id="e3", role=Role.TEXTBOX, raw_role="Edit", name=fb_name, ref=True)
    grid = UIElementNode(id="e4", role=Role.TABLE, raw_role=grid_raw, name="Sheet1")
    sheet1 = UIElementNode(
        id="e5", role=Role.TAB, raw_role="TabItem", name="Sheet1", states=frozenset({State.SELECTED}), ref=True
    )
    sheet2 = UIElementNode(id="e6", role=Role.TAB, raw_role="TabItem", name="Sheet2", ref=True)
    sheet_tabs = UIElementNode(
        id="e7", role=Role.TABLIST, raw_role="Tab", name=sheet_tab_name, children=[sheet1, sheet2]
    )
    status = UIElementNode(id="e8", role=Role.TEXT, raw_role="Text", name=status_name)
    tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="Window", name="Book1.xlsx", children=[nb, fb, grid, sheet_tabs, status]
    )
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(profiles.WIN_EXCEL_PROFILE, tree, shown_ids, _refs_for(tree))

    assert advertised == {"name_box": "e2", "formula_bar": "e3"}
    assert pins["e2"] == profiles.PIN_PRIMARY and pins["e3"] == profiles.PIN_PRIMARY
    assert pins["e4"] == profiles.PIN_SECONDARY
    assert pins["e5"] == profiles.PIN_SELECTED and pins["e6"] == profiles.PIN_SECONDARY
    assert pins["e8"] == profiles.PIN_SECONDARY

    # Also verify native_id priority when labels are opaque
    nb_id = UIElementNode(id="e20", role=Role.COMBOBOX, raw_role="ComboBox", native_id="NameBox", ref=True)
    fb_id = UIElementNode(id="e21", role=Role.TEXTBOX, raw_role="Edit", native_id="FormulaBar", ref=True)
    id_tree = UIElementNode(id="e1", role=Role.WINDOW, raw_role="Window", name="Book1", children=[nb_id, fb_id])
    _, adv_id = profiles.resolve_landmarks(
        profiles.WIN_EXCEL_PROFILE, id_tree, {n.id for n in id_tree.walk()}, _refs_for(id_tree)
    )
    assert adv_id == {"name_box": "e20", "formula_bar": "e21"}


def test_win_powerpoint_landmarks_exclude_notes_and_outline_and_pin_thumbnails() -> None:
    notes_pane = UIElementNode(id="e2", role=Role.GROUP, raw_role="Pane", name="슬라이드 노트", ref=True)
    outline_pane = UIElementNode(id="e3", role=Role.GROUP, raw_role="Pane", name="Outline Slide", ref=True)
    slide_pane = UIElementNode(id="e4", role=Role.GROUP, raw_role="Pane", name="슬라이드 1", ref=True)
    new_slide = UIElementNode(id="e5", role=Role.MENUBUTTON, raw_role="SplitButton", name="새 슬라이드", ref=True)
    thumbs = [
        UIElementNode(
            id=f"e{20 + i}",
            role=Role.LISTITEM,
            raw_role="ListItem",
            name=f"슬라이드 {i}",
            states=frozenset({State.SELECTED}) if i == 4 else frozenset(),
            ref=True,
        )
        for i in range(1, 12)
    ]
    thumb_list = UIElementNode(id="e10", role=Role.LIST, raw_role="List", name="슬라이드 축소판", children=thumbs)
    tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="Window",
        name="Deck.pptx",
        children=[notes_pane, outline_pane, slide_pane, new_slide, thumb_list],
    )
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(profiles.WIN_POWERPOINT_PROFILE, tree, shown_ids, _refs_for(tree))

    assert advertised == {"slide_editor": "e4", "new_slide": "e5"}
    assert "e2" not in pins and "e3" not in pins
    assert pins["e4"] == profiles.PIN_PRIMARY and pins["e5"] == profiles.PIN_PRIMARY
    assert pins["e10"] == profiles.PIN_SECONDARY
    pinned_thumbs = {t.id for t in thumbs} & pins.keys()
    assert len(pinned_thumbs) == 6
    assert pins["e24"] == profiles.PIN_SELECTED


# ---------------------------------------------------------------------------
# 3. Notepad / Calculator / File Explorer / Edge / Chrome / VS Code
# ---------------------------------------------------------------------------


def test_win_notepad_landmarks_win11_and_classic_and_find_exclusion() -> None:
    find_edit = UIElementNode(id="e2", role=Role.TEXTBOX, raw_role="Edit", name="찾기", ref=True)
    editor = UIElementNode(id="e3", role=Role.TEXTBOX, raw_role="Document", name="텍스트 편집기", ref=True)
    menu_items = [
        UIElementNode(id="e4", role=Role.MENUITEM, raw_role="MenuItem", name="파일", ref=True),
        UIElementNode(id="e5", role=Role.MENUITEM, raw_role="MenuItem", name="편집", ref=True),
    ]
    menubar = UIElementNode(id="e6", role=Role.MENUBAR, raw_role="MenuBar", children=menu_items)
    tab_item = UIElementNode(
        id="e7", role=Role.TAB, raw_role="TabItem", name="제목 없음", states=frozenset({State.SELECTED}), ref=True
    )
    tab_bar = UIElementNode(id="e8", role=Role.TABLIST, raw_role="Tab", native_id="Tabs", children=[tab_item])
    tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="Window", name="메모장", children=[find_edit, editor, menubar, tab_bar]
    )
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(profiles.WIN_NOTEPAD_PROFILE, tree, shown_ids, _refs_for(tree))

    assert advertised == {"editor": "e3"}
    assert "e2" not in pins
    assert pins["e3"] == profiles.PIN_PRIMARY
    assert pins["e4"] == profiles.PIN_SECONDARY and pins["e5"] == profiles.PIN_SECONDARY
    assert pins["e7"] == profiles.PIN_SELECTED

    # Classic Notepad fallback via native_id="15"
    classic_edit = UIElementNode(id="e11", role=Role.TEXTBOX, raw_role="Edit", native_id="15", ref=True)
    classic_tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="Window", name="Untitled - Notepad", children=[find_edit, classic_edit]
    )
    pins_c, adv_c = profiles.resolve_landmarks(
        profiles.WIN_NOTEPAD_PROFILE, classic_tree, {n.id for n in classic_tree.walk()}, _refs_for(classic_tree)
    )
    assert adv_c == {"editor": "e11"}
    assert "e2" not in pins_c


def test_win_calculator_landmarks_display_expression_and_keypad() -> None:
    expr = UIElementNode(
        id="e2", role=Role.TEXT, raw_role="Text", name="식은 125 × 8입니다", native_id="CalculatorExpression"
    )
    disp = UIElementNode(
        id="e3", role=Role.TEXT, raw_role="Text", name="표시는 1,000입니다", native_id="CalculatorResults"
    )
    digits = [
        UIElementNode(
            id=f"e{10 + d}", role=Role.BUTTON, raw_role="Button", name=str(d), native_id=f"num{d}Button", ref=True
        )
        for d in range(10)
    ]
    numpad = UIElementNode(id="e4", role=Role.GROUP, raw_role="Group", native_id="NumberPad", children=digits)
    plus = UIElementNode(id="e21", role=Role.BUTTON, raw_role="Button", name="더하기", native_id="plusButton", ref=True)
    equals = UIElementNode(
        id="e22", role=Role.BUTTON, raw_role="Button", name="같음", native_id="equalButton", ref=True
    )
    ops = UIElementNode(
        id="e5", role=Role.GROUP, raw_role="Group", native_id="StandardOperators", children=[plus, equals]
    )
    clear = UIElementNode(
        id="e23", role=Role.BUTTON, raw_role="Button", name="지우기", native_id="clearButton", ref=True
    )
    tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="Window", name="계산기", children=[expr, disp, numpad, ops, clear]
    )
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(profiles.WIN_CALCULATOR_PROFILE, tree, shown_ids, _refs_for(tree))

    assert advertised == {"display": "e3", "equals": "e22", "clear": "e23"}
    assert pins["e2"] == profiles.PIN_SECONDARY
    assert pins["e3"] == profiles.PIN_PRIMARY
    assert pins["e22"] == profiles.PIN_PRIMARY and pins["e23"] == profiles.PIN_PRIMARY
    # All 10 number pad digits are pinned
    for d in range(10):
        assert pins[f"e{10 + d}"] == profiles.PIN_SECONDARY
    assert pins["e21"] == profiles.PIN_SECONDARY


def test_win_explorer_landmarks_address_search_nav_and_files() -> None:
    search = UIElementNode(id="e2", role=Role.TEXTBOX, raw_role="Edit", name="검색 상자", ref=True)
    addr = UIElementNode(id="e3", role=Role.TEXTBOX, raw_role="Edit", name="주소 표시줄", ref=True)
    nav_items = [
        UIElementNode(id="e10", role=Role.TREEITEM, raw_role="TreeItem", name="바탕 화면", ref=True),
        UIElementNode(
            id="e11", role=Role.TREEITEM, raw_role="TreeItem", name="문서", states=frozenset({State.SELECTED}), ref=True
        ),
    ]
    nav_tree = UIElementNode(id="e4", role=Role.TREE, raw_role="Tree", name="탐색 창", children=nav_items)
    files = [
        UIElementNode(
            id=f"e{30 + i}",
            role=Role.LISTITEM,
            raw_role="ListItem",
            name=f"file_{i}.txt",
            states=frozenset({State.FOCUSED}) if i == 5 else frozenset(),
            ref=True,
        )
        for i in range(12)
    ]
    file_list = UIElementNode(id="e5", role=Role.LIST, raw_role="List", native_id="listview", children=files)
    tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="Window", name="문서", children=[search, addr, nav_tree, file_list]
    )
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(profiles.WIN_EXPLORER_PROFILE, tree, shown_ids, _refs_for(tree))

    assert advertised == {"address_bar": "e3", "search_box": "e2"}
    assert pins["e3"] == profiles.PIN_PRIMARY and pins["e2"] == profiles.PIN_PRIMARY
    assert pins["e11"] == profiles.PIN_SELECTED and pins["e10"] == profiles.PIN_SECONDARY
    pinned_files = {f.id for f in files} & pins.keys()
    assert len(pinned_files) == 8
    assert pins["e35"] == profiles.PIN_SELECTED


@pytest.mark.parametrize(
    ("bundle_id", "addr_name"),
    [
        ("msedge.exe", "주소 및 검색 창"),
        ("chrome.exe", "Address and search bar"),
    ],
)
def test_win_browser_landmarks_and_text_render_pinning(bundle_id: str, addr_name: str) -> None:
    prof = profiles.for_bundle(bundle_id)
    assert prof is not None
    distractors = [
        UIElementNode(id=f"e{i}", role=Role.BUTTON, raw_role="Button", name=f"Toolbar Action {i}", ref=True)
        for i in range(10, 55)
    ]
    addr = UIElementNode(
        id="e60", role=Role.TEXTBOX, raw_role="Edit", name=addr_name, value="https://example.com", ref=True
    )
    tab = UIElementNode(
        id="e61", role=Role.TAB, raw_role="TabItem", name="Example", states=frozenset({State.SELECTED}), ref=True
    )
    tabs = UIElementNode(id="e62", role=Role.TABLIST, raw_role="Tab", children=[tab])
    doc = UIElementNode(id="e63", role=Role.DOCUMENT, raw_role="Document", name="Example Domain")
    tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="Window", name=prof.name, children=[*distractors, addr, tabs, doc]
    )
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(prof, tree, shown_ids, _refs_for(tree))
    assert advertised == {"address_bar": "e60"}
    assert pins["e60"] == profiles.PIN_PRIMARY
    assert pins["e61"] == profiles.PIN_SELECTED
    assert pins["e63"] == profiles.PIN_SECONDARY

    snap = Snapshot(
        snapshot_id="s1",
        created_at=0.0,
        app=prof.name,
        pid=100,
        bundle_id=bundle_id,
        window_id=202,
        window_title=prof.name,
    )
    out = text.render(Namespace(None), snap, tree, goal="Toolbar Action", pin=pins, landmarks=advertised)
    assert "landmarks: address_bar=@s1:e60" in out
    assert f'e60 textbox "{addr_name}"' in out


def test_win_vscode_landmarks_exclude_find_and_terminal() -> None:
    find_box = UIElementNode(id="e2", role=Role.TEXTBOX, raw_role="Edit", name="Find in Editor", ref=True)
    term_box = UIElementNode(id="e3", role=Role.TEXTBOX, raw_role="Edit", name="Terminal Editor", ref=True)
    code_box = UIElementNode(id="e4", role=Role.TEXTBOX, raw_role="Edit", name="profiles.py - 편집기", ref=True)
    tree_item = UIElementNode(id="e6", role=Role.TREEITEM, raw_role="TreeItem", name="profiles.py", ref=True)
    explorer = UIElementNode(id="e5", role=Role.TREE, raw_role="Tree", name="Files Explorer", children=[tree_item])
    status = UIElementNode(id="e7", role=Role.STATUS, raw_role="StatusBar", name="Status Bar")
    tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="Window",
        name="Visual Studio Code",
        children=[find_box, term_box, code_box, explorer, status],
    )
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(profiles.WIN_VSCODE_PROFILE, tree, shown_ids, _refs_for(tree))

    assert advertised == {"editor": "e4"}
    assert "e2" not in pins and "e3" not in pins
    assert pins["e4"] == profiles.PIN_PRIMARY
    assert pins["e5"] == profiles.PIN_SECONDARY and pins["e6"] == profiles.PIN_SECONDARY
    assert pins["e7"] == profiles.PIN_SECONDARY


def test_windows_profile_guides_use_windows_shortcuts_not_macos() -> None:
    win_profiles = (
        profiles.WIN_WORD_PROFILE,
        profiles.WIN_EXCEL_PROFILE,
        profiles.WIN_POWERPOINT_PROFILE,
        profiles.WIN_NOTEPAD_PROFILE,
        profiles.WIN_CALCULATOR_PROFILE,
        profiles.WIN_EXPLORER_PROFILE,
        profiles.WIN_EDGE_PROFILE,
        profiles.WIN_CHROME_PROFILE,
        profiles.WIN_VSCODE_PROFILE,
    )
    for prof in win_profiles:
        for has_run in (True, False):
            rendered = profiles.format_profile(prof, has_run=has_run)
            assert rendered.startswith(f"[profile: {prof.name} — {prof.tree_coverage}]")
            assert "cmd+" not in rendered
            assert "AX" not in rendered


# ---------------------------------------------------------------------------
# 4. cuop skills list & platform resolution (win32 vs darwin)
# ---------------------------------------------------------------------------


def test_skills_list_includes_cuop_windows_and_content_has_windows_details() -> None:
    env, code = cli.run(["skills", "list"])
    assert code == 0
    names = {row["name"] for row in env["data"]["skills"]}
    assert {"cuop", "cuop-macos", "cuop-windows"} <= names

    win_env, win_code = cli.run(["skills", "get", "windows"])
    assert win_code == 0
    assert win_env["data"]["name"] == "cuop-windows"
    content: str = win_env["data"]["content"]
    for expected_token in (
        "name: cuop-windows",
        "KEYEVENTF_UNICODE",
        "CUOP_ALLOW_APPS",
        "CUOP_OVERLAY=1",
        "alt+f4",
        "win+l",
        "calculatorapp.exe",
        "notepad.exe",
        "--surface dock",
        "--surface menu-bar-extras",
    ):
        assert expected_token in content


@pytest.mark.parametrize(
    ("plat", "expected_skill"),
    [
        ("win32", "cuop-windows"),
        ("darwin", "cuop-macos"),
    ],
)
def test_skills_platform_resolves_for_win32_and_darwin(
    monkeypatch: pytest.MonkeyPatch, plat: str, expected_skill: str
) -> None:
    try:
        monkeypatch.setattr(sys, "platform", plat)
        reloaded = importlib.reload(tools)
        assert reloaded.ALIASES["platform"] == expected_skill
        listed = reloaded.skills(cli.C.Ctx(), action="list")
        assert listed["aliases"]["platform"] == expected_skill
        got = reloaded.skills(cli.C.Ctx(), action="get", name="platform")
        assert got["name"] == expected_skill
        assert f"name: {expected_skill}" in got["content"]
    finally:
        monkeypatch.undo()
        importlib.reload(tools)
