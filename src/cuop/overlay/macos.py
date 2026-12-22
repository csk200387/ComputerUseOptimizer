# pyright: basic
# pyright: reportAttributeAccessIssue=false
"""HUD · 커서 렌더러 — `python -m cuop.overlay.macos <socket>`.

클릭이 통과하고, 앞으로 나오지 않고, 기본 설정(`CUOP_OVERLAY_RECORD` 미설정)에서는 화면 캡처에 찍히지 않는다.

- 오른쪽 위 패널: 단계 번호 · 명령 · 대상(role · 이름) · 결과, 최근 단계 5줄.
- 대상 강조: 대상 영역에 색 테두리 창을 잠깐(1.4초) 띄운다.
- 가상 커서 · 클릭 파문: 대상 중심(또는 `point`)으로 부드럽게 이동(60fps ease-out cubic)하고 클릭 파문을 그린다.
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
CURSOR_W, CURSOR_H = 88, 38
CURSOR_TIP_X, CURSOR_TIP_Y = 6.0, 32.0
RIPPLE_SIZE = 92.0
GLIDE_DURATION = 0.22
RIPPLE_DURATION = 0.48
MARK_DURATION = 1.4
CURSOR_IDLE_HIDE = 5.0
HUD_IDLE_HIDE = 8.0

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


def _start_app(path: Path) -> None:
    import objc
    from AppKit import (
        NSApplication,
        NSBackingStoreBuffered,
        NSBezierPath,
        NSColor,
        NSFont,
        NSMakePoint,
        NSMakeRect,
        NSPanel,
        NSScreen,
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

    class _CursorView(NSView):
        """전기 파랑 벡터 포인터 + 우측 소형 'CUOP' 배지."""

        def drawRect_(self, rect):  # noqa: N802
            # 포인터 꼭짓점이 (CURSOR_TIP_X, CURSOR_TIP_Y) = (6, 32)에 정확히 맞는다
            pts = [
                (6.0, 32.0),
                (6.0, 11.5),
                (11.0, 16.5),
                (14.5, 9.5),
                (17.8, 11.1),
                (14.4, 18.0),
                (21.5, 18.0),
            ]
            # 은은한 그림자
            shadow = NSBezierPath.bezierPath()
            shadow.moveToPoint_(NSMakePoint(pts[0][0] + 1.2, pts[0][1] - 1.5))
            for px, py in pts[1:]:
                shadow.lineToPoint_(NSMakePoint(px + 1.2, py - 1.5))
            shadow.closePath()
            NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.35).setFill()
            shadow.fill()

            # 화살표 본체 + 흰색 외곽선
            arrow = NSBezierPath.bezierPath()
            arrow.moveToPoint_(NSMakePoint(*pts[0]))
            for px, py in pts[1:]:
                arrow.lineToPoint_(NSMakePoint(px, py))
            arrow.closePath()
            arrow.setLineJoinStyle_(1)  # NSRoundLineJoinStyle
            NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.98).setStroke()
            arrow.setLineWidth_(3.2)
            arrow.stroke()
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*ACCENT, 0.98).setFill()
            arrow.fill()

            # 우측 소형 'CUOP' 배지
            pill_rect = NSMakeRect(24.0, 7.0, 50.0, 18.0)
            pill = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(pill_rect, 9.0, 9.0)
            NSColor.colorWithCalibratedRed_green_blue_alpha_(0.07, 0.10, 0.18, 0.92).setFill()
            pill.fill()
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*ACCENT, 0.95).setStroke()
            pill.setLineWidth_(1.5)
            pill.stroke()
            attrs = {
                "NSFont": NSFont.boldSystemFontOfSize_(10.0),
                "NSColor": NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.98),
            }
            NSString.stringWithString_("CUOP").drawAtPoint_withAttributes_(NSMakePoint(34.0, 9.5), attrs)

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

    share_mode = sharing_type()
    panel_idle_hide = hud_idle_hide()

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

    class HUD:
        def __init__(self) -> None:
            self.recent: list[str] = []
            self.last = time.monotonic()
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
            self.mark_until = 0.0

            # 클릭 파문 링
            self.ripple = _panel(NSMakeRect(0, 0, RIPPLE_SIZE, RIPPLE_SIZE), level_offset=1)
            self.ripple_view = _RippleView.alloc().initWithFrame_(NSMakeRect(0, 0, RIPPLE_SIZE, RIPPLE_SIZE))
            self.ripple.setContentView_(self.ripple_view)
            self.ripple_start = 0.0

            # 가상 커서 (가장 위)
            self.cursor = _panel(NSMakeRect(0, 0, CURSOR_W, CURSOR_H), level_offset=2)
            self.cursor.setContentView_(_CursorView.alloc().initWithFrame_(NSMakeRect(0, 0, CURSOR_W, CURSOR_H)))
            self.cursor_pos: tuple[float, float] | None = None
            self.anim_from: tuple[float, float] | None = None
            self.anim_to: tuple[float, float] | None = None
            self.anim_start = 0.0
            self.cursor_until = 0.0
            self.active = False
            self.panel_until = 0.0

        def _hide_all(self) -> None:
            self.panel.orderOut_(None)
            self.mark.orderOut_(None)
            self.ripple.orderOut_(None)
            self.cursor.orderOut_(None)
            self.active = False
            self.panel_until = 0.0
            self.mark_until = 0.0
            self.ripple_start = 0.0
            self.cursor_until = 0.0

        def _place_cursor(self, ax: float, ay: float) -> None:
            ox = ax - CURSOR_TIP_X
            oy = _screen_h() - ay - CURSOR_TIP_Y
            self.cursor.setFrameOrigin_(NSMakePoint(ox, oy))
            self.cursor.orderFrontRegardless()
            self.cursor_pos = (ax, ay)

        def _move_cursor(self, ax: float, ay: float, *, ripple: bool = False) -> None:
            now = time.monotonic()
            if self.cursor_pos is None:
                self._place_cursor(ax, ay)
                self.anim_from = None
                self.anim_to = None
            else:
                self.anim_from = self.cursor_pos
                self.anim_to = (ax, ay)
                self.anim_start = now
            self.cursor_until = now + CURSOR_IDLE_HIDE
            if ripple:
                ox = ax - RIPPLE_SIZE / 2.0
                oy = _screen_h() - ay - RIPPLE_SIZE / 2.0
                self.ripple.setFrameOrigin_(NSMakePoint(ox, oy))
                self.ripple_view.progress = 0.0
                self.ripple_view.setNeedsDisplay_(True)
                self.ripple.orderFrontRegardless()
                self.ripple_start = now

        def handle(self, msg: dict) -> None:
            now = time.monotonic()
            self.last = now
            if msg.get("kind") == "quit":
                AppHelper.stopEventLoop()
                return
            if msg.get("kind") == "hide":
                self._hide_all()
                return
            step, cmd, label = msg.get("step"), msg.get("command", "?"), msg.get("label") or ""
            pt = target_point(msg)
            if msg.get("phase") == "start":
                self.active = True
                self.panel_until = 0.0
                self.head.setStringValue_(
                    f"CUOP · step {step}" + (f" · {msg['session']}" if msg.get("session") else "")
                )
                self.now.setStringValue_(f"▶ {cmd} {label}")
                if b := msg.get("bounds"):
                    self._highlight(b)
                if pt is not None:
                    self._move_cursor(pt[0], pt[1], ripple=str(cmd) in CLICK_COMMANDS)
                self.panel.orderFrontRegardless()
                return
            self.active = False
            self.panel_until = now + panel_idle_hide
            badge = "✓" if msg.get("ok") else f"✗ {msg.get('code') or ''}"
            line = f"{step:>3} {badge} {cmd} {label}"
            self.now.setStringValue_(f"{badge} {cmd} {label}" + (f"  {msg['ms']} ms" if msg.get("ms") else ""))
            self.recent = [line, *self.recent][:5]
            for row, text in zip(self.rows, [*self.recent, *[""] * 5], strict=False):
                row.setStringValue_(text)
            if pt is not None and self.cursor_pos != pt:
                self._move_cursor(pt[0], pt[1], ripple=str(cmd) in CLICK_COMMANDS)
            self.panel.orderFrontRegardless()

        def _highlight(self, b: dict) -> None:
            pad = 4
            x, y, w, h = (
                b["x"] - pad,
                b["y"] - pad,
                b.get("width", b.get("w", 0)) + 2 * pad,
                b.get("height", b.get("h", 0)) + 2 * pad,
            )
            self.mark.setFrame_display_(NSMakeRect(x, _screen_h() - y - h, w, h), True)  # AX(왼쪽 위 원점) → Cocoa
            self.mark.contentView().setFrame_(NSMakeRect(0, 0, w, h))
            self.mark.orderFrontRegardless()
            self.mark_until = time.monotonic() + MARK_DURATION

        def tick(self) -> None:
            now = time.monotonic()
            animating = False

            # 1) 커서 부드러운 이동 보간
            if self.anim_from is not None and self.anim_to is not None:
                t = (now - self.anim_start) / GLIDE_DURATION
                if t >= 1.0:
                    self._place_cursor(self.anim_to[0], self.anim_to[1])
                    self.anim_from = None
                    self.anim_to = None
                else:
                    e = ease_out_cubic(t)
                    nx = self.anim_from[0] + (self.anim_to[0] - self.anim_from[0]) * e
                    ny = self.anim_from[1] + (self.anim_to[1] - self.anim_from[1]) * e
                    self._place_cursor(nx, ny)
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

            # 3) 강조 테두리 · 유휴 커서 · 유휴 HUD 패널 자동 숨김
            if self.mark_until and now > self.mark_until:
                self.mark.orderOut_(None)
                self.mark_until = 0.0
            if self.cursor_until and now > self.cursor_until:
                self.cursor.orderOut_(None)
                self.cursor_until = 0.0
            if not self.active and self.panel_until and now > self.panel_until:
                self.panel.orderOut_(None)
                self.panel_until = 0.0
            if now - self.last > IDLE_EXIT:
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
