# pyright: basic
# pyright: reportMissingImports=false
"""Claude Code 3파전(A 내장 CU · B cua-driver · C CUOP) 비교 하네스 단위 테스트."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "benchmarks") not in sys.path:
    sys.path.insert(0, str(ROOT / "benchmarks"))

import compare_claude_abc as abc  # noqa: E402
import compare_speed as cs  # noqa: E402


def test_parse_claude_reset_and_detect_limit() -> None:
    now = 1_766_300_000.0
    ts = abc.parse_claude_reset("You've hit your limit · resets 4pm (Asia/Seoul)", now=now)
    assert ts is not None and ts > now
    info = abc.detect_claude_limit("You've hit your limit · resets 4pm (Asia/Seoul)", [], now=now)
    assert info.is_limit is True and info.resets_at == ts
    assert abc.detect_claude_limit("정상 완료", []).is_limit is False
    # 80% 경고 배너는 실제 한도 차단이 아니므로 오탐하지 않는다
    assert (
        abc.detect_claude_limit("You've used 80% of your weekly limit · resets 3pm (Asia/Seoul)", []).is_limit is False
    )
    # JSON 이벤트의 과거 timestamp 필드가 resets 7pm 문구보다 먼저 잡히지 않아야 한다
    past_ev = [
        {
            "type": "result",
            "timestamp": "2025-12-21T06:00:00.000Z",
            "result": "You've hit your limit · resets 7pm (Asia/Seoul)",
        }
    ]
    info2 = abc.detect_claude_limit("", past_ev, now=now)
    assert info2.is_limit is True and info2.resets_at is not None and info2.resets_at > now + 60


def test_parse_session_jsonl_dedup_and_violations() -> None:
    spec = cs.SCENARIOS["s3"]
    events = [
        # 같은 message.id가 2줄로 스트리밍되어도 마지막 usage 한 번만 합산
        {
            "type": "assistant",
            "message": {
                "id": "msg_1",
                "model": "claude-sonnet-5-5",
                "usage": {
                    "input_tokens": 100,
                    "cache_creation_input_tokens": 500,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 10,
                },
                "content": [{"type": "tool_use", "id": "tu_1", "name": "mcp__computer-use__screenshot", "input": {}}],
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "msg_1",
                "model": "claude-sonnet-5-5",
                "usage": {
                    "input_tokens": 100,
                    "cache_creation_input_tokens": 500,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 50,
                },
                "content": [{"type": "tool_use", "id": "tu_1", "name": "mcp__computer-use__screenshot", "input": {}}],
            },
        },
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": [{"type": "image"}]}]}},
        {
            "type": "assistant",
            "message": {
                "id": "msg_2",
                "model": "claude-sonnet-5-5",
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 20,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 600,
                    "output_tokens": 40,
                },
                "content": [{"type": "text", "text": "완료"}],
            },
        },
    ]
    s = abc.parse_session_jsonl(events, "a", spec)
    assert s["turns"] == 2
    assert s["tool_calls"] == 1
    assert s["images"] == 1
    assert s["input_total"] == 1220
    assert s["output"] == 90
    assert s["violations"] == []

    # 허용 밖 도구(Bash) 위반 감지
    bad_ev = [
        {
            "type": "assistant",
            "message": {"id": "m3", "content": [{"type": "tool_use", "id": "tu_9", "name": "Bash", "input": {}}]},
        }
    ]
    assert "tool:Bash" in abc.parse_session_jsonl(bad_ev, "c", spec)["violations"]


def test_turn_finished_in_jsonl() -> None:
    evs = [
        {"type": "user", "message": {"content": "실행해"}},
        {"type": "assistant", "message": {"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": "t1"}]}},
    ]
    assert abc._turn_finished_in_jsonl(evs) is False
    evs.append({"type": "user", "message": {"content": [{"type": "tool_result"}]}})
    evs.append(
        {"type": "assistant", "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "끝"}]}}
    )
    assert abc._turn_finished_in_jsonl(evs) is True


def test_schedule_and_abc_table() -> None:
    plan = abc.build_schedule(["s3"], ["a", "b", "c"], repeat=3)
    assert plan == [
        ("s3", 1, "a"),
        ("s3", 1, "b"),
        ("s3", 1, "c"),
        ("s3", 2, "b"),
        ("s3", 2, "c"),
        ("s3", 2, "a"),
        ("s3", 3, "c"),
        ("s3", 3, "a"),
        ("s3", 3, "b"),
    ]
    rows = [
        {
            "task": "s3",
            "mode": "a",
            "valid": True,
            "success": True,
            "seconds": 120.0,
            "turns": 20,
            "tool_calls": 25,
            "images": 20,
            "input_total": 100_000,
            "cache_read": 80_000,
            "output": 2000,
            "cost": 0.25,
        },
        {
            "task": "s3",
            "mode": "b",
            "valid": True,
            "success": True,
            "seconds": 90.0,
            "turns": 15,
            "tool_calls": 18,
            "images": 5,
            "input_total": 80_000,
            "cache_read": 60_000,
            "output": 1500,
            "cost": 0.18,
        },
        {
            "task": "s3",
            "mode": "c",
            "valid": True,
            "success": True,
            "seconds": 60.0,
            "turns": 10,
            "tool_calls": 10,
            "images": 1,
            "input_total": 40_000,
            "cache_read": 30_000,
            "output": 1000,
            "cost": 0.08,
        },
    ]
    tbl = abc.format_abc_table(rows, ["s3"])
    assert "-60.0% / -50.0%" in tbl
    assert "A:claude-cu+chrome" in tbl and "B:cua-driver" in tbl and "C:cuop" in tbl
