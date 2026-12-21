"""`--toolset core`의 묶음 도구 desktop_run — OS는 가짜(앱 둘, 창 하나씩). 관찰 · 기준 뷰 · 허용 목록은 실제 코드."""
# pyright: reportPrivateUsage=false

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import Client
from mcp.types import ImageContent, TextContent

from cuop.desktop import actions as A
from cuop.desktop import cli, mcp, text
from cuop.desktop import commands as C
from cuop.desktop.errors import CuopError
from cuop.schema import Role, UIElementNode

APPS = {1: ("Calc", "test.calc"), 2: ("Notes", "test.notes")}


class World:
    """앱마다 화면 글자 하나와 버튼 하나. 누르면 글자가 늘어난다."""

    def __init__(self) -> None:
        self.display = {1: "0", 2: "a"}
        self.clicks: list[tuple[int, bool]] = []
        self.reads = 0

    def tree(self, pid: int) -> tuple[UIElementNode, Any]:
        self.reads += 1
        kids = [
            UIElementNode(id="e1", role=Role.TEXT, raw_role="AXStaticText", value=self.display[pid]),
            UIElementNode(id="e2", role=Role.BUTTON, raw_role="AXButton", name="Add", ref=True, actions=("Press",)),
        ]
        root = UIElementNode(id="e0", role=Role.WINDOW, raw_role="AXWindow", name=APPS[pid][0], children=kids)
        walk = SimpleNamespace(complete=True, tokens=[f"{pid}-{i}" for i in range(3)], count=3)
        return root, walk


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    from cuop.collectors import ax as real

    monkeypatch.setenv("CUOP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CUOP_OVERLAY", "0")
    monkeypatch.setenv("CUOP_STEP_LOG", str(tmp_path / "steps.jsonl"))
    for k in ("CUOP_SESSION", "CUOP_ALLOW_APPS", "CUOP_JEV"):
        monkeypatch.delenv(k, raising=False)
    w = World()

    def app(pid: int) -> Any:
        return SimpleNamespace(name=APPS[pid][0], pid=pid, bundle_id=APPS[pid][1], policy=0)

    def win(wid: int, pid: int | None = None) -> Any:
        del pid
        return SimpleNamespace(el=wid - 10, id=wid, pid=wid - 10, title=APPS[wid - 10][0], subrole="AXStandardWindow")

    def find_app(name: str) -> Any:
        return next(app(p) for p, (n, _) in APPS.items() if n == name)

    def allowed(pid: int) -> None:
        real.allowed_bundle(APPS[pid][1])  # 실제 허용 목록 검사

    def read_tree(el: int, **_: Any) -> Any:
        return w.tree(el)

    def pick_window(pid: int, name: str) -> Any:
        del name
        return win(pid + 10)

    def resolve(token: str, *_: Any) -> int:
        return int(token.split("-")[0])

    def nothing(*_: Any) -> None:
        return None

    fake = SimpleNamespace(find_app=find_app, app_by_pid=app, window_by_id=win, allowed=allowed, read_tree=read_tree,
                           pick_window=pick_window, resolve=resolve, renderer=nothing, process_start=nothing,
                           AXUIElementCreateApplication=nothing, HAS_TOKENS=True)  # fmt: skip

    def click(ctx: C.Ctx, ref: str, timeout_ms: int = 5000) -> dict[str, Any]:
        del timeout_ms
        _, _, entry, pid = C.resolve_ref(ctx.ns, ref)
        assert entry.name == "Add"
        w.clicks.append((pid, ctx.headed))
        w.display[pid] += "+"
        return A.Act("click", ref, delivery="delivered_unverified").data()

    monkeypatch.setattr(C, "ax", lambda: fake)
    monkeypatch.setattr(cli.W, "ax", lambda: fake)
    monkeypatch.setitem(cli.REGISTRY, "click", (click, cli.REGISTRY["click"][1]))
    return w


async def call(c: Client, tool: str, **args: Any) -> tuple[str, bool]:
    r = await c.call_tool(f"desktop_{tool}", args)
    block = r.content[0]
    assert isinstance(block, TextContent)
    return block.text, bool(r.is_error)


async def refs(c: Client, *apps: str) -> list[str]:
    """앱마다 첫 snapshot → 버튼 ref."""
    out: list[str] = []
    for a in apps:
        tree, _ = await call(c, "snapshot", app=a)
        head = next(line for line in tree.splitlines() if line.startswith("[@"))
        eid = next(line.split()[0] for line in tree.splitlines() if 'button "Add"' in line)
        out.append(f"{head[1 : head.index(']')]}:{eid}")
    return out


def core() -> Client:
    return Client(mcp.build(C.Ctx(fmt="text"), {}, "core"))


def click(ref: str, **kw: Any) -> dict[str, Any]:
    return {"command": "click", "args": {"ref_id": ref, **kw}}


@pytest.mark.anyio
async def test_core_catalog_and_budget() -> None:
    async with core() as c:
        tools = (await c.list_tools()).tools
    assert {t.name.removeprefix("desktop_") for t in tools} == {*mcp.CORE, "run"} and len(tools) == 9
    defs = [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in tools]
    size = sum(text.tokens(json.dumps(d, ensure_ascii=False, separators=(",", ":"))) for d in defs)
    assert size + text.tokens(mcp.INSTRUCTIONS) <= 1400  # 턴마다 다시 읽히는 고정비(D19)
    for old in ("double-click", "get", "focus", "clear", "check", "uncheck", "toggle", "expand", "collapse", "scroll",
                "wait", "launch", "focus-window", "list-windows", "mouse-click", "skills", "right-click"):  # fmt: skip
        assert old in cli.REGISTRY and old in mcp.RUN  # 예전 core 명령은 모두 desktop_run으로 닿는다


@pytest.mark.anyio
async def test_run_sends_one_cumulative_diff_per_window(world: World, tmp_path: Path) -> None:
    async with core() as c:
        calc, notes = await refs(c, "Calc", "Notes")
        before = world.reads
        out, err = await call(c, "run", steps=[click(calc), click(calc, headed=True), click(notes), click(calc)])
        assert not err and world.reads == before + 2  # 단계마다가 아니라 창마다 한 번 읽는다
        lines = out.splitlines()
        assert lines[:4] == [f"{i} click ok unverified" for i in range(4)] and len(lines) == 8
        assert sum(" since @" in x for x in lines) == 2 and '="0+++"' in out and '="a+"' in out
        assert world.clicks == [(1, False), (1, True), (2, False), (1, False)]
        out, _ = await call(c, "click", ref_id=calc)  # 다음 Diff의 기준 = 방금 보낸 관찰
        assert '="0++++"' in out and out.count("~ ") == 1
        # 단계 안의 snapshot이 그 창을 전했으면 끝에 다시 보지 않는다
        out, _ = await call(
            c, "run", steps=[click(calc), {"command": "snapshot", "args": {"app": "Calc", "diff": True}}]
        )
        assert out.count(" since @") == 1 and '="0+++++"' in out
    rows = [json.loads(x) for x in (tmp_path / "steps.jsonl").read_text().splitlines()]
    assert rows[2]["tool"] == "desktop_run" and rows[2]["steps"] == 4 and rows[2]["commands"] == ["click"] * 4
    assert rows[2]["client"] == rows[0]["client"] is not None  # 지시문을 못 받는 클라이언트 판별에 쓴다


@pytest.mark.anyio
async def test_run_stops_at_failure_and_still_observes(world: World) -> None:
    async with core() as c:
        (calc,) = await refs(c, "Calc")
        bad = calc.split(":")[0] + ":e999"
        out, err = await call(c, "run", steps=[click(calc), click(bad), click(calc), click(calc)])
        assert err and len(world.clicks) == 1
        lines = out.splitlines()
        assert lines[0] == "0 click ok unverified" and lines[1].startswith("1 click error STALE_REF: ")
        assert "[retry=safe]" in lines[1] and lines[2] == "2-3 not started (stop_on_error)" and '="0+"' in out


@pytest.mark.anyio
async def test_landed_failure_is_observed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """실패했어도 이미 전달됐을 수 있는 단계의 창은 본다."""

    def half(ctx: C.Ctx, ref: str, timeout_ms: int = 5000) -> dict[str, Any]:
        del ctx, ref, timeout_ms
        world.display[1] = "half"
        raise CuopError("ACTION_FAILED", "stopped part way", delivery="delivered_unverified")

    monkeypatch.setitem(cli.REGISTRY, "toggle", (half, []))
    async with core() as c:
        (calc,) = await refs(c, "Calc")
        out, err = await call(c, "run", steps=[{"command": "toggle", "args": {"ref_id": calc}}])
        assert err and "[delivered_unverified, retry=unsafe]" in out and '="half"' in out


@pytest.mark.anyio
async def test_run_rejects_bad_steps_before_acting(world: World) -> None:
    async with core() as c:
        (calc,) = await refs(c, "Calc")
        cases: tuple[tuple[dict[str, Any], str], ...] = (
            ({"command": "scroll", "args": {"ref_id": calc, "dir": "up"}}, "fields: ref_id, direction, amount"),
            ({"command": "scroll", "args": {}}, "fields: ref_id"),
            ({"command": "scroll", "args": {"ref_id": calc, "amount": "lots"}}, "scroll amount:"),
            ({"command": "clik"}, "commands: "),
            ({"command": "mcp"}, "unknown command"),  # 서버 안에서 stdio 서버를 또 띄우지 않는다
            ({"command": "batch", "args": {"commands_json": "[]"}}, "unknown command"),
            ({"command": "click", "args": {"ref_id": calc, "session": "other"}}, "unknown fields ['session']"),
        )
        for step, want in cases:
            out, err = await call(c, "run", steps=[click(calc), step])
            assert err and out.startswith("error INVALID_ARGS: step 1: ") and want in out
            assert out.endswith("(nothing was run)")
        assert world.clicks == []


@pytest.mark.anyio
async def test_run_obeys_allow_list(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    touched: list[str] = []
    monkeypatch.setattr(A, "_io", lambda: touched.append("io"))
    async with core() as c:
        calc, notes = await refs(c, "Calc", "Notes")
        monkeypatch.setenv("CUOP_ALLOW_APPS", "test.calc")
        out, err = await call(c, "run", steps=[click(calc), click(notes)])
        assert err and "1 click error POLICY_DENIED" in out and world.clicks == [(1, False)]
        focus = {"command": "focus", "args": {"ref_id": notes, "headed": True}}  # 실제 액션 함수도 OS 호출 전에 거부
        out, err = await call(c, "run", steps=[focus])
        assert err and "0 focus error POLICY_DENIED" in out and not touched
        out, err = await call(c, "run", steps=[{"command": "snapshot", "args": {"app": "Notes"}}])
        assert err and "POLICY_DENIED" in out and "button" not in out
        for cmd in ("clipboard-get", "list-apps", "drag"):  # 허용 목록이 대상을 검사하지 못하는 명령
            out, err = await call(c, "run", steps=[click(calc), {"command": cmd}])
            assert err and "POLICY_DENIED" in out and "nothing was run" in out
        assert world.clicks == [(1, False)]


@pytest.mark.anyio
async def test_run_returns_screenshot_as_image(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    del world

    def shot(ctx: C.Ctx, app: str | None = None, window_id: str | None = None) -> dict[str, Any]:
        del ctx, app, window_id
        return {"format": "png", "width": 10, "height": 20, "data": "aGVsbG8="}

    monkeypatch.setitem(cli.REGISTRY, "screenshot", (shot, []))
    async with core() as c:
        r = await c.call_tool("desktop_run", {"steps": [{"command": "screenshot", "args": {"app": "Calc"}}]})
        head, image = r.content
        assert isinstance(head, TextContent) and "aGVs" not in head.text and '"width":10' in head.text
        assert isinstance(image, ImageContent) and image.data == "aGVsbG8="


@pytest.mark.anyio
async def test_closed_window_falls_back_to_the_app(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """파일을 고르면 패널 창이 닫힌다 — 관찰 실패 대신 그 앱의 지금 창을 준다."""
    del world
    async with Client(mcp.build(C.Ctx(fmt="text"), {}, "core")) as c:
        (ref,) = await refs(c, "Calc")

        nxt = SimpleNamespace(el=1, id=21, pid=1, title="Calc", subrole="AXStandardWindow")

        def by_id(wid: int, pid: int | None = None) -> Any:
            if wid != 21:
                raise CuopError("WINDOW_NOT_FOUND", f"w-{wid} {pid}")
            return nxt

        def pick(pid: int, name: str) -> Any:
            assert pid == 1 and name  # 앱 이름이 아니라 동작한 프로세스의 창
            return nxt

        monkeypatch.setattr(C.ax(), "window_by_id", by_id)
        monkeypatch.setattr(C.ax(), "pick_window", pick)
        out, err = await call(c, "run", steps=[{"command": "click", "args": {"ref_id": ref}}])
        assert not err and '"0+"' in out
        assert "observation failed" not in out


def test_closed_last_window_is_not_replaced_by_another_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    """마지막 창이 닫혔으면 앱 이름으로 다시 찾지 않는다 — 같은 앱의 다른 인스턴스 문서를 주게 된다."""

    def gone(wid: int, pid: int) -> Any:
        raise CuopError("WINDOW_NOT_FOUND", f"w-{wid} {pid}")

    def none(*_: Any) -> None:
        return None

    policy = [0]

    def app(pid: int) -> Any:
        return SimpleNamespace(pid=pid, policy=policy[0])

    monkeypatch.setattr(C, "ax", lambda: SimpleNamespace(window_by_id=gone, pick_window=none, app_by_pid=app))
    targets: tuple[dict[str, str | None], ...] = ({"window_id": "w-11", "app": "Calc"}, {"app": "Calc"})
    for target in targets:  # 뒤쪽 = 메뉴로 닫은 경우(창 id 없음)
        with pytest.raises(CuopError, match="no window left"):
            cli._open_window(target, 1)
    policy[0] = 1  # 창 없는 메뉴 막대 앱은 그대로 프로세스로 본다
    assert cli._open_window({"app": "Bar"}, 1) == {"app": "Bar"}


def test_type_without_ref_needs_app_and_headed() -> None:
    with pytest.raises(CuopError, match="give a ref, or app"):
        A.type_(C.Ctx(), text="x")
    with pytest.raises(CuopError) as e:
        A.type_(C.Ctx(), app="Calc", text="x")
    assert e.value.code == "POLICY_DENIED"


def test_keys_go_to_the_panel_service_only_while_a_panel_has_focus(monkeypatch: pytest.MonkeyPatch) -> None:
    """열기 · 저장 패널(다른 프로세스가 그림)이 포커스면 그 앱의 패널 서비스로, 보통 키는 그 앱에만."""
    io = pytest.importorskip("cuop.collectors.ax_actions")

    def service(pid: int) -> int:
        return pid + 100

    monkeypatch.setattr(io, "_panel_service", service)
    for ident, receiver in (("open-panel", 101), ("GoToWindow", 101), (None, 1)):

        def attr(el: Any, name: str, ident: str | None = ident) -> Any:
            del el
            return "win" if name == "AXFocusedWindow" else ident

        monkeypatch.setattr(io, "steady", attr)
        assert io._key_target(1, io.panel(1)) == receiver

    def missing(pid: int) -> None:
        del pid

    monkeypatch.setattr(io, "_panel_service", missing)
    with pytest.raises(CuopError, match="nothing sent"):  # 앱으로 보내고 성공이라 하지 않는다
        io._key_target(1, "win")


def test_goto_that_does_not_open_stops_the_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    """⌘⇧G가 안 먹었는데 다음 단계가 경로를 파일 이름 칸에 치지 않게 — 실패로 멈춘다."""
    io = pytest.importorskip("cuop.collectors.ax_actions")

    def panel(pid: int) -> str:
        del pid
        return "save"

    def same(*_: Any) -> bool:
        return False

    def nothing(*_: Any) -> None:
        return None

    for name, fn in (("panel", panel), ("_until", same), ("guard", nothing), ("allowed", nothing), ("attr", nothing),
                     ("CGEventPostToPid", nothing), ("_key_target", nothing)):  # fmt: skip
        monkeypatch.setattr(io, name, fn)
    with pytest.raises(CuopError, match="did not open Go to Folder"):
        io.key_combo("cmd+shift+g", 1)


@pytest.mark.anyio
async def test_wait_for_window_stays_inside_the_allow_list(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """허용 목록이 있으면 앱 없이 기다려도 다른 앱 창 제목이 나오지 않는다."""
    del world
    fake = C.ax()

    def running() -> list[Any]:
        return [fake.app_by_pid(p) for p in APPS]

    def permitted(pid: int) -> bool:
        return pid == 1

    def windows(pid: int) -> list[Any]:
        return [SimpleNamespace(title=f"secret {pid}", ref_id=f"w-{pid}")]

    for name, fn in (("running_apps", running), ("_permitted", permitted), ("app_windows", windows),
                     ("allow_list", lambda: {"test.calc"})):  # fmt: skip
        monkeypatch.setattr(fake, name, fn, raising=False)
    assert cli.W.wait(C.Ctx(), window="secret", timeout=50)["window"]["title"] == "secret 1"
    with pytest.raises(CuopError, match="limited to allowed apps"):
        cli.W.wait(C.Ctx(), event="app-launched", timeout=50)


def test_unreadable_focus_is_not_a_transition(monkeypatch: pytest.MonkeyPatch) -> None:
    """포커스 창을 잠깐 못 읽은 것(None)을 '패널이 닫혔다'로 보지 않는다."""
    io = pytest.importorskip("cuop.collectors.ax_actions")
    for now, moved in ((None, False), ("save", False), ("doc", True)):

        def attr(el: Any, name: str, now: str | None = now) -> Any:
            del el, name
            return now

        monkeypatch.setattr(io, "attr", attr)
        assert io._moved_on(1, "save") is moved


@pytest.mark.anyio
async def test_event_wait_after_a_step_stays_inside_the_allow_list(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """desktop_run은 기준선을 앞 단계 전에 잡는다 — 그 길에서도 허용 목록을 지키고, 밖으로 간 포커스는 알리지 않는다."""
    fake, focus = C.ax(), [(1, 11)]

    def matching(pid: int) -> Any:
        return SimpleNamespace(name=APPS[pid][0], pid=pid, matches=lambda q: q == APPS[pid][0])  # pyright: ignore[reportUnknownLambdaType]

    def running() -> list[Any]:
        return [matching(p) for p in APPS]

    def permitted(pid: int) -> bool:
        return pid == 1

    def now() -> tuple[int, int]:
        return focus[0]

    def none(*_: Any) -> set[Any]:
        return set()

    for name, fn in (("running_apps", running), ("_permitted", permitted), ("allow_list", lambda: {"test.calc"})):
        monkeypatch.setattr(fake, name, fn, raising=False)
    for name, fn in (("_focus", now), ("_windows", none), ("_surfaces", none)):
        monkeypatch.setattr(cli.W, name, fn)
    async with core() as c:
        (calc,) = await refs(c, "Calc")
        for args in ({}, {"app": "Notes"}, {"window_id": "w-12"}):
            wait = {"command": "wait", "args": {"event": "focus-changed", **args}}
            out, err = await call(c, "run", steps=[click(calc), wait])
            assert err and "POLICY_DENIED" in out and world.clicks == []

    def anyone(pid: int) -> bool:
        return pid > 0

    monkeypatch.setattr(fake, "_permitted", anyone)
    base = cli.W.Baseline.take("focus-changed", "Calc")
    focus[0] = (2, 12)  # 허용된 다른 앱이 먼저 포커스를 받아도 Calc를 기다린다
    with pytest.raises(CuopError) as e:
        cli.W.wait_event(base, None, None, 50)
    assert e.value.code == "TIMEOUT"


@pytest.mark.anyio
async def test_panel_that_opens_late_is_what_the_run_observes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """⌘O 뒤 wait 동안 패널이 떴으면 문서가 아니라 패널을 본다 — 마지막 동작이 다른 앱이어도, 같은 창은 한 번만."""
    front = ["doc"]

    def front_window(pid: int) -> str:
        return front[0] if pid == 1 else "notes"

    def late(ctx: C.Ctx, ms: int) -> dict[str, Any]:
        del ctx, ms
        front[0] = "panel"
        return {}

    def number(el: str) -> int:
        return {"doc": 11, "panel": 12, "notes": 12}[el]

    monkeypatch.setattr(cli, "_front_window", front_window)
    monkeypatch.setattr(C.ax(), "window_number", number, raising=False)
    monkeypatch.setitem(cli.REGISTRY, "wait", (late, []))
    async with core() as c:
        calc, notes = await refs(c, "Calc", "Notes")
        before = world.reads
        out, err = await call(c, "run", steps=[click(calc), click(notes), {"command": "wait", "args": {"ms": 1}}])
        assert not err and world.reads == before + 1 and '"Notes"' in out and '"Calc"' not in out


def test_waits_stop_at_the_run_deadline() -> None:
    """기다림이 묶음의 시간을 넘지 않는다 — 앞 단계의 결과를 잃지 않게."""
    steps = [{"command": "wait", "args": {"ms": 5000}}, {"command": "wait", "args": {"ms": 5000}}]
    slow = {"command": "type", "args": {"ref_id": "@s1:e1", "text": "x" * 50, "interval_ms": 100}}
    body = cli.run_steps(C.Ctx(fmt="text"), [slow], True, 80, gateway=True)
    assert "takes longer" in body["results"][0]["error"]["message"]  # 글자를 넣다 끊기지 않게 시작 전에 거부
    body = cli.run_steps(C.Ctx(fmt="text"), steps, True, 80, gateway=True)
    assert body["elapsed_ms"] < 1000 and body["stopped"]["reason"] == "deadline" and body["results"][0]["ok"]


def test_steady_retries_a_failed_read_but_not_a_missing_attribute(monkeypatch: pytest.MonkeyPatch) -> None:
    ax = pytest.importorskip("cuop.collectors.ax")
    for answers, want, calls in (([(-25204, None), (0, "win")], "win", 2), ([(-25212, None)], None, 1)):
        left = list(answers)

        def copy(el: Any, name: str, out: Any, left: list[Any] = left) -> Any:
            del el, name, out
            return left.pop(0)

        monkeypatch.setattr(ax, "AXUIElementCopyAttributeValue", copy)
        assert ax.steady("app", "AXFocusedWindow") == want and len(answers) - len(left) == calls
