import QtQuick
import Quickshell
import Quickshell.Io

Item {
    id: root
    visible: false

    property var settings: ({})
    property bool ready: false
    property bool refreshing: false
    property bool active: false
    property string activeStatus: "Idle"
    property bool hasActiveSession: false
    property string usageStatusText: ""
    property string authHelpText: ""

    // Combined Top-Level Metrics (double for cumulative token counters to avoid 32-bit int overflow)
    property int todayPrompts: 0
    property int todaySessions: 0
    property int todaySteps: 0
    property double todayTotalTokens: 0
    property double todayTokenCost: 0.0
    property double todayCacheReadTokens: 0
    property double todayCacheCreationTokens: 0
    property double todayCacheHitRate: 0.0
    property var todayTokensByAgent: ({})
    property var todayTokenCostByAgent: ({})

    property var recentDays: []
    property int totalPrompts: 0
    property int totalSessions: 0
    property int totalSteps: 0

    property var activeSessions: []
    property var recentSessions: []
    property var toolUsage: ({})
    property var quotaGroups: []
    property var quotaStatus: ({})
    property var spend: ({})
    property var activeAgentCounts: ({ "claude": 0, "antigravity": 0, "codex": 0 })
    property var agentStates: ({})

    // Dedicated Sub-Provider Data
    property var claudeData: ({})
    property var antigravityData: ({})
    property var codexData: ({})

    property string updatedAt: ""
    property double lastUpdatedMs: 0
    property double lastFullRefreshMs: 0

    // Script paths
    readonly property string scannerScriptPath: pathFromUrl(Qt.resolvedUrl("../scripts/hub_scanner.py"))
    readonly property string hooksScriptPath: pathFromUrl(Qt.resolvedUrl("../scripts/hub_hooks.py"))

    // Live Hooks State
    property bool hooksInstalled: false
    property bool claudeHooksInstalled: false
    property bool antigravityHooksInstalled: false
    property bool hooksKnown: false
    property bool hooksBusy: false
    property string hooksError: ""

    // Queued refresh/hook flags so rapid user actions aren't silently dropped
    property bool _pendingRefresh: false
    property bool _pendingForce: false
    property string _pendingHookAction: ""
    property string _pendingHookAgent: ""
    property string _lastScannerStderr: ""
    property string _lastHooksStderr: ""

    function pathFromUrl(url) {
        var value = String(url || "")
        if (value.indexOf("file://") === 0) {
            try {
                return decodeURIComponent(value.substring(7))
            } catch (e) {
                return value.substring(7)
            }
        }
        return value
    }

    property double refreshStartTime: 0

    Timer {
        id: minRefreshDurationTimer
        interval: 800
        repeat: false
        onTriggered: root.refreshing = false
    }

    Process {
        id: scanner
        running: false
        command: []

        stdout: StdioCollector {
            id: scannerOut
            waitForEnd: true
            onStreamFinished: root.applyUsage(scannerOut.text)
        }

        stderr: StdioCollector {
            id: scannerErr
            waitForEnd: true
            onStreamFinished: {
                var t = scannerErr.text
                if (t && t.trim() !== "") {
                    root._lastScannerStderr = t.trim()
                    console.warn("agent-hub/scanner", root._lastScannerStderr)
                }
            }
        }

        onExited: function(exitCode, exitStatus) {
            var elapsed = Date.now() - root.refreshStartTime
            if (elapsed < 800) {
                minRefreshDurationTimer.interval = Math.max(50, 800 - elapsed)
                minRefreshDurationTimer.restart()
            } else {
                root.refreshing = false
            }

            if (exitCode !== 0) {
                root.usageStatusText = "Scanner error (exit " + exitCode + ")"
                root.authHelpText = root._lastScannerStderr || "Agent Hub scanner exited with an error. Check that python3 is installed."
            }

            if (root._pendingRefresh) {
                var nextForce = root._pendingForce
                root._pendingRefresh = false
                root._pendingForce = false
                Qt.callLater(function() { root.refresh(nextForce) })
            }
        }
    }

    Process {
        id: hooksProc
        running: false
        command: []

        stdout: StdioCollector {
            id: hooksOut
            waitForEnd: true
            onStreamFinished: root.applyHooksResult(hooksOut.text)
        }

        stderr: StdioCollector {
            id: hooksErr
            waitForEnd: true
            onStreamFinished: {
                var t = hooksErr.text
                if (t && t.trim() !== "") {
                    root._lastHooksStderr = t.trim()
                    console.warn("agent-hub/hooks", root._lastHooksStderr)
                }
            }
        }

        onExited: function(exitCode, exitStatus) {
            root.hooksBusy = false
            if (exitCode !== 0) {
                root.hooksError = root._lastHooksStderr || ("Hooks command exited with code " + exitCode)
            }
            if (root._pendingHookAction !== "") {
                var nextAct = root._pendingHookAction
                var nextAg = root._pendingHookAgent
                root._pendingHookAction = ""
                root._pendingHookAgent = ""
                Qt.callLater(function() { root.runHooksAction(nextAct, nextAg) })
            }
        }
    }

    function applyHooksResult(content) {
        var raw = String(content || "").trim()
        if (!raw)
            return
        try {
            var data = JSON.parse(raw)
            if (data.installed !== undefined)
                root.hooksInstalled = data.installed === true
            if (data.claudeInstalled !== undefined)
                root.claudeHooksInstalled = data.claudeInstalled === true
            if (data.antigravityInstalled !== undefined)
                root.antigravityHooksInstalled = data.antigravityInstalled === true
            root.hooksKnown = true
            root.hooksError = ""
        } catch (e) {
            root.hooksError = String(e)
            console.error("agent-hub/hooks", "Failed to parse hooks result:", e)
        }
    }

    function runHooksAction(action, agent) {
        if (hooksProc.running) {
            root._pendingHookAction = action
            root._pendingHookAgent = agent || ""
            return
        }
        root.hooksBusy = true
        root.hooksError = ""
        root._lastHooksStderr = ""
        var cmd = ["python3", root.hooksScriptPath, action]
        if (agent) {
            cmd.push("--agent", agent)
        }
        hooksProc.command = cmd
        hooksProc.running = true
    }

    function checkHooks() {
        runHooksAction("status")
    }

    function installHooks(agent) {
        runHooksAction("install", agent || "all")
    }

    function removeHooks(agent) {
        runHooksAction("remove", agent || "all")
    }

    function applyUsage(content) {
        try {
            var data = JSON.parse(String(content || "{}"))
            if (!data.ready && data.schemaVersion === undefined)
                return

            root.ready = true
            root.active = data.active === true
            root.activeStatus = data.activeStatus || (data.active ? "Active" : "Idle")
            root.hasActiveSession = data.hasActiveSession === true

            root.todayPrompts = Math.max(0, Number(data.todayPrompts || 0))
            root.todaySessions = Math.max(0, Number(data.todaySessions || 0))
            root.todaySteps = Math.max(0, Number(data.todaySteps || 0))
            root.todayTotalTokens = Math.max(0, Number(data.todayTotalTokens || 0))
            root.todayTokenCost = Math.max(0.0, Number(data.todayTokenCost || 0.0))
            root.todayCacheReadTokens = Math.max(0, Number(data.todayCacheReadTokens || 0))
            root.todayCacheCreationTokens = Math.max(0, Number(data.todayCacheCreationTokens || 0))
            root.todayCacheHitRate = Number(data.todayCacheHitRate || 0)
            root.todayTokensByAgent = data.todayTokensByAgent || ({})
            root.todayTokenCostByAgent = data.todayTokenCostByAgent || ({})

            root.recentDays = data.recentDays || []
            root.totalPrompts = Math.max(0, Number(data.totalPrompts || 0))
            root.totalSessions = Math.max(0, Number(data.totalSessions || 0))
            root.totalSteps = Math.max(0, Number(data.totalSteps || 0))

            root.activeSessions = data.activeSessions || []
            root.recentSessions = data.recentSessions || []
            root.toolUsage = data.toolUsage || ({})
            root.quotaGroups = data.quotaGroups || []
            root.quotaStatus = data.quotaStatus || ({})
            root.spend = data.spend || ({})
            root.activeAgentCounts = data.activeAgentCounts || ({ "claude": 0, "antigravity": 0, "codex": 0 })
            root.agentStates = data.agentStates || ({})

            var prov = data.providers || ({})
            root.claudeData = prov.claude || ({})
            root.antigravityData = prov.antigravity || ({})
            root.codexData = prov.codex || ({})

            root.usageStatusText = data.usageStatusText || ""
            root.authHelpText = data.authHelpText || ""
            root.updatedAt = data.updatedAt || ""
            root.lastUpdatedMs = Date.now()
            root.lastFullRefreshMs = Number(data.lastFullRefreshMs || Date.now())
        } catch (e) {
            root.usageStatusText = "Scanner error"
            root.authHelpText = String(e)
            console.error("agent-hub", "Failed to parse scanner output:", e)
        }
    }

    function refresh(force) {
        if (scanner.running) {
            root._pendingRefresh = true
            if (force === true) root._pendingForce = true
            return
        }

        minRefreshDurationTimer.stop()
        root.refreshStartTime = Date.now()
        root.refreshing = true
        root._lastScannerStderr = ""

        var cmd = ["python3", root.scannerScriptPath]
        if (force === true) {
            cmd.push("--force")
        }

        var enableClaude = (root.settings && root.settings.enableClaude !== undefined) ? Boolean(root.settings.enableClaude) : true
        var enableAgy = (root.settings && root.settings.enableAntigravity !== undefined) ? Boolean(root.settings.enableAntigravity) : true
        var enableCodex = (root.settings && root.settings.enableCodex !== undefined) ? Boolean(root.settings.enableCodex) : true
        var enableLivePricing = (root.settings && root.settings.enableLivePricing !== undefined) ? Boolean(root.settings.enableLivePricing) : true

        if (!enableClaude) cmd.push("--no-claude")
        if (!enableAgy) cmd.push("--no-antigravity")
        if (!enableCodex) cmd.push("--no-codex")
        if (!enableLivePricing) cmd.push("--offline-pricing")

        var enableAlerts = (root.settings && root.settings.enableQuotaAlerts !== undefined) ? Boolean(root.settings.enableQuotaAlerts) : true
        if (enableAlerts) {
            var warnPct = Number(root.settings && root.settings.quotaWarnThreshold !== undefined ? root.settings.quotaWarnThreshold
                        : (root.settings && root.settings.quotaAlertThreshold !== undefined ? root.settings.quotaAlertThreshold : 25))
            var critPct = Number(root.settings && root.settings.quotaCritThreshold !== undefined ? root.settings.quotaCritThreshold : 10)
            if (!isFinite(warnPct) || warnPct <= 0) warnPct = 25
            if (!isFinite(critPct) || critPct <= 0) critPct = 10
            cmd.push("--notify-low-quota", String(Math.round(warnPct)), "--crit-threshold", String(Math.round(Math.min(critPct, warnPct))))
            var replenish = (root.settings && root.settings.notifyOnReplenish !== undefined) ? Boolean(root.settings.notifyOnReplenish) : true
            if (!replenish) cmd.push("--no-notify-replenish")
        }

        scanner.command = cmd
        scanner.running = true
    }

    Component.onDestruction: {
        root._pendingRefresh = false
        root._pendingHookAction = ""
        if (scanner.running) scanner.running = false
        if (hooksProc.running) hooksProc.running = false
    }
}
