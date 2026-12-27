# CUOP Windows Benchmark Results

End-to-end live measurements of CUOP's pure-`ctypes` Windows UI Automation (`win_uia` / `win_actions` / `win_system`) backend across:
1. **UIA Coverage & Snapshot Performance Probe** (`benchmarks/windows_probe.py`)
2. **Agent Smoke Suite — Calculator & Notepad** (`benchmarks/windows_smoke_agents.py`)
3. **Real-World Multi-App Workflows — W1 (S3 Port) & W2 (S4 Port)** (`benchmarks/windows_compare.py`)

## Test Environment & Safety Harness

- **OS / Display**: Windows 11 (`win32`), `2560×1440` @ `1.0x` DPI (Per-Monitor V2 DPI-aware physical pixel coordinates)
- **MCP Server**: `uv run cuop mcp --format text --toolset core`
- **Agents**:
  - **Claude Code CLI** `2.1.358` — model `claude-sonnet-5-6` (`--model sonnet --effort medium`), `--tools "" --strict-mcp-config --allowedTools mcp__cuop --no-session-persistence --setting-sources ""`
  - **Codex CLI** `0.180.0` — model `gpt-6.2-sol` (`-m gpt-6.2-sol --effort medium`), `--sandbox read-only --ephemeral --ignore-user-config --disable shell_tool ...`
- **Isolation & Safety**:
  - Fresh temporary `CUOP_HOME` per run, `CUOP_OVERLAY=0`
  - Strict per-task `CUOP_ALLOW_APPS` (only the task's target `.exe` processes)
  - All built-in shell / file / web tools disabled so agents interact strictly through CUOP MCP
  - Pre-existing PID tracking: harness refuses to hijack running user apps and terminates only newly spawned, non-protected PIDs
- **Cost Accounting**:
  - Claude Code: exact `total_cost_usd` reported by `claude --output-format stream-json`
  - Codex CLI: API-equivalent estimate (`$2.00` uncached input / `$0.10` cached input / `$10.00` output per 1M tokens)

---

## 1. Windows UIA Coverage & Snapshot Performance (`windows_probe.py`)

Command: `uv run python benchmarks/windows_probe.py --include-office --out logs/windows-probe.json`

| App | Mode | Status | Nodes | Refs | Named | Snap (ms) | Text Tokens | Shot Tokens | Text / Shot | Window |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| Explorer (Taskbar) | read_only | ok | 25 | 17 | 17 | 211.8 | 278 | 61 | 4.557 | 2560×48 |
| Explorer (Tray) | read_only | ok | 1 | 1 | 0 | 21.2 | 7 | 18 | 0.389 | 278×48 |
| Calculator | launched | ok | 54 | 38 | 38 | 75.4 | 560 | 509 | 1.100 | 502×761 |
| Notepad | launched | ok | 50 | 27 | 25 | 78.5 | 521 | 1,315 | 0.396 | 1269×777 |
| Paint | launched | ok | 170 | 113 | 109 | 151.8 | 520 | 1,533 | 0.339 | 1920×1020 |
| Microsoft Word | launched | ok | 166 | 127 | 124 | 945.2 | 590 | 1,533 | 0.385 | 1920×1023 |
| Microsoft Excel | launched | ok | 1,111 | 1,066 | 1,062 | 876.6 | 624 | 1,533 | 0.407 | 1920×1023 |
| Microsoft PowerPoint | launched | ok | 163 | 129 | 128 | 181.7 | 549 | 1,533 | 0.358 | 1567×925 |
| Microsoft Edge | read_only | skipped | - | - | - | - | - | - | - | no visible window (read-only) |

- **Summary**: **8/9 ok** (1 skipped, 0 errors), median snapshot latency **166.8 ms**, average **456.1 text tokens**.
- Full-size desktop apps (Notepad, Paint, Word, Excel, PowerPoint) consume only **33.9%–40.7%** of the tokens of a single equivalent screenshot while exposing rich, named, actionable refs (`name_box`, `formula_bar`, ribbon controls, text editors).

---

## 2. Live Agent Smoke Tests (`windows_smoke_agents.py`)

Tasks:
- **`calc` (3 points)**: Compute `125 * 8 + 47 = 1047` in Windows Calculator (`calculatorapp.exe`); graded via live UIA display (`1,047`) + expression (`1000 + 47=`).
- **`notepad` (5 points)**: Enter structured Korean + English text (`CUOP Windows Smoke Test` + Korean/English bullet items) in Windows Notepad (`notepad.exe`) and save via `Ctrl+S`; graded on saved `.txt` file and live editor content.

| Run | Agent | Model | Task | Pass | Grade | Valid | Seconds | Turns | Tools | Input | Cached | Output | Cost ($) |
|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| `1204ff66` | claude | `claude-sonnet-5-6` | `calc` | **PASS** | 3/3 | ok | 8.3 | 3 | 2 | 22,641 | 14,372 | 567 | 0.0402 |
| `7107c31c` | codex | `gpt-6.2-sol` | `calc` | **PASS** | 3/3 | ok | 12.7 | 1* | 2 | 55,161 | 40,278 | 179 | 0.0356 |
| `baf73d6b` | claude | `claude-sonnet-5-6` | `notepad` | **PASS** | 5/5 | ok | 11.8 | 3 | 2 | 23,453 | 17,343 | 854 | 0.0347 |
| `08af55e6` | codex | `gpt-6.2-sol` | `notepad` | **PASS** | 5/5 | ok | 25.1 | 1* | 3 | 66,557 | 60,876 | 343 | 0.0209 |

- **Smoke Pass Rate**: **4/4 (100%)**, 0 tool/app policy violations. Both agents batch keypad clicks and text-entry + save steps into just 2–3 MCP calls (`desktop_snapshot` + `desktop_run`).

---

## 3. Real-World Multi-App Benchmarks — W1 & W2 (`windows_compare.py`)

Scenarios (6-point auto-graded Windows ports of CUOP's macOS S3 & S4 benchmarks):

- **W1 (S3 Port — Groupware Business Trip + `<canvas>` KTX Seat Selection)**
  - Isolated Playwright Chromium (`chrome.exe`, `CUOP_ALLOW_APPS=chrome.exe`) against local HTTP server (`benchmarks/pages/groupware_ktx.html`).
  - Steps: close security notice modal → filter/select Busan trip `TR-2026-114` → handle session-expiry modal (`세션 연장`) → enter applicant (`김민수`) + ARIA combobox approver (`박지훈 팀장`) → switch tab + expand accordion + check corp card increase + select `PDF 일괄제출` → validate expired budget `BUD-2025-OLD` and recover to `BUD-2026-Q4-BIZ` → capture `<canvas>` KTX car 5 seat map via `desktop_screenshot` and click consecutive empty window seats (`5A`, `6A`) via `mouse-click` → submit (`POST /submit`).
  - Checks (6/6): `submitted`, `modals`, `schedule`, `approver`, `allowance_budget`, `ktx_seats`.

- **W2 (S4 Port — Microsoft Excel Formulas + Windows Notepad Expense Settlement)**
  - Real Microsoft Excel (`excel.exe`) + Windows Notepad (`notepad.exe`) (`CUOP_ALLOW_APPS=excel.exe,notepad.exe`) on isolated temp `.xlsx` and `.txt` files.
  - Steps: enter 4 corporate card payments (`B2:B5`) and policy-capped approved amounts (`C2:C5`: `119600`, `120000`, `45000`, `24400`), enter formulas `=SUM(C2:C5)` in `C6` and `=C6*0.1` in `C7`, save Excel via `Ctrl+S`; write Korean expense settlement summary (`출장비 정산 요약`, lodging/meal cap adjustments, total `309,000`, VAT `30,900`) in Notepad and save via `Ctrl+S`.
  - Checks (6/6): `excel_saved`, `excel_paid`, `excel_approved`, `excel_formulas`, `report_saved`, `report_content`.

### Live Results

| Run | Agent | Model | Task | Pass | Grade | Valid | Seconds | Turns | Tools | Input | Cached | Cache % | Output | Cost ($) |
|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `92f144ff` | claude | `claude-sonnet-5-6` | `w1` | **PASS** | **6/6** | ok | 77.8 | 26 | 25 | 374,665 | 346,549 | 92.5% | 4,214 | 0.1892 |
| `2eae73b7` | codex | `gpt-6.2-sol` | `w1` | **PASS** | **6/6** | ok | 86.6 | 1* | 23 | 463,689 | 448,929 | 96.8% | 1,210 | 0.0865 |
| `9caef006` | claude | `claude-sonnet-5-6` | `w2` | **PASS** | **6/6** | ok | 35.6 | 9 | 8 | 63,955 | 48,965 | 76.6% | 3,040 | 0.0952 |
| `6358a261` | codex | `gpt-6.2-sol` | `w2` | **PASS** | **6/6** | ok | 53.8 | 1* | 7 | 141,036 | 131,700 | 93.4% | 939 | 0.0412 |

*\*Note: `codex exec --json` emits a single `turn.completed` event per user prompt with cumulative usage across internal tool-call iterations; `Tools` reflects exact `mcp_tool_call` count.*

### Key Takeaways

- **100% First-Try Pass Rate (8/8 Live Agent Runs)**: Both Claude Code and Codex CLI passed every smoke task (`calc`, `notepad`) and every 6-point multi-app workflow (`w1`, `w2`) on Windows on the first attempt with zero policy violations and zero leftover processes.
- **Excel + Notepad Multi-App Efficiency (W2)**: Guided by CUOP's Windows Excel app profile (`landmarks: name_box, formula_bar`) and `desktop_run` batching, Claude Code completed the entire Excel formula + Notepad Korean report workflow in **35.6 s (8 tool calls, $0.0952)** and Codex CLI completed it in **53.8 s (7 tool calls, $0.0412)**.
- **Hybrid UIA + Screenshot Canvas Interaction (W1)**: On the S3 groupware workflow, both agents navigated modals, tables, ARIA comboboxes, tabs, accordions, and budget validation purely via Windows UIA text snapshots, then took targeted `desktop_screenshot` + `mouse-click` calls solely for the `<canvas>` KTX seat map (`5A`, `6A`), achieving **6/6** in **77.8 s** (Claude) and **86.6 s** (Codex).
- **Korean IME Independence**: `KEYEVENTF_UNICODE` headed typing reliably delivered Korean strings (`김민수`, `박지훈`, `출장비 정산 요약`, `한국어 입력 확인: 윈도우 UIA 자동화`) across Chromium, Excel, and Notepad regardless of active IME state.

---

## 4. Reproducing These Benchmarks

```powershell
# 1. Windows UIA coverage & snapshot probe
uv run python benchmarks/windows_probe.py --include-office --out logs/windows-probe.json

# 2. Live agent smoke tests (Calculator + Notepad)
uv run python benchmarks/windows_smoke_agents.py --agent both --tasks calc notepad

# 3. Live real-world multi-app benchmarks (W1 Groupware+Canvas, W2 Excel+Notepad)
uv run python benchmarks/windows_compare.py --agent both --tasks w1 w2

# 4. Pure unit tests (zero live LLM/GUI calls)
uv run pytest -q tests/test_win_bench.py tests/test_win_compare.py
```
