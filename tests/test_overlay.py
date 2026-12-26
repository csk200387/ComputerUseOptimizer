"""HUD 오버레이 커서 배지 좌표 · 파문 보간 · 녹화 공유 모드 단위 테스트."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from cuop.desktop import cli, commands, mcp, store
from cuop.desktop.cli import _parse_xy_point, _result_point  # pyright: ignore[reportPrivateUsage]
from cuop.desktop.errors import ok
from cuop.overlay import client
from cuop.overlay.macos import (
    BADGE_H,
    BADGE_OFFSET_X,
    BADGE_OFFSET_Y,
    BADGE_W,
    CLICK_COMMANDS,
    HUD_IDLE_HIDE,
    STALE_ACTIVE_HIDE,
    HUDState,
    badge_origin,
    ease_out_cubic,
    hud_idle_hide,
    sharing_type,
    target_point,
)


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUOP_HOME", str(tmp_path))
    monkeypatch.delenv("CUOP_SESSION", raising=False)
    monkeypatch.delenv("CUOP_OVERLAY", raising=False)


def test_badge_origin_directly_below_cursor() -> None:
    mx, my = 500.0, 400.0
    ox, oy = badge_origin(mx, my, (0.0, 0.0, 1440.0, 900.0))
    assert ox + BADGE_W / 2.0 == mx + BADGE_OFFSET_X
    assert my - (oy + BADGE_H) == BADGE_OFFSET_Y == 24.0


def test_badge_origin_flips_above_cursor_at_bottom_edge() -> None:
    assert badge_origin(500.0, 45.0, (0.0, 0.0, 1440.0, 900.0)) == (476.0, 53.0)


@pytest.mark.parametrize(
    ("mx", "my", "frame", "expected"),
    [
        (0.0, 400.0, (0.0, 0.0, 1440.0, 900.0), (4.0, 350.0)),
        (1439.0, 400.0, (0.0, 0.0, 1440.0, 900.0), (1376.0, 350.0)),
        (500.0, 899.0, (0.0, 0.0, 1440.0, 900.0), (476.0, 849.0)),
        (50.0, 45.0, (0.0, 0.0, 100.0, 60.0), (26.0, 30.0)),
        (10.0, 10.0, (0.0, 0.0, 20.0, 20.0), (4.0, 4.0)),
    ],
)
def test_badge_origin_clamps_to_screen_edges(
    mx: float, my: float, frame: tuple[float, float, float, float], expected: tuple[float, float]
) -> None:
    assert badge_origin(mx, my, frame) == expected


@pytest.mark.parametrize(
    ("mx", "my", "frame", "expected"),
    [
        (-1000.0, 450.0, (-1920.0, 100.0, 1920.0, 1080.0), (-1024.0, 400.0)),
        (202.0, -890.0, (200.0, -900.0, 1600.0, 900.0), (204.0, -882.0)),
    ],
)
def test_badge_origin_uses_monitor_origin(
    mx: float, my: float, frame: tuple[float, float, float, float], expected: tuple[float, float]
) -> None:
    assert badge_origin(mx, my, frame) == expected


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
    assert HUD_IDLE_HIDE == 5.0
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


def test_mcp_start_is_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUOP_OVERLAY", "1")
    assert "mcp" in cli.QUIET
    with patch.object(mcp, "serve") as serve, patch.object(client, "send") as send, patch("subprocess.Popen") as spawn:
        env, code = cli.run(["mcp", "--format", "text", "--toolset", "core"])
        assert env["ok"] and code == 0
        serve.assert_called_once()
        send.assert_not_called()
        spawn.assert_not_called()


@pytest.mark.parametrize("session", [False, True])
def test_enable_persists_without_spawning(session: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_alive", lambda: False)
    sid = str(store.start_session(None, trace=False)["id"]) if session else None
    ns = store.Namespace(sid)
    args = ["--session", sid] if sid is not None else []
    with patch("subprocess.Popen") as spawn, patch.object(client, "send") as send:
        if session:
            result = client.set_enabled(ns, True)
        else:
            env, code = cli.run(["cursor-overlay", "enable", *args])
            assert env["ok"] and code == 0
            result = env["data"]
        assert result == {"enabled": True, "scope": "session" if session else "global", "rendered": False}
        assert client.enabled(ns)
        send.assert_not_called()
        spawn.assert_not_called()
        env, code = cli.run(["cursor-overlay", "disable", *args])
        assert env["ok"] and code == 0
        assert not client.enabled(ns)
        send.assert_called_once_with({"kind": "quit"}, spawn=False)
        spawn.assert_not_called()


@pytest.mark.parametrize("cursor", [False, True])
def test_session_start_and_end_overlay(cursor: bool) -> None:
    with patch("subprocess.Popen") as spawn, patch.object(client, "send") as send:
        env, code = cli.run(["session", "start", *(["--cursor"] if cursor else [])])
        assert env["ok"] and code == 0
        sid = env["data"]["session_id"]
        assert client.enabled(store.Namespace(sid)) is cursor
        spawn.assert_not_called()
        send.assert_not_called()
        env, code = cli.run(["session", "end", sid])
        assert env["ok"] and code == 0
        if cursor:
            send.assert_called_once_with({"kind": "hide", "session": sid}, spawn=False)
        else:
            send.assert_not_called()
        spawn.assert_not_called()


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_observed_ends_on_exception(error: type[BaseException], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUOP_OVERLAY", "1")
    with patch.object(cli, "dispatch", side_effect=error), patch.object(client, "send") as send:
        with pytest.raises(error):
            cli.observed("click", commands.Ctx(), {}, {})
        assert send.call_count == 2
        start, end = [call.args[0] for call in send.call_args_list]
        assert start["phase"] == "start" and end["phase"] == "end"
        assert start["pid"] == end["pid"] == os.getpid()
        assert start["op"] == end["op"] and start["op"]
        assert end["ok"] is False
        assert send.call_args_list[1].kwargs == {"spawn": False}


def test_observed_preserves_result_and_uses_unique_operation_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUOP_OVERLAY", "1")
    result = ok("click", {"point": {"x": 10, "y": 20}}), 0
    with patch.object(cli, "dispatch", return_value=result), patch.object(client, "send") as send:
        for _ in range(2):
            assert cli.observed("click", commands.Ctx(), {}, {}) == result
        start_a, end_a, start_b, end_b = [call.args[0] for call in send.call_args_list]
        assert start_a["op"] == end_a["op"] != start_b["op"] == end_b["op"]
        assert end_a["ok"] and end_a["point"] == {"x": 10.0, "y": 20.0}
        assert end_b["pid"] == os.getpid()


def _step(phase: str, op: str, **fields: object) -> dict[str, object]:
    return {"kind": "step", "phase": phase, "op": op, "step": 1, "command": "click", **fields}


def test_hud_initial_and_idle_hide_all_surfaces() -> None:
    state = HUDState(panel_idle_hide=0.5)
    assert not state.visible and not state.in_flight
    assert state.handle_event(_step("start", "a"), 1.0)
    assert state.visible and state.panel_until == 0.0
    assert state.handle_event(_step("end", "a"), 2.0)
    assert not state.in_flight and state.panel_until == 2.5
    state.mark_until = 6.0
    state.ripple_start = 2.4
    state.rippled_ops["a"] = (10.0, 20.0)
    state.tick(2.49)
    assert state.visible
    state.tick(2.5)
    assert not state.visible
    assert state.panel_until == state.mark_until == state.ripple_start == 0.0
    assert not state.rippled_ops


@pytest.mark.parametrize("first_end", ["outer", "inner"])
def test_hud_nested_and_overlapping_steps(first_end: str) -> None:
    state = HUDState(panel_idle_hide=5.0)
    second_end = "inner" if first_end == "outer" else "outer"
    state.handle_event(_step("start", "outer", command="batch"), 1.0)
    state.handle_event(_step("start", "inner"), 2.0)
    state.handle_event(_step("end", first_end), 3.0)
    state.tick(10.0)
    assert state.visible and state.panel_until == 0.0
    assert list(state.in_flight) == [second_end]
    state.handle_event(_step("end", second_end), 11.0)
    assert state.panel_until == 16.0
    state.tick(16.0)
    assert not state.visible


def test_hud_prunes_dead_pid_but_keeps_live_or_inaccessible_pid() -> None:
    state = HUDState()

    def kill(pid: int, signal: int) -> None:
        assert signal == 0
        if pid == 123:
            raise ProcessLookupError
        if pid == 456:
            raise PermissionError

    state.handle_event(_step("start", "dead", pid=123), 1.0)
    state.handle_event(_step("start", "protected", pid=456), 1.0)
    state.handle_event(_step("start", "alive", pid=789), 1.0)
    state.rippled_ops.update({"dead": (10.0, 20.0), "protected": (30.0, 40.0), "alive": (50.0, 60.0)})
    with patch("os.kill", side_effect=kill):
        state.tick(STALE_ACTIVE_HIDE + 2.0)
    assert state.visible and set(state.in_flight) == {"protected", "alive"}
    assert set(state.rippled_ops) == {"protected", "alive"}
    with patch("os.kill", side_effect=ProcessLookupError):
        state.tick(STALE_ACTIVE_HIDE + 3.0)
    assert not state.visible and not state.in_flight
    assert not state.rippled_ops


def test_hud_legacy_steps_pair_and_expire() -> None:
    state = HUDState(panel_idle_hide=5.0)
    start = {"kind": "step", "phase": "start", "step": 1, "command": "click", "session": "old"}
    end = {"kind": "step", "phase": "end", "step": 1, "command": "click"}
    state.handle_event(start, 1.0)
    assert state.handle_event(end, 2.0)
    assert not state.in_flight and state.panel_until == 7.0
    state.handle_event(start, 3.0)
    state.tick(3.0 + STALE_ACTIVE_HIDE - 0.1)
    assert state.visible and state.panel_until == 0.0
    state.tick(3.0 + STALE_ACTIVE_HIDE)
    assert not state.visible and not state.in_flight


def test_hud_ignores_mcp_and_unmatched_end() -> None:
    state = HUDState()
    assert not state.handle_event(_step("start", "mcp", command="mcp"), 1.0)
    assert not state.handle_event(_step("end", "mcp", command="mcp"), 2.0)
    assert not state.handle_event(_step("end", "unknown"), 3.0)
    assert not state.visible and not state.in_flight


def test_hud_hide_respects_sessions_and_ignores_late_end() -> None:
    state = HUDState()
    state.handle_event(_step("start", "a", session="one"), 1.0)
    state.handle_event(_step("start", "b", session="two"), 2.0)
    state.handle_event({"kind": "hide", "session": "one"}, 3.0)
    assert state.visible and len(state.in_flight) == 2
    state.handle_event({"kind": "hide", "session": "two"}, 4.0)
    assert state.visible and len(state.in_flight) == 2
    state.handle_event(_step("end", "b", session="two"), 5.0)
    state.handle_event({"kind": "hide", "session": "two"}, 6.0)
    assert state.visible and list(state.in_flight) == ["a"]
    state.handle_event({"kind": "hide", "session": "one"}, 7.0)
    assert not state.visible and not state.in_flight
    assert not state.handle_event(_step("end", "a", session="one"), 8.0)
    state.handle_event(_step("start", "c"), 9.0)
    state.handle_event({"kind": "hide"}, 10.0)
    assert not state.visible and not state.in_flight
    assert not state.handle_event(_step("end", "c"), 11.0)


def test_hud_session_hide_during_idle_grace() -> None:
    state = HUDState()
    state.handle_event(_step("start", "a", session="one"), 1.0)
    state.handle_event(_step("end", "a"), 2.0)
    state.handle_event({"kind": "hide", "session": "one"}, 3.0)
    assert not state.visible and state.panel_until == 0.0
