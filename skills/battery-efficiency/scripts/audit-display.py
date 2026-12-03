#!/usr/bin/env python3
"""Display Brightness Curve & Keyboard Backlight Power Profiler (zero-root, reversible).

Sweeps internal panel brightness across controlled steps on battery to measure
your exact watts-vs-brightness curve, identify the panel's efficiency knee, and
translate savings into real battery hours. Always restores the exact original
backlight and keyboard LED levels on exit or interruption.
"""

from __future__ import annotations

import argparse
import json
import shutil
import signal
import statistics
import subprocess
import time
from pathlib import Path

from battery import (
    battery_metadata,
    battery_watts_sample,
    discover_system_batteries,
    hours_at_watts,
    hours_gained,
    read_int,
    total_full_wh,
)
from platform_inventory import als_sensors


def discover_backlights(root: Path = Path("/sys/class/backlight")) -> list[dict]:
    items: list[dict] = []
    if not root.is_dir():
        return items
    for d in sorted(root.iterdir()):
        cur = read_int(d / "brightness")
        mx = read_int(d / "max_brightness")
        if cur is None or mx is None or mx <= 0:
            continue
        items.append(
            {
                "device": d.name,
                "brightness": cur,
                "max_brightness": mx,
                "pct": round(100.0 * cur / mx, 1),
            }
        )
    return items


def discover_keyboard_leds(root: Path = Path("/sys/class/leds")) -> list[dict]:
    items: list[dict] = []
    if not root.is_dir():
        return items
    for d in sorted(root.iterdir()):
        if "kbd_backlight" not in d.name:
            continue
        cur = read_int(d / "brightness")
        mx = read_int(d / "max_brightness")
        if cur is None or mx is None or mx <= 0:
            continue
        items.append({"device": d.name, "brightness": cur, "max_brightness": mx})
    return items


def _set_dpms(state: str) -> None:
    if not shutil.which("hyprctl"):
        return
    res = subprocess.run(["hyprctl", "dispatch", "dpms", state], capture_output=True, text=True)
    out = (res.stdout or "") + (res.stderr or "")
    if res.returncode == 0 and "error" not in out.lower() and "hl.dispatch" not in out.lower():
        return
    subprocess.run(
        ["hyprctl", "eval", f'hl.dispatch(hl.dsp.dpms("{state}"))'],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class _TemporaryStayAwake:
    """Temporarily enable Omarchy Stay Awake during hands-off sweeps so idle-dim/lock don't interfere."""

    def __init__(self) -> None:
        self._activated = False

    def __enter__(self) -> "_TemporaryStayAwake":
        state_file = Path.home() / ".local/state/omarchy/indicators/stay-awake"
        if shutil.which("omarchy-toggle-idle") and not state_file.exists():
            res = subprocess.run(
                ["omarchy-toggle-idle", "stay-awake"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._activated = res.returncode == 0
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        if self._activated and shutil.which("omarchy-toggle-idle"):
            subprocess.run(
                ["omarchy-toggle-idle", "allow-idle"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._activated = False


def _set_brightness(device: str, raw_value: int) -> None:
    subprocess.run(
        ["brightnessctl", "--quiet", "--device", device, "set", str(max(0, int(raw_value)))],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def _sample_window(bats: list[Path], settle_secs: int, sample_secs: int, interval: float = 2.0) -> dict:
    if settle_secs > 0:
        time.sleep(settle_secs)
    samples: list[float] = []
    deadline = time.monotonic() + sample_secs
    while time.monotonic() < deadline:
        st, w = battery_watts_sample(bats)
        if st == "Discharging" and w is not None:
            samples.append(w)
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
    return {
        "samples": len(samples),
        "watts_median": round(statistics.median(samples), 2) if samples else None,
        "watts_min": round(min(samples), 2) if samples else None,
        "watts_max": round(max(samples), 2) if samples else None,
    }


def summarize_brightness_curve(points: list[dict], full_wh: float | None = None) -> dict:
    """Analyze a list of {'pct': float, 'watts_median': float | None} points.

    Computes per-step estimated hours, marginal watts per 10% brightness,
    total display swing, and the panel's efficiency knee (steepest slope).
    """
    valid = [p for p in points if p.get("watts_median") is not None and p.get("pct") is not None]
    valid.sort(key=lambda p: p["pct"])
    if not valid:
        return {"points": [], "span_watts": None, "knee": None, "recommendation": None}

    base_w = valid[0]["watts_median"]
    enriched: list[dict] = []
    slopes: list[dict] = []

    for idx, pt in enumerate(valid):
        w = float(pt["watts_median"])
        pct = float(pt["pct"])
        row = {
            "pct": pct,
            "watts_median": round(w, 2),
            "delta_vs_min_w": round(w - base_w, 2),
            "est_hours": hours_at_watts(full_wh, w),
            "w_per_10pct_from_prev": None,
        }
        if idx > 0:
            prev = valid[idx - 1]
            dpct = pct - float(prev["pct"])
            dw = w - float(prev["watts_median"])
            if dpct > 0:
                slope_10 = round(dw / (dpct / 10.0), 3)
                row["w_per_10pct_from_prev"] = slope_10
                slopes.append(
                    {
                        "from_pct": float(prev["pct"]),
                        "to_pct": pct,
                        "delta_watts": round(dw, 2),
                        "w_per_10pct": slope_10,
                        "hours_gained_lowering": hours_gained(full_wh, w, float(prev["watts_median"])),
                    }
                )
        enriched.append(row)

    span_watts = round(valid[-1]["watts_median"] - valid[0]["watts_median"], 2) if len(valid) >= 2 else 0.0
    positive_slopes = [s for s in slopes if s["w_per_10pct"] > 0]
    knee = max(positive_slopes, key=lambda s: s["w_per_10pct"]) if positive_slopes else None
    non_monotonic = any(s["delta_watts"] < -0.25 for s in slopes)
    recommended_pct = int(knee["from_pct"]) if (knee and knee["delta_watts"] >= 0.25) else None

    rec = None
    if knee and knee["delta_watts"] >= 0.25:
        hrs = f" (+{knee['hours_gained_lowering']} h)" if knee.get("hours_gained_lowering") is not None else ""
        rec = (
            f"Steepest brightness cost is between {int(knee['from_pct'])}% and {int(knee['to_pct'])}% "
            f"(+{knee['delta_watts']} W, ~{knee['w_per_10pct']} W per 10%). Keeping battery brightness "
            f"at or below {int(knee['from_pct'])}% avoids that knee{hrs}."
        )
    elif len(valid) >= 2:
        rec = (
            f"Total measured brightness swing from {int(valid[0]['pct'])}% to {int(valid[-1]['pct'])}% "
            f"is {span_watts} W."
        )

    return {
        "points": enriched,
        "span_watts": span_watts,
        "full_wh": full_wh,
        "knee": knee,
        "recommended_pct": recommended_pct,
        "non_monotonic": non_monotonic,
        "recommendation": rec,
    }


def run_brightness_sweep(
    device: str,
    max_brightness: int,
    original_raw: int,
    steps: list[int],
    settle_secs: int = 25,
    sample_secs: int = 35,
    include_screen_off: bool = False,
) -> dict:
    """Measure watts across brightness percentages and always restore original brightness."""
    if not shutil.which("brightnessctl"):
        raise RuntimeError("brightnessctl is required for automated brightness sweeps.")
    bats = discover_system_batteries()
    st, w = battery_watts_sample(bats)
    if st != "Discharging" or w is None:
        raise RuntimeError(f"Battery must be discharging to measure display power (current state: {st}).")
    full_wh = total_full_wh(battery_metadata(bats))

    orig_pct = round(100.0 * original_raw / max_brightness, 1) if max_brightness > 0 else 0.0
    total_steps = len(steps) + (1 if (include_screen_off and shutil.which("hyprctl")) else 0)
    total_secs = total_steps * (settle_secs + sample_secs)
    print(
        f"Brightness Power Curve Sweep ({device})\n"
        f"  Plan: {total_steps} step(s) ({', '.join(str(s) + '%' for s in steps)}), ~{total_secs // 60}m {total_secs % 60}s total\n"
        f"  Tip: Leave the laptop untouched on a steady screen. Press Ctrl+C anytime to restore {orig_pct}%.",
        flush=True,
    )

    def handle_sig(_signum, _frame):
        raise KeyboardInterrupt()

    prev_sigterm = signal.signal(signal.SIGTERM, handle_sig)
    points: list[dict] = []
    screen_off_res = None
    dpms_off = False
    step_idx = 0
    with _TemporaryStayAwake():
        try:
            if include_screen_off and shutil.which("hyprctl"):
                step_idx += 1
                print(f"[Step {step_idx}/{total_steps} · screen-off] Turning panel off via Hyprland DPMS...", flush=True)
                _set_dpms("off")
                dpms_off = True
                screen_off_res = _sample_window(bats, settle_secs, sample_secs)
                _set_dpms("on")
                dpms_off = False
                print(f"[Step {step_idx}/{total_steps} · screen-off] median={screen_off_res['watts_median']} W", flush=True)

            for pct in steps:
                step_idx += 1
                clamped = max(1, min(100, int(pct)))
                raw = max(1, round(max_brightness * clamped / 100.0))
                _set_brightness(device, raw)
                print(f"[Step {step_idx}/{total_steps} · {clamped}%] Settling {settle_secs}s then sampling {sample_secs}s...", flush=True)
                stats = _sample_window(bats, settle_secs, sample_secs)
                row = {"pct": clamped, "raw": raw, **stats}
                points.append(row)
                print(f"[Step {step_idx}/{total_steps} · {clamped}%] median={stats['watts_median']} W ({stats['samples']} samples)", flush=True)
        finally:
            signal.signal(signal.SIGTERM, prev_sigterm)
            if dpms_off and shutil.which("hyprctl"):
                _set_dpms("on")
            try:
                _set_brightness(device, original_raw)
            except (OSError, subprocess.SubprocessError):
                pass

    summary = summarize_brightness_curve(points, full_wh=full_wh)
    return {
        "device": device,
        "original_raw": original_raw,
        "max_brightness": max_brightness,
        "screen_off": screen_off_res,
        "curve": summary,
    }


def run_keyboard_sweep(kbd: dict, settle_secs: int = 20, sample_secs: int = 30) -> dict:
    """Measure keyboard backlight off vs. max on battery and restore original level."""
    if not shutil.which("brightnessctl"):
        raise RuntimeError("brightnessctl is required for keyboard backlight sweep.")
    bats = discover_system_batteries()
    st, w = battery_watts_sample(bats)
    if st != "Discharging" or w is None:
        raise RuntimeError(f"Battery must be discharging for keyboard sweep (current state: {st}).")

    dev = kbd["device"]
    orig = kbd["brightness"]
    mx = kbd["max_brightness"]
    print(f"Keyboard Backlight Sweep ({dev}): testing off vs max (~{(2 * (settle_secs + sample_secs)) // 60}m {(2 * (settle_secs + sample_secs)) % 60}s)...", flush=True)
    results: dict[str, dict] = {}
    with _TemporaryStayAwake():
        try:
            for idx, (label, level) in enumerate((("off", 0), ("max", mx)), 1):
                _set_brightness(dev, level)
                print(f"[Keyboard {idx}/2 · {label}] level={level}/{mx}. Settling {settle_secs}s...", flush=True)
                results[label] = _sample_window(bats, settle_secs, sample_secs)
        finally:
            try:
                _set_brightness(dev, orig)
            except (OSError, subprocess.SubprocessError):
                pass

    w_off = results["off"]["watts_median"]
    w_max = results["max"]["watts_median"]
    delta = round(w_max - w_off, 2) if (w_off is not None and w_max is not None) else None
    return {
        "device": dev,
        "original_level": orig,
        "max_level": mx,
        "off": results["off"],
        "max": results["max"],
        "delta_max_minus_off_w": delta,
    }


def _has_idle_dim_plugin() -> bool:
    if not shutil.which("omarchy"):
        return False
    try:
        out = subprocess.check_output(["omarchy", "plugin", "list", "--json"], text=True, stderr=subprocess.DEVNULL, timeout=4)
        for p in json.loads(out):
            pid = str(p.get("id") or "")
            if p.get("enabled") and (pid == "local.idle-dim" or pid.endswith(".idle-dim")):
                return True
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        pass
    return False


def format_human(report: dict, *, in_wizard: bool = False) -> str:
    import os
    cmd = os.environ.get("OMARCHY_WATTS_CMD") or "omarchy-watts-tune"
    in_wizard = in_wizard or (os.environ.get("OMARCHY_WATTS_WIZARD") == "1")
    lines: list[str] = ["Display & Backlight Power Profile", "=" * 68]
    insp = report.get("inspect", {})
    for bl in insp.get("backlights", []):
        lines.append(f"Backlight: {bl['device']}  ({bl['pct']}% — {bl['brightness']}/{bl['max_brightness']})")
    if not insp.get("backlights"):
        lines.append("Backlight: none detected under /sys/class/backlight (external monitor or VM)")
    if insp.get("keyboard_backlights"):
        kbds = ", ".join(f"{k['device']}={k['brightness']}/{k['max_brightness']}" for k in insp["keyboard_backlights"])
        lines.append(f"Keyboard LEDs: {kbds}")
    if insp.get("ambient_light_sensors"):
        als = ", ".join(a["device"] for a in insp["ambient_light_sensors"])
        lines.append(f"Ambient light sensor(s): {als} (available for future auto-brightness)")

    sweep = report.get("brightness_sweep")
    if sweep:
        curve = sweep["curve"]
        lines.append("")
        if sweep.get("screen_off") and sweep["screen_off"].get("watts_median") is not None:
            lines.append(f"Screen-off awake floor: {sweep['screen_off']['watts_median']:.2f} W")
        lines.append(f"{'Bright':>7} {'Median W':>9} {'+Delta W':>9} {'Est. Hrs':>9}  Relative Draw")
        lines.append("-" * 68)
        max_w = max((p["watts_median"] for p in curve["points"]), default=1.0) or 1.0
        for p in curve["points"]:
            bar_len = max(1, round(24 * p["watts_median"] / max_w))
            hrs = f"{p['est_hours']:.1f} h" if p["est_hours"] is not None else "—"
            lines.append(
                f"{int(p['pct']):>6}% {p['watts_median']:>8.2f}W {p['delta_vs_min_w']:>+8.2f}W {hrs:>9}  {'#' * bar_len}"
            )
        if curve.get("recommendation"):
            lines.append("")
            lines.append(f"Takeaway: {curve['recommendation']}")
        if curve.get("non_monotonic"):
            lines.append("Note: Higher brightness read lower than a dimmer step — background CPU/network activity drifted during the sweep.")
        if not in_wizard and not _has_idle_dim_plugin():
            lines.append(f"Next step: Automate idle dimming with `{cmd} tune apply idle-dim-service`.")
    elif insp.get("backlights") and not in_wizard and not report.get("keyboard_sweep"):
        lines.append("")
        lines.append(f"Tip: Unplug AC and run `{cmd} display` to map your screen's watts-vs-brightness curve.")

    ksweep = report.get("keyboard_sweep")
    if ksweep:
        lines.append("")
        lines.append(
            f"Keyboard backlight ({ksweep['device']}): off={ksweep['off']['watts_median']} W, "
            f"max={ksweep['max']['watts_median']} W (delta: {ksweep['delta_max_minus_off_w']} W)"
        )
    return "\n".join(lines)


def main() -> None:
    import sys
    parser = argparse.ArgumentParser(description="Measure display brightness curve and keyboard backlight watts.")
    parser.add_argument("--inspect", action="store_true", help="Instant read-only display/backlight inspection (no sweep)")
    parser.add_argument("--steps", default="15,35,60,85,100", help="Comma-separated brightness %% steps (default: 15,35,60,85,100)")
    parser.add_argument("--settle-secs", type=int, default=25)
    parser.add_argument("--sample-secs", type=int, default=35)
    parser.add_argument("--device", default="", help="Backlight sysfs device name (auto-detected if omitted)")
    parser.add_argument("--include-screen-off", action="store_true", help="Also measure a brief DPMS screen-off step")
    parser.add_argument("--keyboard", action="store_true", help="Also sweep keyboard backlight off vs max")
    parser.add_argument("--keyboard-only", action="store_true", help="Sweep keyboard backlight off vs max only (skip display curve)")
    parser.add_argument("--out", type=Path, default=None, help="Optionally write structured JSON report to this path")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args()

    try:
        backlights = discover_backlights()
        kbds = discover_keyboard_leds()
        inspect_info = {
            "backlights": backlights,
            "keyboard_backlights": kbds,
            "ambient_light_sensors": als_sensors(),
            "brightnessctl_available": bool(shutil.which("brightnessctl")),
        }
        report: dict = {"inspect": inspect_info, "brightness_sweep": None, "keyboard_sweep": None}

        if not args.inspect:
            if args.keyboard_only:
                if not kbds:
                    print("No keyboard backlight detected under /sys/class/leds (try --inspect).", file=sys.stderr)
                    raise SystemExit(1)
                report["keyboard_sweep"] = run_keyboard_sweep(
                    kbds[0], settle_secs=max(15, args.settle_secs - 5), sample_secs=args.sample_secs
                )
            else:
                target = next((b for b in backlights if b["device"] == args.device), None) if args.device else (backlights[0] if backlights else None)
                if target is None:
                    print("No internal backlight device found under /sys/class/backlight (try --inspect).", file=sys.stderr)
                    raise SystemExit(1)
                steps = [int(s.strip()) for s in args.steps.split(",") if s.strip()]
                report["brightness_sweep"] = run_brightness_sweep(
                    device=target["device"],
                    max_brightness=target["max_brightness"],
                    original_raw=target["brightness"],
                    steps=steps,
                    settle_secs=args.settle_secs,
                    sample_secs=args.sample_secs,
                    include_screen_off=args.include_screen_off,
                )
                if args.keyboard and kbds:
                    report["keyboard_sweep"] = run_keyboard_sweep(
                        kbds[0], settle_secs=max(15, args.settle_secs - 5), sample_secs=args.sample_secs
                    )

        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(report, indent=2) + "\n")
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(format_human(report))
    except KeyboardInterrupt:
        print("\nCanceled — original brightness restored.", file=sys.stderr)
        raise SystemExit(130)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
