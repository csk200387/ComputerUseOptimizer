"""에이전트에게 가는 안내(MCP 지시문 · 도구 설명 · skill)가 실행 중인 OS와 맞는지."""
# pyright: reportPrivateUsage=false

import hashlib
import sys

import pytest

from cuop.desktop import cli, mcp, text, tools

MAC_ONLY = ("cmd+", "macOS", "cuop-macos", "Excel")


def _sha(value: str) -> str:
    return hashlib.sha1(repr(value).encode()).hexdigest()[:10]


def test_macos_wording_is_unchanged() -> None:
    """벤치마크를 잰 문구 — 바꾸면 결과를 다시 재야 한다. 일부러 바꿨다면 해시를 갱신한다."""
    assert [_sha(x) for x in mcp._instructions("darwin")] == ["6e9df7d2ef", "d1650cfb7d", "1e89f22803"]
    assert (_sha(mcp._run_help("darwin")), _sha(mcp._press_help("darwin"))) == ("6ea0e44c7b", "1cd88595b1")


def test_windows_guidance_has_no_macos_shortcuts() -> None:
    for guide in (*mcp._instructions("win32"), mcp._run_help("win32"), mcp._press_help("win32")):
        assert not [word for word in MAC_ONLY if word in guide]
        assert "{" not in guide.replace('{"command":"click","args":{"ref_id":"@s1:e14"}}', "")
    for windows, mac in zip(mcp._instructions("win32"), mcp._instructions("darwin"), strict=True):
        assert "alt+n" in windows and "name=cuop" in windows and "cuop-windows" in windows
        assert text.tokens(windows) <= text.tokens(mac)  # 턴마다 다시 읽히는 고정비


@pytest.mark.parametrize("name", ["platform", "macos", "windows"])
def test_platform_skill_matches_os(name: str) -> None:
    env, code = cli.run(["skills", "get", name])
    want = {"macos": "cuop-macos", "windows": "cuop-windows"}.get(
        name, "cuop-windows" if sys.platform == "win32" else "cuop-macos"
    )
    assert code == 0 and env["data"]["name"] == want and f"name: {want}" in env["data"]["content"]


def test_every_alias_and_listed_skill_resolves() -> None:
    env, _ = cli.run(["skills", "list"])
    names = {row["name"] for row in env["data"]["skills"]}
    assert names == {"cuop", "cuop-macos", "cuop-windows"} >= set(tools.ALIASES.values())
