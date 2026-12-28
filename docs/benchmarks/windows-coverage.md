# Windows 설치 앱 UIA 커버리지 측정 리포트

> Windows 11 실기 환경(`10.0.26300`, `ko-KR`, `2560×1440` · `1.0x` DPI)에 설치된 전체 Start Menu / UWP / Win32 / Office / Electron 애플리케이션을 macOS [`benchmarks/coverage.py`](../../benchmarks/coverage.py)(`95/103 = 92.2%`)와 **동일한 엄격 분류 기준**으로 전수 프로브한 결과입니다.

---

## 1. 한눈에 보는 핵심 결과

| 지표 | Windows 11 (본 측정) | macOS (참고: `coverage.py`) |
|---|---:|---:|
| **탐색된 전체 앱 (분모)** | **207개** (`Get-StartApps` + `.lnk` 중복 제거) | 112개 (`/Applications` 등) |
| **안전 제외 (Skip-list)** | **135개** (제거기·쉘·호스트·UAC/관리도구·게임 등) | 9개 (`LSBackgroundOnly`·설치기 등) |
| **측정 대상 GUI 앱** | **72개** | 103개 |
| **엄격 기준 쓸 만함 (`strict usable`)** | **56 / 72 (77.8%)** *(전체 대비 27.1%)* | **95 / 103 (92.2%)** |
| **느슨한 기준 쓸 만함 (`loose usable`)** | **56 / 72 (77.8%)** | 95 / 103 (92.2%) |
| **실제 창이 열린 앱 기준 (`running_no_visible_window` 2종 제외)** | **56 / 70 (80.0%)** | — |
| **UIA 트리 노출 기준 (1x DPI 소형 창 토큰 예외 포함)** | **58 / 72 (80.6%)** *(창 열린 앱 58/70 = **82.9%**)* | — |
| **스냅샷 지연 (p50 / p95 / 평균)** | **`91.9 ms` / `471.1 ms` / `153.2 ms`** | — |
| **CUOP 텍스트 토큰 (usable p50 / p95 / 평균)** | **`303.5` / `725.5` / `371.8` tok** | — |
| **스크린샷 대비 토큰 비율 (중앙값 / 평균)** | **`0.370x` (−63.0%) / `0.381x` (−61.9%)** *(평균 `1,130.9` tok 대비)* | — |
| **이름 있는 조작 가능 요소 비율 (usable 평균)** | **`91.3%`** (관찰 노드 총 `5,778`, ref 총 `3,781`) | — |

- **오피스 생태계 100% (`16/16`)**: Microsoft Office 11종(Word · Excel · PowerPoint · Access · OneNote · Outlook classic · Spreadsheet Compare 등)과 **한컴오피스 2024 5종(한글 · 한셀 · 한쇼 · 한워드 · 한PDF)** 전수 `usable`.
- **무결성 · 안전성 검증**: 전수 프로브(72개 앱) 완료 후 잔류 실행 창 **0건**(`Paseo` 호스트 창만 유지), `GetCursorInfo` 시스템 커서 정상(`flags=1`), 실행 중이던 사용자 앱(NVIDIA App · WD Discovery) 무손상 읽기 전용 유지. *(카카오톡 · 팟플레이어는 사용자 명시 승인 하에 종료·재시작 후 읽기 전용 `snapshot`으로 재측정했으며 개인 텍스트는 일절 기록하지 않음.)*

---

## 2. 측정 방법론 및 기준 (`benchmarks/coverage.py` 동일)

- **하네스**: [`benchmarks/windows_coverage.py`](../../benchmarks/windows_coverage.py) (`uv run python -u benchmarks/windows_coverage.py --out-dir logs/windows-coverage`)
- **탐색**: PowerShell `Get-StartApps`를 기준으로 Start Menu `.lnk` 대상 경로/인자 해석 및 `Get-AppxPackage` 설치 경로를 병합하고, KnownFolder GUID 확장 후 동일 `AppID` 및 `(target_path, args)` 기준으로 중복 제거.
- **엄격 쓸 만함 (`strict usable`)**:
  1. `C.snapshot(ctx, window_id=..., timeout_ms=6000)` 성공
  2. 에이전트가 실제로 받는 압축 텍스트에 이름이 표시된 조작 가능 ref (`strict_named`, 목록 행/칸은 2단계 이내 자식 `text`/`heading` 이름 상속을 가장 가까운 조작 가능 조상 1곳에만 인정) **≥ 5개** *(또는 `skeleton` 없이 창 전체를 완전히 수신했고 표시된 조작 가능 ref가 모두 이름 있는 경우 5개 미만도 인정)*
  3. **`text_tokens < shot_tokens`**: `tiktoken o200k_base` 텍스트 토큰이 동일 창의 비전 스크린샷 토큰(`1568px` 장변 · `1.15MP` 상한 축소 후 `w·h/750`)보다 작음
- **느슨한 기준 (`loose usable`)**: 전체 refmap 기준 `textbox`/`scrollarea` 이름 예외 허용 + `text_tokens < shot_tokens`.
- **안전 및 격리 불변식**:
  - 읽기 전용 관찰(`snapshot` 전용, 클릭·타이핑·단축키 일절 없음), 앱마다 임시 `CUOP_HOME` 격리 및 `CUOP_OVERLAY=0`, 앱당 20초 하드 타임아웃.
  - 이미 실행 중인 사용자 앱은 절대 실행·종료하지 않음; 프로브가 새로 띄운 앱만 `before_pids`/`before_hwnds` 차분으로 해당 창(`WM_CLOSE`) 및 신규 PID만 정리(UWP `ApplicationFrameHost` 및 `explorer.exe` 보호).
  - 매 앱 완료 즉시 `logs/windows-coverage/results.jsonl` 및 `progress.log`에 `fsync` 기록(`--resume` 지원).

---

## 3. 앱 유형 및 프레임워크별 커버리지

### 3.1 대분류(App Type)별 집계

| 분류 | 대상 | Strict Usable | **Strict 비율** | Loose Usable | 스냅샷 지연 중앙값 (ms) | 텍스트 토큰 중앙값 |
|---|---:|---:|---:|---:|---:|---:|
| **Office (Microsoft & Hancom)** | 16 | 16 | **100.0%** | 16 | 202.2 | 341.0 |
| **Win32 / Native / Qt / Tk** | 16 | 13 | **81.2%** | 13 | 92.8 | 175.0 |
| **UWP / WinUI / Store** | 28 | 20 | **71.4%** | 20 | 61.6 | 308.5 |
| **Electron / Chromium / CEF / WebView2** | 12 | 7 | **58.3%** | 7 | 59.0 | 448.0 |
| **전체 합계** | **72** | **56** | **77.8%** | **56** | **91.9** | **303.5** |

### 3.2 세부 프레임워크별 집계

| 프레임워크 | 대상 | Strict Usable | 비율 | 대표 앱 |
|---|---:|---:|---:|---|
| Microsoft Office (`ms_office`) | 11 | 11 | **100.0%** | Word, Excel, PowerPoint, Access, OneNote, Outlook (classic), Spreadsheet Compare |
| 한컴오피스 2024 (`hancom_office`) | 5 | 5 | **100.0%** | 한글 2024, 한셀 2024, 한쇼 2024, 한워드 2024, 한PDF 2024 |
| Win32 Tcl/Tk (`win32_tk`) | 4 | 4 | **100.0%** | Git GUI, IDLE (Python 3.10 / 3.11 / 3.12) |
| Win32 Qt (`win32_qt`) | 3 | 3 | **100.0%** | Nsight Compute, Nsight Systems, 카카오톡 |
| Chromium Browser (`chromium_browser`) | 1 | 1 | **100.0%** | Microsoft Edge |
| Electron (`electron`) | 5 | 4 | **80.0%** | Discord, Slack, Comfy Desktop, Alt *(미측정 1: 실행 중 트레이 WD Discovery)* |
| UWP / WinUI (`uwp_winui`) | 28 | 20 | **71.4%** | 메모장, 그림판, 설정, 시계, 날씨, 스토어, 미디어 플레이어, Windows 보안 등 |
| Win32 Native (`win32_native`) | 9 | 6 | **66.7%** | 파일 탐색기, 제어판, 문자표, 시스템 정보, 반디집, WMP Legacy |
| CEF / Chromium (`cef_chromium`) | 3 | 1 | **33.3%** | Spotify *(미측정 1: 실행 중 트레이 NVIDIA App · 창 없음 1: Myth.Cool)* |
| WebView2 MSIX (`webview2_msix`) | 3 | 1 | **33.3%** | Microsoft Clipchamp *(로그인 셸 2: Microsoft Teams, Outlook 신규)* |

---

## 4. 지연 시간 및 토큰 백분위수

| 지표 | p50 (중앙값) | p95 | 평균 | 비고 |
|---|---:|---:|---:|---|
| **스냅샷 지연 (`snapshot_ms`)** | **`91.9 ms`** | `471.1 ms` | `153.2 ms` | 창이 열린 67개 앱 기준 (`100 ms` 미만 비중 과반) |
| **CUOP 텍스트 토큰 (`usable`)** | **`303.5 tok`** | `725.5 tok` | `371.8 tok` | `tiktoken o200k_base`, 56개 usable 앱 기준 |
| **스크린샷 환산 토큰 (`usable`)** | — | — | `1,130.9 tok` | 물리 픽셀 기준 (`1568px` / `1.15MP` cap) |
| **텍스트 / 스크린샷 비율 (`usable`)** | **`0.370x`** | — | **`0.381x`** | 단일 스크린샷 대비 **−61.9% ~ −63.0% 토큰 절감** |

---

## 5. 비통과(Non-Usable) 16개 앱 원인 분석

| 실패 버킷 | 건수 | 해당 앱 | 원인 및 기술 해석 |
|---|---:|---|---|
| **`insufficient_named_refs`** | 5 | Microsoft Teams, Outlook (신규), Family, 개발자 홈, 팟플레이어 (재생 전용) | **WebView2 로그인 셸(4종)**: 미로그인 상태에서 창 프레임 버튼 4개만 노출(`4/4` named, 5개 미만). **팟플레이어 재생 전용**: 커스텀 스킨 UI가 이름 없는 `group`(20)·`list`(1)·`textbox`(1)만 노출해 이름 있는 컨트롤 0개. |
| **`empty_or_opaque_tree`** | 4 | Calendar, Files, People (`M365Companions`), 팟플레이어 64 비트 | **M365 동반 앱 3종**: 회사/학교 계정 로그인 전 빈 WebView2 컨테이너(노드 1개)만 노출. **팟플레이어**: Direct3D/커스텀 스킨 드로잉으로 창(1)+이름 없는 `group`(10)만 노출(조작 가능 ref 0개) → **Partial Vision 폴백 대상**. |
| **`no_window`** | 3 | OneNote(으)로 보내기, 휴대폰과 연결, Myth.Cool | 백그라운드 트레이/프린터 도우미(`ONENOTEM.EXE`) 또는 계정 연동 대기 백그라운드 호스트로 단독 최상위 창이 열리지 않음. |
| **`running_no_visible_window`** | 2 | NVIDIA App, WD Discovery | **안전 정책(읽기 전용)**: 테스트 전부터 사용자 세션 트레이에서 백그라운드 실행 중이며 열린 창이 없어, 기존 사용자 앱을 조작·재실행하지 않는 안전 불변식에 따라 미측정 처리. |
| **`token_heavy`** | 2 | **계산기**, **캡처 도구** | **1.0x DPI 소형 창 역전**: 두 앱 모두 UIA 트리는 **100% 정상**(계산기 `38/38` named · `76.6 ms`, 캡처 도구 `12/12` named · `53.3 ms`). 단, macOS `2x` Retina와 달리 Windows `1.0x` 모니터에서는 소형 창(`502×761`, `516×239`)의 스크린샷 토큰(`509`, `164`)이 작아 `text < shot` 엄격 부등식만 미충족(`1.09x`, `1.62x`). `1.5x–2.0x` HiDPI 환경에서는 즉시 통과. |

> **macOS(`92.2%`)와의 차이 요약**: macOS는 `2x` Retina 디스플레이로 소형 앱(`Calculator` 등)도 스크린샷 토큰이 ~1,500 tok으로 계산되어 `token_heavy` 탈락이 거의 없고, 서드파티 앱 상당수가 네이티브 AppKit/Catalyst인 반면, Windows 실기 환경에는 **트레이 상주 앱(2종)**, **미로그인 M365/WebView2 앱(7종)**, **커스텀 스킨 Win32 앱(2종)**, **`1.0x` DPI 소형 창(2종)**이 혼재합니다. 실제 창이 열리고 UIA가 노출되는 앱 기준으로는 **58/70 (82.9%)**, Microsoft/한컴 Office는 **16/16 (100.0%)**에 달합니다.

---

## 6. 전체 앱별 측정표 (72개 측정 대상)

| 앱 | 분류 | 엄격 | 느슨 | 노드 | Refs | 이름 Ref (엄격/느슨) | 지연 (ms) | 텍스트 tok | 스크린샷 tok | 비율 | 창 크기 (px) | 비고 |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| Access | office | usable | usable | 49 | 33 | 30/30 | 239.2 | 495 | 1533 | 0.32 | 2576x1408 | |
| Alt | electron_chromium | usable | usable | 118 | 78 | 29/70 | 91.9 | 482 | 1533 | 0.31 | 2592x1416 | skeleton |
| Comfy Desktop | electron_chromium | usable | usable | 43 | 14 | 14/14 | 56.1 | 378 | 1533 | 0.25 | 1280x900 | |
| Discord | electron_chromium | usable | usable | 289 | 174 | 29/120 | 198.5 | 648 | 1533 | 0.42 | 2054x1139 | skeleton |
| Dolby Access | uwp | usable | usable | 24 | 7 | 7/7 | 55.9 | 202 | 1491 | 0.14 | 1382x809 | |
| Excel | office | usable | usable | 1158 | 1066 | 32/1062 | 897.0 | 619 | 1533 | 0.40 | 1920x1023 | skeleton |
| Git GUI | win32 | usable | usable | 17 | 7 | 6/6 | 47.8 | 100 | 183 | 0.55 | 509x269 | |
| IDLE (Python 3.10 64-bit) | win32 | usable | usable | 24 | 12 | 11/11 | 102.9 | 167 | 691 | 0.24 | 717x723 | |
| IDLE (Python 3.11 64-bit) | win32 | usable | usable | 24 | 12 | 11/11 | 115.5 | 168 | 691 | 0.24 | 717x723 | |
| IDLE (Python 3.12 64-bit) | win32 | usable | usable | 24 | 12 | 11/11 | 92.8 | 162 | 691 | 0.23 | 717x723 | |
| Microsoft Clipchamp | electron_chromium | usable | usable | 18 | 8 | 7/7 | 58.1 | 159 | 1533 | 0.10 | 1920x1080 | |
| Microsoft Edge | electron_chromium | usable | usable | 163 | 21 | 20/21 | 66.9 | 381 | 1533 | 0.25 | 2576x1408 | |
| Microsoft Store | uwp | usable | usable | 168 | 69 | 30/65 | 243.2 | 601 | 1533 | 0.39 | 1703x1113 | skeleton |
| Microsoft To Do | uwp | usable | usable | 24 | 4 | 4/4 | 49.7 | 247 | 678 | 0.36 | 976x521 | |
| Microsoft 뉴스 | uwp | usable | usable | 15 | 4 | 4/4 | 45.4 | 124 | 345 | 0.36 | 496x521 | |
| Nsight Compute 2025.1.0 | win32 | usable | usable | 10 | 10 | 5/6 | 36.0 | 97 | 156 | 0.62 | 408x286 | |
| Nsight Systems 2024.6.2 | win32 | usable | usable | 10 | 10 | 5/6 | 35.4 | 99 | 156 | 0.64 | 408x286 | |
| NVIDIA Control Panel | uwp | usable | usable | 127 | 59 | 30/57 | 256.8 | 547 | 1533 | 0.36 | 1313x921 | skeleton |
| Office용 원격 분석 로그 | office | usable | usable | 498 | 453 | 32/449 | 481.5 | 644 | 1533 | 0.42 | 1920x1023 | skeleton |
| OneNote | office | usable | usable | 82 | 44 | 43/43 | 141.3 | 660 | 1533 | 0.43 | 2576x1408 | |
| Outlook (classic) | office | usable | usable | 17 | 8 | 7/7 | 262.4 | 218 | 390 | 0.56 | 516x567 | |
| Power Automate | uwp | usable | usable | 9 | 3 | 3/3 | 67.7 | 71 | 332 | 0.21 | 482x516 | |
| PowerPoint | office | usable | usable | 164 | 130 | 30/129 | 206.4 | 552 | 1533 | 0.36 | 1567x925 | skeleton |
| Realtek Audio Console | uwp | usable | usable | 28 | 9 | 7/7 | 51.8 | 209 | 1526 | 0.14 | 1216x941 | |
| Slack | electron_chromium | usable | usable | 33 | 13 | 11/9 | 59.0 | 448 | 1367 | 0.33 | 1216x843 | |
| Spotify | electron_chromium | usable | usable | 794 | 461 | 29/388 | 447.0 | 727 | 1376 | 0.53 | 1284x804 | skeleton |
| Spreadsheet Compare | office | usable | usable | 138 | 84 | 29/81 | 498.6 | 588 | 689 | 0.85 | 1052x491 | skeleton |
| Sticky Notes (new) | office | usable | usable | 22 | 11 | 10/10 | 56.4 | 214 | 438 | 0.49 | 376x874 | |
| Windows Media Player Legacy | win32 | usable | usable | 21 | 11 | 7/8 | 213.6 | 309 | 483 | 0.64 | 606x598 | |
| Windows 녹음기 | uwp | usable | usable | 15 | 4 | 4/4 | 48.8 | 149 | 345 | 0.43 | 496x521 | |
| Windows 보안 | uwp | usable | usable | 92 | 31 | 31/31 | 97.4 | 806 | 1526 | 0.53 | 1216x941 | |
| Word | office | usable | usable | 190 | 127 | 28/124 | 1118.6 | 593 | 1533 | 0.39 | 1920x1023 | skeleton |
| 그림판 | uwp | usable | usable | 170 | 113 | 30/109 | 171.4 | 520 | 1533 | 0.34 | 1920x1020 | skeleton |
| 날씨 | uwp | usable | usable | 52 | 22 | 21/21 | 108.7 | 370 | 1526 | 0.24 | 1216x941 | |
| 도움말 | uwp | usable | usable | 21 | 9 | 7/7 | 61.6 | 169 | 1533 | 0.11 | 1920x1023 | |
| 메모장 | uwp | usable | usable | 52 | 28 | 26/26 | 81.9 | 545 | 1315 | 0.41 | 1269x777 | |
| 문자표 | win32 | usable | usable | 27 | 17 | 15/15 | 59.8 | 244 | 286 | 0.85 | 491x437 | |
| 미디어 플레이어 | uwp | usable | usable | 73 | 52 | 50/50 | 183.7 | 828 | 1533 | 0.54 | 1677x941 | |
| 반디집 | win32 | usable | usable | 15 | 12 | 11/11 | 38.9 | 175 | 1476 | 0.12 | 1230x900 | |
| 비즈니스용 Skype | office | usable | usable | 32 | 16 | 14/13 | 65.6 | 287 | 386 | 0.74 | 402x721 | |
| 비즈니스용 Skype 기록 관리자 | office | usable | usable | 29 | 23 | 21/21 | 69.6 | 298 | 457 | 0.65 | 811x423 | |
| 사진 | uwp | usable | usable | 13 | 8 | 7/7 | 52.9 | 110 | 1533 | 0.07 | 1706x928 | |
| 설정 | uwp | usable | usable | 123 | 44 | 30/43 | 127.2 | 601 | 1533 | 0.39 | 1980x1376 | skeleton |
| 스티커 메모 | uwp | usable | usable | 15 | 4 | 4/4 | 50.1 | 150 | 345 | 0.43 | 496x521 | |
| 시계 | uwp | usable | usable | 59 | 34 | 33/33 | 94.6 | 586 | 1526 | 0.38 | 1216x941 | |
| 시스템 정보 | win32 | usable | usable | 159 | 67 | 30/65 | 442.6 | 505 | 1533 | 0.33 | 2460x1292 | skeleton |
| 제어판 | win32 | usable | usable | 63 | 44 | 43/43 | 112.0 | 725 | 1080 | 0.67 | 1074x754 | |
| 카메라 | uwp | usable | usable | 15 | 5 | 5/5 | 45.9 | 148 | 1533 | 0.10 | 2576x1408 | |
| 카카오톡 | win32 | usable | usable | 21 | 21 | 17/19 | 223.1 | 262 | 351 | 0.75 | 406x649 | |
| 파일 탐색기 | win32 | usable | usable | 123 | 83 | 28/76 | 193.5 | 672 | 1513 | 0.44 | 1297x875 | skeleton |
| 피드백 허브 | uwp | usable | usable | 54 | 18 | 17/17 | 101.3 | 447 | 1190 | 0.38 | 1168x764 | |
| 한PDF 2024 | office | usable | usable | 26 | 24 | 10/10 | 165.6 | 240 | 1533 | 0.16 | 2576x1408 | |
| 한글 2024 | office | usable | usable | 15 | 12 | 11/11 | 182.6 | 163 | 1533 | 0.11 | 2576x1408 | |
| 한셀 2024 | office | usable | usable | 23 | 20 | 15/15 | 197.9 | 384 | 1533 | 0.25 | 2576x1408 | |
| 한쇼 2024 | office | usable | usable | 12 | 9 | 7/7 | 230.2 | 281 | 1533 | 0.18 | 2576x1408 | |
| 한워드 2024 | office | usable | usable | 22 | 19 | 18/18 | 162.7 | 245 | 1533 | 0.16 | 2576x1408 | |
| Calendar | uwp | fail | fail | 1 | 1 | 0/0 | 36.7 | 14 | 434 | 0.03 | 450x724 | `empty_or_opaque_tree` (0 actionable refs) |
| Family | uwp | fail | fail | 9 | 5 | 4/4 | 47.0 | 77 | 1533 | 0.05 | 1366x1060 | `insufficient_named_refs` (4/4 chrome refs) |
| Files | uwp | fail | fail | 1 | 1 | 0/0 | 38.0 | 16 | 530 | 0.03 | 548x725 | `empty_or_opaque_tree` (0 actionable refs) |
| Microsoft Teams | electron_chromium | fail | fail | 12 | 5 | 4/4 | 52.4 | 85 | 1533 | 0.06 | 1978x1113 | `insufficient_named_refs` (4/4 chrome refs) |
| Myth.Cool | electron_chromium | fail | fail | 0 | 0 | 0/0 | — | 0 | 0 | — | — | `no_window` (timeout) |
| NVIDIA App | electron_chromium | fail | fail | 0 | 0 | 0/0 | — | 0 | 0 | — | — | `running_no_visible_window` (read-only) |
| OneNote(으)로 보내기 | win32 | fail | fail | 0 | 0 | 0/0 | — | 0 | 0 | — | — | `no_window` (tray helper) |
| Outlook | electron_chromium | fail | fail | 7 | 5 | 4/4 | 40.7 | 68 | 1533 | 0.04 | 1554x882 | `insufficient_named_refs` (4/4 chrome refs) |
| People | uwp | fail | fail | 1 | 1 | 0/0 | 38.0 | 15 | 434 | 0.04 | 450x724 | `empty_or_opaque_tree` (0 actionable refs) |
| WD Discovery | electron_chromium | fail | fail | 0 | 0 | 0/0 | — | 0 | 0 | — | — | `running_no_visible_window` (read-only) |
| 개발자 홈 | uwp | fail | fail | 17 | 6 | 4/4 | 103.6 | 156 | 332 | 0.47 | 482x516 | `insufficient_named_refs` (4/4 refs) |
| 계산기 | uwp | fail | fail | 54 | 38 | 38/38 | 76.6 | 554 | 509 | 1.09 | 502x761 | `token_heavy` (1x DPI 소형 창; UIA 100%) |
| 캡처 도구 | uwp | fail | fail | 20 | 13 | 12/12 | 53.3 | 266 | 164 | 1.62 | 516x239 | `token_heavy` (1x DPI 소형 창; UIA 100%) |
| 팟플레이어 64 비트 | win32 | fail | fail | 11 | 11 | 0/0 | 47.9 | 19 | 872 | 0.02 | 997x656 | `empty_or_opaque_tree` (커스텀 스킨 · 0 actionable) |
| 팟플레이어 64 비트 (재생 전용) | win32 | fail | fail | 23 | 2 | 0/1 | 66.9 | 35 | 385 | 0.09 | 723x399 | `insufficient_named_refs` (커스텀 스킨 · 0 named) |
| 휴대폰과 연결 | uwp | fail | fail | 0 | 0 | 0/0 | — | 0 | 0 | — | — | `no_window` (timeout) |

---

## 7. 안전 제외(Skip-List) 요약 (135개)

| 제외 버킷 | 건수 | 주요 예시 |
|---|---:|---|
| `system_admin_uac_or_overlay` | 50 | 레지스트리 편집기, 이벤트 뷰어, 작업 관리자, 디스크 정리, 원격 데스크톱, 빠른 지원, Game Bar, 내레이터, 돋보기, 화상 키보드, MSI Afterburner, HWiNFO, CPU-Z, Deskflow, OneDrive 등 |
| `game_or_drm_launcher` | 25 | Steam 및 Steam 게임 11종, Epic Games Launcher, Riot Client, League of Legends, VALORANT, Roblox, XBOX, Overwolf 등 |
| `non_gui_doc_or_url` | 24 | 웹 URL 바로가기, PDF 매뉴얼, HTML 릴리스 노트, `.ini`/`.bat`/`.ico`, `Samples` 폴더, Python `pydoc` |
| `installer_or_uninstaller` | 17 | `Uninstall*`, `팟플레이어 제거`, `한컴 자동 업데이트 2024`, `한컴 기본 설정 2024`, `Nsight Redistributable`, `LG Monitor App Installer` 등 |
| `shell_or_cli` | 16 | 명령 프롬프트(`cmd`), PowerShell, Windows 터미널, Git Bash/CMD, WSL/Ubuntu, Node.js/Python 콘솔 REPL |
| `host_or_agent_app` | 3 | Paseo (현재 실행 호스트), Visual Studio Code, ChatGPT (Codex Desktop) |

---

## 8. 재현 방법

```powershell
# 1) 안전 분류 사전 확인 (앱 미실행)
uv run python -u benchmarks/windows_coverage.py --dry-run

# 2) 단위 테스트 검증 (라이브 GUI 미실행)
uv run pytest -q tests/test_win_coverage.py

# 3) Windows 설치 앱 전수 커버리지 측정 (실시간 JSONL 체크포인트 + --resume 지원)
uv run python -u benchmarks/windows_coverage.py --out-dir logs/windows-coverage

# 4) 결과 요약표 출력
uv run python benchmarks/windows_coverage.py --out-dir logs/windows-coverage --summarize
```
