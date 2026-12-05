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
import re
import sys
from pathlib import Path

from battery import hours_at_watts, total_full_wh
from hardware_targets import estimate_component_target
from platform_inventory import temporary_measurement_guard
from snapshot import collect_snapshot


SCRIPTS_DIR = Path(__file__).resolve().parent


# Friendly app grouping for plain-English background drain checks.
# Tuples: (match_prefixes_lowercase, friendly_name, category, plain_tip)
_APP_RULES: list[tuple[tuple[str, ...], str, str, str]] = [
    (
        ("claude", "codex", "opencode", "agy", "antigravity", "gemini"),
        "AI coding assistant",
        "observer",
        "Active during this scan — your quiet-desktop idle will be lower.",
    ),
    (
        ("alacritty", "kitty", "ghostty", "foot", "wezterm", "tmux", "bash", "zsh", "fish"),
        "Terminal",
        "observer",
        "Active during this scan — your quiet-desktop idle will be lower.",
    ),
    (
        ("msedge", "edge"),
        "Microsoft Edge",
        "app",
        "Check for animated tabs or turn on Sleeping Tabs in Edge settings.",
    ),
    (
        ("chrome", "chromium", "google-chrome"),
        "Chrome / Chromium",
        "app",
        "Check for busy tabs or turn on Memory Saver in browser settings.",
    ),
    (
        ("brave",),
        "Brave Browser",
        "app",
        "Check for busy tabs or turn on Memory Saver in Brave settings.",
    ),
    (
        ("firefox", "web content", "isolated web co", "rdd process", "socket process", "zen-bin", "librewolf"),
        "Firefox",
        "app",
        "Open about:processes in Firefox to spot a noisy tab or extension.",
    ),
    (
        ("slack",),
        "Slack",
        "app",
        "Chat apps can keep waking the CPU even when hidden — close when not needed on battery.",
    ),
    (
        ("discord", "vesktop"),
        "Discord",
        "app",
        "Voice/chat overlays and animated badges wake the CPU/GPU — disable hardware acceleration or close when idle.",
    ),
    (
        ("spotify",),
        "Spotify",
        "app",
        "Check whether Spotify is playing or animating in the background.",
    ),
    (
        ("code", "cursor"),
        "Code Editor",
        "app",
        "Background language servers or file watchers can keep CPU cores awake.",
    ),
    (
        ("obsidian",),
        "Obsidian",
        "app",
        "Community plugins or sync tasks can wake the CPU periodically.",
    ),
    (
        ("signal-desktop", "telegram-deskto", "teams"),
        "Messaging app",
        "app",
        "Background messaging apps can generate frequent wakeups on battery.",
    ),
    (
        ("electron",),
        "Electron app",
        "app",
        "Electron apps often keep background timers active even when minimized.",
    ),
    (
        ("quickshell", "qs", "waybar"),
        "Desktop bar / widgets",
        "app",
        "An animated bar widget or plugin may be redrawing continuously — test under 'Desktop effects & bar plugins'.",
    ),
    (
        ("hyprland",),
        "Desktop compositor",
        "app",
        "High compositor CPU usually mirrors an animated window or bar widget redrawing frequently.",
    ),
    (
        ("pipewire", "wireplumber", "pulseaudio"),
        "Audio service",
        "app",
        "Usually active when a browser tab or app is holding an audio stream open.",
    ),
    (
        ("dockerd", "containerd", "podman"),
        "Containers (Docker/Podman)",
        "app",
        "Pause or stop idle containers when working on battery.",
    ),
    (
        ("syncthing",),
        "Syncthing",
        "app",
        "Background file syncing wakes the CPU, SSD, and Wi-Fi periodically.",
    ),
    (
        ("voxtype",),
        "Voxtype dictation",
        "app",
        "Background voice-dictation service.",
    ),
    (
        ("easyeffects",),
        "EasyEffects audio",
        "app",
        "Real-time audio DSP adds steady CPU draw while audio is active.",
    ),
]

_KERNEL_OR_SELF_PREFIXES = (
    "python",
    "kworker",
    "ksoftirqd",
    "rcu_",
    "migration",
    "irq/",
    "kswapd",
    "jbd2",
    "watchdog",
    "cpuhp",
    "systemd-journal",
)

# Curated optional user services that can safely be paused if unused.
OPTIONAL_USER_SERVICES: dict[str, tuple[str, str]] = {
    "voxtype.service": ("Voice dictation (Voxtype)", "Keeps a dictation service running in the background."),
    "easyeffects.service": ("EasyEffects audio processing", "Runs live audio DSP effects whenever sound is active."),
    "syncthing.service": ("Syncthing file sync", "Periodically scans folders and syncs over Wi-Fi."),
    "tracker-miner-fs-3.service": ("Desktop file indexer", "Indexes files in the background (CPU + SSD wakeups)."),
    "localsearch-3.service": ("Desktop file indexer", "Indexes files in the background (CPU + SSD wakeups)."),
    "baloo_file.service": ("KDE file indexer (Baloo)", "Indexes files in the background (CPU + SSD wakeups)."),
    "dropbox.service": ("Dropbox sync", "Runs background cloud sync checks over Wi-Fi."),
    "onedrive.service": ("OneDrive sync", "Runs background cloud sync checks over Wi-Fi."),
    "nextcloud.service": ("Nextcloud sync", "Runs background cloud sync checks over Wi-Fi."),
    "ollama.service": ("Local AI server (Ollama)", "Keeps a local model server running in the background."),
    "kdeconnectd.service": ("KDE Connect", "Keeps LAN discovery and phone sync active."),
    "omarchy-quickshare.service": ("Quick Share (BLE/mDNS)", "Keeps Bluetooth discovery and mDNS running continuously, preventing USB/xHCI autosuspend."),
}


def _classify_process(comm: str) -> tuple[str, str, str] | None:
    """Return (friendly_name, category, tip) or None if process should be ignored."""
    raw = (comm or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if any(low.startswith(p) for p in _KERNEL_OR_SELF_PREFIXES):
        return None
    for prefixes, name, category, tip in _APP_RULES:
        if any(low == p or low.startswith(p) for p in prefixes):
            return (name, category, tip)
    return (raw, "app", "Unexpected background CPU activity — check if it needs to stay open on battery.")


def estimate_idle_target(snap: dict) -> dict:
    """Estimate a realistic, component-derived idle wattage target zone for this laptop."""
    return estimate_component_target(snap)


def analyze_background_drains(snap: dict) -> dict:
    """Group busy background apps & optional user services into plain-English findings."""
    top_cpu = (snap.get("sampling") or {}).get("top_cpu") or []
    running_units = (snap.get("omarchy") or {}).get("running_user_services") or []

    grouped: dict[tuple[str, str], dict] = {}
    for proc in top_cpu:
        if not isinstance(proc, dict):
            continue
        pct = float(proc.get("cpu_pct_of_one_core") or 0.0)
        if pct < 0.5:
            continue
        classified = _classify_process(str(proc.get("comm") or ""))
        if classified is None:
            continue
        name, category, tip = classified
        key = (category, name)
        entry = grouped.setdefault(
            key,
            {"name": name, "category": category, "cpu_pct": 0.0, "tip": tip, "processes": 0},
        )
        entry["cpu_pct"] = round(entry["cpu_pct"] + pct, 1)
        entry["processes"] += 1

    busy_apps = sorted(
        (
            v
            for v in grouped.values()
            if v["category"] == "app"
            and v["cpu_pct"] >= (10.0 if v["name"] == "Desktop compositor" else 5.0)
        ),
        key=lambda x: x["cpu_pct"],
        reverse=True,
    )[:4]

    observer_apps = sorted(
        (v for v in grouped.values() if v["category"] == "observer" and v["cpu_pct"] >= 6.0),
        key=lambda x: x["cpu_pct"],
        reverse=True,
    )[:2]

    optional_services: list[dict] = []
    seen_units: set[str] = set()
    user_plugins = (snap.get("omarchy") or {}).get("user_plugins") or []
    disabled_plugin_ids = {
        str(p.get("id")) for p in user_plugins if isinstance(p, dict) and p.get("enabled") is False
    }
    for unit in running_units:
        if unit in OPTIONAL_USER_SERVICES and unit not in seen_units:
            seen_units.add(unit)
            fname, why = OPTIONAL_USER_SERVICES[unit]
            if unit == "omarchy-quickshare.service" and "macondo.quickshare" in disabled_plugin_ids:
                why = "Bar plugin (macondo.quickshare) is disabled, yet this daemon still keeps Bluetooth/mDNS scanning active."
            optional_services.append({"unit": unit, "name": fname, "why": why})

    return {
        "busy_apps": busy_apps,
        "observer_apps": observer_apps,
        "optional_services": optional_services,
    }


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

    # 4. Pre-lock idle-dim (built into omarchy-watts OR standalone *.idle-dim service)
    user_plugins = omarchy.get("user_plugins") or []
    watts_settings = omarchy.get("watts_settings") or {}
    builtin_idle_dim = watts_settings.get("idleDim") is True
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
    if has_backlight and not builtin_idle_dim and not idle_dim_plugin:
        add(
            "idle-dim-service",
            "QUICK_WIN",
            "Battery-only screen auto-dim is OFF",
            "Dimming your screen to 10% after 60s idle on battery (pausing automatically on AC) saves substantial display watts during pauses. Toggle anytime from the Watts bar widget.",
            recipe="idle-dim-service",
            est_impact="1.0–3.0 W during pauses",
        )
    elif builtin_idle_dim:
        add(
            "idle-dim-service",
            "PASS",
            "Battery-only screen auto-dim (omarchy-watts) is ON",
            "Dims internal backlight after idle on battery; pauses automatically on AC.",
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

    # 12. Hardware video decode (VA-API + mpv)
    vdec = pi.get("video_decode") or {}
    vainfo = vdec.get("vainfo")
    vaapi_drivers = vdec.get("vaapi_drivers") or []
    gpu_driver_names = {str(g.get("driver", "")).lower() for g in (pi.get("gpu_drivers") or [])}
    if vainfo is not None:
        if not vainfo.get("available") or vainfo.get("decode_profile_count", 0) == 0:
            add(
                "vaapi-video-decode",
                "ADVISORY",
                "Hardware video decode (VA-API) appears unavailable or unconfigured",
                "Software video decoding in browsers can add 4–8 W during video playback/calls. Check libva driver and browser Wayland VA-API flags.",
                est_impact="3.0–8.0 W during video",
            )
        else:
            add(
                "vaapi-video-decode",
                "PASS",
                f"Hardware video decode (VA-API) is available ({vainfo.get('decode_profile_count')} profiles)",
                "Browser and media players can offload video decode to the GPU.",
            )
    elif gpu_driver_names:
        expected_drivers: tuple[str, ...] = ()
        if gpu_driver_names & {"i915", "xe"}:
            expected_drivers = ("iHD_drv_video.so", "i965_drv_video.so")
        elif "amdgpu" in gpu_driver_names:
            expected_drivers = ("radeonsi_drv_video.so",)
        if expected_drivers:
            matched = [d for d in expected_drivers if d in vaapi_drivers]
            if matched:
                add(
                    "vaapi-video-decode",
                    "PASS",
                    f"Hardware video decode driver installed ({matched[0]})",
                    "VA-API driver is present for GPU-accelerated video playback.",
                )
            elif vaapi_drivers is not None and "vaapi_drivers" in vdec:
                pkg_hint = "intel-media-driver" if (gpu_driver_names & {"i915", "xe"}) else "mesa"
                add(
                    "vaapi-video-decode",
                    "ADVISORY",
                    f"Expected VA-API driver missing ({'/'.join(expected_drivers)})",
                    f"Software video decoding can add 3–8 W during playback/calls. Install {pkg_hint} and verify with ffmpeg or vainfo.",
                    est_impact="3.0–8.0 W during video",
                )

    mpv_info = vdec.get("mpv") or {}
    if mpv_info.get("installed"):
        mpv_hwdec = (mpv_info.get("hwdec") or "").strip().lower()
        if not mpv_hwdec or mpv_hwdec == "no":
            add(
                "mpv-hwdec",
                "ADVISORY",
                "mpv is installed without hardware video decoding (hwdec)",
                "Add 'hwdec=vaapi' (or 'hwdec=auto-safe') to ~/.config/mpv/mpv.conf so local/yt-dlp playback uses the GPU instead of CPU.",
                est_impact="2.0–6.0 W during video",
            )

    # 12b. Radio state: stuck Bluetooth discovery & disconnected Wi-Fi scanning
    radio = pi.get("radio_state") or {}
    bt = radio.get("bluetooth") or {}
    if bt.get("discovering") is True:
        conn_n = int(bt.get("connected_count") or 0)
        usb_bt = bt.get("usb_bt_devices") or []
        usb_active = any(u.get("runtime_status") == "active" for u in usb_bt)
        usb_note = " and keeping USB/xHCI active" if usb_active else ""
        add(
            "bluetooth-discovering",
            "ADVISORY",
            f"Bluetooth is actively scanning (Discovering: yes, {conn_n} connected){usb_note}",
            "Continuous BLE/Bluetooth discovery blocks USB/xHCI autosuspend and triggers D-Bus wakeups across audio/shell daemons. Check BLE scanners like omarchy-quickshare.service or run 'bluetoothctl scan off'.",
            est_impact="0.4–1.2 W",
        )
    elif bt.get("powered") is True and bt.get("discovering") is False:
        usb_bt = bt.get("usb_bt_devices") or []
        if usb_bt and all(u.get("runtime_status") == "suspended" for u in usb_bt):
            add(
                "bluetooth-idle",
                "PASS",
                "Bluetooth is idle and USB-suspended",
                "Idle Bluetooth with discovery off autosuspends cleanly with negligible draw.",
            )

    if radio.get("wifi_disconnected_powered") is True:
        add(
            "wifi-disconnected-scanning",
            "ADVISORY",
            "Wi-Fi is powered on but not connected to a network",
            "When offline (e.g., traveling), an unassociated Wi-Fi radio periodically scans for networks. Turn Wi-Fi off / Airplane Mode when you don't need connectivity.",
            est_impact="0.2–0.5 W",
        )

    # 12c. Pending BIOS / EC / NVMe firmware updates (cached fwupdmgr metadata)
    fw_upd = pi.get("firmware_updates") or {}
    pending_fw = fw_upd.get("updates") or []
    if pending_fw:
        items = ", ".join(
            f"{u['name']} ({u['current_version']}→{u['latest_version']})" if u.get("current_version") and u.get("latest_version") else str(u.get("name", "Firmware"))
            for u in pending_fw[:3]
        )
        add(
            "firmware-updates",
            "ADVISORY",
            f"Pending firmware update(s): {items}",
            "BIOS/EC/NVMe firmware updates frequently include S0ix, C-state, and thermal efficiency fixes. Plug into AC and run 'fwupdmgr update' when convenient.",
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

    # 15. Background app & optional user service drain checks
    bg_drains = analyze_background_drains(snap)
    if bg_drains["busy_apps"]:
        top_app = bg_drains["busy_apps"][0]
        others = [a["name"] for a in bg_drains["busy_apps"][1:3]]
        also = f" (also active: {', '.join(others)})" if others else ""
        add(
            "busy-background-apps",
            "ADVISORY",
            f"Background app activity: {top_app['name']} ({top_app['cpu_pct']:.0f}% of a core){also}",
            top_app["tip"],
            est_impact="0.5–3.0 W",
        )
    if bg_drains["optional_services"]:
        svc_names = ", ".join(s["name"] for s in bg_drains["optional_services"][:3])
        add(
            "optional-background-services",
            "ADVISORY",
            f"Optional background service(s) running: {svc_names}",
            "If you don't use these on battery, pausing them removes background wakeups (reversible anytime).",
            est_impact="0.2–1.5 W",
        )

    # 16. Measurement noise assessment & hardware-class idle target
    all_active = [*(bg_drains.get("busy_apps") or []), *(bg_drains.get("observer_apps") or [])]
    all_active.sort(key=lambda x: x["cpu_pct"], reverse=True)
    total_active_cpu = round(sum(float(a["cpu_pct"]) for a in all_active), 1)
    peak_app_cpu = max((float(a["cpu_pct"]) for a in all_active), default=0.0)
    measurement_noise = {
        "clean": not (total_active_cpu >= 20.0 or peak_app_cpu >= 12.0),
        "total_cpu_pct": total_active_cpu,
        "culprits": [{"name": a["name"], "cpu_pct": a["cpu_pct"]} for a in all_active[:2]],
    }

    idle_target = estimate_idle_target(snap)
    audit_threshold = round(idle_target["target_high_w"] + 2.5, 1)
    if on_battery and watts is not None and watts >= audit_threshold:
        est_h = hours_at_watts(full_wh, watts)
        est_txt = f"; ~{est_h:.1f} h" if est_h is not None else ""
        add(
            "deep-audit-recommended",
            "NEEDS_AUDIT",
            f"Live draw ({watts:.2f} W{est_txt}) is above your {idle_target['class_label']} target ({idle_target['target_low_w']:.1f}–{idle_target['target_high_w']:.1f} W)",
            "After applying any safe Quick Wins, check busy background apps or run workspace isolation to pinpoint remaining draw.",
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
        "bluetooth-discovering": 7,
        "busy-background-apps": 8,
        "optional-background-services": 9,
        "wifi-disconnected-scanning": 10,
        "vaapi-video-decode": 11,
        "mpv-hwdec": 12,
        "display-brightness": 13,
        "omarchy-theme": 14,
        "firmware-updates": 15,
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
            "idle_target": idle_target,
            "background_drains": bg_drains,
            "measurement_noise": measurement_noise,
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
    target = s.get("idle_target") or {}
    target_str = (
        f"{target['target_low_w']:.1f}–{target['target_high_w']:.1f} W ({target['class_label']})"
        + (f" · Score {target['score_pct']}/100" if target.get("score_pct") is not None else "")
        if target
        else "N/A"
    )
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
        f"| **Hardware Target** | {target_str} |",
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

    target = s.get("idle_target") or {}
    if target:
        score_txt = f"  |  Efficiency Score: {target['score_pct']}/100" if target.get("score_pct") is not None else ""
        lines.append(f"Goal:  {target['target_low_w']:.1f}–{target['target_high_w']:.1f} W ({target['class_label']}){score_txt}")

    lines.append(
        f"Check: {counts['QUICK_WIN']} Quick Win(s) · {counts['ADVISORY'] + counts['NEEDS_AUDIT']} Advisory/Audit · {counts['PASS']} Healthy"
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
    parser.add_argument("--settle", type=int, default=0, help="Quietly settle N seconds before sampling watts (default: 0)")
    parser.add_argument("--from-snapshot", type=Path, default=None, help="Analyze an existing snapshot JSON file")
    parser.add_argument("--share", action="store_true", help="Print a redacted Markdown hardware card for sharing")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args()

    try:
        settle = max(0, args.settle)
        secs = max(1, args.seconds)
        if not args.json and not args.share and not args.from_snapshot:
            if settle > 0:
                print(
                    f"Hands off — settling quietly ({settle}s), then measuring battery ({secs}s)...",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print(f"Measuring quietly ({secs}s — hands off for best accuracy)...", file=sys.stderr, flush=True)
        if args.from_snapshot:
            snap = json.loads(args.from_snapshot.read_text())
        else:
            with temporary_measurement_guard(active=settle > 0):
                snap = collect_snapshot(secs, settle_secs=settle)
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
