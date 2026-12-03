#!/usr/bin/env python3
"""Before/after suspend battery audit. Does not initiate suspend or need root."""
import argparse
import json
import time
from pathlib import Path
from battery import battery_energy_uwh, discover_system_batteries
from gpu_telemetry import read, number


def _amd_s0ix_us(path: Path = Path("/sys/kernel/debug/amd_pmc/s0ix_stats")) -> int | None:
    text = read(path)
    if not text:
        return None
    for line in text.splitlines():
        if "residency" in line.lower() and ":" in line:
            rhs = line.split(":", 1)[1].strip().split()[0]
            try:
                return int(rhs)
            except ValueError:
                return None
    return None


def snapshot():
    bats = {}
    for p in discover_system_batteries():
        bats[p.name] = {
            "energy_uwh": battery_energy_uwh(p),
            "status": read(p / "status"),
            "capacity_pct": number(p / "capacity"),
        }
    return {
        "epoch": time.time(),
        "boottime": time.clock_gettime(time.CLOCK_BOOTTIME),
        "monotonic": time.monotonic(),
        "boot_id": read(Path("/proc/sys/kernel/random/boot_id")),
        "mem_sleep": read(Path("/sys/power/mem_sleep")),
        "batteries": bats,
        "s0ix_us": number(Path("/sys/kernel/debug/pmc_core/slp_s0_residency_usec")),
        "amd_s0ix_us": _amd_s0ix_us(),
        "suspend_stats": {p.name: read(p) for p in Path("/sys/power/suspend_stats").glob("*") if p.is_file()},
    }


def compare(before, after):
    elapsed = after["boottime"] - before["boottime"]
    sleep = elapsed - (after["monotonic"] - before["monotonic"])
    same = before["boot_id"] is not None and before["boot_id"] == after["boot_id"]
    a, b = before["batteries"], after["batteries"]
    valid = same and elapsed > 0 and bool(a) and a.keys() == b.keys() and all(
        x[k]["energy_uwh"] is not None and x[k]["status"] == "Discharging"
        for x in (a, b) for k in a
    )
    loss = sum(a[k]["energy_uwh"] - b[k]["energy_uwh"] for k in a) / 1e6 if valid else None
    if loss is not None and loss < 0:
        loss = None
    s0a = before.get("s0ix_us") if before.get("s0ix_us") is not None else before.get("amd_s0ix_us")
    s0b = after.get("s0ix_us") if after.get("s0ix_us") is not None else after.get("amd_s0ix_us")
    return {
        "same_boot": same,
        "elapsed_hours": elapsed / 3600 if same and elapsed > 0 else None,
        "estimated_suspended_seconds": max(0, sleep) if same and elapsed > 0 else None,
        "energy_loss_wh": loss,
        "average_interval_watts": loss * 3600 / elapsed if loss is not None else None,
        "s0ix_delta_seconds": (s0b - s0a) / 1e6 if same and s0a is not None and s0b is not None and s0b >= s0a else None,
        "caveat": "Battery endpoints cannot prove AC stayed disconnected; interval includes awake time. Reboot invalidates comparison.",
    }

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode",choices=("before","after"))
    p.add_argument("--out",required=True)
    a=p.parse_args()
    path=Path(a.out)
    if a.mode=="before":
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x") as f:
            json.dump({"before":snapshot()},f,indent=2)
    else:
        data=json.loads(path.read_text())
        data["after"]=snapshot()
        data["summary"]=compare(data["before"],data["after"])
        path.write_text(json.dumps(data,indent=2)+"\n")
        print(json.dumps(data["summary"],indent=2))

if __name__=="__main__":
    main()
