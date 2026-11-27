#!/usr/bin/env python3
"""Privileged, strictly read-only hardware power collector for battery audits.

Runs turbostat, GPU residency sampling (intel_gpu_top on Intel or sysfs
gpu_busy_percent/hwmon on AMD), powertop --csv (never --auto-tune), and
vendor debugfs snapshots (Intel pmc_core + eDP PSR when present).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path


def read_text(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def sample_amd_gpu(out_path: Path, duration: int, stop_event: threading.Event) -> None:
    cards = sorted(Path("/sys/class/drm").glob("card*/device/gpu_busy_percent"))
    if not cards:
        return
    with out_path.open("w") as f:
        end = time.monotonic() + duration
        while time.monotonic() < end and not stop_event.is_set():
            row: dict = {"t": time.time(), "cards": []}
            for busy in cards:
                dev = busy.parent
                power_uw = ""
                for p in sorted(dev.glob("hwmon/hwmon*/power1_average")):
                    power_uw = read_text(p)
                    if power_uw:
                        break
                row["cards"].append(
                    {
                        "card": dev.parent.name,
                        "gpu_busy_percent": read_text(busy),
                        "power1_average_uw": power_uw,
                    }
                )
            f.write(json.dumps(row) + "\n")
            f.flush()
            time.sleep(1)


def chown_tree(root: Path) -> None:
    uid_str = os.environ.get("SUDO_UID") or os.environ.get("PKEXEC_UID")
    gid_str = os.environ.get("SUDO_GID") or os.environ.get("PKEXEC_GID")
    if not uid_str:
        return
    try:
        uid = int(uid_str)
        gid = int(gid_str) if gid_str else uid
    except ValueError:
        return
    for p in [root, *root.rglob("*")]:
        try:
            os.chown(p, uid, gid)
        except OSError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only privileged battery hardware collector.")
    parser.add_argument("--out", required=True, help="Output directory for raw audit files")
    parser.add_argument("--duration", type=int, default=70, help="Seconds for turbostat/GPU sampling (default: 70)")
    parser.add_argument("--powertop-secs", type=int, default=20, help="Seconds for powertop --csv (default: 20)")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    log = (out / "collector.log").open("w")

    procs: list[subprocess.Popen] = []
    stop_event = threading.Event()
    amd_thread: threading.Thread | None = None

    if shutil.which("turbostat"):
        iterations = max(5, args.duration // 2)
        procs.append(
            subprocess.Popen(
                [
                    "turbostat",
                    "--quiet",
                    "--Summary",
                    "--interval",
                    "2",
                    "--num_iterations",
                    str(iterations),
                    "--out",
                    str(out / "turbostat.tsv"),
                ],
                stdout=log,
                stderr=log,
            )
        )
    else:
        log.write("turbostat not installed; skipping.\n")

    has_intel_gpu = any(
        Path(driver).is_dir() and any(Path(driver).glob("0000:*"))
        for driver in ("/sys/bus/pci/drivers/i915", "/sys/bus/pci/drivers/xe")
    )
    if shutil.which("intel_gpu_top") and has_intel_gpu:
        procs.append(
            subprocess.Popen(
                [
                    "intel_gpu_top",
                    "-J",
                    "-s",
                    "1000",
                    "-n",
                    str(args.duration + 1),
                    "-o",
                    str(out / "gpu.json"),
                ],
                stdout=log,
                stderr=log,
            )
        )
    elif list(Path("/sys/class/drm").glob("card*/device/gpu_busy_percent")):
        amd_thread = threading.Thread(
            target=sample_amd_gpu,
            args=(out / "amd_gpu.jsonl", args.duration, stop_event),
            daemon=True,
        )
        amd_thread.start()
    else:
        log.write("No supported Intel/AMD GPU sampler active; skipping GPU sampling.\n")

    (out / "ready").write_text(str(time.time()))

    for p in procs:
        try:
            p.wait(timeout=args.duration + 25)
        except subprocess.TimeoutExpired:
            p.terminate()
            p.wait(timeout=5)

    if amd_thread is not None:
        stop_event.set()
        amd_thread.join(timeout=5)

    if shutil.which("powertop") and args.powertop_secs > 0:
        try:
            subprocess.run(
                [
                    "powertop",
                    f"--csv={out / 'powertop.csv'}",
                    f"--time={args.powertop_secs}",
                ],
                stdout=log,
                stderr=log,
                timeout=args.powertop_secs + 35,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.write(f"powertop failed: {exc}\n")
    else:
        log.write("powertop not installed or disabled; skipping.\n")

    for p in sorted(Path("/sys/class/powercap").glob("*/name")):
        name = read_text(p)
        if name:
            log.write(f"{p}: {name}\n")

    pmc_dir = Path("/sys/kernel/debug/pmc_core")
    if pmc_dir.is_dir():
        for name in ("package_cstate_show", "ltr_show", "substate_residencies"):
            src = pmc_dir / name
            if src.exists():
                try:
                    (out / name).write_text(src.read_text(errors="replace"))
                except OSError as exc:
                    log.write(f"{src}: {exc}\n")

    for psr in sorted(Path("/sys/kernel/debug/dri").glob("*/i915_edp_psr_status")):
        try:
            (out / "panel-self-refresh.txt").write_text(psr.read_text(errors="replace"))
            break
        except OSError as exc:
            log.write(f"{psr}: {exc}\n")

    (out / "done").write_text(str(time.time()))
    log.close()
    chown_tree(out)
    print("Read-only audit reports saved to", out, flush=True)


if __name__ == "__main__":
    main()
