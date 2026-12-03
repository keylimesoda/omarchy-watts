#!/usr/bin/env python3
"""Fast zero-root Battery Efficiency Doctor & Shareable Hardware Card generator.

Composes snapshot.py, platform_inventory.py, and audit-themes.py into graded,
actionable findings (QUICK_WIN, ADVISORY, NEEDS_AUDIT, PASS) in seconds, even
when static checks are run on AC power.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

from battery import hours_at_watts, total_full_wh
from snapshot import collect_snapshot


SCRIPTS_DIR = Path(__file__).resolve().parent


def _load_audit_themes():
    spec = importlib.util.spec_from_file_location("audit_themes", SCRIPTS_DIR / "audit-themes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_active_power_services(power_services: dict | None) -> list[str]:
    stdout = (power_services or {}).get("stdout", "")
    active: list[str] = []
    cur_id = None
    cur_state = None
    for line in stdout.splitlines():
        if not line.strip():
            if cur_id and cur_state == "active":
                active.append(cur_id)
            cur_id = cur_state = None
            continue
        if line.startswith("Id="):
            cur_id = line.split("=", 1)[1].strip()
        elif line.startswith("ActiveState="):
            cur_state = line.split("=", 1)[1].strip()
    if cur_id and cur_state == "active":
        active.append(cur_id)
    return active


def analyze_report(snap: dict, theme_report: dict | None = None) -> dict:
    """Turn a snapshot + optional theme audit into structured, graded findings."""
    findings: list[dict] = []

    def add(fid: str, severity: str, title: str, detail: str, *, recipe: str | None = None,
            tool: str | None = None, est_impact: str | None = None) -> None:
        findings.append(
            {
                "id": fid,
                "severity": severity,  # QUICK_WIN | ADVISORY | NEEDS_AUDIT | PASS
                "title": title,
                "detail": detail,
                "recipe": recipe,
                "tool": tool,
                "est_impact": est_impact,
            }
        )

    hw = snap.get("hardware", {})
    pi = snap.get("platform_inventory", {})
    policies = snap.get("power_policies", {})
    sampling = snap.get("sampling", {})
    disp = snap.get("display", {})
    omarchy = snap.get("omarchy", {})
    bats = snap.get("batteries", [])

    states = sampling.get("states", [])
    has_battery = bool(bats)
    on_battery = "Discharging" in states
    watts = sampling.get("watts_median")
    full_wh = sampling.get("total_full_wh") or total_full_wh(bats)

    if not has_battery:
        add(
            "power-source",
            "ADVISORY",
            "No system battery detected (desktop/VM — static checks only)",
            "Battery discharge measurements require a Linux laptop battery under /sys/class/power_supply/.",
        )
    elif not on_battery:
        add(
            "power-source",
            "ADVISORY",
            "Plugged into AC power (static configuration checks only)",
            "Battery sensors only measure discharge when unplugged. Unplug AC to measure live watts, display curves, or workspace A/B tests.",
        )

    # 1. Wi-Fi power saving
    wifi = policies.get("wifi_power_save") or {}
    wifi_off = [iface for iface, state in wifi.items() if "off" in str(state).lower()]
    if wifi_off:
        add(
            "wifi-powersave",
            "QUICK_WIN",
            f"Wi-Fi power saving is OFF ({', '.join(wifi_off)})",
            "Leaving Wi-Fi power_save off commonly leaks 1–2 W continuously on idle wireless cards.",
            recipe="wifi-powersave",
            est_impact="1.0–2.0 W",
        )
    elif wifi:
        add("wifi-powersave", "PASS", "Wi-Fi power saving is ON", f"Interfaces: {', '.join(wifi.keys())}.")

    # 2. NVMe PCI runtime PM
    nvme_on = [n for n in (policies.get("nvme") or []) if n.get("pci_power_control") == "on"]
    if nvme_on:
        names = ", ".join(f"{n.get('name')} ({n.get('bdf')})" for n in nvme_on)
        add(
            "nvme-runtime-pm",
            "QUICK_WIN",
            f"NVMe PCI runtime PM is 'on' instead of 'auto' ({names})",
            "Device-specific udev rule allows PCIe runtime PM while keeping NVMe APST intact.",
            recipe="nvme-runtime-pm",
            est_impact="0.2–0.8 W",
        )
    elif policies.get("nvme"):
        add("nvme-runtime-pm", "PASS", "NVMe PCI runtime PM is 'auto'", "All detected NVMe controllers allow runtime PM.")

    # 3. Omarchy idle / animated screensaver
    idle_cfg = omarchy.get("idle") or {}
    screensaver = idle_cfg.get("screensaver")
    lock_secs = idle_cfg.get("lock")
    if (isinstance(screensaver, (int, float)) and screensaver > 0) or (
        isinstance(lock_secs, (int, float)) and lock_secs > 300
    ):
        add(
            "omarchy-idle",
            "QUICK_WIN",
            f"Omarchy idle timers can be tightened (screensaver={screensaver}s, lock={lock_secs}s)",
            "Animated screensavers keep the GPU and display awake. Recommended: screensaver=0, lock=180.",
            recipe="omarchy-idle",
            est_impact="High on idle pauses",
        )
    elif idle_cfg:
        add("omarchy-idle", "PASS", "Omarchy idle timers look efficient", f"screensaver={screensaver}s, lock={lock_secs}s.")

    # 4. Pre-lock idle-dim Omarchy service plugin
    user_plugins = omarchy.get("user_plugins") or []
    idle_dim_plugin = next(
        (
            p.get("id")
            for p in user_plugins
            if p.get("enabled")
            and (p.get("id") == "local.idle-dim" or str(p.get("id") or "").endswith(".idle-dim"))
        ),
        None,
    )
    has_backlight = bool(disp.get("backlights"))
    if has_backlight and not idle_dim_plugin:
        add(
            "idle-dim-service",
            "QUICK_WIN",
            "No pre-lock backlight dimmer enabled (local.idle-dim)",
            "Dimming the panel to 10% after 60s idle (respecting media/Stay Awake) saves substantial display watts between pauses.",
            recipe="idle-dim-service",
            est_impact="1.0–3.0 W during pauses",
        )
    elif idle_dim_plugin:
        add("idle-dim-service", "PASS", f"Pre-lock idle dimming ({idle_dim_plugin}) is enabled", "Auto-dims internal backlight after idle.")

    # 5. Hyprland VFR
    h_opts = pi.get("hyprland_options") or {}
    if h_opts.get("misc:vfr") in (0, False):
        add(
            "hyprland-vfr",
            "QUICK_WIN",
            "Hyprland misc:vfr (Variable Frame Rate) is disabled",
            "With VFR off, Hyprland redraws frames continuously even on a static desktop, blocking GPU sleep.",
            recipe="hyprland-vfr",
            est_impact="1.0–3.0 W",
        )
    elif h_opts.get("misc:vfr") in (1, True):
        add("hyprland-vfr", "PASS", "Hyprland Variable Frame Rate (misc:vfr) is enabled", "Static frames avoid needless GPU wakeups.")

    # 6. Power profile
    ppd_mode = (policies.get("powerprofilesctl") or "").strip()
    if ppd_mode and ppd_mode != "power-saver" and on_battery:
        add(
            "power-profile-saver",
            "QUICK_WIN",
            f"Power profile is '{ppd_mode}' while on battery",
            "Switching to 'power-saver' sets power-oriented EPP and platform profile on most Intel and AMD laptops.",
            recipe="power-profile-saver",
            est_impact="0.5–2.0 W",
        )
    elif ppd_mode == "power-saver":
        add("power-profile-saver", "PASS", "Power profile is 'power-saver'", "CPU EPP / ACPI platform profile is tuned for battery.")

    # 7. Competing power managers
    active_svcs = _parse_active_power_services(pi.get("power_services"))
    owners = [s for s in active_svcs if s in (
        "power-profiles-daemon.service", "tlp.service", "tuned-ppd.service", "auto-cpufreq.service", "system76-power.service"
    )]
    if len(owners) > 1:
        add(
            "power-service-conflict",
            "ADVISORY",
            f"Multiple power-policy daemons active: {', '.join(owners)}",
            "Competing policy managers can overwrite CPU EPP/platform_profile unpredictably. Keep one policy owner (thermald/intel-lpmd can coexist).",
        )

    # 8. Hybrid / NVIDIA dGPU awake (huge Linux laptop drain!)
    gpu_power = pi.get("gpu_power") or {}
    active_dgpus = gpu_power.get("active_dgpus") or []
    if gpu_power.get("hybrid_gpu") and active_dgpus:
        holders = gpu_power.get("nvidia_open_holders") or []
        holder_txt = (
            " Open NVIDIA device holders: " + ", ".join(f"{h['comm']}(pid {h['pid']})" for h in holders[:5]) + "."
            if holders
            else ""
        )
        rtd3 = gpu_power.get("nvidia_rtd3")
        rtd3_txt = f" NVIDIA DynamicPowerManagement={rtd3}." if rtd3 is not None else ""
        aq_txt = (
            " AQ_DRM_DEVICES is unset — Hyprland/Aquamarine may be probing the dGPU."
            if not gpu_power.get("aq_drm_devices")
            else ""
        )
        add(
            "hybrid-dgpu-active",
            "ADVISORY",
            f"Discrete GPU is ACTIVE instead of suspended ({', '.join(active_dgpus)})",
            f"A discrete GPU stuck out of D3cold routinely draws 5–15 W idle.{rtd3_txt}{aq_txt}{holder_txt} See references/hybrid-gpu.md.",
            est_impact="5.0–15.0 W",
        )
    elif gpu_power.get("hybrid_gpu"):
        add("hybrid-dgpu-active", "PASS", "Discrete GPU is suspended (D3cold/runtime suspended)", "Hybrid GPU runtime PM is working.")

    # 9. AMD Ryzen Mobile checks
    cpu_str = (hw.get("cpu") or "").lower()
    if "amd" in cpu_str or "ryzen" in cpu_str:
        amd_pstate = ((pi.get("amd_platform") or {}).get("amd_pstate") or {}).get("status") or policies.get("amd_pstate_status")
        if amd_pstate and amd_pstate not in ("active", "guided"):
            add(
                "amd-pstate-mode",
                "ADVISORY",
                f"AMD pstate driver status is '{amd_pstate}' (expected 'active' or 'guided')",
                "Modern Ryzen Mobile laptops achieve much better EPP control with amd_pstate=active. See references/amd-ryzen.md.",
            )
        elif amd_pstate in ("active", "guided"):
            add("amd-pstate-mode", "PASS", f"AMD pstate is '{amd_pstate}'", "Hardware EPP scaling is active.")

    # 10. Display brightness & keyboard backlight
    backlights = disp.get("backlights") or []
    if backlights and backlights[0].get("pct") is not None and backlights[0]["pct"] >= 70.0:
        add(
            "display-brightness",
            "ADVISORY",
            f"Screen brightness is {backlights[0]['pct']}%",
            "Display backlight/emission is often the single largest controllable draw. Run the brightness sweep to map your panel's watts-vs-brightness knee.",
            tool="audit-display.py",
            est_impact="1.0–4.0 W",
        )
    kbds_on = [k for k in (disp.get("keyboard_backlights") or []) if str(k.get("brightness", "0")) not in ("0", "")]
    if kbds_on:
        add(
            "keyboard-backlight",
            "ADVISORY",
            f"Keyboard backlight is ON ({', '.join(k['device'] for k in kbds_on)})",
            "Keyboard LEDs can draw 0.3–1.2 W continuously. Turn off on battery when ambient light is sufficient.",
            tool="audit-display.py --keyboard",
            est_impact="0.3–1.2 W",
        )

    # 11. Omarchy Theme & OLED/IPS analysis
    panel_cls = disp.get("panel_classification") or {"panel_type": "unknown", "confidence": "low"}
    if theme_report:
        t_rec = theme_report.get("recommendations", {})
        active_t = (theme_report.get("discovered") or {}).get("active_metrics")
        top = t_rec.get("top_efficient_themes") or []
        if panel_cls.get("panel_type") == "ips":
            add(
                "omarchy-theme",
                "PASS",
                f"IPS panel detected — theme choice ('{(active_t or {}).get('name', 'current')}') is battery-neutral",
                t_rec.get("guidance", ""),
                tool="audit-themes.py",
            )
        elif t_rec.get("recommend_theme_experiment") and active_t:
            top_names = ", ".join(f"{t['name']} ({t['oled_power_index']})" for t in top[:3])
            add(
                "omarchy-theme",
                "ADVISORY",
                f"Active Omarchy theme '{active_t['name']}' has OLED Power Index {active_t['oled_power_index']}/100 ({active_t['tier']})",
                f"On OLED panels, darker/lower-blue themes save real display watts. Most efficient installed themes: {top_names or 'run themes audit'}.",
                tool="audit-themes.py",
                est_impact="0.5–2.5 W on OLED",
            )
        elif active_t:
            add(
                "omarchy-theme",
                "PASS",
                f"Active Omarchy theme '{active_t['name']}' is already dark/low-luminance ({active_t['oled_power_index']}/100)",
                t_rec.get("guidance", ""),
                tool="audit-themes.py",
            )

    # 12. Hardware video decode (VA-API)
    vdec = pi.get("video_decode") or {}
    vainfo = vdec.get("vainfo")
    if vainfo is not None and (not vainfo.get("available") or vainfo.get("decode_profile_count", 0) == 0):
        add(
            "vaapi-video-decode",
            "ADVISORY",
            "Hardware video decode (VA-API) appears unavailable or unconfigured",
            "Software video decoding in browsers can add 4–8 W during video playback/calls. Check libva driver and browser Wayland VA-API flags.",
            est_impact="3.0–8.0 W during video",
        )

    # 13. Audio HDA codec power_save
    if pi.get("snd_hda_power_save") == "0":
        add(
            "audio-hda-powersave",
            "ADVISORY",
            "snd_hda_intel power_save is 0 (disabled)",
            "Allowing HDA codec idle suspend (power_save=1) can save ~0.2–0.5 W when no audio is playing (test for speaker pop).",
            est_impact="0.2–0.5 W",
        )

    # 14. Animated/third-party Omarchy plugins + Hyprland blur
    if h_opts.get("decoration:blur:enabled") == 1:
        add(
            "hyprland-blur",
            "ADVISORY",
            "Hyprland transparency blur is enabled",
            "Blur can add measurable GPU draw during scrolling/motion over translucent terminals. Measure it before turning it off.",
            tool="audit-visuals.py",
        )

    # 15. Unexplained high draw -> deep audit escalation
    quick_wins = [f for f in findings if f["severity"] == "QUICK_WIN"]
    if on_battery and watts is not None and watts >= 8.0:
        est_h = hours_at_watts(full_wh, watts)
        est_txt = f"; ~{est_h:.1f} h" if est_h is not None else ""
        add(
            "deep-audit-recommended",
            "NEEDS_AUDIT",
            f"Live discharge is elevated ({watts:.2f} W{est_txt})",
            "After applying any safe Quick Wins, run workspace A/B isolation (and optional turbostat/powertop/GPU residency) to pinpoint remaining draw.",
            tool="audit-phases.py",
        )

    order = {"QUICK_WIN": 0, "NEEDS_AUDIT": 1, "ADVISORY": 2, "PASS": 3}
    impact_rank = {
        "hybrid-dgpu-active": 0,
        "wifi-powersave": 1,
        "hyprland-vfr": 2,
        "power-profile-saver": 3,
        "omarchy-idle": 4,
        "idle-dim-service": 5,
        "nvme-runtime-pm": 6,
        "display-brightness": 7,
        "omarchy-theme": 8,
    }
    findings.sort(key=lambda f: (order.get(f["severity"], 9), impact_rank.get(f["id"], 50), f["id"]))
    quick_wins = [f for f in findings if f["severity"] == "QUICK_WIN"]

    return {
        "summary": {
            "laptop": f"{hw.get('vendor', '').strip()} {hw.get('product', '').strip()}".strip() or "Unknown laptop",
            "cpu": hw.get("cpu", ""),
            "kernel": hw.get("kernel", ""),
            "panel_type": panel_cls.get("panel_type", "unknown"),
            "has_battery": has_battery,
            "on_battery": on_battery,
            "watts_median": watts,
            "full_wh": full_wh,
            "est_hours": hours_at_watts(full_wh, watts),
            "counts": {
                sev: sum(1 for f in findings if f["severity"] == sev)
                for sev in ("QUICK_WIN", "ADVISORY", "NEEDS_AUDIT", "PASS")
            },
            "quick_win_recipes": [f["recipe"] for f in quick_wins if f.get("recipe")],
        },
        "findings": findings,
    }


def _cli_cmd() -> str:
    import os
    return os.environ.get("OMARCHY_WATTS_CMD") or "omarchy-watts-tune"


def _tool_hint(tool: str, cmd: str) -> str:
    mapping = {
        "audit-display.py": f"{cmd} display",
        "audit-display.py --keyboard": f"{cmd} display --keyboard-only",
        "audit-themes.py": f"{cmd} themes",
        "audit-visuals.py": f"{cmd} visuals",
        "audit-phases.py": f"{cmd} phases --out ~/.local/state/battery-audit/phases",
    }
    return mapping.get(tool, tool)


def format_share_card(snap: dict, analysis: dict, theme_report: dict | None = None) -> str:
    """Render a clean, redacted Markdown hardware efficiency card for community sharing."""
    s = analysis["summary"]
    pi = snap.get("platform_inventory", {})
    bats = snap.get("batteries", [])
    gpu_drivers = ", ".join(sorted({g.get("driver", "?") for g in (pi.get("gpu_drivers") or [])})) or "unknown"
    bat_str = (
        f"{s['full_wh']} Wh ({bats[0].get('health_pct')}% health, {bats[0].get('cycle_count') or '?'} cycles)"
        if s.get("full_wh") and bats
        else "none detected"
    )
    if s.get("watts_median") is not None and s.get("est_hours") is not None:
        draw_str = f"**{s['watts_median']:.2f} W** (~{s['est_hours']:.1f} h est.)"
    elif not s.get("has_battery", True):
        draw_str = "No battery detected"
    elif not s["on_battery"]:
        draw_str = "On AC power (unplug to record discharge W)"
    else:
        draw_str = "N/A"
    active_theme = ((theme_report or {}).get("discovered") or {}).get("active_theme") or "unknown"
    lines = [
        f"### Omarchy Battery Efficiency Card — {s['laptop']}",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| **CPU** | {s['cpu'] or 'unknown'} |",
        f"| **GPU Driver(s)** | `{gpu_drivers}` (hybrid: {bool((pi.get('gpu_power') or {}).get('hybrid_gpu'))}) |",
        f"| **Panel** | `{s['panel_type']}` |",
        f"| **Kernel** | `{s['kernel']}` |",
        f"| **Battery** | {bat_str} |",
        f"| **Active Theme** | `{active_theme}` |",
        f"| **Measured Draw** | {draw_str} |",
        "",
        "**Open Findings:**",
    ]
    open_items = [f for f in analysis["findings"] if f["severity"] != "PASS"]
    if not open_items:
        lines.append("- All checked baseline items look healthy.")
    else:
        for f in open_items:
            lines.append(f"- `[{f['severity']}]` {f['title']}")
    lines.append("")
    lines.append("*Generated with `omarchy-watts` (`doctor --share`). No hostnames, usernames, or serials included.*")
    return "\n".join(lines)


def format_human(analysis: dict, *, in_wizard: bool = False) -> str:
    cmd = _cli_cmd()
    s = analysis["summary"]
    counts = s["counts"]
    panel_label = s["panel_type"].upper()
    if s["panel_type"] == "unknown":
        panel_label = "UNKNOWN (use --panel-type oled|ips in themes)"

    lines = [
        f"Omarchy Battery Doctor — {s['laptop']}",
        "=" * 74,
        f"CPU:   {s['cpu'] or 'unknown'}",
        f"Panel: {panel_label}  |  Kernel: {s['kernel']}",
    ]
    if s["on_battery"] and s["watts_median"] is not None:
        hrs = f" (~{s['est_hours']:.1f} h on {s['full_wh']} Wh)" if s.get("est_hours") else ""
        lines.append(f"Draw:  {s['watts_median']:.2f} W on battery{hrs}")
    elif not s.get("has_battery", True):
        lines.append("Power: No system battery detected (showing static checks only)")
    else:
        lines.append("Power: Plugged into AC (unplug to measure live watts)")

    lines.append(
        f"Score: {counts['QUICK_WIN']} Quick Win(s) · {counts['ADVISORY'] + counts['NEEDS_AUDIT']} Advisory/Audit · {counts['PASS']} Healthy"
    )

    quick_wins = [f for f in analysis["findings"] if f["severity"] == "QUICK_WIN"]
    advisories = [f for f in analysis["findings"] if f["severity"] in ("NEEDS_AUDIT", "ADVISORY")]
    passed = [f for f in analysis["findings"] if f["severity"] == "PASS"]

    if quick_wins:
        lines.append("")
        lines.append("Quick Wins (safe, reversible — biggest payoff first)")
        lines.append("-" * 74)
        for f in quick_wins:
            impact = f"  [est. {f['est_impact']}]" if f.get("est_impact") else ""
            lines.append(f"  * {f['title']}{impact}")
            lines.append(f"    {f['detail']}")
            if not in_wizard and f.get("recipe"):
                lines.append(f"    Fix: {cmd} tune apply {f['recipe']}")

    if advisories:
        lines.append("")
        lines.append("Needs Attention / Worth Measuring")
        lines.append("-" * 74)
        for f in advisories:
            tag = "AUDIT" if f["severity"] == "NEEDS_AUDIT" else "CHECK"
            impact = f"  [est. {f['est_impact']}]" if f.get("est_impact") else ""
            lines.append(f"  [{tag}] {f['title']}{impact}")
            lines.append(f"          {f['detail']}")
            if not in_wizard and f.get("tool"):
                lines.append(f"          Try: {_tool_hint(f['tool'], cmd)}")

    if passed:
        lines.append("")
        lines.append("Already Healthy")
        lines.append("-" * 74)
        for f in passed:
            lines.append(f"  [OK] {f['title']}")

    if in_wizard:
        return "\n".join(lines)

    recipes = s.get("quick_win_recipes") or []
    lines.append("")
    lines.append("Suggested Next Steps")
    lines.append("-" * 74)
    step = 1
    if recipes:
        lines.append(f"  {step}. Preview & apply safe quick wins (full undo supported):")
        lines.append(f"       {cmd} tune plan {' '.join(recipes)}")
        lines.append(f"       {cmd} tune apply {' '.join(recipes)}")
        step += 1
    if s.get("has_battery", True) and not s["on_battery"]:
        lines.append(f"  {step}. Unplug AC and run `{cmd} doctor` to measure live discharge watts & hours.")
        step += 1
    elif s["on_battery"]:
        lines.append(f"  {step}. Map your display's brightness curve or theme power:")
        lines.append(f"       {cmd} display    |    {cmd} themes    |    {cmd} visuals")
        step += 1
    lines.append(f"  {step}. Share your hardware baseline:  {cmd} doctor --share")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fast zero-root Omarchy battery efficiency doctor.")
    parser.add_argument("--seconds", type=int, default=8, help="Live battery sampling seconds (default: 8)")
    parser.add_argument("--from-snapshot", type=Path, default=None, help="Analyze an existing snapshot JSON file")
    parser.add_argument("--share", action="store_true", help="Print a redacted Markdown hardware card for sharing")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args()

    try:
        if not args.json and not args.share and not args.from_snapshot:
            print(f"Scanning hardware, policies, and battery ({max(1, args.seconds)}s)...", file=sys.stderr, flush=True)
        snap = json.loads(args.from_snapshot.read_text()) if args.from_snapshot else collect_snapshot(max(1, args.seconds))
        theme_mod = _load_audit_themes()
        discovered_themes = theme_mod.discover_themes()
        panel_cls = (snap.get("display") or {}).get("panel_classification") or {"panel_type": "unknown", "confidence": "low"}
        theme_report = {
            "discovered": discovered_themes,
            "recommendations": theme_mod.build_recommendations(discovered_themes, panel_cls),
        }

        analysis = analyze_report(snap, theme_report)
        if args.json:
            print(json.dumps({"analysis": analysis, "themes": theme_report, "snapshot": snap}, indent=2))
        elif args.share:
            print(format_share_card(snap, analysis, theme_report))
        else:
            print(format_human(analysis))
    except KeyboardInterrupt:
        print("\nCanceled.", file=sys.stderr)
        raise SystemExit(130)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
