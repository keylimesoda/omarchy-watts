#!/usr/bin/env python3
"""Transactional, reversible battery tuning applier & rollback engine.

Applies named, evidence-backed recipes one by one, snapshots exact pre-change
config files and runtime state into ~/.local/state/omarchy-watts/applied.json,
checks durability with `status`, and cleanly reverts individual recipes or all
changes with `revert`.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from platform_inventory import hyprland_set_option


IDLE_DIM_MANIFEST = {
    "schemaVersion": 1,
    "id": "local.idle-dim",
    "name": "Idle dimming",
    "version": "1.0.0",
    "author": "local",
    "description": "Dim the internal backlight after 60 seconds idle on battery and restore it on activity or AC power.",
    "kinds": ["service"],
    "entryPoints": {"service": "Service.qml"},
}

IDLE_DIM_SERVICE_QML = """import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Services.UPower
import Quickshell.Wayland

Item {
    id: root
    property var shell: null
    property string device: ""
    property bool dimmed: false
    property int savedBrightness: 0
    property int dimBrightness: 0
    property string operation: ""
    property bool failed: false
    readonly property bool onBattery: !!UPower.onBattery
    readonly property bool dimmingEnabled: device !== "" && onBattery
    readonly property bool wantDim: (dimmingEnabled && idle.isIdle) || (device !== "" && previewTimer.running)
    onWantDimChanged: { failed = false; reconcile() }

    Process {
        id: backlightDiscovery
        command: [
            "sh", "-c",
            "for d in /sys/class/backlight/*; do " +
            "[ -f \\"$d/brightness\\" ] && [ -f \\"$d/max_brightness\\" ] && { basename \\"$d\\"; break; }; " +
            "done"
        ]
        stdout: StdioCollector {
            waitForEnd: true
            onStreamFinished: {
                root.device = String(text || "").trim()
            }
        }
    }

    FileView {
        id: level
        path: root.device !== "" ? "/sys/class/backlight/" + root.device + "/brightness" : ""
        blockAllReads: true
        printErrors: false
    }
    FileView {
        id: maximum
        path: root.device !== "" ? "/sys/class/backlight/" + root.device + "/max_brightness" : ""
        blockAllReads: true
        printErrors: false
    }

    function currentBrightness() {
        if (root.device === "") return 0
        level.reload()
        return Number(level.text().trim())
    }

    function reconcile() {
        if (root.device === "" || adjustment.running || failed) return
        if (wantDim && !dimmed) {
            maximum.reload()
            const top = Number(maximum.text().trim())
            const current = currentBrightness()
            if (!(top > 0) || !(current > 0)) return
            const target = Math.max(1, Math.round(top * 0.10))
            if (current <= target) return
            savedBrightness = current
            dimBrightness = target
            operation = "dim"
            adjustment.command = ["brightnessctl", "--quiet", "--device", device, "set", String(target)]
            adjustment.running = true
        } else if (!wantDim && dimmed) {
            if (currentBrightness() !== dimBrightness) { dimmed = false; return }
            operation = "restore"
            adjustment.command = ["brightnessctl", "--quiet", "--device", device, "set", String(savedBrightness)]
            adjustment.running = true
        }
    }

    Process {
        id: adjustment
        onExited: function(code) {
            if (code === 0) root.dimmed = root.operation === "dim"
            else { root.failed = true; console.warn("Idle brightness adjustment failed:", code) }
            Qt.callLater(root.reconcile)
        }
    }

    IdleMonitor {
        id: idle
        enabled: root.dimmingEnabled
        timeout: 60
        respectInhibitors: true
    }

    Timer { id: previewTimer; interval: 3000; onRunningChanged: Qt.callLater(root.reconcile) }

    IpcHandler {
        target: "local.idle-dim"
        function status(): string {
            return JSON.stringify({
                device: root.device,
                onBattery: root.onBattery,
                enabled: root.dimmingEnabled,
                timeout: idle.timeout,
                dimmed: root.dimmed,
                savedBrightness: root.savedBrightness,
                dimBrightness: root.dimBrightness,
                idle: idle.isIdle,
                failed: root.failed
            })
        }
        function preview(): string {
            previewTimer.restart()
            return "Dimming preview for 3 seconds"
        }
    }

    Component.onCompleted: backlightDiscovery.running = true
    Component.onDestruction: {
        if (device !== "" && (dimmed || (adjustment.running && operation === "dim")) && savedBrightness > 0) {
            if (currentBrightness() === dimBrightness)
                Quickshell.execDetached(["brightnessctl", "--quiet", "--device", device, "set", String(savedBrightness)])
        }
    }
}
"""


RECIPES_META = {
    "omarchy-idle": {
        "tier": 1,
        "requires_root": False,
        "summary": "Disable Omarchy animated screensaver and set idle lock to 180s in shell.json",
    },
    "idle-dim-service": {
        "tier": 1,
        "requires_root": False,
        "summary": "Enable battery-only idle dimming (dims panel to 10% after 60s idle on battery; pauses on AC)",
    },
    "power-profile-saver": {
        "tier": 1,
        "requires_root": False,
        "summary": "Switch powerprofilesctl profile to power-saver (records previous profile)",
    },
    "hyprland-vfr": {
        "tier": 1,
        "requires_root": False,
        "summary": "Enable Hyprland misc:vfr = true (Variable Frame Rate for static idle)",
    },
    "wifi-powersave": {
        "tier": 1,
        "requires_root": True,
        "summary": "Persist Wi-Fi power saving via /etc/NetworkManager/conf.d/zz-wifi-powersave.conf",
    },
    "nvme-runtime-pm": {
        "tier": 1,
        "requires_root": True,
        "summary": "Persist device-specific NVMe PCI runtime PM via /etc/udev/rules.d/99-nvme-runtime-pm.rules",
    },
    "nmi-watchdog": {
        "tier": 2,
        "requires_root": True,
        "summary": "Disable kernel NMI watchdog via /etc/sysctl.d/zz-power-saving.conf (opt-in; disables hard-lockup detector)",
    },
}


class TuneContext:
    def __init__(
        self,
        *,
        root: Path = Path("/"),
        home: Path | None = None,
        state_dir: Path | None = None,
        run_system_cmds: bool = True,
        sys_root: Path = Path("/sys"),
    ):
        self.root = root
        self.home = home if home is not None else Path.home()
        self.state_dir = state_dir if state_dir is not None else (self.home / ".local/state/omarchy-watts")
        self.ledger_path = self.state_dir / "applied.json"
        self.backup_dir = self.state_dir / "backups"
        self.run_system_cmds = run_system_cmds
        self.sys_root = sys_root

    def etc_path(self, rel: str) -> Path:
        return self.root / rel.lstrip("/")

    def needs_elevation(self, path: Path) -> bool:
        return self.root == Path("/") and os.geteuid() != 0 and str(path).startswith("/etc/")

    def _elevate_prefix(self) -> list[str]:
        if os.geteuid() == 0:
            return []
        if sys.stdin.isatty() and shutil.which("sudo"):
            return ["sudo"]
        if shutil.which("pkexec"):
            return ["pkexec"]
        if shutil.which("sudo"):
            return ["sudo"]
        raise RuntimeError("Need sudo or pkexec to modify system configuration under /etc.")

    def run(self, cmd: list[str], *, elevate: bool = False, input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess | None:
        if not self.run_system_cmds:
            return None
        full = (self._elevate_prefix() + cmd) if (elevate and self.root == Path("/")) else cmd
        return subprocess.run(full, input=input_text, text=True, capture_output=True, check=check)

    def write_file(self, path: Path, content: str) -> None:
        if self.needs_elevation(path):
            self.run(["mkdir", "-p", str(path.parent)], elevate=True)
            self.run(["tee", str(path)], elevate=True, input_text=content)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)

    def remove_file(self, path: Path) -> None:
        if not path.exists() and not path.is_symlink():
            return
        if self.needs_elevation(path):
            self.run(["rm", "-f", str(path)], elevate=True)
        else:
            path.unlink()

    def load_ledger(self) -> dict:
        if not self.ledger_path.is_file():
            return {"version": 1, "applied": {}}
        try:
            data = json.loads(self.ledger_path.read_text())
            if isinstance(data, dict) and isinstance(data.get("applied"), dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {"version": 1, "applied": {}}

    def save_ledger(self, ledger: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path.write_text(json.dumps(ledger, indent=2) + "\n")

    def snapshot_file(self, recipe_id: str, path: Path) -> dict:
        """Record whether a target file existed and save an exact backup if so."""
        existed = path.is_file()
        backup_path = None
        if existed:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            safe_name = f"{recipe_id}__{path.name}__{ts}.bak"
            dest = self.backup_dir / safe_name
            dest.write_text(path.read_text(errors="replace"))
            backup_path = str(dest)
        return {"path": str(path), "existed": existed, "backup_path": backup_path}

    def restore_file(self, file_record: dict) -> None:
        path = Path(file_record["path"])
        if file_record.get("existed"):
            bak = file_record.get("backup_path")
            if bak and Path(bak).is_file():
                self.write_file(path, Path(bak).read_text(errors="replace"))
        else:
            self.remove_file(path)


def _discover_nvme_ids(sys_root: Path) -> list[dict]:
    items: list[dict] = []
    nvme_root = sys_root / "class/nvme"
    if not nvme_root.is_dir():
        return items
    for ctrl in sorted(nvme_root.glob("nvme*")):
        dev = ctrl / "device"
        if not dev.is_dir():
            continue
        try:
            vendor = (dev / "vendor").read_text().strip()
            device = (dev / "device").read_text().strip()
            ctrl_val = (dev / "power/control").read_text().strip()
        except OSError:
            continue
        if vendor and device:
            items.append(
                {
                    "name": ctrl.name,
                    "bdf": dev.resolve().name,
                    "vendor": vendor,
                    "device": device,
                    "original_control": ctrl_val,
                }
            )
    return items


def _discover_wifi_ifaces(ctx: TuneContext) -> list[tuple[str, str]]:
    if not ctx.run_system_cmds or not shutil.which("iw"):
        return []
    res = ctx.run(["iw", "dev"], check=False)
    if not res or res.returncode != 0:
        return []
    out: list[tuple[str, str]] = []
    for line in res.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[0] == "Interface":
            iface = parts[1]
            ps = ctx.run(["iw", "dev", iface, "get", "power_save"], check=False)
            state = "on" if (ps and "on" in ps.stdout.lower()) else "off"
            out.append((iface, state))
    return out


def plan_recipe(ctx: TuneContext, recipe_id: str) -> dict:
    if recipe_id not in RECIPES_META:
        raise ValueError(f"Unknown recipe: {recipe_id}")
    meta = RECIPES_META[recipe_id]
    actions: list[str] = []
    if recipe_id == "omarchy-idle":
        actions.append(f"Update {ctx.home / '.config/omarchy/shell.json'}: idle.screensaver=0, idle.lock=180 (backing up original)")
    elif recipe_id == "idle-dim-service":
        if (ctx.home / ".config/omarchy/plugins/omarchy-watts/Service.qml").is_file():
            actions.append(f"Enable built-in battery-only auto-dim in {ctx.state_dir / 'settings.json'} (toggleable anytime from the Watts widget)")
        else:
            pdir = ctx.home / ".config/omarchy/plugins/local.idle-dim"
            actions.append(f"Create {pdir}/manifest.json and {pdir}/Service.qml")
            actions.append("Run `omarchy plugin validate` and `omarchy plugin enable local.idle-dim`")
    elif recipe_id == "power-profile-saver":
        actions.append("Run `powerprofilesctl set power-saver` (recording previous profile for revert)")
    elif recipe_id == "hyprland-vfr":
        actions.append("Run `hyprctl keyword misc:vfr true` and save ~/.config/hypr/conf.d/zz-omarchy-watts-vfr.conf")
    elif recipe_id == "wifi-powersave":
        actions.append(f"Write {ctx.etc_path('etc/NetworkManager/conf.d/zz-wifi-powersave.conf')} (wifi.powersave=3)")
        actions.append("Reload NetworkManager (`nmcli general reload`) and enable live `iw power_save on`")
    elif recipe_id == "nvme-runtime-pm":
        nvmes = _discover_nvme_ids(ctx.sys_root)
        actions.append(
            f"Write device-specific {ctx.etc_path('etc/udev/rules.d/99-nvme-runtime-pm.rules')} "
            f"for {len(nvmes)} detected NVMe device(s) and reload udev"
        )
    elif recipe_id == "nmi-watchdog":
        actions.append(f"Write {ctx.etc_path('etc/sysctl.d/zz-power-saving.conf')} (kernel.nmi_watchdog = 0) and apply sysctl")
    return {"id": recipe_id, **meta, "actions": actions}


def apply_recipe(ctx: TuneContext, recipe_id: str) -> dict:
    if recipe_id not in RECIPES_META:
        raise ValueError(f"Unknown recipe: {recipe_id}")
    ledger = ctx.load_ledger()
    if recipe_id in ledger["applied"]:
        return {"id": recipe_id, "status": "already_applied", "record": ledger["applied"][recipe_id]}

    files: list[dict] = []
    runtime: dict = {}

    if recipe_id == "omarchy-idle":
        shell_path = ctx.home / ".config/omarchy/shell.json"
        files.append(ctx.snapshot_file(recipe_id, shell_path))
        data = json.loads(shell_path.read_text()) if shell_path.is_file() else {"version": 1}
        idle = dict(data.get("idle") or {})
        runtime["previous_idle"] = dict(idle)
        idle["screensaver"] = 0
        idle["lock"] = 180
        data["idle"] = idle
        ctx.write_file(shell_path, json.dumps(data, indent=2) + "\n")

    elif recipe_id == "idle-dim-service":
        if ctx.run_system_cmds and shutil.which("omarchy"):
            existing = ctx.run(["omarchy", "plugin", "list", "--json"], check=False)
            if existing and existing.returncode == 0 and existing.stdout.strip():
                try:
                    for plug in json.loads(existing.stdout):
                        pid = str(plug.get("id") or "")
                        if plug.get("enabled") and pid.endswith(".idle-dim") and pid != "local.idle-dim":
                            raise RuntimeError(
                                f"Another idle-dim plugin ('{pid}') is already enabled; skipping to avoid fighting over brightness."
                            )
                except json.JSONDecodeError:
                    pass
        builtin_service = ctx.home / ".config/omarchy/plugins/omarchy-watts/Service.qml"
        if builtin_service.is_file():
            settings_path = ctx.state_dir / "settings.json"
            files.append(ctx.snapshot_file(recipe_id, settings_path))
            current_settings: dict = {}
            if settings_path.is_file():
                try:
                    loaded = json.loads(settings_path.read_text())
                    if isinstance(loaded, dict):
                        current_settings = loaded
                except (OSError, json.JSONDecodeError):
                    pass
            runtime["mode"] = "omarchy-watts-builtin"
            runtime["previous_idle_dim"] = bool(current_settings.get("idleDim", False))
            current_settings["idleDim"] = True
            current_settings.setdefault("idleDimTimeout", 60)
            current_settings.setdefault("idleDimPercent", 10)
            ctx.write_file(settings_path, json.dumps(current_settings, indent=2) + "\n")
            if ctx.run_system_cmds and shutil.which("quickshell"):
                ctx.run(
                    ["quickshell", "ipc", "-p", "/usr/share/omarchy/shell", "call", "omarchy-watts", "setIdleDim", "true"],
                    check=False,
                )
        else:
            pdir = ctx.home / ".config/omarchy/plugins/local.idle-dim"
            manifest_path = pdir / "manifest.json"
            service_path = pdir / "Service.qml"
            files.append(ctx.snapshot_file(recipe_id, manifest_path))
            files.append(ctx.snapshot_file(recipe_id, service_path))
            ctx.write_file(manifest_path, json.dumps(IDLE_DIM_MANIFEST, indent=2) + "\n")
            ctx.write_file(service_path, IDLE_DIM_SERVICE_QML)
            if ctx.run_system_cmds and shutil.which("omarchy"):
                ctx.run(["omarchy", "plugin", "validate", str(pdir)], check=True)
                ctx.run(["omarchy", "plugin", "enable", "local.idle-dim"], check=True)
            runtime["mode"] = "standalone-plugin"
            runtime["plugin_dir"] = str(pdir)

    elif recipe_id == "power-profile-saver":
        prev = ""
        if ctx.run_system_cmds and shutil.which("powerprofilesctl"):
            res = ctx.run(["powerprofilesctl", "get"], check=False)
            prev = res.stdout.strip() if res else ""
            ctx.run(["powerprofilesctl", "set", "power-saver"], check=True)
        runtime["previous_profile"] = prev or "balanced"

    elif recipe_id == "hyprland-vfr":
        prev_vfr: bool | int = 0
        if ctx.run_system_cmds and shutil.which("hyprctl"):
            res = ctx.run(["hyprctl", "getoption", "misc:vfr", "-j"], check=False)
            out_txt = ((res.stdout or "") + (res.stderr or "")) if res else ""
            if not res or res.returncode != 0 or "no such option" in out_txt.lower():
                raise RuntimeError(
                    "Hyprland does not expose 'misc:vfr' on this version (VFR is built-in/automatic on Hyprland 0.56+)."
                )
            try:
                parsed = json.loads(res.stdout)
                if "bool" in parsed:
                    prev_vfr = bool(parsed["bool"])
                else:
                    prev_vfr = parsed.get("int", 0)
            except json.JSONDecodeError:
                pass
        conf_path = ctx.home / ".config/hypr/conf.d/zz-omarchy-watts-vfr.conf"
        files.append(ctx.snapshot_file(recipe_id, conf_path))
        ctx.write_file(conf_path, "# Enabled by omarchy-watts (reversible via tune.py revert hyprland-vfr)\nmisc {\n    vfr = true\n}\n")
        if ctx.run_system_cmds and shutil.which("hyprctl"):
            runtime["previous_vfr"] = prev_vfr
            hyprland_set_option("misc:vfr", True)

    elif recipe_id == "wifi-powersave":
        conf_path = ctx.etc_path("etc/NetworkManager/conf.d/zz-wifi-powersave.conf")
        files.append(ctx.snapshot_file(recipe_id, conf_path))
        runtime["wifi_before"] = _discover_wifi_ifaces(ctx)
        content = (
            "# Managed by omarchy-watts (revert via tune.py revert wifi-powersave)\n"
            "[connection]\n"
            "wifi.powersave=3\n"
        )
        ctx.write_file(conf_path, content)
        if ctx.run_system_cmds:
            if shutil.which("nmcli"):
                ctx.run(["nmcli", "general", "reload"], elevate=True, check=False)
            for iface, _state in runtime["wifi_before"]:
                ctx.run(["iw", "dev", iface, "set", "power_save", "on"], elevate=True, check=False)

    elif recipe_id == "nvme-runtime-pm":
        nvmes = _discover_nvme_ids(ctx.sys_root)
        if not nvmes:
            raise RuntimeError("No NVMe controllers discovered under /sys/class/nvme.")
        conf_path = ctx.etc_path("etc/udev/rules.d/99-nvme-runtime-pm.rules")
        files.append(ctx.snapshot_file(recipe_id, conf_path))
        runtime["nvme_devices"] = nvmes
        seen_pairs: set[tuple[str, str]] = set()
        rule_lines = ["# Managed by omarchy-watts (device-specific NVMe PCI runtime PM)"]
        for n in nvmes:
            pair = (n["vendor"], n["device"])
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            rule_lines.append(
                f'ACTION=="add|change", SUBSYSTEM=="pci", ATTR{{vendor}}=="{n["vendor"]}", '
                f'ATTR{{device}}=="{n["device"]}", TEST=="power/control", ATTR{{power/control}}="auto"'
            )
        ctx.write_file(conf_path, "\n".join(rule_lines) + "\n")
        if ctx.run_system_cmds and shutil.which("udevadm"):
            ctx.run(["udevadm", "control", "--reload-rules"], elevate=True, check=False)
            for vendor, device in seen_pairs:
                ctx.run(
                    ["udevadm", "trigger", "--subsystem-match=pci", f"--attr-match=vendor={vendor}", f"--attr-match=device={device}"],
                    elevate=True,
                    check=False,
                )

    elif recipe_id == "nmi-watchdog":
        conf_path = ctx.etc_path("etc/sysctl.d/zz-power-saving.conf")
        files.append(ctx.snapshot_file(recipe_id, conf_path))
        prev_val = "1"
        wd = ctx.root / "proc/sys/kernel/nmi_watchdog"
        if wd.is_file():
            try:
                prev_val = wd.read_text().strip() or "1"
            except OSError:
                pass
        runtime["previous_nmi_watchdog"] = prev_val
        ctx.write_file(
            conf_path,
            "# Managed by omarchy-watts (revert via tune.py revert nmi-watchdog)\nkernel.nmi_watchdog = 0\n",
        )
        if ctx.run_system_cmds and shutil.which("sysctl"):
            ctx.run(["sysctl", "-w", "kernel.nmi_watchdog=0"], elevate=True, check=False)

    record = {
        "applied_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "files": files,
        "runtime": runtime,
    }
    ledger["applied"][recipe_id] = record
    ctx.save_ledger(ledger)
    return {"id": recipe_id, "status": "applied", "record": record}


def revert_recipe(ctx: TuneContext, recipe_id: str) -> dict:
    ledger = ctx.load_ledger()
    record = ledger["applied"].get(recipe_id)
    if not record:
        return {"id": recipe_id, "status": "not_applied"}

    runtime = record.get("runtime") or {}
    if recipe_id == "idle-dim-service" and runtime.get("mode") != "omarchy-watts-builtin" and ctx.run_system_cmds and shutil.which("omarchy"):
        ctx.run(["omarchy", "plugin", "disable", "local.idle-dim"], check=False)

    for f_rec in record.get("files") or []:
        ctx.restore_file(f_rec)

    if recipe_id == "idle-dim-service":
        if runtime.get("mode") == "omarchy-watts-builtin":
            prev_val = "true" if runtime.get("previous_idle_dim") else "false"
            if ctx.run_system_cmds and shutil.which("quickshell"):
                ctx.run(
                    ["quickshell", "ipc", "-p", "/usr/share/omarchy/shell", "call", "omarchy-watts", "setIdleDim", prev_val],
                    check=False,
                )
        else:
            pdir = Path(runtime.get("plugin_dir") or (ctx.home / ".config/omarchy/plugins/local.idle-dim"))
            if pdir.is_dir():
                try:
                    if not any(pdir.iterdir()):
                        pdir.rmdir()
                except OSError:
                    pass
    elif recipe_id == "power-profile-saver":
        prev = runtime.get("previous_profile")
        if prev and ctx.run_system_cmds and shutil.which("powerprofilesctl"):
            ctx.run(["powerprofilesctl", "set", prev], check=False)
    elif recipe_id == "hyprland-vfr":
        prev = runtime.get("previous_vfr")
        if prev is not None and ctx.run_system_cmds and shutil.which("hyprctl"):
            hyprland_set_option("misc:vfr", bool(prev))
    elif recipe_id == "wifi-powersave" and ctx.run_system_cmds:
        if shutil.which("nmcli"):
            ctx.run(["nmcli", "general", "reload"], elevate=True, check=False)
        for iface, state in runtime.get("wifi_before") or []:
            ctx.run(["iw", "dev", iface, "set", "power_save", state], elevate=True, check=False)
    elif recipe_id == "nvme-runtime-pm" and ctx.run_system_cmds:
        if shutil.which("udevadm"):
            ctx.run(["udevadm", "control", "--reload-rules"], elevate=True, check=False)
        for n in runtime.get("nvme_devices") or []:
            ctrl_path = Path("/sys/bus/pci/devices") / n["bdf"] / "power/control"
            orig = n.get("original_control") or "on"
            if ctrl_path.is_file():
                ctx.run(["tee", str(ctrl_path)], elevate=True, input_text=orig + "\n", check=False)
    elif recipe_id == "nmi-watchdog" and ctx.run_system_cmds and shutil.which("sysctl"):
        prev = runtime.get("previous_nmi_watchdog") or "1"
        ctx.run(["sysctl", "-w", f"kernel.nmi_watchdog={prev}"], elevate=True, check=False)

    del ledger["applied"][recipe_id]
    ctx.save_ledger(ledger)
    return {"id": recipe_id, "status": "reverted"}


def status_report(ctx: TuneContext) -> dict:
    ledger = ctx.load_ledger()
    rows: list[dict] = []
    for rid, rec in sorted(ledger["applied"].items()):
        file_checks = []
        all_present = True
        for f in rec.get("files") or []:
            exists = Path(f["path"]).is_file()
            if not exists:
                all_present = False
            file_checks.append({"path": f["path"], "exists": exists})
        rows.append(
            {
                "id": rid,
                "applied_at": rec.get("applied_at"),
                "files_intact": all_present,
                "files": file_checks,
            }
        )
    return {"ledger": str(ctx.ledger_path), "applied": rows}


def main() -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--home", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--no-system-cmds", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(description="Transactional, reversible Omarchy battery tuning engine.")
    parser.add_argument("--root", type=Path, default=Path("/"))
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--no-system-cmds", action="store_true", help="Skip live systemctl/nmcli/udev/hyprctl calls (dry/test)")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")

    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", parents=[common], help="List available reversible recipes")
    p_plan = sub.add_parser("plan", parents=[common], help="Preview exact changes for one or more recipes")
    p_plan.add_argument("recipes", nargs="+")
    p_apply = sub.add_parser("apply", parents=[common], help="Apply one or more recipes with rollback tracking")
    p_apply.add_argument("recipes", nargs="+")
    sub.add_parser("status", parents=[common], help="Check durability of applied recipes")
    p_rev = sub.add_parser("revert", parents=[common], help="Revert specific recipes or --all")
    p_rev.add_argument("recipes", nargs="*")
    p_rev.add_argument("--all", action="store_true", help="Revert all recipes tracked in the ledger")
    args = parser.parse_args()

    ctx = TuneContext(
        root=args.root,
        home=args.home,
        state_dir=args.state_dir,
        run_system_cmds=not args.no_system_cmds,
    )

    cmd_name = os.environ.get("OMARCHY_WATTS_CMD") or "omarchy-watts-tune"
    try:
        if args.cmd == "list":
            ledger = ctx.load_ledger()
            out = [
                {"id": rid, "applied": rid in ledger["applied"], **meta}
                for rid, meta in RECIPES_META.items()
            ]
            if args.json:
                print(json.dumps(out, indent=2))
            else:
                for item in out:
                    tag = "[APPLIED]" if item["applied"] else "[       ]"
                    root_tag = "root" if item["requires_root"] else "user"
                    print(f"{tag} {item['id']:<20} (Tier {item['tier']}, {root_tag})  {item['summary']}")
            return

        if args.cmd == "plan":
            plans = [plan_recipe(ctx, rid) for rid in args.recipes]
            if args.json:
                print(json.dumps(plans, indent=2))
            else:
                for pl in plans:
                    print(f"Plan: {pl['id']} (Tier {pl['tier']}, root={pl['requires_root']})")
                    for a in pl["actions"]:
                        print(f"  - {a}")
            return

        if args.cmd == "apply":
            results = [apply_recipe(ctx, rid) for rid in args.recipes]
            if args.json:
                print(json.dumps(results, indent=2))
            else:
                applied_ids = []
                for r in results:
                    print(f"[{r['status'].upper()}] {r['id']}")
                    if r["status"] == "applied":
                        applied_ids.append(r["id"])
                if applied_ids:
                    print("")
                    print(f"Rollback ledger saved: {ctx.ledger_path}")
                    print(f"Undo anytime:          {cmd_name} tune revert {' '.join(applied_ids)}")
                    print(f"Verify durability:     {cmd_name} tune status")
            return

        if args.cmd == "status":
            st = status_report(ctx)
            if args.json:
                print(json.dumps(st, indent=2))
            else:
                if not st["applied"]:
                    print("No omarchy-watts recipes are currently applied.")
                else:
                    print(f"Ledger: {st['ledger']}")
                    for r in st["applied"]:
                        ok = "INTACT" if r["files_intact"] else "DRIFTED"
                        print(f"  [{ok}] {r['id']:<20} applied_at={r['applied_at']}")
                    print(f"\nUndo all: {cmd_name} tune revert --all")
            return

        if args.cmd == "revert":
            ledger = ctx.load_ledger()
            targets = list(ledger["applied"].keys()) if args.all else args.recipes
            if not targets:
                print("Nothing to revert.")
                return
            results = [revert_recipe(ctx, rid) for rid in targets]
            if args.json:
                print(json.dumps(results, indent=2))
            else:
                for r in results:
                    print(f"[{r['status'].upper()}] {r['id']}")
    except KeyboardInterrupt:
        print("\nCanceled.", file=sys.stderr)
        raise SystemExit(130)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
