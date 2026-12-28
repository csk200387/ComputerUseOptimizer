# Windows Track 1 · Codex Computer Use vs CUOP (S1–S5 × 5회 = 50회)

> Windows 11 환경에서 동일 모델(**`gpt-6.2-sol`**) · 동일 추론 강도(**`medium`**) · 동일 한글 프롬프트로 **공식 Codex Desktop Computer Use (`cua_repl` + `@oai/sky` + `codex-computer-use.exe`)** vs **CUOP (`cuop mcp --format text --toolset core`, 순수 `ctypes` UIA/Win32)**를 한국인 직장인 실무 5종(S1–S5) × 5회 교차(**총 50회**) 측정한 본 실험 보고서입니다.

---

## 1. 한눈에 보는 핵심 결과 (50회 전원 6/6 만점)

| 지표 | Codex Computer Use (`codex_cu`) | **CUOP (`cuop`)** | **CUOP 우위** |
|---|---:|---:|---:|
| **통과율 (6점 만점 기준)** | **25/25** (평균 `6.00/6`) | **25/25** (평균 `6.00/6`) | 동등 (100% 만점) |
| **평균 완료 시간** | `225.2s` *(중앙값 `241.7s`)* | **`99.8s`** *(중앙값 `93.5s`)* | **2.26x 빠름 (−55.7%)** |
| **완료 시간 표준편차 (SD)** | `119.1s` *(범위 `75.5–402.7s`)* | **`28.6s`** *(범위 `56.5–178.7s`)* | **−76.0% 변동성 축소** |
| **평균 모델 호출 (Turns)** | `48.1` | **`20.1`** | **−58.2%** |
| **평균 MCP 도구 호출** | `33.1` | **`20.6`** | **−37.8%** |
| **평균 전송 이미지 수** | `14.2장` | **`2.3장`** | **−83.7%** |
| **평균 누적 입력 토큰** | `1,818,223` | **`479,559`** | **−73.6% (3.79x 적음)** |
| **평균 API 환산 비용** | `$0.291` | **`$0.114`** | **−61.0% (2.56x 저렴)** |
| **정책 · 격리 위반** | `0건` | **`0건`** | 50/50 전수 통과 |

- **최대 속도 격차**: **S4 (2쪽 PDF 영수증 → 계산기 → Excel → 메모장)**에서 **3.50배 빠름** (`100.1s vs 350.4s`), 누적 입력 토큰 **−81.3%**, 이미지 **−93.0%**.
- **5/5 전 시나리오 토큰·비용 100% 비겹침**: S1·S2·S3·S4·S5 **모든 시나리오**에서 CUOP의 최악(최대) 누적 입력 토큰과 비용이 Codex CU의 최선(최소)보다 낮습니다.
- **3/5 시나리오(S3·S4·S5) 완료 시간 100% 비겹침**: S3(`56.5–70.4s` vs `90.0–127.1s`), S4(`84.7–109.9s` vs `280.0–402.7s`), S5(`104.3–132.8s` vs `241.7–380.7s`)에서 CUOP 최악 회차가 Codex CU 최선 회차보다 빠릅니다.

---

## 2. 실험 조건 및 공정성 통제

- **OS · 런타임**: Windows 11 (`10.0.26300`, `ko-KR`, x64), Codex CLI `0.180.0`, OpenAI Codex Desktop `26.1218.6710.0` (`OpenAI.Codex_2p2nqsd0c76g0`), Microsoft Office 16 (`WINWORD.EXE`, `EXCEL.EXE`, `POWERPNT.EXE`), Playwright Chromium (`chrome.exe`), Windows Calculator (`CalculatorApp.exe`), Windows 11 Notepad (`Notepad.exe`).
- **하네스**: [`benchmarks/windows_speed_bench.py`](../../benchmarks/windows_speed_bench.py) (`codex app-server` JSON-RPC)
- **모델 / Effort**: 양쪽 모두 `gpt-6.2-sol` / `medium`, `sandbox="read-only"`, `web_search="disabled"`, `shell_tool` · `browser_use` · `in_app_browser` · `apps` · `plugins` · `hooks` · `multi_agent` 전부 비활성화.
- **대조군 (`codex_cu`)**: Microsoft Store 공식 Codex Desktop 번들 런타임(`cua_repl` + `@oai/sky` + `codex-computer-use.exe`, `CUA_REPL_ENABLED_SURFACES=computer`, 공식 tool description/banner 유지). 앱 사용 허가(elicitation)는 해당 시나리오의 허용 앱(Win32 exe 및 UWP AUMID `Microsoft.WindowsCalculator`, `Microsoft.WindowsNotepad`)에 한해 세션 단위 승인(`_meta.persist` 미전송).
- **실험군 (`cuop`)**: `uv run cuop mcp --format text --toolset core`, 실행마다 임시 `CUOP_HOME` 격리, `CUOP_OVERLAY=0`, 시나리오별 `CUOP_ALLOW_APPS` 엄격 제한.
- **교차 실행 및 한도 대응**: 홀수 회차 `codex_cu → cuop`, 짝수 회차 `cuop → codex_cu` 페어 교차 실행. 5시간 구독 한도 도달 시(`--auto-wait-limit`) 중단 슬롯을 오염시키지 않고 정리한 뒤 리셋 시각까지 자동 대기 후 재개(실험 중 2회 자동 대기·재개 검증 완료).
- **프롬프트 공정성**: 양쪽 모두 CUOP 전용 도구명이나 힌트가 없는 동일한 한글 실무 프롬프트 사용.
- **API 환산 단가**: macOS Track 1과 동일한 `gpt-6.2-sol` 기준(`uncached input $2.0 / 1M`, `cached input $0.10 / 1M`, `output $10.0 / 1M`).

---

## 3. S1–S5 시나리오 Windows 매핑

| ID | 시나리오 | Windows 연계 앱 | 6점 자동 채점 항목 |
|---|---|---|---|
| **S1** | 외부 자료 리서치 → Word 동향 브리핑 | Playwright Chromium (`chrome.exe`, `ko.wikipedia.org`) + `WINWORD.EXE` | 저장 · 제목(`KTX 동향 브리핑`) · 3문단+ · 4대 팩트(3/4+) · 이미지 삽입 · 위키 출처 URL |
| **S2** | 영업 대시보드 → Excel 수식 → PPT 주간 보고 | `chrome.exe` (`sales_dashboard.html`) + `EXCEL.EXE` + `POWERPNT.EXE` | Excel 저장 · 상위 5건 정합 · 행 수식(`*`, `*0.1`) · 집계 수식(`SUM`/`AVERAGE`/`MAX`) · PPT 슬라이드 추가 · 핵심 수치 요약 |
| **S3** | 그룹웨어 출장 신청 · KTX 좌석 · 전자결재 | `chrome.exe` (`groupware_ktx.html`, 3단계 SPA + `<canvas>`) | `POST /submit` 수신 · 2종 모달 처리 · `TR-2026-114` · 신청자/결재자 · 한도증액+`PDF 일괄제출`+예산코드 복구(`BUD-2026-Q4-BIZ`) · KTX 좌석 `["5A", "6A"]` |
| **S4** | 법인카드 2쪽 PDF 영수증 → 검산 → Excel → 메모장 | `chrome.exe` (Playwright 렌더 2쪽 A4 PDF) + `CalculatorApp.exe` + `EXCEL.EXE` + `Notepad.exe` | Excel 저장 · 결제금액(`B2:B5`) · 인정청구액(`C2:C5`) · 수식(`=SUM(C2:C5)`, `=C6*0.1`) · `출장비_정산요약.txt` 저장 · 제목/합계(`309,000`)/부가세(`30,900`)/조정 내역 |
| **S5** | ERP 발주 원장(18건) ↔ Excel 정산표 4건 대조·정정 → Word | `chrome.exe` (`erp_ledger.html`) + `EXCEL.EXE` + `WINWORD.EXE` | Excel 18건 정합(불일치 4건 수정) · `F20` `=SUM(F2:F19)` · `POST /reconcile` 수신 · 정확히 4건만 `정정완료`+사유 · Word 제목 저장 · 4개 발주번호+합계(`27,680,000`) |

---

## 4. S1–S5 전체 상세 비교표 (50회)

| 시나리오 | 모드 | 성공 | 평균 시간(s) | 중앙값(s) | SD(s) | 범위(s) | 모델 호출 | 도구 호출 | 이미지(장) | 누적 입력 토큰 | API 환산 비용 | CUOP 우위 (속도 / 입력 토큰 / 비용) |
|---|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---|
| **S1** (위키→Word) | `codex_cu` | 5/5 | 265.4 | 308.6 | 85.2 | 169.9–337.6 | 53.8 | 37.0 | 16.4 | 2,554,311 | $0.401 | |
| | **`cuop`** | **5/5** | **127.1** | **111.6** | **39.5** | **92.8–178.7** | **25.8** | **27.2** | **1.6** | **707,691** | **$0.151** | **2.09x (−52.1%) / −72.3% / −62.3%** |
| **S2** (대시보드→Excel→PPT) | `codex_cu` | 5/5 | 90.4 | 94.7 | 10.4 | 75.5–99.2 | 27.6 | 25.6 | 11.0 | 907,835 | $0.176 | |
| | **`cuop`** | **5/5** | **90.5** | **88.7** | **6.4** | **83.4–100.3** | **17.6** | **15.6** | **2.4** | **394,041** | **$0.102** | **1.00x (+0.1%) / −56.6% / −42.3%** |
| **S3** (그룹웨어·KTX `<canvas>`) | `codex_cu` | 5/5 | 107.6 | 108.6 | 15.5 | 90.0–127.1 | 35.8 | 33.8 | 6.6 | 1,032,029 | $0.178 | |
| | **`cuop`** | **5/5** | **64.5** | **65.2** | **5.1** | **56.5–70.4** | **22.0** | **20.0** | **1.0** | **456,455** | **$0.090** | **1.67x (−40.1%) / −55.8% / −49.5%** |
| **S4** (2쪽 PDF→계산기→Excel→메모장) | `codex_cu` | 5/5 | 350.4 | 353.9 | 54.0 | 280.0–402.7 | 61.8 | 32.8 | 22.8 | 1,938,575 | $0.296 | |
| | **`cuop`** | **5/5** | **100.1** | **107.6** | **11.6** | **84.7–109.9** | **16.2** | **19.6** | **1.6** | **362,817** | **$0.100** | **3.50x (−71.4%) / −81.3% / −66.4%** |
| **S5** (ERP↔Excel 4건→Word) | `codex_cu` | 5/5 | 312.1 | 288.5 | 58.8 | 241.7–380.7 | 61.6 | 36.2 | 14.2 | 2,658,365 | $0.405 | |
| | **`cuop`** | **5/5** | **116.7** | **109.3** | **14.4** | **104.3–132.8** | **18.8** | **20.8** | **5.0** | **476,794** | **$0.126** | **2.67x (−62.6%) / −82.1% / −68.9%** |
| **전체 합계 (50회)** | `codex_cu` | **25/25** | **225.2** | **241.7** | **119.1** | 75.5–402.7 | **48.1** | **33.1** | **14.2** | **1,818,223** | **$0.291** | |
| | **`cuop`** | **25/25** | **99.8** | **93.5** | **28.6** | **56.5–178.7** | **20.1** | **20.6** | **2.3** | **479,559** | **$0.114** | **2.26x (−55.7%) / −73.6% / −61.0%** |

---

## 5. 시나리오별 심층 분석

1. **S4 (최대 격차 — 3.50배 빠름 · 입력 토큰 −81.3% · 이미지 −93.0%)**
   - 4개 앱(PDF 뷰어 · 계산기 · Excel · 메모장)을 오가는 시나리오에서 Windows `cua_repl`은 매 단계 전체 UIA 트리와 스크린샷(평균 `22.8장`)을 주고받으며 평균 `61.8턴 / 350.4초`가 소요됐습니다.
   - CUOP는 2쪽 PDF와 계산기 키패드를 압축 트리 + `desktop_run` 일괄 실행으로 처리해 평균 `16.2턴 / 1.6장 / 100.1초`로 완료했습니다. CUOP 최악 회차(`109.9s`)가 Codex CU 최선 회차(`280.0s`)보다 **2.55배** 빠릅니다.
2. **S5 (ERP 18건 ↔ Excel 정산표 대조 — 2.67배 빠름 · 입력 토큰 −82.1% · 비용 −68.9%)**
   - 18행 원장 테이블과 Excel 시트를 비교·정정하는 고밀도 업무에서 CUOP는 `18.8턴 / 477k 토큰 / 116.7초`로 끝낸 반면, `codex_cu`는 `61.6턴 / 2.66M 토큰 / 312.1초`가 소요됐습니다.
3. **S1 (실시간 위키백과 → Word 이미지 삽입 — 2.09배 빠름 · 이미지 −90.2%)**
   - 외부 웹 탐색과 파일 열기 대화상자를 통한 이미지 삽입에서 CUOP는 평균 `1.6장`의 이미지만으로 `127.1초`(중앙값 `111.6초`)에 5/5 만점을 기록했습니다(`codex_cu`: `265.4초`, `2.55M` 토큰).
4. **S3 (그룹웨어 SPA + `<canvas>` KTX 좌석 — 1.67배 빠름 · 이미지 1.0장 고정)**
   - 모달·테이블·ARIA 자동완성·아코디언·만료 예산코드 복구까지 전부 텍스트 트리 Diff로 처리하고, KTX 5호차 `<canvas>` 좌석 선택에서만 **5/5 전 회차 정확히 이미지 1.0장**을 촬영해 `56.5–70.4초`(평균 `64.5초`, SD `5.1초`)로 마쳤습니다.
5. **S2 (대시보드 → Excel 수식 → PPT — 속도 동등 1.00x · 토큰 −56.6% · 비용 −42.3%)**
   - Windows `cua_repl`은 단일 JS 셀 안에서 여러 UIA 클릭·타이핑을 직접 루프로 묶을 수 있어 S2에서는 시간(`90.4s vs 90.5s`)이 대등했지만, Windows `cua_repl`이 매 관찰마다 전체 UIA 트리를 반환하는 반면 CUOP는 Filter+Diff로 컨텍스트를 압축해 **모델 호출 −36.2% · 이미지 −78.2% · 입력 토큰 −56.6% · 비용 −42.3%**의 일관된 우위를 유지했습니다.

---

## 6. macOS vs Windows 교차 플랫폼 비교 (Codex Track 1 · 각 50회)

| 플랫폼 | 대조군 (`codex_cu`) | 성공률 (CUOP vs 대조) | 평균 시간 (속도비) | 누적 토큰 절감 | API 비용 절감 | 이미지 감소 |
|---|---|---:|---:|---:|---:|---:|
| **macOS** ([`CODEX_VS_CUOP.md`](CODEX_VS_CUOP.md)) | `SkyComputerUseClient` | 24/25 vs 25/25 | `110.4s` vs `202.7s` (**1.84x**, −45.5%) | **−69.3%** | **−59.3%** | **−97.2%** |
| **Windows 11** *(본 실험)* | `cua_repl` (`@oai/sky`) | **25/25 vs 25/25** | **`99.8s` vs `225.2s` (2.26x, −55.7%)** | **−73.6%** | **−61.0%** | **−83.7%** |

- Windows 공식 Codex CU는 macOS 구버전(`SkyComputerUseClient`)보다 진화한 `cua_repl` + Windows UIA + JS 배치 실행 아키텍처를 사용하지만("Windows always returns full accessibility state"), 매 관찰마다 전체 트리와 스크린샷을 누적 전송하므로 **목표 기반 Filter + Sent-View Diff + Partial Vision**을 적용한 CUOP가 Windows에서도 오히려 더 큰 속도 우위(**2.26x**)와 토큰 절감(**−73.6%**)을 달성했습니다.

---

## 7. 재현 방법

```powershell
# 1) Codex Desktop (9PLM9XGG6VKS) 설치 (codex-computer-use.exe / cua_repl 포함)
winget install --id 9PLM9XGG6VKS -s msstore

# 2) 단위 테스트 검증 (LLM/GUI 호출 없음)
uv run pytest -q tests/test_win_speed_bench.py

# 3) S1–S5 × 5회 교차 본 실험 (5시간 한도 자동 대기·재개 포함)
uv run python -u benchmarks/windows_speed_bench.py `
  --scenarios s1,s2,s3,s4,s5 --runs 5 `
  --harnesses codex_cu,cuop `
  --model gpt-6.2-sol --effort medium `
  --out-dir logs/windows-speed-bench `
  --resume --auto-wait-limit

# 4) 요약 비교표 재집계
uv run python benchmarks/windows_speed_bench.py --summarize --out-dir logs/windows-speed-bench
```
