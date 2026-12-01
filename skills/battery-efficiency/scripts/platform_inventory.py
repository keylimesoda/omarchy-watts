"""Capability-based Linux platform inventory; no privileged writes."""
from pathlib import Path
from gpu_telemetry import devices, read
import subprocess
import shutil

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
    return {p.name: fields(p, (
        "affected_cpus", "related_cpus", "scaling_driver", "scaling_governor",
        "energy_performance_preference", "energy_performance_available_preferences",
        "scaling_min_freq", "scaling_max_freq", "cpuinfo_max_freq"))
        for p in sorted((root / "cpufreq").glob("policy*"))}

def topology(root=Path("/sys/devices/system/cpu")):
    return {p.name: fields(p / "topology", ("core_id", "physical_package_id",
                "core_type", "cluster_id", "thread_siblings_list"))
        for p in sorted(root.glob("cpu[0-9]*")) if p.is_dir()}

def inventory():
    dmi = Path("/sys/class/dmi/id")
    services = ("intel-lpmd.service", "intel_lpmd.service", "thermald.service",
                "power-profiles-daemon.service", "tlp.service", "tuned.service",
                "tuned-ppd.service", "auto-cpufreq.service", "system76-power.service")
    return {
        "bios": fields(dmi, ("bios_vendor", "bios_version", "bios_date", "product_version")),
        "os_release": read(Path("/etc/os-release")),
        "cpu_policies": policies(),
        "cpu_topology": topology(),
        "intel_pstate": fields(Path("/sys/devices/system/cpu/intel_pstate"),
                               ("status", "min_perf_pct", "max_perf_pct", "no_turbo", "hwp_dynamic_boost")),
        "gpu_drivers": [{"card": card, "device": str(dev), "driver": driver}
                        for card, dev, driver in devices()],
        "power_services": command(["systemctl", "show", "--property=Id,LoadState,ActiveState,UnitFileState", *services]),
        "versions": {tool: command([tool, *args]) for tool, args in (
            ("hyprctl", ("version",)), ("glxinfo", ("-B",)),
            ("vulkaninfo", ("--summary",)), ("turbostat", ("--version",)),
            ("gputop", ("--help",))) if shutil.which(tool)},
        "monitors": command(["hyprctl", "monitors", "all", "-j"]) if shutil.which("hyprctl") else None,
        "sleep_mode": read(Path("/sys/power/mem_sleep")),
        "firmware_packages": command(["pacman", "-Q", "linux-firmware", "linux-firmware-intel", "mesa"])
            if shutil.which("pacman") else command(["rpm", "-q", "linux-firmware", "intel-gpu-firmware", "mesa-dri-drivers"]),
    }
