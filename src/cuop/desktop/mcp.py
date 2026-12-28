"""`cuop mcp` — 모든 명령을 stdio MCP 도구로(agent-desktop 카탈로그와 같은 이름: `desktop_<command>` ·
하위 명령은 `desktop_session_start`처럼 하나씩, 인자 이름도 공개 스키마(`ref_id` · `from` …)).

도구의 인자 = 그 명령 함수의 인자(시그니처에서 스키마를 만든다). 결과 = structuredContent와 텍스트 블록의
envelope, 인라인 스크린샷은 이미지 블록. `--format text`로 띄우면 텍스트 블록에서만 텍스트 관찰
(`data.text` · `data.observation.text`)을 JSON 밖 다음 줄에 붙인다 — 줄바꿈 escape 토큰을 아낀다.
`mcp`에 준 전역 플래그(--session · --headed · --format · --goal)는 모든 호출에 적용된다. 호출은 한 번에 하나씩(잠금).
"""

import inspect
import json
import os
import sys
import threading
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any, cast

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.types import CallToolResult, ContentBlock, ImageContent, TextContent
from pydantic import Field

from cuop.desktop import commands as C
from cuop.desktop.cli import RENAME, RENAME_BY, run_steps, step_name
from cuop.desktop.errors import VERSION, CuopError, fail
from cuop.desktop.store import Namespace
from cuop.optimizer import jev

SKIP = frozenset({"mcp"})
# agent-desktop처럼 하위 명령마다 도구 하나(desktop_session_start …) — 동작 인자 대신 이름, 그 동작이 쓰는 인자만
LEAVES: dict[str, dict[str, tuple[str, ...]]] = {
    "session": {"start": ("name", "no_trace", "screenshots", "cursor", "multi_agent"), "end": ("id",), "list": (),
                "gc": ("ended", "older_than")},
    "trace": {"show": ("limit", "event"), "export": ("limit", "out")},
    "skills": {"list": (), "get": ("name", "reference", "full"), "path": ()},
    "cursor-overlay": {"enable": (), "disable": (), "status": ()},
}  # fmt: skip
_OPT = str | int | float | bool | None
# 상태 없는 프로세스라 누른 채로 둘 수 없어 항상 거부하지만, 인자 모양은 agent-desktop과 같게(검사 후 거부)
HELD: dict[str, list[tuple[str, Any, Any]]] = {
    "key-down": [("combo", str, inspect.Parameter.empty), ("force", bool, False)],
    "key-up": [("combo", str, inspect.Parameter.empty), ("force", bool, False)],
    "mouse-down": [("xy", str, inspect.Parameter.empty), ("button", str, "left"), ("modifiers", str | None, None)],
    "mouse-up": [("xy", str, inspect.Parameter.empty), ("button", str, "left"), ("modifiers", str | None, None)],
}
# headed 인자를 받는 도구 — ref 액션 · 키 · 마우스 · 알림 변경(물리 입력이나 앞으로 가져오기가 필요할 수 있는 것)
HEADED = frozenset({"click", "double-click", "triple-click", "right-click", "type", "set-value", "clear", "focus",
                    "select", "toggle", "check", "uncheck", "expand", "collapse", "scroll", "scroll-to", "press",
                    "hover", "drag", "mouse-move", "mouse-click", "mouse-wheel", "dismiss-notification",
                    "dismiss-all-notifications", "notification-action", "notifications"})  # fmt: skip
# --toolset core: 자주 쓰는 도구만 짧은 설명 · 자주 쓰는 인자만 스키마에(숨긴 인자도 보내면 동작한다). 도구 정의는
# 턴마다 다시 읽히는 고정비다(전체 68개 ≈ 5.5k토큰, D14 · D19). 나머지 명령은 desktop_run의 한 줄 목록으로 연다.
def _press_help(platform: str) -> str:
    return f"Send a key or shortcut (return, {'ctrl' if platform == 'win32' else 'cmd'}+s) to an app / window."


def _run_help(platform: str) -> str:
    return _RUN.replace("{details}", "cuop-windows" if platform == "win32" else "cuop-macos")


CORE: dict[str, tuple[str, tuple[str, ...]]] = {
    "snapshot": ('Read a window as text: one line per element `eN role "name" ="value" [states]`; refs are '
                 "@<snapshot>:eN from the header. goal = words on screen: keep only related elements; root = a ref to "
                 "drill into; surface = menubar|menu|menu-bar-extras|sheet|popover|alert; diff = only changes since "
                 "your last view; interactive_only hides read-only text such as a result display. "
                 "`^(…)` = superscript.",
                 ("app", "window_id", "surface", "root", "interactive_only", "diff", "goal")),
    "find": ("Find elements by role / name / text in an app; returns refs. Menu commands (also in closed menus): "
             "surface=menubar, name=…, then click the ref.",
             ("app", "window_id", "role", "name", "text", "root", "surface")),
    "click": ("Press a ref. Returns the window's diff (`(no change)` = its tree did not change); a control whose label "
              "changes (Start → Stop) mostly keeps its ref; a dead ref fails safely.", ("ref_id", "headed")),
    "type": ("Insert text at the caret of a ref (headed: real key presses; with app instead of ref_id: into the "
             "app's focused field).", ("ref_id", "text", "headed", "app")),
    "set_value": ("Replace a field's whole value.", ("ref_id", "value")),
    "select": ("Choose an option by its label in a popup, combo box or list.", ("ref_id", "value", "headed")),
    "press": (_press_help(sys.platform), ("combo", "app", "window_id", "headed")),
    "screenshot": ("Capture one window as an image (canvases, visual questions).", ("app", "window_id")),
}  # fmt: skip
_RUN = (
    "Run known steps in ONE call, in order, stopping at the first failure: one result line per step, then one diff per "
    'window. steps=[{"command":"click","args":{"ref_id":"@s1:e14"}},…]. Takes every desktop_* tool (same args; also '
    "headed) and: double-click (headed), right-click, focus, clear, check, uncheck, toggle, expand, collapse (ref_id); "
    'scroll(ref_id, direction=up|down|left|right, amount); mouse-click(xy="X,Y", headed=true; screen point = '
    "screenshot origin + pixel / scale_factor); get(ref_id, property=value|bounds|states); "
    "wait(ms | text, app | window | element=ref | event); launch(app, activate) only if not running; "
    "focus-window(app | window_id); list-windows(app); "
    "skills(action=get, name=cuop|{details}). Less common: drag, hover, close-app, resize-window, clipboard-get…; a "
    "wrong name or field lists the valid ones."
)
RUN = _run_help(sys.platform)
RUN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"steps": {"type": "array", "items": {
        "type": "object", "properties": {"command": {"type": "string"}, "args": {"type": "object"}},
        "required": ["command"]}}},
    "required": ["steps"],
}  # fmt: skip
RUN_TIMEOUT_MS = 120_000  # 하네스의 도구 제한 시간(180초) 안쪽
# 커서 모양 인자: 받기만 한다(D10 — cuop은 커서 대신 HUD)
CURSOR_STYLE = ("accent", "bow", "dwell_ms", "fill", "hotspot", "image", "label", "max_words", "motion_seed",
                "multi_agent", "no_highlight", "no_ripple", "overshoot", "pointer_hotspot", "pointer_image", "rim",
                "size", "travel_ms", "tremor")  # fmt: skip
_LOCK = threading.Lock()


def render(env: dict[str, Any]) -> str:
    """envelope → 도구 결과 문자열. 텍스트 관찰은 JSON에서 빼서 아래 줄에 원문으로."""
    raw: object = env.get("data")
    if not isinstance(raw, dict):
        return json.dumps(env, ensure_ascii=False, separators=(",", ":"))
    data = cast(dict[str, Any], raw).copy()
    text = data.pop("text", None) if isinstance(data.get("text"), str) else None
    obs: dict[str, Any] = data.get("observation") or {}
    if text is None and isinstance(obs.get("text"), str):
        obs = obs.copy()
        text = obs.pop("text")
        data["observation"] = obs
    if text is not None and isinstance(win := data.get("window"), dict):
        from cuop.desktop.text import _clip_title  # pyright: ignore[reportPrivateUsage]

        win_d = cast(dict[str, Any], win).copy()
        if isinstance(win_d.get("title"), str):
            win_d["title"] = _clip_title(win_d["title"])
        data["window"] = win_d
    head = json.dumps({**env, "data": data}, ensure_ascii=False, separators=(",", ":"))
    return head if text is None else f"{head}\n{text}"


# 텍스트 헤더 · 표준 문구와 겹쳐 desktop_run의 한 줄에서 빼는 필드
_SNAP_HEAD = frozenset({"app", "snapshot_id", "ref_count", "complete", "window", "renderer"})
_ACT_HEAD = frozenset({"action", "ref", "disposition", "steps", "post_state", "combo", "target", "details", "surfaces",
                       "already", "observation"})  # fmt: skip


def _compact(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _step_line(r: dict[str, Any]) -> str:
    """desktop_run 단계 하나: `0 click ok unverified` · `1 click error STALE_REF: … [retry=safe]` · 읽기는 그 출력."""
    head = f"{r['index']} {r['command']}"
    if not r["ok"]:
        err: dict[str, Any] = r["error"]
        disp: dict[str, str] = err["disposition"]
        details: dict[str, Any] = err.get("details") or {}
        sent = "" if disp["delivery"] == "not_delivered" else f"{disp['delivery']}, "
        more = f" candidates={_compact(details['candidates'])}" if details.get("candidates") else ""
        hint = f" — {err['suggestion']}" if err.get("suggestion") else ""
        return f"{head} error {err['code']}: {err['message']} [{sent}retry={disp['retry']}]{more}{hint}"
    if not isinstance(r["data"], dict):
        return f"{head} ok {_compact(r['data'])}"
    data = cast(dict[str, Any], r["data"]).copy()
    if "disposition" in data:
        words, delivery = ["ok"], str(data["disposition"]["delivery"])
        if delivery != "delivered_verified":
            words.append("already" if data.get("already") else delivery.removeprefix("delivered_"))
        proof: dict[str, Any] = data.get("details") or {}
        if proof.get("verification_reason") == "value_unchanged":
            words.append("value_unchanged")
            if all(s["mechanism"] != "physical_synthetic" for s in data.get("steps") or ()):
                words.append("(the app ignored it; use headed=true)")
        if data.get("surfaces"):
            words.append("open=" + ",".join(s["type"] for s in data["surfaces"]))
        obs: dict[str, Any] = data.get("observation") or {}
        if "error" in obs:
            words.append(f"observation_failed={obs['error']}")
        rest = {k: v for k, v in data.items() if k not in _ACT_HEAD}
        return " ".join([head, *words, *([_compact(rest)] if rest else [])])
    body = next((data.pop(k) for k in ("text", "content") if isinstance(data.get(k), str)), None)
    rest = {k: v for k, v in data.items() if r["command"] != "snapshot" or k not in _SNAP_HEAD}
    return f"{head} ok" + (f" {_compact(rest)}" if rest else "") + ("" if body is None else f"\n{body}")


def render_run(env: dict[str, Any]) -> str:
    """desktop_run 결과 → 단계마다 짧은 한 줄 + 창마다 관찰 하나."""
    if "data" not in env:  # 실행 전 검사에서 거부
        return f"error {env['error']['code']}: {env['error']['message']} (nothing was run)"
    data: dict[str, Any] = env["data"]
    done = [r for r in data["results"] if r.get("not_started_reason") not in ("stop_on_error", "deadline")]
    lines = [_step_line(r) for r in done]
    if len(done) < len(data["results"]):
        lines.append(f"{len(done)}-{len(data['results']) - 1} not started ({data['stopped']['reason']})")
    for o in data["observations"]:
        if "error" in o:
            lines.append(f"observation failed ({o['target']}): {o['error']}")
        else:
            tags: list[str] = []
            raw_win: Any = o.get("window")
            hint = str(o.get("hint") or "")
            if isinstance(raw_win, dict) and raw_win.get("visible") is False and "off-screen" not in hint:  # pyright: ignore[reportUnknownMemberType]
                tags.append("[off-screen]")
            if hint:
                tags.append(f"[hint: {hint}]")
            prefix = f"{'\n'.join(tags)}\n" if tags else ""
            body = o["text"] if o["complete"] else f"(incomplete read)\n{o['text']}"
            lines.append(f"{prefix}{body}")
    return "\n".join(lines)


def _image_tokens(env: dict[str, Any]) -> int:
    """인라인 스크린샷의 토큰 추정(긴 변 1568 · 1.15MP로 줄인 뒤 w·h/750, D4) — 하네스 Step 로그용."""
    import math

    data: Any = env.get("data")
    if not isinstance(data, dict):
        return 0
    d: dict[str, Any] = dict(data)  # pyright: ignore[reportUnknownArgumentType]
    w, h = float(d.get("width") or 0), float(d.get("height") or 0)
    if not isinstance(d.get("data"), str) or w <= 0 or h <= 0:
        return 0
    s = min(1.0, 1568 / max(w, h), math.sqrt(1_150_000 / (w * h)))
    return round(w * s * h * s / 750)


def _step_log(
    name: str,
    env: dict[str, Any],
    out: str,
    t0: float,
    image_tokens: int = 0,
    client: str | None = None,
    guide: bool = False,
    extra: dict[str, Any] | None = None,
) -> None:
    """하네스용(`CUOP_STEP_LOG` · `CUOP_RUN_ID`): 도구 호출마다 결과 토큰 수만 한 줄 — 내용은 남기지 않는다."""
    path = os.environ.get("CUOP_STEP_LOG")
    if not path:
        return
    from cuop.desktop.text import tokens

    err: dict[str, Any] = env.get("error") or {}
    row = {"run_id": os.environ.get("CUOP_RUN_ID", ""), "tool": name, "ok": env.get("ok"), "error": err.get("code")}
    row |= {"out_tokens": tokens(out), "image_tokens": image_tokens,
            "latency_ms": round((time.monotonic() - t0) * 1000), "client": client, "guide": guide}  # fmt: skip
    row |= extra or {}  # Jev 계측(호출 · 토큰 · 지연 · 경로 판단) — 내용 · 키는 없다
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def _image(env: dict[str, Any]) -> ImageContent | None:
    """인라인 스크린샷 바이트는 이미지 블록으로 옮긴다(agent-desktop call.rs)."""
    raw: object = env.get("data")
    if not isinstance(raw, dict):
        return None
    data = cast(dict[str, Any], raw)
    fmt = data.get("format")
    if not isinstance(fmt, str):
        return None
    mime = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}.get(fmt)
    if mime is None or not isinstance(encoded := data.get("data"), str):
        return None
    env["data"] = {k: v for k, v in data.items() if k != "data"}
    return ImageContent(type="image", data=encoded, mime_type=mime)


def _params(name: str, fixed: dict[str, Any]) -> tuple[list[inspect.Parameter], dict[str, str]]:
    """도구 인자 목록과 공개 이름 → 함수 인자 이름 표. 파이썬 예약어(from)는 별칭으로."""
    from cuop.desktop.cli import REGISTRY

    if name in HELD:
        params = [
            inspect.Parameter(n, inspect.Parameter.KEYWORD_ONLY, default=d, annotation=t) for n, t, d in HELD[name]
        ]
    else:
        sig = inspect.signature(REGISTRY[name][0])
        skip = {"ctx", "stdin", *fixed}
        params = [p for n, p in sig.parameters.items() if n not in skip and p.kind is not p.VAR_KEYWORD]
    names: dict[str, str] = {}
    out: list[inspect.Parameter] = []
    for p in params:
        public = RENAME_BY.get(name, {}).get(p.name) or RENAME.get(p.name, p.name)
        names[public] = p.name
        ann = p.annotation
        if public != p.name:
            ann = Annotated[ann, Field(alias=public)]  # 스키마 · 입력 키 = 공개 이름
        out.append(p.replace(kind=inspect.Parameter.KEYWORD_ONLY, annotation=ann))
    return out, names


def _slim(schema: Any) -> Any:
    """JSON 스키마에서 토큰만 먹는 부분을 뺀다: title, 선택 인자의 null 분기(anyOf [X, null] → X). 검증은 pydantic."""
    if isinstance(schema, list):
        return [_slim(x) for x in schema]  # pyright: ignore[reportUnknownVariableType]
    if not isinstance(schema, dict):
        return schema
    src: dict[str, Any] = dict(schema)  # pyright: ignore[reportUnknownArgumentType]
    d: dict[str, Any] = {k: _slim_props(v) if k == "properties" else _slim(v) for k, v in src.items() if k != "title"}
    alts: list[Any] = list(d.get("anyOf") or [])
    rest = [a for a in alts if a != {"type": "null"}]
    one: dict[str, Any] = dict(rest[0]) if len(rest) == 1 and isinstance(rest[0], dict) else {}  # pyright: ignore[reportUnknownArgumentType]
    if len(rest) < len(alts) and set(one) == {"type"} and isinstance(one["type"], str):
        d.pop("anyOf")  # {"anyOf":[{"type":X},{"type":"null"}]} → {"type":[X,"null"]} — null도 그대로 받는다
        d["type"] = [one["type"], "null"]
    if d.get("default", 0) is None:
        d.pop("default")
    return d


def _slim_props(props: Any) -> Any:
    """properties의 키는 인자 이름이다(focus-window의 `title` 등) — 지우지 않고 값만 줄인다."""
    if not isinstance(props, dict):
        return props
    p: dict[str, Any] = dict(props)  # pyright: ignore[reportUnknownArgumentType]
    return {k: _slim(v) for k, v in p.items()}


# 서버 지시문 = 호출 수를 줄이는 안내(INSTRUCTIONS_BRIEF, ≤ 400토큰). 누적 입력 ≈ 모델 호출 수 × 대화 길이라
# 호출 하나를 덜 부르는 것이 관찰 하나를 줄이는 것보다 크다(CODEX_CU_COMPARE: cuop 모델 호출 52–76 · CU 25–32).
# SKILL.md 'Fewest calls'와 같은 내용.
_GUIDE = (
    "Desktop computer use through the {os} accessibility tree. Every model turn re-reads the whole conversation, "
    "so make as few calls as you can.\n"
    "- Start with one desktop_snapshot{first}; pass goal = words shown on screen for what you need. Refs are "
    "@<snapshot>:eN from the header.\n"
    "{run}"
    "- Most actions return the window's diff. Trust it: do not snapshot, find or get the same screen again to "
    "confirm. If it is missing, snapshot with diff=true (changes only).\n"
    "- Use find only for a ref you have not seen (a menu command: find surface=menubar name=…). Do not get a "
    "property that the tree already shows.\n"
    "- Retry only when error.disposition.retry is safe.\n"
    "- Actions are headless; pass headed=true when a background app ignores semantic input (a search field, a list "
    "that will not open, typing into Office): type and press then send real keys and bring that window forward. "
    "Words go in with type or set_value; "
    "press is for single keys and shortcuts.\n"
    "{opaque}"
    "{panel}"
    "Full guide: {skills} ({os} details: {details})."
)
_OPAQUE_PROFILED = (
    "- Follow any [profile: …] block shown on a snapshot (its procedure and landmarks). For other opaque content "
    "(canvases, images), go straight to keys or at most one screenshot. Other apps: use the tree.\n"
)
_OPAQUE_STATIC = (
    "- Some apps keep their content out of the tree: Excel's cell grid, PowerPoint's slide canvas, canvases and "
    "images. Do not search the tree for it; go straight to keys and at most one screenshot (Excel: headed type a "
    "cell address into the Name Box + return, then headed type the value). Other apps: use the tree.\n"
    "- Word builds its body text only after it has been frontmost once: {front}.\n"
)
_OPAQUE_WINDOWS = (  # Office 안내는 macOS 실측이라 Windows에는 싣지 않는다
    "- Some content is not in the tree (canvases, images). Do not search the tree for it; go straight to keys and at "
    "most one screenshot. Other apps: use the tree.\n"
)
_PANEL_FULL = (
    "- Open/Save panels: press cmd+shift+g, type the full path, press return — once, instead of browsing folders.\n"
)
_PANEL_RUN = (
    "- Open/Save panels, in one desktop_run, all headed: press cmd+shift+g, type app=… text=<full path> "
    "(no ref), press return, press return (the second one confirms the panel). Never browse folders. If the "
    "panel already shows the right folder, just press return.\n"
)
_PANEL_FULL_WINDOWS = (
    "- Open/Save dialogs: press alt+n (File name box), type the full path, press return — once, instead of browsing "
    "folders.\n"
)
_PANEL_RUN_WINDOWS = (
    "- Open/Save dialogs, in one desktop_run, all headed: press alt+n (File name box), type app=… text=<full path> "
    "(no ref), press return. Never browse folders.\n"
)


def _instructions(platform: str) -> tuple[str, str, str]:
    """(full, core + text, core + json) 지시문. macOS 문구는 벤치마크 기준이라 그대로 둔다."""
    win = platform == "win32"
    names = {"os": "Windows" if win else "macOS", "details": "cuop-windows" if win else "cuop-macos"}
    core = {
        **names,
        "first": " of the app (assume it runs; launch only if that fails)",
        "panel": _PANEL_RUN_WINDOWS if win else _PANEL_RUN,
        "run": "- Put every sequence you already know in ONE desktop_run, not one call per step: all the buttons of "
        "2 + 5 =, type + press return, focus-window + wait + snapshot. Refs you have stay valid between its steps.\n",
        "skills": "desktop_run skills action=get name=cuop",
    }

    def static(front: str) -> str:
        return _OPAQUE_WINDOWS if win else _OPAQUE_STATIC.format(front=front)

    return (
        _GUIDE.format(
            **names,
            run="",
            first="",
            opaque=static("focus_window, then snapshot (allow a few seconds)"),
            panel=_PANEL_FULL_WINDOWS if win else _PANEL_FULL,
            skills="desktop_skills_get name=cuop",
        ),
        # 프로필이 스냅샷에 온디맨드로 붙는다
        _GUIDE.format(**core, opaque=_OPAQUE_PROFILED),
        # 프로필이 JSON 봉투에 붙지 않으므로 전역 안내 유지
        _GUIDE.format(**core, opaque=static("one desktop_run of focus-window, wait ms=3000, snapshot")),
    )


INSTRUCTIONS_FULL, INSTRUCTIONS, INSTRUCTIONS_CORE_JSON = _instructions(sys.platform)
# MCP 지시문을 모델에 넣지 않는 클라이언트(실측, INSTRUCTIONS_EXP 1단계) — 첫 snapshot 응답 머리에 한 번 붙인다
NO_INSTRUCTIONS = frozenset({"codex-mcp-client"})


ROUTE_MIN = 0.7  # Jev 경로 판단 확신도 임계값 — 낮으면 힌트 없이 규칙(지시문) 그대로(D18)
ROUTE_LABEL = {"keys": "keys+screenshot", "screenshot": "screenshot"}


def _route(name: str, env: dict[str, Any], args: dict[str, Any], call: C.Ctx, out: str, routed: set[str]) -> str:
    """Jev 플러그인: 창마다 첫 snapshot에서 '작업 내용이 트리에 있는가'를 묻고, tree가 아니면 한 줄 힌트를 붙인다."""
    if name != "snapshot" or env.get("ok") is not True or call.fmt != "text" or not jev.enabled():
        return out
    if args.get("surface", "window") != "window" or args.get("root") or args.get("diff"):
        return out
    data = cast(dict[str, Any], env.get("data") or {})
    win = cast(dict[str, Any], data.get("window") or {})
    wid = str(win.get("id") or "")
    head = next((line for line in out.split("\n") if line.startswith("[@")), "")  # 첫 줄은 JSON 봉투일 수 있다
    if not wid or not head or wid in routed or "(partial" in head:  # 창 id가 있는 완전한 첫 뷰만(부분 뷰로 쓰지 않게)
        return out
    routed.add(wid)
    r = jev.route(head, out[:6000], call.goal)
    shown = r is not None and r[0] != "tree" and r[1] >= ROUTE_MIN
    jev.STATS.events.append({"route": r[0] if r else None, "conf": round(r[1], 3) if r else None, "shown": shown})
    if r is not None and shown:
        return f"[route: {ROUTE_LABEL[r[0]]}, jev {r[1]:.2f}]\n{out}"
    return out


def _profile_for_sids(
    ns: Namespace, sids: list[str], profiled: set[str], has_run: bool = True
) -> tuple[list[str], list[str]]:
    """완전한 일반 창 스냅샷에 해당하는 미전달 앱 프로필 안내를 수집한다(MCP 클라이언트 세션마다 앱당 한 번)."""
    from cuop.desktop.profiles import for_bundle, format_profile

    blocks: list[str] = []
    added: list[str] = []
    seen = set(profiled)
    for sid in sids:
        try:
            snap = ns.load(sid)
        except CuopError:
            continue
        if not snap.complete or snap.surface != "window" or snap.is_dialog or snap.window_id is None:
            continue
        prof = for_bundle(snap.bundle_id)
        if prof is None or prof.bundle_id in seen:
            continue
        block = format_profile(prof, has_run=has_run)
        if not block:
            continue
        seen.add(prof.bundle_id)
        added.append(prof.bundle_id)
        blocks.append(block)
    return blocks, added


def _run_sids(steps: list[dict[str, Any]], env: dict[str, Any]) -> list[str]:
    """desktop_run 응답에서 일반 창 스냅샷(root drill 제외) 및 끝 관찰의 snapshot_id를 순서대로 모은다."""
    if "data" not in env:
        return []
    data: dict[str, Any] = env["data"]
    sids: list[str] = []
    for r in data.get("results") or ():
        if not r.get("ok") or r.get("command") != "snapshot":
            continue
        idx = int(r["index"])
        raw_step: dict[str, Any] = steps[idx] if 0 <= idx < len(steps) else {}
        raw_args: object = raw_step.get("args")
        step_args: dict[str, Any] = cast(dict[str, Any], raw_args) if isinstance(raw_args, dict) else {}
        if raw_step.get("root") or step_args.get("root"):
            continue
        raw_rdata: object = r.get("data")
        rdata: dict[str, Any] = cast(dict[str, Any], raw_rdata) if isinstance(raw_rdata, dict) else {}
        sid: object = rdata.get("snapshot_id")
        if isinstance(sid, str):
            sids.append(sid)
    for o in data.get("observations") or ():
        osid: object = o.get("snapshot_id")
        if o.get("complete") is True and isinstance(osid, str):
            sids.append(osid)
    return sids


def _client(mctx: Any) -> str | None:
    try:
        return str(mctx.session.client_params.client_info.name)
    except Exception:  # noqa: BLE001 — 요청 컨텍스트 없이 직접 부른 경우(SDK는 ValueError) · clientInfo 없음
        return None


def _run_env(ctx: C.Ctx, steps: list[dict[str, Any]], globals_: dict[str, Any]) -> dict[str, Any]:
    """desktop_run → envelope. 단계 하나라도 실패하면 ok: false(error = 그 단계의 에러), 앞 단계 결과는 data에."""
    try:
        data = run_steps(ctx, steps, stop_on_error=True, timeout_ms=RUN_TIMEOUT_MS, gateway=True, g=globals_)
    except CuopError as e:
        return fail("run", e)
    env: dict[str, Any] = {"version": VERSION, "ok": True, "command": "run", "data": data}
    if bad := next((r for r in data["results"] if not r["ok"]), None):
        env |= {"ok": False, "error": bad["error"]}
    return env


@asynccontextmanager
async def _session_lifespan(_server: MCPServer[Any]) -> AsyncGenerator[dict[str, set[str]]]:
    """MCP 연결(클라이언트 세션)마다 독립적인 프로필 전달 상태 — mcp v2의 ServerSession은 요청마다 새로 만들어진다."""
    yield {"profiled": set()}


def _session_profiled(mctx: Any, fallback: set[str]) -> set[str]:
    try:
        lc = mctx.request_context.lifespan_context
    except Exception:  # noqa: BLE001 — 요청 컨텍스트 없는 직접 호출
        return fallback
    if isinstance(lc, dict):
        got: object = lc.setdefault("profiled", set())  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
        if isinstance(got, set):
            return cast(set[str], got)
    return fallback


def build(ctx: C.Ctx, globals_: dict[str, Any], toolset: str = "full") -> MCPServer[Any]:
    from cuop.desktop.cli import REGISTRY, observed

    has_run = toolset == "core"
    guide_text = (
        INSTRUCTIONS if (has_run and ctx.fmt == "text") else INSTRUCTIONS_CORE_JSON if has_run else INSTRUCTIONS_FULL
    )
    server = MCPServer(
        "cuop",
        instructions=guide_text,
        lifespan=_session_lifespan,
    )

    guide = [True]  # 지시문을 못 받는 클라이언트에게 첫 snapshot으로 한 번
    routed: set[str] = set()  # Jev 경로 판단을 한 창(서버마다 창 하나에 한 번)
    # 앱 프로필 전달 기록: MCP 연결 lifespan마다 따로 — 같은 서버 인스턴스를 재연결해도 누락되지 않는다
    profiled_fallback: set[str] = set()

    def profiled_for(mctx: Any) -> set[str]:
        return _session_profiled(mctx, profiled_fallback)

    def add(
        name: str, tool_name: str, fixed: dict[str, Any], keep: tuple[str, ...] | None, extra: tuple[str, ...]
    ) -> None:
        params, names = _params(name, fixed)
        if keep is not None:
            params = [p for p in params if p.name in keep]
            names = {k: v for k, v in names.items() if v in keep}
        params += [inspect.Parameter(n, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=_OPT)
                   for n in extra if n not in names]  # fmt: skip
        if name in HEADED:  # 호출마다 물리 입력 허용(전역 --headed와 같은 뜻) — agent-desktop 스키마의 상위 집합
            params.append(inspect.Parameter("headed", inspect.Parameter.KEYWORD_ONLY, default=False, annotation=bool))
        if name == "snapshot":  # 호출마다 goal(전역 --goal과 같은 뜻) — 텍스트 형식의 Task-aware Filter
            params.append(
                inspect.Parameter("goal", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str | None)
            )

        params.append(inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Context))

        def tool(**kw: Any) -> CallToolResult:
            mctx = kw.pop("ctx", None)
            headed = bool(kw.pop("headed", False))
            raw_goal = kw.pop("goal", None)
            goal = ctx.goal if raw_goal is None else raw_goal
            args = {names[k]: v for k, v in kw.items() if k in names} | fixed  # extra(받기만 하는 인자)는 버린다
            call = C.Ctx(session=ctx.session, headed=headed or ctx.headed, fmt=ctx.fmt, goal=goal)
            with _LOCK:
                t0 = time.monotonic()
                env, _ = observed(name, call, args, dict(globals_))
                shot = _image_tokens(env)  # _image가 바이트를 옮기기 전에
                image = _image(env)
                out = render(env)
                who = _client(mctx)
                once = (name == "snapshot" and env.get("ok") is True and guide[0] and who in NO_INSTRUCTIONS
                        and call.fmt == "text")  # fmt: skip  # JSON 형식은 첫 줄이 봉투 — 머리말을 붙이지 않는다
                out = _route(name, env, args, call, out, routed)
                prof_added: list[str] = []
                prof_set = profiled_for(mctx)
                if call.fmt == "text":
                    sids: list[str] = []
                    raw_data = env.get("data")
                    data_d: dict[str, Any] = cast(dict[str, Any], raw_data) if isinstance(raw_data, dict) else {}
                    if name == "snapshot":
                        if (
                            env.get("ok") is True
                            and not args.get("root")
                            and isinstance(data_d.get("snapshot_id"), str)
                        ):
                            sids.append(data_d["snapshot_id"])
                    else:
                        raw_obs: object = data_d.get("observation")
                        obs_d: dict[str, Any] = cast(dict[str, Any], raw_obs) if isinstance(raw_obs, dict) else {}
                        obs_sid: object = obs_d.get("snapshot_id")
                        if obs_d.get("complete") is True and isinstance(obs_sid, str):
                            sids.append(obs_sid)
                    if sids:
                        blocks, prof_added = _profile_for_sids(call.ns, sids, prof_set, has_run=has_run)
                        if blocks:
                            out = f"{'\n\n'.join(blocks)}\n\n{out}"
                if once:
                    out = f"[cuop guide — read once]\n{guide_text}\n\n{out}"
                _step_log(tool_name, env, out, t0, shot, who, once, jev.STATS.take() if jev.enabled() else None)
                if prof_added:
                    prof_set.update(prof_added)
                if once:
                    guide[0] = False  # 서버(= 에이전트 세션)마다 한 번 — 응답을 만든 뒤에 내린다
            content: list[ContentBlock] = [TextContent(type="text", text=out)]
            if image is not None:
                content.append(image)
            # structuredContent는 JSON 모드에서만(agent-desktop 호환) — 텍스트 모드는 같은 내용을 두 번 안 보낸다
            structured = env if ctx.fmt != "text" else None
            return CallToolResult(content=content, structured_content=structured, is_error=env.get("ok") is not True)

        tool.__signature__ = inspect.Signature(params, return_annotation=CallToolResult)  # type: ignore[attr-defined]
        tool.__annotations__ = {p.name: p.annotation for p in params} | {"return": CallToolResult}
        tool.__name__ = tool_name
        fn = REGISTRY[name][0]
        short = tool_name.removeprefix("desktop_")
        if toolset == "core":
            desc = CORE[short][0]
        else:
            doc = (inspect.getdoc(fn) or f"agent-desktop `{name}` command").split("\n\n", 1)[0]
            desc = f"agent-desktop {' '.join(filter(None, [name, *fixed.values()]))}: {doc}"
        server.add_tool(tool, name=tool_name, description=desc, structured_output=False)
        registered = server._tool_manager.get_tool(tool_name)  # pyright: ignore[reportPrivateUsage]
        if registered is not None:
            registered.parameters = _slim(registered.parameters)
            if toolset == "core":
                props: dict[str, Any] = registered.parameters["properties"]  # 보이는 인자만, 형식만(기본값 · null 없이)
                kinds = {k: props[k]["type"] for k in CORE[short][1]}
                registered.parameters["properties"] = {
                    k: {"type": t if isinstance(t, str) else t[0]} for k, t in kinds.items()
                }

    for name in REGISTRY:
        if name in SKIP:
            continue
        base = "desktop_" + name.replace("-", "_")
        leaves = [(f"{base}_{a}", {"action": a}, keep) for a, keep in LEAVES[name].items()] if name in LEAVES else []
        for tool_name, fixed, keep in leaves or [(base, {}, None)]:
            if toolset == "core" and tool_name.removeprefix("desktop_") not in CORE:
                continue
            extra = CURSOR_STYLE if tool_name == "desktop_cursor_overlay_enable" else ()
            add(name, tool_name, fixed, keep, extra)
    if toolset == "core":

        def desktop_run(steps: list[dict[str, Any]], ctx_: Context | None = None) -> CallToolResult:
            with _LOCK:
                t0 = time.monotonic()
                env = _run_env(ctx, steps, globals_)
                rows: list[dict[str, Any]] = env["data"]["results"] if "data" in env else []
                shots = sum(_image_tokens(r) for r in rows)
                images = [x for r in rows if (x := _image(r)) is not None]
                out = render_run(env) if ctx.fmt == "text" else render(env)
                who = _client(ctx_)
                prof_added: list[str] = []
                prof_set = profiled_for(ctx_)
                if ctx.fmt == "text":
                    run_sids = _run_sids(steps, env)
                    if run_sids:
                        blocks, prof_added = _profile_for_sids(ctx.ns, run_sids, prof_set, has_run=True)
                        if blocks:
                            out = f"{'\n\n'.join(blocks)}\n\n{out}"
                once = env["ok"] and guide[0] and who in NO_INSTRUCTIONS and ctx.fmt == "text"
                if once:
                    out = f"[cuop guide — read once]\n{guide_text}\n\n{out}"
                names = [step_name(s.get("command")) for s in steps]
                log = {"steps": len(steps), "commands": [n if n in REGISTRY else "?" for n in names]}  # 내용은 없다
                _step_log("desktop_run", env, out, t0, shots, who, once,
                          log | (jev.STATS.take() if jev.enabled() else {}))  # fmt: skip
                if prof_added:
                    prof_set.update(prof_added)
                if once:
                    guide[0] = False
            content: list[ContentBlock] = [TextContent(type="text", text=out), *images]
            structured = env if ctx.fmt != "text" else None
            return CallToolResult(content=content, structured_content=structured, is_error=not env["ok"])

        server.add_tool(desktop_run, description=RUN, structured_output=False)
        registered = server._tool_manager.get_tool("desktop_run")  # pyright: ignore[reportPrivateUsage]
        assert registered is not None
        registered.parameters = RUN_SCHEMA
    return server


def serve(ctx: C.Ctx, globals_: dict[str, Any], toolset: str = "full") -> None:
    build(ctx, globals_, toolset).run()  # stdio
