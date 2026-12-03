# Durable & Reversible Battery Tuning Recipes

Always capture the exact initial runtime value, configuration file contents/existence and service state before any experiment. Settle for 30 seconds, then measure at least 60 seconds and repeat. Persist only changes the user approves. Revert examples below illustrate common original defaults; substitute captured values, restore backed-up files (or remove only newly created files), and verify readback. If a configuration file already exists, do not overwrite or remove it blindly.

---

## 1. Wi-Fi Power Saving (NetworkManager)

Many Linux/Omarchy installs leave Wi-Fi power saving off (`power_save: off`), which can cost 1–2 W continuously on idle Intel/Realtek/MediaTek Wi-Fi cards.

### Inspect
```bash
iw dev | awk '$1=="Interface"{print $2}' | while read -r iface; do
  echo "=== $iface ==="
  iw dev "$iface" get power_save
done
```

### Reversible test (current session only)
```bash
sudo iw dev <iface> set power_save on
```
Verify connectivity and latency (e.g., `ping -c 5 1.1.1.1`) and watch battery watts settle for 20–30 s.

### Persist across reconnects and reboots
Write `/etc/NetworkManager/conf.d/zz-wifi-powersave.conf`:
```ini
# Enable Wi-Fi power saving for connections using the default setting.
[connection]
wifi.powersave=3
```
(`3` = enable; `2` = disable; `zz-` sorts after distro/Omarchy defaults.)

Reload NetworkManager config and verify:
```bash
sudo nmcli general reload
iw dev <iface> get power_save
```

### Revert
```bash
sudo rm -f /etc/NetworkManager/conf.d/zz-wifi-powersave.conf
sudo nmcli general reload
sudo iw dev <iface> set power_save off
```

---

## 2. NVMe PCI Runtime Power Management

NVMe SSDs have **two separate** power-saving mechanisms:
- **NVMe APST** (Autonomous Power State Transitions) — handled internally by the SSD controller. Check with `sudo nvme get-feature /dev/nvme0 -f 0x0c -H` (if `nvme-cli` is installed).
- **PCIe Runtime PM** (`/sys/bus/pci/devices/<bdf>/power/control`) — defaults to `on` on many distros instead of `auto`.

### Inspect NVMe PCI devices
```bash
for dev in /sys/class/nvme/nvme*/device; do
  [ -d "$dev" ] || continue
  bdf=$(basename "$(readlink -f "$dev")")
  vendor=$(cat "$dev/vendor")
  device=$(cat "$dev/device")
  ctrl=$(cat "$dev/power/control")
  stat=$(cat "$dev/power/runtime_status")
  echo "$bdf vendor=$vendor device=$device control=$ctrl runtime_status=$stat"
done
```

### Reversible test
```bash
echo auto | sudo tee /sys/bus/pci/devices/<bdf>/power/control
```

### Persist (device-specific udev rule)
Use the exact vendor and device IDs from the inspect step above (avoid blanket PCI rules that touch unrelated devices):

Write `/etc/udev/rules.d/99-nvme-runtime-pm.rules`:
```udev
# Enable PCI runtime power management for this laptop's NVMe SSD.
ACTION=="add|change", SUBSYSTEM=="pci", ATTR{vendor}=="<vendor>", ATTR{device}=="<device>", TEST=="power/control", ATTR{power/control}="auto"
```

Reload udev and trigger:
```bash
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=pci --attr-match=vendor=<vendor> --attr-match=device=<device>
cat /sys/bus/pci/devices/<bdf>/power/control
```
Note: `runtime_status` may remain `active` whenever filesystems are doing background writes; that does not mean APST is disabled.

### Revert
```bash
sudo rm -f /etc/udev/rules.d/99-nvme-runtime-pm.rules
sudo udevadm control --reload-rules
echo on | sudo tee /sys/bus/pci/devices/<bdf>/power/control
```

---

## 3. Disable NMI Watchdog (Lower Priority, Optional)

PowerTOP frequently flags `kernel.nmi_watchdog = 1`. Disabling it removes periodic PMU interrupt overhead, at the tradeoff of disabling kernel hard-lockup detection. Offer this only as a lower-priority opt-in.

### Inspect & test
```bash
sysctl kernel.nmi_watchdog
sudo sysctl -w kernel.nmi_watchdog=0
```

### Persist
Write `/etc/sysctl.d/zz-power-saving.conf`:
```ini
# Disable the hard-lockup NMI watchdog to avoid its periodic overhead.
kernel.nmi_watchdog = 0
```
Apply with `sudo sysctl --system`.

### Revert
```bash
sudo rm -f /etc/sysctl.d/zz-power-saving.conf
sudo sysctl -w kernel.nmi_watchdog=1
```

---

## 4. Omarchy Display & Idle Strategy (Including Battery-Only Auto-Dim)

Animated screensavers keep the GPU and display awake during pauses. The highest-impact idle setup is usually:
1. **Disable screensaver** (`idle.screensaver: 0`)
2. **Dim backlight after 60 s idle on battery** (restoring brightness immediately on activity or when plugged into AC, respecting Wayland media/video inhibitors even while Stay Awake is active)
3. **Lock after 180 s (3 min)** — Omarchy's lock screen blanks the display 5 s later.

### Update `~/.config/omarchy/shell.json`
Back up `~/.config/omarchy/shell.json` first, then set under `"idle"`:
```json
"idle": {
  "screensaver": 0,
  "lock": 180
}
```
(`omarchy-shell` hot-reloads `shell.json` on save.)

### Battery-Only Auto-Dim (Built into `omarchy-watts` or Standalone)

If the `omarchy-watts` plugin is installed, click the **Watts widget** in the Omarchy bar and flip **Auto-dim on battery** (or run `omarchy-watts-tune tune apply idle-dim-service`). It auto-detects any internal backlight, only dims on battery (`UPower.onBattery`), pauses/restores cleanly on AC, and still dims when Stay Awake is on while respecting fullscreen video/call inhibitors.

If the user is not using the `omarchy-watts` bar plugin and wants a standalone service at `~/.config/omarchy/plugins/local.idle-dim/`, use `UPower.onBattery` and auto-detect `/sys/class/backlight/*` (requires `brightnessctl`):

**`~/.config/omarchy/plugins/local.idle-dim/manifest.json`:**
```json
{
  "schemaVersion": 1,
  "id": "local.idle-dim",
  "name": "Idle dimming",
  "version": "1.0.0",
  "author": "local",
  "description": "Dim the internal backlight after 60 seconds idle on battery and restore it on activity or AC power.",
  "kinds": ["service"],
  "entryPoints": {
    "service": "Service.qml"
  }
}
```

**`~/.config/omarchy/plugins/local.idle-dim/Service.qml`:**
```qml
import QtQuick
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

    // Discover the first available internal backlight device once at startup.
    Process {
        id: backlightDiscovery
        command: [
            "sh", "-c",
            "for d in /sys/class/backlight/*; do " +
            "[ -f \"$d/brightness\" ] && [ -f \"$d/max_brightness\" ] && { basename \"$d\"; break; }; " +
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
            // Preserve an explicit brightness adjustment made while idle.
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
        // Avoid leaving the backlight dim when the plugin is unloaded.
        if (device !== "" && (dimmed || (adjustment.running && operation === "dim")) && savedBrightness > 0) {
            if (currentBrightness() === dimBrightness)
                Quickshell.execDetached(["brightnessctl", "--quiet", "--device", device, "set", String(savedBrightness)])
        }
    }
}
```

Validate, enable, and test:
```bash
omarchy plugin validate ~/.config/omarchy/plugins/local.idle-dim
omarchy plugin enable local.idle-dim
quickshell ipc -p /usr/share/omarchy/shell call local.idle-dim status
quickshell ipc -p /usr/share/omarchy/shell call local.idle-dim preview
```
Disable/remove later with `omarchy plugin disable local.idle-dim`.

---

## 5. Auditing Omarchy Plugins, Hyprland Effects & Background Services

- **Bar widgets & overlays:** Run `omarchy plugin list` and inspect `~/.config/omarchy/shell.json`. Continuous-animation widgets (pets, particle cursor trails, always-on visualizers) prevent GPU RC6 sleep and wake Hyprland on every frame. Test disabling one at a time with `omarchy plugin disable <id>`.
- **Unused user services:** Check `systemctl --user --type=service --state=running`. Look for dictation overlays (e.g., `voxtype`), clipboard pollers, or sync agents the user does not use. Always explain what a service does before offering `systemctl --user disable --now <unit>`.
- **Hyprland effects:** Test `dim_inactive`, blur, or animations individually using runtime `hyprctl` calls and restore immediately if package/GPU watts do not drop measurably.
- **Browser wakeups:** When PowerTOP shows high wakeups from Chromium/Edge/Firefox GPU or renderer processes, recommend enabling **Sleeping Tabs** / **Efficiency Mode** / **Memory Saver** or identifying noisy pinned tabs rather than killing the browser blindly.

## Hybrid Intel, Xe and OLED

See [intel-hybrid.md](intel-hybrid.md), [intel-xe.md](intel-xe.md), and [oled-vrr.md](oled-vrr.md). No automated frequency cap, service installation or panel-mode changes are performed.
