# pyright: basic
# pyright: reportMissingImports=false
"""한국인 직장인 실무 5종 속도 비교 하네스(`benchmarks/compare_speed.py`) 단위 테스트."""

from __future__ import annotations

import sys
import unicodedata
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "benchmarks") not in sys.path:
    sys.path.insert(0, str(ROOT / "benchmarks"))

import compare_speed as cs  # noqa: E402
import tasks_office as office  # noqa: E402


def test_parse_reset_timestamp_formats() -> None:
    now = 1_766_300_000.0
    assert cs.parse_reset_timestamp('{"resetsAt": 1766318000}', now=now) == 1_766_318_000.0
    assert cs.parse_reset_timestamp('{"resets_at": 1766318000000}', now=now) == 1_766_318_000.0
    assert cs.parse_reset_timestamp('{"resets_in_seconds": 3600}', now=now) == now + 3600
    assert cs.parse_reset_timestamp("Usage limit reached. Try again in 2 hours 15 minutes.", now=now) == now + 8100
    assert cs.parse_reset_timestamp("5시간 한도 도달, 1시간 30분 후 재시도하세요", now=now) == now + 5400
    iso = "2026-12-21T06:00:00+09:00"
    assert cs.parse_reset_timestamp(f"resets at {iso}", now=now) == datetime.fromisoformat(iso).timestamp()
    at_ts = cs.parse_reset_timestamp("Try again at 05:30", now=now)
    assert at_ts is not None and at_ts > now


def test_detect_rate_limit_structured_and_text() -> None:
    rl_snap = {"primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1_766_318_000}}
    events = [
        {
            "type": "turn.completed",
            "status": "failed",
            "error": {"message": "You have hit your usage limit", "codexErrorInfo": "usageLimitExceeded"},
        }
    ]
    info = cs.detect_rate_limit(events, "turn failed", rl_snap, now=1_766_300_000.0)
    assert info.is_limit is True
    assert info.reason == "usageLimitExceeded"
    assert info.resets_at == 1_766_318_000.0
    assert info.window_mins == 300

    # HTTP 429 코드 감지
    ev_429 = [
        {"type": "error", "params": {"error": {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}}}}}
    ]
    info_429 = cs.detect_rate_limit(ev_429, None, None, now=1_766_300_000.0)
    assert info_429.is_limit is True
    assert info_429.reason == "http_429"

    # 일반 오류는 한도로 오탐하지 않는다
    normal = cs.detect_rate_limit([], "timeout 1800s", {"primary": {"usedPercent": 40, "resetsAt": 1_766_318_000}})
    assert normal.is_limit is False


def test_wait_for_limit_reset_auto_resumes_5h_and_pauses_weekly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cs, "OUT", tmp_path)
    monkeypatch.setattr(cs, "STATE_FILE", tmp_path / "state.json")

    clock = [1000.0]
    slept: list[float] = []

    def fake_now() -> float:
        return clock[0]

    def fake_sleep(sec: float) -> None:
        slept.append(sec)
        clock[0] += sec

    # 1) 2시간(5h 한도 범위) 대기 후 리셋 확인 → True
    probes = iter([{"primary": {"usedPercent": 5, "windowDurationMins": 300, "resetsAt": 20_000}}])
    ok = cs.wait_for_limit_reset(
        cs.RateLimitInfo(
            is_limit=True, reason="usageLimitExceeded", resets_at=1000.0 + 120.0, window_mins=300, used_percent=100
        ),
        pending_slot={"task": "s2", "rep": 2, "mode": "cuop"},
        buffer_sec=60,
        max_wait_hours=6.0,
        probe_fn=lambda: next(probes, None),
        sleep_fn=fake_sleep,
        now_fn=fake_now,
    )
    assert ok is True
    assert sum(slept) == 180.0

    # 2) 주간 한도(48시간) > max_wait_hours(6h) → 대기하지 않고 False
    slept.clear()
    ok_long = cs.wait_for_limit_reset(
        cs.RateLimitInfo(
            is_limit=True,
            reason="secondary_quota_100pct",
            resets_at=clock[0] + 48 * 3600,
            window_mins=10080,
            used_percent=100,
        ),
        pending_slot={"task": "s5", "rep": 4, "mode": "cu"},
        buffer_sec=60,
        max_wait_hours=6.0,
        probe_fn=lambda: None,
        sleep_fn=fake_sleep,
        now_fn=fake_now,
    )
    assert ok_long is False
    assert slept == []


def test_schedule_completed_slots_and_speed_table() -> None:
    plan = cs.build_schedule(["s1", "s2"], ["cu", "cuop"], repeat=4)
    # 홀수 rep: cu→cuop, 짝수 rep: cuop→cu
    assert plan[:4] == [("s1", 1, "cu"), ("s1", 1, "cuop"), ("s1", 2, "cuop"), ("s1", 2, "cu")]

    rows = [
        {
            "task": "s1",
            "rep": 1,
            "mode": "cu",
            "valid": True,
            "success": True,
            "seconds": 200.0,
            "model_calls": 30,
            "tool_calls": 60,
            "images": 50,
            "total": 1_200_000,
            "cost": 0.4,
        },
        {
            "task": "s1",
            "rep": 1,
            "mode": "cuop",
            "valid": True,
            "success": True,
            "seconds": 100.0,
            "model_calls": 20,
            "tool_calls": 35,
            "images": 2,
            "total": 500_000,
            "cost": 0.12,
        },
        # 한도 중단 · setup 실패 · trial은 완료 슬롯과 평균에서 제외
        {"task": "s1", "rep": 2, "mode": "cu", "valid": False, "rate_limited": True, "seconds": 12.0},
        {"task": "s1", "rep": 2, "mode": "cuop", "valid": False, "error": "setup: busy"},
        {"task": "s1", "rep": 3, "mode": "cu", "valid": True, "trial": True, "seconds": 999.0},
    ]
    done = cs.completed_slots(rows)
    assert done == {("s1", 1, "cu"), ("s1", 1, "cuop")}
    tbl = cs.format_speed_table(rows, ["s1"])
    assert "2.00x" in tbl
    assert "| s1 | cuop | 1/1 | 100.0 |" in tbl


def test_s1_grader(tmp_path: Path) -> None:
    doc = tmp_path / "s1.docx"
    d = Document()
    d.add_paragraph(cs.S1_TITLE)
    d.add_paragraph(
        "한국고속철도(KTX)는 한국철도공사가 운영하며 2004년 4월 1일에 개통된 대한민국의 고속철도 체계입니다."
    )
    d.add_paragraph("주요 차량의 영업 최고속도는 305 km/h 수준이며 표준궤 1,435 mm 궤간을 채택하고 있습니다.")
    d.add_paragraph("전국 주요 도시를 반나절 생활권으로 연결해 직장인 출장과 지역 이동 시간을 크게 줄였습니다.")
    d.add_paragraph("https://ko.wikipedia.org/wiki/%ED%95%9C%EA%B5%AD%EA%B3%A0%EC%86%8D%EC%B2%A0%EB%8F%84")
    # 이미지 없는 경우: 5/6 실패
    d.save(str(doc))
    g_no_img = cs.grade_s1(doc)
    assert g_no_img["ok"] is False and g_no_img["score"] == 5 and g_no_img["images"] == 0


def test_s2_fixtures_and_grader(tmp_path: Path) -> None:
    xlsx = cs.make_s2_excel(tmp_path / "s2.xlsx")
    pptx = cs.make_s2_ppt(tmp_path / "s2.pptx")
    assert office._ours(xlsx) and office._ours(pptx)
    assert cs.grade_s2(xlsx, pptx)["ok"] is False

    wb = load_workbook(xlsx)
    ws = wb["분기정산"]
    for idx, (client, qty, price) in enumerate(cs.S2_TOP5, start=2):
        ws[f"A{idx}"] = client
        ws[f"B{idx}"] = qty
        ws[f"C{idx}"] = price
        ws[f"D{idx}"] = f"=B{idx}*C{idx}"
        ws[f"E{idx}"] = f"=D{idx}*0.1"
    ws["D7"] = "=SUM(D2:D6)"
    ws["E7"] = "=SUM(E2:E6)"
    ws["D8"] = "=AVERAGE(D2:D6)"
    ws["D9"] = "=MAX(D2:D6)"
    wb.save(xlsx)

    prs = Presentation(str(pptx))
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    assert slide.shapes.title is not None
    slide.shapes.title.text = cs.S2_PPT_TITLE
    slide.placeholders[
        1
    ].text_frame.text = "총 공급가액: 42,380,000원\n평균 거래액: 8,476,000원\n최우수 거래처: 한울네트웍스"  # type: ignore[union-attr]
    prs.save(str(pptx))

    g = cs.grade_s2(xlsx, pptx)
    assert g["ok"] is True and g["score"] == 6


def test_s3_grader() -> None:
    assert cs.grade_s3(None)["ok"] is False
    good = {
        "notice_closed": True,
        "session_extended": True,
        "schedule_code": "TR-2026-114",
        "approver": "박지훈 팀장 (엔터프라이즈본부)",
        "applicant": "김민수",
        "corp_card_increase": True,
        "receipt_mode": "PDF 일괄제출",
        "budget_code": "BUD-2026-Q4-BIZ",
        "budget_recovered_from_expired": True,
        "seats": ["6A", "5A"],
    }
    g = cs.grade_s3(good)
    assert g["ok"] is True and g["score"] == 6
    bad_seat = {**good, "seats": ["2A", "5A"]}
    assert cs.grade_s3(bad_seat)["ktx_seats"] is False


def test_s4_fixtures_and_grader(tmp_path: Path) -> None:
    xlsx = cs.make_s4_excel(tmp_path / "s4.xlsx")
    assert office._ours(xlsx)
    wb = load_workbook(xlsx)
    ws = wb["경비정산"]
    for idx, (_, paid, app) in enumerate(cs.S4_ITEMS, start=2):
        ws[f"B{idx}"] = paid
        ws[f"C{idx}"] = app
    ws["C6"] = "=SUM(C2:C5)"
    ws["C7"] = "=C6*0.1"
    wb.save(xlsx)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    rtf_path = out_dir / "출장비_정산요약.rtf"

    def _rtf_escape(text: str) -> str:
        return "".join(ch if ord(ch) < 128 else f"\\u{ord(ch)}?" for ch in text)

    title_rtf = _rtf_escape(cs.S4_DOC_TITLE)
    body_rtf = _rtf_escape(
        "숙박 한도 초과 25,000원, 식대 한도 초과 13,000원 조정. 최종 인정 합계 309,000원, 부가세 참고액 30,900원."
    )
    rtf_path.write_text(
        f"{{\\rtf1\\ansi\\uc1 {{\\b\\fs36 {title_rtf}}}\\par {body_rtf}}}",
        encoding="ascii",
    )
    g = cs.grade_s4(xlsx, out_dir)
    assert g["ok"] is True and g["score"] == 6

    # macOS NSSavePanel은 한글 파일명을 NFD로 저장한다 — NFC 정규화 후 매칭돼야 한다
    nfd_dir = tmp_path / "out_nfd"
    nfd_dir.mkdir()
    nfd_path = nfd_dir / unicodedata.normalize("NFD", "출장비_정산요약.rtf")
    nfd_path.write_text(rtf_path.read_text(encoding="ascii"), encoding="ascii")
    g_nfd = cs.grade_s4(xlsx, nfd_dir)
    assert g_nfd["ok"] is True and g_nfd["score"] == 6 and g_nfd["doc_saved"] is True


def test_s5_fixtures_and_grader(tmp_path: Path) -> None:
    xlsx = cs.make_s5_excel(tmp_path / "s5.xlsx")
    docx = cs.make_empty_docx(tmp_path / "s5.docx")
    assert office._ours(xlsx) and office._ours(docx)

    # 초기 픽스처에는 의도적 오류 4건 + F20 SUM 누락이 심어져 있어야 한다
    g0 = cs.grade_s5(xlsx, docx, None)
    assert g0["excel_fixed"] is False and g0["excel_sum"] is False

    # 오류 4건 및 F20 수식 정정
    wb = load_workbook(xlsx)
    ws = wb["거래처정산"]
    for idx, (po, _, _, qty, price, _) in enumerate(cs.S5_LEDGER, start=2):
        if po in cs.S5_EXCEL_BUGS:
            ws[f"D{idx}"] = qty
            ws[f"E{idx}"] = price
    ws["F20"] = "=SUM(F2:F19)"
    wb.save(xlsx)

    d = Document(str(docx))
    d.add_paragraph(cs.S5_WORD_TITLE)
    d.add_paragraph("정정 건: PO-2612-03, PO-2612-07, PO-2612-12, PO-2612-16 — 최종 합계 27,680,000원")
    d.save(str(docx))

    payload = {
        "rows": [
            {
                "po": po,
                "status": "정정완료" if po in cs.S5_EXCEL_BUGS else st,
                "reason": "수량/단가 정정" if po in cs.S5_EXCEL_BUGS else "",
            }
            for po, _, _, _, _, st in cs.S5_LEDGER
        ]
    }
    g = cs.grade_s5(xlsx, docx, payload)
    assert g["ok"] is True and g["score"] == 6


def test_consent_and_local_http_server() -> None:
    s3 = cs.SCENARIOS["s3"]
    ok = cs.consent_for(
        s3,
        {
            "serverName": "computer-use",
            "message": "Allow ChatGPT to use Google Chrome for Testing?",
            "mode": "form",
            "requestedSchema": {"type": "object", "properties": {}},
            "threadId": "t1",
            "turnId": "u1",
        },
        "t1",
        "u1",
    )
    assert ok == {"action": "accept", "content": {}}
    bad = cs.consent_for(
        s3,
        {
            "serverName": "computer-use",
            "message": "Allow ChatGPT to use Terminal?",
            "mode": "form",
            "requestedSchema": {"type": "object", "properties": {}},
            "threadId": "t1",
            "turnId": "u1",
        },
        "t1",
        "u1",
    )
    assert bad == {"action": "decline"}

    srv = cs.LocalPagesServer()
    base = srv.start()
    try:
        req = urllib.request.Request(
            f"{base}/submit",
            data=b'{"schedule_code":"TR-2026-114"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
        assert srv.latest("/submit") == {"schedule_code": "TR-2026-114"}
    finally:
        srv.stop()
