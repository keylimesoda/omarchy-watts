#!/usr/bin/env python3
"""Hyprland Visual Budget & Omarchy Plugin Tax Auditor (zero-root, reversible).

Tests Hyprland visual effects (blur, animations, shadows, VFR) and third-party
Omarchy plugins one at a time on battery, always restoring the exact original
state on exit or interruption, and outputs a "Keep vs. Cut" scorecard.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import statistics
import subprocess
import threading
import time
from pathlib import Path

from battery import (
    battery_metadata,
    battery_watts_sample,
    check_background_quiet_preflight,
    discover_system_batteries,
    hours_gained,
    sample_battery_window_guarded,
    total_full_wh,
)
from platform_inventory import hyprland_set_option, hyprland_visual_options, temporary_measurement_guard


MOTION_EFFECTS = {"animations", "blur", "shadow", "dim_inactive"}


def _hypr_dispatch(lua_expr: str, legacy_args: list[str]) -> bool:
    if not shutil.which("hyprctl"):
        return False
    res = subprocess.run(["hyprctl", "eval", lua_expr], capture_output=True, text=True)
    out = (res.stdout or "") + (res.stderr or "")
    if res.returncode == 0 and "error" not in out.lower():
        return True
    res2 = subprocess.run(["hyprctl", "dispatch", *legacy_args], capture_output=True, text=True)
    return res2.returncode == 0


def _active_workspace() -> int | None:
    if not shutil.which("hyprctl"):
        return None
    try:
        out = subprocess.check_output(["hyprctl", "activeworkspace", "-j"], text=True, stderr=subprocess.DEVNULL, timeout=3)
        return int(json.loads(out)["id"])
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, json.JSONDecodeError):
        return None


def _all_workspace_ids() -> list[int]:
    if not shutil.which("hyprctl"):
        return []
    try:
        out = subprocess.check_output(["hyprctl", "workspaces", "-j"], text=True, stderr=subprocess.DEVNULL, timeout=3)
        return [int(w["id"]) for w in json.loads(out) if "id" in w]
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
        return []


def _clients_on_workspace(ws_id: int) -> int:
    if not shutil.which("hyprctl"):
        return 0
    try:
        out = subprocess.check_output(["hyprctl", "clients", "-j"], text=True, stderr=subprocess.DEVNULL, timeout=3)
        return sum(1 for c in json.loads(out) if (c.get("workspace") or {}).get("id") == ws_id)
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
        return 0


def _switch_workspace(ws_id: int) -> bool:
    return _hypr_dispatch(f'hl.dispatch(hl.dsp.focus({{workspace="{ws_id}"}}))', ["workspace", str(ws_id)])


def detect_stimulus_terminal() -> list[str] | None:
    """Return a command prefix to launch a zero-CPU static terminal window for compositor testing."""
    candidates = (
        ("foot", ["foot", "--title", "omarchy-watts-stimulus", "--", "sh", "-c", "sleep 600"]),
        ("alacritty", ["alacritty", "--title", "omarchy-watts-stimulus", "-e", "sh", "-c", "sleep 600"]),
        ("kitty", ["kitty", "--title", "omarchy-watts-stimulus", "sh", "-c", "sleep 600"]),
        ("ghostty", ["ghostty", "--title=omarchy-watts-stimulus", "-e", "sh", "-c", "sleep 600"]),
    )
    for binary, cmd in candidates:
        if shutil.which(binary):
            return cmd
    return None


class CompositorMotionStimulus:
    """Deterministic Hyprland window-motion stimulus on a temporary workspace.

    Spawns two idle (0% CPU) terminal windows on a fresh workspace and drives a
    steady swap/focus/resize cadence so animations, blur, shadow, and dim_inactive
    actually run their shaders identically across baseline and candidate phases.
    Always closes the test windows and restores the original workspace on exit.
    """

    def __init__(self, cadence_secs: float = 1.2) -> None:
        self.cadence_secs = cadence_secs
        self.original_ws: int | None = None
        self.test_ws: int | None = None
        self.procs: list[subprocess.Popen] = []
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.active = False
        self.description = "static"

    def _motion_loop(self) -> None:
        steps = (
            ('hl.dispatch(hl.dsp.window.swap({direction="r"}))', ["swapwindow", "r"]),
            ("hl.dispatch(hl.dsp.window.cycle_next())", ["cyclenext"]),
            ("hl.dispatch(hl.dsp.window.resize({x=80, y=0, relative=true}))", ["resizeactive", "80", "0"]),
            ("hl.dispatch(hl.dsp.window.resize({x=-80, y=0, relative=true}))", ["resizeactive", "-80", "0"]),
        )
        idx = 0
        while not self.stop_event.is_set():
            lua_expr, legacy = steps[idx % len(steps)]
            _hypr_dispatch(lua_expr, legacy)
            idx += 1
            self.stop_event.wait(self.cadence_secs)

    def __enter__(self) -> "CompositorMotionStimulus":
        term_cmd = detect_stimulus_terminal()
        orig = _active_workspace()
        if not term_cmd or orig is None:
            return self
        self.original_ws = orig
        existing = _all_workspace_ids()
        self.test_ws = max([10, orig, *existing]) + 1
        if not _switch_workspace(self.test_ws):
            self.test_ws = None
            return self
        try:
            for _ in range(2):
                self.procs.append(
                    subprocess.Popen(term_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                )
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and _clients_on_workspace(self.test_ws) < 2:
                time.sleep(0.15)
            self.active = _clients_on_workspace(self.test_ws) >= 1
            if self.active:
                self.description = f"window-motion (2 static {term_cmd[0]} windows, {self.cadence_secs:.1f}s swap/focus/resize cadence)"
                self.thread = threading.Thread(target=self._motion_loop, daemon=True)
                self.thread.start()
        except OSError:
            self._cleanup()
        return self

    def _cleanup(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=3.0)
            self.thread = None
        for p in self.procs:
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
        for p in self.procs:
            if p.poll() is None:
                try:
                    p.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    try:
                        p.kill()
                        p.wait(timeout=2.0)
                    except OSError:
                        pass
        self.procs.clear()
        if self.original_ws is not None and _active_workspace() != self.original_ws:
            _switch_workspace(self.original_ws)
        self.active = False

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self._cleanup()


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


def _sample_window(
    bats: list[Path],
    settle_secs: int,
    sample_secs: int,
    interval: float = 2.0,
    *,
    ignore_comms: tuple[str, ...] = (),
    label: str = "",
) -> dict:
    return sample_battery_window_guarded(
        bats,
        settle_secs,
        sample_secs,
        interval=interval,
        max_retries=1,
        ignore_comms=ignore_comms,
        label=label,
    )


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
        elif t.get("quality_clean") is False:
            savings = round(base - cand, 2)
            hrs = hours_gained(full_wh, base, cand)
            verdict = "inconclusive-noisy"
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
    use_stimulus: bool = True,
) -> tuple[list[dict], str]:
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
        return [], "static"

    motion_effects = [(n, s) for n, s in active_effects if n in MOTION_EFFECTS]
    static_effects = [(n, s) for n, s in active_effects if n not in MOTION_EFFECTS]

    total_secs = len(active_effects) * 3 * (settle_secs + sample_secs)
    stimulus_note = (
        "Automated window-motion stimulus on a temp workspace for animations/blur/shadow/dimming (restores automatically)."
        if (use_stimulus and motion_effects)
        else "Static mode (--no-stimulus): animations/blur may read ~0 W without window motion."
    )
    print(
        f"Hyprland Visual Budget A/B Test ({', '.join(n for n, _ in active_effects)})\n"
        f"  Plan: {len(active_effects)} effect(s) x A/B/A (~{total_secs // 60}m {total_secs % 60}s total)\n"
        f"  Mode: {stimulus_note}\n"
        f"  Press Ctrl+C anytime to stop, close test windows, and restore all Hyprland options immediately.",
        flush=True,
    )

    def handle_sig(_signum, _frame):
        raise KeyboardInterrupt()

    stimulus_desc = "static"
    prev_sigterm = signal.signal(signal.SIGTERM, handle_sig)
    try:
        idx = 0

        def run_group(group: list[tuple[str, dict]], mode_label: str, *, ignore_comms: tuple[str, ...] = ()) -> None:
            nonlocal idx
            for name, spec in group:
                idx += 1
                opt = spec["option"]
                orig_val = current.get(opt)

                print(f"[{idx}/{len(active_effects)} · {name}] Measuring baseline ({opt}={orig_val})...", flush=True)
                res_before = _sample_window(bats, settle_secs, sample_secs, ignore_comms=ignore_comms, label=f"{name}:baseline")
                base_before = res_before["watts_median"]
                res_cand: dict = {}
                cand_w = None
                try:
                    _hypr_set(opt, spec["test_value"])
                    print(f"[{idx}/{len(active_effects)} · {name}] Measuring candidate ({opt}={spec['test_value']})...", flush=True)
                    res_cand = _sample_window(bats, settle_secs, sample_secs, ignore_comms=ignore_comms, label=f"{name}:test")
                    cand_w = res_cand["watts_median"]
                finally:
                    _hypr_set(opt, orig_val)
                print(f"[{idx}/{len(active_effects)} · {name}] Restored {opt}={orig_val}. Verifying baseline...", flush=True)
                res_after = _sample_window(bats, settle_secs, sample_secs, ignore_comms=ignore_comms, label=f"{name}:verify")
                base_after = res_after["watts_median"]
                base_avg = (
                    round((base_before + base_after) / 2.0, 2)
                    if (base_before is not None and base_after is not None)
                    else base_before
                )
                drift = round(abs(base_after - base_before), 2) if (base_before is not None and base_after is not None) else 0.0
                reasons: list[str] = []
                for ph_name, ph_res in (("baseline", res_before), ("candidate", res_cand), ("verify", res_after)):
                    q = ph_res.get("quality") or {}
                    if not q.get("clean", True):
                        reasons.append(f"{ph_name}: {'; '.join(q.get('reasons') or ['noisy'])}")
                if drift >= 0.4:
                    reasons.append(f"Baseline drifted {drift:.2f} W between start and end")
                trials.append(
                    {
                        "name": name,
                        "option": opt,
                        "description": spec["meaning"],
                        "stimulus": mode_label,
                        "original_value": orig_val,
                        "tested_value": spec["test_value"],
                        "baseline_before_w": base_before,
                        "baseline_after_w": base_after,
                        "baseline_w": base_avg,
                        "candidate_w": cand_w,
                        "baseline_drift_w": drift,
                        "quality_clean": len(reasons) == 0,
                        "noise_reasons": reasons,
                    }
                )

        check_background_quiet_preflight()
        if motion_effects:
            if use_stimulus:
                with CompositorMotionStimulus() as stim:
                    stimulus_desc = stim.description if stim.active else "static"
                    run_group(motion_effects, stimulus_desc, ignore_comms=("foot", "hyprland"))
            else:
                run_group(motion_effects, "static")

        if static_effects:
            run_group(static_effects, "static")
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
    return trials, stimulus_desc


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
    check_background_quiet_preflight()
    trials: list[dict] = []
    for idx, plug in enumerate(plugins, 1):
        pid = plug["id"]
        print(f"[Plugin {idx}/{len(plugins)} · {pid}] Measuring baseline (enabled)...", flush=True)
        res_base = _sample_window(bats, settle_secs, sample_secs, label=f"{pid}:enabled")
        base_w = res_base["watts_median"]
        res_cand: dict = {}
        cand_w = None
        try:
            subprocess.run(["omarchy", "plugin", "disable", pid], check=False, stdout=subprocess.DEVNULL)
            print(f"[Plugin {idx}/{len(plugins)} · {pid}] Measuring disabled...", flush=True)
            res_cand = _sample_window(bats, settle_secs, sample_secs, label=f"{pid}:disabled")
            cand_w = res_cand["watts_median"]
        finally:
            subprocess.run(["omarchy", "plugin", "enable", pid], check=False, stdout=subprocess.DEVNULL)
        reasons: list[str] = []
        for ph_name, ph_res in (("enabled", res_base), ("disabled", res_cand)):
            q = ph_res.get("quality") or {}
            if not q.get("clean", True):
                reasons.append(f"{ph_name}: {'; '.join(q.get('reasons') or ['noisy'])}")
        trials.append(
            {
                "name": f"plugin:{pid}",
                "description": f"Disable Omarchy plugin '{pid}'",
                "baseline_w": base_w,
                "candidate_w": cand_w,
                "quality_clean": len(reasons) == 0,
                "noise_reasons": reasons,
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
        stim = report.get("stimulus")
        if stim and stim != "static":
            lines.append(f"Stimulus: {stim}  (active-motion savings, not static idle)")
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
    parser.add_argument("--no-stimulus", action="store_true", help="Measure on static desktop without automated window-motion stimulus")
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
        stimulus_desc = "static"
        if not args.inspect:
            with temporary_measurement_guard():
                effect_names = [e.strip() for e in args.effects.split(",") if e.strip()]
                if effect_names:
                    eff_trials, stimulus_desc = measure_effects(
                        effect_names,
                        settle_secs=args.settle_secs,
                        sample_secs=args.sample_secs,
                        use_stimulus=not args.no_stimulus,
                    )
                    trials.extend(eff_trials)
                if args.plugins:
                    trials.extend(measure_plugins(settle_secs=args.settle_secs, sample_secs=args.sample_secs))

        report = {
            "inspect": inspect_info,
            "stimulus": stimulus_desc,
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
