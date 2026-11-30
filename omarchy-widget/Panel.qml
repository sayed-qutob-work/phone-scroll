import QtQuick
import QtQuick.Controls
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Phone scroll: the bar side of ~/Projects/phone-scroll.
//
// The server writes $XDG_RUNTIME_DIR/phone-scroll/status.json every 2 s while it
// runs, and at once when a setting changes or a phone comes or goes; it removes
// the file when it stops. This widget only reads that file, and acts through the
// `phone-scroll` command (on, off, set key=value), which talks to the server.
// Everything shown is numbers and names from that file, in this plugin's own
// PlainText items.
Panel {
  id: root
  moduleName: "mrsp.phone-scroll"
  ipcTarget: "mrsp.phone-scroll"

  readonly property string script: Quickshell.env("HOME") + "/.local/bin/phone-scroll"
  readonly property string statusPath: Quickshell.env("XDG_RUNTIME_DIR") + "/phone-scroll/status.json"
  readonly property string glyph: "󰄜"     // nf-md-cellphone

  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color accent: Commons.Color.accent
  readonly property color dim: Qt.darker(foreground, 1.55)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  // ---------- state ----------
  property var st: null                      // parsed status.json, or null
  property real nowSec: Date.now() / 1000
  property var pending: ({})                 // values just set, shown until the file catches up
  property int wantPower: -1                 // -1: none, 0/1: off/on asked for, until it shows

  readonly property bool serverUp: st !== null && nowSec - Number(st.t || 0) < 6
  readonly property bool running: wantPower >= 0 ? wantPower === 1 : serverUp
  readonly property int phones: serverUp ? Math.max(0, Math.min(99, Number(st.phones || 0))) : 0
  readonly property var feel: serverUp && st.feel && typeof st.feel === "object" ? st.feel : ({})
  readonly property var defaults: st && st.defaults && typeof st.defaults === "object" ? st.defaults : ({})
  readonly property var ranges: st && st.ranges && typeof st.ranges === "object" ? st.ranges : ({})
  readonly property var presets: st && st.presets && typeof st.presets === "object" ? st.presets : ({})
  readonly property var last: serverUp && st.last && typeof st.last === "object" ? st.last : null
  readonly property bool instant: val("instant", false) === true

  readonly property string statusText: !running ? strings.t("status.off")
      : phones > 0 ? strings.t("status.connected") : strings.t("status.waiting")
  readonly property string tooltip: !running ? strings.t("tooltip.off")
      : phones > 0 ? strings.t("tooltip.connected") : strings.t("tooltip.waiting")
  readonly property string detailText: {
    if (!running) return strings.t("detail.off")
    if (!last) return strings.t("detail.none")
    var net = Array.isArray(last.net_p50_p90_max) ? Number(last.net_p50_p90_max[0]) : 0
    if (Number(last.D) === 0 && instant)
      return strings.t("detail.instant").arg(fmt(last.iv, 0)).arg(fmt(net, 1))
    return strings.t("detail.replay").arg(fmt(last.D, 1)).arg(fmt(last.iv, 0)).arg(fmt(net, 1))
  }

  // Which preset the current settings are, if any.
  readonly property string presetValue: {
    if (!serverUp) return ""
    if (instant) return "instant"
    var keep = { speed: true, natural: true, auto_speed: true }
    var isDefault = Object.keys(defaults).length > 0
    for (var k in defaults) if (!keep[k] && val(k) !== defaults[k]) { isDefault = false; break }
    if (isDefault) return "default"
    var names = ["nov16", "smooth"]
    for (var i = 0; i < names.length; i++) {
      var p = presets[names[i]]
      if (!p) continue
      var same = true
      for (var key in p) if (key !== "instant" && val(key) !== p[key]) { same = false; break }
      if (same) return names[i]
    }
    return ""
  }

  function val(key, fallback) {
    if (pending[key] !== undefined) return pending[key]
    if (feel[key] !== undefined) return feel[key]
    if (defaults[key] !== undefined) return defaults[key]
    return fallback
  }

  function range(key, lo, hi) {
    var r = ranges[key]
    return Array.isArray(r) && r.length === 2 ? [Number(r[0]), Number(r[1])] : [lo, hi]
  }

  function fmt(v, decimals) {
    var n = Number(v)
    return Commons.I18n.formatNumber(isFinite(n) ? n : 0, decimals)
  }

  function parseStatus(text) {
    try {
      var s = JSON.parse(String(text || ""))
      root.st = (s && typeof s === "object" && Number(s.t) > 0) ? s : null
    } catch (e) {
      root.st = null
    }
    root.nowSec = Date.now() / 1000
    if (!actionProc.running && queue.length === 0) root.pending = ({})
    if (root.wantPower >= 0 && (root.wantPower === 1) === root.serverUp) root.wantPower = -1
  }

  // ---------- commands: one at a time, in order, then re-read ----------
  property var queue: []

  function run(args) {
    queue.push(args)
    if (!actionProc.running) runNext()
  }

  function runNext() {
    if (queue.length === 0) {
      statusFile.reload()
      return
    }
    actionProc.command = [root.script].concat(queue.shift())
    actionProc.running = true
  }

  function setPower(on) {
    if (on === root.running) return
    root.wantPower = on ? 1 : 0
    powerTimeout.restart()
    run([on ? "on" : "off"])
  }

  function setValues(obj, args) {
    var p = Object.assign({}, root.pending)
    for (var k in obj) p[k] = obj[k]
    root.pending = p                             // move at once; the file catches up
    run(["set"].concat(args))
  }

  function setNumber(key, value, decimals) {
    var o = {}
    o[key] = Number(value.toFixed(decimals))
    setValues(o, [key + "=" + value.toFixed(decimals)])
  }

  function setBool(key, value) {
    var o = {}
    o[key] = value
    setValues(o, [key + "=" + (value ? "true" : "false")])
  }

  function applyPreset(name) {
    if (name === "default") {
      var keep = { speed: true, natural: true, auto_speed: true }
      var d = {}
      for (var k in defaults) if (!keep[k]) d[k] = defaults[k]
      setValues(d, ["reset=true"])
    } else if (presets[name]) {
      setValues(presets[name], ["preset=" + name])
    }
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  onOpenedChanged: if (opened) {
    statusFile.reload()
    Qt.callLater(function() { if (panel.loadedContent) panel.loadedContent.forceActiveFocus() })
  }

  Process {
    id: actionProc
    onExited: root.runNext()
  }

  FileView {
    id: statusFile
    path: root.statusPath
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: root.parseStatus(text())
    onLoadFailed: root.parseStatus("")
  }

  // The server replaces status.json atomically, which can leave an inotify
  // watch on the old file: poll as well (a small local file), faster while open.
  Timer {
    interval: root.opened ? 1000 : 3000
    running: true
    repeat: true
    onTriggered: {
      root.nowSec = Date.now() / 1000
      statusFile.reload()
    }
  }

  Timer {
    id: powerTimeout
    interval: 8000
    onTriggered: root.wantPower = -1
  }

  // ---------- bar icon: a phone; dim when off, accent while a phone is connected ----------
  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.glyph
    tooltipText: root.tooltip
    foreground: root.running ? root.barForeground : Qt.darker(root.barForeground, 1.55)
    active: root.running && root.phones > 0
    activeColor: root.accent
    onPressed: function(code) {
      if (code === Qt.MiddleButton) root.setPower(!root.running)
      else root.toggle()
    }
  }

  // ---------- panel ----------
  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Style.space(380))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight)

    content: PanelKeyCatcher {
      implicitHeight: column.implicitHeight
      anchors.fill: parent
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }
      onTextKey: function(t) {
        if (t === "o" || t === "O") root.setPower(!root.running)
        else if ((t === "i" || t === "I") && root.serverUp) root.setBool("instant", !root.instant)
      }

      Flickable {
        anchors.fill: parent
        contentWidth: width
        contentHeight: column.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        interactive: contentHeight > height
        ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }

        Column {
          id: column
          width: parent.width
          spacing: Style.space(12)

          // ----- hero: on/off, phone connected, the last stroke's numbers -----
          PanelHero {
            width: parent.width
            title: strings.t("title")
            meta: root.statusText
            detail: root.running && root.instant ? strings.t("toggle.instant") : ""
            foreground: root.foreground
            fontFamily: root.fontFamily
            iconOpacity: root.running ? 1.0 : 0.55
            iconComponent: Component {
              Text {
                textFormat: Text.PlainText
                text: root.glyph
                color: root.running && root.phones > 0 ? root.accent : root.running ? root.foreground : root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.display
              }
            }
            trailingControl: Component {
              ToggleSwitch {
                id: power
                checked: root.running
                busy: actionProc.running && root.wantPower >= 0
                foreground: root.foreground
                onToggled: root.setPower(!root.running)

                PanelToolTip {
                  visible: power.containsMouse
                  text: root.running ? strings.t("switch.off") : strings.t("switch.on")
                  fontFamily: root.fontFamily
                }
              }
            }
          }

          Caption { text: root.detailText }

          Column {
            width: parent.width
            spacing: Style.space(12)
            enabled: root.serverUp
            opacity: enabled ? 1.0 : 0.45

            // ----- presets -----
            Header { text: strings.t("section.presets") }

            ButtonGroup {
              width: parent.width
              options: [
                { value: "instant", label: strings.t("preset.instant"), tooltip: strings.t("preset.instantTip") },
                { value: "nov16", label: strings.t("preset.nov16"), tooltip: strings.t("preset.nov16Tip") },
                { value: "smooth", label: strings.t("preset.smooth"), tooltip: strings.t("preset.smoothTip") },
                { value: "default", label: strings.t("preset.default"), tooltip: strings.t("preset.defaultTip") }
              ]
              value: root.presetValue
              foreground: root.foreground
              accent: root.accent
              fontFamily: root.fontFamily
              fontSize: Style.font.bodySmall
              onChanged: function(v) { root.applyPreset(v) }
            }

            PanelSeparator { foreground: root.foreground }

            // ----- touch -----
            Header { text: strings.t("section.touch") }

            SettingToggle {
              label: strings.t("toggle.instant")
              description: strings.t("toggle.instantDesc")
              key: "instant"
            }

            PanelSeparator { foreground: root.foreground }

            // ----- replay (not used while instant) -----
            Header { text: strings.t("section.replay") }

            Caption {
              visible: root.instant
              text: strings.t("replay.offHint")
            }

            Column {
              width: parent.width
              spacing: Style.space(12)
              enabled: !root.instant
              opacity: enabled ? 1.0 : 0.45

              SettingSlider {
                key: "delay_margin_ms"; lo: -20; hi: 30; step: 1; decimals: 0
                title: strings.t("setting.margin")
                description: strings.t("setting.marginDesc")
                valueText: strings.t("unit.ms").arg((shown > 0 ? "+" : "") + root.fmt(shown, 0))
              }
              SettingSlider {
                key: "predict_ms"; lo: 0; hi: 16; step: 1; decimals: 0
                title: strings.t("setting.predict")
                description: strings.t("setting.predictDesc")
                valueText: shown <= 0 ? strings.t("value.off") : strings.t("unit.ms").arg(root.fmt(shown, 0))
              }
              SettingToggle {
                label: strings.t("toggle.decel")
                description: strings.t("toggle.decelDesc")
                key: "decel_predict"
              }
              SettingSlider {
                key: "follow_ms"; lo: 0; hi: 40; step: 1; decimals: 0
                title: strings.t("setting.follow")
                description: strings.t("setting.followDesc")
                valueText: shown <= 0 ? strings.t("value.jump") : strings.t("unit.ms").arg(root.fmt(shown, 0))
              }
              SettingSlider {
                key: "ease_max_ms"; lo: 0; hi: 60; step: 1; decimals: 0
                title: strings.t("setting.easeMax")
                description: strings.t("setting.easeMaxDesc")
                valueText: shown <= 0 ? strings.t("value.off") : strings.t("unit.ms").arg(root.fmt(shown, 0))
              }
              SettingSlider {
                key: "ease_px"; lo: 0; hi: 4; step: 0.25; decimals: 2
                visible: Number(root.val("ease_max_ms", 0)) > 0
                title: strings.t("setting.easePx")
                description: strings.t("setting.easePxDesc")
                valueText: strings.t("unit.px").arg(root.fmt(shown, 2))
              }
              SettingSlider {
                key: "reverse_px"; lo: 0; hi: 4; step: 0.5; decimals: 1
                title: strings.t("setting.reverse")
                description: strings.t("setting.reverseDesc")
                valueText: shown <= 0 ? strings.t("value.atOnce") : strings.t("unit.px").arg(root.fmt(shown, 1))
              }
            }

            PanelSeparator { foreground: root.foreground }

            // ----- output -----
            Header { text: strings.t("section.output") }

            SettingSlider {
              key: "speed"; lo: 0.3; hi: 8; step: 0.1; decimals: 1
              title: strings.t("setting.speed")
              description: strings.t("setting.speedDesc")
              valueText: strings.t("unit.x").arg(root.fmt(shown, 1))
            }
            SettingToggle {
              label: strings.t("toggle.natural")
              description: strings.t("toggle.naturalDesc")
              key: "natural"
            }
            SettingSlider {
              key: "hold_ms"; lo: 0; hi: 3000; step: 100; decimals: 0
              title: strings.t("setting.hold")
              description: strings.t("setting.holdDesc")
              valueText: shown <= 0 ? strings.t("value.off") : strings.t("unit.ms").arg(root.fmt(shown, 0))
            }
            SettingSlider {
              key: "emit_hz"; lo: 100; hi: 2000; step: 50; decimals: 0
              title: strings.t("setting.rate")
              description: strings.t("setting.rateDesc")
              valueText: strings.t("unit.hz").arg(root.fmt(shown, 0))
            }
            SettingSlider {
              key: "auto_speed"; lo: 10; hi: 600; step: 10; decimals: 0
              title: strings.t("setting.auto")
              valueText: strings.t("unit.pxs").arg(root.fmt(shown, 0))
            }
          }

          Caption {
            width: parent.width
            text: root.serverUp ? strings.t("footer") : strings.t("footer.off")
            horizontalAlignment: Text.AlignHCenter
          }
        }
      }
    }
  }

  // ---------- small parts ----------
  component Header: PanelSectionHeader {
    foreground: root.foreground
    fontFamily: root.fontFamily
  }

  component Caption: Text {
    width: parent ? parent.width : 0
    textFormat: Text.PlainText
    color: root.dim
    font.family: root.fontFamily
    font.pixelSize: Style.font.caption
    wrapMode: Text.WordWrap
  }

  component SettingToggle: Toggle {
    property string key: ""
    width: parent ? parent.width : 0
    foreground: root.foreground
    accent: root.accent
    fontFamily: root.fontFamily
    checked: root.val(key, false) === true
    onClicked: root.setBool(key, !checked)
  }

  // Title and current value over a slider, a caption under it. The value goes
  // out on release, so dragging doesn't run a command per step; right-click
  // puts the default back.
  component SettingSlider: Column {
    id: setting

    property string key: ""
    property real lo: 0
    property real hi: 1
    property alias step: slider.step
    property int decimals: 0
    property string title: ""
    property string description: ""
    property string valueText: ""
    readonly property real shown: slider.dragging ? slider.liveValue : slider.value

    width: parent ? parent.width : 0
    spacing: Style.space(6)

    Item {
      width: parent.width
      implicitHeight: Math.max(settingHeader.implicitHeight, settingValue.implicitHeight)

      Header {
        id: settingHeader
        text: setting.title
        anchors.left: parent.left
        anchors.verticalCenter: parent.verticalCenter
      }

      Text {
        id: settingValue
        textFormat: Text.PlainText
        text: setting.valueText
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        font.bold: true
        anchors.right: parent.right
        anchors.rightMargin: Style.space(6)
        anchors.verticalCenter: parent.verticalCenter
      }
    }

    PanelSlider {
      id: slider
      bar: root.bar
      width: parent.width
      minimum: root.range(setting.key, setting.lo, setting.hi)[0]
      maximum: root.range(setting.key, setting.lo, setting.hi)[1]
      value: Number(root.val(setting.key, setting.lo))
      onReleased: function(v) { root.setNumber(setting.key, v, setting.decimals) }
      onRightClicked: {
        var d = root.defaults[setting.key]
        if (d !== undefined) root.setNumber(setting.key, Number(d), setting.decimals)
      }
    }

    Caption {
      visible: setting.description !== ""
      text: setting.description
    }
  }
}
