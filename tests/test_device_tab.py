"""Off-screen tests of the Device tab (lib/device_tab.py) inside the main
window: requests go through the real HartWorker queue to FakeSlave and the
replies come back through the window's reply handler."""
import os
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from PyQt5.QtWidgets import QApplication  # noqa: E402

import hart_master_simulator as sim  # noqa: E402
from fake_slave import FakeSlave  # noqa: E402


@pytest.fixture(scope="module")
def app():
  return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, monkeypatch, tmp_path):
  monkeypatch.setattr(sim.time, "sleep", lambda s: None)
  monkeypatch.setattr(sim.HartMasterSim, "SETTINGS_PATH", str(tmp_path / "settings.json"))
  monkeypatch.setattr(sim, "frame_tx_time_s", lambda frame: 0.0)
  w = sim.HartMasterSim()
  w._spin_timeout.setDecimals(3)
  w._spin_timeout.setMinimum(0.005)
  w._spin_timeout.setValue(0.005)
  yield w
  w._worker._port = None
  w._worker.stop()
  w.close()


def _connect(w, slave):
  slave.is_open = True
  w._worker._port = slave
  w._connected = True
  w._apply_link_settings()          # the worker uses the GUI's (short) timeout


def _wait_idle(app, tab, timeout=10.0):
  deadline = time.time() + timeout
  while tab.busy():
    app.processEvents()
    if time.time() > deadline:
      raise AssertionError(f"Device tab still busy: {tab.status_text()}")
  app.processEvents()


def _refreshed(app, w, slave):
  _connect(w, slave)
  tab = w._device_tab
  tab.refresh()
  _wait_idle(app, tab)
  return tab


def test_device_tab_is_last_and_locked_during_scenarios(app, window):
  assert window._tabs.tabText(window._tabs.count() - 1) == "Device"
  window._set_run_buttons(True)
  assert not window._device_tab.isEnabled()
  window._set_run_buttons(False)
  assert window._device_tab.isEnabled()


def test_refresh_fills_every_panel(app, window):
  slave = FakeSlave()
  tab = _refreshed(app, window, slave)
  expected = {
    "type": "0xE78B", "manufacturer": "0x61F6", "long_address": "E7 8B 01 23 45",
    "tag": "BEUS_MM1", "date": "2026-11-09", "long_tag": "Ectron Back Up Overspeed Monitor",
    "final_assembly": "7", "poll_address": "0", "write_protect": "None", "loop_ma": "12",
    "pv_value": "1234.5", "pv_unit": "Hz", "qv_value": "5.5", "qv_unit": "h",
    "host_type": "Primary",
  }
  assert {k: tab.field_text(k) for k in expected} == expected
  assert "11/11 OK" in tab.status_text()
  assert [c for c, _ in slave.log] == [0, 7, 12, 13, 14, 15, 16, 20, 50, 2, 3]


def test_refresh_at_poll_address_5_uses_long_frames(app, window):
  slave = FakeSlave(poll_addr=5)
  delims, orig = [], slave.write

  def write(frame):
    delims.append(bytes(frame).lstrip(b"\xff")[0])
    return orig(frame)
  slave.write = write
  window._spin_addr.setValue(5)
  tab = _refreshed(app, window, slave)
  assert delims == [0x02] + [0x82] * 10
  assert "11/11 OK" in tab.status_text()


def test_unsupported_read_shows_rc(app, window):
  slave = FakeSlave()
  orig = slave._command
  slave._command = lambda cmd, data, master: (64, b"") if cmd == 14 else orig(cmd, data, master)
  tab = _refreshed(app, window, slave)
  assert tab.field_text("transducer_sn") == "—"
  assert tab.field_tip("transducer_sn") == "RC 64 Command not implemented"
  assert "10/11 OK (Cmd14: RC 64 Command not implemented)" in tab.status_text()


def test_refresh_stops_without_cmd0(app, window):
  slave = FakeSlave(poll_addr=9)              # left panel polls address 0
  tab = _refreshed(app, window, slave)
  assert tab.status_text() == "Cmd0: No response"
  assert slave.log == []


def test_refresh_twice_counts_once(app, window):
  slave = FakeSlave()
  _connect(window, slave)
  tab = window._device_tab
  tab.refresh()
  tab.refresh()
  _wait_idle(app, tab)
  assert "11/11 OK" in tab.status_text()


def test_worker_error_unsticks(app, window):
  window._connected = True
  window._worker._port = None                 # the worker answers "Port not open"
  tab = window._device_tab
  tab.refresh()
  _wait_idle(app, tab)
  assert "Port not open" in tab.status_text()


# --- Edit dialog and writes (Task 5, MVP: ID panel) ---------------------------

from lib.device_model import plan_writes  # noqa: E402
from lib.device_tab import IdDialog  # noqa: E402
from lib.hart_codec import decode_packed_ascii  # noqa: E402


def _edited(app, tab, edits):
  tab.apply_edits(edits)
  _wait_idle(app, tab)


def test_edit_descriptor_writes_and_rereads(app, window):
  slave = FakeSlave()
  tab = _refreshed(app, window, slave)
  _edited(app, tab, {"tag": "BEUS_MM1", "descriptor": "new desc", "date": (2026, 11, 9)})
  assert decode_packed_ascii(slave.ram["desc"]).rstrip() == "NEW DESC"
  assert tab.field_text("descriptor") == "NEW DESC"
  assert tab.status_text().startswith("Cmd18: OK · ")
  assert "11/11 OK" in tab.status_text()
  assert [c for c, _ in slave.log].count(18) == 1


def test_write_protected_device_shows_rc7(app, window):
  slave = FakeSlave(write_protect=True)
  tab = _refreshed(app, window, slave)
  _edited(app, tab, {"final_assembly": 9})
  assert tab.status_text().startswith("Cmd19: RC 7 ")
  assert tab.field_text("final_assembly") == "7"


def test_edit_before_refresh_is_refused(app, window):
  _connect(window, FakeSlave())
  tab = window._device_tab
  tab.apply_edits({"final_assembly": 1})
  assert tab.status_text() == "No long address yet - press Refresh"
  assert window._worker._queue.empty()


def test_bad_text_is_not_written(app, window):
  slave = FakeSlave()
  tab = _refreshed(app, window, slave)
  _edited(app, tab, {"long_tag": "€"})
  assert tab.status_text().startswith("Not written: Long Tag")
  assert 22 not in [c for c, _ in slave.log]


def test_unchanged_id_dialog_plans_no_writes(app, window):
  tab = _refreshed(app, window, FakeSlave())
  assert plan_writes(tab.state, IdDialog(tab.state).values()) == []


def test_id_dialog_values_and_limits(app, window):
  tab = _refreshed(app, window, FakeSlave())
  d = IdDialog(tab.state)
  assert [d.fields[k].maxLength() for k in ("tag", "descriptor", "message", "long_tag")] == [8, 16, 32, 32]
  d.fields["descriptor"].setText("new desc")
  d.fields["final_assembly"].setValue(42)
  values = d.values()
  assert values["descriptor"] == "new desc" and values["final_assembly"] == 42
  assert values["date"] == (2026, 11, 9)


def test_id_dialog_leaves_unknown_fields_out(app, window):
  slave = FakeSlave()
  orig = slave._command
  slave._command = lambda cmd, data, master: (64, b"") if cmd == 16 else orig(cmd, data, master)
  tab = _refreshed(app, window, slave)
  assert "final_assembly" not in IdDialog(tab.state).values()


# --- final review fixes ---------------------------------------------------------

def test_id_dialog_unset_date_is_not_written(app, window):
  slave = FakeSlave()
  slave.ram["date"] = bytes(3)                # 00 00 00: no valid calendar date
  tab = _refreshed(app, window, slave)
  assert plan_writes(tab.state, IdDialog(tab.state).values()) == []
  d = IdDialog(tab.state)
  d.fields["message"].setText("NEW MESSAGE")
  assert [c for c, _, _ in plan_writes(tab.state, d.values())] == [17]


def test_late_reply_of_an_earlier_refresh_is_ignored(app, window):
  tab = window._device_tab
  sent = []
  tab._send = lambda cmd, data, label, uid: sent.append(label) or True
  tab.refresh()
  tab.refresh()
  assert len(sent) == 2
  tab.on_reply({"error": "No response", "_label": sent[0]})
  assert tab.busy()
  assert tab.status_text() == "Reading..."


def test_scenario_start_stops_device_traffic(app, window):
  tab = window._device_tab
  tab._send = lambda cmd, data, label, uid: True
  drops = []
  tab._drop_queued = lambda prefix: drops.append(prefix) or 0
  tab.refresh()
  assert tab.busy()
  drops.clear()
  window._set_run_buttons(True)
  assert drops == ["DEV "]
  assert not tab.busy()
  assert tab.status_text() == "Stopped: scenario run"


def test_failed_cmd0_forgets_the_long_address(app, window):
  tab = _refreshed(app, window, FakeSlave())
  assert tab.state.unique_id is not None
  window._spin_addr.setValue(9)               # no device at address 9
  tab.refresh()
  _wait_idle(app, tab)
  assert tab.state.unique_id is None
  tab.apply_edits({"final_assembly": 1})
  assert tab.status_text() == "No long address yet - press Refresh"


# --- visibility -------------------------------------------------------------------

def test_id_dialog_text_fields_fit_their_longest_text(app, window):
  d = IdDialog(window._device_tab.state, window._device_tab)
  for key in ("tag", "descriptor", "message", "long_tag"):
    le = d.fields[key]
    assert le.minimumWidth() >= le.fontMetrics().horizontalAdvance("W" * le.maxLength()), key


# --- status field colour ----------------------------------------------------------

def test_status_level_follows_the_result(app, window):
  tab = window._device_tab
  assert tab.status_level() == "info"
  slave = FakeSlave()
  _connect(window, slave)
  tab.refresh()
  assert tab.status_level() == "busy"
  _wait_idle(app, tab)
  assert tab.status_level() == "ok"
  orig = slave._command
  slave._command = lambda cmd, data, master: (64, b"") if cmd == 14 else orig(cmd, data, master)
  tab.refresh()
  _wait_idle(app, tab)
  assert tab.status_level() == "warn"
  window._spin_addr.setValue(9)               # no device at address 9
  tab.refresh()
  _wait_idle(app, tab)
  assert tab.status_level() == "err"


def test_failed_write_keeps_the_status_amber(app, window):
  tab = _refreshed(app, window, FakeSlave(write_protect=True))
  _edited(app, tab, {"final_assembly": 9})
  assert "11/11 OK" in tab.status_text()
  assert tab.status_level() == "warn"


# --- Live, tab visibility and lifecycle (Task 6) -----------------------------------

def _pump(app, seconds):
  end = time.time() + seconds
  while time.time() < end:
    app.processEvents()


def _pump_until(app, cond, timeout=10.0):
  end = time.time() + timeout
  while not cond():
    app.processEvents()
    if time.time() > end:
      raise AssertionError("timed out")


def _count3(slave):
  return [c for c, _ in slave.log].count(3)


def _on_device_tab(window):
  window.show()
  window._tabs.setCurrentWidget(window._device_tab)
  return window._device_tab


def _live(app, window, slave):
  """Device tab shown, device read, Live ticked and cycling."""
  tab = _on_device_tab(window)
  _refreshed(app, window, slave)
  tab._chk_live.setChecked(True)
  n = _count3(slave)
  _pump_until(app, lambda: _count3(slave) >= n + 3)
  return tab


def test_live_cycles_and_stops_when_unticked(app, window):
  slave = FakeSlave()
  tab = _live(app, window, slave)
  assert set(c for c, _ in slave.log[11:]) == {2, 3}
  assert tab.status_text().startswith("Live — ")
  assert tab.status_level() == "ok"
  tab._chk_live.setChecked(False)
  _pump(app, 0.2)
  n = _count3(slave)
  _pump(app, 0.2)
  assert _count3(slave) == n
  assert not window._worker.has_queued("DEV LIVE") and not tab.busy()
  assert "Live off" in tab.status_text()


def test_live_pauses_on_another_tab(app, window):
  slave = FakeSlave()
  tab = _live(app, window, slave)
  window._tabs.setCurrentIndex(0)
  _pump(app, 0.2)
  n = _count3(slave)
  _pump(app, 0.2)
  assert _count3(slave) == n
  assert tab._chk_live.isChecked()
  window._tabs.setCurrentWidget(tab)
  _pump_until(app, lambda: _count3(slave) >= n + 2)


def test_live_off_on_disconnect_and_scenario_start(app, window):
  slave = FakeSlave()
  tab = _live(app, window, slave)
  window._do_disconnect()
  assert not tab._chk_live.isChecked()
  assert tab.status_text() == "Disconnected"
  _connect(window, slave)
  tab._chk_live.setChecked(True)
  n = _count3(slave)
  _pump_until(app, lambda: _count3(slave) >= n + 2)
  window._set_run_buttons(True)
  assert not tab._chk_live.isChecked() and not tab.busy()
  window._set_run_buttons(False)


def test_live_without_long_address_reads_the_device_first(app, window):
  tab = _on_device_tab(window)
  slave = FakeSlave()
  _connect(window, slave)
  tab._chk_live.setChecked(True)
  _pump_until(app, lambda: _count3(slave) >= 3)
  assert [c for c, _ in slave.log][:11] == [0, 7, 12, 13, 14, 15, 16, 20, 50, 2, 3]


def test_live_stops_when_cmd0_fails(app, window):
  tab = _on_device_tab(window)
  _connect(window, FakeSlave(poll_addr=9))
  tab._chk_live.setChecked(True)
  _wait_idle(app, tab)
  _pump(app, 0.1)
  assert not tab._chk_live.isChecked() and not tab.busy()
  assert tab.status_text() == "Cmd0: No response"


def test_live_when_not_connected_unticks(app, window):
  tab = _on_device_tab(window)
  tab._chk_live.setChecked(True)
  assert not tab._chk_live.isChecked()
  assert tab.status_text() == "Not connected"


def test_first_show_after_connect_refreshes(app, window):
  window.show()
  window._tabs.setCurrentIndex(0)
  slave = FakeSlave()
  _connect(window, slave)
  tab = window._device_tab
  tab.on_connected()
  _pump(app, 0.1)
  assert slave.log == []
  window._tabs.setCurrentWidget(tab)
  _wait_idle(app, tab)
  assert slave.log[0][0] == 0 and "11/11 OK" in tab.status_text()
  window._tabs.setCurrentIndex(0)
  window._tabs.setCurrentWidget(tab)
  _wait_idle(app, tab)
  assert [c for c, _ in slave.log].count(0) == 1


def test_connect_while_tab_shown_refreshes(app, window):
  tab = _on_device_tab(window)
  slave = FakeSlave()
  _connect(window, slave)
  tab.on_connected()
  _wait_idle(app, tab)
  assert "11/11 OK" in tab.status_text()


def test_live_frames_banded(app, window):
  assert sim.HartMasterSim._auto_band("DEV LIVE Cmd3 #3") == sim.LOG_AUTO_BAND_BG
  assert sim.HartMasterSim._auto_band("DEV LIVE Cmd3 #4") is None
  assert sim.HartMasterSim._auto_band("DEV Cmd3 - Read Dynamic Variables #3") is None


# --- big values and loop scale ------------------------------------------------------

from lib.device_tab import LoopScale  # noqa: E402


def test_big_values_and_units_are_bold(app, window):
  tab = window._device_tab
  for key in ("loop_ma", "pv_value", "pv_unit", "sv_value", "tv_value", "qv_value"):
    lbl = tab._labels[key]
    lbl.ensurePolished()
    assert lbl.font().bold(), key


def test_loop_scale_lines_up_with_the_bar(app, window):
  tab = _on_device_tab(window)
  app.processEvents()
  bar, scale = tab._bar, tab._scale
  assert (scale.x(), scale.width()) == (bar.x(), bar.width())
  assert 0 < scale.y() - (bar.y() + bar.height()) < 4
  xs = [LoopScale.tick_x(bar.width(), p) for p in range(0, 101, 10)]
  assert xs[0] == 1 and xs[-1] == bar.width() - 2       # inside the bar's 1 px border
  assert xs == sorted(set(xs))


def test_units_avoid_the_courier_percent_sign(app, window):
  # Courier New draws a tiny, squashed "%" at this size
  tab = window._device_tab
  for key in ("pv_unit", "sv_unit"):
    lbl = tab._labels[key]
    lbl.ensurePolished()
    assert lbl.font().family() == "Consolas" and lbl.font().pixelSize() == 18, key


def test_loop_percent_shown_once_in_the_bar(app, window):
  import struct
  from lib.device_model import apply_reply
  tab = window._device_tab
  assert "loop_pct" not in tab._labels
  assert tab._bar.text() == "— % of range"
  tab = _refreshed(app, window, FakeSlave())
  assert tab._bar.text() == "50 % of range" and tab._bar.value() == 50
  apply_reply(tab.state, 2, struct.pack(">ff", 16.75, 79.6872), "")
  tab._render()
  assert tab._bar.text() == "79.6872 % of range" and tab._bar.value() == 79


# --- column alignment and the Traffic panel --------------------------------------------

from datetime import datetime  # noqa: E402
from functools import reduce  # noqa: E402

from PyQt5.QtWidgets import QGroupBox  # noqa: E402

from lib.device_tab import TRAFFIC_COLORS, traffic_line  # noqa: E402


def _group(tab, title):
  return next(g for g in tab.findChildren(QGroupBox) if g.title() == title)


def _bottom(tab, widget):
  return widget.mapTo(tab, widget.rect().bottomLeft()).y()


def test_columns_end_at_the_same_height(app, window):
  window.resize(1480, 860)
  tab = _on_device_tab(window)
  app.processEvents()
  assert _bottom(tab, _group(tab, "Status")) == _bottom(tab, _group(tab, "QV"))
  traffic = _group(tab, "Traffic")
  assert traffic.isVisible()
  assert traffic.mapTo(tab, traffic.rect().topLeft()).y() > _bottom(tab, _group(tab, "QV"))
  tab._chk_traffic.setChecked(False)
  app.processEvents()
  assert not traffic.isVisible()
  assert _bottom(tab, _group(tab, "Status")) == _bottom(tab, _group(tab, "QV"))


def test_traffic_shows_the_device_tab_frames(app, window):
  tab = _refreshed(app, window, FakeSlave())
  lines = tab.traffic_lines()
  assert len(lines) == 22
  assert [ln.split()[1] for ln in lines[:4]] == ["TX", "RX", "TX", "RX"]
  assert lines[0].split()[2] == "02"           # Cmd0 short frame, preambles left out
  assert lines[2].split()[2] == "82"           # then long frames
  window._send_command(0, b"", "CMD 0")        # other tabs' traffic is not shown
  _pump(app, 0.3)
  assert len(tab.traffic_lines()) == 22


def test_traffic_line_colours(app):
  body = bytes([0x06, 0x80, 0x00, 0x02, 0x00, 0x00])
  good = b"\xff" * 5 + body + bytes([reduce(lambda a, b: a ^ b, body)])
  t = datetime(2026, 12, 12, 10, 22, 5, 123000)
  text, colour = traffic_line("RX", good, t)
  assert text.split() == ["10:22:05.123", "RX", "06", "80", "00", "02", "00", "00", "84"]
  assert colour == TRAFFIC_COLORS["RX"]
  assert traffic_line("TX", good, t)[1] == TRAFFIC_COLORS["TX"]
  assert traffic_line("RX", good[:-1] + b"\x00", t)[1] == TRAFFIC_COLORS["ERR"]
  assert traffic_line("RX", b"", t) == ("10:22:05.123  RX  (no response)", TRAFFIC_COLORS["ERR"])


# --- release fixes (review minors #5, #8, #10) -----------------------------------------

def test_disconnect_and_stop_drop_the_old_write_result(app, window):
  tab = _on_device_tab(window)
  _refreshed(app, window, FakeSlave())
  _edited(app, tab, {"final_assembly": 9})
  assert tab.status_text().startswith("Cmd19: OK · ")
  send = tab._send
  tab._send = lambda cmd, data, label, uid: True    # the next requests stay unanswered
  tab._chk_live.setChecked(True)
  assert tab.busy()
  tab.on_worker_error("Port not open")
  assert tab.status_text() == "Stopped: Port not open"
  tab._send = send
  _edited(app, tab, {"final_assembly": 10})
  assert tab.status_text().startswith("Cmd19: OK · ")
  window._do_disconnect()
  assert tab.status_text() == "Disconnected"


def test_refresh_and_edit_locked_while_writing(app, window):
  tab = _refreshed(app, window, FakeSlave())
  _edited(app, tab, {"final_assembly": 9})
  assert tab._btn_refresh.isEnabled() and tab._btn_edit.isEnabled()
  tab._send = lambda cmd, data, label, uid: True    # writes stay unanswered
  tab.apply_edits({"final_assembly": 10})
  assert tab.status_text() == "Writing..."
  assert not tab._btn_refresh.isEnabled() and not tab._btn_edit.isEnabled()
  tab.on_worker_error("Port not open")
  assert tab._btn_refresh.isEnabled() and tab._btn_edit.isEnabled()


def test_master_type_change_updates_the_tab(app, window):
  tab = _refreshed(app, window, FakeSlave())
  assert tab.field_text("host_type") == "Primary"
  window._cb_master.setCurrentIndex(1)
  assert tab.field_text("host_type") == "Secondary"
  assert "secondary master" in tab.field_tip("long_address")
