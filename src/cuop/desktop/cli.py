"""`cuop <command>` — 명령마다 stdout에 JSON envelope 하나 (agent-desktop 2.6 계약).

exit code: 0 성공 · 1 구조화 에러 · 2 인자 파싱 에러(envelope는 출력, INVALID_ARGS).
전역 플래그는 하위 명령 앞뒤 어디에 와도 된다(`cuop --headed click @s1:e2`, `cuop click @s1:e2 --headed`).
"""

import argparse
import functools
import inspect
import json
import os
import sys
import time
import uuid
from collections.abc import Callable
from typing import Any, NoReturn

from cuop.desktop import actions as A
from cuop.desktop import commands as C
from cuop.desktop import system as S
from cuop.desktop import tools as T
from cuop.desktop import waits as W
from cuop.desktop.errors import CuopError, fail, ok

GLOBAL_KEYS = ("session", "headed", "fmt", "goal", "trace", "trace_strict", "verbose", "agent_id", "wait_for")
_ORIG_SNAPSHOT = C.snapshot
GLOBAL_KEYS_WAIT = ("wait_for_gone", "wait_timeout")
# 공개 인자 이름(agent-desktop MCP 스키마) ← 함수 인자 이름
RENAME = {"ref": "ref_id", "from_": "from"}
RENAME_BY = {"find": {"state": "states"}, "launch": {"arg": "args"}, "screenshot": {"path": "output_path"},
             "batch": {"json_": "commands_json"}}  # fmt: skip
# 앱 허용 목록(CUOP_ALLOW_APPS)이 대상을 검사하지 못하는 명령 — 그 세션의 desktop_run은 거부한다(core에 없던 것들이
# 관문으로 새로 열리지 않게: 클립보드 · 알림 · 실행 중인 앱 이름 · 다른 앱 위로 가는 좌표 · 세션 상태)
UNSCOPED = frozenset({"list-apps", "clipboard-get", "clipboard-set", "clipboard-clear", "list-notifications",
                      "dismiss-notification", "dismiss-all-notifications", "notification-action", "hover", "drag",
                      "mouse-move", "mouse-wheel", "session", "trace", "cursor-overlay"})  # fmt: skip


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise CuopError("INVALID_ARGS", f"error: {message}", details={"kind": "parse_error"})


def _globals(p: argparse.ArgumentParser, top: bool, skip: frozenset[str] = frozenset()) -> None:
    d = None if top else argparse.SUPPRESS  # 하위 파서는 위에서 준 값을 덮지 않는다

    def add(*flags: str, **kw: Any) -> None:
        if skip & set(flags):  # 명령 자신의 같은 이름 플래그가 이긴다(clipboard-get --format)
            return
        if kw.get("action") in ("store_true",):
            kw["default"] = False if top else argparse.SUPPRESS
        else:
            kw.setdefault("default", d)
        p.add_argument(*flags, **kw)

    add("--session", help="snapshot namespace (or CUOP_SESSION)")
    add("--headed", action="store_true", help="permit physical input, focus and cursor side effects")
    add("--format", dest="fmt", choices=("json", "text"), help="text = CUOP compact tree (fewer tokens)")
    add("--goal", help="current sub-goal for the text format's task-aware filter")
    add("--trace", help="append trace JSONL to this path")
    add("--trace-strict", action="store_true")
    add("-v", "--verbose", action="store_true")
    add("--agent-id")
    add("-w", "--wait-for", help="poll until a role:text selector appears, then return a snapshot")
    add("--wait-for-gone")
    add("--wait-timeout", type=int)


Handler = Callable[..., dict[str, Any] | list[dict[str, Any]]]
REGISTRY: dict[str, tuple[Handler, list[tuple[tuple[str, ...], dict[str, Any]]]]] = {}


def command(name: str, fn: Handler, *args: tuple[tuple[str, ...], dict[str, Any]]) -> None:
    REGISTRY[name] = (fn, list(args))


def a(*flags: str, **kw: Any) -> tuple[tuple[str, ...], dict[str, Any]]:
    return flags, kw


APP = a("--app")
WIN = a("--window-id")
REFARG = a("ref")

command(
    "snapshot", C.snapshot, APP, WIN,
    a("--surface", default="window", choices=C.SURFACES), a("--root"),
    a("--max-depth", type=int, default=10), a("-i", "--interactive-only", action="store_true"),
    a("--compact", action="store_true"), a("--skeleton", action="store_true"),
    a("--include-bounds", action="store_true"), a("--timeout-ms", type=int, default=3000),
    a(
        "--force-electron-a11y",
        action="store_true",
        help="Detected Chromium apps always enable web a11y; also attempt activation on undetected renderers",
    ),
    a("--diff", action="store_true"),
)  # fmt: skip
command(
    "find", C.find, APP, WIN, a("--role"), a("--name"), a("--value"), a("--text"), a("--description"),
    a("--native-id"), a("--exact", action="store_true"), a("--root"), a("--surface", default="window"),
    a("--state", action="append"), a("--timeout-ms", type=int, default=5000), a("--count", action="store_true"),
    a("--first", action="store_true"), a("--last", action="store_true"), a("--nth", type=int),
    a("--limit", type=int),
)  # fmt: skip
command("get", C.get, REFARG, a("--property", default="text"))
command("is", C.is_, REFARG, a("--property", default="visible"))
TMO = a("--timeout-ms", type=int, default=5000)
for _name, _fn in (
    ("click", A.click),
    ("double-click", A.double_click),
    ("triple-click", A.triple_click),
    ("right-click", A.right_click),
    ("clear", A.clear),
    ("focus", A.focus),
    ("toggle", A.toggle),
    ("check", A.check),
    ("uncheck", A.uncheck),
    ("expand", A.expand),
    ("collapse", A.collapse),
    ("scroll-to", A.scroll_to),
):
    command(_name, _fn, REFARG, TMO)
command("type", A.type_, a("ref", nargs="?"), a("text", nargs="?"), a("--app"), a("--stdin", action="store_true"),
        a("--interval-ms", type=int), a("--timeout-ms", type=int))  # fmt: skip
command("set-value", A.set_value, REFARG, a("value", nargs="?"), a("--stdin", action="store_true"), TMO)
command("select", A.select, REFARG, a("value"), TMO)
command("scroll", A.scroll, REFARG, a("--direction", default="down"), a("--amount", type=int, default=3), TMO)
command("press", A.press, a("combo"), APP, WIN, a("--force", action="store_true"))
command("hover", A.hover, a("ref", nargs="?"), a("--xy"), a("--duration", type=int), TMO)
command(
    "drag", A.drag, a("--from", dest="from_"), a("--to"), a("--from-xy"), a("--to-xy"),
    a("--duration", type=int, default=300), a("--drop-delay", type=int, default=500), TMO,
    a("--wait-for-scope", choices=("from", "to"), default="to"),
)  # fmt: skip
command("mouse-move", A.mouse_move, a("--xy", required=True))
command("mouse-click", A.mouse_click, a("--xy", required=True), a("--button", default="left"),
        a("--count", type=int, default=1), a("--modifiers"))  # fmt: skip
command("mouse-wheel", A.mouse_wheel, a("--x", type=float, required=True), a("--y", type=float, required=True),
        a("--dx", type=int, default=0), a("--dy", type=int, default=0), a("--modifiers"))  # fmt: skip
for _name in ("key-down", "key-up"):
    command(_name, functools.partial(A.held, name=_name), a("combo"), a("--force", action="store_true"))
for _name in ("mouse-down", "mouse-up"):
    command(_name, functools.partial(A.held, name=_name), a("--xy", required=True),
            a("--button", default="left"), a("--modifiers"))  # fmt: skip
command(
    "wait", W.wait, a("ms", nargs="?", type=int), a("--element"), a("--predicate", default="exists"), a("--value"),
    a("--action", default="click"), a("--window"), a("--text"), a("--count", type=int),
    a("--menu", action="store_true"),
    a("--menu-closed", action="store_true"), a("--notification", action="store_true"), a("--event"), WIN, APP,
    a("--timeout", type=int, default=30000),
)  # fmt: skip
command(
    "launch", S.launch, a("app"), a("--timeout", type=int, default=30000), a("--arg", action="append"),
    a("--env", action="append"), a("--cwd"), a("--no-attach", action="store_true"),
    a("--activate", action="store_true"), a("--cdp", type=int, nargs="?", const=0),
)  # fmt: skip
command("close-app", S.close_app, a("app"), a("--force", action="store_true"))
command("focus-window", S.focus_window, WIN, APP, a("--title"))
command("resize-window", S.resize_window, APP, WIN, a("--width", type=float, required=True),
        a("--height", type=float, required=True))  # fmt: skip
command(
    "move-window", S.move_window, APP, WIN, a("--x", type=float, required=True), a("--y", type=float, required=True)
)
for _name, _fn in (("minimize", S.minimize), ("maximize", S.maximize), ("restore", S.restore)):
    command(_name, _fn, APP, WIN)
command("clipboard-get", S.clipboard_get, a("--format", default="text"), a("--out"))
command("clipboard-set", S.clipboard_set, a("text", nargs="?"), a("--stdin", action="store_true"), a("--image"),
        a("--file-url", action="append"))  # fmt: skip
command("clipboard-clear", S.clipboard_clear)
command("screenshot", S.screenshot, a("path", nargs="?"), APP, WIN, a("--screen", type=int))
command("list-surfaces", S.list_surfaces, a("--app", required=True))
command("open-system-surface", S.open_system_surface, a("--surface", required=True))
command("list-notifications", S.list_notifications, APP, a("--text"), a("--limit", type=int))
command("dismiss-notification", S.dismiss_notification, a("index", type=int), APP, a("--expected-app"),
        a("--expected-title"))  # fmt: skip
command("dismiss-all-notifications", S.dismiss_all_notifications, APP)
command("notification-action", S.notification_action, a("index", type=int), a("action"), a("--expected-app"),
        a("--expected-title"))  # fmt: skip
command("list-apps", C.list_apps, APP, a("--timeout-ms", type=int, default=5000))
command("list-windows", C.list_windows, APP, a("--timeout-ms", type=int, default=5000))
command("list-displays", C.list_displays)
command(
    "session", C.session, a("action", choices=("start", "end", "list", "gc")), a("id", nargs="?"), a("--name"),
    a("--no-trace", action="store_true"), a("--screenshots", action="store_true"), a("--cursor", action="store_true"),
    a("--older-than", type=float), a("--ended", action="store_true"), a("--multi-agent", action="store_true"),
)  # fmt: skip
command("trace", T.trace, a("action", choices=("show", "export")), a("--limit", type=int), a("--event"), a("--out"))
command("cursor-overlay", T.cursor_overlay, a("action", choices=("enable", "disable", "status")))


def _mcp_placeholder(ctx: C.Ctx, toolset: str = "full") -> dict[str, Any]:
    """Serve every command as an MCP tool over stdio (desktop_<command>); global flags apply to every call."""
    del ctx, toolset
    return {}


command("mcp", _mcp_placeholder, a("--toolset", choices=("full", "core"), default="full"))  # dispatch가 가로챈다
command("skills", T.skills, a("action", nargs="?", default="list", choices=("list", "get", "path")),
        a("name", nargs="?"), a("reference", nargs="?"), a("--full", action="store_true"))  # fmt: skip
command("status", C.status)
command("permissions", C.permissions, a("--request", action="store_true"), a("--guide", action="store_true"))
command("version", C.version)


def build() -> Parser:
    top = Parser(prog="cuop", description="Structured-UI computer use for AI agents (agent-desktop compatible)")
    _globals(top, top=True)
    sub = top.add_subparsers(dest="command", parser_class=Parser)
    for name, (_, args) in REGISTRY.items():
        p = sub.add_parser(name)
        _globals(p, top=False, skip=frozenset(f for flags, _ in args for f in flags))
        for flags, kw in args:
            p.add_argument(*flags, **kw)
    return top


def run(argv: list[str]) -> tuple[dict[str, Any], int]:
    """argv → (envelope, exit code). batch · MCP도 이 경로를 쓴다."""
    name = next((x for x in argv if x in REGISTRY), "cuop")
    try:
        ns = vars(build().parse_args(argv))
    except CuopError as e:
        return fail(name, e), 2
    name = ns.pop("command") or "help"
    if name == "help":
        return fail(name, CuopError("INVALID_ARGS", "no command given; run cuop --help")), 2
    g = {k: ns.pop(k, None) for k in GLOBAL_KEYS + GLOBAL_KEYS_WAIT}
    ctx = C.Ctx(
        session=g["session"] or os.environ.get("CUOP_SESSION") or None,
        headed=bool(g["headed"]),
        fmt=g["fmt"] or "json",
        goal=g["goal"],
    )
    return observed(name, ctx, ns, g)


QUIET = frozenset({"version", "skills", "trace", "session", "cursor-overlay", "status", "permissions", "help", "mcp"})


def _parse_xy_point(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, str):
        return None
    parts = raw.split(",")
    if len(parts) != 2:
        return None
    try:
        return {"x": float(parts[0].strip()), "y": float(parts[1].strip())}
    except ValueError:
        return None


def _result_point(env: dict[str, Any]) -> dict[str, float] | None:
    data: Any = env.get("data")
    if not isinstance(data, dict):
        return None
    data_map: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    target: Any = data_map.get("target")
    tmap: dict[str, Any] | None = target if isinstance(target, dict) else None  # pyright: ignore[reportUnknownVariableType]
    for cand in (data_map.get("point"), tmap.get("point") if tmap is not None else None):
        if isinstance(cand, dict):
            cmap: dict[str, Any] = cand  # pyright: ignore[reportUnknownVariableType]
            x, y = cmap.get("x"), cmap.get("y")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                return {"x": float(x), "y": float(y)}
    return None


def _bounds_dict(raw: Any) -> dict[str, float] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        bmap: dict[str, Any] = raw  # pyright: ignore[reportUnknownVariableType]
        x, y = bmap.get("x"), bmap.get("y")
        w = bmap.get("width", bmap.get("w"))
        h = bmap.get("height", bmap.get("h"))
    else:
        x = getattr(raw, "x", None)
        y = getattr(raw, "y", None)
        w = getattr(raw, "w", None)
        if w is None:
            w = getattr(raw, "width", None)
        h = getattr(raw, "h", None)
        if h is None:
            h = getattr(raw, "height", None)
    if (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and isinstance(y, (int, float))
        and not isinstance(y, bool)
        and isinstance(w, (int, float))
        and not isinstance(w, bool)
        and isinstance(h, (int, float))
        and not isinstance(h, bool)
    ):
        return {"x": float(x), "y": float(y), "width": float(w), "height": float(h)}
    return None


def _live_bounds(ns: Any, ref: str) -> dict[str, float] | None:
    """HUD가 켜졌을 때만 ref의 현재 bounds를 짧게 다시 읽는다. 실패하면 저장된 entry.bounds로 폴백."""
    try:
        _, _, entry, el = C.resolve_ref(ns, ref)
        try:
            node, _ = C.ax().read_tree(el, max_depth=0, timeout_ms=250)
            if (live := _bounds_dict(getattr(node, "bounds", None))) is not None:
                return live
        except Exception:  # noqa: BLE001
            pass
        return _bounds_dict(entry.bounds)
    except Exception:  # noqa: BLE001 — 권한 · 모의 테스트 · 죽은 요소 등은 저장된 bounds로 폴백
        try:
            _, _, entry = ns.resolve(ref)
            return _bounds_dict(entry.bounds)
        except Exception:  # noqa: BLE001
            return None


def _result_bounds(env: dict[str, Any]) -> dict[str, float] | None:
    data: Any = env.get("data")
    if not isinstance(data, dict):
        return None
    data_map: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    target: Any = data_map.get("target")
    tmap: dict[str, Any] | None = target if isinstance(target, dict) else None  # pyright: ignore[reportUnknownVariableType]
    for cand in (tmap.get("bounds") if tmap is not None else None, data_map.get("bounds")):
        if (b := _bounds_dict(cand)) is not None:
            return b
    return None


def observed(name: str, ctx: C.Ctx, args: dict[str, Any], g: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """dispatch + 사람이 보는 진행 표시(HUD 이벤트)와 세션 trace 한 줄. 표시 · 기록 실패는 명령 결과를 바꾸지 않는다."""
    if name in QUIET:
        env, code = dispatch(name, ctx, args, g)
        if name == "status" and env["ok"] and g.get("trace"):
            env["data"]["tracing"] = True  # --trace PATH도 기록 중
        return env, code
    from cuop.desktop import trace
    from cuop.overlay import client as hud

    started = time.time()
    try:
        ns = ctx.ns  # 끝난 세션이면 여기서 거부 — 아무것도 보내지 않는다
    except CuopError as e:
        return fail(name, e), 1
    try:
        path = trace.sink(ns, g.get("trace"))
        show = hud.enabled(ns)
        if path is not None and g.get("trace_strict"):  # 동작 전에 쓸 수 있는지 — 동작한 뒤에 실패를 알게 되지 않게
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
    except CuopError, OSError:
        if g.get("trace_strict"):
            return fail(name, CuopError("INTERNAL", "trace sink unavailable (--trace-strict); nothing was sent")), 1
        path, show = None, False
    target: dict[str, Any] = {}
    label = ""
    point = _parse_xy_point(args.get("xy") or args.get("to_xy"))
    if ref := args.get("ref") or args.get("from_"):
        try:
            _, _, entry = ns.resolve(str(ref))
            b = entry.bounds
            target = {
                "ref": ref,
                "role": entry.role,
                "bounds": {"x": b.x, "y": b.y, "width": b.w, "height": b.h} if b else None,
            }
            label = f'{entry.role} "{entry.name or ""}" {ref}'  # 이름은 화면 HUD에만, trace에는 남기지 않는다
        except CuopError:
            target = (
                {"ref": ref} if trace.safe_ref(ref) else {}
            )  # 모양이 틀린 ref(에이전트가 넣은 글자)는 남기지 않는다
    elif point is not None:
        label = f"({point['x']:.0f}, {point['y']:.0f})"
    elif args.get("app"):
        label = str(args["app"])
    try:
        step = trace.next_step(ns) if path else int(time.time() * 10) % 100000 if show else 0  # trace 없으면 잠금 없이
    except OSError:
        step = 0
    event: dict[str, Any] | None = (
        {"kind": "step", "step": step, "command": name, "label": label, "session": ctx.session,
         "pid": os.getpid(), "op": uuid.uuid4().hex} if show else None
    )  # fmt: skip
    env: dict[str, Any] | None = None
    try:
        if event is not None:
            start_bounds = (_live_bounds(ns, str(ref)) if ref else None) or target.get("bounds")
            hud.send({**event, "phase": "start", "bounds": start_bounds, "point": point})
        env, code = dispatch(name, ctx, args, g)
    finally:
        if event is not None:
            err: dict[str, Any] = (env.get("error") or {}) if env is not None else {"code": "INTERNAL"}
            end_point = point or (_result_point(env) if env is not None else None)
            end_bounds = _result_bounds(env) if env is not None else None
            end_msg: dict[str, Any] = {
                **event,
                "phase": "end",
                "ok": env["ok"] if env is not None else False,
                "code": err.get("code"),
                "point": end_point,
                "ms": round((time.time() - started) * 1000),
            }
            if end_bounds is not None:
                end_msg["bounds"] = end_bounds
            hud.send(end_msg, spawn=False)
    assert env is not None
    if path is not None:
        try:
            ev = trace.event(name, args, env, started, step)
            if target:
                ev["target"] = target
            trace.record(path, ev, ctx.session)
        except OSError as e:
            if g.get("trace_strict"):
                return fail(name, CuopError("INTERNAL", f"trace write failed: {e}", delivery="unknown")), 1
    return env, code


WAITABLE = frozenset({"snapshot", "press", "hover", "drag", "click", "double-click", "triple-click", "right-click",
                      "type", "set-value", "clear", "focus", "select", "toggle", "check", "uncheck", "expand",
                      "collapse", "scroll", "scroll-to"})  # fmt: skip


def dispatch(name: str, ctx: C.Ctx, args: dict[str, Any], g: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """명령 실행 + 전역 --wait-for/--wait-for-gone. envelope와 exit code."""
    if name == "mcp":  # stdio MCP 서버 — stdout은 JSON-RPC 전용, 끝날 때까지 돌아오지 않는다
        from cuop.desktop.mcp import serve

        serve(ctx, {k: v for k, v in g.items() if k in ("trace", "trace_strict")}, args.get("toolset") or "full")
        return ok(name, {}), 0
    fn = REGISTRY[name][0]
    selector, gone = g.get("wait_for") or g.get("wait_for_gone"), bool(g.get("wait_for_gone"))
    if g.get("wait_for") and g.get("wait_for_gone"):
        return fail(name, CuopError("INVALID_ARGS", "--wait-for and --wait-for-gone are mutually exclusive")), 1
    if selector and (name not in WAITABLE or args.get("root")):
        return fail(name, CuopError("INVALID_ARGS", f"--wait-for works on snapshot, press and ref actions (not {name}"
                                    + (" with --root" if args.get("root") else "") + ")")), 1  # fmt: skip
    if selector:
        try:
            W.Selector.parse(selector)  # 동작 전에 검사 — 잘못된 selector 때문에 동작 결과를 잃지 않게
        except CuopError as e:
            return fail(name, e), 1
    if selector and name == "snapshot":  # 먼저 기다리고 그다음 찍는다 — 실패하면 텍스트 기준 뷰도 그대로(감사 #11)
        try:
            scope = W.scope_of(ctx, name, args)
            waited = W.selector_wait(ctx, scope, selector, gone, g.get("wait_timeout") or 30000, then_snapshot=False)
            if waited.get("target_absent"):
                return ok(name, {k: v for k, v in waited.items() if k != "gone" or gone}), 0
            if fn is _ORIG_SNAPSHOT and C.snapshot is _ORIG_SNAPSHOT:
                pinned_args = dict(args)
                if not pinned_args.get("window_id") and scope.window_id is not None:
                    pinned_args["window_id"] = f"w-{scope.window_id}"
                data = C.snapshot_pinned(ctx, pid=scope.pid, proc_start=scope.proc_start, **pinned_args)
            else:
                data = fn(ctx, **args)
            assert isinstance(data, dict)
            return ok(name, {**data, **{k: v for k, v in waited.items() if k != "gone" or gone}}), 0
        except CuopError as e:
            return fail(name, e), 1
        except Exception as e:  # noqa: BLE001
            return fail(name, CuopError("INTERNAL", f"{type(e).__name__}: {str(e)[:300]}", delivery="unknown")), 1
    front: Any = None  # 동작 전 그 앱의 포커스 창 — 동작이 대화상자 · 패널을 열거나 닫았는지 본다
    pre: W.Scope | None = None  # 동작 전에 잡은 관찰 범위 — 동작이 ref 요소를 없애도(AC → C) 그 창을 다시 읽는다
    if name != "snapshot" and name in WAITABLE and (selector or ctx.fmt == "text"):
        try:
            pre = W.scope_of(ctx, name, args)
            _validate_process(pre.pid, pre.proc_start)
            front = _front_window(pre.pid)
        except CuopError:
            pre = None
    # --stdin 글자를 관찰로 드러내지 않게
    observable = ctx.fmt == "text" and name in WAITABLE - {"snapshot"} and not args.get("stdin")
    try:
        data = fn(ctx, **args)
    except Exception as raw:  # noqa: BLE001 — 예상 못 한 실패도 envelope로
        e = (
            raw
            if isinstance(raw, CuopError)
            else CuopError("INTERNAL", f"{type(raw).__name__}: {str(raw)[:300]}", delivery="unknown")
        )
        if observable and ctx.defer is not None and e.delivery != "not_delivered":  # 실패했지만 반영됐을 수 있다
            _observe_after(ctx, name, args, {}, pre, front)
        return fail(name, e), 1
    if isinstance(data, list):
        return ok(name, data), 0
    if not selector:
        if observable:
            _observe_after(ctx, name, args, data, pre, front)
        return ok(name, data), 0
    try:
        win: dict[str, Any] = data.get("window") or {}
        scope_args = (
            args
            if name != "snapshot"
            else {"app": args.get("app"), "window_id": args.get("window_id") or win.get("id")}
        )
        scope = pre or W.scope_of(ctx, name, scope_args)
        # --stdin: 스냅샷을 찍지도 저장하지도 않는다(입력 글자가 뷰 · Diff 기준에 남지 않게)
        got = W.selector_wait(ctx, scope, selector, gone, g.get("wait_timeout") or 30000,
                              then_snapshot=not args.get("stdin"))  # fmt: skip
    except Exception as raw:  # noqa: BLE001 — 관찰 실패도 동작 결과를 지니고 돌아간다
        e = raw if isinstance(raw, CuopError) else CuopError("INTERNAL", f"{type(raw).__name__}: {str(raw)[:300]}")
        if name != "snapshot":
            e.details["after_action"] = data
            disp: dict[str, Any] = data.get("disposition") or {}
            e.delivery = disp.get("delivery", e.delivery)
        return fail(name, e), 1
    if args.get("stdin"):  # --stdin 글자가 기다린 뒤의 스냅샷 값으로 드러나지 않게 — 트리는 빼고 결과만(감사 #15)
        got = {
            k: v for k, v in got.items() if k in ("snapshot_id", "matched_selector", "elapsed_ms", "gone", "ref_count")
        }
    if name != "snapshot":
        got["after_action"] = data
    return ok(name, got), 0


def _menu_command(ctx: C.Ctx, args: dict[str, Any]) -> bool:
    """잎 메뉴 명령인가 — 하위 메뉴를 여는 항목이면 메뉴 막대(열린 하위 메뉴)를 그대로 본다."""
    try:
        _, _, entry, el = C.resolve_ref(ctx.ns, str(args.get("ref") or ""))
    except CuopError:
        return False
    m = C.ax()
    return (entry.raw_role.startswith("AXMenuItem") or entry.role == "menuitem") and not any(
        m.attr(c, "AXRole") == "AXMenu" for c in m.attr(el, "AXChildren") or ()
    )


def _validate_process(pid: int, proc_start: int | None) -> None:
    """저장한 PID가 아직 허용된 같은 세대 프로세스인지 포커스 · 창 조회 전에 먼저 검증한다."""
    C.check_process_generation(C.ax(), pid, proc_start)


def _front_window(pid: int) -> Any:
    """관찰할 곳을 고르는 데만 쓴다 — 소유자 검증된 포커스 창만 돌려준다."""
    m = C.ax()
    try:
        verify = getattr(m, "verified_focused_window", None)
        if callable(verify):
            return verify(pid)
        return m.steady(m.app_element(pid), "AXFocusedWindow")
    except Exception:  # noqa: BLE001
        return None


def _moved_to(pid: int, front: Any, proc_start: int | None = None) -> str | None:
    """동작 전 포커스 창(front)이 아닌 창(패널 · 대화상자 · 그것이 닫힌 뒤의 문서)이 포커스를 가져갔으면 그 창 id."""
    if front is None:
        return None
    _validate_process(pid, proc_start)
    now = _front_window(pid)
    number = C.ax().window_number(now) if now not in (front, None) else None
    return f"w-{number}" if number else None


def _opens_dialog(ctx: C.Ctx, args: dict[str, Any]) -> bool:
    """이름이 …로 끝나는 명령은 대화상자를 연다(macOS 관례) — 패널은 동작 뒤 1초쯤 늦게 뜬다."""
    try:
        _, _, entry = ctx.ns.resolve(str(args.get("ref") or ""))
    except CuopError:
        return False
    return (entry.name or "").rstrip().endswith(("…", "..."))


def _obs_record(obs: dict[str, Any]) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "snapshot_id": obs["snapshot_id"],
        "complete": obs["complete"],
        "text": obs.get("text"),
    }
    win: Any = obs.get("window")
    if isinstance(win, dict) and win.get("visible") is False:  # pyright: ignore[reportUnknownMemberType]
        rec["window"] = win
    if hint := obs.get("hint"):
        rec["hint"] = hint
    return rec


def _observe_after(
    ctx: C.Ctx, name: str, args: dict[str, Any], data: dict[str, Any], pre: W.Scope | None, front: Any = None
) -> None:
    """텍스트 모드의 액션은 그 창의 변경분(Diff)을 바로 싣는다 — 확인용 snapshot 호출을 아낀다(CUOP 제안 방식).
    desktop_run의 단계(ctx.defer)는 볼 곳만 적고 끝에 한 번 본다 — 기준 뷰는 보낸 관찰만 바꾸므로 Diff가 누적된다."""
    try:
        scope = pre or W.scope_of(ctx, name, args)
        wid = f"w-{scope.window_id}" if scope.window_id else None
        surface = scope.surface if scope.surface in ("menubar", "menu", "menu-bar-extras", "dock") else "window"
        if surface in ("menubar", "menu") and _menu_command(ctx, args):  # 잎 메뉴 명령은 창을 바꾼다 → 창의 Diff
            surface = "window"
        if surface != "window":
            target: dict[str, str | None] = {"app": scope.app, "surface": surface}
        else:
            _validate_process(scope.pid, scope.proc_start)
            if front is not None and _opens_dialog(ctx, args):
                end = time.monotonic() + 2.0
                while time.monotonic() < end:
                    _validate_process(scope.pid, scope.proc_start)
                    if _front_window(scope.pid) != front:
                        break
                    time.sleep(0.1)
            wid = _moved_to(scope.pid, front, scope.proc_start) or wid
            target = {"window_id": wid, "app": scope.app} if wid else {"app": scope.app}
        if ctx.defer is not None:
            ctx.defer[:] = [d for d in ctx.defer if d[0] != target]
            ctx.defer.append((target, scope.pid, front, scope.proc_start))  # 마지막에 다룬 곳이 맨 뒤
            return
        now = _open_window(target, scope.pid, scope.proc_start)
        obs = _look(ctx, now, pid=scope.pid, proc_start=scope.proc_start)
        data["observation"] = _obs_record(obs)
    except Exception as e:  # noqa: BLE001 — 관찰 실패는 동작 결과를 바꾸지 않는다
        data["observation"] = {"error": e.code if isinstance(e, CuopError) else "INTERNAL"}


def _open_window(target: dict[str, str | None], pid: int, proc_start: int | None = None) -> dict[str, str | None]:
    """볼 창. 동작이 그 창을 닫았으면(파일 고르기 등) 그 앱의 지금 창 — 원래 pid · 세대로 고정한다."""
    _validate_process(pid, proc_start)
    m = C.ax()
    if "surface" in target:
        return target
    wid = target.get("window_id")
    if wid:
        try:
            m.window_by_id(int(wid.removeprefix("w-")), pid)
            return {"window_id": wid}
        except CuopError as e:
            if e.code != "WINDOW_NOT_FOUND":
                raise
    label = target.get("app") or str(pid)
    if (
        hasattr(m, "_pick_window_checked")
        and getattr(m, "pick_window", None) is getattr(m, "_ORIG_PICK_WINDOW", object())
        and getattr(m, "app_windows", None) is getattr(m, "_ORIG_APP_WINDOWS", object())
    ):
        win, pick_ax_err = m._pick_window_checked(pid, label)
        if win is None and pick_ax_err:
            raise CuopError(
                "INTERNAL",
                f"could not read windows for {label!r} via AX",
                details={"app": label, "pid": pid, "kind": "ax_read_error"},
            )
    else:
        win = m.pick_window(pid, label)
    if win is None or win.id is None:
        if not wid and (a := m.app_by_pid(pid)) is not None and a.policy != 0:
            if target.get("app") and hasattr(m, "find_app") and m.find_app(target["app"]).pid != pid:
                raise CuopError("WINDOW_NOT_FOUND", "app target resolved to another process instance")
            return target  # 창 없는 백그라운드 앱(메뉴 막대 앱)은 프로세스로 관찰한다
        # 마지막 창이 닫혔다 — 앱 이름으로 다시 찾으면 같은 앱의 다른 인스턴스를 읽을 수 있다
        raise CuopError("WINDOW_NOT_FOUND", "the app has no window left to observe")
    return {"window_id": f"w-{win.id}"}


def _look(
    ctx: C.Ctx, target: dict[str, str | None], *, pid: int | None = None, proc_start: int | None = None
) -> dict[str, Any]:
    auto = C.Ctx(session=ctx.session, headed=ctx.headed, fmt=ctx.fmt, goal=ctx.goal, auto=True)
    if pid is not None and C.snapshot is _ORIG_SNAPSHOT:
        return C.snapshot_pinned(auto, pid=pid, proc_start=proc_start, **target, diff=True)  # type: ignore[arg-type]
    return C.snapshot(auto, **target, diff=True)  # type: ignore[arg-type]


def _unpack_look(item: C.Look) -> tuple[dict[str, str | None], int, Any, int | None]:
    if len(item) == 4:
        return item
    t, pid, front = item
    return t, pid, front, None


def _look_all(ctx: C.Ctx, looks: list[C.Look]) -> list[dict[str, Any]]:
    """desktop_run 끝의 관찰: 창마다 한 번. 메뉴 surface는 마지막 단계가 연 것만(지나간 메뉴는 기준 뷰도 그대로)."""
    out: list[dict[str, Any]] = []
    unpacked = [_unpack_look(item) for item in looks]
    last = {pid: i for i, (_, pid, _, _) in enumerate(unpacked)}
    done: list[tuple[object, ...]] = []
    for i, (t, pid, front, pstart) in enumerate(unpacked):
        if "surface" in t and i != len(unpacked) - 1:
            continue
        try:
            _validate_process(pid, pstart)
            # 그 앱의 마지막 동작이 연 패널이 늦게 떴으면(⌘O 뒤 wait) 이제 그 창을 본다
            late = _moved_to(pid, front, pstart) if i == last[pid] and "surface" not in t else None
            now = _open_window({**t, "window_id": late} if late else t, pid, pstart)
            key: tuple[object, ...] = (
                ("window", now["window_id"]) if now.get("window_id") else (pid, tuple(sorted(now.items())))
            )
            if key in done:
                continue
            obs = _look(ctx, now, pid=pid, proc_start=pstart)
            done.append(key)
        except Exception as e:  # noqa: BLE001 — 닫힌 창 등. 기준 뷰는 그대로라 다음 Diff가 이어 간다
            where = " ".join(f"{k}={v}" for k, v in t.items())
            out.append({"error": e.code if isinstance(e, CuopError) else "INTERNAL", "target": where})
            continue
        rec = _obs_record(obs)
        rec["text"] = str(rec.get("text") or "")
        out.append(rec)
    return out


def batch(ctx: C.Ctx, json_: str, stop_on_error: bool, timeout_ms: int) -> dict[str, Any]:
    """한 프로세스에서 차례로(트랜잭션 아님). 항목 = {"command", "args", "session"?}. 중첩 batch 금지.

    모든 항목을 먼저 검사한다 — 뒤 항목이 잘못돼서 앞의 동작 결과(전달 증거)가 사라지지 않게.
    """
    if len(json_.encode()) > 1 << 20:
        raise CuopError("INVALID_ARGS", "batch JSON exceeds 1 MiB")
    try:
        items = json.loads(json_)
    except ValueError as e:
        raise CuopError("INVALID_ARGS", f"batch JSON: {e}") from None
    return run_steps(ctx, items, stop_on_error, timeout_ms)


def run_steps(
    ctx: C.Ctx, items: Any, stop_on_error: bool, timeout_ms: int, gateway: bool = False, g: dict[str, Any] | None = None
) -> dict[str, Any]:
    """batch와 MCP desktop_run(gateway)의 실행기. gateway: 단계마다 headed · snapshot goal, 인자 형식 검사(직접 도구와
    같은 pydantic 규칙), 세션 지정 없음, 관찰은 끝에 창마다 한 번(`observations`)."""
    from cuop.desktop.errors import VERSION

    if not isinstance(items, list) or len(items) > 64:  # pyright: ignore[reportUnknownArgumentType]
        raise CuopError("INVALID_ARGS", "batch takes a JSON array of at most 64 entries")
    ctx.ns  # 끝난 세션이면 아무것도 실행하지 않는다  # noqa: B018
    plan: list[tuple[str, dict[str, Any], str | None]] = []
    opts: list[dict[str, Any]] = []
    raw: list[Any] = items  # pyright: ignore[reportUnknownVariableType]
    for i, e in enumerate(raw):
        if not isinstance(e, dict):
            raise CuopError("INVALID_ARGS", f"batch entry {i}: use {{command, args, session}}")
        entry: dict[str, Any] = dict(e)  # pyright: ignore[reportUnknownArgumentType]
        cmd: Any = entry.get("command")
        args: Any = entry.get("args") or {}
        opt: dict[str, Any] = {}
        if gateway:
            cmd = step_name(cmd)
            if cmd not in REGISTRY or cmd in ("batch", "mcp"):
                names = ", ".join(sorted(set(REGISTRY) - {"batch", "mcp"}))
                raise CuopError(
                    "INVALID_ARGS", f"step {i}: unknown command {entry.get('command')!r}; commands: {names}"
                )
            if cmd in UNSCOPED and os.environ.get("CUOP_ALLOW_APPS"):
                raise CuopError("POLICY_DENIED", f"step {i}: {cmd} is off in a session limited to allowed apps",
                                details={"kind": "app_not_allowed"}, suggestion="")  # fmt: skip
            if isinstance(args, dict):  # {"command": "click", "ref_id": …}처럼 펼쳐 써도 받는다
                flat = {k: v for k, v in entry.items() if k not in ("command", "args")}
                args = {**flat, **args}  # pyright: ignore[reportUnknownVariableType]
                opt = {k: args.pop(k) for k in ("headed", "goal")[: 2 if cmd == "snapshot" else 1] if k in args}  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            entry = {}
        if set(entry) - {"command", "args", "session"} or cmd in ("batch", "mcp") or cmd not in REGISTRY:
            raise CuopError("INVALID_ARGS", f"batch entry {i}: unknown, nested or malformed command {cmd!r}")
        if not isinstance(args, dict):
            raise CuopError("INVALID_ARGS", f"batch entry {i}: args must be an object")
        if args.get("stdin"):  # pyright: ignore[reportUnknownMemberType]
            raise CuopError("INVALID_ARGS", f"batch entry {i}: stdin is not available inside batch; use text")
        try:
            params = _params(str(cmd), dict(args), typed=gateway)  # pyright: ignore[reportUnknownArgumentType]
            opts.append({k: _typed(k, v, bool if k == "headed" else str | None) for k, v in opt.items()})
        except CuopError as err:
            raise CuopError("INVALID_ARGS", f"step {i}: {err.message}" if gateway else err.message) from None
        plan.append((str(cmd), params, entry.get("session")))
    start = time.monotonic()
    deadline = start + timeout_ms / 1000
    results: list[dict[str, Any]] = []
    stopped: dict[str, Any] | None = None
    baseline: Any = None
    look: list[C.Look] = []
    for i, (cmd, params, session) in enumerate(plan):
        step_goal = opts[i].get("goal")
        sub = C.Ctx(
            session=session or ctx.session,
            headed=bool(opts[i].get("headed")) or ctx.headed,
            fmt=ctx.fmt,
            goal=ctx.goal if step_goal is None else step_goal,
            deadline=deadline,
            defer=look if gateway else None,
        )
        head = {"version": VERSION, "command": cmd, "index": i}
        nxt = plan[i + 1] if i + 1 < len(plan) else None
        left = max(0, round((deadline - time.monotonic()) * 1000))
        sig = inspect.signature(REGISTRY[cmd][0]).parameters
        try:
            # 남은 batch 시간 안에서만 기다린다(형식이 틀리면 이 항목의 INVALID_ARGS). timeout · ms = wait · launch
            for key in {"timeout_ms", "timeout", "ms"} & set(sig):
                want = params.get(key, sig[key].default)
                if want is not None and (isinstance(want, bool) or not isinstance(want, int)):
                    raise CuopError("INVALID_ARGS", f"{cmd}: {key} must be an integer")
                # gateway의 type은 글자 수에 맞춘 자기 기본값을 쓴다
                if want is not None or (key == "timeout_ms" and not gateway):
                    params: dict[str, Any] = {**params, key: min(left if want is None else want, left)}
            if (pace := params.get("interval_ms")) and pace * len(params.get("text") or "") > left:
                raise CuopError("INVALID_ARGS", f"typing at {pace} ms per character takes longer than the {left} ms "
                                "left in this run; send it in a separate call")  # fmt: skip
            sub.ns  # 항목마다 그 세션이 열려 있는지  # noqa: B018
            if nxt and nxt[0] == "wait" and nxt[1].get("event") and cmd != "wait":
                try:  # 동작 뒤 이벤트 대기: 기준선을 동작 전에 잡는다 — 못 잡으면 동작하지 않는다
                    baseline = W.Baseline.take(nxt[1]["event"], nxt[1].get("app"))
                except CuopError as err:  # 이 항목은 시작하지 않는다 — 아래에서 stop_on_error를 똑같이 적용
                    results.append({**head, "ok": False, "execution": "not_started",
                                    "not_started_reason": "baseline_failed", "error": err.to_json()})  # fmt: skip
                    baseline = None
            if results and results[-1]["index"] == i:
                pass
            elif cmd == "wait" and baseline is not None and params.get("event"):
                data = W.wait_event(
                    baseline, params.get("window_id"), params.get("window"), params.get("timeout", 30000)
                )
                baseline = None
                results.append({**head, "ok": True, "execution": "completed", "data": data})
            else:  # 항목마다 HUD · trace를 거친다 — 사람이 batch 안의 단계도 본다(감사 #12)
                env, _ = observed(cmd, sub, params, dict(g or {}))
                if (
                    cmd == "snapshot"
                    and env["ok"]
                    and not params.get("root")
                    and params.get("surface", "window") == "window"
                ):
                    win: dict[str, Any] = env["data"].get("window") or {}  # 이 창의 변경은 이 snapshot이 전한다
                    base = None if params.get("window_id") else env["data"]["app"]  # 앱 기본 창을 본 것
                    seen = win.get("id")
                    look[:] = [
                        x
                        for x in look
                        for t in (x[0],)
                        if t.get("surface") or (t["window_id"] != seen if t.get("window_id") else t["app"] != base)
                    ]
                body = {"data": env["data"]} if env["ok"] else {"error": env["error"]}
                results.append({**head, "ok": bool(env["ok"]), "execution": "completed", **body})
        except CuopError as err:
            results.append({**head, "ok": False, "execution": "completed", "error": err.to_json()})
        except Exception as err:  # noqa: BLE001 — 한 항목의 예상 못 한 실패가 앞 결과를 지우지 않게
            bad = CuopError("INTERNAL", f"{type(err).__name__}: {str(err)[:300]}", delivery="unknown")
            results.append({**head, "ok": False, "execution": "completed", "error": bad.to_json()})
        if not results[-1]["ok"] and stop_on_error:
            stopped = {"reason": "stop_on_error", "index": i}
            break
        if time.monotonic() > deadline and i + 1 < len(plan):
            stopped = {"reason": "deadline", "after_index": i}
            break
    done = len(results)
    for j, (cmd, _, _) in enumerate(plan[done:], start=done):
        why = "stop_on_error" if stopped and stopped["reason"] == "stop_on_error" else "deadline"
        err = CuopError("ACTION_FAILED", f"not started ({why})", details={"kind": "not_started"})
        results.append({"version": VERSION, "ok": False, "command": cmd, "index": j, "execution": "not_started",
                        "not_started_reason": why, "error": err.to_json()})  # fmt: skip
    body: dict[str, Any] = {
        "results": results,
        "semantics": {
            "atomic": False,
            "order": "sequential",
            "batch_retries": False,
            "command_retry_contracts": "preserved",
            "successful_action_disposition": "data.disposition",
            "error_disposition": "error.disposition",
        },  # fmt: skip
        "total_entries": len(plan),
        "completed_entries": done,
        "not_started_entries": len(plan) - done,
        "timeout_ms": timeout_ms,
        "elapsed_ms": round((time.monotonic() - start) * 1000),
        "limits": {"max_entries": 64, "max_input_bytes": 1 << 20},
    }
    if stopped:
        body["stopped"] = stopped
    if gateway:
        body["observations"] = _look_all(ctx, look)
    return body


command("batch", batch, a("json_", metavar="JSON"), a("--stop-on-error", action="store_true"),
        a("--timeout-ms", type=int, default=60000))  # fmt: skip


def step_name(cmd: object) -> str:
    """단계의 명령 이름 — 도구 이름(`desktop_set_value`)으로 써도 같은 명령."""
    return str(cmd).removeprefix("desktop_").replace("_", "-")


def _typed(key: str, value: Any, annotation: Any) -> Any:
    """직접 MCP 도구와 같은 형식 검사("false" → False, "3" → 3)."""
    from pydantic import TypeAdapter, ValidationError

    try:
        return TypeAdapter(annotation).validate_python(value)
    except ValidationError as e:
        raise CuopError("INVALID_ARGS", f"{key}: {e.errors()[0]['msg']}") from None


def _params(cmd: str, args: dict[str, Any], typed: bool = False) -> dict[str, Any]:
    """batch 인자 → 함수 인자. 키 = 명령 자신의 필드 이름(`ref_id` → ref, `combo`, `text` …)."""
    fn = REGISTRY[cmd][0]
    sig = inspect.signature(fn)
    public = {**RENAME, **RENAME_BY.get(cmd, {})}
    alias = {v: k for k, v in public.items()} | {"json": "json_"}
    fields = [
        public.get(k, k) for k, p in sig.parameters.items() if k not in ("ctx", "stdin") and p.kind != p.VAR_KEYWORD
    ]
    valid = "; fields: " + (", ".join(fields + ["headed"] * typed + ["goal"] * (typed and cmd == "snapshot")) or "none")
    out = {alias.get(k, k): v for k, v in args.items()}
    unknown = set(out) - set(sig.parameters) - {"ctx"}
    if unknown:
        raise CuopError("INVALID_ARGS", f"{cmd}: unknown fields {sorted(unknown)}{valid}")
    try:
        sig.bind(None, **out)  # 필수 인자 누락도 실행 전에(앞 항목이 이미 동작한 뒤 INTERNAL로 끝나지 않게)
    except TypeError as e:
        raise CuopError("INVALID_ARGS", f"{cmd}: {e}{valid}") from None
    return {k: _typed(f"{cmd} {k}", v, sig.parameters[k].annotation) for k, v in out.items()} if typed else out


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help") or len(sys.argv) == 1:
        build().print_help(sys.stderr)
        sys.exit(0)
    argv = ["version" if x in ("-V", "--version") and i == 0 else x for i, x in enumerate(sys.argv[1:])]
    if "-v" in argv or "--verbose" in argv:  # 진단은 stderr로만(stdout은 envelope 한 줄)
        import logging

        logging.basicConfig(level=logging.DEBUG, stream=sys.stderr, format="cuop %(levelname)s %(name)s: %(message)s")
    env, code = run(argv)
    if env["command"] == "mcp" and env["ok"]:
        sys.exit(0)
    sys.stdout.write(json.dumps(env, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.exit(code)
