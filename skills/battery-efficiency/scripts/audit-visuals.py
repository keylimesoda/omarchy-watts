#!/usr/bin/env python3
"""Hyprland Visual Budget & Omarchy Plugin Tax Auditor (zero-root, reversible).

Tests Hyprland visual effects (blur, animations, shadows, VFR) and third-party
Omarchy plugins one at a time on battery, always restoring the exact original
state on exit or interruption, and outputs a "Keep vs. Cut" scorecard.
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

from battery import battery_metadata, battery_watts_sample, discover_system_batteries, hours_gained, total_full_wh
from platform_inventory import hyprland_set_option, hyprland_visual_options


EFFECT_CATALOG = {
    "blur": {
        "option": "decoration:blur:enabled",
        "test_value": False,
        "meaning": "Disable window transparency blur",
        "expected_when_active": True,
    },
    "animations": {
        "option": "animations:enabled",
        "test_value": False,
        "meaning": "Disable Hyprland window/workspace animations",
        "expected_when_active": True,
    },
    "shadow": {
        "option": "decoration:shadow:enabled",
        "test_value": False,
        "meaning": "Disable window drop shadows",
        "expected_when_active": True,
    },
    "dim_inactive": {
        "option": "decoration:dim_inactive",
        "test_value": False,
        "meaning": "Disable inactive window dimming",
        "expected_when_active": True,
    },
    "vfr": {
        "option": "misc:vfr",
        "test_value": True,
        "meaning": "Enable Variable Frame Rate (stop redrawing static frames)",
        "expected_when_active": False,
    },
}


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
    }


def _hypr_set(option: str, value: bool | int | str) -> bool:
    return hyprland_set_option(option, value)


def _list_enabled_user_plugins() -> list[dict]:
    if not shutil.which("omarchy"):
        return []
    try:
        out = subprocess.check_output(["omarchy", "plugin", "list", "--json"], text=True, stderr=subprocess.DEVNULL, timeout=5)
        items = json.loads(out)
        return [
            {"id": p.get("id"), "kinds": p.get("kinds", [])}
            for p in items
            if p.get("enabled") and not p.get("firstParty") and p.get("id")
        ]
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []


def summarize_visual_budget(trials: list[dict], full_wh: float | None = None) -> list[dict]:
    """Classify each measured A/B trial into keep / consider-on-battery / high-cost."""
    summary: list[dict] = []
    for t in trials:
        base = t.get("baseline_w")
        cand = t.get("candidate_w")
        if base is None or cand is None:
            savings = None
            verdict = "inconclusive"
            hrs = None
        else:
            savings = round(base - cand, 2)
            hrs = hours_gained(full_wh, base, cand)
            if savings >= 0.6:
                verdict = "high-savings"
            elif savings >= 0.2:
                verdict = "moderate-savings"
            else:
                verdict = "keep-as-is"
        summary.append(
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "baseline_w": base,
                "candidate_w": cand,
                "savings_w": savings,
                "est_hours_gained": hrs,
                "verdict": verdict,
            }
        )
    summary.sort(key=lambda r: -(r["savings_w"] if r["savings_w"] is not None else -999.0))
    return summary


def measure_effects(
    effect_names: list[str],
    settle_secs: int = 25,
    sample_secs: int = 45,
) -> list[dict]:
    if not shutil.which("hyprctl"):
        raise RuntimeError("hyprctl is required to test Hyprland visual effects.")
    bats = discover_system_batteries()
    st, w = battery_watts_sample(bats)
    if st != "Discharging" or w is None:
        raise RuntimeError(f"Battery must be discharging to measure visual budget (current state: {st}).")

    current = hyprland_visual_options()
    trials: list[dict] = []

    active_effects = [
        (name, EFFECT_CATALOG[name])
        for name in effect_names
        if name in EFFECT_CATALOG
        and current.get(EFFECT_CATALOG[name]["option"]) is not None
        and bool(current[EFFECT_CATALOG[name]["option"]]) == bool(EFFECT_CATALOG[name]["expected_when_active"])
    ]
    if not active_effects:
        print("None of the requested Hyprland effects are currently active/testable.", flush=True)
        return []

    total_secs = len(active_effects) * 3 * (settle_secs + sample_secs)
    print(
        f"Hyprland Visual Budget A/B Test ({', '.join(n for n, _ in active_effects)})\n"
        f"  Plan: {len(active_effects)} effect(s) x A/B/A (~{total_secs // 60}m {total_secs % 60}s total)\n"
        f"  Tip: Keep consistent light scrolling/motion if testing blur/animations; static idle hides GPU cost.\n"
        f"       Press Ctrl+C anytime to stop and restore all Hyprland options immediately.",
        flush=True,
    )

    def handle_sig(_signum, _frame):
        raise KeyboardInterrupt()

    prev_sigterm = signal.signal(signal.SIGTERM, handle_sig)
    try:
        for idx, (name, spec) in enumerate(active_effects, 1):
            opt = spec["option"]
            orig_val = current.get(opt)

            print(f"[{idx}/{len(active_effects)} · {name}] Measuring baseline ({opt}={orig_val})...", flush=True)
            base_before = _sample_window(bats, settle_secs, sample_secs)["watts_median"]
            cand_w = None
            try:
                _hypr_set(opt, spec["test_value"])
                print(f"[{idx}/{len(active_effects)} · {name}] Measuring candidate ({opt}={spec['test_value']})...", flush=True)
                cand_w = _sample_window(bats, settle_secs, sample_secs)["watts_median"]
            finally:
                _hypr_set(opt, orig_val)
            print(f"[{idx}/{len(active_effects)} · {name}] Restored {opt}={orig_val}. Verifying baseline...", flush=True)
            base_after = _sample_window(bats, settle_secs, sample_secs)["watts_median"]
            base_avg = (
                round((base_before + base_after) / 2.0, 2)
                if (base_before is not None and base_after is not None)
                else base_before
            )
            trials.append(
                {
                    "name": name,
                    "option": opt,
                    "description": spec["meaning"],
                    "original_value": orig_val,
                    "tested_value": spec["test_value"],
                    "baseline_before_w": base_before,
                    "baseline_after_w": base_after,
                    "baseline_w": base_avg,
                    "candidate_w": cand_w,
                }
            )
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
    return trials


def measure_plugins(settle_secs: int = 25, sample_secs: int = 45) -> list[dict]:
    if not shutil.which("omarchy"):
        raise RuntimeError("omarchy CLI is required to test Omarchy plugins.")
    bats = discover_system_batteries()
    st, w = battery_watts_sample(bats)
    if st != "Discharging" or w is None:
        raise RuntimeError(f"Battery must be discharging to measure plugin tax (current state: {st}).")

    plugins = _list_enabled_user_plugins()
    if not plugins:
        print("No enabled third-party Omarchy plugins found to test.", flush=True)
        return []
    total_secs = len(plugins) * 2 * (settle_secs + sample_secs)
    print(
        f"Omarchy Plugin Tax Test ({len(plugins)} plugin(s), ~{total_secs // 60}m {total_secs % 60}s total)\n"
        f"  Tip: Leave desktop quiet; each plugin is disabled briefly and re-enabled automatically.",
        flush=True,
    )
    trials: list[dict] = []
    for idx, plug in enumerate(plugins, 1):
        pid = plug["id"]
        print(f"[Plugin {idx}/{len(plugins)} · {pid}] Measuring baseline (enabled)...", flush=True)
        base_w = _sample_window(bats, settle_secs, sample_secs)["watts_median"]
        cand_w = None
        try:
            subprocess.run(["omarchy", "plugin", "disable", pid], check=False, stdout=subprocess.DEVNULL)
            print(f"[Plugin {idx}/{len(plugins)} · {pid}] Measuring disabled...", flush=True)
            cand_w = _sample_window(bats, settle_secs, sample_secs)["watts_median"]
        finally:
            subprocess.run(["omarchy", "plugin", "enable", pid], check=False, stdout=subprocess.DEVNULL)
        trials.append(
            {
                "name": f"plugin:{pid}",
                "description": f"Disable Omarchy plugin '{pid}'",
                "baseline_w": base_w,
                "candidate_w": cand_w,
            }
        )
    return trials


def format_human(report: dict) -> str:
    import os
    cmd = os.environ.get("OMARCHY_WATTS_CMD") or "omarchy-watts-tune"
    lines = ["Hyprland Visual Budget & Omarchy Plugins", "=" * 72]
    opts = report["inspect"].get("hyprland_options", {})
    if opts:
        lines.append("Current Hyprland options:")
        for k, v in opts.items():
            lines.append(f"  {k:<30} = {v}")
    else:
        lines.append("Hyprland options: hyprctl unavailable or not in a Hyprland session.")

    plugins = report["inspect"].get("enabled_user_plugins", [])
    if plugins:
        lines.append("Enabled third-party Omarchy plugins:")
        for p in plugins:
            lines.append(f"  - {p['id']} ({', '.join(p.get('kinds', []))})")

    scorecard = report.get("scorecard") or []
    if scorecard:
        lines.append("")
        lines.append(f"{'Item':<24} {'Base W':>7} {'Test W':>7} {'Saved':>7} {'+Hours':>7}  Verdict")
        lines.append("-" * 72)
        for r in scorecard:
            bw = f"{r['baseline_w']:.2f}" if r["baseline_w"] is not None else "—"
            cw = f"{r['candidate_w']:.2f}" if r["candidate_w"] is not None else "—"
            sw = f"{r['savings_w']:+.2f}W" if r["savings_w"] is not None else "—"
            hr = f"{r['est_hours_gained']:+.1f}h" if r["est_hours_gained"] is not None else "—"
            lines.append(f"{r['name']:<24} {bw:>7} {cw:>7} {sw:>7} {hr:>7}  {r['verdict']}")
        lines.append("")
        lines.append("Tip: Keep 'keep-as-is' effects (practically free); trim only 'high-savings' items.")
    elif opts and os.environ.get("OMARCHY_WATTS_WIZARD") != "1":
        lines.append("")
        lines.append(f"Tip: Unplug AC and test a single effect fast with `{cmd} visuals --effects blur`.")
    return "\n".join(lines)


def main() -> None:
    import sys
    parser = argparse.ArgumentParser(description="Measure Hyprland visual effects and Omarchy plugin watt tax.")
    parser.add_argument("--inspect", action="store_true", help="Instant read-only inspection (no A/B trials)")
    parser.add_argument("--effects", default="blur,animations,shadow,dim_inactive,vfr",
                        help="Comma-separated Hyprland effects to test (default: blur,animations,shadow,dim_inactive,vfr)")
    parser.add_argument("--plugins", action="store_true", help="Also A/B test enabled third-party Omarchy plugins")
    parser.add_argument("--settle-secs", type=int, default=25)
    parser.add_argument("--sample-secs", type=int, default=45)
    parser.add_argument("--out", type=Path, default=None, help="Optionally write structured JSON report to this path")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args()

    try:
        bats = discover_system_batteries()
        full_wh = total_full_wh(battery_metadata(bats))
        inspect_info = {
            "hyprland_options": hyprland_visual_options(),
            "enabled_user_plugins": _list_enabled_user_plugins(),
        }
        trials: list[dict] = []
        stay_awake_activated = False
        if not args.inspect:
            state_file = Path.home() / ".local/state/omarchy/indicators/stay-awake"
            if shutil.which("omarchy-toggle-idle") and not state_file.exists():
                res = subprocess.run(["omarchy-toggle-idle", "stay-awake"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                stay_awake_activated = res.returncode == 0
            try:
                effect_names = [e.strip() for e in args.effects.split(",") if e.strip()]
                if effect_names:
                    trials.extend(measure_effects(effect_names, settle_secs=args.settle_secs, sample_secs=args.sample_secs))
                if args.plugins:
                    trials.extend(measure_plugins(settle_secs=args.settle_secs, sample_secs=args.sample_secs))
            finally:
                if stay_awake_activated and shutil.which("omarchy-toggle-idle"):
                    subprocess.run(["omarchy-toggle-idle", "allow-idle"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        report = {
            "inspect": inspect_info,
            "trials": trials,
            "scorecard": summarize_visual_budget(trials, full_wh=full_wh) if trials else [],
        }
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(report, indent=2) + "\n")
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(format_human(report))
    except KeyboardInterrupt:
        print("\nCanceled — original Hyprland options and plugins restored.", file=sys.stderr)
        raise SystemExit(130)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
