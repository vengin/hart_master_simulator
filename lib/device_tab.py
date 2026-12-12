"""Device tab: one-screen overview of the connected HART device, laid out like
the Microflex "HART Device Host" (ID, HART, Rev, Status | Loop, PV-QV).

The tab never touches the port. It asks the main window to send requests
(labels "DEV ...", see lib/device_model.READS) and gets every "DEV" reply back
through on_reply(). Refresh reads Cmd0 with the main window's address, then
the other commands as long frames to the address Cmd0 returned. Live repeats
Cmd2 + Cmd3 while the tab is shown. The ID panel's Edit... dialog writes the
changed groups (Cmd18/17/19/22), then re-reads. The Traffic panel shows the
tab's own frames (main window: on_frame()).
"""
import math
from datetime import datetime
from functools import reduce

from PyQt5.QtCore import Qt, QDate, QTimer, QSize
from PyQt5.QtGui import QPainter, QColor
from PyQt5.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox,
                             QLabel, QPushButton, QProgressBar, QScrollArea, QFrame,
                             QDialog, QDialogButtonBox, QFormLayout, QLineEdit, QSpinBox,
                             QDateEdit, QCheckBox, QSizePolicy, QPlainTextEdit)

from lib.device_model import (DeviceState, READS, FIELDS, apply_reply, display, plan_writes,
                              result_text)

BIG_STYLE = "font-size: 24px; font-weight: bold;"     # Loop, PV-QV values
# Their units: Consolas, as Courier New draws a tiny, squashed "%"
UNIT_STYLE = "font-family: 'Consolas', monospace; font-size: 18px; font-weight: bold;"
LIVE_READS = ((2, "DEV LIVE Cmd2"), (3, "DEV LIVE Cmd3"))
# Status line colours (style.qss QLabel#dev_status[level=...]), least important first
LEVELS = ("info", "ok", "busy", "warn", "err")
# Traffic panel: the Frame Log's colours; lines kept
TRAFFIC_COLORS = {"TX": "#60a5fa", "RX": "#34d399", "ERR": "#f87171"}
TRAFFIC_LINES = 1000


def traffic_line(direction: str, data: bytes, when: datetime):
  """(text, colour) of one Traffic panel line: time, TX / RX and the frame
  without its preambles. Red: an RX without data or with a wrong checksum."""
  ts = when.strftime("%H:%M:%S.%f")[:-3]
  frame = bytes(data).lstrip(b"\xff")
  if not frame:
    return f"{ts}  {direction}  (no response)", TRAFFIC_COLORS["ERR"]
  cs_ok = reduce(lambda a, b: a ^ b, frame, 0) == 0    # checksum = XOR of the bytes before it
  colour = TRAFFIC_COLORS["TX" if direction == "TX" else "RX" if cs_ok else "ERR"]
  return f"{ts}  {direction}  {frame.hex(' ').upper()}", colour


class DeviceTab(QWidget):
  def __init__(self, send, drop_queued, master_type, is_connected, parent=None):
    """send(cmd, data, label, unique_id) -> bool: queue a request (unique_id
    None = the main window's address, else a long frame to that address).
    drop_queued(prefix) -> int: drop requests not sent yet. master_type() ->
    "primary" / "secondary". is_connected() -> bool."""
    super().__init__(parent)
    self._send = send
    self._drop_queued = drop_queued
    self._master_type = master_type
    self._is_connected = is_connected
    self.state = DeviceState()
    self._pending = {}          # label -> (command, "read" / "write" / "live") not answered yet
    self._ok = 0                # reads of the current Refresh with data
    self._first_fail = None     # first failing read of the current Refresh
    self._prefix = ""           # write results shown before the Refresh result
    self._prefix_level = "info" # their colour: "ok", or "warn" if a write failed
    self._write_results = []    # results of the writes in flight
    self._write_failed = False
    self._seq = 0               # number of the current Refresh / write / Live sequence
    self._live_ok = 0           # replies with data of the current Live pair
    self._live_fail = None      # first failing read of the current Live pair
    self._live_time = None      # time of the last Live update
    self._shown = False         # the tab is on screen (Live runs only then)
    self._refresh_on_show = False   # connected since the last Refresh
    self._labels = {}           # field key -> value QLabel
    self._build()
    self._render()

  # -- layout -------------------------------------------------------------

  def _build(self):
    outer = QVBoxLayout(self)
    outer.setContentsMargins(8, 8, 8, 8)

    bar = QHBoxLayout()
    self._btn_refresh = QPushButton("⟳ Refresh")
    self._btn_refresh.setToolTip("Read the device: Cmd0, then 7, 12, 13, 14, 15, 16, 20, 50, 2, 3")
    self._btn_refresh.clicked.connect(self.refresh)
    bar.addWidget(self._btn_refresh)
    self._chk_live = QCheckBox("Live")
    self._chk_live.setToolTip("Read the loop current and PV-QV (Cmd2 + Cmd3) over and over,\n"
                              "about once a second at 1200 baud; pauses while another tab is shown")
    self._chk_live.toggled.connect(self._on_live_toggled)
    bar.addWidget(self._chk_live)
    self._chk_traffic = QCheckBox("Traffic")
    self._chk_traffic.setChecked(True)
    self._chk_traffic.setToolTip("Show the frames of this tab (TX / RX) below the panels")
    self._chk_traffic.toggled.connect(self._show_traffic)
    bar.addWidget(self._chk_traffic)
    self._lbl_status = QLabel("Not read yet - press Refresh")
    self._lbl_status.setObjectName("dev_status")
    self._lbl_status.setProperty("level", "info")
    bar.addWidget(self._lbl_status, 1)
    outer.addLayout(bar)

    body = QWidget()
    self._body = QVBoxLayout(body)          # columns, Traffic panel, stretch
    self._body.setContentsMargins(0, 0, 0, 0)
    cols = QHBoxLayout()
    self._body.addLayout(cols)
    left, right = QVBoxLayout(), QVBoxLayout()
    cols.addLayout(left, 1)
    cols.addLayout(right, 1)

    self._grp_id = self._panel("ID", [
      [("Type", "type"), ("Manufacturer", "manufacturer")],
      [("Tag", "tag")], [("Descriptor", "descriptor")], [("Date", "date")],
      [("Final Assembly No.", "final_assembly")], [("Message", "message")],
      [("Long Tag", "long_tag")]], edit=self._edit_id)
    left.addWidget(self._grp_id)
    left.addWidget(self._panel("HART", [
      [("Poll Address", "poll_address"), ("Host Type", "host_type")],
      [("Loop Current Mode", "loop_mode")], [("Long Address", "long_address")],
      [("Device ID", "device_id")], [("Physical Signaling", "phys_signaling")],
      [("Preambles Request", "preambles_req")], [("Preambles Response", "preambles_resp")]]))
    left.addWidget(self._panel("Rev", [
      [("HART", "hart_rev"), ("Device", "device_rev")],
      [("Software", "software_rev"), ("Hardware", "hardware_rev")]]))
    left.addWidget(self._panel("Status", [
      [("Last Device Variable", "last_dv"), ("Write Protect", "write_protect")],
      [("Configuration Change Count", "config_change_count")], [("Flags", "flags")],
      [("Device Status", "device_status")], [("Extended Device Status", "ext_status")]]), 1)

    right.addWidget(self._loop_panel())
    right.addWidget(self._panel("PV", [
      [("Variable", "pv_code")], [("Upper Range", "upper_range")],
      [("Lower Range", "lower_range")], [("Alarm Action", "alarm")],
      [("Transfer Function", "transfer_function")], [("Damping", "damping")],
      [("Transducer S/N", "transducer_sn")]], big="pv"))
    for name in ("SV", "TV", "QV"):                # the last panels (Status, QV) stretch,
      right.addWidget(self._panel(name, [[("Variable", f"{name.lower()}_code")]],
                                  big=name.lower()), name == "QV")   # so both columns end level

    self._traffic_grp = QGroupBox("Traffic")
    lay = QVBoxLayout(self._traffic_grp)
    self._traffic = QPlainTextEdit()
    self._traffic.setObjectName("dev_traffic")
    self._traffic.setReadOnly(True)
    self._traffic.setMaximumBlockCount(TRAFFIC_LINES)
    self._traffic.setMinimumHeight(90)
    lay.addWidget(self._traffic)
    self._body.addWidget(self._traffic_grp, 1)
    self._body.addStretch(0)                # takes the space while Traffic is hidden

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setWidget(body)
    outer.addWidget(scroll)

  def _value_label(self, key, style=""):
    lbl = QLabel("—")
    lbl.setObjectName("val")
    lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
    if style:
      lbl.setStyleSheet(style)
    self._labels[key] = lbl
    return lbl

  def _panel(self, title, rows, big=None, edit=None):
    """QGroupBox with one row per entry of `rows` (each row 1-2 (name, key)
    pairs); `big` = "pv".."qv" adds the variable's value + unit on top;
    `edit` = slot of an Edit... button at the bottom right."""
    grp = QGroupBox(title)
    grid = QGridLayout(grp)
    grid.setHorizontalSpacing(10)
    grid.setVerticalSpacing(2)
    r = 0
    if big:
      line = QHBoxLayout()
      line.addStretch()
      line.addWidget(self._value_label(f"{big}_value", BIG_STYLE))
      line.addSpacing(6)
      line.addWidget(self._value_label(f"{big}_unit", UNIT_STYLE))
      line.addStretch()
      grid.addLayout(line, r, 0, 1, 4)
      r += 1
    for row in rows:
      for i, (name, key) in enumerate(row):
        lbl = QLabel(name)
        lbl.setObjectName("bright")
        grid.addWidget(lbl, r, 2 * i, Qt.AlignRight)
        grid.addWidget(self._value_label(key), r, 2 * i + 1)
      r += 1
    if edit:
      btn = QPushButton("Edit…")
      btn.clicked.connect(edit)
      self._btn_edit = btn
      grid.addWidget(btn, r, 3, Qt.AlignRight)
    grid.setColumnStretch(1, 1)
    grid.setColumnStretch(3, 1)
    grid.setRowStretch(grid.rowCount(), 1)  # a taller panel keeps its rows at the top
    return grp

  def _loop_panel(self):
    grp = QGroupBox("Loop")
    lay = QVBoxLayout(grp)
    line = QHBoxLayout()
    line.addStretch()
    line.addWidget(self._value_label("loop_ma", BIG_STYLE))
    line.addSpacing(6)
    line.addWidget(self._unit_label("mA"))
    line.addStretch()
    lay.addLayout(line)
    meter = QVBoxLayout()                     # bar with its 0-100 % scale right below
    meter.setSpacing(1)
    self._bar = QProgressBar()                # also shows the exact % (Cmd2) as its text
    self._bar.setObjectName("loop_bar")       # styled in style.qss
    self._bar.setRange(0, 100)
    meter.addWidget(self._bar)
    self._scale = LoopScale()
    meter.addWidget(self._scale)
    lay.addLayout(meter)
    return grp

  @staticmethod
  def _unit_label(text):
    lbl = QLabel(text)
    lbl.setStyleSheet(UNIT_STYLE)
    return lbl

  # -- display ------------------------------------------------------------

  def _render(self):
    master = self._master_type()
    for key, lbl in self._labels.items():
      if key == "host_type":
        lbl.setText(master.capitalize())
        continue
      text, tip = display(self.state, key, master)
      lbl.setText(text)
      lbl.setToolTip(tip)
    pct = self.state.values.get("loop_pct")
    ok = isinstance(pct, float) and not math.isnan(pct)
    self._bar.setValue(int(min(max(pct, 0.0), 100.0)) if ok else 0)
    text, tip = display(self.state, "loop_pct", master)
    self._bar.setFormat(f"{text} % of range")   # exact value, also outside 0-100 %
    self._bar.setToolTip(tip)

  def _set_status(self, text, level="info"):
    """Status line text; `level` (one of LEVELS) sets its colour. Write results
    in front keep their colour when it is the more important one."""
    if self._prefix:
      text = f"{self._prefix} · {text}"
      level = max(level, self._prefix_level, key=LEVELS.index)
    self._lbl_status.setText(text)
    if level != self._lbl_status.property("level"):
      self._lbl_status.setProperty("level", level)
      self._lbl_status.style().unpolish(self._lbl_status)   # re-apply the style sheet
      self._lbl_status.style().polish(self._lbl_status)
    self._sync_buttons()

  def _sync_buttons(self):
    """No Refresh / Edit... while writes are going out (they would be dropped)."""
    writing = any(kind == "write" for _, kind in self._pending.values())
    self._btn_refresh.setEnabled(not writing)
    self._btn_edit.setEnabled(not writing)

  def on_master_type_changed(self, *_):
    """Host Type and the Long Address tooltip follow the left panel."""
    self._render()

  def field_text(self, key: str) -> str:
    return self._labels[key].text()

  def field_tip(self, key: str) -> str:
    return self._labels[key].toolTip()

  def status_text(self) -> str:
    return self._lbl_status.text()

  def status_level(self) -> str:
    return self._lbl_status.property("level")

  # -- Traffic panel --------------------------------------------------------

  def on_frame(self, direction: str, data: bytes):
    """A frame of this tab ("DEV" label) went out (TX) or came back (RX)."""
    text, colour = traffic_line(direction, data, datetime.now())
    self._traffic.appendHtml(f'<span style="color:{colour}">'
                             f'{text.replace("  ", "&nbsp;&nbsp;")}</span>')

  def traffic_lines(self) -> list:
    return self._traffic.toPlainText().splitlines()

  def _show_traffic(self, on: bool):
    self._traffic_grp.setVisible(on)
    self._body.setStretch(2, 0 if on else 1)

  def busy(self) -> bool:
    """Requests of the tab are still waiting for their reply."""
    return bool(self._pending)

  # -- traffic ------------------------------------------------------------

  def _request(self, cmd, data, label, unique_id, kind="read") -> bool:
    """Send one request of the current sequence. The label gets the sequence
    number, so a late reply to an earlier Refresh / write / Live pair (already
    on the bus when it was dropped) is never taken for the new request."""
    label = f"{label} #{self._seq}"
    if not self._send(cmd, data, label, unique_id):
      self._pending.clear()
      self._untick_live()
      self._set_status("Not connected" if not self._is_connected() else f"{label}: not sent",
                       "err")
      return False
    self._pending[label] = (cmd, kind)
    return True

  def _new_sequence(self):
    """Forget the requests of the previous Refresh / write sequence."""
    self._drop_queued("DEV ")
    self._pending.clear()
    self._seq += 1

  def refresh(self):
    """Read everything: Cmd0, then the rest of READS as long frames."""
    self._prefix, self._prefix_level = "", "info"
    self._refresh_on_show = False
    self._start_refresh()

  def _start_refresh(self):
    self._new_sequence()
    self._ok, self._first_fail = 0, None
    cmd, label = READS[0]
    if self._request(cmd, b"", label, None):
      self._set_status("Reading...", "busy")
    self._render()

  def on_reply(self, parsed: dict):
    """A "DEV" reply (or failure) from the main window's reply handler."""
    entry = self._pending.pop(parsed.get("_label", ""), None)
    if entry is None:
      return                                  # not (any more) waited for
    cmd, kind = entry
    usable = ("error" not in parsed and parsed.get("cs_ok") and parsed.get("is_ack")
              and parsed.get("complete") and not parsed.get("comm_error")
              and parsed.get("cmd") == cmd)
    if "error" in parsed:
      reason = parsed["error"]
    elif parsed.get("comm_error"):
      reason = parsed.get("status_text", "communication error")
    elif not usable:
      reason = (f"reply is for Cmd{parsed.get('cmd')}" if parsed.get("cmd") != cmd
                else "frame error (checksum / incomplete)")
    elif parsed["st1"]:
      reason = f"RC {parsed['st1']} {parsed.get('status_text', '')}".rstrip()
    else:
      reason = ""
    if usable:
      self.state.device_status = parsed.get("st2")
    if kind == "write":
      self._on_write_reply(cmd, parsed, usable, reason)
      return
    ok = apply_reply(self.state, cmd, parsed.get("payload", b"") if usable else b"", reason)
    if kind == "live":
      self._on_live_reply(cmd, ok)
    else:
      self._on_read_reply(cmd, ok)
    self._render()

  def _failure(self, cmd) -> str:
    return f"Cmd{cmd}: {self.state.missing[FIELDS[cmd][0]]}"

  def _on_read_reply(self, cmd, ok):
    if ok:
      self._ok += 1
    elif self._first_fail is None:
      self._first_fail = self._failure(cmd)
    if cmd == READS[0][0]:
      if not ok:
        self._pending.clear()
        self._untick_live()                   # no device to follow
        self._set_status(self._first_fail, "err")
      else:
        for c, label in READS[1:]:
          if not self._request(c, b"", label, self.state.unique_id):
            break
    elif not self._pending:
      text = f"Last read {datetime.now():%H:%M:%S} — {self._ok}/{len(READS)} OK"
      self._set_status(text + (f" ({self._first_fail})" if self._first_fail else ""),
                       "warn" if self._first_fail else "ok")
      self._schedule_live()

  def _on_live_reply(self, cmd, ok):
    if ok:
      self._live_ok += 1
    elif self._live_fail is None:
      self._live_fail = self._failure(cmd)
    if not self._pending:                     # pair answered: show it, send the next
      self._live_time = datetime.now()
      text = f"Live — {self._live_time:%H:%M:%S}"
      self._set_status(text + (f" ({self._live_fail})" if self._live_fail else ""),
                       ("err", "warn", "ok")[self._live_ok])
      self._schedule_live()

  def _on_write_reply(self, cmd, parsed, usable, reason):
    rc = parsed["st1"] if usable else None
    self._write_results.append(
      result_text(cmd, rc, parsed.get("status_text", "") if usable else reason))
    self._write_failed |= rc != 0
    if not self._pending:                     # last write answered: re-read
      self._prefix = " · ".join(self._write_results)
      self._prefix_level = "warn" if self._write_failed else "ok"
      self._start_refresh()

  # -- Live ---------------------------------------------------------------

  def _live_wanted(self) -> bool:
    return self._chk_live.isChecked() and self._shown and self.isEnabled()

  def _schedule_live(self):
    """Next Live pair, once the current reply has been handled."""
    if self._live_wanted():
      QTimer.singleShot(0, self._start_live)

  def _start_live(self):
    """Send a Cmd2 + Cmd3 pair; without a long address Refresh first (a
    completed Refresh comes back here)."""
    if not self._live_wanted() or self._pending:
      return
    if self.state.unique_id is None:
      self.refresh()
      return
    self._new_sequence()
    self._live_ok, self._live_fail = 0, None
    for cmd, label in LIVE_READS:
      if not self._request(cmd, b"", label, self.state.unique_id, kind="live"):
        return

  def _on_live_toggled(self, on: bool):
    if on:
      self._start_live()
      return
    self._stop_live_traffic()
    if not self._pending and self._live_time is not None:
      self._set_status(f"Last read {self._live_time:%H:%M:%S} — Live off")

  def _stop_live_traffic(self):
    """Drop the Live requests not sent yet and stop waiting for the others."""
    self._drop_queued("DEV LIVE ")
    for label in [lbl for lbl, (_, kind) in self._pending.items() if kind == "live"]:
      del self._pending[label]

  def _untick_live(self):
    self._chk_live.blockSignals(True)
    self._chk_live.setChecked(False)
    self._chk_live.blockSignals(False)

  def stop_live(self):
    """Untick Live and stop its traffic."""
    self._untick_live()
    self._stop_live_traffic()

  def showEvent(self, event):
    super().showEvent(event)
    self._shown = True
    if self._refresh_on_show and self._is_connected() and self.isEnabled():
      self.refresh()                          # first show after a connect
    else:
      self._start_live()                      # resume, if ticked

  def hideEvent(self, event):
    super().hideEvent(event)
    self._shown = False                       # another tab, or the window minimised
    self._stop_live_traffic()

  def apply_edits(self, edits: dict):
    """Write the groups of `edits` that differ from the device, then Refresh
    (Live is paused meanwhile and resumes after it)."""
    self._prefix, self._prefix_level = "", "info"
    if self.state.unique_id is None:
      self._set_status("No long address yet - press Refresh", "warn")
      return
    try:
      writes = plan_writes(self.state, edits)
    except ValueError as e:
      self._set_status(f"Not written: {e}", "err")
      return
    if not writes:
      self._set_status("Nothing changed")
      return
    self._new_sequence()
    self._write_results, self._write_failed = [], False
    for cmd, data, label in writes:
      if not self._request(cmd, data, label, self.state.unique_id, kind="write"):
        return
    self._set_status("Writing...", "busy")

  def _edit_id(self):
    dlg = IdDialog(self.state, self)
    if dlg.exec_() == QDialog.Accepted:
      self.apply_edits(dlg.values())

  def abort(self, reason: str):
    """Stop the running sequence and Live (a scenario needs the bus to itself)."""
    self._drop_queued("DEV ")
    self._untick_live()
    if self._pending:
      self._pending.clear()
      self._prefix = ""
      self._set_status(f"Stopped: {reason}", "warn")

  def on_worker_error(self, msg: str):
    """The worker failed a request without a reply (e.g. port closed)."""
    if self._pending:
      self._pending.clear()
      self._untick_live()
      self._prefix = ""                       # an earlier write result is old news
      self._set_status(f"Stopped: {msg}", "err")

  def on_connected(self):
    """Refresh now if the tab is on screen, else the first time it is shown."""
    self._refresh_on_show = True
    if self._shown and self.isEnabled():
      self.refresh()
    else:
      self._set_status("Connected")

  def on_disconnected(self):
    self._pending.clear()
    self._refresh_on_show = False
    self.stop_live()
    self._prefix = ""
    self._set_status("Disconnected")


class LoopScale(QWidget):
  """0-100 % scale drawn under the loop bar (as in the Microflex Loop panel):
  a tick every 10 %, longer ticks and labels at 0, 50 and 100 %."""
  TICK_COLOR = QColor("#94a3b8")
  TEXT_COLOR = QColor("#cbd5e1")

  def __init__(self, parent=None):
    super().__init__(parent)
    self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

  @staticmethod
  def tick_x(width: int, pct: int) -> int:
    """x of `pct` % in a bar `width` px wide: its 1 px border left and right."""
    return round(1 + (width - 3) * pct / 100)

  def sizeHint(self):
    return QSize(100, 9 + self.fontMetrics().height())

  def minimumSizeHint(self):
    return self.sizeHint()

  def paintEvent(self, event):
    p = QPainter(self)
    fm = p.fontMetrics()
    for pct in range(0, 101, 10):
      x = self.tick_x(self.width(), pct)
      p.setPen(self.TICK_COLOR)
      p.drawLine(x, 0, x, 6 if pct % 50 == 0 else 3)
      if pct % 50 == 0:
        text = f"{pct}%"
        w = fm.horizontalAdvance(text)
        left = {0: x, 50: x - w // 2, 100: x - w + 1}[pct]
        p.setPen(self.TEXT_COLOR)
        p.drawText(left, 8 + fm.ascent(), text)
    p.end()


PACKED_TIP = "Packed ASCII: A-Z, 0-9, space, punctuation (stored upper case)"


class IdDialog(QDialog):
  """Edit the ID panel: Tag, Descriptor, Date (Cmd18), Message (Cmd17), Final
  Assembly No. (Cmd19), Long Tag (Cmd22). values() leaves out the fields the
  device gave no value for, unless the user changed them."""

  def __init__(self, state: DeviceState, parent=None):
    super().__init__(parent)
    self.setWindowTitle("Edit ID")
    v = state.values
    self.fields = {}
    for key, max_len, tip in (("tag", 8, PACKED_TIP), ("descriptor", 16, PACKED_TIP),
                              ("message", 32, PACKED_TIP), ("long_tag", 32, "Latin-1 text")):
      le = QLineEdit(v.get(key, ""))
      le.setMaxLength(max_len)
      le.setToolTip(tip)
      self.fields[key] = le
    date = QDateEdit()
    date.setCalendarPopup(True)
    date.setDisplayFormat("yyyy-MM-dd")
    date.setDateRange(QDate(1900, 1, 1), QDate(2155, 12, 31))
    device_date = QDate(*v["date"]) if "date" in v else QDate()
    date.setDate(device_date if device_date.isValid() else QDate.currentDate())
    self.fields["date"] = date
    fan = QSpinBox()
    fan.setRange(0, 0xFFFFFF)
    fan.setValue(v.get("final_assembly", 0))
    self.fields["final_assembly"] = fan

    form = QFormLayout(self)
    for key, name in (("tag", "Tag"), ("descriptor", "Descriptor"), ("date", "Date"),
                      ("message", "Message"), ("final_assembly", "Final Assembly No."),
                      ("long_tag", "Long Tag")):
      form.addRow(name, self.fields[key])
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.accepted.connect(self.accept)
    buttons.rejected.connect(self.reject)
    form.addRow(buttons)
    self.ensurePolished()               # the style sheet's font sets the widths below
    for key in ("tag", "descriptor", "message", "long_tag"):
      le = self.fields[key]             # wide enough for the longest text
      le.setMinimumWidth(le.fontMetrics().horizontalAdvance("W" * le.maxLength()) + 24)
    self._known = set(v)
    if not device_date.isValid():       # e.g. 00 00 00: the calendar cannot show it,
      self._known.discard("date")       # so an untouched date keeps the device's bytes
    self._initial = self._current()

  def _current(self) -> dict:
    out = {k: w.text() for k, w in self.fields.items() if isinstance(w, QLineEdit)}
    d = self.fields["date"].date()
    out["date"] = (d.year(), d.month(), d.day())
    out["final_assembly"] = self.fields["final_assembly"].value()
    return out

  def values(self) -> dict:
    """Field key -> value, for the plan_writes() of the device model."""
    cur = self._current()
    return {k: val for k, val in cur.items() if k in self._known or val != self._initial[k]}
