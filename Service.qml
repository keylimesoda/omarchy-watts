import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Services.UPower
import Quickshell.Wayland

// Single-instance background service for omarchy-watts:
// - Manages battery-only idle screen dimming (auto-detecting any internal backlight)
// - Pauses automatically on AC power (UPower.onBattery) and restores brightness on plug-in
// - Still dims when Omarchy's Stay Awake lock-suppressor is active, while respecting
//   Wayland idle inhibitors (fullscreen video, calls, etc.)
// - Persists user preference in ~/.local/state/omarchy-watts/settings.json
Item {
    id: root
    property var shell: null

    readonly property string settingsDir: Quickshell.env("HOME") + "/.local/state/omarchy-watts"
    readonly property string settingsPath: settingsDir + "/settings.json"

    property string device: ""
    property bool idleDimEnabled: false
    property int idleDimTimeout: 60
    property int idleDimPercent: 10

    property string hardwareClassLabel: "Linux laptop"
    property real targetLowW: 3.5
    property real targetHighW: 5.5

    property bool dimmed: false
    property int savedBrightness: 0
    property int dimBrightness: 0
    property string operation: ""
    property bool failed: false
    property bool measurementPaused: false

    readonly property bool onBattery: !!UPower.onBattery
    readonly property bool hasBacklight: device !== ""
    readonly property bool dimmingActive: hasBacklight && idleDimEnabled && onBattery && !measurementPaused
    readonly property bool wantDim: (dimmingActive && idle.isIdle) || (hasBacklight && previewTimer.running)

    onWantDimChanged: {
        failed = false
        reconcile()
    }

    // One-shot discovery of the first internal backlight device at startup.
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

    // One-shot hardware-class idle wattage target lookup at startup (no polling).
    Process {
        id: hardwareDiscovery
        command: [
            "python3", "-c",
            "import json, pathlib, re\n" +
            "cpu = ''\n" +
            "p = pathlib.Path('/proc/cpuinfo')\n" +
            "if p.is_file():\n" +
            "  for ln in p.read_text(errors='ignore').splitlines():\n" +
            "    if ln.lower().startswith('model name'): cpu = ln.split(':', 1)[1].strip(); break\n" +
            "c = cpu.lower()\n" +
            "gpus = [d for d in pathlib.Path('/sys/bus/pci/devices').glob('*') if (d/'class').is_file() and (d/'class').read_text(errors='ignore').strip()[:6] in ('0x0300','0x0302')]\n" +
            "hybrid = len(gpus) > 1\n" +
            "ws = bool(re.search(r'\\b(i[579]-\\d{4,5}h[xk]?|ultra\\s+x?[579]\\s+\\d{3}hx|ryzen\\s+[579]\\s+\\d{4}hx)\\b', c))\n" +
            "ulp = bool('apple' in c or 'core(tm) ultra' in c or 'core ultra' in c or 'ryzen ai' in c or re.search(r'\\bultra\\s+x?[579]\\s+[123]\\d{2}[uvh]?\\b', c))\n" +
            "ub = bool(re.search(r'\\b(i[357]-\\d{4,5}[upg]\\d?|ryzen\\s+[357]\\s+\\d{4}u)\\b', c) or '11th gen' in c or '12th gen' in c or '13th gen' in c)\n" +
            "if hybrid or ws: out = ('Dedicated-GPU laptop' if hybrid else 'Performance laptop', 4.5, 7.0)\n" +
            "elif ulp: out = ('Modern ultra-efficient laptop', 2.5, 4.0)\n" +
            "elif ub: out = ('Ultrabook', 3.0, 4.5)\n" +
            "else: out = ('Linux laptop', 3.5, 5.5)\n" +
            "print(json.dumps({'label': out[0], 'low': out[1], 'high': out[2]}))"
        ]
        stdout: StdioCollector {
            waitForEnd: true
            onStreamFinished: {
                const raw = String(text || "").trim()
                if (!raw) return
                try {
                    const parsed = JSON.parse(raw)
                    if (typeof parsed.label === "string" && parsed.label) root.hardwareClassLabel = parsed.label
                    if (typeof parsed.low === "number" && parsed.low > 0) root.targetLowW = parsed.low
                    if (typeof parsed.high === "number" && parsed.high > root.targetLowW) root.targetHighW = parsed.high
                } catch (e) {}
            }
        }
    }

    FileView {
        id: settingsView
        path: root.settingsPath
        blockAllReads: true
        watchChanges: true
        printErrors: false
        onFileChanged: root.loadSettings()
    }

    function loadSettings() {
        settingsView.reload()
        const raw = String(settingsView.text() || "").trim()
        if (!raw) return
        try {
            const parsed = JSON.parse(raw)
            if (typeof parsed.idleDim === "boolean") root.idleDimEnabled = parsed.idleDim
            if (typeof parsed.idleDimTimeout === "number" && parsed.idleDimTimeout >= 10)
                root.idleDimTimeout = Math.round(parsed.idleDimTimeout)
            if (typeof parsed.idleDimPercent === "number" && parsed.idleDimPercent >= 1 && parsed.idleDimPercent <= 50)
                root.idleDimPercent = Math.round(parsed.idleDimPercent)
        } catch (e) {
            // Keep defaults if settings file is invalid JSON.
        }
    }

    Process {
        id: settingsWriter
    }

    function saveSettings() {
        const payload = JSON.stringify({
            idleDim: root.idleDimEnabled,
            idleDimTimeout: root.idleDimTimeout,
            idleDimPercent: root.idleDimPercent
        }, null, 2) + "\n"
        settingsWriter.command = [
            "python3", "-c",
            "import pathlib, sys; p = pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True, exist_ok=True); " +
            "tmp = p.with_suffix('.tmp'); tmp.write_text(sys.argv[2]); tmp.replace(p)",
            root.settingsPath,
            payload
        ]
        settingsWriter.running = true
    }

    function setIdleDim(enabled) {
        const next = !!enabled
        if (root.idleDimEnabled === next) return
        root.idleDimEnabled = next
        root.failed = false
        saveSettings()
        reconcile()
    }

    function toggleIdleDim() {
        setIdleDim(!root.idleDimEnabled)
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
            const target = Math.max(1, Math.round(top * (root.idleDimPercent / 100.0)))
            if (current <= target) return
            savedBrightness = current
            dimBrightness = target
            operation = "dim"
            adjustment.command = ["brightnessctl", "--quiet", "--device", device, "set", String(target)]
            adjustment.running = true
        } else if (!wantDim && dimmed) {
            // Preserve any explicit brightness adjustment the user made while dimmed.
            if (currentBrightness() !== dimBrightness) {
                dimmed = false
                return
            }
            operation = "restore"
            adjustment.command = ["brightnessctl", "--quiet", "--device", device, "set", String(savedBrightness)]
            adjustment.running = true
        }
    }

    Process {
        id: adjustment
        onExited: function(code) {
            if (code === 0) root.dimmed = root.operation === "dim"
            else {
                root.failed = true
                console.warn("omarchy-watts idle brightness adjustment failed:", code)
            }
            Qt.callLater(root.reconcile)
        }
    }

    // Native Wayland idle monitor: respects media/video inhibitors, intentionally
    // independent of Omarchy's Stay Awake lock toggle, gated strictly on UPower.onBattery.
    IdleMonitor {
        id: idle
        enabled: root.dimmingActive
        timeout: root.idleDimTimeout
        respectInhibitors: true
    }

    Timer {
        id: previewTimer
        interval: 3000
        onRunningChanged: Qt.callLater(root.reconcile)
    }

    // Safety net: auto-resume if an automated measurement script exits abnormally.
    Timer {
        id: pauseSafetyTimer
        interval: 900000
        onTriggered: root.measurementPaused = false
    }

    IpcHandler {
        target: "omarchy-watts"
        function status(): string {
            return JSON.stringify({
                device: root.device,
                idleDimEnabled: root.idleDimEnabled,
                onBattery: root.onBattery,
                active: root.dimmingActive,
                measurementPaused: root.measurementPaused,
                timeout: root.idleDimTimeout,
                dimPercent: root.idleDimPercent,
                dimmed: root.dimmed,
                idle: idle.isIdle,
                failed: root.failed,
                hardwareTarget: {
                    label: root.hardwareClassLabel,
                    lowW: root.targetLowW,
                    highW: root.targetHighW
                }
            })
        }
        function toggleIdleDim(): string {
            root.toggleIdleDim()
            return root.idleDimEnabled ? "enabled" : "disabled"
        }
        function setIdleDim(enabled: string): string {
            root.setIdleDim(enabled === "true" || enabled === "1" || enabled === "on")
            return root.idleDimEnabled ? "enabled" : "disabled"
        }
        function setPaused(paused: string): string {
            const next = paused === "true" || paused === "1" || paused === "on"
            root.measurementPaused = next
            if (next) pauseSafetyTimer.restart()
            else pauseSafetyTimer.stop()
            return next ? "paused" : "resumed"
        }
        function preview(): string {
            previewTimer.restart()
            return "Dimming preview for 3 seconds"
        }
    }

    Component.onCompleted: {
        loadSettings()
        backlightDiscovery.running = true
        hardwareDiscovery.running = true
    }

    Component.onDestruction: {
        // Never leave the backlight dimmed when the plugin unloads or reloads.
        if (device !== "" && (dimmed || (adjustment.running && operation === "dim")) && savedBrightness > 0) {
            if (currentBrightness() === dimBrightness)
                Quickshell.execDetached(["brightnessctl", "--quiet", "--device", device, "set", String(savedBrightness)])
        }
    }
}
