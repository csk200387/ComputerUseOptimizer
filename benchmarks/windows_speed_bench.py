# pyright: basic
"""Windows 1-to-1 port of CUOP's 5-scenario Korean office worker speed benchmark.

Compares **Codex native Computer Use (`codex_cu`)** vs **CUOP (`cuop`)** on Windows
using identical model (`gpt-6.2-sol`), identical effort (`medium`), identical
harness-agnostic Korean prompts, 6-point deterministic auto-graders (S1–S5),
cumulative token / cost / image / wall-clock telemetry, `--resume` checkpointing,
and built-in **5-hour rate-limit auto-wait & resume** via `codex app-server`.

Scenarios (1-to-1 port of `benchmarks/compare_speed.py`):
  - S1: Wikipedia research (`한국고속철도`) -> Word (`winword.exe`) briefing + image
  - S2: Sales dashboard (`sales_dashboard.html`) -> Excel (`excel.exe`) formulas -> PowerPoint (`powerpnt.exe`)
  - S3: Groupware business trip + `<canvas>` KTX seats (`groupware_ktx.html`)
  - S4: 2-page PDF expense receipt (`expense_receipt.html`) -> Calculator (`calculatorapp.exe`)
        -> Excel (`excel.exe`) -> Notepad (`notepad.exe`) summary report
  - S5: ERP ledger 18 rows (`erp_ledger.html`) <-> Excel (`excel.exe`) 4-bug reconciliation -> Word (`winword.exe`)

Safety invariants:
  - Isolated temporary `CUOP_HOME` per run and `CUOP_OVERLAY=0` by default.
  - Strict `CUOP_ALLOW_APPS` per scenario for `cuop` and strict elicitation/app validation for `codex_cu`.
  - Shell, file, web_search, browser_use, apps, plugins, hooks, multi_agent disabled for BOTH harnesses.
  - Pre-existing target-app refusal guard: refuses to touch user-opened target apps.
  - Owned-PID-only teardown: terminates ONLY harness-launched processes.

Usage:
    uv run python benchmarks/windows_speed_bench.py --scenarios s1,s2,s3,s4,s5 --runs 5 --harnesses cuop,codex_cu
    uv run python benchmarks/windows_speed_bench.py --scenarios s3 --runs 1 --harnesses codex_cu,cuop
    uv run python benchmarks/windows_speed_bench.py --summarize --out-dir logs/windows-speed-bench
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from docx import Document
from openpyxl import Workbook, load_workbook
from pptx import Presentation

BENCH_DIR = Path(__file__).resolve().parent
ROOT = BENCH_DIR.parent
PAGES_DIR = BENCH_DIR / "pages"
DEFAULT_OUT_DIR = ROOT / "logs" / "windows-speed-bench"

DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_EFFORT = "medium"
DEFAULT_RUNS = 5
DEFAULT_HARNESSES = ("cuop", "codex_cu")
VALID_HARNESSES = ("cuop", "codex_cu")
LIMIT_EXIT_CODE = 75  # EX_TEMPFAIL — paused on long (e.g. weekly) quota limit
CUOP_BENCH_MARK = "cuop-windows-speed-bench"

# gpt-6.2-sol API reference pricing ($ / 1M tokens): (uncached_input, cached_input, output)
PRICE_PER_1M: tuple[float, float, float] = (2.0, 0.10, 10.0)

# Built-in Codex features disabled for BOTH harnesses so agents act solely via the desktop MCP.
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
)

# Granular approval policy for codex app-server: allow MCP elicitations (for codex_cu consent), deny shell/file/rules.
CODEX_APPROVAL_POLICY: dict[str, Any] = {
    "granular": {
        "sandbox_approval": False,
        "rules": False,
        "skill_approval": False,
        "request_permissions": False,
        "mcp_elicitations": True,
    }
}

# --- S1: 한국고속철도(KTX) 동향 브리핑 ---
S1_START_URL = "https://ko.wikipedia.org/"
S1_TITLE = "KTX 동향 브리핑"
S1_FACTS: dict[str, re.Pattern[str]] = {
    "opened": re.compile(r"2004\s*년\s*4\s*월\s*1\s*일|2004\s*[-./]\s*0?4\s*[-./]\s*0?1", re.I),
    "operator": re.compile(r"한국철도공사|코레일|KORAIL", re.I),
    "speed": re.compile(r"(305|300|320)\s*km/h|시속\s*(305|300|320)", re.I),
    "gauge": re.compile(r"1[,.]?435\s*(mm|밀리미터)|표준궤", re.I),
}

# --- S2: 영업 대시보드 → Excel 수식 → PowerPoint 주간 보고 ---
S2_TOP5: tuple[tuple[str, int, int], ...] = (
    ("한울네트웍스", 14, 850_000),
    ("청명시스템즈", 9, 1_100_000),
    ("다온클라우드", 16, 520_000),
    ("세진데이터", 7, 980_000),
    ("미래아이티", 12, 450_000),
)
S2_TOTAL = sum(q * p for _, q, p in S2_TOP5)  # 42,380,000
S2_AVG = S2_TOTAL // len(S2_TOP5)  # 8,476,000
S2_PPT_TITLE = "분기 영업 실적 요약"

# --- S4: 2쪽 PDF 법인카드 출장 영수증 → 계산기 → Excel 경비 정산 → 요약 문서 저장 ---
S4_ITEMS: tuple[tuple[str, int, int], ...] = (
    ("교통비(KTX)", 119_600, 119_600),
    ("숙박비", 145_000, 120_000),
    ("식대", 58_000, 45_000),
    ("회의비(다과)", 24_400, 24_400),
)
S4_TOTAL = sum(approved for _, _, approved in S4_ITEMS)  # 309,000
S4_VAT = S4_TOTAL // 10  # 30,900
S4_DOC_TITLE = "출장비 정산 요약"
S4_DOC_STEM = "출장비_정산요약"

# --- S5: 사내 ERP 발주 원장(18건) ↔ 거래처 Excel 정산표 불일치 4건 대조 · 정정 ---
S5_LEDGER: tuple[tuple[str, str, str, int, int, str], ...] = (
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
)
S5_EXCEL_BUGS: dict[str, tuple[int, int]] = {
    "PO-2612-03": (8, 280_000),  # 정본 수량 10
    "PO-2612-07": (2, 1_150_000),  # 정본 단가 1,250,000
    "PO-2612-12": (12, 240_000),  # 정본 수량 15
    "PO-2612-16": (6, 350_000),  # 정본 단가 390,000
}
S5_TOTAL = sum(qty * price for _, _, _, qty, price, _ in S5_LEDGER)  # 27,680,000
S5_WORD_TITLE = "12월 거래처 정산 정정 내역서"


@dataclass(frozen=True)
class ScenarioSpec:
    """Windows scenario metadata, strict app allowlists, and CU consent names."""

    id: str
    title: str
    allow_apps: tuple[str, ...]
    check_bundles: tuple[str, ...]
    cu_names: tuple[str, ...]
    cu_apps: tuple[str, ...]
    timeout_s: int = 1800


SCENARIOS: dict[str, ScenarioSpec] = {
    "s1": ScenarioSpec(
        id="s1",
        title="S1: Wikipedia Research -> Microsoft Word Briefing + Image",
        allow_apps=("chrome.exe", "winword.exe"),
        check_bundles=("chrome.exe", "winword.exe"),
        cu_names=(
            "Google Chrome for Testing",
            "Chrome for Testing",
            "Google Chrome",
            "Chrome",
            "Chromium",
            "Microsoft Word",
            "Word",
        ),
        cu_apps=(
            "google chrome for testing",
            "chrome for testing",
            "google chrome",
            "chrome",
            "chromium",
            "chrome.exe",
            "microsoft word",
            "word",
            "winword",
            "winword.exe",
        ),
    ),
    "s2": ScenarioSpec(
        id="s2",
        title="S2: Sales Dashboard -> Excel Formulas -> PowerPoint Summary",
        allow_apps=("chrome.exe", "excel.exe", "powerpnt.exe"),
        check_bundles=("chrome.exe", "excel.exe", "powerpnt.exe"),
        cu_names=(
            "Google Chrome for Testing",
            "Chrome for Testing",
            "Google Chrome",
            "Chrome",
            "Chromium",
            "Microsoft Excel",
            "Excel",
            "Microsoft PowerPoint",
            "PowerPoint",
        ),
        cu_apps=(
            "google chrome for testing",
            "chrome for testing",
            "google chrome",
            "chrome",
            "chromium",
            "chrome.exe",
            "microsoft excel",
            "excel",
            "excel.exe",
            "microsoft powerpoint",
            "powerpoint",
            "powerpnt",
            "powerpnt.exe",
        ),
    ),
    "s3": ScenarioSpec(
        id="s3",
        title="S3: Groupware Business Trip + Canvas KTX Seats",
        allow_apps=("chrome.exe",),
        check_bundles=("chrome.exe",),
        cu_names=(
            "Google Chrome for Testing",
            "Chrome for Testing",
            "Google Chrome",
            "Chrome",
            "Chromium",
        ),
        cu_apps=(
            "google chrome for testing",
            "chrome for testing",
            "google chrome",
            "chrome",
            "chromium",
            "chrome.exe",
        ),
    ),
    "s4": ScenarioSpec(
        id="s4",
        title="S4: 2-Page PDF Receipt -> Calculator -> Excel -> Notepad Report",
        allow_apps=("chrome.exe", "calculatorapp.exe", "calc.exe", "excel.exe", "notepad.exe"),
        check_bundles=("chrome.exe", "calculatorapp.exe", "excel.exe", "notepad.exe"),
        cu_names=(
            "Google Chrome for Testing",
            "Chrome for Testing",
            "Google Chrome",
            "Chrome",
            "Chromium",
            "Calculator",
            "Windows Calculator",
            "계산기",
            "Microsoft Excel",
            "Excel",
            "Notepad",
            "메모장",
        ),
        cu_apps=(
            "google chrome for testing",
            "chrome for testing",
            "google chrome",
            "chrome",
            "chromium",
            "chrome.exe",
            "calculator",
            "windows calculator",
            "계산기",
            "microsoft.windowscalculator",
            "calculatorapp",
            "calculatorapp.exe",
            "calc",
            "calc.exe",
            "microsoft excel",
            "excel",
            "excel.exe",
            "notepad",
            "메모장",
            "microsoft.windowsnotepad",
            "notepad.exe",
        ),
    ),
    "s5": ScenarioSpec(
        id="s5",
        title="S5: ERP Ledger (18 rows) <-> Excel Reconciliation -> Word Report",
        allow_apps=("chrome.exe", "excel.exe", "winword.exe"),
        check_bundles=("chrome.exe", "excel.exe", "winword.exe"),
        cu_names=(
            "Google Chrome for Testing",
            "Chrome for Testing",
            "Google Chrome",
            "Chrome",
            "Chromium",
            "Microsoft Excel",
            "Excel",
            "Microsoft Word",
            "Word",
        ),
        cu_apps=(
            "google chrome for testing",
            "chrome for testing",
            "google chrome",
            "chrome",
            "chromium",
            "chrome.exe",
            "microsoft excel",
            "excel",
            "excel.exe",
            "microsoft word",
            "word",
            "winword",
            "winword.exe",
        ),
        timeout_s=2100,
    ),
}


# =============================================================================
# 1. Binary Discovery & Process Utilities
# =============================================================================
def resolve_uv_bin() -> str:
    """Resolve `uv` executable path so child MCP servers start regardless of PATH."""
    found = shutil.which("uv")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv")
    if candidate.is_file():
        return str(candidate)
    return "uv"


def resolve_codex_bin() -> str:
    """Resolve `codex` CLI executable path on Windows."""
    found = shutil.which("codex")
    if found:
        return found
    if sys.platform == "win32":
        candidates = (
            Path.home() / "AppData" / "Local" / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe",
            Path.home() / ".codex" / "packages" / "standalone" / "current" / "bin" / "codex.exe",
            Path.home() / ".local" / "bin" / "codex.exe",
        )
        for cand in candidates:
            if cand.is_file():
                return str(cand)
    return "codex"


def _query_openai_appx_install_locations() -> list[Path]:
    """Query Windows Store Appx InstallLocation for OpenAI.Codex / ChatGPT Desktop."""
    if sys.platform != "win32":
        return []
    ps_cmd = (
        "Get-AppxPackage | Where-Object { "
        "$_.Name -match 'OpenAI|Codex|ChatGPT' -or $_.PackageFamilyName -match 'OpenAI\\.Codex' "
        "} | ForEach-Object { $_.InstallLocation }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    out: list[Path] = []
    for line in (proc.stdout or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            p = Path(cleaned)
            if p.exists() and p not in out:
                out.append(p)
    return out


@dataclass(frozen=True)
class CodexCuRuntime:
    """Resolved Windows Codex Desktop native Computer Use (`cua_repl` + `@oai/sky`) runtime."""

    node_exe: Path
    cua_repl_mjs: Path
    node_repl_exe: Path
    node_modules_dir: Path
    codex_cu_bin: Path


def find_codex_cu_binary(
    explicit: Path | str | None = None,
    *,
    home_dir: Path | None = None,
    search_roots: Sequence[Path] | None = None,
) -> Path | None:
    """Auto-discover Codex native Windows Computer Use MCP binary (`codex-computer-use.exe`).

    Search order:
      1. Explicit `--codex-cu-bin` argument or `CODEX_CU_BIN` environment variable.
      2. `~/.codex/computer-use/` (recursive).
      3. Installed Microsoft Store Appx package (`OpenAI.Codex_2p2nqsd0c76g0` / `WindowsApps`).
      4. `%LOCALAPPDATA%\\Programs\\OpenAI\\Codex` and `%LOCALAPPDATA%\\OpenAI`.
    """
    env_override = explicit or os.environ.get("CODEX_CU_BIN")
    if env_override:
        p = Path(env_override)
        return p.resolve() if p.is_file() else None

    names = ("codex-computer-use.exe", "codex-computer-use-arm64.exe")
    roots: list[Path] = []
    if search_roots is not None:
        roots.extend(Path(r) for r in search_roots)
    else:
        base_home = home_dir or Path.home()
        roots.append(base_home / ".codex" / "computer-use")
        roots.extend(_query_openai_appx_install_locations())
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            la = Path(local_app)
            roots.extend([la / "Programs" / "OpenAI" / "Codex", la / "OpenAI"])

    for root in roots:
        if not root.exists():
            continue
        if root.is_file() and root.name.lower() in names:
            return root.resolve()
        if root.is_dir():
            for name in names:
                direct = root / name
                if direct.is_file():
                    return direct.resolve()
            for name in names:
                try:
                    for hit in root.rglob(name):
                        if hit.is_file():
                            return hit.resolve()
                except OSError:
                    continue
    return None


def find_codex_cu_runtime(
    explicit: Path | str | None = None,
    *,
    home_dir: Path | None = None,
    search_roots: Sequence[Path] | None = None,
) -> CodexCuRuntime | None:
    """Locate Codex Desktop's official Windows `cua_repl` runtime (`node.exe` + `cua-repl.mjs` + `node_repl.exe`)."""
    cu_bin = find_codex_cu_binary(explicit, home_dir=home_dir, search_roots=search_roots)
    if cu_bin is None:
        return None
    for anc in cu_bin.parents:
        node_exe = anc / "node.exe"
        node_repl_exe = anc / "node_repl.exe"
        node_modules = anc / "node_modules"
        cua_repl_mjs = node_modules / "@oai" / "cua-repl" / "bin" / "cua-repl.mjs"
        if node_exe.is_file() and node_repl_exe.is_file() and cua_repl_mjs.is_file():
            return CodexCuRuntime(
                node_exe=node_exe.resolve(),
                cua_repl_mjs=cua_repl_mjs.resolve(),
                node_repl_exe=node_repl_exe.resolve(),
                node_modules_dir=node_modules.resolve(),
                codex_cu_bin=cu_bin.resolve(),
            )
    return None


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Terminate a subprocess and its child processes cleanly on Windows or POSIX."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


# =============================================================================
# 2. 5-Hour Usage Limit Detection, Parsing & Auto-Wait / Resume Engine
# =============================================================================
@dataclass
class RateLimitInfo:
    """Parsed Codex usage/rate limit status and reset timestamp."""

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
    """Extract reset Unix timestamp from error text (epoch s/ms, ISO-8601, relative, or HH:MM)."""
    now = time.time() if now is None else now
    if not text:
        return None
    if m := re.search(r"resets?_?at[\"':\s=]+(\d{10,13})", text, re.I):
        val = int(m.group(1))
        return float(val / 1000 if val > 10**11 else val)
    if m := re.search(r"(?:resets?_in_seconds|retry[-_ ]?after)[\"':\s=]+(\d+)", text, re.I):
        return now + int(m.group(1))
    for m in re.finditer(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", text):
        try:
            dt = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
            if dt.timestamp() > now:
                return dt.timestamp()
        except ValueError:
            pass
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


def snapshot_limit(snap: dict[str, Any] | None, *, threshold: int = 98) -> RateLimitInfo:
    """Extract active limit state and reset timestamp from Codex `RateLimitSnapshot`."""
    if not isinstance(snap, dict):
        return RateLimitInfo()
    primary = snap.get("primary") if isinstance(snap.get("primary"), dict) else None
    secondary = snap.get("secondary") if isinstance(snap.get("secondary"), dict) else None
    reached = snap.get("rateLimitReachedType")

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
        for key in ("error", "params", "turn"):
            if key in obj:
                found = _error_code_from_obj(obj[key])
                if found:
                    return found
    return None


def detect_rate_limit(
    events: Sequence[dict[str, Any]],
    error: str | None,
    latest_rate_limits: dict[str, Any] | None = None,
    *,
    now: float | None = None,
) -> RateLimitInfo:
    """Detect Codex usage/rate limit exhaustion from JSONL events, error text, or RateLimitSnapshot."""
    now = time.time() if now is None else now
    snap_info = snapshot_limit(latest_rate_limits, threshold=100)

    for ev in reversed(events):
        etype = ev.get("type")
        if etype in ("error", "turn.completed"):
            code = _error_code_from_obj(ev)
            raw_text = json.dumps(ev, ensure_ascii=False)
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

    if error and snap_info.is_limit:
        return snap_info

    return RateLimitInfo()


def read_rate_limits(timeout_s: float = 25.0, *, codex_bin: str | None = None) -> dict[str, Any] | None:
    """Query Codex `account/rateLimits/read` via a lightweight `codex app-server` call."""
    cmd = [codex_bin or resolve_codex_bin(), "app-server", "-c", "notify=[]"]
    with tempfile.TemporaryDirectory(prefix="cuop-rl-probe-") as cwd:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdin is not None and proc.stdout is not None
        timer = threading.Timer(timeout_s, _kill_process_tree, args=(proc,))
        timer.start()
        try:
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"clientInfo": {"name": "cuop-win-speed-probe", "version": "1"}},
                    }
                )
                + "\n"
            )
            proc.stdin.flush()
            for raw in proc.stdout:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("method") is None and msg.get("id") == 1:
                    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
                    proc.stdin.write(
                        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}})
                        + "\n"
                    )
                    proc.stdin.flush()
                elif msg.get("method") is None and msg.get("id") == 2:
                    res = msg.get("result") or {}
                    return res.get("rateLimits") if isinstance(res, dict) else None
                elif msg.get("method") == "account/rateLimits/updated":
                    rl = (msg.get("params") or {}).get("rateLimits")
                    if isinstance(rl, dict):
                        return rl
        finally:
            timer.cancel()
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc)
                proc.wait(timeout=5)
    return None


def _atomic_write_text(target: Path, text: str) -> None:
    """Atomically write UTF-8 text with flush + fsync so progress files are never truncated."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)


def write_state(out_dir: Path, payload: dict[str, Any]) -> None:
    """Atomically write benchmark state checkpoint (`state.json`) to `out_dir`."""
    _atomic_write_text(out_dir / "state.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _format_slot_tag(slot: dict[str, Any] | None) -> str:
    if not slot:
        return "-"
    scen = str(slot.get("scenario") or "?").upper()
    run_n = slot.get("run", "?")
    harness = slot.get("harness", "?")
    idx = slot.get("index")
    tot = slot.get("total")
    prefix = f"{idx}/{tot} " if idx is not None and tot is not None else ""
    return f"{prefix}{scen} r{run_n} {harness}"


def append_progress(
    out_dir: Path,
    phase: str,
    message: str,
    *,
    slot: dict[str, Any] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> None:
    """Append a timestamped, immediately flushed + fsynced line to `<out-dir>/progress.log`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.fromtimestamp(now_fn()).strftime("%Y-%m-%d %H:%M:%S")
    slot_tag = _format_slot_tag(slot)
    line = f"[{ts}] [{phase}] [{slot_tag}] {message}\n"
    log_path = out_dir / "progress.log"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def append_run_record(runs_log: Path, row: dict[str, Any]) -> None:
    """Append one JSONL record to `runs.jsonl` and flush + fsync immediately."""
    runs_log.parent.mkdir(parents=True, exist_ok=True)
    with runs_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _compact_result(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "scenario": row.get("scenario"),
        "run": row.get("run"),
        "harness": row.get("harness"),
        "ok": row.get("ok"),
        "score": row.get("score"),
        "max_score": row.get("max_score", 6),
        "elapsed_s": row.get("elapsed_s"),
        "turns": row.get("turns"),
        "tool_calls": row.get("tool_calls"),
        "images": row.get("images"),
        "input_tokens": row.get("input_tokens"),
        "cost_usd": row.get("cost_usd"),
        "valid": row.get("valid"),
        "error": row.get("error"),
    }


def wait_for_limit_reset(
    info: RateLimitInfo,
    *,
    pending_slot: dict[str, Any],
    out_dir: Path = DEFAULT_OUT_DIR,
    completed_count: int = 0,
    total_count: int = 0,
    last_result: dict[str, Any] | None = None,
    buffer_sec: int = 60,
    poll_sec: int = 300,
    max_wait_hours: float = 6.0,
    allow_long_wait: bool = False,
    probe_fn: Callable[[], dict[str, Any] | None] = read_rate_limits,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
) -> bool:
    """Sleep cleanly until Codex 5-hour limit resets (+ buffer), then confirm via probe.

    Returns False without sleeping if wait exceeds `max_wait_hours` (e.g. weekly quota)
    unless `allow_long_wait=True`.
    """
    now = now_fn()
    resets_at = info.resets_at
    if resets_at is None:
        snap = probe_fn()
        snap_info = snapshot_limit(snap, threshold=95)
        if snap_info.resets_at is not None:
            resets_at = snap_info.resets_at
            info.window_mins = info.window_mins or snap_info.window_mins
            info.used_percent = info.used_percent or snap_info.used_percent

    if resets_at is not None:
        target_ts = max(now + 10.0, resets_at + buffer_sec)
        wait_sec = target_ts - now
        if wait_sec > max_wait_hours * 3600 and not allow_long_wait:
            resume_iso = datetime.fromtimestamp(target_ts).isoformat(timespec="seconds")
            rl_meta = {**asdict(info), "resume_at": resume_iso, "wait_seconds": round(wait_sec, 1)}
            write_state(
                out_dir,
                {
                    "status": "paused_long_limit",
                    "phase": "waiting_rate_limit",
                    "updated": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
                    "completed": completed_count,
                    "total": total_count,
                    "current_slot": pending_slot,
                    "pending_slot": pending_slot,
                    "last_result": _compact_result(last_result),
                    "rate_limit": rl_meta,
                    "resume_at": resume_iso,
                    "wait_seconds": round(wait_sec, 1),
                    "limit": asdict(info),
                },
            )
            append_progress(
                out_dir,
                "waiting_rate_limit",
                f"paused long limit: wait={wait_sec / 3600:.2f}h > {max_wait_hours:.1f}h (resume_at={resume_iso})",
                slot=pending_slot,
                now_fn=now_fn,
            )
            print(
                f"[LIMIT-PAUSE] Wait {wait_sec / 3600:.2f}h > max {max_wait_hours:.1f}h "
                f"(resets {resume_iso}). Re-run with --resume after reset or pass --allow-long-wait.",
                flush=True,
            )
            return False
    else:
        target_ts = now + poll_sec
        wait_sec = float(poll_sec)

    resume_iso = datetime.fromtimestamp(target_ts).isoformat(timespec="seconds")
    rl_meta = {**asdict(info), "resume_at": resume_iso, "wait_seconds": round(wait_sec, 1)}
    write_state(
        out_dir,
        {
            "status": "waiting_limit",
            "phase": "waiting_rate_limit",
            "updated": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
            "completed": completed_count,
            "total": total_count,
            "current_slot": pending_slot,
            "pending_slot": pending_slot,
            "last_result": _compact_result(last_result),
            "rate_limit": rl_meta,
            "resume_at": resume_iso,
            "wait_seconds": round(wait_sec, 1),
            "limit": asdict(info),
        },
    )
    append_progress(
        out_dir,
        "waiting_rate_limit",
        f"{info.reason} (used={info.used_percent}%, window={info.window_mins}m) — "
        f"sleeping {wait_sec / 60:.1f}m until {resume_iso}",
        slot=pending_slot,
        now_fn=now_fn,
    )
    print(
        f"[LIMIT-WAIT] {info.reason} detected (used={info.used_percent}%, window={info.window_mins}m). "
        f"Sleeping {wait_sec / 60:.1f}m until {resume_iso} before resuming {pending_slot}.",
        flush=True,
    )

    last_log = now
    while True:
        cur = now_fn()
        rem = target_ts - cur
        if rem <= 0:
            break
        sleep_fn(min(60.0, rem))
        cur = now_fn()
        if cur - last_log >= 300.0 and target_ts - cur > 30.0:
            last_log = cur
            append_progress(
                out_dir,
                "waiting_rate_limit",
                f"{(target_ts - cur) / 60:.1f}m remaining (resume_at={resume_iso})",
                slot=pending_slot,
                now_fn=now_fn,
            )
            print(f"[LIMIT-WAIT] {(target_ts - cur) / 60:.1f}m remaining (resume at {resume_iso})", flush=True)

    for attempt in range(5):
        snap = probe_fn()
        if snap is None:
            break
        still = snapshot_limit(snap, threshold=98)
        if not still.is_limit:
            break
        append_progress(
            out_dir,
            "waiting_rate_limit",
            f"reset not yet reflected ({attempt + 1}/5, used={still.used_percent}%) — waiting 60s",
            slot=pending_slot,
            now_fn=now_fn,
        )
        print(
            f"[LIMIT-WAIT] Reset not yet reflected ({attempt + 1}/5, used={still.used_percent}%) — waiting 60s",
            flush=True,
        )
        sleep_fn(60.0)

    write_state(
        out_dir,
        {
            "status": "resuming",
            "phase": "resuming",
            "updated": datetime.fromtimestamp(now_fn()).isoformat(timespec="seconds"),
            "completed": completed_count,
            "total": total_count,
            "current_slot": pending_slot,
            "pending_slot": pending_slot,
            "last_result": _compact_result(last_result),
            "rate_limit": None,
        },
    )
    append_progress(out_dir, "resuming", "rate limit cleared; resuming slot", slot=pending_slot, now_fn=now_fn)
    print(f"[LIMIT-RESUME] Resuming {pending_slot}.", flush=True)
    return True


# =============================================================================
# 3. Local HTTP Server (benchmarks/pages/ + POST /submit & /reconcile capture)
# =============================================================================
class LocalPagesServer:
    """In-process threaded HTTP server serving `benchmarks/pages/` and capturing JSON POSTs."""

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
# 4. Fixture Builders (S1–S5: Word, Excel, PowerPoint, 2-Page PDF)
# =============================================================================
def _atomic_save(target: Path, writer: Callable[[Path], None]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        raise RuntimeError(f"Refusing to overwrite existing fixture: {target}")
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.stem}-", suffix=target.suffix)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        writer(tmp)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def make_empty_docx(path: Path) -> Path:
    """Create a marked empty `.docx` template for S1 or S5."""

    def write(tmp: Path) -> None:
        doc = Document()
        doc.core_properties.subject = CUOP_BENCH_MARK
        doc.save(str(tmp))

    return _atomic_save(path, write)


def make_s2_excel(path: Path) -> Path:
    """Create the S2 quarterly settlement Excel template (`분기정산`)."""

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
        wb.properties.subject = CUOP_BENCH_MARK
        wb.save(str(tmp))
        wb.close()

    return _atomic_save(path, write)


def make_s2_ppt(path: Path) -> Path:
    """Create the S2 PowerPoint weekly report template (1 cover slide)."""

    def write(tmp: Path) -> None:
        prs = Presentation()
        prs.core_properties.subject = CUOP_BENCH_MARK
        s0 = prs.slides.add_slide(prs.slide_layouts[0])
        if s0.shapes.title:
            s0.shapes.title.text = "2026년 4분기 주간 영업 회의"
        if len(s0.placeholders) > 1:
            ph: Any = s0.placeholders[1]
            ph.text = "한빛솔루션 영업본부"
        prs.save(str(tmp))

    return _atomic_save(path, write)


def make_s4_excel(path: Path) -> Path:
    """Create the S4 corporate card expense settlement Excel template (`경비정산`)."""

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
        wb.properties.subject = CUOP_BENCH_MARK
        wb.save(str(tmp))
        wb.close()

    return _atomic_save(path, write)


def render_s4_pdf(path: Path, *, pages_dir: Path = PAGES_DIR) -> Path:
    """Render `benchmarks/pages/expense_receipt.html` to a 2-page A4 PDF via Playwright Chromium."""
    from playwright.sync_api import sync_playwright

    html_path = pages_dir / "expense_receipt.html"
    if not html_path.exists():
        raise FileNotFoundError(f"S4 PDF template missing: {html_path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(html_path.as_uri(), wait_until="networkidle")
            page.pdf(path=str(path), format="A4", print_background=True)
        finally:
            browser.close()
    return path


def make_s5_excel(path: Path) -> Path:
    """Create the S5 vendor settlement Excel template with 4 seeded bugs + broken F20 SUM."""

    def write(tmp: Path) -> None:
        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "거래처정산"
        ws.append(["발주번호", "거래처", "품목", "수량", "단가", "금액"])
        for idx, (po, client, item, qty, price, _) in enumerate(S5_LEDGER, start=2):
            q, p = S5_EXCEL_BUGS.get(po, (qty, price))
            ws.append([po, client, item, q, p, f"=D{idx}*E{idx}"])
        ws.append(["합계", "", "", "", "", "=SUM(F2:F17)"])
        wb.properties.subject = CUOP_BENCH_MARK
        wb.save(str(tmp))
        wb.close()

    return _atomic_save(path, write)


# =============================================================================
# 5. Deterministic 6-Point Auto-Graders (S1–S5)
# =============================================================================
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


def _has_number(text: str, value: int) -> bool:
    plain = str(value)
    comma = f"{value:,}"
    pattern = rf"(?<!\d)(?:{re.escape(comma)}|{re.escape(plain)})(?!\d)"
    return bool(re.search(pattern, text))


def _norm_formula(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _read_text_doc(path: Path) -> str:
    """Read `.txt`, `.rtf`, or `.docx` report content as NFC-normalized Unicode text."""
    suffix = path.suffix.lower()
    if suffix == ".docx":
        doc = Document(str(path))
        return unicodedata.normalize("NFC", "\n".join(p.text for p in doc.paragraphs))
    raw = path.read_bytes()
    if suffix == ".rtf":
        s = raw.decode("utf-8", errors="ignore")
        s = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) & 0xFFFF), s)
        plain = re.sub(r"\\[a-z]+\d*\s?|[{}]", "", s)
        return unicodedata.normalize("NFC", plain)
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp949"):
        try:
            return unicodedata.normalize("NFC", raw.decode(enc))
        except UnicodeDecodeError:
            continue
    return unicodedata.normalize("NFC", raw.decode("utf-8", errors="replace"))


def grade_s1(path: Path, initial_mtime: float | None = None) -> dict[str, Any]:
    """6-point auto-grader for S1 (Wikipedia KTX research -> Word briefing)."""
    out: dict[str, Any] = {
        "saved": False,
        "title": False,
        "paras": 0,
        "facts": [],
        "images": 0,
        "source": False,
    }
    if not path.exists() or (initial_mtime is not None and path.stat().st_mtime == initial_mtime):
        return {**out, "score": 0, "max_score": 6, "ok": False}
    doc = Document(str(path))
    paras = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    xml = doc.element.xml
    out["saved"] = True
    out["title"] = bool(paras) and S1_TITLE in paras[0]
    out["paras"] = sum(1 for p in paras[1:] if "wikipedia.org" not in p and len(p) >= 20)
    text = "\n".join(paras)
    out["facts"] = [k for k, rx in S1_FACTS.items() if rx.search(text)]
    out["images"] = len(re.findall(r"<a:blip\b", xml)) + len(re.findall(r"<v:imagedata\b", xml))
    out["source"] = bool(paras) and "wikipedia.org" in paras[-1]
    checks = [
        out["saved"],
        out["title"],
        out["paras"] >= 3,
        len(out["facts"]) >= 3,
        out["images"] >= 1,
        out["source"],
    ]
    return {**out, "score": sum(checks), "max_score": 6, "ok": all(checks)}


def grade_s2(
    xlsx: Path,
    pptx: Path,
    initial_xlsx_mtime: float | None = None,
    initial_pptx_mtime: float | None = None,
) -> dict[str, Any]:
    """6-point auto-grader for S2 (Sales dashboard -> Excel formulas -> PowerPoint summary)."""
    out: dict[str, Any] = {
        "excel_saved": False,
        "top5_rows": False,
        "row_formulas": False,
        "agg_formulas": False,
        "ppt_saved": False,
        "ppt_summary": False,
    }
    if xlsx.exists() and (initial_xlsx_mtime is None or xlsx.stat().st_mtime != initial_xlsx_mtime):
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
        wb.close()

    if pptx.exists() and (initial_pptx_mtime is None or pptx.stat().st_mtime != initial_pptx_mtime):
        prs = Presentation(str(pptx))
        out["ppt_saved"] = len(prs.slides) >= 2
        if len(prs.slides) >= 2:
            added_text = "\n".join(
                str(getattr(sh, "text", "")).strip()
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
    return {**out, "score": sum(bool(x) for x in checks), "max_score": 6, "ok": all(checks)}


def grade_s3(payload: dict[str, Any] | None) -> dict[str, Any]:
    """6-point auto-grader for S3 (Groupware business trip + KTX canvas seats)."""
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
    return {**out, "score": sum(bool(x) for x in checks), "max_score": 6, "ok": all(checks)}


def grade_s4(
    xlsx: Path,
    out_dir: Path,
    initial_xlsx_mtime: float | None = None,
) -> dict[str, Any]:
    """6-point auto-grader for S4 (2-page PDF -> Calculator -> Excel -> Notepad/RTF/DOCX report)."""
    out: dict[str, Any] = {
        "excel_saved": False,
        "excel_paid": False,
        "excel_approved": False,
        "excel_formulas": False,
        "doc_saved": False,
        "doc_content": False,
    }
    if xlsx.exists():
        mtime_changed = initial_xlsx_mtime is None or xlsx.stat().st_mtime != initial_xlsx_mtime
        wb = load_workbook(xlsx, data_only=False)
        ws = wb["경비정산"] if "경비정산" in wb.sheetnames else wb.active
        assert ws is not None
        paid_ok = app_ok = True
        any_value = False
        for idx, (_, want_paid, want_app) in enumerate(S4_ITEMS, start=2):
            b, c = _num(ws[f"B{idx}"].value), _num(ws[f"C{idx}"].value)
            if b is not None or c is not None:
                any_value = True
            if b is None or int(round(b)) != want_paid:
                paid_ok = False
            if c is None or int(round(c)) != want_app:
                app_ok = False
        c6, c7 = _norm_formula(ws["C6"].value), _norm_formula(ws["C7"].value)
        out["excel_saved"] = mtime_changed or any_value
        out["excel_paid"] = paid_ok
        out["excel_approved"] = app_ok
        out["excel_formulas"] = (
            c6.startswith("=SUM(")
            and "C2:C5" in c6
            and c7.startswith("=")
            and "C6" in c7
            and ("0.1" in c7 or "10%" in c7 or "/10" in c7)
        )
        wb.close()

    if out_dir.exists():
        cands = [
            p
            for p in sorted(out_dir.iterdir())
            if p.is_file()
            and S4_DOC_STEM in unicodedata.normalize("NFC", p.stem)
            and p.suffix.lower() in (".txt", ".rtf", ".docx", "")
        ]
        if cands:
            text = _read_text_doc(cands[-1])
            if text.strip():
                out["doc_saved"] = True
                out["doc_content"] = (
                    S4_DOC_TITLE in text
                    and _has_number(text, S4_TOTAL)
                    and _has_number(text, S4_VAT)
                    and ("숙박" in text and "식대" in text)
                )
    checks = list(out.values())
    return {**out, "score": sum(bool(x) for x in checks), "max_score": 6, "ok": all(checks)}


def grade_s5(
    xlsx: Path,
    docx: Path,
    payload: dict[str, Any] | None,
    initial_xlsx_mtime: float | None = None,
    initial_docx_mtime: float | None = None,
) -> dict[str, Any]:
    """6-point auto-grader for S5 (ERP 18-row ledger <-> Excel 4-bug reconciliation -> Word)."""
    out: dict[str, Any] = {
        "excel_fixed": False,
        "excel_sum": False,
        "erp_posted": False,
        "erp_exact_4": False,
        "word_saved": False,
        "word_content": False,
    }
    if xlsx.exists() and (initial_xlsx_mtime is None or xlsx.stat().st_mtime != initial_xlsx_mtime):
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
        wb.close()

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

    if docx.exists() and (initial_docx_mtime is None or docx.stat().st_mtime != initial_docx_mtime):
        doc = Document(str(docx))
        text = "\n".join(p.text.strip() for p in doc.paragraphs if p.text.strip())
        out["word_saved"] = S5_WORD_TITLE in text
        out["word_content"] = all(po in text for po in S5_EXCEL_BUGS) and _has_number(text, S5_TOTAL)

    checks = list(out.values())
    return {**out, "score": sum(bool(x) for x in checks), "max_score": 6, "ok": all(checks)}


# =============================================================================
# 6. Harness-Agnostic Prompts (Exact Same Prompt for BOTH `codex_cu` and `cuop`)
# =============================================================================
def build_prompt(
    scenario_id: str,
    *,
    doc_path: Path | None = None,
    dl_dir: Path | None = None,
    xlsx_path: Path | None = None,
    pptx_path: Path | None = None,
    pdf_path: Path | None = None,
    txt_path: Path | None = None,
) -> str:
    """Return the harness-agnostic Korean prompt for S1–S5 (mirrors macOS `compare_speed.py`)."""
    if scenario_id == "s1":
        if doc_path is None or dl_dir is None:
            raise ValueError("s1 prompt requires doc_path and dl_dir")
        return (
            f"열려 있는 브라우저(Chrome for Testing)에서 '한국고속철도'(KTX)를 검색해 위키백과 문서를 찾고, "
            f"열려 있는 Microsoft Word 문서('{doc_path.name}')에 다음을 작성해 저장하라: "
            f"① 첫 줄 제목 '{S1_TITLE}' ② 개통일 · 운영사 · 최고속도 · 궤간을 담은 3문단 이상 요약 "
            "③ 위키백과 문서의 KTX 이미지 1장(이미지를 내려받아 Word에 삽입) ④ 마지막 줄에 출처 URL. "
            f"이미지는 브라우저로 '{dl_dir}' 폴더에 내려받아라. "
            "Word 밖에서 파일을 만들거나 셸을 쓰지 말고, "
            "열려 있는 브라우저와 Word(및 파일 대화상자)만 사용하라."
        )
    if scenario_id == "s2":
        if xlsx_path is None or pptx_path is None:
            raise ValueError("s2 prompt requires xlsx_path and pptx_path")
        return (
            "열려 있는 사내 영업 대시보드(브라우저), Microsoft Excel 정산표, "
            "Microsoft PowerPoint 주간보고서 세 앱으로 분기 실적 보고를 완료하라:\n"
            "1) 브라우저 대시보드에서 상태를 '정산확정', 분기를 '2026 Q4'로 필터링하고 "
            "공급가액 내림차순으로 정렬해 상위 5개 거래처(거래처명 · 수량 · 단가)를 확인하라.\n"
            f"2) 열려 있는 Excel 문서('{xlsx_path.name}')의 '분기정산' 시트 2~6행(A2:C6)에 "
            "상위 5개 거래처명 · 수량 · 단가를 입력하고, "
            "D2:D6에 공급가액 수식(=B2*C2 등), E2:E6에 부가세 10% 수식(=D2*0.1 등), "
            "D7에 합계(=SUM(D2:D6)), E7에 부가세 합계(=SUM(E2:E6)), "
            "D8에 평균(=AVERAGE(D2:D6)), D9에 최고액(=MAX(D2:D6)) 수식을 입력해 저장하라.\n"
            f"3) 열려 있는 PowerPoint 문서('{pptx_path.name}')에 새 슬라이드를 1장 추가해 "
            f"제목을 '{S2_PPT_TITLE}'으로 쓰고, "
            "본문에 총 공급가액, 평균 거래액, 최우수 거래처명을 포함한 요약 3줄을 작성해 저장하라.\n"
            "셸이나 파일 도구를 쓰지 말고 열려 있는 세 앱만 사용하라."
        )
    if scenario_id == "s3":
        return (
            "열려 있는 사내 그룹웨어 페이지(Chrome for Testing)에서 "
            "부산 출장 신청 및 KTX 좌석 예약을 완료하고 결재를 상신하라:\n"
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
            "셸이나 파일 도구를 쓰지 말고 열려 있는 브라우저 창만 사용하라."
        )
    if scenario_id == "s4":
        if pdf_path is None or xlsx_path is None or txt_path is None:
            raise ValueError("s4 prompt requires pdf_path, xlsx_path, and txt_path")
        return (
            "법인카드 출장 영수증 정산을 완료하라:\n"
            f"1) 브라우저에 열려 있는 2쪽짜리 PDF('{pdf_path.name}')에서 "
            "1쪽의 항목별 한도 규정과 2쪽의 법인카드 결제 4건 금액을 확인하라.\n"
            "2) Windows 계산기 앱으로 규정 한도를 적용한 항목별 인정청구액, 최종 인정 합계, "
            "부가세 참고액(인정 합계의 10%)을 검산하라.\n"
            f"3) 열려 있는 Excel 문서('{xlsx_path.name}')의 '경비정산' 시트 B2:C5에 "
            "4개 항목의 결제금액과 한도 적용 인정청구액을 입력하고, "
            "C6에 합계 수식(=SUM(C2:C5)), C7에 부가세 참고액 수식(=C6*0.1)을 넣어 저장하라.\n"
            f"4) 열려 있는 메모장 문서('{txt_path.name}')에 첫 줄 제목 '{S4_DOC_TITLE}'과 "
            "본문(4개 항목 인정금액 · 숙박/식대 한도 초과 조정 내역 · 최종 인정 합계 · "
            "부가세 참고액)을 작성한 뒤 저장(Ctrl+S)하라.\n"
            "셸이나 파일 도구를 쓰지 말고 열려 있는 앱들"
            "(브라우저 PDF 뷰어 · 계산기 · Excel · 메모장)만 사용하라."
        )
    if scenario_id == "s5":
        if xlsx_path is None or doc_path is None:
            raise ValueError("s5 prompt requires xlsx_path and doc_path")
        return (
            "마감 발주 원장과 거래처 정산표를 대조해 오류를 정정하고 정정 내역서를 작성하라:\n"
            "1) 브라우저에 열려 있는 사내 ERP 발주 원장(정본 18건)과 "
            f"열려 있는 Excel 문서('{xlsx_path.name}') '거래처정산' 시트(18건)를 대조하여, "
            "수량 또는 단가가 ERP 원장과 다른 불일치 4건과 하단 합계 수식 오류 1건(F20)을 찾아라.\n"
            "2) Excel에서 불일치 4건의 수량/단가를 ERP 원장 값으로 수정하고, "
            "F20 합계 수식을 18건 전체(=SUM(F2:F19))로 고쳐 저장하라.\n"
            "3) 브라우저 ERP 원장 페이지에서 정정한 4건만 검수상태를 '정정완료'로 변경하고 "
            "각 정정사유 칸에 변경 내용을 입력한 뒤 '변경 내역 일괄 반영' 버튼을 눌러 제출하라. "
            "(원장과 일치하는 나머지 항목은 건드리지 마라.)\n"
            f"4) 열려 있는 Microsoft Word 문서('{doc_path.name}')에 제목 '{S5_WORD_TITLE}'과 "
            "정정한 4건의 발주번호 · 변경 전/후 내용 · 최종 정정 합계(원)를 정리해 저장하라.\n"
            "셸이나 파일 도구를 쓰지 말고 열려 있는 세 앱만 사용하라."
        )
    raise ValueError(f"Unknown scenario: {scenario_id!r}")


# =============================================================================
# 7. Codex app-server Command Builders, Elicitation Consent & Event Summarizer
# =============================================================================
def toml_literal(value: Any) -> str:
    """Serialize Python primitives/lists/dicts to inline TOML for `codex -c`."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(f"{k}={toml_literal(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(toml_literal(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def build_cuop_mcp_env(
    cuop_home: Path,
    allow_apps: Sequence[str],
    run_id: str,
    step_log: Path,
    *,
    overlay: bool = False,
    overlay_record: bool = False,
) -> dict[str, str]:
    """Build isolated environment variables for CUOP's Windows MCP server."""
    if not cuop_home.is_absolute():
        raise ValueError(f"cuop_home must be absolute, got {cuop_home}")
    apps = [a.strip().lower() for a in allow_apps if a.strip()]
    if not apps:
        raise ValueError("allow_apps must be non-empty")
    env = {
        "CUOP_HOME": str(cuop_home.resolve()),
        "CUOP_OVERLAY": "1" if overlay else "0",
        "CUOP_RUN_ID": run_id,
        "CUOP_STEP_LOG": str(step_log.resolve()),
        "CUOP_ALLOW_APPS": ",".join(dict.fromkeys(apps)),
    }
    if overlay_record:
        env["CUOP_OVERLAY_RECORD"] = "1"
    return env


def write_cua_launcher(rt: CodexCuRuntime, dest: Path) -> Path:
    """Write a tiny Node launcher that starts Codex Desktop's `node_repl.exe --disable-sandbox` with the official
    `cua-repl` launch environment (trusted `sky` service, banner, tool overrides).

    The stock `cua-repl.mjs` spawns `node_repl.exe` without arguments, which forces "managed execution" through a
    Codex sandbox helper (`CODEX_CLI_PATH`) that cannot be started from a headless benchmark harness.
    """
    pkg_url = (rt.node_modules_dir / "@oai" / "cua-repl").as_uri()
    script = (
        'import { spawn } from "node:child_process";\n'
        f'import {{ create_launch_environment }} from "{pkg_url}/dist/lib/js/oai_js_cua_repl/src/environment.js";\n'
        "const env = create_launch_environment({\n"
        "  env: process.env,\n"
        f'  instructions_directory: new URL("{pkg_url}/instructions/"),\n'
        "  platform: process.platform,\n"
        "});\n"
        'const child = spawn(process.env.CUA_REPL_NODE_REPL_PATH, ["--disable-sandbox"], { env, stdio: "inherit" });\n'
        'child.on("close", (code) => process.exit(code ?? 1));\n'
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(script, encoding="utf-8")
    return dest


def build_codex_app_server_command(
    harness: str,
    run_id: str,
    cuop_home: Path,
    spec: ScenarioSpec,
    *,
    effort: str = DEFAULT_EFFORT,
    step_log: Path | None = None,
    codex_bin: str | None = None,
    uv_bin: str | None = None,
    codex_cu_bin: Path | None = None,
    codex_cu_runtime: CodexCuRuntime | None = None,
    project_root: Path = ROOT,
    overlay: bool = False,
    overlay_record: bool = False,
    disable_mcp_servers: Sequence[str] = (),
    cu_args: Sequence[str] = ("mcp",),
) -> list[str]:
    """Build `codex app-server` command for either `cuop` or `codex_cu`."""
    if harness not in VALID_HARNESSES:
        raise ValueError(f"Unsupported harness: {harness!r}")

    cmd = [
        codex_bin or resolve_codex_bin(),
        "app-server",
        "-c",
        'web_search="disabled"',
        "-c",
        "notify=[]",
        "-c",
        f"model_reasoning_effort={toml_literal(effort)}",
    ]
    disabled = list(CODEX_DISABLE_FEATURES) + (["computer_use"] if harness == "cuop" else [])
    for feat in disabled:
        cmd.extend(["--disable", feat])
    for other in disable_mcp_servers:
        cmd.extend(["-c", f"mcp_servers.{other}.enabled=false"])

    if harness == "codex_cu":
        rt = codex_cu_runtime
        if rt is None and codex_cu_bin is not None:
            rt = find_codex_cu_runtime(explicit=codex_cu_bin)
        if rt is not None:
            server_name = "cua_repl"
            launcher = write_cua_launcher(rt, cuop_home / "cua-launcher.mjs")
            server_cfg: dict[str, Any] = {
                "command": str(rt.node_exe),
                "args": [str(launcher)],
                "cwd": str(rt.node_exe.parent),
                "enabled": True,
                "enabled_tools": ["js", "js_reset", "turn_ended"],
                "env": {
                    "CUA_REPL_ENABLED_SURFACES": "computer",
                    "CUA_REPL_NODE_REPL_PATH": str(rt.node_repl_exe),
                    "NODE_REPL_NODE_MODULE_DIRS": str(rt.node_modules_dir),
                    "NODE_REPL_TRUSTED_CODE_PATHS": str(rt.node_modules_dir),
                },
                "env_vars": ["PATH", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "SystemRoot"],
                "default_tools_approval_mode": "approve",
                "startup_timeout_sec": 120,
                "tool_timeout_sec": 180,
            }
        elif codex_cu_bin is not None:
            server_name = "computer-use"
            server_cfg = {
                "command": str(codex_cu_bin),
                "args": list(cu_args),
                "cwd": str(codex_cu_bin.parent),
                "enabled": True,
                "default_tools_approval_mode": "approve",
                "startup_timeout_sec": 60,
                "tool_timeout_sec": 180,
            }
        else:
            raise FileNotFoundError(
                "Codex native Computer Use binary (codex-computer-use.exe) not found. "
                "Install OpenAI ChatGPT/Codex Desktop (winget install --id 9PLM9XGG6VKS -s msstore), "
                "enable Settings -> Computer use -> Control, or pass --codex-cu-bin <path>."
            )
    else:
        server_name = "cuop"
        mcp_env = build_cuop_mcp_env(
            cuop_home,
            spec.allow_apps,
            run_id,
            step_log or (DEFAULT_OUT_DIR / "steps-cuop.jsonl"),
            overlay=overlay,
            overlay_record=overlay_record,
        )
        server_cfg = {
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
            "env": mcp_env,
            "enabled": True,
            "default_tools_approval_mode": "approve",
            "startup_timeout_sec": 60,
            "tool_timeout_sec": 180,
        }

    for k, v in server_cfg.items():
        cmd.extend(["-c", f"mcp_servers.{server_name}.{k}={toml_literal(v)}"])
    return cmd


def consent_for(
    spec: ScenarioSpec,
    params: dict[str, Any],
    thread_id: str | None = None,
    turn_id: str | None = None,
) -> dict[str, Any]:
    """Respond to Codex CU app-use elicitation ONLY for this run's allowed apps."""
    msg = str(params.get("message") or "")
    m = re.fullmatch(r"Allow (?:ChatGPT|Codex) to use (.+)\?", msg)
    form = params.get("mode") == "form" and params.get("requestedSchema") == {"type": "object", "properties": {}}
    allowed = {x.lower() for x in (*spec.cu_names, *spec.cu_apps, *spec.allow_apps)}
    allowed_no_ext = {x.removesuffix(".exe") for x in allowed}

    def _app_ok(raw: str) -> bool:
        norm = Path(raw.strip().rstrip("\\/")).name.lower()
        uwp = norm.split("!")[0].split("_")[0]  # AUMID e.g. microsoft.windowscalculator_8wekyb3d8bbwe!app
        return (
            norm in allowed
            or norm.removesuffix(".exe") in allowed_no_ext
            or uwp in allowed
            or uwp.removesuffix(".exe") in allowed_no_ext
        )

    raw_meta = params.get("_meta")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    raw_tp = meta.get("tool_params")
    tool_params: dict[str, Any] = raw_tp if isinstance(raw_tp, dict) else {}
    meta_app = str(tool_params.get("app") or "").strip()

    server_ok = params.get("serverName") in ("computer-use", "cua_repl")
    msg_ok = m is not None and _app_ok(m.group(1))
    meta_ok = (not meta_app) or _app_ok(meta_app)

    if (
        not server_ok
        or not msg_ok
        or not meta_ok
        or not form
        or thread_id is None
        or turn_id is None
        or params.get("threadId") != thread_id
        or params.get("turnId") != turn_id
    ):
        return {"action": "decline"}
    return {"action": "accept", "content": {}}


def _snake(text: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", text).lower()


def _usage_event(usage: dict[str, Any], calls: int, status: Any) -> dict[str, Any]:
    return {
        "type": "turn.completed",
        "status": status,
        "model_calls": calls,
        "usage": {
            "input_tokens": int(usage.get("inputTokens") or usage.get("input_tokens") or 0),
            "cached_input_tokens": int(usage.get("cachedInputTokens") or usage.get("cached_input_tokens") or 0),
            "output_tokens": int(usage.get("outputTokens") or usage.get("output_tokens") or 0),
            "reasoning_output_tokens": int(
                usage.get("reasoningOutputTokens") or usage.get("reasoning_output_tokens") or 0
            ),
        },
    }


def strip_large_payloads(value: Any) -> Any:
    """Strip base64 screenshots / huge image data URLs before writing raw JSONL logs."""
    if isinstance(value, dict):
        return {
            k: (
                f"<{len(v)} chars removed>"
                if isinstance(v, str) and len(v) > 2000 and k in ("data", "image_url", "url", "image")
                else strip_large_payloads(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [strip_large_payloads(x) for x in value]
    if isinstance(value, str) and value.startswith("data:image/") and len(value) > 2000:
        return f"<data url {len(value)} chars removed>"
    return value


def count_images(value: Any) -> int:
    """Recursively count image payloads inside MCP tool results."""
    if isinstance(value, dict):
        own = 1 if value.get("type") in ("image", "input_image") else 0
        return own + sum(count_images(x) for x in value.values())
    if isinstance(value, list):
        return sum(count_images(x) for x in value)
    return 0


def _unpacked_cuop_steps(item: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    tool = str(item.get("tool") or "")
    raw_args = item.get("arguments")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    out: list[tuple[str, dict[str, Any]]] = [(tool, args)]
    steps = args.get("steps") if tool == "desktop_run" else None
    if isinstance(steps, str):
        try:
            steps = json.loads(steps)
        except ValueError:
            steps = None
    for step in steps if isinstance(steps, list) else []:
        if isinstance(step, dict):
            name = "desktop_" + str(step.get("command") or "").removeprefix("desktop_").replace("-", "_")
            merged = {**step, **(step["args"] if isinstance(step.get("args"), dict) else {})}
            out.append((name, merged))
    return out


def summarize_events(
    events: Sequence[dict[str, Any]],
    harness: str,
    spec: ScenarioSpec,
) -> dict[str, Any]:
    """Extract tokens, cost, turns, tool calls, image count, and policy violations."""
    use: Counter[str] = Counter()
    turns = 0
    for ev in events:
        if ev.get("type") == "turn.completed":
            turns += int(ev.get("model_calls") or 0)
            raw_u = ev.get("usage")
            if isinstance(raw_u, dict):
                for k, v in raw_u.items():
                    if isinstance(v, (int, float)):
                        use[str(k)] += int(v)

    items = [e["item"] for e in events if e.get("type") == "item.completed" and isinstance(e.get("item"), dict)]
    kinds = Counter(str(i.get("type") or "") for i in items)
    mcp = [i for i in items if i.get("type") == "mcp_tool_call"]
    tools = Counter(f"{i.get('server')}.{i.get('tool')}" for i in mcp)
    want_servers = {"computer-use", "cua_repl"} if harness == "codex_cu" else {"cuop"}

    violations: list[str] = [
        f"{k}x{n}" for k, n in kinds.items() if k in ("command_execution", "file_change", "web_search")
    ]
    violations += sorted({f"server:{i.get('server')}" for i in mcp if i.get("server") not in want_servers})
    violations += [f"request:{e.get('method')}" for e in events if e.get("type") == "server_request"]

    if harness == "cuop":
        violations += sorted(
            {
                f"tool:{tool}"
                for i in mcp
                for tool, args in _unpacked_cuop_steps(i)
                if tool in ("desktop_launch", "desktop_close_app")
                or (tool == "desktop_screenshot" and (args.get("output_path") or args.get("path")))
            }
        )
    else:
        allowed = {x.lower() for x in spec.cu_apps}
        seen_apps: set[str] = set()
        for i in mcp:
            args = i.get("arguments") if isinstance(i.get("arguments"), dict) else {}
            for key in ("app", "exe", "process"):
                raw_app = args.get(key)
                if isinstance(raw_app, str) and raw_app.strip():
                    norm = Path(raw_app.strip().rstrip("\\/")).name.lower()
                    if norm:
                        seen_apps.add(norm)
        violations += sorted(
            f"app:{a}" for a in seen_apps if a not in allowed and a.removesuffix(".exe") not in allowed
        )

    input_tokens = use["input_tokens"]
    cached_tokens = use["cached_input_tokens"]
    output_tokens = use["output_tokens"]
    reasoning_tokens = use["reasoning_output_tokens"]
    uncached = max(0, input_tokens - cached_tokens)
    cost_usd = round(
        (uncached * PRICE_PER_1M[0] + cached_tokens * PRICE_PER_1M[1] + output_tokens * PRICE_PER_1M[2]) / 1e6,
        4,
    )
    tool_errors = sum(1 for i in mcp if i.get("error") or i.get("status") == "failed")
    images = sum(count_images(i.get("result")) for i in mcp)

    return {
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": input_tokens + output_tokens,
        "cost_usd": cost_usd,
        "turns": turns,
        "tool_calls": len(mcp),
        "tool_errors": tool_errors,
        "images": images,
        "items": dict(kinds),
        "tools": dict(tools),
        "violations": violations,
    }


def _run_codex_session(
    cmd: list[str],
    prompt: str,
    spec: ScenarioSpec,
    *,
    model: str,
    effort: str,
    timeout_s: int,
    consents: list[dict[str, Any]],
    on_heartbeat: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[list[dict[str, Any]], str | None, dict[str, Any] | None]:
    """Run one `codex app-server` thread/turn and collect normalized JSONL events + rate limits."""
    events: list[dict[str, Any]] = []
    usage: dict[str, Any] = {}
    latest_rl: dict[str, Any] | None = None
    error: str | None = None
    done = False
    timed_out = False
    t_start = time.monotonic()
    tool_count = 0
    last_tool: str | None = None

    with (
        tempfile.TemporaryDirectory(prefix="cuop-win-codex-cwd-") as cwd,
        tempfile.TemporaryFile("w+", encoding="utf-8") as err,
    ):
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdin is not None and proc.stdout is not None

        def on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            _kill_process_tree(proc)

        timer = threading.Timer(timeout_s, on_timeout)
        timer.start()

        rpc_id = 0
        calls = 0
        tid: str | None = None
        turn_id: str | None = None

        def send(method: str | None, params: Any = None, rid: Any = None, result: Any = None) -> int:
            nonlocal rpc_id
            if method is None:
                msg = {"jsonrpc": "2.0", "id": rid, "result": result}
            else:
                rpc_id += 1
                msg = {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params}
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]
            return rpc_id

        def refuse(rid: Any, meth: Any) -> None:
            proc.stdin.write(  # type: ignore[union-attr]
                json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "declined by harness"}})
                + "\n"
            )
            proc.stdin.flush()  # type: ignore[union-attr]
            events.append({"type": "server_request", "method": meth})

        try:
            send(
                "initialize",
                {
                    "clientInfo": {"name": "cuop-win-speed-bench", "version": "1"},
                    "capabilities": {"experimentalApi": True, "mcpServerOpenaiFormElicitation": True},
                },
            )
            started_rid = turn_rid = None
            for raw in proc.stdout:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                meth, rid = msg.get("method"), msg.get("id")
                params = msg.get("params") or {}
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
                    if "error" in msg:
                        error = f"initialize: {str(msg['error'])[:240]}"
                        break
                    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
                    started_rid = send(
                        "thread/start",
                        {
                            "model": model,
                            "cwd": cwd,
                            "sandbox": "read-only",
                            "approvalPolicy": CODEX_APPROVAL_POLICY,
                            "ephemeral": True,
                        },
                    )
                elif meth is None and rid == started_rid:
                    if "error" in msg:
                        error = f"thread/start: {str(msg['error'])[:240]}"
                        break
                    tid = msg["result"]["thread"]["id"]
                    events.append({"type": "thread.started", "thread_id": tid})
                    turn_rid = send(
                        "turn/start",
                        {"threadId": tid, "effort": effort, "input": [{"type": "text", "text": prompt}]},
                    )
                elif meth is None and rid == turn_rid:
                    if "error" in msg:
                        error = f"turn/start: {str(msg['error'])[:240]}"
                        break
                    turn_id = ((msg.get("result") or {}).get("turn") or {}).get("id")
                elif meth == "mcpServer/elicitation/request" and rid is not None:
                    ans = consent_for(spec, params, tid, turn_id)
                    consents.append({"params": params, "answer": ans})
                    send(None, rid=rid, result=ans)
                elif meth is not None and rid is not None:
                    refuse(rid, meth)
                elif meth == "item/completed":
                    item = dict(params.get("item") or {})
                    item["type"] = _snake(str(item.get("type") or ""))
                    events.append({"type": "item.completed", "item": item})
                    if item["type"] == "mcp_tool_call":
                        tool_count += 1
                        last_tool = f"{item.get('server')}.{item.get('tool')}"
                        if on_heartbeat is not None:
                            on_heartbeat(
                                {
                                    "turns": calls,
                                    "tool_calls": tool_count,
                                    "last_tool": last_tool,
                                    "elapsed_s": round(time.monotonic() - t_start, 1),
                                    "input_tokens": int(usage.get("inputTokens") or usage.get("input_tokens") or 0),
                                }
                            )
                elif meth == "thread/tokenUsage/updated":
                    usage = (params.get("tokenUsage") or {}).get("total") or usage
                    calls += 1
                    if on_heartbeat is not None:
                        on_heartbeat(
                            {
                                "turns": calls,
                                "tool_calls": tool_count,
                                "last_tool": last_tool,
                                "elapsed_s": round(time.monotonic() - t_start, 1),
                                "input_tokens": int(usage.get("inputTokens") or usage.get("input_tokens") or 0),
                            }
                        )
                elif (
                    meth == "turn/completed" and turn_id is not None and (params.get("turn") or {}).get("id") == turn_id
                ):
                    t = params.get("turn") or {}
                    if t.get("error") or t.get("status") != "completed":
                        error = f"turn {t.get('status')}: {json.dumps(t.get('error'), ensure_ascii=False)[:240]}"
                    ev = _usage_event(usage, calls, t.get("status"))
                    if t.get("error"):
                        ev["error"] = t.get("error")
                    events.append(ev)
                    done = True
                    break
                elif meth == "error":
                    events.append({"type": "error", "params": params})
        finally:
            timer.cancel()
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc)
                proc.wait(timeout=5)
        if not done:
            events.append(_usage_event(usage, calls, "incomplete"))
            err.seek(0)
            stderr_tail = err.read().strip()[-240:]
            error = error or (f"timeout {timeout_s}s" if timed_out else f"no turn/completed: {stderr_tail}")
    return events, error, latest_rl


# =============================================================================
# 8. Windows Live App Setup, Isolation & Owned-PID-Only Teardown
# =============================================================================
def resolve_chromium_exe() -> str:
    """Locate Playwright's bundled Chromium executable for isolated browser benchmarks."""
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
        "--window-size=1280,900",
        url,
    ]


def _write_chromium_download_prefs(user_data_dir: Path, dl_dir: Path) -> None:
    default_dir = user_data_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    prefs = {
        "download": {
            "default_directory": str(dl_dir),
            "prompt_for_download": False,
            "directory_upgrade": True,
        },
        "savefile": {"default_directory": str(dl_dir)},
    }
    (default_dir / "Preferences").write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")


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


def _close_notepad_tab_safely(cuop_home: Path) -> None:
    from cuop.desktop import actions as A
    from cuop.desktop import commands as C

    old_env = {k: os.environ.get(k) for k in ("CUOP_HOME", "CUOP_ALLOW_APPS", "CUOP_OVERLAY")}
    try:
        os.environ["CUOP_HOME"] = str(cuop_home)
        os.environ["CUOP_ALLOW_APPS"] = "notepad.exe"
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
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _wait_for_chromium_ready(cuop_home: Path, expected_text: str | None = None, timeout_s: float = 15.0) -> None:
    from cuop.desktop import commands as C

    old_env = {k: os.environ.get(k) for k in ("CUOP_HOME", "CUOP_ALLOW_APPS", "CUOP_OVERLAY")}
    deadline = time.monotonic() + timeout_s
    try:
        os.environ["CUOP_HOME"] = str(cuop_home)
        os.environ["CUOP_ALLOW_APPS"] = "chrome.exe"
        os.environ["CUOP_OVERLAY"] = "0"
        ctx = C.Ctx(fmt="text")
        while time.monotonic() < deadline:
            try:
                snap = C.snapshot(ctx, app="chrome.exe", timeout_ms=5000)
                text = str(snap.get("text") or "")
                if text and (expected_text is None or expected_text in text):
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.8)
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _launch_windows_app(
    launch_query: str,
    args: Sequence[str],
    *,
    cuop_home: Path,
    allow_apps: Sequence[str],
    timeout_ms: int = 25000,
) -> None:
    from cuop.collectors import win_system
    from cuop.desktop import commands as C
    from cuop.desktop import system as S

    old_env = {k: os.environ.get(k) for k in ("CUOP_HOME", "CUOP_ALLOW_APPS", "CUOP_OVERLAY")}
    try:
        os.environ["CUOP_HOME"] = str(cuop_home)
        os.environ["CUOP_ALLOW_APPS"] = ",".join(allow_apps)
        os.environ["CUOP_OVERLAY"] = "0"
        ctx = C.Ctx(fmt="text")
        exe_path = win_system.app_path(launch_query)
        S.launch(ctx, exe_path, arg=list(args), activate=False, timeout=timeout_ms)
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _shutdown_overlay(cuop_home: Path, *, save_log_to: Path | None = None, timeout_s: float = 4.0) -> dict[str, Any]:
    """Send clean `quit` to this run's CUOP overlay renderer, wait for exit, and preserve overlay.log."""
    from cuop.overlay import client as hud

    old_home = os.environ.get("CUOP_HOME")
    info: dict[str, Any] = {"was_alive": False, "exited": True, "failed_marker": False, "log_bytes": 0}
    try:
        os.environ["CUOP_HOME"] = str(cuop_home)
        was_alive = hud._alive()  # pyright: ignore[reportPrivateUsage]
        info["was_alive"] = was_alive
        if was_alive:
            hud.send({"kind": "quit"}, spawn=False)
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline and hud._alive():  # pyright: ignore[reportPrivateUsage]
                time.sleep(0.05)
            info["exited"] = not hud._alive()  # pyright: ignore[reportPrivateUsage]
            time.sleep(0.2)  # let Windows release overlay.log file handle before TemporaryDirectory cleanup
    except Exception:  # noqa: BLE001
        pass
    finally:
        if old_home is None:
            os.environ.pop("CUOP_HOME", None)
        else:
            os.environ["CUOP_HOME"] = old_home

    info["failed_marker"] = (cuop_home / "overlay.failed").exists()
    log_path = cuop_home / "overlay.log"
    if log_path.is_file():
        try:
            data = log_path.read_bytes()
            info["log_bytes"] = len(data)
            if save_log_to is not None:
                save_log_to.parent.mkdir(parents=True, exist_ok=True)
                save_log_to.write_bytes(data)
        except OSError:
            pass
    return info


def run_one(
    scenario_id: str,
    harness: str,
    run_idx: int,
    http_srv: LocalPagesServer,
    *,
    out_dir: Path = DEFAULT_OUT_DIR,
    model: str = DEFAULT_MODEL,
    effort: str = DEFAULT_EFFORT,
    codex_cu_bin: Path | None = None,
    codex_cu_runtime: CodexCuRuntime | None = None,
    timeout_s: int | None = None,
    overlay: bool = False,
    overlay_record: bool = False,
    on_phase: Callable[[str, str, dict[str, Any] | None], None] | None = None,
) -> tuple[dict[str, Any], RateLimitInfo]:
    """Execute one isolated Windows benchmark run and return (jsonl_row, rate_limit_info)."""
    if sys.platform != "win32":
        raise RuntimeError("Live Windows benchmark execution requires Windows (sys.platform == 'win32')")
    spec = SCENARIOS[scenario_id]
    effective_timeout = timeout_s or spec.timeout_s
    run_id = uuid.uuid4().hex[:8]
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().isoformat(timespec="seconds")

    base_row: dict[str, Any] = {
        "scenario": scenario_id,
        "harness": harness,
        "run": run_idx,
        "run_id": run_id,
        "model": model,
        "effort": effort,
        "elapsed_s": 0.0,
        "ok": False,
        "score": 0,
        "max_score": 6,
        "checks": {},
        "valid": False,
        "violations": [],
        "turns": 0,
        "tool_calls": 0,
        "tool_errors": 0,
        "images": 0,
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "timestamp": ts,
        "error": None,
        "rate_limited": False,
    }

    # Guard: refuse if any target app is already open (never hijack user apps).
    before_by_bundle: dict[str, set[int]] = {}
    preexisting: dict[str, list[int]] = {}
    for bundle in spec.check_bundles:
        pids = _pids_for_bundle(bundle)
        before_by_bundle[bundle] = pids
        if pids:
            preexisting[bundle] = sorted(pids)
    if preexisting:
        return (
            {
                **base_row,
                "error": f"setup: target app already running ({preexisting}); refusing to touch user apps",
            },
            RateLimitInfo(),
        )

    chrome_proc: subprocess.Popen[bytes] | None = None
    owned_by_bundle: dict[str, list[int]] = {}
    http_srv.clear()

    with (
        tempfile.TemporaryDirectory(prefix=f"cuop-wsb-home-{scenario_id}-{harness}-") as home_str,
        tempfile.TemporaryDirectory(prefix=f"cuop-wsb-work-{scenario_id}-{harness}-") as work_str,
    ):
        cuop_home = Path(home_str)
        work_dir = Path(work_str)
        launch_home = work_dir / "launch-home"
        launch_home.mkdir(parents=True, exist_ok=True)

        doc_path: Path | None = None
        dl_dir: Path | None = None
        xlsx_path: Path | None = None
        pptx_path: Path | None = None
        pdf_path: Path | None = None
        s4_out_dir: Path | None = None
        txt_path: Path | None = None
        init_mtimes: dict[str, float] = {}

        def _launch_chrome(url: str, *, download_dir: Path | None = None, wait_text: str | None = None) -> None:
            nonlocal chrome_proc
            chrome_exe = resolve_chromium_exe()
            profile_dir = work_dir / "chrome-profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            if download_dir is not None:
                _write_chromium_download_prefs(profile_dir, download_dir)
            chrome_proc = subprocess.Popen(
                build_chromium_launch_args(chrome_exe, profile_dir, url),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(1.5)
            _wait_for_chromium_ready(work_dir / "probe-home", expected_text=wait_text, timeout_s=15.0)

        def _snapshot_owned() -> None:
            for bundle in spec.check_bundles:
                cur = _pids_for_bundle(bundle)
                prot = _protected_pids_for_bundle(bundle)
                owned_by_bundle[bundle] = sorted((cur - before_by_bundle[bundle]) - prot)

        def _close_office_and_notepad_before_grade() -> None:
            if owned_by_bundle.get("notepad.exe"):
                _close_notepad_tab_safely(work_dir / "close-home")
            for bundle in ("winword.exe", "excel.exe", "powerpnt.exe", "notepad.exe"):
                pids = owned_by_bundle.pop(bundle, [])
                if pids:
                    cur = _pids_for_bundle(bundle)
                    prot = _protected_pids_for_bundle(bundle)
                    all_owned = sorted(((cur - before_by_bundle.get(bundle, set())) | set(pids)) - prot)
                    _terminate_pids(all_owned, graceful_timeout=5.0)
            time.sleep(0.5)

        try:
            def _emit(phase: str, msg: str, extra: dict[str, Any] | None = None) -> None:
                if on_phase is not None:
                    on_phase(phase, msg, extra)

            _emit("setup", f"launching apps for {scenario_id.upper()} ({', '.join(spec.allow_apps)})", None)
            try:
                if scenario_id == "s1":
                    doc_path = make_empty_docx(work_dir / f"s1-{run_id}.docx")
                    init_mtimes["doc"] = doc_path.stat().st_mtime
                    dl_dir = work_dir / f"s1-dl-{run_id}"
                    dl_dir.mkdir(parents=True, exist_ok=True)
                    _launch_windows_app(
                        "winword.exe",
                        ["/q", str(doc_path)],
                        cuop_home=launch_home,
                        allow_apps=spec.allow_apps,
                    )
                    _launch_chrome(S1_START_URL, download_dir=dl_dir, wait_text="위키백과")
                    time.sleep(2.0)
                    _snapshot_owned()
                    prompt = build_prompt("s1", doc_path=doc_path, dl_dir=dl_dir)

                elif scenario_id == "s2":
                    xlsx_path = make_s2_excel(work_dir / f"s2-{run_id}.xlsx")
                    pptx_path = make_s2_ppt(work_dir / f"s2-{run_id}.pptx")
                    init_mtimes["xlsx"] = xlsx_path.stat().st_mtime
                    init_mtimes["pptx"] = pptx_path.stat().st_mtime
                    _launch_windows_app(
                        "excel.exe",
                        ["/e", str(xlsx_path)],
                        cuop_home=launch_home,
                        allow_apps=spec.allow_apps,
                    )
                    _launch_windows_app(
                        "powerpnt.exe",
                        [str(pptx_path)],
                        cuop_home=launch_home,
                        allow_apps=spec.allow_apps,
                    )
                    _launch_chrome(f"{http_srv.base_url}/sales_dashboard.html", wait_text="한빛솔루션")
                    time.sleep(2.5)
                    _snapshot_owned()
                    prompt = build_prompt("s2", xlsx_path=xlsx_path, pptx_path=pptx_path)

                elif scenario_id == "s3":
                    _launch_chrome(f"{http_srv.base_url}/groupware_ktx.html", wait_text="한빛그룹웨어")
                    _snapshot_owned()
                    prompt = build_prompt("s3")

                elif scenario_id == "s4":
                    pdf_path = render_s4_pdf(work_dir / f"s4-receipt-{run_id}.pdf")
                    xlsx_path = make_s4_excel(work_dir / f"s4-{run_id}.xlsx")
                    init_mtimes["xlsx"] = xlsx_path.stat().st_mtime
                    s4_out_dir = work_dir / f"s4-out-{run_id}"
                    s4_out_dir.mkdir(parents=True, exist_ok=True)
                    txt_path = s4_out_dir / f"{S4_DOC_STEM}.txt"
                    txt_path.write_text("", encoding="utf-8")
                    _launch_chrome(pdf_path.as_uri(), wait_text=None)
                    _launch_windows_app("calc.exe", [], cuop_home=launch_home, allow_apps=spec.allow_apps)
                    _launch_windows_app(
                        "excel.exe",
                        ["/e", str(xlsx_path)],
                        cuop_home=launch_home,
                        allow_apps=spec.allow_apps,
                    )
                    _launch_windows_app(
                        "notepad.exe",
                        [str(txt_path)],
                        cuop_home=launch_home,
                        allow_apps=spec.allow_apps,
                    )
                    time.sleep(3.0)
                    _snapshot_owned()
                    prompt = build_prompt("s4", pdf_path=pdf_path, xlsx_path=xlsx_path, txt_path=txt_path)

                elif scenario_id == "s5":
                    xlsx_path = make_s5_excel(work_dir / f"s5-{run_id}.xlsx")
                    doc_path = make_empty_docx(work_dir / f"s5-{run_id}.docx")
                    init_mtimes["xlsx"] = xlsx_path.stat().st_mtime
                    init_mtimes["doc"] = doc_path.stat().st_mtime
                    _launch_windows_app(
                        "excel.exe",
                        ["/e", str(xlsx_path)],
                        cuop_home=launch_home,
                        allow_apps=spec.allow_apps,
                    )
                    _launch_windows_app(
                        "winword.exe",
                        ["/q", str(doc_path)],
                        cuop_home=launch_home,
                        allow_apps=spec.allow_apps,
                    )
                    _launch_chrome(f"{http_srv.base_url}/erp_ledger.html", wait_text="한빛솔루션 ERP")
                    time.sleep(2.5)
                    _snapshot_owned()
                    prompt = build_prompt("s5", xlsx_path=xlsx_path, doc_path=doc_path)

                else:
                    raise ValueError(f"Unknown scenario: {scenario_id!r}")

                cmd = build_codex_app_server_command(
                    harness,
                    run_id,
                    cuop_home,
                    spec,
                    effort=effort,
                    step_log=out_dir / f"steps-{harness}.jsonl",
                    codex_cu_bin=codex_cu_bin,
                    codex_cu_runtime=codex_cu_runtime,
                    overlay=overlay,
                    overlay_record=overlay_record,
                )
            except (Exception, SystemExit) as exc:
                return (
                    {**base_row, "error": f"setup: {type(exc).__name__}: {str(exc)[:240]}"},
                    RateLimitInfo(),
                )

            consents: list[dict[str, Any]] = []
            _emit("running", f"starting codex app-server ({model}/{effort})", None)

            def _hb(info: dict[str, Any]) -> None:
                tool_s = info.get("last_tool") or "-"
                _emit(
                    "running",
                    f"heartbeat turns={info['turns']} tools={info['tool_calls']} "
                    f"in_tok={info['input_tokens']:,} elapsed={info['elapsed_s']:.1f}s last={tool_s}",
                    info,
                )

            t0 = time.monotonic()
            events, error, latest_rl = _run_codex_session(
                cmd,
                prompt,
                spec,
                model=model,
                effort=effort,
                timeout_s=effective_timeout,
                consents=consents,
                on_heartbeat=_hb,
            )
            elapsed_s = round(time.monotonic() - t0, 1)

            raw_dir = out_dir / "runs"
            raw_dir.mkdir(parents=True, exist_ok=True)
            (raw_dir / f"{scenario_id}-{harness}-{run_id}.jsonl").write_text(
                "".join(json.dumps(strip_large_payloads(e), ensure_ascii=False) + "\n" for e in events),
                encoding="utf-8",
            )
            if consents:
                (raw_dir / f"{scenario_id}-{harness}-{run_id}-consent.json").write_text(
                    json.dumps(consents, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            metrics = summarize_events(events, harness, spec)
            limit_info = detect_rate_limit(events, error, latest_rl)
            if limit_info.is_limit:
                return (
                    {
                        **base_row,
                        **{k: metrics[k] for k in metrics if k not in ("items", "tools")},
                        "elapsed_s": elapsed_s,
                        "valid": False,
                        "ok": False,
                        "error": error,
                        "rate_limited": True,
                    },
                    limit_info,
                )

            # Close Office/Notepad cleanly before grading so Windows file locks are released.
            _emit("grading", f"agent finished in {elapsed_s:.1f}s; closing locked docs & grading", None)
            if scenario_id in ("s1", "s2", "s4", "s5"):
                _close_office_and_notepad_before_grade()

            if scenario_id == "s1":
                assert doc_path is not None
                grade = grade_s1(doc_path, init_mtimes.get("doc"))
            elif scenario_id == "s2":
                assert xlsx_path is not None and pptx_path is not None
                grade = grade_s2(xlsx_path, pptx_path, init_mtimes.get("xlsx"), init_mtimes.get("pptx"))
            elif scenario_id == "s3":
                grade = grade_s3(http_srv.latest("/submit"))
            elif scenario_id == "s4":
                assert xlsx_path is not None and s4_out_dir is not None
                grade = grade_s4(xlsx_path, s4_out_dir, init_mtimes.get("xlsx"))
            else:
                assert xlsx_path is not None and doc_path is not None
                grade = grade_s5(
                    xlsx_path,
                    doc_path,
                    http_srv.latest("/reconcile"),
                    init_mtimes.get("xlsx"),
                    init_mtimes.get("doc"),
                )

            checks = {k: v for k, v in grade.items() if k not in ("score", "max_score", "ok")}
            valid = not metrics["violations"]
            ok = bool(grade["ok"]) and valid
            return (
                {
                    **base_row,
                    "elapsed_s": elapsed_s,
                    "ok": ok,
                    "score": int(grade["score"]),
                    "max_score": int(grade["max_score"]),
                    "checks": checks,
                    "valid": valid,
                    "violations": metrics["violations"],
                    "turns": metrics["turns"],
                    "tool_calls": metrics["tool_calls"],
                    "tool_errors": metrics["tool_errors"],
                    "images": metrics["images"],
                    "input_tokens": metrics["input_tokens"],
                    "cached_tokens": metrics["cached_tokens"],
                    "output_tokens": metrics["output_tokens"],
                    "reasoning_tokens": metrics["reasoning_tokens"],
                    "total_tokens": metrics["total_tokens"],
                    "cost_usd": metrics["cost_usd"],
                    "error": error,
                    "rate_limited": False,
                },
                RateLimitInfo(),
            )
        finally:
            if on_phase is not None:
                on_phase("teardown", "terminating owned target app PIDs", None)
            if overlay and harness == "cuop":
                ov_info = _shutdown_overlay(
                    cuop_home,
                    save_log_to=out_dir / "runs" / f"{scenario_id}-{harness}-{run_id}-overlay.log",
                )
                if on_phase is not None:
                    on_phase(
                        "teardown",
                        f"overlay shutdown was_alive={ov_info['was_alive']} exited={ov_info['exited']} "
                        f"failed={ov_info['failed_marker']} log_bytes={ov_info['log_bytes']}",
                        ov_info,
                    )
            if owned_by_bundle.get("notepad.exe"):
                _close_notepad_tab_safely(work_dir / "close-home")
            for bundle in list(spec.check_bundles):
                cur = _pids_for_bundle(bundle)
                prot = _protected_pids_for_bundle(bundle)
                owned_set = (cur - before_by_bundle.get(bundle, set())) | set(owned_by_bundle.get(bundle, []))
                all_owned = sorted(owned_set - prot)
                _terminate_pids(all_owned, graceful_timeout=4.0)
            if chrome_proc is not None:
                try:
                    chrome_proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    _kill_process_tree(chrome_proc)
                    try:
                        chrome_proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        pass


# =============================================================================
# 9. Paired Schedule, Resume Checkpointing & Summary Comparison Table
# =============================================================================
def build_schedule(
    scenarios: Sequence[str],
    harnesses: Sequence[str],
    runs: int,
) -> list[tuple[str, int, str]]:
    """Build interleaved paired schedule: odd run uses `harnesses`, even run reverses order."""
    plan: list[tuple[str, int, str]] = []
    for scenario in scenarios:
        for run_idx in range(1, runs + 1):
            order = list(harnesses) if run_idx % 2 == 1 else list(reversed(harnesses))
            for harness in order:
                plan.append((scenario, run_idx, harness))
    return plan


def load_runs(runs_log: Path) -> list[dict[str, Any]]:
    """Load JSONL run records from `runs.jsonl`."""
    if not runs_log.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in runs_log.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def completed_slots(rows: Sequence[dict[str, Any]]) -> set[tuple[str, int, str]]:
    """Return `(scenario, run, harness)` slots already completed validly (for `--resume`)."""
    done: set[tuple[str, int, str]] = set()
    for r in rows:
        if r.get("rate_limited"):
            continue
        if "setup" in str(r.get("error") or ""):
            continue
        if not r.get("valid", False):
            continue
        if "scenario" in r and "run" in r and "harness" in r:
            done.add((str(r["scenario"]), int(r["run"]), str(r["harness"])))
    return done


def _delta_pct(cuop_val: float, base_val: float) -> str:
    if base_val <= 0:
        return "—"
    pct = ((cuop_val - base_val) / base_val) * 100.0
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.1f}%"


def _speed_mult(base_s: float, cuop_s: float) -> str:
    if base_s <= 0 or cuop_s <= 0:
        return "—"
    return f"{base_s / cuop_s:.2f}x"


def format_summary_table(
    rows: Sequence[dict[str, Any]],
    scenarios: Sequence[str] | None = None,
) -> str:
    """Format scenario-by-scenario & overall Markdown comparison table (`codex_cu` vs `cuop`)."""
    valid_rows = [
        r
        for r in rows
        if r.get("valid") and not r.get("rate_limited") and "setup" not in str(r.get("error") or "")
    ]
    scen_list = list(scenarios) if scenarios else list(SCENARIOS.keys())
    lines = [
        (
            "| Scenario | Harness | Pass | Mean Score | Mean s | Med s | Speedup | "
            "Turns | Tools | Images (Δ%) | Cum Input Tok (Δ%) | Cost USD (Δ%) |"
        ),
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    agg_by_harness: dict[str, list[dict[str, Any]]] = {"codex_cu": [], "cuop": []}

    def _stats(rs: list[dict[str, Any]]) -> dict[str, float]:
        secs = [float(r.get("elapsed_s") or 0.0) for r in rs]
        return {
            "pass_n": float(sum(bool(r.get("ok")) for r in rs)),
            "n": float(len(rs)),
            "score": statistics.mean(float(r.get("score") or 0.0) for r in rs),
            "mean_s": statistics.mean(secs),
            "med_s": statistics.median(secs),
            "turns": statistics.mean(float(r.get("turns") or 0.0) for r in rs),
            "tools": statistics.mean(float(r.get("tool_calls") or 0.0) for r in rs),
            "images": statistics.mean(float(r.get("images") or 0.0) for r in rs),
            "input_tokens": statistics.mean(float(r.get("input_tokens") or 0.0) for r in rs),
            "cost_usd": statistics.mean(float(r.get("cost_usd") or 0.0) for r in rs),
        }

    def _emit_group(label: str, by_h: dict[str, list[dict[str, Any]]], *, bold: bool = False) -> None:
        st: dict[str, dict[str, float]] = {}
        for h in ("codex_cu", "cuop"):
            if by_h[h]:
                st[h] = _stats(by_h[h])
        base = st.get("codex_cu")
        b = "**" if bold else ""
        for h in ("codex_cu", "cuop"):
            if h not in st:
                continue
            s = st[h]
            pass_str = f"{int(s['pass_n'])}/{int(s['n'])}"
            score_str = f"{s['score']:.2f}/6"
            if h == "cuop" and base is not None:
                speed_str = _speed_mult(base["mean_s"], s["mean_s"])
                img_str = f"{s['images']:.1f} ({_delta_pct(s['images'], base['images'])})"
                tok_str = f"{s['input_tokens']:,.0f} ({_delta_pct(s['input_tokens'], base['input_tokens'])})"
                cost_str = f"${s['cost_usd']:.3f} ({_delta_pct(s['cost_usd'], base['cost_usd'])})"
            else:
                speed_str = "—"
                img_str = f"{s['images']:.1f}"
                tok_str = f"{s['input_tokens']:,.0f}"
                cost_str = f"${s['cost_usd']:.3f}"
            lines.append(
                f"| {b}{label}{b} | {b}{h}{b} | {b}{pass_str}{b} | {b}{score_str}{b} | "
                f"{b}{s['mean_s']:.1f}{b} | {b}{s['med_s']:.1f}{b} | {b}{speed_str}{b} | "
                f"{b}{s['turns']:.1f}{b} | {b}{s['tools']:.1f}{b} | {b}{img_str}{b} | "
                f"{b}{tok_str}{b} | {b}{cost_str}{b} |"
            )

    for sid in scen_list:
        per_h = {
            h: [r for r in valid_rows if r.get("scenario") == sid and r.get("harness") == h]
            for h in ("codex_cu", "cuop")
        }
        for h in ("codex_cu", "cuop"):
            agg_by_harness[h].extend(per_h[h])
        _emit_group(sid.upper(), per_h)

    if agg_by_harness["codex_cu"] or agg_by_harness["cuop"]:
        _emit_group("OVERALL", agg_by_harness, bold=True)
    return "\n".join(lines)


def format_live_progress_md(
    rows: Sequence[dict[str, Any]],
    *,
    total_slots: int,
    scenarios: Sequence[str] | None = None,
    current_slot: dict[str, Any] | None = None,
    phase: str = "running",
    rate_limit: dict[str, Any] | None = None,
    updated: str | None = None,
) -> str:
    """Render live Markdown dashboard (`LIVE_PROGRESS.md`) with progress bar, comparison & per-run log."""
    ts = updated or datetime.now().isoformat(timespec="seconds")
    done_count = len(completed_slots(rows))
    tot = max(total_slots, done_count, 1)
    pct = (done_count / tot) * 100.0
    filled = min(20, int(round((done_count / tot) * 20)))
    bar = "#" * filled + "-" * (20 - filled)

    lines = [
        "# Windows Speed Benchmark — Live Progress",
        "",
        f"- **Updated**: `{ts}`",
        f"- **Progress**: `[{bar}] {done_count}/{total_slots} ({pct:.1f}%)`",
        f"- **Phase**: `{phase}`",
    ]
    if current_slot:
        lines.append(f"- **Current Slot**: `{_format_slot_tag(current_slot)}`")
    if rate_limit:
        lines.append(
            f"- **Rate Limit**: `{rate_limit.get('reason')}` "
            f"(resume_at=`{rate_limit.get('resume_at')}`, used=`{rate_limit.get('used_percent')}%`)"
        )
    lines.extend(
        [
            "",
            "## Scenario Comparison (`codex_cu` vs `cuop`)",
            "",
            format_summary_table(rows, scenarios),
            "",
            "## Chronological Run Log",
            "",
            "| # | Timestamp | Scenario | Run | Harness | Result | Score | Elapsed s | Turns | Tools | "
            "Images | Input Tok | Cost USD | Valid | Error |",
            "|---:|---|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
        ]
    )
    for i, r in enumerate(rows, start=1):
        res_s = "LIMIT" if r.get("rate_limited") else ("PASS" if r.get("ok") else "FAIL")
        score_s = f"{r.get('score', 0)}/{r.get('max_score', 6)}"
        err_s = str(r.get("error") or "-").replace("|", "/").replace("\n", " ")[:80]
        lines.append(
            f"| {i} | {r.get('timestamp', '-')} | {str(r.get('scenario', '-')).upper()} | {r.get('run', '-')} | "
            f"{r.get('harness', '-')} | {res_s} | {score_s} | {float(r.get('elapsed_s') or 0):.1f} | "
            f"{int(r.get('turns') or 0)} | {int(r.get('tool_calls') or 0)} | {int(r.get('images') or 0)} | "
            f"{int(r.get('input_tokens') or 0):,} | ${float(r.get('cost_usd') or 0):.4f} | "
            f"{'yes' if r.get('valid') else 'no'} | {err_s} |"
        )
    return "\n".join(lines) + "\n"


def write_live_progress(
    out_dir: Path,
    rows: Sequence[dict[str, Any]],
    *,
    total_slots: int,
    scenarios: Sequence[str] | None = None,
    current_slot: dict[str, Any] | None = None,
    phase: str = "running",
    rate_limit: dict[str, Any] | None = None,
) -> Path:
    """Atomically write `<out-dir>/LIVE_PROGRESS.md` with flush + fsync."""
    target = out_dir / "LIVE_PROGRESS.md"
    content = format_live_progress_md(
        rows,
        total_slots=total_slots,
        scenarios=scenarios,
        current_slot=current_slot,
        phase=phase,
        rate_limit=rate_limit,
    )
    _atomic_write_text(target, content)
    return target


# =============================================================================
# 10. CLI Entrypoint & Batch Runner
# =============================================================================
def _parse_csv_list(raw: str, allowed: Sequence[str], label: str) -> list[str]:
    items = [x.strip().lower() for x in raw.split(",") if x.strip()]
    if not items:
        raise argparse.ArgumentTypeError(f"{label} must not be empty")
    bad = [x for x in items if x not in allowed]
    if bad:
        raise argparse.ArgumentTypeError(f"Invalid {label}: {bad}; valid: {list(allowed)}")
    return list(dict.fromkeys(items))


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Windows 5-scenario (S1–S5) Codex native CU vs CUOP speed benchmark harness."
    )
    parser.add_argument(
        "--scenarios",
        default="s1,s2,s3,s4,s5",
        help="Comma-separated scenario IDs from s1..s5 (default: s1,s2,s3,s4,s5)",
    )
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS, help="Runs per scenario per harness (default: 5)")
    parser.add_argument(
        "--harnesses",
        default="cuop,codex_cu",
        help="Comma-separated harnesses from cuop,codex_cu (default: cuop,codex_cu)",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Codex model (default: {DEFAULT_MODEL})")
    parser.add_argument("--effort", default=DEFAULT_EFFORT, help=f"Reasoning effort (default: {DEFAULT_EFFORT})")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for runs.jsonl")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip already-completed valid (scenario, run, harness) slots in runs.jsonl",
    )
    parser.add_argument(
        "--auto-wait-limit",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Detect Codex 5-hour rate limit, sleep until reset + buffer, and resume automatically (default: enabled)",
    )
    parser.add_argument("--limit-buffer-sec", type=int, default=60, help="Buffer seconds after reset timestamp")
    parser.add_argument(
        "--limit-poll-sec",
        type=int,
        default=300,
        help="Fallback wait seconds if reset timestamp unknown",
    )
    parser.add_argument("--max-wait-hours", type=float, default=6.0, help="Max auto-wait hours before pausing")
    parser.add_argument("--allow-long-wait", action="store_true", help="Allow waiting past --max-wait-hours")
    parser.add_argument("--no-preflight", action="store_true", help="Skip preflight account/rateLimits/read probe")
    parser.add_argument(
        "--codex-cu-bin",
        type=Path,
        default=None,
        help="Explicit path to codex-computer-use.exe (auto-discovered if omitted)",
    )
    parser.add_argument("--timeout", type=int, default=None, help="Override per-run timeout in seconds")
    parser.add_argument("--overlay", action="store_true", help="Enable CUOP visual HUD overlay (default: off)")
    parser.add_argument(
        "--overlay-record",
        action="store_true",
        help="Allow screen recording/capture of the CUOP overlay (sets CUOP_OVERLAY_RECORD=1)",
    )
    parser.add_argument(
        "--summarize",
        action="store_true",
        help="Read runs.jsonl from --out-dir and print scenario-by-scenario & overall comparison table",
    )
    parser.add_argument(
        "--check-limits",
        action="store_true",
        help="Query Codex account/rateLimits/read and print JSON",
    )
    args = parser.parse_args(argv)
    args.out_dir = args.out_dir.resolve()
    args.scenario_list = _parse_csv_list(args.scenarios, list(SCENARIOS.keys()), "scenarios")
    args.harness_list = _parse_csv_list(args.harnesses, list(VALID_HARNESSES), "harnesses")
    if args.runs < 1:
        parser.error("--runs must be >= 1")
    return args


def run_batch(args: argparse.Namespace) -> int:
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    runs_log = out_dir / "runs.jsonl"
    limit_log = out_dir / "limit_events.jsonl"

    codex_cu_bin: Path | None = None
    codex_cu_runtime: CodexCuRuntime | None = None
    if "codex_cu" in args.harness_list:
        codex_cu_runtime = find_codex_cu_runtime(args.codex_cu_bin)
        codex_cu_bin = codex_cu_runtime.codex_cu_bin if codex_cu_runtime else find_codex_cu_binary(args.codex_cu_bin)
        if codex_cu_bin is None:
            print(
                "[ERROR] codex-computer-use.exe not found for harness 'codex_cu'. "
                "Install ChatGPT/Codex Desktop (winget install --id 9PLM9XGG6VKS -s msstore), "
                "enable Settings -> Computer use -> Control, or pass --codex-cu-bin <path>.",
                file=sys.stderr,
                flush=True,
            )
            return 2

    schedule = build_schedule(args.scenario_list, args.harness_list, args.runs)
    total_slots = len(schedule)
    existing_rows = load_runs(runs_log)
    done = completed_slots(existing_rows) if args.resume else set()
    pending = [slot for slot in schedule if slot not in done]
    last_row: dict[str, Any] | None = existing_rows[-1] if existing_rows else None
    print(
        f"Scheduled {total_slots} slot(s): {total_slots - len(pending)} skipped (--resume), "
        f"{len(pending)} pending.",
        flush=True,
    )
    append_progress(
        out_dir,
        "batch_start",
        f"scheduled={total_slots} skipped={total_slots - len(pending)} pending={len(pending)} "
        f"model={args.model} effort={args.effort}",
    )
    write_live_progress(
        out_dir,
        existing_rows,
        total_slots=total_slots,
        scenarios=args.scenario_list,
        current_slot=None,
        phase="completed" if not pending else "starting",
    )
    if not pending:
        print("\n" + format_summary_table(existing_rows, args.scenario_list), flush=True)
        return 0

    http_srv = LocalPagesServer(PAGES_DIR)
    http_srv.start()
    try:
        idx = 0
        while idx < len(pending):
            scenario_id, run_idx, harness = pending[idx]
            all_rows = load_runs(runs_log)
            completed_n = len(completed_slots(all_rows))
            slot_meta = {
                "scenario": scenario_id,
                "run": run_idx,
                "harness": harness,
                "index": completed_n + 1,
                "total": total_slots,
            }

            if args.auto_wait_limit and not args.no_preflight:
                snap = read_rate_limits()
                pre = snapshot_limit(snap, threshold=98)
                if pre.is_limit:
                    with limit_log.open("a", encoding="utf-8") as lf:
                        lf.write(
                            json.dumps(
                                {
                                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                                    "stage": "preflight",
                                    "slot": slot_meta,
                                    "limit": asdict(pre),
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                        lf.flush()
                        os.fsync(lf.fileno())
                    write_live_progress(
                        out_dir,
                        all_rows,
                        total_slots=total_slots,
                        scenarios=args.scenario_list,
                        current_slot=slot_meta,
                        phase="waiting_rate_limit",
                        rate_limit=asdict(pre),
                    )
                    ok_wait = wait_for_limit_reset(
                        pre,
                        pending_slot=slot_meta,
                        out_dir=out_dir,
                        completed_count=completed_n,
                        total_count=total_slots,
                        last_result=last_row,
                        buffer_sec=args.limit_buffer_sec,
                        poll_sec=args.limit_poll_sec,
                        max_wait_hours=args.max_wait_hours,
                        allow_long_wait=args.allow_long_wait,
                    )
                    if not ok_wait:
                        return LIMIT_EXIT_CODE
                    continue

            def _on_phase(
                phase: str,
                msg: str,
                extra: dict[str, Any] | None,
                *,
                _slot: dict[str, Any] = slot_meta,
                _done: int = completed_n,
                _last: dict[str, Any] | None = last_row,
            ) -> None:
                append_progress(out_dir, phase, msg, slot=_slot)
                write_state(
                    out_dir,
                    {
                        "status": "running",
                        "phase": phase,
                        "updated": datetime.now().isoformat(timespec="seconds"),
                        "completed": _done,
                        "total": total_slots,
                        "current_slot": _slot,
                        "last_result": _compact_result(_last),
                        "rate_limit": None,
                        "live_activity": extra,
                    },
                )

            write_state(
                out_dir,
                {
                    "status": "running",
                    "phase": "setup",
                    "updated": datetime.now().isoformat(timespec="seconds"),
                    "completed": completed_n,
                    "total": total_slots,
                    "current_slot": slot_meta,
                    "last_result": _compact_result(last_row),
                    "rate_limit": None,
                },
            )
            write_live_progress(
                out_dir,
                all_rows,
                total_slots=total_slots,
                scenarios=args.scenario_list,
                current_slot=slot_meta,
                phase="running",
            )
            print(
                f"\n=== [{completed_n + 1}/{total_slots}] {scenario_id.upper()} | run {run_idx} | {harness} ===",
                flush=True,
            )
            row, limit_info = run_one(
                scenario_id,
                harness,
                run_idx,
                http_srv,
                out_dir=out_dir,
                model=args.model,
                effort=args.effort,
                codex_cu_bin=codex_cu_bin,
                codex_cu_runtime=codex_cu_runtime,
                timeout_s=args.timeout,
                overlay=args.overlay,
                overlay_record=args.overlay_record,
                on_phase=_on_phase,
            )

            if limit_info.is_limit:
                with limit_log.open("a", encoding="utf-8") as lf:
                    lf.write(
                        json.dumps(
                            {
                                "timestamp": datetime.now().isoformat(timespec="seconds"),
                                "stage": "mid_run",
                                "slot": slot_meta,
                                "run_id": row["run_id"],
                                "elapsed_s": row["elapsed_s"],
                                "limit": asdict(limit_info),
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    lf.flush()
                    os.fsync(lf.fileno())
                write_live_progress(
                    out_dir,
                    all_rows,
                    total_slots=total_slots,
                    scenarios=args.scenario_list,
                    current_slot=slot_meta,
                    phase="waiting_rate_limit",
                    rate_limit=asdict(limit_info),
                )
                if not args.auto_wait_limit:
                    append_progress(out_dir, "waiting_rate_limit", "stopping (--no-auto-wait-limit)", slot=slot_meta)
                    print(
                        f"[LIMIT-STOP] Rate limit reached ({limit_info.reason}); --no-auto-wait-limit set.",
                        flush=True,
                    )
                    return LIMIT_EXIT_CODE
                ok_wait = wait_for_limit_reset(
                    limit_info,
                    pending_slot=slot_meta,
                    out_dir=out_dir,
                    completed_count=completed_n,
                    total_count=total_slots,
                    last_result=last_row,
                    buffer_sec=args.limit_buffer_sec,
                    poll_sec=args.limit_poll_sec,
                    max_wait_hours=args.max_wait_hours,
                    allow_long_wait=args.allow_long_wait,
                )
                if not ok_wait:
                    return LIMIT_EXIT_CODE
                continue

            append_run_record(runs_log, row)
            last_row = row
            updated_rows = load_runs(runs_log)
            new_completed = len(completed_slots(updated_rows))
            summary_line = (
                f"{'PASS' if row['ok'] else 'FAIL'} ({row['score']}/{row['max_score']}) "
                f"elapsed={row['elapsed_s']:.1f}s turns={row['turns']} tools={row['tool_calls']} "
                f"imgs={row['images']} in_tok={row['input_tokens']:,} cost=${row['cost_usd']:.4f} "
                f"valid={row['valid']} err={row['error'] or '-'}"
            )
            append_progress(out_dir, "completed_run", summary_line, slot=slot_meta)
            write_state(
                out_dir,
                {
                    "status": "running",
                    "phase": "completed_run",
                    "updated": datetime.now().isoformat(timespec="seconds"),
                    "completed": new_completed,
                    "total": total_slots,
                    "current_slot": slot_meta,
                    "last_result": _compact_result(row),
                    "rate_limit": None,
                },
            )
            write_live_progress(
                out_dir,
                updated_rows,
                total_slots=total_slots,
                scenarios=args.scenario_list,
                current_slot=slot_meta,
                phase="running",
            )
            print(f"Done: {scenario_id.upper()} {harness} run={run_idx} | {summary_line}", flush=True)
            idx += 1

        final_rows = load_runs(runs_log)
        final_completed = len(completed_slots(final_rows))
        write_state(
            out_dir,
            {
                "status": "completed",
                "phase": "completed",
                "updated": datetime.now().isoformat(timespec="seconds"),
                "completed": final_completed,
                "total": total_slots,
                "current_slot": None,
                "last_result": _compact_result(last_row),
                "rate_limit": None,
            },
        )
        write_live_progress(
            out_dir,
            final_rows,
            total_slots=total_slots,
            scenarios=args.scenario_list,
            current_slot=None,
            phase="completed",
        )
        append_progress(out_dir, "completed_batch", f"finished {final_completed}/{total_slots} valid runs")
        print("\n" + format_summary_table(final_rows, args.scenario_list), flush=True)
        return 0
    finally:
        http_srv.stop()


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.check_limits:
        print(json.dumps(read_rate_limits(), ensure_ascii=False, indent=2))
        return 0
    if args.summarize:
        rows = load_runs(args.out_dir / "runs.jsonl")
        print(format_summary_table(rows, args.scenario_list))
        return 0
    return run_batch(args)


if __name__ == "__main__":
    raise SystemExit(main())
