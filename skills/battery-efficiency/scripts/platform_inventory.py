"""Capability-based Linux platform inventory; no privileged writes."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from gpu_telemetry import devices, read


PCI_VENDORS = {
    "0x8086": "Intel",
    "0x1002": "AMD",
    "0x10de": "NVIDIA",
    "0x106b": "Apple",
    "0x5143": "Qualcomm",
}

OLED_TOKENS = ("oled", "amoled", "atna", "sdc4", "len41", "ne140qdm-nx", "b140qan06")
IPS_TOKENS = ("ips", "lp13", "lp14", "n133", "n140", "nv14", "ne13", "ne140wu", "b133", "b140han", "p101zfz", "auo", "boe")


def command(args):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=5)
        return {"returncode": p.returncode, "stdout": p.stdout.strip(),
                "stderr": p.stderr.strip()}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": str(exc)}


def fields(path, names):
    return {name: read(path / name) for name in names}


def policies(root=Path("/sys/devices/system/cpu")):
    cpufreq = root / "cpufreq"
    if not cpufreq.is_dir():
        return {}
    return {p.name: fields(p, (
        "affected_cpus", "related_cpus", "scaling_driver", "scaling_governor",
        "energy_performance_preference", "energy_performance_available_preferences",
        "scaling_min_freq", "scaling_max_freq", "cpuinfo_max_freq"))
        for p in sorted(cpufreq.glob("policy*"))}


def topology(root=Path("/sys/devices/system/cpu")):
    if not root.is_dir():
        return {}
    return {p.name: fields(p / "topology", ("core_id", "physical_package_id",
                "core_type", "cluster_id", "thread_siblings_list"))
        for p in sorted(root.glob("cpu[0-9]*")) if p.is_dir()}


def classify_panel(edid_summaries: list[str], product_name: str = "") -> dict:
    """Classify panel technology conservatively from EDID/model evidence.

    Never infers OLED solely from backlight sysfs absence; returns 'unknown'
    whenever explicit panel-model evidence is absent.
    """
    haystack = " ".join([*edid_summaries, product_name]).lower()
    oled_hits = [tok for tok in OLED_TOKENS if tok in haystack]
    if oled_hits:
        return {
            "panel_type": "oled",
            "confidence": "medium" if "oled" not in haystack else "high",
            "evidence": oled_hits,
        }
    ips_hits = [tok for tok in IPS_TOKENS if tok in haystack]
    if ips_hits:
        return {
            "panel_type": "ips",
            "confidence": "medium" if "ips" not in haystack else "high",
            "evidence": ips_hits,
        }
    return {
        "panel_type": "unknown",
        "confidence": "low",
        "evidence": [],
    }


def _find_open_device_holders(dev_prefixes: tuple[str, ...], proc_root: Path = Path("/proc")) -> list[dict]:
    """Best-effort, zero-root scan of user-owned processes holding GPU device fds."""
    holders: dict[tuple[int, str], set[str]] = {}
    if not proc_root.is_dir():
        return []
    for p in proc_root.glob("[0-9]*"):
        fd_dir = p / "fd"
        if not fd_dir.is_dir():
            continue
        try:
            entries = list(fd_dir.iterdir())
        except OSError:
            continue
        matched: set[str] = set()
        for fd in entries:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if any(target.startswith(prefix) for prefix in dev_prefixes):
                matched.add(target)
        if matched:
            comm = read(p / "comm") or "unknown"
            holders[(int(p.name), comm)] = matched
    return [
        {"pid": pid, "comm": comm, "devices": sorted(devs)}
        for (pid, comm), devs in sorted(holders.items())
    ]


def gpu_power_inventory(
    pci_root: Path = Path("/sys/bus/pci/devices"),
    drm_root: Path = Path("/sys/class/drm"),
    nvidia_params_path: Path = Path("/proc/driver/nvidia/params"),
    proc_root: Path = Path("/proc"),
) -> dict:
    """Inspect all PCI display/3D GPUs, runtime PM state, and hybrid/NVIDIA dGPU status."""
    gpus: list[dict] = []
    if pci_root.is_dir():
        for dev in sorted(pci_root.iterdir()):
            cls = read(dev / "class") or ""
            if not (cls.startswith("0x0300") or cls.startswith("0x0302") or cls.startswith("0x0380")):
                continue
            vendor_id = (read(dev / "vendor") or "").lower()
            device_id = (read(dev / "device") or "").lower()
            driver = None
            driver_link = dev / "driver"
            if driver_link.exists():
                driver = driver_link.resolve().name
            # 0x0302 is always a 3D controller (dGPU); NVIDIA on multi-GPU laptop is also dGPU.
            is_3d_controller = cls.startswith("0x0302")
            gpus.append(
                {
                    "bdf": dev.name,
                    "class": cls,
                    "vendor_id": vendor_id,
                    "vendor": PCI_VENDORS.get(vendor_id, vendor_id or "unknown"),
                    "device_id": device_id,
                    "driver": driver,
                    "boot_vga": read(dev / "boot_vga"),
                    "is_3d_controller": is_3d_controller,
                    "power_control": read(dev / "power/control"),
                    "runtime_status": read(dev / "power/runtime_status"),
                    "runtime_active_time_ms": read(dev / "power/runtime_active_time"),
                }
            )

    # Identify discrete GPU in multi-GPU laptops (non-boot_vga, 3D controller, or NVIDIA paired with iGPU).
    hybrid = len(gpus) > 1
    for g in gpus:
        g["role"] = (
            "dgpu"
            if (g["is_3d_controller"] or (hybrid and (g["boot_vga"] == "0" or g["vendor"] == "NVIDIA")))
            else "igpu"
        )

    nvidia_rtd3 = None
    nvidia_params_text = read(nvidia_params_path)
    if nvidia_params_text:
        m = re.search(r"DynamicPowerManagement:\s*(\S+)", nvidia_params_text)
        if m:
            nvidia_rtd3 = m.group(1)

    active_dgpus = [g for g in gpus if g["role"] == "dgpu" and g["runtime_status"] == "active"]
    nvidia_holders = (
        _find_open_device_holders(("/dev/nvidia",), proc_root=proc_root)
        if any(g["vendor"] == "NVIDIA" for g in active_dgpus)
        else []
    )

    return {
        "hybrid_gpu": hybrid,
        "gpus": gpus,
        "active_dgpus": [g["bdf"] for g in active_dgpus],
        "nvidia_rtd3": nvidia_rtd3,
        "aq_drm_devices": os.environ.get("AQ_DRM_DEVICES"),
        "nvidia_open_holders": nvidia_holders,
        "drm_drivers": [{"card": card, "device": str(dev), "driver": driver}
                        for card, dev, driver in devices(drm_root)],
    }


def amd_platform_info(
    cpu_root: Path = Path("/sys/devices/system/cpu"),
    drm_root: Path = Path("/sys/class/drm"),
    debug_root: Path = Path("/sys/kernel/debug"),
) -> dict:
    """Collect AMD Ryzen Mobile / amdgpu / amd_pmc power-management indicators."""
    pstate = fields(cpu_root / "amd_pstate", ("status", "prefcore"))
    abm: dict[str, str | None] = {}
    if drm_root.is_dir():
        for panel_savings in sorted(drm_root.glob("card*-eDP-*/amdgpu/panel_power_savings")):
            abm[panel_savings.parents[1].name] = read(panel_savings)
    pmc_dir = debug_root / "amd_pmc"
    return {
        "amd_pstate": pstate,
        "amdgpu_abm": abm,
        "amd_pmc_debugfs": pmc_dir.is_dir(),
    }


def als_sensors(iio_root: Path = Path("/sys/bus/iio/devices")) -> list[dict]:
    """Detect ambient light sensors exposed via Linux IIO subsystem."""
    found: list[dict] = []
    if not iio_root.is_dir():
        return found
    for dev in sorted(iio_root.glob("iio:device*")):
        raw = read(dev / "in_illuminance_raw")
        inp = read(dev / "in_illuminance_input")
        if raw is not None or inp is not None:
            found.append(
                {
                    "device": dev.name,
                    "name": read(dev / "name"),
                    "illuminance_raw": raw,
                    "illuminance_input": inp,
                }
            )
    return found


def hyprland_lua_config_expr(option: str, value: bool | int | float | str) -> str:
    """Build an Omarchy/Hyprland 0.56+ Lua `hl.config({...})` expression for a colon-delimited option."""
    if isinstance(value, bool):
        lua_val = "true" if value else "false"
    elif isinstance(value, (int, float)):
        lua_val = str(value)
    else:
        s = str(value).strip()
        if s.lower() in ("true", "false"):
            lua_val = s.lower()
        elif re.fullmatch(r"-?\d+(?:\.\d+)?", s):
            lua_val = s
        else:
            lua_val = json.dumps(s)
    expr = lua_val
    for part in reversed(option.split(":")):
        expr = f"{{{part}={expr}}}"
    return f"hl.config({expr})"


def hyprland_set_option(option: str, value: bool | int | float | str) -> bool:
    """Set a Hyprland option dynamically on both Omarchy Lua Hyprland (`eval`) and legacy (`keyword`)."""
    if not shutil.which("hyprctl"):
        return False
    str_val = ("true" if value else "false") if isinstance(value, bool) else str(value)
    kw = command(["hyprctl", "keyword", option, str_val])
    kw_out = (kw.get("stdout") or "") + (kw.get("stderr") or "")
    if kw.get("returncode") == 0 and "non-legacy" not in kw_out.lower() and "error" not in kw_out.lower() and "no such option" not in kw_out.lower():
        return True
    ev = command(["hyprctl", "eval", hyprland_lua_config_expr(option, value)])
    ev_out = (ev.get("stdout") or "") + (ev.get("stderr") or "")
    return ev.get("returncode") == 0 and "error" not in ev_out.lower()


def hyprland_visual_options() -> dict:
    """Query key Hyprland efficiency/visual options via hyprctl (zero side effects)."""
    if not shutil.which("hyprctl"):
        return {}
    keys = (
        "misc:vfr",
        "decoration:blur:enabled",
        "decoration:blur:passes",
        "decoration:shadow:enabled",
        "animations:enabled",
        "decoration:dim_inactive",
    )
    out: dict = {}
    for key in keys:
        res = command(["hyprctl", "getoption", key, "-j"])
        if res.get("returncode") == 0 and res.get("stdout"):
            try:
                parsed = json.loads(res["stdout"])
                if "bool" in parsed:
                    out[key] = bool(parsed["bool"])
                elif "int" in parsed:
                    out[key] = parsed["int"]
                elif "float" in parsed:
                    out[key] = parsed["float"]
                elif "str" in parsed:
                    out[key] = parsed["str"]
            except json.JSONDecodeError:
                pass
    return out


def acpi_enabled_wakeups(wakeup_path: Path = Path("/proc/acpi/wakeup")) -> list[dict]:
    """List ACPI devices currently marked `*enabled` for system wakeup."""
    text = read(wakeup_path)
    if not text:
        return []
    enabled: list[dict] = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 3 and "*enabled" in parts:
            enabled.append(
                {
                    "device": parts[0],
                    "s_state": parts[1],
                    "sysfs_node": parts[3] if len(parts) > 3 else "",
                }
            )
    return enabled


def video_decode_info(home: Path | None = None, dri_dirs: list[Path] | None = None) -> dict:
    """Inspect hardware video decode tooling, VA-API drivers, mpv, and browser flag files."""
    home = home or Path.home()
    flag_files: dict[str, list[str]] = {}
    for name in (
        "chromium-flags.conf",
        "microsoft-edge-stable-flags.conf",
        "brave-flags.conf",
        "chrome-flags.conf",
        "electron-flags.conf",
    ):
        p = home / ".config" / name
        if p.is_file():
            raw = read(p) or ""
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith("#")]
            flag_files[name] = lines

    search_dirs = dri_dirs if dri_dirs is not None else [
        Path("/usr/lib/dri"),
        Path("/usr/lib64/dri"),
        Path("/usr/lib/x86_64-linux-gnu/dri"),
    ]
    vaapi_drivers: list[str] = []
    seen_drv: set[str] = set()
    for d in search_dirs:
        if not d.is_dir():
            continue
        for drv in sorted(d.glob("*_drv_video.so")):
            if drv.name not in seen_drv:
                seen_drv.add(drv.name)
                vaapi_drivers.append(drv.name)

    mpv_installed = bool(shutil.which("mpv"))
    mpv_hwdec: str | None = None
    mpv_cfg_path: str | None = None
    for cfg in (home / ".config/mpv/mpv.conf", Path("/etc/mpv/mpv.conf")):
        if not cfg.is_file():
            continue
        raw = read(cfg) or ""
        for ln in raw.splitlines():
            clean = ln.split("#", 1)[0].strip()
            if not clean:
                continue
            m = re.match(r"^hwdec\s*=\s*(.+)$", clean)
            if m:
                mpv_hwdec = m.group(1).strip()
                mpv_cfg_path = str(cfg)
        if mpv_hwdec is not None:
            break

    vainfo_summary = None
    if shutil.which("vainfo"):
        res = command(["vainfo"])
        out = res.get("stdout", "")
        profiles = [ln.strip() for ln in out.splitlines() if "VAProfile" in ln and "VAEntrypointVLD" in ln]
        vainfo_summary = {
            "available": res.get("returncode") == 0,
            "decode_profile_count": len(profiles),
        }
    return {
        "vainfo": vainfo_summary,
        "vaapi_drivers": vaapi_drivers,
        "browser_flag_files": flag_files,
        "mpv": {
            "installed": mpv_installed,
            "hwdec": mpv_hwdec,
            "config_path": mpv_cfg_path,
        },
    }


def radio_state_info(
    usb_root: Path = Path("/sys/bus/usb/devices"),
    net_root: Path = Path("/sys/class/net"),
    rfkill_root: Path = Path("/sys/class/rfkill"),
) -> dict:
    """Inspect Bluetooth discovery/USB suspend state and Wi-Fi association state (zero-root)."""
    bt: dict = {
        "powered": None,
        "discovering": None,
        "discoverable": None,
        "connected_count": 0,
        "usb_bt_devices": [],
    }
    if shutil.which("bluetoothctl"):
        show = command(["bluetoothctl", "show"])
        if show.get("returncode") == 0:
            for ln in show.get("stdout", "").splitlines():
                s = ln.strip()
                if s.startswith("Powered:"):
                    bt["powered"] = s.split(":", 1)[1].strip().lower() == "yes"
                elif s.startswith("Discovering:"):
                    bt["discovering"] = s.split(":", 1)[1].strip().lower() == "yes"
                elif s.startswith("Discoverable:"):
                    bt["discoverable"] = s.split(":", 1)[1].strip().lower() == "yes"
        conn = command(["bluetoothctl", "devices", "Connected"])
        if conn.get("returncode") == 0:
            bt["connected_count"] = sum(
                1 for ln in conn.get("stdout", "").splitlines() if ln.strip().startswith("Device ")
            )

    if usb_root.is_dir():
        for dev in sorted(usb_root.iterdir()):
            cls = (read(dev / "bDeviceClass") or "").lower()
            if cls == "e0":
                vid = read(dev / "idVendor") or ""
                pid = read(dev / "idProduct") or ""
                bt["usb_bt_devices"].append(
                    {
                        "device": dev.name,
                        "vendor_product": f"{vid}:{pid}" if vid and pid else "",
                        "runtime_status": read(dev / "power/runtime_status") or "",
                    }
                )

    wlan_rfkill_blocked = False
    if rfkill_root.is_dir():
        for rf in sorted(rfkill_root.glob("rfkill*")):
            if (read(rf / "type") or "").lower() == "wlan":
                if read(rf / "soft") == "1" or read(rf / "hard") == "1":
                    wlan_rfkill_blocked = True

    wifi_interfaces: list[dict] = []
    if net_root.is_dir():
        for iface in sorted(net_root.glob("wl*")):
            operstate = (read(iface / "operstate") or "").lower()
            connected = operstate == "up"
            if shutil.which("iw"):
                link = command(["iw", "dev", iface.name, "link"])
                if link.get("returncode") == 0:
                    out = link.get("stdout", "")
                    if out.startswith("Connected to"):
                        connected = True
                    elif out.startswith("Not connected"):
                        connected = False
            wifi_interfaces.append(
                {
                    "name": iface.name,
                    "operstate": operstate,
                    "connected": connected,
                    "rfkill_blocked": wlan_rfkill_blocked,
                }
            )

    wifi_disconnected_powered = any(
        (not w["connected"]) and (not w["rfkill_blocked"]) for w in wifi_interfaces
    )
    return {
        "bluetooth": bt,
        "wifi_interfaces": wifi_interfaces,
        "wifi_disconnected_powered": wifi_disconnected_powered,
    }


def firmware_updates_info() -> dict:
    """Query cached fwupdmgr metadata for pending BIOS/EC/NVMe firmware updates (offline, fast)."""
    if not shutil.which("fwupdmgr"):
        return {"available": False, "updates": []}
    res = command(["fwupdmgr", "get-updates", "--json", "--no-authenticate"])
    rc = res.get("returncode")
    if rc == 2:
        return {"available": True, "updates": []}
    raw = res.get("stdout", "")
    if not raw:
        return {"available": True, "updates": []}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"available": True, "updates": []}
    updates: list[dict] = []
    for dev in data.get("Devices") or []:
        if not isinstance(dev, dict):
            continue
        rels = dev.get("Releases") or []
        upgrades = [
            r for r in rels
            if isinstance(r, dict) and ("is-upgrade" in (r.get("Flags") or []) or not r.get("Flags"))
        ]
        if not upgrades:
            continue
        top = upgrades[0]
        updates.append(
            {
                "name": str(dev.get("Name") or "Firmware"),
                "current_version": str(dev.get("Version") or ""),
                "latest_version": str(top.get("Version") or ""),
                "urgency": str(top.get("Urgency") or ""),
            }
        )
    return {"available": True, "updates": updates}


def read_omarchy_watts_settings(home: Path | None = None) -> dict:
    """Read ~/.local/state/omarchy-watts/settings.json if present."""
    base = home if home is not None else Path.home()
    path = base / ".local/state/omarchy-watts/settings.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


@contextlib.contextmanager
def temporary_measurement_guard(*, active: bool = True):
    """Prevent lock/screensaver and idle-dimming from skewing hands-off battery sweeps.

    Restores Stay Awake only if this guard enabled it (never disables a user's
    existing Stay Awake), and temporarily pauses omarchy-watts's built-in
    idle-dimmer in memory without modifying saved user settings.
    """
    if not active:
        yield
        return

    stay_awake_activated = False
    paused_watts_dim = False
    state_file = Path.home() / ".local/state/omarchy/indicators/stay-awake"
    if shutil.which("omarchy-toggle-idle") and not state_file.exists():
        res = subprocess.run(
            ["omarchy-toggle-idle", "stay-awake"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stay_awake_activated = res.returncode == 0

    if shutil.which("quickshell"):
        res = subprocess.run(
            ["quickshell", "ipc", "-p", "/usr/share/omarchy/shell", "call", "omarchy-watts", "setPaused", "true"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        paused_watts_dim = res.returncode == 0

    try:
        yield
    finally:
        if paused_watts_dim and shutil.which("quickshell"):
            subprocess.run(
                ["quickshell", "ipc", "-p", "/usr/share/omarchy/shell", "call", "omarchy-watts", "setPaused", "false"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if stay_awake_activated and shutil.which("omarchy-toggle-idle"):
            subprocess.run(
                ["omarchy-toggle-idle", "allow-idle"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


def inventory():
    dmi = Path("/sys/class/dmi/id")
    services = ("intel-lpmd.service", "intel_lpmd.service", "thermald.service",
                "power-profiles-daemon.service", "tlp.service", "tuned.service",
                "tuned-ppd.service", "auto-cpufreq.service", "system76-power.service")
    gpu_power = gpu_power_inventory()
    return {
        "bios": fields(dmi, ("bios_vendor", "bios_version", "bios_date", "product_version")),
        "os_release": read(Path("/etc/os-release")),
        "cpu_policies": policies(),
        "cpu_topology": topology(),
        "intel_pstate": fields(Path("/sys/devices/system/cpu/intel_pstate"),
                               ("status", "min_perf_pct", "max_perf_pct", "no_turbo", "hwp_dynamic_boost")),
        "amd_platform": amd_platform_info(),
        "gpu_drivers": gpu_power["drm_drivers"],
        "gpu_power": gpu_power,
        "power_services": command(["systemctl", "show", "--property=Id,LoadState,ActiveState,UnitFileState", *services]),
        "versions": {tool: command([tool, *args]) for tool, args in (
            ("hyprctl", ("version",)), ("glxinfo", ("-B",)),
            ("vulkaninfo", ("--summary",)), ("turbostat", ("--version",)),
            ("gputop", ("--help",))) if shutil.which(tool)},
        "monitors": command(["hyprctl", "monitors", "all", "-j"]) if shutil.which("hyprctl") else None,
        "hyprland_options": hyprland_visual_options(),
        "ambient_light_sensors": als_sensors(),
        "sleep_mode": read(Path("/sys/power/mem_sleep")),
        "acpi_enabled_wakeups": acpi_enabled_wakeups(),
        "pcie_aspm_policy": read(Path("/sys/module/pcie_aspm/parameters/policy")),
        "snd_hda_power_save": read(Path("/sys/module/snd_hda_intel/parameters/power_save")),
        "video_decode": video_decode_info(),
        "radio_state": radio_state_info(),
        "firmware_updates": firmware_updates_info(),
        "firmware_packages": command(["pacman", "-Q", "linux-firmware", "linux-firmware-intel", "linux-firmware-amdgpu", "mesa"])
            if shutil.which("pacman") else command(["rpm", "-q", "linux-firmware", "intel-gpu-firmware", "amd-gpu-firmware", "mesa-dri-drivers"]),
    }
