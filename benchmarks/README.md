# CUOP Benchmarks — 실무 5종 종합 벤치마크 가이드

> **CUOP(Computer Use Optimization Protocol)**를 실제 데스크톱 자동화 도구(**Codex Computer Use**, **cua-driver 0.38.0**, **Claude Code 공식 스택 `computer-use` + `claude-in-chrome`**)와 동일 모델 · 동일 작업 · 6점 자동 채점 기준으로 **총 115회 라이브 교차 측정**한 상세 벤치마크 결과 및 재현 가이드입니다.

---

## 1. 한눈에 보는 전체 결과 (115회 본 실험)

![CUOP 실무 5종 종합 속도·토큰 비교](../docs/benchmarks/assets/benchmark-speed-tokens.png)

| 트랙 | 모델 · effort | 대조 하네스 | 범위 | 성공률 (CUOP vs 대조) | 평균 시간 (속도비) | 누적 토큰 절감 | 비용 절감 | 이미지 감소 |
|---|---|---|---|---:|---:|---:|---:|---:|
| **Track 1** | Codex `gpt-6.2-sol` · `medium` | **Codex Computer Use** (순정) | S1–S5 × 5회 (**50회**) | 24/25 vs 25/25 | **110.4s vs 202.7s (1.84x, −45.5%)** | **−69.3%** *(477k vs 1,554k)* | **−59.3%** *($0.118 vs $0.291)* | **−97.2%** *(3.0 vs 108.9장)* |
| **Track 2** | Claude `Sonnet 5.5` · `medium` | **`cua-driver 0.38.0`** MCP | S1–S5 × 5회 (**50회**) | 24/25 vs 25/25 | **93.1s vs 147.6s (1.59x, −36.9%)** | **−86.6% (7.5x)** *(338k vs 2,530k)* | **−65.9% (2.9x)** *($0.241 vs $0.707)* | **−54.9%** *(8.4 vs 18.6장)* |
| **Track 3** | Claude `Sonnet 5.5` · `medium` | **Claude 공식 스택** (`CU` + `Chrome`) | S3 × 5회 (**15회 3파전**) | **5/5 vs 5/5** | **72.1s vs 133.6s (1.85x, −46.0%)** | **−60.3%** *(345k vs 868k)* | **−62.7%** *($0.193 vs $0.518)* | **−58.3%** *(6.0 vs 14.4장)* |

- **최대 속도 향상**: **S5 (ERP 원장 ↔ Excel 4건 대조·정정 → Word)**에서 Codex CU 대비 **2.46배 빠름** (`122.4s vs 301.4s`, 토큰 **−81.7%**).
- **토큰 분포 100% 비겹침**: Claude Track 2 전체 50회에서 CUOP 최대 누적 입력(`524k`)이 `cua-driver` 최소 입력(`1,070k`)의 **절반 미만**.
- **시간 분포 100% 비겹침**: Codex Track 1의 **4/5 시나리오(S1·S2·S3·S5)**, Claude Track 2의 **3/5 시나리오(S1·S4·S5)**에서 CUOP 최악 회차가 대조군 최선 회차보다 빠름.
- **앱 격리 위반 0건**: 허용 앱 목록(`CUOP_ALLOW_APPS`) 외 접근 및 금지 도구 호출 전수 검증 통과.

---

## 2. 어떤 작업을 수행했는가? (한국인 직장인 실무 5종 · S1–S5)

단순 버튼 클릭이 아닌 **다중 앱 연계 + 복잡한 웹 UI 함정 + 파일 산출물 저장**이 포함된 5개 시나리오를 설계하고, 모든 회차를 **6점 만점의 결정적 자동 채점기**로 검증했습니다. ([상세 채점 명세](../docs/benchmarks/SCENARIOS.md))

| ID | 시나리오 | 연계 앱 | 수행 내용 및 핵심 난이도 | 모의 페이지 |
|---|---|---|---|---|
| **S1** | 외부 자료 리서치 → Word 동향 브리핑 | Chrome + Word + 파일 열기 패널 | 실시간 한국어 위키백과(`한국고속철도`) 검색 → 4대 팩트 요약(3문단+) · KTX 이미지 다운로드 후 macOS 파일 열기 패널(⌘⇧G)로 Word 삽입 · 출처 URL 저장 | 실시간 위키백과 |
| **S2** | 영업 대시보드 → Excel 수식 → PPT 주간 보고 | Chrome + Excel + PowerPoint | 50행 영업표 필터(`정산확정`·`2026 Q4`)·정렬 → 상위 5건 Excel 입력 + 4종 수식(`=B*C`, `=D*0.1`, `SUM`, `AVERAGE`, `MAX`) → PPT 새 슬라이드 요약 작성 | [`pages/sales_dashboard.html`](pages/sales_dashboard.html) |
| **S3** | 사내 그룹웨어 출장 신청 · KTX 좌석 · 전자결재 | Chrome (3단계 SPA) | 차단 모달 2종(보안공지·세션만료) · 40행 테이블(`TR-2026-114`) · ARIA 결재자 자동완성 · 숨김 탭+아코디언 · 만료 예산코드(`BUD-2025-OLD`→`BUD-2026-Q4-BIZ`) 오류 복구 · **순수 `<canvas>` KTX 5호차 좌석(`5A, 6A`)** 선택 후 제출 | [`pages/groupware_ktx.html`](pages/groupware_ktx.html) |
| **S4** | 법인카드 2쪽 PDF 영수증 → 검산 → Excel → TextEdit 저장 | Preview + 계산기 + Excel + TextEdit + 저장 패널 | 브라우저 없이 4개 네이티브 앱 연계 · 2쪽 PDF 한도 규정/결제 4건 대조 · 계산기 검산 · Excel 합계/부가세 수식 · **18pt 볼드 RTF** 작성 후 저장 패널로 경로 지정 저장 | [`pages/expense_receipt.html`](pages/expense_receipt.html) |
| **S5** | ERP 원장 ↔ Excel 정산표 불일치 4건 대조·정정 → Word | Chrome + Excel + Word | 18행 ERP 원장(`27,680,000원`)과 Excel 시트 대조 → 숨은 불일치 4건 + 깨진 합계 수식(`F20`) 수정 → ERP 4건만 `정정완료`+사유 제출 → Word 정정 내역서 저장 | [`pages/erp_ledger.html`](pages/erp_ledger.html) |

---

## 3. 작동 데모 — S3 실시간 가상 커서 · HUD

![CUOP S3 작동 데모 (2.5배속)](../docs/benchmarks/assets/cuop-s3-demo.gif)

- **원본 1배속 MP4 (1440×900 · 30fps · 1.2 MB)**: [`cuop-s3-demo.mp4`](../docs/benchmarks/assets/cuop-s3-demo.mp4) (`Claude Sonnet 5.5`, **74.9초 · 6/6 · 19턴 · $0.191**)
- 일반 폼·모달·테이블·드롭다운은 구조화 UI 트리 + Diff로 처리하고, 트리가 비어 있는 **KTX 5호차 `<canvas>`에서만 Partial Vision 스크린샷 1장**을 찍어 정확한 좌표 클릭(`5A`, `6A`)으로 완료합니다.

![KTX 좌석 캔버스 가상 커서 클릭](../docs/benchmarks/assets/cuop-s3-ktx-cursor.png)

---

## 4. 시나리오별 상세 비교 결과

### Track 1 · Codex (`gpt-6.2-sol`, medium) — 순정 Codex CU vs CUOP (50회)

| 시나리오 | 모드 | 성공 | 평균 시간(s) | 중앙값(s) | 범위(s) | 모델 호출 | 도구 호출 | 이미지(장) | 누적 총 토큰 | 비용($) | CUOP 우위 (속도 / 토큰 / 비용) |
|---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---|
| **S1** | Codex CU | 5/5 | 207.5 | 212.3 | 174.0–239.2 | 37.6 | 85.8 | 73.8 | 2,057,601 | $0.382 | |
| | **CUOP** | **5/5** | **90.1** | **85.3** | **71.3–126.6** | **17.6** | **21.0** | **1.0** | **404,374** | **$0.108** | **2.30x (−56.6%) / −80.3% / −71.7%** |
| **S2** | Codex CU | 5/5 | 250.9 | 245.1 | 228.2–297.4 | 40.6 | 162.6 | 160.4 | 1,793,730 | $0.334 | |
| | **CUOP** | **5/5** | **111.7** | **108.0** | **104.4–128.8** | **18.6** | **15.8** | **3.8** | **432,770** | **$0.113** | **2.25x (−55.5%) / −75.9% / −66.2%** |
| **S3** | Codex CU | 5/5 | 101.1 | 97.6 | 91.5–122.5 | 25.4 | 55.2 | 52.4 | 819,585 | $0.165 | |
| | **CUOP** | **5/5** | **75.5** | **75.5** | **64.6–83.0** | **23.6** | **21.6** | **1.0** | **487,844** | **$0.098** | **1.34x (−25.3%) / −40.5% / −40.8%** |
| **S4** | Codex CU | 5/5 | 152.4 | 135.8 | 114.7–195.7 | 22.2 | 112.6 | 110.6 | 798,981 | $0.186 | |
| | **CUOP** | 4/5 | **152.1** | 157.5 | 135.0–168.3 | 24.4 | **23.6** | **4.6** | **639,454** | **$0.148** | **1.00x (−0.2%) / −20.0% / −20.6%** |
| **S5** | Codex CU | 5/5 | 301.4 | 305.8 | 193.4–386.7 | 56.0 | 155.4 | 147.2 | 2,299,051 | $0.388 | |
| | **CUOP** | **5/5** | **122.4** | **130.6** | **91.7–148.4** | **16.4** | **32.2** | **4.6** | **421,499** | **$0.126** | **2.46x (−59.4%) / −81.7% / −67.5%** |
| **합계** | **Codex CU** | **25/25** | **202.7** | **195.7** | 91.5–386.7 | **36.4** | **114.3** | **108.9** | **1,553,790** | **$0.291** | |
| | **CUOP** | **24/25** | **110.4** | **107.4** | **64.6–168.3** | **20.1** | **22.8** | **3.0** | **477,188** | **$0.118** | **1.84x (−45.5%) / −69.3% / −59.3%** |

> 상세 분석: [`../docs/benchmarks/CODEX_VS_CUOP.md`](../docs/benchmarks/CODEX_VS_CUOP.md)

---

### Track 2 · Claude (`Sonnet 5.5`, medium) — `cua-driver 0.38.0` vs CUOP (50회)

| 시나리오 | 모드 | 성공 | 평균 시간(s) | 중앙값(s) | 범위(s) | 턴 | 이미지(장) | 누적 입력 토큰 | 비용($) | CUOP 우위 (속도 / 입력 / 비용) |
|---|---|---:|---:|---:|---|---:|---:|---:|---:|---|
| **S1** | `cua-driver` | 5/5 | 189.0 | 195.8 | 151.5–214.1 | 51.2 | 23.4 | 3,828,373 | $0.966 | |
| | **CUOP** | **5/5** | **108.5** | **100.8** | **89.6–128.9** | **27.6** | **10.2** | **426,222** | **$0.271** | **1.74x (−42.6%) / −88.9% (9.0x) / −72.0%** |
| **S2** | `cua-driver` | 5/5 | 124.1 | 112.5 | 80.5–185.2 | 29.4 | 16.4 | 2,024,393 | $0.580 | |
| | **CUOP** | 4/5 | **98.4** | **96.9** | **90.8–113.2** | **21.0** | **7.8** | **255,787** | **$0.262** | **1.26x (−20.7%) / −87.4% (7.9x) / −54.8%** |
| **S3** | `cua-driver` | 5/5 | 103.5 | 97.9 | 90.2–119.7 | 24.2 | 17.4 | 2,109,652 | $0.589 | |
| | **CUOP** | **5/5** | **72.1** | **79.1** | **52.6–90.4** | **23.2** | **6.0** | **344,515** | **$0.193** | **1.44x (−30.4%) / −83.7% (6.1x) / −67.2%** |
| **S4** | `cua-driver` | 5/5 | 200.2 | 203.0 | 172.2–222.9 | 44.8 | 25.0 | 3,238,998 | $0.853 | |
| | **CUOP** | **5/5** | **113.2** | **116.1** | **96.6–128.1** | **27.8** | **10.4** | **433,900** | **$0.275** | **1.77x (−43.5%) / −86.6% (7.5x) / −67.7%** |
| **S5** | `cua-driver` | 5/5 | 121.2 | 119.4 | 105.5–150.9 | 18.4 | 11.0 | 1,446,221 | $0.549 | |
| | **CUOP** | **5/5** | **73.5** | **74.4** | **63.1–81.9** | 20.2 | **7.6** | **230,655** | **$0.205** | **1.65x (−39.4%) / −84.1% (6.3x) / −62.6%** |
| **합계** | **`cua-driver`** | **25/25** | **147.6** | **150.1** | 80.5–222.9 | **33.6** | **18.6** | **2,529,527** | **$0.707** | |
| | **CUOP** | **24/25** | **93.1** | **93.1** | **52.6–128.9** | **24.0** | **8.4** | **338,216** | **$0.241** | **1.59x (−36.9%) / −86.6% (7.5x) / −65.9%** |

---

### Track 3 · Claude Code 3파전 — S3 라틴방격 5회 교차 (15회)

![Claude Code 3파전 S3 비교](../docs/benchmarks/assets/benchmark-claude-3way.png)

| 모드 | 성공 | 평균 시간(s) | 중앙값(s) | 범위(s) | 턴 | 이미지 | 누적 입력 토큰 | 비용($) | C 대비 격차 |
|---|---:|---:|---:|---|---:|---:|---:|---:|---|
| **A (`claude-cu+chrome`)** | 5/5 | 133.6 | 137.0 | 122.4–144.8 | 19.8 | 14.4 | 867,575 | $0.518 | CUOP가 **1.85x 빠름 · 입력 −60.3% · 비용 −62.7%** |
| **B (`cua-driver 0.38.0`)** | 5/5 | 103.5 | 97.9 | 90.2–119.7 | 24.2 | 17.4 | 2,109,652 | $0.589 | CUOP가 **1.44x 빠름 · 입력 −83.7% · 비용 −67.2%** |
| **C (`cuop`)** | **5/5** | **72.1** | **79.1** | **52.6–90.4** | **23.2** | **6.0** | **344,515** | **$0.193** | **전 지표 1위 (토큰·비용 3모드 비겹침)** |

> **아키텍처 포인트**: Claude Code 공식 스택(A)은 보안 정책상 내장 `computer-use`가 브라우저를 `read` 전용으로 막아 별도 확장(`claude-in-chrome`)을 붙여야 하고, Word/Excel 등 네이티브 앱마다 세션 단위 수동 승인(`Allow for this session`)이 필요해 무인 배치 자동화가 어렵습니다. 반면 단일 MCP 서버인 **CUOP**는 `CUOP_ALLOW_APPS` 화이트리스트로 안전하게 격리하면서도 완전 무인 자동화와 전 지표 최고 효율을 달성했습니다. ([상세 분석](../docs/benchmarks/CLAUDE_ABC.md))

---

## 5. 디렉토리 구성 및 재현 명령

| 파일 | 역할 |
|---|---|
| [`compare_speed.py`](compare_speed.py) | Track 1 하네스: Codex 순정 CU vs CUOP 교차 실행 · 6점 자동 채점 · 5시간 한도 자동 대기/재개 |
| [`compare_claude_abc.py`](compare_claude_abc.py) | Track 2·3 하네스: Claude Code A(`tmux`) · B(`cua-driver`) · C(`cuop`) 라틴방격 교차 실행 |
| [`pages/`](pages/) | 실무 5종 로컬 모의 웹 페이지 (`sales_dashboard.html`, `groupware_ktx.html`, `expense_receipt.html`, `erp_ledger.html` 등) |
| [`tasks_office.py`](tasks_office.py) · [`tasks_m9.py`](tasks_m9.py) | Office(Word · Excel · PPT) 문서 생성/정리 및 Chrome for Testing 실행 유틸 |
| [`coverage.py`](coverage.py) | macOS 설치 GUI 앱 전수 접근성 커버리지 프로브 (**95/103 = 92.2%** usable) |
| [`run.py`](run.py) | 4가지 관찰 모드(스크린샷 / 전체 트리 / compact / Filter+Diff) 비교 하네스 |

```bash
# Track 1: Codex CU vs CUOP (S1–S5 × 5회, Terminal.app 실행 권장)
caffeinate -dimsu uv run python benchmarks/compare_speed.py run --tasks s1 s2 s3 s4 s5 --repeat 5
uv run python benchmarks/compare_speed.py table

# Track 2: Claude Code — cua-driver vs CUOP (S1–S5 × 5회, 완전 무인)
caffeinate -dimsu uv run python benchmarks/compare_claude_abc.py run --tasks s1 s2 s3 s4 s5 --modes b c --repeat 5
uv run python benchmarks/compare_claude_abc.py table

# Track 3: Claude Code 3파전 (S3 × 5회, 완전 무인)
caffeinate -dimsu uv run python benchmarks/compare_claude_abc.py run --tasks s3 --modes a b c --repeat 5

# 가상 커서 · HUD를 켜고 S3 1회 시연 (녹화 시 CUOP_OVERLAY_RECORD=1 추가)
CUOP_OVERLAY=1 CUOP_OVERLAY_RECORD=1 \
  uv run python benchmarks/compare_claude_abc.py run --tasks s3 --modes c --repeat 1 --trial
```

### 추가 상세 문서
- [`../docs/benchmarks/README.md`](../docs/benchmarks/README.md) — 벤치마크 종합 요약
- [`../docs/benchmarks/SCENARIOS.md`](../docs/benchmarks/SCENARIOS.md) — S1–S5 상세 수행 단계 및 6점 채점 기준
- [`../docs/benchmarks/CODEX_VS_CUOP.md`](../docs/benchmarks/CODEX_VS_CUOP.md) — Codex 50회 심층 분석
- [`../docs/benchmarks/CLAUDE_ABC.md`](../docs/benchmarks/CLAUDE_ABC.md) — Claude 3파전 65회 심층 분석
