"""win_system 단위 테스트 + Windows 실기기 라운드트립 테스트."""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from cuop.collectors import win_system
from cuop.desktop.errors import CuopError

WIN32_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


@dataclass
class _FakeApp:
    pid: int
    name: str
    bundle_id: str | None = None
    policy: int = 0
    path: str | None = None
    executable: str | None = None


def _fake_png_header(w: int, h: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


# --- 플랫폼 독립 단위 테스트 ---
def test_protected_identifies_critical_windows_processes() -> None:
    for app in (
        _FakeApp(100, "explorer", "explorer.exe"),
        _FakeApp(101, "Explorer", None, path=r"C:\Windows\explorer.exe"),
        _FakeApp(102, "csrss.exe", "csrss.exe"),
        _FakeApp(103, "winlogon", "winlogon.exe"),
        _FakeApp(104, "lsass", "lsass.exe"),
        _FakeApp(105, "services", "services.exe"),
        _FakeApp(106, "smss", "smss.exe"),
        _FakeApp(107, "dwm", "dwm.exe"),
        _FakeApp(108, "System", None),
        _FakeApp(4, "anything", None),
        _FakeApp(0, "idle", None),
        _FakeApp(109, "svchost", executable="svchost.exe"),
        _FakeApp(110, "ShellExperienceHost", "shellexperiencehost.exe"),
    ):
        assert win_system.protected(app) is True, f"expected protected: {app}"

    for app in (
        _FakeApp(200, "Notepad", "notepad.exe", path=r"C:\Windows\System32\notepad.exe"),
        _FakeApp(201, "Calculator", "calculatorapp.exe"),
        _FakeApp(202, "Code", "code.exe"),
    ):
        assert win_system.protected(app) is False, f"unexpected protected: {app}"


def test_bundle_id() -> None:
    assert win_system.bundle_id(r"C:\Windows\System32\notepad.EXE") == "notepad.exe"
    assert win_system.bundle_id("CalculatorApp.exe") == "calculatorapp.exe"
    assert win_system.bundle_id("") is None


def test_png_size(tmp_path: Path) -> None:
    valid = tmp_path / "ok.png"
    valid.write_bytes(_fake_png_header(320, 240))
    assert win_system.png_size(str(valid)) == (320, 240)

    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not a png file at all 1234567890")
    assert win_system.png_size(str(bad)) == (0, 0)

    short = tmp_path / "short.png"
    short.write_bytes(b"\x89PNG\r\n\x1a\n1234")
    assert win_system.png_size(str(short)) == (0, 0)

    assert win_system.png_size(str(tmp_path / "missing.png")) == (0, 0)


def test_wait_until() -> None:
    calls = 0

    def ready() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    assert win_system.wait_until(ready, 1.0) is True
    assert calls == 2
    assert win_system.wait_until(lambda: False, 0.05) is False


def test_app_path_direct_and_not_found(tmp_path: Path) -> None:
    exe = tmp_path / "demo_tool.exe"
    exe.write_bytes(b"MZ")
    assert Path(win_system.app_path(str(exe))) == exe.resolve()

    with pytest.raises(CuopError) as exc:
        win_system.app_path("definitely_nonexistent_cuop_app_xyz_99999")
    assert exc.value.code == "APP_NOT_FOUND"


def test_instances_matches_bundle_path_and_uwp_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    calc_path = r"C:\Program Files\WindowsApps\Calc\CalculatorApp.exe"
    apps = [
        _FakeApp(9, "Notepad", "notepad.exe", policy=2, path=r"C:\Windows\System32\notepad.exe"),
        _FakeApp(10, "Notepad", "notepad.exe", policy=0, path=r"C:\Program Files\WindowsApps\Notepad\Notepad.exe"),
        _FakeApp(19, "calc", "calc.exe", policy=2, path=r"C:\Windows\System32\calc.exe"),
        _FakeApp(18, "calc", "calc.exe", policy=0, path=r"C:\Windows\System32\calc.exe"),
        _FakeApp(21, "Calculator", "calculatorapp.exe", policy=2, path=calc_path),
        _FakeApp(20, "Calculator", "calculatorapp.exe", policy=0, path=calc_path),
    ]

    class _FakeUia:
        def running_apps(self) -> list[_FakeApp]:
            return apps

    monkeypatch.setattr(win_system, "_uia", lambda: _FakeUia())

    # policy=2 런처 스텁은 건너뛰고 실제 창(policy=0) 프로세스만 고른다
    assert [a.pid for a in win_system.instances("NOTEPAD.EXE", r"C:\Windows\System32\notepad.exe")] == [10]
    # calc.exe 스텁은 bid/path 모두 무시하고 실제 windowed calculatorapp.exe만 고른다
    assert [a.pid for a in win_system.instances("calc.exe", r"C:\Windows\System32\calc.exe")] == [20]
    assert [a.pid for a in win_system.instances(None, r"c:\program files\windowsapps\notepad\NOTEPAD.EXE")] == [10]


def test_open_app_redirects_stdio_to_devnull(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    captured: dict[str, Any] = {}

    def _fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(win_system, "_require_win32", lambda: None)
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    win_system.open_app("notepad.exe", activate=False, new=True, args=["a.txt"], env={}, cwd=None)
    assert captured["cmd"] == ["notepad.exe", "a.txt"]
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert captured["kwargs"]["stdout"] is subprocess.DEVNULL
    assert captured["kwargs"]["stderr"] is subprocess.DEVNULL


def test_clipboard_write_validates_png_before_opening_clipboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = False

    def _forbid_open(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal opened
        opened = True
        raise AssertionError("clipboard must not be opened for invalid PNG")

    monkeypatch.setattr(win_system, "_open_clipboard", _forbid_open)

    bad_img = tmp_path / "not_png.bin"
    bad_img.write_bytes(b"GIF89a" + b"\x00" * 30)
    with pytest.raises(CuopError) as exc:
        win_system.clipboard_write(image=str(bad_img))
    assert exc.value.code == "INVALID_ARGS"
    assert opened is False


def test_perform_custom_finds_matching_button(monkeypatch: pytest.MonkeyPatch) -> None:
    pressed: list[tuple[Any, str]] = []
    btn: dict[str, Any] = {"role": "Button", "title": "Dismiss", "desc": "", "children": []}
    root: dict[str, Any] = {"role": "ListItem", "title": "Notice", "desc": "", "children": [btn]}

    class _FakeUia:
        def attr(self, el: dict[str, Any], name: str) -> Any:
            return {
                "AXChildren": el["children"],
                "AXRole": el["role"],
                "AXTitle": el["title"],
                "AXDescription": el["desc"],
            }.get(name)

    class _FakeActions:
        def perform(self, el: Any, action: str) -> int:
            pressed.append((el, action))
            return 0

    monkeypatch.setattr(win_system, "_uia", lambda: _FakeUia())
    monkeypatch.setattr(win_system, "_actions", lambda: _FakeActions())

    assert win_system.perform_custom(root, win_system.CLOSE_NAMES) == 0
    assert pressed == [(btn, "AXPress")]
    assert win_system.perform_custom(root, "NonExistentAction") is None


def test_press_button_delegates_non_zoom_element(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, str]] = []

    class _FakeActions:
        def perform(self, el: Any, action: str) -> int:
            calls.append((el, action))
            return 0

    monkeypatch.setattr(win_system, "_require_win32", lambda: None)
    monkeypatch.setattr(win_system, "_actions", lambda: _FakeActions())
    sentinel = object()
    assert win_system.press_button(sentinel) == 0
    assert calls == [(sentinel, "AXPress")]


def test_window_button_and_press_button_zoom_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    shown: list[tuple[int, int]] = []
    zoomed = False

    class _FakeUser32:
        def IsWindow(self, hwnd: int) -> int:
            return 1 if hwnd == 42 else 0

        def IsZoomed(self, _hwnd: int) -> int:
            return 1 if zoomed else 0

        def ShowWindow(self, hwnd: int, cmd: int) -> int:
            shown.append((hwnd, cmd))
            return 1

    def _fake_win_long(_h: int, _i: int) -> int:
        return 0x00010000

    monkeypatch.setattr(win_system, "_require_win32", lambda: None)
    monkeypatch.setattr(win_system, "_user32", _FakeUser32())
    monkeypatch.setattr(win_system, "_get_win_long", _fake_win_long)

    btn = win_system.window_button(42, "AXZoomButton")
    assert btn == ("win_zoom", 42)
    assert win_system.window_button(42, "AXCloseButton") is None

    assert win_system.press_button(btn) == 0
    assert shown[-1] == (42, 3)  # SW_MAXIMIZE

    zoomed = True
    assert win_system.press_button(btn) == 0
    assert shown[-1] == (42, 9)  # SW_RESTORE


def test_set_geometry_invalid_hwnd_and_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    swp_calls: list[tuple[int, int, int, int, int, int]] = []

    class _FakeUser32:
        def IsWindow(self, hwnd: int) -> int:
            return 1 if hwnd == 77 else 0

        def SetWindowPos(self, hwnd: int, _after: int, x: int, y: int, w: int, h: int, flags: int) -> int:
            swp_calls.append((hwnd, x, y, w, h, flags))
            return 1

    monkeypatch.setattr(win_system, "_require_win32", lambda: None)
    monkeypatch.setattr(win_system, "_user32", _FakeUser32())

    assert win_system.set_geometry(0, pos=(10, 20)) == -25205
    assert win_system.set_geometry(77, pos=(10.4, 20.6)) == 0
    assert swp_calls[-1] == (77, 10, 21, 0, 0, 0x0015)  # NOZORDER | NOACTIVATE | NOSIZE
    assert win_system.set_geometry(77, size=(800, 600)) == 0
    assert swp_calls[-1] == (77, 0, 0, 800, 600, 0x0016)  # NOZORDER | NOACTIVATE | NOMOVE


def test_terminate_enforces_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeActions:
        def guard(self, pid: int) -> None:
            raise CuopError("POLICY_DENIED", "host app", details={"kind": "host_app", "pid": pid})

    monkeypatch.setattr(win_system, "_require_win32", lambda: None)
    monkeypatch.setattr(win_system, "_actions", lambda: _FakeActions())
    with pytest.raises(CuopError) as exc:
        win_system.terminate(1234, force=True)
    assert exc.value.code == "POLICY_DENIED"


def test_open_app_zero_timeout_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(win_system, "_require_win32", lambda: None)
    with pytest.raises(CuopError) as exc:
        win_system.open_app("notepad.exe", activate=False, new=True, args=[], env={}, cwd=None, timeout=0)
    assert exc.value.code == "TIMEOUT"


# --- Windows 실기기 테스트 ---
@WIN32_ONLY
def test_live_app_path_notepad_and_aliases() -> None:
    np = win_system.app_path("notepad")
    assert Path(np).is_file()
    assert win_system.bundle_id(np) == "notepad.exe"

    calc = win_system.app_path("calculator")
    assert Path(calc).is_file()
    assert win_system.bundle_id(calc) == "calc.exe"
    assert Path(win_system.app_path("계산기")).is_file()


@WIN32_ONLY
def test_live_alive() -> None:
    assert win_system.alive(os.getpid()) is True
    assert win_system.alive(0) is False
    assert win_system.alive(99999999) is False


@WIN32_ONLY
def test_live_visible_frame() -> None:
    x, y, w, h = win_system.visible_frame()
    assert isinstance(x, float) and isinstance(y, float)
    assert w > 0 and h > 0


@WIN32_ONLY
def test_live_window_geometry_and_capture_window() -> None:
    user32 = ctypes.windll.user32
    hwnd = int(user32.FindWindowW("Shell_TrayWnd", None))
    if not hwnd:
        pytest.skip("Shell_TrayWnd not present")
    pos, size = win_system.window_geometry(hwnd)
    assert pos is not None and size is not None
    assert size[0] > 0 and size[1] > 0


@WIN32_ONLY
def test_live_capture_png_size_and_shrink_roundtrip(tmp_path: Path) -> None:
    shot = tmp_path / "rect.png"
    win_system.capture(str(shot), rect=(0, 0, 160, 120))
    assert shot.is_file()
    assert win_system.png_size(str(shot)) == (160, 120)

    win_system.shrink(str(shot), 80, 60)
    assert win_system.png_size(str(shot)) == (80, 60)

    # 창 캡처 (PrintWindow / BitBlt 폴백)
    user32 = ctypes.windll.user32
    hwnd = int(user32.FindWindowW("Shell_TrayWnd", None))
    if hwnd:
        win_shot = tmp_path / "tray.png"
        win_system.capture(str(win_shot), window_id=hwnd)
        w, h = win_system.png_size(str(win_shot))
        assert w > 0 and h > 0


@WIN32_ONLY
def test_live_clipboard_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original_text = win_system.clipboard_text()
    try:
        # 1) 텍스트 (ASCII + 한글 + 이모지)
        sample = "cuop-win-테스트 🚀\nline2"
        assert win_system.clipboard_write(text=sample) is True
        assert win_system.clipboard_text() == sample
        assert win_system.clipboard_read("text", None) == {"type": "text", "text": sample}
        assert win_system.clipboard_read("auto", None) == {"type": "text", "text": sample}

        # 2) 이미지 PNG 라운드트립 (+ CF_DIB 폴백 경로 검증)
        src_png = tmp_path / "clip_src.png"
        out_png = tmp_path / "clip_out.png"
        dib_png = tmp_path / "clip_dib.png"
        win_system.capture(str(src_png), rect=(0, 0, 64, 48))
        assert win_system.clipboard_write(image=str(src_png)) is True
        img_res = win_system.clipboard_read("image", str(out_png))
        assert img_res["type"] == "image"
        assert img_res["width"] == 64 and img_res["height"] == 48
        assert win_system.png_size(str(out_png)) == (64, 48)

        with monkeypatch.context() as mp:
            mp.setattr(win_system, "_cf_png", lambda: 0)
            dib_res = win_system.clipboard_read("image", str(dib_png))
        assert dib_res["type"] == "image"
        assert dib_res["width"] == 64 and dib_res["height"] == 48
        assert win_system.png_size(str(dib_png)) == (64, 48)

        # 3) 파일 URL (CF_HDROP) 라운드트립
        f1 = tmp_path / "한글파일.txt"
        f1.write_text("hello", encoding="utf-8")
        assert win_system.clipboard_write(files=[str(f1)]) is True
        files_res = win_system.clipboard_read("file-urls", None)
        assert files_res["type"] == "file_urls"
        assert [Path(p).resolve() for p in files_res["file_urls"]] == [f1.resolve()]

        # 4) 비우기
        assert win_system.clipboard_write() is True
        assert win_system.clipboard_text() is None
        assert win_system.clipboard_read("text", None) == {"type": "text", "found": False}
    finally:
        if original_text is not None:
            win_system.clipboard_write(text=original_text)
        else:
            win_system.clipboard_write()


@WIN32_ONLY
def test_live_notification_queries_safe() -> None:
    assert isinstance(win_system.center_open(), bool)
    items = win_system.notifications()
    assert isinstance(items, list)
