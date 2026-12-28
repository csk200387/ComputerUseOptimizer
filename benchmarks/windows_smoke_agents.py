"""End-to-end Windows agent smoke & benchmark harness for CUOP MCP.

Runs real AI agents — Claude Code CLI (`claude -p --output-format stream-json`) and
Codex CLI (`codex exec --json`) — against CUOP's Windows MCP server
(`uv run cuop mcp --format text --toolset core`) on deterministic, auto-graded
Windows desktop tasks:
  - `calc`: Compute `125 * 8 + 47 = 1047` in Windows Calculator and verify via UIA.
  - `notepad`: Enter structured Korean+English text in Windows Notepad, save to an
    isolated temp `.txt` file, and auto-grade both saved file and live editor content.

Safety invariants:
- Isolates CUOP_HOME to a fresh temporary directory per run.
- Disables overlay by default (`CUOP_OVERLAY=0`, opt-in via `--overlay`).
- Restricts `CUOP_ALLOW_APPS` strictly to the task's target executable(s).
- Disables shell / file / web tools in both CLIs so agents act solely via CUOP MCP.
- Tracks pre-existing PIDs and terminates ONLY processes launched by this harness.

Usage:
    uv run python benchmarks/windows_smoke_agents.py --agent claude --tasks calc
    uv run python benchmarks/windows_smoke_agents.py --agent codex --tasks calc notepad
    uv run python benchmarks/windows_smoke_agents.py --agent both --tasks calc notepad
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "logs" / "windows-smoke"
RUNS_LOG = OUT_DIR / "runs.jsonl"

DEFAULT_CLAUDE_MODEL = "sonnet"
DEFAULT_CODEX_MODEL = "gpt-6.2-sol"
DEFAULT_EFFORT = "medium"
DEFAULT_TIMEOUT_S = 240
DEFAULT_BUDGET_USD = 2.0

# Token pricing ($ per 1M tokens) for cost estimation when CLI does not report exact USD.
# Claude Sonnet: (fresh_input, cache_write, cache_read, output)
CLAUDE_PRICE_PER_1M = (3.0, 3.75, 0.30, 15.0)
# Codex / gpt-6.2-sol: (uncached_input, cached_input, output)
CODEX_PRICE_PER_1M = (2.0, 0.10, 10.0)

# Built-in Codex features disabled so the agent uses ONLY CUOP MCP.
CODEX_DISABLE_FEATURES: tuple[str, ...] = (
    "shell_tool",
    "browser_use",
    "browser_use_external",
    "in_app_browser",
    "image_generation",
    "apps",
    "plugins",
    "hooks",
    "multi_agent",
    "tool_suggest",
    "goals",
    "computer_use",
)

CALC_EXPECTED = 1047
NOTEPAD_TITLE = "CUOP Windows Smoke Test"
NOTEPAD_KO_FACT = "한국어 입력 확인: 윈도우 UIA 자동화"
NOTEPAD_EN_FACT = "Status: PASS (1047)"

_BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_CALC_DISPLAY_RE = re.compile(r'"(?:표시는|Display is)\s*([^"]+)"', re.I)
_CALC_EXPR_RE = re.compile(r'"(?:식은|Expression is)\s*([^"]+)"', re.I)
_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*•])\s+\S", re.M)


@dataclass(frozen=True)
class TaskSpec:
    """Definition of a deterministic Windows desktop smoke task."""

    key: str
    label: str
    launch_query: str
    target_bundle: str
    allow_apps: tuple[str, ...]
    settle_s: float = 1.5


TASKS: dict[str, TaskSpec] = {
    "calc": TaskSpec(
        key="calc",
        label="Windows Calculator (125 * 8 + 47 = 1047)",
        launch_query="calc.exe",
        target_bundle="calculatorapp.exe",
        allow_apps=("calculatorapp.exe", "calc.exe"),
        settle_s=1.5,
    ),
    "notepad": TaskSpec(
        key="notepad",
        label="Windows Notepad (Korean+English Note + Save)",
        launch_query="notepad.exe",
        target_bundle="notepad.exe",
        allow_apps=("notepad.exe",),
        settle_s=1.5,
    ),
}


def resolve_uv_bin() -> str:
    """Resolve an executable path for `uv` so child MCP servers work regardless of PATH."""
    found = shutil.which("uv")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv")
    if candidate.is_file():
        return str(candidate)
    return "uv"


def resolve_cli_bin(name: str) -> str:
    """Resolve `claude` or `codex` executable path."""
    found = shutil.which(name)
    if found:
        return found
    if sys.platform == "win32":
        candidates = (
            Path.home() / ".local" / "bin" / f"{name}.exe",
            Path.home() / "AppData" / "Local" / "Programs" / "OpenAI" / "Codex" / f"{name}.exe",
        )
        for cand in candidates:
            if cand.is_file():
                return str(cand)
    return name


def normalize_allow_apps(allow_apps: Sequence[str]) -> list[str]:
    """Normalize and validate CUOP_ALLOW_APPS entries (lowercase executable names)."""
    normalized: list[str] = []
    for raw in allow_apps:
        item = raw.strip().lower()
        if not item:
            continue
        if item not in normalized:
            normalized.append(item)
    if not normalized:
        raise ValueError("CUOP_ALLOW_APPS must contain at least one allowed executable")
    return normalized


def build_cuop_mcp_env(
    cuop_home: Path,
    allow_apps: Sequence[str],
    run_id: str,
    step_log: Path,
    *,
    overlay: bool = False,
) -> dict[str, str]:
    """Build isolated environment variables for CUOP's Windows MCP server."""
    if not cuop_home.is_absolute():
        raise ValueError(f"cuop_home must be an absolute path, got {cuop_home}")
    apps = normalize_allow_apps(allow_apps)
    return {
        "CUOP_HOME": str(cuop_home),
        "CUOP_OVERLAY": "1" if overlay else "0",
        "CUOP_RUN_ID": run_id,
        "CUOP_STEP_LOG": str(step_log),
        "CUOP_ALLOW_APPS": ",".join(apps),
    }


def build_claude_mcp_config(
    mcp_env: dict[str, str],
    *,
    project_root: Path = ROOT,
    uv_bin: str | None = None,
) -> dict[str, Any]:
    """Build the temporary `--mcp-config` JSON payload for Claude Code CLI."""
    return {
        "mcpServers": {
            "cuop": {
                "command": uv_bin or resolve_uv_bin(),
                "args": [
                    "run",
                    "--project",
                    str(project_root),
                    "cuop",
                    "mcp",
                    "--format",
                    "text",
                    "--toolset",
                    "core",
                ],
                "env": dict(mcp_env),
            }
        }
    }


def build_claude_command(
    prompt: str,
    mcp_config_path: Path,
    *,
    model: str = DEFAULT_CLAUDE_MODEL,
    effort: str = DEFAULT_EFFORT,
    budget_usd: float = DEFAULT_BUDGET_USD,
    claude_bin: str | None = None,
) -> list[str]:
    """Build the isolated `claude -p` command restricted strictly to CUOP MCP."""
    return [
        claude_bin or resolve_cli_bin("claude"),
        "-p",
        prompt,
        "--model",
        model,
        "--effort",
        effort,
        "--tools",
        "",
        "--no-chrome",
        "--disable-slash-commands",
        "--setting-sources",
        "",
        "--mcp-config",
        str(mcp_config_path),
        "--strict-mcp-config",
        "--allowedTools",
        "mcp__cuop",
        "--no-session-persistence",
        "--max-budget-usd",
        str(budget_usd),
        "--output-format",
        "stream-json",
        "--verbose",
    ]


def toml_literal(value: Any) -> str:
    """Serialize Python primitives/lists/dicts to valid inline TOML for `codex -c`."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        items = [f"{k}={toml_literal(v)}" for k, v in value.items()]
        return "{" + ",".join(items) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(toml_literal(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def build_codex_command(
    cwd: Path,
    mcp_env: dict[str, str],
    *,
    model: str = DEFAULT_CODEX_MODEL,
    effort: str = DEFAULT_EFFORT,
    project_root: Path = ROOT,
    uv_bin: str | None = None,
    codex_bin: str | None = None,
) -> list[str]:
    """Build the isolated `codex exec --json` command restricted strictly to CUOP MCP."""
    cmd = [
        codex_bin or resolve_cli_bin("codex"),
        "exec",
        "-m",
        model,
        "--effort",
        effort,
        "--sandbox",
        "read-only",
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--json",
        "-C",
        str(cwd),
        "-c",
        'web_search="disabled"',
        "-c",
        "notify=[]",
    ]
    for feat in CODEX_DISABLE_FEATURES:
        cmd.extend(["--disable", feat])

    server_cfg: dict[str, Any] = {
        "command": uv_bin or resolve_uv_bin(),
        "args": [
            "run",
            "--project",
            str(project_root),
            "cuop",
            "mcp",
            "--format",
            "text",
            "--toolset",
            "core",
        ],
        "env": dict(mcp_env),
        "default_tools_approval_mode": "approve",
        "startup_timeout_sec": 60,
        "tool_timeout_sec": 120,
    }
    for key, val in server_cfg.items():
        cmd.extend(["-c", f"mcp_servers.cuop.{key}={toml_literal(val)}"])
    cmd.append("-")  # Read prompt from stdin to avoid Windows CLI quoting/Unicode limits.
    return cmd


# =============================================================================
# Prompts & Deterministic Auto-Graders
# =============================================================================
def build_task_prompt(task_key: str, *, note_path: Path | None = None) -> str:
    """Return the deterministic agent prompt for the given Windows task."""
    if task_key == "calc":
        return (
            "Windows Calculator (CalculatorApp / calculatorapp.exe) is already open.\n"
            "Using ONLY CUOP MCP tools, compute the multi-step expression `125 * 8 + 47 =` "
            "inside Windows Calculator:\n"
            "1. Call desktop_snapshot for app='calculatorapp.exe' once to see all button refs.\n"
            "2. Click the Calculator keypad buttons in order (`1`, `2`, `5`, multiply, `8`, plus, `4`, `7`, equals) "
            "using a single `desktop_run` batch so Calculator performs the calculation and displays `1,047` (1047).\n"
            "3. Leave the final result on screen (do not clear or close Calculator).\n"
            "Do not interact with any other application."
        )
    if task_key == "notepad":
        if note_path is None:
            raise ValueError("notepad task requires note_path")
        return (
            f"Windows Notepad (notepad.exe) is already open with the empty file '{note_path.name}'.\n"
            "Using ONLY CUOP MCP tools (do not use shell or filesystem tools):\n"
            "1. Call desktop_snapshot for app='notepad.exe' to find the text editor (`textbox`) ref.\n"
            "2. Enter the following 3 lines verbatim into the Notepad editor (prefer `headed=true` with "
            "`desktop_type` and `desktop_press` `return` between lines so Korean Unicode and newlines enter cleanly):\n"
            f"{NOTEPAD_TITLE}\n"
            f"- {NOTEPAD_KO_FACT}\n"
            f"- {NOTEPAD_EN_FACT}\n"
            "3. Save the file in Notepad by pressing `ctrl+s` (`desktop_press` with combo='ctrl+s', "
            "app='notepad.exe', headed=true).\n"
            "Leave Notepad open after saving and do not interact with any other application."
        )
    raise ValueError(f"Unknown task: {task_key!r}")


def _clean_bidi(text: str) -> str:
    return _BIDI_RE.sub("", text).strip()


def _parse_display_number(raw: str) -> float | None:
    cleaned = _clean_bidi(raw).replace(",", "").replace(" ", "").replace("−", "-")
    try:
        return float(cleaned)
    except ValueError:
        return None


def grade_calc(snapshot_text: str, *, expected: int = CALC_EXPECTED) -> dict[str, Any]:
    """Grade Windows Calculator UIA snapshot text for `125 * 8 + 47 = 1047`."""
    display_raw: str | None = None
    parsed_value: float | None = None
    if m := _CALC_DISPLAY_RE.search(snapshot_text):
        display_raw = _clean_bidi(m.group(1))
        parsed_value = _parse_display_number(display_raw)

    expr_raw: str | None = None
    if m := _CALC_EXPR_RE.search(snapshot_text):
        expr_raw = _clean_bidi(m.group(1))

    has_display = display_raw is not None and parsed_value is not None
    exact_value = parsed_value is not None and abs(parsed_value - float(expected)) < 1e-6
    has_expression = bool(
        expr_raw
        and any(op in expr_raw for op in ("+", "=", "*", "×", "-", "/"))
        and any(tok in expr_raw.replace(",", "") for tok in ("47", "1000", "125", "8"))
    )
    checks = [has_display, exact_value, has_expression]
    return {
        "has_display": has_display,
        "exact_value": exact_value,
        "has_expression": has_expression,
        "display": display_raw,
        "expression": expr_raw,
        "expected": expected,
        "score": sum(checks),
        "max_score": len(checks),
        "ok": all(checks),
    }


def _read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp949"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def grade_notepad(note_path: Path, *, live_text: str = "") -> dict[str, Any]:
    """Grade Windows Notepad saved file (and optional live UIA editor content)."""
    saved_text = _read_text_file(note_path) if note_path.exists() else ""
    normalized_saved = saved_text.replace("\r\n", "\n").replace("\r", "\n")

    file_saved = note_path.exists() and bool(normalized_saved.strip())
    title_present = NOTEPAD_TITLE in normalized_saved
    korean_present = "한국어 입력 확인" in normalized_saved and "윈도우 UIA 자동화" in normalized_saved
    english_present = "Status: PASS" in normalized_saved and "1047" in normalized_saved
    bullet_count = len(_BULLET_LINE_RE.findall(normalized_saved))
    bullets_ok = bullet_count >= 2

    normalized_live = live_text.replace("\\r", "\n").replace("\\n", "\n")
    live_editor_ok = bool(live_text) and (NOTEPAD_TITLE in normalized_live or "한국어 입력 확인" in normalized_live)

    checks = [file_saved, title_present, korean_present, english_present, bullets_ok]
    return {
        "file_saved": file_saved,
        "title_present": title_present,
        "korean_present": korean_present,
        "english_present": english_present,
        "bullets_ok": bullets_ok,
        "bullet_count": bullet_count,
        "live_editor_ok": live_editor_ok,
        "saved_chars": len(normalized_saved.strip()),
        "score": sum(checks),
        "max_score": len(checks),
        "ok": all(checks),
    }


# =============================================================================
# JSONL Parsers (Claude Code stream-json & Codex CLI --json)
# =============================================================================
def parse_jsonl_lines(raw: str) -> list[dict[str, Any]]:
    """Parse newline-delimited JSON objects, ignoring non-JSON lines."""
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def strip_large_payloads(value: Any) -> Any:
    """Remove large base64 screenshot blobs before saving raw JSONL run logs."""
    if isinstance(value, dict):
        if value.get("type") == "base64" and isinstance(value.get("data"), str):
            return {**value, "data": f"<{len(value['data'])} base64 chars removed>"}
        return {
            k: (
                f"<{len(v)} chars removed>"
                if isinstance(v, str) and len(v) > 2000 and k in ("data", "image_url", "image")
                else strip_large_payloads(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [strip_large_payloads(x) for x in value]
    return value


def parse_claude_jsonl(
    events: Sequence[dict[str, Any]],
    *,
    allow_prefix: str = "mcp__cuop__",
) -> dict[str, Any]:
    """Parse Claude Code `--output-format stream-json --verbose` events."""
    msg_usage: dict[str, dict[str, Any]] = {}
    anon_usages: list[dict[str, Any]] = []
    tool_uses: list[dict[str, Any]] = []
    seen_tool_ids: set[str] = set()
    tool_errors = 0
    model_name: str | None = None
    result_event: dict[str, Any] | None = None
    final_text = ""

    for ev in events:
        etype = ev.get("type")
        if etype == "system" and ev.get("subtype") == "init":
            if isinstance(ev.get("model"), str):
                model_name = ev["model"]
        elif etype == "result":
            result_event = ev
            if isinstance(ev.get("result"), str) and ev["result"].strip():
                final_text = ev["result"].strip()
        elif etype == "assistant":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            if isinstance(msg.get("model"), str):
                model_name = msg["model"]
            usage = msg.get("usage")
            if isinstance(usage, dict) and usage:
                mid = msg.get("id")
                if mid:
                    msg_usage[str(mid)] = usage
                else:
                    anon_usages.append(usage)
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_use":
                    tid = str(block.get("id") or f"anon-{len(tool_uses)}")
                    if tid not in seen_tool_ids:
                        seen_tool_ids.add(tid)
                        tool_uses.append(block)
                elif btype == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                    final_text = block["text"].strip()
        elif etype == "user":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error") is True:
                    tool_errors += 1

    if result_event and isinstance(result_event.get("usage"), dict):
        u = result_event["usage"]
        fresh = int(u.get("input_tokens") or 0)
        cache_create = int(u.get("cache_creation_input_tokens") or 0)
        cache_read = int(u.get("cache_read_input_tokens") or 0)
        output = int(u.get("output_tokens") or 0)
        turns = int(result_event.get("num_turns") or len(msg_usage) or 0)
        raw_cost = result_event.get("total_cost_usd")
        cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) and raw_cost > 0 else 0.0
    else:
        all_u = [*msg_usage.values(), *anon_usages]
        fresh = sum(int(u.get("input_tokens") or 0) for u in all_u)
        cache_create = sum(int(u.get("cache_creation_input_tokens") or 0) for u in all_u)
        cache_read = sum(int(u.get("cache_read_input_tokens") or 0) for u in all_u)
        output = sum(int(u.get("output_tokens") or 0) for u in all_u)
        turns = len(all_u)
        cost_usd = 0.0

    if cost_usd <= 0.0 and (fresh or cache_create or cache_read or output):
        cost_usd = (
            fresh * CLAUDE_PRICE_PER_1M[0]
            + cache_create * CLAUDE_PRICE_PER_1M[1]
            + cache_read * CLAUDE_PRICE_PER_1M[2]
            + output * CLAUDE_PRICE_PER_1M[3]
        ) / 1e6

    input_total = fresh + cache_create + cache_read
    tools_counter = Counter(str(b.get("name") or "?") for b in tool_uses)
    violations: list[str] = []
    for name in sorted(tools_counter):
        if name in ("ToolSearch", "tool_search"):
            continue
        if not name.startswith(allow_prefix):
            violations.append(f"tool:{name}")

    return {
        "model": model_name,
        "turns": turns,
        "tool_calls": len(tool_uses),
        "tool_errors": tool_errors,
        "tools": dict(tools_counter),
        "input_tokens": input_total,
        "input_fresh_tokens": fresh,
        "cache_creation_tokens": cache_create,
        "cache_read_tokens": cache_read,
        "cached_tokens": cache_read,
        "output_tokens": output,
        "reasoning_tokens": 0,
        "total_tokens": input_total + output,
        "cost_usd": round(cost_usd, 4),
        "violations": violations,
        "final_text": final_text[:300],
    }


def parse_codex_jsonl(
    events: Sequence[dict[str, Any]],
    *,
    allow_server: str = "cuop",
) -> dict[str, Any]:
    """Parse Codex CLI `codex exec --json` JSONL events."""
    usage: Counter[str] = Counter()
    turn_events = 0
    model_calls = 0
    mcp_calls: list[dict[str, Any]] = []
    tools_counter: Counter[str] = Counter()
    violations: list[str] = []
    final_text = ""
    model_name: str | None = None

    for ev in events:
        etype = ev.get("type")
        if etype == "turn.completed":
            turn_events += 1
            model_calls += int(ev.get("model_calls") or 0)
            raw_usage = ev.get("usage")
            if isinstance(raw_usage, dict):
                for k, v in raw_usage.items():
                    if isinstance(v, (int, float)):
                        usage[str(k)] += int(v)
        elif etype == "thread.started":
            if isinstance(ev.get("model"), str):
                model_name = ev["model"]
        elif etype == "item.completed" and isinstance(ev.get("item"), dict):
            item = ev["item"]
            itype = str(item.get("type") or "")
            if itype == "mcp_tool_call":
                mcp_calls.append(item)
                server = str(item.get("server") or "")
                tool = str(item.get("tool") or "")
                tools_counter[f"{server}.{tool}"] += 1
                if server != allow_server:
                    violations.append(f"server:{server}")
            elif itype in ("command_execution", "file_change", "web_search"):
                violations.append(f"item:{itype}")
            elif itype == "agent_message":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    final_text = txt.strip()

    input_tokens = usage["input_tokens"]
    cached_tokens = usage["cached_input_tokens"]
    output_tokens = usage["output_tokens"]
    reasoning_tokens = usage["reasoning_output_tokens"]
    uncached_input = max(0, input_tokens - cached_tokens)
    cost_usd = (
        uncached_input * CODEX_PRICE_PER_1M[0]
        + cached_tokens * CODEX_PRICE_PER_1M[1]
        + output_tokens * CODEX_PRICE_PER_1M[2]
    ) / 1e6

    tool_errors = sum(1 for item in mcp_calls if item.get("error") or item.get("status") == "failed")
    turns = model_calls or turn_events

    return {
        "model": model_name,
        "turns": turns,
        "tool_calls": len(mcp_calls),
        "tool_errors": tool_errors,
        "tools": dict(tools_counter),
        "input_tokens": input_tokens,
        "input_fresh_tokens": uncached_input,
        "cache_creation_tokens": 0,
        "cache_read_tokens": cached_tokens,
        "cached_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": input_tokens + output_tokens,
        "cost_usd": round(cost_usd, 4),
        "violations": sorted(set(violations)),
        "final_text": final_text[:300],
    }


# =============================================================================
# Live Windows App Setup, Execution & Safe Teardown
# =============================================================================
def _instances_for_task(spec: TaskSpec) -> list[Any]:
    from cuop.collectors import win_system

    exe_path = win_system.app_path(spec.launch_query)
    bid = win_system.bundle_id(exe_path) or spec.target_bundle
    found = win_system.instances(bid, exe_path)
    if not found and spec.target_bundle != bid:
        found = win_system.instances(spec.target_bundle, "")
    return found


def _close_notepad_tab_safely(cuop_home: Path, allow_apps: Sequence[str]) -> None:
    from cuop.desktop import actions as A
    from cuop.desktop import commands as C

    old_home = os.environ.get("CUOP_HOME")
    old_allow = os.environ.get("CUOP_ALLOW_APPS")
    old_overlay = os.environ.get("CUOP_OVERLAY")
    try:
        os.environ["CUOP_HOME"] = str(cuop_home)
        os.environ["CUOP_ALLOW_APPS"] = ",".join(normalize_allow_apps(allow_apps))
        os.environ["CUOP_OVERLAY"] = "0"
        ctx = C.Ctx(fmt="text")
        data = C.snapshot(ctx, app="notepad.exe", timeout_ms=4000)
        sid = str(data["snapshot_id"])
        snap = ctx.ns.load(sid)
        close_eid = next(
            (
                eid
                for eid, ref in snap.refs.items()
                if ref.role == "button" and (ref.name or "").strip().lower() in ("close tab", "탭 닫기")
            ),
            None,
        )
        if close_eid is not None:
            A.click(ctx, f"@{sid}:{close_eid}")
            time.sleep(0.25)
    except Exception:  # noqa: BLE001
        pass
    finally:
        for k, v in (("CUOP_HOME", old_home), ("CUOP_ALLOW_APPS", old_allow), ("CUOP_OVERLAY", old_overlay)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _snapshot_app_text(app_bundle: str, cuop_home: Path, allow_apps: Sequence[str]) -> str:
    from cuop.desktop import commands as C

    old_home = os.environ.get("CUOP_HOME")
    old_allow = os.environ.get("CUOP_ALLOW_APPS")
    old_overlay = os.environ.get("CUOP_OVERLAY")
    try:
        os.environ["CUOP_HOME"] = str(cuop_home)
        os.environ["CUOP_ALLOW_APPS"] = ",".join(normalize_allow_apps(allow_apps))
        os.environ["CUOP_OVERLAY"] = "0"
        ctx = C.Ctx(fmt="text")
        data = C.snapshot(ctx, app=app_bundle, timeout_ms=5000)
        return str(data.get("text") or "")
    finally:
        for k, v in (("CUOP_HOME", old_home), ("CUOP_ALLOW_APPS", old_allow), ("CUOP_OVERLAY", old_overlay)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _terminate_owned_pids(owned_pids: Sequence[int]) -> None:
    from cuop.collectors import win_system

    for pid in owned_pids:
        if not win_system.alive(pid):
            continue
        win_system.terminate(pid, force=False)
        if not win_system.wait_until(lambda p=pid: not win_system.alive(p), 3.0):
            win_system.terminate(pid, force=True)
            win_system.wait_until(lambda p=pid: not win_system.alive(p), 2.0)


def _run_claude_agent(
    prompt: str,
    mcp_env: dict[str, str],
    *,
    model: str,
    effort: str,
    budget_usd: float,
    timeout_s: int,
) -> tuple[list[dict[str, Any]], str | None, str]:
    with tempfile.TemporaryDirectory(prefix="cuop-claude-cwd-") as cwd_str:
        cwd = Path(cwd_str)
        cfg_path = cwd / "cuop-mcp.json"
        cfg_path.write_text(json.dumps(build_claude_mcp_config(mcp_env), ensure_ascii=False), encoding="utf-8")
        cmd = build_claude_command(
            prompt,
            cfg_path,
            model=model,
            effort=effort,
            budget_usd=budget_usd,
        )
        error: str | None = None
        stdout = ""
        stderr = ""
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
            )
            stdout, stderr = proc.stdout or "", proc.stderr or ""
            if proc.returncode != 0 and not stdout.strip():
                error = f"exit {proc.returncode}: {stderr.strip()[-240:]}"
        except subprocess.TimeoutExpired as exc:
            error = f"timeout {timeout_s}s"
            stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return parse_jsonl_lines(stdout), error, stderr


def _run_codex_agent(
    prompt: str,
    mcp_env: dict[str, str],
    *,
    model: str,
    effort: str,
    timeout_s: int,
) -> tuple[list[dict[str, Any]], str | None, str]:
    with tempfile.TemporaryDirectory(prefix="cuop-codex-cwd-") as cwd_str:
        cwd = Path(cwd_str)
        cmd = build_codex_command(cwd, mcp_env, model=model, effort=effort)
        error: str | None = None
        stdout = ""
        stderr = ""
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
            )
            stdout, stderr = proc.stdout or "", proc.stderr or ""
            if proc.returncode != 0 and not stdout.strip():
                error = f"exit {proc.returncode}: {stderr.strip()[-240:]}"
        except subprocess.TimeoutExpired as exc:
            error = f"timeout {timeout_s}s"
            stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return parse_jsonl_lines(stdout), error, stderr


def run_single(
    agent: str,
    task_key: str,
    *,
    claude_model: str = DEFAULT_CLAUDE_MODEL,
    codex_model: str = DEFAULT_CODEX_MODEL,
    effort: str = DEFAULT_EFFORT,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    budget_usd: float = DEFAULT_BUDGET_USD,
    overlay: bool = False,
) -> dict[str, Any]:
    """Execute one isolated live agent run on a Windows task and auto-grade it."""
    if sys.platform != "win32":
        raise RuntimeError("Live agent runs require Windows (sys.platform == 'win32')")
    if agent not in ("claude", "codex"):
        raise ValueError(f"Unsupported agent: {agent!r}")
    spec = TASKS[task_key]

    from cuop.collectors import win_system
    from cuop.desktop import commands as C
    from cuop.desktop import system as S

    run_id = uuid.uuid4().hex[:8]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    step_log = OUT_DIR / f"steps-{agent}.jsonl"

    before_apps = _instances_for_task(spec)
    before_pids = {a.pid for a in before_apps}
    if before_pids:
        return {
            "date": datetime.now().isoformat(timespec="seconds"),
            "run_id": run_id,
            "agent": agent,
            "task": task_key,
            "model": claude_model if agent == "claude" else codex_model,
            "valid": False,
            "passed": False,
            "grade": {"score": 0, "max_score": 0, "ok": False},
            "seconds": 0.0,
            "error": (
                f"setup: {spec.target_bundle} is already running "
                f"(pids={sorted(before_pids)}); refusing to touch user app"
            ),
        }

    owned_pids: list[int] = []
    with (
        tempfile.TemporaryDirectory(prefix=f"cuop-home-{agent}-{task_key}-") as home_str,
        tempfile.TemporaryDirectory(prefix=f"cuop-work-{agent}-{task_key}-") as work_str,
    ):
        cuop_home = Path(home_str)
        work_dir = Path(work_str)
        mcp_env = build_cuop_mcp_env(cuop_home, spec.allow_apps, run_id, step_log, overlay=overlay)

        note_path: Path | None = None
        launch_args: list[str] | None = None
        if task_key == "notepad":
            note_path = work_dir / f"cuop-note-{run_id}.txt"
            note_path.write_text("", encoding="utf-8")
            launch_args = [str(note_path)]

        old_home = os.environ.get("CUOP_HOME")
        old_allow = os.environ.get("CUOP_ALLOW_APPS")
        old_overlay = os.environ.get("CUOP_OVERLAY")
        try:
            # Launch ONLY the task's target app inside isolated CUOP env.
            os.environ["CUOP_HOME"] = str(cuop_home)
            os.environ["CUOP_ALLOW_APPS"] = mcp_env["CUOP_ALLOW_APPS"]
            os.environ["CUOP_OVERLAY"] = "0"
            ctx = C.Ctx(fmt="text")
            exe_path = win_system.app_path(spec.launch_query)
            S.launch(ctx, exe_path, arg=launch_args, activate=False, timeout=20000)
            time.sleep(spec.settle_s)
            cur_apps = _instances_for_task(spec)
            protected_pids = {a.pid for a in cur_apps if win_system.protected(a)}
            owned_pids = sorted(({a.pid for a in cur_apps} - before_pids) - protected_pids)
            if not owned_pids:
                raise RuntimeError(f"launched {spec.launch_query} but found no new process for {spec.target_bundle}")

            # Restore parent env before spawning the CLI (the CLI passes mcp_env explicitly to cuop mcp).
            for k, v in (("CUOP_HOME", old_home), ("CUOP_ALLOW_APPS", old_allow), ("CUOP_OVERLAY", old_overlay)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

            prompt = build_task_prompt(task_key, note_path=note_path)
            t0 = time.perf_counter()
            if agent == "claude":
                events, error, stderr = _run_claude_agent(
                    prompt,
                    mcp_env,
                    model=claude_model,
                    effort=effort,
                    budget_usd=budget_usd,
                    timeout_s=timeout_s,
                )
                metrics = parse_claude_jsonl(events)
            else:
                events, error, stderr = _run_codex_agent(
                    prompt,
                    mcp_env,
                    model=codex_model,
                    effort=effort,
                    timeout_s=timeout_s,
                )
                metrics = parse_codex_jsonl(events)
            seconds = round(time.perf_counter() - t0, 1)

            # Save sanitized raw JSONL log for post-mortem inspection.
            raw_log = OUT_DIR / "runs" / f"{agent}-{task_key}-{run_id}.jsonl"
            raw_log.parent.mkdir(parents=True, exist_ok=True)
            raw_log.write_text(
                "".join(json.dumps(strip_large_payloads(e), ensure_ascii=False) + "\n" for e in events),
                encoding="utf-8",
            )

            # Auto-grade live UIA state (and saved file for Notepad) BEFORE teardown.
            grade_home = work_dir / "grade-home"
            grade_home.mkdir(exist_ok=True)
            live_snap = _snapshot_app_text(spec.target_bundle, grade_home, spec.allow_apps)
            if task_key == "calc":
                grade = grade_calc(live_snap)
            else:
                assert note_path is not None
                grade = grade_notepad(note_path, live_text=live_snap)

            if error is None and stderr.strip() and not events:
                error = stderr.strip()[-240:]

            valid = not metrics["violations"]
            row: dict[str, Any] = {
                "date": datetime.now().isoformat(timespec="seconds"),
                "run_id": run_id,
                "agent": agent,
                "task": task_key,
                "model": metrics["model"] or (claude_model if agent == "claude" else codex_model),
                "effort": effort,
                "overlay": overlay,
                "allow_apps": list(spec.allow_apps),
                "valid": valid,
                "passed": bool(grade["ok"]) and valid,
                "grade": grade,
                "seconds": seconds,
                "error": error,
                **{k: v for k, v in metrics.items() if k != "model"},
            }
            return row
        finally:
            for k, v in (("CUOP_HOME", old_home), ("CUOP_ALLOW_APPS", old_allow), ("CUOP_OVERLAY", old_overlay)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            if owned_pids and task_key == "notepad":
                _close_notepad_tab_safely(work_dir / "close-home", spec.allow_apps)
            _terminate_owned_pids(owned_pids)


def format_results_table(rows: Sequence[dict[str, Any]]) -> str:
    """Format agent smoke results as a clean Markdown summary table."""
    lines = [
        (
            "| Run | Agent | Model | Task | Pass | Grade | Valid | Seconds | Turns | Tools "
            "| Input | Cached | Output | Cost ($) | Error |"
        ),
        "|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in rows:
        g = r.get("grade") or {}
        score = f"{g.get('score', 0)}/{g.get('max_score', 0)}"
        passed = "PASS" if r.get("passed") else "FAIL"
        valid = "ok" if r.get("valid") else "invalid"
        err = str(r.get("error") or "")[:60]
        lines.append(
            f"| {r.get('run_id', '-')} | {r.get('agent', '-')} | {r.get('model', '-')} | {r.get('task', '-')} | "
            f"{passed} | {score} | {valid} | {float(r.get('seconds') or 0):.1f} | "
            f"{int(r.get('turns') or 0)} | {int(r.get('tool_calls') or 0)} | "
            f"{int(r.get('input_tokens') or 0):,} | {int(r.get('cached_tokens') or 0):,} | "
            f"{int(r.get('output_tokens') or 0):,} | {float(r.get('cost_usd') or 0):.4f} | {err} |"
        )
    return "\n".join(lines)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Live Windows AI agent smoke harness (Claude Code & Codex + CUOP MCP)."
    )
    parser.add_argument(
        "--agent",
        choices=("claude", "codex", "both"),
        default="both",
        help="Which agent CLI to run.",
    )
    parser.add_argument(
        "--tasks",
        nargs="+",
        choices=tuple(TASKS.keys()),
        default=list(TASKS.keys()),
        help="Tasks to run (default: calc notepad).",
    )
    parser.add_argument("--claude-model", default=DEFAULT_CLAUDE_MODEL, help="Claude Code model alias or id.")
    parser.add_argument("--codex-model", default=DEFAULT_CODEX_MODEL, help="Codex CLI model id.")
    parser.add_argument("--effort", default=DEFAULT_EFFORT, help="Reasoning effort level.")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S, help="Per-run timeout in seconds.")
    parser.add_argument("--budget-usd", type=float, default=DEFAULT_BUDGET_USD, help="Claude max budget in USD.")
    parser.add_argument("--overlay", action="store_true", help="Enable CUOP_OVERLAY=1 (default: 0).")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON summary output path.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    agents = ["claude", "codex"] if args.agent == "both" else [args.agent]
    rows: list[dict[str, Any]] = []
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for task_key in args.tasks:
        for agent in agents:
            print(f"[RUN] agent={agent} task={task_key} ...", flush=True)
            row = run_single(
                agent,
                task_key,
                claude_model=args.claude_model,
                codex_model=args.codex_model,
                effort=args.effort,
                timeout_s=args.timeout,
                budget_usd=args.budget_usd,
                overlay=args.overlay,
            )
            rows.append(row)
            with RUNS_LOG.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            g = row.get("grade") or {}
            print(
                f"  -> {'PASS' if row.get('passed') else 'FAIL'} "
                f"({g.get('score', 0)}/{g.get('max_score', 0)}) "
                f"in {row.get('seconds', 0):.1f}s, tools={row.get('tool_calls', 0)}, "
                f"tokens={row.get('total_tokens', 0):,}, cost=${float(row.get('cost_usd') or 0):.4f}",
                flush=True,
            )
    print("\n" + format_results_table(rows))
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved smoke summary JSON -> {args.out}")
    return 0 if rows and all(r.get("passed") for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
