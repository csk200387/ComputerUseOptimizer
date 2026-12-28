"""WBS 2.1 앱 프로필(App Profiles)과 actions.py 버그 수정 단위 테스트 — OS 독립(가짜 AX 객체만 사용)."""
# pyright: reportPrivateUsage=false

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import Client
from mcp.types import Implementation, TextContent

from cuop.desktop import actions as A
from cuop.desktop import cli, mcp, present, profiles, text
from cuop.desktop import commands as C
from cuop.desktop.errors import CuopError
from cuop.desktop.store import Namespace, RefEntry, Snapshot
from cuop.optimizer import jev
from cuop.optimizer.compress import render_diff
from cuop.optimizer.diff import diff as tree_diff
from cuop.optimizer.filter import task_filter
from cuop.schema import Bounds, Role, State, UIElementNode, UISnapshot

MACOS_ONLY = pytest.mark.skipif(sys.platform != "darwin", reason="macOS AX/CGEvent test")


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("CUOP_HOME", str(home))
    monkeypatch.setenv("CUOP_OVERLAY", "0")
    for key in ("CUOP_SESSION", "CUOP_ALLOW_APPS", "CUOP_JEV", "CUOP_STEP_LOG"):
        monkeypatch.delenv(key, raising=False)
    text._jev_cache.clear()
    return home


def _ref_entry(
    node: UIElementNode,
    *,
    pid: int = 1,
    token: str | None = "tok",
    unique: bool = True,
    window_id: int | None = 11,
) -> RefEntry:
    return RefEntry(
        token=token,
        pid=pid,
        role=node.role.value,
        raw_role=node.raw_role,
        name=node.name,
        native_id=node.native_id,
        window_id=window_id,
        unique=unique,
    )


def _refs_for(tree: UIElementNode, *, token: str | None = "tok", unique: bool = True) -> dict[str, RefEntry]:
    return {
        n.id: _ref_entry(n, token=f"{token}-{n.id}" if token is not None else None, unique=unique) for n in tree.walk()
    }


def _number_tree(root: UIElementNode) -> tuple[UIElementNode, int]:
    """수집기 출력처럼 전위 순회 임시 id('#0', '#1', ...)를 매긴다."""
    counter = [0]

    def walk(node: UIElementNode) -> UIElementNode:
        idx = counter[0]
        counter[0] += 1
        return node.model_copy(update={"id": f"#{idx}", "children": [walk(c) for c in node.children]})

    return walk(root), counter[0]


# ---------------------------------------------------------------------------
# 1. profiles.resolve_landmarks
# ---------------------------------------------------------------------------


def test_excel_landmarks_by_native_id_and_non_advertised_pins() -> None:
    name_box = UIElementNode(
        id="e2", role=Role.COMBOBOX, raw_role="AXComboBox", name="LocalizedElsewhere", native_id="NameBox", ref=True
    )
    formula = UIElementNode(
        id="e3",
        role=Role.TEXTBOX,
        raw_role="AXTextArea",
        name="OtherTitle",
        native_id="XLFormulaEditor",
        value="=SUM(A1:A3)",
        ref=True,
    )
    grid = UIElementNode(id="e4", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="시트")
    sum_btn = UIElementNode(id="e5", role=Role.BUTTON, raw_role="AXButton", name="합계: 21", ref=True)
    avg_btn = UIElementNode(id="e6", role=Role.BUTTON, raw_role="AXButton", name="평균: 7", ref=True)
    cnt_btn = UIElementNode(id="e7", role=Role.BUTTON, raw_role="AXButton", name="Count: 3", ref=True)
    zoom_btn = UIElementNode(id="e8", role=Role.BUTTON, raw_role="AXButton", name="확대/축소", ref=True)
    tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[name_box, formula, grid, sum_btn, avg_btn, cnt_btn, zoom_btn],
    )
    shown_ids = {n.id for n in tree.walk()}
    refs = _refs_for(tree)

    pins, advertised = profiles.resolve_landmarks(profiles.EXCEL_PROFILE, tree, shown_ids, refs)

    assert advertised == {"name_box": "e2", "formula_bar": "e3"}
    assert pins == {
        "e2": profiles.PIN_PRIMARY,
        "e3": profiles.PIN_PRIMARY,
        "e4": profiles.PIN_SECONDARY,
        "e5": profiles.PIN_SECONDARY,
        "e6": profiles.PIN_SECONDARY,
        "e7": profiles.PIN_SECONDARY,
    }
    assert "e8" not in pins
    assert "grid" not in advertised and "status_summary" not in advertised


@pytest.mark.parametrize(
    ("nb_name", "fb_name", "status_name"),
    [
        ("이름 상자", "수식 입력줄", "합계: 21"),
        ("Name Box", "Formula Bar", "Sum: 21"),
    ],
)
def test_excel_landmarks_localized_name_fallback_without_native_id(
    nb_name: str, fb_name: str, status_name: str
) -> None:
    name_box = UIElementNode(id="e2", role=Role.COMBOBOX, raw_role="AXComboBox", name=nb_name, ref=True)
    formula = UIElementNode(id="e3", role=Role.TEXTBOX, raw_role="AXTextArea", name=fb_name, ref=True)
    status = UIElementNode(id="e4", role=Role.BUTTON, raw_role="AXButton", name=status_name, ref=True)
    tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="AXWindow", name="Book1.xlsx", children=[name_box, formula, status]
    )
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(profiles.EXCEL_PROFILE, tree, shown_ids, _refs_for(tree))

    assert advertised == {"name_box": "e2", "formula_bar": "e3"}
    assert pins == {
        "e2": profiles.PIN_PRIMARY,
        "e3": profiles.PIN_PRIMARY,
        "e4": profiles.PIN_SECONDARY,
    }
    assert "status_summary" not in advertised


def test_powerpoint_slide_editor_resolves_parent_scrollarea_even_when_layout_stripped_and_excludes_notes_outline() -> (
    None
):
    outline_layout = UIElementNode(id="e11", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="개요 창", ref=False)
    outline_scroll = UIElementNode(
        id="e10", role=Role.SCROLLAREA, raw_role="AXScrollArea", name="개요", ref=True, children=[outline_layout]
    )
    en_outline_layout = UIElementNode(
        id="e13", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="Outline", ref=False
    )
    en_outline_scroll = UIElementNode(
        id="e12",
        role=Role.SCROLLAREA,
        raw_role="AXScrollArea",
        name="Outline Pane",
        ref=True,
        children=[en_outline_layout],
    )
    notes_layout = UIElementNode(id="e21", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="노트 창", ref=False)
    notes_scroll = UIElementNode(
        id="e20", role=Role.SCROLLAREA, raw_role="AXScrollArea", name="노트", ref=True, children=[notes_layout]
    )
    en_notes_layout = UIElementNode(id="e23", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="Notes", ref=False)
    en_notes_scroll = UIElementNode(
        id="e22", role=Role.SCROLLAREA, raw_role="AXScrollArea", name="Notes Pane", ref=True, children=[en_notes_layout]
    )
    # 실제 슬라이드 편집기: AXScrollArea > AXGroup > AXLayoutArea(ref=False)
    slide_layout = UIElementNode(
        id="e32", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="슬라이드 편집기", ref=False
    )
    slide_group = UIElementNode(id="e31", role=Role.GROUP, raw_role="AXGroup", ref=False, children=[slide_layout])
    slide_scroll = UIElementNode(
        id="e30", role=Role.SCROLLAREA, raw_role="AXScrollArea", ref=True, children=[slide_group]
    )
    new_slide = UIElementNode(id="e40", role=Role.MENUBUTTON, raw_role="AXMenuButton", name="새 슬라이드", ref=True)

    full_tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Deck.pptx",
        children=[outline_scroll, en_outline_scroll, notes_scroll, en_notes_scroll, slide_scroll, new_slide],
    )
    # interactive_only=True가 ref=False인 AXLayoutArea를 제거해도 full_tree 구조 매칭으로 부모 AXScrollArea를 찾는다
    shown = present.interactive_only(full_tree)
    assert shown is not None
    shown_ids = {n.id for n in shown.walk()}
    assert "e32" not in shown_ids and "e30" in shown_ids

    pins, advertised = profiles.resolve_landmarks(
        profiles.POWERPOINT_PROFILE, full_tree, shown_ids, _refs_for(full_tree)
    )

    assert advertised == {"slide_editor": "e30", "new_slide": "e40"}
    assert pins == {"e30": profiles.PIN_PRIMARY, "e40": profiles.PIN_PRIMARY}
    assert "e32" not in pins  # shown_ids에 없는 노드는 pins에도 넣지 않는다
    assert not ({"e10", "e11", "e12", "e13", "e20", "e21", "e22", "e23"} & pins.keys())


@pytest.mark.parametrize(
    ("native_id", "raw_role", "name"),
    [
        ("PPT.SlideNavigationCollectionView", "AXCollectionList", None),
        (None, "AXList/AXCollectionList", "축소판"),
        (None, "AXList/AXCollectionList", "Thumbnails"),
    ],
)
def test_powerpoint_thumbnails_pin_and_cap_prioritizing_selected_and_focused(
    native_id: str | None, raw_role: str, name: str | None
) -> None:
    cells: list[UIElementNode] = []
    for i in range(1, 21):
        states: frozenset[State] = frozenset()
        if i == 7:
            states = frozenset({State.SELECTED})
        elif i == 12:
            states = frozenset({State.FOCUSED})
        cells.append(
            UIElementNode(
                id=f"e{100 + i}",
                role=Role.CELL,
                raw_role="AXCell",
                name=f"슬라이드 {i}",
                states=states,
                ref=True,
            )
        )
    nav = UIElementNode(
        id="e50",
        role=Role.LIST,
        raw_role=raw_role,
        name=name,
        native_id=native_id,
        ref=True,
        children=cells,
    )
    tree = UIElementNode(id="e1", role=Role.WINDOW, raw_role="AXWindow", name="Deck.pptx", children=[nav])
    shown_ids = {n.id for n in tree.walk()}

    pins, advertised = profiles.resolve_landmarks(profiles.POWERPOINT_PROFILE, tree, shown_ids, _refs_for(tree))

    assert "thumbnails" not in advertised
    assert pins["e50"] == profiles.PIN_SECONDARY
    pinned_cells = set(pins) - {"e50"}
    assert len(pinned_cells) == 6
    # 선택(7) · 포커스(12) 최우선(PIN_SELECTED=5) + 남은 4칸은 맨 앞(1) + 끝쪽(18, 19, 20)(PIN_SECONDARY=4)
    assert pinned_cells == {"e107", "e112", "e101", "e118", "e119", "e120"}
    assert pins["e107"] == profiles.PIN_SELECTED and pins["e112"] == profiles.PIN_SELECTED
    for cid in ("e101", "e118", "e119", "e120"):
        assert pins[cid] == profiles.PIN_SECONDARY


def test_resolve_landmarks_advertises_only_resolvable_refs() -> None:
    nb = UIElementNode(id="e2", role=Role.COMBOBOX, raw_role="AXComboBox", native_id="NameBox", ref=True)
    fb = UIElementNode(id="e3", role=Role.TEXTBOX, raw_role="AXTextArea", native_id="XLFormulaEditor", ref=True)
    tree = UIElementNode(id="e1", role=Role.WINDOW, raw_role="AXWindow", name="Book1", children=[nb, fb])
    shown_ids = {n.id for n in tree.walk()}

    # 1) 토큰 없음 + unique=False → 보조 pin은 되지만 landmarks:에는 알리지 않는다
    refs_unproven = {
        "e2": _ref_entry(nb, token=None, unique=False, window_id=11),
        "e3": _ref_entry(fb, token=None, unique=False, window_id=11),
    }
    pins, advertised = profiles.resolve_landmarks(profiles.EXCEL_PROFILE, tree, shown_ids, refs_unproven)
    assert pins == {"e2": profiles.PIN_SECONDARY, "e3": profiles.PIN_SECONDARY}
    assert advertised == {}
    assert profiles.format_landmarks(advertised, "s1", shown_ids) == ""

    # 2) 토큰 없음 + unique=True여도 window_id=None이면 resolve_ref 불가 → 알리지 않는다
    refs_no_wid = {
        "e2": _ref_entry(nb, token=None, unique=True, window_id=None),
        "e3": _ref_entry(fb, token=None, unique=True, window_id=None),
    }
    pins_no_wid, adv_no_wid = profiles.resolve_landmarks(profiles.EXCEL_PROFILE, tree, shown_ids, refs_no_wid)
    assert pins_no_wid == {"e2": profiles.PIN_SECONDARY, "e3": profiles.PIN_SECONDARY}
    assert adv_no_wid == {}

    # 3) 토큰 없음 + unique=True + window_id 있음 OR 토큰 있음(unique=False, window_id=None) → 재식별 가능하므로 알린다
    refs_mixed = {
        "e2": _ref_entry(nb, token=None, unique=True, window_id=11),
        "e3": _ref_entry(fb, token="deadbeef", unique=False, window_id=None),
    }
    pins_ok, advertised = profiles.resolve_landmarks(profiles.EXCEL_PROFILE, tree, shown_ids, refs_mixed)
    assert pins_ok == {"e2": profiles.PIN_PRIMARY, "e3": profiles.PIN_PRIMARY}
    assert advertised == {"name_box": "e2", "formula_bar": "e3"}
    assert profiles.format_landmarks(advertised, "s1", {"e2", "e3"}) == "landmarks: name_box=@s1:e2, formula_bar=@s1:e3"
    # 출력 트리에서 빠진 e3는 format_landmarks에서 제외된다
    assert profiles.format_landmarks(advertised, "s1", {"e2"}) == "landmarks: name_box=@s1:e2"


def test_resolve_landmarks_continues_past_hidden_or_unresolvable_candidate_to_second_or_fallback() -> None:
    """P2 #7: 앞선 NameBox 후보가 숨었거나 재식별 불가능하면 label을 소비하지 않고 다음 후보 · 폴백으로 진행한다."""
    nb_first = UIElementNode(id="e2", role=Role.COMBOBOX, raw_role="AXComboBox", native_id="NameBox", ref=True)
    nb_second = UIElementNode(id="e3", role=Role.COMBOBOX, raw_role="AXComboBox", native_id="NameBox", ref=True)
    tree = UIElementNode(id="e1", role=Role.WINDOW, raw_role="AXWindow", name="Book1", children=[nb_first, nb_second])

    # 1) 첫 후보가 재식별 불가(token=None, unique=False) → 두 번째 후보로 진행
    refs_unresolvable_first = {
        "e2": _ref_entry(nb_first, token=None, unique=False),
        "e3": _ref_entry(nb_second, token="tok-e3", unique=True),
    }
    pins1, adv1 = profiles.resolve_landmarks(profiles.EXCEL_PROFILE, tree, {"e1", "e2", "e3"}, refs_unresolvable_first)
    assert adv1 == {"name_box": "e3"}
    assert pins1["e3"] == profiles.PIN_PRIMARY and pins1["e2"] == profiles.PIN_SECONDARY

    # 2) 첫 후보가 shown_ids에서 빠짐(숨음) → 두 번째 후보로 진행
    pins2, adv2 = profiles.resolve_landmarks(profiles.EXCEL_PROFILE, tree, {"e1", "e3"}, _refs_for(tree))
    assert adv2 == {"name_box": "e3"}
    assert "e2" not in pins2 and pins2["e3"] == profiles.PIN_PRIMARY

    # 3) native_id="NameBox" 후보가 재식별 불가이고 다른 native_id 후보는 없을 때 → 지역화 이름 폴백 규칙으로 진행
    nb_fallback = UIElementNode(id="e4", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", ref=True)
    tree_fb = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="AXWindow", name="Book1", children=[nb_first, nb_fallback]
    )
    refs_fb = {
        "e2": _ref_entry(nb_first, token=None, unique=False),
        "e4": _ref_entry(nb_fallback, token="tok-e4", unique=True),
    }
    pins3, adv3 = profiles.resolve_landmarks(profiles.EXCEL_PROFILE, tree_fb, {"e1", "e2", "e4"}, refs_fb)
    assert adv3 == {"name_box": "e4"}
    assert pins3["e4"] == profiles.PIN_PRIMARY


def test_resolvable_requires_window_id_for_tokenless_and_resolve_ref_matches_named_textbox_combobox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #8: 토큰 없는 unique=True는 window_id가 있어야 공개, 이름 있는 textbox/combobox는 stable_name으로 복원."""
    nb = UIElementNode(id="e2", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", ref=True)
    fb = UIElementNode(id="e3", role=Role.TEXTBOX, raw_role="AXTextArea", name="수식 입력줄", ref=True)
    assert not profiles._resolvable(_ref_entry(nb, token=None, unique=True, window_id=None))
    assert profiles._resolvable(_ref_entry(nb, token=None, unique=True, window_id=101))

    ns = Namespace(None)
    sid, _ = ns.allocate([])
    snap = Snapshot(
        snapshot_id=sid,
        created_at=0.0,
        app="Microsoft Excel",
        pid=42,
        bundle_id="com.microsoft.Excel",
        window_id=101,
        refs={
            "e2": _ref_entry(nb, pid=42, token=None, unique=True, window_id=101),
            "e3": _ref_entry(fb, pid=42, token=None, unique=True, window_id=101),
        },
    )
    ns.save(snap)

    live_nb_el, live_fb_el = object(), object()
    # 라이브 트리에서 이름이 바뀌어도(값이 이름에 섞이는 combobox/textbox) stable_name=None으로 유일하게 매칭된다
    live_tree = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[
            UIElementNode(id="#1", role=Role.COMBOBOX, raw_role="AXComboBox", name="B2", ref=True),
            UIElementNode(id="#2", role=Role.TEXTBOX, raw_role="AXTextArea", name="=SUM(A1:A3)", ref=True),
        ],
    )
    live_walk = SimpleNamespace(complete=True, elements=[object(), live_nb_el, live_fb_el])

    def allowed(_pid: int) -> None:
        return None

    def process_start(_pid: int) -> None:
        return None

    def window_by_id(wid: int, pid: int | None = None) -> Any:
        assert (wid, pid) == (101, 42)
        return SimpleNamespace(el="live-win")

    def read_tree(_el: object, **_: Any) -> tuple[UIElementNode, Any]:
        return live_tree, live_walk

    fake_ax = SimpleNamespace(
        allowed=allowed,
        process_start=process_start,
        window_by_id=window_by_id,
        read_tree=read_tree,
        HAS_TOKENS=False,
    )
    monkeypatch.setattr(C, "ax", lambda: fake_ax)

    _, _, _, got_nb = C.resolve_ref(ns, f"@{sid}:e2")
    _, _, _, got_fb = C.resolve_ref(ns, f"@{sid}:e3")
    assert got_nb is live_nb_el and got_fb is live_fb_el


def test_resolve_landmarks_excludes_parent_scrollarea_matching_exclude_names() -> None:
    """R2 P2 #1: 자식 AXLayoutArea에 'Slide'가 들어 있어도 부모 AXScrollArea 이름이 exclude_names면 제외한다."""
    ko_notes_layout = UIElementNode(id="e11", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="Slide", ref=False)
    ko_notes_scroll = UIElementNode(
        id="e10", role=Role.SCROLLAREA, raw_role="AXScrollArea", name="노트 창", ref=True, children=[ko_notes_layout]
    )
    en_notes_layout = UIElementNode(id="e21", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="Slide 1", ref=False)
    en_notes_scroll = UIElementNode(
        id="e20", role=Role.SCROLLAREA, raw_role="AXScrollArea", name="Notes", ref=True, children=[en_notes_layout]
    )
    real_layout = UIElementNode(id="e31", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="Slide 1 of 2", ref=False)
    real_scroll = UIElementNode(
        id="e30", role=Role.SCROLLAREA, raw_role="AXScrollArea", name="Canvas", ref=True, children=[real_layout]
    )
    full_tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Deck.pptx",
        children=[ko_notes_scroll, en_notes_scroll, real_scroll],
    )
    shown_ids = {n.id for n in full_tree.walk()}
    pins, advertised = profiles.resolve_landmarks(
        profiles.POWERPOINT_PROFILE, full_tree, shown_ids, _refs_for(full_tree)
    )
    assert advertised == {"slide_editor": "e30"}
    assert "e10" not in pins and "e20" not in pins and pins["e30"] == profiles.PIN_PRIMARY


def test_commands_snapshot_skips_pruned_closed_menu_landmark_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2 P2 #5: 첫 NameBox가 닫힌 메뉴(크기 0, prune 제거) 안에 있으면 두 번째 보이는 NameBox를 알린다."""
    closed_menu_nb = UIElementNode(
        id="#2", role=Role.COMBOBOX, raw_role="AXComboBox", name="숨은 상자", native_id="NameBox", ref=True
    )
    closed_menu = UIElementNode(
        id="#1",
        role=Role.MENU,
        raw_role="AXMenu",
        bounds=Bounds(x=0, y=0, w=0, h=0),
        children=[closed_menu_nb],
    )
    visible_nb = UIElementNode(
        id="#3",
        role=Role.COMBOBOX,
        raw_role="AXComboBox",
        name="이름 상자",
        value="A1",
        native_id="NameBox",
        ref=True,
    )
    root = UIElementNode(
        id="#0",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[closed_menu, visible_nb],
    )
    walk = SimpleNamespace(complete=True, tokens=["tok-0", "tok-1", "tok-2", "tok-3"], count=4)
    excel_app = SimpleNamespace(name="Microsoft Excel", pid=1, bundle_id="com.microsoft.Excel", policy=0)
    win = SimpleNamespace(
        el="win-1", id=101, pid=1, title="Book1.xlsx", subrole="AXStandardWindow", minimized=False, focused=True
    )

    def find_app(_q: str) -> Any:
        return excel_app

    def pick_window(_pid: int, _name: str) -> Any:
        return win

    def read_tree(_el: object, **_: Any) -> tuple[UIElementNode, Any]:
        return root, walk

    def allowed(_pid: int) -> None:
        return None

    def nothing(*_: Any) -> None:
        return None

    def is_frontmost(_pid: int) -> bool:
        return True

    fake_ax = SimpleNamespace(
        find_app=find_app,
        pick_window=pick_window,
        read_tree=read_tree,
        allowed=allowed,
        renderer=nothing,
        process_start=nothing,
        is_frontmost=is_frontmost,
        AXUIElementCreateApplication=nothing,
    )
    monkeypatch.setattr(C, "ax", lambda: fake_ax)

    data = C.snapshot(C.Ctx(fmt="text"), app="Microsoft Excel")
    out = str(data["text"])
    sid = str(data["snapshot_id"])
    # 닫힌 메뉴(숨은 상자)는 prune에서 제거되므로 보이는 '이름 상자'의 ref가 landmarks:에 실린다
    assert "숨은 상자" not in out
    visible_line = next(line for line in out.splitlines() if 'combobox "이름 상자"' in line)
    visible_eid = visible_line.split()[0]
    assert f"landmarks: name_box=@{sid}:{visible_eid}" in out


# ---------------------------------------------------------------------------
# 2. text.render + filter.task_filter
# ---------------------------------------------------------------------------


def _make_snapshot(sid: str, app: str = "Microsoft Excel", bundle_id: str | None = "com.microsoft.Excel") -> Snapshot:
    return Snapshot(
        snapshot_id=sid,
        created_at=0.0,
        app=app,
        pid=10,
        bundle_id=bundle_id,
        window_id=101,
        window_title="Book1.xlsx",
    )


def test_english_goal_on_korean_excel_retains_pinned_landmarks_and_header() -> None:
    distractors = [
        UIElementNode(
            id=f"e{i}",
            role=Role.BUTTON,
            raw_role="AXButton",
            name=f"Name Box B2 Action {i}",
            ref=True,
        )
        for i in range(10, 55)
    ]
    name_box = UIElementNode(
        id="e60", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", value="A1", native_id="NameBox", ref=True
    )
    formula = UIElementNode(
        id="e61",
        role=Role.TEXTBOX,
        raw_role="AXTextArea",
        name="수식 입력줄",
        value="=SUM(A1:A3)",
        native_id="XLFormulaEditor",
        ref=True,
    )
    status = UIElementNode(id="e62", role=Role.BUTTON, raw_role="AXButton", name="합계: 21", ref=True)
    tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[*distractors, name_box, formula, status],
    )
    shown_ids = {n.id for n in tree.walk()}
    pin_ids, advertised = profiles.resolve_landmarks(profiles.EXCEL_PROFILE, tree, shown_ids, _refs_for(tree))

    out = text.render(
        Namespace(None),
        _make_snapshot("s1"),
        tree,
        goal="Name Box B2",
        pin=pin_ids,
        landmarks=advertised,
    )

    assert "landmarks: name_box=@s1:e60, formula_bar=@s1:e61" in out
    assert 'e60 combobox "이름 상자"' in out
    assert 'e61 textbox "수식 입력줄"' in out
    assert 'e62 button "합계: 21"' in out
    assert text.tokens(out) <= text.BUDGET


def test_pinned_ids_bypass_seen_suppression_and_jev_scores() -> None:
    kids = [
        UIElementNode(
            id=f"e{i}",
            role=Role.BUTTON,
            raw_role="AXButton",
            name=f"버튼 {i}",
            states=frozenset({State.FOCUSED}) if i == 8 else frozenset(),
        )
        for i in range(1, 11)
    ]
    view = UISnapshot(
        id="@s1",
        platform="macos",
        app="Excel",
        root=UIElementNode(id="e0", role=Role.WINDOW, raw_role="AXWindow", name="Book1", children=kids),
    )
    scores = {f"e{i}": 0.99 for i in range(1, 9)} | {"e9": 0.0, "e10": 0.0}
    seen = {"e1", "e2", "e9", "e10"}

    # budget=2: pin(점수 4)이 seen 억제, Jev 0.99 vs 0.0, 심지어 포커스(점수 3)까지 모두 이긴다
    picked2 = task_filter(view, "무관한 목표", set(), seen=seen, budget=2, scores=scores, pin={"e9", "e10"})
    assert [n.id for n in picked2.root.walk() if n.id != "e0"] == ["e9", "e10"]

    # budget=4: pin(e9, e10) → 포커스(e8) → 미관찰 최고 Jev(e3); seen에 있던 e1/e2는 계속 억제된다
    picked4 = task_filter(view, "무관한 목표", set(), seen=seen, budget=4, scores=scores, pin={"e9", "e10"})
    ids4 = [n.id for n in picked4.root.walk() if n.id != "e0"]
    assert ids4 == ["e3", "e8", "e9", "e10"]
    assert "e1" not in ids4 and "e2" not in ids4


def _long_button(eid: str, idx: int) -> UIElementNode:
    # MAX_TEXT=80 절단 안에서 각 줄이 ~45토큰 이상 되도록 구성
    return UIElementNode(
        id=eid,
        role=Role.BUTTON,
        raw_role="AXButton",
        name=f"report 항목 {idx:02d} " + "가나다라마바사아자차카타파하" * 4,
        value=f"결과값 {idx:02d} " + "에이비씨디이에프지" * 6,
        ref=True,
    )


def test_oversized_explicit_goal_and_diff_views_stay_within_budget() -> None:
    ns = Namespace(None)

    # 1) 명시적 goal 뷰가 budget=30으로 900토큰을 넘을 때 cap 축소로 BUDGET 이내 유지
    many_tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Big",
        children=[_long_button(f"e{i}", i) for i in range(2, 42)],
    )
    out_goal = text.render(ns, _make_snapshot("s1"), many_tree, goal="report")
    assert out_goal.startswith("[@s1] ")
    assert text.tokens(out_goal) <= text.BUDGET

    # 2) 극단적 명시적 goal 뷰(cap=6도 조상 체인 때문에 > 900토큰) → skeleton 폴백으로 BUDGET 이내 유지
    chains: list[UIElementNode] = []
    nid = 10
    for i in range(10):
        leaf = _long_button(f"e{nid}", i)
        nid += 1
        cur = leaf
        for depth in range(5):
            cur = UIElementNode(
                id=f"e{nid}",
                role=Role.GROUP,
                raw_role="AXGroup",
                name=f"영역 {i}-{depth} " + "가나다라마바사아자차카타파하" * 4,
                children=[cur],
            )
            nid += 1
        chains.append(cur)
    deep_tree = UIElementNode(id="e1", role=Role.WINDOW, raw_role="AXWindow", name="Deep", children=chains)
    out_skel = text.render(
        Namespace(None),
        _make_snapshot("s2"),
        deep_tree,
        goal="report",
        landmarks={"name_box": "e10"},
    )
    assert "skeleton: over 900 tokens" in out_skel
    assert text.tokens(out_skel) <= text.BUDGET

    # 3) Diff 뷰 자체가 > 900토큰일 때 Diff를 버리고 예산 안의 새 전체 뷰를 보낸다
    ns_diff = Namespace(None)
    base_tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="AXWindow", name="Grow", children=[_long_button("e2", 0)]
    )
    first = text.render(ns_diff, _make_snapshot("s3"), base_tree, goal="report")
    assert first.startswith("[@s3] ")

    grown_tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Grow",
        children=[_long_button("e2", 0), *[_long_button(f"e{i}", i) for i in range(3, 35)]],
    )
    # 실제로 30개 변경 Diff가 BUDGET을 넘는지 사전 검증
    base_view = UISnapshot(id="@s3", platform="macos", app="Microsoft Excel", window="Book1.xlsx", root=base_tree)
    grown_view = UISnapshot(id="@s4", platform="macos", app="Microsoft Excel", window="Book1.xlsx", root=grown_tree)
    filtered_30 = task_filter(grown_view, "report", {"e1", "e2"}, set(), budget=30)
    raw_diff = render_diff(filtered_30, tree_diff(base_view, filtered_30))
    assert text.tokens(raw_diff) > text.BUDGET

    second = text.render(ns_diff, _make_snapshot("s4"), grown_tree, goal="report", want_diff=True)
    assert " since @" not in second
    assert second.startswith("[@s4] ")
    assert text.tokens(second) <= text.BUDGET


def test_fresh_full_view_reflects_changed_landmark_refs() -> None:
    ns = Namespace(None)
    tree1 = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[
            UIElementNode(id="e2", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", ref=True),
        ],
    )
    out1 = text.render(ns, _make_snapshot("s1"), tree1, goal=None, landmarks={"name_box": "e2"})
    assert "landmarks: name_box=@s1:e2" in out1

    tree2 = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[
            UIElementNode(id="e5", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", ref=True),
        ],
    )
    out2 = text.render(ns, _make_snapshot("s2"), tree2, goal=None, want_diff=False, landmarks={"name_box": "e5"})
    assert "landmarks: name_box=@s2:e5" in out2
    assert "@s1:e2" not in out2 and "e2" not in out2

    # goal이 바뀌어 Diff가 전체 뷰로 돌아갈 때도 새 랜드마크 ref를 반영한다
    tree3 = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[
            UIElementNode(id="e8", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", ref=True),
        ],
    )
    out3 = text.render(
        ns,
        _make_snapshot("s3"),
        tree3,
        goal="이름",
        want_diff=True,
        pin={"e8"},
        landmarks={"name_box": "e8"},
    )
    assert "landmarks: name_box=@s3:e8" in out3


def test_render_enforces_budget_with_emoji_names_and_unbounded_window_title() -> None:
    """P2 #4: 긴 이모지 이름 · 값과 2000자 창 제목이어도 항상 BUDGET(900토큰) 이하로 자른다."""
    long_title = "📊🚀🎉" * 700  # > 2000자
    snap = Snapshot(
        snapshot_id="s1",
        created_at=0.0,
        app="Microsoft Excel",
        pid=10,
        bundle_id="com.microsoft.Excel",
        window_id=101,
        window_title=long_title,
    )
    emoji_kids = [
        UIElementNode(
            id=f"e{i}",
            role=Role.BUTTON,
            raw_role="AXButton",
            name="🎉🚀🔥✨💯🎯" * 20,
            value="🥳🌟⚡🧩🔮🎵" * 20,
            ref=True,
        )
        for i in range(2, 42)
    ]
    tree = UIElementNode(id="e1", role=Role.WINDOW, raw_role="AXWindow", name=long_title, children=emoji_kids)
    assert len(text.header(snap)) < 160 and "…" in text.header(snap)

    for goal in (None, "🎉"):
        out = text.render(Namespace(None), snap, tree, goal=goal, landmarks={"name_box": "e2"})
        assert text.tokens(out) <= text.BUDGET


def test_diff_emits_landmarks_when_changed_and_omits_when_unchanged() -> None:
    """P2 #5: Diff 사이 랜드마크 ref가 바뀌면 새 landmarks: 줄을 내보내고, 같으면 반복하지 않는다."""
    ns = Namespace(None)
    tree1 = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[
            UIElementNode(id="e2", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", value="A1", ref=True),
            UIElementNode(id="e9", role=Role.BUTTON, raw_role="AXButton", name="Bold", value="0", ref=True),
        ],
    )
    out1 = text.render(ns, _make_snapshot("s1"), tree1, goal=None, landmarks={"name_box": "e2"})
    assert "landmarks: name_box=@s1:e2" in out1

    # s2: name_box가 e2 → e3로 변경된 Diff → 새 landmarks: 줄을 반드시 출력한다
    tree2 = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[
            UIElementNode(id="e3", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", value="B2", ref=True),
            UIElementNode(id="e9", role=Role.BUTTON, raw_role="AXButton", name="Bold", value="0", ref=True),
        ],
    )
    out2 = text.render(ns, _make_snapshot("s2"), tree2, goal=None, want_diff=True, landmarks={"name_box": "e3"})
    lines2 = out2.splitlines()
    assert lines2[0].startswith("[@s2 since @s1]")
    assert lines2[1] == "landmarks: name_box=@s2:e3"

    # s3: name_box는 그대로 e3, 다른 버튼 값만 바뀐 Diff → landmarks:를 반복하지 않는다
    tree3 = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[
            UIElementNode(id="e3", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", value="B2", ref=True),
            UIElementNode(id="e9", role=Role.BUTTON, raw_role="AXButton", name="Bold", value="1", ref=True),
        ],
    )
    out3 = text.render(ns, _make_snapshot("s3"), tree3, goal=None, want_diff=True, landmarks={"name_box": "e3"})
    assert out3.splitlines()[0].startswith("[@s3 since @s2]")
    assert "landmarks:" not in out3 and '~ e9 ="1"' in out3


def test_tiered_pins_beat_earlier_thumbnails_in_task_filter_and_skeleton() -> None:
    """P2 #6: PIN_PRIMARY(6) · PIN_SELECTED(5)가 앞선 축소판(PIN_SECONDARY=4)을 task_filter · skeleton에서 이긴다."""
    thumbs = [
        UIElementNode(
            id=f"e{100 + i}",
            role=Role.CELL,
            raw_role="AXCell",
            name=f"슬라이드 {i}",
            states=frozenset({State.SELECTED}) if i == 7 else frozenset(),
            ref=True,
        )
        for i in range(1, 21)
    ]
    nav = UIElementNode(
        id="e50",
        role=Role.LIST,
        raw_role="AXCollectionList",
        native_id="PPT.SlideNavigationCollectionView",
        ref=True,
        children=thumbs,
    )
    distractors = [
        UIElementNode(id=f"e{10 + i}", role=Role.GROUP, raw_role="AXGroup", name=f"Toolbar {i}") for i in range(5)
    ]
    slide_layout = UIElementNode(
        id="e81", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="슬라이드 편집기", ref=False
    )
    slide_scroll = UIElementNode(
        id="e80", role=Role.SCROLLAREA, raw_role="AXScrollArea", ref=True, children=[slide_layout]
    )
    new_slide = UIElementNode(id="e90", role=Role.MENUBUTTON, raw_role="AXMenuButton", name="새 슬라이드", ref=True)

    # 축소판 · 툴바가 문서 순서상 앞, slide_editor(e80) · new_slide(e90)가 맨 뒤
    full_tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Deck.pptx",
        children=[*distractors, nav, slide_scroll, new_slide],
    )
    shown_ids = {n.id for n in full_tree.walk()}
    pins, advertised = profiles.resolve_landmarks(
        profiles.POWERPOINT_PROFILE, full_tree, shown_ids, _refs_for(full_tree)
    )
    assert advertised == {"slide_editor": "e80", "new_slide": "e90"}
    assert pins["e80"] == profiles.PIN_PRIMARY and pins["e90"] == profiles.PIN_PRIMARY
    assert pins["e107"] == profiles.PIN_SELECTED
    assert pins["e50"] == profiles.PIN_SECONDARY and pins["e101"] == profiles.PIN_SECONDARY

    # 1) task_filter(cap=6): primary(e80, e90) + selected(e107)가 앞선 일반 축소판보다 우선해 반드시 생존한다
    view = UISnapshot(id="@s1", platform="macos", app="Microsoft PowerPoint", window="Deck.pptx", root=full_tree)
    filtered = task_filter(view, goal="", keep=set(), budget=6, pin=pins)
    kept_ids = {n.id for n in filtered.root.walk()}
    assert {"e80", "e90", "e107"} <= kept_ids

    # 2) skeleton(width=3): width 절단에서도 pin 우선순위 순으로 nav(e50 > e107), slide_editor(e80), new_slide(e90) 생존
    skel = text.skeleton(full_tree, depth=3, width=3, pin_map=pins)
    top_ids = [c.id for c in skel.children]
    assert top_ids == ["e50", "e80", "e90"]
    skel_nav = skel.children[0]
    assert "e107" in {c.id for c in skel_nav.children}


def test_diff_emits_landmarks_none_when_last_landmark_clears_and_does_not_repeat() -> None:
    """R2 P2 #3: Diff에서 마지막 랜드마크 매핑이 사라지면 `landmarks: (none)`을 1회 출력하고 다음 Diff엔 반복 안 함."""
    ns = Namespace(None)
    tree1 = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[
            UIElementNode(id="e2", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", value="A1", ref=True),
            UIElementNode(id="e9", role=Role.BUTTON, raw_role="AXButton", name="Bold", value="0", ref=True),
        ],
    )
    out1 = text.render(ns, _make_snapshot("s1"), tree1, goal=None, landmarks={"name_box": "e2"})
    assert "landmarks: name_box=@s1:e2" in out1

    # s2: e2는 트리에 남아 있지만 landmarks 매핑이 비어짐 → Diff에 `landmarks: (none)` 출력
    out2 = text.render(ns, _make_snapshot("s2"), tree1, goal=None, want_diff=True, landmarks={})
    lines2 = out2.splitlines()
    assert lines2[0].startswith("[@s2 since @s1]")
    assert lines2[1] == "landmarks: (none)"

    # s3: landmarks가 계속 비어 있는 다음 Diff → `landmarks: (none)`을 반복하지 않는다
    tree3 = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Book1.xlsx",
        children=[
            UIElementNode(id="e2", role=Role.COMBOBOX, raw_role="AXComboBox", name="이름 상자", value="A1", ref=True),
            UIElementNode(id="e9", role=Role.BUTTON, raw_role="AXButton", name="Bold", value="1", ref=True),
        ],
    )
    out3 = text.render(ns, _make_snapshot("s3"), tree3, goal=None, want_diff=True, landmarks={})
    assert out3.splitlines()[0].startswith("[@s3 since @s2]")
    assert "landmarks:" not in out3 and '~ e9 ="1"' in out3


def test_skeleton_fallback_preserves_deeply_nested_primary_landmark_within_budget() -> None:
    """R2 P2 #4: 깊이 6에 묻힌 primary 랜드마크(new_slide)가 skeleton 폴백에서도 살아남고 BUDGET 이하를 유지한다."""
    chains: list[UIElementNode] = []
    nid = 10
    for i in range(10):
        cur = _long_button(f"e{nid}", i)
        nid += 1
        for depth in range(5):
            cur = UIElementNode(
                id=f"e{nid}",
                role=Role.GROUP,
                raw_role="AXGroup",
                name=f"영역 {i}-{depth} " + "가나다라마바사아자차카타파하" * 4,
                children=[cur],
            )
            nid += 1
        chains.append(cur)

    # 깊이 6(창 아래 5개 그룹 안쪽)에 위치한 primary 랜드마크 new_slide (문서 순서상 맨 뒤)
    new_slide = UIElementNode(id="e900", role=Role.MENUBUTTON, raw_role="AXMenuButton", name="새 슬라이드", ref=True)
    nested: UIElementNode = new_slide
    for depth in range(5):
        nested = UIElementNode(
            id=f"e90{depth + 1}",
            role=Role.GROUP,
            raw_role="AXGroup",
            name=f"Ribbon {depth}",
            children=[nested],
        )

    full_tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="Deck.pptx",
        children=[*chains, nested],
    )
    shown_ids = {n.id for n in full_tree.walk()}
    pins, advertised = profiles.resolve_landmarks(
        profiles.POWERPOINT_PROFILE, full_tree, shown_ids, _refs_for(full_tree)
    )
    assert advertised == {"new_slide": "e900"} and pins["e900"] == profiles.PIN_PRIMARY

    snap = _make_snapshot("s1", app="Microsoft PowerPoint", bundle_id="com.microsoft.Powerpoint")
    out = text.render(Namespace(None), snap, full_tree, goal="report", pin=pins, landmarks=advertised)

    assert "skeleton: over 900 tokens" in out
    assert "landmarks: new_slide=@s1:e900" in out
    assert 'e900 menubutton "새 슬라이드"' in out
    assert text.tokens(out) <= text.BUDGET


# ---------------------------------------------------------------------------
# 3. MCP session-scoped once-only profile delivery & Word background_hint
# ---------------------------------------------------------------------------


_OFFICE_APPS: dict[int, tuple[str, str]] = {
    1: ("Microsoft Excel", "com.microsoft.Excel"),
    2: ("Microsoft PowerPoint", "com.microsoft.Powerpoint"),
    3: ("Microsoft Word", "com.microsoft.Word"),
    4: ("Calc", "test.calc"),
}


class OfficeWorld:
    """MCP · commands 통합 테스트용 OS 무관 가짜 데스크톱 세계."""

    def __init__(self) -> None:
        self.complete = True
        self.dialog_window = False
        self.frontmost_pid = 1
        self.word_empty_layout = True
        self.excel_clicks = 0

    def tree_for(self, target: str) -> tuple[UIElementNode, Any]:
        if target == "excel-menubar":
            root = UIElementNode(
                id="#0",
                role=Role.MENUBAR,
                raw_role="AXMenuBar",
                children=[UIElementNode(id="#1", role=Role.MENUITEM, raw_role="AXMenuBarItem", name="파일", ref=True)],
            )
            return self._pack(root, "ex-mb")
        if target == "excel-alert":
            root = UIElementNode(
                id="#0",
                role=Role.DIALOG,
                raw_role="AXWindow",
                name="이동",
                children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="취소", ref=True)],
            )
            return self._pack(root, "ex-al")
        if target == "excel-root":
            root = UIElementNode(
                id="#0",
                role=Role.COMBOBOX,
                raw_role="AXComboBox",
                name="이름 상자",
                value="A1",
                native_id="NameBox",
                ref=True,
            )
            return self._pack(root, "ex-sub", force_complete=True)
        if target == "win-1":
            root = UIElementNode(
                id="#0",
                role=Role.WINDOW,
                raw_role="AXWindow",
                name="Book1.xlsx",
                children=[
                    UIElementNode(
                        id="#1",
                        role=Role.COMBOBOX,
                        raw_role="AXComboBox",
                        name="이름 상자",
                        value=f"A{1 + self.excel_clicks}",
                        native_id="NameBox",
                        ref=True,
                    ),
                    UIElementNode(
                        id="#2",
                        role=Role.TEXTBOX,
                        raw_role="AXTextArea",
                        name="수식 입력줄",
                        native_id="XLFormulaEditor",
                        ref=True,
                    ),
                    UIElementNode(
                        id="#3",
                        role=Role.BUTTON,
                        raw_role="AXButton",
                        name="Bold",
                        ref=True,
                        actions=("Press",),
                    ),
                ],
            )
            return self._pack(root, "ex-w")
        if target == "win-2":
            root = UIElementNode(
                id="#0",
                role=Role.WINDOW,
                raw_role="AXWindow",
                name="Deck.pptx",
                children=[
                    UIElementNode(
                        id="#1",
                        role=Role.SCROLLAREA,
                        raw_role="AXScrollArea",
                        ref=True,
                        children=[
                            UIElementNode(
                                id="#2",
                                role=Role.LAYOUTITEM,
                                raw_role="AXLayoutArea",
                                name="슬라이드 편집기",
                                ref=False,
                            )
                        ],
                    ),
                    UIElementNode(id="#3", role=Role.MENUBUTTON, raw_role="AXMenuButton", name="새 슬라이드", ref=True),
                ],
            )
            return self._pack(root, "ppt-w")
        if target == "win-3":
            doc_kids = (
                []
                if self.word_empty_layout
                else [
                    UIElementNode(id="#2", role=Role.TEXTBOX, raw_role="AXTextArea", name="페이지 1 콘텐츠", ref=True)
                ]
            )
            root = UIElementNode(
                id="#0",
                role=Role.WINDOW,
                raw_role="AXWindow",
                name="Doc1.docx",
                children=[
                    UIElementNode(
                        id="#1",
                        role=Role.LAYOUTITEM,
                        raw_role="AXLayoutArea",
                        name="문서",
                        children=doc_kids,
                    )
                ],
            )
            return self._pack(root, "word-w")
        root = UIElementNode(
            id="#0",
            role=Role.WINDOW,
            raw_role="AXWindow",
            name="Calc",
            children=[UIElementNode(id="#1", role=Role.BUTTON, raw_role="AXButton", name="1", ref=True)],
        )
        return self._pack(root, "calc-w")

    def _pack(self, root: UIElementNode, prefix: str, *, force_complete: bool = False) -> tuple[UIElementNode, Any]:
        numbered, count = _number_tree(root)
        tokens = [f"{prefix}-{i}" for i in range(count)]
        walk = SimpleNamespace(complete=True if force_complete else self.complete, tokens=tokens, count=count)
        return numbered, walk


@pytest.fixture
def office_world(monkeypatch: pytest.MonkeyPatch) -> OfficeWorld:
    w = OfficeWorld()

    def app(pid: int) -> Any:
        name, bundle = _OFFICE_APPS[pid]
        return SimpleNamespace(name=name, pid=pid, bundle_id=bundle, policy=0)

    def find_app(query: str) -> Any:
        for pid, (name, bundle) in _OFFICE_APPS.items():
            if query in (name, bundle):
                return app(pid)
        raise CuopError("APP_NOT_FOUND", f"unknown app {query}")

    def win_obj(pid: int, *, dialog: bool = False) -> Any:
        sub = "AXDialog" if dialog else "AXStandardWindow"
        return SimpleNamespace(
            el="excel-alert" if dialog and pid == 1 else f"win-{pid}",
            id=pid * 100 + (2 if dialog else 1),
            pid=pid,
            title=_OFFICE_APPS[pid][0],
            subrole=sub,
            minimized=False,
            focused=True,
            on_screen=True,
        )

    def window_by_id(wid: int, pid: int | None = None) -> Any:
        target_pid = pid if pid is not None else wid // 100
        return win_obj(target_pid, dialog=(wid % 100 == 2))

    def pick_window(pid: int, name: str) -> Any:
        del name
        return win_obj(pid, dialog=w.dialog_window and pid == 1)

    def app_windows(pid: int) -> list[Any]:
        if pid == 1:
            return [win_obj(1, dialog=False), win_obj(1, dialog=True)]
        return [win_obj(pid, dialog=False)]

    def attr(el: object, name: str) -> object:
        if el == "app-1" and name == "AXMenuBar":
            return "excel-menubar"
        return None

    def resolve(token: str, *_: Any) -> str:
        if token.startswith("ex-w-"):
            return "excel-root"
        return "win-1"

    def allowed(_pid: int) -> None:
        return None

    def read_tree(el: str, **_: Any) -> Any:
        return w.tree_for(el)

    def is_frontmost(pid: int) -> bool:
        return pid == w.frontmost_pid

    def app_element(pid: int) -> str:
        return f"app-{pid}"

    def nothing(*_: Any) -> None:
        return None

    fake_ax = SimpleNamespace(
        find_app=find_app,
        app_by_pid=app,
        window_by_id=window_by_id,
        pick_window=pick_window,
        app_windows=app_windows,
        allowed=allowed,
        read_tree=read_tree,
        resolve=resolve,
        attr=attr,
        is_frontmost=is_frontmost,
        frontmost_pid=lambda: w.frontmost_pid,
        AXUIElementCreateApplication=app_element,
        app_element=app_element,
        steady=nothing,
        window_number=nothing,
        renderer=nothing,
        process_start=nothing,
        HAS_TOKENS=True,
    )

    def fake_click(ctx: C.Ctx, ref: str, timeout_ms: int = 5000) -> dict[str, Any]:
        del timeout_ms
        C.resolve_ref(ctx.ns, ref)
        w.excel_clicks += 1
        return A.Act("click", ref, delivery="delivered_unverified").data()

    monkeypatch.setattr(C, "ax", lambda: fake_ax)
    monkeypatch.setattr(cli.W, "ax", lambda: fake_ax)
    monkeypatch.setitem(cli.REGISTRY, "click", (fake_click, cli.REGISTRY["click"][1]))
    return w


async def _call_text(client: Client, tool: str, **args: Any) -> tuple[str, bool]:
    res = await client.call_tool(tool, args)
    block = res.content[0]
    assert isinstance(block, TextContent)
    return block.text, bool(res.is_error)


@pytest.mark.anyio
async def test_mcp_profile_delivered_once_per_bundle_and_isolated_per_server(office_world: OfficeWorld) -> None:
    del office_world
    server1 = mcp.build(C.Ctx(fmt="text"), {}, "core")
    server2 = mcp.build(C.Ctx(fmt="text"), {}, "core")

    async with Client(server1) as c1:
        # Excel 1회차: 프로필 전달 + landmarks
        first_ex, err = await _call_text(c1, "desktop_snapshot", app="Microsoft Excel")
        assert not err
        assert "[profile: Microsoft Excel — opaque]" in first_ex
        assert profiles.EXCEL_PROFILE.guide is not None and profiles.EXCEL_PROFILE.guide in first_ex
        assert "landmarks: name_box=" in first_ex

        # Excel 2회차(전체) · 3회차(diff): 반복하지 않음
        second_ex, err = await _call_text(c1, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile:" not in second_ex
        third_ex, err = await _call_text(c1, "desktop_snapshot", app="Microsoft Excel", diff=True)
        assert not err and "[profile:" not in third_ex

        # 같은 서버의 PowerPoint: 별도 bundle_id이므로 한 번 전달
        first_ppt, err = await _call_text(c1, "desktop_snapshot", app="Microsoft PowerPoint")
        assert not err and "[profile: Microsoft PowerPoint — opaque]" in first_ppt
        second_ppt, err = await _call_text(c1, "desktop_snapshot", app="Microsoft PowerPoint")
        assert not err and "[profile:" not in second_ppt

        # 프로필 없는 앱: 고정비 0
        calc_out, err = await _call_text(c1, "desktop_snapshot", app="Calc")
        assert not err and "[profile:" not in calc_out

    # 같은 CUOP_HOME Namespace를 공유하는 별도 mcp.build() 인스턴스 → 클라이언트 간 누수 없이 1회 받는다
    async with Client(server2) as c2:
        c2_first, err = await _call_text(c2, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile: Microsoft Excel — opaque]" in c2_first
        c2_second, err = await _call_text(c2, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile:" not in c2_second


@pytest.mark.anyio
async def test_mcp_profile_skipped_and_unconsumed_for_partial_dialog_surfaces_root_and_json(
    office_world: OfficeWorld,
) -> None:
    # 1) fmt="json" 모드: 프로필 주입 없음, 유효한 JSON 응답, root drill에 쓸 완전한 ref 확보
    async with Client(mcp.build(C.Ctx(fmt="json"), {}, "core")) as c_json:
        res = await c_json.call_tool("desktop_snapshot", {"app": "Microsoft Excel"})
        assert not res.is_error
        block = res.content[0]
        assert isinstance(block, TextContent)
        assert "[profile:" not in block.text
        parsed = json.loads(block.text)
        assert parsed["ok"] is True
        sid = parsed["data"]["snapshot_id"]
        # NameBox ref를 찾아 root drill 대상으로 사용
        nb_ref = parsed["data"]["tree"]["children"][0]["ref_id"]
        assert nb_ref.startswith(f"@{sid}:")

    # 2) 새 텍스트 서버에서 제외 대상들을 모두 먼저 호출해도 주입 · 소비되지 않아야 한다
    async with Client(mcp.build(C.Ctx(fmt="text"), {}, "core")) as c_text:
        # --root drill (기반 스냅샷이 완전한 일반 창이어도 root 인자가 있으면 프로필 미주입 · 미소비)
        drill_out, err = await _call_text(c_text, "desktop_snapshot", root=nb_ref)
        assert not err and "[profile:" not in drill_out

        # partial (complete=False)
        office_world.complete = False
        part_out, err = await _call_text(c_text, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile:" not in part_out and "(partial:" in part_out
        office_world.complete = True

        # dialog (is_dialog=True)
        office_world.dialog_window = True
        dlg_out, err = await _call_text(c_text, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile:" not in dlg_out
        office_world.dialog_window = False

        # surface="alert"
        alert_out, err = await _call_text(c_text, "desktop_snapshot", app="Microsoft Excel", surface="alert")
        assert not err and "[profile:" not in alert_out

        # surface="menubar"
        mb_out, err = await _call_text(c_text, "desktop_snapshot", app="Microsoft Excel", surface="menubar")
        assert not err and "[profile:" not in mb_out

        # 이후 완전한 일반 창 텍스트 스냅샷은 프로필을 정상 수신한다
        full_out, err = await _call_text(c_text, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile: Microsoft Excel — opaque]" in full_out

        # 그다음 호출에서는 소비되어 다시 붙지 않는다
        next_out, err = await _call_text(c_text, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile:" not in next_out


@pytest.mark.anyio
async def test_mcp_desktop_run_delivers_profile_on_snapshot_step_and_end_observations(
    office_world: OfficeWorld,
) -> None:
    del office_world
    # 1) 명시적 window snapshot 단계가 포함된 desktop_run
    async with Client(mcp.build(C.Ctx(fmt="text"), {}, "core")) as c1:
        out1, err = await _call_text(
            c1, "desktop_run", steps=[{"command": "snapshot", "args": {"app": "Microsoft Excel"}}]
        )
        assert not err and "[profile: Microsoft Excel — opaque]" in out1
        out2, err = await _call_text(
            c1, "desktop_run", steps=[{"command": "snapshot", "args": {"app": "Microsoft Excel"}}]
        )
        assert not err and "[profile:" not in out2

    # 2) 명시적 snapshot 단계 없이 click만 실행 → 끝 관찰(observations)을 통해 프로필 1회 전달
    # 별도 JSON 서버로 ref만 먼저 얻어 새 텍스트 서버의 profiled 상태를 깨끗하게 유지
    async with Client(mcp.build(C.Ctx(fmt="json"), {}, "core")) as c_json:
        res = await c_json.call_tool("desktop_snapshot", {"app": "Microsoft Excel"})
        assert res.structured_content is not None
        kids = res.structured_content["data"]["tree"]["children"]
        nb_ref = next(k["ref_id"] for k in kids if k.get("name") == "이름 상자")
        bold_ref = next(k["ref_id"] for k in kids if k.get("name") == "Bold")

    async with Client(mcp.build(C.Ctx(fmt="text"), {}, "core")) as c2:
        # root drill snapshot 단계는 프로필을 주입 · 소비하지 않는다
        drill_out, err = await _call_text(c2, "desktop_run", steps=[{"command": "snapshot", "args": {"root": nb_ref}}])
        assert not err and "[profile:" not in drill_out

        obs_out1, err = await _call_text(c2, "desktop_run", steps=[{"command": "click", "args": {"ref_id": bold_ref}}])
        assert not err and "[profile: Microsoft Excel — opaque]" in obs_out1
        obs_out2, err = await _call_text(c2, "desktop_run", steps=[{"command": "click", "args": {"ref_id": bold_ref}}])
        assert not err and "[profile:" not in obs_out2


@pytest.mark.anyio
async def test_mcp_jev_route_sees_raw_text_and_codex_guide_above_profile(
    office_world: OfficeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    del office_world
    seen_route_inputs: list[tuple[str, str]] = []

    def fake_route(head: str, body: str, goal: str | None) -> tuple[str, float]:
        del goal
        seen_route_inputs.append((head, body))
        return ("keys", 0.91)

    monkeypatch.setattr(jev, "enabled", lambda: True)
    monkeypatch.setattr(jev, "route", fake_route)

    codex = Implementation(name="codex-mcp-client", version="0")
    async with Client(mcp.build(C.Ctx(fmt="text"), {}, "core"), client_info=codex) as c:
        first, err = await _call_text(c, "desktop_snapshot", app="Microsoft Excel")
        assert not err
        assert len(seen_route_inputs) == 1
        head, body = seen_route_inputs[0]
        assert "[profile:" not in head and "[profile:" not in body
        assert "[cuop guide" not in head and "[cuop guide" not in body

        # 순서: [cuop guide — read once] > [profile: ...] > [route: ...]
        idx_guide = first.index("[cuop guide — read once]")
        idx_profile = first.index("\n[profile: Microsoft Excel — opaque]\n")
        idx_route = first.index("\n[route: keys+screenshot, jev 0.91]\n")
        assert idx_guide < idx_profile < idx_route

        # 두 번째 앱(PowerPoint): guide는 이미 소비되어 없고, PowerPoint 프로필은 독립적으로 전달된다
        second, err = await _call_text(c, "desktop_snapshot", app="Microsoft PowerPoint")
        assert not err
        assert "[cuop guide — read once]" not in second
        assert "[profile: Microsoft PowerPoint — opaque]" in second

    # 비프로필 앱(Calc)에서 guide만 먼저 소비해도, 이후 Excel 프로필은 독립적으로 전달된다
    # (guide 본문에 예시 문구 `[profile: …]`가 들어 있으므로 줄 머리 `[profile:` 블록으로 구분한다)
    async with Client(mcp.build(C.Ctx(fmt="text"), {}, "core"), client_info=codex) as c2:
        calc_first, err = await _call_text(c2, "desktop_snapshot", app="Calc")
        assert not err and "[cuop guide — read once]" in calc_first
        assert not any(line.startswith("[profile:") for line in calc_first.splitlines())
        ex_after, err = await _call_text(c2, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[cuop guide — read once]" not in ex_after
        assert ex_after.startswith("[profile: Microsoft Excel — opaque]\n")


@pytest.mark.anyio
async def test_word_background_hint_set_in_both_json_and_text_modes(office_world: OfficeWorld) -> None:
    office_world.frontmost_pid = 1  # Word(pid=3)는 백그라운드
    office_world.word_empty_layout = True

    data_json = C.snapshot(C.Ctx(fmt="json"), app="Microsoft Word")
    data_text = C.snapshot(C.Ctx(fmt="text"), app="Microsoft Word")
    assert data_json["hint"] == profiles.WORD_PROFILE.background_hint
    assert data_text["hint"] == profiles.WORD_PROFILE.background_hint

    # MCP를 거쳐도 JSON · text 양쪽 모두 hint가 유지된다
    async with Client(mcp.build(C.Ctx(fmt="json"), {}, "core")) as c_json:
        r_json = await c_json.call_tool("desktop_snapshot", {"app": "Microsoft Word"})
        assert r_json.structured_content is not None
        assert r_json.structured_content["data"]["hint"] == profiles.WORD_PROFILE.background_hint
    async with Client(mcp.build(C.Ctx(fmt="text"), {}, "core")) as c_text:
        t_out, err = await _call_text(c_text, "desktop_snapshot", app="Microsoft Word")
        assert not err
        assert "[profile: Microsoft Word — partial]" in t_out
        assert profiles.WORD_PROFILE.background_hint is not None
        assert profiles.WORD_PROFILE.background_hint in t_out

    # 전면이거나 AXLayoutArea가 비어 있지 않으면 hint는 빠진다
    office_world.frontmost_pid = 3
    assert "hint" not in C.snapshot(C.Ctx(fmt="json"), app="Microsoft Word")
    office_world.frontmost_pid = 1
    office_world.word_empty_layout = False
    assert "hint" not in C.snapshot(C.Ctx(fmt="text"), app="Microsoft Word")


@pytest.mark.anyio
async def test_mcp_full_toolset_omits_desktop_run_and_json_mode_keeps_static_office_instructions(
    office_world: OfficeWorld,
) -> None:
    """P2 #10: full toolset 프로필은 desktop_run을 권하지 않고, JSON 모드는 정적 Office 지시문을 유지한다."""
    del office_world
    for prof in profiles.PROFILES.values():
        assert "desktop_run" not in profiles.format_profile(prof, has_run=False)

    srv_full_text = mcp.build(C.Ctx(fmt="text"), {}, "full")
    srv_full_json = mcp.build(C.Ctx(fmt="json"), {}, "full")
    srv_core_json = mcp.build(C.Ctx(fmt="json"), {}, "core")
    srv_core_text = mcp.build(C.Ctx(fmt="text"), {}, "core")

    assert srv_core_text.instructions == mcp.INSTRUCTIONS
    assert srv_core_json.instructions == mcp.INSTRUCTIONS_CORE_JSON
    assert srv_full_json.instructions == mcp.INSTRUCTIONS_FULL
    mac_full, _, mac_core_json = mcp._instructions("darwin")  # pyright: ignore[reportPrivateUsage]  # Office 안내는 macOS 실측
    assert "Excel's cell grid" in mac_core_json and "Excel's cell grid" in mac_full
    assert srv_full_json.instructions is not None and "desktop_run" not in srv_full_json.instructions

    async with Client(srv_full_text) as c_full:
        for app_name, header_prefix in (
            ("Microsoft Excel", "[profile: Microsoft Excel — opaque]"),
            ("Microsoft PowerPoint", "[profile: Microsoft PowerPoint — opaque]"),
            ("Microsoft Word", "[profile: Microsoft Word — partial]"),
        ):
            out, err = await _call_text(c_full, "desktop_snapshot", app=app_name)
            assert not err and header_prefix in out
            assert "desktop_run" not in out


@pytest.mark.anyio
async def test_mcp_same_server_instance_delivers_profile_once_per_sequential_session(
    office_world: OfficeWorld,
) -> None:
    """P3 #11: 같은 MCPServer 인스턴스에 순차 연결한 두 클라이언트 세션은 각자 프로필을 1회씩 받는다."""
    del office_world
    shared_server = mcp.build(C.Ctx(fmt="text"), {}, "core")

    async with Client(shared_server) as s1:
        first1, err = await _call_text(s1, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile: Microsoft Excel — opaque]" in first1
        second1, err = await _call_text(s1, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile:" not in second1

    async with Client(shared_server) as s2:
        first2, err = await _call_text(s2, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile: Microsoft Excel — opaque]" in first2
        second2, err = await _call_text(s2, "desktop_snapshot", app="Microsoft Excel")
        assert not err and "[profile:" not in second2


@pytest.mark.anyio
async def test_mcp_direct_action_auto_observation_delivers_profile_once(office_world: OfficeWorld) -> None:
    """P3 #13: 사전 snapshot 없이 직접 desktop_click을 호출해도 data['observation']을 통해 프로필을 1회 전달한다."""
    del office_world
    async with Client(mcp.build(C.Ctx(fmt="json"), {}, "core")) as c_json:
        res = await c_json.call_tool("desktop_snapshot", {"app": "Microsoft Excel"})
        assert res.structured_content is not None
        kids = res.structured_content["data"]["tree"]["children"]
        bold_ref = next(k["ref_id"] for k in kids if k.get("name") == "Bold")

    async with Client(mcp.build(C.Ctx(fmt="text"), {}, "core")) as c_text:
        first, err = await _call_text(c_text, "desktop_click", ref_id=bold_ref)
        assert not err and first.startswith("[profile: Microsoft Excel — opaque]\n")
        second, err = await _call_text(c_text, "desktop_click", ref_id=bold_ref)
        assert not err and "[profile:" not in second


def test_mcp_render_clips_huge_window_title_in_text_mode_only() -> None:
    """R2 P3 #6: mcp.render는 텍스트 모드 봉투의 긴 창 제목만 자르고, JSON 모드는 원문 제목을 보존한다."""
    huge_title = "📊🚀" * 1000  # 2,000 이모지

    # 1) text 모드 (data.text)
    env_text: dict[str, Any] = {
        "version": "2.6",
        "ok": True,
        "command": "snapshot",
        "data": {
            "app": "Microsoft Excel",
            "snapshot_id": "s1",
            "complete": True,
            "window": {"id": "w-1", "title": huge_title},
            "text": '[@s1] Microsoft Excel "📊🚀…" w-1\ne2 button "OK"',
        },
    }
    rendered_text = mcp.render(env_text)
    head = json.loads(rendered_text.splitlines()[0])
    clipped_title = head["data"]["window"]["title"]
    assert len(clipped_title) <= 80 and clipped_title.endswith("…")
    assert text.tokens(rendered_text) < text.BUDGET

    # 2) text 모드 (data.observation.text)
    env_obs: dict[str, Any] = {
        "version": "2.6",
        "ok": True,
        "command": "click",
        "data": {
            "window": {"id": "w-1", "title": huge_title},
            "observation": {"snapshot_id": "s2", "complete": True, "text": "[@s2 since @s1]\n(no change)"},
        },
    }
    rendered_obs = mcp.render(env_obs)
    obs_head = json.loads(rendered_obs.splitlines()[0])
    assert len(obs_head["data"]["window"]["title"]) <= 80 and obs_head["data"]["window"]["title"].endswith("…")
    assert text.tokens(rendered_obs) < text.BUDGET

    # 3) JSON 모드 (text 없음) → 원문 2,000-이모지 창 제목 그대로 보존
    env_json: dict[str, Any] = {
        "version": "2.6",
        "ok": True,
        "command": "snapshot",
        "data": {
            "app": "Microsoft Excel",
            "snapshot_id": "s1",
            "complete": True,
            "window": {"id": "w-1", "title": huge_title},
            "tree": {"role": "window"},
        },
    }
    rendered_json = mcp.render(env_json)
    parsed_json = json.loads(rendered_json)
    assert parsed_json["data"]["window"]["title"] == huge_title


# ---------------------------------------------------------------------------
# 4. actions.py bugfixes (_aim_once, _slide_editor_for, _type_focused)
# ---------------------------------------------------------------------------


def _aim_live(el: object, *, pid: int = 42, window_id: int | None = 20) -> Any:
    node = UIElementNode(id="e1", role=Role.BUTTON, raw_role="AXButton", bounds=Bounds(x=10, y=20, w=100, h=40))
    return SimpleNamespace(el=el, entry=SimpleNamespace(pid=pid, window_id=window_id), node=node, window="win")


def test_aim_once_retries_rising_background_window_and_returns_wid(monkeypatch: pytest.MonkeyPatch) -> None:
    target, child = object(), object()
    live = _aim_live(target, pid=42, window_id=20)
    cg_seq = iter([(10, 999), (10, 999), (20, 42), (20, 42)])
    hit_seq = iter([("other", 999), ("other", 999), (child, 42)])

    def read(_el: object) -> UIElementNode:
        return live.node

    def window_info_at(_x: float, _y: float) -> tuple[int, int] | None:
        return next(cg_seq)

    def element_at(_x: float, _y: float) -> tuple[object, int | None]:
        return next(hit_seq)

    def attr(el: object, name: str) -> object:
        return target if el is child and name == "AXParent" else None

    def no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(A, "_read", read)
    monkeypatch.setattr(A, "ax", lambda: SimpleNamespace(attr=attr))
    monkeypatch.setattr(A, "_io", lambda: SimpleNamespace(window_info_at=window_info_at, element_at=element_at))
    monkeypatch.setattr(time, "sleep", no_sleep)

    x, y, wid = A._aim_once(live, A.Act("click"), strict=False)
    assert (x, y, wid) == (60.0, 40.0, 20)


def test_aim_once_rejects_pid_mismatch_missing_cg_and_window_change_after_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, child = object(), object()
    live = _aim_live(target, pid=42, window_id=20)

    def read(_el: object) -> UIElementNode:
        return live.node

    def attr(el: object, name: str) -> object:
        return target if el is child and name == "AXParent" else None

    def no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(A, "_read", read)
    monkeypatch.setattr(A, "ax", lambda: SimpleNamespace(attr=attr))
    monkeypatch.setattr(time, "sleep", no_sleep)

    def static_io(cg: tuple[int, int] | None, hit: tuple[object, int | None]) -> Any:
        def window_info_at(_x: float, _y: float) -> tuple[int, int] | None:
            return cg

        def element_at(_x: float, _y: float) -> tuple[object, int | None]:
            return hit

        return SimpleNamespace(window_info_at=window_info_at, element_at=element_at)

    # 1) CG 소유자(42)와 AX hit pid(999) 불일치 → occluded 거부
    monkeypatch.setattr(A, "_io", lambda: static_io((20, 42), (target, 999)))
    with pytest.raises(CuopError) as exc1:
        A._aim_once(live, A.Act("click"), strict=False)
    assert exc1.value.code == "ACTION_FAILED"
    assert exc1.value.details["kind"] == "occluded"
    assert exc1.value.details["physical_delivery_started"] is False

    # 2) CG 소유자(999)와 AX hit pid(42) 불일치 → occluded 거부
    monkeypatch.setattr(A, "_io", lambda: static_io((10, 999), (target, 42)))
    with pytest.raises(CuopError) as exc2:
        A._aim_once(live, A.Act("click"), strict=False)
    assert exc2.value.code == "ACTION_FAILED"
    assert exc2.value.details["kind"] == "occluded"
    assert exc2.value.details["physical_delivery_started"] is False

    # 3) window_info_at가 None → focus_verification 거부
    monkeypatch.setattr(A, "_io", lambda: static_io(None, (target, 42)))
    with pytest.raises(CuopError) as exc3:
        A._aim_once(live, A.Act("click"), strict=False)
    assert exc3.value.code == "ACTION_FAILED"
    assert exc3.value.details["kind"] == "focus_verification"
    assert exc3.value.details["physical_delivery_started"] is False

    # 4) 부모 탐색 뒤 맨 앞 창이 바뀜 → focus_verification 거부
    cg_after = iter([(20, 42), (99, 999)])

    def changing_window(_x: float, _y: float) -> tuple[int, int]:
        return next(cg_after)

    def hitting_child(_x: float, _y: float) -> tuple[object, int]:
        return (child, 42)

    monkeypatch.setattr(
        A,
        "_io",
        lambda: SimpleNamespace(window_info_at=changing_window, element_at=hitting_child),
    )
    with pytest.raises(CuopError) as exc4:
        A._aim_once(live, A.Act("click"), strict=False)
    assert exc4.value.code == "ACTION_FAILED"
    assert exc4.value.details["kind"] == "focus_verification"
    assert "changed" in exc4.value.message
    assert exc4.value.details["physical_delivery_started"] is False


def _install_fake_clock(monkeypatch: pytest.MonkeyPatch, start: float = 100.0) -> list[float]:
    clock = [start]

    def monotonic() -> float:
        return clock[0]

    def sleep(sec: float) -> None:
        clock[0] += sec

    monkeypatch.setattr(time, "monotonic", monotonic)
    monkeypatch.setattr(time, "sleep", sleep)
    return clock


def _ppt_fixture(
    monkeypatch: pytest.MonkeyPatch,
    *,
    focused_el: str,
    focused_role: str,
    desc: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "focused_el": focused_el,
        "focused_win": "win-1",
        "frontmost": True,
        "set_calls": [],
        "typed": [],
    }
    scroll, group = "scroll", "group"
    attrs: dict[tuple[str, str], object] = {
        (focused_el, "AXRole"): focused_role,
        (focused_el, "AXParent"): group,
        (group, "AXRole"): "AXGroup",
        (group, "AXParent"): scroll,
        (scroll, "AXRole"): "AXScrollArea",
        (scroll, "AXChildren"): [focused_el],
    }
    if desc is not None:
        attrs[(focused_el, "AXDescription")] = desc
    if title is not None:
        attrs[(focused_el, "AXTitle")] = title

    def attr(el: object, name: str) -> object:
        if el == "ppt-app":
            if name == "AXFocusedUIElement":
                return state["focused_el"]
            if name == "AXFocusedWindow":
                return state["focused_win"]
        return attrs.get((str(el), name))

    ppt_app = SimpleNamespace(pid=42, name="Microsoft PowerPoint", bundle_id=A.POWERPOINT)

    def find_app(_name: str) -> Any:
        return ppt_app

    def app_by_pid(_pid: int) -> Any:
        return ppt_app

    def app_element(_pid: int) -> str:
        return "ppt-app"

    def is_frontmost(_pid: int) -> bool:
        return bool(state["frontmost"])

    def guard(_pid: int) -> None:
        return None

    def raise_window(_w: object, _pid: int) -> bool:
        return True

    def set_attr(el: object, name: str, value: object) -> int:
        state["set_calls"].append((el, name, value))
        if name == "AXFocused" and value is True:
            state["focused_el"] = el
        return 0

    monkeypatch.setattr(
        A,
        "ax",
        lambda: SimpleNamespace(
            find_app=find_app,
            app_by_pid=app_by_pid,
            app_element=app_element,
            attr=attr,
            is_frontmost=is_frontmost,
        ),
    )
    state["io_base"] = {"guard": guard, "raise_window": raise_window, "set_attr": set_attr}
    return state


def test_ppt_slide_editor_redirects_focus_and_checks_exact_focused_window(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_clock(monkeypatch)
    state = _ppt_fixture(monkeypatch, focused_el="layout", focused_role="AXLayoutArea", desc="슬라이드 편집기")
    assert A._slide_editor_for(42, "layout", "AXLayoutArea") == ("scroll", "layout")

    checks_observed: list[tuple[str, bool]] = []

    def type_unicode(body: str, pid: int, interval_ms: int, check: Any) -> tuple[int, int]:
        del pid, interval_ms
        state["typed"].append(body)
        checks_observed.append(("same_win", bool(check())))
        state["focused_win"] = "win-2"  # 앱은 여전히 전면 · 요소도 그대로지만 창이 바뀜
        checks_observed.append(("other_win", bool(check())))
        state["focused_win"] = "win-1"
        checks_observed.append(("restored_win", bool(check())))
        return len(body), len(body)

    monkeypatch.setattr(A, "_io", lambda: SimpleNamespace(**state["io_base"], type_unicode=type_unicode))

    out = A.type_(C.Ctx(headed=True), app="Microsoft PowerPoint", text="Slide Title")
    assert out["disposition"]["delivery"] == "delivered_unverified"
    assert state["set_calls"] == [("scroll", "AXFocused", True)]
    assert checks_observed == [("same_win", True), ("other_win", False), ("restored_win", True)]

    # 입력 도중 포커스 창이 바뀌면 즉시 중단되어 focus_lost 실패를 낸다
    state["focused_el"] = "layout"
    state["focused_win"] = "win-1"

    def type_interrupted(body: str, pid: int, interval_ms: int, check: Any) -> tuple[int, int]:
        del pid, interval_ms
        assert check() is True
        state["focused_win"] = "win-2"
        assert check() is False
        return 3, len(body)

    monkeypatch.setattr(A, "_io", lambda: SimpleNamespace(**state["io_base"], type_unicode=type_interrupted))
    with pytest.raises(CuopError) as exc:
        A.type_(C.Ctx(headed=True), app="Microsoft PowerPoint", text="Slide Title")
    assert exc.value.code == "ACTION_FAILED"
    assert exc.value.details["kind"] == "focus_lost"
    assert exc.value.details["typed_keystrokes"] == 3


@pytest.mark.parametrize(
    ("role", "desc", "title"),
    [
        ("AXLayoutArea", "개요 창", None),
        ("AXLayoutArea", "노트 창", None),
        ("AXLayoutArea", "Outline", None),
        ("AXLayoutArea", None, "Notes"),
        ("AXTextArea", "슬라이드 편집기", None),
    ],
)
def test_ppt_outline_notes_and_textarea_do_not_redirect(
    monkeypatch: pytest.MonkeyPatch, role: str, desc: str | None, title: str | None
) -> None:
    _install_fake_clock(monkeypatch)
    state = _ppt_fixture(monkeypatch, focused_el="pane", focused_role=role, desc=desc, title=title)

    # _slide_editor_for는 노트 · 개요 창의 AXLayoutArea, 그 부모 AXScrollArea, AXTextArea 모두 None 반환
    assert A._slide_editor_for(42, "pane", role) is None
    assert A._slide_editor_for(42, "scroll", "AXScrollArea") is None

    def type_unicode(body: str, pid: int, interval_ms: int, check: Any) -> tuple[int, int]:
        del pid, interval_ms
        assert state["focused_el"] == "pane"
        assert check() is True
        return len(body), len(body)

    monkeypatch.setattr(A, "_io", lambda: SimpleNamespace(**state["io_base"], type_unicode=type_unicode))

    out = A.type_(C.Ctx(headed=True), app="Microsoft PowerPoint", text="Body text")
    assert out["disposition"]["delivery"] == "delivered_unverified"
    assert state["set_calls"] == []  # 포커스를 부모 AXScrollArea로 옮기지 않는다


def test_ppt_settle_deadline_expiry_not_delivered_and_zero_keystrokes(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) _type_focused(app=...) 경로에서 0.6초 안정화 대기 중 마감 초과
    _install_fake_clock(monkeypatch, start=100.0)
    state = _ppt_fixture(monkeypatch, focused_el="layout", focused_role="AXLayoutArea", desc="슬라이드 편집기")
    typed_calls: list[str] = []

    def never_typed(body: str, *_rest: Any) -> tuple[int, int]:
        typed_calls.append(body)
        return len(body), len(body)

    monkeypatch.setattr(A, "_io", lambda: SimpleNamespace(**state["io_base"], type_unicode=never_typed))

    with pytest.raises(CuopError) as exc_focused:
        A.type_(C.Ctx(headed=True, deadline=100.2), app="Microsoft PowerPoint", text="Hello")
    assert exc_focused.value.code == "ACTION_FAILED"
    assert exc_focused.value.delivery == "not_delivered"
    assert exc_focused.value.details["kind"] == "deadline"
    assert exc_focused.value.details["typed_keystrokes"] == 0
    assert exc_focused.value.details["keystrokes"] == 5
    assert typed_calls == []

    # 2) type_(ref=...) 경로에서도 0.6초 안정화 대기 중 마감 초과 시 동일하게 not_delivered · 0 keystrokes
    _install_fake_clock(monkeypatch, start=200.0)
    state2 = _ppt_fixture(monkeypatch, focused_el="layout", focused_role="AXLayoutArea", desc="슬라이드 편집기")
    node = UIElementNode(id="e1", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="슬라이드 편집기")
    live = SimpleNamespace(el="layout", entry=SimpleNamespace(pid=42, window_id=1), node=node, window="win-1")

    def fake_prepare(*_args: Any, **_kw: Any) -> Any:
        return live

    monkeypatch.setattr(A, "prepare", fake_prepare)
    monkeypatch.setattr(A, "_io", lambda: SimpleNamespace(**state2["io_base"], type_unicode=never_typed))

    with pytest.raises(CuopError) as exc_ref:
        A.type_(C.Ctx(headed=True, deadline=200.2), ref="@s1:e1", text="Hello")
    assert exc_ref.value.code == "ACTION_FAILED"
    assert exc_ref.value.delivery == "not_delivered"
    assert exc_ref.value.details["kind"] == "deadline"
    assert exc_ref.value.details["typed_keystrokes"] == 0
    assert exc_ref.value.details["keystrokes"] == 5
    assert typed_calls == []


def test_mouse_click_refuses_cg_owner_mismatch_or_disallowed_cg_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """P1 #1: AX owner=42 · CG owner=999일 때 ax_actions.mouse_click · actions.mouse_click 모두 클릭을 거부한다."""
    ax_io = pytest.importorskip("cuop.collectors.ax_actions")
    posted: list[object] = []

    def fake_check_point(_x: float, _y: float) -> int:
        return 42

    def fake_window_info(_x: float, _y: float) -> tuple[int, int]:
        return (77, 999)

    def fake_guard(_pid: int) -> None:
        return None

    def fake_post(_tap: object, ev: object) -> None:
        posted.append(ev)

    monkeypatch.setattr(ax_io, "check_point", fake_check_point)
    monkeypatch.setattr(ax_io, "window_info_at", fake_window_info)
    monkeypatch.setattr(ax_io, "guard", fake_guard)
    monkeypatch.setattr(ax_io, "CGEventPost", fake_post)

    with pytest.raises(CuopError) as exc_low:
        ax_io.mouse_click(10.0, 10.0, expect=42)
    assert exc_low.value.code == "ACTION_FAILED"
    assert exc_low.value.details["kind"] == "focus_verification"
    assert exc_low.value.details["physical_delivery_started"] is False
    assert posted == []

    # actions.mouse_click: (a) 허용 목록 밖 cg_pid 거부, (b) 둘 다 허용이어도 owner != cg_pid 거부
    clicks: list[tuple[float, float]] = []

    def fake_owner_at(_x: float, _y: float) -> int:
        return 42

    def fake_mouse_click(x: float, y: float, *_rest: Any, **_kw: Any) -> None:
        clicks.append((x, y))

    def allow_only_42(pid: int) -> None:
        if pid != 42:
            raise CuopError("POLICY_DENIED", f"{pid} not allowed")

    def allow_all(_pid: int) -> None:
        return None

    def is_front(_pid: int) -> bool:
        return True

    def fake_window_at(_x: float, _y: float) -> int:
        return 77

    io_stub = SimpleNamespace(
        owner_at=fake_owner_at,
        window_info_at=fake_window_info,
        window_at=fake_window_at,
        mouse_click=fake_mouse_click,
    )
    monkeypatch.setattr(A, "_io", lambda: io_stub)
    monkeypatch.setattr(A, "ax", lambda: SimpleNamespace(allowed=allow_only_42, is_frontmost=is_front))

    with pytest.raises(CuopError) as exc_denied:
        A.mouse_click(C.Ctx(headed=True), "10,10")
    assert exc_denied.value.code == "POLICY_DENIED"
    assert exc_denied.value.details["kind"] == "occluded_by_other_app"
    assert clicks == []

    monkeypatch.setattr(A, "ax", lambda: SimpleNamespace(allowed=allow_all, is_frontmost=is_front))
    with pytest.raises(CuopError) as exc_mismatch:
        A.mouse_click(C.Ctx(headed=True), "10,10")
    assert exc_mismatch.value.code == "ACTION_FAILED"
    assert exc_mismatch.value.details["kind"] == "focus_verification"
    assert exc_mismatch.value.details["physical_delivery_started"] is False
    assert clicks == []


def test_ppt_window_change_during_settle_aborts_with_focus_verification_and_zero_keystrokes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #2: 0.6초 안정화 도중 PowerPoint 창이 바뀌면 target_win을 덮어쓰지 않고 focus_verification · 0타로 중단."""
    clock = [100.0]
    state = _ppt_fixture(monkeypatch, focused_el="layout", focused_role="AXLayoutArea", desc="슬라이드 편집기")
    typed_calls: list[str] = []

    def monotonic() -> float:
        return clock[0]

    def sleep_and_switch(sec: float) -> None:
        clock[0] += sec
        if clock[0] >= 100.2:
            state["focused_win"] = "win-2"  # 0.6초 안정화 도중 다른 창으로 전환

    def never_typed(body: str, *_rest: Any) -> tuple[int, int]:
        typed_calls.append(body)
        return len(body), len(body)

    monkeypatch.setattr(time, "monotonic", monotonic)
    monkeypatch.setattr(time, "sleep", sleep_and_switch)
    monkeypatch.setattr(A, "_io", lambda: SimpleNamespace(**state["io_base"], type_unicode=never_typed))

    with pytest.raises(CuopError) as exc:
        A.type_(C.Ctx(headed=True), app="Microsoft PowerPoint", text="Hello")
    assert exc.value.code == "ACTION_FAILED"
    assert exc.value.delivery == "not_delivered"
    assert exc.value.details["kind"] == "focus_verification"
    assert exc.value.details["physical_delivery_started"] is False
    assert typed_calls == []


@pytest.mark.parametrize("scroll_desc", ["노트 창", "Notes", "개요 창", "Outline"])
def test_ppt_scrollarea_pane_description_and_non_empty_layoutarea_do_not_redirect(
    monkeypatch: pytest.MonkeyPatch, scroll_desc: str
) -> None:
    """P2 #3: 부모 AXScrollArea 설명으로 식별되는 노트 · 개요 창과 자식이 있는 AXLayoutArea는 리다이렉트하지 않는다."""
    _install_fake_clock(monkeypatch)
    ppt_app = SimpleNamespace(pid=42, name="Microsoft PowerPoint", bundle_id=A.POWERPOINT)

    def app_by_pid(_pid: int) -> Any:
        return ppt_app

    # 1) AXLayoutArea 자체는 설명이 없고 부모 AXScrollArea에만 노트 · 개요 설명이 있는 경우
    attrs_parent_desc: dict[tuple[str, str], object] = {
        ("layout", "AXRole"): "AXLayoutArea",
        ("layout", "AXParent"): "scroll",
        ("scroll", "AXRole"): "AXScrollArea",
        ("scroll", "AXDescription"): scroll_desc,
        ("scroll", "AXChildren"): ["layout"],
    }

    def attr_parent_desc(el: object, name: str) -> object:
        return attrs_parent_desc.get((str(el), name))

    monkeypatch.setattr(A, "ax", lambda: SimpleNamespace(app_by_pid=app_by_pid, attr=attr_parent_desc))
    assert A._slide_editor_for(42, "layout", "AXLayoutArea") is None
    assert A._slide_editor_for(42, "scroll", "AXScrollArea") is None

    # 2) 자식이 있는 AXLayoutArea(불투명 슬라이드 캔버스가 아님)는 슬라이드 편집기 설명이어도 리다이렉트하지 않는다
    attrs_non_empty: dict[tuple[str, str], object] = {
        ("layout", "AXRole"): "AXLayoutArea",
        ("layout", "AXDescription"): "슬라이드 편집기",
        ("layout", "AXChildren"): ["child-shape"],
        ("layout", "AXParent"): "scroll",
        ("scroll", "AXRole"): "AXScrollArea",
        ("scroll", "AXChildren"): ["layout"],
    }

    def attr_non_empty(el: object, name: str) -> object:
        return attrs_non_empty.get((str(el), name))

    monkeypatch.setattr(A, "ax", lambda: SimpleNamespace(app_by_pid=app_by_pid, attr=attr_non_empty))
    assert A._slide_editor_for(42, "layout", "AXLayoutArea") is None
    assert A._slide_editor_for(42, "scroll", "AXScrollArea") is None


def test_aim_once_refuses_hit_none_when_window_id_is_none_and_cg_keeps_layer_3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #9: window_id=None · hit=None이면 strict=False여도 거부하고, cg_windows는 레이어 3 보조 창을 유지한다."""
    target = object()
    live = _aim_live(target, pid=42, window_id=None)

    def read(_el: object) -> UIElementNode:
        return live.node

    def window_info_at(_x: float, _y: float) -> tuple[int, int]:
        return (20, 42)

    def element_at(_x: float, _y: float) -> tuple[None, None]:
        return (None, None)

    def no_sleep(_sec: float) -> None:
        return None

    def no_attr(_el: object, _name: str) -> None:
        return None

    monkeypatch.setattr(A, "_read", read)
    monkeypatch.setattr(A, "ax", lambda: SimpleNamespace(attr=no_attr))
    monkeypatch.setattr(A, "_io", lambda: SimpleNamespace(window_info_at=window_info_at, element_at=element_at))
    monkeypatch.setattr(time, "sleep", no_sleep)

    with pytest.raises(CuopError) as exc:
        A._aim_once(live, A.Act("click"), strict=False)
    assert exc.value.code == "ACTION_FAILED"
    assert exc.value.details["kind"] == "hit_test_unavailable"
    assert exc.value.details["physical_delivery_started"] is False

    ax_mod = pytest.importorskip("cuop.collectors.ax")
    assert 3 in ax_mod.WINDOW_LAYERS
    rows = [{"kCGWindowLayer": layer, "kCGWindowNumber": n} for n, layer in ((1, 0), (2, 3), (3, 8), (4, 25), (5, 101))]

    def fake_cg_list(*_args: object) -> list[dict[str, int]]:
        return rows

    monkeypatch.setattr(ax_mod, "CGWindowListCopyWindowInfo", fake_cg_list)
    assert [w["kCGWindowNumber"] for w in ax_mod.cg_windows()] == [1, 2, 3]


def test_late_is_inclusive_and_wait_stops_at_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """P3 #12: _late는 마감 시각(>=)부터 True이고, _wait는 마감을 넘겨 폴링하지 않고 즉시 멈춘다."""
    clock = _install_fake_clock(monkeypatch, start=100.0)

    assert A._late(C.Ctx(deadline=100.1)) is False
    assert A._late(C.Ctx(deadline=100.0)) is True
    assert A._late(C.Ctx(deadline=99.9)) is True
    assert A._late(C.Ctx(deadline=None)) is False

    # 마감 시각(100.15)에서 멈추고 timeout(1.0초 → 101.0)까지 계속 폴링하지 않는다
    assert A._wait(lambda: False, timeout=1.0, deadline=100.15) is False
    assert clock[0] == pytest.approx(100.15)

    # 이미 마감에 도달한 경우 done()이 True여도 False를 돌려준다
    calls: list[int] = []

    def done_true() -> bool:
        calls.append(1)
        return True

    assert A._wait(done_true, timeout=1.0, deadline=clock[0]) is False
    assert calls == []


@pytest.mark.parametrize(
    ("label", "should_match"),
    [
        ("Notizen", False),
        ("Remarques", False),
        ("Comments Pane", False),
        (None, True),
        ("Slide 1 of 2", True),
        ("Folie 1 von 2", True),
        ("슬라이드 편집기 창, 1개 슬라이드 중 1번째 슬라이드", True),
    ],
)
def test_ppt_slide_editor_multilocale_pane_discrimination(
    monkeypatch: pytest.MonkeyPatch, label: str | None, should_match: bool
) -> None:
    """R2 P2 #1: 독일어 Notizen · 프랑스어 Remarques · 임의 비슬라이드 창은 거부, 무라벨 · 다국어 슬라이드 창은 허용."""
    ppt_app = SimpleNamespace(pid=42, name="Microsoft PowerPoint", bundle_id=A.POWERPOINT)
    attrs: dict[tuple[str, str], object] = {
        ("layout", "AXRole"): "AXLayoutArea",
        ("layout", "AXParent"): "scroll",
        ("scroll", "AXRole"): "AXScrollArea",
        ("scroll", "AXChildren"): ["layout"],
    }
    if label is not None:
        attrs[("layout", "AXDescription")] = label

    def app_by_pid(_pid: int) -> Any:
        return ppt_app

    def attr(el: object, name: str) -> object:
        return attrs.get((str(el), name))

    monkeypatch.setattr(A, "ax", lambda: SimpleNamespace(app_by_pid=app_by_pid, attr=attr))

    expected = ("scroll", "layout") if should_match else None
    assert A._slide_editor_for(42, "layout", "AXLayoutArea") == expected
    assert A._slide_editor_for(42, "scroll", "AXScrollArea") == expected


def test_wait_post_done_deadline_and_pointer_focus_deadline_prevents_click(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2 P2 #2: done() 실행 중 마감에 도달하면 _wait는 False, type_ pointer_focus 폴백은 클릭 전 마감 만료 시 0클릭."""
    # 1) _wait: done()이 True를 반환하더라도 그 시점이 마감 이상이면 False
    clock = _install_fake_clock(monkeypatch, start=100.0)

    def done_reaches_exact_deadline() -> bool:
        clock[0] = 100.1
        return True

    assert A._wait(done_reaches_exact_deadline, timeout=1.0, deadline=100.1) is False

    clock[0] = 100.0

    def done_passes_deadline() -> bool:
        clock[0] = 100.2
        return True

    assert A._wait(done_passes_deadline, timeout=1.0, deadline=100.1) is False

    # 2) type_ pointer_focus 폴백: (a) _aim_at 재시도 루프 중 마감 만료 → mouse_click 미호출
    clock = _install_fake_clock(monkeypatch, start=100.0)
    target = object()
    node = UIElementNode(
        id="e1",
        role=Role.COMBOBOX,
        raw_role="AXComboBox",
        name="이름 상자",
        bounds=Bounds(x=10, y=20, w=100, h=40),
    )
    live = SimpleNamespace(el=target, entry=SimpleNamespace(pid=42, window_id=20), node=node, window="win-1")
    clicks: list[tuple[float, float]] = []

    def fake_prepare(*_args: Any, **_kw: Any) -> Any:
        return live

    def fake_read(_el: object) -> UIElementNode:
        return node

    def fake_attr(_el: object, _name: str) -> None:
        return None

    def app_by_pid(_pid: int) -> Any:
        return SimpleNamespace(pid=42, bundle_id="com.microsoft.Excel")

    def app_element(_pid: int) -> str:
        return "excel-app"

    def raise_window(_w: object, _pid: int) -> bool:
        return True

    def set_attr(_el: object, _name: str, _v: object) -> int:
        return 0

    def occluded_window(_x: float, _y: float) -> tuple[int, int]:
        return (10, 999)

    def occluded_hit(_x: float, _y: float) -> tuple[str, int]:
        return ("other", 999)

    def record_click(x: float, y: float, *_rest: Any, **_kw: Any) -> None:
        clicks.append((x, y))

    monkeypatch.setattr(A, "prepare", fake_prepare)
    monkeypatch.setattr(A, "_read", fake_read)
    monkeypatch.setattr(
        A,
        "ax",
        lambda: SimpleNamespace(attr=fake_attr, app_by_pid=app_by_pid, app_element=app_element),
    )
    monkeypatch.setattr(
        A,
        "_io",
        lambda: SimpleNamespace(
            raise_window=raise_window,
            set_attr=set_attr,
            window_info_at=occluded_window,
            element_at=occluded_hit,
            mouse_click=record_click,
        ),
    )

    with pytest.raises(CuopError) as exc_aim:
        A.type_(C.Ctx(headed=True, deadline=101.08), ref="@s1:e1", text="B2")
    assert exc_aim.value.code == "ACTION_FAILED"
    assert exc_aim.value.delivery == "not_delivered"
    assert exc_aim.value.details["kind"] == "deadline"
    assert clicks == []

    # 3) type_ pointer_focus 폴백: (b) _aim_at 반환 직후(클릭 직전) 마감 만료 → mouse_click 미호출
    clock = _install_fake_clock(monkeypatch, start=200.0)

    def aim_then_expire(_live: Any, _act: Any, strict: bool = False, deadline: float | None = None) -> Any:
        del strict, deadline
        clock[0] = 201.05
        return 60.0, 40.0, 20

    monkeypatch.setattr(A, "_aim_at", aim_then_expire)

    with pytest.raises(CuopError) as exc_pre_click:
        A.type_(C.Ctx(headed=True, deadline=201.05), ref="@s1:e1", text="B2")
    assert exc_pre_click.value.code == "ACTION_FAILED"
    assert exc_pre_click.value.delivery == "not_delivered"
    assert exc_pre_click.value.details["kind"] == "deadline"
    assert exc_pre_click.value.details["typed_keystrokes"] == 0
    assert clicks == []


def test_ppt_multilocale_notizen_folie_and_remarques_digit_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex 3차 리뷰 P2 #1: Notizen 부모는 배제, Folie 1 von 2는 채택, Remarques 1은 숫자만으로 통과 금지."""
    # 1) profiles.resolve_landmarks: Notizen 부모는 배제하고 독일어 Folie 1 von 2를 slide_editor로 선택
    notizen_layout = UIElementNode(id="e11", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="Slide 1")
    notizen_scroll = UIElementNode(
        id="e10", role=Role.SCROLLAREA, raw_role="AXScrollArea", name="Notizen", ref=True, children=[notizen_layout]
    )
    folie_layout = UIElementNode(id="e21", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="Folie 1 von 2")
    folie_scroll = UIElementNode(
        id="e20", role=Role.SCROLLAREA, raw_role="AXScrollArea", ref=True, children=[folie_layout]
    )
    tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="AXWindow", name="deck.pptx", children=[notizen_scroll, folie_scroll]
    )
    shown_ids = {n.id for n in tree.walk()}
    refs = _refs_for(tree)
    pins, adv = profiles.resolve_landmarks(profiles.POWERPOINT_PROFILE, tree, shown_ids, refs)
    assert adv == {"slide_editor": "e20"}
    assert "e10" not in pins and pins["e20"] == profiles.PIN_PRIMARY

    # 2) actions._slide_editor_for: 숫자만 있는 'Remarques 1'은 배제, 'Folie 1 von 2'는 허용
    scroll_bad, layout_bad = object(), object()
    scroll_ok, layout_ok = object(), object()
    attrs: dict[tuple[object, str], object] = {
        (layout_bad, "AXRole"): "AXLayoutArea",
        (layout_bad, "AXDescription"): "Remarques 1",
        (layout_bad, "AXParent"): scroll_bad,
        (scroll_bad, "AXRole"): "AXScrollArea",
        (scroll_bad, "AXChildren"): [layout_bad],
        (layout_ok, "AXRole"): "AXLayoutArea",
        (layout_ok, "AXDescription"): "Folie 1 von 2",
        (layout_ok, "AXParent"): scroll_ok,
        (scroll_ok, "AXRole"): "AXScrollArea",
        (scroll_ok, "AXChildren"): [layout_ok],
    }

    def fake_attr(el: object, name: str) -> object:
        return attrs.get((el, name))

    def fake_app_by_pid(_pid: int) -> Any:
        return SimpleNamespace(bundle_id=A.POWERPOINT)

    monkeypatch.setattr(A, "ax", lambda: SimpleNamespace(attr=fake_attr, app_by_pid=fake_app_by_pid))
    assert A._slide_editor_for(42, layout_bad, "AXLayoutArea") is None
    assert A._slide_editor_for(42, layout_ok, "AXLayoutArea") == (scroll_ok, layout_ok)


@MACOS_ONLY
def test_mouse_click_enforces_deadline_before_event_post_and_headed_click_propagates_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex 3차 리뷰 P2 #2: 검증 중 마감이 지나면 CGEventPost 전에 중단하고, headed click도 마감을 전달한다."""
    from cuop.collectors import ax_actions as ax_io

    now = [101.0]
    posted: list[object] = []

    def fake_monotonic() -> float:
        return now[0]

    def slow_check_point(_x: float, _y: float) -> int:
        now[0] = 101.2  # AX 검증 중 마감(101.1) 경과
        return 42

    def fake_window_info(_x: float, _y: float) -> tuple[int, int]:
        return 20, 42

    def noop_guard(_pid: int) -> None:
        return None

    def fake_create_event(*_a: Any) -> object:
        return object()

    def noop_set_field(*_a: Any) -> None:
        return None

    def record_post(_tap: Any, ev: object) -> None:
        posted.append(ev)

    monkeypatch.setattr(ax_io.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(ax_io, "check_point", slow_check_point)
    monkeypatch.setattr(ax_io, "window_info_at", fake_window_info)
    monkeypatch.setattr(ax_io, "guard", noop_guard)
    monkeypatch.setattr(ax_io, "CGEventCreateMouseEvent", fake_create_event)
    monkeypatch.setattr(ax_io, "CGEventSetIntegerValueField", noop_set_field)
    monkeypatch.setattr(ax_io, "CGEventPost", record_post)

    with pytest.raises(CuopError) as exc:
        ax_io.mouse_click(10.0, 20.0, expect=42, expect_window=20, deadline=101.1)
    assert exc.value.code == "ACTION_FAILED"
    assert exc.value.details["kind"] == "deadline"
    assert exc.value.details["physical_delivery_started"] is False
    assert posted == []

    # actions.click(headed=True)이 ctx.deadline을 _aim_at과 io.mouse_click 모두에 전달하는지 확인
    seen_deadlines: list[float | None] = []
    node = UIElementNode(id="e1", role=Role.BUTTON, raw_role="AXButton", name="OK", ref=True)
    live = SimpleNamespace(
        el=object(),
        entry=RefEntry(pid=42, role="button", raw_role="AXButton", window_id=20),
        node=node,
        window=object(),
    )

    def fake_prepare(*_a: Any, **_kw: Any) -> Any:
        return live

    def fake_aim_at(
        _live: Any, _act: Any, strict: bool = False, deadline: float | None = None
    ) -> tuple[float, float, int]:
        del strict
        seen_deadlines.append(deadline)
        return 10.0, 20.0, 20

    def fake_mouse_click(*_a: Any, **kw: Any) -> None:
        seen_deadlines.append(kw.get("deadline"))

    def noop_focus(*_a: Any) -> None:
        return None

    def fake_finish(act: A.Act, _live: Any) -> dict[str, Any]:
        return act.data()

    def fake_resolve(*_a: Any) -> tuple[None, str, Any, Any]:
        return None, "e1", live.entry, live.el

    monkeypatch.setattr(A, "prepare", fake_prepare)
    monkeypatch.setattr(A, "_headed_focus", noop_focus)
    monkeypatch.setattr(A, "_aim_at", fake_aim_at)
    monkeypatch.setattr(A, "_finish", fake_finish)
    monkeypatch.setattr(A, "resolve_ref", fake_resolve)
    monkeypatch.setattr(A, "_io", lambda: SimpleNamespace(mouse_click=fake_mouse_click))

    A.click(C.Ctx(headed=True, deadline=555.5), "@s1:e1")
    assert seen_deadlines == [555.5, 555.5]


def test_skeleton_retains_shallow_landmark_when_deep_pin_ancestors_exceed_budget() -> None:
    """Codex 3차 리뷰 P2 #3: 깊은 new_slide의 조상 이름이 예산을 넘어도 얕은 slide_editor는 skeleton에서 살아남는다."""
    # 깊은 new_slide를 긴 이름의 조상 체인(합계 > 900토큰) 아래에 배치
    deep: UIElementNode = UIElementNode(
        id="e99", role=Role.MENUBUTTON, raw_role="AXMenuButton", name="새 슬라이드", ref=True
    )
    for depth in range(12):
        # 각 조상이 ~90토큰짜리 긴 이름을 가져 깊은 경로를 끝까지 펼치면 900토큰을 넘게 만든다
        long_label = f"container-{depth}-" + ("긴조상라벨설명텍스트" * 12)
        deep = UIElementNode(id=f"e{80 + depth}", role=Role.GROUP, raw_role="AXGroup", name=long_label, children=[deep])
    # 얕은 slide_editor는 바로 루트 아래(깊이 1)
    shallow_layout = UIElementNode(
        id="e11", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="슬라이드 편집기 창, 1번째 슬라이드"
    )
    shallow_editor = UIElementNode(
        id="e10", role=Role.SCROLLAREA, raw_role="AXScrollArea", ref=True, children=[shallow_layout]
    )
    fillers = [
        UIElementNode(
            id=f"e{200 + i}", role=Role.BUTTON, raw_role="AXButton", name=f"버튼{i} " + ("설명 " * 20), ref=True
        )
        for i in range(40)
    ]
    tree = UIElementNode(
        id="e1", role=Role.WINDOW, raw_role="AXWindow", name="deck.pptx", children=[shallow_editor, deep, *fillers]
    )
    snap = Snapshot(
        snapshot_id="s1",
        created_at=0.0,
        app="Microsoft PowerPoint",
        pid=42,
        bundle_id="com.microsoft.Powerpoint",
        window_id=101,
        window_title="deck.pptx",
    )
    pins = {"e10": profiles.PIN_PRIMARY, "e99": profiles.PIN_PRIMARY}
    landmarks = {"slide_editor": "e10", "new_slide": "e99"}

    out = text.render(Namespace(), snap, tree, goal=None, pin=pins, landmarks=landmarks)
    assert text.tokens(out) <= text.BUDGET
    assert "e10 scrollarea" in out
    assert "slide_editor=@s1:e10" in out


@MACOS_ONLY
def test_ax_description_preserved_and_excluded_when_title_and_description_coexist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex 4차 P2 #1: AXTitle='Slide 1' · AXDescription='Notizen' 공존 시 description을 유지하고 배제한다."""
    from cuop.collectors import ax

    fake_el = object()
    # ax._walk 의 ATTRS 순서:
    # Role, Subrole, Title, Description, Value, Help, Placeholder, Enabled, Focused, Selected, Expanded,
    # Position, Size, Identifier, DOMIdentifier, Required, Children
    # AXTitle + AXHelp + AXDescription 공존 시에도 AXDescription('Notizen')이 가려지지 않아야 한다
    vals: list[Any] = [
        "AXLayoutArea",
        None,
        "Slide 1",
        "Notizen",
        None,
        "Edit area help",
        "Placeholder text",
        True,
        False,
        False,
        None,
        None,
        None,
        None,
        None,
        False,
        [],
    ]

    def fake_multi(_el: object, _attrs: object, _opts: int, _out: object) -> tuple[int, list[Any]]:
        return 0, vals

    def fake_token(_el: object) -> None:
        return None

    def fake_is_ax(_el: object) -> bool:
        return True

    monkeypatch.setattr(ax, "is_ax_element", fake_is_ax)
    monkeypatch.setattr(ax, "AXUIElementCopyMultipleAttributeValues", fake_multi)
    monkeypatch.setattr(ax, "token", fake_token)
    walk = ax.Walk(max_depth=4, deadline=1e18)
    node = ax._walk(fake_el, 0, walk, 0)
    assert node is not None
    assert node.name == "Slide 1" and node.description is not None and "Notizen" in node.description

    # 프로필 매칭: description에 Notizen이 있는 자식 · 부모 모두 slide_editor에서 배제된다
    notes_layout = node.model_copy(update={"id": "e11"})
    notes_scroll = UIElementNode(
        id="e10", role=Role.SCROLLAREA, raw_role="AXScrollArea", ref=True, children=[notes_layout]
    )
    parent_notes_layout = UIElementNode(id="e21", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="Slide 1")
    parent_notes_scroll = UIElementNode(
        id="e20",
        role=Role.SCROLLAREA,
        raw_role="AXScrollArea",
        name="Pane",
        description="Notizen",
        ref=True,
        children=[parent_notes_layout],
    )
    real_layout = UIElementNode(id="e31", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="Slide 1 of 2")
    real_scroll = UIElementNode(
        id="e30", role=Role.SCROLLAREA, raw_role="AXScrollArea", ref=True, children=[real_layout]
    )
    tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="deck.pptx",
        children=[notes_scroll, parent_notes_scroll, real_scroll],
    )
    pins, adv = profiles.resolve_landmarks(
        profiles.POWERPOINT_PROFILE, tree, {n.id for n in tree.walk()}, _refs_for(tree)
    )
    assert adv == {"slide_editor": "e30"}
    assert "e10" not in pins and "e20" not in pins


def test_skeleton_depth_aware_ranking_prefers_reachable_shallow_pin_over_preceding_deep_pin() -> None:
    """Codex 4차 P2 #2: 비싼 리본(깊은 pin)이 얕은 slide_editor 앞에 있어도 2차 pass에서 얕은 pin이 우선된다."""
    # 깊은 new_slide의 조상 7개(각 ~180토큰, 합계 > 1,200토큰) 때문에 cap=6 필터 · 1차 deep skeleton 모두 예산을 넘기고,
    # 2차 preserve_deep_pins=False skeleton(width=1)에서 앞선 리본 대신 얕은 slide_editor를 보존해야 한다.
    deep: UIElementNode = UIElementNode(
        id="e99", role=Role.MENUBUTTON, raw_role="AXMenuButton", name="새 슬라이드", ref=True
    )
    for depth in range(18):
        deep = UIElementNode(
            id=f"e{80 + depth}",
            role=Role.GROUP,
            raw_role="AXGroup",
            name=f"r{depth}-" + ("📊🚀🎉🧪🧬" * 20),
            value="📊🚀🎉🧪🧬" * 20,
            children=[deep],
        )
    shallow_layout = UIElementNode(
        id="e11", role=Role.LAYOUTITEM, raw_role="AXLayoutArea", name="슬라이드 편집기 창, 1번째 슬라이드"
    )
    shallow_editor = UIElementNode(
        id="e10", role=Role.SCROLLAREA, raw_role="AXScrollArea", ref=True, children=[shallow_layout]
    )
    heavy_fillers = [
        UIElementNode(
            id=f"e{200 + i}",
            role=Role.GROUP,
            raw_role="AXGroup",
            name=f"h{i}-" + ("📊🚀🎉🧪🧬" * 20),
            value="📊🚀🎉🧪🧬" * 20,
        )
        for i in range(10)
    ]
    tree = UIElementNode(
        id="e1",
        role=Role.WINDOW,
        raw_role="AXWindow",
        name="deck.pptx",
        children=[deep, *heavy_fillers, shallow_editor],
    )
    snap = Snapshot(
        snapshot_id="s1",
        created_at=0.0,
        app="Microsoft PowerPoint",
        pid=42,
        bundle_id="com.microsoft.Powerpoint",
        window_id=101,
        window_title="deck.pptx",
    )
    pins = {"e10": profiles.PIN_PRIMARY, "e99": profiles.PIN_PRIMARY}
    landmarks = {"slide_editor": "e10", "new_slide": "e99"}

    out = text.render(Namespace(), snap, tree, goal=None, pin=pins, landmarks=landmarks)
    assert "(skeleton:" in out
    assert text.tokens(out) <= text.BUDGET
    assert "e10 scrollarea" in out
    assert "slide_editor=@s1:e10" in out
