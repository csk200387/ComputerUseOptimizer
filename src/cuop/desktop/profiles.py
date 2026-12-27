"""앱 프로필(App Profiles, OS 무관) — 트리가 비거나 특수한 앱의 핵심 랜드마크와 작업 절차를 정의한다.

설계(WBS 2.1, D21):
- 전역 MCP 지시문에 앱별 예외를 쌓는 대신, 해당 앱의 창을 처음 관찰할 때만 프로필을 전달한다(다른 앱 고정비 0).
- 랜드마크는 언어에 덜 민감한 native_id · raw_role · 구조 조건으로 전체 트리(필터 전)에서 찾는다.
  text.py의 goal/예산 필터에서 최우선으로 고정하고, 실제로 공개 · 재식별 가능한 ref만 헤더에 표시한다.
- 앱별 지침(guide)은 MCP 클라이언트 세션마다 앱당 한 번만 붙는다(mcp.py).
"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from cuop.desktop.store import RefEntry
from cuop.schema import Role, State, UIElementNode


class ControlLabel(BaseModel):
    """사전 UI 테이블 규칙 — AX 이름이 빈 실제 컨트롤에 의미 라벨을 붙인다(기존 이름 덮어쓰기 · 노드 생성 금지)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    raw_role: str | None = None
    role: Role | None = None
    native_id: str | None = None
    native_id_pattern: str | None = None
    # 즉시 부모(1단계 위)의 raw_role 일치 조건
    parent_raw_role: str | None = None
    # 전체 구조 매칭 후보(이미 이름 있는 노드 포함) 기준 개수 · 위치 방어 조건
    expected_matches: int | None = None
    occurrence: int | None = None
    # 모든 매칭 후보가 루트 창 너비의 [min_x_ratio, 1.0] 안쪽에 있어야 규칙이 발동한다
    min_x_ratio: float | None = None
    same_parent: bool = False
    # native_id_pattern의 1번 캡처 그룹(예: ToolBar_QMLTYPE_NN 접두어)이 모든 후보에서 동일해야 한다
    same_id_group: bool = False
    # 모든 후보가 같은 수평 줄(세로 겹침)에 놓여 있어야 한다
    same_row: bool = False
    sort_by_x: bool = False
    # 단일 컨트롤을 가리키는 정확 ID 규칙은 중복 매칭이 나오면 라벨을 붙이지 않는다
    unique_match: bool = True
    scope: Literal["any", "window", "app_or_extras"] = "any"

    @model_validator(mode="after")
    def _validate_rule(self) -> ControlLabel:
        if not self.label.strip():
            raise ValueError("label must be non-empty")
        for field_name in ("raw_role", "native_id", "native_id_pattern", "parent_raw_role"):
            val = getattr(self, field_name)
            if val is not None and not val.strip():
                raise ValueError(f"{field_name} must be non-empty when set")
        if self.raw_role is None and self.role is None:
            raise ValueError("at least one of raw_role or role is required")
        if (
            self.native_id is None
            and self.native_id_pattern is None
            and self.parent_raw_role is None
            and self.expected_matches is None
        ):
            raise ValueError("at least one narrowing selector is required")
        compiled: re.Pattern[str] | None = None
        if self.native_id_pattern is not None:
            try:
                compiled = re.compile(self.native_id_pattern)
            except re.error as exc:
                raise ValueError(f"invalid native_id_pattern: {exc}") from exc
        if self.same_id_group and (compiled is None or compiled.groups < 1):
            raise ValueError("same_id_group requires native_id_pattern with at least one capture group")
        if self.expected_matches is not None and self.expected_matches < 1:
            raise ValueError("expected_matches must be >= 1")
        if self.occurrence is not None:
            if self.occurrence < 0:
                raise ValueError("occurrence must be >= 0")
            if self.expected_matches is None or self.occurrence >= self.expected_matches:
                raise ValueError("occurrence requires expected_matches > occurrence")
        if self.min_x_ratio is not None and not (0.0 <= self.min_x_ratio <= 1.0):
            raise ValueError("min_x_ratio must be in [0.0, 1.0]")
        positional = (
            self.expected_matches is not None
            or self.occurrence is not None
            or self.min_x_ratio is not None
            or self.same_parent
            or self.same_id_group
            or self.same_row
            or self.sort_by_x
        )
        if positional and self.scope == "any":
            raise ValueError("positional/count/geometry rules require scope='window' or 'app_or_extras'")
        return self


class Landmark(BaseModel):
    """필터에서 지우지 않고 우선 유지할 핵심 UI 요소 조건(지정한 조건을 모두 만족할 때 매칭)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    native_id: str | None = None
    raw_role: str | None = None
    role: Role | None = None
    names: tuple[str, ...] = ()
    exclude_names: tuple[str, ...] = ()
    # 지정하면 매칭 노드에서 위로 올라가(최대 3단계) 해당 raw_role 조상을 찾고, 그 조상을 랜드마크 대상으로 삼는다
    parent_raw_role: str | None = None
    # 컨테이너 안쪽 자손(예: 슬라이드 축소판 셀)도 함께 고정(선택 · 포커스된 항목을 먼저, 최대 max_children개)
    pin_children: bool = False
    child_raw_role: str | None = None
    max_children: int = 6
    advertise: bool = True


class AppProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    bundle_id: str
    name: str
    tree_coverage: Literal["full", "partial", "opaque"]
    landmarks: tuple[Landmark, ...] = ()
    ui_table: tuple[ControlLabel, ...] = ()
    guide: str | None = None
    guide_full: str | None = None
    background_hint: str | None = None


PIN_PRIMARY = 6  # 헤더에 알리는 핵심 조작 랜드마크(name_box · slide_editor · new_slide 등)
PIN_SELECTED = 5  # 선택 · 포커스된 자손(현재 슬라이드 축소판 등)
PIN_SECONDARY = 4  # 보조 랜드마크 · 일반 자손(격자 · 축소판 목록 · 상태 표시줄 등)
# PowerPoint 슬라이드 편집기와 노트 · 개요 창을 가르는 공용 어휘(profiles.py · actions.py 공통)
PPT_OTHER_PANES = (
    "노트",
    "notes",
    "notiz",
    "remarque",
    "nota",
    "개요",
    "outline",
    "gliederung",
    "plan",
    "esquema",
    "ノート",
    "アウトライン",
    "메모",
    "备注",
    "大纲",
)
PPT_SLIDE_HINTS = ("슬라이드", "slide", "folie", "diapositiv", "スライド", "幻灯片")


def _raw_matches(actual: str, want: str) -> bool:
    """raw_role 일치: macOS `AX*`와 Windows UIA 컨트롤 타입(`Edit`, `Button/Toggle` 등) 모두 지원한다."""
    a = actual.removeprefix("ControlType.")
    w = want.removeprefix("ControlType.")
    return a == w or a.startswith(f"{w}/")


def _label_text(node: UIElementNode) -> str:
    return " ".join(s for s in (node.name, node.description) if s).lower()


def _matches_node(lm: Landmark, node: UIElementNode) -> bool:
    if lm.native_id is not None and node.native_id != lm.native_id:
        return False
    if lm.raw_role is not None and not _raw_matches(node.raw_role, lm.raw_role):
        return False
    if lm.role is not None and node.role is not lm.role:
        return False
    low = _label_text(node)
    if lm.names and not any(k.lower() in low for k in lm.names):
        return False
    return not (lm.exclude_names and any(k.lower() in low for k in lm.exclude_names))


def _ancestor_with(
    node_id: str,
    parents: dict[str, UIElementNode],
    want_raw: str,
    max_hops: int = 3,
) -> UIElementNode | None:
    cur = node_id
    for _ in range(max_hops):
        parent = parents.get(cur)
        if parent is None:
            return None
        if _raw_matches(parent.raw_role, want_raw):
            return parent
        cur = parent.id
    return None


def _pick_children(container: UIElementNode, lm: Landmark, shown_ids: set[str]) -> list[tuple[str, int]]:
    """컨테이너 아래 고정할 (자손 ID, 우선순위): 선택 · 포커스된 항목을 최우선(PIN_SELECTED), 다음은 끝쪽."""
    cands: list[UIElementNode] = []
    for desc in container.walk():
        if desc is container or desc.id not in shown_ids:
            continue
        if lm.child_raw_role is not None and not _raw_matches(desc.raw_role, lm.child_raw_role):
            continue
        if desc.name or desc.value or desc.ref:
            cands.append(desc)

    def prio(n: UIElementNode) -> int:
        return PIN_SELECTED if (State.SELECTED in n.states or State.FOCUSED in n.states) else PIN_SECONDARY

    if len(cands) <= lm.max_children:
        return [(c.id, prio(c)) for c in cands]
    priority = [c for c in cands if State.SELECTED in c.states or State.FOCUSED in c.states]
    rest = [c for c in cands if c not in priority]
    picked = priority[: lm.max_children]
    remain = lm.max_children - len(picked)
    if remain > 0 and rest:
        # 맨 앞 1개 + 뒤쪽(새로 추가된 항목) 위주로 채운다
        tail = rest[-(remain - 1) :] if remain > 1 else []
        head = [rest[0]] if rest[0] not in tail else []
        picked.extend((head + tail)[:remain])
    return [(c.id, prio(c)) for c in picked]


def _resolvable(entry: RefEntry | None) -> bool:
    """resolve_ref 계약과 일치: AX 토큰이 있거나, 창 id가 있는 유일성 증명 ref만 재식별 가능하다."""
    return entry is not None and (entry.token is not None or (entry.unique and entry.window_id is not None))


def _pin(pins: dict[str, int], node_id: str, priority: int) -> None:
    if priority > pins.get(node_id, 0):
        pins[node_id] = priority


def resolve_landmarks(
    profile: AppProfile,
    full_tree: UIElementNode,
    shown_ids: set[str],
    refs: dict[str, RefEntry],
) -> tuple[dict[str, int], dict[str, str]]:
    """전체 트리에서 프로필 랜드마크를 찾아 (고정할 ID→우선순위 표, 헤더에 알릴 label→eN 표)를 돌려준다.

    - interactive_only · compact · prune 전에 full_tree에서 구조 매칭을 수행한다
      (예: PowerPoint AXLayoutArea는 interactive_only에서 빠지지만 그 부모 AXScrollArea는 남는다).
    - 반환하는 pins · advertised는 모두 shown_ids 안에 실제로 남은 노드만 포함한다.
    - advertised는 추가로 resolve_ref로 재식별 가능한 노드만 포함하며, 숨거나 재식별 불가능한 앞선 후보는
      같은 label의 다음 후보 · 폴백 규칙을 가로막지 않는다.
    """
    parents: dict[str, UIElementNode] = {}
    nodes: list[UIElementNode] = []

    def index(n: UIElementNode) -> None:
        nodes.append(n)
        for c in n.children:
            parents[c.id] = n
            index(c)

    index(full_tree)

    pins: dict[str, int] = {}
    advertised: dict[str, str] = {}
    matched_labels: set[str] = set()

    for lm in profile.landmarks:
        if lm.label in matched_labels:
            continue
        satisfied = False
        for node in nodes:
            if not _matches_node(lm, node):
                continue
            target = _ancestor_with(node.id, parents, lm.parent_raw_role) if lm.parent_raw_role is not None else node
            if target is None:
                continue
            if target is not node and lm.exclude_names:
                tlow = _label_text(target)
                if any(k.lower() in tlow for k in lm.exclude_names):
                    continue
            target_visible = target.id in shown_ids
            if lm.advertise:
                if target_visible:
                    resolvable = _resolvable(refs.get(target.id))
                    _pin(pins, target.id, PIN_PRIMARY if resolvable else PIN_SECONDARY)
                    if target is not node and node.id in shown_ids:
                        _pin(pins, node.id, PIN_SECONDARY)
                    if resolvable:
                        advertised[lm.label] = target.id
                        satisfied = True
                        break
                # 숨었거나 재식별 불가능한 후보면 label을 확정하지 않고 다음 후보 · 폴백을 계속 탐색한다
                continue
            if target_visible:
                _pin(pins, target.id, PIN_SECONDARY)
                if target is not node and node.id in shown_ids:
                    _pin(pins, node.id, PIN_SECONDARY)
            picked = _pick_children(target, lm, shown_ids) if lm.pin_children else []
            for cid, cprio in picked:
                _pin(pins, cid, cprio)
            if target_visible or picked:
                satisfied = True
                if lm.pin_children:
                    break
        if satisfied:
            matched_labels.add(lm.label)

    return pins, advertised


def _matches_control(rule: ControlLabel, node: UIElementNode, parent: UIElementNode | None) -> bool:
    if rule.raw_role is not None and not _raw_matches(node.raw_role, rule.raw_role):
        return False
    if rule.role is not None and node.role is not rule.role:
        return False
    if rule.native_id is not None and node.native_id != rule.native_id:
        return False
    if rule.native_id_pattern is not None:
        if not node.native_id or re.search(rule.native_id_pattern, node.native_id) is None:
            return False
    if rule.parent_raw_role is not None:
        if parent is None or not _raw_matches(parent.raw_role, rule.parent_raw_role):
            return False
    return True


def _positive_bounds(node: UIElementNode) -> bool:
    return node.bounds is not None and node.bounds.w > 0 and node.bounds.h > 0


def _same_horizontal_row(nodes: list[UIElementNode]) -> bool:
    """모든 후보가 유효 bounds를 가지며 같은 가로 줄(세로 겹침 + 상단 편차 제한)에 놓였는지 확인한다."""
    if any(not _positive_bounds(n) for n in nodes):
        return False
    ys = [n.bounds.y for n in nodes if n.bounds is not None]
    bottoms = [n.bounds.y + n.bounds.h for n in nodes if n.bounds is not None]
    heights = [n.bounds.h for n in nodes if n.bounds is not None]
    return min(bottoms) > max(ys) and (max(ys) - min(ys)) <= max(heights) / 2


def _positional_group_key(rule: ControlLabel) -> tuple[object, ...]:
    """같은 후보 집합을 슬롯별로 라벨링하는 positional 규칙 그룹 키."""
    return (
        rule.scope,
        rule.raw_role,
        rule.role,
        rule.native_id,
        rule.native_id_pattern,
        rule.parent_raw_role,
        rule.expected_matches,
        rule.min_x_ratio,
        rule.same_parent,
        rule.same_id_group,
        rule.same_row,
        rule.sort_by_x,
    )


def _match_candidates(
    rule: ControlLabel,
    tree: UIElementNode,
    nodes: list[UIElementNode],
    parents: dict[str, UIElementNode],
) -> list[UIElementNode]:
    matched = [n for n in nodes if _matches_control(rule, n, parents.get(n.id))]
    if not matched:
        return []
    if rule.expected_matches is not None:
        if len(matched) != rule.expected_matches:
            return []
    elif rule.unique_match and len(matched) != 1:
        return []
    if rule.same_parent:
        parent_ids = {parents[n.id].id if n.id in parents else None for n in matched}
        if len(parent_ids) != 1 or None in parent_ids:
            return []
    if rule.same_id_group and rule.native_id_pattern is not None:
        prefixes: set[str] = set()
        for n in matched:
            m = re.search(rule.native_id_pattern, n.native_id or "")
            if m is None or not m.group(1):
                return []
            prefixes.add(m.group(1))
        if len(prefixes) != 1:
            return []
    if rule.min_x_ratio is not None:
        if not _positive_bounds(tree) or any(not _positive_bounds(n) for n in matched):
            return []
        assert tree.bounds is not None
        win_right = tree.bounds.x + tree.bounds.w
        win_bottom = tree.bounds.y + tree.bounds.h
        for n in matched:
            assert n.bounds is not None
            if (n.bounds.x - tree.bounds.x) / tree.bounds.w < rule.min_x_ratio:
                return []
            if n.bounds.x + n.bounds.w > win_right:
                return []
            if n.bounds.y < tree.bounds.y or n.bounds.y + n.bounds.h > win_bottom:
                return []
    if rule.same_row and not _same_horizontal_row(matched):
        return []
    if rule.sort_by_x:
        if any(not _positive_bounds(n) for n in matched):
            return []
        ordered = sorted(matched, key=lambda n: n.bounds.x if n.bounds is not None else 0)
        for prev, curr in zip(ordered, ordered[1:], strict=False):
            assert prev.bounds is not None and curr.bounds is not None
            if prev.bounds.x + prev.bounds.w > curr.bounds.x:
                return []  # 가로 영역이 겹치거나 x가 같은 모호한 배치는 거부한다
        matched = ordered
    return matched


def apply_ui_table(
    profile: AppProfile | None,
    tree: UIElementNode,
    *,
    exhaustive: bool = False,
    full_window: bool = False,
    app_or_extras: bool = False,
) -> tuple[UIElementNode, set[str]]:
    """사전 UI 테이블 규칙을 원본 트리 기준으로 평가해 이름이 빈 실제 노드에 표시 라벨을 채운다.

    - 모든 규칙은 수정 전 원본 트리를 기준으로 평가한다(한 규칙의 라벨이 다음 규칙 매칭을 바꾸지 않는다).
    - 이미 앱이 제공한 name이 있는 노드도 expected_matches · 위치 계산에는 포함하되, 이름은 덮어쓰지 않는다.
    - 같은 positional 그룹 안에서 이미 이름 있는 후보가 다른 슬롯의 라벨과 모순되면 그룹 전체를 거부한다.
    - 위치 · 개수 · 좌표 규칙은 exhaustive(깊이 제한 · 잘림 없는 완전한 트리)일 때만 적용한다.
    """
    if profile is None or not profile.ui_table:
        return tree, set()

    parents: dict[str, UIElementNode] = {}
    nodes: list[UIElementNode] = []

    def index(n: UIElementNode) -> None:
        nodes.append(n)
        for c in n.children:
            parents[c.id] = n
            index(c)

    index(tree)

    eligible: list[ControlLabel] = []
    for rule in profile.ui_table:
        if rule.scope == "window" and not (exhaustive and full_window):
            continue
        if rule.scope == "app_or_extras" and not (exhaustive and app_or_extras):
            continue
        eligible.append(rule)

    pos_groups: dict[tuple[object, ...], list[ControlLabel]] = {}
    standalone: list[ControlLabel] = []
    for rule in eligible:
        if rule.occurrence is not None:
            pos_groups.setdefault(_positional_group_key(rule), []).append(rule)
        else:
            standalone.append(rule)

    proposed: dict[str, set[str]] = {}
    for rule in standalone:
        matched = _match_candidates(rule, tree, nodes, parents)
        for target in matched:
            if target.name is None:
                proposed.setdefault(target.id, set()).add(rule.label)

    for group_rules in pos_groups.values():
        matched = _match_candidates(group_rules[0], tree, nodes, parents)
        if not matched:
            continue
        slot_labels: dict[int, set[str]] = {}
        for r in group_rules:
            assert r.occurrence is not None
            slot_labels.setdefault(r.occurrence, set()).add(r.label)
        contradicted = False
        for idx_pos, cand in enumerate(matched):
            if cand.name is None:
                continue
            cname = cand.name.casefold()
            expected_here = {lbl.casefold() for lbl in slot_labels.get(idx_pos, set())}
            # 이 슬롯에 이미 붙은 네이티브 이름이 기대 라벨과 다르면(예: Quit · 다른 슬롯 이름) 그룹 전체 거부
            if cname not in expected_here:
                contradicted = True
                break
        if contradicted:
            continue
        for r in group_rules:
            assert r.occurrence is not None
            target = matched[r.occurrence]
            if target.name is None:
                proposed.setdefault(target.id, set()).add(r.label)

    # 같은 노드에 서로 다른 라벨을 제안하는 충돌 규칙은 거부한다
    assignments = {nid: next(iter(labels)) for nid, labels in proposed.items() if len(labels) == 1}
    if not assignments:
        return tree, set()

    def rebuild(n: UIElementNode) -> UIElementNode:
        kids = [rebuild(c) for c in n.children]
        if n.id in assignments:
            return n.model_copy(update={"name": assignments[n.id], "children": kids})
        if kids != n.children:
            return n.model_copy(update={"children": kids})
        return n

    return rebuild(tree), set(assignments)


def format_landmarks(advertised: dict[str, str], sid: str, visible_ids: set[str]) -> str:
    """실제 출력 트리에 남은 랜드마크만 한 줄로 요약한다."""
    pairs = [f"{label}=@{sid}:{eid}" for label, eid in advertised.items() if eid in visible_ids]
    return f"landmarks: {', '.join(pairs)}" if pairs else ""


def format_profile(profile: AppProfile, has_run: bool = True) -> str:
    """세션당 한 번 붙이는 앱 프로필 안내 블록. 안내가 없는 UI 테이블 전용 프로필은 빈 문자열을 돌려준다."""
    body = profile.guide if has_run or not profile.guide_full else profile.guide_full
    if not body:
        return ""
    return f"[profile: {profile.name} — {profile.tree_coverage}]\n{body}"


EXCEL_PROFILE = AppProfile(
    bundle_id="com.microsoft.Excel",
    name="Microsoft Excel",
    tree_coverage="opaque",
    landmarks=(
        Landmark(label="name_box", native_id="NameBox"),
        Landmark(label="name_box", role=Role.COMBOBOX, names=("이름 상자", "name box")),
        Landmark(label="formula_bar", native_id="XLFormulaEditor"),
        Landmark(label="formula_bar", role=Role.TEXTBOX, names=("수식 입력줄", "formula bar")),
        Landmark(label="grid", raw_role="AXLayoutArea", advertise=False),
        Landmark(
            label="status_summary",
            role=Role.BUTTON,
            names=("합계:", "sum:", "평균:", "average:", "개수:", "count:"),
            advertise=False,
        ),
    ),
    guide=(
        "- Grid cells and evaluated formula results are not in the AX tree "
        "(formula_bar shows only the active cell's raw text/formula).\n"
        "- Put edits and checks in ONE desktop_run (all headed): focus-window → go to cell: click name_box, "
        'type app="Microsoft Excel" text="<cell>", press return → edit cell: type app="Microsoft Excel" '
        'text="<value>", press return → verify a formula\'s evaluated value: navigate to that cell if off-screen, '
        "then take ONE screenshot as the last step of the same desktop_run (no extra snapshots/finds)."
    ),
    guide_full=(
        "- Grid cells and evaluated formula results are not in the AX tree "
        "(formula_bar shows only the active cell's raw text/formula).\n"
        "- Use headed actions (or batch): focus_window → go to cell: click name_box (headed), "
        'type app="Microsoft Excel" text="<cell>" (headed), press return (headed) → edit cell: '
        'type app="Microsoft Excel" text="<value>" (headed), press return (headed) → verify a formula\'s evaluated '
        "value with ONE screenshot (navigate to that cell first if off-screen; no extra snapshots/finds)."
    ),
)

POWERPOINT_PROFILE = AppProfile(
    bundle_id="com.microsoft.Powerpoint",
    name="Microsoft PowerPoint",
    tree_coverage="opaque",
    landmarks=(
        Landmark(
            label="slide_editor",
            raw_role="AXLayoutArea",
            names=PPT_SLIDE_HINTS,
            exclude_names=PPT_OTHER_PANES,
            parent_raw_role="AXScrollArea",
        ),
        Landmark(label="new_slide", role=Role.MENUBUTTON, names=("새 슬라이드", "new slide")),
        Landmark(label="new_slide", role=Role.BUTTON, names=("새 슬라이드", "new slide")),
        Landmark(
            label="thumbnails",
            native_id="PPT.SlideNavigationCollectionView",
            pin_children=True,
            child_raw_role="AXCell",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="thumbnails",
            raw_role="AXList",
            names=("축소판", "thumbnail"),
            pin_children=True,
            child_raw_role="AXCell",
            max_children=6,
            advertise=False,
        ),
    ),
    guide=(
        "- Slide canvas shapes and text are not in the AX tree; thumbnail cells show each slide's title "
        "once placeholder editing ends.\n"
        "- Do slide edits in ONE desktop_run: click new_slide (headless, if adding) + wait ms=300 → "
        "focus-window → focus slide_editor (scrollarea ref survives new slide) → press tab (title; repeat for body) → "
        "press return → type ref_id=slide_editor (headed) → press escape twice + wait ms=400 "
        "(commits text so thumbnails update in the end-of-run diff; no screenshot needed unless checking layout)."
    ),
    guide_full=(
        "- Slide canvas shapes and text are not in the AX tree; thumbnail cells show each slide's title "
        "once placeholder editing ends.\n"
        "- Sequence: click new_slide (headless, if adding) → focus_window → focus slide_editor "
        "(scrollarea ref survives new slide) → press tab (title; repeat for body, headed) → press return (headed) → "
        "type ref_id=slide_editor (headed) → press escape twice (headed; commits text so thumbnails update in the "
        "diff; no screenshot needed unless checking layout)."
    ),
)

WORD_PROFILE = AppProfile(
    bundle_id="com.microsoft.Word",
    name="Microsoft Word",
    tree_coverage="partial",
    landmarks=(
        Landmark(
            label="document", role=Role.TEXTBOX, raw_role="AXTextArea", names=("페이지", "page", "콘텐츠", "content")
        ),
        Landmark(label="document", role=Role.TEXTBOX, raw_role="AXTextArea"),
        Landmark(label="document_area", raw_role="AXLayoutArea", advertise=False),
    ),
    background_hint=(
        "a document area is empty while the app is in the background; some apps (Microsoft Word) "
        "fill it only after focus-window (headed) — snapshot again ~3 s later"
    ),
    guide=(
        "- Word builds its body text only after being frontmost once: if the document area is empty, "
        "run ONE desktop_run of focus-window, wait ms=3000, snapshot.\n"
        "- Edit body text with headed=true (type, press cmd+a); ribbon buttons work headless."
    ),
    guide_full=(
        "- Word builds its body text only after being frontmost once: if the document area is empty, "
        "call focus_window, wait ~3 s, then snapshot again.\n"
        "- Edit body text with headed=true (type, press cmd+a); ribbon buttons work headless."
    ),
)

DIGITAL_COLOR_METER_PROFILE = AppProfile(
    bundle_id="com.apple.DigitalColorMeter",
    name="Digital Color Meter",
    tree_coverage="full",
    ui_table=(
        ControlLabel(
            label="Display Color Space",
            raw_role="AXPopUpButton",
            native_id="_NS:98",
            parent_raw_role="AXWindow",
        ),
        ControlLabel(
            label="Aperture Size",
            raw_role="AXSlider",
            native_id="_NS:50",
            parent_raw_role="AXWindow",
        ),
    ),
)

STICKIES_PROFILE = AppProfile(
    bundle_id="com.apple.Stickies",
    name="Stickies",
    tree_coverage="full",
    ui_table=(
        ControlLabel(
            label="Note Scroll Area",
            raw_role="AXScrollArea",
            native_id="_NS:149",
            parent_raw_role="AXWindow",
        ),
        ControlLabel(
            label="Note Text",
            raw_role="AXTextArea",
            native_id="_NS:153",
            parent_raw_role="AXScrollArea",
        ),
    ),
)

GRAPHER_PROFILE = AppProfile(
    bundle_id="com.apple.grapher",
    name="Grapher",
    tree_coverage="full",
    ui_table=(
        ControlLabel(
            label="Graph Types",
            raw_role="AXScrollArea",
            native_id="_NS:196",
            parent_raw_role="AXTabGroup",
        ),
    ),
)

# Moonlight Qt Quick 툴바 버튼(moonlight-qt app/gui/main.qml PcView 기준: 우측 3개 버튼).
# QMLTYPE_NN 접미어는 실행마다 바뀌므로 동일 ToolBar 접두어 · 개수(3) · 부모 · 같은 줄 · 우측 비겹침 x 순서로 검증.
_MOONLIGHT_BTN = r"^(.+\.ToolBar_[^.]+)\.NavigableToolButton_[^.]+$"
MOONLIGHT_PROFILE = AppProfile(
    bundle_id="com.moonlight-stream.Moonlight",
    name="Moonlight",
    tree_coverage="partial",
    ui_table=(
        ControlLabel(
            label="Add PC manually",
            raw_role="AXButton",
            native_id_pattern=_MOONLIGHT_BTN,
            parent_raw_role="AXWindow",
            expected_matches=3,
            occurrence=0,
            min_x_ratio=0.5,
            same_parent=True,
            same_id_group=True,
            same_row=True,
            sort_by_x=True,
            scope="window",
        ),
        ControlLabel(
            label="Help",
            raw_role="AXButton",
            native_id_pattern=_MOONLIGHT_BTN,
            parent_raw_role="AXWindow",
            expected_matches=3,
            occurrence=1,
            min_x_ratio=0.5,
            same_parent=True,
            same_id_group=True,
            same_row=True,
            sort_by_x=True,
            scope="window",
        ),
        ControlLabel(
            label="Settings",
            raw_role="AXButton",
            native_id_pattern=_MOONLIGHT_BTN,
            parent_raw_role="AXWindow",
            expected_matches=3,
            occurrence=2,
            min_x_ratio=0.5,
            same_parent=True,
            same_id_group=True,
            same_row=True,
            sort_by_x=True,
            scope="window",
        ),
    ),
)

AMPHETAMINE_PROFILE = AppProfile(
    bundle_id="com.if.Amphetamine",
    name="Amphetamine",
    tree_coverage="full",
    ui_table=(
        ControlLabel(
            label="Amphetamine (status)",
            raw_role="AXMenuBarItem/AXMenuExtra",
            expected_matches=1,
            scope="app_or_extras",
        ),
    ),
)

WIN_EXCEL_PROFILE = AppProfile(
    bundle_id="excel.exe",
    name="Microsoft Excel",
    tree_coverage="partial",
    landmarks=(
        Landmark(label="name_box", native_id="NameBox"),
        Landmark(label="name_box", raw_role="Edit", names=("이름 상자", "name box")),
        Landmark(label="name_box", role=Role.COMBOBOX, names=("이름 상자", "name box")),
        Landmark(label="formula_bar", native_id="FormulaBar"),
        Landmark(label="formula_bar", raw_role="Edit", names=("수식 입력줄", "formula bar")),
        Landmark(label="formula_bar", role=Role.TEXTBOX, names=("수식 입력줄", "formula bar")),
        Landmark(label="grid", raw_role="DataGrid", advertise=False),
        Landmark(label="grid", raw_role="Table", advertise=False),
        Landmark(
            label="sheet_tabs",
            raw_role="Tab",
            names=("시트", "sheet"),
            pin_children=True,
            child_raw_role="TabItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="ribbon",
            raw_role="Tab",
            names=("리본", "ribbon"),
            pin_children=True,
            child_raw_role="TabItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="status_summary",
            role=Role.BUTTON,
            names=("합계:", "sum:", "평균:", "average:", "개수:", "count:"),
            advertise=False,
        ),
        Landmark(
            label="status_summary",
            raw_role="Text",
            names=("합계:", "sum:", "평균:", "average:", "개수:", "count:"),
            advertise=False,
        ),
    ),
    guide=(
        "- Large Excel grids can be virtualized in UIA (formula_bar shows the active cell's raw text/formula).\n"
        "- Batch edits in ONE desktop_run: focus-window → jump via name_box (click headed, type cell address, "
        "press return) → edit cell (headed type + press return; ribbon buttons work headless) → verify evaluated "
        "formula values with ONE screenshot at the end if not shown in the tree."
    ),
    guide_full=(
        "- Large Excel grids can be virtualized in UIA (formula_bar shows the active cell's raw text/formula).\n"
        "- Sequence: focus_window → click name_box (headed), type cell address (headed), press return (headed) → "
        "type cell value (headed), press return (headed); ribbon buttons work headless → verify evaluated formula "
        "results with ONE screenshot if needed."
    ),
)

WIN_POWERPOINT_PROFILE = AppProfile(
    bundle_id="powerpnt.exe",
    name="Microsoft PowerPoint",
    tree_coverage="partial",
    landmarks=(
        Landmark(
            label="slide_editor",
            raw_role="Pane",
            names=PPT_SLIDE_HINTS,
            exclude_names=PPT_OTHER_PANES,
        ),
        Landmark(
            label="slide_editor",
            raw_role="Document",
            names=PPT_SLIDE_HINTS,
            exclude_names=PPT_OTHER_PANES,
        ),
        Landmark(label="new_slide", raw_role="SplitButton", names=("새 슬라이드", "new slide")),
        Landmark(label="new_slide", role=Role.MENUBUTTON, names=("새 슬라이드", "new slide")),
        Landmark(label="new_slide", role=Role.BUTTON, names=("새 슬라이드", "new slide")),
        Landmark(
            label="thumbnails",
            raw_role="List",
            names=("축소판", "thumbnail", "슬라이드", "slide"),
            exclude_names=PPT_OTHER_PANES,
            pin_children=True,
            child_raw_role="ListItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="thumbnails",
            raw_role="Pane",
            names=("축소판", "thumbnail"),
            exclude_names=PPT_OTHER_PANES,
            pin_children=True,
            child_raw_role="ListItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="thumbnails",
            raw_role="Tab",
            names=("축소판", "thumbnail", "슬라이드", "slide"),
            exclude_names=PPT_OTHER_PANES,
            pin_children=True,
            child_raw_role="TabItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="ribbon",
            raw_role="Tab",
            names=("리본", "ribbon"),
            pin_children=True,
            child_raw_role="TabItem",
            max_children=6,
            advertise=False,
        ),
    ),
    guide=(
        "- Slide canvas shapes may be partially exposed in UIA; thumbnails reflect committed slide titles.\n"
        "- Batch slide edits in ONE desktop_run: click new_slide (headless, or press ctrl+m headed) + wait ms=300 → "
        "focus-window → focus slide_editor → press tab to select placeholder → headed type → press escape twice "
        "(commits text so thumbnails update)."
    ),
    guide_full=(
        "- Slide canvas shapes may be partially exposed in UIA; thumbnails reflect committed slide titles.\n"
        "- Sequence: click new_slide (headless, or ctrl+m headed) → focus_window → focus slide_editor → "
        "press tab to pick placeholder → headed type → press escape twice to commit text."
    ),
)

WIN_WORD_PROFILE = AppProfile(
    bundle_id="winword.exe",
    name="Microsoft Word",
    tree_coverage="partial",
    landmarks=(
        Landmark(
            label="document",
            raw_role="Document",
            names=("페이지", "page", "문서", "document", "콘텐츠", "content"),
            exclude_names=("탐색", "navigation", "찾기", "find"),
        ),
        Landmark(label="document", raw_role="Document"),
        Landmark(
            label="document",
            raw_role="Edit",
            names=("페이지", "page", "문서", "document", "콘텐츠", "content"),
            exclude_names=("탐색", "navigation", "찾기", "find"),
        ),
        Landmark(
            label="ribbon",
            raw_role="Tab",
            names=("리본", "ribbon"),
            pin_children=True,
            child_raw_role="TabItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(label="status_bar", raw_role="StatusBar", advertise=False),
    ),
    guide=(
        "- Edit Word body text with headed=true (`type`, `press ctrl+a`, `press ctrl+b`, `press ctrl+s`); "
        "ribbon buttons work headless."
    ),
    guide_full=(
        "- Edit Word body text with headed=true (`type`, `press ctrl+a`, `press ctrl+b`, `press ctrl+s`); "
        "ribbon buttons work headless."
    ),
)

WIN_NOTEPAD_PROFILE = AppProfile(
    bundle_id="notepad.exe",
    name="Notepad",
    tree_coverage="full",
    landmarks=(
        Landmark(label="editor", raw_role="Document", names=("텍스트 편집기", "text editor")),
        Landmark(label="editor", raw_role="Edit", names=("텍스트 편집기", "text editor")),
        Landmark(label="editor", native_id="15", raw_role="Edit"),
        Landmark(label="editor", raw_role="Document"),
        Landmark(label="editor", raw_role="Edit", exclude_names=("찾기", "find", "바꾸기", "replace")),
        Landmark(
            label="menu_bar",
            raw_role="MenuBar",
            pin_children=True,
            child_raw_role="MenuItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="tabs",
            native_id="Tabs",
            pin_children=True,
            child_raw_role="TabItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="tabs",
            raw_role="Tab",
            pin_children=True,
            child_raw_role="TabItem",
            max_children=6,
            advertise=False,
        ),
    ),
    guide=(
        "- Replace the full document headless with `set-value` on `editor`, or insert/append with `type` "
        "(`headed=true`, Unicode IME-safe for Korean).\n"
        "- Save via `press ctrl+s` (headed): in the Save dialog use `press alt+n`, `type` full path, `press return`."
    ),
    guide_full=(
        "- Replace the full document headless with `set_value` on `editor`, or insert/append with `type` "
        "(`headed=true`, Unicode IME-safe for Korean).\n"
        "- Save via `press ctrl+s` (headed): in the Save dialog use `press alt+n`, `type` full path, `press return`."
    ),
)

WIN_CALCULATOR_PROFILE = AppProfile(
    bundle_id="calculatorapp.exe",
    name="Calculator",
    tree_coverage="full",
    landmarks=(
        Landmark(label="display", native_id="CalculatorResults"),
        Landmark(label="display", raw_role="Text", names=("표시", "display")),
        Landmark(label="expression", native_id="CalculatorExpression", advertise=False),
        Landmark(label="expression", raw_role="Text", names=("식", "expression"), advertise=False),
        Landmark(label="equals", native_id="equalButton"),
        Landmark(label="equals", raw_role="Button", names=("같음", "equals")),
        Landmark(label="clear", native_id="clearButton"),
        Landmark(label="clear", native_id="clearEntryButton"),
        Landmark(label="clear", raw_role="Button", names=("지우기", "clear")),
        Landmark(
            label="number_pad",
            native_id="NumberPad",
            pin_children=True,
            child_raw_role="Button",
            max_children=10,
            advertise=False,
        ),
        Landmark(
            label="operators",
            native_id="StandardOperators",
            pin_children=True,
            child_raw_role="Button",
            max_children=6,
            advertise=False,
        ),
    ),
    guide=(
        "- All keypad buttons work headless via UIA InvokePattern; batch the whole calculation in ONE desktop_run "
        "and read `display` from the returned diff (omit `-i` so static result text stays visible)."
    ),
    guide_full=(
        "- All keypad buttons work headless via UIA InvokePattern; click digits/operators/equals and read `display` "
        "from the diff (omit `-i` so static result text stays visible)."
    ),
)

WIN_EXPLORER_PROFILE = AppProfile(
    bundle_id="explorer.exe",
    name="File Explorer",
    tree_coverage="full",
    landmarks=(
        Landmark(label="address_bar", native_id="PART_AutoSuggestBox", exclude_names=("검색", "search")),
        Landmark(label="address_bar", raw_role="Edit", names=("주소", "address"), exclude_names=("검색", "search")),
        Landmark(label="address_bar", raw_role="ToolBar", names=("주소", "address"), exclude_names=("검색", "search")),
        Landmark(label="search_box", raw_role="Edit", names=("검색", "search")),
        Landmark(
            label="nav_tree",
            raw_role="Tree",
            names=("탐색 창", "navigation pane", "트리 보기", "tree view"),
            pin_children=True,
            child_raw_role="TreeItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="nav_tree",
            raw_role="Tree",
            pin_children=True,
            child_raw_role="TreeItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="file_list",
            native_id="listview",
            pin_children=True,
            child_raw_role="ListItem",
            max_children=8,
            advertise=False,
        ),
        Landmark(
            label="file_list",
            raw_role="List",
            names=("항목 보기", "items view"),
            pin_children=True,
            child_raw_role="ListItem",
            max_children=8,
            advertise=False,
        ),
        Landmark(
            label="tabs",
            raw_role="Tab",
            pin_children=True,
            child_raw_role="TabItem",
            max_children=6,
            advertise=False,
        ),
    ),
    guide=(
        "- Jump to any folder in ONE desktop_run (headed): `press alt+d` (or `ctrl+l`) → `type` folder path → "
        "`press return`. `explorer.exe` also hosts `--surface dock` (taskbar) and `--surface menu-bar-extras` (tray)."
    ),
    guide_full=(
        "- Jump to any folder with headed `press alt+d` (or `ctrl+l`), `type` path, `press return`. "
        "`explorer.exe` also hosts `--surface dock` (taskbar) and `--surface menu-bar-extras` (system tray)."
    ),
)

_WIN_BROWSER_LANDMARKS: tuple[Landmark, ...] = (
    Landmark(
        label="address_bar",
        raw_role="Edit",
        names=("주소 및 검색 창", "address and search bar", "주소 표시줄", "address bar"),
    ),
    Landmark(label="address_bar", role=Role.TEXTBOX, names=("주소", "address")),
    Landmark(
        label="tabs",
        raw_role="Tab",
        pin_children=True,
        child_raw_role="TabItem",
        max_children=6,
        advertise=False,
    ),
    Landmark(label="document", raw_role="Document", advertise=False),
)

_WIN_BROWSER_GUIDE = (
    "- Chromium UIA activates automatically on the first snapshot; if the web Document is thin on a cold tab, "
    "wait briefly and snapshot again.\n"
    "- Navigate directly via headed `press ctrl+l`, `type` URL, `press return`; drill into page content with `--root`."
)

WIN_EDGE_PROFILE = AppProfile(
    bundle_id="msedge.exe",
    name="Microsoft Edge",
    tree_coverage="full",
    landmarks=_WIN_BROWSER_LANDMARKS,
    guide=_WIN_BROWSER_GUIDE,
    guide_full=_WIN_BROWSER_GUIDE,
)

WIN_CHROME_PROFILE = AppProfile(
    bundle_id="chrome.exe",
    name="Google Chrome",
    tree_coverage="full",
    landmarks=_WIN_BROWSER_LANDMARKS,
    guide=_WIN_BROWSER_GUIDE,
    guide_full=_WIN_BROWSER_GUIDE,
)

WIN_VSCODE_PROFILE = AppProfile(
    bundle_id="code.exe",
    name="Visual Studio Code",
    tree_coverage="partial",
    landmarks=(
        Landmark(
            label="editor",
            raw_role="Edit",
            names=("편집기", "editor"),
            exclude_names=("찾기", "find", "바꾸기", "replace", "터미널", "terminal"),
        ),
        Landmark(
            label="editor",
            raw_role="Document",
            names=("편집기", "editor"),
            exclude_names=("터미널", "terminal"),
        ),
        Landmark(
            label="explorer_tree",
            raw_role="Tree",
            names=("탐색기", "files explorer", "explorer"),
            pin_children=True,
            child_raw_role="TreeItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(
            label="tabs",
            raw_role="Tab",
            pin_children=True,
            child_raw_role="TabItem",
            max_children=6,
            advertise=False,
        ),
        Landmark(label="status_bar", raw_role="StatusBar", advertise=False),
    ),
    guide=(
        "- Use `press ctrl+shift+p` (Command Palette), `press ctrl+p` (Quick Open), and `press ctrl+s` (Save) headed.\n"
        "- Monaco editor input works best with `headed=true`."
    ),
    guide_full=(
        "- Use `press ctrl+shift+p` (Command Palette), `press ctrl+p` (Quick Open), and `press ctrl+s` (Save) headed.\n"
        "- Monaco editor input works best with `headed=true`."
    ),
)

PROFILES: dict[str, AppProfile] = {
    p.bundle_id: p
    for p in (
        EXCEL_PROFILE,
        POWERPOINT_PROFILE,
        WORD_PROFILE,
        DIGITAL_COLOR_METER_PROFILE,
        STICKIES_PROFILE,
        GRAPHER_PROFILE,
        MOONLIGHT_PROFILE,
        AMPHETAMINE_PROFILE,
        WIN_EXCEL_PROFILE,
        WIN_POWERPOINT_PROFILE,
        WIN_WORD_PROFILE,
        WIN_NOTEPAD_PROFILE,
        WIN_CALCULATOR_PROFILE,
        WIN_EXPLORER_PROFILE,
        WIN_EDGE_PROFILE,
        WIN_CHROME_PROFILE,
        WIN_VSCODE_PROFILE,
    )
}


def for_bundle(bundle_id: str | None) -> AppProfile | None:
    if not bundle_id:
        return None
    if (prof := PROFILES.get(bundle_id)) is not None:
        return prof
    low = bundle_id.strip().lower()
    if low.endswith(".exe"):
        return PROFILES.get(low)
    return None
