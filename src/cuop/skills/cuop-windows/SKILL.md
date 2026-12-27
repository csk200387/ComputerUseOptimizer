---
name: cuop-windows
description: >
  Windows specifics for cuop: UIA patterns, headed vs headless mode, Store/UWP apps, surfaces, IME Unicode typing,
  allow-lists, HUD overlay, keys, file dialogs, coordinates and elevated apps.
---

# cuop on Windows

- **Permissions and UIPI.** No OS accessibility permission is required (`cuop permissions` always reports `granted`).
  Windows still blocks a normal process from controlling an elevated (Administrator) app via UIPI. If actions on one
  app fail while others work, ask the user; do not retry.
- **UIA patterns (headless default vs `--headed`).** Headless actions invoke UI Automation patterns directly (`Invoke`,
  `Value`, `Toggle`, `ExpandCollapse`, `SelectionItem`, `RangeValue`, `Scroll`, `ScrollItem`, `Window`,
  `LegacyIAccessible`) without moving the cursor or stealing focus. Pass `--headed` (MCP: `headed: true`) when an app
  needs foreground focus or physical Win32 `SendInput` (double/triple-click, `right-click`, `hover`, `drag`, `mouse-*`,
  or controls that ignore headless semantic updates).
- **App names and `CUOP_ALLOW_APPS`.** `--app` accepts display names or executables (`notepad`, `notepad.exe`,
  `Calculator`, `calc`). `CUOP_ALLOW_APPS` takes comma-separated lowercase executable names (stems also match):
  `CUOP_ALLOW_APPS="notepad.exe,calculatorapp.exe,excel.exe"`.
- **Store/UWP apps and Win11 Notepad.** UWP apps hosted inside `ApplicationFrameHost.exe` (such as Calculator and
  Settings) resolve transparently to their real executable (`calculatorapp.exe`, not `ApplicationFrameHost.exe`).
  - **Calculator (`calculatorapp.exe`).** `launch calc` attaches to `calculatorapp.exe`. Keypad buttons (`NumberPad`,
    `StandardOperators`, `equalButton`, `clearButton`) work headless; batch multi-button calculations in one
    `desktop_run` and read `CalculatorResults` from the diff (omit `-i` so static display text is kept).
  - **Win11 Notepad (`notepad.exe`).** Tabbed WinUI 3 editor (`Document`/`Edit`): `set-value` replaces the whole body
    headless; use `--headed type` to insert/append into existing text.
- **Surfaces.** `--surface dock` reads the Windows taskbar (`Shell_TrayWnd`) and `--surface menu-bar-extras` reads
  the notification area / system tray (`TrayNotifyWnd`), both hosted by `explorer.exe` (`open-system-surface` also
  accepts `taskbar` and `system-tray`). Many modern Windows apps use a ribbon or toolbar instead of a classic menu bar;
  if `--surface menubar` is empty, act on controls in the window tree. `right-click` needs `--headed` because UIA has
  no generic "show context menu" pattern.
- **Keys and dangerous shortcuts.** Modifiers are `ctrl`, `alt`, `shift` and `win`; the primary shortcut modifier is
  `ctrl` (`ctrl+s`, `ctrl+a`, `ctrl+c`, `ctrl+v`), not `cmd`. `alt+f4`, `win+l` and `ctrl+alt+delete` are refused
  without `--force`; use `close-app` to quit an app safely.
- **Korean IME and Unicode typing.** `set-value` replaces a field's full value headless via `ValuePattern`. Headless
  `type` cannot insert at the caret of a non-empty field; use `set-value`, or `type` with `--headed`. Headed typing
  sends `KEYEVENTF_UNICODE` events via `SendInput`, so Korean and other non-ASCII text does not depend on the active
  IME mode.
- **Chromium and Electron (`chrome.exe`, `msedge.exe`, `code.exe`).** Querying UIA activates web accessibility
  automatically. Cold renderers/tabs can take a moment: if the `Document` tree is thin, wait briefly and snapshot again.
  Use headed `press ctrl+l` to jump to the browser address bar.
- **Microsoft Office (`winword.exe`, `excel.exe`, `powerpnt.exe`).** Ribbon buttons work headless; body/cell/slide
  typing works best with `--headed` and `ctrl` shortcuts. In Excel use Name Box (`이름 상자` / `Name Box`) + `return`
  to jump to a cell and take one screenshot if an evaluated formula value is not exposed; in PowerPoint focus the slide
  editor, press `tab` to select a placeholder, type headed, and press `escape` twice to commit.
- **Open/Save dialogs.** Type the path instead of browsing, all headed: `press alt+n` (File name box),
  `type --app A "C:\full\path.txt"`, `press return`.
- **Visual HUD overlay (`CUOP_OVERLAY=1`).** Set `CUOP_OVERLAY=1`, run `cuop cursor-overlay enable`, or start a session
  with `cuop session start --cursor` to display the click-through Windows HUD (IPC via message-only window
  `WM_COPYDATA`). Set `CUOP_OVERLAY=0` in automated benchmarks or headless CI.
- **Coordinates and Window IDs.** Coordinates are Per-Monitor V2 DPI-aware physical pixels from the top-left of the
  primary monitor (monitors to the left or above have negative values); a screenshot's `origin` and `scale_factor` map
  image pixels to screen coordinates. Window IDs are `w-<HWND>` and remain valid for the window's life (`list-windows`).
  Windows on another virtual desktop are cloaked and omitted; ask the user to switch desktops.
