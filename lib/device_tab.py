"""Device tab: one-screen overview of the connected HART device, laid out like
the Microflex "HART Device Host" (ID, HART, Rev, Status | Loop, PV-QV).

The tab never touches the port. It asks the main window to send requests
(labels "DEV ...", see lib/device_model.READS) and gets every "DEV" reply back
through on_reply(). Refresh reads Cmd0 with the main window's address, then
the other commands as long frames to the address Cmd0 returned. The ID panel's
Edit... dialog writes the changed groups (Cmd18/17/19/22), then re-reads.
"""
import math
from datetime import datetime

from PyQt5.QtCore import Qt, QDate
from PyQt5.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox,
                             QLabel, QPushButton, QProgressBar, QScrollArea, QFrame,
                             QDialog, QDialogButtonBox, QFormLayout, QLineEdit, QSpinBox,
                             QDateEdit)

from lib.device_model import (DeviceState, READS, FIELDS, apply_reply, display, plan_writes,
                              result_text)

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
    self._prefix = ""           # write results shown before the Refresh result
    self._write_results = []    # results of the writes in flight
    self._seq = 0               # number of the current Refresh / write sequence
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
    if edit:
      btn = QPushButton("Edit…")
      btn.clicked.connect(edit)
      grid.addWidget(btn, r, 3, Qt.AlignRight)
    grid.setColumnStretch(1, 1)
    grid.setColumnStretch(3, 1)
    return grp

  def _loop_panel(self):
    grp = QGroupBox("Loop")
    lay = QVBoxLayout(grp)
    line = QHBoxLayout()
    line.addStretch()
    line.addWidget(self._value_label("loop_ma", BIG_STYLE))
    line.addSpacing(6)
    line.addWidget(QLabel("mA"))
    line.addSpacing(24)
    line.addWidget(self._value_label("loop_pct", BIG_STYLE))
    line.addSpacing(6)
    line.addWidget(QLabel("%"))
    line.addStretch()
    lay.addLayout(line)
    self._bar = QProgressBar()
    self._bar.setObjectName("loop_bar")       # styled in style.qss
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
    self._lbl_status.setText(f"{self._prefix} · {text}" if self._prefix else text)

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

  def _request(self, cmd, data, label, unique_id, is_write=False) -> bool:
    """Send one request of the current sequence. The label gets the sequence
    number, so a late reply to an earlier Refresh / write (already on the
    bus when it was dropped) is never taken for the new request."""
    label = f"{label} #{self._seq}"
    if not self._send(cmd, data, label, unique_id):
      self._pending.clear()
      self._set_status("Not connected" if not self._is_connected() else f"{label}: not sent")
      return False
    self._pending[label] = (cmd, is_write)
    return True

  def _new_sequence(self):
    """Forget the requests of the previous Refresh / write sequence."""
    self._drop_queued("DEV ")
    self._pending.clear()
    self._seq += 1

  def refresh(self):
    """Read everything: Cmd0, then the rest of READS as long frames."""
    self._prefix = ""
    self._start_refresh()

  def _start_refresh(self):
    self._new_sequence()
    self._ok, self._first_fail = 0, None
    cmd, label = READS[0]
    if self._request(cmd, b"", label, None):
      self._set_status("Reading...")
    self._render()

  def on_reply(self, parsed: dict):
    """A "DEV" reply (or failure) from the main window's reply handler."""
    entry = self._pending.pop(parsed.get("_label", ""), None)
    if entry is None:
      return                                  # not (any more) waited for
    cmd, is_write = entry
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
    if is_write:
      self._on_write_reply(cmd, parsed, usable, reason)
      return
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

  def _on_write_reply(self, cmd, parsed, usable, reason):
    if usable:
      self._write_results.append(result_text(cmd, parsed["st1"], parsed.get("status_text", "")))
    else:
      self._write_results.append(result_text(cmd, None, reason))
    if not self._pending:                     # last write answered: re-read
      self._prefix = " · ".join(self._write_results)
      self._start_refresh()

  def apply_edits(self, edits: dict):
    """Write the groups of `edits` that differ from the device, then Refresh."""
    self._prefix = ""
    if self.state.unique_id is None:
      self._set_status("No long address yet - press Refresh")
      return
    try:
      writes = plan_writes(self.state, edits)
    except ValueError as e:
      self._set_status(f"Not written: {e}")
      return
    if not writes:
      self._set_status("Nothing changed")
      return
    self._new_sequence()
    self._write_results = []
    for cmd, data, label in writes:
      if not self._request(cmd, data, label, self.state.unique_id, is_write=True):
        return
    self._set_status("Writing...")

  def _edit_id(self):
    dlg = IdDialog(self.state, self)
    if dlg.exec_() == QDialog.Accepted:
      self.apply_edits(dlg.values())

  def abort(self, reason: str):
    """Stop the running sequence (a scenario needs the bus to itself)."""
    self._drop_queued("DEV ")
    if self._pending:
      self._pending.clear()
      self._prefix = ""
      self._set_status(f"Stopped: {reason}")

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
