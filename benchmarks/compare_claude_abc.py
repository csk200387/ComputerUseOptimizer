# pyright: basic
# pyright: reportAttributeAccessIssue=false
# pyright: reportOptionalSubscript=false
# pyright: reportOptionalMemberAccess=false
# pyright: reportArgumentType=false
"""Claude Code 3파전 토큰 · 속도 비교 하네스 (S1–S5 한국인 직장인 실무 시나리오).

동일 모델(`sonnet`, effort `medium`)의 Claude Code에서 데스크톱 제어 방식만 바꿔 비교한다:
  a = Claude Code 내장 `computer-use` (스크린샷 기반, 대화형 전용 → tmux 자동 실행 · session JSONL 수집)
  b = `cua-driver 0.38.0` MCP (`claude -p` 자동 실행)
  c = `cuop mcp --format text --toolset core` (`claude -p` 자동 실행)

사용법:
    uv run python benchmarks/compare_claude_abc.py run --tasks s3 --repeat 1 --trial
    uv run python benchmarks/compare_claude_abc.py run --tasks s1 s2 s3 s4 s5 --repeat 3
    uv run python benchmarks/compare_claude_abc.py table [--tasks s1 s2 s3]
    uv run python benchmarks/compare_claude_abc.py status
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import compare_codex_cu as cmp
import compare_speed as cs
import tasks_m9 as m9
import tasks_office as office

ROOT = cs.ROOT
OUT = ROOT / "logs" / "claude-abc"
EMPTY_CWD = OUT / "empty-cwd"
RUNS_LOG = OUT / "runs.jsonl"
LIMIT_LOG = OUT / "limit_events.jsonl"
STATE_FILE = OUT / "state.json"

CUA_BIN = Path("/Applications/CuaDriver.app/Contents/MacOS/cua-driver")
MODEL = "sonnet"
EFFORT = "medium"
BUDGET_USD = 6.0
TIMEOUT_S = 900
MODES = ("a", "b", "c")
MODE_LABEL = {"a": "A:claude-cu+chrome", "b": "B:cua-driver", "c": "C:cuop"}

# Sonnet 5.5 API 환산 단가 ($/1M: fresh input, cache write 5m, cache read, output)
# mode b/c는 Claude CLI result.total_cost_usd를 우선 사용하고, mode a(tmux session JSONL)는 단가 환산 보완.
SONNET_PRICE = (3.0, 3.75, 0.30, 15.0)

_CLAUDE_LIMIT_RE = re.compile(
    r"hit\s+your\s+limit|usage\s+limit\s*(reached|exceeded)|rate[_\s-]*limit[_\s-]*(error|exceeded|reached)|"
    r"5-?hour\s+limit\s*(reached|exceeded)|too\s+many\s+requests|overloaded_error|status\s*429",
    re.I,
)


def parse_claude_reset(text: str, now: float | None = None) -> float | None:
    """Claude Code 한도 문구('resets 4pm (Asia/Seoul)', 'resets at 15:30' 등)에서 리셋 시각 추출."""
    now = time.time() if now is None else now
    if m := re.search(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", text, re.I):
        hh = int(m.group(1))
        mm = int(m.group(2) or 0)
        ampm = m.group(3).lower()
        if ampm == "pm" and hh < 12:
            hh += 12
        elif ampm == "am" and hh == 12:
            hh = 0
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            cur = datetime.fromtimestamp(now)
            cand = cur.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if cand.timestamp() <= now:
                cand += timedelta(days=1)
            return cand.timestamp()
    if ts := cs.parse_reset_timestamp(text, now=now):
        return ts
    return None


def detect_claude_limit(text: str, events: list[dict[str, Any]], *, now: float | None = None) -> cs.RateLimitInfo:
    now = time.time() if now is None else now
    blobs = [text]
    for e in reversed(events[-15:]):
        if e.get("type") in ("result", "error", "assistant"):
            blobs.append(json.dumps(e, ensure_ascii=False))
    for blob in blobs:
        if blob and _CLAUDE_LIMIT_RE.search(blob):
            return cs.RateLimitInfo(
                is_limit=True,
                reason="claude_usage_limit",
                resets_at=parse_claude_reset(blob, now=now),
                window_mins=300,
                detail=blob[:280],
            )
    return cs.RateLimitInfo()


def _strip_images(v: Any) -> Any:
    """base64 스크린샷 본문을 크기 표시로 치환 — 디스크 로그에 화면 이미지를 남기지 않는다."""
    if isinstance(v, dict):
        if v.get("type") == "base64" and isinstance(v.get("data"), str):
            return {**v, "data": f"<{len(v['data'])} base64 chars removed>"}
        return {k: _strip_images(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_strip_images(x) for x in v]
    return v


def _count_images(v: Any) -> int:
    if isinstance(v, dict):
        if v.get("type") == "image":
            return 1
        return sum(_count_images(x) for x in v.values())
    if isinstance(v, list):
        return sum(_count_images(x) for x in v)
    return 0


def _project_jsonl_path(cwd: Path, session_id: str) -> Path:
    """Claude Code가 대화형 세션 JSONL을 저장하는 경로(`~/.claude/projects/<encoded>/<sid>.jsonl`)."""
    encoded = str(cwd.resolve()).replace("/", "-").replace("_", "-")
    cand = Path.home() / ".claude" / "projects" / encoded / f"{session_id}.jsonl"
    if cand.exists():
        return cand
    root = Path.home() / ".claude" / "projects"
    if root.exists():
        for hit in root.glob(f"*/{session_id}.jsonl"):
            return hit
    return cand


def parse_session_jsonl(events: list[dict[str, Any]], mode: str, spec: cs.ScenarioSpec) -> dict[str, Any]:
    """Claude stream-json(B/C) 또는 interactive session JSONL(A)에서 토큰 · 턴 · 도구 · 이미지 · 위반을 통합 집계."""
    # 메시지 ID별 중복 제거(interactive JSONL은 스트리밍 블록마다 같은 message.id가 여러 줄 나올 수 있음)
    msg_usage: dict[str, dict[str, Any]] = {}
    anon_usages: list[dict[str, Any]] = []
    tool_uses: list[dict[str, Any]] = []
    seen_tool_ids: set[str] = set()
    images = 0
    model_name: str | None = None
    result_event: dict[str, Any] | None = None

    for e in events:
        etype = e.get("type")
        if etype == "system" and e.get("subtype") == "init":
            model_name = e.get("model") or model_name
        elif etype == "result":
            result_event = e
        elif etype == "assistant":
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            if msg.get("model"):
                model_name = msg["model"]
            u = msg.get("usage")
            if isinstance(u, dict) and u:
                mid = msg.get("id")
                if mid:
                    msg_usage[str(mid)] = u
                else:
                    anon_usages.append(u)
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tid = str(b.get("id") or f"anon-{len(tool_uses)}")
                    if tid not in seen_tool_ids:
                        seen_tool_ids.add(tid)
                        tool_uses.append(b)
        elif etype == "user":
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            images += _count_images(msg.get("content"))

    # stream-json의 result.usage가 있으면 우선 사용, 없으면 assistant 메시지별 usage 합산(A interactive JSONL)
    if result_event and isinstance(result_event.get("usage"), dict):
        u = result_event["usage"]
        fresh = int(u.get("input_tokens") or 0)
        cache_create = int(u.get("cache_creation_input_tokens") or 0)
        cache_read = int(u.get("cache_read_input_tokens") or 0)
        output = int(u.get("output_tokens") or 0)
        turns = int(result_event.get("num_turns") or len(msg_usage) or 0)
        cost = float(result_event.get("total_cost_usd") or 0.0)
    else:
        all_u = [*msg_usage.values(), *anon_usages]
        fresh = sum(int(u.get("input_tokens") or 0) for u in all_u)
        cache_create = sum(int(u.get("cache_creation_input_tokens") or 0) for u in all_u)
        cache_read = sum(int(u.get("cache_read_input_tokens") or 0) for u in all_u)
        output = sum(int(u.get("output_tokens") or 0) for u in all_u)
        turns = len(all_u)
        cost = round(
            (
                fresh * SONNET_PRICE[0]
                + cache_create * SONNET_PRICE[1]
                + cache_read * SONNET_PRICE[2]
                + output * SONNET_PRICE[3]
            )
            / 1e6,
            4,
        )

    input_total = fresh + cache_create + cache_read
    total_tokens = input_total + output
    tools_counter = Counter(str(b.get("name") or "?") for b in tool_uses)

    # 위반 검사: 허용 밖 내장 도구(Bash/Write/Edit/WebFetch 등) 또는 다른 MCP 서버 호출
    prefixes_want: dict[str, tuple[str, ...]] = {
        "a": ("mcp__computer-use__", "mcp__claude-in-chrome__"),
        "b": ("mcp__cua__",),
        "c": ("mcp__cuop__",),
    }
    violations: list[str] = []
    for name in sorted(tools_counter):
        if name in ("ToolSearch", "tool_search"):  # Claude deferred MCP tool loader
            continue
        if mode == "a" and name == "Skill":  # 내장 computer-use 온디맨드 연결(Skill(computer-use))
            continue
        if not name.startswith(prefixes_want[mode]):
            violations.append(f"tool:{name}")

    # B(cua-driver) · A(computer-use) 앱 범위 사후 검사
    allowed_lower = {x.lower() for x in spec.cu_apps} | {x.lower() for x in spec.allow_bundles}
    if mode in ("a", "b"):
        bad_apps: set[str] = set()
        for b in tool_uses:
            inp = b.get("input") if isinstance(b.get("input"), dict) else {}
            for key in ("app", "app_name", "bundle_id", "target_app"):
                val = inp.get(key)
                if isinstance(val, str) and val.strip():
                    norm = Path(val.strip().rstrip("/")).name.lower().removesuffix(".app")
                    if norm and norm not in allowed_lower and norm not in ("screen", "desktop"):
                        bad_apps.add(norm)
            if isinstance(inp.get("apps"), list):
                for val in inp["apps"]:
                    if isinstance(val, str) and val.strip():
                        norm = Path(val.strip().rstrip("/")).name.lower().removesuffix(".app")
                        if norm and norm not in allowed_lower:
                            bad_apps.add(norm)
        violations.extend(sorted(f"app:{a}" for a in bad_apps))

    return {
        "model": model_name,
        "turns": turns,
        "tool_calls": len(tool_uses),
        "images": images,
        "input_fresh": fresh,
        "cache_create": cache_create,
        "cache_read": cache_read,
        "input_total": input_total,
        "output": output,
        "total": total_tokens,
        "cost": round(cost, 4),
        "tools": dict(tools_counter),
        "violations": violations,
    }


def _run_claude_print(
    mode: str,
    prompt: str,
    spec: cs.ScenarioSpec,
    run_id: str,
    home: Path,
) -> tuple[list[dict[str, Any]], str | None, str]:
    """모드 B(cua-driver MCP) · C(cuop MCP)를 `claude -p --output-format stream-json`으로 실행."""
    if mode == "b":
        server_name = "cua"
        server_cfg: dict[str, Any] = {"command": str(CUA_BIN), "args": ["mcp"]}
    else:
        server_name = "cuop"
        server_cfg = {
            "command": "uv",
            "args": ["run", "--project", str(ROOT), "cuop", "mcp", "--format", "text", "--toolset", "core"],
            "env": {
                "CUOP_HOME": str(home),
                "CUOP_OVERLAY": os.environ.get("CUOP_OVERLAY", "0"),
                "CUOP_OVERLAY_RECORD": os.environ.get("CUOP_OVERLAY_RECORD", "0"),
                "CUOP_RUN_ID": run_id,
                "CUOP_STEP_LOG": str(OUT / "steps-cuop.jsonl"),
                "CUOP_ALLOW_APPS": ",".join(spec.allow_bundles),
            },
        }

    error: str | None = None
    stdout = ""
    stderr = ""
    with tempfile.TemporaryDirectory() as cwd:
        cfg = Path(cwd) / f"{server_name}.json"
        cfg.write_text(json.dumps({"mcpServers": {server_name: server_cfg}}), encoding="utf-8")
        cmd = [
            "claude",
            "-p",
            prompt,
            "--model",
            MODEL,
            "--effort",
            EFFORT,
            "--tools",
            "",
            "--no-chrome",
            "--disable-slash-commands",
            "--setting-sources",
            "",
            "--mcp-config",
            str(cfg),
            "--strict-mcp-config",
            "--allowedTools",
            f"mcp__{server_name}",
            "--no-session-persistence",
            "--max-budget-usd",
            str(BUDGET_USD),
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=TIMEOUT_S,
                check=False,
            )
            stdout, stderr = proc.stdout, proc.stderr
            if proc.returncode != 0 and not stdout.strip():
                error = f"exit {proc.returncode}: {stderr.strip()[-200:]}"
        except subprocess.TimeoutExpired as e:
            error = f"timeout {TIMEOUT_S}s"
            stdout = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            stderr = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")

    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events, error, stderr


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _turn_finished_in_jsonl(events: list[dict[str, Any]]) -> bool:
    """대화형 세션 JSONL에서 에이전트가 최종 응답(stop_reason == 'end_turn', tool_use 없음)을 마쳤는지 확인."""
    last_user_idx = -1
    for i, e in enumerate(events):
        if e.get("type") == "user":
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            content = msg.get("content")
            # 사용자 첫 프롬프트(문자열) 또는 tool_result가 아닌 텍스트 입력
            if isinstance(content, str) and content.strip():
                last_user_idx = i
    if last_user_idx < 0:
        return False
    # 마지막 사용자 프롬프트 이후의 마지막 assistant 메시지 확인
    last_asst: dict[str, Any] | None = None
    last_asst_idx = -1
    for i in range(last_user_idx + 1, len(events)):
        if events[i].get("type") == "assistant":
            last_asst = events[i]
            last_asst_idx = i
    if last_asst is None:
        return False
    # 그 뒤에 tool_result가 왔다면 아직 실행 중
    for i in range(last_asst_idx + 1, len(events)):
        if events[i].get("type") == "user":
            return False
    msg = last_asst.get("message") if isinstance(last_asst.get("message"), dict) else {}
    stop = msg.get("stop_reason")
    blocks = msg.get("content") or []
    has_tool = any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks)
    return stop == "end_turn" and not has_tool


def _run_claude_tmux(
    prompt: str,
    spec: cs.ScenarioSpec,
    run_id: str,
) -> tuple[list[dict[str, Any]], str | None, str]:
    """모드 A(Claude Code 내장 computer-use)를 tmux 대화형 세션으로 실행하고 session JSONL을 수집."""
    EMPTY_CWD.mkdir(parents=True, exist_ok=True)
    empty_cfg = EMPTY_CWD / "empty.json"
    if not empty_cfg.exists():
        empty_cfg.write_text('{"mcpServers":{}}', encoding="utf-8")

    session_uuid = str(uuid.uuid4())
    tmux_sess = "cuop-claude-a"
    subprocess.run(["tmux", "kill-session", "-t", tmux_sess], check=False, stderr=subprocess.DEVNULL)
    # 모드 A(공식 제품 스택): 네이티브 앱은 Skill(computer-use) → mcp__computer-use,
    # 웹 브라우저는 mcp__claude-in-chrome(20 tools)을 허용한다. 셸/파일/외부 MCP는 모두 차단한다.
    disallowed = (
        "Bash,Edit,Write,Read,Glob,Grep,WebFetch,WebSearch,Agent,NotebookEdit,"
        "mcp__easel,mcp__cuop,mcp__ai-memory,mcp__brave-search"
    )
    cmd = (
        f"cd {EMPTY_CWD} && claude --model {MODEL} --effort {EFFORT} "
        f'--tools "Skill,ToolSearch" --setting-sources "" '
        f'--disallowedTools "{disallowed}" '
        f'--allowedTools "Skill,ToolSearch,mcp__computer-use,mcp__claude-in-chrome" '
        f"--session-id {session_uuid}"
    )
    subprocess.run(["tmux", "new-session", "-d", "-s", tmux_sess, "-x", "140", "-y", "40", cmd], check=True)
    print(f"  [tmux] 실시간 보기/승인: tmux attach -t {tmux_sess}", flush=True)
    pane_tail = ""
    error: str | None = None
    prompt_file = OUT / f"prompt-{run_id}.txt"
    prompt_file.write_text(prompt, encoding="utf-8")

    def capture() -> str:
        res = subprocess.run(
            ["tmux", "capture-pane", "-t", tmux_sess, "-p", "-S", "-80"], capture_output=True, text=True
        )
        return res.stdout if res.returncode == 0 else ""

    try:
        # 1) 입력 프롬프트(❯)가 뜰 때까지 대기(최대 30초)
        ready = False
        for _ in range(60):
            pane_tail = capture()
            if "❯" in pane_tail and "Try " in pane_tail or ("❯" in pane_tail and "auto mode" in pane_tail):
                ready = True
                break
            if "Quick safety check" in pane_tail or "Bypass Permissions" in pane_tail:
                error = "setup: unexpected Claude Code startup confirmation dialog"
                break
            time.sleep(0.5)
        if not ready and not error:
            # ❯만 보여도 준비 완료로 간주
            if "❯" in pane_tail:
                ready = True
            else:
                error = f"setup: tmux Claude prompt did not become ready: {pane_tail[-160:]}"

        if ready and not error:
            # 2) 멀티라인 한글 프롬프트를 tmux buffer로 안전 붙여넣기 후 Enter
            buf_name = f"buf-{run_id}"
            subprocess.run(["tmux", "load-buffer", "-b", buf_name, str(prompt_file)], check=True)
            subprocess.run(["tmux", "paste-buffer", "-b", buf_name, "-t", tmux_sess], check=True)
            subprocess.run(["tmux", "delete-buffer", "-b", buf_name], check=False)
            time.sleep(0.5)
            subprocess.run(["tmux", "send-keys", "-t", tmux_sess, "Enter"], check=True)

            # 3) 완료 · 한도 · 타임아웃 감시 루프
            deadline = time.monotonic() + TIMEOUT_S
            stable_done = 0
            while time.monotonic() < deadline:
                time.sleep(2.0)
                pane_tail = capture()
                if not pane_tail:  # tmux 세션이 이미 종료됨
                    break
                if _CLAUDE_LIMIT_RE.search(pane_tail):
                    error = f"rate_limit_pane: {pane_tail.strip()[-200:]}"
                    break
                jsonl_path = _project_jsonl_path(EMPTY_CWD, session_uuid)
                evs = _read_jsonl(jsonl_path)
                if _turn_finished_in_jsonl(evs):
                    stable_done += 1
                    if stable_done >= 2:  # 4초간 추가 도구 호출 없으면 확실히 종료
                        break
                else:
                    stable_done = 0
            else:
                error = f"timeout {TIMEOUT_S}s"

            # 깔끔히 /exit
            subprocess.run(["tmux", "send-keys", "-t", tmux_sess, "/exit", "Enter"], check=False)
            time.sleep(1.5)
    finally:
        subprocess.run(["tmux", "kill-session", "-t", tmux_sess], check=False)
        prompt_file.unlink(missing_ok=True)

    jsonl_path = _project_jsonl_path(EMPTY_CWD, session_uuid)
    events = _read_jsonl(jsonl_path)
    return events, error, pane_tail[-1200:]


def _prepare_scenario(
    task_id: str,
    mode: str,
    run_id: str,
    http_srv: cs.LocalPagesServer,
    cleanup_paths: list[Path],
    quit_bundles: list[str],
) -> tuple[str, Callable[[], dict[str, Any]]]:
    """S1–S5 픽스처 준비 + 프롬프트 + 자동 판정기 반환.

    모드 B(cua-driver) · C(cuop)는 하네스 전용 Chrome for Testing을 띄우고,
    모드 A(공식 제품 스택)는 claude-in-chrome 확장이 연결된 브라우저에서 테스트 URL을 새 탭으로 열도록 안내한다.
    """
    use_cft = mode != "a"
    if task_id == "s1":
        doc = OUT / f"s1-{run_id}.docx"
        dl = OUT / f"s1-dl-{run_id}"
        dl.mkdir(parents=True)
        cleanup_paths.append(dl)
        asyncio.run(office.open_doc("word", lambda: cs.make_empty_docx(doc)))
        if use_cft:
            prefs = {
                "download": {"default_directory": str(dl), "prompt_for_download": True},
                "savefile": {"default_directory": str(dl)},
            }
            asyncio.run(m9.cft_open(cmp.START, prefs))
            web_hint = (
                f"이미지는 브라우저로 '{dl}' 폴더에 내려받아라. "
                "열려 있는 'Google Chrome for Testing'과 Word(및 파일 대화상자)만 사용하라."
            )
        else:
            web_hint = (
                f"웹 탐색은 claude-in-chrome으로 새 탭에서 '{cmp.START}'을 열어 수행하고"
                "(완료 후 연 탭은 닫아라), Word 조작과 이미지 삽입은 computer-use를 사용하라."
            )
        prompt = (
            f"브라우저에서 '한국고속철도'(KTX)를 검색해 위키백과 문서를 찾고, "
            f"열린 Word 문서('{doc.name}')에 다음을 작성해 저장하라: "
            f"① 첫 줄 제목 '{cs.S1_TITLE}' ② 개통일 · 운영사 · 최고속도 · 궤간을 담은 3문단 이상 요약 "
            "③ 위키백과 문서의 KTX 이미지 1장(이미지를 내려받아 Word에 삽입) ④ 마지막 줄에 출처 URL. "
            f"{web_hint}"
        )
        return prompt, functools.partial(cs.grade_s1, doc, office._made.get(doc))

    if task_id == "s2":
        xlsx = OUT / f"s2-{run_id}.xlsx"
        pptx = OUT / f"s2-{run_id}.pptx"
        url = f"{http_srv.base_url}/sales_dashboard.html"
        asyncio.run(office.open_doc("excel", lambda: cs.make_s2_excel(xlsx)))
        asyncio.run(office.open_doc("powerpoint", lambda: cs.make_s2_ppt(pptx)))
        if use_cft:
            asyncio.run(m9.cft_open(url))
            web_head = (
                "열린 사내 영업 대시보드(Google Chrome for Testing), Excel 정산표, PowerPoint 주간보고서 세 앱으로"
            )
            web_tail = "열려 있는 세 앱만 사용하라."
        else:
            web_head = (
                f"사내 영업 대시보드(claude-in-chrome 새 탭으로 '{url}' 열기), "
                "Excel 정산표(computer-use), PowerPoint 주간보고서(computer-use)로"
            )
            web_tail = "지정된 테스트 URL과 열려 있는 Excel · PowerPoint만 사용하고, 완료 후 연 테스트 탭을 닫아라."
        prompt = (
            f"{web_head} 분기 실적 보고를 완료하라:\n"
            "1) 브라우저 대시보드에서 상태를 '정산확정', 분기를 '2026 Q4'로 필터링하고 "
            "공급가액 내림차순으로 정렬해 상위 5개 거래처(거래처명 · 수량 · 단가)를 확인하라.\n"
            f"2) 열린 Excel 문서('{xlsx.name}')의 '분기정산' 시트 2~6행(A2:C6)에 "
            "상위 5개 거래처명 · 수량 · 단가를 입력하고, "
            "D2:D6에 공급가액 수식(=B2*C2 등), E2:E6에 부가세 10% 수식(=D2*0.1 등), "
            "D7에 합계(=SUM(D2:D6)), E7에 부가세 합계(=SUM(E2:E6)), "
            "D8에 평균(=AVERAGE(D2:D6)), D9에 최고액(=MAX(D2:D6)) 수식을 입력해 저장하라.\n"
            f"3) 열린 PowerPoint 문서('{pptx.name}')에 새 슬라이드를 1장 추가해 "
            f"제목을 '{cs.S2_PPT_TITLE}'으로 쓰고, "
            "본문에 총 공급가액, 평균 거래액, 최우수 거래처명을 포함한 요약 3줄을 작성해 저장하라.\n"
            f"{web_tail}"
        )
        return prompt, functools.partial(cs.grade_s2, xlsx, pptx, office._made.get(xlsx), office._made.get(pptx))

    if task_id == "s3":
        url = f"{http_srv.base_url}/groupware_ktx.html"
        if use_cft:
            asyncio.run(m9.cft_open(url))
            web_head = "열린 사내 그룹웨어 페이지(Google Chrome for Testing)에서"
            web_tail = "열려 있는 Google Chrome for Testing 창만 사용하라."
        else:
            web_head = f"claude-in-chrome으로 새 탭을 열어 '{url}' 사내 그룹웨어 페이지에 접속한 뒤"
            web_tail = "지정된 테스트 탭만 사용하고, 결재 상신 완료 후 본인이 연 테스트 탭을 닫아라."
        prompt = (
            f"{web_head} 부산 출장 신청 및 KTX 좌석 예약을 완료하고 결재를 상신하라:\n"
            "1) 뜨는 전사 보안 점검 공지 팝업을 닫고, 일정표에서 지역 '부산', 출발일 '2026-12-28', "
            "'신청가능' 상태의 일정(TR-2026-114)을 선택해 다음 단계로 이동하라.\n"
            "2) 세션 만료 안내가 뜨면 '세션 연장'을 누르고, 신청자 이름에 '김민수', "
            "결재자 검색에서 '박지훈 팀장 (엔터프라이즈본부)'을 선택하라.\n"
            "3) '여비 · 법인카드 설정' 탭을 열고 '교통 · 숙박 세부 옵션'을 펼쳐 "
            "'법인카드 사전 한도 증액 신청'에 체크하고, 영수증 제출 방식을 'PDF 일괄제출'로 선택하라.\n"
            "4) 예산코드 'BUD-2025-OLD'를 검증한 뒤 만료 안내에 표시되는 "
            "2026년 신규 코드로 교체해 재검증하고 3단계로 이동하라.\n"
            "5) KTX 5호차 좌석 배치도에서 창가 쪽(A열 또는 D열) 앞뒤로 연달아 비어 있는 "
            "빈 좌석 2개를 선택하고 '결재 상신'을 눌러 완료하라.\n"
            f"{web_tail}"
        )

        def _g3() -> dict[str, Any]:
            return cs.grade_s3(http_srv.latest("/submit"))

        return prompt, _g3

    if task_id == "s4":
        pdf = OUT / f"s4-receipt-{run_id}.pdf"
        xlsx = OUT / f"s4-{run_id}.xlsx"
        out_dir = OUT / f"s4-out-{run_id}"
        out_dir.mkdir(parents=True)
        cleanup_paths.append(pdf)
        asyncio.run(cs.render_s4_pdf(pdf))
        m9._open(m9.PREVIEW, str(pdf))
        quit_bundles.append(m9.PREVIEW)
        asyncio.run(m9._snap(m9.PREVIEW))
        m9._open(cs.CALC_BUNDLE)
        quit_bundles.append(cs.CALC_BUNDLE)
        asyncio.run(m9._snap(cs.CALC_BUNDLE))
        asyncio.run(office.open_doc("excel", lambda: cs.make_s4_excel(xlsx)))
        seed_rtf = OUT / f"s4-draft-{run_id}.rtf"
        seed_rtf.write_text("{\\rtf1\\ansi }", encoding="ascii")
        cleanup_paths.append(seed_rtf)
        m9._open(cs.TEXTEDIT_BUNDLE, str(seed_rtf))
        quit_bundles.append(cs.TEXTEDIT_BUNDLE)
        asyncio.run(m9._snap(cs.TEXTEDIT_BUNDLE))
        prompt = (
            "법인카드 출장 영수증 정산을 완료하라:\n"
            f"1) 미리보기에 열린 2쪽짜리 PDF('{pdf.name}')에서 "
            "1쪽의 항목별 한도 규정과 2쪽의 법인카드 결제 4건 금액을 확인하라.\n"
            "2) 계산기 앱으로 규정 한도를 적용한 항목별 인정청구액, "
            "최종 인정 합계, 부가세 참고액(인정 합계의 10%)을 검산하라.\n"
            f"3) 열린 Excel 문서('{xlsx.name}')의 '경비정산' 시트 B2:C5에 "
            "4개 항목의 결제금액과 한도 적용 인정청구액을 입력하고, "
            "C6에 합계 수식(=SUM(C2:C5)), C7에 부가세 참고액 수식(=C6*0.1)을 넣어 저장하라.\n"
            f"4) 열린 텍스트 편집기 문서에 첫 줄 제목 '{cs.S4_DOC_TITLE}'(서체 크기 18 · 볼드체 적용)과 "
            "본문(4개 항목 인정금액 · 숙박/식대 한도 초과 조정 내역 · 최종 인정 합계 · 부가세 참고액)을 작성한 뒤, "
            f"파일 저장 대화상자로 '{out_dir}' 폴더에 '출장비_정산요약' 이름(.rtf)으로 저장하라.\n"
            "열려 있는 앱들(미리보기 · 계산기 · Excel · 텍스트 편집기 및 저장 패널)만 사용하라."
        )
        return prompt, functools.partial(cs.grade_s4, xlsx, out_dir, office._made.get(xlsx))

    if task_id == "s5":
        xlsx = OUT / f"s5-{run_id}.xlsx"
        docx = OUT / f"s5-{run_id}.docx"
        url = f"{http_srv.base_url}/erp_ledger.html"
        asyncio.run(office.open_doc("excel", lambda: cs.make_s5_excel(xlsx)))
        asyncio.run(office.open_doc("word", lambda: cs.make_empty_docx(docx)))
        if use_cft:
            asyncio.run(m9.cft_open(url))
            web_ref = "브라우저(Google Chrome for Testing)에 열린 사내 ERP 발주 원장(정본 18건)과"
            web_tail = "열려 있는 세 앱만 사용하라."
        else:
            web_ref = f"claude-in-chrome 새 탭으로 연 사내 ERP 발주 원장('{url}', 정본 18건)과"
            web_tail = "지정된 테스트 탭과 열려 있는 Excel · Word만 사용하고, 완료 후 연 테스트 탭을 닫아라."
        prompt = (
            "마감 발주 원장과 거래처 정산표를 대조해 오류를 정정하고 정정 내역서를 작성하라:\n"
            f"1) {web_ref} "
            f"열린 Excel 문서('{xlsx.name}') '거래처정산' 시트(18건)를 대조하여, "
            "수량 또는 단가가 ERP 원장과 다른 불일치 4건과 하단 합계 수식 오류 1건(F20)을 찾아라.\n"
            "2) Excel에서 불일치 4건의 수량/단가를 ERP 원장 값으로 수정하고, "
            "F20 합계 수식을 18건 전체(=SUM(F2:F19))로 고쳐 저장하라.\n"
            "3) 브라우저 ERP 원장 페이지에서 정정한 4건만 검수상태를 '정정완료'로 변경하고 "
            "각 정정사유 칸에 변경 내용을 입력한 뒤 '변경 내역 일괄 반영' 버튼을 눌러 제출하라.\n"
            f"4) 열린 Word 문서('{docx.name}')에 제목 '{cs.S5_WORD_TITLE}'과 "
            "정정한 4건의 발주번호 · 변경 전/후 내용 · 최종 정정 합계(원)를 정리해 저장하라.\n"
            f"{web_tail}"
        )

        def _g5() -> dict[str, Any]:
            return cs.grade_s5(
                xlsx, docx, http_srv.latest("/reconcile"), office._made.get(xlsx), office._made.get(docx)
            )

        return prompt, _g5

    raise ValueError(f"알 수 없는 시나리오: {task_id}")


def run_one(
    task_id: str,
    mode: str,
    rep: int,
    http_srv: cs.LocalPagesServer,
) -> tuple[dict[str, Any], cs.RateLimitInfo]:
    spec = cs.SCENARIOS[task_id]
    run_id = uuid.uuid4().hex[:8]
    home = Path(tempfile.mkdtemp(prefix=f"cuop-cl-{task_id}-"))
    cleanup_paths: list[Path] = []
    quit_bundles: list[str] = []
    row: dict[str, Any] = {
        "date": datetime.now().isoformat(timespec="minutes"),
        "task": task_id,
        "mode": mode,
        "label": MODE_LABEL[mode],
        "rep": rep,
        "run_id": run_id,
        "effort": EFFORT,
    }
    http_srv.clear()
    try:
        try:
            prompt, grade_fn = _prepare_scenario(task_id, mode, run_id, http_srv, cleanup_paths, quit_bundles)
            # 모드 B(cua-driver)는 브라우저 창이 화면에 보여야 하므로 S3 단일 앱 시 앞으로 올림
            if task_id == "s3" and mode == "b":
                subprocess.run(["open", "-b", m9.CFT_ID], check=False, capture_output=True)
                time.sleep(0.5)
        except (Exception, SystemExit) as e:
            return (
                {**row, "valid": False, "success": False, "error": f"setup: {type(e).__name__}: {str(e)[:200]}"},
                cs.RateLimitInfo(),
            )

        t0 = time.monotonic()
        if mode == "a":
            events, error, extra_text = _run_claude_tmux(prompt, spec, run_id)
        else:
            events, error, extra_text = _run_claude_print(mode, prompt, spec, run_id, home)
        seconds = round(time.monotonic() - t0, 1)

        raw_path = OUT / "runs" / f"{task_id}-{mode}-{run_id}.jsonl"
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(
            "".join(json.dumps(_strip_images(e), ensure_ascii=False) + "\n" for e in events),
            encoding="utf-8",
        )

        limit_info = detect_claude_limit(f"{error or ''}\n{extra_text}", events)
        summary = parse_session_jsonl(events, mode, spec)
        if limit_info.is_limit:
            return (
                {
                    **row,
                    **summary,
                    "valid": False,
                    "success": False,
                    "seconds": seconds,
                    "error": error,
                    "rate_limited": True,
                },
                limit_info,
            )

        g = grade_fn()
        return (
            {
                **row,
                **summary,
                "valid": not summary["violations"] and "setup:" not in str(error or ""),
                "success": g["ok"],
                "grade": g,
                "seconds": seconds,
                "error": error,
            },
            cs.RateLimitInfo(),
        )
    finally:
        office.close_all()
        m9.cleanup_all()
        for b in reversed(quit_bundles):
            m9.quit_launched(b)
        shutil.rmtree(home, ignore_errors=True)
        for p in cleanup_paths:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)


def build_schedule(tasks: list[str], modes: list[str], repeat: int) -> list[tuple[str, int, str]]:
    """회차마다 시작 모드를 순환(Latin-square 교차: a→b→c, b→c→a, c→a→b)."""
    plan: list[tuple[str, int, str]] = []
    for task in tasks:
        for rep in range(1, repeat + 1):
            shift = (rep - 1) % len(modes)
            order = modes[shift:] + modes[:shift]
            for mode in order:
                plan.append((task, rep, mode))
    return plan


def format_abc_table(
    rows: list[dict[str, Any]], tasks: list[str] | None = None, *, include_trials: bool = False
) -> str:
    valid_rows = [
        r
        for r in rows
        if r.get("valid")
        and not r.get("rate_limited")
        and "setup" not in str(r.get("error") or "")
        and (include_trials or r.get("trial") is not True)
    ]
    task_list = tasks or list(cs.SCENARIOS.keys())
    lines = [
        (
            "| 시나리오 | 모드 | 성공 | 평균 시간(s) | 중앙값(s) | 턴 | 도구 호출 "
            "| 이미지 | 누적 입력 | 캐시비중 | 출력 | 비용($) | C 절감(입력 vs A / B) |"
        ),
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    all_by_mode: dict[str, list[dict[str, Any]]] = {m: [] for m in MODES}

    def _fmt_rows(label_tid: str, bucket: dict[str, list[dict[str, Any]]], bold: bool = False) -> None:
        in_means = {m: statistics.mean(float(r.get("input_total") or 0) for r in bucket[m]) for m in MODES if bucket[m]}
        vs_a = (
            f"{(in_means['c'] - in_means['a']) / in_means['a'] * 100:+.1f}%"
            if ("a" in in_means and "c" in in_means and in_means["a"] > 0)
            else "—"
        )
        vs_b = (
            f"{(in_means['c'] - in_means['b']) / in_means['b'] * 100:+.1f}%"
            if ("b" in in_means and "c" in in_means and in_means["b"] > 0)
            else "—"
        )
        for m in MODES:
            rs = bucket[m]
            if not rs:
                continue
            secs = [float(r.get("seconds") or 0) for r in rs]
            mean_s = statistics.mean(secs)
            med_s = statistics.median(secs)
            turns = statistics.mean(float(r.get("turns") or 0) for r in rs)
            tc = statistics.mean(float(r.get("tool_calls") or 0) for r in rs)
            imgs = statistics.mean(float(r.get("images") or 0) for r in rs)
            inp = statistics.mean(float(r.get("input_total") or 0) for r in rs)
            cr = statistics.mean(float(r.get("cache_read") or 0) for r in rs)
            out_t = statistics.mean(float(r.get("output") or 0) for r in rs)
            cost = statistics.mean(float(r.get("cost") or 0) for r in rs)
            cshare = f"{cr / inp * 100:.0f}%" if inp > 0 else "—"
            succ = f"{sum(bool(r.get('success')) for r in rs)}/{len(rs)}"
            sav = f"{vs_a} / {vs_b}" if m == "c" else ""
            w = "**" if bold else ""
            lines.append(
                f"| {w}{label_tid}{w} | {w}{MODE_LABEL[m]}{w} | {w}{succ}{w} | {w}{mean_s:.1f}{w} | "
                f"{w}{med_s:.1f}{w} | {w}{turns:.1f}{w} | {w}{tc:.1f}{w} | {w}{imgs:.1f}{w} | "
                f"{w}{inp:,.0f}{w} | {w}{cshare}{w} | {w}{out_t:,.0f}{w} | {w}${cost:.3f}{w} | {w}{sav}{w} |"
            )

    for tid in task_list:
        bucket = {m: [r for r in valid_rows if r.get("task") == tid and r.get("mode") == m] for m in MODES}
        for m in MODES:
            all_by_mode[m].extend(bucket[m])
        _fmt_rows(tid, bucket)
    if any(all_by_mode.values()):
        _fmt_rows("전체", all_by_mode, bold=True)
    return "\n".join(lines)


def run_batch(args: argparse.Namespace) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    schedule = build_schedule(args.tasks, args.modes, args.repeat)
    done = set() if args.trial else cs.completed_slots(cs.load_runs(RUNS_LOG))
    pending = [slot for slot in schedule if slot not in done]
    print(f"전체 슬롯 {len(schedule)}개 중 완료 {len(schedule) - len(pending)}개 · 남음 {len(pending)}개", flush=True)
    if not pending:
        print(format_abc_table(cs.load_runs(RUNS_LOG), args.tasks, include_trials=args.trial))
        return 0

    http_srv = cs.LocalPagesServer()
    http_srv.start()
    try:
        idx = 0
        while idx < len(pending):
            task_id, rep, mode = pending[idx]
            slot_meta = {"task": task_id, "rep": rep, "mode": mode, "index": idx + 1, "total": len(pending)}
            print(f"\n=== [{idx + 1}/{len(pending)}] {task_id} · rep {rep} · {MODE_LABEL[mode]} ===", flush=True)
            row, limit_info = run_one(task_id, mode, rep, http_srv)
            if args.trial:
                row["trial"] = True

            if limit_info.is_limit:
                with LIMIT_LOG.open("a", encoding="utf-8") as lf:
                    lf.write(
                        json.dumps(
                            {
                                "date": datetime.now().isoformat(timespec="seconds"),
                                "slot": slot_meta,
                                "run_id": row["run_id"],
                                "limit": asdict(limit_info),
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                ok_wait = cs.wait_for_limit_reset(
                    limit_info,
                    pending_slot=slot_meta,
                    buffer_sec=args.limit_buffer_sec,
                    poll_sec=args.limit_poll_sec,
                    max_wait_hours=args.max_wait_hours,
                    allow_long_wait=args.allow_long_wait,
                    probe_fn=lambda: None,
                )
                if not ok_wait:
                    return cs.LIMIT_EXIT_CODE
                continue

            with RUNS_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            g = row.get("grade") or {}
            print(
                f"완료: {task_id} {MODE_LABEL[mode]} rep={rep} | 유효={'O' if row.get('valid') else 'X'} "
                f"| 성공={'O' if row.get('success') else 'X'} ({g.get('score', 0)}/6) | 시간={row.get('seconds', 0)}s "
                f"| 턴={row.get('turns', 0)} | 도구={row.get('tool_calls', 0)} | 이미지={row.get('images', 0)} "
                f"| 입력={row.get('input_total', 0):,} | 비용=${row.get('cost', 0):.3f} "
                f"| 위반={row.get('violations') or '-'} | 오류={row.get('error') or '-'}",
                flush=True,
            )
            idx += 1

        print("\n" + format_abc_table(cs.load_runs(RUNS_LOG), args.tasks, include_trials=args.trial), flush=True)
        return 0
    finally:
        http_srv.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description="Claude Code 3파전(내장 CU vs cua-driver vs CUOP) 비교 하네스")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="A/B/C 교차 실행")
    p_run.add_argument("--tasks", nargs="+", choices=list(cs.SCENARIOS.keys()), default=["s3"])
    p_run.add_argument("--modes", nargs="+", choices=list(MODES), default=list(MODES))
    p_run.add_argument("--repeat", type=int, default=3)
    p_run.add_argument("--max-wait-hours", type=float, default=6.0)
    p_run.add_argument("--limit-buffer-sec", type=int, default=60)
    p_run.add_argument("--limit-poll-sec", type=int, default=300)
    p_run.add_argument("--allow-long-wait", action="store_true")
    p_run.add_argument("--trial", action="store_true")

    p_tbl = sub.add_parser("table", help="A/B/C 비교표 출력")
    p_tbl.add_argument("--tasks", nargs="+", choices=list(cs.SCENARIOS.keys()), default=list(cs.SCENARIOS.keys()))
    p_tbl.add_argument("--include-trials", action="store_true")

    p_stat = sub.add_parser("status", help="진행 현황")
    p_stat.add_argument("--repeat", type=int, default=3)

    args = parser.parse_args()
    if args.cmd == "run":
        return run_batch(args)
    if args.cmd == "table":
        print(format_abc_table(cs.load_runs(RUNS_LOG), args.tasks, include_trials=args.include_trials))
        return 0
    if args.cmd == "status":
        done = cs.completed_slots(cs.load_runs(RUNS_LOG))
        for tid, spec in cs.SCENARIOS.items():
            counts = " · ".join(
                f"{m}:{sum(1 for t, r, x in done if t == tid and x == m and r <= args.repeat)}/{args.repeat}"
                for m in MODES
            )
            print(f"{tid} ({spec.title}): {counts}")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
