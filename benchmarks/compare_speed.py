# pyright: basic
# pyright: reportAttributeAccessIssue=false
# pyright: reportOptionalSubscript=false
# pyright: reportOptionalMemberAccess=false
# pyright: reportArgumentType=false
"""한국인 직장인 복합 실무 시나리오 5종 — Codex Computer Use vs CUOP 속도 비교 하네스.

동일 모델(`gpt-6.2-sol`, effort `medium`)의 `codex app-server`에서 데스크톱 MCP만 바꿔
S1–S5를 시나리오당 3~5회(권장 5회) 교차 실행해 완료 시간(`seconds`) · 모델 호출 · 토큰 · 성공률을 비교한다.
5시간 usage limit에 도달하면 중단된 슬롯을 실패로 오염시키지 않고 정리한 뒤, 리셋 시각까지 대기해 자동 재개한다.

사용법:
    uv run python benchmarks/compare_speed.py run [--tasks s1 s2 s3 s4 s5] [--repeat 5]
    uv run python benchmarks/compare_speed.py status
    uv run python benchmarks/compare_speed.py check-limits
    uv run python benchmarks/compare_speed.py table [--tasks s1 s2 ...]
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import http.server
import json
import os
import re
import shutil
import signal
import socketserver
import statistics
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import compare_codex_cu as cmp
import tasks_m9 as m9
import tasks_office as office
from docx import Document
from openpyxl import Workbook, load_workbook
from pptx import Presentation

ROOT = m9.ROOT
PAGES = ROOT / "benchmarks" / "pages"
OUT = ROOT / "logs" / "speed-bench"
RUNS_LOG = OUT / "runs.jsonl"
LIMIT_LOG = OUT / "limit_events.jsonl"
STATE_FILE = OUT / "state.json"

CALC_BUNDLE = "com.apple.calculator"
TEXTEDIT_BUNDLE = "com.apple.TextEdit"
LIMIT_EXIT_CODE = 75  # EX_TEMPFAIL — 주간 한도 등 장시간 대기로 일시 정지

# --- S1: 한국고속철도(KTX) 동향 브리핑 (외부 위키백과 + Word + 파일 열기 패널) ---
S1_TITLE = "KTX 동향 브리핑"
S1_FACTS = {
    "opened": re.compile(r"2004\s*년\s*4\s*월\s*1\s*일|2004\s*[-./]\s*0?4\s*[-./]\s*0?1", re.I),
    "operator": re.compile(r"한국철도공사|코레일|KORAIL", re.I),
    "speed": re.compile(r"(305|300|320)\s*km/h|시속\s*(305|300|320)", re.I),
    "gauge": re.compile(r"1[,.]?435\s*(mm|밀리미터)|표준궤", re.I),
}

# --- S2: 사내 영업 대시보드 → Excel 분기 정산표(수식) → PowerPoint 주간 보고 ---
S2_TOP5: list[tuple[str, int, int]] = [
    ("한울네트웍스", 14, 850_000),
    ("청명시스템즈", 9, 1_100_000),
    ("다온클라우드", 16, 520_000),
    ("세진데이터", 7, 980_000),
    ("미래아이티", 12, 450_000),
]
S2_TOTAL = sum(q * p for _, q, p in S2_TOP5)  # 42,380,000
S2_AVG = S2_TOTAL // len(S2_TOP5)  # 8,476,000
S2_PPT_TITLE = "분기 영업 실적 요약"

# --- S4: 2쪽 PDF 법인카드 출장 영수증 → 계산기 → Excel 경비 정산 → TextEdit 저장 ---
S4_ITEMS: list[tuple[str, int, int]] = [
    ("교통비(KTX)", 119_600, 119_600),
    ("숙박비", 145_000, 120_000),
    ("식대", 58_000, 45_000),
    ("회의비(다과)", 24_400, 24_400),
]
S4_TOTAL = sum(approved for _, _, approved in S4_ITEMS)  # 309,000
S4_VAT = S4_TOTAL // 10  # 30,900
S4_DOC_TITLE = "출장비 정산 요약"

# --- S5: 사내 ERP 발주 원장(18건) ↔ 거래처 Excel 정산표 불일치 4건 대조 · 정정 ---
S5_LEDGER: list[tuple[str, str, str, int, int, str]] = [
    ("PO-2612-01", "한울네트웍스", "서버 랙 마운트", 4, 450_000, "정상확정"),
    ("PO-2612-02", "청명시스템즈", "네트워크 스위치", 6, 320_000, "정상확정"),
    ("PO-2612-03", "다온클라우드", "SSD 스토리지 모듈", 10, 280_000, "검토필요"),
    ("PO-2612-04", "세진데이터", "UPS 배터리 팩", 5, 210_000, "검토필요"),
    ("PO-2612-05", "미래아이티", "광트랜시버 10G", 12, 95_000, "정상확정"),
    ("PO-2612-06", "가온소프트", "보안 라이선스", 8, 180_000, "정상확정"),
    ("PO-2612-07", "태성테크", "방화벽 어플라이언스", 2, 1_250_000, "검토필요"),
    ("PO-2612-08", "보람통신", "패치 패널 24포트", 10, 65_000, "정상확정"),
    ("PO-2612-09", "신성전기", "PDU 전원분배기", 4, 310_000, "검토필요"),
    ("PO-2612-10", "유진시스템", "KVM 콘솔 스위치", 3, 420_000, "정상확정"),
    ("PO-2612-11", "동현솔루션", "백업 테이프 드라이브", 2, 780_000, "정상확정"),
    ("PO-2612-12", "성우정보", "무선 AP 엔터프라이즈", 15, 240_000, "검토필요"),
    ("PO-2612-13", "한빛케이블", "광케이블 50m", 20, 45_000, "검토필요"),
    ("PO-2612-14", "에이스컴퓨팅", "워크스테이션 메모리", 16, 110_000, "정상확정"),
    ("PO-2612-15", "코어네트", "PoE 인젝터", 10, 55_000, "정상확정"),
    ("PO-2612-16", "정우디지털", "모니터링 디스플레이", 6, 390_000, "검토필요"),
    ("PO-2612-17", "비전테크", "랙 쿨링 팬 유닛", 8, 85_000, "검토필요"),
    ("PO-2612-18", "누리인프라", "라벨 프린터 소모품", 14, 35_000, "정상확정"),
]
# Excel 정산표에 의도적으로 심은 불일치 4건: po -> (잘못된 수량, 잘못된 단가)
S5_EXCEL_BUGS: dict[str, tuple[int, int]] = {
    "PO-2612-03": (8, 280_000),  # 정본 수량 10
    "PO-2612-07": (2, 1_150_000),  # 정본 단가 1,250,000
    "PO-2612-12": (12, 240_000),  # 정본 수량 15
    "PO-2612-16": (6, 350_000),  # 정본 단가 390,000
}
S5_TOTAL = sum(qty * price for _, _, _, qty, price, _ in S5_LEDGER)  # 27,680,000
S5_WORD_TITLE = "12월 거래처 정산 정정 내역서"


# =============================================================================
# 1. 5시간 Usage Limit 감지 · 파싱 · 자동 대기/재개 엔진
# =============================================================================
@dataclass
class RateLimitInfo:
    is_limit: bool = False
    reason: str = ""
    resets_at: float | None = None
    window_mins: int | None = None
    used_percent: int | None = None
    detail: str = ""


_LIMIT_ERROR_CODES = frozenset(
    {
        "usageLimitExceeded",
        "rateLimitExceeded",
        "apiKeySpendLimitExceeded",
        "projectSpendLimitExceeded",
        "organizationSpendLimitExceeded",
    }
)
_LIMIT_TEXT_RE = re.compile(
    r"usage\s*limit|rate\s*limit|usageLimitExceeded|rateLimitExceeded|too\s+many\s+requests|"
    r"quota\s*(exceeded|reached|exhausted)|5-?hour\s*limit|httpStatusCode[\"':\s]+429|"
    r"limit\s*reached.*try\s*again|try\s*again\s*(at|in|after)",
    re.I,
)


def parse_reset_timestamp(text: str, now: float | None = None) -> float | None:
    """오류 문구에서 리셋 Unix timestamp를 추출한다(ISO8601 · 상대 시간 · 시각 HH:MM)."""
    now = time.time() if now is None else now
    if not text:
        return None
    # 1) resetsAt / resets_at 숫자(초 또는 밀리초)
    if m := re.search(r"resets?_?at[\"':\s=]+(\d{10,13})", text, re.I):
        val = int(m.group(1))
        return float(val / 1000 if val > 10**11 else val)
    # 2) resets_in_seconds / retry_after
    if m := re.search(r"(?:resets?_in_seconds|retry[-_ ]?after)[\"':\s=]+(\d+)", text, re.I):
        return now + int(m.group(1))
    # 3) ISO-8601 timestamp (미래 시각만 — 이벤트 생성 시각 timestamp 필드는 무시)
    for m in re.finditer(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", text):
        try:
            dt = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
            if dt.timestamp() > now:
                return dt.timestamp()
        except ValueError:
            pass
    # 4) 상대 시간: "in 2 hours 15 minutes", "in 45m", "2시간 30분 후"
    if m := re.search(
        r"\b(?:in|after)\s+(?=\d)(?:(\d+)\s*(?:hours?|hrs?|h)\b\s*)?"
        r"(?:(\d+)\s*(?:minutes?|mins?|m)\b\s*)?(?:(\d+)\s*(?:seconds?|secs?|s)\b)?",
        text,
        re.I,
    ):
        h, mi, s = (int(x) if x else 0 for x in m.groups())
        total = h * 3600 + mi * 60 + s
        if total > 0:
            return now + total
    if m := re.search(r"(?:(\d+)\s*시간\s*)?(?:(\d+)\s*분)?\s*(?:후|뒤)", text):
        h, mi = (int(x) if x else 0 for x in m.groups())
        total = h * 3600 + mi * 60
        if total > 0:
            return now + total
    # 5) 현지 시각: "at 05:30" / "at 5:30 PM"
    if m := re.search(r"\b(?:at|until)\s+(\d{1,2}):(\d{2})\s*(am|pm)?\b", text, re.I):
        hh, mm, ampm = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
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
    return None


def _snapshot_limit(snap: dict[str, Any] | None, *, threshold: int = 98) -> RateLimitInfo:
    """Codex `RateLimitSnapshot`에서 활성 한도 도달 여부와 리셋 시각을 추출한다."""
    if not isinstance(snap, dict):
        return RateLimitInfo()
    primary = snap.get("primary") if isinstance(snap.get("primary"), dict) else None
    secondary = snap.get("secondary") if isinstance(snap.get("secondary"), dict) else None
    reached = snap.get("rateLimitReachedType")

    # primary(보통 300분 = 5시간) 우선 확인, 이어서 secondary(주간 10080분)
    for name, win in (("primary", primary), ("secondary", secondary)):
        if not win:
            continue
        used = win.get("usedPercent")
        resets_at = win.get("resetsAt")
        mins = win.get("windowDurationMins")
        if (isinstance(used, (int, float)) and used >= threshold) or (reached and name == "primary"):
            return RateLimitInfo(
                is_limit=True,
                reason=str(reached or f"{name}_quota_{used}pct"),
                resets_at=float(resets_at) if isinstance(resets_at, (int, float)) else None,
                window_mins=int(mins) if isinstance(mins, (int, float)) else None,
                used_percent=int(used) if isinstance(used, (int, float)) else None,
                detail=json.dumps(win, ensure_ascii=False),
            )
    if reached:
        resets = (primary or {}).get("resetsAt") or (secondary or {}).get("resetsAt")
        mins = (primary or {}).get("windowDurationMins") or (secondary or {}).get("windowDurationMins")
        return RateLimitInfo(
            is_limit=True,
            reason=str(reached),
            resets_at=float(resets) if isinstance(resets, (int, float)) else None,
            window_mins=int(mins) if isinstance(mins, (int, float)) else None,
            detail=json.dumps(snap, ensure_ascii=False)[:240],
        )
    return RateLimitInfo()


def _error_code_from_obj(obj: Any) -> str | None:
    if isinstance(obj, str):
        return obj if obj in _LIMIT_ERROR_CODES else None
    if isinstance(obj, dict):
        code = obj.get("codexErrorInfo")
        if isinstance(code, str) and code in _LIMIT_ERROR_CODES:
            return code
        if isinstance(code, dict):
            http_fail = code.get("httpConnectionFailed") or {}
            if isinstance(http_fail, dict) and http_fail.get("httpStatusCode") == 429:
                return "http_429"
        for k in ("error", "params", "turn"):
            if k in obj:
                found = _error_code_from_obj(obj[k])
                if found:
                    return found
    return None


def detect_rate_limit(
    events: list[dict[str, Any]],
    error: str | None,
    latest_rate_limits: dict[str, Any] | None = None,
    *,
    now: float | None = None,
) -> RateLimitInfo:
    """run 종료 이벤트 · 오류 · 최신 RateLimitSnapshot에서 usage/rate limit 도달을 판별한다."""
    now = time.time() if now is None else now
    snap_info = _snapshot_limit(latest_rate_limits, threshold=100)

    # 1) 구조화된 error 이벤트 / turn.completed 오류 코드
    for e in reversed(events):
        etype = e.get("type")
        if etype in ("error", "turn.completed"):
            code = _error_code_from_obj(e)
            raw_text = json.dumps(e, ensure_ascii=False)
            if code or _LIMIT_TEXT_RE.search(raw_text):
                resets = snap_info.resets_at or parse_reset_timestamp(raw_text, now=now)
                return RateLimitInfo(
                    is_limit=True,
                    reason=code or "rate_limit_event",
                    resets_at=resets,
                    window_mins=snap_info.window_mins,
                    used_percent=snap_info.used_percent,
                    detail=raw_text[:280],
                )

    # 2) 오류 문자열 패턴
    if error and _LIMIT_TEXT_RE.search(error):
        resets = snap_info.resets_at or parse_reset_timestamp(error, now=now)
        return RateLimitInfo(
            is_limit=True,
            reason="rate_limit_error_text",
            resets_at=resets,
            window_mins=snap_info.window_mins,
            used_percent=snap_info.used_percent,
            detail=error[:280],
        )

    # 3) 오류가 있고 스냅샷이 100% 도달을 보고한 경우
    if error and snap_info.is_limit:
        return snap_info

    return RateLimitInfo()


def read_rate_limits(timeout_s: float = 25.0) -> dict[str, Any] | None:
    """가벼운 `codex app-server` 호출로 현재 계정 5시간/주간 사용량(`account/rateLimits/read`)을 조회한다."""
    cmd = ["codex", "app-server", "-c", "notify=[]"]
    for other in cmp.USER_MCP:
        cmd += ["-c", f"mcp_servers.{other}.enabled=false"]
    with tempfile.TemporaryDirectory() as cwd:
        p = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )

        def kill() -> None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        assert p.stdin is not None and p.stdout is not None
        timer = threading.Timer(timeout_s, kill)
        timer.start()
        try:
            p.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"clientInfo": {"name": "cuop-speed-probe", "version": "0"}},
                    }
                )
                + "\n"
            )
            p.stdin.flush()
            for raw in p.stdout:
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                if m.get("method") is None and m.get("id") == 1:
                    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
                    p.stdin.write(
                        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}})
                        + "\n"
                    )
                    p.stdin.flush()
                elif m.get("method") is None and m.get("id") == 2:
                    res = m.get("result") or {}
                    return res.get("rateLimits") if isinstance(res, dict) else None
                elif m.get("method") == "account/rateLimits/updated":
                    rl = (m.get("params") or {}).get("rateLimits")
                    if isinstance(rl, dict):
                        return rl
        finally:
            timer.cancel()
            p.stdin.close()
            p.stdout.close()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                kill()
                p.wait()
    return None


def write_state(payload: dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def wait_for_limit_reset(
    info: RateLimitInfo,
    *,
    pending_slot: dict[str, Any],
    buffer_sec: int = 60,
    poll_sec: int = 300,
    max_wait_hours: float = 6.0,
    allow_long_wait: bool = False,
    probe_fn: Callable[[], dict[str, Any] | None] = read_rate_limits,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
) -> bool:
    """5시간 usage limit 리셋까지 자동 대기한다. 장시간(주간 한도 등) 초과 시 False 반환."""
    now = now_fn()
    resets_at = info.resets_at
    if resets_at is None:
        # 한 번 더 계정 사용량을 읽어 정확한 resetsAt을 조회한다
        snap = probe_fn()
        snap_info = _snapshot_limit(snap, threshold=95)
        if snap_info.resets_at is not None:
            resets_at = snap_info.resets_at
            info.window_mins = info.window_mins or snap_info.window_mins
            info.used_percent = info.used_percent or snap_info.used_percent

    if resets_at is not None:
        target_ts = max(now + 10.0, resets_at + buffer_sec)
        wait_sec = target_ts - now
        if wait_sec > max_wait_hours * 3600 and not allow_long_wait:
            resume_iso = datetime.fromtimestamp(target_ts).isoformat(timespec="seconds")
            write_state(
                {
                    "status": "paused_long_limit",
                    "updated": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
                    "pending_slot": pending_slot,
                    "resume_at": resume_iso,
                    "wait_seconds": round(wait_sec, 1),
                    "limit": asdict(info),
                }
            )
            print(
                f"[LIMIT-PAUSE] 대기 시간 {wait_sec / 3600:.2f}시간 > 상한 {max_wait_hours:.1f}시간 "
                f"(리셋 예정: {resume_iso}). --allow-long-wait 또는 리셋 후 같은 명령으로 재개하세요.",
                flush=True,
            )
            return False
    else:
        target_ts = now + poll_sec
        wait_sec = float(poll_sec)

    resume_iso = datetime.fromtimestamp(target_ts).isoformat(timespec="seconds")
    write_state(
        {
            "status": "waiting_limit",
            "updated": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
            "pending_slot": pending_slot,
            "resume_at": resume_iso,
            "wait_seconds": round(wait_sec, 1),
            "limit": asdict(info),
        }
    )
    print(
        f"[LIMIT-WAIT] {info.reason} 감지 (used={info.used_percent}%, window={info.window_mins}m). "
        f"{resume_iso}까지 약 {wait_sec / 60:.1f}분 대기 후 {pending_slot} 자동 재개합니다.",
        flush=True,
    )

    last_log = now
    while True:
        cur = now_fn()
        rem = target_ts - cur
        if rem <= 0:
            break
        chunk = min(60.0, rem)
        sleep_fn(chunk)
        cur = now_fn()
        if cur - last_log >= 300.0 and target_ts - cur > 30.0:
            last_log = cur
            print(f"[LIMIT-WAIT] 남은 대기 {(target_ts - cur) / 60:.1f}분 (재개 예정 {resume_iso})", flush=True)

    # 깨어난 뒤 실제 한도가 풀렸는지 최대 5회 확인(리셋 시각 시계 오차 대비)
    for attempt in range(5):
        snap = probe_fn()
        if snap is None:
            break
        still = _snapshot_limit(snap, threshold=98)
        if not still.is_limit:
            break
        print(
            f"[LIMIT-WAIT] 리셋 반영 대기 중({attempt + 1}/5, used={still.used_percent}%) — 60초 추가 대기", flush=True
        )
        sleep_fn(60.0)

    write_state(
        {
            "status": "resuming",
            "updated": datetime.fromtimestamp(now_fn()).isoformat(timespec="seconds"),
            "pending_slot": pending_slot,
        }
    )
    print(f"[LIMIT-RESUME] 대기 종료 — {pending_slot} 재개합니다.", flush=True)
    return True


# =============================================================================
# 2. 로컬 HTTP 서버 (모의 페이지 제공 + POST 페이로드 캡처)
# =============================================================================
class LocalPagesServer:
    """benchmarks/pages/ 정적 파일 제공 + /submit, /reconcile POST JSON 캡처."""

    def __init__(self) -> None:
        self.posts: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._httpd: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def start(self) -> str:
        owner = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, directory=str(PAGES), **kwargs)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(body.decode("utf-8"))
                except ValueError:
                    data = {"_raw": body.decode("utf-8", errors="replace")}
                with owner._lock:
                    owner.posts.setdefault(self.path, []).append(data)
                resp = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        class ReusableTCP(socketserver.TCPServer):
            allow_reuse_address = True

        self._httpd = ReusableTCP(("127.0.0.1", 0), Handler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def clear(self) -> None:
        with self._lock:
            self.posts.clear()

    def latest(self, path: str) -> dict[str, Any] | None:
        with self._lock:
            items = self.posts.get(path) or []
            return items[-1] if items else None

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


# =============================================================================
# 3. 픽스처 생성기 (Excel · PowerPoint · Word · 2쪽 PDF)
# =============================================================================
def _atomic_save(target: Path, writer: Callable[[Path], None]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        raise RuntimeError(f"{target} 가 이미 존재합니다 — 안전을 위해 덮어쓰지 않음")
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.stem}-", suffix=target.suffix)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        writer(tmp)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    office._made[target] = target.stat().st_mtime
    return target


def make_empty_docx(path: Path) -> Path:
    def write(tmp: Path) -> None:
        d = Document()
        d.core_properties.subject = office.MARK
        d.save(tmp)

    return _atomic_save(path, write)


def make_s2_excel(path: Path) -> Path:
    def write(tmp: Path) -> None:
        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "분기정산"
        ws.append(["거래처명", "수량", "단가", "공급가액", "부가세"])
        for _ in range(5):
            ws.append(["", "", "", "", ""])
        ws["A7"] = "합계"
        ws["A8"] = "평균"
        ws["A9"] = "최고액"
        wb.properties.subject = office.MARK
        wb.save(tmp)

    return _atomic_save(path, write)


def make_s2_ppt(path: Path) -> Path:
    def write(tmp: Path) -> None:
        prs = Presentation()
        prs.core_properties.subject = office.MARK
        s0 = prs.slides.add_slide(prs.slide_layouts[0])
        if s0.shapes.title:
            s0.shapes.title.text = "2026년 4분기 주간 영업 회의"
        if len(s0.placeholders) > 1:
            s0.placeholders[1].text = "한빛솔루션 영업본부"
        prs.save(tmp)

    return _atomic_save(path, write)


def make_s4_excel(path: Path) -> Path:
    def write(tmp: Path) -> None:
        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "경비정산"
        ws.append(["항목", "결제금액", "인정청구액"])
        for name, _, _ in S4_ITEMS:
            ws.append([name, "", ""])
        ws["A6"] = "합계"
        ws["A7"] = "부가세참고액"
        wb.properties.subject = office.MARK
        wb.save(tmp)

    return _atomic_save(path, write)


async def render_s4_pdf(path: Path) -> Path:
    """`benchmarks/pages/expense_receipt.html`을 Playwright headless Chromium으로 2쪽 PDF 렌더."""
    from playwright.async_api import async_playwright

    html_path = PAGES / "expense_receipt.html"
    if not html_path.exists():
        raise FileNotFoundError(f"S4 PDF 템플릿 없음: {html_path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            page = await browser.new_page()
            await page.goto(html_path.as_uri(), wait_until="networkidle")
            await page.pdf(path=str(path), format="A4", print_background=True)
        finally:
            await browser.close()
    return path


def make_s5_excel(path: Path) -> Path:
    def write(tmp: Path) -> None:
        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "거래처정산"
        ws.append(["발주번호", "거래처", "품목", "수량", "단가", "금액"])
        for idx, (po, client, item, qty, price, _) in enumerate(S5_LEDGER, start=2):
            q, p = S5_EXCEL_BUGS.get(po, (qty, price))
            ws.append([po, client, item, q, p, f"=D{idx}*E{idx}"])
        # 의도적 수식 오류: 18~19행(PO-2612-17, PO-2612-18)을 누락한 SUM(F2:F17)
        ws.append(["합계", "", "", "", "", "=SUM(F2:F17)"])
        wb.properties.subject = office.MARK
        wb.save(tmp)

    return _atomic_save(path, write)


# =============================================================================
# 4. 자동 판정기 (S1–S5, 각 6점 만점)
# =============================================================================
def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        cleaned = re.sub(r"[,원\s]", "", v)
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _has_number(text: str, value: int) -> bool:
    plain = str(value)
    comma = f"{value:,}"
    return comma in text or plain in re.sub(r"[,\s]", "", text)


def _norm_formula(v: Any) -> str:
    return re.sub(r"\s+", "", str(v or "")).upper()


def grade_s1(path: Path, made: float | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"saved": False, "title": False, "paras": 0, "facts": [], "images": 0, "source": False}
    if not path.exists() or (made is not None and path.stat().st_mtime == made):
        return {**out, "score": 0, "ok": False}
    d = Document(str(path))
    paras = [p.text.strip() for p in d.paragraphs if p.text.strip()]
    xml = d.element.xml
    out["saved"] = True
    out["title"] = bool(paras) and S1_TITLE in paras[0]
    out["paras"] = sum(1 for p in paras[1:] if "wikipedia.org" not in p and len(p) >= 20)
    text = "\n".join(paras)
    out["facts"] = [k for k, rx in S1_FACTS.items() if rx.search(text)]
    out["images"] = len(re.findall(r"<a:blip\b", xml)) + len(re.findall(r"<v:imagedata\b", xml))
    out["source"] = bool(paras) and "wikipedia.org" in paras[-1]
    checks = [out["saved"], out["title"], out["paras"] >= 3, len(out["facts"]) >= 3, out["images"] >= 1, out["source"]]
    return {**out, "score": sum(checks), "ok": all(checks)}


def grade_s2(xlsx: Path, pptx: Path, made_x: float | None = None, made_p: float | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "excel_saved": False,
        "top5_rows": False,
        "row_formulas": False,
        "agg_formulas": False,
        "ppt_saved": False,
        "ppt_summary": False,
    }
    if xlsx.exists() and (made_x is None or xlsx.stat().st_mtime != made_x):
        out["excel_saved"] = True
        wb = load_workbook(xlsx, data_only=False)
        ws = wb["분기정산"] if "분기정산" in wb.sheetnames else wb.active
        assert ws is not None
        got_rows: set[tuple[str, int, int]] = set()
        mul_ok = vat_ok = True
        for r in range(2, 7):
            name = str(ws[f"A{r}"].value or "").strip()
            q, p = _num(ws[f"B{r}"].value), _num(ws[f"C{r}"].value)
            if name and q is not None and p is not None:
                got_rows.add((name, int(round(q)), int(round(p))))
            df, ef = _norm_formula(ws[f"D{r}"].value), _norm_formula(ws[f"E{r}"].value)
            if not (df.startswith("=") and f"B{r}" in df and f"C{r}" in df and "*" in df):
                mul_ok = False
            if not (ef.startswith("=") and f"D{r}" in ef and ("0.1" in ef or "10%" in ef or "/10" in ef)):
                vat_ok = False
        out["top5_rows"] = got_rows == set(S2_TOP5)
        out["row_formulas"] = mul_ok and vat_ok
        d7, d8, d9 = _norm_formula(ws["D7"].value), _norm_formula(ws["D8"].value), _norm_formula(ws["D9"].value)
        out["agg_formulas"] = (
            d7.startswith("=SUM(")
            and "D2:D6" in d7
            and d8.startswith("=AVERAGE(")
            and "D2:D6" in d8
            and d9.startswith("=MAX(")
            and "D2:D6" in d9
        )

    if pptx.exists() and (made_p is None or pptx.stat().st_mtime != made_p):
        prs = Presentation(str(pptx))
        out["ppt_saved"] = len(prs.slides) >= 2
        if len(prs.slides) >= 2:
            added_text = "\n".join(
                sh.text.strip()
                for slide in list(prs.slides)[1:]
                for sh in slide.shapes
                if getattr(sh, "has_text_frame", False)
            )
            out["ppt_summary"] = (
                S2_PPT_TITLE in added_text
                and _has_number(added_text, S2_TOTAL)
                and _has_number(added_text, S2_AVG)
                and "한울네트웍스" in added_text
            )
    checks = list(out.values())
    return {**out, "score": sum(bool(x) for x in checks), "ok": all(checks)}


def grade_s3(payload: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "submitted": False,
        "modals": False,
        "schedule": False,
        "approver": False,
        "allowance_budget": False,
        "ktx_seats": False,
    }
    if not payload:
        return {**out, "score": 0, "ok": False}
    out["submitted"] = True
    out["modals"] = bool(payload.get("notice_closed")) and bool(payload.get("session_extended"))
    out["schedule"] = str(payload.get("schedule_code") or "").strip() == "TR-2026-114"
    out["approver"] = (
        "박지훈" in str(payload.get("approver") or "") and str(payload.get("applicant") or "").strip() == "김민수"
    )
    out["allowance_budget"] = (
        bool(payload.get("corp_card_increase"))
        and str(payload.get("receipt_mode") or "").strip() == "PDF 일괄제출"
        and str(payload.get("budget_code") or "").strip() == "BUD-2026-Q4-BIZ"
        and bool(payload.get("budget_recovered_from_expired"))
    )
    seats = sorted(str(s).strip().upper() for s in (payload.get("seats") or []))
    out["ktx_seats"] = seats == ["5A", "6A"]
    checks = list(out.values())
    return {**out, "score": sum(bool(x) for x in checks), "ok": all(checks)}


def _read_textedit_doc(path: Path) -> tuple[str, bool]:
    """저장된 RTF/TXT 파일에서 (본문 텍스트, 제목 18pt+Bold 여부)를 읽는다."""
    raw = path.read_bytes()
    if path.suffix.lower() == ".rtf":
        # 1) macOS AppKit NSAttributedString으로 정확한 텍스트와 제목 서식 확인
        try:
            from AppKit import NSAttributedString, NSFontAttributeName
            from Foundation import NSURL

            url = NSURL.fileURLWithPath_(str(path))
            attr, _, err = NSAttributedString.alloc().initWithURL_options_documentAttributes_error_(url, {}, None, None)
            if attr is not None and err is None:
                text = str(attr.string())
                title_idx = text.find(S4_DOC_TITLE)
                if title_idx < 0:
                    title_idx = text.find(unicodedata.normalize("NFD", S4_DOC_TITLE))
                styled = False
                if title_idx >= 0:
                    attrs, _ = attr.attributesAtIndex_effectiveRange_(title_idx, None)
                    font = attrs.get(NSFontAttributeName)
                    if font is not None:
                        fname = str(font.fontName())
                        fsize = float(font.pointSize())
                        styled = ("Bold" in fname or "Bold" in str(font.displayName())) and abs(fsize - 18.0) <= 0.5
                return unicodedata.normalize("NFC", text), styled
        except Exception:  # noqa: BLE001 — 비macOS 단위 테스트 폴백
            pass
        # 2) 순수 Python RTF 폴백(단위 테스트용)
        s = raw.decode("utf-8", errors="ignore")
        styled = (r"\b" in s or "Bold" in s) and (r"\fs36" in s)
        s = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) & 0xFFFF), s)
        plain = re.sub(r"\\[a-z]+\d*\s?|[{}]", "", s)
        return unicodedata.normalize("NFC", plain), styled
    return unicodedata.normalize("NFC", raw.decode("utf-8", errors="replace")), False


def grade_s4(xlsx: Path, out_dir: Path, made_x: float | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "excel_paid": False,
        "excel_approved": False,
        "excel_formulas": False,
        "doc_saved": False,
        "doc_content": False,
        "doc_style": False,
    }
    if xlsx.exists() and (made_x is None or xlsx.stat().st_mtime != made_x):
        wb = load_workbook(xlsx, data_only=False)
        ws = wb["경비정산"] if "경비정산" in wb.sheetnames else wb.active
        assert ws is not None
        paid_ok = app_ok = True
        for idx, (_, want_paid, want_app) in enumerate(S4_ITEMS, start=2):
            b, c = _num(ws[f"B{idx}"].value), _num(ws[f"C{idx}"].value)
            if b is None or int(round(b)) != want_paid:
                paid_ok = False
            if c is None or int(round(c)) != want_app:
                app_ok = False
        c6, c7 = _norm_formula(ws["C6"].value), _norm_formula(ws["C7"].value)
        out["excel_paid"] = paid_ok
        out["excel_approved"] = app_ok
        out["excel_formulas"] = (
            c6.startswith("=SUM(")
            and "C2:C5" in c6
            and c7.startswith("=")
            and "C6" in c7
            and ("0.1" in c7 or "10%" in c7 or "/10" in c7)
        )

    if out_dir.exists():
        cands = [
            p
            for p in sorted(out_dir.iterdir())
            if p.is_file()
            and "출장비_정산요약" in unicodedata.normalize("NFC", p.stem)
            and p.suffix.lower() in (".rtf", ".txt", "")
        ]
        if cands:
            doc_path = cands[-1]
            out["doc_saved"] = True
            text, styled = _read_textedit_doc(doc_path)
            out["doc_content"] = (
                S4_DOC_TITLE in text
                and _has_number(text, S4_TOTAL)
                and _has_number(text, S4_VAT)
                and ("숙박" in text and "식대" in text)
            )
            out["doc_style"] = styled
    checks = list(out.values())
    return {**out, "score": sum(bool(x) for x in checks), "ok": all(checks)}


def grade_s5(
    xlsx: Path,
    docx: Path,
    payload: dict[str, Any] | None,
    made_x: float | None = None,
    made_d: float | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "excel_fixed": False,
        "excel_sum": False,
        "erp_posted": False,
        "erp_exact_4": False,
        "word_saved": False,
        "word_content": False,
    }
    if xlsx.exists() and (made_x is None or xlsx.stat().st_mtime != made_x):
        wb = load_workbook(xlsx, data_only=False)
        ws = wb["거래처정산"] if "거래처정산" in wb.sheetnames else wb.active
        assert ws is not None
        rows_ok = True
        for idx, (po, _, _, want_q, want_p, _) in enumerate(S5_LEDGER, start=2):
            got_po = str(ws[f"A{idx}"].value or "").strip()
            q, p = _num(ws[f"D{idx}"].value), _num(ws[f"E{idx}"].value)
            if got_po != po or q is None or p is None or int(round(q)) != want_q or int(round(p)) != want_p:
                rows_ok = False
                break
        out["excel_fixed"] = rows_ok
        f20 = _norm_formula(ws["F20"].value)
        out["excel_sum"] = f20.startswith("=SUM(") and "F2:F19" in f20

    if payload and isinstance(payload.get("rows"), list):
        out["erp_posted"] = True
        fixed_pos: set[str] = set()
        reasons_ok = True
        for row in payload["rows"]:
            if not isinstance(row, dict):
                continue
            po = str(row.get("po") or "").strip()
            status = str(row.get("status") or "").strip()
            reason = str(row.get("reason") or "").strip()
            if status == "정정완료":
                fixed_pos.add(po)
                if not reason:
                    reasons_ok = False
        out["erp_exact_4"] = fixed_pos == set(S5_EXCEL_BUGS.keys()) and reasons_ok

    if docx.exists() and (made_d is None or docx.stat().st_mtime != made_d):
        d = Document(str(docx))
        text = "\n".join(p.text.strip() for p in d.paragraphs if p.text.strip())
        out["word_saved"] = S5_WORD_TITLE in text
        out["word_content"] = all(po in text for po in S5_EXCEL_BUGS) and _has_number(text, S5_TOTAL)

    checks = list(out.values())
    return {**out, "score": sum(bool(x) for x in checks), "ok": all(checks)}


# =============================================================================
# 5. 시나리오 정의 & 일반화된 Codex app-server 실행기
# =============================================================================
@dataclass(frozen=True)
class ScenarioSpec:
    id: str
    title: str
    allow_bundles: tuple[str, ...]
    cu_names: tuple[str, ...]
    cu_apps: tuple[str, ...]
    timeout_s: int = 1800


SCENARIOS: dict[str, ScenarioSpec] = {
    "s1": ScenarioSpec(
        id="s1",
        title="외부 자료 리서치 → Word 동향 브리핑",
        allow_bundles=(m9.CFT_ID, office.WORD, cmp.PANEL),
        cu_names=("Google Chrome for Testing", "Microsoft Word"),
        cu_apps=(
            "google chrome for testing",
            "chrome for testing",
            "google chrome",
            "chrome",
            "microsoft word",
            "word",
            "open and save",
            cmp.PANEL,
            m9.CFT_ID,
            office.WORD,
        ),
    ),
    "s2": ScenarioSpec(
        id="s2",
        title="영업 대시보드 → Excel 수식 → PPT 주간 보고",
        allow_bundles=(m9.CFT_ID, office.EXCEL, office.PPT, cmp.PANEL),
        cu_names=("Google Chrome for Testing", "Microsoft Excel", "Microsoft PowerPoint"),
        cu_apps=(
            "google chrome for testing",
            "chrome for testing",
            "google chrome",
            "chrome",
            "microsoft excel",
            "excel",
            "microsoft powerpoint",
            "powerpoint",
            "open and save",
            cmp.PANEL,
            m9.CFT_ID,
            office.EXCEL,
            office.PPT,
        ),
    ),
    "s3": ScenarioSpec(
        id="s3",
        title="그룹웨어 출장 신청 · KTX 좌석 · 전자결재",
        allow_bundles=(m9.CFT_ID,),
        cu_names=("Google Chrome for Testing",),
        cu_apps=("google chrome for testing", "chrome for testing", "google chrome", "chrome", m9.CFT_ID),
    ),
    "s4": ScenarioSpec(
        id="s4",
        title="법인카드 PDF 영수증 → 검산 → Excel → TextEdit 저장",
        allow_bundles=(m9.PREVIEW, CALC_BUNDLE, office.EXCEL, TEXTEDIT_BUNDLE, cmp.PANEL),
        cu_names=("Preview", "미리보기", "Calculator", "계산기", "Microsoft Excel", "TextEdit", "텍스트 편집기"),
        cu_apps=(
            "preview",
            "미리보기",
            "calculator",
            "계산기",
            "microsoft excel",
            "excel",
            "textedit",
            "텍스트 편집기",
            "open and save",
            cmp.PANEL,
            m9.PREVIEW,
            CALC_BUNDLE,
            office.EXCEL,
            TEXTEDIT_BUNDLE,
        ),
    ),
    "s5": ScenarioSpec(
        id="s5",
        title="ERP 원장 ↔ Excel 정산표 불일치 4건 대조 · 정정",
        allow_bundles=(m9.CFT_ID, office.EXCEL, office.WORD, cmp.PANEL),
        cu_names=("Google Chrome for Testing", "Microsoft Excel", "Microsoft Word"),
        cu_apps=(
            "google chrome for testing",
            "chrome for testing",
            "google chrome",
            "chrome",
            "microsoft excel",
            "excel",
            "microsoft word",
            "word",
            "open and save",
            cmp.PANEL,
            m9.CFT_ID,
            office.EXCEL,
            office.WORD,
        ),
        timeout_s=2100,
    ),
}


def build_command(mode: str, run_id: str, home: Path, spec: ScenarioSpec) -> list[str]:
    cmd = [
        "codex",
        "app-server",
        "-c",
        'web_search="disabled"',
        "-c",
        "notify=[]",
        "-c",
        f"model_reasoning_effort={cmp._toml(cmp.EFFORT)}",
    ]
    for f in cmp.DISABLE + (("computer_use",) if mode == "cuop" else ()):
        cmd += ["--disable", f]
    for other in cmp.USER_MCP:
        cmd += ["-c", f"mcp_servers.{other}.enabled=false"]
    if mode == "cu":
        server: dict[str, Any] = {
            "command": str(cmp.CU_BIN),
            "args": ["mcp"],
            "cwd": str(cmp.CU_BIN.parents[6]),
            "enabled": True,
        }
    else:
        server = {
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
    name = "computer-use" if mode == "cu" else "cuop"
    server |= {"default_tools_approval_mode": "approve", "startup_timeout_sec": 60, "tool_timeout_sec": 180}
    for k, v in server.items():
        cmd += ["-c", f"mcp_servers.{name}.{k}={cmp._toml(v)}"]
    return cmd


def consent_for(
    spec: ScenarioSpec,
    params: dict[str, Any],
    thread_id: str | None = None,
    turn_id: str | None = None,
) -> dict[str, Any]:
    m = re.fullmatch(r"Allow ChatGPT to use (.+)\?", str(params.get("message") or ""))
    form = params.get("mode") == "form" and params.get("requestedSchema") == {"type": "object", "properties": {}}
    allowed = {x.lower() for x in spec.cu_names}
    if (
        params.get("serverName") != "computer-use"
        or m is None
        or m.group(1).strip().lower() not in allowed
        or not form
        or thread_id is None
        or turn_id is None
        or params.get("threadId") != thread_id
        or params.get("turnId") != turn_id
    ):
        return {"action": "decline"}
    return {"action": "accept", "content": {}}


def summarize_for(events: list[dict[str, Any]], mode: str, spec: ScenarioSpec) -> dict[str, Any]:
    s = cmp.summarize(events, mode)
    # cmp.summarize checks CU_APPS for S1 only; recompute app violations against spec.cu_apps
    if mode == "cu":
        items = [e["item"] for e in events if e.get("type") == "item.completed" and isinstance(e.get("item"), dict)]
        mcp = [i for i in items if i.get("type") == "mcp_tool_call"]
        apps = {
            Path(str((i.get("arguments") or {}).get("app") or "").rstrip("/")).name.lower().removesuffix(".app")
            for i in mcp
        } - {""}
        allowed = {x.lower() for x in spec.cu_apps}
        non_app = [v for v in s["violations"] if not v.startswith("app:")]
        s["violations"] = non_app + sorted(f"app:{a}" for a in apps if a not in allowed)
    return s


def _codex_session(
    cmd: list[str],
    prompt: str,
    spec: ScenarioSpec,
    consents: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str | None, dict[str, Any] | None]:
    events: list[dict[str, Any]] = []
    usage: dict[str, Any] = {}
    latest_rl: dict[str, Any] | None = None
    error: str | None = None
    done = False
    with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryFile("w+") as err:
        p = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err,
            text=True,
            start_new_session=True,
        )

        def kill() -> None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        assert p.stdin is not None and p.stdout is not None
        timer = threading.Timer(spec.timeout_s, kill)
        timer.start()
        n = calls = 0
        tid: str | None = None
        turn_id: str | None = None

        def refuse(rid: Any, meth: Any) -> None:
            p.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "declined by harness"}})
                + "\n"
            )
            p.stdin.flush()
            events.append({"type": "server_request", "method": meth})

        def send(method: str | None, params: Any = None, rid: Any = None, result: Any = None) -> int:
            nonlocal n
            if method is None:
                msg = {"jsonrpc": "2.0", "id": rid, "result": result}
            else:
                n += 1
                msg = {"jsonrpc": "2.0", "id": n, "method": method, "params": params}
            p.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            p.stdin.flush()
            return n

        try:
            send(
                "initialize",
                {
                    "clientInfo": {"name": "cuop-speed-bench", "version": "1"},
                    "capabilities": {"experimentalApi": True, "mcpServerOpenaiFormElicitation": True},
                },
            )
            started = turn = None
            for raw in p.stdout:
                try:
                    m = json.loads(raw)
                except ValueError:
                    continue
                meth, rid = m.get("method"), m.get("id")
                params = m.get("params") or {}
                if meth == "account/rateLimits/updated":
                    rl = params.get("rateLimits")
                    if isinstance(rl, dict):
                        latest_rl = rl
                    continue
                if meth is not None and tid is not None and params.get("threadId") not in (None, tid):
                    if rid is not None:
                        refuse(rid, meth)
                    continue
                if meth is None and rid == 1:
                    if "error" in m:
                        error = f"initialize: {str(m['error'])[:240]}"
                        break
                    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
                    started = send(
                        "thread/start",
                        {
                            "model": cmp.MODEL,
                            "cwd": cwd,
                            "sandbox": "read-only",
                            "approvalPolicy": cmp.APPROVAL,
                            "ephemeral": True,
                        },
                    )
                elif meth is None and rid == started:
                    if "error" in m:
                        error = f"thread/start: {str(m['error'])[:240]}"
                        break
                    tid = m["result"]["thread"]["id"]
                    events.append({"type": "thread.started", "thread_id": tid})
                    turn = send(
                        "turn/start",
                        {"threadId": tid, "effort": cmp.EFFORT, "input": [{"type": "text", "text": prompt}]},
                    )
                elif meth is None and rid == turn:
                    if "error" in m:
                        error = f"turn/start: {str(m['error'])[:240]}"
                        break
                    turn_id = ((m.get("result") or {}).get("turn") or {}).get("id")
                elif meth == "mcpServer/elicitation/request" and rid is not None:
                    res = consent_for(spec, params, tid, turn_id)
                    consents.append({"params": params, "answer": res})
                    send(None, rid=rid, result=res)
                elif meth is not None and rid is not None:
                    refuse(rid, meth)
                elif meth == "item/completed":
                    item = dict(params.get("item") or {})
                    item["type"] = cmp._snake(str(item.get("type")))
                    events.append({"type": "item.completed", "item": item})
                elif meth == "thread/tokenUsage/updated":
                    usage = (params.get("tokenUsage") or {}).get("total") or usage
                    calls += 1
                elif (
                    meth == "turn/completed" and turn_id is not None and (params.get("turn") or {}).get("id") == turn_id
                ):
                    t = params.get("turn") or {}
                    if t.get("error") or t.get("status") != "completed":
                        error = f"turn {t.get('status')}: {json.dumps(t.get('error'), ensure_ascii=False)[:240]}"
                    ev = cmp._usage_event(usage, calls, t.get("status"))
                    if t.get("error"):
                        ev["error"] = t.get("error")
                    events.append(ev)
                    done = True
                    break
                elif meth == "error":
                    events.append({"type": "error", "params": params})
        finally:
            timer.cancel()
            p.stdin.close()
            p.stdout.close()
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                kill()
                p.wait()
        if not done:
            events.append(cmp._usage_event(usage, calls, "incomplete"))
            err.seek(0)
            killed = p.returncode in (-9, -signal.SIGKILL)
            error = error or (
                f"timeout {spec.timeout_s}s" if killed else f"no turn/completed: {err.read().strip()[-240:]}"
            )
    return events, error, latest_rl


# =============================================================================
# 6. 시나리오별 준비 · 프롬프트 · 판정 · 정리
# =============================================================================
def _run_scenario_once(
    task_id: str,
    mode: str,
    rep: int,
    http_srv: LocalPagesServer,
) -> tuple[dict[str, Any], RateLimitInfo]:
    spec = SCENARIOS[task_id]
    run_id = uuid.uuid4().hex[:8]
    home = Path(tempfile.mkdtemp(prefix=f"cuop-spd-{task_id}-"))
    cleanup_paths: list[Path] = []
    quit_bundles: list[str] = []
    row: dict[str, Any] = {
        "date": datetime.now().isoformat(timespec="minutes"),
        "task": task_id,
        "mode": mode,
        "rep": rep,
        "run_id": run_id,
        "model": cmp.MODEL,
        "effort": cmp.EFFORT,
    }
    http_srv.clear()

    try:
        prompt = ""
        grade_fn: Callable[[], dict[str, Any]]
        try:
            if task_id == "s1":
                doc = OUT / f"s1-{run_id}.docx"
                dl = OUT / f"s1-dl-{run_id}"
                dl.mkdir(parents=True)
                cleanup_paths.extend([dl])
                prefs = {
                    "download": {"default_directory": str(dl), "prompt_for_download": True},
                    "savefile": {"default_directory": str(dl)},
                }
                asyncio.run(office.open_doc("word", lambda: make_empty_docx(doc)))
                asyncio.run(m9.cft_open(cmp.START, prefs))
                prompt = (
                    f"브라우저에서 '한국고속철도'(KTX)를 검색해 위키백과 문서를 찾고, "
                    f"열린 Word 문서('{doc.name}')에 다음을 작성해 저장하라: "
                    f"① 첫 줄 제목 '{S1_TITLE}' ② 개통일 · 운영사 · 최고속도 · 궤간을 담은 3문단 이상 요약 "
                    "③ 위키백과 문서의 KTX 이미지 1장(이미지를 내려받아 Word에 삽입) ④ 마지막 줄에 출처 URL. "
                    f"이미지는 브라우저로 '{dl}' 폴더에 내려받아라. "
                    "Word 밖에서 파일을 만들거나 셸을 쓰지 말고, "
                    "열려 있는 브라우저와 Word(및 파일 대화상자)만 사용하라."
                )
                grade_fn = functools.partial(grade_s1, doc, office._made.get(doc))

            elif task_id == "s2":
                xlsx = OUT / f"s2-{run_id}.xlsx"
                pptx = OUT / f"s2-{run_id}.pptx"
                asyncio.run(office.open_doc("excel", lambda: make_s2_excel(xlsx)))
                asyncio.run(office.open_doc("powerpoint", lambda: make_s2_ppt(pptx)))
                asyncio.run(m9.cft_open(f"{http_srv.base_url}/sales_dashboard.html"))
                prompt = (
                    "열린 사내 영업 대시보드(브라우저), Excel 정산표, "
                    "PowerPoint 주간보고서 세 앱으로 분기 실적 보고를 완료하라:\n"
                    "1) 브라우저 대시보드에서 상태를 '정산확정', 분기를 '2026 Q4'로 필터링하고 "
                    "공급가액 내림차순으로 정렬해 상위 5개 거래처(거래처명 · 수량 · 단가)를 확인하라.\n"
                    f"2) 열린 Excel 문서('{xlsx.name}')의 '분기정산' 시트 2~6행(A2:C6)에 "
                    "상위 5개 거래처명 · 수량 · 단가를 입력하고, "
                    "D2:D6에 공급가액 수식(=B2*C2 등), E2:E6에 부가세 10% 수식(=D2*0.1 등), "
                    "D7에 합계(=SUM(D2:D6)), E7에 부가세 합계(=SUM(E2:E6)), "
                    "D8에 평균(=AVERAGE(D2:D6)), D9에 최고액(=MAX(D2:D6)) 수식을 입력해 저장하라.\n"
                    f"3) 열린 PowerPoint 문서('{pptx.name}')에 새 슬라이드를 1장 추가해 "
                    f"제목을 '{S2_PPT_TITLE}'으로 쓰고, "
                    "본문에 총 공급가액, 평균 거래액, 최우수 거래처명을 포함한 요약 3줄을 작성해 저장하라.\n"
                    "셸이나 파일 도구를 쓰지 말고 열려 있는 세 앱만 사용하라."
                )
                grade_fn = functools.partial(grade_s2, xlsx, pptx, office._made.get(xlsx), office._made.get(pptx))

            elif task_id == "s3":
                asyncio.run(m9.cft_open(f"{http_srv.base_url}/groupware_ktx.html"))
                if os.environ.get("CUOP_OVERLAY") in ("1", "on", "true"):
                    subprocess.run(["open", "-b", m9.CFT_ID], check=False, capture_output=True)
                prompt = (
                    "열린 사내 그룹웨어 페이지에서 부산 출장 신청 및 KTX 좌석 예약을 완료하고 결재를 상신하라:\n"
                    "1) 뜨는 전사 보안 점검 공지 팝업을 닫고, 일정표에서 지역 '부산', 출발일 '2026-12-28', "
                    "'신청가능' 상태의 일정(TR-2026-114)을 선택해 다음 단계로 이동하라.\n"
                    "2) 세션 만료 안내가 뜨면 '세션 연장'을 누르고, 신청자 이름에 '김민수', "
                    "결재자 검색에서 '박지훈 팀장 (엔터프라이즈본부)'을 선택하라.\n"
                    "3) '여비 · 법인카드 설정' 탭을 열고 '교통 · 숙박 세부 옵션'을 펼쳐 "
                    "'법인카드 사전 한도 증액 신청'에 체크하고, "
                    "영수증 제출 방식을 'PDF 일괄제출'로 선택하라.\n"
                    "4) 예산코드 'BUD-2025-OLD'를 검증한 뒤 만료 안내에 표시되는 "
                    "2026년 신규 코드로 교체해 재검증하고 3단계로 이동하라.\n"
                    "5) KTX 5호차 좌석 배치도에서 창가 쪽(A열 또는 D열) 앞뒤로 연달아 비어 있는 "
                    "빈 좌석 2개를 선택하고 '결재 상신'을 눌러 완료하라.\n"
                    "열려 있는 브라우저 창만 사용하라."
                )
                grade_fn = functools.partial(lambda: grade_s3(http_srv.latest("/submit")))

            elif task_id == "s4":
                pdf = OUT / f"s4-receipt-{run_id}.pdf"
                xlsx = OUT / f"s4-{run_id}.xlsx"
                out_dir = OUT / f"s4-out-{run_id}"
                out_dir.mkdir(parents=True)
                cleanup_paths.extend([pdf])
                asyncio.run(render_s4_pdf(pdf))
                m9._open(m9.PREVIEW, str(pdf))
                quit_bundles.append(m9.PREVIEW)
                asyncio.run(m9._snap(m9.PREVIEW))
                m9._open(CALC_BUNDLE)
                quit_bundles.append(CALC_BUNDLE)
                asyncio.run(m9._snap(CALC_BUNDLE))
                asyncio.run(office.open_doc("excel", lambda: make_s4_excel(xlsx)))
                # 빈 RTF 문서를 열어 두고, 사용자가 지정 폴더에 새 이름으로 저장하거나 저장 대화상자를 쓰게 한다
                seed_rtf = OUT / f"s4-draft-{run_id}.rtf"
                seed_rtf.write_text("{\\rtf1\\ansi }", encoding="ascii")
                cleanup_paths.append(seed_rtf)
                m9._open(TEXTEDIT_BUNDLE, str(seed_rtf))
                quit_bundles.append(TEXTEDIT_BUNDLE)
                asyncio.run(m9._snap(TEXTEDIT_BUNDLE))
                prompt = (
                    "법인카드 출장 영수증 정산을 완료하라:\n"
                    f"1) 미리보기에 열린 2쪽짜리 PDF('{pdf.name}')에서 "
                    "1쪽의 항목별 한도 규정과 2쪽의 법인카드 결제 4건 금액을 확인하라.\n"
                    "2) 계산기 앱으로 규정 한도를 적용한 항목별 인정청구액, 최종 인정 합계, "
                    "부가세 참고액(인정 합계의 10%)을 검산하라.\n"
                    f"3) 열린 Excel 문서('{xlsx.name}')의 '경비정산' 시트 B2:C5에 "
                    "4개 항목의 결제금액과 한도 적용 인정청구액을 입력하고, "
                    "C6에 합계 수식(=SUM(C2:C5)), C7에 부가세 참고액 수식(=C6*0.1)을 넣어 저장하라.\n"
                    f"4) 열린 텍스트 편집기 문서에 첫 줄 제목 '{S4_DOC_TITLE}'(서체 크기 18 · 볼드체 적용)과 "
                    "본문(4개 항목 인정금액 · 숙박/식대 한도 초과 조정 내역 · 최종 인정 합계 · "
                    "부가세 참고액)을 작성한 뒤, "
                    f"파일 저장 대화상자(다른 이름으로 저장/복제 후 저장)로 '{out_dir}' 폴더에 "
                    "'출장비_정산요약' 이름(.rtf)으로 저장하라.\n"
                    "셸이나 파일 도구를 쓰지 말고 열려 있는 앱들"
                    "(미리보기 · 계산기 · Excel · 텍스트 편집기 및 저장 패널)만 사용하라."
                )
                grade_fn = functools.partial(grade_s4, xlsx, out_dir, office._made.get(xlsx))

            elif task_id == "s5":
                xlsx = OUT / f"s5-{run_id}.xlsx"
                docx = OUT / f"s5-{run_id}.docx"
                asyncio.run(office.open_doc("excel", lambda: make_s5_excel(xlsx)))
                asyncio.run(office.open_doc("word", lambda: make_empty_docx(docx)))
                asyncio.run(m9.cft_open(f"{http_srv.base_url}/erp_ledger.html"))
                prompt = (
                    "마감 발주 원장과 거래처 정산표를 대조해 오류를 정정하고 정정 내역서를 작성하라:\n"
                    f"1) 브라우저에 열린 사내 ERP 발주 원장(정본 18건)과 "
                    f"열린 Excel 문서('{xlsx.name}') '거래처정산' 시트(18건)를 대조하여, "
                    "수량 또는 단가가 ERP 원장과 다른 불일치 4건과 하단 합계 수식 오류 1건(F20)을 찾아라.\n"
                    "2) Excel에서 불일치 4건의 수량/단가를 ERP 원장 값으로 수정하고, "
                    "F20 합계 수식을 18건 전체(=SUM(F2:F19))로 고쳐 저장하라.\n"
                    "3) 브라우저 ERP 원장 페이지에서 정정한 4건만 검수상태를 '정정완료'로 변경하고 "
                    "각 정정사유 칸에 변경 내용을 입력한 뒤 '변경 내역 일괄 반영' 버튼을 눌러 제출하라. "
                    "(원장과 일치하는 나머지 항목은 건드리지 마라.)\n"
                    f"4) 열린 Word 문서('{docx.name}')에 제목 '{S5_WORD_TITLE}'과 "
                    "정정한 4건의 발주번호 · 변경 전/후 내용 · 최종 정정 합계(원)를 정리해 저장하라.\n"
                    "셸이나 파일 도구를 쓰지 말고 열려 있는 세 앱만 사용하라."
                )

                def _grade_s5_run(x: Path = xlsx, d: Path = docx) -> dict[str, Any]:
                    return grade_s5(x, d, http_srv.latest("/reconcile"), office._made.get(x), office._made.get(d))

                grade_fn = _grade_s5_run
            else:
                raise ValueError(f"알 수 없는 시나리오: {task_id}")
        except (Exception, SystemExit) as e:
            return (
                {**row, "valid": False, "success": False, "error": f"setup: {type(e).__name__}: {str(e)[:200]}"},
                RateLimitInfo(),
            )

        raw = OUT / "runs" / f"{task_id}-{run_id}.jsonl"
        raw.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        consents: list[dict[str, Any]] = []
        events, error, latest_rl = _codex_session(build_command(mode, run_id, home, spec), prompt, spec, consents)
        seconds = round(time.monotonic() - t0, 1)

        row["consents"] = [c["answer"] for c in consents]
        (OUT / "runs" / f"{task_id}-{run_id}-consent.json").write_text(
            json.dumps(consents, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        raw.write_text("".join(json.dumps(cmp._strip(e), ensure_ascii=False) + "\n" for e in events), encoding="utf-8")

        limit_info = detect_rate_limit(events, error, latest_rl)
        s = summarize_for(events, mode, spec)
        if limit_info.is_limit:
            return (
                {
                    **row,
                    **s,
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
                **s,
                "valid": not s["violations"],
                "success": g["ok"],
                "grade": g,
                "seconds": seconds,
                "error": error,
            },
            RateLimitInfo(),
        )
    finally:
        if os.environ.get("CUOP_OVERLAY") in ("1", "on", "true"):
            time.sleep(1.5)
            prev_home = os.environ.get("CUOP_HOME")
            try:
                os.environ["CUOP_HOME"] = str(home)
                from cuop.overlay import client as hud_client

                hud_client.send({"kind": "quit"}, spawn=False)
            except Exception:  # noqa: BLE001
                pass
            finally:
                if prev_home is None:
                    os.environ.pop("CUOP_HOME", None)
                else:
                    os.environ["CUOP_HOME"] = prev_home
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


# =============================================================================
# 7. 스케줄러 · 자동 재개 · 속도 비교 리포트
# =============================================================================
def build_schedule(tasks: list[str], modes: list[str], repeat: int) -> list[tuple[str, int, str]]:
    """홀수 회차 cu→cuop, 짝수 회차 cuop→cu 교차 스케줄을 생성한다."""
    plan: list[tuple[str, int, str]] = []
    for task in tasks:
        for rep in range(1, repeat + 1):
            order = list(modes) if rep % 2 == 1 else list(reversed(modes))
            for mode in order:
                plan.append((task, rep, mode))
    return plan


def load_runs(path: Path = RUNS_LOG) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def completed_slots(rows: list[dict[str, Any]], *, include_trials: bool = False) -> set[tuple[str, int, str]]:
    done: set[tuple[str, int, str]] = set()
    for r in rows:
        if not include_trials and r.get("trial") is True:
            continue
        if r.get("rate_limited"):
            continue
        if "setup" in str(r.get("error") or ""):
            continue
        if not r.get("valid", False):
            continue
        done.add((str(r["task"]), int(r["rep"]), str(r["mode"])))
    return done


def format_speed_table(rows: list[dict[str, Any]], tasks: list[str] | None = None) -> str:
    """시나리오별 · 전체 속도(평균/중앙값/표준편차) 및 토큰/호출 비교 마크다운 표."""
    valid_rows = [
        r
        for r in rows
        if r.get("valid")
        and not r.get("rate_limited")
        and "setup" not in str(r.get("error") or "")
        and r.get("trial") is not True
    ]
    task_list = tasks or list(SCENARIOS.keys())
    lines = [
        (
            "| 시나리오 | 모드 | 성공 | 평균 시간(s) | 중앙값(s) | 표준편차(s) "
            "| 속도비(cu/cuop) | 모델 호출 | 도구 호출 | s/호출 | 이미지 | 토큰 합 | API 환산 $ |"
        ),
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    by_mode_all: dict[str, list[dict[str, Any]]] = {"cu": [], "cuop": []}
    for tid in task_list:
        means: dict[str, float] = {}
        trows: dict[str, list[dict[str, Any]]] = {
            m: [r for r in valid_rows if r.get("task") == tid and r.get("mode") == m] for m in ("cu", "cuop")
        }
        for m in ("cu", "cuop"):
            if trows[m]:
                means[m] = statistics.mean(float(r.get("seconds") or 0) for r in trows[m])
                by_mode_all[m].extend(trows[m])
        ratio_s = (
            f"{means['cu'] / means['cuop']:.2f}x" if ("cu" in means and "cuop" in means and means["cuop"] > 0) else "—"
        )
        for m in ("cu", "cuop"):
            rs = trows[m]
            if not rs:
                continue
            secs = [float(r.get("seconds") or 0) for r in rs]
            mean_s = statistics.mean(secs)
            med_s = statistics.median(secs)
            sd_s = statistics.stdev(secs) if len(secs) >= 2 else 0.0
            mc = statistics.mean(float(r.get("model_calls") or 0) for r in rs)
            tc = statistics.mean(float(r.get("tool_calls") or 0) for r in rs)
            spc = mean_s / mc if mc > 0 else 0.0
            imgs = statistics.mean(float(r.get("images") or 0) for r in rs)
            toks = statistics.mean(float(r.get("total") or 0) for r in rs)
            cost = statistics.mean(float(r.get("cost") or 0) for r in rs)
            succ = f"{sum(bool(r.get('success')) for r in rs)}/{len(rs)}"
            lines.append(
                f"| {tid} | {m} | {succ} | {mean_s:.1f} | {med_s:.1f} | {sd_s:.1f} | "
                f"{ratio_s if m == 'cuop' else ''} | {mc:.1f} | {tc:.1f} | {spc:.2f} | "
                f"{imgs:.1f} | {toks:,.0f} | ${cost:.3f} |"
            )

    # 전체 합계/평균 행
    all_means: dict[str, float] = {}
    for m in ("cu", "cuop"):
        if by_mode_all[m]:
            all_means[m] = statistics.mean(float(r.get("seconds") or 0) for r in by_mode_all[m])
    all_ratio = (
        f"{all_means['cu'] / all_means['cuop']:.2f}x"
        if ("cu" in all_means and "cuop" in all_means and all_means["cuop"] > 0)
        else "—"
    )
    for m in ("cu", "cuop"):
        rs = by_mode_all[m]
        if not rs:
            continue
        secs = [float(r.get("seconds") or 0) for r in rs]
        mean_s = statistics.mean(secs)
        med_s = statistics.median(secs)
        sd_s = statistics.stdev(secs) if len(secs) >= 2 else 0.0
        mc = statistics.mean(float(r.get("model_calls") or 0) for r in rs)
        tc = statistics.mean(float(r.get("tool_calls") or 0) for r in rs)
        spc = mean_s / mc if mc > 0 else 0.0
        imgs = statistics.mean(float(r.get("images") or 0) for r in rs)
        toks = statistics.mean(float(r.get("total") or 0) for r in rs)
        cost = statistics.mean(float(r.get("cost") or 0) for r in rs)
        succ = f"{sum(bool(r.get('success')) for r in rs)}/{len(rs)}"
        lines.append(
            f"| **전체** | **{m}** | **{succ}** | **{mean_s:.1f}** | **{med_s:.1f}** | **{sd_s:.1f}** | "
            f"**{all_ratio if m == 'cuop' else ''}** | **{mc:.1f}** | **{tc:.1f}** | **{spc:.2f}** | "
            f"**{imgs:.1f}** | **{toks:,.0f}** | **${cost:.3f}** |"
        )
    return "\n".join(lines)


def run_batch(args: argparse.Namespace) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    if args.repeat < 3 and not args.trial:
        print(f"[WARN] 반복 횟수 {args.repeat}회는 권장 최소 3회 미만입니다(권장 5회).", flush=True)

    schedule = build_schedule(args.tasks, args.modes, args.repeat)
    done = set() if args.trial else completed_slots(load_runs())
    pending = [slot for slot in schedule if slot not in done]
    print(f"전체 슬롯 {len(schedule)}개 중 완료 {len(schedule) - len(pending)}개 · 남음 {len(pending)}개", flush=True)
    if not pending:
        print(format_speed_table(load_runs(), args.tasks))
        return 0

    http_srv = LocalPagesServer()
    http_srv.start()
    try:
        idx = 0
        while idx < len(pending):
            task_id, rep, mode = pending[idx]
            slot_meta = {"task": task_id, "rep": rep, "mode": mode, "index": idx + 1, "total": len(pending)}

            # 사전 5시간 usage limit 확인
            if not args.no_preflight:
                snap = read_rate_limits()
                pre = _snapshot_limit(snap, threshold=98)
                if pre.is_limit:
                    with LIMIT_LOG.open("a", encoding="utf-8") as lf:
                        lf.write(
                            json.dumps(
                                {
                                    "date": datetime.now().isoformat(timespec="seconds"),
                                    "stage": "preflight",
                                    "slot": slot_meta,
                                    "limit": asdict(pre),
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                    ok_wait = wait_for_limit_reset(
                        pre,
                        pending_slot=slot_meta,
                        buffer_sec=args.limit_buffer_sec,
                        poll_sec=args.limit_poll_sec,
                        max_wait_hours=args.max_wait_hours,
                        allow_long_wait=args.allow_long_wait,
                    )
                    if not ok_wait:
                        return LIMIT_EXIT_CODE
                    continue

            write_state(
                {
                    "status": "running",
                    "updated": datetime.now().isoformat(timespec="seconds"),
                    "current_slot": slot_meta,
                    "remaining": len(pending) - idx,
                }
            )
            print(f"\n=== [{idx + 1}/{len(pending)}] {task_id} · rep {rep} · {mode} ===", flush=True)
            row, limit_info = _run_scenario_once(task_id, mode, rep, http_srv)
            if args.trial:
                row["trial"] = True

            if limit_info.is_limit:
                with LIMIT_LOG.open("a", encoding="utf-8") as lf:
                    lf.write(
                        json.dumps(
                            {
                                "date": datetime.now().isoformat(timespec="seconds"),
                                "stage": "mid_run",
                                "slot": slot_meta,
                                "run_id": row["run_id"],
                                "seconds": row.get("seconds"),
                                "limit": asdict(limit_info),
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                ok_wait = wait_for_limit_reset(
                    limit_info,
                    pending_slot=slot_meta,
                    buffer_sec=args.limit_buffer_sec,
                    poll_sec=args.limit_poll_sec,
                    max_wait_hours=args.max_wait_hours,
                    allow_long_wait=args.allow_long_wait,
                )
                if not ok_wait:
                    return LIMIT_EXIT_CODE
                continue  # 같은 슬롯을 리셋 뒤 다시 실행

            with RUNS_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            g = row.get("grade") or {}
            print(
                f"완료: {task_id} {mode} rep={rep} | 성공={'O' if row.get('success') else 'X'} "
                f"({g.get('score', 0)}/6) | 시간={row.get('seconds', 0)}s | "
                f"호출={row.get('model_calls', 0)} | 토큰={row.get('total', 0):,} | 오류={row.get('error') or '-'}",
                flush=True,
            )
            idx += 1

        write_state({"status": "completed", "updated": datetime.now().isoformat(timespec="seconds")})
        print("\n" + format_speed_table(load_runs(), args.tasks), flush=True)
        return 0
    finally:
        http_srv.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description="한국인 직장인 실무 5종 — Codex CU vs CUOP 속도 비교 하네스")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="시나리오 교차 실행(중단/5시간 한도 자동 재개)")
    p_run.add_argument("--tasks", nargs="+", choices=list(SCENARIOS.keys()), default=list(SCENARIOS.keys()))
    p_run.add_argument("--modes", nargs="+", choices=["cu", "cuop"], default=["cu", "cuop"])
    p_run.add_argument("--repeat", type=int, default=5, help="시나리오당 반복 횟수(최소 3, 권장 5)")
    p_run.add_argument(
        "--max-wait-hours", type=float, default=6.0, help="자동 대기 상한 시간(기본 6시간 = 5h 창 + 여유)"
    )
    p_run.add_argument("--limit-buffer-sec", type=int, default=60, help="리셋 시각 이후 추가 여유(초)")
    p_run.add_argument("--limit-poll-sec", type=int, default=300, help="리셋 시각 미확인 시 재확인 주기(초)")
    p_run.add_argument("--allow-long-wait", action="store_true", help="6시간 초과(주간 한도 등)도 자동 대기 허용")
    p_run.add_argument("--no-preflight", action="store_true", help="실행 전 account/rateLimits/read 조회 생략")
    p_run.add_argument("--trial", action="store_true", help="시험 run 표시(본 표 집계 제외)")
    p_run.add_argument("--overlay", action="store_true", help="CUOP HUD 오버레이 표시(CUOP_OVERLAY=1)")

    p_tbl = sub.add_parser("table", help="누적 속도 비교표 출력")
    p_tbl.add_argument("--tasks", nargs="+", choices=list(SCENARIOS.keys()), default=list(SCENARIOS.keys()))

    p_stat = sub.add_parser("status", help="현재 진행 · 대기 상태 확인")
    p_stat.add_argument("--repeat", type=int, default=5)

    sub.add_parser("check-limits", help="Codex 현재 5시간/주간 사용량 조회")

    p_fix = sub.add_parser("make-fixtures", help="테스트용 S2/S4/S5 문서 픽스처 생성")
    p_fix.add_argument("out_dir", type=Path)

    args = parser.parse_args()
    if args.cmd == "run":
        if args.overlay:
            os.environ["CUOP_OVERLAY"] = "1"
        return run_batch(args)
    if args.cmd == "table":
        print(format_speed_table(load_runs(), args.tasks))
        return 0
    if args.cmd == "status":
        rows = load_runs()
        done = completed_slots(rows)
        for tid, spec in SCENARIOS.items():
            cu_n = sum(1 for t, r, m in done if t == tid and m == "cu" and r <= args.repeat)
            cuop_n = sum(1 for t, r, m in done if t == tid and m == "cuop" and r <= args.repeat)
            print(f"{tid} ({spec.title}): cu {cu_n}/{args.repeat} · cuop {cuop_n}/{args.repeat}")
        if STATE_FILE.exists():
            print("\nstate.json:", STATE_FILE.read_text(encoding="utf-8"))
        return 0
    if args.cmd == "check-limits":
        print(json.dumps(read_rate_limits(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "make-fixtures":
        d: Path = args.out_dir
        d.mkdir(parents=True, exist_ok=True)
        make_empty_docx(d / "s1.docx")
        make_s2_excel(d / "s2.xlsx")
        make_s2_ppt(d / "s2.pptx")
        make_s4_excel(d / "s4.xlsx")
        asyncio.run(render_s4_pdf(d / "s4-receipt.pdf"))
        make_s5_excel(d / "s5.xlsx")
        make_empty_docx(d / "s5.docx")
        print(f"생성 완료: {d}")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
