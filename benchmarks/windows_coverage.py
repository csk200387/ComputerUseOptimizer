"""Windows installed-app UIA coverage probe — matches macOS `benchmarks/coverage.py` methodology.

Discovers installed Windows GUI applications via `Get-StartApps` supplemented by safe
Start Menu `.lnk` target resolution and `Get-AppxPackage` metadata, applies a strict
safety skip-list, probes each safe app read-only through CUOP's Windows UIA backend,
and classifies usability using the exact criteria from `benchmarks/coverage.py`:

- Strict usable (primary metric): snapshot succeeds, >= 5 named actionable refs visible in
  the rendered compact text (including unnamed row/cell items whose child text/heading within
  2 indentation levels is named, or all visible actionable refs when the whole non-skeleton
  window was captured), AND `text_tokens < shot_tokens` (tiktoken o200k vs 1568px / 1.15MP
  screenshot token estimate).
- Loose usable (secondary metric): same token efficiency check over the full snapshot refmap,
  counting unnamed `textbox`/`scrollarea` controls as named.

Safety invariants:
- Strictly read-only: NEVER clicks, types, or sends hotkeys to probed apps.
- Skips uninstallers, updaters, installers, setup wizards, CLI shells/terminals, host/agent
  apps, admin/UAC/MMC/recovery utilities, interactive capture/accessibility overlays,
  hardware/driver utilities, and games/DRM launchers.
- Already-running user apps are NEVER launched or terminated (read-only snapshot only).
- Launched apps use isolated temp `CUOP_HOME` and `CUOP_OVERLAY=0`, record `before_pids` /
  `before_hwnds` before launch, and close/terminate ONLY newly spawned windows & PIDs.
- Immediately fsyncs every app's result to `<out_dir>/results.jsonl` and logs to
  `<out_dir>/progress.log`, supporting `--resume`, `--dry-run`, `--limit`, and `--summarize`.

Usage:
    uv run python -u benchmarks/windows_coverage.py --dry-run
    uv run python -u benchmarks/windows_coverage.py --out-dir logs/windows-coverage
    uv run python -u benchmarks/windows_coverage.py --out-dir logs/windows-coverage --resume
    uv run python -u benchmarks/windows_coverage.py --out-dir logs/windows-coverage --summarize
"""
# pyright: basic

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT_DIR = ROOT / "logs" / "windows-coverage"

# Matches compact text output lines: `  e12 role "Name" ...` (exact match with benchmarks/coverage.py)
LINE_RE = re.compile(r'^\s*(e\d+) \S+( ")?')

DEFAULT_PER_APP_TIMEOUT_S = 20.0
LAUNCH_WAIT_S = 12.0
SNAPSHOT_TIMEOUT_MS = 6000

# Windows KnownFolder GUIDs that appear in Get-StartApps AppID paths.
KNOWN_FOLDER_GUIDS: dict[str, tuple[str, str]] = {
    "{6d809377-6af0-444b-8957-a3773f02200e}": ("ProgramFiles", ""),
    "{7c5a40ef-a0fb-4bfc-874a-c0f2e0b9fa8e}": ("ProgramFiles(x86)", ""),
    "{905e63b6-c1bf-494e-b29c-65b732d3d21a}": ("ProgramFiles", ""),
    "{1ac14e77-02e7-4e5d-b744-2eb1ae5198b7}": ("SystemRoot", "System32"),
    "{d65231b0-b2f1-4857-a4ce-a8e7c6ea7d27}": ("SystemRoot", "SysWOW64"),
    "{f38bf404-1d43-42f2-9305-67de0b28fc23}": ("SystemRoot", ""),
    "{f1b32785-6fba-4fcf-9d55-7b8e7f157091}": ("LOCALAPPDATA", ""),
    "{3eb685db-65f9-4cf6-a03a-e3ef65729f3d}": ("APPDATA", ""),
    "{5e6c858f-0e22-4760-9afe-ea3317b67173}": ("USERPROFILE", ""),
}

# Known StartApps ProgID / AppID -> executable filename hints.
KNOWN_APPID_EXES: dict[str, str] = {
    "msedge": "msedge.exe",
    "microsoft.office.winword.exe.15": "winword.exe",
    "microsoft.office.excel.exe.15": "excel.exe",
    "microsoft.office.powerpnt.exe.15": "powerpnt.exe",
    "microsoft.office.msaccess.exe.15": "msaccess.exe",
    "microsoft.office.onenote.exe.15": "onenote.exe",
    "microsoft.office.outlook.exe.15": "outlook.exe",
    "microsoft.office.setlang.exe.15": "setlang.exe",
    "microsoft.office.msoev.exe.15": "msoev.exe",
    "microsoft.office.lync.exe.15": "lync.exe",
    "microsoft.office.ocpubmgr.exe.15": "ocpubmgr.exe",
    "microsoft.office.spreadsheetcompare.exe.15": "spreadsheetcompare.exe",
    "microsoft.office.onenote.memorypreview": "onenote.exe",
    "microsoft.windows.explorer": "explorer.exe",
    "microsoft.windows.controlpanel": "explorer.exe",
    "microsoft.windows.mediaplayer32": "wmplayer.exe",
    "microsoft.visualstudiocode": "code.exe",
    "sh.paseo.desktop": "paseo.exe",
    "com.squirrel.discord.discord": "discord.exe",
    "com.nvidia.nvapp": "nvidia app.exe",
    "com.todesktop.241012ess7yxs0e": "comfy desktop.exe",
    "com.overwolf.curseforge": "curseforge.exe",
    "overwolf.client": "overwolflauncher.exe",
    "microsoft.skydrive.desktop": "onedrive.exe",
    "portal.apps.wdc.com": "wd discovery.exe",
    "velopack.alt": "alt.exe",
    "velopack.osulazer": "osu!.exe",
}

# Non-GUI / document / script file extensions that should never be launched as GUI apps.
NON_GUI_EXTS = frozenset(
    {
        ".pdf",
        ".html",
        ".htm",
        ".ini",
        ".txt",
        ".md",
        ".url",
        ".chm",
        ".doc",
        ".docx",
        ".rtf",
        ".xml",
        ".json",
        ".yaml",
        ".yml",
        ".bat",
        ".cmd",
        ".ps1",
        ".vbs",
        ".js",
        ".ico",
        ".lnk",
    }
)

# Processes that must NEVER be terminated by teardown under any circumstance.
NEVER_KILL_EXES = frozenset(
    {
        "explorer.exe",
        "applicationframehost.exe",
        "dwm.exe",
        "csrss.exe",
        "winlogon.exe",
        "lsass.exe",
        "services.exe",
        "smss.exe",
        "wininit.exe",
        "svchost.exe",
        "sihost.exe",
        "ctfmon.exe",
        "taskmgr.exe",
        "taskhostw.exe",
        "runtimebroker.exe",
        "backgroundtaskhost.exe",
        "dllhost.exe",
        "conhost.exe",
        "openconsole.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "searchhost.exe",
        "searchindexer.exe",
        "searchprotocolhost.exe",
        "textinputhost.exe",
        "systemsettings.exe",
        "smartscreen.exe",
        "msmpeng.exe",
        "wmiprvse.exe",
        "audiodg.exe",
        "tiworker.exe",
        "trustedinstaller.exe",
        "fontdrvhost.exe",
        "lsaiso.exe",
        "ntoskrnl.exe",
        "system",
        "registry",
        "paseo.exe",
        "code.exe",
        "antigravity.exe",
        "windowsterminal.exe",
        "wt.exe",
        "powershell.exe",
        "pwsh.exe",
        "cmd.exe",
        "python.exe",
        "python3.exe",
        "uv.exe",
        "node.exe",
        "git.exe",
        "nvidia overlay.exe",
        "nvcontainer.exe",
    }
)

# Shared host executables where checking "is exe running" does NOT mean the specific app is open.
SHARED_HOST_EXES = frozenset(
    {
        "explorer.exe",
        "applicationframehost.exe",
        "appvlp.exe",
        "pythonw.exe",
        "mmc.exe",
        "rundll32.exe",
        "control.exe",
    }
)

# --- Safety skip-list patterns ---
INSTALLER_RE = re.compile(
    r"(?:uninstall|unins\d*)|\b(install(?:er)?|setup|updat(?:er|e)|redistributable)\b"
    r"|제거|업데이트|설치|기본\s*설정",
    re.I,
)
INSTALLER_EXES = frozenset(
    {
        "msiexec.exe",
        "unins000.exe",
        "uninstall.exe",
        "hncupdater.exe",
        "hconfig.exe",
        "robloxstudioinstaller.exe",
    }
)

NON_GUI_DOC_RE = re.compile(
    r"\b(readme|manual|manuals|module\s+docs|release\s+notes|faqs?|documentation|"
    r"website|localization\s+reference|skin\s+format\s+reference|config\s+file|"
    r"support\s+center|samples)\b",
    re.I,
)

SHELL_CLI_EXES = frozenset(
    {
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "powershell_ise.exe",
        "conhost.exe",
        "wt.exe",
        "windowsterminal.exe",
        "git-bash.exe",
        "git-cmd.exe",
        "bash.exe",
        "sh.exe",
        "node.exe",
        "python.exe",
        "wsl.exe",
        "wslg.exe",
        "ubuntu.exe",
        "zutty.exe",
    }
)
SHELL_CLI_RE = re.compile(
    r"\b(command\s+prompt|powershell|git\s+bash|git\s+cmd|windows\s+terminal|terminal|"
    r"wsl|ubuntu|zutty|node\.js|visual\s+profiler)\b|명령\s*프롬프트|^터미널$",
    re.I,
)

HOST_AGENT_EXES = frozenset(
    {
        "code.exe",
        "paseo.exe",
        "antigravity.exe",
        "claude.exe",
        "codex.exe",
        "cursor.exe",
        "windsurf.exe",
    }
)
HOST_AGENT_APPID_RE = re.compile(
    r"(visualstudiocode|sh\.paseo|antigravity|openai\.codex|claude|cursor|windsurf)",
    re.I,
)
HOST_AGENT_NAME_RE = re.compile(
    r"^(visual\s+studio\s+code|paseo|antigravity|claude|codex|chatgpt)$",
    re.I,
)

ADMIN_UAC_OVERLAY_EXES = frozenset(
    {
        "regedit.exe",
        "mmc.exe",
        "taskmgr.exe",
        "perfmon.exe",
        "msconfig.exe",
        "cleanmgr.exe",
        "dfrgui.exe",
        "mstsc.exe",
        "recoverydrive.exe",
        "mdsched.exe",
        "iscsicpl.exe",
        "odbcad32.exe",
        "narrator.exe",
        "magnify.exe",
        "osk.exe",
        "voiceaccess.exe",
        "livecaptions.exe",
        "psr.exe",
        "msiafterburner.exe",
        "rtss.exe",
        "desktopoverlayhost.exe",
        "hwinfo64.exe",
        "cpuz.exe",
        "asus driverhub.exe",
        "nsight.monitor.exe",
        "deskflow.exe",
        "sunshine.exe",
        "hamachi-2-ui.exe",
        "onedrive.exe",
        "translucenttb.exe",
        "wslsettings.exe",
    }
)
ADMIN_UAC_OVERLAY_APPID_RE = re.compile(
    r"(remotedesktop|quickassist|administrativetools|xboxgamingoverlay|clicktodoapp|"
    r"webexperiencehost|rundialog|windowsbackup|windowshdrcalibration|armourycrate|"
    r"translucenttb|skydrive\.desktop)",
    re.I,
)
ADMIN_UAC_OVERLAY_NAME_RE = re.compile(
    r"(레지스트리\s*편집기|이벤트\s*뷰어|작업\s*관리자|작업\s*스케줄러|컴퓨터\s*관리|"
    r"성능\s*모니터|리소스\s*모니터|디스크\s*정리|드라이브\s*조각\s*모음|시스템\s*구성|"
    r"복구\s*드라이브|메모리\s*진단|원격\s*데스크톱|빠른\s*지원|방화벽|구성\s*요소\s*서비스|"
    r"^서비스$|내레이터|돋보기|화상\s*키보드|음성\s*액세스|라이브\s*캡션|단계\s*레코더|"
    r"수행하려면\s*클릭|^시작$|^실행$|game\s*bar|windows\s*tools|administrative\s+tools|"
    r"windows\s*백업|hdr\s*보정|msi\s*afterburner|rivatuner|hwinfo|cpu-z|driverhub|"
    r"armoury\s*crate|deskflow|apollo|hamachi|onedrive|translucenttb|nsight\s*monitor|"
    r"wsl\s*settings|odbc\s*데이터|iscsi)",
    re.I,
)

GAME_DRM_EXES = frozenset(
    {
        "steam.exe",
        "epicgameslauncher.exe",
        "riotclientservices.exe",
        "robloxplayerbeta.exe",
        "osu!.exe",
        "overwolflauncher.exe",
        "curseforge.exe",
        "multimc.exe",
    }
)
GAME_DRM_APPID_RE = re.compile(
    r"(^steam://|overwolf|curseforge|solitaire|microsoft\.gamingapp|osulazer)",
    re.I,
)
GAME_DRM_NAME_RE = re.compile(
    r"(^steam$|epic\s*games|riot\s*client|라이엇\s*클라이언트|league\s*of\s*legends|"
    r"valorant|roblox|osu!|overwolf|curseforge|thunderstore|multimc|solitaire|^xbox$)",
    re.I,
)

# Framework / category detection sets
OFFICE_EXES = frozenset(
    {
        "winword.exe",
        "excel.exe",
        "powerpnt.exe",
        "msaccess.exe",
        "onenote.exe",
        "outlook.exe",
        "setlang.exe",
        "msoev.exe",
        "lync.exe",
        "ocpubmgr.exe",
        "appvlp.exe",
        "spreadsheetcompare.exe",
        "hwp.exe",
        "hcell.exe",
        "hshow.exe",
        "hword.exe",
        "hpdf.exe",
    }
)
HANCOM_EXES = frozenset({"hwp.exe", "hcell.exe", "hshow.exe", "hword.exe", "hpdf.exe"})

ELECTRON_CHROMIUM_EXES = frozenset(
    {
        "msedge.exe",
        "chrome.exe",
        "brave.exe",
        "discord.exe",
        "slack.exe",
        "spotify.exe",
        "comfy desktop.exe",
        "nvidia app.exe",
        "wd discovery.exe",
        "code.exe",
        "paseo.exe",
        "alt.exe",
        "ms-teams.exe",
        "olk.exe",
    }
)
ELECTRON_CHROMIUM_APPID_RE = re.compile(
    r"(msedge|discord|slack|spotify|msteams|clipchamp|outlookforwindows|nvidia\.nvapp|"
    r"todesktop|wdc\.com|velopack\.alt|visualstudiocode|paseo)",
    re.I,
)

# Office / editor isolated temp fixture specs (matching benchmarks/windows_probe.py)
ISOLATED_LAUNCH_OVERRIDES: dict[str, tuple[str | None, tuple[str, ...]]] = {
    "winword.exe": (".docx", ("/n", "/q")),
    "excel.exe": (".xlsx", ("/e",)),
    "powerpnt.exe": (".pptx", ()),
    "notepad.exe": (".txt", ()),
}


@dataclass(frozen=True)
class DiscoveredApp:
    """Normalized installed Windows Start Menu / AppX application entry."""

    name: str
    app_id: str
    target_path: str | None = None
    arguments: str = ""
    package_family: str | None = None
    install_dir: str | None = None
    app_type: str = "win32"  # "uwp" | "win32" | "electron_chromium" | "office"
    framework: str = "win32_native"
    source: str = "startapps"
    dedup_key: str = ""

    @property
    def exe_name(self) -> str:
        if self.target_path:
            return Path(self.target_path).name.lower()
        hint = KNOWN_APPID_EXES.get(self.app_id.lower())
        if hint:
            return hint.lower()
        return ""


@dataclass
class CoverageRow:
    """Single app coverage probe record (persisted as one JSONL line)."""

    app: str
    app_id: str
    app_type: str
    framework: str
    status: str  # "usable" | "fail" | "excluded"
    strict: str  # "usable" | "fail" | "excluded"
    was_running: bool = False
    mode: str = "skipped"  # "launched" | "read_only" | "skipped"
    exe: str = ""
    nodes: int = 0
    ref_count: int = 0
    actionable_refs: int = 0
    named_refs: int = 0
    strict_named: int = 0
    actionable_shown: int = 0
    named_actionable_ratio: float | None = None
    snapshot_ms: float = 0.0
    text_tokens: int = 0
    shot_tokens: int = 0
    shot_tokens_1x: int = 0
    ratio: float | None = None
    size: str | None = None
    complete: bool = False
    skeleton: bool = False
    seconds: float = 0.0
    reason: str = ""
    bucket: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# =============================================================================
# Core classification & token helpers (exact match with benchmarks/coverage.py)
# =============================================================================
def shot_tokens(w: float, h: float) -> int:
    """Estimate vision screenshot token cost (1568px long edge, 1.15MP cap, w*h/750)."""
    if w <= 0 or h <= 0:
        return 0
    s = min(1.0, 1568 / max(w, h), math.sqrt(1_150_000 / (w * h)))
    return round(w * s * h * s / 750)


def shown_names(text: str, actionable: set[str]) -> dict[str, bool]:
    """Return eN -> whether a name is visible in rendered compact text.

    Exact port of `benchmarks/coverage.py::_shown_names`:
    Unnamed list cells/rows inherit visibility from a named `text`/`heading` descendant
    within 2 indentation levels, attributed to the nearest actionable ancestor only.
    """
    rows: list[tuple[int, str, str, bool]] = []
    for line in text.splitlines()[1:]:
        if m := LINE_RE.match(line):
            parts = line.split()
            rows.append((len(line) - len(line.lstrip(" ")), m[1], parts[1] if len(parts) > 1 else "", bool(m[2])))
    out = {eid: named for _, eid, _, named in rows}
    for i, (depth, _, role, named) in enumerate(rows):
        if role not in ("text", "heading") or not named or rows[i][1] in actionable:
            continue
        level = depth
        for j in range(i - 1, -1, -1):
            d, eid, _, _ = rows[j]
            if d >= level:
                continue
            if depth - d > 2:
                break
            if eid in actionable:
                out[eid] = True
                break
            level = d
    return out


def classify_snapshot_usability(
    *,
    strict_named: int,
    named_refs: int,
    actionable_refs: int,
    actionable_shown: int,
    text_tokens: int,
    shot_toks: int,
    complete: bool,
    skeleton: bool,
) -> tuple[str, str, str, str]:
    """Classify strict/loose usability matching `benchmarks/coverage.py`.

    Returns `(strict_status, loose_status, reason, fail_bucket)`.
    """
    if shot_toks <= 0:
        return "fail", "fail", "no bounds for the observed surface", "no_bounds"

    cheap = text_tokens < shot_toks
    whole = complete and not skeleton
    enough = named_refs >= 5 or (actionable_refs > 0 and named_refs == actionable_refs)
    strict_ok = strict_named >= 5 or (whole and actionable_shown > 0 and strict_named == actionable_shown)

    strict_status = "usable" if (strict_ok and cheap) else "fail"
    loose_status = "usable" if (enough and cheap) else "fail"

    if strict_status == "usable":
        return strict_status, loose_status, "", ""

    if not strict_ok:
        if actionable_refs == 0 and actionable_shown == 0:
            return strict_status, loose_status, "0 actionable refs exposed", "empty_or_opaque_tree"
        reason = f"only {strict_named} strict named actionable refs (loose={named_refs})"
        return strict_status, loose_status, reason, "insufficient_named_refs"

    return strict_status, loose_status, f"text tokens ({text_tokens}) >= screenshot tokens ({shot_toks})", "token_heavy"


# =============================================================================
# Discovery & Safety Filter (pure functions + PowerShell bridge)
# =============================================================================
def expand_known_folder_path(raw: str, env: dict[str, str] | None = None) -> str | None:
    """Expand `{KnownFolderGUID}\\...` or direct Windows path from Get-StartApps AppID."""
    s = raw.strip()
    if not s:
        return None
    raw_env = env if env is not None else dict(os.environ)
    env_map = {k.upper(): v for k, v in raw_env.items()}
    if s.startswith("{") and "}" in s:
        end = s.index("}") + 1
        guid = s[:end].lower()
        rest = s[end:].lstrip("\\/")
        mapping = KNOWN_FOLDER_GUIDS.get(guid)
        if mapping is None:
            return None
        env_var, subdir = mapping
        base = env_map.get(env_var.upper())
        if not base:
            return None
        parts = [base]
        if subdir:
            parts.append(subdir)
        if rest:
            parts.append(rest)
        return os.path.normpath(os.path.join(*parts))
    if len(s) >= 3 and s[1:3] in (":\\", ":/"):
        return os.path.normpath(s)
    return None


def classify_app_type(
    name: str,
    app_id: str,
    target_path: str | None,
    package_family: str | None,
    install_dir: str | None,
) -> tuple[str, str]:
    """Return `(app_type, framework)` for breakdown reporting.

    `app_type` is one of: `uwp`, `win32`, `electron_chromium`, `office`.
    """
    exe = Path(target_path).name.lower() if target_path else KNOWN_APPID_EXES.get(app_id.lower(), "")
    aid_low = app_id.lower()

    if exe in OFFICE_EXES or aid_low.startswith("microsoft.office."):
        fw = "hancom_office" if exe in HANCOM_EXES else "ms_office"
        return "office", fw

    if exe in ELECTRON_CHROMIUM_EXES or ELECTRON_CHROMIUM_APPID_RE.search(app_id):
        if "msedge" in exe or "chrome" in exe or "brave" in exe or aid_low == "msedge":
            return "electron_chromium", "chromium_browser"
        if "nvidia" in exe or "spotify" in aid_low or "spotify" in exe:
            return "electron_chromium", "cef_chromium"
        if package_family and ("teams" in aid_low or "clipchamp" in aid_low or "outlook" in aid_low):
            return "electron_chromium", "webview2_msix"
        return "electron_chromium", "electron"

    # Detect Electron/CEF/NW.js/Chromium markers on disk when install_dir is accessible.
    check_dir = Path(install_dir) if install_dir else (Path(target_path).parent if target_path else None)
    if check_dir and check_dir.is_dir():
        if (check_dir / "resources" / "app.asar").exists() or (check_dir / "electron.exe").exists():
            return "electron_chromium", "electron"
        if (
            (check_dir / "libcef.dll").exists()
            or (check_dir / "chrome_elf.dll").exists()
            or (check_dir / "chrome_100_percent.pak").exists()
        ):
            return "electron_chromium", "cef_chromium"

    if package_family or "!" in app_id:
        return "uwp", "uwp_winui"

    if exe in ("ncu-ui.exe", "nsys-ui.exe", "kakaotalkui.exe"):
        return "win32", "win32_qt"
    if exe in ("git-gui.exe", "pythonw.exe") or "idle" in name.lower():
        return "win32", "win32_tk"
    return "win32", "win32_native"


def parse_discovered_apps(
    start_apps: Sequence[dict[str, Any]],
    lnk_entries: Sequence[dict[str, Any]] = (),
    appx_packages: Sequence[dict[str, Any]] = (),
    *,
    env: dict[str, str] | None = None,
) -> list[DiscoveredApp]:
    """Merge Get-StartApps, Start Menu `.lnk` metadata, and AppX package paths cleanly."""
    appx_by_pfn: dict[str, str] = {}
    for pkg in appx_packages:
        pfn = str(pkg.get("PackageFamilyName") or "").strip()
        loc = str(pkg.get("InstallLocation") or "").strip()
        if pfn and loc:
            appx_by_pfn[pfn.lower()] = loc

    lnk_by_name: dict[str, list[dict[str, str]]] = defaultdict(list)
    for lnk in lnk_entries:
        lname = str(lnk.get("Name") or "").strip()
        if not lname:
            continue
        lnk_by_name[lname.lower()].append(
            {
                "name": lname,
                "target": str(lnk.get("Target") or "").strip(),
                "args": str(lnk.get("Args") or "").strip(),
                "path": str(lnk.get("Path") or "").strip(),
            }
        )

    # Also build a lookup by exe stem from .lnk targets to enrich localized StartApps names.
    lnk_by_exe: dict[str, dict[str, str]] = {}
    for items in lnk_by_name.values():
        for item in items:
            tgt = item["target"]
            if tgt and tgt.lower().endswith(".exe"):
                exe_low = Path(tgt).name.lower()
                lnk_by_exe.setdefault(exe_low, item)

    discovered: list[DiscoveredApp] = []
    seen_app_ids: set[str] = set()
    seen_target_keys: set[tuple[str, str]] = set()
    seen_non_exe_names: set[str] = set()

    def _register(
        *,
        name: str,
        app_id: str,
        target_path: str | None,
        arguments: str,
        source: str,
    ) -> None:
        aid_key = app_id.strip().lower()
        if not name.strip() or not aid_key:
            return
        if aid_key in seen_app_ids:
            return

        pfn: str | None = None
        install_dir: str | None = None
        if "!" in app_id:
            pfn = app_id.split("!", 1)[0]
            install_dir = appx_by_pfn.get(pfn.lower())

        norm_target = os.path.normpath(target_path) if target_path else None
        if norm_target and install_dir is None:
            install_dir = str(Path(norm_target).parent)

        # Deduplicate identical exe+args shortcuts (e.g. duplicate user+machine Start Menu entries).
        norm_args = " ".join(arguments.split()).lower()
        if norm_target:
            tkey = (norm_target.lower(), norm_args)
            if tkey in seen_target_keys:
                return
            seen_target_keys.add(tkey)
        elif not pfn and not aid_key.startswith(("http://", "https://", "steam://")):
            # Deduplicate repeated generic non-exe entries like duplicate "Uninstall"
            nkey = f"{name.strip().lower()}::{aid_key}"
            if nkey in seen_non_exe_names:
                return
            seen_non_exe_names.add(nkey)

        seen_app_ids.add(aid_key)
        app_type, framework = classify_app_type(name, app_id, norm_target, pfn, install_dir)
        dedup_key = f"{norm_target.lower()}|{norm_args}" if norm_target else aid_key
        discovered.append(
            DiscoveredApp(
                name=name.strip(),
                app_id=app_id.strip(),
                target_path=norm_target,
                arguments=arguments.strip(),
                package_family=pfn,
                install_dir=install_dir,
                app_type=app_type,
                framework=framework,
                source=source,
                dedup_key=dedup_key,
            )
        )

    for row in start_apps:
        name = str(row.get("Name") or "").strip()
        app_id = str(row.get("AppID") or "").strip()
        if not name or not app_id:
            continue
        target_path = expand_known_folder_path(app_id, env=env)
        arguments = ""

        # Enrich from Start Menu .lnk shortcuts when AppID is AutoGenerated or ProgID.
        lnk_hits = lnk_by_name.get(name.lower())
        if lnk_hits:
            best = lnk_hits[0]
            if not target_path and best["target"]:
                target_path = best["target"]
            if not arguments and best["args"]:
                arguments = best["args"]
        elif not target_path:
            hint_exe = KNOWN_APPID_EXES.get(app_id.lower())
            if hint_exe and hint_exe in lnk_by_exe:
                target_path = lnk_by_exe[hint_exe]["target"]
                arguments = lnk_by_exe[hint_exe]["args"]

        _register(
            name=name,
            app_id=app_id,
            target_path=target_path,
            arguments=arguments,
            source="startapps",
        )

    # Supplement with any safe Start Menu .lnk pointing to a real .exe not already discovered.
    seen_target_paths = {t for t, _ in seen_target_keys}
    seen_names_exes = {(a.name.lower(), a.exe_name) for a in discovered if a.exe_name}
    for lnk in lnk_entries:
        lname = str(lnk.get("Name") or "").strip()
        target = str(lnk.get("Target") or "").strip()
        args = str(lnk.get("Args") or "").strip()
        if not lname or not target or not target.lower().endswith(".exe"):
            continue
        norm_t = os.path.normpath(target)
        norm_t_low = norm_t.lower()
        norm_args = " ".join(args.split()).lower()
        if (norm_t_low, norm_args) in seen_target_keys:
            continue
        # Skip localized English .lnk duplicates when the exact exe is already covered by Get-StartApps.
        same_name_exe = (lname.lower(), Path(norm_t).name.lower()) in seen_names_exes
        if norm_t_low in seen_target_paths and (not norm_args or same_name_exe):
            continue
        _register(
            name=lname,
            app_id=norm_t,
            target_path=norm_t,
            arguments=args,
            source="startmenu_lnk",
        )
        seen_target_paths.add(norm_t_low)
        seen_names_exes.add((lname.lower(), Path(norm_t).name.lower()))

    discovered.sort(key=lambda a: (a.name.lower(), a.app_id.lower()))
    return discovered


def classify_exclusion(
    app: DiscoveredApp,
    *,
    host_exes: Iterable[str] = (),
) -> tuple[str, str] | None:
    """Return `(skip_bucket, reason)` if `app` must be skipped for safety, else `None`."""
    name = app.name.strip()
    aid = app.app_id.strip()
    aid_low = aid.lower()
    exe = app.exe_name.lower()
    target_low = (app.target_path or "").lower()
    args_low = app.arguments.lower()

    # Dynamic ancestor exes exclude explorer.exe (shell) and CLI shells (handled in shell_or_cli).
    dyn_hosts = {x.lower() for x in host_exes if x} - SHELL_CLI_EXES - {"explorer.exe", "uv.exe", "python3.exe"}
    host_set = HOST_AGENT_EXES | dyn_hosts

    # 1. Host IDEs / agent apps (highest priority safety guard)
    if exe in host_set or HOST_AGENT_APPID_RE.search(aid) or HOST_AGENT_NAME_RE.search(name):
        return "host_or_agent_app", "host IDE / agent app — never touch during sweep"

    # 2. Games & DRM / anti-cheat launchers
    if exe in GAME_DRM_EXES or GAME_DRM_APPID_RE.search(aid) or GAME_DRM_NAME_RE.search(name):
        return "game_or_drm_launcher", "game or DRM/anti-cheat launcher — unsafe/fullscreen"

    # 3. Uninstallers, installers, updaters, setup wizards, redistributables
    if (
        exe in INSTALLER_EXES
        or target_low.endswith(".msi")
        or aid_low.endswith(".msi")
        or INSTALLER_RE.search(name)
        or INSTALLER_RE.search(exe)
    ):
        return "installer_or_uninstaller", "installer / uninstaller / updater — mutates system"

    # 4. Non-GUI links, manuals, PDFs, HTML docs, folders, pydoc servers
    if aid_low.startswith(("http://", "https://", "mailto:")):
        return "non_gui_doc_or_url", "web URL shortcut — not a standalone desktop app"
    for candidate in (target_low, aid_low):
        ext = Path(candidate).suffix
        if ext in NON_GUI_EXTS:
            return "non_gui_doc_or_url", f"non-GUI document/script ({ext})"
    if exe == "hh.exe" or "pydoc" in args_low or NON_GUI_DOC_RE.search(name):
        return "non_gui_doc_or_url", "documentation / manual / folder shortcut"
    if app.target_path and Path(app.target_path).is_dir():
        return "non_gui_doc_or_url", "directory shortcut — not a GUI executable"

    # 5. Command-line shells, terminals, console REPLs, WSL
    if exe in SHELL_CLI_EXES or (SHELL_CLI_RE.search(name) and exe != "pythonw.exe"):
        return "shell_or_cli", "CLI shell / terminal / REPL — skipped for safety"

    # 6. Admin / UAC / MMC / recovery / remote / assistive overlay / hardware driver utilities
    if (
        exe in ADMIN_UAC_OVERLAY_EXES
        or target_low.endswith(".msc")
        or aid_low.endswith(".msc")
        or ADMIN_UAC_OVERLAY_APPID_RE.search(aid)
        or ADMIN_UAC_OVERLAY_NAME_RE.search(name)
    ):
        return "system_admin_uac_or_overlay", "admin/UAC, system utility, overlay, or driver daemon"

    return None


def discover_apps_live() -> list[DiscoveredApp]:
    """Query Windows StartApps, Start Menu `.lnk` shortcuts, and AppX packages via PowerShell."""
    if sys.platform != "win32":
        return []
    ps_script = r"""
$ErrorActionPreference = 'SilentlyContinue'
$startApps = @(Get-StartApps | Select-Object Name, AppID)
$sh = New-Object -ComObject WScript.Shell
$dirs = @(
    "$env:ProgramData\Microsoft\Windows\Start Menu\Programs",
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs"
)
$lnks = @()
foreach ($d in $dirs) {
    if (Test-Path $d) {
        Get-ChildItem -Path $d -Recurse -Filter *.lnk -ErrorAction SilentlyContinue | ForEach-Object {
            try {
                $sc = $sh.CreateShortcut($_.FullName)
                $lnks += [PSCustomObject]@{
                    Name = $_.BaseName
                    Target = $sc.TargetPath
                    Args = $sc.Arguments
                    Path = $_.FullName
                }
            } catch {}
        }
    }
}
$appx = @(Get-AppxPackage | Where-Object { $_.InstallLocation } | Select-Object PackageFamilyName, InstallLocation)
[PSCustomObject]@{
    start_apps = $startApps
    lnks = $lnks
    appx = $appx
} | ConvertTo-Json -Depth 4 -Compress
"""
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    payload = json.loads(res.stdout.strip() or "{}")
    start_apps = payload.get("start_apps") or []
    lnks = payload.get("lnks") or []
    appx = payload.get("appx") or []
    if isinstance(start_apps, dict):
        start_apps = [start_apps]
    if isinstance(lnks, dict):
        lnks = [lnks]
    if isinstance(appx, dict):
        appx = [appx]
    return parse_discovered_apps(start_apps, lnks, appx)


# =============================================================================
# Windows process & window tracking helpers
# =============================================================================
class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def snapshot_process_tree() -> dict[int, tuple[str, int]]:
    """Return `{pid: (exe_lower, ppid)}` via CreateToolhelp32Snapshot."""
    if sys.platform != "win32":
        return {}
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wt.BOOL
    kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return {}
    out: dict[int, tuple[str, int]] = {}
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                out[int(pe.th32ProcessID)] = (str(pe.szExeFile).lower(), int(pe.th32ParentProcessID))
                if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return out


def current_host_ancestors() -> tuple[set[int], set[str]]:
    """Return `(ancestor_pids, ancestor_exes)` from this Python process up to session root.

    Excludes `explorer.exe` from `ancestor_pids` because File Explorer / Control Panel windows
    are hosted by `explorer.exe` (and `NEVER_KILL_EXES` independently protects `explorer.exe`).
    """
    tree = snapshot_process_tree()
    pids: set[int] = set()
    exes: set[str] = set()
    seen: set[int] = set()
    cur = os.getpid()
    while cur and cur not in seen and cur in tree:
        seen.add(cur)
        exe, ppid = tree[cur]
        if exe and exe != "explorer.exe":
            pids.add(cur)
            exes.add(exe)
        cur = ppid
    return pids, exes


def _process_path_safe(pid: int) -> str:
    if sys.platform != "win32":
        return ""
    from cuop.collectors import win_uia

    try:
        return (win_uia._process_path(pid) or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _visible_windows_map() -> dict[int, dict[str, Any]]:
    """Return `{hwnd: window_info}` for all currently visible/uncloaked desktop windows."""
    if sys.platform != "win32":
        return {}
    from cuop.collectors import win_system, win_uia

    out: dict[int, dict[str, Any]] = {}
    for w in win_uia.cg_windows(on_screen=False):
        hwnd = int(w["kCGWindowNumber"])
        eff_pid = int(w["kCGWindowOwnerPID"])
        raw_pid = win_system._window_pid(hwnd)
        cls = win_system._window_class(hwnd)
        bounds = w.get("kCGWindowBounds") or {}
        out[hwnd] = {
            "hwnd": hwnd,
            "eff_pid": eff_pid,
            "raw_pid": raw_pid,
            "owner": str(w.get("kCGWindowOwnerName") or ""),
            "title": str(w.get("kCGWindowName") or ""),
            "cls": cls,
            "w": int(bounds.get("Width") or 0),
            "h": int(bounds.get("Height") or 0),
        }
    return out


def _post_wm_close(hwnd: int) -> None:
    if sys.platform != "win32" or hwnd <= 0:
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.PostMessageW.restype = wt.BOOL
    user32.PostMessageW(hwnd, 0x0010, 0, 0)


def split_windows_args(arguments: str) -> list[str]:
    """Split Windows `.lnk` command-line arguments cleanly without preserving outer quotes."""
    import shlex

    raw = arguments.strip()
    if not raw:
        return []
    try:
        tokens = shlex.split(raw, posix=False)
    except ValueError:
        return [raw]
    out: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            tok = tok[1:-1]
        if tok:
            out.append(tok)
    return out


def _create_isolated_fixture(tmp_dir: Path, ext: str) -> Path:
    path = tmp_dir / f"cuop-coverage{ext}"
    if ext == ".txt":
        path.write_text("", encoding="utf-8")
        return path
    if ext == ".docx":
        from docx import Document

        Document().save(str(path))
        return path
    if ext == ".xlsx":
        from openpyxl import Workbook

        Workbook().save(str(path))
        return path
    if ext == ".pptx":
        from pptx import Presentation

        prs = Presentation()
        prs.slides.add_slide(prs.slide_layouts[0])
        prs.save(str(path))
        return path
    path.write_bytes(b"")
    return path


def _find_already_running(
    app: DiscoveredApp,
    before_procs: dict[int, tuple[str, int]],
    before_hwnds: dict[int, dict[str, Any]],
) -> tuple[bool, int | None]:
    """Detect whether `app` is already running and return `(was_running, existing_hwnd)`."""
    exe = app.exe_name.lower()
    aid_low = app.app_id.lower()

    # Special case: File Explorer / Control Panel live inside explorer.exe (desktop shell).
    # Only treat as "already running" if a CabinetWClass folder window is actually open.
    if aid_low == "microsoft.windows.explorer":
        for hwnd, info in before_hwnds.items():
            if info["cls"] == "CabinetWClass":
                return True, hwnd
        return False, None
    if aid_low == "microsoft.windows.controlpanel":
        for hwnd, info in before_hwnds.items():
            title = str(info["title"])
            if info["cls"] == "CabinetWClass" and ("제어판" in title or "control panel" in title.lower()):
                return True, hwnd
        return False, None

    matched_pids: set[int] = set()
    if exe and exe not in SHARED_HOST_EXES:
        for pid, (pexe, _) in before_procs.items():
            if pexe == exe:
                matched_pids.add(pid)

    if not matched_pids and app.install_dir:
        idir = os.path.normcase(os.path.normpath(app.install_dir))
        # Avoid matching generic system folders like C:\Windows\System32.
        if not idir.endswith(("\\system32", "\\syswow64", "\\windows")):
            for pid in before_procs:
                ppath = os.path.normcase(_process_path_safe(pid))
                if ppath and ppath.startswith(idir + os.sep):
                    matched_pids.add(pid)

    if not matched_pids:
        return False, None

    # Prefer the largest visible window belonging to a matched PID.
    cand_hwnds = [
        info
        for info in before_hwnds.values()
        if info["eff_pid"] in matched_pids or info["raw_pid"] in matched_pids
    ]
    if cand_hwnds:
        best = max(cand_hwnds, key=lambda x: x["w"] * x["h"])
        return True, int(best["hwnd"])
    # Windows 11 pre-warms suspended UWP apps (e.g. SystemSettings) with no visible window.
    # Allow launching via shell:AppsFolder while teardown still protects all `before_pids`.
    if app.package_family:
        return False, None
    return True, None


def _pick_best_window(
    app: DiscoveredApp,
    before_pids: set[int],
    before_hwnds: dict[int, dict[str, Any]],
    current_hwnds: dict[int, dict[str, Any]],
    host_pids: set[int],
) -> dict[str, Any] | None:
    """Select the best newly opened desktop window belonging to the launched app."""
    new_wins = [info for hwnd, info in current_hwnds.items() if hwnd not in before_hwnds]
    if not new_wins:
        return None
    filtered: list[dict[str, Any]] = []
    aid_low = app.app_id.lower()
    is_explorer_app = aid_low in ("microsoft.windows.explorer", "microsoft.windows.controlpanel")
    for info in new_wins:
        eff_pid = int(info["eff_pid"])
        raw_pid = int(info["raw_pid"])
        if eff_pid in host_pids or raw_pid in host_pids:
            continue
        if is_explorer_app:
            if info["cls"] == "CabinetWClass" or info["owner"].lower() == "explorer":
                filtered.append(info)
            continue
        if eff_pid not in before_pids or raw_pid not in before_pids or info["cls"] == "ApplicationFrameWindow":
            filtered.append(info)
    if not filtered:
        return None
    # Prefer non-tiny main windows over small splash/notification windows.
    return max(filtered, key=lambda x: (x["w"] >= 200 and x["h"] >= 150, x["w"] * x["h"]))


def _compute_teardown_pids(
    app: DiscoveredApp,
    before_pids: set[int],
    after_procs: dict[int, tuple[str, int]],
    seed_pids: set[int],
    host_pids: set[int],
) -> list[int]:
    """Compute the strict set of newly spawned PIDs safe to terminate for `app`."""
    new_pids = set(after_procs) - before_pids
    if not new_pids:
        return []

    app_exe = app.exe_name.lower()
    idir = os.path.normcase(os.path.normpath(app.install_dir)) if app.install_dir else ""
    if idir.endswith(("\\system32", "\\syswow64", "\\windows")):
        idir = ""

    matched: set[int] = set(seed_pids & new_pids)
    for pid in new_pids:
        exe, _ = after_procs[pid]
        if exe in NEVER_KILL_EXES or pid in host_pids:
            continue
        if app_exe and app_exe not in SHARED_HOST_EXES and exe == app_exe:
            matched.add(pid)
        elif idir:
            ppath = os.path.normcase(_process_path_safe(pid))
            if ppath and ppath.startswith(idir + os.sep):
                matched.add(pid)

    # Expand to descendants of matched PIDs that were also newly spawned.
    changed = True
    while changed:
        changed = False
        for pid in new_pids:
            if pid in matched or pid in host_pids:
                continue
            exe, ppid = after_procs[pid]
            if exe in NEVER_KILL_EXES:
                continue
            if ppid in matched:
                matched.add(pid)
                changed = True

    return sorted(
        pid
        for pid in matched
        if pid not in before_pids
        and pid not in host_pids
        and after_procs.get(pid, ("", 0))[0] not in NEVER_KILL_EXES
    )


def _bounds_from_snapshot(snap: Any, win_uia: Any) -> Any:
    if snap.window_id is not None:
        win = next((w for w in win_uia.app_windows(snap.pid) if w.id == snap.window_id), None)
        if win is not None and win.bounds is not None and win.bounds.w > 0 and win.bounds.h > 0:
            return win.bounds
        b = win_uia.window_rect(snap.window_id)
        if b is not None and b.w > 0 and b.h > 0:
            return b
    boxes = [r.bounds for r in snap.refs.values() if r.bounds and r.bounds.w > 0 and r.bounds.h > 0]
    if not boxes:
        return None
    x0 = min(b.x for b in boxes)
    y0 = min(b.y for b in boxes)
    x1 = max(b.x + b.w for b in boxes)
    y1 = max(b.y + b.h for b in boxes)
    return type(boxes[0])(x=x0, y=y0, w=x1 - x0, h=y1 - y0)


def probe_app(
    app: DiscoveredApp,
    *,
    host_pids: set[int],
    host_exes: set[str],
    timeout_s: float = DEFAULT_PER_APP_TIMEOUT_S,
) -> CoverageRow:
    """Safely probe a single installed Windows app read-only and classify UIA usability."""
    t0 = time.monotonic()
    excl = classify_exclusion(app, host_exes=host_exes)
    if excl is not None:
        bucket, reason = excl
        return CoverageRow(
            app=app.name,
            app_id=app.app_id,
            app_type=app.app_type,
            framework=app.framework,
            status="excluded",
            strict="excluded",
            mode="skipped",
            exe=app.exe_name,
            seconds=round(time.monotonic() - t0, 2),
            reason=reason,
            bucket=bucket,
        )

    if sys.platform != "win32":
        return CoverageRow(
            app=app.name,
            app_id=app.app_id,
            app_type=app.app_type,
            framework=app.framework,
            status="fail",
            strict="fail",
            mode="skipped",
            exe=app.exe_name,
            seconds=round(time.monotonic() - t0, 2),
            reason="windows_only",
            bucket="platform_unsupported",
        )

    from cuop.collectors import win_system, win_uia
    from cuop.desktop import commands as C
    from cuop.desktop.errors import CuopError
    from cuop.desktop.text import tokens as count_tokens

    deadline = t0 + timeout_s
    before_procs = snapshot_process_tree()
    before_pids = set(before_procs)
    before_hwnds = _visible_windows_map()
    was_running, existing_hwnd = _find_already_running(app, before_procs, before_hwnds)

    mode = "read_only" if was_running else "launched"
    proc_handle: subprocess.Popen[Any] | None = None
    observed_pids: set[int] = set()
    observed_hwnds: set[int] = set()

    old_home = os.environ.get("CUOP_HOME")
    old_allow = os.environ.get("CUOP_ALLOW_APPS")
    old_overlay = os.environ.get("CUOP_OVERLAY")

    with tempfile.TemporaryDirectory(prefix="cuop-wincov-", ignore_cleanup_errors=True) as tmp:
        tmp_dir = Path(tmp)
        os.environ["CUOP_HOME"] = str(tmp_dir / "home")
        os.environ["CUOP_OVERLAY"] = "0"
        os.environ.pop("CUOP_ALLOW_APPS", None)
        try:
            target_hwnd: int | None = existing_hwnd
            if was_running:
                if target_hwnd is None:
                    return CoverageRow(
                        app=app.name,
                        app_id=app.app_id,
                        app_type=app.app_type,
                        framework=app.framework,
                        status="fail",
                        strict="fail",
                        was_running=True,
                        mode="read_only",
                        exe=app.exe_name,
                        seconds=round(time.monotonic() - t0, 2),
                        reason="already running with no visible window (read-only)",
                        bucket="running_no_visible_window",
                    )
            else:
                exe_low = app.exe_name.lower()
                aid_low = app.app_id.lower()
                if aid_low == "microsoft.windows.explorer":
                    proc_handle = subprocess.Popen(
                        ["explorer.exe", str(tmp_dir)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                elif exe_low == "notepad.exe" or aid_low == "microsoft.windowsnotepad_8wekyb3d8bbwe!app":
                    fixture = _create_isolated_fixture(tmp_dir, ".txt")
                    notepad_exe = win_system.app_path("notepad.exe")
                    proc_handle = subprocess.Popen(
                        [notepad_exe, str(fixture)],
                        cwd=str(tmp_dir),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=0x00000200,
                    )
                elif app.target_path and Path(app.target_path).is_file() and app.target_path.lower().endswith(".exe"):
                    cmd = [app.target_path]
                    if exe_low in ISOLATED_LAUNCH_OVERRIDES:
                        ext, extra_args = ISOLATED_LAUNCH_OVERRIDES[exe_low]
                        cmd.extend(extra_args)
                        if ext:
                            cmd.append(str(_create_isolated_fixture(tmp_dir, ext)))
                    elif app.arguments:
                        cmd = [app.target_path, *split_windows_args(app.arguments)]
                    proc_handle = subprocess.Popen(
                        cmd,
                        cwd=str(Path(app.target_path).parent),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=0x00000200,
                    )
                else:
                    proc_handle = subprocess.Popen(
                        ["explorer.exe", f"shell:AppsFolder\\{app.app_id}"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )

                if proc_handle is not None and proc_handle.pid:
                    observed_pids.add(int(proc_handle.pid))

                launch_deadline = min(deadline - 4.0, time.monotonic() + LAUNCH_WAIT_S)
                win_info: dict[str, Any] | None = None
                while time.monotonic() < launch_deadline:
                    cur_hwnds = _visible_windows_map()
                    win_info = _pick_best_window(app, before_pids, before_hwnds, cur_hwnds, host_pids)
                    if win_info is not None:
                        observed_hwnds.add(int(win_info["hwnd"]))
                        if win_info["eff_pid"] not in before_pids:
                            observed_pids.add(int(win_info["eff_pid"]))
                        if win_info["raw_pid"] not in before_pids:
                            observed_pids.add(int(win_info["raw_pid"]))
                        # Wait briefly if we only saw a tiny splash screen so main window can appear.
                        if win_info["w"] >= 200 and win_info["h"] >= 150:
                            break
                    time.sleep(0.35)

                if win_info is None:
                    return CoverageRow(
                        app=app.name,
                        app_id=app.app_id,
                        app_type=app.app_type,
                        framework=app.framework,
                        status="fail",
                        strict="fail",
                        was_running=False,
                        mode=mode,
                        exe=app.exe_name,
                        seconds=round(time.monotonic() - t0, 2),
                        reason="window did not appear before timeout",
                        bucket="no_window",
                    )

                settle = 2.5 if app.app_type in ("electron_chromium", "office") else 1.5
                time.sleep(min(settle, max(0.2, deadline - time.monotonic() - 3.0)))

                # Re-check in case a splash window transitioned into the main window.
                cur_hwnds = _visible_windows_map()
                better = _pick_best_window(app, before_pids, before_hwnds, cur_hwnds, host_pids)
                if better is not None:
                    win_info = better
                    observed_hwnds.add(int(win_info["hwnd"]))
                    if win_info["eff_pid"] not in before_pids:
                        observed_pids.add(int(win_info["eff_pid"]))
                    if win_info["raw_pid"] not in before_pids:
                        observed_pids.add(int(win_info["raw_pid"]))
                target_hwnd = int(win_info["hwnd"])

            ctx = C.Ctx(fmt="text")
            data: dict[str, Any] | None = None
            last_err: Exception | None = None
            snap_ms = 0.0

            for attempt in range(3):
                rem_ms = int(max(1000.0, (deadline - time.monotonic()) * 1000.0))
                if rem_ms <= 1000 and attempt > 0:
                    break
                cur_timeout_ms = min(SNAPSHOT_TIMEOUT_MS, rem_ms)
                try:
                    ts = time.perf_counter()
                    data = C.snapshot(ctx, window_id=f"w-{target_hwnd}", timeout_ms=cur_timeout_ms)
                    snap_ms = round((time.perf_counter() - ts) * 1000.0, 1)
                except CuopError as exc:
                    last_err = exc
                    data = None
                if data is not None:
                    # Break early only when content has loaded beyond bare titlebar chrome (>= 5 strict named refs).
                    snap_chk = ctx.ns.load(str(data["snapshot_id"]))
                    acts_chk = {
                        eid
                        for eid, r in snap_chk.refs.items()
                        if r.actions or r.role in C.INTERACTIVE_ROLES
                    }
                    shown_chk = shown_names(str(data.get("text") or ""), acts_chk)
                    strict_cnt = sum(1 for eid in acts_chk if shown_chk.get(eid))
                    if strict_cnt >= 5 or attempt == 2:
                        break
                if time.monotonic() + 2.0 >= deadline:
                    break
                time.sleep(2.5)
                if not was_running:
                    cur_hwnds = _visible_windows_map()
                    better = _pick_best_window(app, before_pids, before_hwnds, cur_hwnds, host_pids)
                    if better is not None:
                        target_hwnd = int(better["hwnd"])
                        observed_hwnds.add(target_hwnd)

            if data is None:
                code = str(getattr(last_err, "code", "SNAPSHOT_ERROR"))
                msg = str(getattr(last_err, "message", last_err))[:90]
                return CoverageRow(
                    app=app.name,
                    app_id=app.app_id,
                    app_type=app.app_type,
                    framework=app.framework,
                    status="fail",
                    strict="fail",
                    was_running=was_running,
                    mode=mode,
                    exe=app.exe_name,
                    seconds=round(time.monotonic() - t0, 2),
                    reason=f"{code}: {msg}",
                    bucket="snapshot_error",
                )

            snap = ctx.ns.load(str(data["snapshot_id"]))
            acts = [r for r in snap.refs.values() if r.actions or r.role in C.INTERACTIVE_ROLES]
            named = [r for r in acts if r.name or r.role in ("textbox", "scrollarea")]
            text = str(data.get("text") or "")
            text_t = count_tokens(text)
            head = text.split("\n", 1)[0]
            skeleton = "skeleton" in head or "(filtered:" in head
            acts_all = {eid for eid, r in snap.refs.items() if r.actions or r.role in C.INTERACTIVE_ROLES}
            shown = shown_names(text, acts_all)
            strict_refs = [
                r for eid, r in snap.refs.items() if shown.get(eid) and (r.actions or r.role in C.INTERACTIVE_ROLES)
            ]
            acts_shown = [
                eid for eid, r in snap.refs.items() if eid in shown and (r.actions or r.role in C.INTERACTIVE_ROLES)
            ]

            # Raw UIA node count (best-effort within remaining budget).
            nodes = int(data.get("ref_count") or len(snap.refs))
            if time.monotonic() + 1.5 < deadline:
                try:
                    tgt = C.resolve_target(None, f"w-{target_hwnd}", "window")
                    raw_tree, _ = win_uia.read_tree(tgt.el, max_depth=40, timeout_ms=3000)
                    nodes = sum(1 for _ in raw_tree.walk())
                except Exception:  # noqa: BLE001
                    pass

            bounds = _bounds_from_snapshot(snap, win_uia)
            if bounds is None:
                return CoverageRow(
                    app=app.name,
                    app_id=app.app_id,
                    app_type=app.app_type,
                    framework=app.framework,
                    status="fail",
                    strict="fail",
                    was_running=was_running,
                    mode=mode,
                    exe=snap.bundle_id or app.exe_name,
                    nodes=nodes,
                    ref_count=int(data.get("ref_count") or len(snap.refs)),
                    actionable_refs=len(acts),
                    named_refs=len(named),
                    strict_named=len(strict_refs),
                    actionable_shown=len(acts_shown),
                    snapshot_ms=snap_ms,
                    text_tokens=text_t,
                    complete=bool(data.get("complete", False)),
                    skeleton=skeleton,
                    seconds=round(time.monotonic() - t0, 2),
                    reason="no bounds for the observed surface",
                    bucket="no_bounds",
                )

            # Windows UIA bounds under Per-Monitor V2 DPI awareness are physical pixels.
            shot = shot_tokens(bounds.w, bounds.h)
            displays = win_uia.displays()
            dpr = float(displays[0]["scale"]) if displays else 1.0
            shot_1x = shot_tokens(bounds.w / max(dpr, 1.0), bounds.h / max(dpr, 1.0))

            strict_st, loose_st, reason, fail_bucket = classify_snapshot_usability(
                strict_named=len(strict_refs),
                named_refs=len(named),
                actionable_refs=len(acts),
                actionable_shown=len(acts_shown),
                text_tokens=text_t,
                shot_toks=shot,
                complete=bool(data.get("complete", False)),
                skeleton=skeleton,
            )
            named_ratio = round(len(strict_refs) / len(acts_shown), 3) if acts_shown else 0.0
            tok_ratio = round(text_t / shot, 3) if shot > 0 else None

            return CoverageRow(
                app=app.name,
                app_id=app.app_id,
                app_type=app.app_type,
                framework=app.framework,
                status=loose_st,
                strict=strict_st,
                was_running=was_running,
                mode=mode,
                exe=snap.bundle_id or app.exe_name,
                nodes=nodes,
                ref_count=int(data.get("ref_count") or len(snap.refs)),
                actionable_refs=len(acts),
                named_refs=len(named),
                strict_named=len(strict_refs),
                actionable_shown=len(acts_shown),
                named_actionable_ratio=named_ratio,
                snapshot_ms=snap_ms,
                text_tokens=text_t,
                shot_tokens=shot,
                shot_tokens_1x=shot_1x,
                ratio=tok_ratio,
                size=f"{bounds.w}x{bounds.h}",
                complete=bool(data.get("complete", False)),
                skeleton=skeleton,
                seconds=round(time.monotonic() - t0, 2),
                reason=reason,
                bucket=fail_bucket,
            )
        except Exception as exc:  # noqa: BLE001
            return CoverageRow(
                app=app.name,
                app_id=app.app_id,
                app_type=app.app_type,
                framework=app.framework,
                status="fail",
                strict="fail",
                was_running=was_running,
                mode=mode,
                exe=app.exe_name,
                seconds=round(time.monotonic() - t0, 2),
                reason=f"probe error {type(exc).__name__}: {str(exc)[:80]}",
                bucket="probe_exception",
            )
        finally:
            if not was_running:
                # 1) Close every newly opened window gently via WM_CLOSE (handles UWP ApplicationFrameHost & Explorer).
                after_hwnds = _visible_windows_map()
                close_hwnds = set(observed_hwnds) | {h for h in after_hwnds if h not in before_hwnds}
                for hwnd in close_hwnds:
                    info = after_hwnds.get(hwnd)
                    if info is not None and (info["eff_pid"] in host_pids or info["raw_pid"] in host_pids):
                        continue
                    _post_wm_close(hwnd)

                # Wait briefly for graceful shutdown.
                grace_deadline = time.monotonic() + 2.0
                while time.monotonic() < grace_deadline:
                    cur_procs = snapshot_process_tree()
                    kill_pids = _compute_teardown_pids(app, before_pids, cur_procs, observed_pids, host_pids)
                    if not kill_pids:
                        break
                    time.sleep(0.25)

                # 2) Terminate ONLY newly spawned PIDs owned by this app (never preexisting or protected PIDs).
                cur_procs = snapshot_process_tree()
                kill_pids = _compute_teardown_pids(app, before_pids, cur_procs, observed_pids, host_pids)
                for pid in kill_pids:
                    if win_system.alive(pid):
                        win_system.terminate(pid, force=False)
                if kill_pids:
                    win_system.wait_until(lambda: not any(win_system.alive(p) for p in kill_pids), 1.5)
                    for pid in kill_pids:
                        if win_system.alive(pid):
                            win_system.terminate(pid, force=True)
                    win_system.wait_until(lambda: not any(win_system.alive(p) for p in kill_pids), 1.5)

                # 3) Second-pass WM_CLOSE for any leftover newly spawned ApplicationFrameHost window.
                leftover_hwnds = _visible_windows_map()
                for hwnd, info in leftover_hwnds.items():
                    if hwnd in before_hwnds:
                        continue
                    if info["eff_pid"] in host_pids or info["raw_pid"] in host_pids:
                        continue
                    _post_wm_close(hwnd)

            # Restore environment variables cleanly.
            for env_key, prev in (
                ("CUOP_HOME", old_home),
                ("CUOP_ALLOW_APPS", old_allow),
                ("CUOP_OVERLAY", old_overlay),
            ):
                if prev is None:
                    os.environ.pop(env_key, None)
                else:
                    os.environ[env_key] = prev


# =============================================================================
# Persistence, Summarization & CLI
# =============================================================================
def _fsync_append(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def load_results_jsonl(path: Path) -> dict[str, dict[str, Any]]:
    """Load JSONL results keeping the latest record per `app_id`."""
    rows: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        key = str(rec.get("app_id") or rec.get("app") or "")
        if key:
            rows[key] = rec
    return rows


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo), 1)


def compute_summary(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Compute macOS-compatible coverage aggregates + category/framework breakdowns."""
    total = len(rows)
    excl = [r for r in rows if r.get("status") == "excluded"]
    tested = [r for r in rows if r.get("status") != "excluded"]
    strict_ok = [r for r in tested if r.get("strict") == "usable"]
    loose_ok = [r for r in tested if r.get("status") == "usable"]
    failed = [r for r in tested if r.get("strict") != "usable"]

    base = len(tested)
    latencies = [float(r["snapshot_ms"]) for r in tested if float(r.get("snapshot_ms") or 0) > 0]
    text_toks = [int(r["text_tokens"]) for r in strict_ok if int(r.get("text_tokens") or 0) > 0]
    shot_toks = [int(r["shot_tokens"]) for r in strict_ok if int(r.get("shot_tokens") or 0) > 0]
    ratios = [float(r["ratio"]) for r in strict_ok if r.get("ratio") is not None]
    named_ratios = [
        float(r["named_actionable_ratio"])
        for r in strict_ok
        if r.get("named_actionable_ratio") is not None
    ]

    by_type: dict[str, dict[str, Any]] = {}
    for app_type in ("uwp", "win32", "electron_chromium", "office"):
        group = [r for r in tested if r.get("app_type") == app_type]
        if not group:
            continue
        g_strict = sum(1 for r in group if r.get("strict") == "usable")
        g_loose = sum(1 for r in group if r.get("status") == "usable")
        g_lat = [float(r["snapshot_ms"]) for r in group if float(r.get("snapshot_ms") or 0) > 0]
        g_tok = [
            int(r["text_tokens"])
            for r in group
            if r.get("strict") == "usable" and int(r.get("text_tokens") or 0) > 0
        ]
        by_type[app_type] = {
            "tested": len(group),
            "strict_usable": g_strict,
            "strict_rate": round(g_strict / len(group) * 100.0, 1),
            "loose_usable": g_loose,
            "loose_rate": round(g_loose / len(group) * 100.0, 1),
            "median_snapshot_ms": round(statistics.median(g_lat), 1) if g_lat else 0.0,
            "median_text_tokens": round(statistics.median(g_tok), 1) if g_tok else 0.0,
        }

    skip_buckets = dict(Counter(str(r.get("bucket") or "other") for r in excl).most_common())
    fail_buckets = dict(Counter(str(r.get("bucket") or "other") for r in failed).most_common())

    return {
        "total_discovered": total,
        "excluded": len(excl),
        "tested": base,
        "strict_usable": len(strict_ok),
        "strict_rate": round(len(strict_ok) / max(base, 1) * 100.0, 1),
        "strict_rate_raw": round(len(strict_ok) / max(total, 1) * 100.0, 1),
        "loose_usable": len(loose_ok),
        "loose_rate": round(len(loose_ok) / max(base, 1) * 100.0, 1),
        "failed": len(failed),
        "snapshot_ms_p50": _percentile(latencies, 50),
        "snapshot_ms_p95": _percentile(latencies, 95),
        "snapshot_ms_mean": round(statistics.mean(latencies), 1) if latencies else 0.0,
        "text_tokens_p50": _percentile([float(x) for x in text_toks], 50),
        "text_tokens_p95": _percentile([float(x) for x in text_toks], 95),
        "text_tokens_mean": round(statistics.mean(text_toks), 1) if text_toks else 0.0,
        "shot_tokens_mean": round(statistics.mean(shot_toks), 1) if shot_toks else 0.0,
        "ratio_median": round(statistics.median(ratios), 3) if ratios else None,
        "ratio_mean": round(statistics.mean(ratios), 3) if ratios else None,
        "named_actionable_ratio_mean": round(statistics.mean(named_ratios), 3) if named_ratios else None,
        "by_type": by_type,
        "skip_buckets": skip_buckets,
        "fail_buckets": fail_buckets,
    }


def format_summary_markdown(rows: Sequence[dict[str, Any]]) -> str:
    """Format macOS-style coverage summary + app-type breakdown + full app table."""
    s = compute_summary(rows)
    tested = sorted(
        [r for r in rows if r.get("status") != "excluded"],
        key=lambda r: (r.get("strict") != "usable", str(r.get("app", "")).lower()),
    )
    excl = sorted(
        [r for r in rows if r.get("status") == "excluded"],
        key=lambda r: (str(r.get("bucket", "")), str(r.get("app", "")).lower()),
    )

    type_labels = {
        "uwp": "UWP / WinUI / Store",
        "win32": "Win32 / Native / Qt / Tk",
        "electron_chromium": "Electron / Chromium / CEF / WebView2",
        "office": "Office (Microsoft & Hancom)",
    }

    lines = [
        "# Windows Installed-App UIA Coverage Summary",
        "",
        (
            f"- **Discovered StartApps**: **{s['total_discovered']}**, "
            f"excluded **{s['excluded']}** -> tested **{s['tested']}**"
        ),
        (
            f"- **Strict usable** (matching `benchmarks/coverage.py`): "
            f"**{s['strict_usable']} / {s['tested']} ({s['strict_rate']:.1f}%)** "
            f"*(raw denominator {s['strict_usable']}/{s['total_discovered']} = {s['strict_rate_raw']:.1f}%)*"
        ),
        (
            f"- **Loose usable** (full refmap, textbox/scrollarea exempt): "
            f"**{s['loose_usable']} / {s['tested']} ({s['loose_rate']:.1f}%)**"
        ),
        (
            f"- **Snapshot latency**: p50 `{s['snapshot_ms_p50']} ms`, "
            f"p95 `{s['snapshot_ms_p95']} ms`, mean `{s['snapshot_ms_mean']} ms`"
        ),
        (
            f"- **Text tokens (strict usable)**: p50 `{s['text_tokens_p50']}`, "
            f"p95 `{s['text_tokens_p95']}`, mean `{s['text_tokens_mean']}` "
            f"*(vs mean screenshot `{s['shot_tokens_mean']}` tok, median ratio `{s['ratio_median']}`)*"
        ),
        "",
        "## Breakdown by App Type",
        "",
        "| Category | Tested | Strict Usable | Strict Rate | Loose Usable | Median Snap (ms) | Median Text Tok |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for key in ("uwp", "win32", "electron_chromium", "office"):
        g = s["by_type"].get(key)
        if not g:
            continue
        lines.append(
            f"| {type_labels[key]} | {g['tested']} | {g['strict_usable']} | **{g['strict_rate']:.1f}%** | "
            f"{g['loose_usable']} | {g['median_snapshot_ms']} | {g['median_text_tokens']} |"
        )

    if s["fail_buckets"]:
        lines += ["", "## Failure Buckets (Non-Usable Tested Apps)", ""]
        for b, cnt in s["fail_buckets"].items():
            lines.append(f"- `{b}`: {cnt}")

    if s["skip_buckets"]:
        lines += ["", "## Safety Skip Buckets", ""]
        for b, cnt in s["skip_buckets"].items():
            lines.append(f"- `{b}`: {cnt}")

    lines += [
        "",
        "## Tested Applications",
        "",
        (
            "| App | Type | Strict | Loose | Nodes | Refs | Named (Strict/Loose) | "
            "Snap (ms) | Text Tok | Shot Tok | Ratio | Size | Note |"
        ),
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for r in tested:
        ratio_str = f"{r['ratio']:.2f}" if r.get("ratio") is not None else "—"
        snap_str = f"{r['snapshot_ms']:.1f}" if float(r.get("snapshot_ms") or 0) > 0 else "—"
        notes: list[str] = []
        if r.get("reason"):
            notes.append(str(r["reason"]))
        if r.get("skeleton"):
            notes.append("skeleton")
        if r.get("was_running"):
            notes.append("read-only (running)")
        lines.append(
            f"| {r['app']} | {r.get('app_type', '—')} | {r.get('strict', '—')} | {r.get('status', '—')} | "
            f"{r.get('nodes', 0)} | {r.get('ref_count', 0)} | {r.get('strict_named', 0)}/{r.get('named_refs', 0)} | "
            f"{snap_str} | {r.get('text_tokens', 0)} | {r.get('shot_tokens', 0)} | {ratio_str} | "
            f"{r.get('size') or '—'} | {' · '.join(notes)} |"
        )

    if excl:
        lines += ["", f"## Excluded Entries ({len(excl)})", ""]
        for r in excl:
            lines.append(f"- {r['app']} (`{r.get('bucket', '')}`): {r.get('reason', '')}")

    return "\n".join(lines) + "\n"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Windows installed-app UIA coverage benchmark.")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Directory for results.jsonl and progress.log (default: logs/windows-coverage).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List discovered apps and skip reasons without launching anything.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Skip apps already recorded in <out-dir>/results.jsonl.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Probe at most N non-excluded apps.",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        default=None,
        help="Probe only apps whose name matches one of these substrings (case-insensitive).",
    )
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=DEFAULT_PER_APP_TIMEOUT_S,
        help=f"Per-app hard timeout in seconds (default: {DEFAULT_PER_APP_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--summarize",
        action="store_true",
        help="Print macOS-style coverage summary from <out-dir>/results.jsonl.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir: Path = args.out_dir
    results_path = out_dir / "results.jsonl"
    progress_path = out_dir / "progress.log"

    if args.summarize:
        rows = list(load_results_jsonl(results_path).values())
        if not rows:
            print(f"No results found in {results_path}", file=sys.stderr)
            return 1
        print(format_summary_markdown(rows))
        return 0

    host_pids, host_exes = current_host_ancestors()
    apps = discover_apps_live()

    if args.only:
        needles = [q.lower() for q in args.only]
        apps = [a for a in apps if any(n in a.name.lower() or n in a.app_id.lower() for n in needles)]

    if args.dry_run:
        probe_count = 0
        skip_counts: Counter[str] = Counter()
        type_counts: Counter[str] = Counter()
        for app in apps:
            excl = classify_exclusion(app, host_exes=host_exes)
            if excl is not None:
                bucket, reason = excl
                skip_counts[bucket] += 1
                print(f"[SKIP:{bucket:26}] {app.name:36} ({app.app_type:17}) :: {reason}")
            else:
                probe_count += 1
                type_counts[app.app_type] += 1
                print(f"[PROBE:{app.app_type:17}] {app.name:36} ({app.framework:16}) :: {app.exe_name or app.app_id}")
        print(
            f"\nDry-run total: {len(apps)} discovered -> {probe_count} safe to probe "
            f"({dict(type_counts)}), {sum(skip_counts.values())} excluded ({dict(skip_counts)})"
        )
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    done = load_results_jsonl(results_path) if args.resume else {}
    if not args.resume and results_path.exists() and not args.only:
        results_path.unlink()

    probed_non_excluded = 0
    ts_start = datetime.now().isoformat(timespec="seconds")
    _fsync_append(progress_path, f"[{ts_start}] START total_discovered={len(apps)} resume={args.resume}\n")

    for idx, app in enumerate(apps, 1):
        if app.app_id in done:
            continue
        excl = classify_exclusion(app, host_exes=host_exes)
        if excl is None and args.limit is not None and probed_non_excluded >= args.limit:
            continue

        try:
            row = probe_app(app, host_pids=host_pids, host_exes=host_exes, timeout_s=args.timeout_s)
        except Exception as exc:  # noqa: BLE001
            row = CoverageRow(
                app=app.name,
                app_id=app.app_id,
                app_type=app.app_type,
                framework=app.framework,
                status="fail",
                strict="fail",
                mode="launched",
                exe=app.exe_name,
                reason=f"probe error {type(exc).__name__}: {str(exc)[:80]}",
                bucket="probe_exception",
            )
        if row.status != "excluded":
            probed_non_excluded += 1

        _fsync_append(results_path, json.dumps(row.to_dict(), ensure_ascii=False) + "\n")
        now_ts = datetime.now().isoformat(timespec="seconds")
        line = (
            f"[{now_ts}] [{idx:3d}/{len(apps)}] {row.app[:32]:32} "
            f"type={row.app_type:17} strict={row.strict:8} loose={row.status:8} "
            f"refs={row.ref_count:4d} strict_named={row.strict_named:4d} "
            f"tok={row.text_tokens:4d}/{row.shot_tokens:4d} ms={row.snapshot_ms:6.1f} "
            f"s={row.seconds:4.1f} {row.reason}"
        ).rstrip()
        _fsync_append(progress_path, line + "\n")
        print(line, flush=True)

    all_rows = list(load_results_jsonl(results_path).values())
    s = compute_summary(all_rows)
    done_line = (
        f"[{datetime.now().isoformat(timespec='seconds')}] DONE "
        f"strict={s['strict_usable']}/{s['tested']} ({s['strict_rate']:.1f}%) "
        f"loose={s['loose_usable']}/{s['tested']} ({s['loose_rate']:.1f}%) "
        f"excluded={s['excluded']} total={s['total_discovered']}\n"
    )
    _fsync_append(progress_path, done_line)
    print("\n" + done_line.strip(), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
