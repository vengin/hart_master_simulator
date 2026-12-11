"""Device tab: one-screen overview of the connected HART device, laid out like
the Microflex "HART Device Host" (ID, HART, Rev, Status | Loop, PV-QV).

The tab never touches the port. It asks the main window to send requests
(labels "DEV ...", see lib/device_model.READS) and gets every "DEV" reply back
through on_reply(). Refresh reads Cmd0 with the main window's address, then
the other commands as long frames to the address Cmd0 returned.
"""
import math
from datetime import datetime

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox,
                             QLabel, QPushButton, QProgressBar, QScrollArea, QFrame)

from lib.device_model import DeviceState, READS, FIELDS, apply_reply, display

BIG_STYLE = "font-size: 24px;"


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
    self._pending = {}          # label -> command of the requests not answered yet
    self._ok = 0                # reads of the current Refresh with data
    self._first_fail = None     # first failing read of the current Refresh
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
    self._lbl_status = QLabel("Not read yet - press Refresh")
    self._lbl_status.setObjectName("val")
    bar.addWidget(self._lbl_status, 1)
    outer.addLayout(bar)

    body = QWidget()
    cols = QHBoxLayout(body)
    cols.setContentsMargins(0, 0, 0, 0)
    left, right = QVBoxLayout(), QVBoxLayout()
    cols.addLayout(left, 1)
    cols.addLayout(right, 1)

    self._grp_id = self._panel("ID", [
      [("Type", "type"), ("Manufacturer", "manufacturer")],
      [("Tag", "tag")], [("Descriptor", "descriptor")], [("Date", "date")],
      [("Final Assembly No.", "final_assembly")], [("Message", "message")],
      [("Long Tag", "long_tag")]])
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
      [("Device Status", "device_status")], [("Extended Device Status", "ext_status")]]))
    left.addStretch()

    right.addWidget(self._loop_panel())
    right.addWidget(self._panel("PV", [
      [("Variable", "pv_code")], [("Upper Range", "upper_range")],
      [("Lower Range", "lower_range")], [("Alarm Action", "alarm")],
      [("Transfer Function", "transfer_function")], [("Damping", "damping")],
      [("Transducer S/N", "transducer_sn")]], big="pv"))
    for name in ("SV", "TV", "QV"):
      right.addWidget(self._panel(name, [[("Variable", f"{name.lower()}_code")]], big=name.lower()))
    right.addStretch()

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

  def _panel(self, title, rows, big=None):
    """QGroupBox with one row per entry of `rows` (each row 1-2 (name, key)
    pairs); `big` = "pv".."qv" adds the variable's value + unit on top."""
    grp = QGroupBox(title)
    grid = QGridLayout(grp)
    grid.setHorizontalSpacing(10)
    grid.setVerticalSpacing(2)
    r = 0
    if big:
      line = QHBoxLayout()
      line.addStretch()
      line.addWidget(self._value_label(f"{big}_value", BIG_STYLE))
      line.addWidget(self._value_label(f"{big}_unit"))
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
    grid.setColumnStretch(1, 1)
    grid.setColumnStretch(3, 1)
    return grp

  def _loop_panel(self):
    grp = QGroupBox("Loop")
    lay = QVBoxLayout(grp)
    line = QHBoxLayout()
    line.addStretch()
    line.addWidget(self._value_label("loop_ma", BIG_STYLE))
    line.addWidget(QLabel("mA"))
    line.addSpacing(24)
    line.addWidget(self._value_label("loop_pct", BIG_STYLE))
    line.addWidget(QLabel("%"))
    line.addStretch()
    lay.addLayout(line)
    self._bar = QProgressBar()
    self._bar.setRange(0, 100)
    self._bar.setFormat("%p % of range")
    lay.addWidget(self._bar)
    return grp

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

  def _set_status(self, text):
    self._lbl_status.setText(text)

  def field_text(self, key: str) -> str:
    return self._labels[key].text()

  def field_tip(self, key: str) -> str:
    return self._labels[key].toolTip()

  def status_text(self) -> str:
    return self._lbl_status.text()

  def busy(self) -> bool:
    """Requests of the tab are still waiting for their reply."""
    return bool(self._pending)

  # -- traffic ------------------------------------------------------------

  def _request(self, cmd, data, label, unique_id) -> bool:
    if not self._send(cmd, data, label, unique_id):
      self._pending.clear()
      self._set_status("Not connected" if not self._is_connected() else f"{label}: not sent")
      return False
    self._pending[label] = cmd
    return True

  def refresh(self):
    """Read everything: Cmd0, then the rest of READS as long frames."""
    self._drop_queued("DEV ")
    self._pending.clear()
    self._ok, self._first_fail = 0, None
    cmd, label = READS[0]
    if self._request(cmd, b"", label, None):
      self._set_status("Reading...")
    self._render()

  def on_reply(self, parsed: dict):
    """A "DEV" reply (or failure) from the main window's reply handler."""
    cmd = self._pending.pop(parsed.get("_label", ""), None)
    if cmd is None:
      return                                  # not (any more) waited for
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
    ok = apply_reply(self.state, cmd, parsed.get("payload", b"") if usable else b"", reason)
    if ok:
      self._ok += 1
    elif self._first_fail is None:
      self._first_fail = f"Cmd{cmd}: {self.state.missing[FIELDS[cmd][0]]}"

    if cmd == READS[0][0]:
      if not ok:
        self._pending.clear()
        self._set_status(self._first_fail)
      else:
        for c, label in READS[1:]:
          if not self._request(c, b"", label, self.state.unique_id):
            break
    elif not self._pending:
      text = f"Last read {datetime.now():%H:%M:%S} — {self._ok}/{len(READS)} OK"
      self._set_status(text + (f" ({self._first_fail})" if self._first_fail else ""))
    self._render()

  def on_worker_error(self, msg: str):
    """The worker failed a request without a reply (e.g. port closed)."""
    if self._pending:
      self._pending.clear()
      self._set_status(f"Stopped: {msg}")

  def on_connected(self):
    self._set_status("Connected - press Refresh")

  def on_disconnected(self):
    self._pending.clear()
    self._set_status("Disconnected")
