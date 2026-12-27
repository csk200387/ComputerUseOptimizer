# pyright: basic
# pyright: reportAttributeAccessIssue=false
"""HUD · PC 커서 배지 렌더러(Windows) — `python -m cuop.overlay.windows <window class>`.

표시 내용 · 수명은 `overlay.macos`와 같다(상태 관리는 `HUDState` 공유). 다른 점:

- 이벤트는 소켓 대신 메시지 전용 창의 `WM_COPYDATA`로 받는다(Windows Python에는 AF_UNIX가 없다).
- 좌표는 물리 픽셀 · 왼쪽 위 원점(Per-Monitor V2) — Windows 수집기의 bounds와 같다. 크기만 모니터 배율을 따른다.
- 순수 ctypes: 레이어드 창 + GDI+. 클릭이 통과하고, 활성화되지 않고, 작업 표시줄 · Alt+Tab에 없다.
- 기본은 `WDA_EXCLUDEFROMCAPTURE`로 화면 캡처에서 빠진다. 설정에 실패하면 캡처를 오염시키지 않도록 띄우지 않는다.
"""

from __future__ import annotations

import ctypes
import json
import sys
import time
from collections.abc import Callable, Mapping
from ctypes import wintypes as wt

from cuop.overlay.macos import (
    ACCENT,
    BADGE_H,
    BADGE_OFFSET_X,
    BADGE_OFFSET_Y,
    BADGE_W,
    CLICK_COMMANDS,
    IDLE_EXIT,
    LINE,
    MARK_DURATION,
    RIPPLE_DURATION,
    RIPPLE_SIZE,
    HUDState,
    W,
    _operation_identity,
    ease_out_cubic,
    sharing_type,
    target_point,
)

Rect = tuple[float, float, float, float]
H = LINE * 8 + 16
MAX_MESSAGE = 65536
WDA_NONE = 0
WDA_EXCLUDEFROMCAPTURE = 0x11


def display_affinity(env: Mapping[str, str] | None = None) -> int:
    """기본은 화면 캡처 제외(`WDA_EXCLUDEFROMCAPTURE`). `CUOP_OVERLAY_RECORD=1`이면 녹화 허용(`WDA_NONE`)."""
    return WDA_NONE if sharing_type(env) else WDA_EXCLUDEFROMCAPTURE


def badge_position(mx: float, my: float, monitor: Rect, scale: float = 1.0) -> tuple[int, int]:
    """커서 아래 배지 창의 왼쪽 위 좌표(y가 아래로 커진다). 화면 아래쪽에서는 커서 위로 뒤집는다."""
    sx, sy, sw, sh = monitor
    w, h, edge = BADGE_W * scale, BADGE_H * scale, 4.0 * scale
    x = mx + BADGE_OFFSET_X * scale - w / 2.0
    y = my + BADGE_OFFSET_Y * scale
    if y + h > sy + sh - edge:
        y = my - 8.0 * scale - h
    min_x, min_y = sx + edge, sy + edge
    x = min(max(x, min_x), max(min_x, sx + sw - w - edge))
    y = min(max(y, min_y), max(min_y, sy + sh - h - edge))
    return round(x), round(y)


def clip(rect: Rect, screen: Rect) -> tuple[int, int, int, int] | None:
    """가상 화면 안으로 자른다 — 화면 밖까지 이어진 긴 요소가 거대한 비트맵이 되지 않게. 겹치지 않으면 None."""
    x0, y0 = max(rect[0], screen[0]), max(rect[1], screen[1])
    x1 = min(rect[0] + rect[2], screen[0] + screen[2])
    y1 = min(rect[1] + rect[3], screen[1] + screen[3])
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    return round(x0), round(y0), round(x1 - x0), round(y1 - y0)


def argb(rgb: tuple[float, float, float], alpha: float) -> int:
    a, r, g, b = (round(min(max(v, 0.0), 1.0) * 255) for v in (alpha, *rgb))
    return a << 24 | r << 16 | g << 8 | b


def pid_alive(pid: int) -> bool:
    """`os.kill(pid, 0)`은 Windows에서 CTRL_C_EVENT 전송이라 쓸 수 없다."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wt.HANDLE
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    k32.WaitForSingleObject.restype = wt.DWORD
    k32.CloseHandle.argtypes = [wt.HANDLE]
    handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED = 있지만 못 연다
    try:
        return k32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT = 아직 실행 중
    finally:
        k32.CloseHandle(handle)


def _run(class_name: str) -> None:
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    g32 = ctypes.WinDLL("gdi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shcore = ctypes.WinDLL("shcore")
    gdip = ctypes.WinDLL("gdiplus")
    P, F, I, U = ctypes.c_void_p, ctypes.c_float, ctypes.c_int, ctypes.c_uint  # noqa: E741
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class WNDCLASS(ctypes.Structure):
        _fields_ = [("style", wt.UINT), ("proc", WNDPROC), ("cls_extra", I), ("wnd_extra", I), ("instance", P),
                    ("icon", P), ("cursor", P), ("background", P), ("menu", wt.LPCWSTR),
                    ("name", wt.LPCWSTR)]  # fmt: skip

    class COPYDATA(ctypes.Structure):
        _fields_ = [("tag", ctypes.c_size_t), ("size", wt.DWORD), ("data", P)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("size", wt.DWORD), ("monitor", wt.RECT), ("work", wt.RECT), ("flags", wt.DWORD)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("size", wt.DWORD), ("width", wt.LONG), ("height", wt.LONG), ("planes", wt.WORD),
                    ("bits", wt.WORD), ("compression", wt.DWORD), ("image_size", wt.DWORD), ("xppm", wt.LONG),
                    ("yppm", wt.LONG), ("used", wt.DWORD), ("important", wt.DWORD)]  # fmt: skip

    class BLEND(ctypes.Structure):
        _fields_ = [("op", ctypes.c_byte), ("flags", ctypes.c_byte), ("alpha", ctypes.c_ubyte), ("fmt", ctypes.c_byte)]

    class RECTF(ctypes.Structure):
        _fields_ = [("x", F), ("y", F), ("w", F), ("h", F)]

    class STARTUP(ctypes.Structure):
        _fields_ = [("version", wt.DWORD), ("callback", P), ("no_thread", wt.BOOL), ("no_codecs", wt.BOOL)]

    def sig(dll, name: str, restype, *argtypes):
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = restype, argtypes
        return fn

    ptr = ctypes.byref
    create_window = sig(u32, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, I, I, I, I,
                        P, P, P, P)  # fmt: skip
    def_proc = sig(u32, "DefWindowProcW", LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    set_timer = sig(u32, "SetTimer", ctypes.c_size_t, wt.HWND, ctypes.c_size_t, wt.UINT, P)
    kill_timer = sig(u32, "KillTimer", wt.BOOL, wt.HWND, ctypes.c_size_t)
    destroy_window = sig(u32, "DestroyWindow", wt.BOOL, wt.HWND)
    set_pos = sig(u32, "SetWindowPos", wt.BOOL, wt.HWND, wt.HWND, I, I, I, I, wt.UINT)
    show_window = sig(u32, "ShowWindow", wt.BOOL, wt.HWND, I)
    set_affinity = sig(u32, "SetWindowDisplayAffinity", wt.BOOL, wt.HWND, wt.DWORD)
    update_layered = sig(u32, "UpdateLayeredWindow", wt.BOOL, wt.HWND, P, P, P, P, P, wt.DWORD, P, wt.DWORD)
    monitor_from = sig(u32, "MonitorFromPoint", P, wt.POINT, wt.DWORD)
    monitor_info = sig(u32, "GetMonitorInfoW", wt.BOOL, P, P)
    monitor_dpi = sig(shcore, "GetDpiForMonitor", ctypes.c_long, P, I, P, P)
    get_cursor = sig(u32, "GetCursorPos", wt.BOOL, P)
    get_metrics = sig(u32, "GetSystemMetrics", I, I)
    get_message = sig(u32, "GetMessageW", I, P, wt.HWND, wt.UINT, wt.UINT)
    dispatch = sig(u32, "DispatchMessageW", LRESULT, P)
    post_message = sig(u32, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    post_quit = sig(u32, "PostQuitMessage", None, I)
    create_dc = sig(g32, "CreateCompatibleDC", wt.HDC, wt.HDC)
    delete_dc = sig(g32, "DeleteDC", wt.BOOL, wt.HDC)
    create_dib = sig(g32, "CreateDIBSection", P, wt.HDC, P, wt.UINT, P, P, wt.DWORD)
    select = sig(g32, "SelectObject", P, wt.HDC, P)
    delete_object = sig(g32, "DeleteObject", wt.BOOL, P)
    close_handle = sig(k32, "CloseHandle", wt.BOOL, wt.HANDLE)
    module = sig(k32, "GetModuleHandleW", P, wt.LPCWSTR)(None)

    sig(u32, "SetProcessDpiAwarenessContext", wt.BOOL, P)(P(-4))  # PER_MONITOR_AWARE_V2
    mutex = sig(k32, "CreateMutexW", wt.HANDLE, P, wt.BOOL, wt.LPCWSTR)(None, False, f"Local\\{class_name}")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS — 동시에 뜬 다른 렌더러가 맡는다
        if mutex:
            close_handle(mutex)
        return

    G = {
        name: sig(gdip, f"Gdip{name}", I, *args)
        for name, args in {
            "CreateBitmapFromScan0": (I, I, I, I, P, P), "GetImageGraphicsContext": (P, P), "DisposeImage": (P,),
            "DeleteGraphics": (P,), "SetSmoothingMode": (P, I), "SetTextRenderingHint": (P, I), "Flush": (P, I),
            "ScaleWorldTransform": (P, F, F, I), "CreateSolidFill": (U, P), "DeleteBrush": (P,),
            "CreatePen1": (U, F, I, P), "DeletePen": (P,), "CreatePath": (I, P), "DeletePath": (P,),
            "AddPathArc": (P, F, F, F, F, F, F), "ClosePathFigure": (P,), "FillPath": (P, P, P),
            "DrawPath": (P, P, P), "FillEllipse": (P, P, F, F, F, F), "DrawEllipse": (P, P, F, F, F, F),
            "CreateFontFamilyFromName": (wt.LPCWSTR, P, P), "GetGenericFontFamilySansSerif": (P,),
            "DeleteFontFamily": (P,), "CreateFont": (P, F, I, I, P), "DeleteFont": (P,),
            "CreateStringFormat": (I, wt.LANGID, P), "DeleteStringFormat": (P,),
            "SetStringFormatFlags": (P, I), "SetStringFormatTrimming": (P, I), "SetStringFormatAlign": (P, I),
            "SetStringFormatLineAlign": (P, I), "DrawString": (P, wt.LPCWSTR, I, P, P, P, P),
        }.items()
    }  # fmt: skip
    gdip_shutdown = sig(gdip, "GdiplusShutdown", None, ctypes.c_size_t)

    def gp(name: str, *args) -> None:
        if status := G[name](*args):
            raise OSError(f"Gdip{name} failed with status {status}")

    def made(name: str, *args) -> ctypes.c_void_p:
        out = P()
        gp(name, *args, ptr(out))
        return out

    gdip_token = ctypes.c_size_t()
    if sig(gdip, "GdiplusStartup", I, P, P, P)(ptr(gdip_token), ptr(STARTUP(1, None, False, False)), None):
        if mutex:
            close_handle(mutex)
        raise OSError("GdiplusStartup failed")
    try:
        family = made("CreateFontFamilyFromName", "Malgun Gothic", None)  # 한글 라벨
    except OSError:
        family = made("GetGenericFontFamilySansSerif")
    fonts: dict[tuple[float, bool], ctypes.c_void_p] = {}
    left, center = made("CreateStringFormat", 0, 0), made("CreateStringFormat", 0, 0)
    for f in (left, center):
        gp("SetStringFormatFlags", f, 0x1000)  # NoWrap
        gp("SetStringFormatLineAlign", f, 1)
    gp("SetStringFormatTrimming", left, 3)  # 끝을 …로
    gp("SetStringFormatAlign", center, 1)

    class Canvas:
        """GDI+ 그리기 — 좌표는 배율 적용 전 단위."""

        def __init__(self, graphics: ctypes.c_void_p) -> None:
            self.g = graphics

        def rounded(self, rect: Rect, radius: float, fill: int | None, stroke: int | None = None,
                    width: float = 1.0) -> None:  # fmt: skip
            x, y, w, h = rect
            d = min(radius * 2, w, h)
            path = made("CreatePath", 0)
            for ax, ay, start in ((x, y, 180), (x + w - d, y, 270), (x + w - d, y + h - d, 0), (x, y + h - d, 90)):
                gp("AddPathArc", path, ax, ay, d, d, start, 90)
            gp("ClosePathFigure", path)
            if fill is not None:
                brush = made("CreateSolidFill", fill)
                gp("FillPath", self.g, brush, path)
                gp("DeleteBrush", brush)
            if stroke is not None:
                pen = made("CreatePen1", stroke, width, 0)
                gp("DrawPath", self.g, pen, path)
                gp("DeletePen", pen)
            gp("DeletePath", path)

        def circle(self, c: float, r: float, color: int, width: float | None = None) -> None:
            box = (c - r, c - r, r * 2, r * 2)
            if width is None:
                brush = made("CreateSolidFill", color)
                gp("FillEllipse", self.g, brush, *box)
                gp("DeleteBrush", brush)
            else:
                pen = made("CreatePen1", color, width, 0)
                gp("DrawEllipse", self.g, pen, *box)
                gp("DeletePen", pen)

        def text(self, s: str, rect: Rect, size: float, alpha: float, bold: bool = False,
                 centered: bool = False) -> None:  # fmt: skip
            key = (size, bold)
            if key not in fonts:
                fonts[key] = made("CreateFont", family, size, int(bold), 0)  # UnitWorld — 배율은 transform이 맡는다
            brush = made("CreateSolidFill", argb((1.0, 1.0, 1.0), alpha))
            gp("DrawString", self.g, s, -1, fonts[key], ptr(RECTF(*rect)), center if centered else left, brush)
            gp("DeleteBrush", brush)

    affinity = display_affinity()

    class Layer:
        """픽셀별 알파 창 하나."""

        def __init__(self) -> None:
            # LAYERED | TRANSPARENT(클릭 통과) | TOPMOST | TOOLWINDOW | NOACTIVATE, WS_POPUP
            self.hwnd = create_window(0x80000 | 0x20 | 0x8 | 0x80 | 0x8000000, class_name, "CUOP overlay", 0x80000000,
                                      0, 0, 0, 0, None, None, module, None)  # fmt: skip
            if not self.hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            if affinity and not set_affinity(self.hwnd, affinity):
                raise ctypes.WinError(ctypes.get_last_error())

        def draw(self, x: int, y: int, w: int, h: int, scale: float, paint: Callable[[Canvas], None]) -> None:
            dc = create_dc(None)
            bits = P()
            head = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32)
            dib = create_dib(dc, ptr(head), 0, ptr(bits), None, 0)
            if not dib:
                delete_dc(dc)
                raise MemoryError(f"overlay bitmap {w}x{h}")
            old = select(dc, dib)
            try:
                image = made("CreateBitmapFromScan0", w, h, w * 4, 0xE200B, bits)  # 32bppPARGB
                try:
                    g = made("GetImageGraphicsContext", image)
                    try:
                        gp("SetSmoothingMode", g, 4)  # AntiAlias
                        gp("SetTextRenderingHint", g, 4)  # AntiAlias — ClearType는 투명 배경에서 번진다
                        gp("ScaleWorldTransform", g, scale, scale, 0)
                        paint(Canvas(g))
                        gp("Flush", g, 1)
                    finally:
                        gp("DeleteGraphics", g)
                finally:
                    gp("DisposeImage", image)
                if not update_layered(self.hwnd, None, ptr(wt.POINT(x, y)), ptr(wt.SIZE(w, h)), dc,
                                      ptr(wt.POINT(0, 0)), 0, ptr(BLEND(0, 0, 255, 1)), 2):  # fmt: skip
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                select(dc, old)
                delete_object(dib)
                delete_dc(dc)

        def front(self) -> None:
            set_pos(self.hwnd, wt.HWND(-1), 0, 0, 0, 0, 0x1 | 0x2 | 0x10 | 0x40)  # NOSIZE|NOMOVE|NOACTIVATE|SHOWWINDOW

        def move(self, x: int, y: int) -> None:
            set_pos(self.hwnd, None, x, y, 0, 0, 0x1 | 0x4 | 0x10)  # NOSIZE|NOZORDER|NOACTIVATE

        def hide(self) -> None:
            show_window(self.hwnd, 0)

    def monitor_at(x: float, y: float) -> tuple[Rect, Rect, float]:
        """(전체 영역, 작업 영역, 배율)."""
        mon = monitor_from(wt.POINT(round(x), round(y)), 2)  # NEAREST
        info = MONITORINFO(size=ctypes.sizeof(MONITORINFO))
        monitor_info(mon, ptr(info))
        dx, dy = wt.UINT(96), wt.UINT(96)
        monitor_dpi(mon, 0, ptr(dx), ptr(dy))
        full, work = (
            (float(r.left), float(r.top), float(r.right - r.left), float(r.bottom - r.top))
            for r in (info.monitor, info.work)
        )
        return full, work, dx.value / 96.0

    class HUD(HUDState):
        pid_alive = staticmethod(pid_alive)

        def __init__(self) -> None:
            self.panel, self.mark, self.ripple, self.badge = Layer(), Layer(), Layer(), Layer()
            self.head = self.now_text = ""
            self.recent: list[str] = []
            self.badge_at: tuple[int, int] | None = None
            self.badge_scale = 0.0
            self.ripple_at = (0.0, 0.0)
            super().__init__()

        def _hide_all(self) -> None:
            super()._hide_all()
            for layer in (self.panel, self.mark, self.ripple, self.badge):
                layer.hide()
            self.badge_at = None

        def _draw_panel(self) -> None:
            _, (x, y, w, _h), s = monitor_at(0, 0)  # 주 모니터의 원점은 항상 (0, 0)

            def paint(c: Canvas) -> None:
                c.rounded((2, 2, W - 4, H - 4), 9, argb((0.08, 0.08, 0.08), 0.84))
                c.text(self.head, (12, 8, W - 24, LINE + 2), 12, 1.0, bold=True)
                c.text(self.now_text, (12, 12 + LINE, W - 24, LINE + 2), 12, 1.0)
                for i, row in enumerate(self.recent):
                    c.text(row, (12, 16 + (2 + i) * LINE, W - 24, LINE + 2), 11, 0.62)

            self.panel.draw(round(x + w - (W + 12) * s), round(y + 12 * s), round(W * s), round(H * s), s, paint)
            self.panel.front()

        def _sync_badge(self) -> None:
            pt = wt.POINT()
            if not get_cursor(ptr(pt)):  # 잠금 화면 · UAC 데스크톱
                return
            full, _, s = monitor_at(pt.x, pt.y)
            at = badge_position(pt.x, pt.y, full, s)
            if self.badge_at is None or s != self.badge_scale:

                def paint(c: Canvas) -> None:
                    c.rounded((4, 4, 52, 20), 10, argb((0.0, 0.0, 0.0), 0.35))
                    c.rounded((4, 3, 52, 20), 10, argb((0.07, 0.10, 0.18), 0.92), argb(ACCENT, 0.95), 1.5)
                    c.text("CUOP", (0, 0, BADGE_W, BADGE_H), 10, 0.98, bold=True, centered=True)

                self.badge.draw(*at, round(BADGE_W * s), round(BADGE_H * s), s, paint)
                self.badge.front()
                self.badge_scale = s
            elif at != self.badge_at:
                self.badge.move(*at)
            self.badge_at = at

        def _draw_ripple(self, p: float) -> None:
            x, y = self.ripple_at
            s = monitor_at(x, y)[2]
            half, fade, eased = RIPPLE_SIZE / 2.0, max(0.0, 1.0 - p), ease_out_cubic(p)

            def paint(c: Canvas) -> None:
                c.circle(half, 5.0 + 18.0 * eased, argb(ACCENT, 0.24 * fade))
                c.circle(half, 6.0 + 34.0 * eased, argb(ACCENT, 0.95 * fade), 3.0 * (1.0 - 0.45 * p))
                if p > 0.16:
                    p2 = min(1.0, (p - 0.16) / 0.84)
                    c.circle(half, 5.0 + 28.0 * ease_out_cubic(p2), argb((0.55, 0.78, 1.0), 0.85 * (1.0 - p2)), 1.8)

            size = round(RIPPLE_SIZE * s)
            self.ripple.draw(round(x - half * s), round(y - half * s), size, size, s, paint)

        def _trigger_ripple(self, pt: tuple[float, float]) -> None:
            self.ripple_at = pt
            self._draw_ripple(0.0)
            self.ripple.front()
            self.ripple_start = time.monotonic()

        def _highlight(self, b: object) -> None:
            if not isinstance(b, Mapping):
                return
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
                return
            x, y, w, h = float(bx), float(by), float(bw), float(bh)
            s = monitor_at(x + w / 2, y + h / 2)[2]
            pad = 4 * s
            screen: Rect = (
                float(get_metrics(76)),
                float(get_metrics(77)),
                float(get_metrics(78)),
                float(get_metrics(79)),
            )  # 가상 화면
            rect = clip((x - pad, y - pad, w + 2 * pad, h + 2 * pad), screen)
            if rect is None:
                return
            inner = (2.0, 2.0, max(1.0, rect[2] / s - 4), max(1.0, rect[3] / s - 4))
            self.mark.draw(*rect, s, lambda c: c.rounded(inner, 9, argb(ACCENT, 0.14), argb(ACCENT, 0.95), 3))
            self.mark.front()
            self.mark_until = time.monotonic() + MARK_DURATION

        def handle(self, msg: dict) -> None:
            if msg.get("kind") == "quit":
                self._hide_all()
                post_quit(0)
                return
            if not self.handle_event(msg, time.monotonic()):
                return
            step, cmd, label = msg.get("step"), msg.get("command", "?"), msg.get("label") or ""
            pt = target_point(msg) if str(cmd) in CLICK_COMMANDS else None
            key, _ = _operation_identity(msg)
            if msg.get("phase") == "start":
                self.head = f"CUOP · step {step}" + (f" · {msg['session']}" if msg.get("session") else "")
                self.now_text = f"▶ {cmd} {label}"
                if b := msg.get("bounds"):
                    self._highlight(b)
                if pt is not None:
                    self._trigger_ripple(pt)
                    self.rippled_ops[key] = pt
            else:
                mark = "✓" if msg.get("ok") else f"✗ {msg.get('code') or ''}"
                self.now_text = f"{mark} {cmd} {label}" + (f"  {msg['ms']} ms" if msg.get("ms") else "")
                self.recent = [f"{step:>3} {mark} {cmd} {label}", *self.recent][:5]
                started = self.rippled_ops.pop(key, None)
                if pt is not None and started != pt:
                    self._trigger_ripple(pt)
            self._draw_panel()
            self._sync_badge()
            set_timer(inbox, 1, 16, None)

        def tick(self, now: float | None = None) -> None:
            now = time.monotonic() if now is None else now
            super().tick(now)
            if self.visible:
                self._sync_badge()
            if self.ripple_start > 0.0:
                p = (now - self.ripple_start) / RIPPLE_DURATION
                if p >= 1.0:
                    self.ripple.hide()
                    self.ripple_start = 0.0
                else:
                    self._draw_ripple(max(0.0, p))
            if self.mark_until and now > self.mark_until:
                self.mark.hide()
                self.mark_until = 0.0
            if not self.visible:
                set_timer(inbox, 1, 1000, None)  # 보이는 게 없으면 유휴 종료만 확인
            if not self.in_flight and now - self.last > IDLE_EXIT:
                self._hide_all()
                post_quit(0)

    hud: HUD | None = None

    @WNDPROC
    def proc(hwnd, message, wparam, lparam):
        if hud is not None and hwnd == inbox:
            if message == 0x4A:  # WM_COPYDATA
                cds = ctypes.cast(P(lparam), ctypes.POINTER(COPYDATA)).contents
                if not cds.data or cds.size > MAX_MESSAGE:
                    return 0
                try:
                    msg = json.loads(ctypes.string_at(cds.data, cds.size))
                except ValueError:
                    return 0
                if not isinstance(msg, dict):
                    return 0
                pending.append(msg)  # 보낸 쪽(명령)이 그리기를 기다리지 않게 받기만 하고 돌아간다
                post_message(wt.HWND(hwnd), 0x8000, 0, 0)
                return 1
            if message == 0x8000:  # WM_APP
                while pending:
                    hud.handle(pending.pop(0))
                return 0
            if message == 0x113:  # WM_TIMER
                hud.tick()
                return 0
        return def_proc(hwnd, message, wparam, lparam)

    pending: list[dict] = []
    inbox = None
    try:
        if not sig(u32, "RegisterClassW", wt.ATOM, P)(ptr(WNDCLASS(proc=proc, instance=module, name=class_name))):
            raise ctypes.WinError(ctypes.get_last_error())
        hud = HUD()
        # 받는 창은 마지막에 — 클라이언트는 이 창이 보이면 준비된 것으로 본다
        inbox = create_window(0, class_name, None, 0, 0, 0, 0, 0, wt.HWND(-3), None, module, None)  # HWND_MESSAGE
        if not inbox:
            raise ctypes.WinError(ctypes.get_last_error())
        set_timer(inbox, 1, 1000, None)
        message = wt.MSG()
        while get_message(ptr(message), None, 0, 0) > 0:
            dispatch(ptr(message))
    finally:
        if inbox:
            kill_timer(inbox, 1)
            destroy_window(inbox)
        if hud is not None:
            for layer in (hud.panel, hud.mark, hud.ripple, hud.badge):
                destroy_window(layer.hwnd)
        for font in fonts.values():
            G["DeleteFont"](font)
        G["DeleteStringFormat"](left)
        G["DeleteStringFormat"](center)
        G["DeleteFontFamily"](family)
        gdip_shutdown(gdip_token)
        if mutex:
            close_handle(mutex)


def main() -> None:
    _run(sys.argv[1])


if __name__ == "__main__":
    main()
