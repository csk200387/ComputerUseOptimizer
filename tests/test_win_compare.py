# pyright: basic
# pyright: reportMissingImports=false
"""Unit tests for Windows real-world multi-app benchmark harness (W1 & W2).

Pure unit tests — zero live LLM calls and zero live GUI manipulation.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "benchmarks") not in sys.path:
    sys.path.insert(0, str(ROOT / "benchmarks"))

import windows_compare as wc  # noqa: E402
import windows_smoke_agents as wsa  # noqa: E402


# =============================================================================
# W1 (S3 port) grader tests
# =============================================================================
def test_grade_w1_pass_partial_and_empty() -> None:
    empty = wc.grade_w1(None)
    assert empty["ok"] is False
    assert empty["score"] == 0
    assert empty["max_score"] == 6

    perfect_payload: dict[str, Any] = {
        "notice_closed": True,
        "session_extended": True,
        "schedule_code": "TR-2026-114",
        "applicant": "김민수",
        "approver": "박지훈 팀장 (엔터프라이즈본부)",
        "corp_card_increase": True,
        "receipt_mode": "PDF 일괄제출",
        "budget_code": "BUD-2026-Q4-BIZ",
        "budget_recovered_from_expired": True,
        "seats": ["6a", "5A"],
    }
    g_ok = wc.grade_w1(perfect_payload)
    assert g_ok["ok"] is True
    assert g_ok["score"] == 6
    assert g_ok["max_score"] == 6

    wrong_seats = {**perfect_payload, "seats": ["5A", "5B"]}
    g_seat = wc.grade_w1(wrong_seats)
    assert g_seat["ok"] is False
    assert g_seat["ktx_seats"] is False
    assert g_seat["score"] == 5

    no_recovery = {**perfect_payload, "budget_recovered_from_expired": False}
    g_bud = wc.grade_w1(no_recovery)
    assert g_bud["ok"] is False
    assert g_bud["allowance_budget"] is False
    assert g_bud["score"] == 5


# =============================================================================
# W2 (S4 port) fixture & grader tests
# =============================================================================
def test_make_w2_excel_and_grade_w2(tmp_path: Path) -> None:
    xlsx = wc.make_w2_excel(tmp_path / "w2.xlsx")
    txt = tmp_path / "w2.txt"
    txt.write_text("", encoding="utf-8")
    init_mtime = xlsx.stat().st_mtime

    # Untouched template fails
    g_init = wc.grade_w2(xlsx, txt, initial_xlsx_mtime=init_mtime)
    assert g_init["ok"] is False
    assert g_init["score"] == 0

    # Populate valid paid/approved values + formulas
    wb = load_workbook(xlsx)
    ws = wb["경비정산"]
    for idx, (_, paid, approved) in enumerate(wc.W2_ITEMS, start=2):
        ws[f"B{idx}"] = paid
        ws[f"C{idx}"] = approved
    ws["C6"] = "=SUM(C2:C5)"
    ws["C7"] = "=C6*0.1"
    wb.save(str(xlsx))
    wb.close()

    txt.write_text(
        f"{wc.W2_DOC_TITLE}\n"
        "- 교통비(KTX): 119,600원\n"
        "- 숙박비: 120,000원 (한도 초과 조정)\n"
        "- 식대: 45,000원 (한도 초과 조정)\n"
        "- 회의비(다과): 24,400원\n"
        "- 최종 인정 합계: 309,000원 / 부가세 참고액: 30,900원\n",
        encoding="utf-8",
    )
    g_ok = wc.grade_w2(xlsx, txt, initial_xlsx_mtime=None)
    assert g_ok["ok"] is True
    assert g_ok["score"] == 6
    assert g_ok["max_score"] == 6

    # Hardcoded value instead of formula in C6 fails excel_formulas
    wb2 = load_workbook(xlsx)
    ws2 = wb2["경비정산"]
    ws2["C6"] = 309000
    wb2.save(str(xlsx))
    wb2.close()
    g_no_formula = wc.grade_w2(xlsx, txt)
    assert g_no_formula["ok"] is False
    assert g_no_formula["excel_formulas"] is False
    assert g_no_formula["score"] == 5

    # Missing VAT number in Notepad report fails report_content
    txt.write_text(f"{wc.W2_DOC_TITLE}\n숙박 식대 합계 309,000원\n", encoding="utf-8")
    g_bad_txt = wc.grade_w2(xlsx, txt)
    assert g_bad_txt["report_saved"] is True
    assert g_bad_txt["report_content"] is False


# =============================================================================
# LocalPagesServer, prompts, Chromium args & CLI builders
# =============================================================================
def test_local_pages_server_serves_s3_and_captures_post() -> None:
    srv = wc.LocalPagesServer(wc.PAGES_DIR)
    base = srv.start()
    try:
        with urllib.request.urlopen(f"{base}/groupware_ktx.html", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        assert "한빛그룹웨어" in html
        assert "ktx-canvas" in html

        req = urllib.request.Request(
            f"{base}/submit",
            data=json.dumps({"schedule_code": "TR-2026-114", "seats": ["5A", "6A"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        assert body == {"ok": True}
        assert srv.latest("/submit") == {"schedule_code": "TR-2026-114", "seats": ["5A", "6A"]}
        srv.clear()
        assert srv.latest("/submit") is None
    finally:
        srv.stop()


def test_prompts_chromium_args_and_allow_apps(tmp_path: Path) -> None:
    p1 = wc.build_scenario_prompt("w1")
    assert "TR-2026-114" in p1
    assert "BUD-2025-OLD" in p1
    assert "chrome.exe" in p1

    p2 = wc.build_scenario_prompt("w2", xlsx_path=tmp_path / "exp.xlsx", txt_path=tmp_path / "sum.txt")
    assert "exp.xlsx" in p2
    assert "sum.txt" in p2
    assert "=SUM(C2:C5)" in p2
    assert wc.W2_DOC_TITLE in p2

    with pytest.raises(ValueError, match="xlsx_path"):
        wc.build_scenario_prompt("w2")

    args = wc.build_chromium_launch_args(
        r"C:\pw\chrome.exe",
        tmp_path / "profile",
        "http://127.0.0.1:9999/groupware_ktx.html",
    )
    assert args[0] == r"C:\pw\chrome.exe"
    assert "--no-sandbox" in args
    assert "--force-renderer-accessibility" in args
    assert any(a.startswith("--user-data-dir=") for a in args)

    # Strict allow-lists for W1 and W2
    env_w1 = wsa.build_cuop_mcp_env(tmp_path.resolve(), wc.SCENARIOS["w1"].allow_apps, "r1", tmp_path / "s.jsonl")
    assert env_w1["CUOP_ALLOW_APPS"] == "chrome.exe"
    assert env_w1["CUOP_OVERLAY"] == "0"

    env_w2 = wsa.build_cuop_mcp_env(tmp_path.resolve(), wc.SCENARIOS["w2"].allow_apps, "r2", tmp_path / "s.jsonl")
    assert env_w2["CUOP_ALLOW_APPS"] == "excel.exe,notepad.exe"

    parsed_args = wc.parse_args(["--agent", "codex", "--tasks", "w1", "w2", "--timeout", "300"])
    assert parsed_args.agent == "codex"
    assert parsed_args.tasks == ["w1", "w2"]
    assert parsed_args.timeout == 300
