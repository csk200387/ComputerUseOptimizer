"""오버레이 HUD 클라이언트(OS 무관) — 명령이 단계 이벤트를 렌더러로 보낸다. 실패해도 명령은 그대로.

켜기: `cuop cursor-overlay enable`(세션이면 그 세션, 아니면 전역) · `session start --cursor` · `CUOP_OVERLAY=1`.
렌더러는 처음 이벤트를 보낼 때 백그라운드로 띄운다. 전송: macOS = 유닉스 데이터그램 소켓(`overlay.macos`),
Windows = 메시지 전용 창에 WM_COPYDATA(`overlay.windows`).
"""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import IO, Any

from cuop.desktop.store import Namespace, state_root


def _root_hash() -> str:
    import hashlib

    return hashlib.sha1(str(state_root()).encode()).hexdigest()[:10]


def window_class() -> str:
    """Windows 렌더러의 창 클래스 이름 — 상태 루트마다 하나."""
    return f"cuop-overlay-{_root_hash()}"


def sock_path() -> Path:
    """AF_UNIX 경로는 104바이트 제한 → 상태 루트의 해시로 짧게(/tmp, 사용자별)."""
    h = _root_hash()
    if sys.platform == "win32":
        raise OSError("the Windows overlay uses a message window, not a socket")
    d = Path("/tmp") / f"cuop-{os.getuid()}"
    d.mkdir(mode=0o700, exist_ok=True)
    st = d.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:  # 남이 만든 폴더 · 열린 권한이면 쓰지 않는다
        raise OSError(f"unsafe overlay socket directory {d}")
    return d / f"{h}.sock"


def _flag() -> Path:
    return state_root() / "overlay.json"


def enabled(ns: Namespace) -> bool:
    if os.environ.get("CUOP_OVERLAY") in ("1", "on", "true"):
        return True
    if os.environ.get("CUOP_OVERLAY") in ("0", "off", "false"):
        return False
    m = ns.manifest
    if m is not None and "overlay" in m:
        return bool(m["overlay"])
    try:
        return bool(json.loads(_flag().read_text()).get("enabled"))
    except OSError, ValueError:
        return False


def set_enabled(ns: Namespace, on: bool) -> dict[str, Any]:
    m = ns.manifest
    if m is not None:
        m["overlay"] = on
        ns._write("session.json", m)  # pyright: ignore[reportPrivateUsage]
        scope = "session"
    else:
        _flag().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _flag().write_text(json.dumps({"enabled": on}))
        scope = "global"
    if not on:
        send({"kind": "quit"}, spawn=False)
    return {"enabled": on, "scope": scope, "rendered": on and ensure_running(wait=0)}


def ensure_running(wait: float = 3.0) -> bool:
    """렌더러가 없으면 띄운다(분리된 세션, 앞으로 나오지 않음). 소켓이 생기면 True."""
    if _alive():
        return True
    if sys.platform not in ("darwin", "win32") or wait <= 0:
        return False
    failed = state_root() / "overlay.failed"
    if failed.exists() and time.time() - failed.stat().st_mtime < 60:
        return False  # 방금 못 띄웠다 — 명령마다 기다리지 않게 1분 쉬었다 다시
    log = state_root() / "overlay.log"
    log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with log.open("ab") as out:  # 자기 자신을 띄운다(python -m cuop.overlay.<platform>)
        if sys.platform == "win32":
            _spawn_windows([sys.executable, "-m", "cuop.overlay.windows", window_class()], out)
        else:
            subprocess.Popen(  # noqa: S603
                [sys.executable, "-m", "cuop.overlay.macos", str(sock_path())],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True,
            )  # fmt: skip
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if _alive():
            failed.unlink(missing_ok=True)
            return True
        time.sleep(0.05)
    failed.touch()
    return False


def _spawn_windows(argv: list[str], out: IO[bytes]) -> None:
    """콘솔 없이, 가능하면 부모의 job 밖에서 — 에이전트가 명령을 정리할 때 렌더러까지 죽지 않게."""
    flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    for extra in (0x01000000, 0):  # CREATE_BREAKAWAY_FROM_JOB — job이 막으면 빼고 다시
        try:
            subprocess.Popen(  # noqa: S603
                argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, creationflags=flags | extra
            )
            return
        except PermissionError:
            if not extra:
                raise


def _windows_inbox() -> int:
    """렌더러의 메시지 전용 창 핸들. 없으면 0."""
    if sys.platform != "win32":
        return 0
    import ctypes

    find: Any = ctypes.WinDLL("user32").FindWindowExW
    find.restype = ctypes.c_void_p
    find.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p]
    return find(ctypes.c_void_p(-3), None, window_class(), None) or 0  # HWND_MESSAGE


def _send_windows(payload: bytes) -> bool:
    if sys.platform != "win32":
        return False
    import ctypes

    class CopyData(ctypes.Structure):
        _fields_ = [("tag", ctypes.c_size_t), ("size", ctypes.c_uint32), ("data", ctypes.c_char_p)]

    hwnd = _windows_inbox()
    if not hwnd:
        return False
    post: Any = ctypes.WinDLL("user32").SendMessageTimeoutW
    post.restype = ctypes.c_ssize_t
    post.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
                     ctypes.c_void_p]  # fmt: skip
    accepted = ctypes.c_size_t()
    data = CopyData(0, len(payload), payload)
    # WM_COPYDATA, SMTO_ABORTIFHUNG — 렌더러가 멈춰도 명령은 0.5초 넘게 기다리지 않는다
    done = post(hwnd, 0x4A, 0, ctypes.byref(data), 0x2, 500, ctypes.byref(accepted))
    return bool(done and accepted.value)


def _alive() -> bool:
    if sys.platform == "win32":
        return bool(_windows_inbox())
    p = sock_path()
    if not p.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(str(p))
        return True
    except OSError:
        return False


def send(msg: dict[str, Any], spawn: bool = True) -> bool:
    """이벤트 하나. 렌더러가 없으면(spawn이면 띄운 뒤) 보낸다. 어떤 실패도 명령을 막지 않는다."""
    try:
        if spawn and not ensure_running():
            return False
        payload = json.dumps(msg, ensure_ascii=False).encode()[:60000]
        if sys.platform == "win32":
            return _send_windows(payload)
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(payload, str(sock_path()))
        return True
    except OSError:
        return False
