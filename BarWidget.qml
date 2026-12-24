import QtQuick
import QtQml
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
    id: root
    moduleName: "omarchy-watts"
    implicitWidth: vertical ? barSize : 146
    implicitHeight: vertical ? 65 : barSize

    readonly property color ink: bar ? bar.foreground : Color.foreground
    readonly property color popupInk: Commons.Color.popups.text
    readonly property var wattsService: bar && bar.shell ? bar.shell.serviceFor("omarchy-watts") : null
    readonly property string pluginDir: Qt.resolvedUrl(".").toString().replace(/^file:\/\//, "").replace(/\/$/, "")

    property bool popupOpen: false
    property bool showTargetInfo: false
    property var batteryPaths: []
    property real watts: -1
    property string powerState: ""
    property double lastGraphSample: 0

    function close() {
        popupOpen = false
        showTargetInfo = false
    }

    readonly property real chartCeiling: Math.max(20, Math.ceil(Math.max.apply(null,
        [0].concat(history.samples.map(p => p.w === null ? 0 : p.w))) / 10) * 10)

    readonly property var windowStats: {
        let minW = Infinity
        let maxW = -Infinity
        let sumW = 0
        let count = 0
        for (const p of history.samples) {
            if (p.w === null || !isFinite(p.w)) continue
            if (p.w < minW) minW = p.w
            if (p.w > maxW) maxW = p.w
            sumW += p.w
            count += 1
        }
        if (count === 0) return null
        return { min: minW, max: maxW, avg: sumW / count, count: count }
    }

    readonly property string autoDimDescription: {
        if (!wattsService) return "Dims after 1 min idle"
        if (!wattsService.hasBacklight) return "No backlight detected"
        if (wattsService.idleDimEnabled && !wattsService.onBattery) return "Paused on AC"
        const secs = wattsService.idleDimTimeout
        const when = secs % 60 === 0 ? (secs / 60) + " min" : secs + "s"
        return "Dims after " + when + " idle"
    }

    // Live efficiency score updated automatically from the rolling 2-minute quiet floor
    // (or live discharge watts right after unplugging) — zero extra polling.
    readonly property var liveScore: {
        const low = wattsService ? wattsService.targetLowW : 3.5
        const high = wattsService ? wattsService.targetHighW : 5.5
        const label = wattsService ? wattsService.hardwareClassLabel : "Linux laptop"
        const goalRange = I18n.formatNumber(low, 1) + "–" + I18n.formatNumber(high, 1) + " W"

        const refW = (windowStats && windowStats.count >= 15)
            ? windowStats.min
            : (watts >= 0 ? watts : null)
        const refLabel = (windowStats && windowStats.count >= 15) ? "2-min low" : "Current draw"

        if (refW === null || !isFinite(refW)) {
            return {
                score: null,
                pct: 0,
                label: label,
                goalRange: goalRange,
                refLabel: "Current draw",
                refValue: "Plugged in",
                verdictLabel: "Status",
                verdictValue: "On AC",
                inZone: false
            }
        }

        let score = 0
        let verdictLabel = ""
        let verdictValue = ""
        let inZone = false
        if (refW <= low) {
            score = 100
            inZone = true
            verdictLabel = "Target"
            verdictValue = "Optimal"
        } else if (refW <= high) {
            score = Math.min(99, Math.max(85, Math.round(85 + 14 * (high - refW) / Math.max(0.1, high - low))))
            inZone = true
            verdictLabel = "Target"
            verdictValue = "In range"
        } else if (refW <= high + 2.5) {
            score = Math.min(84, Math.max(55, Math.round(84 - 29 * (refW - high) / 2.5)))
            verdictLabel = "Above target"
            verdictValue = "+" + I18n.formatNumber(refW - high, 1) + " W"
        } else {
            score = Math.max(10, Math.round(54 - (refW - (high + 2.5)) * 6))
            verdictLabel = "Above target"
            verdictValue = "+" + I18n.formatNumber(refW - high, 1) + " W"
        }
        return {
            score: score,
            pct: score / 100.0,
            label: label,
            goalRange: goalRange,
            refLabel: refLabel,
            refValue: I18n.formatNumber(refW, 1) + " W",
            verdictLabel: verdictLabel,
            verdictValue: verdictValue,
            inZone: inZone
        }
    }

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
        // Poll once per second: the sparkline's history already advances on a
        // one-second cadence, and laptop EC power registers refresh every 5-10
        // s regardless (see the sensor lag tip in the README), so faster polls
        // cost wakeups without ever surfacing a reading earlier.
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
        interval: 1000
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

    MouseArea {
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        acceptedButtons: Qt.LeftButton | Qt.RightButton
        onClicked: {
            if (root.bar) root.bar.hideTooltip(root)
            root.popupOpen = !root.popupOpen
        }
        onEntered: {
            if (!root.bar || root.popupOpen) return
            const status = root.watts >= 0 ? I18n.formatNumber(root.watts, 1) + " W" : (root.powerState || "AC")
            root.bar.showTooltip(root, status + " · Click for battery options")
        }
        onExited: if (root.bar) root.bar.hideTooltip(root)
    }

    PopupCard {
        id: popup
        anchorItem: root
        bar: root.bar
        owner: root
        open: root.popupOpen
        contentWidth: popup.fittedContentWidth(Style.space(268))
        contentHeight: popup.fittedContentHeight(column.implicitHeight)

        Column {
            id: column
            width: parent.width
            spacing: Style.space(8)

            Column {
                width: parent.width
                spacing: Style.space(2)

                Text {
                    width: parent.width
                    textFormat: Text.PlainText
                    text: root.watts >= 0
                        ? I18n.formatNumber(root.watts, 1) + " W"
                        : root.powerState === "" ? "No battery" : "Plugged in"
                    color: root.popupInk
                    font.family: Style.font.family
                    font.pixelSize: Style.font.title
                    font.bold: true
                }

                Text {
                    width: parent.width
                    textFormat: Text.PlainText
                    text: root.windowStats
                        ? "2 min: " + I18n.formatNumber(root.windowStats.min, 1) + "–"
                          + I18n.formatNumber(root.windowStats.max, 1) + " W · avg "
                          + I18n.formatNumber(root.windowStats.avg, 1) + " W"
                        : "Unplug to track discharge"
                    color: root.popupInk
                    opacity: 0.72
                    font.family: Style.font.family
                    font.pixelSize: Style.font.caption
                }
            }

            Column {
                width: parent.width
                spacing: Style.space(5)

                Item {
                    width: parent.width
                    height: scoreTitle.implicitHeight

                    Text {
                        id: scoreTitle
                        anchors.left: parent.left
                        textFormat: Text.PlainText
                        text: "Efficiency  " + (root.showTargetInfo ? "▾" : "▸")
                        color: root.popupInk
                        opacity: 0.82
                        font.family: Style.font.family
                        font.pixelSize: Style.font.caption
                    }

                    Text {
                        anchors.right: parent.right
                        textFormat: Text.PlainText
                        text: root.liveScore.score !== null ? root.liveScore.score + " / 100" : "—"
                        color: root.popupInk
                        font.family: Style.font.family
                        font.pixelSize: Style.font.caption
                        font.bold: true
                    }

                    MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.showTargetInfo = !root.showTargetInfo
                    }
                }

                Rectangle {
                    width: parent.width
                    height: 4
                    radius: 2
                    color: Qt.rgba(root.popupInk.r, root.popupInk.g, root.popupInk.b, 0.18)

                    Rectangle {
                        width: Math.max(0, Math.round(parent.width * root.liveScore.pct))
                        height: parent.height
                        radius: parent.radius
                        color: root.popupInk
                    }
                }

                Column {
                    visible: root.showTargetInfo
                    width: parent.width
                    spacing: Style.space(5)
                    topPadding: Style.space(6)
                    bottomPadding: Style.space(4)

                    Repeater {
                        model: root.wattsService && root.wattsService.hardwareBreakdown ? root.wattsService.hardwareBreakdown : []
                        delegate: Item {
                            required property var modelData
                            width: column.width
                            height: Math.max(compLeft.implicitHeight, compRight.implicitHeight)

                            Text {
                                id: compLeft
                                anchors.left: parent.left
                                textFormat: Text.PlainText
                                text: modelData.detail
                                color: root.popupInk
                                opacity: 0.78
                                font.family: Style.font.family
                                font.pixelSize: Style.font.caption
                            }

                            Text {
                                id: compRight
                                anchors.right: parent.right
                                textFormat: Text.PlainText
                                text: I18n.formatNumber(modelData.low_w, 1) + "–" + I18n.formatNumber(modelData.high_w, 1) + " W"
                                color: root.popupInk
                                opacity: 0.78
                                font.family: Style.font.family
                                font.pixelSize: Style.font.caption
                            }
                        }
                    }

                    Rectangle {
                        width: parent.width
                        height: 1
                        color: Qt.rgba(root.popupInk.r, root.popupInk.g, root.popupInk.b, 0.16)
                    }

                    Item {
                        width: parent.width
                        height: Math.max(goalLeft.implicitHeight, goalRight.implicitHeight)

                        Text {
                            id: goalLeft
                            anchors.left: parent.left
                            textFormat: Text.PlainText
                            text: "Target idle"
                            color: root.popupInk
                            opacity: 0.78
                            font.family: Style.font.family
                            font.pixelSize: Style.font.caption
                        }

                        Text {
                            id: goalRight
                            anchors.right: parent.right
                            textFormat: Text.PlainText
                            text: root.liveScore.goalRange
                            color: root.popupInk
                            opacity: 0.78
                            font.family: Style.font.family
                            font.pixelSize: Style.font.caption
                        }
                    }

                    Item {
                        width: parent.width
                        height: Math.max(floorLeft.implicitHeight, floorRight.implicitHeight)

                        Text {
                            id: floorLeft
                            anchors.left: parent.left
                            textFormat: Text.PlainText
                            text: root.liveScore.refLabel
                            color: root.popupInk
                            opacity: 0.78
                            font.family: Style.font.family
                            font.pixelSize: Style.font.caption
                        }

                        Text {
                            id: floorRight
                            anchors.right: parent.right
                            textFormat: Text.PlainText
                            text: root.liveScore.refValue
                            color: root.popupInk
                            opacity: 0.78
                            font.family: Style.font.family
                            font.pixelSize: Style.font.caption
                        }
                    }

                    Item {
                        width: parent.width
                        height: Math.max(verdictLeft.implicitHeight, verdictRight.implicitHeight)

                        Text {
                            id: verdictLeft
                            anchors.left: parent.left
                            textFormat: Text.PlainText
                            text: root.liveScore.verdictLabel
                            color: root.popupInk
                            font.family: Style.font.family
                            font.pixelSize: Style.font.caption
                            font.bold: true
                        }

                        Text {
                            id: verdictRight
                            anchors.right: parent.right
                            textFormat: Text.PlainText
                            text: root.liveScore.verdictValue
                            color: root.popupInk
                            font.family: Style.font.family
                            font.pixelSize: Style.font.caption
                            font.bold: true
                        }
                    }
                }
            }

            PanelSeparator {
                width: parent.width
                foreground: root.popupInk
            }

            Toggle {
                width: parent.width
                foreground: root.popupInk
                accent: root.popupInk
                label: "Auto-dim on battery"
                description: root.autoDimDescription
                checked: root.wattsService ? root.wattsService.idleDimEnabled : false
                enabled: root.wattsService ? root.wattsService.hasBacklight : false
                onClicked: if (root.wattsService) root.wattsService.toggleIdleDim()
            }

            PanelSeparator {
                width: parent.width
                foreground: root.popupInk
            }

            Button {
                width: parent.width
                foreground: root.popupInk
                accent: root.popupInk
                text: "Battery Optimizer"
                bordered: true
                focusable: true
                onClicked: {
                    root.close()
                    Quickshell.execDetached(["omarchy-launch-tui", root.pluginDir + "/omarchy-watts-tune"])
                }
            }
        }
    }
}
