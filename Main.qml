import QtQuick
import "providers"

Item {
    id: root
    visible: false

    property var settings: ({})
    property bool paused: false

    HubProvider {
        id: hubProvider
        settings: root.settings
    }

    property var provider: hubProvider
    property bool refreshing: hubProvider ? hubProvider.refreshing : false
    property int refreshIntervalSec: {
        var raw = Number(root.setting("refreshIntervalSec", 60))
        if (!isFinite(raw) || raw < 10) return 60
        return Math.min(1800, Math.round(raw))
    }

    Timer {
        id: autoRefreshTimer
        interval: (hubProvider && hubProvider.hasActiveSession) ? 10000 : (root.refreshIntervalSec * 1000)
        running: !root.paused
        repeat: true
        onTriggered: root.refreshAll()
    }

    Component.onCompleted: {
        if (!root.paused) root.refreshAll(false)
    }

    Connections {
        target: hubProvider
        function onHasActiveSessionChanged() {
            if (autoRefreshTimer.running) autoRefreshTimer.restart()
        }
    }

    function setting(name, fallback) {
        var value = settings ? settings[name] : undefined
        return value === undefined || value === null ? fallback : value
    }

    function refreshAll(force) {
        hubProvider.refresh(force === true)
    }

    function formatNumber(n) {
        if (n === undefined || n === null) return "0"
        var num = Number(n)
        if (!isFinite(num)) return "0"
        if (num >= 1e9) return (num / 1e9).toFixed(2) + "B"
        if (num >= 1e6) return (num / 1e6).toFixed(1) + "M"
        if (num >= 1e3) return (num / 1e3).toFixed(1) + "K"
        return String(Math.round(num))
    }

    function formatCost(val) {
        if (val === undefined || val === null) return "$0.00"
        var n = Number(val)
        if (!isFinite(n) || n <= 0) return "$0.00"
        if (n < 0.01) return "<$0.01"
        if (n >= 1000) return "$" + (n / 1000).toFixed(1) + "k"
        return "$" + n.toFixed(2)
    }
}
