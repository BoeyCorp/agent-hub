import QtQuick
import QtQuick.Layouts
import qs.Commons
import qs.Ui

Rectangle {
  id: inspectRoot
  property var dayData: null
  property color claudeColor: "#D97757"
  property color antigravityColor: "#38BDF8"
  property color codexColor: "#10A37F"
  property color foregroundColor: "#D8DEE9"
  property color dimColor: "#6B6B6B"
  property color trackColor: Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.12)
  property color cardColor: Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.05)
  property bool isLightTheme: false
  property string fontFamily: Style.font.family

  Layout.fillWidth: true
  Layout.fillHeight: true
  radius: Style.cornerRadius
  color: cardColor
  border.color: isLightTheme ? Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.12)
                             : Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.05)
  border.width: 1

  function formatNumber(n) {
    var num = Number(n)
    if (!isFinite(num)) return "0"
    if (num >= 1e9) return (num / 1e9).toFixed(2) + "B"
    if (num >= 1e6) return (num / 1e6).toFixed(1) + "M"
    if (num >= 1e3) return (num / 1e3).toFixed(1) + "K"
    return String(Math.round(num))
  }

  function safeCost(val) {
    var v = Number(val)
    return "$" + (isFinite(v) ? v : 0).toFixed(2)
  }

  function safeInt(val) {
    var v = Number(val)
    return String(isFinite(v) ? Math.round(v) : 0)
  }

  ColumnLayout {
    anchors.fill: parent
    anchors.margins: 12
    spacing: 8

    RowLayout {
      Layout.fillWidth: true
      spacing: 6

      Text {
        textFormat: Text.PlainText
        text: inspectRoot.dayData ? (inspectRoot.dayData.dayOfWeek + " · " + inspectRoot.dayData.date) : "Select a Day"
        color: inspectRoot.foregroundColor
        font.family: inspectRoot.fontFamily
        font.pixelSize: 12
        font.bold: true
        elide: Text.ElideRight
        Layout.fillWidth: true
        Layout.minimumWidth: 0
      }

      Rectangle {
        visible: Boolean(inspectRoot.dayData && inspectRoot.dayData.topModel)
        radius: 3
        color: Qt.rgba(inspectRoot.foregroundColor.r, inspectRoot.foregroundColor.g, inspectRoot.foregroundColor.b, 0.10)
        implicitHeight: 18
        implicitWidth: Math.min(180, modelLabel.implicitWidth + 10)
        Layout.maximumWidth: 180

        Text {
          id: modelLabel
          anchors.fill: parent
          anchors.leftMargin: 5
          anchors.rightMargin: 5
          verticalAlignment: Text.AlignVCenter
          horizontalAlignment: Text.AlignHCenter
          textFormat: Text.PlainText
          text: inspectRoot.dayData ? String(inspectRoot.dayData.topModel || "") : ""
          color: inspectRoot.foregroundColor
          font.family: inspectRoot.fontFamily
          font.pixelSize: 8
          font.bold: true
          elide: Text.ElideRight
        }
      }
    }

    RowLayout {
      Layout.fillWidth: true
      spacing: 6

      Repeater {
        model: [
          { val: inspectRoot.dayData ? inspectRoot.safeInt(inspectRoot.dayData.prompts) : "0", label: "PROMPTS" },
          { val: inspectRoot.dayData ? inspectRoot.safeInt(inspectRoot.dayData.steps) : "0", label: "TURNS" },
          { val: inspectRoot.dayData ? inspectRoot.formatNumber(inspectRoot.dayData.tokens || 0) : "0", label: "TOKENS" },
          { val: inspectRoot.dayData ? inspectRoot.safeCost(inspectRoot.dayData.cost) : "$0.00", label: "EST. COST" }
        ]
        delegate: Rectangle {
          required property var modelData
          Layout.fillWidth: true
          Layout.preferredWidth: 1
          Layout.preferredHeight: 46
          radius: 3
          color: inspectRoot.trackColor
          ColumnLayout {
            anchors.fill: parent
            anchors.margins: 4
            spacing: 1
            Text {
              textFormat: Text.PlainText
              text: modelData.val
              color: inspectRoot.foregroundColor
              font.family: inspectRoot.fontFamily
              font.pixelSize: 12
              font.bold: true
              horizontalAlignment: Text.AlignHCenter
              elide: Text.ElideRight
              Layout.fillWidth: true
            }
            Text {
              textFormat: Text.PlainText
              text: modelData.label
              color: inspectRoot.dimColor
              font.family: inspectRoot.fontFamily
              font.pixelSize: 7
              font.bold: true
              horizontalAlignment: Text.AlignHCenter
              elide: Text.ElideRight
              Layout.fillWidth: true
            }
          }
        }
      }
    }

    Rectangle {
      visible: Boolean(inspectRoot.dayData && inspectRoot.dayData.cacheReadTokens > 0)
      Layout.fillWidth: true
      Layout.preferredHeight: 22
      radius: 3
      color: Qt.rgba(inspectRoot.foregroundColor.r, inspectRoot.foregroundColor.g, inspectRoot.foregroundColor.b, 0.06)

      RowLayout {
        anchors.fill: parent
        anchors.margins: 4
        spacing: 6

        Text {
          textFormat: Text.PlainText
          text: "⚡ Cache:"
          color: inspectRoot.foregroundColor
          font.family: inspectRoot.fontFamily
          font.pixelSize: 9
          font.bold: true
        }

        Text {
          textFormat: Text.PlainText
          text: (inspectRoot.dayData && isFinite(Number(inspectRoot.dayData.cacheHitRate)) ? Number(inspectRoot.dayData.cacheHitRate) : 0) + "% hit rate"
          color: inspectRoot.dimColor
          font.family: inspectRoot.fontFamily
          font.pixelSize: 9
        }

        Text {
          textFormat: Text.PlainText
          text: "· " + inspectRoot.formatNumber(inspectRoot.dayData ? inspectRoot.dayData.cacheReadTokens : 0) + " cached"
          color: inspectRoot.dimColor
          font.family: inspectRoot.fontFamily
          font.pixelSize: 9
          elide: Text.ElideRight
          Layout.fillWidth: true
        }
      }
    }

    ColumnLayout {
      Layout.fillWidth: true
      spacing: 6

      Repeater {
        model: [
          { key: "claude", label: "Claude Code", color: inspectRoot.claudeColor },
          { key: "antigravity", label: "Antigravity", color: inspectRoot.antigravityColor },
          { key: "codex", label: "OpenAI Codex", color: inspectRoot.codexColor }
        ]
        delegate: RowLayout {
          required property var modelData
          readonly property var aData: inspectRoot.dayData && inspectRoot.dayData.agents ? inspectRoot.dayData.agents[modelData.key] : null
          Layout.fillWidth: true
          spacing: 6
          Rectangle { width: 8; height: 8; radius: 2; color: modelData.color }
          Text { textFormat: Text.PlainText; text: modelData.label; color: inspectRoot.foregroundColor; font.family: inspectRoot.fontFamily; font.pixelSize: 9; font.bold: true; Layout.preferredWidth: 80; elide: Text.ElideRight }
          Text { textFormat: Text.PlainText; text: inspectRoot.safeInt(aData ? aData.prompts : 0) + " prompts"; color: inspectRoot.dimColor; font.family: inspectRoot.fontFamily; font.pixelSize: 9; Layout.preferredWidth: 70; elide: Text.ElideRight }
          Text { textFormat: Text.PlainText; text: inspectRoot.formatNumber(aData ? aData.tokens : 0) + " tok"; color: inspectRoot.dimColor; font.family: inspectRoot.fontFamily; font.pixelSize: 9; Layout.fillWidth: true; Layout.minimumWidth: 0; elide: Text.ElideRight }
          Text { textFormat: Text.PlainText; text: inspectRoot.safeCost(aData ? aData.cost : 0); color: modelData.color; font.family: inspectRoot.fontFamily; font.pixelSize: 9; font.bold: true }
        }
      }
    }

    Item { Layout.fillHeight: true }
  }
}
