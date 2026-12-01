#!/usr/bin/env python3
"""Measure battery-side energy for a fixed workload; no elevated privileges."""
import argparse
import json
import math
import statistics
import subprocess
import time
from pathlib import Path
from gpu_telemetry import number, read

def batteries(root=Path("/sys/class/power_supply")):
    return [p for p in sorted(root.iterdir())
            if read(p / "type") == "Battery" and read(p / "scope") != "Device"
            and read(p / "present") != "0"] if root.is_dir() else []

def state(bats):
    statuses = [read(b / "status") for b in bats]
    energy = [number(b / "energy_now") for b in bats]
    watts = []
    for b, status in zip(bats, statuses):
        if status != "Discharging":
            continue
        p = number(b / "power_now")
        if p is None:
            i, v = number(b / "current_now"), number(b / "voltage_now")
            p = abs(i*v)/1e6 if i is not None and v is not None else None
        watts.append(abs(p)/1e6 if p is not None else None)
    valid = bool(watts) and all(w is not None for w in watts) and not any(
        s == "Charging" for s in statuses)
    return {"t": time.monotonic(), "epoch": time.time(), "statuses": statuses,
            "energy_wh": sum(energy)/1e6 if energy and all(e is not None for e in energy) else None,
            "watts": sum(watts) if valid else None}

def summarize(samples):
    if len(samples) < 2:
        return {"elapsed_seconds": 0.0, "valid": False,
                "integrated_joules": None, "energy_counter_joules": None,
                "average_watts": None, "median_watts": None}
    elapsed = samples[-1]["t"] - samples[0]["t"]
    valid = all(s["watts"] is not None for s in samples)
    integral = sum((b["t"]-a["t"])*(a["watts"]+b["watts"])/2
                   for a,b in zip(samples,samples[1:])) if valid else None
    first,last = samples[0]["energy_wh"], samples[-1]["energy_wh"]
    delta = (first-last)*3600 if valid and first is not None and last is not None and first >= last else None
    return {"elapsed_seconds": elapsed, "valid": valid,
            "integrated_joules": integral, "energy_counter_joules": delta,
            "average_watts": integral/elapsed if integral is not None and elapsed > 0 else None,
            "median_watts": statistics.median(s["watts"] for s in samples) if valid else None}

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--label", required=True)
    p.add_argument("--seconds", type=float, default=120, help="Manual workload duration; command mode runs until command exits")
    p.add_argument("--settle", type=float, default=30)
    p.add_argument("--interval", type=float, default=2)
    p.add_argument("--tokens", type=int, help="Known completed output-token count, not context size")
    p.add_argument("--out", required=True)
    p.add_argument("command", nargs=argparse.REMAINDER, help="Optional fixed workload after --; no shell")
    a=p.parse_args()
    if not all(math.isfinite(x) for x in (a.seconds,a.settle,a.interval)) or a.seconds <= 0 or a.interval <= 0 or a.settle < 0 or (a.tokens is not None and a.tokens <= 0):
        p.error("invalid duration, interval or token count")
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    bats=batteries()
    if state(bats)["watts"] is None:
        p.error("no valid battery discharge data; unplug AC")
    print("Settling; prepare fixed workload and leave the desktop unchanged.", flush=True)
    time.sleep(a.settle)
    samples=[state(bats)]
    if samples[0]["watts"] is None:
        p.error("battery no longer discharging")
    proc = subprocess.Popen(cmd) if cmd else None
    end=samples[0]["t"]+a.seconds
    try:
        while True:
            if proc is not None:
                try:
                    proc.wait(timeout=a.interval)
                except subprocess.TimeoutExpired:
                    pass
            else:
                time.sleep(min(a.interval,max(0,end-time.monotonic())))
            samples.append(state(bats))
            if proc is not None and proc.poll() is not None or proc is None and time.monotonic() >= end:
                break
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    summary=summarize(samples)
    summary["returncode"]=proc.returncode if proc else None
    if a.tokens and summary["valid"] and summary["returncode"] in (None,0) and summary["integrated_joules"] and summary["elapsed_seconds"] > 0:
        summary["tokens_per_joule"]=a.tokens/summary["integrated_joules"]
        summary["tokens_per_second"]=a.tokens/summary["elapsed_seconds"]
    result={"label":a.label,"command":cmd,"tokens":a.tokens,"summary":summary,"samples":samples,
            "caveat":"EC lag biases short workloads; repeat identical workloads for minutes and compare energy counter and integral."}
    out_path = Path(a.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result,indent=2)+"\n")
    print(json.dumps(summary,indent=2))
    if not summary["valid"] or summary["returncode"] not in (None,0):
        raise SystemExit(1)

if __name__=="__main__":
    main()
