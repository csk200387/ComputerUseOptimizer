"""Real-world Windows multi-app benchmark harness (W1 & W2) for Claude Code & Codex + CUOP MCP.

Ports CUOP's macOS S3 and S4 real-world benchmarks to Windows with 6-point auto-graders:
  - W1 (S3 port): Browser Groupware + `<canvas>` KTX seat selection (`benchmarks/pages/groupware_ktx.html`)
    running in an isolated Playwright Chromium (`chrome.exe`) instance against an in-process local HTTP server.
  - W2 (S4 port): Microsoft Excel (`excel.exe`) expense settlement workbook with formulas (`=SUM`, `=C6*0.1`)
    + Windows Notepad (`notepad.exe`) Korean expense settlement summary report saved to an isolated `.txt` file.

Safety invariants:
- Isolates CUOP_HOME to a fresh temp directory per run and sets CUOP_OVERLAY=0 by default.
- Restricts CUOP_ALLOW_APPS strictly to each scenario's target executable(s).
- Disables shell / file / web tools in both Claude Code and Codex CLI so agents act solely via CUOP MCP.
- Refuses to hijack pre-existing user instances of target apps; terminates ONLY harness-launched PIDs.

Usage:
    uv run python benchmarks/windows_compare.py --agent both --tasks w1 w2
    uv run python benchmarks/windows_compare.py --agent claude --tasks w1 --out logs/windows-compare/w1.json
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook

BENCH_DIR = Path(__file__).resolve().parent
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

import windows_smoke_agents as wsa  # noqa: E402

ROOT = BENCH_DIR.parent
PAGES_DIR = BENCH_DIR / "pages"
OUT_DIR = ROOT / "logs" / "windows-compare"
RUNS_LOG = OUT_DIR / "runs.jsonl"

DEFAULT_CLAUDE_MODEL = "sonnet"
DEFAULT_CODEX_MODEL = "gpt-6.2-sol"
DEFAULT_EFFORT = "medium"
DEFAULT_TIMEOUT_S = 420
DEFAULT_BUDGET_USD = 3.0

# W2 (S4 port) expense settlement ground truth: (item_name, paid_amount, approved_amount)
W2_ITEMS: tuple[tuple[str, int, int], ...] = (
    ("교통비(KTX)", 119_600, 119_600),
    ("숙박비", 145_000, 120_000),
    ("식대", 58_000, 45_000),
    ("회의비(다과)", 24_400, 24_400),
)
W2_TOTAL = sum(approved for _, _, approved in W2_ITEMS)  # 309,000
W2_VAT = W2_TOTAL // 10  # 30,900
W2_DOC_TITLE = "출장비 정산 요약"


@dataclass(frozen=True)
class ScenarioSpec:
    """Definition of a 6-point Windows benchmark scenario."""

    key: str
    title: str
    allow_apps: tuple[str, ...]
    check_bundles: tuple[str, ...]
    timeout_s: int = DEFAULT_TIMEOUT_S


SCENARIOS: dict[str, ScenarioSpec] = {
    "w1": ScenarioSpec(
        key="w1",
        title="W1: Groupware Business Trip + Canvas KTX Seats (S3 port)",
        allow_apps=("chrome.exe",),
        check_bundles=("chrome.exe",),
        timeout_s=420,
    ),
    "w2": ScenarioSpec(
        key="w2",
        title="W2: Microsoft Excel Formulas + Notepad Expense Report (S4 port)",
        allow_apps=("excel.exe", "notepad.exe"),
        check_bundles=("excel.exe", "notepad.exe"),
        timeout_s=420,
    ),
}


# =============================================================================
# 1. Local HTTP Server for W1 (serves benchmarks/pages/ + captures POST /submit)
# =============================================================================
class LocalPagesServer:
    """In-process threaded HTTP server serving `benchmarks/pages/` and recording JSON POSTs."""

    def __init__(self, pages_dir: Path = PAGES_DIR) -> None:
        self._pages_dir = pages_dir
        self.posts: dict[str, list[dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def start(self) -> str:
        owner = self
        directory = str(self._pages_dir)

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, directory=directory, **kwargs)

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

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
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
# 2. Fixtures, Prompts & 6-Point Auto-Graders
# =============================================================================
def make_w2_excel(path: Path) -> Path:
    """Create the isolated W2 expense settlement Excel template workbook."""
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "경비정산"
    ws.append(["항목", "결제금액", "인정청구액"])
    for item_name, _, _ in W2_ITEMS:
        ws.append([item_name, "", ""])
    ws["A6"] = "합계"
    ws["A7"] = "부가세참고액"
    wb.save(str(path))
    return path


def resolve_chromium_exe() -> str:
    """Locate Playwright's bundled Chromium executable so W1 stays isolated from user browsers."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        exe = pw.chromium.executable_path
    if not exe or not Path(exe).is_file():
        raise FileNotFoundError(f"Playwright Chromium executable not found: {exe!r}")
    return exe


def build_chromium_launch_args(chrome_exe: str, user_data_dir: Path, url: str) -> list[str]:
    """Build isolated Chrome for Testing command line for Windows UIA benchmarking."""
    return [
        chrome_exe,
        f"--user-data-dir={user_data_dir}",
        "--no-sandbox",
        "--force-renderer-accessibility",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1100,880",
        url,
    ]


def build_scenario_prompt(
    task_key: str,
    *,
    xlsx_path: Path | None = None,
    txt_path: Path | None = None,
) -> str:
    """Return the deterministic Korean prompt for W1 or W2."""
    if task_key == "w1":
        return (
            "열려 있는 Chrome for Testing 창(app='chrome.exe', 사내 그룹웨어 페이지)에서 "
            "부산 출장 신청 및 KTX 좌석 예약을 완료하고 결재를 상신하라 (CUOP MCP 도구만 사용):\n"
            "1) 뜨는 전사 보안 점검 공지 팝업을 닫고, 일정표에서 지역 '부산', 출발일 '2026-12-28', "
            "'신청가능' 상태의 일정(TR-2026-114)을 선택해 다음 단계로 이동하라.\n"
            "2) 세션 만료 안내가 뜨면 '세션 연장'을 누르고, 신청자 이름에 '김민수', "
            "결재자 검색에서 '박지훈 팀장 (엔터프라이즈본부)'을 선택하라.\n"
            "3) '여비 · 법인카드 설정' 탭을 열고 '교통 · 숙박 세부 옵션'을 펼쳐 "
            "'법인카드 사전 한도 증액 신청'에 체크하고, 영수증 제출 방식을 'PDF 일괄제출'로 선택하라.\n"
            "4) 예산코드 'BUD-2025-OLD'를 검증한 뒤 만료 안내에 표시되는 "
            "2026년 신규 코드로 교체해 재검증하고 3단계로 이동하라.\n"
            "5) KTX 5호차 좌석 배치도(<canvas>)는 desktop_screenshot(app='chrome.exe')으로 확인한 뒤, "
            "창가 쪽(A열 또는 D열) 앞뒤로 연달아 비어 있는 빈 좌석 2개를 "
            "mouse-click(headed=true, 화면 좌표 = origin + 픽셀 / scale_factor)으로 선택하고 "
            "'결재 상신'을 눌러 완료하라.\n"
            "열려 있는 Chrome for Testing 창만 사용하고 다른 앱은 건드리지 마라."
        )
    if task_key == "w2":
        if xlsx_path is None or txt_path is None:
            raise ValueError("w2 prompt requires xlsx_path and txt_path")
        return (
            "법인카드 출장 경비 정산을 Microsoft Excel과 메모장(Notepad)에서 완료하라 "
            "(CUOP MCP 도구만 사용, 셸/파일 쓰기 금지):\n"
            "■ 정산 규정(상한 초과분은 본인 부담, 상한액만 인정):\n"
            "  - 교통비(KTX): 상한 없음 (전액 인정) / 결제금액 119,600원\n"
            "  - 숙박비: 1박 상한 120,000원 / 결제금액 145,000원\n"
            "  - 식대: 1회 상한 45,000원 / 결제금액 58,000원\n"
            "  - 회의비(다과): 1회 상한 30,000원 / 결제금액 24,400원\n"
            "  - 부가세 참고액 = 최종 인정 청구 합계 × 10%\n"
            f"1) 열려 있는 Excel 문서('{xlsx_path.name}', app='excel.exe')의 '경비정산' 시트에서:\n"
            "   - B2:B5에 결제금액(119600, 145000, 58000, 24400) 입력\n"
            "   - C2:C5에 규정 한도를 적용한 인정청구액(119600, 120000, 45000, 24400) 입력\n"
            "   - C6에 합계 수식 `=SUM(C2:C5)` 입력, C7에 부가세 참고액 수식 `=C6*0.1` 입력\n"
            "   - (Excel 셀 이동은 Name Box 랜드마크로 셀 주소를 headed 입력+return 후 "
            "값을 headed 입력+return 하면 빠르고 정확하다)\n"
            "   - 완료 후 `ctrl+s`로 Excel 문서를 저장하라.\n"
            f"2) 열려 있는 메모장 문서('{txt_path.name}', app='notepad.exe')에 "
            "다음 내용을 한글+숫자로 작성하고 `ctrl+s`로 저장하라:\n"
            f"   - 첫 줄 제목: `{W2_DOC_TITLE}`\n"
            "   - 4개 항목별 인정청구액 및 숙박비/식대 한도 초과 조정 내역\n"
            "   - 최종 인정 합계(309,000원)와 부가세 참고액(30,900원)\n"
            "열려 있는 Excel과 메모장 두 앱만 사용하라."
        )
    raise ValueError(f"Unknown scenario: {task_key!r}")


def _num(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        cleaned = re.sub(r"[,원\s]", "", value)
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _norm_formula(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _has_number(text: str, value: int) -> bool:
    plain = str(value)
    comma = f"{value:,}"
    pattern = rf"(?<!\d)(?:{re.escape(comma)}|{re.escape(plain)})(?!\d)"
    return bool(re.search(pattern, text))


def _read_utf_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp949"):
        try:
            return unicodedata.normalize("NFC", raw.decode(enc))
        except UnicodeDecodeError:
            continue
    return unicodedata.normalize("NFC", raw.decode("utf-8", errors="replace"))


def grade_w1(payload: dict[str, Any] | None) -> dict[str, Any]:
    """6-point auto-grader for W1 (S3 port: Groupware form + KTX canvas seats)."""
    out: dict[str, Any] = {
        "submitted": False,
        "modals": False,
        "schedule": False,
        "approver": False,
        "allowance_budget": False,
        "ktx_seats": False,
    }
    if not payload:
        return {**out, "score": 0, "max_score": 6, "ok": False}
    out["submitted"] = True
    out["modals"] = bool(payload.get("notice_closed")) and bool(payload.get("session_extended"))
    out["schedule"] = str(payload.get("schedule_code") or "").strip() == "TR-2026-114"
    out["approver"] = (
        "박지훈" in str(payload.get("approver") or "")
        and str(payload.get("applicant") or "").strip() == "김민수"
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
    return {**out, "score": sum(bool(x) for x in checks), "max_score": len(checks), "ok": all(checks)}


def grade_w2(
    xlsx_path: Path,
    txt_path: Path,
    *,
    initial_xlsx_mtime: float | None = None,
) -> dict[str, Any]:
    """6-point auto-grader for W2 (S4 port: Excel paid/approved/formulas + Notepad report)."""
    out: dict[str, Any] = {
        "excel_saved": False,
        "excel_paid": False,
        "excel_approved": False,
        "excel_formulas": False,
        "report_saved": False,
        "report_content": False,
    }
    if xlsx_path.exists():
        mtime_changed = initial_xlsx_mtime is None or xlsx_path.stat().st_mtime != initial_xlsx_mtime
        wb = load_workbook(xlsx_path, data_only=False)
        ws = wb["경비정산"] if "경비정산" in wb.sheetnames else wb.active
        assert ws is not None
        paid_ok = True
        approved_ok = True
        any_value = False
        for idx, (_, want_paid, want_app) in enumerate(W2_ITEMS, start=2):
            b_val = _num(ws[f"B{idx}"].value)
            c_val = _num(ws[f"C{idx}"].value)
            if b_val is not None or c_val is not None:
                any_value = True
            if b_val is None or int(round(b_val)) != want_paid:
                paid_ok = False
            if c_val is None or int(round(c_val)) != want_app:
                approved_ok = False
        c6 = _norm_formula(ws["C6"].value)
        c7 = _norm_formula(ws["C7"].value)
        formulas_ok = (
            c6.startswith("=SUM(")
            and "C2:C5" in c6
            and c7.startswith("=")
            and "C6" in c7
            and ("0.1" in c7 or "10%" in c7 or "/10" in c7)
        )
        wb.close()
        out["excel_saved"] = mtime_changed or any_value
        out["excel_paid"] = paid_ok
        out["excel_approved"] = approved_ok
        out["excel_formulas"] = formulas_ok

    if txt_path.exists():
        text = _read_utf_text(txt_path)
        if text.strip():
            out["report_saved"] = True
            out["report_content"] = (
                W2_DOC_TITLE in text
                and _has_number(text, W2_TOTAL)
                and _has_number(text, W2_VAT)
                and ("숙박" in text and "식대" in text)
            )
    checks = list(out.values())
    return {**out, "score": sum(bool(x) for x in checks), "max_score": len(checks), "ok": all(checks)}


# =============================================================================
# 3. Live Execution & Safe Teardown
# =============================================================================
def _pids_for_bundle(bundle: str) -> set[int]:
    from cuop.collectors import win_uia

    want = bundle.strip().lower()
    return {a.pid for a in win_uia.running_apps() if (a.bundle_id or "").lower() == want}


def _protected_pids_for_bundle(bundle: str) -> set[int]:
    from cuop.collectors import win_system, win_uia

    want = bundle.strip().lower()
    return {
        a.pid
        for a in win_uia.running_apps()
        if (a.bundle_id or "").lower() == want and win_system.protected(a)
    }


def _terminate_pids(pids: Sequence[int], *, graceful_timeout: float = 4.0) -> None:
    from cuop.collectors import win_system

    for pid in pids:
        if not win_system.alive(pid):
            continue
        win_system.terminate(pid, force=False)
        if not win_system.wait_until(lambda p=pid: not win_system.alive(p), graceful_timeout):
            win_system.terminate(pid, force=True)
            win_system.wait_until(lambda p=pid: not win_system.alive(p), 2.0)


def _wait_for_chromium_ready(cuop_home: Path, timeout_s: float = 12.0) -> None:
    from cuop.desktop import commands as C

    old_home = os.environ.get("CUOP_HOME")
    old_allow = os.environ.get("CUOP_ALLOW_APPS")
    old_overlay = os.environ.get("CUOP_OVERLAY")
    deadline = time.monotonic() + timeout_s
    try:
        os.environ["CUOP_HOME"] = str(cuop_home)
        os.environ["CUOP_ALLOW_APPS"] = "chrome.exe"
        os.environ["CUOP_OVERLAY"] = "0"
        ctx = C.Ctx(fmt="text")
        while time.monotonic() < deadline:
            try:
                snap = C.snapshot(ctx, app="chrome.exe", timeout_ms=5000)
                if "한빛그룹웨어" in str(snap.get("text") or ""):
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.8)
    finally:
        for k, v in (("CUOP_HOME", old_home), ("CUOP_ALLOW_APPS", old_allow), ("CUOP_OVERLAY", old_overlay)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def run_one(
    agent: str,
    task_key: str,
    http_srv: LocalPagesServer,
    *,
    claude_model: str = DEFAULT_CLAUDE_MODEL,
    codex_model: str = DEFAULT_CODEX_MODEL,
    effort: str = DEFAULT_EFFORT,
    timeout_s: int | None = None,
    budget_usd: float = DEFAULT_BUDGET_USD,
    overlay: bool = False,
) -> dict[str, Any]:
    """Run one isolated live benchmark execution for W1 or W2 and auto-grade 6/6."""
    if sys.platform != "win32":
        raise RuntimeError("Live Windows benchmark runs require Windows (sys.platform == 'win32')")
    if agent not in ("claude", "codex"):
        raise ValueError(f"Unsupported agent: {agent!r}")
    spec = SCENARIOS[task_key]
    effective_timeout = timeout_s or spec.timeout_s
    run_id = uuid.uuid4().hex[:8]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    step_log = OUT_DIR / f"steps-{agent}.jsonl"

    # Guard: never hijack pre-existing user instances of target apps.
    preexisting: dict[str, list[int]] = {}
    before_by_bundle: dict[str, set[int]] = {}
    for bundle in spec.check_bundles:
        pids = _pids_for_bundle(bundle)
        before_by_bundle[bundle] = pids
        if pids:
            preexisting[bundle] = sorted(pids)
    if preexisting:
        return {
            "date": datetime.now().isoformat(timespec="seconds"),
            "run_id": run_id,
            "agent": agent,
            "task": task_key,
            "model": claude_model if agent == "claude" else codex_model,
            "valid": False,
            "passed": False,
            "grade": {"score": 0, "max_score": 6, "ok": False},
            "seconds": 0.0,
            "error": f"setup: target app already running ({preexisting}); refusing to touch user apps",
        }

    from cuop.collectors import win_system
    from cuop.desktop import commands as C
    from cuop.desktop import system as S

    chrome_proc: subprocess.Popen[bytes] | None = None
    owned_by_bundle: dict[str, list[int]] = {}
    http_srv.clear()

    with (
        tempfile.TemporaryDirectory(prefix=f"cuop-cmp-home-{agent}-{task_key}-") as home_str,
        tempfile.TemporaryDirectory(prefix=f"cuop-cmp-work-{agent}-{task_key}-") as work_str,
    ):
        cuop_home = Path(home_str)
        work_dir = Path(work_str)
        mcp_env = wsa.build_cuop_mcp_env(cuop_home, spec.allow_apps, run_id, step_log, overlay=overlay)

        xlsx_path: Path | None = None
        txt_path: Path | None = None
        initial_xlsx_mtime: float | None = None

        old_home = os.environ.get("CUOP_HOME")
        old_allow = os.environ.get("CUOP_ALLOW_APPS")
        old_overlay = os.environ.get("CUOP_OVERLAY")
        try:
            if task_key == "w1":
                chrome_exe = resolve_chromium_exe()
                profile_dir = work_dir / "chrome-profile"
                profile_dir.mkdir(parents=True, exist_ok=True)
                url = f"{http_srv.base_url}/groupware_ktx.html"
                chrome_proc = subprocess.Popen(
                    build_chromium_launch_args(chrome_exe, profile_dir, url),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(1.5)
                _wait_for_chromium_ready(work_dir / "probe-home", timeout_s=12.0)
                cur = _pids_for_bundle("chrome.exe")
                prot = _protected_pids_for_bundle("chrome.exe")
                owned_by_bundle["chrome.exe"] = sorted((cur - before_by_bundle["chrome.exe"]) - prot)
                prompt = build_scenario_prompt("w1")
            else:
                xlsx_path = make_w2_excel(work_dir / f"w2-expense-{run_id}.xlsx")
                initial_xlsx_mtime = xlsx_path.stat().st_mtime
                txt_path = work_dir / f"w2-report-{run_id}.txt"
                txt_path.write_text("", encoding="utf-8")

                os.environ["CUOP_HOME"] = str(work_dir / "launch-home")
                os.environ["CUOP_ALLOW_APPS"] = mcp_env["CUOP_ALLOW_APPS"]
                os.environ["CUOP_OVERLAY"] = "0"
                ctx = C.Ctx(fmt="text")
                excel_exe = win_system.app_path("excel.exe")
                notepad_exe = win_system.app_path("notepad.exe")
                S.launch(ctx, excel_exe, arg=["/e", str(xlsx_path)], activate=False, timeout=25000)
                S.launch(ctx, notepad_exe, arg=[str(txt_path)], activate=False, timeout=20000)
                time.sleep(3.5)

                for bundle in ("excel.exe", "notepad.exe"):
                    cur = _pids_for_bundle(bundle)
                    prot = _protected_pids_for_bundle(bundle)
                    owned_by_bundle[bundle] = sorted((cur - before_by_bundle[bundle]) - prot)
                prompt = build_scenario_prompt("w2", xlsx_path=xlsx_path, txt_path=txt_path)

            # Restore parent env before invoking agent CLI.
            for k, v in (("CUOP_HOME", old_home), ("CUOP_ALLOW_APPS", old_allow), ("CUOP_OVERLAY", old_overlay)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

            t0 = time.perf_counter()
            if agent == "claude":
                events, error, stderr = wsa._run_claude_agent(  # pyright: ignore[reportPrivateUsage]
                    prompt,
                    mcp_env,
                    model=claude_model,
                    effort=effort,
                    budget_usd=budget_usd,
                    timeout_s=effective_timeout,
                )
                metrics = wsa.parse_claude_jsonl(events)
            else:
                events, error, stderr = wsa._run_codex_agent(  # pyright: ignore[reportPrivateUsage]
                    prompt,
                    mcp_env,
                    model=codex_model,
                    effort=effort,
                    timeout_s=effective_timeout,
                )
                metrics = wsa.parse_codex_jsonl(events)
            seconds = round(time.perf_counter() - t0, 1)

            raw_log = OUT_DIR / "runs" / f"{task_key}-{agent}-{run_id}.jsonl"
            raw_log.parent.mkdir(parents=True, exist_ok=True)
            raw_log.write_text(
                "".join(json.dumps(wsa.strip_large_payloads(e), ensure_ascii=False) + "\n" for e in events),
                encoding="utf-8",
            )

            # For W2, close our owned Excel/Notepad cleanly BEFORE openpyxl reads xlsx (avoids Windows file lock).
            if task_key == "w2":
                if owned_by_bundle.get("notepad.exe"):
                    wsa._close_notepad_tab_safely(work_dir / "close-home", ("notepad.exe",))  # pyright: ignore[reportPrivateUsage]
                for bundle in ("excel.exe", "notepad.exe"):
                    pids = owned_by_bundle.pop(bundle, [])
                    _terminate_pids(pids, graceful_timeout=5.0)
                time.sleep(0.5)
                assert xlsx_path is not None and txt_path is not None
                grade = grade_w2(xlsx_path, txt_path, initial_xlsx_mtime=initial_xlsx_mtime)
            else:
                grade = grade_w1(http_srv.latest("/submit"))

            if error is None and stderr.strip() and not events:
                error = stderr.strip()[-240:]

            valid = not metrics["violations"]
            return {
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
        finally:
            for k, v in (("CUOP_HOME", old_home), ("CUOP_ALLOW_APPS", old_allow), ("CUOP_OVERLAY", old_overlay)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            if owned_by_bundle.get("notepad.exe"):
                wsa._close_notepad_tab_safely(work_dir / "close-home", ("notepad.exe",))  # pyright: ignore[reportPrivateUsage]
            for bundle in list(owned_by_bundle):
                # Re-scan any child PIDs spawned during the run for this bundle (e.g. Chromium renderer helpers).
                cur = _pids_for_bundle(bundle)
                prot = _protected_pids_for_bundle(bundle)
                all_owned = sorted(((cur - before_by_bundle[bundle]) | set(owned_by_bundle[bundle])) - prot)
                _terminate_pids(all_owned, graceful_timeout=4.0)
            if chrome_proc is not None:
                try:
                    chrome_proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    chrome_proc.kill()
                    chrome_proc.wait(timeout=3.0)


def format_compare_table(rows: Sequence[dict[str, Any]]) -> str:
    """Format W1/W2 benchmark results as a Markdown summary table."""
    return wsa.format_results_table(rows)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Real-world Windows multi-app benchmark harness (W1 & W2) for Claude Code & Codex + CUOP MCP."
    )
    parser.add_argument("--agent", choices=("claude", "codex", "both"), default="both")
    parser.add_argument("--tasks", nargs="+", choices=tuple(SCENARIOS.keys()), default=list(SCENARIOS.keys()))
    parser.add_argument("--claude-model", default=DEFAULT_CLAUDE_MODEL)
    parser.add_argument("--codex-model", default=DEFAULT_CODEX_MODEL)
    parser.add_argument("--effort", default=DEFAULT_EFFORT)
    parser.add_argument("--timeout", type=int, default=None)
    parser.add_argument("--budget-usd", type=float, default=DEFAULT_BUDGET_USD)
    parser.add_argument("--overlay", action="store_true")
    parser.add_argument("--out", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    agents = ["claude", "codex"] if args.agent == "both" else [args.agent]
    http_srv = LocalPagesServer(PAGES_DIR)
    http_srv.start()
    rows: list[dict[str, Any]] = []
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        for task_key in args.tasks:
            for agent in agents:
                print(f"[RUN] task={task_key} agent={agent} ...", flush=True)
                row = run_one(
                    agent,
                    task_key,
                    http_srv,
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
                    f"({g.get('score', 0)}/{g.get('max_score', 6)}) "
                    f"in {row.get('seconds', 0):.1f}s, turns={row.get('turns', 0)}, "
                    f"tools={row.get('tool_calls', 0)}, tokens={row.get('total_tokens', 0):,}, "
                    f"cost=${float(row.get('cost_usd') or 0):.4f} "
                    f"grade={json.dumps(g, ensure_ascii=False)}",
                    flush=True,
                )
    finally:
        http_srv.stop()
    print("\n" + format_compare_table(rows))
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved compare summary JSON -> {args.out}")
    return 0 if rows and all(r.get("passed") for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
