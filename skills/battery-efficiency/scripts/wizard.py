#!/usr/bin/env python3
"""Interactive TUI wizard composing the single-purpose omarchy-watts tools.

Uses `gum` when installed (matching Omarchy's native TUI style) and falls back
cleanly to standard terminal prompts. Every action delegates directly to one of
the standalone single-purpose scripts (doctor.py, tune.py, audit-display.py,
audit-themes.py, audit-visuals.py, audit-phases.py).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from battery import battery_metadata, battery_watts_sample, discover_system_batteries, hours_at_watts, total_full_wh
import doctor as doctor_mod
from platform_inventory import hyprland_set_option


SCRIPTS_DIR = Path(__file__).resolve().parent


def _has_gum(plain: bool) -> bool:
    return (not plain) and sys.stdin.isatty() and sys.stdout.isatty() and bool(shutil.which("gum"))


def _power_banner() -> tuple[str, bool]:
    """Return a concise one-line power orientation banner and whether battery is discharging."""
    bats = discover_system_batteries()
    if not bats:
        return "Power: No system battery detected (static checks & recipes only)", False
    st, watts = battery_watts_sample(bats)
    full_wh = total_full_wh(battery_metadata(bats))
    if st == "Discharging" and watts is not None:
        hrs = hours_at_watts(full_wh, watts)
        hrs_txt = f" (~{hrs:.1f} h on {full_wh} Wh)" if hrs is not None else ""
        return f"Power: On battery — {watts:.2f} W live{hrs_txt}", True
    return f"Power: {st or 'AC connected'} — static triage & fixes work now; unplug AC for live watt sweeps", False


def choose_one(prompt: str, options: list[tuple[str, str]], *, plain: bool = False) -> str | None:
    """Prompt user to pick one (key, label) option; returns key or None on cancel."""
    if _has_gum(plain):
        labels = [label for _, label in options]
        res = subprocess.run(["gum", "choose", "--header", prompt, *labels], text=True, stdout=subprocess.PIPE)
        if res.returncode != 0:
            return None
        picked = res.stdout.strip()
        for key, label in options:
            if label == picked:
                return key
        return None

    print(f"\n{prompt}")
    for i, (_key, label) in enumerate(options, 1):
        print(f"  {i}) {label}")
    try:
        raw = input(f"Select [1-{len(options)}, Enter to cancel]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not raw or raw == "0":
        return None
    try:
        idx = int(raw)
        if 1 <= idx <= len(options):
            return options[idx - 1][0]
    except ValueError:
        pass
    return None


def choose_many(prompt: str, options: list[tuple[str, str]], *, plain: bool = False) -> list[str]:
    """Prompt user to pick zero or more (key, label) options."""
    if not options:
        return []
    if _has_gum(plain):
        labels = [label for _, label in options]
        res = subprocess.run(
            ["gum", "choose", "--no-limit", "--header", prompt, *labels],
            text=True,
            stdout=subprocess.PIPE,
        )
        if res.returncode != 0:
            return []
        picked = {line.strip() for line in res.stdout.splitlines() if line.strip()}
        return [key for key, label in options if label in picked]

    print(f"\n{prompt}")
    for i, (_key, label) in enumerate(options, 1):
        print(f"  {i}) {label}")
    try:
        raw = input("Enter comma-separated numbers (or blank to cancel): ").strip()
    except (EOFError, KeyboardInterrupt):
        return []
    if not raw:
        return []
    selected: list[str] = []
    for part in raw.split(","):
        try:
            idx = int(part.strip())
            if 1 <= idx <= len(options):
                key = options[idx - 1][0]
                if key not in selected:
                    selected.append(key)
        except ValueError:
            pass
    return selected


def confirm(prompt: str, *, plain: bool = False) -> bool:
    if _has_gum(plain):
        return subprocess.run(["gum", "confirm", prompt]).returncode == 0
    try:
        ans = input(f"{prompt} [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return ans in ("y", "yes")


def run_tool(script_name: str, args: list[str]) -> int:
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name), *args]
    env = dict(os.environ, OMARCHY_WATTS_WIZARD="1")
    return subprocess.run(cmd, env=env).returncode


def _apply_brightness_pct(device: str, max_brightness: int, pct: int) -> bool:
    if not shutil.which("brightnessctl") or max_brightness <= 0:
        return False
    raw = max(1, round(max_brightness * max(1, min(100, int(pct))) / 100.0))
    res = subprocess.run(
        ["brightnessctl", "--quiet", "--device", device, "set", str(raw)],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.returncode == 0


def _apply_keyboard_level(device: str, level: int) -> bool:
    if not shutil.which("brightnessctl"):
        return False
    res = subprocess.run(
        ["brightnessctl", "--quiet", "--device", device, "set", str(max(0, int(level)))],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.returncode == 0


def build_display_post_actions(report: dict) -> list[tuple[str, str]]:
    """Build actionable post-sweep choices from an audit-display.py JSON report."""
    actions: list[tuple[str, str]] = []
    sweep = report.get("brightness_sweep")
    if isinstance(sweep, dict):
        curve = sweep.get("curve") or {}
        points = curve.get("points") or []
        rec_pct = curve.get("recommended_pct")
        if rec_pct is not None:
            pt = next((p for p in points if int(p.get("pct", -1)) == int(rec_pct)), None)
            meta = ""
            if pt and pt.get("watts_median") is not None:
                hrs = f" · ~{pt['est_hours']:.1f} h" if pt.get("est_hours") is not None else ""
                meta = f" (measured {pt['watts_median']:.2f} W{hrs})"
            actions.append((f"set_bright:{int(rec_pct)}", f"Set screen brightness to {int(rec_pct)}% now{meta}"))
        if points:
            actions.append(("pick_bright", "Choose another measured brightness level..."))

    ksweep = report.get("keyboard_sweep")
    if isinstance(ksweep, dict) and ksweep.get("device"):
        delta = ksweep.get("delta_max_minus_off_w")
        if (delta is not None and delta >= 0.2) or int(ksweep.get("original_level") or 0) > 0:
            delta_txt = f" (saves ~{delta:.2f} W vs max)" if delta is not None and delta > 0 else ""
            actions.append(("kbd_off", f"Turn keyboard backlight OFF now{delta_txt}"))

    if actions:
        actions.append(("keep", "Keep current brightness settings (← Back)"))
    return actions


def run_display_with_actions(tool_args: list[str], plain: bool) -> bool:
    """Run audit-display.py streaming progress, then offer to apply measured brightness/keyboard wins."""
    with tempfile.TemporaryDirectory(prefix="omarchy-watts-disp-") as tmp:
        out_path = Path(tmp) / "display.json"
        rc = run_tool("audit-display.py", [*tool_args, "--out", str(out_path)])
        if rc != 0 or not out_path.is_file():
            return True
        try:
            report = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError):
            return True

    actions = build_display_post_actions(report)
    if not actions:
        return True

    sweep = report.get("brightness_sweep") or {}
    ksweep = report.get("keyboard_sweep") or {}
    points = (sweep.get("curve") or {}).get("points") or []

    while True:
        picked = choose_one("Apply what we measured?", actions, plain=plain)
        if picked in (None, "keep"):
            return False
        if picked.startswith("set_bright:"):
            pct = int(picked.split(":", 1)[1])
            dev = sweep.get("device") or ""
            mx = int(sweep.get("max_brightness") or 0)
            if _apply_brightness_pct(dev, mx, pct):
                print(f"Set {dev} brightness to {pct}%.")
                actions = [a for a in actions if a[0] != picked]
            else:
                print(f"Could not set brightness on {dev}.")
        elif picked == "pick_bright":
            step_opts = []
            for p in points:
                pct = int(p["pct"])
                hrs = f" · ~{p['est_hours']:.1f} h" if p.get("est_hours") is not None else ""
                step_opts.append((str(pct), f"{pct}%  —  {p['watts_median']:.2f} W{hrs}"))
            step_opts.append(("back", "← Back"))
            chosen = choose_one("Pick screen brightness level to apply now:", step_opts, plain=plain)
            if chosen not in (None, "back"):
                dev = sweep.get("device") or ""
                mx = int(sweep.get("max_brightness") or 0)
                if _apply_brightness_pct(dev, mx, int(chosen)):
                    print(f"Set {dev} brightness to {chosen}%.")
                else:
                    print(f"Could not set brightness on {dev}.")
        elif picked == "kbd_off":
            dev = ksweep.get("device") or ""
            if _apply_keyboard_level(dev, 0):
                print(f"Turned keyboard backlight ({dev}) OFF.")
                actions = [a for a in actions if a[0] != "kbd_off"]
            else:
                print(f"Could not adjust keyboard backlight ({dev}).")
        if len(actions) <= 1:
            return False


def capture_tool_json(script_name: str, args: list[str]) -> dict | list | None:
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name), *args, "--json"]
    res = subprocess.run(cmd, text=True, capture_output=True)
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return None


def pause(plain: bool) -> None:
    if sys.stdin.isatty():
        try:
            input("\nPress Enter to continue...")
        except (EOFError, KeyboardInterrupt):
            pass


def build_doctor_next_actions(doc: dict) -> list[tuple[str, str]]:
    """Build directly executable next-step choices aligned 1-to-1 with doctor findings."""
    analysis = doc.get("analysis") or {}
    summary = analysis.get("summary") or {}
    findings = analysis.get("findings") or []
    finding_ids = {f.get("id") for f in findings if f.get("severity") != "PASS"}
    on_battery = bool(summary.get("on_battery"))
    recipes = summary.get("quick_win_recipes") or []

    actions: list[tuple[str, str]] = []
    if recipes:
        joined = ", ".join(recipes)
        actions.append(("apply_quick_wins", f"Apply Safe Quick Wins ({joined}) — preview & apply with auto-undo"))

    if "keyboard-backlight" in finding_ids and on_battery:
        actions.append(("kbd_sweep", "Keyboard Backlight Sweep — measure off vs. max (~1.5 min)"))

    if on_battery:
        if "display-brightness" in finding_ids:
            actions.append(("display_sweep", "Display Brightness Curve — brightness is high; find your knee (~5 min)"))
        else:
            actions.append(("display_sweep", "Display Brightness Curve — find your screen's knee (~5 min)"))

    if "omarchy-theme" in finding_ids:
        actions.append(("themes", "Omarchy Theme & OLED Auditor — rank themes & live A/B test"))

    if "deep-audit-recommended" in finding_ids and on_battery:
        actions.append(("phases", "Workspace A/B Isolation — separate visible rendering from idle (~3.5 min)"))

    if on_battery:
        actions.append(("visuals", "Hyprland Visual Budget & Plugin Tax — keep free eye candy"))

    actions.append(("share_card", "Share Hardware Card — print redacted Markdown baseline"))
    actions.append(("menu", "← Main Menu"))
    actions.append(("quit", "Quit"))
    return actions


def flow_doctor(plain: bool) -> str:
    """Run Battery Doctor and bridge directly into selectable, finding-matched next steps.

    Returns 'quit' if user chose Quit, otherwise 'menu'.
    """
    print("\nScanning hardware, policies, and battery (8s)...", flush=True)
    doc = capture_tool_json("doctor.py", ["--seconds", "8"])
    if not isinstance(doc, dict) or "analysis" not in doc:
        print("Could not run Battery Doctor.")
        pause(plain)
        return "menu"

    analysis = doc["analysis"]
    snap = doc.get("snapshot") or {}
    theme_report = doc.get("themes")
    print("")
    print(doctor_mod.format_human(analysis, in_wizard=True))

    actions = build_doctor_next_actions(doc)
    while True:
        picked = choose_one("Recommended next step (based on this scan):", actions, plain=plain)
        if picked in (None, "menu"):
            return "menu"
        if picked == "quit":
            return "quit"
        if picked == "apply_quick_wins":
            recipes = (analysis.get("summary") or {}).get("quick_win_recipes") or []
            if recipes:
                print("\n--- Dry-Run Plan ---")
                run_tool("tune.py", ["plan", *recipes])
                if confirm(f"Apply {len(recipes)} Quick Win(s) with automatic rollback tracking?", plain=plain):
                    run_tool("tune.py", ["apply", *recipes])
                    pause(plain)
                    return "menu"
            else:
                flow_quick_wins(plain, doc=doc)
                return "menu"
        elif picked == "kbd_sweep":
            if run_display_with_actions(["--keyboard-only"], plain):
                pause(plain)
        elif picked == "display_sweep":
            if run_display_with_actions([], plain):
                pause(plain)
        elif picked == "themes":
            if flow_themes(plain, bool((analysis.get("summary") or {}).get("on_battery"))):
                pause(plain)
        elif picked == "visuals":
            if flow_visuals(plain, bool((analysis.get("summary") or {}).get("on_battery"))):
                pause(plain)
        elif picked == "phases":
            out_dir = Path.home() / ".local/state/battery-audit/wizard-phases"
            run_tool(
                "audit-phases.py",
                ["--out", str(out_dir), "--active-secs", "45", "--empty-secs", "45", "--restored-secs", "45", "--settle-secs", "25"],
            )
            pause(plain)
        elif picked == "share_card":
            print("")
            print(doctor_mod.format_share_card(snap, analysis, theme_report))
            pause(plain)


def flow_quick_wins(plain: bool, doc: dict | None = None) -> bool:
    if doc is None:
        print("\nChecking which safe recipes apply to this laptop...", flush=True)
        doc = capture_tool_json("doctor.py", ["--seconds", "1"])

    recommended_ids: set[str] = set()
    healthy_ids: set[str] = set()
    impacts: dict[str, str] = {}
    h_opts: dict = {}
    if isinstance(doc, dict):
        analysis = doc.get("analysis") or {}
        recommended_ids = set((analysis.get("summary") or {}).get("quick_win_recipes") or [])
        for f in analysis.get("findings") or []:
            fid = f.get("id")
            if f.get("severity") == "PASS" and fid:
                healthy_ids.add(fid)
            if f.get("recipe") and f.get("est_impact"):
                impacts[f["recipe"]] = f["est_impact"]
        h_opts = ((doc.get("snapshot") or {}).get("platform_inventory") or {}).get("hyprland_options") or {}

    items = capture_tool_json("tune.py", ["list"])
    if not isinstance(items, list):
        print("Could not load recipes from tune.py.")
        return True

    # Filter out recipes already applied in ledger, already healthy on this machine,
    # or unsupported on this Hyprland version (e.g., misc:vfr on Hyprland 0.56+).
    actionable = []
    skipped_healthy = []
    for item in items:
        rid = item["id"]
        if item.get("applied"):
            continue
        if rid == "hyprland-vfr" and "misc:vfr" not in h_opts:
            continue
        if rid in healthy_ids and rid not in recommended_ids:
            skipped_healthy.append(rid)
            continue
        actionable.append(item)

    if not actionable:
        print("\nAll applicable Quick Win recipes are already configured or healthy on this laptop!")
        if skipped_healthy:
            print(f"Already healthy: {', '.join(skipped_healthy)}")
        print("Use 'Durability Status, Share Card & Rollback' to inspect or revert applied tweaks.")
        return True

    if not recommended_ids and skipped_healthy:
        print(f"\nNo urgent Quick Wins needed (already healthy: {', '.join(skipped_healthy)}).")

    def sort_key(item: dict) -> tuple[int, int, str]:
        rec_rank = 0 if item["id"] in recommended_ids else 1
        return (rec_rank, int(item.get("tier", 2)), item["id"])

    actionable.sort(key=sort_key)
    choices: list[tuple[str, str]] = []
    for i in actionable:
        rid = i["id"]
        if rid in recommended_ids:
            imp = f", est. {impacts[rid]}" if rid in impacts else ""
            tag = f"[RECOMMENDED{imp}]"
        elif int(i.get("tier", 1)) >= 2:
            tag = "[Opt-in / Advanced]"
        else:
            tag = "[Optional]"
        perm = "root" if i["requires_root"] else "user"
        choices.append((rid, f"{tag} {rid} ({perm}) — {i['summary']}"))

    picked = choose_many("Select recipes to preview & apply (Space to toggle, Enter to confirm, Esc to cancel):", choices, plain=plain)
    if not picked:
        return False

    print("\n--- Dry-Run Plan ---")
    run_tool("tune.py", ["plan", *picked])
    if confirm(f"Apply {len(picked)} recipe(s) with automatic rollback tracking?", plain=plain):
        run_tool("tune.py", ["apply", *picked])
        return True
    return False


def flow_display(plain: bool, on_battery: bool) -> bool:
    batt_note = "on battery" if on_battery else "requires unplugging AC"
    mode = choose_one(
        "Display Brightness & Keyboard Curve:",
        [
            ("inspect", "Instant read-only display, backlight & ambient light sensor check"),
            ("kbd_only", f"Keyboard backlight sweep only (~1.5 min, {batt_note})"),
            ("sweep", f"Display brightness power curve sweep (~5 min, {batt_note})"),
            ("sweep_kbd", f"Display brightness curve + keyboard backlight (~6.5 min, {batt_note})"),
            ("back", "← Back"),
        ],
        plain=plain,
    )
    if mode in (None, "back"):
        return False
    if mode == "inspect":
        run_tool("audit-display.py", ["--inspect"])
        return True
    if mode == "kbd_only":
        return run_display_with_actions(["--keyboard-only"], plain)
    if mode == "sweep":
        return run_display_with_actions([], plain)
    if mode == "sweep_kbd":
        return run_display_with_actions(["--keyboard"], plain)
    return True


def _apply_omarchy_theme(name: str) -> bool:
    if shutil.which("omarchy-theme-set"):
        return subprocess.run(["omarchy-theme-set", name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if shutil.which("omarchy"):
        return subprocess.run(["omarchy", "theme", "set", name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    return False


def build_theme_post_actions(report: dict, on_battery: bool) -> list[tuple[str, str]]:
    """Build actionable post-audit choices from an audit-themes.py JSON report."""
    actions: list[tuple[str, str]] = []
    lm = report.get("live_measurement")
    discovered = report.get("discovered") or {}
    recs = report.get("recommendations") or {}
    active = discovered.get("active_theme")
    panel_type = (recs.get("panel") or {}).get("panel_type", "unknown")
    top = recs.get("top_efficient_themes") or []

    if isinstance(lm, dict):
        delta = lm.get("delta_b_minus_a_w")
        hrs = lm.get("estimated_hours_change")
        theme_a = lm.get("theme_a")
        theme_b = lm.get("theme_b")
        if delta is not None and abs(delta) >= 0.15:
            winner = theme_b if delta < 0 else theme_a
            saved = abs(delta)
            hrs_txt = f" · +{abs(hrs):.1f} h" if hrs is not None else ""
            if winner and winner != active:
                actions.append((f"set_theme:{winner}", f"Switch Omarchy theme to '{winner}' now (saved ~{saved:.2f} W{hrs_txt})"))
    else:
        if top and active and top[0]["name"] != active and panel_type != "ips":
            best = top[0]
            if on_battery:
                actions.append(
                    (f"live_pair:{active}:{best['name']}", f"Live A/B test '{active}' vs '{best['name']}' (~3.5 min)")
                )
            actions.append(
                (f"set_theme:{best['name']}", f"Switch to most OLED-efficient theme '{best['name']}' now (OLED Idx {best['oled_power_index']})")
            )
        if on_battery and len(discovered.get("themes") or []) >= 2:
            actions.append(("pick_live_ab", "Pick any two themes for a live A/B battery test (~3.5 min)..."))

    if actions:
        actions.append(("keep", f"Keep current theme ({active or 'unchanged'}) (← Back)"))
    return actions


def build_visuals_post_actions(report: dict) -> list[tuple[str, str]]:
    """Build actionable post-sweep choices from an audit-visuals.py JSON report."""
    actions: list[tuple[str, str]] = []
    scorecard = report.get("scorecard") or []
    trials_by_name = {t["name"]: t for t in (report.get("trials") or []) if t.get("name")}
    for row in scorecard:
        if row.get("verdict") not in ("high-savings", "moderate-savings"):
            continue
        name = row["name"]
        saved = row.get("savings_w")
        hrs = row.get("est_hours_gained")
        meta = f" (saved ~{saved:.2f} W" + (f" · +{hrs:.1f} h" if hrs is not None else "") + ")" if saved is not None else ""
        if name.startswith("plugin:"):
            pid = name.split(":", 1)[1]
            actions.append((f"disable_plugin:{pid}", f"Disable Omarchy plugin '{pid}' now{meta}"))
        else:
            trial = trials_by_name.get(name) or {}
            opt = trial.get("option")
            test_val = trial.get("tested_value")
            if opt is not None and test_val is not None:
                actions.append((f"set_hypr:{opt}:{json.dumps(test_val)}", f"Apply '{name}' ({opt}={test_val}) for this session{meta}"))
    if actions:
        actions.append(("keep", "Keep all current effects/plugins (← Back)"))
    return actions


def flow_themes(plain: bool, on_battery: bool) -> bool:
    with tempfile.TemporaryDirectory(prefix="omarchy-watts-themes-") as tmp:
        out_path = Path(tmp) / "themes.json"
        rc = run_tool("audit-themes.py", ["--out", str(out_path)])
        if rc != 0 or not out_path.is_file():
            return True
        try:
            report = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError):
            return True

    actions = build_theme_post_actions(report, on_battery)
    if not actions:
        if not on_battery:
            print("\n(Tip: unplug AC to unlock live reversible A/B theme watt comparisons.)")
        return True

    themes = (report.get("discovered") or {}).get("themes") or []
    while True:
        picked = choose_one("What would you like to do with these themes?", actions, plain=plain)
        if picked in (None, "keep"):
            return False
        if picked.startswith("set_theme:"):
            target = picked.split(":", 1)[1]
            if _apply_omarchy_theme(target):
                print(f"Switched Omarchy theme to '{target}'.")
                return False
            print(f"Could not switch Omarchy theme to '{target}'.")
            return True
        if picked.startswith("live_pair:"):
            _, a, b = picked.split(":", 2)
            return _run_live_theme_ab(a, b, plain)
        if picked == "pick_live_ab":
            opts = [(t["name"], f"{t['name']} (OLED index {t['oled_power_index']}, {t['tier']})") for t in themes]
            a = choose_one("Pick Theme A (baseline):", [*opts, ("back", "← Cancel")], plain=plain)
            if a in (None, "back"):
                continue
            b = choose_one("Pick Theme B (candidate):", [*[o for o in opts if o[0] != a], ("back", "← Cancel")], plain=plain)
            if b in (None, "back"):
                continue
            return _run_live_theme_ab(a, b, plain)


def _run_live_theme_ab(theme_a: str, theme_b: str, plain: bool) -> bool:
    with tempfile.TemporaryDirectory(prefix="omarchy-watts-theme-ab-") as tmp:
        out_path = Path(tmp) / "theme_ab.json"
        rc = run_tool("audit-themes.py", ["--measure-live", theme_a, theme_b, "--out", str(out_path)])
        if rc != 0 or not out_path.is_file():
            return True
        try:
            report = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError):
            return True

    actions = build_theme_post_actions(report, on_battery=True)
    if not actions:
        return True
    picked = choose_one("Apply what we measured?", actions, plain=plain)
    if picked and picked.startswith("set_theme:"):
        target = picked.split(":", 1)[1]
        if _apply_omarchy_theme(target):
            print(f"Switched Omarchy theme to '{target}'.")
            return False
        print(f"Could not switch Omarchy theme to '{target}'.")
        return True
    return False


def _run_visuals_with_actions(tool_args: list[str], plain: bool) -> bool:
    with tempfile.TemporaryDirectory(prefix="omarchy-watts-vis-") as tmp:
        out_path = Path(tmp) / "visuals.json"
        rc = run_tool("audit-visuals.py", [*tool_args, "--out", str(out_path)])
        if rc != 0 or not out_path.is_file():
            return True
        try:
            report = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError):
            return True

    actions = build_visuals_post_actions(report)
    if not actions:
        return True

    while True:
        picked = choose_one("Apply measured visual/plugin savings?", actions, plain=plain)
        if picked in (None, "keep"):
            return False
        if picked.startswith("disable_plugin:"):
            pid = picked.split(":", 1)[1]
            res = subprocess.run(["omarchy", "plugin", "disable", pid], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            if res.returncode == 0:
                print(f"Disabled Omarchy plugin '{pid}' (re-enable anytime: omarchy plugin enable {pid}).")
                actions = [a for a in actions if a[0] != picked]
            else:
                print(f"Could not disable plugin '{pid}': {res.stderr.strip()}")
        elif picked.startswith("set_hypr:"):
            _, rest = picked.split(":", 1)
            opt, raw_val = rest.rsplit(":", 1)
            val = json.loads(raw_val)
            if hyprland_set_option(opt, val):
                print(f"Applied {opt}={val} for this Hyprland session (persisting requires ~/.config/hypr/looknfeel.lua).")
                actions = [a for a in actions if a[0] != picked]
            else:
                print(f"Could not apply {opt}={val}.")
        if len(actions) <= 1:
            return False


def flow_visuals(plain: bool, on_battery: bool) -> bool:
    batt_note = "on battery" if on_battery else "requires unplugging AC"
    mode = choose_one(
        "Hyprland Visual Budget & Plugin Tax:",
        [
            ("inspect", "Instant read-only Hyprland visual options & Omarchy plugins"),
            ("animations", f"Quick single-effect test: animations with automated window motion (~3.5 min, {batt_note})"),
            ("effects", f"Full active Hyprland effects sweep with automated window motion (~7-10 min, {batt_note})"),
            ("plugins", f"Measure third-party Omarchy plugins one at a time ({batt_note})"),
            ("back", "← Back"),
        ],
        plain=plain,
    )
    if mode in (None, "back"):
        return False
    if mode == "inspect":
        run_tool("audit-visuals.py", ["--inspect"])
        return True
    if mode == "animations":
        return _run_visuals_with_actions(["--effects", "animations"], plain)
    if mode == "effects":
        return _run_visuals_with_actions([], plain)
    if mode == "plugins":
        return _run_visuals_with_actions(["--effects", "", "--plugins"], plain)
    return True


def flow_status_rollback(plain: bool) -> bool:
    action = choose_one(
        "Durability Status, Share Card & Rollback:",
        [
            ("status", "Check durability of applied tweaks (tune status)"),
            ("share", "Share Hardware Card (redacted Markdown baseline)"),
            ("revert_one", "Revert a specific applied tweak"),
            ("revert_all", "Revert ALL tweaks tracked by omarchy-watts"),
            ("back", "← Back"),
        ],
        plain=plain,
    )
    if action in (None, "back"):
        return False
    if action == "status":
        run_tool("tune.py", ["status"])
        return True
    if action == "share":
        run_tool("doctor.py", ["--seconds", "5", "--share"])
        return True
    if action == "revert_one":
        st = capture_tool_json("tune.py", ["status"])
        applied = (st or {}).get("applied") if isinstance(st, dict) else []
        if not applied:
            print("No applied recipes in ledger.")
            return True
        rid = choose_one("Select recipe to revert:", [*[(r["id"], r["id"]) for r in applied], ("back", "← Back")], plain=plain)
        if rid not in (None, "back") and confirm(f"Revert '{rid}'?", plain=plain):
            run_tool("tune.py", ["revert", rid])
            return True
        return False
    if action == "revert_all":
        if confirm("Revert ALL omarchy-watts recipes back to their recorded pre-change state?", plain=plain):
            run_tool("tune.py", ["revert", "--all"])
            return True
        return False
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Interactive Omarchy battery optimization wizard.")
    parser.add_argument("--plain", action="store_true", help="Force plain terminal prompts even if gum is installed")
    args = parser.parse_args()

    print("Watts for Omarchy — Composable Battery Optimization Wizard")
    print("=" * 64)

    try:
        while True:
            banner, on_battery = _power_banner()
            print(f"\n{banner}")
            choice = choose_one(
                "Main Menu (arrows + Enter; Esc to quit):",
                [
                    ("doctor", "Quick Triage — 8-second health & efficiency scan"),
                    ("tune", "Apply Safe Quick Wins — tailored fixes with auto-undo"),
                    ("display", "Display Brightness & Keyboard Curve — find your screen's knee"),
                    ("themes", "Omarchy Theme & OLED Auditor — rank themes & optional live A/B"),
                    ("visuals", "Hyprland Visual Budget & Plugin Tax — keep free eye candy"),
                    ("phases", "Workspace A/B Isolation — separate visible rendering from idle (~3.5 min)"),
                    ("manage", "Durability Status, Share Card & Rollback"),
                    ("quit", "Quit"),
                ],
                plain=args.plain,
            )
            if choice in (None, "quit"):
                print("\nDone. Watch the Watts widget on a quiet desktop to observe your idle floor.")
                return

            if choice == "doctor":
                if flow_doctor(args.plain) == "quit":
                    print("\nDone. Watch the Watts widget on a quiet desktop to observe your idle floor.")
                    return
                continue

            ran = False
            if choice == "tune":
                ran = flow_quick_wins(args.plain)
            elif choice == "themes":
                ran = flow_themes(args.plain, on_battery)
            elif choice == "display":
                ran = flow_display(args.plain, on_battery)
            elif choice == "visuals":
                ran = flow_visuals(args.plain, on_battery)
            elif choice == "phases":
                if not on_battery:
                    print("\nPlease unplug AC power before running workspace A/B wattage isolation.")
                else:
                    out_dir = Path.home() / ".local/state/battery-audit/wizard-phases"
                    run_tool(
                        "audit-phases.py",
                        ["--out", str(out_dir), "--active-secs", "45", "--empty-secs", "45", "--restored-secs", "45", "--settle-secs", "25"],
                    )
                ran = True
            elif choice == "manage":
                ran = flow_status_rollback(args.plain)

            if ran:
                pause(args.plain)
    except KeyboardInterrupt:
        print("\nExiting wizard.")


if __name__ == "__main__":
    main()
