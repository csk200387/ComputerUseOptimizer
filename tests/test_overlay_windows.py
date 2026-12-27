"""Windows HUD 렌더러 — 배치 계산 · 프로세스 생존 확인 · WM_COPYDATA 전송(화면에는 아무것도 띄우지 않는다)."""
# pyright: reportPrivateUsage=false

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from cuop.overlay import client
from cuop.overlay.macos import BADGE_H, BADGE_OFFSET_X, BADGE_OFFSET_Y, BADGE_W
from cuop.overlay.windows import argb, badge_position, clip, pid_alive

SCREEN = (0.0, 0.0, 1920.0, 1080.0)
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Win32 API")


@pytest.mark.parametrize("scale", [1.0, 1.5, 2.0])
def test_badge_sits_below_cursor_at_every_scale(scale: float) -> None:
    x, y = badge_position(800, 400, SCREEN, scale)
    assert x + BADGE_W * scale / 2 == 800 + BADGE_OFFSET_X * scale
    assert y == 400 + BADGE_OFFSET_Y * scale


def test_badge_flips_above_cursor_at_bottom_edge() -> None:
    assert badge_position(800, 1060, SCREEN) == (776, 1060 - 8 - BADGE_H)


@pytest.mark.parametrize(
    ("cursor", "monitor", "expected"),
    [
        ((0, 400), SCREEN, (4, 424)),
        ((1919, 400), SCREEN, (1856, 424)),
        ((-1919, -500), (-1920.0, -600.0, 1920.0, 1080.0), (-1916, -476)),  # 왼쪽 위 보조 모니터
        ((10, 10), (0.0, 0.0, 20.0, 20.0), (4, 4)),
    ],
)
def test_badge_clamps_to_its_monitor(
    cursor: tuple[int, int], monitor: tuple[float, float, float, float], expected: tuple[int, int]
) -> None:
    assert badge_position(*cursor, monitor) == expected


def test_clip_bounds_highlight_to_screen() -> None:
    assert clip((100, 100, 50, 40), SCREEN) == (100, 100, 50, 40)
    assert clip((-50, 1000, 100, 90000), SCREEN) == (0, 1000, 50, 80)
    assert clip((3000, 100, 50, 40), SCREEN) is None
    assert clip((100, 100, 0, 0), SCREEN) is None


def test_argb_packs_and_clamps() -> None:
    assert argb((1.0, 0.0, 0.0), 1.0) == 0xFFFF0000
    assert argb((0.0, 0.0, 2.0), -1.0) == 0x000000FF


@windows_only
def test_pid_alive_does_not_signal_the_process() -> None:
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        assert pid_alive(os.getpid()) and pid_alive(child.pid)
        assert child.poll() is None
    finally:
        child.communicate(b"\n")
    assert child.returncode == 0
    assert not pid_alive(child.pid)  # Popen이 핸들을 쥐고 있어 pid는 재사용되지 않는다


@pytest.fixture
def renderer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CUOP_HOME", str(tmp_path))
    if not client.ensure_running(wait=10):
        pytest.skip("no interactive desktop: " + (tmp_path / "overlay.log").read_text(errors="replace")[-300:])
    yield
    client.send({"kind": "quit"}, spawn=False)


def _wait_gone() -> bool:
    deadline = time.monotonic() + 5
    while client._alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    return not client._alive()


@windows_only
def test_renderer_accepts_events_and_quits(renderer: None, tmp_path: Path) -> None:
    assert client.send({"kind": "hide"}, spawn=False)
    assert not client._send_windows(b"{truncated")  # 깨진 JSON은 받지 않고, 렌더러는 살아 있다
    assert not client._send_windows(b"[]")
    assert client._alive()
    second = subprocess.run([sys.executable, "-m", "cuop.overlay.windows", client.window_class()], timeout=10)
    assert second.returncode == 0  # 이미 떠 있으면 바로 끝난다
    assert client.send({"kind": "quit"}, spawn=False)
    assert _wait_gone()
    assert (tmp_path / "overlay.log").read_text() == ""


@windows_only
def test_send_without_renderer_is_harmless(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUOP_HOME", str(tmp_path))
    assert not client._alive()
    assert not client.send({"kind": "hide"}, spawn=False)
