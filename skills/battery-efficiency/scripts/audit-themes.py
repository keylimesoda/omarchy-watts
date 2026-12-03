#!/usr/bin/env python3
"""Omarchy Theme & OLED/IPS Power Auditor (zero-root, stdlib-only).

Scores installed Omarchy themes (/usr/share/omarchy/themes and
~/.config/omarchy/themes) by linear luminance and OLED RGB subpixel power
weighting, compares your active theme, gives honest IPS vs. OLED guidance,
and optionally runs a reversible live A/B theme measurement on battery.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time
import tomllib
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
from platform_inventory import classify_panel, temporary_measurement_guard


HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})(?:[0-9a-fA-F]{2})?$")


def parse_hex_rgb(value: str | None) -> tuple[float, float, float] | None:
    if not isinstance(value, str):
        return None
    m = HEX_RE.match(value.strip())
    if not m:
        return None
    h = m.group(1)
    return int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0


def srgb_to_linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def relative_luminance(rgb: tuple[float, float, float]) -> float:
    r, g, b = (srgb_to_linear(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def oled_subpixel_power(rgb: tuple[float, float, float]) -> float:
    """Estimate normalized OLED pixel power [0.0, 1.0] weighting blue ~2x red/green."""
    r, g, b = (srgb_to_linear(c) for c in rgb)
    return 0.25 * r + 0.25 * g + 0.50 * b


def score_palette(colors: dict) -> dict | None:
    """Compute luminance and OLED power index (0-100) from an Omarchy colors.toml dict."""
    bg_hex = colors.get("background") or colors.get("bg") or colors.get("color0")
    fg_hex = colors.get("foreground") or colors.get("fg") or colors.get("color7") or "#cccccc"
    accent_hex = colors.get("accent") or colors.get("color4") or fg_hex

    bg_rgb = parse_hex_rgb(bg_hex)
    fg_rgb = parse_hex_rgb(fg_hex)
    accent_rgb = parse_hex_rgb(accent_hex)
    if bg_rgb is None or fg_rgb is None or accent_rgb is None:
        return None

    bg_lum = relative_luminance(bg_rgb)
    fg_lum = relative_luminance(fg_rgb)
    accent_lum = relative_luminance(accent_rgb)

    # Typical desktop pixel coverage: ~88% background, ~7% text glyph strokes, ~5% accent/chrome.
    blended_lum = 0.88 * bg_lum + 0.07 * fg_lum + 0.05 * accent_lum
    blended_oled = (
        0.88 * oled_subpixel_power(bg_rgb)
        + 0.07 * oled_subpixel_power(fg_rgb)
        + 0.05 * oled_subpixel_power(accent_rgb)
    )
    oled_score = round(blended_oled * 100.0, 1)

    r_l, g_l, b_l = (srgb_to_linear(c) for c in bg_rgb)
    total_l = r_l + g_l + b_l
    blue_share = round(100.0 * b_l / total_l, 1) if total_l > 1e-6 else 0.0

    if oled_score <= 8.0 and bg_lum <= 0.005:
        tier = "oled-optimal"
    elif oled_score <= 18.0:
        tier = "dark-low"
    elif oled_score <= 38.0:
        tier = "dark-moderate"
    else:
        tier = "light"

    return {
        "background": f"#{HEX_RE.match(bg_hex.strip()).group(1).lower()}",
        "foreground": f"#{HEX_RE.match(fg_hex.strip()).group(1).lower()}",
        "accent": f"#{HEX_RE.match(accent_hex.strip()).group(1).lower()}",
        "bg_luminance_pct": round(bg_lum * 100.0, 2),
        "desktop_luminance_pct": round(blended_lum * 100.0, 1),
        "oled_power_index": oled_score,
        "bg_blue_share_pct": blue_share,
        "tier": tier,
    }


def _load_theme_colors(theme_dir: Path) -> dict | None:
    toml_path = theme_dir / "colors.toml"
    if not toml_path.is_file():
        return None
    try:
        data = tomllib.loads(toml_path.read_text(errors="replace"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    # Support either top-level keys or nested [colors] table.
    if isinstance(data.get("colors"), dict) and "background" not in data and "bg" not in data:
        return data["colors"]
    return data


def discover_themes(
    system_dir: Path = Path("/usr/share/omarchy/themes"),
    user_dir: Path | None = None,
    current_link: Path | None = None,
    current_name_path: Path | None = None,
) -> dict:
    """Discover and score Omarchy themes across system and user directories."""
    user_dir = user_dir if user_dir is not None else (Path.home() / ".config/omarchy/themes")

    active_name: str | None = None
    # Explicit current_link (used in tests/overrides) takes precedence; otherwise
    # check Omarchy 4's ~/.local/state/omarchy/current/theme.name & symlink, then
    # legacy ~/.config/omarchy/current/theme.
    if current_link is not None:
        if current_link.is_symlink() or current_link.exists():
            try:
                active_name = current_link.resolve().name
            except OSError:
                active_name = current_link.name
    else:
        name_path = current_name_path if current_name_path is not None else (Path.home() / ".local/state/omarchy/current/theme.name")
        if name_path.is_file():
            try:
                raw = name_path.read_text(errors="replace").strip()
                if raw:
                    active_name = raw
            except OSError:
                pass
        if not active_name:
            for candidate in (
                Path.home() / ".local/state/omarchy/current/theme",
                Path.home() / ".config/omarchy/current/theme",
            ):
                if candidate.is_symlink() or candidate.exists():
                    try:
                        active_name = candidate.resolve().name
                    except OSError:
                        active_name = candidate.name
                    if active_name:
                        break

    by_name: dict[str, tuple[str, Path]] = {}
    for source, root in (("system", system_dir), ("user", user_dir)):
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if entry.is_dir() and (entry / "colors.toml").is_file():
                by_name[entry.name] = (source, entry)

    themes: list[dict] = []
    for name, (source, path) in sorted(by_name.items()):
        colors = _load_theme_colors(path)
        if not colors:
            continue
        metrics = score_palette(colors)
        if not metrics:
            continue
        bg_dir = path / "backgrounds"
        bg_count = len([p for p in bg_dir.iterdir() if p.is_file()]) if bg_dir.is_dir() else 0
        themes.append(
            {
                "name": name,
                "source": source,
                "path": str(path),
                "active": name == active_name,
                "wallpapers": bg_count,
                **metrics,
            }
        )

    themes.sort(key=lambda t: (t["oled_power_index"], t["desktop_luminance_pct"], t["name"]))
    active_theme = next((t for t in themes if t["active"]), None)
    return {
        "active_theme": active_name,
        "active_metrics": active_theme,
        "themes": themes,
    }


def detect_panel_type() -> dict:
    edid_lines: list[str] = []
    drm = Path("/sys/class/drm")
    if drm.is_dir() and shutil.which("edid-decode"):
        for edid in sorted(drm.glob("card*-eDP-*/edid")):
            try:
                out = subprocess.check_output(["edid-decode", str(edid)], text=True, stderr=subprocess.DEVNULL, timeout=4)
                for line in out.splitlines():
                    if any(k in line for k in ("Manufacturer:", "Model", "Display Product Name:", "Alphanumeric Data String:")):
                        edid_lines.append(line.strip())
            except (OSError, subprocess.SubprocessError):
                pass
    prod = ""
    prod_path = Path("/sys/class/dmi/id/product_name")
    if prod_path.is_file():
        try:
            prod = prod_path.read_text(errors="replace").strip()
        except OSError:
            pass
    return classify_panel(edid_lines, prod)


def build_recommendations(discovered: dict, panel_info: dict) -> dict:
    """Produce honest, panel-aware theme recommendations."""
    panel_type = panel_info.get("panel_type", "unknown")
    themes = discovered.get("themes", [])
    active = discovered.get("active_metrics")
    top_oled = [t for t in themes if t["tier"] in ("oled-optimal", "dark-low")][:5]

    if panel_type == "ips":
        guidance = (
            "Your internal panel appears to be IPS LCD. On IPS displays, backlight brightness "
            "dominates screen power — dark vs. light themes save ~0 W at the same brightness. "
            "Keep any Omarchy theme you enjoy and focus on backlight brightness and idle dimming."
        )
        recommend_switch = False
    elif panel_type == "oled":
        if active and active["oled_power_index"] > 20.0:
            guidance = (
                f"Your panel appears to be OLED and your active theme '{active['name']}' has an "
                f"OLED Power Index of {active['oled_power_index']}/100 ({active['tier']}). "
                "Switching to a pitch-black or dark-low theme on battery (and avoiding bright/blue wallpapers) "
                "can save measurable display watts — verify with --measure-live."
            )
            recommend_switch = True
        elif active:
            guidance = (
                f"Your active theme '{active['name']}' is already OLED-friendly "
                f"(OLED Power Index {active['oled_power_index']}/100, {active['tier']}). "
                "Focus on brightness, refresh rate/VRR, and dark wallpapers/webpages."
            )
            recommend_switch = False
        else:
            guidance = (
                "Your panel appears to be OLED. Lower OLED Power Index themes (especially near-#000000 "
                "backgrounds and warm/low-blue accents) reduce emissive pixel power."
            )
            recommend_switch = bool(top_oled)
    else:
        guidance = (
            "Panel type could not be verified automatically from EDID. If your laptop has an OLED "
            "display, the ranked themes below show which Omarchy palettes minimize emissive pixel power "
            "(verify with --measure-live). On IPS LCD, theme polarity saves ~0 W at matched brightness."
        )
        recommend_switch = bool(active and active["oled_power_index"] > 35.0)

    return {
        "panel": panel_info,
        "recommend_theme_experiment": recommend_switch,
        "guidance": guidance,
        "top_efficient_themes": [
            {
                "name": t["name"],
                "oled_power_index": t["oled_power_index"],
                "background": t["background"],
                "tier": t["tier"],
            }
            for t in top_oled
        ],
    }


def _set_omarchy_theme(name: str) -> bool:
    if shutil.which("omarchy-theme-set"):
        res = subprocess.run(["omarchy-theme-set", name], capture_output=True, text=True)
        return res.returncode == 0
    if shutil.which("omarchy"):
        res = subprocess.run(["omarchy", "theme", "set", name], capture_output=True, text=True)
        return res.returncode == 0
    return False


def measure_live_themes(
    theme_a: str,
    theme_b: str,
    original_theme: str | None,
    settle_secs: int = 25,
    sample_secs: int = 45,
    interval: float = 2.0,
) -> dict:
    """Reversibly A/B measure two installed Omarchy themes at matched brightness."""
    bats = discover_system_batteries()
    st, initial_w = battery_watts_sample(bats)
    if st != "Discharging" or initial_w is None:
        raise RuntimeError(f"Battery must be discharging for live theme A/B test (current state: {st}).")
    full_wh = total_full_wh(battery_metadata(bats))

    restore_target = original_theme or theme_a
    interrupted = False

    def handle_sig(_signum, _frame):
        nonlocal interrupted
        interrupted = True
        raise KeyboardInterrupt()

    total_secs = 3 * (settle_secs + sample_secs)
    print(
        f"Live Omarchy Theme A/B Test: '{theme_a}' vs '{theme_b}'\n"
        f"  Plan: A -> B -> A ({total_secs // 60}m {total_secs % 60}s total; {settle_secs}s settle + {sample_secs}s sample each)\n"
        f"  Tip: Keep brightness and visible windows unchanged. Ctrl+C safely restores '{restore_target}'.",
        flush=True,
    )
    check_background_quiet_preflight()
    prev_sigterm = signal.signal(signal.SIGTERM, handle_sig)
    results: list[dict] = []
    with temporary_measurement_guard():
        try:
            # A -> B -> A sequence checks for drift and ensures exact restoration.
            for idx, (label, theme_name) in enumerate((("baseline_a", theme_a), ("candidate_b", theme_b), ("verify_a", theme_a)), 1):
                if not _set_omarchy_theme(theme_name):
                    raise RuntimeError(f"Failed to switch Omarchy theme to '{theme_name}'.")
                print(f"[Step {idx}/3 · {label}] Switched to '{theme_name}'. Settling {settle_secs}s...", flush=True)
                stats = sample_battery_window_guarded(
                    bats,
                    settle_secs,
                    sample_secs,
                    interval=interval,
                    max_retries=1,
                    label=f"{label}:{theme_name}",
                )
                med = stats["watts_median"]
                results.append(
                    {
                        "phase": label,
                        "theme": theme_name,
                        "samples": stats["samples"],
                        "watts_median": med,
                        "quality": stats["quality"],
                        "retried": stats["retried"],
                    }
                )
                tag = " [noisy]" if not stats["quality"]["clean"] else ""
                print(f"[Step {idx}/3 · {label}] '{theme_name}': median={med} W ({stats['samples']} samples){tag}", flush=True)
        finally:
            signal.signal(signal.SIGTERM, prev_sigterm)
            if restore_target:
                _set_omarchy_theme(restore_target)

    w_a1 = results[0]["watts_median"]
    w_b = results[1]["watts_median"]
    w_a2 = results[2]["watts_median"]
    w_a = round((w_a1 + w_a2) / 2.0, 2) if (w_a1 is not None and w_a2 is not None) else w_a1
    delta_w = round(w_b - w_a, 2) if (w_a is not None and w_b is not None) else None
    hrs_delta = hours_gained(full_wh, w_a, w_b) if (w_a is not None and w_b is not None) else None
    drift_w = round(abs(w_a2 - w_a1), 2) if (w_a1 is not None and w_a2 is not None) else None
    noisy_phases = [r["phase"] for r in results if not (r.get("quality") or {}).get("clean", True)]
    low_confidence = bool(noisy_phases) or (drift_w is not None and drift_w >= 0.4)
    return {
        "restored_theme": restore_target,
        "interrupted": interrupted,
        "phases": results,
        "theme_a": theme_a,
        "theme_b": theme_b,
        "theme_a_avg_w": w_a,
        "theme_b_w": w_b,
        "baseline_drift_w": drift_w,
        "noisy_phases": noisy_phases,
        "confidence": "low" if low_confidence else "high",
        "delta_b_minus_a_w": delta_w,
        "estimated_hours_change": hrs_delta,
        "caveat": "Keep brightness, wallpaper, and visible windows identical; small deltas (<0.15 W) may be EC noise.",
    }


def format_human(report: dict) -> str:
    import os
    cmd = os.environ.get("OMARCHY_WATTS_CMD") or "omarchy-watts-tune"
    lines: list[str] = []
    rec = report["recommendations"]
    panel = rec["panel"]
    lines.append(f"Omarchy Theme Power Audit  (panel: {panel['panel_type'].upper()}, confidence: {panel['confidence']})")
    lines.append("=" * 74)
    lines.append(rec["guidance"])

    themes = report["discovered"]["themes"]
    active = report["discovered"].get("active_metrics")
    top = rec.get("top_efficient_themes") or []

    if active:
        lines.append("")
        lines.append(
            f"Active theme: {active['name']}  ({active['tier']}, OLED Index {active['oled_power_index']}/100, bg {active['background']})"
        )
        if top and top[0]["name"] != active["name"] and panel["panel_type"] != "ips":
            best = top[0]
            lines.append(
                f"Most OLED-efficient installed: {best['name']}  ({best['tier']}, OLED Index {best['oled_power_index']}/100, bg {best['background']})"
            )

    if not themes:
        lines.append("")
        lines.append("No Omarchy themes with colors.toml found in /usr/share/omarchy/themes or ~/.config/omarchy/themes.")
        return "\n".join(lines)

    lines.append("")
    lines.append("Installed Omarchy Themes  (OLED Idx: 0 = pitch black / lowest OLED draw, 100 = bright white)")
    lines.append(f"{'Theme':<24} {'BG':<9} {'OLED Idx':>8} {'Lum%':>6} {'Blue%':>6} {'Tier':<14} {'Active'}")
    lines.append("-" * 74)
    for t in themes:
        mark = "* current" if t["active"] else ""
        lines.append(
            f"{t['name']:<24} {t['background']:<9} {t['oled_power_index']:>8.1f} "
            f"{t['desktop_luminance_pct']:>5.1f}% {t['bg_blue_share_pct']:>5.1f}% {t['tier']:<14} {mark}"
        )

    if report.get("live_measurement"):
        lm = report["live_measurement"]
        lines.append("")
        lines.append(
            f"Live A/B Result: '{lm['theme_a']}' = {lm['theme_a_avg_w']} W  vs.  '{lm['theme_b']}' = {lm['theme_b_w']} W  "
            f"(delta: {lm['delta_b_minus_a_w']} W, est. hours change: {lm['estimated_hours_change']} h)"
        )
        if lm.get("confidence") == "low":
            lines.append(
                f"Warning: Low confidence (background noise or baseline drift {lm.get('baseline_drift_w')} W) — re-run on a quieter desktop before deciding."
            )
        lines.append(f"Restored original theme: {lm['restored_theme']}")
    elif top and active and top[0]["name"] != active["name"] and panel["panel_type"] != "ips" and os.environ.get("OMARCHY_WATTS_WIZARD") != "1":
        best_name = top[0]["name"]
        lines.append("")
        lines.append("Try It:")
        lines.append(f"  Switch theme:         omarchy-theme-set {best_name}")
        lines.append(f"  Measure real A/B W:   {cmd} themes --measure-live {active['name']} {best_name}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit Omarchy themes for OLED/IPS display power impact.")
    parser.add_argument("--panel-type", choices=("auto", "oled", "ips", "unknown"), default="auto")
    parser.add_argument("--system-dir", type=Path, default=Path("/usr/share/omarchy/themes"))
    parser.add_argument("--user-dir", type=Path, default=None)
    parser.add_argument("--measure-live", nargs=2, metavar=("THEME_A", "THEME_B"),
                        help="Reversibly A/B measure two installed themes on battery (restores original)")
    parser.add_argument("--settle-secs", type=int, default=25)
    parser.add_argument("--sample-secs", type=int, default=45)
    parser.add_argument("--out", type=Path, default=None, help="Optionally write structured JSON report to this path")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args()

    try:
        discovered = discover_themes(system_dir=args.system_dir, user_dir=args.user_dir)
        panel_info = (
            detect_panel_type()
            if args.panel_type == "auto"
            else {"panel_type": args.panel_type, "confidence": "user", "evidence": ["cli"]}
        )
        recs = build_recommendations(discovered, panel_info)
        live = None
        if args.measure_live:
            live = measure_live_themes(
                args.measure_live[0],
                args.measure_live[1],
                discovered.get("active_theme"),
                settle_secs=args.settle_secs,
                sample_secs=args.sample_secs,
            )

        report = {"discovered": discovered, "recommendations": recs, "live_measurement": live}
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(report, indent=2) + "\n")
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(format_human(report))
    except KeyboardInterrupt:
        print("\nCanceled — original Omarchy theme restored.", file=sys.stderr)
        raise SystemExit(130)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
