#!/usr/bin/env python3
"""Controlled A/B Hyprland workspace phase runner for battery audits.

Measures current visible windows -> switches briefly to a temporary empty
workspace -> restores the original workspace. Works on any Linux laptop by
auto-discovering system batteries (excluding Device-scope peripherals).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import time
from pathlib import Path


def read_text(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def discover_system_batteries() -> list[Path]:
    ps = Path("/sys/class/power_supply")
    if not ps.is_dir():
        return []
    bats = []
    for d in sorted(ps.iterdir()):
        if read_text(d / "type") != "Battery":
            continue
        if read_text(d / "scope") == "Device":
            continue
        if (d / "uevent").is_file():
            bats.append(d)
    return bats


def read_watts(bats: list[Path]) -> float | None:
    total = 0.0
    any_discharging = False
    any_valid = False
    for d in bats:
        fields: dict[str, str] = {}
        for line in read_text(d / "uevent").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                fields[k] = v
        if fields.get("POWER_SUPPLY_PRESENT") == "0":
            continue
        if fields.get("POWER_SUPPLY_STATUS") != "Discharging":
            continue
        any_discharging = True
        w: float | None = None
        if "POWER_SUPPLY_POWER_NOW" in fields:
            try:
                w = abs(float(fields["POWER_SUPPLY_POWER_NOW"])) / 1e6
            except ValueError:
                w = None
        elif "POWER_SUPPLY_CURRENT_NOW" in fields and "POWER_SUPPLY_VOLTAGE_NOW" in fields:
            try:
                w = (
                    abs(float(fields["POWER_SUPPLY_CURRENT_NOW"]))
                    * abs(float(fields["POWER_SUPPLY_VOLTAGE_NOW"]))
                    / 1e12
                )
            except ValueError:
                w = None
        if w is not None and w >= 0:
            total += w
            any_valid = True
    return round(total, 3) if (any_discharging and any_valid) else None


def hypr(*args: str) -> str:
    return subprocess.check_output(["hyprctl", *args], text=True)


def active_workspace() -> int | None:
    if not shutil.which("hyprctl"):
        return None
    try:
        return int(json.loads(hypr("activeworkspace", "-j"))["id"])
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, json.JSONDecodeError):
        return None


def switch_workspace(ws_id: int) -> None:
    # Support both standard hyprctl dispatch and Omarchy's Lua hyprland eval.
    try:
        hypr("dispatch", "workspace", str(ws_id))
        if active_workspace() == ws_id:
            return
    except (OSError, subprocess.SubprocessError):
        pass
    hypr("eval", f'hl.dispatch(hl.dsp.focus({{workspace="{ws_id}"}}))')


def proc_snap() -> dict[str, tuple[str, int]]:
    data: dict[str, tuple[str, int]] = {}
    for p in Path("/proc").glob("[0-9]*"):
        try:
            s = (p / "stat").read_text()
            rp = s.rfind(")")
            lp = s.find("(")
            if rp < 0 or lp < 0:
                continue
            v = s[rp + 2 :].split()
            data[p.name] = (s[lp + 1 : rp], int(v[11]) + int(v[12]))
        except (OSError, ValueError, IndexError):
            continue
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description="Run controlled A/B battery audit phases.")
    parser.add_argument("--out", required=True, help="Output directory for phases.json")
    parser.add_argument("--ready-file", default="", help="Optional path to wait for before starting (collector sync)")
    parser.add_argument("--active-secs", type=int, default=60)
    parser.add_argument("--settle-secs", type=int, default=30)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--quiet", action="store_true", help="Battery only; no workspace calls or process scans")
    parser.add_argument("--empty-secs", type=int, default=60)
    parser.add_argument("--restored-secs", type=int, default=60)
    parser.add_argument("--no-switch", action="store_true", help="Measure current workspace only without switching")
    args = parser.parse_args()

    if args.quiet:
        args.no_switch = True
    durations = [args.active_secs] if args.no_switch else [args.active_secs, args.empty_secs, args.restored_secs]
    if min(*durations, args.repeats) <= 0 or args.interval <= 0 or args.settle_secs < 0:
        parser.error("durations, repeats and interval must be positive; settle may be zero")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    if args.ready_file:
        ready = Path(args.ready_file)
        for _ in range(120):
            if ready.exists():
                break
            time.sleep(1)
        else:
            raise SystemExit(f"Timed out waiting for collector ready file: {ready}")

    bats = discover_system_batteries()
    hz = os.sysconf("SC_CLK_TCK")
    records: list[dict] = []

    def measure(phase: str, seconds: int) -> None:
        if seconds <= 0:
            return
        print(f"Starting phase: {phase} ({seconds}s)", flush=True)
        if not args.quiet:
            initial_workspace = active_workspace()
        else:
            initial_workspace = None
        time.sleep(args.settle_secs)
        start_mono = time.monotonic()
        epoch_start = time.time()
        a = {} if args.quiet else proc_snap()
        watts: list[float | None] = []
        workspaces: list[int | None] = []
        deadline = start_mono + seconds
        while time.monotonic() < deadline:
            watts.append(read_watts(bats))
            time.sleep(min(args.interval, max(0, deadline-time.monotonic())))
        if not args.quiet:
            workspaces = [initial_workspace, active_workspace()]
        b = {} if args.quiet else proc_snap()
        dt = max(time.monotonic() - start_mono, 0.001)
        cpu = sorted(
            (
                [round(100.0 * (ticks_b - a[pid][1]) / hz / dt, 2), pid, comm_b]
                for pid, (comm_b, ticks_b) in b.items()
                if pid in a
            ),
            reverse=True,
        )[:12]
        valid = [w for w in watts if w is not None]
        settled = valid  # settling window is excluded before sampling
        record = {
            "phase": phase,
            "start": epoch_start,
            "end": time.time(),
            "watts": watts,
            "valid_samples": len(valid),
            "invalid_samples": len(watts)-len(valid),
            "workspace_stable": workspaces[0] == workspaces[-1] if workspaces else None,
            "settle_seconds": args.settle_secs,
            "sample_interval_seconds": args.interval,
            "measurement_mode": "quiet" if args.quiet else "diagnostic",
            "watts_median": round(statistics.median(valid), 2) if valid else None,
            "watts_settled_median": round(statistics.median(settled), 2) if settled else None,
            "workspaces": workspaces,
            "cpu": cpu,
        }
        records.append(record)
        (out / "phases.json").write_text(json.dumps(records, indent=2) + "\n")
        print(
            f"Completed {phase}: median={record['watts_median']}W settled={record['watts_settled_median']}W",
            flush=True,
        )

    for repeat in range(args.repeats):
        measure("current windows", args.active_secs)
    
        old_ws = None if args.no_switch else active_workspace()
        if not args.no_switch and old_ws is not None:
            try:
                ws_list = json.loads(hypr("workspaces", "-j"))
                ids = [int(w["id"]) for w in ws_list if "id" in w]
            except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
                ids = [old_ws]
            target = max([10, *ids]) + 1
            try:
                switch_workspace(target)
                if active_workspace() != target:
                    raise RuntimeError(f"Failed to switch to empty workspace {target}")
                measure("empty workspace", args.empty_secs)
            finally:
                if active_workspace() == target:
                    switch_workspace(old_ws)
            measure("restored windows", args.restored_secs)

    print(f"Saved phase results to {out / 'phases.json'}", flush=True)


if __name__ == "__main__":
    main()
