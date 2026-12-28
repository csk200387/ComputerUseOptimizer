# pyright: basic
# pyright: reportMissingImports=false
"""Pure unit tests for `benchmarks/windows_speed_bench.py`.

Covers all 5 scenario fixtures & 6-point graders (S1–S5), `codex_cu` vs `cuop`
command builders, binary auto-discovery, elicitation consent, JSONL usage/image/cost
and violation parsers, 5-hour rate-limit detection/wait/resume, checkpointing,
and `--summarize` reporting. Zero live LLM or GUI calls.
"""

from __future__ import annotations

import json
import sys
import unicodedata
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "benchmarks") not in sys.path:
    sys.path.insert(0, str(ROOT / "benchmarks"))

import windows_speed_bench as wsb  # noqa: E402


# =============================================================================
# 1. S1–S5 Fixtures & 6-Point Auto-Graders
# =============================================================================
def test_s1_fixture_and_grader(tmp_path: Path) -> None:
    doc = wsb.make_empty_docx(tmp_path / "s1.docx")
    init_mtime = doc.stat().st_mtime
    assert wsb.grade_s1(doc, initial_mtime=init_mtime)["score"] == 0

    d = Document(str(doc))
    d.add_paragraph(wsb.S1_TITLE)
    d.add_paragraph(
        "한국고속철도(KTX)는 한국철도공사가 운영하며 2004년 4월 1일에 개통된 대한민국의 고속철도 체계입니다."
    )
    d.add_paragraph("주요 차량의 영업 최고속도는 305 km/h 수준이며 표준궤 1,435 mm 궤간을 채택하고 있습니다.")
    d.add_paragraph("전국 주요 도시를 반나절 생활권으로 연결해 직장인 출장과 지역 이동 시간을 크게 줄였습니다.")
    d.add_paragraph("https://ko.wikipedia.org/wiki/%ED%95%9C%EA%B5%AD%EA%B3%A0%EC%86%8D%EC%B2%A0%EB%8F%84")
    d.save(str(doc))

    g_no_img = wsb.grade_s1(doc)
    assert g_no_img["ok"] is False
    assert g_no_img["score"] == 5
    assert g_no_img["max_score"] == 6
    assert g_no_img["images"] == 0

    # Embed a tiny 1x1 PNG so S1 achieves 6/6
    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    img_path = tmp_path / "ktx.png"
    img_path.write_bytes(png_1x1)
    d2 = Document(str(doc))
    d2.paragraphs[-1].insert_paragraph_before().add_run().add_picture(str(img_path))
    d2.save(str(doc))
    g_full = wsb.grade_s1(doc)
    assert g_full["ok"] is True
    assert g_full["score"] == 6
    assert g_full["images"] >= 1


def test_s2_fixtures_and_grader(tmp_path: Path) -> None:
    xlsx = wsb.make_s2_excel(tmp_path / "s2.xlsx")
    pptx = wsb.make_s2_ppt(tmp_path / "s2.pptx")
    assert wsb.grade_s2(xlsx, pptx, xlsx.stat().st_mtime, pptx.stat().st_mtime)["score"] == 0

    wb = load_workbook(xlsx)
    ws = wb["분기정산"]
    for idx, (client, qty, price) in enumerate(wsb.S2_TOP5, start=2):
        ws[f"A{idx}"] = client
        ws[f"B{idx}"] = qty
        ws[f"C{idx}"] = price
        ws[f"D{idx}"] = f"=B{idx}*C{idx}"
        ws[f"E{idx}"] = f"=D{idx}*0.1"
    ws["D7"] = "=SUM(D2:D6)"
    ws["E7"] = "=SUM(E2:E6)"
    ws["D8"] = "=AVERAGE(D2:D6)"
    ws["D9"] = "=MAX(D2:D6)"
    wb.save(str(xlsx))
    wb.close()

    prs = Presentation(str(pptx))
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    assert slide.shapes.title is not None
    slide.shapes.title.text = wsb.S2_PPT_TITLE
    slide.placeholders[1].text_frame.text = (  # type: ignore[union-attr]
        "총 공급가액: 42,380,000원\n평균 거래액: 8,476,000원\n최우수 거래처: 한울네트웍스"
    )
    prs.save(str(pptx))

    g = wsb.grade_s2(xlsx, pptx)
    assert g["ok"] is True
    assert g["score"] == 6
    assert g["max_score"] == 6


def test_s3_grader() -> None:
    assert wsb.grade_s3(None)["score"] == 0
    good: dict[str, Any] = {
        "notice_closed": True,
        "session_extended": True,
        "schedule_code": "TR-2026-114",
        "approver": "박지훈 팀장 (엔터프라이즈본부)",
        "applicant": "김민수",
        "corp_card_increase": True,
        "receipt_mode": "PDF 일괄제출",
        "budget_code": "BUD-2026-Q4-BIZ",
        "budget_recovered_from_expired": True,
        "seats": ["6a", "5A"],
    }
    g = wsb.grade_s3(good)
    assert g["ok"] is True
    assert g["score"] == 6

    bad_seat = {**good, "seats": ["5A", "5B"]}
    g_bad = wsb.grade_s3(bad_seat)
    assert g_bad["ok"] is False
    assert g_bad["ktx_seats"] is False
    assert g_bad["score"] == 5


def test_s4_fixtures_and_grader_txt_rtf_and_nfd(tmp_path: Path) -> None:
    xlsx = wsb.make_s4_excel(tmp_path / "s4.xlsx")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    assert wsb.grade_s4(xlsx, out_dir, initial_xlsx_mtime=xlsx.stat().st_mtime)["score"] == 0

    wb = load_workbook(xlsx)
    ws = wb["경비정산"]
    for idx, (_, paid, app) in enumerate(wsb.S4_ITEMS, start=2):
        ws[f"B{idx}"] = paid
        ws[f"C{idx}"] = app
    ws["C6"] = "=SUM(C2:C5)"
    ws["C7"] = "=C6*0.1"
    wb.save(str(xlsx))
    wb.close()

    txt_path = out_dir / f"{wsb.S4_DOC_STEM}.txt"
    txt_path.write_text(
        f"{wsb.S4_DOC_TITLE}\n"
        "- 교통비(KTX): 119,600원\n"
        "- 숙박비: 120,000원 (한도 초과 조정)\n"
        "- 식대: 45,000원 (한도 초과 조정)\n"
        "- 회의비(다과): 24,400원\n"
        "- 최종 인정 합계: 309,000원, 부가세 참고액: 30,900원\n",
        encoding="utf-8",
    )
    g_txt = wsb.grade_s4(xlsx, out_dir)
    assert g_txt["ok"] is True
    assert g_txt["score"] == 6

    # Verify NFD filename + RTF support
    nfd_dir = tmp_path / "out_nfd"
    nfd_dir.mkdir()

    def _rtf_escape(text: str) -> str:
        return "".join(ch if ord(ch) < 128 else f"\\u{ord(ch)}?" for ch in text)

    nfd_file = nfd_dir / unicodedata.normalize("NFD", f"{wsb.S4_DOC_STEM}.rtf")
    nfd_file.write_text(
        f"{{\\rtf1\\ansi\\uc1 {_rtf_escape(wsb.S4_DOC_TITLE)}\\par "
        f"{_rtf_escape('숙박 식대 조정 합계 309,000원 부가세 30,900원')}}}",
        encoding="ascii",
    )
    g_rtf = wsb.grade_s4(xlsx, nfd_dir)
    assert g_rtf["ok"] is True
    assert g_rtf["score"] == 6


def test_s5_fixtures_and_grader(tmp_path: Path) -> None:
    xlsx = wsb.make_s5_excel(tmp_path / "s5.xlsx")
    docx = wsb.make_empty_docx(tmp_path / "s5.docx")

    g_init = wsb.grade_s5(xlsx, docx, None)
    assert g_init["excel_fixed"] is False
    assert g_init["excel_sum"] is False
    assert g_init["score"] == 0

    wb = load_workbook(xlsx)
    ws = wb["거래처정산"]
    for idx, (po, _, _, qty, price, _) in enumerate(wsb.S5_LEDGER, start=2):
        if po in wsb.S5_EXCEL_BUGS:
            ws[f"D{idx}"] = qty
            ws[f"E{idx}"] = price
    ws["F20"] = "=SUM(F2:F19)"
    wb.save(str(xlsx))
    wb.close()

    d = Document(str(docx))
    d.add_paragraph(wsb.S5_WORD_TITLE)
    d.add_paragraph("정정 건: PO-2612-03, PO-2612-07, PO-2612-12, PO-2612-16 — 최종 합계 27,680,000원")
    d.save(str(docx))

    payload = {
        "rows": [
            {
                "po": po,
                "status": "정정완료" if po in wsb.S5_EXCEL_BUGS else st,
                "reason": "수량/단가 원장 기준 정정" if po in wsb.S5_EXCEL_BUGS else "",
            }
            for po, _, _, _, _, st in wsb.S5_LEDGER
        ]
    }
    g_ok = wsb.grade_s5(xlsx, docx, payload)
    assert g_ok["ok"] is True
    assert g_ok["score"] == 6

    # Extra row falsely marked 정정완료 fails erp_exact_4
    bad_payload = {
        "rows": [
            {**r, "status": "정정완료", "reason": "오정정"} if r["po"] == "PO-2612-01" else r
            for r in payload["rows"]
        ]
    }
    g_bad = wsb.grade_s5(xlsx, docx, bad_payload)
    assert g_bad["erp_posted"] is True
    assert g_bad["erp_exact_4"] is False
    assert g_bad["score"] == 5


# =============================================================================
# 2. Command Builders, Binary Auto-Discovery & Elicitation Consent
# =============================================================================
def test_find_codex_cu_binary_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_CU_BIN", raising=False)
    fake_root = tmp_path / "appx" / "OpenAI.Codex_2p2nqsd0c76g0"
    fake_bin = fake_root / "resources" / "codex-computer-use.exe"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_bytes(b"MZ")

    assert wsb.find_codex_cu_binary(explicit=fake_bin) == fake_bin.resolve()
    assert wsb.find_codex_cu_binary(search_roots=[tmp_path / "appx"]) == fake_bin.resolve()
    assert wsb.find_codex_cu_binary(search_roots=[tmp_path / "empty"]) is None

    # Full Codex Desktop cua_repl layout discovery
    cua_bin = tmp_path / "appx2" / "app" / "resources" / "cua_node" / "bin"
    node_exe = cua_bin / "node.exe"
    nr_exe = cua_bin / "node_repl.exe"
    cua_mjs = cua_bin / "node_modules" / "@oai" / "cua-repl" / "bin" / "cua-repl.mjs"
    sky_exe = cua_bin / "node_modules" / "@oai" / "sky" / "bin" / "windows" / "codex-computer-use.exe"
    for f in (node_exe, nr_exe, cua_mjs, sky_exe):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"ok")
    rt = wsb.find_codex_cu_runtime(search_roots=[tmp_path / "appx2"])
    assert rt is not None
    assert rt.node_exe == node_exe.resolve()
    assert rt.cua_repl_mjs == cua_mjs.resolve()
    assert rt.node_repl_exe == nr_exe.resolve()
    assert rt.codex_cu_bin == sky_exe.resolve()

    cmd_cua_repl = wsb.build_codex_app_server_command(
        "codex_cu",
        "run99999",
        (tmp_path / "cuop-home").resolve(),
        wsb.SCENARIOS["s3"],
        codex_bin="codex.exe",
        codex_cu_runtime=rt,
    )
    joined_repl = " ".join(cmd_cua_repl)
    assert "mcp_servers.cua_repl.command=" in joined_repl
    assert "CODEX_CLI_PATH" not in joined_repl  # custom launcher avoids sandbox-managed execution
    assert "CUA_REPL_ENABLED_SURFACES=" in joined_repl and "computer" in joined_repl
    assert "CUA_REPL_NODE_REPL_PATH=" in joined_repl
    launcher = (tmp_path / "cuop-home" / "cua-launcher.mjs").read_text(encoding="utf-8")
    assert "--disable-sandbox" in launcher
    assert "create_launch_environment" in launcher
    assert "environment.js" in launcher
    # Windows UWP AUMID consent (Calculator) is accepted for S4 only
    s4 = wsb.SCENARIOS["s4"]
    calc_params = {
        "serverName": "cua_repl",
        "message": "Allow Codex to use Calculator?",
        "mode": "form",
        "requestedSchema": {"type": "object", "properties": {}},
        "threadId": "t1",
        "turnId": "u1",
        "_meta": {"tool_params": {"app": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"}},
    }
    assert wsb.consent_for(s4, calc_params, "t1", "u1") == {"action": "accept", "content": {}}
    assert wsb.consent_for(wsb.SCENARIOS["s3"], calc_params, "t1", "u1") == {"action": "decline"}
    # Windows 11 Notepad UWP AUMID consent is accepted for S4 only
    notepad_params = {
        **calc_params,
        "message": "Allow Codex to use 메모장?",
        "_meta": {"tool_params": {"app": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"}},
    }
    assert wsb.consent_for(s4, notepad_params, "t1", "u1") == {"action": "accept", "content": {}}
    assert wsb.consent_for(wsb.SCENARIOS["s3"], notepad_params, "t1", "u1") == {"action": "decline"}


def test_build_codex_app_server_commands_cuop_and_codex_cu(tmp_path: Path) -> None:
    home = (tmp_path / "cuop-home").resolve()
    spec = wsb.SCENARIOS["s3"]

    cmd_cuop = wsb.build_codex_app_server_command(
        "cuop",
        "run12345",
        home,
        spec,
        effort="medium",
        step_log=tmp_path / "steps.jsonl",
        codex_bin="codex.exe",
        uv_bin="uv.exe",
        project_root=tmp_path,
    )
    joined_cuop = " ".join(cmd_cuop)
    assert cmd_cuop[:2] == ["codex.exe", "app-server"]
    assert 'web_search="disabled"' in cmd_cuop
    assert "--disable" in cmd_cuop and "shell_tool" in cmd_cuop and "computer_use" in cmd_cuop
    assert "mcp_servers.cuop.command=" in joined_cuop
    assert "CUOP_ALLOW_APPS=" in joined_cuop and "chrome.exe" in joined_cuop
    assert "CUOP_OVERLAY=" in joined_cuop and '"0"' in joined_cuop

    # Relative step_log must always resolve to an absolute path so codex app-server temp cwd never fails
    rel_env = wsb.build_cuop_mcp_env(home, spec.allow_apps, "run12345", Path("logs/rel/steps.jsonl"))
    assert Path(rel_env["CUOP_STEP_LOG"]).is_absolute()
    assert rel_env["CUOP_OVERLAY"] == "0"
    assert "CUOP_OVERLAY_RECORD" not in rel_env

    # --overlay and --overlay-record flags propagate CUOP_OVERLAY=1 and CUOP_OVERLAY_RECORD=1
    ov_env = wsb.build_cuop_mcp_env(
        home, spec.allow_apps, "run12345", tmp_path / "steps.jsonl", overlay=True, overlay_record=True
    )
    assert ov_env["CUOP_OVERLAY"] == "1"
    assert ov_env["CUOP_OVERLAY_RECORD"] == "1"

    cmd_cuop_ov = wsb.build_codex_app_server_command(
        "cuop",
        "run12345",
        home,
        spec,
        effort="medium",
        step_log=tmp_path / "steps.jsonl",
        codex_bin="codex.exe",
        uv_bin="uv.exe",
        project_root=tmp_path,
        overlay=True,
        overlay_record=True,
    )
    joined_cuop_ov = " ".join(cmd_cuop_ov)
    assert 'CUOP_OVERLAY="1"' in joined_cuop_ov
    assert 'CUOP_OVERLAY_RECORD="1"' in joined_cuop_ov

    default_args = wsb.parse_args([])
    assert default_args.overlay is False
    assert default_args.overlay_record is False
    ov_args = wsb.parse_args(["--overlay", "--overlay-record"])
    assert ov_args.overlay is True
    assert ov_args.overlay_record is True

    with pytest.raises(FileNotFoundError, match="codex-computer-use.exe"):
        wsb.build_codex_app_server_command("codex_cu", "run12345", home, spec, codex_cu_bin=None)

    fake_cu = tmp_path / "codex-computer-use.exe"
    fake_cu.write_bytes(b"MZ")
    cmd_cu = wsb.build_codex_app_server_command(
        "codex_cu",
        "run12345",
        home,
        spec,
        effort="medium",
        codex_bin="codex.exe",
        codex_cu_bin=fake_cu,
    )
    joined_cu = " ".join(cmd_cu)
    assert "computer_use" not in cmd_cu  # native CU feature stays enabled for codex_cu
    assert "shell_tool" in cmd_cu  # shell still disabled for fair comparison
    assert "mcp_servers.computer-use.command=" in joined_cu
    assert 'mcp_servers.computer-use.args=["mcp"]' in joined_cu


def test_consent_for_allows_only_scenario_apps() -> None:
    s3 = wsb.SCENARIOS["s3"]
    base_params = {
        "serverName": "computer-use",
        "message": "Allow ChatGPT to use Google Chrome for Testing?",
        "mode": "form",
        "requestedSchema": {"type": "object", "properties": {}},
        "threadId": "t1",
        "turnId": "u1",
    }
    assert wsb.consent_for(s3, base_params, "t1", "u1") == {"action": "accept", "content": {}}
    assert wsb.consent_for(s3, {**base_params, "message": "Allow Codex to use Chrome?"}, "t1", "u1") == {
        "action": "accept",
        "content": {},
    }
    # Official Windows cua_repl elicitation format with _meta.tool_params.app
    cua_repl_ok = {
        **base_params,
        "serverName": "cua_repl",
        "message": "Allow Codex to use Google Chrome for Testing?",
        "_meta": {"tool_params": {"app": "chrome.exe"}},
    }
    assert wsb.consent_for(s3, cua_repl_ok, "t1", "u1") == {"action": "accept", "content": {}}
    cua_repl_bad = {
        **cua_repl_ok,
        "_meta": {"tool_params": {"app": "explorer.exe"}},
    }
    assert wsb.consent_for(s3, cua_repl_bad, "t1", "u1") == {"action": "decline"}
    assert wsb.consent_for(s3, {**base_params, "message": "Allow ChatGPT to use PowerShell?"}, "t1", "u1") == {
        "action": "decline"
    }
    assert wsb.consent_for(s3, {**base_params, "serverName": "other"}, "t1", "u1") == {"action": "decline"}
    assert wsb.consent_for(s3, base_params, "wrong-thread", "u1") == {"action": "decline"}


# =============================================================================
# 3. JSONL Event / Usage / Image / Cost / Violation Parsers
# =============================================================================
def test_summarize_events_usage_images_cost_and_violations() -> None:
    s3 = wsb.SCENARIOS["s3"]
    events_cuop = [
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "cuop",
                "tool": "desktop_snapshot",
                "arguments": {"app": "chrome.exe"},
                "result": {"content": [{"type": "text", "text": "ok"}]},
            },
        },
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "cuop",
                "tool": "desktop_screenshot",
                "arguments": {"app": "chrome.exe"},
                "result": {"content": [{"type": "image", "data": "abc"}]},
            },
        },
        {
            "type": "turn.completed",
            "status": "completed",
            "model_calls": 5,
            "usage": {
                "input_tokens": 200_000,
                "cached_input_tokens": 150_000,
                "output_tokens": 2_000,
                "reasoning_output_tokens": 500,
            },
        },
    ]
    s = wsb.summarize_events(events_cuop, "cuop", s3)
    assert s["turns"] == 5
    assert s["tool_calls"] == 2
    assert s["images"] == 1
    assert s["input_tokens"] == 200_000
    assert s["cached_tokens"] == 150_000
    assert s["output_tokens"] == 2_000
    assert s["total_tokens"] == 202_000
    # (50k * 2.0 + 150k * 0.1 + 2k * 10.0) / 1e6 = (100k + 15k + 20k) / 1e6 = 0.135
    assert s["cost_usd"] == 0.135
    assert s["violations"] == []

    # Unpacked desktop_run forbidden launch + shell execution flagged
    bad_events = [
        {"type": "item.completed", "item": {"type": "command_execution"}},
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "cuop",
                "tool": "desktop_run",
                "arguments": {"steps": [{"command": "launch", "app": "notepad.exe"}]},
                "result": {},
            },
        },
    ]
    bad_s = wsb.summarize_events(bad_events, "cuop", s3)
    assert "command_executionx1" in bad_s["violations"]
    assert "tool:desktop_launch" in bad_s["violations"]

    # codex_cu disallowed app flagged + multi-image counted
    cu_events = [
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "computer-use",
                "tool": "click",
                "arguments": {"app": "powershell.exe"},
                "result": {"content": [{"type": "input_image"}, {"type": "image"}]},
            },
        }
    ]
    cu_s = wsb.summarize_events(cu_events, "codex_cu", s3)
    assert cu_s["images"] == 2
    assert "app:powershell.exe" in cu_s["violations"]


# =============================================================================
# 4. 5-Hour Rate Limit Detection, Timestamp Parsing & Auto-Wait / Resume
# =============================================================================
def test_rate_limit_parsing_detection_and_auto_wait(tmp_path: Path) -> None:
    now = 1_766_300_000.0
    assert wsb.parse_reset_timestamp('{"resetsAt": 1766318000}', now=now) == 1_766_318_000.0
    assert wsb.parse_reset_timestamp('{"resets_at": 1766318000000}', now=now) == 1_766_318_000.0
    assert wsb.parse_reset_timestamp('{"retry_after": 1200}', now=now) == now + 1200
    assert wsb.parse_reset_timestamp("Try again in 2 hours 15 minutes", now=now) == now + 8100
    assert wsb.parse_reset_timestamp("1시간 30분 후 재시도", now=now) == now + 5400
    iso = "2026-12-21T06:00:00+09:00"
    assert wsb.parse_reset_timestamp(f"resets at {iso}", now=now) == datetime.fromisoformat(iso).timestamp()

    rl_snap = {"primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1_766_318_000}}
    ev_limit = [
        {
            "type": "turn.completed",
            "status": "failed",
            "error": {"message": "You have hit your usage limit", "codexErrorInfo": "usageLimitExceeded"},
        }
    ]
    info = wsb.detect_rate_limit(ev_limit, "turn failed", rl_snap, now=now)
    assert info.is_limit is True
    assert info.reason == "usageLimitExceeded"
    assert info.resets_at == 1_766_318_000.0

    ev_429 = [
        {"type": "error", "params": {"error": {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}}}}}
    ]
    assert wsb.detect_rate_limit(ev_429, None, None, now=now).reason == "http_429"
    assert wsb.detect_rate_limit([], "timeout 1800s", {"primary": {"usedPercent": 40}}).is_limit is False

    # Auto-wait sleeps cleanly for 5h limit and confirms via probe
    clock = [1000.0]
    slept: list[float] = []

    def fake_sleep(sec: float) -> None:
        slept.append(sec)
        clock[0] += sec

    probes = iter([{"primary": {"usedPercent": 2, "windowDurationMins": 300, "resetsAt": 20_000}}])
    resumed = wsb.wait_for_limit_reset(
        wsb.RateLimitInfo(
            is_limit=True,
            reason="usageLimitExceeded",
            resets_at=1120.0,
            window_mins=300,
            used_percent=100,
        ),
        pending_slot={"scenario": "s3", "run": 1, "harness": "cuop"},
        out_dir=tmp_path,
        buffer_sec=60,
        max_wait_hours=6.0,
        probe_fn=lambda: next(probes, None),
        sleep_fn=fake_sleep,
        now_fn=lambda: clock[0],
    )
    assert resumed is True
    assert sum(slept) == 180.0
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["status"] == "resuming"

    # Weekly limit (> 6h) pauses without sleeping
    slept.clear()
    paused = wsb.wait_for_limit_reset(
        wsb.RateLimitInfo(
            is_limit=True,
            reason="secondary_quota_100pct",
            resets_at=clock[0] + 48 * 3600,
            window_mins=10080,
            used_percent=100,
        ),
        pending_slot={"scenario": "s5", "run": 3, "harness": "codex_cu"},
        out_dir=tmp_path,
        max_wait_hours=6.0,
        probe_fn=lambda: None,
        sleep_fn=fake_sleep,
        now_fn=lambda: clock[0],
    )
    assert paused is False
    assert slept == []
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["status"] == "paused_long_limit"


# =============================================================================
# 5. Schedule, Resume Checkpointing, Summary Table, CLI & Local HTTP Server
# =============================================================================
def test_schedule_resume_and_summary_table(tmp_path: Path) -> None:
    plan = wsb.build_schedule(["s1", "s3"], ["cuop", "codex_cu"], runs=2)
    assert plan == [
        ("s1", 1, "cuop"),
        ("s1", 1, "codex_cu"),
        ("s1", 2, "codex_cu"),
        ("s1", 2, "cuop"),
        ("s3", 1, "cuop"),
        ("s3", 1, "codex_cu"),
        ("s3", 2, "codex_cu"),
        ("s3", 2, "cuop"),
    ]

    rows = [
        {
            "scenario": "s3",
            "harness": "codex_cu",
            "run": 1,
            "valid": True,
            "ok": True,
            "score": 6,
            "elapsed_s": 120.0,
            "turns": 24,
            "tool_calls": 50,
            "images": 40,
            "input_tokens": 800_000,
            "cost_usd": 0.200,
        },
        {
            "scenario": "s3",
            "harness": "cuop",
            "run": 1,
            "valid": True,
            "ok": True,
            "score": 6,
            "elapsed_s": 60.0,
            "turns": 18,
            "tool_calls": 16,
            "images": 1,
            "input_tokens": 400_000,
            "cost_usd": 0.100,
        },
        # Invalid / rate-limited / setup-error runs must NOT be treated as completed or included in stats
        {"scenario": "s3", "harness": "cuop", "run": 2, "valid": False, "rate_limited": True, "elapsed_s": 5.0},
        {"scenario": "s3", "harness": "codex_cu", "run": 2, "valid": False, "error": "setup: busy"},
    ]
    runs_file = tmp_path / "runs.jsonl"
    runs_file.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    loaded = wsb.load_runs(runs_file)
    assert wsb.completed_slots(loaded) == {("s3", 1, "codex_cu"), ("s3", 1, "cuop")}

    table = wsb.format_summary_table(loaded, ["s3"])
    assert "2.00x" in table
    assert "-97.5%" in table  # images: 1 vs 40
    assert "-50.0%" in table  # tokens & cost: 400k vs 800k, $0.100 vs $0.200
    assert "**OVERALL**" in table


def test_cli_parse_args_prompts_and_local_pages_server(tmp_path: Path) -> None:
    args = wsb.parse_args(
        [
            "--scenarios",
            "s1,s3,s5",
            "--runs",
            "3",
            "--harnesses",
            "codex_cu,cuop",
            "--model",
            "gpt-6.2-sol",
            "--effort",
            "medium",
            "--out-dir",
            str(tmp_path),
            "--resume",
        ]
    )
    assert args.scenario_list == ["s1", "s3", "s5"]
    assert args.harness_list == ["codex_cu", "cuop"]
    assert args.runs == 3
    assert args.resume is True
    assert args.auto_wait_limit is True

    # Prompts cover S1–S5 without CUOP-specific bias
    p1 = wsb.build_prompt("s1", doc_path=tmp_path / "s1.docx", dl_dir=tmp_path / "dl")
    p2 = wsb.build_prompt("s2", xlsx_path=tmp_path / "s2.xlsx", pptx_path=tmp_path / "s2.pptx")
    p3 = wsb.build_prompt("s3")
    p4 = wsb.build_prompt(
        "s4",
        pdf_path=tmp_path / "r.pdf",
        xlsx_path=tmp_path / "s4.xlsx",
        txt_path=tmp_path / "s4.txt",
    )
    p5 = wsb.build_prompt("s5", xlsx_path=tmp_path / "s5.xlsx", doc_path=tmp_path / "s5.docx")
    for p in (p1, p2, p3, p4, p5):
        assert "desktop_screenshot" not in p
        assert "CUOP MCP" not in p
    assert wsb.S1_TITLE in p1
    assert wsb.S2_PPT_TITLE in p2
    assert "TR-2026-114" in p3
    assert wsb.S4_DOC_TITLE in p4
    assert wsb.S5_WORD_TITLE in p5

    # LocalPagesServer serves mock pages and captures /submit & /reconcile
    srv = wsb.LocalPagesServer(wsb.PAGES_DIR)
    base = srv.start()
    try:
        for page_name in ("sales_dashboard.html", "groupware_ktx.html", "expense_receipt.html", "erp_ledger.html"):
            with urllib.request.urlopen(f"{base}/{page_name}", timeout=5) as resp:
                assert resp.status == 200
        req = urllib.request.Request(
            f"{base}/reconcile",
            data=json.dumps({"rows": [{"po": "PO-2612-03", "status": "정정완료", "reason": "수량 정정"}]}).encode(
                "utf-8"
            ),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
        latest = srv.latest("/reconcile")
        assert latest is not None and latest["rows"][0]["po"] == "PO-2612-03"
    finally:
        srv.stop()


def test_live_progress_logging_fsync_state_and_markdown(tmp_path: Path) -> None:
    slot = {"scenario": "s1", "run": 1, "harness": "codex_cu", "index": 1, "total": 50}
    wsb.append_progress(tmp_path, "setup", "launching Word + Chrome", slot=slot)
    wsb.append_progress(tmp_path, "running", "heartbeat turns=3 tools=2", slot=slot)
    log_text = (tmp_path / "progress.log").read_text(encoding="utf-8")
    assert "[setup] [1/50 S1 r1 codex_cu] launching Word + Chrome" in log_text
    assert "[running] [1/50 S1 r1 codex_cu] heartbeat turns=3 tools=2" in log_text

    runs_log = tmp_path / "runs.jsonl"
    r1 = {
        "scenario": "s1",
        "harness": "codex_cu",
        "run": 1,
        "valid": True,
        "ok": True,
        "score": 6,
        "max_score": 6,
        "elapsed_s": 140.0,
        "turns": 30,
        "tool_calls": 28,
        "images": 12,
        "input_tokens": 900_000,
        "cost_usd": 0.21,
        "timestamp": "2026-12-28T10:15:00",
        "error": None,
    }
    r2 = {
        "scenario": "s1",
        "harness": "cuop",
        "run": 1,
        "valid": True,
        "ok": True,
        "score": 6,
        "max_score": 6,
        "elapsed_s": 70.0,
        "turns": 15,
        "tool_calls": 14,
        "images": 1,
        "input_tokens": 300_000,
        "cost_usd": 0.08,
        "timestamp": "2026-12-28T10:17:00",
        "error": None,
    }
    wsb.append_run_record(runs_log, r1)
    wsb.append_run_record(runs_log, r2)
    loaded = wsb.load_runs(runs_log)
    assert len(loaded) == 2

    wsb.write_state(
        tmp_path,
        {
            "status": "running",
            "phase": "completed_run",
            "completed": 2,
            "total": 50,
            "current_slot": {"scenario": "s1", "run": 1, "harness": "cuop", "index": 2, "total": 50},
            "last_result": wsb._compact_result(r2),
            "rate_limit": None,
        },
    )
    st = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert st["completed"] == 2 and st["total"] == 50 and st["phase"] == "completed_run"
    assert st["last_result"]["harness"] == "cuop" and st["last_result"]["ok"] is True

    md_path = wsb.write_live_progress(
        tmp_path,
        loaded,
        total_slots=50,
        scenarios=["s1", "s2", "s3", "s4", "s5"],
        current_slot={"scenario": "s1", "run": 2, "harness": "cuop", "index": 3, "total": 50},
        phase="running",
    )
    md = md_path.read_text(encoding="utf-8")
    assert "2/50 (4.0%)" in md
    assert "2.00x" in md
    assert "## Chronological Run Log" in md
    assert "| 1 | 2026-12-28T10:15:00 | S1 | 1 | codex_cu | PASS | 6/6 |" in md
    assert "| 2 | 2026-12-28T10:17:00 | S1 | 1 | cuop | PASS | 6/6 |" in md

