# CUOP 실무 벤치마크 (macOS · 한국인 직장인 실무 5종)

> **CUOP(Computer Use Optimization Protocol)**를 실제 데스크톱 자동화 도구(**Codex Computer Use**, **cua-driver 0.38.0**, **Claude Code 공식 스택 `computer-use` + `claude-in-chrome`**)와 동일 모델 · 동일 작업 · 동일 자동 채점 기준으로 비교한 본 실험 보고서입니다.

---

## 1. 한눈에 보는 핵심 결과 (총 115회 라이브 본 실험)

![CUOP 실무 5종 종합 속도·토큰 비교](assets/benchmark-speed-tokens.png)

| 트랙 | 모델 · effort | 대조군 (하네스) | 범위 | 성공률 (CUOP vs 대조) | 평균 완료 시간 (속도비) | 누적 토큰 절감 | API 환산 비용 절감 | 이미지 감소 |
|---|---|---|---|---:|---:|---:|---:|---:|
| **Track 1** | Codex `gpt-6.2-sol` · `medium` | **Codex Computer Use** (순정 `SkyComputerUseClient`) | S1–S5 × 5회 (**50회**) | 24/25 vs 25/25 | **110.4s vs 202.7s (1.84x 빠름, −45.5%)** | **−69.3%** *(477k vs 1,554k)* | **−59.3%** *($0.118 vs $0.291)* | **−97.2%** *(3.0 vs 108.9장)* |
| **Track 2** | Claude `Sonnet 5.5` · `medium` | **`cua-driver 0.38.0`** MCP | S1–S5 × 5회 (**50회**) | 24/25 vs 25/25 | **93.1s vs 147.6s (1.59x 빠름, −36.9%)** | **−86.6% (7.5배 적음)** *(338k vs 2,530k)* | **−65.9% (2.9배 저렴)** *($0.241 vs $0.707)* | **−54.9%** *(8.4 vs 18.6장)* |
| **Track 3** | Claude `Sonnet 5.5` · `medium` | **Claude 공식 스택** (`computer-use` + `claude-in-chrome`) | S3 × 5회 (**15회 3파전**) | **5/5 vs 5/5** | **72.1s vs 133.6s (1.85x 빠름, −46.0%)** | **−60.3%** *(345k vs 868k)* | **−62.7%** *($0.193 vs $0.518)* | **−58.3%** *(6.0 vs 14.4장)* |

- **최대 속도 격차**: **S5 (ERP 원장 ↔ Excel 4건 대조·정정 → Word)**에서 Codex CU 대비 **2.46배 빠름** (`122.4s vs 301.4s`, 토큰 **−81.7%**).
- **분포 100% 비겹침 (토큰)**: Claude Track 2 전체 50회에서 CUOP 최대 누적 입력(`524k`)이 `cua-driver` 최소 누적 입력(`1,070k`)의 **절반 미만**입니다.
- **분포 100% 비겹침 (시간)**: Codex Track 1의 S1·S2·S3·S5(4/5 시나리오)와 Claude Track 2의 S1·S4·S5(3/5 시나리오)에서 **CUOP의 가장 느린 회차가 대조군의 가장 빠른 회차보다 빠릅니다.**
- **규칙 위반 0건**: 모든 유효 실행에서 허용 앱 목록(`CUOP_ALLOW_APPS`) 및 도구 격리 검증 통과.

---

## 2. 작동 영상 · 실시간 가상 커서 데모 (S3)

CUOP가 **사내 그룹웨어 출장 신청 · KTX 5호차 `<canvas>` 좌석 선택 · 전자결재 상신(S3)**을 실시간으로 수행하는 영상입니다 (`Claude Sonnet 5.5`, **74.9초 · 6/6 만점 · 19턴 · $0.191**, `CUOP_OVERLAY=1`).

- 우측 상단 **실시간 HUD**에 현재 단계 · 명령 · 소요 시간(ms)이 표시됩니다.
- 파란색 **`CUOP` 가상 커서**가 대상 요소로 부드럽게 이동(60fps ease-out cubic)하며 클릭 파문과 대상 영역 강조 테두리를 표시합니다.
- 일반 폼·모달·테이블·아코디언·드롭다운은 **구조화 UI 트리 + Diff**로 처리하고, 트리가 비어 있는 **KTX 좌석 `<canvas>`에서만 Partial Vision 스크린샷 1장**을 찍어 정확한 좌표 클릭(`5A`, `6A`)으로 완료합니다.

![CUOP S3 작동 데모 (2.5배속 미리보기)](assets/cuop-s3-demo.gif)

- **원본 1배속 MP4 (1440×900 · 30fps · 1.2 MB)**: [`assets/cuop-s3-demo.mp4`](assets/cuop-s3-demo.mp4)
- **KTX `<canvas>` 좌석 클릭 순간 정지화면**:

![CUOP 가상 커서 KTX 좌석 캔버스 클릭](assets/cuop-s3-ktx-cursor.png)

---

## 3. Claude Code 3파전 (S3 · 라틴방격 5회 교차)

![Claude Code 3파전 S3 비교](assets/benchmark-claude-3way.png)

동일 모델(`Claude Sonnet 5.5 · medium`)에서 **공식 제품 스택(A)**, **타사 오픈소스/상용 MCP 드라이버(B)**, **CUOP(C)**를 `a→b→c`, `b→c→a`, `c→a→b` 라틴방격 교차로 5회씩 비교한 결과 **15/15 전원 6/6 만점**, **속도 · 토큰 · 비용 · 이미지 전 지표에서 CUOP 1위**를 기록했습니다.

---

## 4. 어떤 도구들과 비교했는가? (아키텍처 비교)

| 항목 | **CUOP (`--format text --toolset core`)** | **Codex Computer Use** | **`cua-driver 0.38.0`** | **Claude 공식 스택 (`computer-use` + `claude-in-chrome`)** |
|---|---|---|---|---|
| **관찰 방식** | OS AX / Web DOM 트리 + **목표 기반 Filter + Diff** + 필요 시 Partial Vision | 매 단계 고해상도 스크린샷 중심 (+ AX 보조) | OS AX 트리 JSON + 빈번한 전체 창 스크린샷 (`run_steps`) | 네이티브: 스크린샷 (`computer-use`) / 웹: 전용 확장 (`claude-in-chrome`) |
| **다단계 실행** | 단일 도구 **`desktop_run`**으로 여러 액션 일괄 실행 후 창당 1회 Diff 관찰 | 1호출 다중 도구 가능하나 매 단계 스크린샷 누적 | `run_steps` 지원하나 도구 응답 텍스트가 커 입력 토큰 급증 (평균 ~6k자/호출) | `computer_batch` / `browser_batch` (2개 서버 분리 운용) |
| **브라우저 지원** | 단일 MCP 서버에서 네이티브 + 브라우저 통합 제어 | 단일 통합 제어 | 단일 통합 제어 | 정책상 `computer-use`는 브라우저 `read` 전용 → **`claude-in-chrome` 별도 확장 필수** |
| **무인 배치 자동화** | ✅ 완전 무인 (`CUOP_ALLOW_APPS` 격리) | ✅ `codex app-server` elicitation 응답으로 무인 | ✅ `claude -p` 완전 무인 | ❌ 네이티브 앱마다 세션 단위 수동 승인(`Allow for this session`) 필요 |
| **설치 앱 커버리지** | macOS 설치 앱 **95/103 (92.2%)** usable | 픽셀 기반 전 앱 대응 | AX + 스크린샷 대응 | 픽셀 기반 네이티브 + Chrome 확장 |

---

## 5. CUOP가 빠르고 토큰을 적게 쓰는 3가지 이유

1. **구조화 트리 + Filter + Diff (관찰 토큰 70~90% 절감)**
   - 매 턴 전체 화면 PNG나 거대한 전체 AX JSON을 다시 보내지 않고, `goal`에 맞는 요소만 남긴 압축 텍스트(`e12 button "결재 상신"`)와 **직전 전송 뷰 대비 변경분(`~`, `+`, `-`)**만 전달합니다.
   - 그 결과 Codex에서는 이미지가 **108.9장 → 3.0장(−97.2%)**, Claude에서는 누적 입력이 **2.53M → 338k(−86.6%, 7.5배 절감)**로 줄어듭니다.
2. **단일 게이트웨이 `desktop_run` + 앱 프로필 (도구 호출 −80%)**
   - 클릭 → 입력 → 대기 → 확인처럼 이미 알고 있는 연속 조작을 한 번의 `desktop_run` 호출로 묶어 실행하고, 끝에 창당 1회만 관찰합니다.
   - Office(Excel · PowerPoint · Word) 등 AX 트리가 불완전한 앱은 연결당 1회 짧은 조작 프로필을 제공해 시행착오 턴을 크게 줄였습니다.
3. **Partial Vision 하이브리드 (캔버스·PDF도 정확하게)**
   - KTX 좌석 배치도(`<canvas>`)나 스캔 영수증 PDF처럼 트리에 없는 시각 영역에서만 선택적으로 스크린샷을 찍어 좌표 클릭합니다.

---

## 6. 상세 문서 목차

- **[`SCENARIOS.md`](SCENARIOS.md)** — 한국인 직장인 실무 5종(S1–S5) 상세 명세, UI 함정 설계, 6점 자동 채점 기준, 모의 페이지 안내
- **[`CODEX_VS_CUOP.md`](CODEX_VS_CUOP.md)** — Track 1: Codex `gpt-6.2-sol` 순정 CU vs CUOP 50회 상세 통계 및 시나리오별 분석
- **[`CLAUDE_ABC.md`](CLAUDE_ABC.md)** — Track 2 & 3: Claude Sonnet 5.5 3파전(`claude-cu+chrome` vs `cua-driver` vs `CUOP`) 65회 상세 통계 및 아키텍처 고찰
- **agent-desktop 호환성 명세**: [`docs/parity/PARITY.md`](../parity/PARITY.md)

---

## 7. 벤치마크 재현 방법

```bash
# Track 1: Codex CU vs CUOP (Terminal.app 권장 — macOS Automation 권한 필요)
caffeinate -dimsu uv run python benchmarks/compare_speed.py run --tasks s1 s2 s3 s4 s5 --repeat 5
uv run python benchmarks/compare_speed.py table

# Track 2: Claude Code — cua-driver vs CUOP (완전 무인)
caffeinate -dimsu uv run python benchmarks/compare_claude_abc.py run --tasks s1 s2 s3 s4 s5 --modes b c --repeat 5
uv run python benchmarks/compare_claude_abc.py table

# Track 3: Claude Code 3파전 (S3 브라우저 전용 — 완전 무인)
caffeinate -dimsu uv run python benchmarks/compare_claude_abc.py run --tasks s3 --modes a b c --repeat 5

# 가상 커서 · HUD 오버레이를 켜고 1회 시연 (녹화 시 CUOP_OVERLAY_RECORD=1 추가)
CUOP_OVERLAY=1 CUOP_OVERLAY_RECORD=1 \
  uv run python benchmarks/compare_claude_abc.py run --tasks s3 --modes c --repeat 1 --trial
```

> 모든 원시 실행 기록은 `logs/speed-bench/runs.jsonl` (Codex 50회) 및 `logs/claude-abc/runs.jsonl` (Claude 65회)에 JSONL 형식으로 저장되어 있으며, 위 `table` 명령으로 표 전체를 즉시 재집계할 수 있습니다.
