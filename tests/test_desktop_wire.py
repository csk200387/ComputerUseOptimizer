"""Platform dispatch wiring tests for Windows UIA vs macOS AX."""
# pyright: reportPrivateUsage=false

import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cuop import collectors
from cuop.desktop import actions as A
from cuop.desktop import cli
from cuop.desktop import commands as C
from cuop.desktop import system as S
from cuop.desktop import waits as W
from cuop.desktop.errors import CuopError
from cuop.desktop.store import Namespace, RefEntry, Snapshot
from cuop.schema import Bounds, Role, UIElementNode


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CUOP_HOME", str(tmp_path))
    monkeypatch.delenv("CUOP_SESSION", raising=False)
    return tmp_path


def _install_fake_module(monkeypatch: pytest.MonkeyPatch, name: str, **attrs: Any) -> types.ModuleType:
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, name, mod)
    pkg = sys.modules["cuop.collectors"]
    monkeypatch.setattr(pkg, name.rsplit(".", 1)[-1], mod, raising=False)
    return mod


def test_dispatch_win32_selects_windows_collectors(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_uia = _install_fake_module(
        monkeypatch,
        "cuop.collectors.win_uia",
        trusted=lambda: True,
        screen_recording=lambda: True,
    )
    fake_act = _install_fake_module(monkeypatch, "cuop.collectors.win_actions")
    fake_sys = _install_fake_module(monkeypatch, "cuop.collectors.win_system")
    monkeypatch.setattr(sys, "platform", "win32")

    assert C.ax() is fake_uia
    assert A._io() is fake_act
    assert S._io() is fake_act
    assert S._sys() is fake_sys
    assert W._io() is fake_act
    assert W._sys() is fake_sys


def test_dispatch_darwin_preserves_macos_collectors(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ax = _install_fake_module(
        monkeypatch,
        "cuop.collectors.ax",
        trusted=lambda: True,
        screen_recording=lambda: False,
    )
    fake_act = _install_fake_module(monkeypatch, "cuop.collectors.ax_actions")
    fake_sys = _install_fake_module(monkeypatch, "cuop.collectors.ax_system")
    monkeypatch.setattr(sys, "platform", "darwin")

    assert C.ax() is fake_ax
    assert A._io() is fake_act
    assert S._io() is fake_act
    assert S._sys() is fake_sys
    assert W._io() is fake_act
    assert W._sys() is fake_sys

    fake_ax_denied = _install_fake_module(monkeypatch, "cuop.collectors.ax", trusted=lambda: False)
    assert fake_ax_denied is not None
    with pytest.raises(CuopError) as exc:
        C.ax()
    assert exc.value.code == "PERM_DENIED"


def test_get_collector_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeWindowsCollector:
        pass

    _install_fake_module(monkeypatch, "cuop.collectors.windows", WindowsCollector=FakeWindowsCollector)
    got = collectors.get_collector("windows")
    assert isinstance(got, FakeWindowsCollector)


def test_version_status_and_permissions_by_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_module(
        monkeypatch,
        "cuop.collectors.win_uia",
        trusted=lambda: True,
        screen_recording=lambda: True,
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(C.platform, "machine", lambda: "AMD64")

    ver = C.version(C.Ctx())
    assert ver["os"] == "windows"
    assert ver["target"] == "x86_64"

    perms = C.permissions(C.Ctx())
    assert perms == {
        "accessibility": {"state": "granted"},
        "screen_recording": {"state": "granted"},
        "automation": {"state": "granted"},
    }

    st = C.status(C.Ctx())
    assert st["platform"] == "windows"
    assert st["permissions"] == perms

    with pytest.raises(CuopError) as exc:
        C.permissions(C.Ctx(), request=True)
    assert exc.value.code == "PLATFORM_NOT_SUPPORTED"

    _install_fake_module(
        monkeypatch,
        "cuop.collectors.ax",
        trusted=lambda: True,
        screen_recording=lambda: True,
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(C.platform, "machine", lambda: "arm64")
    assert C.version(C.Ctx())["os"] == "macos"
    assert C.version(C.Ctx())["target"] == "aarch64"
    assert C.permissions(C.Ctx())["automation"] == {"state": "unknown"}
    assert C.status(C.Ctx())["platform"] == "macos"


def test_shell_surface_targets_and_open_system_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    queried: list[str] = []

    class FakeApp(SimpleNamespace):
        pass

    tray_el = object()
    dock_list = object()

    def find_app(q: str) -> Any:
        queried.append(q)
        return FakeApp(pid=42, name=q, bundle_id=q, policy=1, path=None, executable=None)

    def make_app(
        pid: int, name: str, bid: str | None, policy: int, path: str | None, exe: str | None
    ) -> FakeApp:
        return FakeApp(pid=pid, name=name, bundle_id=bid, policy=policy, path=path, executable=exe)

    def proc_start(_pid: int) -> int:
        return 1000

    def app_el(pid: int) -> tuple[str, int]:
        return ("app", pid)

    def fake_attr(_el: Any, name: str) -> Any:
        if name == "AXChildren":
            return [dock_list]
        if name == "AXExtrasMenuBar":
            return tray_el
        return None

    def allow_all(_pid: int) -> None:
        return None

    fake_m = SimpleNamespace(
        __name__="cuop.collectors.win_uia",
        App=make_app,
        find_app=find_app,
        process_start=proc_start,
        AXUIElementCreateApplication=app_el,
        attr=fake_attr,
        allowed=allow_all,
    )
    monkeypatch.setattr(C, "ax", lambda: fake_m)
    monkeypatch.setattr(W, "ax", lambda: fake_m)

    monkeypatch.setattr(sys, "platform", "win32")
    C.resolve_target(None, None, "dock")
    C.resolve_target(None, None, "menu-bar-extras")
    W.scope_of(C.Ctx(), "snapshot", {"surface": "dock"})
    W.scope_of(C.Ctx(), "snapshot", {"surface": "menu-bar-extras"})
    assert queried == ["explorer.exe", "explorer.exe", "explorer.exe", "explorer.exe"]
    assert S.open_system_surface(C.Ctx(), "taskbar") == {"surface": "taskbar"}
    assert S.open_system_surface(C.Ctx(), "system-tray") == {"surface": "system-tray"}

    queried.clear()
    fake_m.__name__ = "cuop.collectors.ax"
    monkeypatch.setattr(sys, "platform", "darwin")
    C.resolve_target(None, None, "dock")
    C.resolve_target(None, None, "menu-bar-extras")
    W.scope_of(C.Ctx(), "snapshot", {"surface": "dock"})
    W.scope_of(C.Ctx(), "snapshot", {"surface": "menu-bar-extras"})
    assert queried == ["com.apple.dock", "com.apple.controlcenter", "com.apple.dock", "com.apple.controlcenter"]
    with pytest.raises(CuopError) as exc:
        S.open_system_surface(C.Ctx(), "taskbar")
    assert exc.value.code == "INVALID_ARGS"


def test_cross_platform_role_checks_for_uia_raw_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    zero_bounds = Bounds(x=0, y=0, w=0, h=0)
    uia_menu_item = UIElementNode(
        id="e1", role=Role.MENUITEM, raw_role="MenuItem", name="Save", bounds=zero_bounds, ref=True
    )
    checks = A._checks(uia_menu_item, need=None, editable=False)
    assert all(c["status"] == "pass" for c in checks)

    entry = RefEntry(pid=7, role="menuitem", raw_role="MenuItem", name="Save", bounds=zero_bounds)
    live = A.Live(entry=entry, el=object(), node=uia_menu_item, window=None)
    assert A._menu_item(live) is True
    assert "Button/Toggle" in A.TOGGLE_BUTTONS

    ns = Namespace()
    ns.save(
        Snapshot(
            snapshot_id="s1",
            created_at=0,
            app="Notepad",
            pid=7,
            refs={"e1": RefEntry(token="tok", pid=7, role="menuitem", raw_role="MenuItem", name="Save")},
        )
    )
    el = object()
    def allow_pid(_pid: int) -> None:
        return None

    def resolve_el(_tok: str, _pid: int, _raw_role: str, _native_id: str | None) -> object:
        return el

    def menu_attr(_e: Any, name: str) -> list[Any] | None:
        return [] if name == "AXChildren" else None

    fake_m = SimpleNamespace(
        HAS_TOKENS=True,
        allowed=allow_pid,
        resolve=resolve_el,
        attr=menu_attr,
    )
    monkeypatch.setattr(C, "ax", lambda: fake_m)
    assert cli._menu_command(C.Ctx(), {"ref": "@s1:e1"}) is True
