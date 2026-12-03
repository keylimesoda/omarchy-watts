#!/usr/bin/env python3
"""Component-based idle wattage target catalog & hardware-profile estimator.

Builds an honest, transparent idle wattage target range (at ~30% indoor display
brightness on a quiet desktop) from observable hardware components rather than
vague marketing categories:
  1. CPU silicon family & TDP tier (/proc/cpuinfo)
  2. GPU topology (integrated vs. hybrid/discrete PCI GPUs)
  3. Internal display diagonal size, resolution, refresh rate, and panel type
  4. Active external displays (if any)

Designed as a clean, inspectable catalog that both `doctor.py` and the
`omarchy-watts` bar service (`Service.qml`) share as a single source of truth.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
from pathlib import Path

from platform_inventory import classify_panel


# ---------------------------------------------------------------------------
# Bootstrap Hardware Power Catalog (extensible, strictly additive)
# ---------------------------------------------------------------------------
# Every component contributes its own real idle watt budget so the rows in the
# breakdown literally sum to the total Target idle (quiet Linux desktop at
# ~30% indoor brightness, Wi-Fi power_save enabled, dGPU suspended if present).
#
#   Total Target = Platform/SoC + Internal Display (+ Refresh / 4K / dGPU / Ext)
#
# Ordered from most specific silicon match to broadest fallback.

CPU_CATALOG: list[dict] = [
    {
        "id": "apple-silicon",
        "label": "Apple Silicon",
        "patterns": (r"\bapple\b", r"\bm[1-4]\s*(pro|max|ultra)?\b"),
        "base_low_w": 1.1,
        "base_high_w": 1.8,
    },
    {
        "id": "intel-lunar-lake",
        "label": "Intel Lunar Lake",
        "patterns": (r"\bultra\s+[579]\s+2\d{2}v\b",),
        "base_low_w": 1.1,
        "base_high_w": 1.8,
    },
    {
        "id": "intel-panther-lake",
        "label": "Intel Panther Lake",
        "patterns": (r"\bultra\s+x?[3579]\s+3\d{2}[a-z]?\b",),
        "base_low_w": 1.3,
        "base_high_w": 2.1,
    },
    {
        "id": "intel-core-ultra-u",
        "label": "Intel Core Ultra U",
        "patterns": (r"\bultra\s+[579]\s+[12]\d{2}u\b",),
        "base_low_w": 1.9,
        "base_high_w": 2.8,
    },
    {
        "id": "intel-core-ultra-hx",
        "label": "Intel Core Ultra HX",
        "patterns": (r"\bultra\s+x?[579]\s+\d{3}hx\b",),
        "base_low_w": 3.9,
        "base_high_w": 5.8,
    },
    {
        "id": "intel-core-ultra-h",
        "label": "Intel Core Ultra H",
        "patterns": (r"\bultra\s+[579]\s+[12]\d{2}h\b",),
        "base_low_w": 2.5,
        "base_high_w": 3.6,
    },
    {
        "id": "intel-core-ultra-generic",
        "label": "Intel Core Ultra",
        "patterns": (r"core(?:\(tm\))?\s+ultra",),
        "base_low_w": 1.7,
        "base_high_w": 2.8,
    },
    {
        "id": "amd-ryzen-ai",
        "label": "AMD Ryzen AI",
        "patterns": (r"\bryzen\s+ai\b",),
        "base_low_w": 1.7,
        "base_high_w": 2.6,
    },
    {
        "id": "amd-ryzen-hx",
        "label": "AMD Ryzen HX",
        "patterns": (r"\bryzen\s+[579]\s+\d{4}hx\b",),
        "base_low_w": 3.9,
        "base_high_w": 5.8,
    },
    {
        "id": "amd-ryzen-hs",
        "label": "AMD Ryzen HS",
        "patterns": (r"\bryzen\s+[579]\s+\d{4}hs\b",),
        "base_low_w": 2.7,
        "base_high_w": 4.0,
    },
    {
        "id": "amd-ryzen-u",
        "label": "AMD Ryzen U",
        "patterns": (r"\bryzen\s+[3579]\s+\d{4}u\b", r"\bryzen\s+pro\s+\d{4}u\b"),
        "base_low_w": 2.1,
        "base_high_w": 3.1,
    },
    {
        "id": "intel-core-p",
        "label": "Intel P-series",
        "patterns": (r"\bi[3579]-1[23]\d{2}p\b",),
        "base_low_w": 2.7,
        "base_high_w": 3.8,
    },
    {
        "id": "intel-core-h",
        "label": "Intel H-series",
        "patterns": (r"\bi[579]-\d{4,5}h[xk]?\b",),
        "base_low_w": 3.7,
        "base_high_w": 5.6,
    },
    {
        "id": "intel-11-13-u",
        "label": "Intel 11–13th Gen U",
        "patterns": (
            r"\bi[357]-1[123]\d{2}(?:u|g[47])\b",
            r"\b1[123]th\s+gen\b.*\bi[357]\b",
        ),
        "base_low_w": 1.9,
        "base_high_w": 2.8,
    },
    {
        "id": "intel-8-10-u",
        "label": "Intel 8–10th Gen U",
        "patterns": (
            r"\bi[357]-(?:8|9|10)\d{3}(?:u|g[147]|y)\b",
            r"\b(?:8|9|10)th\s+gen\b.*\bi[357]\b",
        ),
        "base_low_w": 2.5,
        "base_high_w": 3.6,
    },
]

FALLBACK_CPU: dict = {
    "id": "generic-laptop",
    "label": "Linux Laptop CPU",
    "base_low_w": 2.5,
    "base_high_w": 3.8,
}


# Internal display power budgets at ~30% indoor brightness (additive with Platform/SoC).
DISPLAY_SIZE_TIERS: list[tuple[float, float, float, str]] = [
    # (max_inches, disp_low_w, disp_high_w, label)
    (13.5, 0.9, 1.4, "compact panel"),
    (14.9, 1.1, 1.7, '14" class panel'),
    (16.9, 1.4, 2.3, '15–16" class panel'),
    (99.0, 1.7, 2.8, '17"+ class panel'),
]
DEFAULT_DISPLAY_BUDGET: tuple[float, float] = (0.9, 1.4)


def match_cpu_catalog(cpu_model: str) -> dict:
    """Match a /proc/cpuinfo model string to the most specific CPU catalog entry."""
    raw = (cpu_model or "").strip()
    low = raw.lower()
    for entry in CPU_CATALOG:
        if any(re.search(pat, low) for pat in entry["patterns"]):
            label = entry["label"]
            # Refine Intel 11–13th Gen label with exact generation if present.
            if entry["id"] == "intel-11-13-u":
                m_gen = re.search(r"\b(1[123])th\s+gen\b", low) or re.search(r"\bi[357]-(1[123])\d{2}", low)
                if m_gen:
                    label = f"Intel {m_gen.group(1)}th Gen U"
            elif entry["id"] == "intel-core-p":
                m_gen = re.search(r"\bi[3579]-(1[23])\d{2}p\b", low)
                if m_gen:
                    label = f"Intel {m_gen.group(1)}th Gen P"
            return {
                "id": entry["id"],
                "label": label,
                "base_low_w": float(entry["base_low_w"]),
                "base_high_w": float(entry["base_high_w"]),
            }
    return dict(FALLBACK_CPU)


def parse_monitors_from_inventory(pi: dict) -> dict:
    """Extract internal panel size/resolution/refresh and external monitor count from hyprctl JSON."""
    mon_cmd = pi.get("monitors")
    stdout = mon_cmd.get("stdout", "") if isinstance(mon_cmd, dict) else ""
    if not stdout.strip():
        return {
            "internal_inches": None,
            "internal_refresh_hz": None,
            "internal_pixels": None,
            "external_count": 0,
            "make": "",
        }
    try:
        monitors = json.loads(stdout)
    except json.JSONDecodeError:
        return {
            "internal_inches": None,
            "internal_refresh_hz": None,
            "internal_pixels": None,
            "external_count": 0,
            "make": "",
        }

    active = [m for m in monitors if isinstance(m, dict) and not m.get("disabled")]
    if not active:
        active = [m for m in monitors if isinstance(m, dict)]

    internal = next(
        (m for m in active if str(m.get("name") or "").lower().startswith(("edp", "lvds", "dsi"))),
        active[0] if len(active) == 1 else None,
    )
    externals = [m for m in active if m is not internal]

    inches = None
    refresh_hz = None
    pixels = None
    make = ""
    if internal:
        pw = float(internal.get("physicalWidth") or 0)
        ph = float(internal.get("physicalHeight") or 0)
        if pw > 100 and ph > 60:
            inches = round(math.hypot(pw, ph) / 25.4, 1)
        rr = internal.get("refreshRate")
        if isinstance(rr, (int, float)) and rr > 0:
            refresh_hz = float(rr)
        w = int(internal.get("width") or 0)
        h = int(internal.get("height") or 0)
        if w > 0 and h > 0:
            pixels = (w, h)
        make = str(internal.get("make") or "")

    return {
        "internal_inches": inches,
        "internal_refresh_hz": refresh_hz,
        "internal_pixels": pixels,
        "external_count": len(externals),
        "make": make,
    }


def estimate_component_target(snap: dict) -> dict:
    """Compute a transparent, component-derived idle target & efficiency score."""
    hw = snap.get("hardware") or {}
    pi = snap.get("platform_inventory") or {}
    disp = snap.get("display") or {}
    sampling = snap.get("sampling") or {}
    gpu_power = pi.get("gpu_power") or {}

    cpu_str = str(hw.get("cpu") or "")
    cpu_entry = match_cpu_catalog(cpu_str)
    low_w = cpu_entry["base_low_w"]
    high_w = cpu_entry["base_high_w"]

    breakdown: list[dict] = [
        {
            "component": "CPU",
            "detail": cpu_entry["label"],
            "low_w": low_w,
            "high_w": high_w,
            "kind": "base",
        }
    ]
    notes: list[str] = []

    # 1. GPU topology
    hybrid_gpu = bool(gpu_power.get("hybrid_gpu"))
    if hybrid_gpu:
        low_w += 0.8
        high_w += 1.5
        breakdown.append({"component": "GPU", "detail": "Hybrid / dGPU platform", "low_w": 0.8, "high_w": 1.5, "kind": "add"})
        notes.append("Assumes dedicated GPU stays asleep (D3cold) on battery")

    # 2. Internal display size, resolution, refresh rate, and panel type
    mon = parse_monitors_from_inventory(pi)
    inches = mon["internal_inches"]
    refresh_hz = mon["internal_refresh_hz"]
    pixels = mon["internal_pixels"]
    external_count = mon["external_count"]
    panel_type = (disp.get("panel_classification") or {}).get("panel_type", "unknown")

    panel_suffix = f" {panel_type.upper()}" if panel_type in ("ips", "oled") else ""
    hz_suffix = f" · {int(round(refresh_hz))} Hz" if (refresh_hz is not None and refresh_hz < 75.0) else ""
    if inches is not None:
        for max_in, disp_l, disp_h, _tier_lbl in DISPLAY_SIZE_TIERS:
            if inches <= max_in:
                low_w += disp_l
                high_w += disp_h
                breakdown.append({
                    "component": "Display",
                    "detail": f'{int(round(inches))}"{panel_suffix}{hz_suffix}',
                    "low_w": disp_l,
                    "high_w": disp_h,
                })
                break
    else:
        disp_l, disp_h = DEFAULT_DISPLAY_BUDGET
        low_w += disp_l
        high_w += disp_h
        breakdown.append({
            "component": "Display",
            "detail": f"Internal{panel_suffix} display",
            "low_w": disp_l,
            "high_w": disp_h,
        })

    if refresh_hz is not None:
        if refresh_hz >= 110.0:
            low_w += 0.3
            high_w += 0.6
            breakdown.append({"component": "Refresh", "detail": f"{int(round(refresh_hz))} Hz refresh", "low_w": 0.3, "high_w": 0.6, "kind": "add"})
        elif refresh_hz >= 75.0:
            low_w += 0.1
            high_w += 0.3
            breakdown.append({"component": "Refresh", "detail": f"{int(round(refresh_hz))} Hz refresh", "low_w": 0.1, "high_w": 0.3, "kind": "add"})

    if pixels is not None and (pixels[0] * pixels[1]) >= 7_500_000:
        # 4K / UHD+ class display
        low_w += 0.3
        high_w += 0.5
        breakdown.append({"component": "Resolution", "detail": f"{pixels[0]}×{pixels[1]} panel", "low_w": 0.3, "high_w": 0.5, "kind": "add"})

    if external_count > 0:
        add_l = round(0.8 * external_count, 1)
        add_h = round(1.5 * external_count, 1)
        low_w += add_l
        high_w += add_h
        noun = "External display" if external_count == 1 else f"{external_count} external displays"
        breakdown.append({"component": "External", "detail": noun, "low_w": add_l, "high_w": add_h, "kind": "add"})
        notes.append(f"Includes +{add_l:.1f}–{add_h:.1f} W for active {noun.lower()}")

    if panel_type == "oled":
        notes.append("Dark themes help OLED hit the lower end of this range")

    # Brightness context (informational — doesn't inflate the hardware goal)
    backlights = disp.get("backlights") or []
    cur_bright = backlights[0].get("pct") if backlights and isinstance(backlights[0], dict) else None
    if isinstance(cur_bright, (int, float)) and cur_bright >= 60.0:
        notes.append(f"Current brightness ({int(round(cur_bright))}%) adds extra draw vs. ~30% indoor baseline")

    low_w = round(low_w, 1)
    high_w = round(high_w, 1)

    # Build a crisp, concrete component label instead of a vague product category.
    parts = [cpu_entry["label"]]
    if hybrid_gpu:
        parts.append("Hybrid GPU")
    panel_bits: list[str] = []
    if inches is not None:
        panel_bits.append(f'{int(round(inches))}"')
    if panel_type in ("ips", "oled"):
        panel_bits.append(panel_type.upper())
    if refresh_hz is not None:
        panel_bits.append(f"{int(round(refresh_hz))} Hz")
    if panel_bits:
        parts.append(" ".join(panel_bits))
    if external_count > 0:
        parts.append(f"+{external_count} ext")
    class_label = " · ".join(parts)

    # Compute live score when discharging
    states = sampling.get("states") or []
    on_battery = "Discharging" in states
    watts = sampling.get("watts_median")

    score_pct: int | None = None
    tier: str | None = None
    status_line = f"{low_w:.1f}–{high_w:.1f} W quiet idle on battery"
    gap_to_low: float | None = None
    gap_to_high: float | None = None

    if on_battery and isinstance(watts, (int, float)):
        w = float(watts)
        gap_to_low = round(max(0.0, w - low_w), 2)
        gap_to_high = round(max(0.0, w - high_w), 2)
        if w <= low_w:
            score_pct = 100
            tier = "target-crushed"
            status_line = f"Hardware floor reached! ({w:.1f} W)"
        elif w <= high_w:
            span = max(0.1, high_w - low_w)
            score_pct = min(99, max(85, round(85 + 14 * (high_w - w) / span)))
            tier = "in-target"
            status_line = f"In the zone ({gap_to_low:.1f} W from your {low_w:.1f} W floor)"
        elif w <= high_w + 2.5:
            score_pct = min(84, max(55, round(84 - 29 * (w - high_w) / 2.5)))
            tier = "close"
            status_line = f"{gap_to_high:.1f} W from the target zone"
        else:
            score_pct = max(10, round(54 - (w - (high_w + 2.5)) * 6))
            tier = "high"
            status_line = f"{gap_to_high:.1f} W above target — room to save!"

    return {
        "hardware_class": cpu_entry["id"],
        "class_label": class_label,
        "target_low_w": low_w,
        "target_high_w": high_w,
        "score_pct": score_pct,
        "tier": tier,
        "gap_to_low_w": gap_to_low,
        "gap_to_high_w": gap_to_high,
        "status_line": status_line,
        "breakdown": breakdown,
        "notes": notes,
    }


def probe_live_target() -> dict:
    """Fast (~20ms) zero-root hardware probe for Service.qml startup."""
    cpu = ""
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        for ln in cpuinfo.read_text(errors="replace").splitlines():
            if ln.lower().startswith("model name"):
                cpu = ln.split(":", 1)[1].strip()
                break

    product = ""
    prod_path = Path("/sys/class/dmi/id/product_version")
    if prod_path.is_file():
        try:
            product = prod_path.read_text(errors="replace").strip()
        except OSError:
            pass

    gpus = 0
    pci_root = Path("/sys/bus/pci/devices")
    if pci_root.is_dir():
        for dev in pci_root.iterdir():
            cls_file = dev / "class"
            if cls_file.is_file():
                try:
                    cls = cls_file.read_text(errors="replace").strip()[:6]
                    if cls in ("0x0300", "0x0302"):
                        gpus += 1
                except OSError:
                    pass

    monitors_stdout = ""
    if shutil.which("hyprctl"):
        res = subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            monitors_stdout = res.stdout

    edid_lines: list[str] = []
    if shutil.which("edid-decode"):
        drm_root = Path("/sys/class/drm")
        if drm_root.is_dir():
            for conn in sorted(drm_root.glob("card*-eDP-*")):
                edid = conn / "edid"
                if edid.is_file():
                    res = subprocess.run(["edid-decode", str(edid)], capture_output=True, text=True, check=False)
                    if res.returncode == 0:
                        edid_lines.extend(
                            line.strip()
                            for line in res.stdout.splitlines()
                            if any(
                                k in line
                                for k in ("Manufacturer:", "Model", "Display Product Name:", "Alphanumeric Data String:")
                            )
                        )
                    break

    panel_cls = classify_panel(edid_lines, product)
    snap = {
        "hardware": {"cpu": cpu, "product": product},
        "platform_inventory": {
            "gpu_power": {"hybrid_gpu": gpus > 1},
            "monitors": {"stdout": monitors_stdout},
        },
        "display": {"panel_classification": panel_cls, "backlights": []},
        "sampling": {},
    }
    return estimate_component_target(snap)


def main() -> None:
    parser = argparse.ArgumentParser(description="Component-based laptop idle wattage target estimator.")
    parser.add_argument("--live", action="store_true", help="Probe this laptop's live hardware components")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args()

    res = probe_live_target()
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Hardware: {res['class_label']}")
        print(f"Target:   {res['target_low_w']:.1f}–{res['target_high_w']:.1f} W quiet idle on battery")
        for item in res["breakdown"]:
            print(f"  - {item['component']}: {item['detail']} ({item['low_w']:.1f}–{item['high_w']:.1f} W)")


if __name__ == "__main__":
    main()
