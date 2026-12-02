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
import tempfile
import pwd
import sys
import signal
from gpu_telemetry import devices, sample_xe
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


def caller():
    """Resolve the original caller; never trust a user path as root."""
    if os.geteuid() != 0:
        return None
    uid = os.environ.get("SUDO_UID") or os.environ.get("PKEXEC_UID")
    if not uid or int(uid) == 0:
        raise SystemExit("Run via sudo or pkexec from a non-root login.")
    user = pwd.getpwuid(int(uid))
    return user.pw_uid, user.pw_gid

def publish_ready(dest, identity):
    # The marker is written with the requesting user's permissions.
    if identity is None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "ready").write_text(str(time.time()))
    else:
        uid, gid = identity
        subprocess.run([sys.executable, "-I", "-c",
                        "import pathlib,sys,time; p=pathlib.Path(sys.argv[1]); "
                        "p.mkdir(parents=True,exist_ok=True); (p/'ready').write_text(str(time.time()))",
                        str(dest)], user=uid, group=gid, extra_groups=[], check=True)

def publish_reports(staging, dest, identity):
    # Staging was created privately under /tmp. Never recursively chown a
    # caller-supplied directory. Drop privileges before touching destination.
    if identity is not None:
        uid, gid = identity
        for p in staging.iterdir():
            os.chown(p, uid, gid, follow_symlinks=False)
        os.chown(staging, uid, gid)
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
    dest.mkdir(parents=True, exist_ok=True)
    for p in staging.iterdir():
        if p.is_file() and not p.is_symlink():
            shutil.copyfile(p, dest / p.name)
    shutil.rmtree(staging)


def stop_collectors(procs, threads, stop_event):
    stop_event.set()
    for thread in threads:
        if thread is not None:
            thread.join(timeout=5)
    for p in procs:
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGINT)
            except OSError:
                pass
    for p in procs:
        if p.poll() is None:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    p.terminate()
                    p.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        p.kill()
                        p.wait(timeout=5)
                    except OSError:
                        pass

def capture_pmc(out, label):
    root = Path("/sys/kernel/debug/pmc_core")
    for name in ("package_cstate_show", "ltr_show", "substate_residencies"):
        src = root / name
        if src.is_file():
            try:
                (out / (name + "." + label)).write_text(src.read_text(errors="replace"))
            except OSError:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only privileged battery hardware collector.")
    parser.add_argument("--out", required=True, help="Output directory for raw audit files")
    parser.add_argument("--duration", type=int, default=70, help="Seconds for turbostat/GPU sampling (default: 70)")
    parser.add_argument("--powertop-secs", type=int, default=20, help="Seconds for powertop --csv (default: 20)")
    args = parser.parse_args()

    dest = Path(args.out).absolute()
    identity = caller()
    out = Path(tempfile.mkdtemp(prefix="battery-audit-", dir="/tmp"))
    log = (out / "collector.log").open("w")

    procs: list[subprocess.Popen] = []
    stop_event = threading.Event()
    amd_thread: threading.Thread | None = None
    xe_thread: threading.Thread | None = None
    interrupted_sig: int | None = None
    published = False

    def handle_term(signum, _frame):
        nonlocal interrupted_sig
        interrupted_sig = signum
        raise KeyboardInterrupt()

    prev_sigterm = signal.signal(signal.SIGTERM, handle_term)
    try:
        cards = devices()
        capture_pmc(out, "before")

        if shutil.which("turbostat"):
            iterations = max(1, (args.duration + 1) // 2)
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

        # i915 and Xe use different interfaces. Both may coexist.
        i915 = [card for card, dev, driver in cards if driver == "i915"]
        if shutil.which("intel_gpu_top") and i915:
            procs.append(subprocess.Popen(
                ["intel_gpu_top", "-d", "drm:/dev/dri/" + i915[0], "-J", "-s", "2000",
                 "-o", str(out / "gpu.json")], stdout=log, stderr=log))
        if any(driver == "xe" for _, _, driver in cards):
            xe_thread = threading.Thread(target=sample_xe,
                args=(out / "xe_gpu.jsonl", args.duration, stop_event, cards), daemon=True)
            xe_thread.start()
        if list(Path("/sys/class/drm").glob("card*/device/gpu_busy_percent")):
            amd_thread = threading.Thread(target=sample_amd_gpu,
                args=(out / "amd_gpu.jsonl", args.duration, stop_event), daemon=True)
            amd_thread.start()

        publish_ready(dest, identity)
        deadline = time.monotonic() + args.duration
        while time.monotonic() < deadline:
            time.sleep(min(1, max(0, deadline - time.monotonic())))

        # End continuous collectors at the requested wall-clock deadline.
        stop_collectors(procs, (xe_thread, amd_thread), stop_event)
        capture_pmc(out, "after")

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

        for amd_psr in sorted(Path("/sys/kernel/debug/dri").glob("*/eDP-*/psr_state")):
            try:
                (out / "amd-panel-self-refresh.txt").write_text(amd_psr.read_text(errors="replace"))
                break
            except OSError as exc:
                log.write(f"{amd_psr}: {exc}\n")

        amd_pmc = Path("/sys/kernel/debug/amd_pmc")
        if amd_pmc.is_dir():
            for name in ("s0ix_stats", "smu_fw_info"):
                src = amd_pmc / name
                if src.is_file():
                    try:
                        (out / f"amd_pmc_{name}.txt").write_text(src.read_text(errors="replace"))
                    except OSError as exc:
                        log.write(f"{src}: {exc}\n")

        (out / "done").write_text(str(time.time()))
        log.close()
        publish_reports(out, dest, identity)
        published = True
        print("Read-only audit reports saved to", dest, flush=True)
    except KeyboardInterrupt:
        code = 128 + interrupted_sig if interrupted_sig else 130
        raise SystemExit(code)
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        stop_collectors(procs, (xe_thread, amd_thread), stop_event)
        if not log.closed:
            log.close()
        if not published and out.exists():
            shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    main()
