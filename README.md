![CUOP — ComputerUseOptimizer](docs/benchmarks/assets/cuop-banner.png)

# ComputerUseOptimizer (CUOP)

> **구조화된 UI 트리(OS AX · Web DOM) + 목표 기반 Filter + Diff + Partial Vision**으로 AI Computer Use의 **속도 · 토큰 · 비용**을 줄이는 MCP 서버 & CLI 도구입니다.

매 단계 전체 스크린샷이나 거대한 UI JSON을 반복 전송하는 대신, 작업 목표(`goal`)와 관련된 요소만 압축 텍스트로 보내고 **직전 뷰 대비 변경분(Diff)**만 반환합니다. `<canvas>` · PDF 등 트리가 비어 있는 영역에서만 **Partial Vision**으로 전환합니다.

![스크린샷 에이전트 vs CUOP 비교 (계산기 7 + 5 =)](docs/images/compare_motion.gif)

*같은 작업(계산기 `7 + 5 =`): 왼쪽 스크린샷 에이전트는 매 단계 전체 이미지를 다시 보내고 좌표를 추정하지만(2,500토큰), 오른쪽 CUOP는 첫 요소 목록(264토큰) 이후 바뀐 줄만 전달해 총 **391토큰**으로 완료합니다.*

---

## Live Demo (실무 복합 작업)

사내 그룹웨어 출장 신청 · 만료 예산코드 복구 · **KTX 5호차 `<canvas>` 좌석 선택** · 전자결재 상신(S3)을 **Claude Sonnet 5.5 + CUOP**로 수행하는 실시간 녹화입니다 (**74.9초 · 6/6 만점 · $0.191**, 가상 커서 · 클릭 파문 · HUD 오버레이 활성화).

![CUOP S3 작동 데모 (2.5배속)](docs/benchmarks/assets/cuop-s3-demo.gif)

- 원본 1배속 MP4 (1440×900 · 30fps): [`docs/benchmarks/assets/cuop-s3-demo.mp4`](docs/benchmarks/assets/cuop-s3-demo.mp4)

---

## 벤치마크 요약

**한국인 직장인 실무 5종(S1–S5)**을 macOS · Windows 11 양 플랫폼에서 동일 모델 · 동일 effort(`medium`) · 6점 자동 채점 기준으로 **총 165회 교차 측정**한 결과입니다.

| 플랫폼 · 비교 대상 (하네스) | 모델 | 규모 | 속도 (CUOP 우위) | 누적 토큰 절감 | 비용 절감 | 이미지 감소 |
|---|---|---|---:|---:|---:|---:|
| **Windows · Codex Computer Use** (`cua_repl`) | `gpt-6.2-sol` | S1–S5 × 5회 (50회) | **2.26x 빠름** *(−55.7%)* | **−73.6%** | **−61.0%** | **−83.7%** |
| **macOS · Codex Computer Use** (순정) | `gpt-6.2-sol` | S1–S5 × 5회 (50회) | **1.84x 빠름** *(−45.5%)* | **−69.3%** | **−59.3%** | **−97.2%** |
| **macOS · `cua-driver 0.38.0`** MCP | `Sonnet 5.5` | S1–S5 × 5회 (50회) | **1.59x 빠름** *(−36.9%)* | **−86.6% (7.5x)** | **−65.9%** | **−54.9%** |
| **macOS · Claude 공식 스택** (`CU` + `Chrome`) | `Sonnet 5.5` | S3 × 5회 (15회) | **1.85x 빠름** *(−46.0%)* | **−60.3%** | **−62.7%** | **−58.3%** |

- Windows 최대 **3.50배 빠른 완료**(S4 Codex CU 대비, **25/25 vs 25/25 전원 6/6 만점**, 전 시나리오 토큰·비용 100% 비겹침) · 설치 앱 UIA 커버리지 **56/72 (77.8%, Office 16/16 100%)**, macOS 최대 **2.46배 빠른 완료**(S5 Codex CU 대비) · 설치 앱 커버리지 **95/103 (92.2%)**.
- **상세 벤치마크 결과 → Windows 50회 리포트 [`docs/benchmarks/windows-codex-cu.md`](docs/benchmarks/windows-codex-cu.md) · Windows 설치 앱 커버리지 [`docs/benchmarks/windows-coverage.md`](docs/benchmarks/windows-coverage.md) · macOS 115회 리포트 [`benchmarks/README.md`](benchmarks/README.md)** ([`docs/benchmarks/`](docs/benchmarks/README.md))

---

## 동작 원리

```text
macOS AX / Windows UIA / Chromium CDP ─▶ Prune & Goal Filter ─▶ Sent-View Diff (~ / + / -) ─▶ desktop_run 일괄 실행
                                                                                                 └─ <canvas>/PDF만 Partial Vision
```

- **Filter + Diff**: 첫 관찰 이후 바뀐 줄만 전달해 누적 컨텍스트 폭증을 차단합니다.
- **`desktop_run` 배치 실행**: 연속 클릭·입력을 단일 도구 호출로 묶어 모델 왕복을 줄입니다.
- **안전 격리 + 실시간 커서 HUD**: `CUOP_ALLOW_APPS`로 허용 앱만 제한하고, `CUOP_OVERLAY=1`로 가상 커서·클릭 파문·진행 HUD를 띄웁니다.

---

## 빠른 시작 (macOS)

Python 3.14+ · [`uv`](https://docs.astral.sh/uv/) 필요. 시스템 설정에서 터미널에 **손쉬운 사용**(Partial Vision 사용 시 **화면 기록** 포함) 권한을 허용하세요.

```bash
git clone https://github.com/csk200387/ComputerUseOptimizer.git
cd ComputerUseOptimizer
uv sync

# MCP 서버 실행 (권장: 압축 텍스트 + core 도구셋)
uv run cuop mcp --format text --toolset core

# CLI로 바로 확인
uv run cuop snapshot --app "Calculator" --format text
```

Claude Code 등록 예시:
```bash
claude mcp add cuop -- uv run --project /path/to/ComputerUseOptimizer cuop mcp --format text --toolset core
```

- 실시간 가상 커서·HUD 켜기: `CUOP_OVERLAY=1` (데모 녹화 포함 시 `CUOP_OVERLAY_RECORD=1`)
- 조작 앱 화이트리스트: `CUOP_ALLOW_APPS="com.apple.calculator,com.microsoft.Excel"`

---

## 빠른 시작 (Windows)

Windows 10/11 · Python 3.14+ · [`uv`](https://docs.astral.sh/uv/) 필요. 순수 `ctypes` UIA/Win32 백엔드로 동작하므로 별도 OS 접근성 권한 설정이 필요 없습니다.

```powershell
git clone https://github.com/csk200387/ComputerUseOptimizer.git
cd ComputerUseOptimizer
uv sync

# MCP 서버 실행 (권장: 압축 텍스트 + core 도구셋)
uv run cuop mcp --format text --toolset core

# CLI로 바로 확인
uv run cuop snapshot --app "Calculator" --format text
```

- 실시간 가상 커서·HUD 켜기: `$env:CUOP_OVERLAY="1"` (기본 `WDA_EXCLUDEFROMCAPTURE`로 스크린샷 제외 · 녹화 포함 시 `$env:CUOP_OVERLAY_RECORD="1"`)
- 조작 앱 화이트리스트: `$env:CUOP_ALLOW_APPS="calculatorapp.exe,notepad.exe"`
- Windows UIA 상세 지원 현황 · 플랫폼 차이 → [`docs/parity/PARITY_WINDOWS.md`](docs/parity/PARITY_WINDOWS.md)
- Windows 실무 5종 Codex CU vs CUOP 50회 벤치마크 리포트 (**2.26x 빠름 · 토큰 −73.6% · 비용 −61.0% · 25/25 vs 25/25 만점**) → [`docs/benchmarks/windows-codex-cu.md`](docs/benchmarks/windows-codex-cu.md)
- Windows 설치 앱 UIA 커버리지 리포트 (**56/72 (77.8%) strict usable · Office 16/16 (100%) · 지연 중앙값 91.9 ms · 토큰 중앙값 303.5 tok**) → [`docs/benchmarks/windows-coverage.md`](docs/benchmarks/windows-coverage.md)
- Windows 멀티앱 에이전트 비교 리포트 (W1 그룹웨어+KTX `<canvas>` · W2 Excel+메모장, Claude·Codex **4/4 6/6 만점**) → [`docs/benchmarks/windows-results.md`](docs/benchmarks/windows-results.md)

---

## 구조 및 로드맵

- `src/cuop/` — 수집기(macOS AX · Windows UIA · Web CDP/`WebCollector`) · 최적화(Filter · Diff · Partial Vision) · MCP/CLI(`cuop mcp`, `cuop-mcp --platform windows`, `desktop_run`, macOS/Windows 앱 프로필 · 스킬) · 커서/HUD 오버레이
- [`benchmarks/`](benchmarks/README.md) — macOS 실무 5종 하네스 · Windows 실무 5종 Codex CU vs CUOP 하네스([`windows_speed_bench.py`](benchmarks/windows_speed_bench.py), S1–S5 × 5회 = 50회, **2.26x 빠름 · 토큰 −73.6%**) · Windows UIA 프로브([`windows_probe.py`](benchmarks/windows_probe.py), 8/9 앱 · 평균 456 tok) · Windows 에이전트 스모크([`windows_smoke_agents.py`](benchmarks/windows_smoke_agents.py), 4/4 통과) · Windows 실무 멀티앱 벤치마크([`windows_compare.py`](benchmarks/windows_compare.py), W1·W2 **4/4 6/6 만점**)
- [`docs/benchmarks/`](docs/benchmarks/README.md) — 시나리오 명세 · macOS Codex/Claude 심층 분석 리포트 · Windows Codex CU vs CUOP 50회 리포트([`windows-codex-cu.md`](docs/benchmarks/windows-codex-cu.md)) · Windows 멀티앱 실측 리포트([`windows-results.md`](docs/benchmarks/windows-results.md)) · 차트 · 데모 영상
- `tests/` — 단위·통합 테스트 (`uv run pytest -q`, Windows **510+ passed** / macOS 408+)

**상태**: macOS AX + Windows UIA 완료 (macOS 115회 + Windows 50회 총 **165회 실무 벤치마크** · Windows Codex CU 대비 **2.26x 빠름 / 토큰 −73.6% / 비용 −61.0% / 25/25 만점** · 순수 `ctypes` UIA / Web CDP + Partial Vision / 9개 앱 프로필 / Win32 HUD · [`PARITY_WINDOWS.md`](docs/parity/PARITY_WINDOWS.md) · [`windows-codex-cu.md`](docs/benchmarks/windows-codex-cu.md))
