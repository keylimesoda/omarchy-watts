#!/usr/bin/env python3
"""Guided, plain-English battery optimization walkthrough for Omarchy.

Designed around progressive disclosure and human mental models:
  1. Auto-checks the laptop on launch (no "would you like to scan?" gate).
  2. Reports battery life in hours with plain-English takeaways.
  3. Surfaces only the safe, reversible fixes relevant to THIS laptop.
  4. Closes every measurement loop with "Want me to apply what we learned?".
  5. Tucks deeper audits and rollback cleanly out of the main path.

Every action delegates to the standalone single-purpose scripts (doctor.py,
tune.py, audit-display.py, audit-themes.py, audit-visuals.py, audit-phases.py).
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
REPO_ROOT = SCRIPTS_DIR.parents[2]


def is_ai_skill_installed(home: Path | None = None) -> bool:
    """Return True if the bundled battery-efficiency AI skill is installed in any standard agent dir."""
    base = home if home is not None else Path.home()
    candidates = (
        base / ".agents/skills/battery-efficiency/SKILL.md",
        base / ".claude/skills/battery-efficiency/SKILL.md",
        base / ".codex/skills/battery-efficiency/SKILL.md",
        base / ".gemini/config/skills/battery-efficiency/SKILL.md",
    )
    return any(p.is_file() for p in candidates)


def build_ai_prompt(doc: dict) -> str:
    """Build a crisp, ready-to-paste prompt for an AI coding agent using the battery-efficiency skill."""
    analysis = doc.get("analysis") or {}
    summary = analysis.get("summary") or {}
    laptop = summary.get("laptop") or "my laptop"
    watts = summary.get("watts_median")
    target = summary.get("idle_target") or {}
    low_w = target.get("target_low_w")
    high_w = target.get("target_high_w")
    if isinstance(watts, (int, float)) and low_w is not None and high_w is not None:
        return (
            f"Use the battery-efficiency skill to find why my {laptop} is drawing {watts:.1f} W "
            f"vs. its {low_w:.1f}–{high_w:.1f} W idle target — check CPU package C-states, GPU sleep, "
            f"bar plugins/quickshell, and kernel wakeups."
        )
    return (
        f"Use the battery-efficiency skill to run a deep idle & light-use battery audit on my {laptop} "
        f"— check CPU package C-states, GPU sleep, bar plugins, and wakeups."
    )


# Plain-English translations of technical recipe & finding IDs.
PLAIN_RECIPES: dict[str, tuple[str, str]] = {
    "wifi-powersave": ("Turn on Wi-Fi power saving", "Saves ~1–2 W when Wi-Fi is idle"),
    "nvme-runtime-pm": ("Let your SSD sleep when idle", "Saves ~0.2–0.8 W without affecting speed"),
    "omarchy-idle": ("Turn off animated screensaver & lock after 3 min", "Stops the screen from staying awake during breaks"),
    "idle-dim-service": ("Auto-dim your screen on battery after 1 min idle", "Dims to 10% on battery pauses; pauses automatically on AC"),
    "power-profile-saver": ("Switch to Battery Saver mode", "Saves ~0.5–2 W with lower background CPU draw"),
    "hyprland-vfr": ("Enable Variable Frame Rate", "Stops redrawing static desktop frames"),
    "nmi-watchdog": ("Disable kernel lockup watchdog (advanced)", "Small wakeup reduction; disables hard-lockup detection"),
}

PLAIN_HEALTHY: dict[str, str] = {
    "wifi-powersave": "Wi-Fi power saving",
    "nvme-runtime-pm": "SSD sleep",
    "omarchy-idle": "Idle lock timers",
    "idle-dim-service": "Screen auto-dim",
    "power-profile-saver": "Battery Saver",
    "hyprland-vfr": "Variable Frame Rate",
    "hybrid-dgpu-active": "Dedicated GPU sleeping",
    "amd-pstate-mode": "CPU power scaling",
    "bluetooth-idle": "Bluetooth sleeping",
    "vaapi-video-decode": "Hardware video decode",
}


def _has_gum(plain: bool) -> bool:
    return (not plain) and sys.stdin.isatty() and sys.stdout.isatty() and bool(shutil.which("gum"))


def _clear_screen(plain: bool) -> None:
    if not plain and sys.stdout.isatty():
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.flush()


def _render_card(title: str, body_lines: list[str], *, plain: bool = False, subtitle: str = "") -> None:
    """Render a clean bordered summary card using gum style (or clean ASCII in --plain)."""
    content_lines = [title]
    if subtitle:
        content_lines.append(subtitle)
    if body_lines:
        content_lines.append("")
        content_lines.extend(body_lines)
    text = "\n".join(content_lines)

    if _has_gum(plain):
        subprocess.run(
            [
                "gum",
                "style",
                "--border",
                "rounded",
                "--padding",
                "1 2",
                "--margin",
                "0 0 1 0",
                "--width",
                "68",
                text,
            ],
            check=False,
        )
        return

    print("")
    print(title)
    if subtitle:
        print(subtitle)
    print("-" * 64)
    for ln in body_lines:
        print(ln)
    print("")


def _quiet_run_json(title: str, script_name: str, args: list[str], *, plain: bool = False) -> dict | list | None:
    """Run a measurement script quietly without animating a spinner or blinking cursor.

    Avoids waking the terminal, compositor, and GPU while sampling battery watts.
    """
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name), *args, "--json"]
    is_tty = sys.stdout.isatty()
    if title:
        print(title, flush=True)
    if is_tty:
        # Hide cursor while sampling so cursor blink doesn't trigger compositor redraws.
        sys.stdout.write("\x1b[?25l")
        sys.stdout.flush()
    try:
        res = subprocess.run(cmd, text=True, capture_output=True)
    finally:
        if is_tty:
            sys.stdout.write("\x1b[?25h")
            sys.stdout.flush()
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return None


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
        raw = input(f"Select [1-{len(options)}, Enter to go back]: ").strip()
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
        raw = input("Enter comma-separated numbers (or Enter to cancel): ").strip()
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


def pause(plain: bool, msg: str = "Press Enter to continue...") -> None:
    if sys.stdin.isatty():
        try:
            input(f"\n{msg}")
        except (EOFError, KeyboardInterrupt):
            pass


def run_tool(script_name: str, args: list[str]) -> int:
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name), *args]
    env = dict(os.environ, OMARCHY_WATTS_WIZARD="1")
    return subprocess.run(cmd, env=env).returncode


def capture_tool_json(script_name: str, args: list[str]) -> dict | list | None:
    cmd = [sys.executable, str(SCRIPTS_DIR / script_name), *args, "--json"]
    res = subprocess.run(cmd, text=True, capture_output=True)
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# Pure UX decision helpers (unit-tested)
# ---------------------------------------------------------------------------

def human_recipe_label(recipe_id: str, fallback: str = "") -> str:
    if recipe_id in PLAIN_RECIPES:
        return PLAIN_RECIPES[recipe_id][0]
    return fallback or recipe_id


def format_target_gauge(idle_target: dict) -> list[str]:
    """Render a compact, motivating hardware-class efficiency gauge."""
    if not idle_target:
        return []
    low_w = idle_target.get("target_low_w")
    high_w = idle_target.get("target_high_w")
    label = idle_target.get("class_label") or "Linux laptop"
    score = idle_target.get("score_pct")
    status_line = idle_target.get("status_line") or ""

    if score is not None:
        filled = max(0, min(20, round(score / 5.0)))
        bar = "█" * filled + "░" * (20 - filled)
        star = "★ " if score >= 85 else ""
        lines = [
            f"Hardware score:  [{bar}]  {score}/100",
            f"{star}{label} goal: {low_w:.1f}–{high_w:.1f} W  ·  {status_line}",
        ]
        return lines
    if low_w is not None and high_w is not None:
        return [f"{label} idle goal: {low_w:.1f}–{high_w:.1f} W on battery"]
    return []


def summarize_human_status(doc: dict) -> dict:
    """Turn a doctor JSON payload into a calm, plain-English status overview."""
    analysis = doc.get("analysis") or {}
    summary = analysis.get("summary") or {}
    findings = analysis.get("findings") or []
    snap = doc.get("snapshot") or {}

    on_battery = bool(summary.get("on_battery"))
    has_battery = bool(summary.get("has_battery", True))
    watts = summary.get("watts_median")
    est_hours = summary.get("est_hours")
    full_wh = summary.get("full_wh")
    quick_wins = [f for f in findings if f.get("severity") == "QUICK_WIN"]
    recipes = summary.get("quick_win_recipes") or []
    idle_target = summary.get("idle_target") or doctor_mod.estimate_idle_target(snap)
    bg_drains = summary.get("background_drains") or doctor_mod.analyze_background_drains(snap)
    busy_apps = bg_drains.get("busy_apps") or []
    optional_services = bg_drains.get("optional_services") or []
    observer_apps = bg_drains.get("observer_apps") or []
    has_bg_findings = bool(busy_apps or optional_services)

    # Human verdict headline
    if not has_battery:
        headline = "No laptop battery detected"
        subline = "Showing static power-saving settings only."
    elif not on_battery:
        headline = "Plugged in — settings check complete"
        subline = "Unplug anytime to measure real battery hours."
    elif watts is not None and est_hours is not None:
        tier = idle_target.get("tier")
        if tier in ("target-crushed", "in-target") or (tier is None and (est_hours >= 8.0 or watts <= 5.5)):
            grade = "Great shape"
        elif tier == "close" or (tier is None and (est_hours >= 5.0 or watts <= 8.5)):
            grade = "Good, with room to improve"
        else:
            grade = "Draining faster than expected"
        headline = f"{grade} — ~{est_hours:.1f} hours on a full charge"
        wh_txt = f" ({full_wh:.0f} Wh battery)" if full_wh else ""
        subline = f"Currently drawing {watts:.1f} W{wh_txt}"
    else:
        headline = "On battery"
        subline = "Power reading is still settling."

    # Compact list of what's already healthy
    healthy_tags: list[str] = []
    for f in findings:
        if f.get("severity") == "PASS":
            label = PLAIN_HEALTHY.get(f.get("id", ""))
            if label and label not in healthy_tags:
                healthy_tags.append(label)

    # Plain-English attention nudges (beyond recipes)
    kbds = ((snap.get("display") or {}).get("keyboard_backlights") or [])
    kbd_on = next((k for k in kbds if str(k.get("brightness", "0")) not in ("0", "")), None)

    open_ids = {f.get("id") for f in findings if f.get("severity") != "PASS"}
    panel_type = summary.get("panel_type", "unknown")

    body: list[str] = []
    gauge_lines = format_target_gauge(idle_target)
    if gauge_lines:
        body.extend(gauge_lines)
        noise = summary.get("measurement_noise") or {}
        if on_battery and noise.get("clean") is False:
            who = ", ".join(f"{c['name']} ~{c['cpu_pct']:.0f}%" for c in (noise.get("culprits") or [])[:2])
            detail = f" ({who})" if who else ""
            body.append(f"⚠ Reading included active CPU{detail} — pause busy apps for a clean score.")
        body.append("")
    if healthy_tags:
        body.append("Already working well:  " + "  ·  ".join(f"✓ {t}" for t in healthy_tags[:5]))
    if recipes:
        body.append("")
        noun = "easy fix" if len(recipes) == 1 else "easy fixes"
        body.append(f"Found {len(recipes)} {noun} (safe & undoable anytime):")
        for rid in recipes:
            label, why = PLAIN_RECIPES.get(rid, (rid, ""))
            suffix = f" — {why}" if why else ""
            body.append(f"  • {label}{suffix}")
    else:
        body.append("")
        if kbd_on:
            body.append("All core power settings look great. One small thing:")
            body.append("  • Your keyboard backlight is on (uses ~0.3–1.4 W continuously)")
        elif "hybrid-dgpu-active" in open_ids:
            body.append("Core settings look good, but your dedicated GPU is staying awake.")
            body.append("  • That can draw 5–15 W idle — check 'Optimize further' for guidance.")
        elif has_bg_findings:
            body.append("Core settings look great, but a few background items are active:")
        elif "display-brightness" in open_ids:
            body.append("Core settings look great. Your screen brightness is quite high —")
            body.append("  • lowering it is the fastest way to add extra hours.")
        elif "omarchy-theme" in open_ids and panel_type == "oled":
            body.append("Core settings look great. Since you have an OLED screen,")
            body.append("  • a darker theme can save extra battery.")
        else:
            body.append("Your laptop is already well-tuned — no obvious leaks found.")

    if has_bg_findings:
        if recipes or kbd_on or "hybrid-dgpu-active" in open_ids:
            body.append("")
            body.append("Also noticed in the background:")
        shown = 0
        for app in busy_apps[:2]:
            body.append(f"  • {app['name']} is using ~{app['cpu_pct']:.0f}% of a CPU core")
            shown += 1
        for svc in optional_services[: max(0, 3 - shown)]:
            body.append(f"  • {svc['name']} is running in the background")

    if observer_apps and on_battery:
        obs_names = " / ".join(a["name"] for a in observer_apps[:2])
        body.append("")
        body.append(f"(Note: {obs_names} was active during this scan — quiet idle will be lower.)")

    return {
        "headline": headline,
        "subline": subline,
        "body": body,
        "recipes": recipes,
        "quick_wins": quick_wins,
        "healthy_tags": healthy_tags,
        "kbd_on": kbd_on,
        "has_kbd": bool(kbds),
        "panel_type": panel_type,
        "on_battery": on_battery,
        "open_ids": open_ids,
        "idle_target": idle_target,
        "bg_drains": bg_drains,
        "has_bg_findings": has_bg_findings,
    }


def build_home_actions(status: dict, applied_count: int = 0) -> list[tuple[str, str]]:
    """Build a calm, 3–5 choice home prompt tailored to what this laptop actually needs."""
    actions: list[tuple[str, str]] = []
    recipes = status["recipes"]

    if recipes:
        if len(recipes) == 1:
            lbl = human_recipe_label(recipes[0])
            actions.append(("apply_all", f"{lbl} (Recommended · undoable)"))
        else:
            actions.append(("apply_all", f"Apply all {len(recipes)} easy fixes (Recommended · undoable)"))
            actions.append(("pick_fixes", "Let me pick which fixes to apply"))
    else:
        if status.get("kbd_on"):
            actions.append(("kbd_off_now", "Turn off keyboard backlight now (instant)"))
        elif status.get("has_bg_findings"):
            actions.append(("bg_apps", "Inspect busy background apps & services"))
        else:
            actions.append(("done", "Done — everything looks great"))

    if status.get("has_bg_findings") and not any(k == "bg_apps" for k, _ in actions):
        actions.append(("bg_apps", "Inspect busy background apps & services"))

    if not recipes and status.get("on_battery"):
        actions.append(("quiet_idle", "Measure true quiet idle (~30s hands-off)"))
        tier = (status.get("idle_target") or {}).get("tier")
        if tier in ("close", "high"):
            actions.append(("ai_deep_dive", "Go deeper with AI hardware tuning (C-states, GPU, wakeups)"))

    if status.get("panel_type") == "oled" and "omarchy-theme" in status.get("open_ids", set()):
        actions.append(("themes", "Try a darker theme for your OLED screen"))

    actions.append(("deeper", "Optimize further (brightness, apps, animations, themes)..."))

    manage_lbl = f"Undo or review changes ({applied_count} applied) / Share card" if applied_count > 0 else "View technical details or share summary card"
    actions.append(("manage", manage_lbl))

    if not any(k == "done" for k, _ in actions):
        actions.append(("done", "Done"))
    return actions


# Keep backwards-compatible helper used by tests & post-sweep flows
def build_doctor_next_actions(doc: dict) -> list[tuple[str, str]]:
    status = summarize_human_status(doc)
    actions: list[tuple[str, str]] = []
    if status["recipes"]:
        actions.append(("apply_quick_wins", f"Apply {len(status['recipes'])} easy fix(es) (Recommended)"))
    if status.get("kbd_on") and status["on_battery"]:
        actions.append(("kbd_sweep", "Measure keyboard backlight cost (~1.5 min)"))
    if status["on_battery"]:
        actions.append(("display_sweep", "Find your screen's sweet-spot brightness (~5 min)"))
    actions.append(("share_card", "Share hardware summary card"))
    actions.append(("menu", "← Back"))
    actions.append(("quit", "Done"))
    return actions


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
                hrs = f" · ~{pt['est_hours']:.1f} hrs" if pt.get("est_hours") is not None else ""
                meta = f" ({pt['watts_median']:.1f} W{hrs})"
            actions.append((f"set_bright:{int(rec_pct)}", f"Set screen brightness to {int(rec_pct)}% now{meta}"))
        if points:
            actions.append(("pick_bright", "Pick a different brightness level from the table..."))

    ksweep = report.get("keyboard_sweep")
    if isinstance(ksweep, dict) and ksweep.get("device"):
        delta = ksweep.get("delta_max_minus_off_w")
        if (delta is not None and delta >= 0.2) or int(ksweep.get("original_level") or 0) > 0:
            delta_txt = f" (saves ~{delta:.1f} W)" if delta is not None and delta > 0 else ""
            actions.append(("kbd_off", f"Turn keyboard backlight off now{delta_txt}"))

    if actions:
        actions.append(("keep", "Keep my current settings"))
    return actions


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
        if lm.get("confidence") == "low":
            return [("keep", f"Keep '{active or 'my current theme'}' (measurement was noisy — re-run quieter)")]
        delta = lm.get("delta_b_minus_a_w")
        hrs = lm.get("estimated_hours_change")
        theme_a = lm.get("theme_a")
        theme_b = lm.get("theme_b")
        if delta is not None and abs(delta) >= 0.15:
            winner = theme_b if delta < 0 else theme_a
            saved = abs(delta)
            hrs_txt = f" · +{abs(hrs):.1f} hrs" if hrs is not None else ""
            if winner and winner != active:
                actions.append((f"set_theme:{winner}", f"Switch to '{winner}' now (saved ~{saved:.2f} W{hrs_txt})"))
    else:
        if top and active and top[0]["name"] != active and panel_type != "ips":
            best = top[0]
            if on_battery:
                actions.append((f"live_pair:{active}:{best['name']}", f"Test '{active}' vs '{best['name']}' on battery (~3.5 min)"))
            actions.append((f"set_theme:{best['name']}", f"Switch to '{best['name']}' now (most OLED-friendly)"))
        if on_battery and len(discovered.get("themes") or []) >= 2:
            actions.append(("pick_live_ab", "Compare any two themes on battery (~3.5 min)..."))

    if actions:
        actions.append(("keep", f"Keep '{active or 'my current theme'}'"))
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
        meta = f" (saved ~{saved:.2f} W" + (f" · +{hrs:.1f} hrs" if hrs is not None else "") + ")" if saved is not None else ""
        if name.startswith("plugin:"):
            pid = name.split(":", 1)[1]
            actions.append((f"disable_plugin:{pid}", f"Turn off '{pid}' plugin now{meta}"))
        else:
            trial = trials_by_name.get(name) or {}
            opt = trial.get("option")
            test_val = trial.get("tested_value")
            if opt is not None and test_val is not None:
                actions.append((f"set_hypr:{opt}:{json.dumps(test_val)}", f"Turn off {name} for this session{meta}"))
    if actions:
        actions.append(("keep", "Keep everything as-is"))
    return actions


# ---------------------------------------------------------------------------
# Hardware apply helpers
# ---------------------------------------------------------------------------

def _apply_brightness_pct(device: str, max_brightness: int, pct: int) -> bool:
    if not shutil.which("brightnessctl") or max_brightness <= 0:
        return False
    raw = max(1, round(max_brightness * max(1, min(100, int(pct))) / 100.0))
    return subprocess.run(
        ["brightnessctl", "--quiet", "--device", device, "set", str(raw)],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def _apply_keyboard_level(device: str, level: int) -> bool:
    if not shutil.which("brightnessctl"):
        return False
    return subprocess.run(
        ["brightnessctl", "--quiet", "--device", device, "set", str(max(0, int(level)))],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def _apply_omarchy_theme(name: str) -> bool:
    if shutil.which("omarchy-theme-set"):
        return subprocess.run(["omarchy-theme-set", name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if shutil.which("omarchy"):
        return subprocess.run(["omarchy", "theme", "set", name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    return False


# ---------------------------------------------------------------------------
# Guided interactive flows
# ---------------------------------------------------------------------------

def _apply_recipes_flow(recipes: list[str], before_doc: dict, plain: bool) -> dict | None:
    """Explain fixes in plain English, confirm once, apply, and show Before -> After."""
    _clear_screen(plain)
    body = [f"  • {human_recipe_label(r)}" + (f" — {PLAIN_RECIPES[r][1]}" if r in PLAIN_RECIPES else "") for r in recipes]
    body.append("")
    body.append("Every change is backed up and can be undone in one click.")
    _render_card("Ready to apply", body, plain=plain)

    if not confirm(f"Apply {len(recipes)} fix(es) now?", plain=plain):
        return None

    print("")
    rc = run_tool("tune.py", ["apply", *recipes])
    if rc != 0:
        pause(plain)
        return None

    # Re-scan quietly so the user sees immediate confirmation (and Before -> After if on battery)
    after_doc = _quiet_run_json(
        "Verifying your new settings quietly (5s — hands off)...",
        "doctor.py",
        ["--seconds", "5"],
        plain=plain,
    )
    if isinstance(after_doc, dict) and "analysis" in after_doc:
        b_sum = (before_doc.get("analysis") or {}).get("summary") or {}
        a_sum = (after_doc.get("analysis") or {}).get("summary") or {}
        lines = [f"Applied {len(recipes)} fix(es) cleanly."]
        if b_sum.get("watts_median") and a_sum.get("watts_median"):
            b_h = f" (~{b_sum['est_hours']:.1f} hrs)" if b_sum.get("est_hours") else ""
            a_h = f" (~{a_sum['est_hours']:.1f} hrs)" if a_sum.get("est_hours") else ""
            lines.append(f"Before: {b_sum['watts_median']:.1f} W{b_h}  →  Now: {a_sum['watts_median']:.1f} W{a_h}")
            lines.append("(Tip: let your desktop sit quietly for 30s to see the settled floor on your Watts bar.)")
        _render_card("Fixes applied", lines, plain=plain)
        pause(plain)
        return after_doc
    pause(plain)
    return None


def _run_display_flow(tool_args: list[str], preflight_msg: str, plain: bool) -> bool:
    changed = False
    if preflight_msg:
        _clear_screen(plain)
        _render_card("Before we start", [preflight_msg, "Your screen stays awake automatically and restores when done.", "Press Ctrl+C anytime to cancel safely."], plain=plain)
        if not confirm("Start measurement now?", plain=plain):
            return False
        print("")

    with tempfile.TemporaryDirectory(prefix="omarchy-watts-disp-") as tmp:
        out_path = Path(tmp) / "display.json"
        rc = run_tool("audit-display.py", [*tool_args, "--out", str(out_path)])
        if rc != 0 or not out_path.is_file():
            pause(plain)
            return False
        try:
            report = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError):
            pause(plain)
            return False

    actions = build_display_post_actions(report)
    if not actions:
        pause(plain)
        return False

    sweep = report.get("brightness_sweep") or {}
    ksweep = report.get("keyboard_sweep") or {}
    points = (sweep.get("curve") or {}).get("points") or []

    while True:
        picked = choose_one("Want me to apply what we just learned?", actions, plain=plain)
        if picked in (None, "keep"):
            return changed
        if picked.startswith("set_bright:"):
            pct = int(picked.split(":", 1)[1])
            if _apply_brightness_pct(sweep.get("device") or "", int(sweep.get("max_brightness") or 0), pct):
                print(f"✓ Screen brightness set to {pct}%.")
                changed = True
                actions = [a for a in actions if a[0] != picked]
        elif picked == "pick_bright":
            opts = [
                (str(int(p["pct"])), f"{int(p['pct'])}%  —  {p['watts_median']:.1f} W" + (f" (~{p['est_hours']:.1f} hrs)" if p.get("est_hours") else ""))
                for p in points
            ]
            opts.append(("back", "← Back"))
            chosen = choose_one("Choose brightness level:", opts, plain=plain)
            if chosen not in (None, "back"):
                if _apply_brightness_pct(sweep.get("device") or "", int(sweep.get("max_brightness") or 0), int(chosen)):
                    print(f"✓ Screen brightness set to {chosen}%.")
                    changed = True
        elif picked == "kbd_off":
            if _apply_keyboard_level(ksweep.get("device") or "", 0):
                print("✓ Keyboard backlight turned off.")
                changed = True
                actions = [a for a in actions if a[0] != "kbd_off"]
        if len(actions) <= 1:
            pause(plain)
            return changed


def _run_themes_flow(plain: bool, on_battery: bool) -> bool:
    _clear_screen(plain)
    with tempfile.TemporaryDirectory(prefix="omarchy-watts-themes-") as tmp:
        out_path = Path(tmp) / "themes.json"
        rc = run_tool("audit-themes.py", ["--out", str(out_path)])
        if rc != 0 or not out_path.is_file():
            pause(plain)
            return False
        try:
            report = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError):
            pause(plain)
            return False

    actions = build_theme_post_actions(report, on_battery)
    if not actions:
        pause(plain)
        return False

    themes = (report.get("discovered") or {}).get("themes") or []
    while True:
        picked = choose_one("Theme options:", actions, plain=plain)
        if picked in (None, "keep"):
            return False
        if picked.startswith("set_theme:"):
            target = picked.split(":", 1)[1]
            if _apply_omarchy_theme(target):
                print(f"✓ Switched theme to '{target}'.")
                pause(plain)
                return True
            return False
        if picked.startswith("live_pair:"):
            _, a, b = picked.split(":", 2)
            return _run_live_theme_ab(a, b, plain)
        if picked == "pick_live_ab":
            opts = [(t["name"], f"{t['name']} (OLED score {t['oled_power_index']})") for t in themes]
            a = choose_one("First theme:", [*opts, ("back", "← Cancel")], plain=plain)
            if a in (None, "back"):
                continue
            b = choose_one("Second theme:", [*[o for o in opts if o[0] != a], ("back", "← Cancel")], plain=plain)
            if b in (None, "back"):
                continue
            return _run_live_theme_ab(a, b, plain)


def _run_live_theme_ab(theme_a: str, theme_b: str, plain: bool) -> bool:
    _clear_screen(plain)
    _render_card(
        f"Comparing '{theme_a}' vs '{theme_b}'",
        ["Takes ~3.5 minutes hands-off. Your original theme is restored automatically."],
        plain=plain,
    )
    if not confirm("Start comparison now?", plain=plain):
        return False
    print("")
    with tempfile.TemporaryDirectory(prefix="omarchy-watts-theme-ab-") as tmp:
        out_path = Path(tmp) / "theme_ab.json"
        rc = run_tool("audit-themes.py", ["--measure-live", theme_a, theme_b, "--out", str(out_path)])
        if rc != 0 or not out_path.is_file():
            pause(plain)
            return False
        try:
            report = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError):
            pause(plain)
            return False

    actions = build_theme_post_actions(report, on_battery=True)
    if not actions:
        pause(plain)
        return False
    picked = choose_one("Want me to apply the winning theme?", actions, plain=plain)
    if picked and picked.startswith("set_theme:"):
        target = picked.split(":", 1)[1]
        if _apply_omarchy_theme(target):
            print(f"✓ Switched theme to '{target}'.")
            pause(plain)
            return True
    return False


def _run_visuals_flow(plain: bool, on_battery: bool, *, preset_mode: str | None = None) -> bool:
    changed = False
    _clear_screen(plain)
    if not on_battery:
        _render_card("Desktop effects & plugins", ["Unplug AC power to measure how much battery desktop effects or bar plugins use."], plain=plain)
        run_tool("audit-visuals.py", ["--inspect"])
        pause(plain)
        return False

    mode = preset_mode or choose_one(
        "What would you like to test?",
        [
            ("animations", "Test window animations (~3.5 min · opens 2 temp windows to test real motion)"),
            ("effects", "Test all active desktop effects (~7–10 min · automated motion)"),
            ("plugins", "Test third-party bar plugins one at a time"),
            ("back", "← Back"),
        ],
        plain=plain,
    )
    if mode in (None, "back"):
        return False

    tool_args = ["--effects", "animations"] if mode == "animations" else ([] if mode == "effects" else ["--effects", "", "--plugins"])
    with tempfile.TemporaryDirectory(prefix="omarchy-watts-vis-") as tmp:
        out_path = Path(tmp) / "visuals.json"
        rc = run_tool("audit-visuals.py", [*tool_args, "--out", str(out_path)])
        if rc != 0 or not out_path.is_file():
            pause(plain)
            return False
        try:
            report = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError):
            pause(plain)
            return False

    actions = build_visuals_post_actions(report)
    if not actions:
        print("\nEverything tested was practically free — keep your effects!")
        pause(plain)
        return False

    while True:
        picked = choose_one("Want me to trim any costly items we found?", actions, plain=plain)
        if picked in (None, "keep"):
            return changed
        if picked.startswith("disable_plugin:"):
            pid = picked.split(":", 1)[1]
            if subprocess.run(["omarchy", "plugin", "disable", pid], check=False, stdout=subprocess.DEVNULL).returncode == 0:
                print(f"✓ Turned off '{pid}' (re-enable anytime with: omarchy plugin enable {pid}).")
                changed = True
                actions = [a for a in actions if a[0] != picked]
        elif picked.startswith("set_hypr:"):
            _, rest = picked.split(":", 1)
            opt, raw_val = rest.rsplit(":", 1)
            if hyprland_set_option(opt, json.loads(raw_val)):
                print(f"✓ Applied {opt}={json.loads(raw_val)} for this session.")
                changed = True
                actions = [a for a in actions if a[0] != picked]
        if len(actions) <= 1:
            pause(plain)
            return changed


def summarize_phases_for_human(records: list[dict]) -> dict:
    """Translate audit-phases.py records into a plain-English verdict and actionable next steps."""
    visible_vals = [
        r["watts_median"] for r in records
        if r.get("phase") in ("current windows", "restored windows") and r.get("watts_median") is not None
    ]
    empty_recs = [r for r in records if r.get("phase") == "empty workspace" and r.get("watts_median") is not None]
    if not visible_vals or not empty_recs:
        return {
            "headline": "Check incomplete",
            "body": ["Could not compare visible windows against an empty workspace (make sure AC is unplugged)."],
            "actions": [("back", "← Back")],
        }

    vis_w = round(sum(visible_vals) / len(visible_vals), 2)
    emp_w = round(sum(r["watts_median"] for r in empty_recs) / len(empty_recs), 2)
    delta = round(vis_w - emp_w, 2)

    # Top CPU consumers while hidden on empty workspace (skip python3 measurement script itself)
    bg_cpu = [
        (pct, comm) for pct, _pid, comm in (empty_recs[-1].get("cpu") or [])
        if comm != "python3" and pct >= 2.0
    ][:3]

    # Apps whose CPU dropped significantly when hidden
    vis_rec = next((r for r in records if r.get("phase") == "current windows"), {})
    emp_by_comm: dict[str, float] = {}
    for pct, _pid, comm in (empty_recs[-1].get("cpu") or []):
        emp_by_comm[comm] = emp_by_comm.get(comm, 0.0) + pct
    vis_by_comm: dict[str, float] = {}
    for pct, _pid, comm in (vis_rec.get("cpu") or []):
        vis_by_comm[comm] = vis_by_comm.get(comm, 0.0) + pct
    dropped = sorted(
        ((round(v - emp_by_comm.get(c, 0.0), 1), c) for c, v in vis_by_comm.items() if v - emp_by_comm.get(c, 0.0) >= 5.0),
        reverse=True,
    )[:3]

    body = [f"Visible windows: {vis_w:.2f} W   ·   Empty screen: {emp_w:.2f} W   ·   Difference: {delta:+.2f} W"]
    actions: list[tuple[str, str]] = []

    if delta >= 0.8:
        headline = f"Your open windows add ~{delta:.1f} W while visible"
        body.append("")
        body.append("Visible rendering (animated apps, busy tabs, or compositor effects) is a major factor.")
        if dropped:
            body.append("Busiest while visible: " + ", ".join(f"{c} (-{d:.0f}% CPU hidden)" for d, c in dropped))
        actions.append(("visuals", "Test desktop animations & bar plugins"))
        actions.append(("bright_curve", "Find your screen's sweet-spot brightness (~5 min)"))
    elif emp_w >= 6.0:
        headline = f"Background activity is driving your {emp_w:.1f} W draw"
        body.append("")
        body.append("Hiding your windows barely changed wattage, so the drain is happening in the background.")
        if bg_cpu:
            body.append("Most active in background: " + ", ".join(f"{c} ({p:.0f}% core)" for p, c in bg_cpu))
        else:
            body.append("Next best step: check third-party bar plugins, browser background tabs, or run the AI battery skill for deep C-state/wakeup profiling.")
        actions.append(("visuals_plugins", "Test third-party bar plugins one at a time"))
        actions.append(("bright_curve", "Find your screen's sweet-spot brightness (~5 min)"))
    else:
        headline = f"Open windows add virtually zero extra drain ({delta:+.2f} W)"
        body.append("")
        body.append(f"Both visible ({vis_w:.2f} W) and empty ({emp_w:.2f} W) look calm and efficient — nothing to chase here.")
        actions.append(("bright_curve", "Find your screen's sweet-spot brightness (~5 min)"))

    actions.append(("back", "← Back"))
    return {"headline": headline, "body": body, "actions": actions}


def build_background_actions(bg_drains: dict) -> list[tuple[str, str]]:
    """Build safe, plain-English actions for the Background Apps & Services screen."""
    actions: list[tuple[str, str]] = []
    for svc in (bg_drains.get("optional_services") or []):
        actions.append((f"disable_svc:{svc['unit']}", f"Pause & disable '{svc['name']}' (reversible)"))
    actions.append(("rescan", "Re-check background activity now (5s)"))
    actions.append(("back", "← Back"))
    return actions


def _flow_background_apps(doc: dict, plain: bool) -> dict | None:
    """Plain-English inspection & safe cleanup of busy background apps and optional user services."""
    current_doc = doc
    updated = False
    while True:
        analysis = current_doc.get("analysis") or {}
        summary = analysis.get("summary") or {}
        bg = summary.get("background_drains") or doctor_mod.analyze_background_drains(current_doc.get("snapshot") or {})
        busy_apps = bg.get("busy_apps") or []
        opt_svcs = bg.get("optional_services") or []
        observers = bg.get("observer_apps") or []

        body: list[str] = []
        if busy_apps:
            body.append("Busy apps right now:")
            for app in busy_apps:
                body.append(f"  • {app['name']} (~{app['cpu_pct']:.0f}% of a CPU core)")
                body.append(f"    {app['tip']}")
        else:
            body.append("✓ No unexpected background apps are keeping your CPU busy right now.")

        if opt_svcs:
            body.append("")
            body.append("Optional background services running:")
            for svc in opt_svcs:
                body.append(f"  • {svc['name']}")
                body.append(f"    {svc['why']}")
        else:
            body.append("")
            body.append("✓ No known extra background services (dictation, file indexers, sync) are running.")

        if observers:
            obs_str = ", ".join(f"{o['name']} (~{o['cpu_pct']:.0f}%)" for o in observers)
            body.append("")
            body.append(f"Also active during this scan: {obs_str}")
            body.append("  (Not a leak — that's just this terminal/session.)")

        _clear_screen(plain)
        _render_card("Background Apps & Services", body, plain=plain)

        actions = build_background_actions(bg)
        choice = choose_one("What would you like to do?", actions, plain=plain)
        if choice in (None, "back"):
            return current_doc if updated else None
        if choice == "rescan":
            refreshed = _quiet_run_json("Checking background activity quietly (5s — hands off)...", "doctor.py", ["--seconds", "5"], plain=plain)
            if isinstance(refreshed, dict) and "analysis" in refreshed:
                current_doc = refreshed
                updated = True
        elif choice.startswith("disable_svc:"):
            unit = choice.split(":", 1)[1]
            svc_info = next((s for s in opt_svcs if s["unit"] == unit), {"name": unit, "why": ""})
            if confirm(f"Stop and disable '{svc_info['name']}'? (You can re-enable anytime.)", plain=plain):
                res = subprocess.run(
                    ["systemctl", "--user", "disable", "--now", unit],
                    check=False,
                    text=True,
                    capture_output=True,
                )
                if res.returncode == 0:
                    print(f"✓ Stopped & disabled {svc_info['name']}.")
                    print(f"  Re-enable anytime: systemctl --user enable --now {unit}")
                    refreshed = _quiet_run_json("Refreshing quietly (4s — hands off)...", "doctor.py", ["--seconds", "4"], plain=plain)
                    if isinstance(refreshed, dict) and "analysis" in refreshed:
                        current_doc = refreshed
                        updated = True
                else:
                    print(f"Could not disable {unit}: {(res.stderr or res.stdout).strip()}")
                    pause(plain)


def _flow_quiet_idle(plain: bool) -> dict | None:
    """Run a 30-second hands-off settled idle measurement with zero animations or cursor blink."""
    _clear_screen(plain)
    _render_card(
        "True Quiet Idle Check (~30s)",
        [
            "Hands off your keyboard & mouse — no animations or blinking cursor.",
            "Settling for 15 seconds so launch spikes fade, then measuring for 15 seconds...",
            "",
            "This screen will update automatically when done.",
        ],
        plain=plain,
    )
    res = _quiet_run_json("", "doctor.py", ["--settle", "15", "--seconds", "15"], plain=plain)
    if isinstance(res, dict) and "analysis" in res:
        return res
    print("Could not complete quiet idle measurement.")
    pause(plain)
    return None


def _flow_ai_deep_dive(doc: dict, plain: bool) -> None:
    """Bridge the user to the bundled battery-efficiency AI agent skill for deep hardware tuning."""
    installer = REPO_ROOT / "install-skill.sh"
    prompt = build_ai_prompt(doc)
    while True:
        installed = is_ai_skill_installed()
        body = [
            "Core settings look good, so remaining watts usually come from deeper hardware",
            "behavior: CPU package C-states, GPU sleep (RC6), USB autosuspend, or bar plugins.",
            "",
            f"AI Skill (battery-efficiency):  {'✓ Installed' if installed else 'Not installed yet'}",
            "",
            "Ask your AI coding agent (Claude Code, Codex, Antigravity, Gemini CLI):",
            f'  "{prompt}"',
        ]
        _clear_screen(plain)
        _render_card("Go Deeper with AI Hardware Tuning", body, plain=plain)

        opts: list[tuple[str, str]] = []
        if not installed and installer.is_file():
            opts.append(("install_skill", "Install the battery-efficiency AI skill now"))
        if shutil.which("wl-copy"):
            opts.append(("copy_prompt", "Copy prompt to clipboard"))
        opts.append(("back", "← Back"))

        choice = choose_one("What would you like to do?", opts, plain=plain)
        if choice in (None, "back"):
            return
        if choice == "install_skill":
            res = subprocess.run([str(installer)], check=False)
            if res.returncode == 0:
                print("\n✓ Installed battery-efficiency skill! Start a fresh agent session and paste the prompt above.")
            else:
                print(f"\nSkill installer exited with code {res.returncode}.")
            pause(plain)
        elif choice == "copy_prompt":
            res = subprocess.run(["wl-copy"], input=prompt, text=True, check=False)
            if res.returncode == 0:
                print("\n✓ Prompt copied to clipboard — paste it into your AI coding agent!")
            else:
                print("\nCould not access clipboard.")
            pause(plain)


def _run_vaapi_ffmpeg_check(plain: bool) -> None:
    """Run a quick ~2s hardware VA-API decode check via ffmpeg on /dev/dri/renderD128."""
    import tempfile

    render_nodes = sorted(Path("/dev/dri").glob("renderD*"))
    if not render_nodes or not shutil.which("ffmpeg"):
        _render_card("Video Decode Test", ["ffmpeg or /dev/dri/renderD* not available."], plain=plain)
        pause(plain)
        return
    dev = str(render_nodes[0])
    results: list[str] = [f"Render device: {dev}", ""]
    with tempfile.TemporaryDirectory(prefix="omarchy-watts-vaapi-") as td:
        for label, enc in (("H.264", "libx264"), ("HEVC", "libx265"), ("VP9", "libvpx-vp9"), ("AV1", "libsvtav1")):
            clip = Path(td) / f"test_{label.lower()}.mkv"
            gen = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                 "testsrc2=duration=0.3:size=640x360:rate=24", "-c:v", enc, "-y", str(clip)],
                capture_output=True, text=True, timeout=15,
            )
            if gen.returncode != 0 or not clip.is_file():
                results.append(f"  {label:<6s} skipped (encoder {enc} unavailable)")
                continue
            dec = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-hwaccel", "vaapi",
                 "-hwaccel_device", dev, "-hwaccel_output_format", "vaapi",
                 "-i", str(clip), "-f", "null", "-"],
                capture_output=True, text=True, timeout=15,
            )
            status = "PASS (GPU hardware decode)" if dec.returncode == 0 else "FAIL / unsupported on this GPU"
            results.append(f"  {label:<6s} {status}")
    _clear_screen(plain)
    _render_card("VA-API Hardware Video Decode Test", results, plain=plain)
    pause(plain)


def _flow_hardware_video_check(doc: dict, plain: bool) -> bool:
    """Read-only summary of BIOS/firmware, radios, drivers, and hardware video decode."""
    changed = False
    snap = doc.get("snapshot") or {}
    pi = snap.get("platform_inventory") or {}
    bios = pi.get("bios") or {}
    fw = pi.get("firmware_updates") or {}
    radio = pi.get("radio_state") or {}
    bt = radio.get("bluetooth") or {}
    vdec = pi.get("video_decode") or {}
    mpv = vdec.get("mpv") or {}

    while True:
        _clear_screen(plain)
        lines: list[str] = []
        bios_ver = bios.get("bios_version") or "unknown"
        bios_date = f" ({bios['bios_date']})" if bios.get("bios_date") else ""
        lines.append(f"BIOS:      {bios_ver}{bios_date}  |  Sleep: {pi.get('sleep_mode') or 'unknown'}")
        pending_fw = fw.get("updates") or []
        if pending_fw:
            fw_str = ", ".join(f"{u['name']} ({u['current_version']}→{u['latest_version']})" for u in pending_fw[:3])
            lines.append(f"Firmware:  Update(s) available: {fw_str}  (run 'fwupdmgr update' on AC)")
        elif fw.get("available"):
            lines.append("Firmware:  Up to date (cached fwupdmgr check)")
        else:
            lines.append("Firmware:  fwupdmgr not installed")

        bt_state = "unknown"
        if bt.get("powered") is False:
            bt_state = "Off"
        elif bt.get("powered") is True:
            disc = "SCANNING" if bt.get("discovering") else "idle"
            usb_bt = bt.get("usb_bt_devices") or []
            usb_s = ", ".join(u.get("runtime_status") or "?" for u in usb_bt)
            bt_state = f"On ({disc}, {bt.get('connected_count', 0)} connected" + (f", USB: {usb_s})" if usb_s else ")")
        lines.append(f"Bluetooth: {bt_state}")

        wifis = radio.get("wifi_interfaces") or []
        if wifis:
            w_str = ", ".join(
                f"{w['name']} ({'connected' if w.get('connected') else ('rfkill-off' if w.get('rfkill_blocked') else 'disconnected')})"
                for w in wifis
            )
            lines.append(f"Wi-Fi:     {w_str}")

        drivers = ", ".join(vdec.get("vaapi_drivers") or []) or "none detected"
        lines.append(f"VA-API:    {drivers}")
        bflags = ", ".join(sorted((vdec.get("browser_flag_files") or {}).keys())) or "none"
        lines.append(f"Browsers:  flag files found: {bflags}")
        if mpv.get("installed"):
            hwdec_val = mpv.get("hwdec") or "unset (CPU software decode)"
            lines.append(f"mpv:       hwdec={hwdec_val}")

        _render_card("Drivers, Firmware, Radios & Video Playback", lines, plain=plain)

        opts: list[tuple[str, str]] = []
        if bt.get("discovering") is True and shutil.which("bluetoothctl"):
            opts.append(("stop_bt_scan", "Stop active Bluetooth scanning (bluetoothctl scan off)"))
        if mpv.get("installed") and not ((mpv.get("hwdec") or "").strip().lower() not in ("", "no")):
            opts.append(("enable_mpv_hwdec", "Enable VA-API hardware decode in ~/.config/mpv/mpv.conf"))
        if shutil.which("ffmpeg"):
            opts.append(("test_vaapi", "Test hardware video decode live (H.264 / HEVC / VP9 / AV1, ~2s)"))
        opts.append(("back", "← Back"))

        choice = choose_one("What would you like to do?", opts, plain=plain)
        if choice in (None, "back"):
            return changed
        if choice == "stop_bt_scan":
            subprocess.run(["bluetoothctl", "scan", "off"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            bt["discovering"] = False
            changed = True
            print("Sent 'bluetoothctl scan off'. If scanning resumes, check BLE daemons like omarchy-quickshare.service.")
            pause(plain)
        elif choice == "enable_mpv_hwdec":
            cfg = Path.home() / ".config/mpv/mpv.conf"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            if cfg.exists():
                existing = cfg.read_text(errors="replace")
                if "hwdec=" not in existing:
                    cfg.write_text(existing.rstrip() + "\n# Added by omarchy-watts\nhwdec=vaapi\n")
            else:
                cfg.write_text("# Hardware-accelerated video decoding on Wayland\nhwdec=vaapi\nvo=gpu-next\ngpu-context=wayland\n")
            mpv["hwdec"] = "vaapi"
            mpv["config_path"] = str(cfg)
            changed = True
            print(f"Enabled hardware video decoding in {cfg}")
            pause(plain)
        elif choice == "test_vaapi":
            _run_vaapi_ffmpeg_check(plain)


def _flow_optimize_further(doc: dict, status: dict, plain: bool) -> dict | None:
    on_battery = status["on_battery"]
    updated_doc: dict | None = None
    settings_changed = False
    while True:
        _clear_screen(plain)
        _render_card(
            "Optimize further",
            ["Optional checks to squeeze out extra battery life without giving up comfort."],
            plain=plain,
        )
        opts: list[tuple[str, str]] = []
        if on_battery:
            opts.append(("quiet_idle", "Measure true quiet idle (~30s hands-off)"))
        opts.append(("bg_apps", "Check busy background apps & services (instant)"))
        opts.append(("hw_video", "Check drivers, firmware, radios & video playback (instant)"))
        if on_battery:
            opts.append(("bright_curve", "Find your screen's sweet-spot brightness (~5 min hands-off)"))
            if status.get("has_kbd"):
                opts.append(("kbd_sweep", "Measure how much battery your keyboard backlight uses (~1.5 min)"))
        else:
            opts.append(("disp_inspect", "Inspect display & backlight levels (unplug for live sweep)"))

        if status.get("panel_type") == "oled":
            opts.append(("themes", "Compare Omarchy themes for your OLED screen"))
        else:
            opts.append(("themes", "Browse Omarchy theme efficiency (IPS screens use same power in any theme)"))

        opts.append(("visuals", "Test if desktop animations or bar plugins cost battery"))
        if on_battery:
            opts.append(("phases", "Separate open-window rendering from background idle (~3.5 min)"))
        opts.append(("ai_deep_dive", "Go deeper with AI hardware tuning (C-states, GPU, wakeups)"))
        opts.append(("back", "← Back"))

        choice = choose_one("Choose an area to explore:", opts, plain=plain)
        if choice in (None, "back"):
            if settings_changed and updated_doc is None:
                refreshed = _quiet_run_json("Updating your hardware score quietly (4s — hands off)...", "doctor.py", ["--seconds", "4"], plain=plain)
                if isinstance(refreshed, dict) and "analysis" in refreshed:
                    return refreshed
            return updated_doc
        if choice == "quiet_idle":
            res_doc = _flow_quiet_idle(plain)
            if res_doc is not None:
                return res_doc
        elif choice == "bg_apps":
            res_doc = _flow_background_apps(updated_doc or doc, plain)
            if res_doc is not None:
                updated_doc = res_doc
                status = summarize_human_status(updated_doc)
                on_battery = status["on_battery"]
        elif choice == "hw_video":
            if _flow_hardware_video_check(updated_doc or doc, plain):
                settings_changed = True
                updated_doc = None
        elif choice == "bright_curve":
            if _run_display_flow(
                [],
                "Your screen will step through 5 brightness levels (~5 min hands-off) to find the efficiency sweet spot.",
                plain,
            ):
                settings_changed = True
                updated_doc = None
        elif choice == "kbd_sweep":
            if _run_display_flow(
                ["--keyboard-only"],
                "Your keyboard backlight will toggle off vs. max (~1.5 min hands-off) to measure its real draw.",
                plain,
            ):
                settings_changed = True
                updated_doc = None
        elif choice == "disp_inspect":
            run_tool("audit-display.py", ["--inspect"])
            pause(plain)
        elif choice == "themes":
            if _run_themes_flow(plain, on_battery):
                settings_changed = True
                updated_doc = None
        elif choice == "visuals":
            if _run_visuals_flow(plain, on_battery):
                settings_changed = True
                updated_doc = None
        elif choice == "ai_deep_dive":
            _flow_ai_deep_dive(updated_doc or doc, plain)
        elif choice == "phases":
            _clear_screen(plain)
            _render_card(
                "Window vs. Idle Check",
                [
                    "Briefly switches to an empty workspace and back (~3.5 min) to separate open-window drain from background activity.",
                    "Your screen stays awake automatically and returns here when done.",
                ],
                plain=plain,
            )
            if confirm("Start check now?", plain=plain):
                out_dir = Path.home() / ".local/state/battery-audit/wizard-phases"
                rc = run_tool("audit-phases.py", ["--out", str(out_dir), "--active-secs", "45", "--empty-secs", "45", "--restored-secs", "45", "--settle-secs", "25"])
                phases_file = out_dir / "phases.json"
                if rc == 0 and phases_file.is_file():
                    try:
                        records = json.loads(phases_file.read_text())
                    except (OSError, json.JSONDecodeError):
                        records = []
                    summary = summarize_phases_for_human(records)
                    _clear_screen(plain)
                    _render_card(summary["headline"], summary["body"], plain=plain)
                    nxt = choose_one("What would you like to do next?", summary["actions"], plain=plain)
                    if nxt == "visuals":
                        _run_visuals_flow(plain, on_battery)
                    elif nxt == "visuals_plugins":
                        _run_visuals_flow(plain, on_battery, preset_mode="plugins")
                    elif nxt == "bright_curve":
                        _run_display_flow(
                            [],
                            "Your screen will step through 5 brightness levels (~5 min hands-off) to find the efficiency sweet spot.",
                            plain,
                        )
                else:
                    pause(plain)


def _flow_manage(doc: dict, plain: bool) -> bool:
    """Undo applied fixes, inspect technical report, or print share card. Returns True if state changed."""
    changed = False
    while True:
        st = capture_tool_json("tune.py", ["status"])
        applied = (st or {}).get("applied") if isinstance(st, dict) else []
        _clear_screen(plain)
        body = (
            [f"{len(applied)} fix(es) managed by omarchy-watts: " + ", ".join(r["id"] for r in applied)]
            if applied
            else ["No changes currently tracked in the rollback ledger."]
        )
        _render_card("Details, Undo & Share", body, plain=plain)

        opts: list[tuple[str, str]] = [
            ("share", "Print shareable hardware summary card"),
            ("tech_report", "View full technical battery report"),
        ]
        if applied:
            opts.append(("revert_one", "Undo one specific change"))
            opts.append(("revert_all", f"Undo all {len(applied)} change(s)"))
        opts.append(("back", "← Back"))

        choice = choose_one("What would you like to do?", opts, plain=plain)
        if choice in (None, "back"):
            return changed
        if choice == "share":
            print("")
            print(doctor_mod.format_share_card(doc.get("snapshot") or {}, doc.get("analysis") or {}, doc.get("themes")))
            pause(plain)
        elif choice == "tech_report":
            print("")
            print(doctor_mod.format_human(doc.get("analysis") or {}, in_wizard=True))
            pause(plain)
        elif choice == "revert_one":
            rid = choose_one(
                "Choose change to undo:",
                [*[(r["id"], human_recipe_label(r["id"])) for r in applied], ("back", "← Back")],
                plain=plain,
            )
            if rid not in (None, "back") and confirm(f"Undo '{human_recipe_label(rid)}'?", plain=plain):
                run_tool("tune.py", ["revert", rid])
                changed = True
                pause(plain)
        elif choice == "revert_all":
            if confirm("Undo all changes made by omarchy-watts?", plain=plain):
                run_tool("tune.py", ["revert", "--all"])
                changed = True
                pause(plain)


def main() -> None:
    parser = argparse.ArgumentParser(description="Guided Omarchy battery optimization walkthrough.")
    parser.add_argument("--plain", action="store_true", help="Force plain terminal prompts even if gum is installed")
    args = parser.parse_args()

    try:
        _clear_screen(args.plain)
        _render_card(
            "Battery Optimizer for Omarchy",
            [
                "Measuring your laptop's battery life, display, and power settings (~6s).",
                "Hands off keyboard & mouse — no spinner or blinking cursor so your reading stays accurate.",
            ],
            plain=args.plain,
        )
        doc = _quiet_run_json("", "doctor.py", ["--seconds", "6"], plain=args.plain)
        if not isinstance(doc, dict) or "analysis" not in doc:
            print("Could not read system battery status.")
            raise SystemExit(1)

        start_score = ((doc.get("analysis") or {}).get("summary") or {}).get("idle_target", {}).get("score_pct")
        best_score = start_score

        while True:
            status = summarize_human_status(doc)
            cur_score = (status.get("idle_target") or {}).get("score_pct")
            if isinstance(cur_score, int):
                if best_score is None or cur_score > best_score:
                    best_score = cur_score
            card_body = list(status["body"])
            if isinstance(start_score, int) and isinstance(best_score, int) and best_score > start_score:
                card_body.insert(2, f"Session best: {best_score}/100 (+{best_score - start_score} pts since start)")

            st = capture_tool_json("tune.py", ["status"])
            applied_count = len((st or {}).get("applied") or []) if isinstance(st, dict) else 0

            _clear_screen(args.plain)
            _render_card(status["headline"], card_body, plain=args.plain, subtitle=status["subline"])

            actions = build_home_actions(status, applied_count=applied_count)
            choice = choose_one("What would you like to do?", actions, plain=args.plain)
            if choice in (None, "done"):
                print("\nAll set! Click the Watts bar widget anytime to watch your live Hardware Score.")
                return

            if choice == "apply_all":
                updated = _apply_recipes_flow(status["recipes"], doc, args.plain)
                if updated is not None:
                    doc = updated
            elif choice == "pick_fixes":
                opts = [(r, f"{human_recipe_label(r)}" + (f" — {PLAIN_RECIPES[r][1]}" if r in PLAIN_RECIPES else "")) for r in status["recipes"]]
                picked = choose_many("Select fixes to apply (Space to toggle, Enter to confirm):", opts, plain=args.plain)
                if picked:
                    updated = _apply_recipes_flow(picked, doc, args.plain)
                    if updated is not None:
                        doc = updated
            elif choice == "kbd_off_now":
                kbd = status.get("kbd_on")
                if kbd and _apply_keyboard_level(kbd["device"], 0):
                    # Refresh snapshot quietly so the card updates cleanly
                    refreshed = _quiet_run_json("Turned off keyboard backlight — refreshing quietly...", "doctor.py", ["--seconds", "3"], plain=args.plain)
                    if isinstance(refreshed, dict) and "analysis" in refreshed:
                        doc = refreshed
                else:
                    print("Could not turn off keyboard backlight.")
                    pause(args.plain)
            elif choice == "quiet_idle":
                updated = _flow_quiet_idle(args.plain)
                if updated is not None:
                    doc = updated
            elif choice == "ai_deep_dive":
                _flow_ai_deep_dive(doc, args.plain)
            elif choice == "bg_apps":
                updated = _flow_background_apps(doc, args.plain)
                if updated is not None:
                    doc = updated
            elif choice == "themes":
                if _run_themes_flow(args.plain, status["on_battery"]):
                    refreshed = _quiet_run_json("Updating your hardware score quietly (4s — hands off)...", "doctor.py", ["--seconds", "4"], plain=args.plain)
                    if isinstance(refreshed, dict) and "analysis" in refreshed:
                        doc = refreshed
            elif choice == "deeper":
                updated = _flow_optimize_further(doc, status, args.plain)
                if updated is not None:
                    doc = updated
            elif choice == "manage":
                if _flow_manage(doc, args.plain):
                    refreshed = _quiet_run_json("Refreshing quietly...", "doctor.py", ["--seconds", "3"], plain=args.plain)
                    if isinstance(refreshed, dict) and "analysis" in refreshed:
                        doc = refreshed
    except KeyboardInterrupt:
        print("\nExited cleanly.")


if __name__ == "__main__":
    main()
