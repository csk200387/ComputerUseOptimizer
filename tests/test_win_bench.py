# pyright: basic
# pyright: reportMissingImports=false
"""Unit tests for Windows UIA probe & agent smoke benchmark harnesses.

Pure unit tests — zero live LLM calls and zero live GUI manipulation.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "benchmarks") not in sys.path:
    sys.path.insert(0, str(ROOT / "benchmarks"))

import windows_probe as wp  # noqa: E402
import windows_smoke_agents as wsa  # noqa: E402


# =============================================================================
# windows_probe.py tests
# =============================================================================
def test_estimate_shot_tokens() -> None:
    assert wp.estimate_shot_tokens(0, 100) == 0
    assert wp.estimate_shot_tokens(100, -5) == 0
    # 500x500 at 1x -> 250_000 / 750 = 333
    assert wp.estimate_shot_tokens(500, 500, scale=1.0) == 333
    # Huge 4K display is capped by 1.15MP / 1568 long edge -> <= 1534 tokens
    capped = wp.estimate_shot_tokens(3840, 2160, scale=1.0)
    assert 1500 <= capped <= 1540


def test_select_targets_and_allow_apps() -> None:
    default = wp.select_targets()
    default_keys = [s.key for s in default]
    assert "taskbar" in default_keys
    assert "calculator" in default_keys
    assert "notepad" in default_keys
    assert "paint" in default_keys
    assert "word" not in default_keys

    with_office = wp.select_targets(include_office=True)
    office_keys = [s.key for s in with_office]
    assert {"word", "excel", "powerpoint"}.issubset(office_keys)

    custom = wp.select_targets(["calculator", "notepad", "calculator"])
    assert [s.key for s in custom] == ["calculator", "notepad"]

    assert wp.build_probe_allow_apps(wp.SPECS_BY_KEY["calculator"]) == ["calculatorapp.exe", "calc.exe"]
    assert wp.build_probe_allow_apps(wp.SPECS_BY_KEY["notepad"]) == ["notepad.exe"]

    with pytest.raises(ValueError, match="Unknown target"):
        wp.select_targets(["nonexistent_app"])


def test_compute_owned_pids_never_touches_preexisting_or_protected() -> None:
    before = {100, 200}
    current = {100, 200, 300, 400, 500}
    protected = {400}
    assert wp.compute_owned_pids(before, current, protected) == [300, 500]
    assert wp.compute_owned_pids(before, before, protected) == []


def test_probe_summary_and_table_formatting() -> None:
    rows = [
        wp.ProbeResult(
            target="calculator",
            app="Calculator",
            bundle_id="calculatorapp.exe",
            surface="window",
            status="ok",
            mode="launched",
            nodes=54,
            refs=38,
            named_actionable=38,
            snapshot_ms=80.0,
            text_tokens=557,
            shot_tokens=509,
            ratio=1.094,
            size="502x761",
            complete=True,
        ),
        wp.ProbeResult(
            target="notepad",
            app="Notepad",
            bundle_id="notepad.exe",
            surface="window",
            status="ok",
            mode="launched",
            nodes=50,
            refs=27,
            named_actionable=25,
            snapshot_ms=100.0,
            text_tokens=520,
            shot_tokens=1315,
            ratio=0.395,
            size="1269x777",
            complete=True,
        ),
        wp.ProbeResult(
            target="edge",
            app="Microsoft Edge",
            bundle_id="msedge.exe",
            surface="window",
            status="skipped",
            mode="read_only",
            reason="no visible window (read-only)",
        ),
    ]
    summary = wp.compute_summary(rows)
    assert summary["total"] == 3
    assert summary["ok"] == 2
    assert summary["skipped"] == 1
    assert summary["error"] == 0
    assert summary["total_nodes"] == 104
    assert summary["total_refs"] == 65
    assert summary["median_snapshot_ms"] == 90.0

    table = wp.format_table(rows)
    assert "| Calculator | launched | ok | 54 | 38 | 38 | 80.0 | 557 | 509 | 1.094 | 502x761 |" in table
    assert (
        "| Microsoft Edge | read_only | skipped | - | - | - | - | - | - | - | no visible window (read-only) |"
        in table
    )
    assert "ok=2/3" in table

    payload = wp.build_report_payload(rows)
    assert payload["summary"]["ok"] == 2
    assert len(payload["results"]) == 3


# =============================================================================
# windows_smoke_agents.py — Graders
# =============================================================================
def test_grade_calc_korean_and_english_and_failures() -> None:
    ko_snap = (
        '[@s1] CalculatorApp "계산기" w-100\n'
        ' e14 text "식은 1000 + 47="\n'
        ' e15 text "표시는 \u200e1,047\u200f" [focused]\n'
    )
    g_ko = wsa.grade_calc(ko_snap)
    assert g_ko["ok"] is True
    assert g_ko["score"] == 3
    assert g_ko["max_score"] == 3
    assert g_ko["display"] == "1,047"

    en_snap = (
        '[@s1] CalculatorApp "Calculator" w-100\n'
        ' e14 text "Expression is 1000 + 47="\n'
        ' e15 text "Display is 1,047"\n'
    )
    g_en = wsa.grade_calc(en_snap)
    assert g_en["ok"] is True
    assert g_en["score"] == 3

    # Bare value without expression fails has_expression check
    bare_snap = '[@s1] CalculatorApp "계산기" w-100\n e14 text "식은"\n e15 text "표시는 1,047"\n'
    g_bare = wsa.grade_calc(bare_snap)
    assert g_bare["ok"] is False
    assert g_bare["exact_value"] is True
    assert g_bare["has_expression"] is False
    assert g_bare["score"] == 2

    # Wrong value fails exact_value
    wrong_snap = '[@s1] CalculatorApp "계산기" w-100\n e14 text "식은 1000 + 46="\n e15 text "표시는 1,046"\n'
    g_wrong = wsa.grade_calc(wrong_snap)
    assert g_wrong["ok"] is False
    assert g_wrong["exact_value"] is False

    # Empty snapshot fails all checks
    g_empty = wsa.grade_calc("[@s1] CalculatorApp")
    assert g_empty["ok"] is False
    assert g_empty["score"] == 0


def test_grade_notepad_pass_partial_and_missing(tmp_path: Path) -> None:
    missing = tmp_path / "missing.txt"
    g_missing = wsa.grade_notepad(missing)
    assert g_missing["ok"] is False
    assert g_missing["score"] == 0

    note = tmp_path / "note.txt"
    note.write_text(
        f"{wsa.NOTEPAD_TITLE}\r\n- {wsa.NOTEPAD_KO_FACT}\r\n- {wsa.NOTEPAD_EN_FACT}\r\n",
        encoding="utf-8-sig",
    )
    g_ok = wsa.grade_notepad(note, live_text=f'e3 textbox ="{wsa.NOTEPAD_TITLE}\\r- {wsa.NOTEPAD_KO_FACT}"')
    assert g_ok["ok"] is True
    assert g_ok["score"] == 5
    assert g_ok["max_score"] == 5
    assert g_ok["live_editor_ok"] is True
    assert g_ok["bullet_count"] == 2

    # Partial: English only, missing Korean fact and second bullet
    partial = tmp_path / "partial.txt"
    partial.write_text(f"{wsa.NOTEPAD_TITLE}\n- {wsa.NOTEPAD_EN_FACT}\n", encoding="utf-8")
    g_part = wsa.grade_notepad(partial)
    assert g_part["ok"] is False
    assert g_part["title_present"] is True
    assert g_part["english_present"] is True
    assert g_part["korean_present"] is False
    assert g_part["bullets_ok"] is False
    assert g_part["score"] == 3


# =============================================================================
# windows_smoke_agents.py — JSONL Parsers (Claude & Codex)
# =============================================================================
def test_parse_claude_jsonl_stream_and_violations() -> None:
    events: list[dict[str, Any]] = [
        {"type": "system", "subtype": "init", "model": "claude-sonnet-5-6"},
        {
            "type": "assistant",
            "message": {
                "id": "msg_1",
                "model": "claude-sonnet-5-6",
                "usage": {
                    "input_tokens": 500,
                    "cache_creation_input_tokens": 2000,
                    "cache_read_input_tokens": 4000,
                    "output_tokens": 120,
                },
                "content": [
                    {"type": "tool_use", "id": "tu_1", "name": "mcp__cuop__desktop_snapshot", "input": {"app": "calc"}},
                    {"type": "tool_use", "id": "tu_1", "name": "mcp__cuop__desktop_snapshot", "input": {"app": "calc"}},
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu_1", "is_error": True, "content": "transient"},
                ]
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "msg_2",
                "usage": {"input_tokens": 100, "output_tokens": 80},
                "content": [
                    {"type": "tool_use", "id": "tu_2", "name": "ToolSearch", "input": {}},
                    {"type": "tool_use", "id": "tu_3", "name": "mcp__cuop__desktop_run", "input": {"steps": []}},
                    {"type": "text", "text": "Computed 1047."},
                ],
            },
        },
        {
            "type": "result",
            "num_turns": 3,
            "total_cost_usd": 0.0425,
            "result": "Computed 1047.",
            "usage": {
                "input_tokens": 600,
                "cache_creation_input_tokens": 2000,
                "cache_read_input_tokens": 4000,
                "output_tokens": 200,
            },
        },
    ]
    parsed = wsa.parse_claude_jsonl(events)
    assert parsed["model"] == "claude-sonnet-5-6"
    assert parsed["turns"] == 3
    assert parsed["tool_calls"] == 3  # tu_1 deduplicated + tu_2 + tu_3
    assert parsed["tool_errors"] == 1
    assert parsed["input_tokens"] == 6600
    assert parsed["cached_tokens"] == 4000
    assert parsed["output_tokens"] == 200
    assert parsed["total_tokens"] == 6800
    assert parsed["cost_usd"] == 0.0425
    assert parsed["violations"] == []
    assert parsed["final_text"] == "Computed 1047."

    # Without result event + with forbidden Bash tool
    fallback_events: list[dict[str, Any]] = [
        {
            "type": "assistant",
            "message": {
                "id": "msg_a",
                "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000},
                "content": [{"type": "tool_use", "id": "bad_1", "name": "Bash", "input": {"command": "echo hi"}}],
            },
        }
    ]
    bad = wsa.parse_claude_jsonl(fallback_events)
    assert bad["violations"] == ["tool:Bash"]
    assert bad["cost_usd"] == pytest.approx(4.5, abs=1e-4)  # 3.0 + 1.5


def test_parse_codex_jsonl_usage_and_violations() -> None:
    events: list[dict[str, Any]] = [
        {"type": "thread.started", "thread_id": "t-1", "model": "gpt-6.2-sol"},
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "cuop",
                "tool": "desktop_snapshot",
                "status": "completed",
            },
        },
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "cuop",
                "tool": "desktop_run",
                "status": "failed",
                "error": "stale ref",
            },
        },
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "Done: 1,047"},
        },
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 50_000,
                "cached_input_tokens": 40_000,
                "output_tokens": 500,
                "reasoning_output_tokens": 200,
            },
        },
    ]
    parsed = wsa.parse_codex_jsonl(events)
    assert parsed["model"] == "gpt-6.2-sol"
    assert parsed["turns"] == 1
    assert parsed["tool_calls"] == 2
    assert parsed["tool_errors"] == 1
    assert parsed["tools"] == {"cuop.desktop_snapshot": 1, "cuop.desktop_run": 1}
    assert parsed["input_tokens"] == 50_000
    assert parsed["cached_tokens"] == 40_000
    assert parsed["output_tokens"] == 500
    assert parsed["reasoning_tokens"] == 200
    assert parsed["total_tokens"] == 50_500
    # (10k * 2.0 + 40k * 0.10 + 500 * 10.0) / 1e6 = 0.029
    assert parsed["cost_usd"] == pytest.approx(0.029, abs=1e-4)
    assert parsed["violations"] == []
    assert parsed["final_text"] == "Done: 1,047"

    # Violations: command_execution + foreign MCP server
    bad_events: list[dict[str, Any]] = [
        {"type": "item.completed", "item": {"type": "command_execution", "command": "dir"}},
        {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "other", "tool": "run"}},
    ]
    bad = wsa.parse_codex_jsonl(bad_events)
    assert bad["violations"] == ["item:command_execution", "server:other"]


def test_parse_jsonl_lines_and_strip_large_payloads() -> None:
    raw = 'not json\n{"a": 1}\n[1, 2, 3]\n{"b": 2}\n'
    assert wsa.parse_jsonl_lines(raw) == [{"a": 1}, {"b": 2}]

    payload = {
        "img": {"type": "base64", "data": "A" * 5000},
        "blob": {"image_url": "B" * 3000, "small": "ok"},
    }
    stripped = wsa.strip_large_payloads(payload)
    assert "base64 chars removed" in stripped["img"]["data"]
    assert "chars removed" in stripped["blob"]["image_url"]
    assert stripped["blob"]["small"] == "ok"


# =============================================================================
# windows_smoke_agents.py — Allow-list Enforcement & Command Builders
# =============================================================================
def test_allow_apps_and_cuop_mcp_env(tmp_path: Path) -> None:
    assert wsa.normalize_allow_apps([" CalculatorApp.EXE ", "calc.exe", "calculatorapp.exe"]) == [
        "calculatorapp.exe",
        "calc.exe",
    ]
    with pytest.raises(ValueError, match="at least one allowed executable"):
        wsa.normalize_allow_apps([" ", ""])

    with pytest.raises(ValueError, match="absolute path"):
        wsa.build_cuop_mcp_env(Path("relative/home"), ["notepad.exe"], "r1", tmp_path / "steps.jsonl")

    home = (tmp_path / "cuop-home").resolve()
    step_log = tmp_path / "steps.jsonl"
    env = wsa.build_cuop_mcp_env(home, ["Notepad.exe"], "run42", step_log)
    assert env == {
        "CUOP_HOME": str(home),
        "CUOP_OVERLAY": "0",
        "CUOP_RUN_ID": "run42",
        "CUOP_STEP_LOG": str(step_log),
        "CUOP_ALLOW_APPS": "notepad.exe",
    }
    env_overlay = wsa.build_cuop_mcp_env(home, ["notepad.exe"], "run42", step_log, overlay=True)
    assert env_overlay["CUOP_OVERLAY"] == "1"


def test_build_claude_and_codex_commands(tmp_path: Path) -> None:
    home = (tmp_path / "cuop-home").resolve()
    step_log = tmp_path / "steps.jsonl"
    mcp_env = wsa.build_cuop_mcp_env(home, wsa.TASKS["calc"].allow_apps, "r123", step_log)
    uv_bin = r"C:\Users\test\.local\bin\uv.exe"

    # Claude MCP config & command
    cfg = wsa.build_claude_mcp_config(mcp_env, project_root=ROOT, uv_bin=uv_bin)
    cuop_srv = cfg["mcpServers"]["cuop"]
    assert cuop_srv["command"] == uv_bin
    assert cuop_srv["args"][-4:] == ["--format", "text", "--toolset", "core"]
    assert cuop_srv["env"]["CUOP_ALLOW_APPS"] == "calculatorapp.exe,calc.exe"
    assert cuop_srv["env"]["CUOP_OVERLAY"] == "0"

    cfg_path = tmp_path / "cuop-mcp.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    claude_cmd = wsa.build_claude_command("hello", cfg_path, model="sonnet", effort="medium", claude_bin="claude")
    assert claude_cmd[:3] == ["claude", "-p", "hello"]
    assert "--strict-mcp-config" in claude_cmd
    assert "--no-session-persistence" in claude_cmd
    assert "--tools" in claude_cmd and claude_cmd[claude_cmd.index("--tools") + 1] == ""
    assert claude_cmd[claude_cmd.index("--allowedTools") + 1] == "mcp__cuop"
    assert claude_cmd[claude_cmd.index("--output-format") + 1] == "stream-json"

    # Codex command
    codex_cmd = wsa.build_codex_command(
        tmp_path,
        mcp_env,
        model="gpt-6.2-sol",
        effort="medium",
        project_root=ROOT,
        uv_bin=uv_bin,
        codex_bin="codex",
    )
    assert codex_cmd[:2] == ["codex", "exec"]
    assert codex_cmd[-1] == "-"
    assert "--ignore-user-config" in codex_cmd
    assert "--ephemeral" in codex_cmd
    assert "--json" in codex_cmd
    assert codex_cmd[codex_cmd.index("--sandbox") + 1] == "read-only"
    assert "--disable" in codex_cmd and "shell_tool" in codex_cmd
    assert any(
        arg.startswith("mcp_servers.cuop.command=") and "uv.exe" in arg for arg in codex_cmd
    )
    assert any(
        arg.startswith("mcp_servers.cuop.env=") and "CUOP_ALLOW_APPS" in arg and "calculatorapp.exe,calc.exe" in arg
        for arg in codex_cmd
    )


def test_task_prompts_and_results_table(tmp_path: Path) -> None:
    calc_prompt = wsa.build_task_prompt("calc")
    assert "125 * 8 + 47" in calc_prompt
    assert "calculatorapp.exe" in calc_prompt

    note_prompt = wsa.build_task_prompt("notepad", note_path=tmp_path / "demo.txt")
    assert "demo.txt" in note_prompt
    assert wsa.NOTEPAD_TITLE in note_prompt
    assert wsa.NOTEPAD_KO_FACT in note_prompt

    with pytest.raises(ValueError, match="note_path"):
        wsa.build_task_prompt("notepad")

    table = wsa.format_results_table(
        [
            {
                "run_id": "abc12345",
                "agent": "claude",
                "model": "claude-sonnet-5-6",
                "task": "calc",
                "passed": True,
                "valid": True,
                "grade": {"score": 3, "max_score": 3, "ok": True},
                "seconds": 8.3,
                "turns": 3,
                "tool_calls": 2,
                "input_tokens": 22641,
                "cached_tokens": 14372,
                "output_tokens": 567,
                "cost_usd": 0.0402,
            }
        ]
    )
    assert "| abc12345 | claude | claude-sonnet-5-6 | calc | PASS | 3/3 | ok |" in table
