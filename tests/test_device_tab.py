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
