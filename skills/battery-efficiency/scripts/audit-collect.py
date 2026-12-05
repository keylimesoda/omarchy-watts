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


_BIOS_POWER_KEYWORDS = (
    "sleep",
    "power",
    "thermal",
    "cpu",
    "pcie",
    "usb",
    "thunderbolt",
    "wake",
    "battery",
    "charge",
    "speedstep",
    "turbo",
    "cstate",
    "graphics",
    "bluetooth",
    "wireless",
)
_BIOS_SKIP_KEYWORDS = ("password", "passphrase", "secret", "key", "pin", "token", "certificate", "hash")


def capture_bios_attributes(
    out: Path,
    log=None,
    root: Path = Path("/sys/class/firmware-attributes"),
) -> dict:
    """Read-only snapshot of vendor BIOS power/sleep attributes (ThinkPad thinklmi, Dell, HP)."""
    if not root.is_dir():
        return {}
    collected: dict[str, dict[str, dict]] = {}
    for driver_dir in sorted(root.iterdir()):
        attrs_dir = driver_dir / "attributes"
        if not attrs_dir.is_dir():
            continue
        driver_attrs: dict[str, dict] = {}
        for attr in sorted(attrs_dir.iterdir()):
            if not attr.is_dir():
                continue
            low = attr.name.lower()
            if any(bad in low for bad in _BIOS_SKIP_KEYWORDS):
                continue
            if not any(kw in low for kw in _BIOS_POWER_KEYWORDS):
                continue
            cur = read_text(attr / "current_value")
            if not cur:
                continue
            entry: dict = {"current_value": cur}
            pos = read_text(attr / "possible_values")
            if pos:
                entry["possible_values"] = pos
            driver_attrs[attr.name] = entry
        if driver_attrs:
            collected[driver_dir.name] = driver_attrs
    if collected:
        try:
            (out / "bios_attributes.json").write_text(json.dumps(collected, indent=2) + "\n")
        except OSError as exc:
            if log is not None:
                log.write(f"bios_attributes.json: {exc}\n")
    return collected


def capture_i915_debugfs(out: Path, log=None, dri_root: Path = Path("/sys/kernel/debug/dri")) -> None:
    """Capture read-only Intel i915 power/firmware debugfs snapshots when present."""
    if not dri_root.is_dir():
        return
    targets = (
        ("*/i915_edp_psr_status", "panel-self-refresh.txt"),
        ("*/i915_dmc_info", "i915_dmc_info.txt"),
        ("*/i915_fbc_status", "i915_fbc_status.txt"),
        ("*/gt0/uc/guc_info", "i915_guc_info.txt"),
        ("*/gt0/uc/huc_info", "i915_huc_info.txt"),
    )
    for pattern, dest_name in targets:
        for src in sorted(dri_root.glob(pattern)):
            try:
                (out / dest_name).write_text(src.read_text(errors="replace"))
                break
            except OSError as exc:
                if log is not None:
                    log.write(f"{src}: {exc}\n")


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

        capture_i915_debugfs(out, log)
        capture_bios_attributes(out, log)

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
