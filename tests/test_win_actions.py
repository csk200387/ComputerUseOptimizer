"""Windows 조작 원시 연산(`collectors/win_actions.py`) 단위 테스트."""

from __future__ import annotations

import ctypes
import math
import os
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

from cuop.collectors import win_actions as wa
from cuop.desktop.errors import CuopError


def _noop_pid(_pid: int) -> None:
    return None


def _noop_any(*_args: Any, **_kwargs: Any) -> None:
    return None


@pytest.fixture(autouse=True)
def _reset_host_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    wa.host_pid.cache_clear()
    monkeypatch.delenv("CUOP_ALLOW_APPS", raising=False)


# --- 구조체 크기 · 상수 ---
def test_win32_struct_sizes() -> None:
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(wa.INPUT) == 40
        assert ctypes.sizeof(wa._PROCESSENTRY32W) == 568  # pyright: ignore[reportPrivateUsage]
    assert wa.ABSENT == frozenset({-25205, -25206, -25208})
    assert wa.DANGEROUS is wa.BLOCKED


# --- 단축키 파싱 · 위험 단축키 ---
def test_parse_combo_basic_and_aliases() -> None:
    vk, flags, names = wa.parse_combo("ctrl+shift+s")
    assert vk == wa.KEYS["s"]
    assert flags == (wa.MOD_CTRL | wa.MOD_SHIFT)
    assert names == frozenset({"ctrl", "shift", "s"})

    # 대문자 한 글자는 shift 자동 추가
    vk2, flags2, names2 = wa.parse_combo("S")
    assert vk2 == wa.KEYS["s"]
    assert flags2 == wa.MOD_SHIFT
    assert names2 == frozenset({"shift", "s"})

    # 별칭 및 수식키 정규화
    vk3, flags3, names3 = wa.parse_combo("control+option+del")
    assert vk3 == wa.VK_DELETE
    assert flags3 == (wa.MOD_CTRL | wa.MOD_ALT)
    assert names3 == frozenset({"ctrl", "alt", "delete"})

    vk4, flags4, names4 = wa.parse_combo("meta+l")
    assert vk4 == wa.KEYS["l"]
    assert flags4 == wa.MOD_WIN
    assert names4 == frozenset({"win", "l"})

    vk5, _, names5 = wa.parse_combo("esc")
    assert vk5 == wa.VK_ESCAPE
    assert {"esc", "escape"} <= names5

    vk6, _, _ = wa.parse_combo("comma")
    assert vk6 == wa.KEYS[","]


def test_parse_combo_rejects_invalid() -> None:
    with pytest.raises(CuopError) as e1:
        wa.parse_combo("")
    assert e1.value.code == "INVALID_ARGS"
    assert e1.value.details["kind"] == "unknown_key"

    with pytest.raises(CuopError) as e2:
        wa.parse_combo("ctrl+notakey")
    assert e2.value.code == "INVALID_ARGS"
    assert e2.value.details["kind"] == "unknown_key"

    with pytest.raises(CuopError) as e3:
        wa.parse_combo("hyper+a")
    assert e3.value.code == "INVALID_ARGS"
    assert e3.value.details["kind"] == "unknown_modifier"


@pytest.mark.parametrize(
    "combo",
    [
        "alt+f4",
        "ctrl+alt+f4",
        "ctrl+alt+del",
        "ctrl+alt+delete",
        "ctrl+alt+forwarddelete",
        "ctrl+shift+alt+del",
        "win+l",
        "meta+l",
        "super+l",
        "shift+win+l",
    ],
)
def test_blocked_dangerous_combos(combo: str) -> None:
    _, _, names = wa.parse_combo(combo)
    assert wa.blocked(names) is True


@pytest.mark.parametrize("combo", ["ctrl+c", "ctrl+v", "ctrl+s", "alt+tab", "f4", "l", "ctrl+shift+esc", "win+r"])
def test_non_dangerous_combos_allowed(combo: str) -> None:
    _, _, names = wa.parse_combo(combo)
    assert wa.blocked(names) is False


# --- 호스트 PID 탐색 · 가드 ---
def test_host_pid_walks_to_first_gui_ancestor(monkeypatch: pytest.MonkeyPatch) -> None:
    me = os.getpid()
    tree: dict[int, tuple[int, str]] = {
        me: (200, "python.exe"),
        200: (300, "powershell.exe"),
        300: (400, "WindowsTerminal.exe"),
        400: (0, "explorer.exe"),
    }
    monkeypatch.setattr(wa, "_process_tree", lambda: tree)
    monkeypatch.setattr(wa, "_visible_gui_pids", lambda: {300, 400})
    assert wa.host_pid() == 300


def test_host_pid_skips_explorer_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    me = os.getpid()
    tree: dict[int, tuple[int, str]] = {
        me: (200, "python.exe"),
        200: (500, "powershell.exe"),
        500: (0, "explorer.exe"),
    }
    monkeypatch.setattr(wa, "_process_tree", lambda: tree)
    monkeypatch.setattr(wa, "_visible_gui_pids", lambda: {500})
    assert wa.host_pid() is None


def test_host_pid_handles_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    me = os.getpid()
    tree: dict[int, tuple[int, str]] = {me: (100, "python.exe"), 100: (200, "a.exe"), 200: (100, "b.exe")}
    empty: set[int] = set()
    monkeypatch.setattr(wa, "_process_tree", lambda: tree)
    monkeypatch.setattr(wa, "_visible_gui_pids", lambda: empty)
    assert wa.host_pid() is None


def test_guard_blocks_host_and_self(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wa, "host_pid", lambda: 777)
    with pytest.raises(CuopError) as e_host:
        wa.guard(777)
    assert e_host.value.code == "POLICY_DENIED"
    assert e_host.value.details == {"kind": "host_app", "pid": 777}

    with pytest.raises(CuopError) as e_self:
        wa.guard(os.getpid())
    assert e_self.value.code == "POLICY_DENIED"
    assert e_self.value.details["kind"] == "host_app"

    wa.guard(999999)  # 다른 PID는 통과


# --- 가상 데스크톱 좌표 정규화 ---
def test_normalize_point_single_monitor_exact_roundtrip() -> None:
    vs = (0, 0, 1920, 1080)
    for x in (0, 1, 500, 960, 1918, 1919):
        for y in (0, 1, 540, 1079):
            nx, ny = wa.normalize_point(x, y, vs)
            assert 0 <= nx <= 65535
            assert 0 <= ny <= 65535
            assert math.floor(nx * 1920 / 65536) == x
            assert math.floor(ny * 1080 / 65536) == y
            assert round(nx * 1919 / 65535) == x
            assert round(ny * 1079 / 65535) == y


def test_normalize_point_negative_multimonitor_coords() -> None:
    # 보조 모니터가 주 모니터의 왼쪽(-1920) · 위(-1080)에 배치된 가상 데스크톱
    vs = (-1920, -1080, 3840, 2160)
    for x, y in [(-1920, -1080), (-960, -540), (-1, -1), (0, 0), (1919, 1079)]:
        nx, ny = wa.normalize_point(x, y, vs)
        assert 0 <= nx <= 65535
        assert 0 <= ny <= 65535
        assert -1920 + math.floor(nx * 3840 / 65536) == x
        assert -1080 + math.floor(ny * 2160 / 65536) == y

    # 경계 밖 좌표는 [0, 65535]로 클램핑
    assert wa.normalize_point(-5000, -5000, vs) == (0, 0)
    assert wa.normalize_point(9999, 9999, vs) == (65535, 65535)


# --- UTF-16 대리쌍 · 한글 IME 안전 청킹 · type_unicode ---
def test_unicode_chunks_newlines_and_surrogates() -> None:
    assert wa._unicode_chunks("안녕\r\n세계\r다음\n줄", 0) == [  # pyright: ignore[reportPrivateUsage]
        "안녕", "\n", "세계", "\n", "다음", "\n", "줄"
    ]
    text = "a" * 19 + "😀" + "한글"
    chunks = wa._unicode_chunks(text, 0)  # pyright: ignore[reportPrivateUsage]
    assert chunks == ["a" * 19 + "😀", "한글"]
    assert "".join(chunks) == text

    # interval_ms > 0이면 코드포인트 단위(이모지 1개 = 1조각)
    assert wa._unicode_chunks("한😀\r\nA", 10) == ["한", "😀", "\n", "A"]  # pyright: ignore[reportPrivateUsage]


def test_chunk_inputs_hangul_and_surrogate_pair() -> None:
    # 한글 '안' (U+C548): KEYEVENTF_UNICODE down/up, wVk=0
    hangul = wa._chunk_inputs("안")  # pyright: ignore[reportPrivateUsage]
    assert len(hangul) == 2
    assert hangul[0].u.ki.wVk == 0
    assert hangul[0].u.ki.wScan == 0xC548
    assert hangul[0].u.ki.dwFlags == wa.KEYEVENTF_UNICODE
    assert hangul[1].u.ki.wScan == 0xC548
    assert hangul[1].u.ki.dwFlags == (wa.KEYEVENTF_UNICODE | wa.KEYEVENTF_KEYUP)

    # 이모지 '😀' (U+1F600 -> 0xD83D, 0xDE00): high_down, low_down, high_up, low_up
    emoji = wa._chunk_inputs("😀")  # pyright: ignore[reportPrivateUsage]
    assert len(emoji) == 4
    assert [(i.u.ki.wVk, i.u.ki.wScan, i.u.ki.dwFlags) for i in emoji] == [
        (0, 0xD83D, wa.KEYEVENTF_UNICODE),
        (0, 0xDE00, wa.KEYEVENTF_UNICODE),
        (0, 0xD83D, wa.KEYEVENTF_UNICODE | wa.KEYEVENTF_KEYUP),
        (0, 0xDE00, wa.KEYEVENTF_UNICODE | wa.KEYEVENTF_KEYUP),
    ]

    # 개행은 VK_RETURN
    ret = wa._chunk_inputs("\n")  # pyright: ignore[reportPrivateUsage]
    assert [(i.u.ki.wVk, i.u.ki.dwFlags) for i in ret] == [
        (wa.VK_RETURN, 0),
        (wa.VK_RETURN, wa.KEYEVENTF_KEYUP),
    ]


def test_type_unicode_focus_loss_and_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wa, "guard", _noop_pid)
    monkeypatch.setattr(wa, "SETTLE", 0.0)
    sent_batches: list[list[wa.INPUT]] = []

    def _record(batch: list[wa.INPUT], *, started: bool = False) -> int:
        del started
        sent_batches.append(batch)
        return len(batch)

    monkeypatch.setattr(wa, "_send_inputs", _record)

    # 포커스 2조각 뒤 상실
    checks = iter([True, True, False])
    sent, total = wa.type_unicode("가나다라", pid=1234, interval_ms=1, still_focused=lambda: next(checks))
    assert (sent, total) == (2, 4)
    assert len(sent_batches) == 2

    # 이미 마감 만료 → 0조각 전송
    sent_batches.clear()
    sent2, total2 = wa.type_unicode("안녕", pid=1234, interval_ms=0, deadline=time.monotonic() - 1.0)
    assert (sent2, total2) == (0, 1)
    assert sent_batches == []


def test_type_unicode_enforces_allow_apps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wa, "guard", _noop_pid)
    monkeypatch.setenv("CUOP_ALLOW_APPS", "notepad.exe")

    def _deny(_pid: int) -> None:
        raise CuopError("POLICY_DENIED", "not allowed", details={"kind": "app_not_allowed"})

    monkeypatch.setattr(wa, "_uia", lambda: SimpleNamespace(allowed=_deny))
    with pytest.raises(CuopError) as ex:
        wa.type_unicode("hello", pid=1234)
    assert ex.value.code == "POLICY_DENIED"


# --- SendInput UIPI · 부분 전달 오류 ---
def test_send_inputs_uipi_access_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    def _send_zero(_n: int, _arr: Any, _sz: int) -> int:
        return 0

    monkeypatch.setattr(wa, "_IS_WIN", True)
    monkeypatch.setattr(wa, "_user32", SimpleNamespace(SendInput=_send_zero))
    monkeypatch.setattr(ctypes, "get_last_error", lambda: wa.ERROR_ACCESS_DENIED)
    monkeypatch.setattr(ctypes, "set_last_error", _noop_any)

    with pytest.raises(CuopError) as ex:
        wa._send_inputs([wa._key_input(wa.VK_RETURN, down=True)])  # pyright: ignore[reportPrivateUsage]
    assert ex.value.code == "PERM_DENIED"
    assert ex.value.delivery == "not_delivered"
    assert ex.value.details["kind"] == "uipi_access_denied"
    assert ex.value.details["physical_delivery_started"] is False


def test_send_inputs_partial_delivery_is_uncertain(monkeypatch: pytest.MonkeyPatch) -> None:
    def _send_one(_n: int, _arr: Any, _sz: int) -> int:
        return 1

    monkeypatch.setattr(wa, "_IS_WIN", True)
    monkeypatch.setattr(wa, "_user32", SimpleNamespace(SendInput=_send_one))
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 0)
    monkeypatch.setattr(ctypes, "set_last_error", _noop_any)

    events = [
        wa._key_input(wa.VK_RETURN, down=True),  # pyright: ignore[reportPrivateUsage]
        wa._key_input(wa.VK_RETURN, down=False),  # pyright: ignore[reportPrivateUsage]
    ]
    with pytest.raises(CuopError) as ex:
        wa._send_inputs(events)  # pyright: ignore[reportPrivateUsage]
    assert ex.value.code == "ACTION_FAILED"
    assert ex.value.delivery == "delivery_uncertain"
    assert ex.value.details["physical_delivery_started"] is True


# --- 마우스 클릭 · 가림/마감 거부 · 휠 · 드래그 해제 가드 ---
def test_mouse_click_deadline_and_occlusion_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wa, "guard", _noop_pid)
    monkeypatch.setattr(wa, "SETTLE", 0.0)
    posted: list[list[wa.INPUT]] = []

    def _record(evs: list[wa.INPUT], *, started: bool = False) -> int:
        del started
        posted.append(evs)
        return len(evs)

    monkeypatch.setattr(wa, "_send_inputs", _record)

    # 마감 초과 → 전송 없음
    with pytest.raises(CuopError) as e_dl:
        wa.mouse_click(100, 100, deadline=time.monotonic() - 1.0)
    assert e_dl.value.details["kind"] == "deadline"
    assert e_dl.value.details["physical_delivery_started"] is False
    assert posted == []

    def _owner(_x: float, _y: float) -> int:
        return 222

    def _winfo(_x: float, _y: float) -> tuple[int, int]:
        return (50, 222)

    # 기대 PID 불일치 → 전송 없음
    monkeypatch.setattr(wa, "owner_at", _owner)
    monkeypatch.setattr(wa, "window_info_at", _winfo)
    with pytest.raises(CuopError) as e_pid:
        wa.mouse_click(100, 100, expect=111)
    assert e_pid.value.details["kind"] == "focus_verification"
    assert e_pid.value.details["physical_delivery_started"] is False
    assert posted == []

    # 기대 HWND 불일치 → 전송 없음
    with pytest.raises(CuopError) as e_win:
        wa.mouse_click(100, 100, expect=222, expect_window=99)
    assert e_win.value.details["kind"] == "focus_verification"
    assert posted == []

    # 정상 더블클릭 + 수식키 → VIRTUALDESK | ABSOLUTE + mod down/up 검증
    monkeypatch.setattr(wa, "_virtual_screen", lambda: (-1920, 0, 3840, 1080))
    wa.mouse_click(-960, 540, button="left", count=2, modifiers=["ctrl"], expect=222, expect_window=50)
    assert len(posted) == 1
    evs = posted[0]
    # move + ctrl_down + 2*(down+up) + ctrl_up = 7 events
    assert len(evs) == 7
    assert evs[0].u.mi.dwFlags == (wa.MOUSEEVENTF_MOVE | wa.MOUSEEVENTF_ABSOLUTE | wa.MOUSEEVENTF_VIRTUALDESK)
    assert evs[1].type == wa.INPUT_KEYBOARD and evs[1].u.ki.wVk == wa.VK_CONTROL and evs[1].u.ki.dwFlags == 0
    assert evs[-1].type == wa.INPUT_KEYBOARD and evs[-1].u.ki.dwFlags == wa.KEYEVENTF_KEYUP


def test_mouse_wheel_vertical_and_horizontal_signs(monkeypatch: pytest.MonkeyPatch) -> None:
    def _chk(_x: float, _y: float) -> int:
        return 123

    monkeypatch.setattr(wa, "check_point", _chk)
    monkeypatch.setattr(wa, "_virtual_screen", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(wa, "SETTLE", 0.0)
    posted: list[list[wa.INPUT]] = []

    def _record(evs: list[wa.INPUT], *, started: bool = False) -> int:
        del started
        posted.append(evs)
        return len(evs)

    monkeypatch.setattr(wa, "_send_inputs", _record)

    wa.mouse_wheel(100, 200, dx=2, dy=-3)
    assert len(posted) == 1
    wheel_evs = [e.u.mi for e in posted[0] if e.u.mi.dwFlags in (wa.MOUSEEVENTF_WHEEL, wa.MOUSEEVENTF_HWHEEL)]
    assert len(wheel_evs) == 2
    assert wheel_evs[0].dwFlags == wa.MOUSEEVENTF_WHEEL
    assert ctypes.c_long(wheel_evs[0].mouseData).value == -360
    assert wheel_evs[1].dwFlags == wa.MOUSEEVENTF_HWHEEL
    assert ctypes.c_long(wheel_evs[1].mouseData).value == -240  # dx>0(left) -> -dx*120


def test_drag_releases_mouse_button_on_mid_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _chk(_x: float, _y: float) -> int:
        return 123

    monkeypatch.setattr(wa, "check_point", _chk)
    monkeypatch.setattr(wa, "_virtual_screen", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(wa, "SETTLE", 0.0)
    calls: list[list[int]] = []

    def _fake_send(evs: list[wa.INPUT], *, started: bool = False) -> int:
        flags = [int(e.u.mi.dwFlags) for e in evs]
        calls.append(flags)
        if started and len(calls) == 2:
            raise RuntimeError("injected mid-drag failure")
        return len(evs)

    monkeypatch.setattr(wa, "_send_inputs", _fake_send)
    with pytest.raises(RuntimeError, match="injected mid-drag failure"):
        wa.drag((10, 10), (100, 100), duration_ms=0, drop_delay_ms=0)
    # 마지막 호출이 반드시 LEFTUP 해제 가드여야 함
    assert calls[-1][0] & wa.MOUSEEVENTF_LEFTUP


# --- key_combo 전면 확인 · 확장키 플래그 ---
def test_key_combo_requires_frontmost_and_sets_extended_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wa, "guard", _noop_pid)
    monkeypatch.setattr(wa, "SETTLE", 0.0)
    posted: list[list[wa.INPUT]] = []

    def _record(evs: list[wa.INPUT], *, started: bool = False) -> int:
        del started
        posted.append(evs)
        return len(evs)

    monkeypatch.setattr(wa, "_send_inputs", _record)

    def _is_front(pid: int) -> bool:
        return pid == 500

    fake_uia = SimpleNamespace(frontmost_pid=lambda: 500, allowed=_noop_pid, is_frontmost=_is_front)
    monkeypatch.setattr(wa, "_uia", lambda: fake_uia)

    # 전면이 아닌 pid 지정 → 전송 없이 focus_verification 실패
    with pytest.raises(CuopError) as ex:
        wa.key_combo("ctrl+s", pid=999)
    assert ex.value.code == "ACTION_FAILED"
    assert ex.value.details["kind"] == "focus_verification"
    assert ex.value.details["physical_delivery_started"] is False
    assert posted == []

    # 전면 pid + 확장키(Delete) → KEYEVENTF_EXTENDEDKEY 포함
    wa.key_combo("ctrl+delete", pid=500)
    assert len(posted) == 1
    k = [(e.u.ki.wVk, e.u.ki.dwFlags) for e in posted[0]]
    assert k == [
        (wa.VK_CONTROL, 0),
        (wa.VK_DELETE, wa.KEYEVENTF_EXTENDEDKEY),
        (wa.VK_DELETE, wa.KEYEVENTF_EXTENDEDKEY | wa.KEYEVENTF_KEYUP),
        (wa.VK_CONTROL, wa.KEYEVENTF_KEYUP),
    ]


# --- UIA 패턴 디스패치 · HRESULT 매핑 ---
def test_hr_to_ax_uipi_timeout_hung_and_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    def _hung_true(_el: Any) -> bool:
        return True

    def _hung_false(_el: Any) -> bool:
        return False

    assert wa._hr_to_ax(0) == 0  # pyright: ignore[reportPrivateUsage]
    # UIPI ACCESS_DENIED -> PERM_DENIED (not_delivered, physical_delivery_started=False)
    with pytest.raises(CuopError) as ex:
        wa._hr_to_ax(-2147024891)  # 0x80070005  # pyright: ignore[reportPrivateUsage]
    assert ex.value.code == "PERM_DENIED"
    assert ex.value.delivery == "not_delivered"
    assert ex.value.details["physical_delivery_started"] is False

    # COM 타임아웃 -> -25204 (APP_UNRESPONSIVE)
    assert wa._hr_to_ax(ctypes.c_long(0x80131505).value) == -25204  # pyright: ignore[reportPrivateUsage]
    assert wa._hr_to_ax(ctypes.c_long(0x800705B4).value) == -25204  # pyright: ignore[reportPrivateUsage]
    assert wa._hr_to_ax(ctypes.c_long(0x8001011F).value) == -25204  # pyright: ignore[reportPrivateUsage]

    # 응답 없는 창(IsHungAppWindow) -> -25204
    monkeypatch.setattr(wa, "_is_hung", _hung_true)
    assert wa._hr_to_ax(ctypes.c_long(0x80004005).value, object()) == -25204  # pyright: ignore[reportPrivateUsage]

    # 미지원 -> absent 코드
    monkeypatch.setattr(wa, "_is_hung", _hung_false)
    assert wa._hr_to_ax(ctypes.c_long(0x80004001).value, absent=-25206) == -25206  # pyright: ignore[reportPrivateUsage]
    assert wa._hr_to_ax(ctypes.c_long(0x80040204).value, absent=-25205) == -25205  # pyright: ignore[reportPrivateUsage]


def test_perform_pattern_fallback_order(monkeypatch: pytest.MonkeyPatch) -> None:
    el = object()
    tried: list[int] = []

    def _fake_void(_el: Any, pat_id: int, _iid: str, _slot: int) -> int:
        tried.append(pat_id)
        return 0 if pat_id == wa._PAT_SELECTION_ITEM else wa._ERR_ACTION_UNSUPPORTED  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(wa, "_call_pattern_void", _fake_void)
    assert wa.perform(el, "AXPress") == 0
    assert tried == [wa._PAT_INVOKE, wa._PAT_TOGGLE, wa._PAT_SELECTION_ITEM]  # pyright: ignore[reportPrivateUsage]

    # 모두 미지원이면 -25206 (ABSENT)
    def _unsupported(*_args: Any) -> int:
        return wa._ERR_ACTION_UNSUPPORTED  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(wa, "_call_pattern_void", _unsupported)
    monkeypatch.setattr(wa, "_call_expand_collapse_toggle", _unsupported)
    assert wa.perform(el, "AXPress") in wa.ABSENT
    assert wa.perform(el, "AXShowMenu") in wa.ABSENT

    # ScrollByPage 디스패치
    scroll_calls: list[tuple[int, int]] = []

    def _rec_scroll(_el: Any, h: int, v: int) -> int:
        scroll_calls.append((h, v))
        return 0

    monkeypatch.setattr(wa, "_call_scroll_page", _rec_scroll)
    assert wa.perform(el, "AXScrollUpByPage") == 0
    assert wa.perform(el, "AXScrollDownByPage") == 0
    assert wa.perform(el, "AXScrollLeftByPage") == 0
    assert wa.perform(el, "AXScrollRightByPage") == 0
    assert scroll_calls == [
        (wa._SCROLL_NO_AMOUNT, wa._SCROLL_LARGE_DEC),  # pyright: ignore[reportPrivateUsage]
        (wa._SCROLL_NO_AMOUNT, wa._SCROLL_LARGE_INC),  # pyright: ignore[reportPrivateUsage]
        (wa._SCROLL_LARGE_DEC, wa._SCROLL_NO_AMOUNT),  # pyright: ignore[reportPrivateUsage]
        (wa._SCROLL_LARGE_INC, wa._SCROLL_NO_AMOUNT),  # pyright: ignore[reportPrivateUsage]
    ]


def test_set_attr_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    el = object()
    called: list[tuple[str, Any]] = []

    def _rec_scroll(_el: Any, axis: str, f: float) -> int:
        called.append(("scroll", (axis, f)))
        return 0

    def _rec_range(_el: Any, v: float) -> int:
        called.append(("range", v))
        return 0

    def _rec_val(_el: Any, v: str) -> int:
        called.append(("val", v))
        return 0

    def _rec_focus(_el: Any) -> int:
        called.append(("focus", True))
        return 0

    def _rec_sel(_el: Any, v: bool) -> int:
        called.append(("sel", v))
        return 0

    def _rec_exp(_el: Any, v: bool) -> int:
        called.append(("exp", v))
        return 0

    def _rec_min(_el: Any, v: bool) -> int:
        called.append(("min", v))
        return 0

    monkeypatch.setattr(wa, "_call_set_scroll_percent", _rec_scroll)
    monkeypatch.setattr(wa, "_call_set_range_value", _rec_range)
    monkeypatch.setattr(wa, "_call_set_value", _rec_val)
    monkeypatch.setattr(wa, "_call_set_focus", _rec_focus)
    monkeypatch.setattr(wa, "_call_set_selected", _rec_sel)
    monkeypatch.setattr(wa, "_call_set_expanded", _rec_exp)
    monkeypatch.setattr(wa, "_call_set_minimized", _rec_min)

    sb = SimpleNamespace(el=el, axis="v")
    assert wa.set_attr(sb, "AXValue", 0.5) == 0
    assert wa.set_attr(el, "AXValue", 42.0) == 0
    assert wa.set_attr(el, "AXValue", "안녕") == 0
    assert wa.set_attr(el, "AXSelectedText", "abc") == -25205
    assert wa.set_attr(el, "AXFocused", True) == 0
    assert wa.set_attr(el, "AXFocused", False) == -25205
    assert wa.set_attr(el, "AXSelected", True) == 0
    assert wa.set_attr(el, "AXExpanded", False) == 0
    assert wa.set_attr(el, "AXMinimized", True) == 0
    assert called == [
        ("scroll", ("v", 0.5)),
        ("range", 42.0),
        ("val", "안녕"),
        ("focus", True),
        ("sel", True),
        ("exp", False),
        ("min", True),
    ]


def test_window_info_at_and_number(monkeypatch: pytest.MonkeyPatch) -> None:
    def _cg_windows(on_screen: bool = True) -> list[dict[str, Any]]:
        del on_screen
        return [
            {
                "kCGWindowNumber": 101,
                "kCGWindowOwnerPID": 11,
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 500, "Height": 400},
            },
            {
                "kCGWindowNumber": 102,
                "kCGWindowOwnerPID": 22,
                "kCGWindowBounds": {"X": -1920, "Y": 0, "Width": 1920, "Height": 1080},
            },
        ]

    monkeypatch.setattr(wa, "_uia", lambda: SimpleNamespace(cg_windows=_cg_windows))
    assert wa.window_info_at(100, 100) == (101, 11)
    assert wa.window_at(-500, 500) == 102
    assert wa.window_info_at(9999, 9999) is None

    assert wa.number(0.5) == 0.5
    assert wa.number(3) == 3.0
    assert wa.number(True) is None
    assert wa.number("3") is None


def test_open_surfaces_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_popup(_pid: int) -> bool:
        return False

    monkeypatch.setattr(wa, "_has_open_popup_menu", _no_popup)
    menu_el = SimpleNamespace(role="AXMenu", wid=None)
    dlg_el = SimpleNamespace(subrole="AXDialog", wid=200)
    app_el = SimpleNamespace(children=[menu_el], windows=[dlg_el])

    def _attr_checked(el: Any, name: str) -> tuple[Any, int]:
        if name == "AXChildren":
            return getattr(el, "children", []), 0
        if name == "AXWindows":
            return getattr(el, "windows", []), 0
        if name == "AXRole":
            return getattr(el, "role", None), 0
        if name == "AXSubrole":
            return getattr(el, "subrole", None), 0
        return None, -25205

    def _make_app(_pid: int) -> Any:
        return app_el

    def _is_el(_el: Any) -> bool:
        return True

    def _owner_checked(_el: Any) -> tuple[int, int]:
        return (0, 55)

    def _wnum(el: Any) -> int | None:
        val: int | None = getattr(el, "wid", None)
        return val

    def _valid_seq(val: Any) -> bool:
        return isinstance(val, list | tuple)

    fake_uia = SimpleNamespace(
        AXUIElementCreateApplication=_make_app,
        _cg_owners_checked=lambda: ({200: 55}, True),
        is_ax_element=_is_el,
        _owner_pid_checked=_owner_checked,
        window_number=_wnum,
        is_valid_children_seq=_valid_seq,
        attr_checked=_attr_checked,
    )
    monkeypatch.setattr(wa, "_uia", lambda: fake_uia)
    surfs, complete = wa.open_surfaces_checked(55, None)
    assert complete is True
    assert surfs == ["menu", "alert"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows live smoke check")
def test_live_windows_readonly_primitives() -> None:
    vx, vy, vw, vh = wa._virtual_screen()  # pyright: ignore[reportPrivateUsage]
    assert vw > 0 and vh > 0
    assert isinstance(vx, int) and isinstance(vy, int)

    hp = wa.host_pid()
    assert hp != os.getpid()

    # ElementFromPoint가 크래시 없이 응답
    el, pid = wa.element_at(vx + 10, vy + 10)
    assert el is None or isinstance(pid, int) or pid is None
