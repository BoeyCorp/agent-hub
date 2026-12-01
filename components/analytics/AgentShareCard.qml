import QtQuick
import QtQuick.Layouts
import qs.Commons
import qs.Ui

Rectangle {
  id: shareRoot
  property var byAgent: null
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
  Layout.preferredHeight: 132
  implicitHeight: 132
  radius: Style.cornerRadius
  color: cardColor
  border.color: isLightTheme ? Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.12)
                             : Qt.rgba(foregroundColor.r, foregroundColor.g, foregroundColor.b, 0.05)
  border.width: 1

  readonly property real claudeShare: (byAgent && byAgent.claude && isFinite(Number(byAgent.claude.sharePercent))) ? Number(byAgent.claude.sharePercent) : 0
  readonly property real agyShare: (byAgent && byAgent.antigravity && isFinite(Number(byAgent.antigravity.sharePercent))) ? Number(byAgent.antigravity.sharePercent) : 0
  readonly property real codexShare: (byAgent && byAgent.codex && isFinite(Number(byAgent.codex.sharePercent))) ? Number(byAgent.codex.sharePercent) : 0

  function formatNumber(n) {
    var num = Number(n)
    if (!isFinite(num)) return "0"
    if (num >= 1e9) return (num / 1e9).toFixed(2) + "B"
    if (num >= 1e6) return (num / 1e6).toFixed(1) + "M"
    if (num >= 1e3) return (num / 1e3).toFixed(1) + "K"
    return String(Math.round(num))
  }

  function safeCost(obj) {
    var v = obj ? Number(obj.cost) : 0
    return "$" + (isFinite(v) ? v : 0).toFixed(2)
  }

  function safePrompts(obj) {
    var v = obj ? Number(obj.prompts) : 0
    return String(isFinite(v) ? Math.round(v) : 0) + " prompts"
  }

  ColumnLayout {
    anchors.fill: parent
    anchors.margins: 12
    spacing: 8

    Text {
      textFormat: Text.PlainText
      text: "Workload Share Across Agents"
      color: shareRoot.foregroundColor
      font.family: shareRoot.fontFamily
      font.pixelSize: 11
      font.bold: true
    }

    Rectangle {
      Layout.fillWidth: true
      Layout.preferredHeight: 10
      radius: 4
      color: shareRoot.trackColor
      clip: true

      RowLayout {
        anchors.fill: parent
        spacing: 1

        Rectangle {
          visible: shareRoot.claudeShare > 0
          Layout.preferredHeight: 10
          Layout.fillWidth: true
          Layout.preferredWidth: Math.max(2, shareRoot.claudeShare)
          color: shareRoot.claudeColor
        }

        Rectangle {
          visible: shareRoot.agyShare > 0
          Layout.preferredHeight: 10
          Layout.fillWidth: true
          Layout.preferredWidth: Math.max(2, shareRoot.agyShare)
          color: shareRoot.antigravityColor
        }

        Rectangle {
          visible: shareRoot.codexShare > 0
          Layout.preferredHeight: 10
          Layout.fillWidth: true
          Layout.preferredWidth: Math.max(2, shareRoot.codexShare)
          color: shareRoot.codexColor
        }
      }
    }

    ColumnLayout {
      Layout.fillWidth: true
      spacing: 6

      Repeater {
        model: [
          { key: "claude", label: "Claude Code", color: shareRoot.claudeColor, share: shareRoot.claudeShare },
          { key: "antigravity", label: "Antigravity", color: shareRoot.antigravityColor, share: shareRoot.agyShare },
          { key: "codex", label: "OpenAI Codex", color: shareRoot.codexColor, share: shareRoot.codexShare }
        ]
        delegate: RowLayout {
          required property var modelData
          readonly property var aObj: shareRoot.byAgent ? shareRoot.byAgent[modelData.key] : null
          Layout.fillWidth: true
          spacing: 6
          Rectangle { width: 8; height: 8; radius: 2; color: modelData.color }
          Text { textFormat: Text.PlainText; text: modelData.label; color: shareRoot.foregroundColor; font.family: shareRoot.fontFamily; font.pixelSize: 10; font.bold: true; Layout.preferredWidth: 90; elide: Text.ElideRight }
          Text { textFormat: Text.PlainText; text: shareRoot.safePrompts(aObj); color: shareRoot.dimColor; font.family: shareRoot.fontFamily; font.pixelSize: 9; Layout.preferredWidth: 78; elide: Text.ElideRight }
          Text { textFormat: Text.PlainText; text: shareRoot.formatNumber(aObj ? aObj.tokens : 0) + " tok"; color: shareRoot.dimColor; font.family: shareRoot.fontFamily; font.pixelSize: 9; Layout.fillWidth: true; Layout.minimumWidth: 0; elide: Text.ElideRight }
          Text { textFormat: Text.PlainText; text: shareRoot.safeCost(aObj); color: modelData.color; font.family: shareRoot.fontFamily; font.pixelSize: 10; font.bold: true }
          Text { textFormat: Text.PlainText; text: modelData.share.toFixed(1) + "%"; color: shareRoot.dimColor; font.family: shareRoot.fontFamily; font.pixelSize: 9; horizontalAlignment: Text.AlignRight; Layout.preferredWidth: 40 }
        }
      }
    }
  }
}
