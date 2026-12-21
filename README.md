# CUOP — Computer Use Optimization Protocol

> **구조화된 UI 트리(OS AX · Web DOM) + 목표 기반 Filter + Diff + Partial Vision**으로 AI Computer Use의 **속도 · 토큰 · 비용**을 최적화하는 MCP 서버 및 CLI 도구입니다.

매 단계 전체 화면 스크린샷이나 거대한 UI JSON을 반복 전송하는 대신, 작업 목표(`goal`)와 관련된 요소만 추린 **압축 텍스트 트리**와 **직전 전송 뷰 대비 변경분(Diff)**을 전달하고, `<canvas>` · PDF 등 트리가 비어 있는 영역에서만 **Partial Vision**으로 전환합니다.

---

## Live Demo — 실시간 가상 커서 · 클릭 파문 · HUD

사내 그룹웨어 출장 신청 · 만료 예산코드 복구 · **KTX 5호차 `<canvas>` 좌석 선택** · 전자결재 상신(S3)을 **Claude Sonnet 5.5 + CUOP**로 수행하는 실제 녹화입니다 (**74.9초 · 6/6 만점 · 19턴 · $0.191**).

![CUOP S3 작동 데모 (2.5배속 미리보기)](docs/benchmarks/assets/cuop-s3-demo.gif)

- **원본 1배속 MP4 (1440×900 · 30fps)**: [`docs/benchmarks/assets/cuop-s3-demo.mp4`](docs/benchmarks/assets/cuop-s3-demo.mp4)
- **실시간 커서·HUD 켜기**: `CUOP_OVERLAY=1` (데모 녹화 시 `CUOP_OVERLAY_RECORD=1` 추가; 기본값은 `NSWindowSharingNone`으로 에이전트 스크린샷에 노출되지 않음)

---

## 벤치마크 요약 — 실제 Computer Use 도구 대비 성능

**한국인 직장인 실무 5종(S1–S5)** — 웹 리서치→Word 브리핑, 영업 대시보드→Excel 수식→PPT, 사내 그룹웨어·KTX 좌석 캔버스, 2쪽 PDF 영수증→계산기→Excel→RTF 저장, ERP 원장 18건↔Excel 불일치 4건 대조·정정→Word — 을 동일 모델 · 동일 effort(`medium`) · 6점 자동 채점 기준으로 **총 115회 라이브 교차 측정**했습니다.

| 비교 대상 (하네스) | 모델 · 조건 | 측정 규모 | 속도 (CUOP vs 대조) | 누적 토큰 절감 | 비용 절감 | 이미지 감소 | 성공률 |
|---|---|---|---:|---:|---:|---:|---:|
| **Codex Computer Use** (순정) | Codex `gpt-6.2-sol` | S1–S5 × 5회 (**50회**) | **1.84x 빠름** *(110.4s vs 202.7s, −45.5%)* | **−69.3%** | **−59.3%** | **−97.2%** | 24/25 vs 25/25 |
| **`cua-driver 0.38.0`** MCP | Claude `Sonnet 5.5` | S1–S5 × 5회 (**50회**) | **1.59x 빠름** *(93.1s vs 147.6s, −36.9%)* | **−86.6% (7.5x)** | **−65.9% (2.9x)** | **−54.9%** | 24/25 vs 25/25 |
| **Claude 공식 스택** (`computer-use` + `claude-in-chrome`) | Claude `Sonnet 5.5` | S3 × 5회 (**15회 3파전**) | **1.85x 빠름** *(72.1s vs 133.6s, −46.0%)* | **−60.3%** | **−62.7%** | **−58.3%** | **5/5 vs 5/5** |

![CUOP 실무 5종 종합 속도·토큰 비교](docs/benchmarks/assets/benchmark-speed-tokens.png)

> **상세 벤치마크 보고서**: [`docs/benchmarks/README.md`](docs/benchmarks/README.md)  
> 시나리오 명세([`SCENARIOS.md`](docs/benchmarks/SCENARIOS.md)) · Codex 50회 상세([`CODEX_VS_CUOP.md`](docs/benchmarks/CODEX_VS_CUOP.md)) · Claude 3파전 65회 상세([`CLAUDE_ABC.md`](docs/benchmarks/CLAUDE_ABC.md))

### 핵심 강점
- **전 시나리오 속도·토큰 우위**: 최대 **2.46배 빠른 완료**(S5 Codex CU 대비), `cua-driver` 대비 **전 5종 누적 입력 −83.7% ~ −88.9%**(50회 전체 분포 100% 비겹침).
- **단일 통합 MCP + 완전 무인 자동화**: 브라우저 전용 확장을 따로 붙이거나 네이티브 앱마다 세션 승인을 누를 필요 없이, `CUOP_ALLOW_APPS` 화이트리스트로 안전하게 격리된 무인 실행을 지원합니다.
- **높은 macOS 앱 호환성**: 설치 앱 커버리지 **95/103 (92.2%)** usable (기존 84/102 = 82.4%에서 개선).

### 스크린샷 에이전트 vs CUOP 동작 원리 비교

![스크린샷 에이전트 vs CUOP 비교](docs/images/compare_motion.gif)

*같은 작업(계산기 `7 + 5 =`)에서 왼쪽 스크린샷 에이전트는 매 단계 이미지를 다시 보내지만, 오른쪽 CUOP는 첫 트리(264토큰) 이후 바뀐 줄만 전달해 총 391토큰(vs 2,500토큰)으로 끝냅니다.*

---

## 동작 아키텍처

```text
macOS AX / Chromium CDP ──▶ Prune & Goal-Aware Filter ──▶ Sent-View Diff (~ / + / -)
                                                                │
   ┌────────────────────────────────────────────────────────────┘
   ▼
Compact Text (≤900 tokens) + desktop_run 다단계 일괄 실행
   │
   └─ 트리가 비어 있는 영역(<canvas>, PDF 등) ──▶ Partial Vision (선택적 스크린샷 + 좌표 클릭)
```

1. **Collector**: macOS Accessibility API(`AXUIElement`)와 Chromium CDP(`DOMSnapshot`)에서 구조화된 UI 트리를 수집합니다.
2. **Optimizer (Filter + Diff)**: 닫힌 메뉴·장식 노드를 제거하고 `goal` 점수 기반 예산 안에서 핵심 요소만 남긴 뒤, 직전에 에이전트가 받은 뷰 대비 변경분만 출력합니다.
3. **Batch Gateway (`desktop_run`)**: 여러 클릭·입력·대기 단계를 단일 도구 호출로 묶어 실행하고 창당 1회만 관찰해 모델 왕복 횟수를 크게 줄입니다.
4. **Live Overlay (`cuop.overlay.macos`)**: 클릭 통과 · 비활성 macOS `NSPanel`로 실시간 HUD, 대상 강조 테두리, 60fps 가상 커서와 클릭 파문을 렌더링합니다.

---

## 빠른 시작 (macOS)

### 요구 사항
- macOS + Python 3.14+ (`uv`)
- 시스템 설정 → 개인정보 보호 및 보안 → **손쉬운 사용(Accessibility)** 허용 (Partial Vision 사용 시 **화면 기록** 추가)

### 설치 및 실행
```bash
git clone https://github.com/csk200387/ComputerUseOptimizer.git
cd ComputerUseOptimizer
uv sync

# MCP 서버 실행 (권장: 압축 텍스트 + core 도구셋)
uv run cuop mcp --format text --toolset core

# CLI로 직접 확인
uv run cuop snapshot --app "Calculator" --format text
```

### Claude Code / Codex MCP 등록 예시
```json
{
  "mcpServers": {
    "cuop": {
      "command": "uv",
      "args": ["run", "--project", "/path/to/cuop", "cuop", "mcp", "--format", "text", "--toolset", "core"],
      "env": {
        "CUOP_OVERLAY": "1",
        "CUOP_ALLOW_APPS": "com.apple.calculator,com.microsoft.Excel"
      }
    }
  }
}
```

### 환경 변수
| 변수 | 기본값 | 설명 |
|---|---|---|
| `CUOP_OVERLAY` | `0` | `1`로 설정하면 실시간 HUD · 대상 강조 · 가상 커서 · 클릭 파문을 화면에 표시 |
| `CUOP_OVERLAY_RECORD` | `0` | `1`로 설정하면 데모 녹화(`screencapture -v` 등)에 오버레이가 찍히도록 허용 (`NSWindowSharingReadOnly`) |
| `CUOP_ALLOW_APPS` | *(제한 없음)* | 쉼표로 구분한 macOS Bundle ID 목록으로 조작 가능 앱을 제한 |

---

## 저장소 구조

```text
src/cuop/
  collectors/      # macOS AX · Web CDP 수집기
  optimizer/       # Prune · Goal-aware Filter · Sent-view Diff · Partial Vision
  desktop/         # CLI · MCP 서버(--toolset core, desktop_run) · 앱 프로필
  overlay/         # macOS AppKit HUD · 가상 커서 · 클릭 파문 렌더러
benchmarks/
  compare_speed.py       # Track 1: Codex CU vs CUOP 하네스 (5시간 한도 자동 재개)
  compare_claude_abc.py  # Track 2·3: Claude Code 3파전 하네스
  pages/                 # 실무 5종 모의 웹 페이지 (영업 · 그룹웨어/KTX · 영수증 · ERP)
docs/
  benchmarks/            # 실무 5종 벤치마크 리포트 · 차트 · 작동 데모 영상(MP4/GIF)
  images/                # 동작 비교 GIF · 기존 12작업 절감 차트
  parity/                # agent-desktop 호환성 명세 (PARITY.md)
tests/                   # 단위 테스트 (408 tests)
```

---

## 개발 검증 및 로드맵

```bash
uv run pytest -q
uv run ruff check src tests benchmarks
uv run pyright src tests benchmarks
```

- [x] **macOS 수집기 · Filter/Diff · Partial Vision · Office 앱 프로필 · 92.2% 앱 커버리지**
- [x] **실무 5종(S1–S5) 라이브 벤치마크 115회** (Codex CU · `cua-driver` · Claude 공식 스택 비교)
- [x] **실시간 HUD · 가상 커서 · 클릭 파문 오버레이**
- [ ] **Windows UI Automation(UIA) 수집기 및 크로스 플랫폼 확장** (WBS 3.1 예정)
