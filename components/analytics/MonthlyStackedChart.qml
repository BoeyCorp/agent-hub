import QtQuick
import QtQuick.Layouts
import qs.Commons
import qs.Ui

Rectangle {
  id: chartRoot
  property var dailyData: []
  property string metric: "tokens" // "tokens" | "cost" | "prompts"
  property int selectedIndex: -1
  property int hoveredIndex: -1

  property color claudeColor: "#D97757"
  property color antigravityColor: "#38BDF8"
  property color codexColor: "#10A37F"
  property color foregroundColor: "#D8DEE9"
  property color dimColor: "#6B6B6B"
  property color trackColor: Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.12)
  property color cardColor: Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.05)
  property bool isLightTheme: false
  property string fontFamily: Style.font.family

  signal daySelected(int index, var dayData)

  onDailyDataChanged: hoveredIndex = -1

  Layout.fillWidth: true
  Layout.preferredHeight: 240
  implicitHeight: 240
  radius: Style.cornerRadius
  color: cardColor
  border.color: isLightTheme ? Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.12)
                             : Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.05)
  border.width: 1

  function _dayVal(d, agent) {
    if (!d) return 0
    var src = agent ? (d.agents ? d.agents[agent] : null) : d
    if (!src) return 0
    var raw = metric === "cost" ? src.cost : (metric === "prompts" ? src.prompts : src.tokens)
    var n = Number(raw)
    return (isFinite(n) && n > 0) ? n : 0
  }

  readonly property real maxValue: {
    var m = 0
    if (!dailyData || dailyData.length === 0) return metric === "cost" ? 0.01 : 1
    for (var i = 0; i < dailyData.length; i++) {
      var d = dailyData[i]
      var summed = _dayVal(d, "claude") + _dayVal(d, "antigravity") + _dayVal(d, "codex")
      var val = Math.max(summed, _dayVal(d, null))
      if (val > m) m = val
    }
    return m > 0 ? m : (metric === "cost" ? 0.01 : 1)
  }

  function formatMetricValue(val) {
    var n = Number(val)
    if (!isFinite(n)) n = 0
    if (metric === "tokens") {
      if (n >= 1e9) return (n / 1e9).toFixed(2) + "B"
      if (n >= 1e6) return (n / 1e6).toFixed(1) + "M"
      if (n >= 1e3) return (n / 1e3).toFixed(1) + "K"
      return String(Math.round(n))
    } else if (metric === "cost") {
      if (n <= 0) return "$0.00"
      if (n < 0.01) return "<$0.01"
      return "$" + n.toFixed(2)
    } else {
      return String(Math.round(n)) + " prompts"
    }
  }

  ColumnLayout {
    anchors.fill: parent
    anchors.margins: 12
    spacing: 10

    RowLayout {
      Layout.fillWidth: true
      spacing: 8

      ColumnLayout {
        spacing: 1
        Layout.fillWidth: true
        Layout.minimumWidth: 0

        Text {
          textFormat: Text.PlainText
          text: ((chartRoot.dailyData && chartRoot.dailyData.length > 0) ? chartRoot.dailyData.length : 30) + "-Day Multi-Agent Activity Timeline"
          color: chartRoot.foregroundColor
          font.family: chartRoot.fontFamily
          font.pixelSize: 12
          font.bold: true
          elide: Text.ElideRight
          Layout.fillWidth: true
        }

        Text {
          textFormat: Text.PlainText
          text: "Daily cross-agent volume and comparative workload distribution"
          color: chartRoot.dimColor
          font.family: chartRoot.fontFamily
          font.pixelSize: 9
          elide: Text.ElideRight
          Layout.fillWidth: true
        }
      }

      RowLayout {
        spacing: 10
        Layout.alignment: Qt.AlignVCenter

        RowLayout {
          spacing: 4
          Rectangle { width: 8; height: 8; radius: 2; color: chartRoot.claudeColor }
          Text { textFormat: Text.PlainText; text: "Claude"; color: chartRoot.dimColor; font.family: chartRoot.fontFamily; font.pixelSize: 9 }
        }
        RowLayout {
          spacing: 4
          Rectangle { width: 8; height: 8; radius: 2; color: chartRoot.antigravityColor }
          Text { textFormat: Text.PlainText; text: "Antigravity"; color: chartRoot.dimColor; font.family: chartRoot.fontFamily; font.pixelSize: 9 }
        }
        RowLayout {
          spacing: 4
          Rectangle { width: 8; height: 8; radius: 2; color: chartRoot.codexColor }
          Text { textFormat: Text.PlainText; text: "Codex"; color: chartRoot.dimColor; font.family: chartRoot.fontFamily; font.pixelSize: 9 }
        }
      }

      Rectangle {
        Layout.preferredHeight: 24
        Layout.preferredWidth: 200
        radius: 4
        color: chartRoot.trackColor

        RowLayout {
          anchors.fill: parent
          anchors.margins: 2
          spacing: 2

          Repeater {
            model: [
              { id: "tokens", label: "Tokens" },
              { id: "cost", label: "Cost ($)" },
              { id: "prompts", label: "Prompts" }
            ]
            delegate: Rectangle {
              required property var modelData
              Layout.fillWidth: true
              Layout.fillHeight: true
              radius: 3
              readonly property bool isSelected: chartRoot.metric === modelData.id
              color: isSelected ? Qt.rgba(chartRoot.foregroundColor.r, chartRoot.foregroundColor.g, chartRoot.foregroundColor.b, chartRoot.isLightTheme ? 0.25 : 0.15)
                                : (mMouse.containsMouse ? Qt.rgba(chartRoot.foregroundColor.r, chartRoot.foregroundColor.g, chartRoot.foregroundColor.b, 0.08) : "transparent")

              Text {
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: modelData.label
                color: isSelected ? chartRoot.foregroundColor : chartRoot.dimColor
                font.family: chartRoot.fontFamily
                font.pixelSize: 9
                font.bold: isSelected
              }

              MouseArea {
                id: mMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: chartRoot.metric = modelData.id
              }
            }
          }
        }
      }
    }

    Item {
      id: chartArea
      Layout.fillWidth: true
      Layout.fillHeight: true
      clip: true

      readonly property int barCount: chartRoot.dailyData ? chartRoot.dailyData.length : 0
      readonly property int colSpacing: barCount > 120 ? 0 : (barCount > 60 ? 1 : (barCount > 35 ? 2 : 3))
      readonly property int barSideMargin: barCount > 90 ? 0 : 1

      Rectangle {
        anchors.bottom: dateRow.top
        anchors.bottomMargin: 4
        anchors.left: parent.left
        anchors.right: parent.right
        height: 1
        color: chartRoot.trackColor
      }

      RowLayout {
        id: barsRow
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.bottom: dateRow.top
        anchors.bottomMargin: 6
        spacing: chartArea.colSpacing

        Repeater {
          model: chartRoot.dailyData || []

          delegate: Item {
            id: colDelegate
            required property var modelData
            required property int index
            Layout.fillWidth: true
            Layout.fillHeight: true

            readonly property real cVal: chartRoot._dayVal(modelData, "claude")
            readonly property real aVal: chartRoot._dayVal(modelData, "antigravity")
            readonly property real xVal: chartRoot._dayVal(modelData, "codex")
            readonly property real totalVal: cVal + aVal + xVal

            readonly property bool isSelected: chartRoot.selectedIndex === index
            readonly property bool isHovered: chartRoot.hoveredIndex === index

            Rectangle {
              anchors.fill: parent
              radius: 3
              color: isSelected ? Qt.rgba(chartRoot.foregroundColor.r, chartRoot.foregroundColor.g, chartRoot.foregroundColor.b, chartRoot.isLightTheme ? 0.16 : 0.12)
                                : (isHovered ? Qt.rgba(chartRoot.foregroundColor.r, chartRoot.foregroundColor.g, chartRoot.foregroundColor.b, 0.06) : "transparent")
            }

            Item {
              id: stackBox
              anchors.bottom: parent.bottom
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.leftMargin: chartArea.barSideMargin
              anchors.rightMargin: chartArea.barSideMargin
              readonly property real ratio: Math.min(1.0, Math.max(0.0, totalVal / Math.max(1e-9, chartRoot.maxValue)))
              height: totalVal > 0 ? Math.max(3, ratio * Math.max(4, colDelegate.height - 4)) : 1

              readonly property real claudeH: (totalVal > 0 && cVal > 0) ? Math.max(1, Math.round((cVal / totalVal) * stackBox.height)) : 0
              readonly property real agyH: (totalVal > 0 && aVal > 0) ? Math.max(1, Math.round((aVal / totalVal) * stackBox.height)) : 0
              readonly property real codexH: (totalVal > 0 && xVal > 0) ? Math.max(1, stackBox.height - claudeH - agyH) : 0

              Rectangle {
                id: claudeSeg
                visible: cVal > 0
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                height: Math.min(stackBox.height, stackBox.claudeH)
                color: chartRoot.claudeColor
                radius: (xVal === 0 && aVal === 0) ? 2 : 0
              }

              Rectangle {
                id: agySeg
                visible: aVal > 0
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: claudeSeg.visible ? claudeSeg.top : parent.bottom
                height: Math.min(Math.max(0, stackBox.height - (claudeSeg.visible ? claudeSeg.height : 0)), stackBox.agyH)
                color: chartRoot.antigravityColor
                radius: (xVal === 0 && cVal === 0) ? 2 : 0
              }

              Rectangle {
                id: codexSeg
                visible: xVal > 0
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: agySeg.visible ? agySeg.top : (claudeSeg.visible ? claudeSeg.top : parent.bottom)
                height: Math.max(0, stackBox.height - (claudeSeg.visible ? claudeSeg.height : 0) - (agySeg.visible ? agySeg.height : 0))
                color: chartRoot.codexColor
                radius: (cVal === 0 && aVal === 0) ? 2 : 0
              }
            }

            MouseArea {
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onEntered: chartRoot.hoveredIndex = index
              onExited: if (chartRoot.hoveredIndex === index) chartRoot.hoveredIndex = -1
              onClicked: {
                chartRoot.selectedIndex = index
                chartRoot.daySelected(index, modelData)
              }
            }
          }
        }
      }

      RowLayout {
        id: dateRow
        anchors.bottom: parent.bottom
        anchors.left: parent.left
        anchors.right: parent.right
        height: 14
        spacing: chartArea.colSpacing

        Repeater {
          model: chartRoot.dailyData || []
          delegate: Item {
            required property var modelData
            required property int index
            Layout.fillWidth: true
            Layout.fillHeight: true

            readonly property bool showLabel: {
              if (!chartRoot.dailyData || chartRoot.dailyData.length === 0) return false
              var total = chartRoot.dailyData.length
              if (index === 0 || index === total - 1) return true
              var step = total > 180 ? 30 : (total > 60 ? 15 : (total > 35 ? 10 : 5))
              // Avoid label collision near the final column
              if (total - 1 - index < Math.ceil(step / 2)) return false
              return (index % step === 0)
            }

            Text {
              visible: showLabel
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: {
                var d = modelData ? modelData.date : ""
                if (!d) return ""
                var parts = String(d).split("-")
                return parts.length === 3 ? (parts[1] + "/" + parts[2]) : d
              }
              color: chartRoot.dimColor
              font.family: chartRoot.fontFamily
              font.pixelSize: 8
            }
          }
        }
      }

      Rectangle {
        id: tooltipBox
        visible: chartRoot.hoveredIndex >= 0 && chartRoot.hoveredIndex < (chartRoot.dailyData ? chartRoot.dailyData.length : 0)
        z: 99
        radius: 4
        color: chartRoot.isLightTheme ? "#FFFFFF" : "#1A1B26"
        border.color: chartRoot.isLightTheme ? Qt.rgba(0, 0, 0, 0.15) : Qt.rgba(1, 1, 1, 0.18)
        border.width: 1
        implicitWidth: Math.max(168, Math.min(240, tCol.implicitWidth + 14))
        implicitHeight: tCol.implicitHeight + 12

        readonly property var hoverDay: visible ? chartRoot.dailyData[chartRoot.hoveredIndex] : null

        x: {
          if (!visible || !barsRow) return 0
          var w = barsRow.width / Math.max(1, chartRoot.dailyData.length)
          var posX = chartRoot.hoveredIndex * w
          return Math.max(6, Math.min(chartArea.width - implicitWidth - 6, posX - implicitWidth / 2 + w / 2))
        }
        y: 6

        ColumnLayout {
          id: tCol
          anchors.fill: parent
          anchors.margins: 6
          spacing: 3

          Text {
            textFormat: Text.PlainText
            text: tooltipBox.hoverDay ? (tooltipBox.hoverDay.date + " (" + tooltipBox.hoverDay.dayOfWeek + ")") : ""
            color: chartRoot.foregroundColor
            font.family: chartRoot.fontFamily
            font.pixelSize: 9
            font.bold: true
            elide: Text.ElideRight
            Layout.fillWidth: true
          }

          Text {
            textFormat: Text.PlainText
            text: tooltipBox.hoverDay ? ("Total: " + chartRoot.formatMetricValue(chartRoot._dayVal(tooltipBox.hoverDay, null))) : ""
            color: chartRoot.foregroundColor
            font.family: chartRoot.fontFamily
            font.pixelSize: 9
            font.bold: true
            elide: Text.ElideRight
            Layout.fillWidth: true
          }

          Rectangle { Layout.fillWidth: true; height: 1; color: chartRoot.trackColor }

          RowLayout {
            Layout.fillWidth: true
            spacing: 4
            Rectangle { width: 6; height: 6; radius: 1; color: chartRoot.claudeColor }
            Text {
              textFormat: Text.PlainText
              text: "Claude: " + chartRoot.formatMetricValue(chartRoot._dayVal(tooltipBox.hoverDay, "claude"))
              color: chartRoot.dimColor
              font.family: chartRoot.fontFamily
              font.pixelSize: 8
              elide: Text.ElideRight
              Layout.fillWidth: true
            }
          }

          RowLayout {
            Layout.fillWidth: true
            spacing: 4
            Rectangle { width: 6; height: 6; radius: 1; color: chartRoot.antigravityColor }
            Text {
              textFormat: Text.PlainText
              text: "AGY: " + chartRoot.formatMetricValue(chartRoot._dayVal(tooltipBox.hoverDay, "antigravity"))
              color: chartRoot.dimColor
              font.family: chartRoot.fontFamily
              font.pixelSize: 8
              elide: Text.ElideRight
              Layout.fillWidth: true
            }
          }

          RowLayout {
            Layout.fillWidth: true
            spacing: 4
            Rectangle { width: 6; height: 6; radius: 1; color: chartRoot.codexColor }
            Text {
              textFormat: Text.PlainText
              text: "Codex: " + chartRoot.formatMetricValue(chartRoot._dayVal(tooltipBox.hoverDay, "codex"))
              color: chartRoot.dimColor
              font.family: chartRoot.fontFamily
              font.pixelSize: 8
              elide: Text.ElideRight
              Layout.fillWidth: true
            }
          }
        }
      }
    }
  }
}
