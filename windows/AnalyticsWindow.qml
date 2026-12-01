import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Quickshell
import qs.Commons
import qs.Ui
import "../components/analytics"

FloatingWindow {
  id: root
  title: "Agent Hub — Monthly Usage & Analytics"
  color: root.background
  minimumSize: Qt.size(860, 620)
  implicitWidth: 1080
  implicitHeight: 740

  signal closeRequested()

  property alias provider: provider

  // Theme bindings matching Omarchy Color.popups tokens
  property color foreground: (Color.popups && Color.popups.text) ? Color.popups.text : (Color.foreground || "#D8DEE9")
  property color background: (Color.popups && Color.popups.background) ? Color.popups.background : (Color.background || "#1E1E2E")
  property color accent: Color.accent || "#89B4FA"
  property color urgent: Color.urgent || "#F38BA8"
  property string fontFamily: Style.font.family

  readonly property bool isLightTheme: {
    var bgLum = (background.r * 0.299 + background.g * 0.587 + background.b * 0.114)
    var fgLum = (foreground.r * 0.299 + foreground.g * 0.587 + foreground.b * 0.114)
    return bgLum > 0.5 || fgLum < 0.5
  }

  readonly property color accentForeground: {
    var lum = (accent.r * 0.299 + accent.g * 0.587 + accent.b * 0.114)
    return lum > 0.55 ? "#0F141C" : "#FFFFFF"
  }

  readonly property color dim: isLightTheme
    ? Qt.rgba(foreground.r * 0.58 + background.r * 0.42,
              foreground.g * 0.58 + background.g * 0.42,
              foreground.b * 0.58 + background.b * 0.42, 1.0)
    : Qt.darker(foreground, 1.45)
  readonly property color card: Qt.rgba(foreground.r, foreground.g, foreground.b, isLightTheme ? 0.04 : 0.055)
  readonly property color cardHover: Qt.rgba(foreground.r, foreground.g, foreground.b, isLightTheme ? 0.08 : 0.085)
  readonly property color track: Qt.rgba(foreground.r, foreground.g, foreground.b, isLightTheme ? 0.12 : 0.24)

  readonly property color claudeColor: isLightTheme ? "#C2410C" : "#D97757"
  readonly property color antigravityColor: isLightTheme ? "#0284C7" : "#38BDF8"
  readonly property color codexColor: isLightTheme ? "#059669" : "#10A37F"

  property bool showDateRangePicker: false
  property string inputStartDate: ""
  property string inputEndDate: ""

  function fmtDate(dtObj) {
    var yr = dtObj.getFullYear()
    var mo = (dtObj.getMonth() + 1 < 10 ? "0" : "") + (dtObj.getMonth() + 1)
    var dy = (dtObj.getDate() < 10 ? "0" : "") + dtObj.getDate()
    return yr + "-" + mo + "-" + dy
  }

  function applyCustomDates() {
    if (root.inputStartDate && root.inputEndDate) {
      provider.setCustomRange(root.inputStartDate, root.inputEndDate)
    }
  }

  function requestClose() {
    root.closeRequested()
  }

  AnalyticsProvider {
    id: provider
  }

  Connections {
    target: provider
    function onPayloadChanged() {
      if (provider.period) {
        root.inputStartDate = provider.period.start || ""
        root.inputEndDate = provider.period.end || ""
      }
    }
  }

  FocusScope {
    id: windowFocusScope
    anchors.fill: parent
    focus: true

    Keys.onPressed: function(event) {
      if (event.key === Qt.Key_Escape) {
        if (root.showDateRangePicker) {
          root.showDateRangePicker = false
          windowFocusScope.forceActiveFocus()
          event.accepted = true
          return
        }
        root.requestClose()
        event.accepted = true
      } else if (startInput.activeFocus || endInput.activeFocus) {
        return
      } else if (event.key === Qt.Key_R || event.key === Qt.Key_F5) {
        provider.refresh(true)
        event.accepted = true
      } else if (event.key === Qt.Key_1) {
        root.showDateRangePicker = false
        provider.setDays(30)
        event.accepted = true
      } else if (event.key === Qt.Key_2) {
        root.showDateRangePicker = false
        provider.setDays(60)
        event.accepted = true
      } else if (event.key === Qt.Key_3) {
        root.showDateRangePicker = false
        provider.setDays(90)
        event.accepted = true
      } else if (event.key === Qt.Key_C) {
        root.showDateRangePicker = !root.showDateRangePicker
        if (root.showDateRangePicker && provider.period) {
          if (!root.inputStartDate || provider.viewMode !== "custom") root.inputStartDate = provider.period.start
          if (!root.inputEndDate || provider.viewMode !== "custom") root.inputEndDate = provider.period.end
        } else if (!root.showDateRangePicker) {
          windowFocusScope.forceActiveFocus()
        }
        event.accepted = true
      } else if (event.key === Qt.Key_Left) {
        if (provider.daily && provider.daily.length > 0) {
          var curL = provider.selectedDayIndex >= 0 ? provider.selectedDayIndex : (provider.daily.length - 1)
          provider.selectedDayIndex = Math.max(0, curL - 1)
        }
        event.accepted = true
      } else if (event.key === Qt.Key_Right) {
        if (provider.daily && provider.daily.length > 0) {
          var curR = provider.selectedDayIndex >= 0 ? provider.selectedDayIndex : (provider.daily.length - 1)
          provider.selectedDayIndex = Math.min(provider.daily.length - 1, curR + 1)
        }
        event.accepted = true
      }
    }

    ColumnLayout {
      anchors.fill: parent
      anchors.margins: 16
      spacing: 10

      // Top Header Toolbar
      RowLayout {
        Layout.fillWidth: true
        spacing: 10

        Image {
          source: Qt.resolvedUrl("../assets/agent-hub.svg")
          sourceSize.width: 22
          sourceSize.height: 22
          Layout.preferredWidth: 22
          Layout.preferredHeight: 22
          fillMode: Image.PreserveAspectFit
        }

        ColumnLayout {
          spacing: 1
          Layout.fillWidth: true
          Layout.minimumWidth: 0

          RowLayout {
            spacing: 6
            Text {
              textFormat: Text.PlainText
              text: "Agent Hub"
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: 14
              font.bold: true
            }
            Text {
              textFormat: Text.PlainText
              text: "·"
              color: root.dim
              font.pixelSize: 12
            }
            Text {
              textFormat: Text.PlainText
              text: "Monthly Telemetry & Analytics"
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: 12
              elide: Text.ElideRight
              Layout.fillWidth: true
            }
          }

          Text {
            textFormat: Text.PlainText
            text: {
              var base = provider.period
                ? (provider.period.label + " (" + provider.period.start + " to " + provider.period.end + ") · " + provider.period.daysCount + " days")
                : "Last 30 Days"
              if (provider.pricing && provider.pricing.source) {
                base += " · API-equivalent (" + provider.pricing.source + ")"
              }
              return base
            }
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: 9
            elide: Text.ElideRight
            Layout.fillWidth: true
          }
        }

        // Period Views: 30D | 60D | 90D | Custom
        RowLayout {
          spacing: 4
          Layout.alignment: Qt.AlignVCenter

          Repeater {
            model: [
              { label: "30D", days: 30 },
              { label: "60D", days: 60 },
              { label: "90D", days: 90 }
            ]
            delegate: Rectangle {
              required property var modelData
              required property int index
              readonly property bool isActive: provider.viewMode === String(modelData.days)
              radius: 4
              color: isActive ? root.accent : (pMouse.containsMouse ? root.cardHover : root.track)
              Layout.preferredHeight: 26
              Layout.preferredWidth: 42

              Text {
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: modelData.label
                color: isActive ? root.accentForeground : root.foreground
                font.family: root.fontFamily
                font.pixelSize: 10
                font.bold: isActive
              }

              MouseArea {
                id: pMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: {
                  root.showDateRangePicker = false
                  windowFocusScope.forceActiveFocus()
                  provider.setDays(modelData.days)
                }
              }
            }
          }

          Rectangle {
            id: customBtnRec
            readonly property bool isActive: provider.viewMode === "custom" || root.showDateRangePicker
            radius: 4
            color: customBtnRec.isActive ? root.accent : (cMouse.containsMouse ? root.cardHover : root.track)
            Layout.preferredHeight: 26
            Layout.preferredWidth: 76

            RowLayout {
              anchors.centerIn: parent
              spacing: 4

              Text {
                textFormat: Text.PlainText
                text: ""
                color: customBtnRec.isActive ? root.accentForeground : root.foreground
                font.family: root.fontFamily
                font.pixelSize: 10
              }

              Text {
                textFormat: Text.PlainText
                text: "Custom"
                color: customBtnRec.isActive ? root.accentForeground : root.foreground
                font.family: root.fontFamily
                font.pixelSize: 10
                font.bold: customBtnRec.isActive
              }
            }

            MouseArea {
              id: cMouse
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: {
                root.showDateRangePicker = !root.showDateRangePicker
                if (root.showDateRangePicker && provider.period) {
                  if (!root.inputStartDate || provider.viewMode !== "custom") root.inputStartDate = provider.period.start
                  if (!root.inputEndDate || provider.viewMode !== "custom") root.inputEndDate = provider.period.end
                } else if (!root.showDateRangePicker) {
                  windowFocusScope.forceActiveFocus()
                }
              }
            }
          }
        }

        RowLayout {
          spacing: 6

          Rectangle {
            radius: 4
            color: refMouse.containsMouse ? root.cardHover : root.track
            Layout.preferredHeight: 26
            Layout.preferredWidth: 26

            Text {
              id: refreshSpinner
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: ""
              color: provider.loading ? root.accent : root.foreground
              font.family: root.fontFamily
              font.pixelSize: 12
              transformOrigin: Item.Center

              RotationAnimation on rotation {
                running: root.visible && provider.loading && !Style.reduceMotion
                loops: Animation.Infinite
                from: 0
                to: 360
                duration: Style.duration(800)
                onRunningChanged: if (!running) refreshSpinner.rotation = 0
              }
            }

            MouseArea {
              id: refMouse
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: provider.refresh(true)
            }
          }

          Rectangle {
            radius: 4
            color: closeMouse.containsMouse ? root.cardHover : root.track
            Layout.preferredHeight: 26
            Layout.preferredWidth: 26

            Text {
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: "✕"
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: 11
            }

            MouseArea {
              id: closeMouse
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.requestClose()
            }
          }
        }
      }

      // Error / Unknown-Model Banner
      Rectangle {
        visible: provider.errorMessage !== "" || Boolean(provider.pricing && provider.pricing.unknownModels && provider.pricing.unknownModels.length > 0)
        Layout.fillWidth: true
        Layout.preferredHeight: bannerText.implicitHeight + 10
        radius: 5
        color: Qt.rgba(root.urgent.r, root.urgent.g, root.urgent.b, 0.14)
        border.color: Qt.rgba(root.urgent.r, root.urgent.g, root.urgent.b, 0.4)
        border.width: 1

        Text {
          id: bannerText
          anchors.fill: parent
          anchors.margins: 5
          textFormat: Text.PlainText
          wrapMode: Text.WordWrap
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: 9
          text: {
            if (provider.errorMessage !== "") return provider.errorMessage
            var unk = (provider.pricing && provider.pricing.unknownModels) ? provider.pricing.unknownModels : []
            return unk.length > 0 ? ("Unpriced models counted as $0: " + unk.join(", ")) : ""
          }
        }
      }

      // Expandable Custom Date Range Selector Bar
      Rectangle {
        visible: root.showDateRangePicker
        Layout.fillWidth: true
        Layout.preferredHeight: 44
        radius: 6
        color: root.cardHover
        border.color: root.accent
        border.width: 1

        RowLayout {
          anchors.fill: parent
          anchors.leftMargin: 12
          anchors.rightMargin: 12
          spacing: 10

          Text {
            textFormat: Text.PlainText
            text: "Date Range:"
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: 10
            font.bold: true
          }

          RowLayout {
            spacing: 4
            Text {
              textFormat: Text.PlainText
              text: "From"
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: 9
            }
            Rectangle {
              radius: 4
              color: root.background
              border.color: startInput.activeFocus ? root.accent : root.track
              border.width: 1
              Layout.preferredWidth: 104
              Layout.preferredHeight: 26

              TextInput {
                id: startInput
                anchors.fill: parent
                anchors.leftMargin: 6
                anchors.rightMargin: 6
                verticalAlignment: TextInput.AlignVCenter
                clip: true
                maximumLength: 10
                validator: RegularExpressionValidator { regularExpression: /^\d{0,4}-?\d{0,2}-?\d{0,2}$/ }
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: 10
                selectByMouse: true
                Component.onCompleted: text = root.inputStartDate
                onTextEdited: root.inputStartDate = text
                onAccepted: root.applyCustomDates()
              }

              Connections {
                target: root
                function onInputStartDateChanged() {
                  if (startInput.text !== root.inputStartDate) startInput.text = root.inputStartDate
                }
              }
            }
          }

          RowLayout {
            spacing: 4
            Text {
              textFormat: Text.PlainText
              text: "To"
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: 9
            }
            Rectangle {
              radius: 4
              color: root.background
              border.color: endInput.activeFocus ? root.accent : root.track
              border.width: 1
              Layout.preferredWidth: 104
              Layout.preferredHeight: 26

              TextInput {
                id: endInput
                anchors.fill: parent
                anchors.leftMargin: 6
                anchors.rightMargin: 6
                verticalAlignment: TextInput.AlignVCenter
                clip: true
                maximumLength: 10
                validator: RegularExpressionValidator { regularExpression: /^\d{0,4}-?\d{0,2}-?\d{0,2}$/ }
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: 10
                selectByMouse: true
                Component.onCompleted: text = root.inputEndDate
                onTextEdited: root.inputEndDate = text
                onAccepted: root.applyCustomDates()
              }

              Connections {
                target: root
                function onInputEndDateChanged() {
                  if (endInput.text !== root.inputEndDate) endInput.text = root.inputEndDate
                }
              }
            }
          }

          // Quick Presets (calendar math avoids DST off-by-one bugs)
          RowLayout {
            spacing: 4

            Rectangle {
              radius: 3
              color: tmMouse.containsMouse ? root.track : "transparent"
              border.color: root.track
              border.width: 1
              Layout.preferredHeight: 24
              Layout.preferredWidth: 76

              Text {
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: "This Month"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: 9
              }
              MouseArea {
                id: tmMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: {
                  var now = new Date()
                  root.inputStartDate = root.fmtDate(new Date(now.getFullYear(), now.getMonth(), 1))
                  root.inputEndDate = root.fmtDate(now)
                }
              }
            }

            Rectangle {
              radius: 3
              color: lmMouse.containsMouse ? root.track : "transparent"
              border.color: root.track
              border.width: 1
              Layout.preferredHeight: 24
              Layout.preferredWidth: 76

              Text {
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: "Last Month"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: 9
              }
              MouseArea {
                id: lmMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: {
                  var now = new Date()
                  var prevMonthLastDay = new Date(now.getFullYear(), now.getMonth(), 0)
                  var prevMonthFirstDay = new Date(prevMonthLastDay.getFullYear(), prevMonthLastDay.getMonth(), 1)
                  root.inputStartDate = root.fmtDate(prevMonthFirstDay)
                  root.inputEndDate = root.fmtDate(prevMonthLastDay)
                }
              }
            }

            Rectangle {
              radius: 3
              color: l14Mouse.containsMouse ? root.track : "transparent"
              border.color: root.track
              border.width: 1
              Layout.preferredHeight: 24
              Layout.preferredWidth: 64

              Text {
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: "Last 14d"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: 9
              }
              MouseArea {
                id: l14Mouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: {
                  var now = new Date()
                  var past = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 13)
                  root.inputStartDate = root.fmtDate(past)
                  root.inputEndDate = root.fmtDate(now)
                }
              }
            }
          }

          Item { Layout.fillWidth: true }

          Rectangle {
            radius: 4
            color: root.accent
            Layout.preferredHeight: 26
            Layout.preferredWidth: 64

            Text {
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: "Apply"
              color: root.accentForeground
              font.family: root.fontFamily
              font.pixelSize: 10
              font.bold: true
            }

            MouseArea {
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.applyCustomDates()
            }
          }

          Rectangle {
            radius: 4
            color: closeDrawerMouse.containsMouse ? root.track : "transparent"
            Layout.preferredHeight: 24
            Layout.preferredWidth: 24

            Text {
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: "✕"
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: 9
            }

            MouseArea {
              id: closeDrawerMouse
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: {
                root.showDateRangePicker = false
                windowFocusScope.forceActiveFocus()
              }
            }
          }
        }
      }

      // KPI Ribbon (4 Equal-Width Cards)
      RowLayout {
        Layout.fillWidth: true
        spacing: 10

        KpiCard {
          title: "Total Tokens"
          value: provider.summary ? provider.formatNumber(provider.summary.totalTokens) : "0"
          subtitle: provider.summary ? (provider.formatNumber(provider.summary.totalInputTokens) + " in · " + provider.formatNumber(provider.summary.totalOutputTokens) + " out") : ""
          iconText: "󱐋"
          accentColor: root.accent
          foregroundColor: root.foreground
          dimColor: root.dim
          isLightTheme: root.isLightTheme
          fontFamily: root.fontFamily
        }

        KpiCard {
          title: "Estimated Cost"
          value: provider.summary ? provider.formatCost(provider.summary.totalCost) : "$0.00"
          subtitle: provider.summary ? ("Avg " + provider.formatCost(provider.summary.avgDailyCost) + " / day") : ""
          iconText: "$"
          accentColor: root.codexColor
          foregroundColor: root.foreground
          dimColor: root.dim
          isLightTheme: root.isLightTheme
          fontFamily: root.fontFamily
        }

        KpiCard {
          title: "Prompts & Turns"
          value: provider.summary ? (provider.formatNumber(provider.summary.totalPrompts) + " prompts") : "0"
          subtitle: provider.summary ? (provider.formatNumber(provider.summary.totalSteps) + " steps across " + provider.summary.activeDaysCount + " active days") : ""
          iconText: ""
          accentColor: root.antigravityColor
          foregroundColor: root.foreground
          dimColor: root.dim
          isLightTheme: root.isLightTheme
          fontFamily: root.fontFamily
        }

        KpiCard {
          title: "Cache Efficiency"
          value: provider.summary ? (provider.summary.overallCacheHitRate + "%") : "0%"
          subtitle: provider.summary ? (provider.formatNumber(provider.summary.totalCacheReadTokens) + " cached tokens read") : ""
          iconText: "⚡"
          accentColor: root.claudeColor
          foregroundColor: root.foreground
          dimColor: root.dim
          isLightTheme: root.isLightTheme
          fontFamily: root.fontFamily
        }
      }

      // Main Chart
      MonthlyStackedChart {
        id: mainChart
        dailyData: provider.daily || []
        selectedIndex: provider.selectedDayIndex
        claudeColor: root.claudeColor
        antigravityColor: root.antigravityColor
        codexColor: root.codexColor
        foregroundColor: root.foreground
        dimColor: root.dim
        trackColor: root.track
        isLightTheme: root.isLightTheme
        fontFamily: root.fontFamily
        onDaySelected: function(idx, data) {
          provider.selectedDayIndex = idx
        }
      }

      // Bottom Dual-Pane Row (sized to fit without vertical overflow)
      RowLayout {
        Layout.fillWidth: true
        Layout.fillHeight: true
        Layout.minimumHeight: 270
        spacing: 10

        ColumnLayout {
          Layout.fillWidth: true
          Layout.preferredWidth: 500
          Layout.fillHeight: true
          spacing: 10

          ActivityHeatmap {
            heatmapData: provider.heatmap || []
            selectedDate: provider.selectedDay ? (provider.selectedDay.date || "") : ""
            accentColor: root.accent
            foregroundColor: root.foreground
            dimColor: root.dim
            trackColor: root.track
            isLightTheme: root.isLightTheme
            fontFamily: root.fontFamily
            onDayClicked: function(dStr) {
              provider.selectDayByDate(dStr)
            }
          }

          AgentShareCard {
            byAgent: provider.byAgent
            claudeColor: root.claudeColor
            antigravityColor: root.antigravityColor
            codexColor: root.codexColor
            foregroundColor: root.foreground
            dimColor: root.dim
            trackColor: root.track
            isLightTheme: root.isLightTheme
            fontFamily: root.fontFamily
          }
        }

        ColumnLayout {
          Layout.fillWidth: true
          Layout.preferredWidth: 400
          Layout.fillHeight: true

          DayInspector {
            dayData: provider.selectedDay
            claudeColor: root.claudeColor
            antigravityColor: root.antigravityColor
            codexColor: root.codexColor
            foregroundColor: root.foreground
            dimColor: root.dim
            trackColor: root.track
            isLightTheme: root.isLightTheme
            fontFamily: root.fontFamily
          }
        }
      }
    }
  }
}
