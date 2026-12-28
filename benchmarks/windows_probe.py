"""Windows UIA app coverage & snapshot performance probe.

Safely probes built-in and installed Windows apps through CUOP's Windows UIA backend,
measuring raw UIA node count, ref count, snapshot latency (ms), text tokens, and
equivalent screenshot tokens.

Safety invariants:
- Isolates CUOP_HOME to a fresh temp directory per target and sets CUOP_OVERLAY=0.
- Restricts CUOP_ALLOW_APPS to each target's own executable(s).
- Read-only targets (Explorer/Taskbar, already-running user apps) are NEVER launched or closed.
- Launchable targets are launched ONLY if not already running, using isolated temp files where
  applicable, and ONLY newly spawned non-protected PIDs are terminated in teardown.

Usage:
    uv run python benchmarks/windows_probe.py
    uv run python benchmarks/windows_probe.py --out logs/windows-probe.json
    uv run python benchmarks/windows_probe.py --targets taskbar calculator notepad paint
    uv run python benchmarks/windows_probe.py --include-office --out logs/windows-probe.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "logs" / "windows-probe.json"

# System/shell processes that the probe must NEVER launch or terminate.
PROTECTED_BUNDLES = frozenset(
    {
        "explorer.exe",
        "dwm.exe",
        "csrss.exe",
        "winlogon.exe",
        "lsass.exe",
        "services.exe",
        "svchost.exe",
        "sihost.exe",
        "taskmgr.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "searchhost.exe",
    }
)


@dataclass(frozen=True)
class ProbeSpec:
    """Configuration for a single safe Windows UIA probe target."""

    key: str
    label: str
    query: str
    bundle_id: str
    surface: str = "window"
    read_only: bool = False
    office: bool = False
    temp_file_ext: str | None = None
    launch_args: tuple[str, ...] = ()
    settle_s: float = 1.5
    timeout_ms: int = 6000


DEFAULT_SPECS: tuple[ProbeSpec, ...] = (
    ProbeSpec(
        key="taskbar",
        label="Explorer (Taskbar)",
        query="explorer.exe",
        bundle_id="explorer.exe",
        surface="dock",
        read_only=True,
        settle_s=0.0,
    ),
    ProbeSpec(
        key="system-tray",
        label="Explorer (Tray)",
        query="explorer.exe",
        bundle_id="explorer.exe",
        surface="menu-bar-extras",
        read_only=True,
        settle_s=0.0,
    ),
    ProbeSpec(
        key="calculator",
        label="Calculator",
        query="calc.exe",
        bundle_id="calculatorapp.exe",
        settle_s=1.5,
    ),
    ProbeSpec(
        key="notepad",
        label="Notepad",
        query="notepad.exe",
        bundle_id="notepad.exe",
        temp_file_ext=".txt",
        settle_s=1.5,
    ),
    ProbeSpec(
        key="paint",
        label="Paint",
        query="mspaint.exe",
        bundle_id="mspaint.exe",
        settle_s=2.0,
    ),
    ProbeSpec(
        key="edge",
        label="Microsoft Edge",
        query="msedge.exe",
        bundle_id="msedge.exe",
        read_only=True,
        settle_s=0.0,
    ),
    ProbeSpec(
        key="word",
        label="Microsoft Word",
        query="winword.exe",
        bundle_id="winword.exe",
        office=True,
        temp_file_ext=".docx",
        launch_args=("/n", "/q"),
        settle_s=3.5,
    ),
    ProbeSpec(
        key="excel",
        label="Microsoft Excel",
        query="excel.exe",
        bundle_id="excel.exe",
        office=True,
        temp_file_ext=".xlsx",
        launch_args=("/e",),
        settle_s=3.5,
    ),
    ProbeSpec(
        key="powerpoint",
        label="Microsoft PowerPoint",
        query="powerpnt.exe",
        bundle_id="powerpnt.exe",
        office=True,
        temp_file_ext=".pptx",
        settle_s=3.5,
    ),
)

SPECS_BY_KEY: dict[str, ProbeSpec] = {spec.key: spec for spec in DEFAULT_SPECS}


@dataclass
class ProbeResult:
    """Measured UIA coverage & performance metrics for a single Windows target."""

    target: str
    app: str
    bundle_id: str
    surface: str
    status: str  # "ok" | "skipped" | "error"
    mode: str  # "read_only" | "launched"
    nodes: int = 0
    refs: int = 0
    named_actionable: int = 0
    snapshot_ms: float = 0.0
    text_tokens: int = 0
    shot_tokens: int = 0
    ratio: float | None = None
    size: str | None = None
    complete: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def estimate_shot_tokens(width: float, height: float, scale: float = 1.0) -> int:
    """Estimate vision screenshot token cost (1568px long edge, 1.15MP cap, w*h/750)."""
    pw = width * max(scale, 0.0)
    ph = height * max(scale, 0.0)
    if pw <= 0 or ph <= 0:
        return 0
    factor = min(1.0, 1568.0 / max(pw, ph), math.sqrt(1_150_000.0 / (pw * ph)))
    return round(pw * factor * ph * factor / 750.0)


def build_probe_allow_apps(spec: ProbeSpec) -> list[str]:
    """Compute the strict CUOP_ALLOW_APPS bundle list for a single probe target."""
    entries: list[str] = []
    for candidate in (spec.bundle_id.lower(), Path(spec.query).name.lower()):
        if candidate and candidate not in entries:
            entries.append(candidate)
    return entries


def select_targets(
    requested: Sequence[str] | None = None,
    *,
    include_office: bool = False,
) -> list[ProbeSpec]:
    """Resolve requested target keys (or default non-Office targets)."""
    if requested:
        out: list[ProbeSpec] = []
        seen: set[str] = set()
        for raw in requested:
            key = raw.strip().lower()
            if key not in SPECS_BY_KEY:
                valid = ", ".join(SPECS_BY_KEY)
                raise ValueError(f"Unknown target {raw!r}; valid targets: {valid}")
            if key not in seen:
                seen.add(key)
                out.append(SPECS_BY_KEY[key])
        return out
    return [spec for spec in DEFAULT_SPECS if include_office or not spec.office]


def compute_owned_pids(
    before_pids: set[int],
    current_pids: set[int],
    protected_pids: set[int] | None = None,
) -> list[int]:
    """Return ONLY newly spawned PIDs that are not protected."""
    guard = protected_pids or set()
    return sorted((current_pids - before_pids) - guard)


def _create_isolated_fixture(tmp_dir: Path, ext: str) -> Path:
    """Create a fresh isolated empty document inside tmp_dir for launchable editors."""
    path = tmp_dir / f"cuop-probe{ext}"
    if ext == ".txt":
        path.write_text("", encoding="utf-8")
        return path
    if ext == ".docx":
        from docx import Document

        doc = Document()
        doc.save(str(path))
        return path
    if ext == ".xlsx":
        from openpyxl import Workbook

        wb = Workbook()
        wb.save(str(path))
        return path
    if ext == ".pptx":
        from pptx import Presentation

        prs = Presentation()
        prs.slides.add_slide(prs.slide_layouts[0])
        prs.save(str(path))
        return path
    path.write_bytes(b"")
    return path


def _count_tree_nodes(root: Any) -> int:
    return sum(1 for _ in root.walk())


def _bounds_from_snapshot(snap: Any, uia: Any) -> Any:
    if snap.window_id is not None:
        win = next((w for w in uia.app_windows(snap.pid) if w.id == snap.window_id), None)
        if win is not None and win.bounds is not None:
            return win.bounds
    boxes = [r.bounds for r in snap.refs.values() if r.bounds and r.bounds.w > 0 and r.bounds.h > 0]
    if not boxes:
        return None
    x0 = min(b.x for b in boxes)
    y0 = min(b.y for b in boxes)
    x1 = max(b.x + b.w for b in boxes)
    y1 = max(b.y + b.h for b in boxes)
    return type(boxes[0])(x=x0, y=y0, w=x1 - x0, h=y1 - y0)


def _close_notepad_temp_tab(ctx: Any, snap_id: str) -> None:
    """Close only the probe's temporary tab in Win11 Notepad before terminating, avoiding leftover tabs."""
    from cuop.desktop import actions as A

    try:
        snap = ctx.ns.load(snap_id)
        close_eid = next(
            (
                eid
                for eid, ref in snap.refs.items()
                if ref.role == "button"
                and (ref.name or "").strip().lower() in ("close tab", "탭 닫기")
            ),
            None,
        )
        if close_eid is not None:
            A.click(ctx, f"@{snap_id}:{close_eid}")
            time.sleep(0.25)
    except Exception:  # noqa: BLE001
        pass


def probe_target(spec: ProbeSpec) -> ProbeResult:
    """Probe a single Windows target safely with isolated CUOP_HOME and strict teardown."""
    if sys.platform != "win32":
        return ProbeResult(
            target=spec.key,
            app=spec.label,
            bundle_id=spec.bundle_id,
            surface=spec.surface,
            status="skipped",
            mode="read_only",
            reason="windows_only",
        )

    from cuop.collectors import win_system, win_uia
    from cuop.desktop import commands as C
    from cuop.desktop import system as S
    from cuop.desktop.errors import CuopError
    from cuop.desktop.text import tokens as count_tokens

    try:
        exe_path = win_system.app_path(spec.query)
    except CuopError:
        return ProbeResult(
            target=spec.key,
            app=spec.label,
            bundle_id=spec.bundle_id,
            surface=spec.surface,
            status="skipped",
            mode="read_only",
            reason="not installed",
        )

    bid_from_path = win_system.bundle_id(exe_path) or spec.bundle_id
    before_apps = win_system.instances(bid_from_path, exe_path)
    if not before_apps and spec.bundle_id != bid_from_path:
        before_apps = win_system.instances(spec.bundle_id, "")
    before_pids = {a.pid for a in before_apps}

    if spec.read_only and spec.surface == "window" and not before_pids:
        return ProbeResult(
            target=spec.key,
            app=spec.label,
            bundle_id=spec.bundle_id,
            surface=spec.surface,
            status="skipped",
            mode="read_only",
            reason="not running (read-only target)",
        )

    mode = "read_only" if (spec.read_only or bool(before_pids)) else "launched"
    launched_pids: list[int] = []
    snap_id_for_cleanup: str | None = None

    old_home = os.environ.get("CUOP_HOME")
    old_allow = os.environ.get("CUOP_ALLOW_APPS")
    old_overlay = os.environ.get("CUOP_OVERLAY")

    with tempfile.TemporaryDirectory(prefix=f"cuop-probe-{spec.key}-") as tmp:
        tmp_dir = Path(tmp)
        os.environ["CUOP_HOME"] = str(tmp_dir / "home")
        os.environ["CUOP_OVERLAY"] = "0"
        os.environ["CUOP_ALLOW_APPS"] = ",".join(build_probe_allow_apps(spec))
        ctx = C.Ctx(fmt="text")
        try:
            if mode == "launched":
                if spec.bundle_id.lower() in PROTECTED_BUNDLES:
                    return ProbeResult(
                        target=spec.key,
                        app=spec.label,
                        bundle_id=spec.bundle_id,
                        surface=spec.surface,
                        status="skipped",
                        mode="read_only",
                        reason="protected system process",
                    )
                args = list(spec.launch_args)
                if spec.temp_file_ext:
                    fixture = _create_isolated_fixture(tmp_dir, spec.temp_file_ext)
                    args.append(str(fixture))
                S.launch(ctx, exe_path, arg=args or None, activate=False, timeout=20000)
                if spec.settle_s > 0:
                    time.sleep(spec.settle_s)
                cur_apps = win_system.instances(bid_from_path, exe_path)
                if not cur_apps and spec.bundle_id != bid_from_path:
                    cur_apps = win_system.instances(spec.bundle_id, "")
                protected_pids = {a.pid for a in cur_apps if win_system.protected(a)}
                launched_pids = compute_owned_pids(before_pids, {a.pid for a in cur_apps}, protected_pids)

            snap_kwargs: dict[str, Any] = {"surface": spec.surface, "timeout_ms": spec.timeout_ms}
            if spec.surface == "window":
                snap_kwargs["app"] = spec.bundle_id

            data: dict[str, Any] | None = None
            last_err: Exception | None = None
            snap_ms = 0.0
            attempts = 3 if mode == "launched" else 1
            for attempt in range(attempts):
                try:
                    t0 = time.perf_counter()
                    data = C.snapshot(ctx, **snap_kwargs)
                    snap_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    break
                except CuopError as exc:
                    last_err = exc
                    if attempt + 1 < attempts:
                        time.sleep(1.0)

            if data is None:
                code = str(getattr(last_err, "code", "ERROR"))
                if mode == "read_only" and code == "WINDOW_NOT_FOUND":
                    return ProbeResult(
                        target=spec.key,
                        app=spec.label,
                        bundle_id=spec.bundle_id,
                        surface=spec.surface,
                        status="skipped",
                        mode=mode,
                        reason="no visible window (read-only)",
                    )
                reason = f"{code}: {str(last_err)[:90]}"
                return ProbeResult(
                    target=spec.key,
                    app=spec.label,
                    bundle_id=spec.bundle_id,
                    surface=spec.surface,
                    status="error",
                    mode=mode,
                    reason=reason,
                )

            snap_id = str(data["snapshot_id"])
            snap_id_for_cleanup = snap_id
            snap = ctx.ns.load(snap_id)

            # Measure raw UIA tree node count on the same resolved target element.
            nodes = len(snap.refs)
            try:
                tgt = C.resolve_target(
                    spec.bundle_id if spec.surface == "window" else None,
                    f"w-{snap.window_id}" if snap.window_id is not None else None,
                    spec.surface,
                    pid=snap.pid,
                )
                raw_tree, _ = win_uia.read_tree(tgt.el, max_depth=60, timeout_ms=spec.timeout_ms)
                nodes = _count_tree_nodes(raw_tree)
            except Exception:  # noqa: BLE001
                pass

            text = str(data.get("text") or "")
            text_toks = count_tokens(text)
            named_actionable = sum(
                1
                for ref in snap.refs.values()
                if (ref.actions or ref.role in C.INTERACTIVE_ROLES) and bool((ref.name or "").strip())
            )
            displays = win_uia.displays()
            scale = float(displays[0]["scale"]) if displays else 1.0
            bounds = _bounds_from_snapshot(snap, win_uia)
            shot_toks = estimate_shot_tokens(bounds.w, bounds.h, scale) if bounds is not None else 0
            size_str = f"{bounds.w}x{bounds.h}" if bounds is not None else None
            ratio = round(text_toks / shot_toks, 3) if shot_toks > 0 else None

            return ProbeResult(
                target=spec.key,
                app=spec.label,
                bundle_id=snap.bundle_id or spec.bundle_id,
                surface=spec.surface,
                status="ok",
                mode=mode,
                nodes=nodes,
                refs=int(data.get("ref_count") or len(snap.refs)),
                named_actionable=named_actionable,
                snapshot_ms=snap_ms,
                text_tokens=text_toks,
                shot_tokens=shot_toks,
                ratio=ratio,
                size=size_str,
                complete=bool(data.get("complete", False)),
            )
        except Exception as exc:  # noqa: BLE001
            return ProbeResult(
                target=spec.key,
                app=spec.label,
                bundle_id=spec.bundle_id,
                surface=spec.surface,
                status="error",
                mode=mode,
                reason=f"{type(exc).__name__}: {str(exc)[:90]}",
            )
        finally:
            if mode == "launched" and spec.key == "notepad" and snap_id_for_cleanup is not None:
                _close_notepad_temp_tab(ctx, snap_id_for_cleanup)
            for pid in launched_pids:
                if not win_system.alive(pid):
                    continue
                win_system.terminate(pid, force=False)
                if not win_system.wait_until(lambda p=pid: not win_system.alive(p), 3.0):
                    win_system.terminate(pid, force=True)
                    win_system.wait_until(lambda p=pid: not win_system.alive(p), 2.0)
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


def compute_summary(results: Sequence[ProbeResult]) -> dict[str, Any]:
    """Aggregate probe measurements across targets."""
    ok_rows = [r for r in results if r.status == "ok"]
    snap_times = [r.snapshot_ms for r in ok_rows if r.snapshot_ms > 0]
    ratios = [r.ratio for r in ok_rows if r.ratio is not None]
    return {
        "total": len(results),
        "ok": len(ok_rows),
        "skipped": sum(1 for r in results if r.status == "skipped"),
        "error": sum(1 for r in results if r.status == "error"),
        "total_nodes": sum(r.nodes for r in ok_rows),
        "total_refs": sum(r.refs for r in ok_rows),
        "median_snapshot_ms": round(statistics.median(snap_times), 1) if snap_times else 0.0,
        "avg_text_tokens": round(statistics.mean(r.text_tokens for r in ok_rows), 1) if ok_rows else 0.0,
        "avg_shot_ratio": round(statistics.mean(ratios), 3) if ratios else None,
    }


def format_table(results: Sequence[ProbeResult]) -> str:
    """Render probe results as a clean Markdown summary table."""
    lines = [
        "| App | Mode | Status | Nodes | Refs | Named | Snap (ms) | Text Tokens | Shot Tokens | Ratio | Note |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        ratio_str = f"{r.ratio:.3f}" if r.ratio is not None else "-"
        snap_str = f"{r.snapshot_ms:.1f}" if r.status == "ok" else "-"
        nodes_str = f"{r.nodes:,}" if r.status == "ok" else "-"
        refs_str = f"{r.refs:,}" if r.status == "ok" else "-"
        named_str = f"{r.named_actionable:,}" if r.status == "ok" else "-"
        text_str = f"{r.text_tokens:,}" if r.status == "ok" else "-"
        shot_str = f"{r.shot_tokens:,}" if r.shot_tokens > 0 else "-"
        note = r.reason or (r.size or "")
        lines.append(
            f"| {r.app} | {r.mode} | {r.status} | {nodes_str} | {refs_str} | {named_str} | "
            f"{snap_str} | {text_str} | {shot_str} | {ratio_str} | {note} |"
        )
    summary = compute_summary(results)
    avg_ratio = f"{summary['avg_shot_ratio']:.3f}" if summary["avg_shot_ratio"] is not None else "-"
    lines.append("")
    lines.append(
        f"Summary: ok={summary['ok']}/{summary['total']} (skipped={summary['skipped']}, error={summary['error']}), "
        f"median_snapshot_ms={summary['median_snapshot_ms']:.1f}ms, "
        f"avg_text_tokens={summary['avg_text_tokens']:.1f}, avg_text_vs_shot_ratio={avg_ratio}"
    )
    return "\n".join(lines)


def build_report_payload(results: Sequence[ProbeResult]) -> dict[str, Any]:
    """Build JSON-serializable probe report payload."""
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "platform": sys.platform,
        "summary": compute_summary(results),
        "results": [r.to_dict() for r in results],
    }


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Safe Windows UIA coverage & snapshot performance probe.")
    parser.add_argument(
        "--targets",
        nargs="+",
        help=f"Specific probe target keys (valid: {', '.join(SPECS_BY_KEY)}).",
    )
    parser.add_argument(
        "--include-office",
        action="store_true",
        help="Include Microsoft Office apps (Word/Excel/PowerPoint) in default targets.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help=f"Optional JSON output path (e.g. {DEFAULT_OUT.relative_to(ROOT)}).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    specs = select_targets(args.targets, include_office=args.include_office)
    results = [probe_target(spec) for spec in specs]
    print(format_table(results))
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        payload = build_report_payload(results)
        args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved probe JSON -> {args.out}")
    return 0 if any(r.status == "ok" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
