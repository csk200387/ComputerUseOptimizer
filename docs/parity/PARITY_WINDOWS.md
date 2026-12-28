# CUOP × agent-desktop parity checklist (Windows UIA)

기준: vercel-labs/agent-desktop v1.3.1 (envelope `version: "2.6"`), macOS 체크리스트 [`PARITY.md`](PARITY.md).
CUOP 진입점은 `cuop <command>` (Python, `src/cuop/desktop/` · Windows 백엔드 `src/cuop/collectors/win_uia.py` · `win_actions.py` · `win_system.py` · `windows.py`, HUD `src/cuop/overlay/windows.py`).
상태: `done` = 구현 + 단위 테스트/실측 검증 완료 · `partial` = 부분 지원 또는 플랫폼 제약 있음 · `n/a (이유)` = Windows 또는 범위 밖.

> **검증 기준 (branch `feat/windows-uia`, 커밋 `0689534` · `28f5756` + Wave 3)**
> - 정적 검사: `uv run ruff check` 통과(0 errors) · `uv run pyright` 0 errors / 0 warnings
> - 테스트 스위트: `uv run pytest -q` → **497 passed, 120 skipped** (Windows 전용 테스트: `test_win_uia.py` · `test_win_actions.py` · `test_win_system.py` · `test_win_overlay.py`(20) · `test_win_profiles.py`(35) · `test_win_bench.py`(12) · `test_win_web.py`(7) · `test_win_compare.py`(4) · `test_overlay_windows.py` · `test_desktop_wire.py`)
> - Windows 실기 E2E: CLI 라이브 스모크 + `WebCollector`/`cuop-mcp --platform windows` Playwright Chromium & `<canvas>` Partial Vision 검증 + `benchmarks/windows_coverage.py`(설치 앱 전수 커버리지 **56/72 = 77.8% strict usable · Office 16/16 = 100% · p50 91.9 ms · 중앙값 303.5 tok**, [`docs/benchmarks/windows-coverage.md`](../benchmarks/windows-coverage.md)) + `benchmarks/windows_probe.py`(**8/9 앱 ok, 0 errors, 중앙값 166.8 ms**) + `benchmarks/windows_smoke_agents.py`(Claude Code · Codex CLI **4/4 PASS**) + `benchmarks/windows_compare.py`(실무 W1·W2 **4/4 6/6 만점**, [`docs/benchmarks/windows-results.md`](../benchmarks/windows-results.md))

---

## 1. Envelope · 공통 계약

| 항목 | agent-desktop | CUOP (Windows) | 근거 |
|---|---|---|---|
| 한 명령 = stdout JSON envelope 하나 | `{version, ok, command, data}` / `{…, error}` | done | `test_desktop_core.py`, `test_desktop_wire.py`, CLI 실측 |
| `version` | `"2.6"` 고정 문자열 | done | `test_desktop_core.py` |
| `error.code` · `message` · `disposition` 항상 | 예 | done | `test_desktop_core.py`, `test_win_actions.py` |
| `error.suggestion` · `recovery` · `platform_detail` · `details` 비면 생략 | 예 | done | `test_desktop_core.py` |
| `recovery {strategy, retryable, requires_fresh_snapshot, retry_after_ms}` (retry safe일 때만) | 예 | done | `test_desktop_core.py` |
| `disposition {delivery, retry}` 값 집합 | delivery: unknown · not_delivered · delivery_uncertain · delivered_unverified · delivered_verified / retry: unknown · safe · unsafe | done | `test_win_actions.py`, `test_win_system.py`, CLI 실측 |
| 읽기 전용 명령 · INVALID_ARGS 에러 = not_delivered/safe | 예 | done | `test_desktop_core.py`, CLI 실측 |
| 액션 결과 `data.action` · `steps[] {label, outcome, mechanism, verified}` · `post_state` · `surfaces` · `target` | 예 | done | `test_win_actions.py`, Calculator/Notepad E2E 실측 |
| 상태 액션 사후 검증(`post_action_verification`, `verification_scope`, `verification_reason`) | 예 | done | `test_win_actions.py`, Notepad `set-value`/`type` `delivered_verified` 실측 |
| exit code 0 / 1(구조화 에러) / 2(인자 파싱 에러, envelope는 출력) | 예 | done | CLI 파싱 오류 exit code 2 실측 |
| 에러 코드: PERM_DENIED · ELEMENT_NOT_FOUND · APP_NOT_FOUND · STALE_REF · AMBIGUOUS_TARGET · SNAPSHOT_NOT_FOUND · POLICY_DENIED · ACTION_FAILED · ACTION_NOT_SUPPORTED · APP_UNRESPONSIVE · PLATFORM_NOT_SUPPORTED · TIMEOUT · INVALID_ARGS · WINDOW_NOT_FOUND · NOTIFICATION_NOT_FOUND · INTERNAL | 예 | done | `test_win_uia.py`, `test_win_actions.py`, `test_win_system.py`, CLI 정책 실측 |
| `SANDBOX_NOT_FOUND` | 예 | n/a (sandbox VM provider 범위 밖) | macOS와 동일 |
| `details.kind` (ref 재식별: retained_object_stale · saved_ref_absent · saved_ref_ambiguous · identity_not_unique · resolution_identity_unknown) | 예 | done | `test_win_uia.py`, `test_desktop_core.py` |
| TIMEOUT `details.kind`: actionability_timeout · wait_timeout · chain_deadline · focus_verification | 예 | done | `test_win_actions.py`, `test_desktop_core.py` |
| 비밀 필드(secure text) 값 가림 · `verification_reason: secure_field` | 예 (`UIA_IS_PASSWORD`) | done | `win_uia.py` `UIA_IS_PASSWORD` → `State.SECURE`, `test_win_uia.py` |
| `--stdin` 입력(type · set-value · clipboard-set), 크기 상한 10,000 B / 128 KiB, NUL 거부 | 예 | done | `clipboard-set --stdin` 한글+이모지(`🚀`) 실측, `test_win_system.py` |

## 2. Refs · 스냅샷 저장 · 세션

| 항목 | agent-desktop | CUOP (Windows) | 근거 |
|---|---|---|---|
| 한정 ref `@<snapshot_id>:eN`, bare `@eN` → INVALID_ARGS | 예 | done | `test_desktop_core.py` |
| 스냅샷 refmap 디스크 저장 · `latest_snapshot_id` | `~/.agent-desktop` (`AGENT_DESKTOP_HOME`) | done (`~/.cuop`, `CUOP_HOME`) | 격리 `CUOP_HOME` 실측, `test_desktop_wire.py` |
| 세션 namespace: `--session`, `CUOP_SESSION`; 다른 세션 스냅샷 조회 불가 | 예 | done | `test_desktop_core.py` |
| Windows 재식별: UIA `RuntimeId` 토큰 + pid · 프로세스 생성 세대 · role · `AutomationId` 일치 확인, 죽으면 `STALE_REF` (`retained_object_stale`) | UIA RuntimeId | done | `win_uia.py` `token()`/`from_token()`, Calculator 2회 스냅샷 **46/46 `eN` 완전 일치** 실측, `test_win_uia.py` |
| 주소 없는 요소: capture proof(창 전체 완전 읽기 + role·안정 필드 유일) 기반 재식별 | 예 | done | `test_desktop_core.py` |
| `--root` drill-down: 같은 snapshot id에 ref 추가 · 그 서브트리 옛 ref 교체 | 예 | done | `test_desktop_core.py` |
| 부분 트리: `complete` 항상 · 시간 초과 시 `truncated` · `nodes_observed` · 노드 `subtree_truncated` · `identity_unproven` | 예 | done | `win_uia.py` `CreateCacheRequest` + `IUIAutomation2` 타임아웃, `test_win_uia.py` |
| ref 부여 규칙: 상호작용 role 또는 주 액션 광고(포커스 · 컨텍스트 메뉴 · scroll-to만은 제외), scrollarea · disclosure 포함 | 예 | done | `win_uia.py` `INTERACTIVE` + UIA 패턴 플래그, `test_win_uia.py` |
| role 공통 어휘(닫힌 집합, 미지 = unknown) · state 어휘 | 예 | done | `win_uia.py` `_CONTROL_TYPES` (50000–50040 → `Role`), `test_win_uia.py` |
| Native ID (`native_id`: `UIA_AUTOMATION_ID`) | 예 | done | `win_uia.py` `UIA_AUTOMATION_ID`, Calculator `num2Button`/`CalculatorResults` 실측 |

## 3. 관찰 명령

| 명령 | 플래그 | CUOP (Windows) | 근거 |
|---|---|---|---|
| `snapshot` | `--app` `--window-id` `--max-depth`(10) `--include-bounds` `-i/--interactive-only` `--compact` `--skeleton` `--surface` `--root` `--timeout-ms`(3000) `--force-electron-a11y` | done | `test_win_uia.py`, Calculator(54노드/38ref)·Notepad(50노드/27ref)·Paint·Word·Excel(1,111노드)·PowerPoint 프로브 실측 |
| `snapshot` 출력 `data`: `app` `window{id,title}` `snapshot_id` `ref_count` `complete` `tree` | | done | `test_win_uia.py`, `test_desktop_wire.py` |
| `snapshot` 여러 창 → `AMBIGUOUS_TARGET` + `details.candidates` | | done | `test_desktop_core.py`, `test_win_uia.py` |
| CUOP 추가: `--format text` (compact 텍스트 + Filter `--goal` + Diff `--diff`) | — | done | Calculator `2+3=5` `--diff` (`"표시는 5"`), Notepad `--diff`, Claude/Codex E2E 4/4 실측 |
| `snapshot --surface` (`window`, `focused`, `menu`, `menubar`, `alert`, `dock`, `menu-bar-extras`) | `--surface` | partial | `window` · `focused` · `menu` · `menubar` · `alert` · `dock`(`Shell_TrayWnd`, 17 refs) · `menu-bar-extras`(`TrayNotifyWnd`) 실측 통과; `sheet`/`popover`는 Windows 고유 subrole 부재로 일반 창/모달(`alert`)로 처리 |
| `find` | `--app` `--window-id` `--role` `--name` `--value` `--text` `--description` `--native-id` `--exact` `--root` `--surface` `--state` `--timeout-ms` `--count` `--first` `--last` `--nth` `--limit` | done | Calculator `find` 실측, `test_win_uia.py` |
| `get` | `<REF>` `--property {text,value,title,bounds,role,states}`; bounds `live` | done | Calculator `get` 실측, `test_win_uia.py` |
| `is` | `<REF>` `--property {visible,enabled,checked,focused,expanded,selected}`; `applicable` | done | Calculator `is` 실측, `test_win_uia.py` |
| `screenshot` | `[PATH]` `--app` `--window-id` `--screen`; 경로 없으면 base64 PNG | done | GDI `PrintWindow`/`BitBlt` + GDI+ PNG 저장·축소; 인라인(`1429×804`, `scale_factor`, `origin`) + 파일(`2560×1440`) + 기존 파일 거부 실측, `test_win_system.py` |
| `list-surfaces` | `--app` | done | `test_win_uia.py`, `test_desktop_wire.py` |
| `open-system-surface` | `--surface {dock,menu-bar-extras,taskbar,system-tray}` | done | `desktop/system.py` Windows 별칭(`taskbar`, `system-tray`) 지원, `test_win_system.py` |

## 4. ref 액션 (기본 headless, `--timeout-ms` 5000, auto-wait · actionability)

| 명령 | 플래그 | CUOP (Windows) | 근거 |
|---|---|---|---|
| `click` | `<REF>` `--timeout-ms` (`--headed` 지원) | done | headless UIA `Invoke`/`Toggle`/`SelectionItem`/`LegacyIAccessible`; Calculator `2`, `+`, `3`, `=` `semantic_api` 실측, `test_win_actions.py` |
| `double-click` · `triple-click` | `<REF>`; headless면 `POLICY_DENIED` (`headed_required`) | done | headless `POLICY_DENIED` 실측, headed `SendInput` 다중 클릭, `test_win_actions.py` |
| `right-click` | `<REF>` | partial | UIA에 범용 컨텍스트 메뉴 패턴이 없어 headless는 미지원(`AXShowMenu` 거부); `--headed` 물리 우클릭으로 동작 (`test_win_actions.py`, `cuop-windows/SKILL.md`) |
| `type` | `<REF> [TEXT]` `--stdin` `--interval-ms` `--timeout-ms` | partial | `--headed type`은 `SendInput` `KEYEVENTF_UNICODE`로 한글 IME 무관 삽입·추가 실측 완료(Notepad `delivered_verified`); headless는 UIA 캐럿 삽입 미지원으로 빈 필드만 `ValuePattern` 폴백(비어 있지 않으면 `set-value` 또는 `--headed` 사용) |
| `set-value` | `<REF> [VALUE]` `--stdin` | done | UIA `ValuePattern`/`RangeValuePattern`; Notepad `"Headless 한글 Value 123"` `delivered_verified` 실측, `test_win_actions.py` |
| `clear` · `focus` | `<REF>` | done | Notepad `clear` 실측, `SetFocus` (`IUIAutomationElement::SetFocus`), `test_win_actions.py` |
| `select` | `<REF> <VALUE>` | done | UIA `SelectionItemPattern`/`ExpandCollapsePattern`, `test_win_actions.py` |
| `toggle` · `check` · `uncheck` | `<REF>` | done | UIA `TogglePattern`/`SelectionItemPattern`, `test_win_actions.py` |
| `expand` · `collapse` | `<REF>` | done | UIA `ExpandCollapsePattern`, `test_win_actions.py` |
| `scroll` | `<REF>` `--direction {up,down,left,right}` `--amount` | done | headless UIA `ScrollPattern`(퍼센트/페이지 스크롤) + headed `MOUSEEVENTF_WHEEL`/`HWHEEL`, `test_win_actions.py` |
| `scroll-to` | `<REF>` | done | UIA `ScrollItemPattern::ScrollIntoView`, `test_win_actions.py` |
| actionability battery (visible · enabled · supported_action · editable · receives_events) + `checks[]` 보고 | | done | `desktop/actions.py` + `win_actions.py` `element_at`/`window_info_at` hit-test(headed), `test_win_actions.py` |

## 5. 키보드 · 마우스 (물리 입력, `--headed`)

| 명령 | 플래그 | CUOP (Windows) | 근거 |
|---|---|---|---|
| `press` | `<COMBO>` `--app` `--window-id` `--force`; 위험 단축키(`alt+f4`, `win+l`, `ctrl+alt+delete`) `POLICY_DENIED` | done | Win32 `SendInput` VK 시퀀스; `alt+f4` `POLICY_DENIED (dangerous_combo)` 실측, Notepad `ctrl+s` 저장 E2E 실측, `test_win_actions.py` |
| `key-down` · `key-up` · `mouse-down` · `mouse-up` | 항상 거부(`ACTION_NOT_SUPPORTED`, headless `mouse-*`는 `POLICY_DENIED`) | done | `key-down` `ACTION_NOT_SUPPORTED (stateless_hold)` 실측, `test_win_actions.py` |
| `hover` | `[REF]` `--xy` `--duration`(양수 거부) | done | `SendInput` `MOUSEEVENTF_MOVE | ABSOLUTE | VIRTUALDESK`, `test_win_actions.py` |
| `drag` | `--from` `--to` `--from-xy` `--to-xy` `--duration` `--drop-delay` `--timeout-ms` | done | 보간 이동 + `drop_delay`, `test_win_actions.py` |
| `mouse-move` | `--xy` | done | `test_win_actions.py` |
| `mouse-click` | `--xy` `--button {left,right,middle}` `--count` `--modifiers` | done | `WindowFromPoint` 가림·허용 앱 검사 포함, `test_win_actions.py` |
| `mouse-wheel` | `--x` `--y` `--dx` `--dy` `--modifiers` | done | `WHEEL_DELTA = 120` 수직/수평 휠, `test_win_actions.py` |

## 6. 앱 · 창

| 명령 | 플래그 | CUOP (Windows) | 근거 |
|---|---|---|---|
| `launch` | `<APP>` (이름 · exe · 한국어/영문 별칭) `--timeout` `--arg` `--env` `--cwd` `--no-attach` `--activate` `--cdp [PORT]` | done | UWP/Store 스텁(`calc.exe`→`CalculatorApp`, `notepad.exe`→`Notepad`) 추적 포함; `calc`(784 ms) · `notepad`(600 ms) 실측, `test_win_system.py` |
| `close-app` | `<APP>` `--force`; 보호 시스템 프로세스(`explorer.exe`, `dwm.exe`, `csrss.exe` 등 22종) `INVALID_ARGS` | done | `WM_CLOSE` 정상 종료 + `--force` `TerminateProcess`; Calculator/Notepad 종료 및 `explorer.exe` 거부 실측, `test_win_system.py` |
| `list-apps` | `--app` `--timeout-ms`; `{name,pid,bundle_id,presentation}` | done | 128개 실행 앱 실측, `test_win_uia.py` |
| `list-windows` | `--app` `--timeout-ms`; `{id,title,app_name,pid,bounds,is_focused,accessible,visible,minimized}` | done | `EnumWindows` + `DWMWA_CLOAKED` 필터링 + `w-<HWND>` ID; 6개 실제 창(최소화 `visible: false, minimized: true`) 실측, `test_win_uia.py` |
| `list-displays` | `{id,bounds,is_primary,scale}` | done | `EnumDisplayMonitors` + `GetDpiForMonitor`; `id: "65537"`, `2560×1440`, `scale: 1.0`, `is_primary: true` 실측, `test_win_uia.py` |
| `focus-window` | `--window-id` `--app` `--title` | done | `SetForegroundWindow` + `AttachThreadInput` 폴백; Notepad 실측 (`delivered_verified`), `test_win_system.py` |
| `resize-window` · `move-window` | `--app` `--window-id` `--width/--height` · `--x/--y` | done | `SetWindowPos` + 사후 bounds 검증; Notepad 실측 (`delivered_verified`), `test_win_system.py` |
| `minimize` · `maximize` · `restore` | `--app` `--window-id` | done | `ShowWindow` / `WindowPattern`; Notepad 3종 모두 `delivered_verified` 실측, `test_win_system.py` |

## 7. 알림 · 클립보드 · 대기 · 묶음

| 명령 | 플래그 | CUOP (Windows) | 근거 |
|---|---|---|---|
| `list-notifications` | `--app` `--text` `--limit` | partial | `win_system.py` 구현(`Win+N` 알림 센터 토글 + 토스트/알림 센터 UIA 순회) + `test_win_system.py` 단위 테스트; 실제 사용자 알림 배너 조작 실측은 생략(Windows 버전/언어별 알림 센터 UIA 구조 차이 가능) |
| `dismiss-notification` · `dismiss-all-notifications` · `notification-action` | `<INDEX>` `--expected-app` `--expected-title` `--app`; mutation은 `--headed` | partial | `win_system.py` `perform_custom()` + `CLOSE_NAMES`(EN/KO) 구현 및 단위 테스트(`test_win_system.py`); 사용자 알림 삭제 실측은 생략 |
| `clipboard-get` | `--format {text,auto,image,file-urls}` `--out` | done | Win32 `CF_UNICODETEXT` / `PNG`+`CF_BITMAP` / `CF_HDROP`; UTF-8 한글 + `found: false` 실측, `test_win_system.py` |
| `clipboard-set` | `[TEXT]` `--stdin` `--image PATH` `--file-url PATH` | done | UTF-8 한글 + `--stdin` 한글/이모지(`🚀`) 실측, `test_win_system.py` |
| `clipboard-clear` | | done | `EmptyClipboard` + 사후 검증 `delivered_verified` 실측, `test_win_system.py` |
| `wait` | `[MS]` `--element` `--predicate` `--value` `--action` `--window` `--text` `--count` `--menu` `--menu-closed` `--notification` `--event` `--window-id` `--app` `--timeout` | done | `desktop/commands.py` 공용 폴링 엔진 + Windows UIA 상태 조회, `test_desktop_core.py` |
| 전역 `-w/--wait-for` · `--wait-for-gone` · `--wait-timeout`, selector `role:text` | snapshot · press · ref 액션 | done | `test_desktop_core.py` |
| `batch` | `<JSON>` `--stop-on-error` `--timeout-ms` | done | `test_desktop_core.py`, `test_desktop_run.py` |

## 8. 세션 · trace · 오버레이 · 시스템

| 명령 | 플래그 | CUOP (Windows) | 근거 |
|---|---|---|---|
| 전역 플래그 | `--session` `--headed` `--trace PATH` `--trace-strict` `-v` `--agent-id` `--format` `--goal` | done | `test_desktop_core.py`, `test_desktop_wire.py` |
| `session start` · `end` · `list` · `gc` | `--name` `--no-trace` `--screenshots` `--cursor` / `[ID]` / `--older-than` `--ended` | done | `test_desktop_core.py`, `test_win_overlay.py` |
| `trace show` · `trace export` | `--limit` `--event` / `--out` `--limit`; 민감 필드 redaction | done | `test_trace_view.py`, `test_desktop_core.py` |
| `cursor-overlay enable` · `disable` · `status` | Win32 GDI+ HUD (`CUOP_OVERLAY=1`, `CUOP_OVERLAY_RECORD=1`) | done | `src/cuop/overlay/windows.py`, 64 overlay tests (`test_win_overlay.py` 20개 포함, 라이브 4개 레이어드 윈도우 + `GetWindowDisplayAffinity` 검증) |
| `status` | 플랫폼(`windows`) · 권한 · `supported_surfaces` · 최근 스냅샷 · `session_id` · `tracing` · `state_root` | done | CLI 실측 (`platform: "windows"`) |
| `permissions` | `--request` `--guide` | done | Windows는 OS 접근성 권한 불필요 → `accessibility`/`screen_recording`/`automation` 모두 `granted` 반환; `--request`/`--guide`는 `PLATFORM_NOT_SUPPORTED` 실측 |
| `version` | `{version, target, os}` | done | CLI 실측 (`os: "windows"`, `target: "x86_64"`) |
| `skills` (`list` · `get NAME [REF]` `--full` · `path`) | `platform` → `win32`에서 `cuop-windows` 자동 해석 | done | `cuop skills list` · `cuop skills get platform` → `cuop-windows` 실측, `test_win_profiles.py` |
| `mcp` | `desktop_<command>` stdio MCP (`full` 68개 / `--toolset core` 9개 + `desktop_run`) | done | `core` 9개 도구(`desktop_snapshot`, `desktop_run` 누적 diff `5 + 2 = 7`, `desktop_screenshot` `ImageContent`) + `full` `structuredContent` 실측 + Claude/Codex 4/4 E2E |
| `get_collector("windows")` (`WindowsCollector`) | `UISnapshot(platform="windows", ...)` | done | `src/cuop/collectors/windows.py`, Calculator 54노드 실측, `test_desktop_wire.py` |
| `WebCollector` · `cuop-mcp --platform windows` + Partial Vision | Windows `msedge.exe`/`chrome.exe`/Playwright Chromium CDP + `Role.WINDOW` 루트 Partial Vision (`observe(vision=...)` · 자동 `empty_tree` 폴백) | done | `src/cuop/collectors/web.py`, `src/cuop/mcp_server/server.py`, `tests/test_win_web.py` (7 tests, `28 passed` w/ `test_web`/`test_server`) + 라이브 Playwright Chromium `<canvas>` 크롭 및 `cuop-mcp --platform windows` stdio 핸드셰이크 실측 |
| `sandbox` | install · create · start · stop · status · list · rm · exec | n/a (macOS VM provider 범위 밖) | macOS와 동일 |
| C 라이브러리(FFI) | `libagent_desktop_ffi` | n/a (Python/CLI/MCP 범위 밖) | macOS와 동일 |

---

## 9. Windows 특화 기능

| 항목 | 구현 세부 | 상태 | 근거 |
|---|---|---|---|
| **순수 `ctypes` UIA 백엔드** | 외부 COM 패키지(`comtypes` · `pywinauto` 등) 없이 `ole32`/`oleaut32`/`UIAutomationCore` vtable 직접 호출; `CUIAutomation8` / `IUIAutomation2`(`ConnectionTimeout` · `TransactionTimeout` 제어, 폴백 `IUIAutomation`), `ControlViewWalker`, `CreateCacheRequest` 일괄 속성 캐싱 | done | `src/cuop/collectors/win_uia.py`, `test_win_uia.py` |
| **`RuntimeId` 기반 ref 안정성** | `UIA_RUNTIME_ID` 배열을 토큰으로 인코딩하고 PID · 프로세스 생성 시각 세대 · ControlType · `AutomationId`를 교차 검증해 UI 갱신 후에도 동일 요소 재식별 | done | Calculator 연속 스냅샷 **46/46 동일 `eN`** 실측, `test_win_uia.py` |
| **UWP `ApplicationFrameHost` 투명 해석** | `ApplicationFrameHost.exe` 호스트 창 내부의 실제 앱 PID/실행 파일(`calculatorapp.exe` 등) 자동 해석 + 런처 스텁(`calc.exe` · `notepad.exe`) 추적 | done | `launch calc`(784 ms) / `launch notepad`(600 ms) · `CUOP_ALLOW_APPS="calculatorapp.exe"` 실측 |
| **`DWMWA_CLOAKED` 창 필터링** | `dwmapi.DwmGetWindowAttribute(..., DWMWA_CLOAKED=14)`로 숨겨진 UWP 백그라운드 프레임 및 다른 가상 데스크톱 창 제외 | done | `list-windows` 클로킹 UWP 제외 실측, `test_win_uia.py` |
| **Per-Monitor V2 DPI 인식** | `SetProcessDpiAwarenessContext(-4)`로 UIA · Win32 · GDI 캡처 · `SendInput` 좌표를 물리 픽셀로 통일; 스크린샷에 `origin` + `scale_factor` 포함 | done | `win_uia.py`, `win_system.py`, `test_win_overlay.py` 멀티모니터/고DPI 테스트 |
| **`KEYEVENTF_UNICODE` 한글 IME 안전 입력** | `SendInput` `KEYEVENTF_UNICODE`로 UTF-16 코드 유닛 직접 전송(개행은 `VK_RETURN`) — 활성 IME(한/영) 상태와 무관하게 한글·영문·특수문자 정확 입력 | done | Win11 Notepad `"Hello CUOP 한글 테스트!"` · Claude/Codex 한글+영문 문서 작성 E2E 실측, `test_win_actions.py` |
| **Win32 `WM_COPYDATA` + GDI+ HUD 오버레이** | `HWND_MESSAGE` 메시지 전용 창 `WM_COPYDATA` IPC + 4개 클릭 투과(`WS_EX_TRANSPARENT | WS_EX_LAYERED`) GDI+ 윈도우(가상 커서 · 하이라이트 · 클릭 파문 · 진행 배너), 기본 `WDA_EXCLUDEFROMCAPTURE`(`0x11`)로 스크린샷 오염 방지(`CUOP_OVERLAY_RECORD=1` 시 `WDA_NONE`), `Local\<class_name>` 뮤텍스 및 `try/finally` 리소스 정리 | done | `src/cuop/overlay/windows.py`, `test_win_overlay.py` (20 tests + 라이브 `GetWindowDisplayAffinity` 검증) |
| **Windows 앱 프로필 9종** | `winword.exe`, `excel.exe`, `powerpnt.exe`, `notepad.exe`, `calculatorapp.exe`, `explorer.exe`, `msedge.exe`, `chrome.exe`, `code.exe` — 한/영 랜드마크 · 핀 고정 · 노이즈 제외, 대소문자 무관 `.exe` 매칭 | done | `src/cuop/desktop/profiles.py`, `test_win_profiles.py` (35 tests) |
| **`cuop-windows` 번들 스킬** | UIA 패턴(headless vs `--headed`), UWP/Win11 Notepad, Taskbar/Tray surface, 한글 IME, `CUOP_ALLOW_APPS`, HUD, Office/Chromium/파일 대화상자 가이드 (`cuop skills get platform` 자동 연결) | done | `src/cuop/skills/cuop-windows/SKILL.md`, `test_win_profiles.py`, CLI 실측 |
| **호스트 앱 보호 · 화이트리스트 · 위험 단축키 차단** | 부모 프로세스 트리 추적으로 에이전트 실행 터미널/호스트 앱(`Paseo.exe` 등) 조작 차단(`POLICY_DENIED: host_app`), `CUOP_ALLOW_APPS` 앱·캡처 격리, `alt+f4`/`win+l`/`ctrl+alt+delete` 차단 | done | `win_actions.py`, CLI 정책 실측, `test_win_actions.py` |

---

## 10. 알려진 플랫폼 차이 (macOS vs Windows)

1. **OS 권한 모델 (`permissions`)**: macOS는 손쉬운 사용(Accessibility) 및 화면 기록(Screen Recording) 권한 승인이 필요하지만, Windows는 별도 OS 접근성 권한 없이 즉시 동작하며 `cuop permissions`가 항상 `granted`를 반환한다. `permissions --request` / `--guide`는 양 플랫폼 모두 OS 설정 창을 자동 실행하지 않고 `PLATFORM_NOT_SUPPORTED`를 반환한다.
2. **UIPI (관리자 권한 앱 격리)**: Windows UIPI(User Interface Privilege Isolation) 정책에 따라 일반 권한으로 실행된 CUOP 프로세스는 관리자 권한(Elevated)으로 실행된 앱에 `SendInput`이나 UIA 쓰기 액션을 보낼 수 없다(`ACTION_FAILED` / access denied).
3. **Headless `right-click` 및 `type` 제약**:
   - macOS AX는 `AXShowMenu`로 컨텍스트 메뉴를 headless로 열 수 있으나, Windows UIA에는 범용 컨텍스트 메뉴 패턴이 없어 `right-click`은 `--headed`가 필요하다.
   - macOS AX는 `AXSelectedText`로 캐럿 위치 삽입이 가능하나, Windows UIA `ValuePattern`은 전체 값 치환만 지원한다. 비어 있지 않은 필드에 이어 쓰려면 `--headed type`(`KEYEVENTF_UNICODE`)을, 전체 교체는 `set-value`를 사용한다.
4. **알림 명령 (`*-notification*`)**: macOS는 NotificationCenter AX 트리를 직접 읽고, Windows는 `Win+N`으로 알림 센터를 토글하거나 떠 있는 토스트 창을 UIA로 탐색한다(`win_system.py`). Windows 빌드·로캘에 따라 알림 센터 내부 UIA 구조가 달라질 수 있으며, 사용자 알림 삭제 실측은 안전상 생략했다.
5. **Surface 체계**: Windows에는 macOS의 `AXSheet`/`AXPopover`에 대응하는 전용 창 subrole이 없으며, 모달 대화상자는 `alert`로 분류된다. 작업 표시줄(`Shell_TrayWnd`)과 시스템 트레이(`TrayNotifyWnd`)는 각각 `--surface dock`(별칭 `taskbar`)과 `--surface menu-bar-extras`(별칭 `system-tray`)로 관찰한다. `start-menu`는 별도 surface로 노출하지 않는다.
6. **단축키 및 앱 식별자**: 주 보조 키는 `cmd`가 아니라 `ctrl`이며, 위험 단축키 목록은 `alt+f4` · `win+l` · `ctrl+alt+delete`이다. `CUOP_ALLOW_APPS`에는 macOS 번들 ID 대신 소문자 실행 파일명(`calculatorapp.exe,notepad.exe`)을 지정한다.
7. **가상 데스크톱**: 다른 가상 데스크톱의 창은 `DWMWA_CLOAKED`로 판별되어 `list-windows` 및 스냅샷 대상에서 제외된다.

---

## 11. Windows 실측 프로브 및 에이전트 E2E 요약

### 설치 앱 전수 UIA 커버리지 (`benchmarks/windows_coverage.py` → [`docs/benchmarks/windows-coverage.md`](../benchmarks/windows-coverage.md))
macOS `benchmarks/coverage.py`와 동일한 엄격 기준(`strict_named >= 5` 또는 완전 비-스켈레톤 창 전체 이름 있음 + `text_tokens < shot_tokens`)으로 Windows 11 설치 앱 207개 중 안전 제외 135개를 뺀 **72개 GUI 앱**을 전수 프로브:
- **엄격 기준 쓸 만함**: **56 / 72 (77.8%)** *(실제 창 열린 70개 기준 **80.0%**, 1x DPI 소형 창 토큰 역전 2종 제외 UIA 노출 기준 **58/72 = 80.6%**)*
- **유형별**: Office(MS + 한컴) **16/16 (100.0%)** · Win32/Qt/Tk **13/16 (81.2%)** · UWP/WinUI **20/28 (71.4%)** · Electron/Chromium/WebView2 **7/12 (58.3%)**
- **성능 · 효율**: 스냅샷 지연 **p50 `91.9 ms` / p95 `471.1 ms`**, 텍스트 토큰 **중앙값 `303.5 tok`** (스크린샷 대비 중앙값 **`0.370x`**, −63.0% 절감), 잔류 창 0건

### UIA 앱 프로브 (`benchmarks/windows_probe.py --include-office`)
- 결과: **8/9 앱 성공, 1건 건너뜀**(Edge 미실행, 읽기 전용 정책), **0 errors** · 중앙값 **166.8 ms** · 평균 **456.1 text tokens**

| 대상 앱 | 표면/실행 파일 | 노드 | Refs (이름 있음) | 지연 (ms) | 텍스트 토큰 | 스크린샷 대비 |
|---|---|---:|---:|---:|---:|---:|
| Explorer (Taskbar) | `dock` (read-only) | 25 | 17 (17) | 211.8 | 278 | — |
| Explorer (Tray) | `menu-bar-extras` (read-only) | 1 | 1 (0) | 21.2 | 7 | — |
| Calculator | `calculatorapp.exe` | 54 | 38 (38) | 75.4 | 560 | 1.10x |
| Notepad (Win11) | `notepad.exe` | 50 | 27 (25) | 78.5 | 521 | **0.396x** (vs 1,315) |
| Paint | `mspaint.exe` | 170 | 113 (109) | 151.8 | 520 | **0.339x** (vs 1,533) |
| Microsoft Word | `winword.exe` | 166 | 127 (124) | 945.2 | 590 | **0.385x** (vs 1,533) |
| Microsoft Excel | `excel.exe` | 1,111 | 1,066 (1,062) | 876.6 | 624 | **0.407x** (vs 1,533) |
| Microsoft PowerPoint | `powerpnt.exe` | 163 | 129 (128) | 181.7 | 549 | **0.358x** (vs 1,533) |

### 에이전트 E2E 스모크 (`benchmarks/windows_smoke_agents.py`)
`uv run cuop mcp --format text --toolset core` 연결, 셸/파일/웹 도구 차단 및 `CUOP_ALLOW_APPS` 격리 환경에서 **4/4 PASS (`valid=ok`, 0 violations)**:

| 에이전트 | 모델 | 시나리오 | 점수 | 소요 시간 | 턴 / 도구 | 비용 |
|---|---|---|---:|---:|---:|---:|
| Claude Code (`2.1.358`) | `claude-sonnet-5-6` | Calculator (`125 * 8 + 47 = 1047`) | **3/3** | 8.3s | 3 / 2 | $0.0402 |
| Codex CLI (`0.180.0`) | `gpt-6.2-sol` | Calculator (`125 * 8 + 47 = 1047`) | **3/3** | 12.7s | 1 / 2 | $0.0356 |
| Claude Code (`2.1.358`) | `claude-sonnet-5-6` | Notepad (한/영 구조화 작성 + `ctrl+s`) | **5/5** | 11.8s | 3 / 2 | $0.0347 |
| Codex CLI (`0.180.0`) | `gpt-6.2-sol` | Notepad (한/영 구조화 작성 + `ctrl+s`) | **5/5** | 25.1s | 1 / 3 | $0.0209 |

### 실무 멀티앱 벤치마크 (`benchmarks/windows_compare.py` → [`docs/benchmarks/windows-results.md`](../benchmarks/windows-results.md))
macOS S3/S4 실무 시나리오를 Windows로 이식해 `uv run cuop mcp --format text --toolset core`(격리 `CUOP_HOME` · `CUOP_ALLOW_APPS` · 셸/파일/웹 도구 차단)로 측정 — **4/4 첫 시도 6/6 만점 (`valid=ok`, 0 violations)**:

| 시나리오 | 에이전트 | 모델 | 점수 | 소요 시간 | 도구 호출 | 비용 |
|---|---|---|---:|---:|---:|---:|
| **W1** (브라우저 그룹웨어 + KTX `<canvas>` 좌석 `5A`/`6A`) | Claude Code | `claude-sonnet-5-6` | **6/6** | 77.8s | 25 | $0.1892 |
| **W1** (브라우저 그룹웨어 + KTX `<canvas>` 좌석 `5A`/`6A`) | Codex CLI | `gpt-6.2-sol` | **6/6** | 86.6s | 23 | $0.0865 |
| **W2** (Microsoft Excel 수식 + Notepad 한/영 경비정산 보고서) | Claude Code | `claude-sonnet-5-6` | **6/6** | 35.6s | 8 | $0.0952 |
| **W2** (Microsoft Excel 수식 + Notepad 한/영 경비정산 보고서) | Codex CLI | `gpt-6.2-sol` | **6/6** | 53.8s | 7 | $0.0412 |
