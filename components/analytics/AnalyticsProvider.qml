import QtQuick
import Quickshell
import Quickshell.Io

Item {
  id: root
  visible: false

  property bool ready: false
  property bool loading: false
  property string errorMessage: ""
  property var payload: null

  readonly property var summary: payload ? payload.summary : null
  readonly property var period: payload ? payload.period : null
  readonly property var pricing: payload ? payload.pricing : null
  readonly property var byAgent: payload ? payload.byAgent : null
  readonly property var byModel: payload ? (payload.byModel || []) : []
  readonly property var daily: payload ? (payload.daily || []) : []
  readonly property var heatmap: payload ? (payload.heatmap || []) : []

  property int selectedDayIndex: -1
  readonly property var selectedDay: {
    if (!daily || daily.length === 0) return null
    if (selectedDayIndex >= 0 && selectedDayIndex < daily.length) {
      return daily[selectedDayIndex]
    }
    return daily[daily.length - 1]
  }

  property int days: 30
  property string viewMode: "30" // "30" | "60" | "90" | "custom"
  property string customStart: ""
  property string customEnd: ""

  property bool _pendingRefresh: false
  property bool _pendingForce: false
  property string _lastStderr: ""

  readonly property string scriptPath: pathFromUrl(Qt.resolvedUrl("../../scripts/monthly_analytics.py"))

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

  function setDays(n) {
    var clamped = Math.max(1, Math.min(365, Math.round(Number(n) || 30)))
    viewMode = String(clamped)
    days = clamped
    selectedDayIndex = -1
    refresh(false)
  }

  function setCustomRange(start, end) {
    var isoRe = /^\d{4}-\d{2}-\d{2}$/
    var s = String(start || "").trim()
    var e = String(end || "").trim()
    if (!isoRe.test(s) || (e && !isoRe.test(e))) {
      root.errorMessage = "Dates must use YYYY-MM-DD format."
      return
    }
    viewMode = "custom"
    customStart = s
    customEnd = e
    selectedDayIndex = -1
    refresh(false)
  }

  function refresh(force) {
    if (proc.running) {
      root._pendingRefresh = true
      if (force === true) root._pendingForce = true
      return
    }
    root.loading = true
    root.errorMessage = ""
    root._lastStderr = ""
    var args = ["python3", scriptPath]
    if (viewMode === "custom" && customStart) {
      args.push("--start", customStart)
      if (customEnd) {
        args.push("--end", customEnd)
      }
    } else {
      args.push("--days", String(Math.max(1, Math.min(365, Number(days) || 30))))
    }
    if (force === true) {
      args.push("--force")
    }
    proc.command = args
    proc.running = true
  }

  function selectDayByDate(dateStr) {
    if (!daily) return
    for (var i = 0; i < daily.length; i++) {
      if (daily[i].date === dateStr) {
        selectedDayIndex = i
        return
      }
    }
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

  function formatDateShort(dateStr) {
    if (!dateStr) return ""
    var parts = String(dateStr).split("-")
    if (parts.length === 3) {
      return parts[1] + "/" + parts[2]
    }
    return String(dateStr)
  }

  Process {
    id: proc
    running: false
    command: []

    stdout: StdioCollector {
      id: stdoutCollector
      waitForEnd: true
      onStreamFinished: {
        var out = stdoutCollector.text
        if (!out || out.trim() === "") return
        try {
          var parsed = JSON.parse(out)
          if (parsed && parsed.schemaVersion === 1) {
            root.payload = parsed
            root.ready = true
            root.errorMessage = ""
            if (root.selectedDayIndex < 0 || !parsed.daily || root.selectedDayIndex >= parsed.daily.length) {
              root.selectedDayIndex = (parsed.daily && parsed.daily.length > 0) ? (parsed.daily.length - 1) : -1
            }
          }
        } catch (e) {
          root.errorMessage = "Failed to parse analytics data."
          console.warn("agent-hub/analytics JSON parse error:", e)
        }
      }
    }

    stderr: StdioCollector {
      id: stderrCollector
      waitForEnd: true
      onStreamFinished: {
        var err = stderrCollector.text
        if (err && err.trim() !== "") {
          root._lastStderr = err.trim()
          console.warn("agent-hub/analytics stderr:", root._lastStderr)
        }
      }
    }

    onExited: function(exitCode, exitStatus) {
      root.loading = false
      if (exitCode !== 0) {
        root.errorMessage = root._lastStderr || ("Analytics process exited with code " + exitCode)
      }
      if (root._pendingRefresh) {
        var nextForce = root._pendingForce
        root._pendingRefresh = false
        root._pendingForce = false
        Qt.callLater(function() { root.refresh(nextForce) })
      }
    }
  }

  Component.onCompleted: {
    refresh(false)
  }

  Component.onDestruction: {
    root._pendingRefresh = false
    if (proc.running) proc.running = false
  }
}
