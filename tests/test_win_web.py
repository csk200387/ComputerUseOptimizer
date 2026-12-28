"""Windows 웹 수집기(WebCollector) · MCP 서버(server.py) 통합 및 Playwright Chromium 테스트."""

from __future__ import annotations

import os
import struct
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import ImageContent, TextContent
from playwright.sync_api import sync_playwright

from cuop.collectors import get_collector
from cuop.collectors.web import WebCollector
from cuop.collectors.windows import WindowsCollector
from cuop.mcp_server import server
from cuop.mcp_server.server import build_server, default_platform, parse_args
from cuop.schema import Bounds, Role, UIElementNode, UISnapshot

_SMOKE_HTML = """<!doctype html>
<html lang="ko">
<head><meta charset="utf-8"><title>CUOP WinWeb Smoke</title></head>
<body>
  <input id="name" aria-label="이름" value="초기값" />
  <select id="qty" aria-label="수량">
    <option value="1">하나</option>
    <option value="2">둘</option>
  </select>
  <button id="go" onclick="document.getElementById('status').textContent =
    'ok:' + document.getElementById('name').value + ':' + document.getElementById('qty').value">확인</button>
  <p id="status">대기</p>
  <canvas id="board" width="200" height="100" style="display:block;border:1px solid #000"></canvas>
  <script>
    const c = document.getElementById('board');
    const ctx = c.getContext('2d');
    ctx.fillStyle = '#1e88e5';
    ctx.fillRect(0, 0, 200, 100);
    c.addEventListener('click', (e) => {
      const r = c.getBoundingClientRect();
      const dx = Math.round(e.clientX - r.left);
      const dy = Math.round(e.clientY - r.top);
      document.getElementById('status').textContent = 'canvas:' + dx + ',' + dy;
    });
  </script>
</body>
</html>
"""


def _chromium_available() -> bool:
    try:
        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
            return bool(exe and Path(exe).is_file())
    except Exception:
        return False


_HAS_CHROMIUM = _chromium_available()


class FakeWindowsOS:
    """WindowsCollector 형태의 스냅샷(루트가 Role.WINDOW)을 반환하는 테스트용 OS 수집기."""

    def __init__(self, named: int = 5) -> None:
        self.named = named
        self.apps_seen: list[str | None] = []
        self.captured: list[tuple[Bounds, int, int, bool]] = []
        self.clicked: list[str] = []
        self.clicked_at: list[tuple[int, int]] = []

    async def snapshot(self, app: str | None = None) -> UISnapshot:
        self.apps_seen.append(app)
        kids = [
            UIElementNode(
                id=f"e{2 + i}",
                role=Role.BUTTON,
                raw_role="Button",
                name=f"버튼{i}",
                bounds=Bounds(x=120 + 40 * i, y=90, w=30, h=24),
            )
            for i in range(self.named)
        ]
        win = UIElementNode(
            id="e1",
            role=Role.WINDOW,
            raw_role="Window",
            name="그림판",
            bounds=Bounds(x=100, y=50, w=500, h=300),
            children=kids,
        )
        return UISnapshot(
            id=f"s{len(self.apps_seen)}",
            platform="windows",
            app=app or "mspaint.exe",
            window="그림판",
            root=win,
        )

    async def click(self, element_id: str) -> None:
        self.clicked.append(element_id)

    async def type_text(self, element_id: str | None, text: str, submit: bool = False) -> None:
        del element_id, text, submit

    async def select(self, element_id: str, option: str) -> None:
        del element_id, option

    async def capture(self, region: Bounds, width: int, height: int, only_target: bool = False) -> bytes:
        self.captured.append((region, width, height, only_target))
        return b"\x89PNG\r\n\x1a\n"

    async def click_at(self, x: int, y: int) -> None:
        self.clicked_at.append((x, y))

    async def owner(self, element_id: str) -> str | None:
        del element_id
        return None

    async def display(self) -> Bounds:
        return Bounds(x=0, y=0, w=1920, h=1080)

    async def type_keys(self, text: str, submit: bool = False) -> None:
        del text, submit


class FakeWinBrowser(FakeWindowsOS):
    """Windows 브라우저 라우팅 검증용 fake Browser."""

    def __init__(self, channel: str = "msedge") -> None:
        super().__init__(named=5)
        self._real = WebCollector(channel)
        self.url = "about:blank"

    def handles(self, app: str) -> bool:
        return self._real.handles(app)

    @property
    def os_app(self) -> str:
        return self._real.os_app

    async def open(self, url: str) -> None:
        self.url = url

    async def snapshot(self, app: str | None = None) -> UISnapshot:
        self.apps_seen.append(app)
        btn = UIElementNode(
            id="w2",
            role=Role.BUTTON,
            raw_role="button",
            name="열기",
            bounds=Bounds(x=10, y=10, w=80, h=30),
        )
        root = UIElementNode(
            id="w1",
            role=Role.DOCUMENT,
            raw_role="RootWebArea",
            name="테스트",
            bounds=Bounds(x=0, y=0, w=800, h=600),
            children=[btn],
        )
        return UISnapshot(id=f"ws{len(self.apps_seen)}", platform="web", app=self.url, window="테스트", root=root)


def test_default_platform_and_cli_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.sys, "platform", "win32")
    assert default_platform() == "windows"
    assert parse_args([]).platform == "windows"
    assert parse_args(["--platform", "macos"]).platform == "macos"

    monkeypatch.setattr(server.sys, "platform", "darwin")
    assert default_platform() == "macos"
    assert parse_args([]).platform == "macos"
    assert parse_args(["--platform", "windows"]).platform == "windows"


def test_get_collector_windows_and_server_main_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    col = get_collector("windows")
    assert isinstance(col, WindowsCollector)

    captured: dict[str, Any] = {}

    class DummyMCP:
        def run(self) -> None:
            captured["ran"] = True

    def fake_build_server(
        collector: Any,
        mode: Any = "full",
        log_path: Any = None,
        web: Any = None,
        run_id: Any = None,
    ) -> DummyMCP:
        captured.update(collector=collector, mode=mode, log_path=log_path, web=web, run_id=run_id)
        return DummyMCP()

    monkeypatch.setattr(server, "build_server", fake_build_server)
    server.main(["--platform", "windows", "--mode", "proposed", "--browser", "msedge"])
    assert captured["ran"] is True
    assert isinstance(captured["collector"], WindowsCollector)
    assert isinstance(captured["web"], WebCollector)
    assert captured["mode"] == "proposed"
    assert captured["web"]._front_title == captured["collector"].window_title  # pyright: ignore[reportPrivateUsage]

    captured.clear()
    server.main(["--platform", "windows", "--browser", "launch"])
    assert captured["web"]._front_title is None  # pyright: ignore[reportPrivateUsage]


def test_web_collector_windows_os_app_and_handles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cuop.collectors.web.sys.platform", "win32")
    edge = WebCollector("msedge")
    chrome = WebCollector("chrome")
    launch = WebCollector("launch")
    custom = WebCollector("http://127.0.0.1:9222")

    assert edge.os_app == "msedge.exe"
    assert chrome.os_app == "chrome.exe"
    assert launch.os_app == "chrome.exe"
    assert custom.os_app == "http://127.0.0.1:9222"

    for name in (
        "msedge",
        "msedge.exe",
        "MSEdge.EXE",
        "Edge",
        "Microsoft Edge",
        "com.microsoft.edgemac",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ):
        assert edge.handles(name), name
    assert not edge.handles("notepad.exe")
    assert not edge.handles("chrome.exe")

    for name in (
        "chrome",
        "chrome.exe",
        "Google Chrome",
        "com.google.Chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ):
        assert chrome.handles(name), name
    assert not chrome.handles("msedge.exe")

    for name in (
        "chromium",
        "chromium.exe",
        "chrome.exe",
        "Chrome for Testing",
        "Google Chrome for Testing",
        "com.google.chrome.for.testing",
        r"C:\Users\user\AppData\Local\ms-playwright\chromium-1248\chrome-win64\chrome.exe",
    ):
        assert launch.handles(name), name
    assert not launch.handles("Calculator")

    # macOS behavior must remain 100% intact
    monkeypatch.setattr("cuop.collectors.web.sys.platform", "darwin")
    assert WebCollector("msedge").os_app == "com.microsoft.edgemac"
    assert WebCollector("chrome").os_app == "com.google.Chrome"
    assert WebCollector("launch").os_app == "com.google.chrome.for.testing"


@pytest.mark.anyio
async def test_web_collector_visible_uses_platform_os_app(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def fake_front_title(app: str) -> str | None:
        seen.append(app)
        return "CUOP Docs - Work - Microsoft Edge"

    class DummyPage:
        url = "https://example.test/docs"

    class DummyContext:
        pages = [DummyPage()]

    class DummyBrowser:
        contexts = [DummyContext()]

    class DummyTargets:
        async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            del params
            assert method == "Target.getTargets"
            return {"targetInfos": [{"type": "page", "title": "CUOP Docs", "url": "https://example.test/docs"}]}

    monkeypatch.setattr("cuop.collectors.web.sys.platform", "win32")
    wc = WebCollector("msedge", front_title=fake_front_title)
    wc._targets = DummyTargets()  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]

    async def fake_connect() -> Any:
        return DummyBrowser()

    monkeypatch.setattr(wc, "_connect", fake_connect)
    page = await wc._visible()  # pyright: ignore[reportPrivateUsage]
    assert page.url == "https://example.test/docs"
    assert seen == ["msedge.exe"]


@pytest.mark.anyio
async def test_windows_window_root_partial_vision_and_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cuop.collectors.web.sys.platform", "win32")
    os_col = FakeWindowsOS(named=5)
    web = FakeWinBrowser("msedge")

    async with Client(build_server(os_col, "proposed", web=web), raise_exceptions=True) as c:
        # 1. Explicit vision="window" works when WindowsCollector root is Role.WINDOW
        res = await c.call_tool("observe", {"goal": "창 보기", "app": "mspaint.exe", "vision": "window"})
        assert len(res.content) == 2
        assert isinstance(res.content[0], TextContent) and isinstance(res.content[1], ImageContent)
        assert os_col.captured == [(Bounds(x=100, y=50, w=500, h=300), 500, 300, False)]
        await c.call_tool("click", {"x": 20, "y": 30})
        assert os_col.clicked_at == [(120, 80)]

        # 2. Windows executable browser name routes to WebCollector
        web_res = await c.call_tool("observe", {"goal": "웹", "app": "msedge.exe"})
        assert isinstance(t := web_res.content[0], TextContent) and t.text.startswith("[ws1]")
        await c.call_tool("click", {"target": "w2"})
        assert web.clicked == ["w2"]

    # 3. Sparse Windows window triggers automatic empty_tree Partial Vision
    sparse_os = FakeWindowsOS(named=1)
    async with Client(build_server(sparse_os, "full"), raise_exceptions=True) as c:
        auto = await c.call_tool("observe", {"goal": "캔버스", "app": "mspaint.exe"})
        assert len(auto.content) == 2
        assert isinstance(t := auto.content[0], TextContent) and "few named elements" in t.text
        assert sparse_os.captured == [(Bounds(x=100, y=50, w=500, h=300), 500, 300, False)]

    # 4. Screenshot mode routes browser observation to Windows OS collector with "msedge.exe"
    shot_os = FakeWindowsOS(named=5)
    shot_web = FakeWinBrowser("msedge")
    async with Client(build_server(shot_os, "screenshot", web=shot_web), raise_exceptions=True) as c:
        shot = await c.call_tool("observe", {"goal": "브라우저 화면", "app": "msedge.exe"})
        assert len(shot.content) == 2
        assert shot_os.apps_seen == ["msedge.exe"]
        assert shot_os.captured[0][3] is True


@pytest.mark.skipif(not _HAS_CHROMIUM, reason="Playwright Chromium binary is not installed")
@pytest.mark.anyio
async def test_live_headless_chromium_dom_actions_and_canvas_capture(tmp_path: Path) -> None:
    html = tmp_path / "smoke.html"
    html.write_text(_SMOKE_HTML, encoding="utf-8")
    wc = WebCollector("launch", headless=True)
    try:
        await wc.open(html.as_uri())
        snap = await wc.snapshot()
        assert snap.platform == "web"
        assert snap.window == "CUOP WinWeb Smoke"

        nodes = list(snap.root.walk())
        textbox = next(n for n in nodes if n.role is Role.TEXTBOX)
        combo = next(n for n in nodes if n.role is Role.COMBOBOX)
        button = next(n for n in nodes if n.role is Role.BUTTON)
        canvas = next(n for n in nodes if n.role is Role.CANVAS)
        assert textbox.value == "초기값"
        assert canvas.bounds is not None and canvas.bounds.w >= 200 and canvas.bounds.h >= 100

        # Replace existing value with Korean text, select option, and click button
        await wc.type_text(textbox.id, "홍길동")
        await wc.select(combo.id, "둘")
        await wc.click(button.id)
        after = await wc.snapshot()
        texts = [n.name for n in after.root.walk() if n.role is Role.TEXT]
        assert "ok:홍길동:2" in texts

        # Partial Vision crop of <canvas> returns a valid PNG of requested dimensions
        png = await wc.capture(canvas.bounds, canvas.bounds.w, canvas.bounds.h)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        w, h = struct.unpack(">II", png[16:24])
        assert abs(w - canvas.bounds.w) <= 1 and abs(h - canvas.bounds.h) <= 1

        # End-to-end MCP server integration with Windows OS collector + live headless WebCollector
        os_col = FakeWindowsOS(named=5)
        async with Client(build_server(os_col, "proposed", web=wc), raise_exceptions=True) as c:
            vis = await c.call_tool("observe", {"goal": "캔버스 확인", "vision": canvas.id})
            assert len(vis.content) == 2
            assert isinstance(vis.content[0], TextContent) and isinstance(vis.content[1], ImageContent)
            clicked = await c.call_tool("click", {"x": 45, "y": 25})
            assert isinstance(t := clicked.content[0], TextContent) and "canvas:45,25" in t.text
    finally:
        await wc.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only cuop-mcp stdio startup test")
@pytest.mark.anyio
async def test_cuop_mcp_windows_stdio_initializes_cleanly() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "cuop.mcp_server.server", "--platform", "windows", "--browser", "launch"],
        env=dict(os.environ),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = await session.list_tools()
    assert init.server_info.name == "cuop"
    assert sorted(t.name for t in tools.tools) == ["click", "observe", "select", "type"]
