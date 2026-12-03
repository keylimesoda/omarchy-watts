#!/usr/bin/env python3
"""Zero-root battery efficiency snapshot for Linux laptops (Omarchy / Hyprland aware).

Collects hardware identity, display/backlight state, battery health and live
discharge watts, power policies, Wi-Fi/NVMe/audio PM status, measured delta
CPU % over a short window, and Omarchy shell plugin/idle config.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import time
from pathlib import Path
from battery import (
    battery_metadata,
    battery_watts_sample,
    discover_system_batteries,
    hours_at_watts,
    parse_uevent,
    read_text,
    total_full_wh,
)
from platform_inventory import classify_panel, inventory, read_omarchy_watts_settings


def run_cmd(cmd: list[str], timeout: float = 5.0) -> str:
    try:
        return subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=timeout).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def proc_cpu_snap() -> dict[str, tuple[str, int]]:
    snap: dict[str, tuple[str, int]] = {}
    for p in Path("/proc").glob("[0-9]*"):
        try:
            s = (p / "stat").read_text()
            rparen = s.rfind(")")
            lparen = s.find("(")
            if rparen < 0 or lparen < 0:
                continue
            comm = s[lparen + 1 : rparen]
            rest = s[rparen + 2 :].split()
            ticks = int(rest[11]) + int(rest[12])
            snap[p.name] = (comm, ticks)
        except (OSError, ValueError, IndexError):
            continue
    return snap


def hardware_info() -> dict:
    dmi = Path("/sys/class/dmi/id")
    cpu_model = ""
    for line in read_text(Path("/proc/cpuinfo")).splitlines():
        if line.lower().startswith("model name"):
            cpu_model = line.split(":", 1)[1].strip()
            break
    gpus = []
    if shutil.which("lspci"):
        for line in run_cmd(["lspci"]).splitlines():
            low = line.lower()
            if any(k in low for k in ("vga", "3d", "display")):
                gpus.append(line.strip())
    return {
        "vendor": read_text(dmi / "sys_vendor"),
        "product": read_text(dmi / "product_name"),
        "version": read_text(dmi / "product_version"),
        "cpu": cpu_model,
        "kernel": run_cmd(["uname", "-r"]),
        "gpus": gpus,
    }


def display_and_leds() -> dict:
    backlights = []
    bl_root = Path("/sys/class/backlight")
    if bl_root.is_dir():
        for d in sorted(bl_root.iterdir()):
            cur = read_text(d / "brightness")
            mx = read_text(d / "max_brightness")
            pct = None
            try:
                if float(mx) > 0:
                    pct = round(100.0 * float(cur) / float(mx), 1)
            except ValueError:
                pass
            backlights.append({"device": d.name, "brightness": cur, "max": mx, "pct": pct})

    kbd_leds = []
    led_root = Path("/sys/class/leds")
    if led_root.is_dir():
        for d in sorted(led_root.iterdir()):
            if "kbd_backlight" in d.name:
                kbd_leds.append(
                    {
                        "device": d.name,
                        "brightness": read_text(d / "brightness"),
                        "max": read_text(d / "max_brightness"),
                    }
                )

    edp_panels = []
    drm = Path("/sys/class/drm")
    if drm.is_dir():
        for edid in sorted(drm.glob("card*-eDP-*/edid")):
            if shutil.which("edid-decode"):
                decoded = run_cmd(["edid-decode", str(edid)])
                summary = [
                    line.strip()
                    for line in decoded.splitlines()
                    if any(k in line for k in ("Manufacturer:", "Model", "Display Product Name:", "Alphanumeric Data String:"))
                ][:4]
                edp_panels.append({"connector": edid.parent.name, "edid_summary": summary})
            else:
                edp_panels.append({"connector": edid.parent.name, "edid_bytes": edid.stat().st_size})

    return {"backlights": backlights, "keyboard_backlights": kbd_leds, "edp_panels": edp_panels}


def power_policies() -> dict:
    wifi = {}
    if shutil.which("iw"):
        iw_out = run_cmd(["iw", "dev"])
        for line in iw_out.splitlines():
            parts = line.strip().split()
            if len(parts) == 2 and parts[0] == "Interface":
                iface = parts[1]
                ps = run_cmd(["iw", "dev", iface, "get", "power_save"])
                wifi[iface] = ps

    nvme = []
    nvme_root = Path("/sys/class/nvme")
    if nvme_root.is_dir():
        for ctrl in sorted(nvme_root.glob("nvme*")):
            dev = ctrl / "device"
            if not dev.is_dir():
                continue
            bdf = dev.resolve().name
            nvme.append(
                {
                    "name": ctrl.name,
                    "bdf": bdf,
                    "model": read_text(ctrl / "model"),
                    "vendor": read_text(dev / "vendor"),
                    "device": read_text(dev / "device"),
                    "pci_power_control": read_text(dev / "power/control"),
                    "pci_runtime_status": read_text(dev / "power/runtime_status"),
                }
            )

    audio = []
    pci_root = Path("/sys/bus/pci/devices")
    if pci_root.is_dir():
        for dev in sorted(pci_root.iterdir()):
            cls = read_text(dev / "class")
            if cls.startswith("0x0403") or cls.startswith("0x0401"):
                audio.append(
                    {
                        "bdf": dev.name,
                        "power_control": read_text(dev / "power/control"),
                        "runtime_status": read_text(dev / "power/runtime_status"),
                    }
                )

    return {
        "powerprofilesctl": run_cmd(["powerprofilesctl", "get"]) if shutil.which("powerprofilesctl") else "",
        "platform_profile": read_text(Path("/sys/firmware/acpi/platform_profile")),
        "scaling_driver": read_text(Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver")),
        "scaling_governor": read_text(Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")),
        "epp": read_text(Path("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference")),
        "amd_pstate_status": read_text(Path("/sys/devices/system/cpu/amd_pstate/status")),
        "nmi_watchdog": read_text(Path("/proc/sys/kernel/nmi_watchdog")),
        "acpi_battery_cache_ms": read_text(Path("/sys/module/battery/parameters/cache_time")),
        "wifi_power_save": wifi,
        "nvme": nvme,
        "audio_pci": audio,
    }


def omarchy_summary() -> dict:
    shell_cfg = Path.home() / ".config/omarchy/shell.json"
    out: dict = {}
    if shell_cfg.is_file():
        try:
            data = json.loads(shell_cfg.read_text())
            out["idle"] = data.get("idle")
            out["bar_layout"] = data.get("bar", {}).get("layout")
            out["disabled_plugins"] = data.get("disabledPlugins")
            out["enabled_plugins"] = data.get("enabledPlugins")
        except (OSError, json.JSONDecodeError):
            pass
    if shutil.which("omarchy"):
        plugins_json = run_cmd(["omarchy", "plugin", "list", "--json"])
        if plugins_json:
            try:
                plugins = json.loads(plugins_json)
                out["user_plugins"] = [
                    {"id": p.get("id"), "enabled": p.get("enabled"), "kinds": p.get("kinds")}
                    for p in plugins
                    if not p.get("firstParty")
                ]
            except json.JSONDecodeError:
                pass
    if shutil.which("systemctl"):
        units = run_cmd(["systemctl", "--user", "--no-pager", "--plain", "--type=service", "--state=running", "--no-legend"])
        out["running_user_services"] = [line.split()[0] for line in units.splitlines() if line.strip()]
    watts_settings = read_omarchy_watts_settings()
    if watts_settings:
        out["watts_settings"] = watts_settings
    return out


def collect_snapshot(seconds: int = 60, settle_secs: int = 0) -> dict:
    """Run a zero-root hardware, battery, policy, display, and Omarchy snapshot."""
    bats = discover_system_batteries()
    hz = os.sysconf("SC_CLK_TCK")

    settle = max(0, int(settle_secs))
    if settle > 0:
        time.sleep(settle)

    snap_a = proc_cpu_snap()
    t0 = time.monotonic()
    watt_samples: list[float] = []
    states: list[str] = []

    sample_secs = max(1, seconds)
    for idx in range(sample_secs):
        st, w = battery_watts_sample(bats)
        states.append(st)
        if w is not None:
            watt_samples.append(w)
        if idx + 1 < sample_secs or sample_secs == 1:
            time.sleep(1)

    snap_b = proc_cpu_snap()
    dt = max(time.monotonic() - t0, 0.001)
    top_cpu = sorted(
        (
            {
                "cpu_pct_of_one_core": round(100.0 * (ticks_b - snap_a[pid][1]) / hz / dt, 2),
                "pid": int(pid),
                "comm": comm_b,
            }
            for pid, (comm_b, ticks_b) in snap_b.items()
            if pid in snap_a
        ),
        key=lambda x: x["cpu_pct_of_one_core"],
        reverse=True,
    )[:15]

    hw = hardware_info()
    bat_meta = battery_metadata(bats)
    disp = display_and_leds()
    edid_lines = [line for p in disp.get("edp_panels", []) for line in p.get("edid_summary", [])]
    disp["panel_classification"] = classify_panel(edid_lines, hw.get("product", ""))
    watts_median = round(statistics.median(watt_samples), 2) if watt_samples else None
    full_wh = total_full_wh(bat_meta)

    return {
        "hardware": hw,
        "platform_inventory": inventory(),
        "batteries": bat_meta,
        "sampling": {
            "seconds": round(dt, 2),
            "settle_seconds": settle,
            "states": sorted(set(states)),
            "watts_samples": watt_samples,
            "watts_median": watts_median,
            "watts_min": round(min(watt_samples), 2) if watt_samples else None,
            "watts_max": round(max(watt_samples), 2) if watt_samples else None,
            "total_full_wh": full_wh,
            "estimated_hours_at_median": hours_at_watts(full_wh, watts_median),
            "top_cpu": top_cpu,
        },
        "display": disp,
        "power_policies": power_policies(),
        "omarchy": omarchy_summary(),
        "diagnostic_tools": {
            tool: bool(shutil.which(tool))
            for tool in (
                "powertop",
                "turbostat",
                "intel_gpu_top",
                "gputop",
                "nvme",
                "edid-decode",
                "brightnessctl",
                "vainfo",
                "gum",
            )
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Zero-root laptop battery efficiency snapshot.")
    parser.add_argument("--seconds", type=int, default=60, help="Sampling window in seconds (default: 60)")
    parser.add_argument("--settle", type=int, default=0, help="Quietly settle N seconds before sampling (default: 0)")
    parser.add_argument("--json", action="store_true", help="Output raw JSON only")
    args = parser.parse_args()

    report = collect_snapshot(args.seconds, settle_secs=args.settle)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
