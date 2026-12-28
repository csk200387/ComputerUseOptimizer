![CUOP — ComputerUseOptimizer](docs/benchmarks/assets/cuop-banner.png)

# ComputerUseOptimizer (CUOP)

> **macOS AX · Windows UIA · Web DOM**의 구조화된 UI 트리에 **목표 기반 Filter + Diff + Partial Vision**을 결합해, AI Computer Use의 **속도 · 토큰 · 비용**을 줄이는 크로스 플랫폼 MCP 서버 & CLI 도구입니다.

매 단계 전체 스크린샷이나 거대한 UI JSON을 반복 전송하는 대신, 작업 목표(`goal`)와 관련된 요소만 압축 텍스트로 보내고 **직전 뷰 대비 변경분(Diff)**만 반환합니다. `<canvas>` · PDF 등 트리가 비어 있는 영역에서만 **Partial Vision**으로 전환하며, **macOS(AXUIElement)**와 **Windows 10/11(순수 `ctypes` UIA/Win32)**을 모두 1급 플랫폼으로 지원합니다.

![스크린샷 에이전트 vs CUOP 비교 (계산기 7 + 5 =)](docs/images/compare_motion.gif)

*같은 작업(계산기 `7 + 5 =`): 왼쪽 스크린샷 에이전트는 매 단계 전체 이미지를 다시 보내고 좌표를 추정하지만(2,500토큰), 오른쪽 CUOP는 첫 요소 목록(264토큰) 이후 바뀐 줄만 전달해 총 **391토큰**으로 완료합니다.*

---

## Live Demo (실무 복합 작업)

사내 그룹웨어 출장 신청 · 만료 예산코드 복구 · **KTX 5호차 `<canvas>` 좌석 선택** · 전자결재 상신(S3)을 **Claude Sonnet 5.5 + CUOP**로 수행하는 실시간 녹화입니다 (**74.9초 · 6/6 만점 · $0.191**, 가상 커서 · 클릭 파문 · HUD 오버레이 활성화).

![CUOP S3 작동 데모 (2.5배속)](docs/benchmarks/assets/cuop-s3-demo.gif)

- 원본 1배속 MP4 (1440×900 · 30fps): [`docs/benchmarks/assets/cuop-s3-demo.mp4`](docs/benchmarks/assets/cuop-s3-demo.mp4)

---

## 벤치마크 요약 (총 165회 라이브 실무 벤치마크)

**한국인 직장인 실무 5종(S1–S5)**을 **macOS 115회 + Windows 50회** 양 플랫폼에서 동일 모델 · 동일 effort(`medium`) · 6점 자동 채점 기준으로 **총 165회 교차 측정**한 결과입니다.

| 플랫폼 · 비교 대상 (하네스) | 모델 | 규모 (채점) | 속도 (CUOP 우위) | 누적 토큰 절감 | 비용 절감 | 이미지 감소 |
|---|---|---|---:|---:|---:|---:|
| **Windows · Codex Computer Use** (`cua_repl`) | `gpt-6.2-sol` | S1–S5 × 5회 (**50회 · 50/50 6/6 만점**) | **2.26x 빠름** *(−55.7%)* | **−73.6%** | **−61.0%** | **−83.7%** |
| **macOS · Codex Computer Use** (순정) | `gpt-6.2-sol` | S1–S5 × 5회 (50회 · 24/25 vs 25/25) | **1.84x 빠름** *(−45.5%)* | **−69.3%** | **−59.3%** | **−97.2%** |
| **macOS · `cua-driver 0.38.0`** MCP | `Sonnet 5.5` | S1–S5 × 5회 (50회 · 24/25 vs 25/25) | **1.59x 빠름** *(−36.9%)* | **−86.6% (7.5x)** | **−65.9%** | **−54.9%** |
| **macOS · Claude 공식 스택** (`CU` + `Chrome`) | `Sonnet 5.5` | S3 × 5회 (15회 · 5/5 vs 5/5) | **1.85x 빠름** *(−46.0%)* | **−60.3%** | **−62.7%** | **−58.3%** |

### 플랫폼별 핵심 수치 · 설치 앱 커버리지

| 플랫폼 | 라이브 실무 벤치마크 | 설치 앱 UI 트리 커버리지 | 상세 리포트 |
|---|---|---|---|
| **Windows 11** (`ctypes` UIA) | **50회 (50/50 6/6 만점)** · 평균 **2.26x 빠름 (−55.7%) · 토큰 −73.6% · 비용 −61.0% · 이미지 −83.7%** · 최대 S4 **3.50배 빠름** · 전 시나리오 토큰·비용 100% 비겹침 | **56/72 (77.8%)** · 창 열린 앱 **80.0%** (`56/70`) · **MS/한컴 오피스 16/16 (100%)** *(p50 `91.9 ms` · `303.5 tok`)* | [`windows-codex-cu.md`](docs/benchmarks/windows-codex-cu.md) · [`windows-coverage.md`](docs/benchmarks/windows-coverage.md) · [`windows-results.md`](docs/benchmarks/windows-results.md) |
| **macOS** (AXUIElement) | **115회** · Codex CU **1.84x 빠름** *(최대 S5 **2.46배** · 이미지 **−97.2%**)* · `cua-driver` 토큰 **−86.6% (7.5x)** · Claude 공식 스택 **1.85x 빠름** | **95/103 (92.2%)** strict usable | [`docs/benchmarks/`](docs/benchmarks/README.md) · [`CODEX_VS_CUOP.md`](docs/benchmarks/CODEX_VS_CUOP.md) · [`CLAUDE_ABC.md`](docs/benchmarks/CLAUDE_ABC.md) · [`benchmarks/README.md`](benchmarks/README.md) |

---

## 동작 원리

```text
macOS AX / Windows UIA / Chromium CDP ─▶ Prune & Goal Filter ─▶ Sent-View Diff (~ / + / -) ─▶ desktop_run 일괄 실행
                                                                                                 └─ <canvas>/PDF만 Partial Vision
```

- **Filter + Diff**: 첫 관찰 이후 바뀐 줄만 전달해 누적 컨텍스트 폭증을 차단합니다.
- **`desktop_run` 배치 실행**: 연속 클릭·입력을 단일 도구 호출로 묶어 모델 왕복을 줄이고, Office 등 주요 앱 프로필로 시행착오를 최소화합니다.
- **안전 격리 + 실시간 커서 HUD**: `CUOP_ALLOW_APPS`로 허용 앱만 제한하고, `CUOP_OVERLAY=1`로 가상 커서·클릭 파문·진행 HUD를 띄웁니다 (macOS Cocoa · Windows Win32 네이티브 오버레이).

---

## 빠른 시작 (macOS · Windows)

공통 요구 사항: **Python 3.14+** · [`uv`](https://docs.astral.sh/uv/) *(Web 수집기 사용 시 `uv run playwright install chromium` 추가)*

```bash
git clone https://github.com/csk200387/ComputerUseOptimizer.git
cd ComputerUseOptimizer
uv sync
```

### 1. 플랫폼별 준비 및 실행

#### macOS (AXUIElement)
시스템 설정에서 터미널에 **손쉬운 사용**(Partial Vision 사용 시 **화면 기록** 포함) 권한을 허용하세요.

```bash
# MCP 서버 실행 (권장: 압축 텍스트 + core 도구셋)
uv run cuop mcp --format text --toolset core

# CLI 스냅샷 확인 (실시간 커서 HUD · 허용 앱 격리)
CUOP_OVERLAY=1 CUOP_ALLOW_APPS="com.apple.calculator,com.microsoft.Excel" \
  uv run cuop snapshot --app "Calculator" --format text
```

#### Windows 10/11 (순수 `ctypes` UIA/Win32)
순수 `ctypes` UIA/Win32 백엔드로 동작하므로 **별도 OS 접근성 권한 설정이 필요 없습니다.**

```powershell
# MCP 서버 실행 (권장: 압축 텍스트 + core 도구셋)
uv run cuop mcp --format text --toolset core

# CLI 스냅샷 확인 (실시간 커서 HUD · 허용 앱 격리)
$env:CUOP_OVERLAY="1"
$env:CUOP_ALLOW_APPS="calculatorapp.exe,notepad.exe,excel.exe"
uv run cuop snapshot --app "Calculator" --format text
```

### 2. MCP 클라이언트 등록 (Claude Code · Codex CLI)

**Claude Code**
```bash
# macOS
claude mcp add cuop \
  -e CUOP_OVERLAY=1 \
  -e CUOP_ALLOW_APPS="com.apple.calculator,com.microsoft.Excel" -- \
  uv run --project /path/to/ComputerUseOptimizer cuop mcp --format text --toolset core
```
```powershell
# Windows (PowerShell)
claude mcp add cuop `
  -e CUOP_OVERLAY=1 `
  -e CUOP_ALLOW_APPS="calculatorapp.exe,notepad.exe,excel.exe" -- `
  uv run --project C:\path\to\ComputerUseOptimizer cuop mcp --format text --toolset core
```

**Codex CLI**
```bash
# CLI 등록 (macOS / Windows 공통 — 경로와 CUOP_ALLOW_APPS만 OS에 맞게 지정)
codex mcp add cuop \
  --env CUOP_OVERLAY=1 \
  --env CUOP_ALLOW_APPS="com.apple.calculator,com.microsoft.Excel" -- \
  uv run --project /path/to/ComputerUseOptimizer cuop mcp --format text --toolset core
```
```toml
# 또는 ~/.codex/config.toml에 직접 추가 (Windows 예시)
[mcp_servers.cuop]
command = "uv"
args = ["run", "--project", "C:\\path\\to\\ComputerUseOptimizer", "cuop", "mcp", "--format", "text", "--toolset", "core"]

[mcp_servers.cuop.env]
CUOP_OVERLAY = "1"
CUOP_ALLOW_APPS = "calculatorapp.exe,notepad.exe,excel.exe"
```

### 3. 주요 환경 변수

| 변수 | 설명 | 예시 |
|---|---|---|
| `CUOP_OVERLAY=1` | 실시간 가상 커서 · 클릭 파문 · 우측 상단 진행 HUD 표시 | macOS: `CUOP_OVERLAY=1` · Windows: `$env:CUOP_OVERLAY="1"` |
| `CUOP_OVERLAY_RECORD=1` | 데모 녹화 화면에 오버레이 포함 (기본은 스크린샷에서 자동 제외, Windows `WDA_EXCLUDEFROMCAPTURE`) | `CUOP_OVERLAY=1 CUOP_OVERLAY_RECORD=1` |
| `CUOP_ALLOW_APPS` | 에이전트 조작 허용 앱 화이트리스트 | macOS: `com.apple.calculator,com.microsoft.Excel`<br>Windows: `calculatorapp.exe,notepad.exe,excel.exe` |

---

## 구조 및 로드맵

- `src/cuop/` — 수집기(macOS AX · Windows UIA · Web CDP/`WebCollector`) · 최적화(Filter · Diff · Partial Vision) · MCP/CLI(`cuop mcp`, `cuop-mcp`, `desktop_run`, macOS/Windows 앱 프로필 · 스킬) · 네이티브 커서/HUD 오버레이
- [`benchmarks/`](benchmarks/README.md) — macOS 115회 · Windows 50회 실무 벤치마크 하네스([`windows_speed_bench.py`](benchmarks/windows_speed_bench.py)), 설치 앱 UIA 커버리지 프로브([`windows_coverage.py`](benchmarks/windows_coverage.py) · [`windows_probe.py`](benchmarks/windows_probe.py)), 에이전트 스모크 및 멀티앱 비교([`windows_smoke_agents.py`](benchmarks/windows_smoke_agents.py) · [`windows_compare.py`](benchmarks/windows_compare.py))
- [`docs/benchmarks/`](docs/benchmarks/README.md) — 시나리오 명세([`SCENARIOS.md`](docs/benchmarks/SCENARIOS.md)) · macOS Codex/Claude 분석([`CODEX_VS_CUOP.md`](docs/benchmarks/CODEX_VS_CUOP.md), [`CLAUDE_ABC.md`](docs/benchmarks/CLAUDE_ABC.md)) · Windows 50회/커버리지/멀티앱 리포트([`windows-codex-cu.md`](docs/benchmarks/windows-codex-cu.md), [`windows-coverage.md`](docs/benchmarks/windows-coverage.md), [`windows-results.md`](docs/benchmarks/windows-results.md)) · 차트 · 데모 영상
- `docs/parity/` — agent-desktop 호환성 체크리스트: [macOS AX (`PARITY.md`)](docs/parity/PARITY.md) · [Windows UIA (`PARITY_WINDOWS.md`)](docs/parity/PARITY_WINDOWS.md)
- `tests/` — 단위·통합 테스트 (`uv run pytest -q`, Windows 510+ / macOS 408+ passed)

### 플랫폼 지원 현황 및 다음 단계

| 플랫폼 | 상태 | 구현 및 검증 요약 |
|---|---|---|
| **macOS** | ✅ 완료 | AXUIElement · CGEvent · Cocoa HUD · agent-desktop parity ([`PARITY.md`](docs/parity/PARITY.md)) · 실무 벤치마크 **115회** · 설치 앱 커버리지 **95/103 (92.2%)** |
| **Windows 10/11** | ✅ 완료 | 순수 `ctypes` UIA/Win32 · Win32 HUD · agent-desktop parity ([`PARITY_WINDOWS.md`](docs/parity/PARITY_WINDOWS.md)) · 실무 벤치마크 **50회 (50/50 6/6 만점 · 2.26x 빠름)** · 설치 앱 커버리지 **56/72 (77.8% · 창 열린 앱 80.0% · MS/한컴 오피스 16/16 = 100%)** |
| **Web (Chromium CDP)** | ✅ 완료 | `WebCollector` DOM 수집 + `<canvas>`/PDF Partial Vision 자동 폴백 |
| **Linux (AT-SPI2)** | 🗺️ 다음 단계 | AT-SPI2 접근성 트리 수집기 · Wayland/X11 입력 백엔드 · 크로스 플랫폼 패키지 배포 |
