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
import shutil
import subprocess
import sys
from pathlib import Path

from battery import battery_metadata, battery_watts_sample, discover_system_batteries, hours_at_watts, total_full_wh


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
    print("  0) Back / Quit")
    try:
        raw = input("Select [0-{}]: ".format(len(options))).strip()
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
    return subprocess.run(cmd).returncode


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
            input("\nPress Enter to return to menu...")
        except (EOFError, KeyboardInterrupt):
            pass


def flow_quick_wins(plain: bool) -> None:
    print("\nChecking which safe recipes apply to this laptop...")
    doc = capture_tool_json("doctor.py", ["--seconds", "1"])
    recommended_ids: set[str] = set()
    impacts: dict[str, str] = {}
    if isinstance(doc, dict):
        analysis = doc.get("analysis") or {}
        recommended_ids = set((analysis.get("summary") or {}).get("quick_win_recipes") or [])
        for f in analysis.get("findings") or []:
            if f.get("recipe") and f.get("est_impact"):
                impacts[f["recipe"]] = f["est_impact"]

    items = capture_tool_json("tune.py", ["list"])
    if not isinstance(items, list):
        print("Could not load recipes from tune.py.")
        return
    unapplied = [i for i in items if not i.get("applied")]
    if not unapplied:
        print("All built-in reversible recipes are already applied! Use 'Status & Rollback' to inspect or revert.")
        return

    # Sort recommended items for THIS machine first, then Tier 1 optional, then Tier 2 advanced.
    def sort_key(item: dict) -> tuple[int, int, str]:
        rec_rank = 0 if item["id"] in recommended_ids else 1
        return (rec_rank, int(item.get("tier", 2)), item["id"])

    unapplied.sort(key=sort_key)
    choices: list[tuple[str, str]] = []
    for i in unapplied:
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

    picked = choose_many("Select recipes to preview & apply (all changes have automatic undo):", choices, plain=plain)
    if not picked:
        return

    print("\n--- Dry-Run Plan ---")
    run_tool("tune.py", ["plan", *picked])
    if confirm(f"Apply {len(picked)} recipe(s) with automatic rollback tracking?", plain=plain):
        run_tool("tune.py", ["apply", *picked])


def flow_display(plain: bool, on_battery: bool) -> None:
    batt_note = "on battery" if on_battery else "requires unplugging AC"
    mode = choose_one(
        "Display & Backlight Profiler:",
        [
            ("inspect", "Instant read-only display, backlight & ambient light sensor check"),
            ("sweep", f"Brightness power curve sweep (~5 min, {batt_note})"),
            ("sweep_kbd", f"Brightness curve + keyboard backlight sweep (~6.5 min, {batt_note})"),
        ],
        plain=plain,
    )
    if mode == "inspect":
        run_tool("audit-display.py", ["--inspect"])
    elif mode == "sweep":
        run_tool("audit-display.py", [])
    elif mode == "sweep_kbd":
        run_tool("audit-display.py", ["--keyboard"])


def flow_themes(plain: bool, on_battery: bool) -> None:
    run_tool("audit-themes.py", [])
    if not on_battery:
        print("\n(Tip: unplug AC to unlock live reversible A/B theme watt comparisons.)")
        return
    if confirm("Run a live reversible A/B battery test (~3.5 min) comparing two installed Omarchy themes?", plain=plain):
        data = capture_tool_json("audit-themes.py", [])
        themes = ((data or {}).get("discovered") or {}).get("themes") if isinstance(data, dict) else []
        if not themes or len(themes) < 2:
            print("Need at least two installed Omarchy themes with colors.toml to run a live A/B test.")
            return
        opts = [(t["name"], f"{t['name']} (OLED index {t['oled_power_index']}, {t['tier']})") for t in themes]
        a = choose_one("Pick Theme A (baseline):", opts, plain=plain)
        b = choose_one("Pick Theme B (candidate):", [o for o in opts if o[0] != a], plain=plain) if a else None
        if a and b:
            run_tool("audit-themes.py", ["--measure-live", a, b])


def flow_visuals(plain: bool, on_battery: bool) -> None:
    batt_note = "on battery" if on_battery else "requires unplugging AC"
    mode = choose_one(
        "Hyprland Visual Budget & Plugin Tax:",
        [
            ("inspect", "Instant read-only Hyprland visual options & Omarchy plugins"),
            ("blur", f"Quick single-effect test: window blur only (~3.5 min, {batt_note})"),
            ("effects", f"Full Hyprland effects sweep: blur, animations, shadows, VFR (~10-14 min, {batt_note})"),
            ("plugins", f"Measure third-party Omarchy plugins one at a time ({batt_note})"),
        ],
        plain=plain,
    )
    if mode == "inspect":
        run_tool("audit-visuals.py", ["--inspect"])
    elif mode == "blur":
        run_tool("audit-visuals.py", ["--effects", "blur"])
    elif mode == "effects":
        run_tool("audit-visuals.py", [])
    elif mode == "plugins":
        run_tool("audit-visuals.py", ["--effects", "", "--plugins"])


def flow_status_rollback(plain: bool) -> None:
    action = choose_one(
        "Status, Share Card & Rollback:",
        [
            ("status", "Check durability of applied tweaks (tune status)"),
            ("share", "Generate redacted Markdown Hardware Efficiency Card (doctor --share)"),
            ("revert_one", "Revert a specific applied tweak"),
            ("revert_all", "Revert ALL tweaks tracked by omarchy-watts"),
        ],
        plain=plain,
    )
    if action == "status":
        run_tool("tune.py", ["status"])
    elif action == "share":
        run_tool("doctor.py", ["--seconds", "5", "--share"])
    elif action == "revert_one":
        st = capture_tool_json("tune.py", ["status"])
        applied = (st or {}).get("applied") if isinstance(st, dict) else []
        if not applied:
            print("No applied recipes in ledger.")
            return
        rid = choose_one("Select recipe to revert:", [(r["id"], r["id"]) for r in applied], plain=plain)
        if rid and confirm(f"Revert '{rid}'?", plain=plain):
            run_tool("tune.py", ["revert", rid])
    elif action == "revert_all":
        if confirm("Revert ALL omarchy-watts recipes back to their recorded pre-change state?", plain=plain):
            run_tool("tune.py", ["revert", "--all"])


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
                "What would you like to do?",
                [
                    ("doctor", "1. Quick Triage — 8-second health & efficiency scan"),
                    ("tune", "2. Apply Safe Quick Wins — tailored for this laptop (auto-undo)"),
                    ("themes", "3. Omarchy Theme & OLED Auditor — rank themes & optional live A/B"),
                    ("display", "4. Display Brightness & Keyboard Curve — find your screen's knee"),
                    ("visuals", "5. Hyprland Visual Budget & Plugin Tax — keep free eye candy"),
                    ("phases", "6. Workspace A/B Isolation — separate visible rendering from idle (~3.5 min)"),
                    ("manage", "7. Durability Status, Share Card & Rollback"),
                ],
                plain=args.plain,
            )
            if choice is None:
                print("\nDone. Watch the Watts widget on a quiet desktop to observe your idle floor.")
                return

            if choice == "doctor":
                run_tool("doctor.py", ["--seconds", "8"])
            elif choice == "tune":
                flow_quick_wins(args.plain)
            elif choice == "themes":
                flow_themes(args.plain, on_battery)
            elif choice == "display":
                flow_display(args.plain, on_battery)
            elif choice == "visuals":
                flow_visuals(args.plain, on_battery)
            elif choice == "phases":
                if not on_battery:
                    print("\nPlease unplug AC power before running workspace A/B wattage isolation.")
                else:
                    out_dir = Path.home() / ".local/state/battery-audit/wizard-phases"
                    run_tool(
                        "audit-phases.py",
                        ["--out", str(out_dir), "--active-secs", "45", "--empty-secs", "45", "--restored-secs", "45", "--settle-secs", "25"],
                    )
            elif choice == "manage":
                flow_status_rollback(args.plain)
            pause(args.plain)
    except KeyboardInterrupt:
        print("\nExiting wizard.")


if __name__ == "__main__":
    main()
