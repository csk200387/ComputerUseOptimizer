"""Windows HUD 오버레이 통합 · 단위 테스트(표시 친화도 · 배지 배치 · IPC · 라이브 스모크)."""
# pyright: reportPrivateUsage=false

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from cuop.desktop import cli, commands
from cuop.desktop.errors import ok
from cuop.overlay import client
from cuop.overlay.macos import BADGE_H, BADGE_OFFSET_X, BADGE_OFFSET_Y, BADGE_W, HUDState
from cuop.overlay.windows import (
    WDA_EXCLUDEFROMCAPTURE,
    WDA_NONE,
    badge_position,
    display_affinity,
    pid_alive,
)
from cuop.schema import Bounds

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Win32 API")

GWL_EXSTYLE = -20
REQUIRED_EXSTYLE = 0x80000 | 0x20 | 0x8 | 0x80 | 0x8000000  # LAYERED|TRANSPARENT|TOPMOST|TOOLWINDOW|NOACTIVATE


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUOP_HOME", str(tmp_path))
    monkeypatch.delenv("CUOP_SESSION", raising=False)
    monkeypatch.delenv("CUOP_OVERLAY", raising=False)
    monkeypatch.delenv("CUOP_OVERLAY_RECORD", raising=False)


# ── SetWindowDisplayAffinity / CUOP_OVERLAY_RECORD ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, WDA_EXCLUDEFROMCAPTURE),
        ({"CUOP_OVERLAY_RECORD": "0"}, WDA_EXCLUDEFROMCAPTURE),
        ({"CUOP_OVERLAY_RECORD": "false"}, WDA_EXCLUDEFROMCAPTURE),
        ({"CUOP_OVERLAY_RECORD": "1"}, WDA_NONE),
        ({"CUOP_OVERLAY_RECORD": "true"}, WDA_NONE),
        ({"CUOP_OVERLAY_RECORD": "on"}, WDA_NONE),
    ],
)
def test_display_affinity_matches_record_env(env: dict[str, str], expected: int) -> None:
    assert WDA_NONE == 0
    assert WDA_EXCLUDEFROMCAPTURE == 0x11
    assert display_affinity(env) == expected


# ── Cursor badge Win32 screen-coordinate placement ────────────────────────────────────────────────


@pytest.mark.parametrize("scale", [1.0, 1.25, 1.5, 2.0])
def test_badge_flips_above_cursor_near_bottom_at_scaled_dpi(scale: float) -> None:
    monitor = (0.0, 0.0, 2560.0, 1440.0)
    my = 1440.0 - 10.0 * scale
    x, y = badge_position(1200.0, my, monitor, scale)
    expected_x = round(1200.0 + BADGE_OFFSET_X * scale - (BADGE_W * scale) / 2.0)
    expected_y = round(my - 8.0 * scale - BADGE_H * scale)
    assert (x, y) == (expected_x, expected_y)
    assert y + BADGE_H * scale <= my


@pytest.mark.parametrize(
    ("cursor", "monitor", "scale", "expected"),
    [
        # 오른쪽 보조 모니터(2560x1440 @ 1.5x) 중앙
        (
            (3000.0, 500.0),
            (1920.0, 0.0, 2560.0, 1440.0),
            1.5,
            (
                round(3000.0 + BADGE_OFFSET_X * 1.5 - BADGE_W * 1.5 / 2.0),
                round(500.0 + BADGE_OFFSET_Y * 1.5),
            ),
        ),
        # 오른쪽 보조 모니터 오른쪽 끝 클램프
        (
            (4479.0, 500.0),
            (1920.0, 0.0, 2560.0, 1440.0),
            1.0,
            (4480 - BADGE_W - 4, round(500.0 + BADGE_OFFSET_Y)),
        ),
        # 왼쪽 보조 모니터 위쪽 끝 클램프
        (
            (-1000.0, -50.0),
            (-1920.0, 0.0, 1920.0, 1080.0),
            1.0,
            (round(-1000.0 + BADGE_OFFSET_X - BADGE_W / 2.0), 4),
        ),
    ],
)
def test_badge_position_multi_monitor_and_dpi(
    cursor: tuple[float, float],
    monitor: tuple[float, float, float, float],
    scale: float,
    expected: tuple[int, int],
) -> None:
    assert badge_position(*cursor, monitor, scale) == expected


# ── Windows IPC client helpers ────────────────────────────────────────────────────────────────────


def test_window_class_isolated_per_cuop_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home_a = tmp_path / "a"
    home_b = tmp_path / "b"
    monkeypatch.setenv("CUOP_HOME", str(home_a))
    cls_a = client.window_class()
    assert cls_a.startswith("cuop-overlay-")
    assert client.window_class() == cls_a
    monkeypatch.setenv("CUOP_HOME", str(home_b))
    cls_b = client.window_class()
    assert cls_b.startswith("cuop-overlay-")
    assert cls_b != cls_a


@windows_only
def test_sock_path_rejected_on_windows() -> None:
    with pytest.raises(OSError, match="message window"):
        client.sock_path()


def test_ensure_running_respects_recent_failure_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_alive", lambda: False)
    failed = tmp_path / "overlay.failed"
    failed.touch()
    with patch("subprocess.Popen") as popen:
        assert client.ensure_running(wait=0.5) is False
        popen.assert_not_called()


def test_spawn_windows_retries_without_breakaway_on_permission_error(tmp_path: Path) -> None:
    seen_flags: list[int] = []

    def fake_popen(argv: list[str], **kwargs: Any) -> object:
        flags = int(kwargs["creationflags"])
        seen_flags.append(flags)
        if flags & 0x01000000:
            raise PermissionError("job disallows breakaway")
        return object()

    log = tmp_path / "overlay.log"
    with patch("subprocess.Popen", side_effect=fake_popen), log.open("ab") as out:
        client._spawn_windows(["python", "-m", "cuop.overlay.windows", "cuop-overlay-test"], out)

    assert len(seen_flags) == 2
    assert seen_flags[0] & 0x01000000
    assert not (seen_flags[1] & 0x01000000)
    assert seen_flags[1] == (0x08000000 | 0x00000200)


# ── HUDState with Windows pid_alive ───────────────────────────────────────────────────────────────


@windows_only
def test_hud_state_with_windows_pid_alive() -> None:
    class WinHUDState(HUDState):
        pid_alive = staticmethod(pid_alive)

    state = WinHUDState(panel_idle_hide=5.0)
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        assert state.handle_event(
            {"kind": "step", "phase": "start", "op": "child", "step": 1, "command": "click", "pid": child.pid},
            1.0,
        )
        state.tick(500.0)
        assert state.visible and "child" in state.in_flight
        assert child.poll() is None  # pid_alive must not signal the child
    finally:
        child.communicate(b"\n")

    state.tick(501.0)
    assert not state.visible and not state.in_flight


# ── Live bounds resolution & end-phase highlight refresh ──────────────────────────────────────────


def test_live_bounds_and_result_bounds_with_overlay_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    stale = Bounds(x=10, y=20, w=80, h=30)
    live = Bounds(x=120, y=240, w=90, h=32)
    entry = SimpleNamespace(role="button", name="Submit", bounds=stale)

    def fake_resolve(_ref: str) -> tuple[None, str, SimpleNamespace]:
        return (None, "e1", entry)

    def fake_read_tree(_el: object, **_kw: Any) -> tuple[SimpleNamespace, None]:
        return (SimpleNamespace(bounds=live), None)

    fake_ns = SimpleNamespace(resolve=fake_resolve)
    fake_ax = SimpleNamespace(read_tree=fake_read_tree)

    # 1) Live read succeeds -> prefers live node.bounds over stale entry.bounds
    with (
        patch.object(commands, "resolve_ref", return_value=(None, "e1", entry, object())),
        patch.object(commands, "ax", return_value=fake_ax),
    ):
        assert cli._live_bounds(fake_ns, "@s1:e1") == {"x": 120.0, "y": 240.0, "width": 90.0, "height": 32.0}

    # 2) Live read fails -> gracefully falls back to entry.bounds
    with patch.object(commands, "resolve_ref", side_effect=RuntimeError("mocked ax unavailable")):
        assert cli._live_bounds(fake_ns, "@s1:e1") == {"x": 10.0, "y": 20.0, "width": 80.0, "height": 30.0}

    # 3) _result_bounds extracts data.target.bounds (width/height or w/h)
    assert cli._result_bounds({"data": {"target": {"bounds": {"x": 1, "y": 2, "width": 30, "height": 40}}}}) == {
        "x": 1.0,
        "y": 2.0,
        "width": 30.0,
        "height": 40.0,
    }
    assert cli._result_bounds({"data": {"target": {"bounds": {"x": 5, "y": 6, "w": 7, "h": 8}}}}) == {
        "x": 5.0,
        "y": 6.0,
        "width": 7.0,
        "height": 8.0,
    }
    assert cli._result_bounds({"data": {}}) is None

    # 4) CUOP_OVERLAY=0 skips _live_bounds completely (zero overhead)
    monkeypatch.setenv("CUOP_OVERLAY", "0")
    fake_ctx = SimpleNamespace(ns=fake_ns, session=None)
    result = ok("click", {"target": {"bounds": {"x": 200, "y": 300, "width": 50, "height": 20}}}), 0
    with (
        patch.object(cli, "dispatch", return_value=result),
        patch.object(cli, "_live_bounds") as live_mock,
        patch.object(client, "send") as send,
    ):
        assert cli.observed("click", fake_ctx, {"ref": "@s1:e1"}, {}) == result  # type: ignore[arg-type]
        live_mock.assert_not_called()
        send.assert_not_called()

    # 5) CUOP_OVERLAY=1 sends live start bounds and includes end bounds from data.target.bounds
    monkeypatch.setenv("CUOP_OVERLAY", "1")
    with (
        patch.object(commands, "resolve_ref", return_value=(None, "e1", entry, object())),
        patch.object(commands, "ax", return_value=fake_ax),
        patch.object(cli, "dispatch", return_value=result),
        patch.object(client, "send") as send,
    ):
        assert cli.observed("click", fake_ctx, {"ref": "@s1:e1"}, {}) == result  # type: ignore[arg-type]
        assert send.call_count == 2
        start_ev, end_ev = send.call_args_list[0].args[0], send.call_args_list[1].args[0]
        assert start_ev["bounds"] == {"x": 120.0, "y": 240.0, "width": 90.0, "height": 32.0}
        assert end_ev["bounds"] == {"x": 200.0, "y": 300.0, "width": 50.0, "height": 20.0}


def test_hud_state_highlight_bounds_refreshes_only_when_end_differs() -> None:
    state = HUDState(panel_idle_hide=5.0)
    b_start = {"x": 100, "y": 200, "width": 80, "height": 30}
    b_moved = {"x": 100, "y": 320, "width": 80, "height": 30}

    # Same bounds on end -> no redundant highlight refresh, entry cleaned up
    start_same = {"kind": "step", "phase": "start", "op": "same", "step": 1, "command": "click", "bounds": b_start}
    end_same = {"kind": "step", "phase": "end", "op": "same", "step": 1, "command": "click", "bounds": b_start}
    assert state.handle_event(start_same, 1.0)
    assert state.highlight_bounds(start_same) == (100.0, 200.0, 80.0, 30.0)
    assert state.handle_event(end_same, 2.0)
    assert state.highlight_bounds(end_same) is None
    assert "same" not in state.highlighted_ops

    # Different bounds on end (post-scroll/post-action) -> returns updated bounds for _highlight
    start_move = {"kind": "step", "phase": "start", "op": "move", "step": 2, "command": "click", "bounds": b_start}
    end_move = {"kind": "step", "phase": "end", "op": "move", "step": 2, "command": "click", "bounds": b_moved}
    assert state.handle_event(start_move, 3.0)
    assert state.highlight_bounds(start_move) == (100.0, 200.0, 80.0, 30.0)
    assert state.handle_event(end_move, 4.0)
    assert state.highlight_bounds(end_move) == (100.0, 320.0, 80.0, 30.0)
    assert "move" not in state.highlighted_ops

    # _hide_all clears tracked highlight state
    start_hide = {"kind": "step", "phase": "start", "op": "hide", "step": 3, "command": "focus", "bounds": b_start}
    assert state.handle_event(start_hide, 5.0)
    assert state.highlight_bounds(start_hide) == (100.0, 200.0, 80.0, 30.0)
    assert "hide" in state.highlighted_ops
    state.handle_event({"kind": "hide"}, 6.0)
    assert not state.highlighted_ops


# ── Live Windows overlay E2E smoke tests ──────────────────────────────────────────────────────────


def _find_overlay_layers(class_name: str) -> list[int]:
    """Enumerate top-level layered windows belonging to the spawned overlay."""
    u32: Any = ctypes.WinDLL("user32", use_last_error=True)
    find = u32.FindWindowExW
    find.restype = ctypes.c_void_p
    find.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p]
    found: list[int] = []
    prev: int | None = None
    while True:
        hwnd = find(None, prev, class_name, "CUOP overlay")
        if not hwnd:
            break
        found.append(int(hwnd))
        prev = int(hwnd)
    return found


def _window_exstyle_and_affinity(hwnd: int) -> tuple[int, int]:
    u32: Any = ctypes.WinDLL("user32", use_last_error=True)
    get_long = u32.GetWindowLongW
    get_long.restype = ctypes.c_long
    get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
    get_aff = u32.GetWindowDisplayAffinity
    get_aff.restype = ctypes.c_int
    get_aff.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    exstyle = int(get_long(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
    aff = ctypes.c_uint32(0xFFFFFFFF)
    assert get_aff(hwnd, ctypes.byref(aff))
    return exstyle, int(aff.value)


def _wait_gone(timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while client._alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    return not client._alive()


def _spawn_or_skip(tmp_path: Path) -> Iterator[str]:
    if not client.ensure_running(wait=10.0):
        log = (tmp_path / "overlay.log").read_text(errors="replace")[-300:]
        pytest.skip(f"no interactive desktop: {log}")
    yield client.window_class()
    if client._alive():
        client.send({"kind": "quit"}, spawn=False)
        _wait_gone()


@windows_only
def test_live_overlay_step_lifecycle_and_capture_exclusion(tmp_path: Path) -> None:
    gen = _spawn_or_skip(tmp_path)
    class_name = next(gen)
    try:
        layers = _find_overlay_layers(class_name)
        assert len(layers) == 4  # panel, mark, ripple, badge
        for hwnd in layers:
            exstyle, affinity = _window_exstyle_and_affinity(hwnd)
            assert (exstyle & REQUIRED_EXSTYLE) == REQUIRED_EXSTYLE
            assert affinity == WDA_EXCLUDEFROMCAPTURE

        # 1) Click step start with bounds + point + Korean label -> renders HUD, mark, ripple, badge
        assert client.send(
            {
                "kind": "step",
                "phase": "start",
                "op": "op-1",
                "step": 1,
                "command": "click",
                "label": "button 확인 (OK)",
                "bounds": {"x": 120, "y": 140, "width": 96, "height": 36},
                "point": {"x": 168, "y": 158},
                "pid": os.getpid(),
                "session": "win-smoke",
            },
            spawn=False,
        )
        time.sleep(0.15)
        assert client._alive()

        # 2) Malformed bounds must not crash the renderer
        assert client.send(
            {
                "kind": "step",
                "phase": "start",
                "op": "op-bad-bounds",
                "step": 2,
                "command": "focus",
                "label": "bad bounds test",
                "bounds": {"x": "invalid", "y": None},
                "pid": os.getpid(),
                "session": "win-smoke",
            },
            spawn=False,
        )
        assert client.send(
            {
                "kind": "step",
                "phase": "end",
                "op": "op-bad-bounds",
                "step": 2,
                "command": "focus",
                "label": "bad bounds test",
                "ok": False,
                "code": "not_found",
                "pid": os.getpid(),
                "session": "win-smoke",
            },
            spawn=False,
        )

        # 3) Finish first click step cleanly
        assert client.send(
            {
                "kind": "step",
                "phase": "end",
                "op": "op-1",
                "step": 1,
                "command": "click",
                "label": "button 확인 (OK)",
                "ok": True,
                "ms": 35,
                "pid": os.getpid(),
                "session": "win-smoke",
            },
            spawn=False,
        )
        time.sleep(0.1)

        # 4) Session hide keeps process alive, then quit terminates cleanly
        assert client.send({"kind": "hide", "session": "win-smoke"}, spawn=False)
        time.sleep(0.05)
        assert client._alive()

        assert client.send({"kind": "quit"}, spawn=False)
        assert _wait_gone()
        assert _find_overlay_layers(class_name) == []
        assert (tmp_path / "overlay.log").read_text(errors="replace") == ""
    finally:
        for _ in gen:
            pass


@windows_only
def test_live_overlay_record_mode_disables_capture_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CUOP_OVERLAY_RECORD", "1")
    gen = _spawn_or_skip(tmp_path)
    class_name = next(gen)
    try:
        layers = _find_overlay_layers(class_name)
        assert len(layers) == 4
        for hwnd in layers:
            exstyle, affinity = _window_exstyle_and_affinity(hwnd)
            assert (exstyle & REQUIRED_EXSTYLE) == REQUIRED_EXSTYLE
            assert affinity == WDA_NONE

        assert client.send({"kind": "quit"}, spawn=False)
        assert _wait_gone()
        assert (tmp_path / "overlay.log").read_text(errors="replace") == ""
    finally:
        for _ in gen:
            pass
