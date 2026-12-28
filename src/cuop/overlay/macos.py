# pyright: basic
# pyright: reportAttributeAccessIssue=false
"""HUD · PC 커서 배지 렌더러 — `python -m cuop.overlay.macos <socket>`.

클릭이 통과하고, 앞으로 나오지 않고, 기본 설정(`CUOP_OVERLAY_RECORD` 미설정)에서는 화면 캡처에 찍히지 않는다.

- 오른쪽 위 패널: 단계 번호 · 명령 · 대상(role · 이름) · 결과, 최근 단계 5줄.
- 대상 강조: 대상 영역에 색 테두리 창을 잠깐(1.4초) 띄운다.
- CUOP 배지: HUD 표시 중 실제 PC 커서 아래를 약 60fps로 따라간다(화면 아래쪽에서는 위로 배치).
- 클릭 파문: 대상 중심(또는 `point`)에서 그린다.
- accessory 앱(Dock 아이콘 없음) · 비활성 패널 · ignoresMouseEvents · sharingType none(녹화 시 `CUOP_OVERLAY_RECORD=1`).
- 10분 동안 이벤트가 없으면 끝난다. 이벤트 = JSON {kind, phase, step, command, label, bounds, point, ok, code}.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path

IDLE_EXIT = 600
W, LINE = 380, 18
ACCENT = (0.20, 0.52, 1.0)
BADGE_W, BADGE_H = 60, 26
BADGE_OFFSET_X = 6.0
BADGE_OFFSET_Y = 24.0
RIPPLE_SIZE = 92.0
RIPPLE_DURATION = 0.48
MARK_DURATION = 1.4
HUD_IDLE_HIDE = 5.0
STALE_ACTIVE_HIDE = 120.0

CLICK_COMMANDS = frozenset(
    {
        "click",
        "double-click",
        "triple-click",
        "right-click",
        "mouse-click",
        "check",
        "uncheck",
        "toggle",
        "select",
        "expand",
        "collapse",
    }
)


def ease_out_cubic(t: float) -> float:
    t = 0.0 if t < 0.0 else 1.0 if t > 1.0 else t
    inv = 1.0 - t
    return 1.0 - inv * inv * inv


def badge_origin(mx: float, my: float, screen_frame: tuple[float, float, float, float]) -> tuple[float, float]:
    """Cocoa 전역 화면 좌표에서 실제 커서 아래 배지 창의 원점을 계산한다."""
    sx, sy, sw, sh = screen_frame
    ox = mx + BADGE_OFFSET_X - BADGE_W / 2.0
    oy = my - BADGE_OFFSET_Y - BADGE_H
    if oy < sy + 4.0:
        oy = my + 8.0
    min_x, min_y = sx + 4.0, sy + 4.0
    max_x = max(min_x, sx + sw - BADGE_W - 4.0)
    max_y = max(min_y, sy + sh - BADGE_H - 4.0)
    return (min(max(ox, min_x), max_x), min(max(oy, min_y), max_y))


def target_point(msg: Mapping[str, object]) -> tuple[float, float] | None:
    """이벤트에서 AX 기준 화면 좌표(x, y)를 추출한다(`point` 우선, 없으면 `bounds` 중심)."""
    pt = msg.get("point")
    if isinstance(pt, Mapping):
        x, y = pt.get("x"), pt.get("y")
        if isinstance(x, (int, float)) and isinstance(y, (int, float)):
            return (float(x), float(y))
    b = msg.get("bounds")
    if isinstance(b, Mapping):
        x, y = b.get("x"), b.get("y")
        w = b.get("width", b.get("w", 0))
        h = b.get("height", b.get("h", 0))
        if (
            isinstance(x, (int, float))
            and isinstance(y, (int, float))
            and isinstance(w, (int, float))
            and isinstance(h, (int, float))
        ):
            return (float(x) + float(w) / 2.0, float(y) + float(h) / 2.0)
    return None


def bounds_rect(b: object) -> tuple[float, float, float, float] | None:
    """bounds 매핑을 (x, y, w, h) 실수 튜플로 정규화한다. 형식이 틀리면 None."""
    if not isinstance(b, Mapping):
        return None
    bx, by = b.get("x"), b.get("y")
    bw, bh = b.get("width", b.get("w", 0)), b.get("height", b.get("h", 0))
    if (
        not isinstance(bx, (int, float))
        or isinstance(bx, bool)
        or not isinstance(by, (int, float))
        or isinstance(by, bool)
        or not isinstance(bw, (int, float))
        or isinstance(bw, bool)
        or not isinstance(bh, (int, float))
        or isinstance(bh, bool)
    ):
        return None
    return (float(bx), float(by), float(bw), float(bh))


def sharing_type(env: Mapping[str, str] | None = None) -> int:
    """기본 0(NSWindowSharingNone — 에이전트 스크린샷 비노출). 데모 녹화용 `CUOP_OVERLAY_RECORD=1`이면 1(ReadOnly)."""
    src = os.environ if env is None else env
    return 1 if src.get("CUOP_OVERLAY_RECORD") in ("1", "on", "true") else 0


def hud_idle_hide(env: Mapping[str, str] | None = None) -> float:
    """마지막 단계 완료 후 HUD 패널을 자동으로 숨길 때까지의 유휴 시간(초). `CUOP_OVERLAY_IDLE_HIDE`로 조정."""
    src = os.environ if env is None else env
    raw = src.get("CUOP_OVERLAY_IDLE_HIDE")
    if raw is None or not raw.strip():
        return HUD_IDLE_HIDE
    try:
        return max(0.5, float(raw))
    except ValueError:
        return HUD_IDLE_HIDE


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


_OperationKey = str | tuple[int | None, str, str]


def _operation_identity(msg: Mapping[str, object]) -> tuple[_OperationKey, int | None]:
    raw_pid = msg.get("pid")
    pid = raw_pid if isinstance(raw_pid, int) and raw_pid > 0 else None
    op = msg.get("op")
    # 구버전 end에는 session이 없으므로 step · command · pid로 짝을 찾는다.
    key = op if isinstance(op, str) else (pid, str(msg.get("step")), str(msg.get("command")))
    return key, pid


class HUDState:
    """HUD 표시 수명과 실행 중인 단계 관리(AppKit 없이 테스트 가능). Windows 렌더러도 쓴다."""

    pid_alive = staticmethod(_pid_alive)  # Windows는 바꿔 끼운다 — 거기서 os.kill(pid, 0)은 Ctrl+C 전송이다

    def __init__(self, panel_idle_hide: float | None = None) -> None:
        self.panel_idle_hide = hud_idle_hide() if panel_idle_hide is None else panel_idle_hide
        self.visible = False
        self.last = time.monotonic()
        self.panel_until = 0.0
        self.mark_until = 0.0
        self.ripple_start = 0.0
        self.session: str | None = None
        self.in_flight: dict[_OperationKey, tuple[int | None, float, str | None]] = {}
        self.rippled_ops: dict[_OperationKey, tuple[float, float]] = {}
        self.highlighted_ops: dict[_OperationKey, tuple[float, float, float, float]] = {}

    def _hide_all(self) -> None:
        self.visible = False
        self.in_flight.clear()
        self.session = None
        self.panel_until = 0.0
        self.mark_until = 0.0
        self.ripple_start = 0.0
        self.rippled_ops.clear()
        self.highlighted_ops.clear()

    def highlight_bounds(self, msg: Mapping[str, object]) -> tuple[float, float, float, float] | None:
        """강조 테두리 갱신 대상 bounds. start에서는 기록·반환하고, end에서는 start와 다를 때만 반환한다."""
        key, _ = _operation_identity(msg)
        rect = bounds_rect(msg.get("bounds"))
        if msg.get("phase") == "start":
            if rect is not None:
                self.highlighted_ops[key] = rect
            return rect
        started = self.highlighted_ops.pop(key, None)
        if rect is not None and rect != started:
            return rect
        return None

    def handle_event(self, msg: Mapping[str, object], now: float) -> bool:
        """렌더링할 유효한 단계 이벤트만 True. hide는 즉시 모든 표시를 닫는다."""
        session = msg.get("session")
        sid = session if isinstance(session, str) else None
        if msg.get("kind") == "hide":
            if sid is None or (self.session in (None, sid) and all(op[2] == sid for op in self.in_flight.values())):
                self._hide_all()
                self.last = now
            return False
        if msg.get("kind") != "step" or msg.get("command") == "mcp":
            return False

        key, pid = _operation_identity(msg)
        if msg.get("phase") == "start":
            self.in_flight[key] = (pid, now, sid)
            self.visible = True
            self.session = sid
            self.panel_until = 0.0
        elif msg.get("phase") == "end":
            finished = self.in_flight.pop(key, None)
            if finished is None:  # hide 이후 지연 도착한 end 등으로 다시 표시하지 않는다
                return False
            if self.in_flight:
                self.session = next(reversed(self.in_flight.values()))[2]
            else:
                self.session = finished[2]
                self.panel_until = now + self.panel_idle_hide
        else:
            return False
        self.last = now
        return True

    def tick(self, now: float) -> None:
        for key, (pid, started, _) in tuple(self.in_flight.items()):
            if (pid is not None and not self.pid_alive(pid)) or (pid is None and now - started >= STALE_ACTIVE_HIDE):
                del self.in_flight[key]
                self.rippled_ops.pop(key, None)
                self.highlighted_ops.pop(key, None)
                if not self.in_flight:
                    self._hide_all()
                    return
                self.session = next(reversed(self.in_flight.values()))[2]
        if not self.in_flight and self.panel_until and now >= self.panel_until:
            self._hide_all()


def _start_app(path: Path) -> None:
    import objc
    from AppKit import (
        NSApplication,
        NSBackingStoreBuffered,
        NSBezierPath,
        NSColor,
        NSEvent,
        NSFont,
        NSFontAttributeName,
        NSForegroundColorAttributeName,
        NSGraphicsContext,
        NSMakePoint,
        NSMakeRect,
        NSPanel,
        NSRect,
        NSScreen,
        NSShadow,
        NSStatusWindowLevel,
        NSString,
        NSTextField,
        NSView,
        NSWindowCollectionBehaviorCanJoinAllSpaces,
        NSWindowCollectionBehaviorFullScreenAuxiliary,
        NSWindowCollectionBehaviorIgnoresCycle,
        NSWindowCollectionBehaviorStationary,
        NSWindowStyleMaskBorderless,
        NSWindowStyleMaskNonactivatingPanel,
    )
    from PyObjCTools import AppHelper

    class _Rounded(NSView):
        """둥근 사각형을 직접 그린다(CALayer 색은 PyObjC에서 CGColor 포인터라 쓰지 않는다)."""

        def initWithFrame_fill_stroke_(self, frame, fill, stroke):  # noqa: N802 — Objective-C 선택자
            self = objc.super(_Rounded, self).initWithFrame_(frame)
            if self is not None:
                self.fill, self.stroke = fill, stroke
            return self

        def drawRect_(self, rect):  # noqa: N802
            b = self.bounds()
            inner = ((b.origin.x + 2, b.origin.y + 2), (b.size.width - 4, b.size.height - 4))
            path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(inner, 9, 9)
            if self.fill is not None:
                self.fill.setFill()
                path.fill()
            if self.stroke is not None:
                self.stroke.setStroke()
                path.setLineWidth_(3)
                path.stroke()

    class _BadgeView(NSView):
        """실제 PC 커서에 붙는 소형 'CUOP' 배지."""

        def drawRect_(self, rect: NSRect) -> None:  # noqa: N802
            pill_rect = NSMakeRect(4.0, 3.0, 52.0, 20.0)
            pill = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(pill_rect, 10.0, 10.0)
            NSGraphicsContext.saveGraphicsState()
            shadow = NSShadow.alloc().init()
            shadow.setShadowOffset_((0.0, -1.0))
            shadow.setShadowBlurRadius_(1.0)
            shadow.setShadowColor_(NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.35))
            shadow.set()
            NSColor.colorWithCalibratedRed_green_blue_alpha_(0.07, 0.10, 0.18, 0.92).setFill()
            pill.fill()
            NSGraphicsContext.restoreGraphicsState()
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*ACCENT, 0.95).setStroke()
            pill.setLineWidth_(1.5)
            pill.stroke()
            attrs = {
                NSFontAttributeName: NSFont.boldSystemFontOfSize_(10.0),
                NSForegroundColorAttributeName: NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.98),
            }
            label = NSString.stringWithString_("CUOP")
            size = label.sizeWithAttributes_(attrs)
            origin = NSMakePoint((BADGE_W - size.width) / 2.0, (BADGE_H - size.height) / 2.0)
            label.drawAtPoint_withAttributes_(origin, attrs)

    class _RippleView(NSView):
        """클릭 지점에서 번지는 이중 파문 링."""

        def initWithFrame_(self, frame):  # noqa: N802
            self = objc.super(_RippleView, self).initWithFrame_(frame)
            if self is not None:
                self.progress = 1.0
            return self

        def drawRect_(self, rect):  # noqa: N802
            p = float(self.progress)
            if p >= 1.0 or p < 0.0:
                return
            cx = RIPPLE_SIZE / 2.0
            cy = RIPPLE_SIZE / 2.0
            eased = ease_out_cubic(p)
            alpha = max(0.0, 1.0 - p)

            # 내부 부드러운 플래시
            r_in = 5.0 + 18.0 * eased
            inner = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(cx - r_in, cy - r_in, r_in * 2, r_in * 2))
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*ACCENT, 0.24 * alpha).setFill()
            inner.fill()

            # 주 파문 링
            r1 = 6.0 + 34.0 * eased
            ring1 = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(cx - r1, cy - r1, r1 * 2, r1 * 2))
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*ACCENT, 0.95 * alpha).setStroke()
            ring1.setLineWidth_(3.0 * (1.0 - 0.45 * p))
            ring1.stroke()

            # 2차 후행 링
            if p > 0.16:
                p2 = min(1.0, (p - 0.16) / 0.84)
                r2 = 5.0 + 28.0 * ease_out_cubic(p2)
                ring2 = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(cx - r2, cy - r2, r2 * 2, r2 * 2))
                NSColor.colorWithCalibratedRed_green_blue_alpha_(0.55, 0.78, 1.0, 0.85 * (1.0 - p2)).setStroke()
                ring2.setLineWidth_(1.8)
                ring2.stroke()

    def _screen_h() -> float:
        return NSScreen.screens()[0].frame().size.height

    def _screen_frame_for(mx: float, my: float) -> tuple[float, float, float, float]:
        screens = NSScreen.screens()
        f = screens[0].frame()
        for screen in screens:
            candidate = screen.frame()
            sx, sy = candidate.origin.x, candidate.origin.y
            if sx <= mx < sx + candidate.size.width and sy <= my < sy + candidate.size.height:
                f = candidate
                break
        return f.origin.x, f.origin.y, f.size.width, f.size.height

    share_mode = sharing_type()

    def _panel(rect, level_offset: int = 0) -> NSPanel:
        p = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel, NSBackingStoreBuffered, False
        )
        p.setLevel_(NSStatusWindowLevel + level_offset)
        p.setOpaque_(False)
        p.setBackgroundColor_(NSColor.clearColor())
        p.setIgnoresMouseEvents_(True)
        p.setHasShadow_(False)
        p.setHidesOnDeactivate_(False)
        p.setCanHide_(False)
        p.setSharingType_(share_mode)  # 기본 NSWindowSharingNone; 데모 녹화 시 CUOP_OVERLAY_RECORD=1
        p.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorStationary
            | NSWindowCollectionBehaviorIgnoresCycle | NSWindowCollectionBehaviorFullScreenAuxiliary
        )  # fmt: skip
        return p

    def _label(text: str, y: float, size: float, alpha: float = 1.0, bold: bool = False) -> NSTextField:
        f = NSTextField.alloc().initWithFrame_(NSMakeRect(12, y, W - 24, LINE + 2))
        f.setStringValue_(text)
        f.setBezeled_(False)
        f.setDrawsBackground_(False)
        f.setEditable_(False)
        f.setSelectable_(False)
        f.setTextColor_(NSColor.colorWithCalibratedWhite_alpha_(1.0, alpha))
        f.setFont_(NSFont.boldSystemFontOfSize_(size) if bold else NSFont.monospacedSystemFontOfSize_weight_(size, 0.0))
        f.cell().setLineBreakMode_(4)  # 끝을 …로
        return f

    class HUD(HUDState):
        def __init__(self) -> None:
            super().__init__()
            self.recent: list[str] = []
            frame = NSScreen.screens()[0].visibleFrame()
            h = LINE * 8 + 16
            self.panel = _panel(
                NSMakeRect(
                    frame.origin.x + frame.size.width - W - 12,
                    frame.origin.y + frame.size.height - h - 12,
                    W,
                    h,
                )
            )
            self.box = _Rounded.alloc().initWithFrame_fill_stroke_(
                NSMakeRect(0, 0, W, h), NSColor.colorWithCalibratedWhite_alpha_(0.08, 0.84), None
            )
            self.panel.setContentView_(self.box)
            self.head = _label("CUOP · waiting for the agent", h - LINE - 10, 12, bold=True)
            self.now = _label("", h - 2 * LINE - 14, 12)
            self.rows = [_label("", h - (3 + i) * LINE - 18, 11, 0.62) for i in range(5)]
            for v in (self.head, self.now, *self.rows):
                self.box.addSubview_(v)

            # 대상 강조 테두리
            self.mark = _panel(NSMakeRect(0, 0, 10, 10), level_offset=0)
            mv = _Rounded.alloc().initWithFrame_fill_stroke_(
                NSMakeRect(0, 0, 10, 10),
                NSColor.colorWithCalibratedRed_green_blue_alpha_(*ACCENT, 0.14),
                NSColor.colorWithCalibratedRed_green_blue_alpha_(*ACCENT, 0.95),
            )
            self.mark.setContentView_(mv)

            # 클릭 파문 링
            self.ripple = _panel(NSMakeRect(0, 0, RIPPLE_SIZE, RIPPLE_SIZE), level_offset=1)
            self.ripple_view = _RippleView.alloc().initWithFrame_(NSMakeRect(0, 0, RIPPLE_SIZE, RIPPLE_SIZE))
            self.ripple.setContentView_(self.ripple_view)

            # 실제 PC 커서를 따라가는 CUOP 배지 (가장 위)
            self.badge = _panel(NSMakeRect(0, 0, BADGE_W, BADGE_H), level_offset=2)
            self.badge.setContentView_(_BadgeView.alloc().initWithFrame_(NSMakeRect(0, 0, BADGE_W, BADGE_H)))
            self.badge_origin_pos: tuple[float, float] | None = None
            self.badge_shown = False

        def _hide_all(self) -> None:
            super()._hide_all()
            self.panel.orderOut_(None)
            self.mark.orderOut_(None)
            self.ripple.orderOut_(None)
            self.badge.orderOut_(None)
            self.badge_origin_pos = None
            self.badge_shown = False

        def _sync_badge(self) -> None:
            loc = NSEvent.mouseLocation()
            origin = badge_origin(loc.x, loc.y, _screen_frame_for(loc.x, loc.y))
            if origin != self.badge_origin_pos:
                self.badge.setFrameOrigin_(NSMakePoint(*origin))
                self.badge_origin_pos = origin
            if not self.badge_shown:
                self.badge.orderFrontRegardless()
                self.badge_shown = True

        def _trigger_ripple(self, ax: float, ay: float) -> None:
            ox = ax - RIPPLE_SIZE / 2.0
            oy = _screen_h() - ay - RIPPLE_SIZE / 2.0
            self.ripple.setFrameOrigin_(NSMakePoint(ox, oy))
            self.ripple_view.progress = 0.0
            self.ripple_view.setNeedsDisplay_(True)
            self.ripple.orderFrontRegardless()
            self.ripple_start = time.monotonic()

        def handle(self, msg: dict) -> None:
            if msg.get("kind") == "quit":
                self._hide_all()
                AppHelper.stopEventLoop()
                return
            if not self.handle_event(msg, time.monotonic()):
                return
            self._sync_badge()
            step, cmd, label = msg.get("step"), msg.get("command", "?"), msg.get("label") or ""
            pt = target_point(msg)
            key, _ = _operation_identity(msg)
            if msg.get("phase") == "start":
                self.head.setStringValue_(
                    f"CUOP · step {step}" + (f" · {msg['session']}" if msg.get("session") else "")
                )
                self.now.setStringValue_(f"▶ {cmd} {label}")
                if (hb := self.highlight_bounds(msg)) is not None:
                    self._highlight(hb)
                if pt is not None and str(cmd) in CLICK_COMMANDS:
                    self._trigger_ripple(*pt)
                    self.rippled_ops[key] = pt
                self.panel.orderFrontRegardless()
                return
            badge = "✓" if msg.get("ok") else f"✗ {msg.get('code') or ''}"
            line = f"{step:>3} {badge} {cmd} {label}"
            self.now.setStringValue_(f"{badge} {cmd} {label}" + (f"  {msg['ms']} ms" if msg.get("ms") else ""))
            self.recent = [line, *self.recent][:5]
            for row, text in zip(self.rows, [*self.recent, *[""] * 5], strict=False):
                row.setStringValue_(text)
            if (hb := self.highlight_bounds(msg)) is not None:
                self._highlight(hb)
            started_pt = self.rippled_ops.pop(key, None)
            if pt is not None and str(cmd) in CLICK_COMMANDS and started_pt != pt:
                self._trigger_ripple(*pt)
            self.panel.orderFrontRegardless()

        def _highlight(self, b: object) -> None:
            rect_f = b if isinstance(b, tuple) and len(b) == 4 else bounds_rect(b)
            if rect_f is None:
                return
            pad = 4
            x, y, w, h = rect_f[0] - pad, rect_f[1] - pad, rect_f[2] + 2 * pad, rect_f[3] + 2 * pad
            self.mark.setFrame_display_(NSMakeRect(x, _screen_h() - y - h, w, h), True)  # AX(왼쪽 위 원점) → Cocoa
            self.mark.contentView().setFrame_(NSMakeRect(0, 0, w, h))
            self.mark.orderFrontRegardless()
            self.mark_until = time.monotonic() + MARK_DURATION

        def tick(self, now: float | None = None) -> None:
            now = time.monotonic() if now is None else now
            super().tick(now)
            animating = False

            # 1) HUD 표시 중 실제 PC 커서 추적
            if self.visible:
                self._sync_badge()
                animating = True

            # 2) 클릭 파문 애니메이션
            if self.ripple_start > 0.0:
                p = (now - self.ripple_start) / RIPPLE_DURATION
                if p >= 1.0:
                    self.ripple.orderOut_(None)
                    self.ripple_view.progress = 1.0
                    self.ripple_start = 0.0
                else:
                    self.ripple_view.progress = p
                    self.ripple_view.setNeedsDisplay_(True)
                    animating = True

            # 3) 강조 테두리 자동 숨김 (전체 유휴 숨김은 HUDState에서 처리)
            if self.mark_until and now > self.mark_until:
                self.mark.orderOut_(None)
                self.mark_until = 0.0
            if not self.in_flight and now - self.last > IDLE_EXIT:
                self._hide_all()
                AppHelper.stopEventLoop()
                return
            AppHelper.callLater(0.016 if animating else 0.15, self.tick)

    if path.exists():
        path.unlink()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind(str(path))
    os.chmod(path, 0o600)
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(1)  # accessory: Dock · 앱 전환기에 없음, 활성화하지 않는다
    hud = HUD()

    def pump() -> None:
        while True:
            data = sock.recv(65536)
            try:
                msg = json.loads(data)
            except ValueError:
                continue
            AppHelper.callAfter(hud.handle, msg)

    threading.Thread(target=pump, daemon=True).start()
    AppHelper.callLater(0.15, hud.tick)
    try:
        AppHelper.runEventLoop(installInterrupt=True, pdb=False)
    finally:
        path.unlink(missing_ok=True)


def main() -> None:
    _start_app(Path(sys.argv[1]))


if __name__ == "__main__":
    main()
