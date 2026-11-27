import QtQuick
import QtQml
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Ui

BarWidget {
    id: root
    moduleName: "omarchy-watts"
    implicitWidth: vertical ? barSize : 146
    implicitHeight: vertical ? 65 : barSize

    readonly property color ink: bar ? bar.foreground : Color.foreground
    property var batteryPaths: []
    property real watts: -1
    property string powerState: ""
    property double lastGraphSample: 0
    readonly property real chartCeiling: Math.max(20, Math.ceil(Math.max.apply(null,
        [0].concat(history.samples.map(p => p.w === null ? 0 : p.w))) / 10) * 10)

    // In-memory history; no periodic disk writes.
    PersistentProperties {
        id: history
        reloadableId: "omarchy-watts-history"
        property var samples: []
    }

    // One-shot startup discovery of system batteries (BAT0, BAT1, BATT, CMB0,
    // macsmc-battery, etc.), ignoring peripheral HID/Bluetooth batteries whose
    // sysfs scope is "Device". After discovery, polling is pure FileView reads.
    Process {
        id: batteryDiscovery
        command: [
            "sh", "-c",
            "for d in /sys/class/power_supply/*; do " +
            "[ -f \"$d/type\" ] || continue; " +
            "[ \"$(cat \"$d/type\" 2>/dev/null)\" = \"Battery\" ] || continue; " +
            "if [ -f \"$d/scope\" ] && [ \"$(cat \"$d/scope\" 2>/dev/null)\" = \"Device\" ]; then continue; fi; " +
            "[ -f \"$d/uevent\" ] && printf '%s\\n' \"$d/uevent\"; " +
            "done"
        ]
        stdout: StdioCollector {
            waitForEnd: true
            onStreamFinished: {
                const found = String(text || "")
                    .split("\n")
                    .map(line => line.trim())
                    .filter(line => line.length > 0)
                root.batteryPaths = found
                Qt.callLater(root.sample)
            }
        }
    }

    Instantiator {
        id: batteryViews
        model: root.batteryPaths
        delegate: FileView {
            required property string modelData
            path: modelData
            blockAllReads: true
            printErrors: false
        }
        onObjectAdded: Qt.callLater(root.sample)
    }

    function parseUevent(raw) {
        const fields = {}
        for (const line of raw.split("\n")) {
            const at = line.indexOf("=")
            if (at > 0) fields[line.slice(0, at)] = line.slice(at + 1)
        }
        return fields
    }

    function sample() {
        const previousWatts = watts
        const previousState = powerState

        let dischargingWatts = 0
        let anyDischarging = false
        let anyValidWatts = false
        let fallbackState = ""

        for (let i = 0; i < batteryViews.count; i++) {
            const view = batteryViews.objectAt(i)
            if (!view) continue
            view.reload()
            const raw = view.text()
            if (!raw) continue

            const fields = parseUevent(raw)
            if (fields.POWER_SUPPLY_PRESENT === "0") continue

            const status = fields.POWER_SUPPLY_STATUS || ""
            if (!fallbackState && status) fallbackState = status

            if (status === "Discharging") {
                anyDischarging = true
                let w = NaN
                if (fields.POWER_SUPPLY_POWER_NOW !== undefined) {
                    w = Math.abs(Number(fields.POWER_SUPPLY_POWER_NOW)) / 1000000
                } else if (fields.POWER_SUPPLY_CURRENT_NOW !== undefined && fields.POWER_SUPPLY_VOLTAGE_NOW !== undefined) {
                    w = Math.abs(Number(fields.POWER_SUPPLY_CURRENT_NOW)) * Math.abs(Number(fields.POWER_SUPPLY_VOLTAGE_NOW)) / 1e12
                }
                if (isFinite(w) && w >= 0) {
                    dischargingWatts += w
                    anyValidWatts = true
                }
            }
        }

        powerState = anyDischarging ? "Discharging" : fallbackState
        watts = anyDischarging && anyValidWatts ? dischargingWatts : -1

        const now = Date.now()
        // Read four times a second, but only redraw immediately for a new
        // measurement; otherwise advance the history once per second.
        if (now - lastGraphSample < 1000 && watts === previousWatts && powerState === previousState)
            return
        lastGraphSample = now

        const points = history.samples.filter(p => p.t > now - 120000 && p.t <= now)
        // Preserve a visible gap across suspend and missing readings.
        if (points.length && now - points[points.length - 1].t > 3000)
            points.push({t: now - 1, w: null})
        points.push({t: now, w: watts >= 0 ? watts : null})
        history.samples = points.slice(-482)
        chart.requestPaint()
    }

    Timer {
        interval: 250
        running: true
        repeat: true
        onTriggered: root.sample()
    }

    Component.onCompleted: batteryDiscovery.running = true

    Text {
        id: reading
        x: root.vertical ? 0 : 4
        y: root.vertical ? 2 : (root.height - height) / 2
        width: root.vertical ? root.width : 49
        horizontalAlignment: Text.AlignRight
        textFormat: Text.PlainText
        text: root.watts >= 0 ? I18n.formatNumber(root.watts, 1) + " W"
            : root.powerState === "" ? "— W" : "AC"
        font.family: root.bar ? root.bar.fontFamily : Style.font.family
        font.pixelSize: 11
        color: root.ink
    }

    Canvas {
        id: chart
        x: root.vertical ? 3 : 61
        y: root.vertical ? 25 : (root.height - height) / 2
        width: root.vertical ? root.width - 6 : 81
        height: root.vertical ? 32 : Math.min(17, root.height - 6)
        onWidthChanged: requestPaint()
        onHeightChanged: requestPaint()
        Connections {
            target: root
            function onInkChanged() { chart.requestPaint() }
        }
        onPaint: {
            const ctx = getContext("2d")
            ctx.clearRect(0, 0, width, height)
            ctx.strokeStyle = root.ink
            ctx.lineWidth = 1
            // Fixed 0–20 W scale under normal loads. The dotted line is 5 W.
            ctx.globalAlpha = 0.3
            const guide = height - 1 - 5 / root.chartCeiling * (height - 2)
            ctx.beginPath()
            for (let x = 0; x < width; x += 4) {
                ctx.moveTo(x, guide); ctx.lineTo(x + 1, guide)
            }
            ctx.stroke()
            ctx.globalAlpha = 1
            ctx.lineWidth = 1.3
            ctx.lineJoin = "round"
            ctx.beginPath()
            const points = history.samples
            const end = points.length ? points[points.length - 1].t : Date.now()
            let drawing = false
            for (const p of points) {
                if (p.w === null) { drawing = false; continue }
                const x = (p.t - (end - 120000)) / 120000 * (width - 2) + 1
                const y = height - 1 - Math.min(p.w / root.chartCeiling, 1) * (height - 2)
                if (drawing) ctx.lineTo(x, y)
                else ctx.moveTo(x, y)
                drawing = true
            }
            ctx.stroke()
        }
    }
}
