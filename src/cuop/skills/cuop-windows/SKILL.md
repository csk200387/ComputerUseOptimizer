---
name: cuop-windows
description: >
  Windows specifics for cuop: app names, keys, headed mode, surfaces, file dialogs, coordinates and elevated apps.
---

# cuop on Windows

- **Permissions.** None to grant: `cuop permissions` always reports `granted`. Windows still blocks a normal process
  from controlling an app that runs as administrator. If actions on one app fail while others work, ask the user; do
  not retry.
- **App names.** `--app` takes the display name or the executable (`notepad`, `notepad.exe`). `CUOP_ALLOW_APPS` takes
  lowercase executable names: `CUOP_ALLOW_APPS="notepad.exe,excel.exe"`. Store apps (Calculator, Settings) go by
  their own executable, not `ApplicationFrameHost.exe`.
- **Keys.** Use `ctrl`, `alt`, `shift` and `win`; the main shortcut modifier is `ctrl` (`ctrl+s`, `ctrl+a`), not `cmd`.
  `alt+f4`, `win+l` and `ctrl+alt+delete` are refused without `--force`; use `close-app` to quit an app.
- **Text.** `set-value` replaces the whole value without touching focus. Headless `type` cannot insert at the caret of
  a field that already has text: use `set-value`, or `type` with `--headed`. Headed typing sends Unicode, so Korean
  text does not depend on the IME mode.
- **Context menus.** `right-click` needs `--headed`: UI Automation has no "show menu" action.
- **Surfaces.** `--surface dock` is the taskbar and `--surface menu-bar-extras` the notification area. Many apps have a
  ribbon or toolbar instead of a menu bar; if `--surface menubar` is empty, use the window tree.
- **Open/Save dialogs.** Type the location instead of browsing, all headed: `press alt+n` (File name box),
  `type --app A "C:\full\path.txt"`, `press return`.
- **Coordinates** are physical pixels from the top left of the primary monitor, whatever the display scaling. Monitors
  to the left or above have negative values. A screenshot's `origin` and `scale_factor` convert its pixels to these.
- **Window ids** are `w-<HWND>` and stay valid for the window's life (`list-windows`). Windows on another virtual
  desktop are not listed; ask the user to switch.
