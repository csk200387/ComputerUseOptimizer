# pyright: basic
# pyright: reportMissingImports=false
"""Pure unit tests for `benchmarks/windows_coverage.py`.

Zero live GUI launches and zero PowerShell subprocesses — tests discovery parsing,
strict safety skip-list rules, macOS-matching usability classification, teardown
PID safety guards, and `--summarize` aggregation.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "benchmarks") not in sys.path:
    sys.path.insert(0, str(ROOT / "benchmarks"))

import windows_coverage as wc  # noqa: E402


# =============================================================================
# Token & Classification Logic (matching benchmarks/coverage.py)
# =============================================================================
def test_shot_tokens_matches_macos_formula() -> None:
    assert wc.shot_tokens(0, 800) == 0
    assert wc.shot_tokens(800, -10) == 0
    # 500x500 -> 250_000 / 750 = 333
    assert wc.shot_tokens(500, 500) == 333
    # Large 2560x1440 window capped by 1568 long edge & 1.15MP -> 1533
    assert wc.shot_tokens(2560, 1440) == 1533
    # 502x761 compact Calculator window on 1x DPI -> 509
    assert wc.shot_tokens(502, 761) == 509


def test_shown_names_inherits_child_text_to_nearest_actionable_only() -> None:
    text = "\n".join(
        [
            '[@s1] App "Main" w-100',
            ' e1 button "Save"',
            " e2 row",
            "  e3 cell",
            '   e4 text "Item Alpha"',
            " e5 row",
            "  e6 group",
            '   e7 text "Item Beta"',
            " e8 row",
            "  e9 group",
            "   e10 group",
            '    e11 text "Too Deep"',
            " e12 row",
            '  e13 button "Actionable Child"',
        ]
    )
    actionable = {"e1", "e2", "e3", "e5", "e8", "e12", "e13"}
    shown = wc.shown_names(text, actionable)

    assert shown["e1"] is True
    # e4 ("Item Alpha") is 1 level under e3 (cell), so e3 gets credit, NOT e2 (row)
    assert shown["e3"] is True
    assert shown["e2"] is False
    # e7 ("Item Beta") passes through non-actionable e6 (group) within 2 levels -> credits e5
    assert shown["e5"] is True
    # e11 is 3 indentation levels below e8 -> too deep, does NOT credit e8
    assert shown["e8"] is False
    # e13 is itself actionable -> does not propagate upward to e12
    assert shown["e13"] is True
    assert shown["e12"] is False


def test_classify_snapshot_usability_strict_vs_loose_and_buckets() -> None:
    # 1) Normal usable (>= 5 strict named and text < shot)
    assert wc.classify_snapshot_usability(
        strict_named=12,
        named_refs=14,
        actionable_refs=15,
        actionable_shown=15,
        text_tokens=400,
        shot_toks=1200,
        complete=True,
        skeleton=False,
    ) == ("usable", "usable", "", "")

    # 2) Small complete non-skeleton window with < 5 refs, all named -> strict usable
    assert wc.classify_snapshot_usability(
        strict_named=3,
        named_refs=3,
        actionable_refs=3,
        actionable_shown=3,
        text_tokens=120,
        shot_toks=600,
        complete=True,
        skeleton=False,
    ) == ("usable", "usable", "", "")

    # 3) Same small count when skeleton=True -> strict fail, loose usable
    strict_st, loose_st, _, bucket = wc.classify_snapshot_usability(
        strict_named=3,
        named_refs=3,
        actionable_refs=3,
        actionable_shown=3,
        text_tokens=120,
        shot_toks=600,
        complete=True,
        skeleton=True,
    )
    assert (strict_st, loose_st, bucket) == ("fail", "usable", "insufficient_named_refs")

    # 4) Loose usable via unnamed textbox/scrollarea while strict_named < 5
    strict_st, loose_st, _, bucket = wc.classify_snapshot_usability(
        strict_named=2,
        named_refs=6,
        actionable_refs=8,
        actionable_shown=8,
        text_tokens=200,
        shot_toks=1000,
        complete=True,
        skeleton=False,
    )
    assert (strict_st, loose_st, bucket) == ("fail", "usable", "insufficient_named_refs")

    # 5) Token heavy (text >= shot)
    strict_st, loose_st, _, bucket = wc.classify_snapshot_usability(
        strict_named=38,
        named_refs=38,
        actionable_refs=38,
        actionable_shown=38,
        text_tokens=553,
        shot_toks=509,
        complete=True,
        skeleton=False,
    )
    assert (strict_st, loose_st, bucket) == ("fail", "fail", "token_heavy")

    # 6) Empty / opaque tree (0 actionable refs)
    strict_st, loose_st, _, bucket = wc.classify_snapshot_usability(
        strict_named=0,
        named_refs=0,
        actionable_refs=0,
        actionable_shown=0,
        text_tokens=40,
        shot_toks=1000,
        complete=True,
        skeleton=False,
    )
    assert (strict_st, loose_st, bucket) == ("fail", "fail", "empty_or_opaque_tree")

    # 7) No bounds (shot_toks == 0)
    strict_st, loose_st, _, bucket = wc.classify_snapshot_usability(
        strict_named=10,
        named_refs=10,
        actionable_refs=10,
        actionable_shown=10,
        text_tokens=100,
        shot_toks=0,
        complete=True,
        skeleton=False,
    )
    assert (strict_st, loose_st, bucket) == ("fail", "fail", "no_bounds")


# =============================================================================
# Discovery Parser & KnownFolder Expansion
# =============================================================================
def test_split_windows_args_strips_outer_quotes() -> None:
    assert wc.split_windows_args("") == []
    assert wc.split_windows_args(r'"C:\Program Files\Python312\Lib\idlelib\idle.pyw"') == [
        r"C:\Program Files\Python312\Lib\idlelib\idle.pyw"
    ]
    assert wc.split_windows_args('/memoryWindow "start now"') == ["/memoryWindow", "start now"]


def test_expand_known_folder_path_case_insensitive_env() -> None:
    env = {
        "SYSTEMROOT": r"C:\Windows",
        "PROGRAMFILES": r"C:\Program Files",
        "PROGRAMFILES(X86)": r"C:\Program Files (x86)",
    }
    p1 = wc.expand_known_folder_path(r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\charmap.exe", env=env)
    assert p1 is not None
    assert p1.lower().endswith(r"windows\system32\charmap.exe")

    p2 = wc.expand_known_folder_path(r"{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}\HNC\Hwp.exe", env=env)
    assert p2 is not None
    assert "program files (x86)" in p2.lower()

    p3 = wc.expand_known_folder_path(r"C:\Tools\MyApp.exe", env=env)
    assert p3 is not None and p3.lower().endswith("myapp.exe")

    assert wc.expand_known_folder_path("Microsoft.WindowsCalculator_8wekyb3d8bbwe!App", env=env) is None
    assert wc.expand_known_folder_path("{00000000-0000-0000-0000-000000000000}\\foo.exe", env=env) is None


def test_parse_discovered_apps_merges_dedups_and_classifies(tmp_path: Path) -> None:
    env = {
        "SYSTEMROOT": r"C:\Windows",
        "PROGRAMFILES": r"C:\Program Files",
        "PROGRAMFILES(X86)": r"C:\Program Files (x86)",
    }
    electron_dir = tmp_path / "CustomElectron"
    (electron_dir / "resources").mkdir(parents=True)
    (electron_dir / "resources" / "app.asar").write_bytes(b"asar")
    electron_exe = str(electron_dir / "MyElectron.exe")

    start_apps = [
        {"Name": "계산기", "AppID": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"},
        {"Name": "문자표", "AppID": r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\charmap.exe"},
        {"Name": "Excel", "AppID": "Microsoft.Office.EXCEL.EXE.15"},
        {"Name": "한글 2024", "AppID": r"{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}\HNC\Bin\Hwp.exe"},
        {"Name": "Discord", "AppID": "com.squirrel.Discord.Discord"},
        {"Name": "OneNote", "AppID": "Microsoft.Office.ONENOTE.EXE.15"},
        {"Name": "Sticky Notes (new)", "AppID": "Microsoft.Office.OneNote.MemoryPreview"},
        {"Name": "MyElectron", "AppID": electron_exe},
    ]
    lnks = [
        # Localized English duplicate of 문자표 -> must be deduplicated
        {"Name": "Character Map", "Target": r"C:\Windows\System32\charmap.exe", "Args": "", "Path": "a.lnk"},
        # Duplicate Discord entries with/without squirrel args -> must be deduplicated
        {"Name": "Discord", "Target": r"C:\Users\u\Discord\Discord.exe", "Args": "", "Path": "b.lnk"},
        {
            "Name": "Discord",
            "Target": r"C:\Users\u\Discord\Discord.exe",
            "Args": "--processStart Discord.exe",
            "Path": "c.lnk",
        },
        # Enriches Office ProgIDs
        {"Name": "Excel", "Target": r"C:\Program Files\Office\EXCEL.EXE", "Args": "", "Path": "d.lnk"},
        {"Name": "OneNote", "Target": r"C:\Program Files\Office\ONENOTE.EXE", "Args": "", "Path": "e.lnk"},
        {
            "Name": "Sticky Notes (new)",
            "Target": r"C:\Program Files\Office\ONENOTE.EXE",
            "Args": "/memoryWindow start",
            "Path": "f.lnk",
        },
        # Distinct .lnk-only app -> must be supplemented
        {"Name": "StandaloneTool", "Target": r"C:\Tools\StandaloneTool.exe", "Args": "", "Path": "g.lnk"},
    ]
    appx = [
        {
            "PackageFamilyName": "Microsoft.WindowsCalculator_8wekyb3d8bbwe",
            "InstallLocation": r"C:\Program Files\WindowsApps\Calc",
        }
    ]

    apps = wc.parse_discovered_apps(start_apps, lnks, appx, env=env)
    by_name = {a.name: a for a in apps}

    assert "Character Map" not in by_name  # deduplicated against 문자표
    assert sum(1 for a in apps if a.name == "Discord") == 1
    assert "OneNote" in by_name and "Sticky Notes (new)" in by_name  # distinct args preserved
    assert "StandaloneTool" in by_name and by_name["StandaloneTool"].source == "startmenu_lnk"

    assert by_name["계산기"].app_type == "uwp"
    assert by_name["계산기"].install_dir == r"C:\Program Files\WindowsApps\Calc"
    assert by_name["문자표"].app_type == "win32"
    assert by_name["Excel"].app_type == "office" and by_name["Excel"].framework == "ms_office"
    assert by_name["한글 2024"].app_type == "office" and by_name["한글 2024"].framework == "hancom_office"
    assert by_name["Discord"].app_type == "electron_chromium"
    assert by_name["MyElectron"].app_type == "electron_chromium" and by_name["MyElectron"].framework == "electron"


# =============================================================================
# Strict Safety Skip-List Tests
# =============================================================================
@pytest.mark.parametrize(
    ("app", "expected_bucket"),
    [
        # Host / agent apps
        (wc.DiscoveredApp("Paseo", "sh.paseo.desktop", r"C:\Paseo\Paseo.exe"), "host_or_agent_app"),
        (
            wc.DiscoveredApp("Visual Studio Code", "Microsoft.VisualStudioCode", r"C:\Code\Code.exe"),
            "host_or_agent_app",
        ),
        (wc.DiscoveredApp("ChatGPT", "OpenAI.Codex_2p2nqsd0c76g0!App"), "host_or_agent_app"),
        # Installers / uninstallers / updaters
        (
            wc.DiscoveredApp("UninstallMyth.Cool", r"C:\Myth\UninstallMythCool.exe", r"C:\Myth\UninstallMythCool.exe"),
            "installer_or_uninstaller",
        ),
        (
            wc.DiscoveredApp("팟플레이어-64비트 제거", r"C:\Pot\uninstall.exe", r"C:\Pot\uninstall.exe"),
            "installer_or_uninstaller",
        ),
        (
            wc.DiscoveredApp("한컴 자동 업데이트 2024", r"C:\HNC\HncUpdater.exe", r"C:\HNC\HncUpdater.exe"),
            "installer_or_uninstaller",
        ),
        (wc.DiscoveredApp("Nsight Redistributable", r"C:\nv.msi", r"C:\nv.msi"), "installer_or_uninstaller"),
        (wc.DiscoveredApp("LG Monitor App Installer", "LGElectronics.LGMonitorApp_x!App"), "installer_or_uninstaller"),
        # Non-GUI docs / URLs / scripts
        (wc.DiscoveredApp("Node.js website", "https://nodejs.org/"), "non_gui_doc_or_url"),
        (wc.DiscoveredApp("HWiNFO Manual", r"C:\HWiNFO\Manual.pdf", r"C:\HWiNFO\Manual.pdf"), "non_gui_doc_or_url"),
        (wc.DiscoveredApp("Visual Profiler", r"C:\CUDA\nvvp.bat", r"C:\CUDA\nvvp.bat"), "non_gui_doc_or_url"),
        (wc.DiscoveredApp("Python 3.12 Module Docs", "id", r"C:\Py\python.exe", "-m pydoc -b"), "non_gui_doc_or_url"),
        # CLI shells / terminals
        (
            wc.DiscoveredApp("명령 프롬프트", r"C:\Windows\System32\cmd.exe", r"C:\Windows\System32\cmd.exe"),
            "shell_or_cli",
        ),
        (wc.DiscoveredApp("터미널", "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"), "shell_or_cli"),
        (wc.DiscoveredApp("Git Bash", "guid", r"C:\Git\git-bash.exe"), "shell_or_cli"),
        (wc.DiscoveredApp("Python 3.12 (64-bit)", r"C:\Py\python.exe", r"C:\Py\python.exe"), "shell_or_cli"),
        # Admin / UAC / MMC / Overlays / Driver utilities
        (
            wc.DiscoveredApp("레지스트리 편집기", r"C:\Windows\regedit.exe", r"C:\Windows\regedit.exe"),
            "system_admin_uac_or_overlay",
        ),
        (wc.DiscoveredApp("이벤트 뷰어", "guid", r"C:\Windows\System32\eventvwr.msc"), "system_admin_uac_or_overlay"),
        (wc.DiscoveredApp("작업 관리자", "guid", r"C:\Windows\System32\taskmgr.exe"), "system_admin_uac_or_overlay"),
        (
            wc.DiscoveredApp(
                "Administrative Tools", "id", r"C:\Windows\System32\control.exe", "/name Microsoft.AdministrativeTools"
            ),
            "system_admin_uac_or_overlay",
        ),
        (wc.DiscoveredApp("Game Bar", "Microsoft.XboxGamingOverlay_8wekyb3d8bbwe!App"), "system_admin_uac_or_overlay"),
        (wc.DiscoveredApp("MSI Afterburner", "id", r"C:\MSI\MSIAfterburner.exe"), "system_admin_uac_or_overlay"),
        (wc.DiscoveredApp("원격 데스크톱 연결", "Microsoft.Windows.RemoteDesktop"), "system_admin_uac_or_overlay"),
        (
            wc.DiscoveredApp("빠른 지원", "MicrosoftCorporationII.QuickAssist_8wekyb3d8bbwe!App"),
            "system_admin_uac_or_overlay",
        ),
        # Games / DRM launchers
        (wc.DiscoveredApp("Counter-Strike 2", "steam://rungameid/730"), "game_or_drm_launcher"),
        (wc.DiscoveredApp("Steam", r"C:\Steam\steam.exe", r"C:\Steam\steam.exe"), "game_or_drm_launcher"),
        (wc.DiscoveredApp("VALORANT", "guid", r"C:\Riot\RiotClientServices.exe"), "game_or_drm_launcher"),
        (wc.DiscoveredApp("XBOX", "Microsoft.GamingApp_8wekyb3d8bbwe!Microsoft.Xbox.App"), "game_or_drm_launcher"),
    ],
)
def test_classify_exclusion_blocks_unsafe_apps(app: wc.DiscoveredApp, expected_bucket: str) -> None:
    res = wc.classify_exclusion(app, host_exes={"paseo.exe", "explorer.exe", "powershell.exe", "python.exe"})
    assert res is not None
    assert res[0] == expected_bucket


@pytest.mark.parametrize(
    "app",
    [
        wc.DiscoveredApp(
            "계산기",
            "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
            package_family="Microsoft.WindowsCalculator_8wekyb3d8bbwe",
            app_type="uwp",
        ),
        wc.DiscoveredApp(
            "메모장",
            "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
            package_family="Microsoft.WindowsNotepad_8wekyb3d8bbwe",
            app_type="uwp",
        ),
        wc.DiscoveredApp("파일 탐색기", "Microsoft.Windows.Explorer", app_type="win32"),
        wc.DiscoveredApp("제어판", "Microsoft.Windows.ControlPanel", app_type="win32"),
        wc.DiscoveredApp("Word", "Microsoft.Office.WINWORD.EXE.15", r"C:\Office\WINWORD.EXE", app_type="office"),
        wc.DiscoveredApp("한글 2024", r"C:\HNC\Hwp.exe", r"C:\HNC\Hwp.exe", app_type="office"),
        wc.DiscoveredApp("Microsoft Edge", "MSEdge", r"C:\Edge\msedge.exe", app_type="electron_chromium"),
        wc.DiscoveredApp("IDLE (Python 3.12 64-bit)", "guid", r"C:\Py\pythonw.exe", "idle.pyw", app_type="win32"),
        wc.DiscoveredApp("반디집", r"C:\Bandizip\Bandizip.exe", r"C:\Bandizip\Bandizip.exe", app_type="win32"),
    ],
)
def test_classify_exclusion_allows_safe_gui_apps(app: wc.DiscoveredApp) -> None:
    # Even when explorer.exe / powershell.exe / python.exe are in host_exes, safe GUI apps pass.
    assert wc.classify_exclusion(app, host_exes={"paseo.exe", "explorer.exe", "powershell.exe", "python.exe"}) is None


# =============================================================================
# Teardown PID Safety Guard
# =============================================================================
def test_compute_teardown_pids_only_returns_new_owned_non_protected_pids() -> None:
    app = wc.DiscoveredApp("Bandizip", r"C:\Bandizip\Bandizip.exe", r"C:\Bandizip\Bandizip.exe")
    before_pids = {10, 20, 30, 40}
    after_procs = {
        10: ("explorer.exe", 1),
        20: ("paseo.exe", 10),
        30: ("bandizip.exe", 10),  # preexisting instance -> must NEVER be killed
        40: ("applicationframehost.exe", 1),
        100: ("bandizip.exe", 20),  # newly launched app
        101: ("helper.exe", 100),  # newly launched child of 100
        102: ("svchost.exe", 1),  # unrelated OS service -> must NEVER be killed
        103: ("runtimebroker.exe", 100),  # protected OS broker -> must NEVER be killed
        104: ("systemsettings.exe", 1),  # protected -> must NEVER be killed
        105: ("unrelated.exe", 1),  # unrelated process -> must NEVER be killed
    }
    kill = wc._compute_teardown_pids(
        app,
        before_pids=before_pids,
        after_procs=after_procs,
        seed_pids={100},
        host_pids={20},
    )
    assert kill == [100, 101]


# =============================================================================
# Summary & CLI Aggregation
# =============================================================================
def test_compute_summary_and_cli_summarize(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sample_rows = [
        wc.CoverageRow(
            app="Notepad",
            app_id="Microsoft.WindowsNotepad!App",
            app_type="uwp",
            framework="uwp_winui",
            status="usable",
            strict="usable",
            mode="launched",
            nodes=50,
            ref_count=27,
            actionable_refs=27,
            named_refs=25,
            strict_named=25,
            actionable_shown=27,
            named_actionable_ratio=0.926,
            snapshot_ms=80.0,
            text_tokens=500,
            shot_tokens=1300,
            ratio=0.385,
            size="1269x777",
            complete=True,
        ).to_dict(),
        wc.CoverageRow(
            app="Word",
            app_id="Microsoft.Office.WINWORD.EXE.15",
            app_type="office",
            framework="ms_office",
            status="usable",
            strict="usable",
            mode="launched",
            nodes=170,
            ref_count=120,
            actionable_refs=120,
            named_refs=118,
            strict_named=110,
            actionable_shown=115,
            named_actionable_ratio=0.957,
            snapshot_ms=420.0,
            text_tokens=600,
            shot_tokens=1533,
            ratio=0.391,
            size="1920x1080",
            complete=True,
        ).to_dict(),
        wc.CoverageRow(
            app="Calculator",
            app_id="Microsoft.WindowsCalculator!App",
            app_type="uwp",
            framework="uwp_winui",
            status="fail",
            strict="fail",
            mode="launched",
            nodes=54,
            ref_count=38,
            actionable_refs=38,
            named_refs=38,
            strict_named=38,
            actionable_shown=38,
            named_actionable_ratio=1.0,
            snapshot_ms=120.0,
            text_tokens=553,
            shot_tokens=509,
            ratio=1.086,
            size="502x761",
            complete=True,
            reason="text tokens (553) >= screenshot tokens (509)",
            bucket="token_heavy",
        ).to_dict(),
        wc.CoverageRow(
            app="Steam",
            app_id=r"C:\Steam\steam.exe",
            app_type="win32",
            framework="win32_native",
            status="excluded",
            strict="excluded",
            mode="skipped",
            reason="game or DRM/anti-cheat launcher — unsafe/fullscreen",
            bucket="game_or_drm_launcher",
        ).to_dict(),
    ]

    results_path = tmp_path / "results.jsonl"
    results_path.write_text("\n".join(json.dumps(r) for r in sample_rows) + "\n", encoding="utf-8")

    loaded = list(wc.load_results_jsonl(results_path).values())
    s = wc.compute_summary(loaded)
    assert s["total_discovered"] == 4
    assert s["excluded"] == 1
    assert s["tested"] == 3
    assert s["strict_usable"] == 2
    assert s["strict_rate"] == 66.7
    assert s["loose_usable"] == 2
    assert s["by_type"]["uwp"]["tested"] == 2
    assert s["by_type"]["uwp"]["strict_usable"] == 1
    assert s["by_type"]["office"]["strict_rate"] == 100.0
    assert s["fail_buckets"] == {"token_heavy": 1}
    assert s["skip_buckets"] == {"game_or_drm_launcher": 1}

    rc = wc.main(["--out-dir", str(tmp_path), "--summarize"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "2 / 3 (66.7%)" in out
    assert "UWP / WinUI / Store" in out
    assert "Office (Microsoft & Hancom)" in out
    assert "`token_heavy`: 1" in out
