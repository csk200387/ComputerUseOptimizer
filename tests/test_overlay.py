"""HUD 오버레이 커서 좌표 · 보간 · 녹화 공유 모드 단위 테스트."""

from __future__ import annotations

from cuop.desktop.cli import _parse_xy_point, _result_point  # pyright: ignore[reportPrivateUsage]
from cuop.overlay.macos import CLICK_COMMANDS, HUD_IDLE_HIDE, ease_out_cubic, hud_idle_hide, sharing_type, target_point


def test_target_point_prefers_explicit_point_over_bounds() -> None:
    msg = {
        "point": {"x": 320, "y": 480},
        "bounds": {"x": 100, "y": 200, "width": 80, "height": 40},
    }
    assert target_point(msg) == (320.0, 480.0)


def test_target_point_falls_back_to_bounds_center() -> None:
    assert target_point({"bounds": {"x": 100, "y": 200, "width": 80, "height": 40}}) == (140.0, 220.0)
    assert target_point({"bounds": {"x": 10, "y": 20, "w": 30, "h": 10}}) == (25.0, 25.0)
    assert target_point({}) is None


def test_ease_out_cubic_monotonic_and_clamped() -> None:
    assert ease_out_cubic(-0.5) == 0.0
    assert ease_out_cubic(0.0) == 0.0
    assert 0.8 < ease_out_cubic(0.5) < 0.9
    assert ease_out_cubic(1.0) == 1.0
    assert ease_out_cubic(1.5) == 1.0


def test_sharing_type_defaults_to_none_and_supports_record_env() -> None:
    assert sharing_type({}) == 0
    assert sharing_type({"CUOP_OVERLAY_RECORD": "0"}) == 0
    assert sharing_type({"CUOP_OVERLAY_RECORD": "1"}) == 1
    assert sharing_type({"CUOP_OVERLAY_RECORD": "true"}) == 1


def test_hud_idle_hide_default_and_override() -> None:
    assert hud_idle_hide({}) == HUD_IDLE_HIDE
    assert hud_idle_hide({"CUOP_OVERLAY_IDLE_HIDE": "3.5"}) == 3.5
    assert hud_idle_hide({"CUOP_OVERLAY_IDLE_HIDE": "0.1"}) == 0.5
    assert hud_idle_hide({"CUOP_OVERLAY_IDLE_HIDE": "invalid"}) == HUD_IDLE_HIDE


def test_cli_xy_and_result_point_helpers() -> None:
    assert _parse_xy_point("512, 384") == {"x": 512.0, "y": 384.0}
    assert _parse_xy_point("bad") is None
    assert _parse_xy_point(None) is None
    assert _result_point({"data": {"target": {"point": {"x": 42, "y": 84}}}}) == {"x": 42.0, "y": 84.0}
    assert _result_point({"data": {"point": {"x": 10, "y": 20}}}) == {"x": 10.0, "y": 20.0}
    assert _result_point({"data": {}}) is None
    assert "click" in CLICK_COMMANDS and "mouse-click" in CLICK_COMMANDS
