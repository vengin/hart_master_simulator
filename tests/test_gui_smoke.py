"""Off-screen smoke test of the GUI scenario path: the main window runs real
scenarios on its QThread runner against FakeSlave, and the result table must
show the runner's verdict for every step."""
import json
import os
import re
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from PyQt5.QtGui import QFontDatabase  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

import hart_master_simulator as sim  # noqa: E402
from lib.scenarios import SCENARIOS  # noqa: E402
from fake_slave import FakeSlave, UNIQUE_ADDR, VirtualClock, make_gated  # noqa: E402


@pytest.fixture(scope="module")
def app():
  app = QApplication.instance() or QApplication([])
  # Off-screen there are no fonts: load the one of the style sheet, so that sizes are real
  for name in ("cour.ttf", "courbd.ttf"):
    QFontDatabase.addApplicationFont(os.path.join(os.environ.get("WINDIR", ""), "Fonts", name))
  return app


@pytest.fixture
def window(app, monkeypatch, tmp_path):
  monkeypatch.setattr(sim, "time", VirtualClock())
  monkeypatch.setattr(sim.ScenarioRunner, "_sleep", lambda self, s: None, raising=False)
  monkeypatch.setattr(sim.HartMasterSim, "SETTINGS_PATH", str(tmp_path / "settings.json"))
  monkeypatch.setattr(sim, "frame_tx_time_s", lambda frame: 0.0)
  w = sim.HartMasterSim()
  yield w
  w._worker._port = None
  w._worker.stop()
  w.close()


def _run_in_gui(app, w, name, slave):
  slave.is_open = True
  w._worker._port = slave
  w._connected = True
  w._set_all_scenarios_checked(False)
  w._scn_list.item(w._scn_rows[name], 0).setCheckState(sim.Qt.Checked)
  w._run_selected_scenarios()
  deadline = time.time() + 30
  while w._run_all_active or w._scenario_runner.isRunning():
    app.processEvents()
    if time.time() > deadline:
      raise AssertionError("scenario did not finish")
  app.processEvents()
  return [w._scenario_table.item(i, 2).text() for i in range(len(SCENARIOS[name]["steps"]))]


@pytest.mark.parametrize("prefix", ["11", "12", "14"])
def test_gui_runs_scenario_and_shows_results(app, window, prefix):
  name = next(n for n in SCENARIOS if n.startswith(prefix + " - "))
  texts = _run_in_gui(app, window, name, FakeSlave())
  assert all(t.startswith("✓") for t in texts), texts
  assert window._lbl_scenario_summary.text().startswith("Done: %d/%d OK" % (len(texts), len(texts)))
  assert window._unique_id == UNIQUE_ADDR       # learned through the uid_learned signal


def test_gui_shows_failure_reason(app, window):
  name = next(n for n in SCENARIOS if n.startswith("12 - "))
  texts = _run_in_gui(app, window, name, FakeSlave(faults={"shared_config_flag"}))
  bad = [t for t in texts if t.startswith("✗")]
  assert bad and any("expected" in t for t in bad), texts


def test_gui_common_practice_tab_sends_encoded_requests(app, window, monkeypatch):
  from lib.hart_cp import CP_COMMANDS
  sent, logged = [], []
  monkeypatch.setattr(window, "_send_command", lambda c, d=b"", l="": sent.append((c, d)))
  monkeypatch.setattr(window, "_log_info", lambda m, *a, **k: logged.append(m))
  assert set(window._cp_inputs) == {c for c, l, k, d, t in CP_COMMANDS if k != "none"}
  window._cp_inputs[33].setText("0 246")
  window._send_cp_command(33, "Cmd33")
  window._send_cp_command(41, "Cmd41")
  window._cp_inputs[49].setText("not a number")
  window._send_cp_command(49, "Cmd49")
  assert sent == [(33, bytes([0, 246])), (41, b"")]
  assert any("bad request data" in m for m in logged)


def _run_all_in_gui(app, w, slave):
  slave.is_open = True
  w._worker._port = slave
  w._connected = True
  w._run_all_scenarios()
  deadline = time.time() + 120
  while w._run_all_active:
    app.processEvents()
    if time.time() > deadline:
      raise AssertionError("Run All did not finish")
  app.processEvents()
  table = w._scn_list
  return {table.item(r, 0).text(): table.item(r, 1).text() for r in range(table.rowCount())}


def test_gui_run_all_shows_overall_and_per_scenario_verdict(app, window, monkeypatch):
  monkeypatch.setattr(sim.HartMasterSim, "RUN_ALL_GAP_MS", 0)
  rows = _run_all_in_gui(app, window, FakeSlave())
  auto = [n for n in SCENARIOS if not SCENARIOS[n].get("manual_only")]
  manual = [n for n in SCENARIOS if SCENARIOS[n].get("manual_only")]
  assert set(rows) == set(SCENARIOS)
  assert all(rows[n] in ("✓ PASS", "✗ FAIL") for n in auto), rows
  assert all(rows[n].startswith("SKIPPED") for n in manual), rows
  overall = window._lbl_run_all_summary.text()
  n_fail = sum(rows[n] == "✗ FAIL" for n in auto)
  if n_fail:
    assert overall.startswith("RUN ALL: FAIL - %d/%d" % (n_fail, len(auto))), overall
  else:
    assert overall.startswith("RUN ALL: PASS - %d/%d scenarios passed" % (len(auto), len(auto)))
  assert window._btn_scenario_run.isEnabled() and window._btn_scenario_run_all.isEnabled()


def test_gui_run_all_reports_fail_overall(app, window, monkeypatch):
  monkeypatch.setattr(sim.HartMasterSim, "RUN_ALL_GAP_MS", 0)
  rows = _run_all_in_gui(app, window, FakeSlave(faults={"shared_config_flag"}))
  name12 = next(n for n in SCENARIOS if n.startswith("12 - "))
  assert rows[name12] == "✗ FAIL"
  assert window._lbl_run_all_summary.text().startswith("RUN ALL: FAIL")


def test_gui_run_selected_runs_only_checked_scenarios(app, window, monkeypatch):
  monkeypatch.setattr(sim.HartMasterSim, "RUN_ALL_GAP_MS", 0)
  picked = [n for n in SCENARIOS if n.split(" - ")[0] in ("2", "5", "11")]
  assert len(picked) == 3
  window._set_all_scenarios_checked(False)
  for n in picked:
    window._scn_list.item(window._scn_rows[n], 0).setCheckState(sim.Qt.Checked)
  slave = FakeSlave()
  slave.is_open = True
  window._worker._port = slave
  window._connected = True
  window._run_selected_scenarios()
  seen = {window._lbl_run_all_summary.text()}
  deadline = time.time() + 60
  while window._run_all_active:
    app.processEvents()
    seen.add(window._lbl_run_all_summary.text())
    assert time.time() < deadline, "Run Selected did not finish"
  seen = {re.sub(r" \(~\d+:\d\d min left\)$", "", t) for t in seen}
  assert "RUN SELECTED: Scenario 2; running 1/3 - 0 PASS, 0 FAIL" in seen, seen
  assert "RUN SELECTED: Scenario 11; running 3/3 - 2 PASS, 0 FAIL" in seen, seen
  assert all("Scenario" in t for t in seen if "running" in t), seen
  app.processEvents()
  results = {n: window._scn_list.item(r, 1).text() for n, r in window._scn_rows.items()}
  assert all(results[n] == "✓ PASS" for n in picked), results
  assert all(results[n] == "" for n in SCENARIOS if n not in picked), results
  assert window._lbl_run_all_summary.text().startswith("RUN SELECTED: PASS - 3/3 scenarios passed")


# ------------------------------------------------------------ time of the scenarios
def _shown_s(text):
  """'... ~3:15 ...' -> 195"""
  minutes, seconds = re.search(r"(\d+):(\d\d)", text).groups()
  return 60 * int(minutes) + int(seconds)


def _times(window):
  return {n: window._scn_list.item(row, 3).text() for n, row in window._scn_rows.items()}


def _named(*numbers):
  return [n for n in SCENARIOS if n.split(" - ")[0] in numbers]


def test_estimated_time_of_each_scenario_follows_the_link_settings(app, window):
  sweep, = _named("4")                       # 15 of its 16 addresses are silent
  assert window._scn_list.horizontalHeaderItem(3).text() == "Time"
  assert all(t.startswith("~") for t in _times(window).values())
  assert _times(window)[sweep] == "~0:40"
  window._spin_timeout.setValue(0.5)
  assert _times(window)[sweep] == "~0:20"
  window._spin_preambles.setValue(30)
  assert _times(window)[sweep] == "~0:25"


def test_run_buttons_show_the_time_of_their_scenarios(app, window):
  seconds = {n: _shown_s(t) for n, t in _times(window).items()}
  auto = [n for n in SCENARIOS if not SCENARIOS[n].get("manual_only")]
  gaps = window.RUN_ALL_GAP_MS / 1000 * len(auto)
  run_all = window._btn_scenario_run_all.text()
  assert re.fullmatch(r"▶▶  RUN ALL  \(~\d+:\d\d min\)", run_all)
  assert _shown_s(run_all) == pytest.approx(sum(seconds[n] for n in auto) + gaps, abs=20)
  window._set_all_scenarios_checked(False)
  assert window._btn_scenario_run.text() == "▶  RUN SELECTED"
  sweep, power_cycle = _named("4", "15")
  window._scn_list.item(window._scn_rows[sweep], 0).setCheckState(sim.Qt.Checked)
  assert window._btn_scenario_run.text() == "▶  RUN SELECTED  (~0:45 min)"     # with the gap
  window._scn_list.item(window._scn_rows[power_cycle], 0).setCheckState(sim.Qt.Checked)
  assert window._btn_scenario_run.text() == "▶  RUN SELECTED  (~0:50 min + operator)"


@pytest.fixture
def timed_run(app, window, monkeypatch):
  """RUN SELECTED of scenarios 4 and 10; waiting takes (virtual) time -> texts of the summary."""
  monkeypatch.setattr(sim.HartMasterSim, "RUN_ALL_GAP_MS", 0)
  monkeypatch.setattr(sim.ScenarioRunner, "_sleep", lambda self, s: sim.time.sleep(s))
  window._set_all_scenarios_checked(False)
  for n in _named("4", "10"):
    window._scn_list.item(window._scn_rows[n], 0).setCheckState(sim.Qt.Checked)
  slave = FakeSlave()
  slave.is_open = True
  window._worker._port, window._connected = slave, True
  texts, label = [], window._lbl_run_all_summary
  show = label.setText
  monkeypatch.setattr(label, "setText", lambda text: (texts.append(text), show(text)))
  window._run_selected_scenarios()
  _wait_run_finished(app, window)
  return texts


def test_measured_time_replaces_the_estimated_one(window, timed_run):
  times = _times(window)
  sweep, identity = _named("4", "10")
  assert 35 <= _shown_s(times[sweep]) <= 45 and 2 <= _shown_s(times[identity]) <= 8
  assert all((n in (sweep, identity)) != t.startswith("~") for n, t in times.items()), times
  both = _shown_s(times[sweep]) + _shown_s(times[identity])
  summary = window._lbl_run_all_summary.text()
  assert summary.startswith("RUN SELECTED: PASS - 2/2 scenarios passed (")
  assert _shown_s(summary) == pytest.approx(both, abs=2)
  window._spin_timeout.setValue(1.0)             # estimated ones follow, measured ones stay
  assert _times(window)[sweep] == times[sweep]
  window._run_selected_scenarios()               # the next run begins with estimates again
  assert _times(window)[sweep].startswith("~")
  _wait_run_finished(QApplication.instance(), window)


def test_time_that_is_left_counts_down(window, timed_run):
  left = [_shown_s(t) for t in timed_run if t.endswith("min left)")]
  assert left == sorted(left, reverse=True)
  assert set(range(5, 50, 5)) <= set(left)       # also within scenario 4, which takes 40 s


def test_times_are_in_the_frame_log(window, timed_run, tmp_path):
  log = "\n".join(window._session_log)
  assert re.search(r"═══ RUN SELECTED: sequential order ═══  ~0:\d\d min\n", log)
  assert re.search(r"═══ SCENARIO 4 START \[1/2\]: .* ═══  ~0:40 min\n", log)
  assert re.search(r"═══ SCENARIO 4 DONE: Done: .* ═══  0:\d\d min\n", log)
  assert re.search(r"  PASS +16/16 steps +0:\d\d  4 - Multi-Drop", log)
  assert re.search(r"═══ RUN SELECTED: PASS - 2/2 scenarios passed \(0:\d\d min\) ═══", log)


def test_report_reads_a_log_with_times(window, timed_run, tmp_path):
  pytest.importorskip("docx")
  sys.path.insert(0, os.path.join(os.path.dirname(HERE), "docs"))
  import make_hart_test_report as report
  path = tmp_path / "log.txt"
  path.write_text("\n".join(window._session_log), encoding="utf-8")
  scns = report.parse_log(str(path))[0]
  assert [f"{s['no']} - {s['title']}" for s in scns] == _named("4", "10")
  assert [s["done"] for s in scns] == ["Done: %d/%d OK, 0 failed" % (n, n)
                                       for n in (len(s["steps"]) for s in scns)]


def test_gui_checked_scenarios_are_remembered(app, window):
  names = list(SCENARIOS)
  window._set_all_scenarios_checked(False)
  for n in (names[1], names[4]):
    window._scn_list.item(window._scn_rows[n], 0).setCheckState(sim.Qt.Checked)
  w2 = sim.HartMasterSim()          # same SETTINGS_PATH (fixture monkeypatch)
  try:
    assert w2._checked_scenarios() == [names[1], names[4]]
    assert w2._lbl_scn_checked.text() == "2/%d checked" % len(names)
  finally:
    w2._worker.stop()
    w2.close()


def test_settings_file_of_the_repository_names_existing_scenarios():
  # a renamed scenario would silently lose its tick
  with open(sim.HartMasterSim.SETTINGS_PATH, encoding="utf-8") as f:
    assert set(json.load(f)["checked_scenarios"]) <= set(SCENARIOS)


# --------------------------------------------------------------- review fixes
def test_stylesheet_loads_when_started_from_another_directory(app, monkeypatch, tmp_path):
  monkeypatch.chdir(tmp_path)
  monkeypatch.setattr(sim.HartMasterSim, "SETTINGS_PATH", str(tmp_path / "settings.json"))
  w = sim.HartMasterSim()
  try:
    assert "QPushButton" in w.styleSheet()
  finally:
    w._worker.stop()
    w.close()


def test_main_starts_from_another_directory(monkeypatch, tmp_path):
  monkeypatch.chdir(tmp_path)

  class FakeApp:
    def __init__(self, argv): pass
    def setApplicationName(self, n): pass
    def exec_(self): return 0

  class FakeWin:
    def show(self): pass

  monkeypatch.setattr(sim, "QApplication", FakeApp)
  monkeypatch.setattr(sim, "HartMasterSim", FakeWin)
  monkeypatch.setattr(sim.sys, "exit", lambda code=0: None)
  sim.main()


def test_manual_commands_refused_while_scenario_runs(app, window):
  slave = FakeSlave()
  slave.is_open = True
  window._worker._port = slave
  window._connected = True
  window._run_all_active = True
  window._send_command(0, b"", "Cmd0")
  assert window._worker._queue.empty()


def test_run_locks_settings_and_manual_panels(app, window):
  widgets = [window._spin_addr, window._cb_addr_mode, window._spin_preambles,
             window._cb_master, window._spin_timeout, window._cb_port,
             window._btn_poll_start, window._spin_custom_cmd, window._cp_inputs[33]]
  window._set_run_buttons(True)
  assert not any(wd.isEnabled() for wd in widgets)
  window._set_run_buttons(False)
  assert all(wd.isEnabled() for wd in widgets)


def test_run_stops_auto_poll(app, window):
  slave = FakeSlave()
  slave.is_open = True
  window._worker._port = slave
  window._connected = True
  window._start_autopoll()
  assert window._auto_poller is not None
  name = next(n for n in SCENARIOS if n.startswith("10 - "))
  try:
    _run_in_gui(app, window, name, slave)
    assert window._auto_poller is None
  finally:
    window._stop_autopoll()        # a still-running QThread would abort pytest


def _start_gated_run(app, w, monkeypatch):
  """Start RUN SELECTED (scenario 11) and return once its first frame is held
  at the slave's gate, i.e. the runner thread is in the middle of a step."""
  monkeypatch.setattr(sim.HartMasterSim, "RUN_ALL_GAP_MS", 0)
  slave = make_gated(FakeSlave())
  slave.is_open = True
  w._worker._port = slave
  w._connected = True
  name = next(n for n in SCENARIOS if n.startswith("11 - "))
  w._set_all_scenarios_checked(False)
  w._scn_list.item(w._scn_rows[name], 0).setCheckState(sim.Qt.Checked)
  w._run_selected_scenarios()
  assert slave.entered.wait(5)
  return slave


def _wait_run_finished(app, w, timeout=20):
  deadline = time.time() + timeout
  while w._run_active():
    app.processEvents()
    assert time.time() < deadline, "run did not finish"
  app.processEvents()


def test_abort_keeps_run_locked_until_runner_has_stopped(app, window, monkeypatch):
  slave = _start_gated_run(app, window, monkeypatch)
  try:
    window._abort_scenario()
    assert not window._btn_scenario_run.isEnabled()    # runner still in its step
    assert not window._btn_scenario_run_all.isEnabled()
  finally:
    slave.gate.set()
  _wait_run_finished(app, window)
  assert window._btn_scenario_run.isEnabled()
  assert window._lbl_scenario_summary.text() == "Aborted"


def test_disconnect_during_run_stops_runner_before_closing_port(app, window, monkeypatch):
  import threading
  slave = _start_gated_run(app, window, monkeypatch)
  threading.Timer(0.3, slave.gate.set).start()
  window._do_disconnect()
  assert not window._scenario_runner.isRunning()
  _wait_run_finished(app, window)
  assert "IO error" not in window._scenario_hints.toPlainText()
  assert window._btn_scenario_run.isEnabled()


def test_closing_window_stops_running_scenario(app, window, monkeypatch):
  import threading
  slave = _start_gated_run(app, window, monkeypatch)
  threading.Timer(0.3, slave.gate.set).start()
  runner = window._scenario_runner
  window.close()
  assert not runner.isRunning()


def test_stale_runner_report_is_ignored(app, window):
  old = sim.ScenarioRunner(port=FakeSlave(), steps=[], unique_id=None, poll_addr=0)
  old.scenario_done.connect(window._on_run_all_step_done)
  window._scenario_runner = sim.ScenarioRunner(port=FakeSlave(), steps=[], unique_id=None,
                                               poll_addr=0)
  window._run_all_active, window._run_all_queue = True, []
  window._run_all_current = next(iter(SCENARIOS))
  old.scenario_done.emit(1, 0)
  assert window._run_all_ok == 0 and window._run_all_results == []


def test_link_settings_apply_while_connected(app, window):
  window._connected = True
  window._spin_preambles.setValue(9)
  window._cb_master.setCurrentIndex(1)
  window._spin_timeout.setValue(3.5)
  assert (window._worker._preambles, window._worker._master_type,
          window._worker._timeout) == (9, "secondary", 3.5)
  msg = window._status_bar.currentMessage()
  assert "9 preambles" in msg and "secondary master" in msg


def test_scenario_steps_use_gui_timeout(app, window):
  window._spin_timeout.setValue(1.5)
  name = next(n for n in SCENARIOS if n.startswith("10 - "))
  _run_in_gui(app, window, name, FakeSlave())
  assert window._scenario_runner._timeout == 1.5


def test_master_type_labels_show_address_bit_7_value(app, window):
  # Not the delimiter values 0x02/0x01 of v1.1.x: the master bit is 0x80 of the address
  texts = [window._cb_master.itemText(i) for i in range(window._cb_master.count())]
  assert texts == ["Primary (0x80)", "Secondary (0x00)"]
  assert "bit 7" in window._cb_master.toolTip()
  assert "delimiter 0x01" not in window._cb_master.toolTip()


def _manual_exchange(window):
  """Process the queued manual request in this thread; returns [(dir, frame)]."""
  frames = []
  window._worker.frame_logged.connect(lambda d, lbl, data, lat: frames.append((d, data)))
  window._worker._process(window._worker._queue.get_nowait())
  return frames


def test_bad_checksum_frame_follows_settings_and_reads_reply(app, window):
  window._worker.stop()                       # requests are processed by the test
  slave = FakeSlave()
  slave.is_open = True
  window._worker._port = slave
  window._connected = True
  window._cb_addr_mode.setCurrentIndex(1)     # long frame
  window._le_unique_id.setText(UNIQUE_ADDR.hex(" "))
  window._cb_master.setCurrentIndex(1)        # secondary
  window._spin_custom_cmd.setValue(13)
  window._le_custom_data.setText("01 02")
  window._send_bad_checksum()
  frames = _manual_exchange(window)
  assert [d for d, _ in frames] == ["TX", "RX"]
  tx = frames[0][1].lstrip(b"\xff")
  assert tx[0] == 0x82 and tx[1] == UNIQUE_ADDR[0]          # long, secondary (bit 7 = 0)
  assert tx[6:10] == bytes([13, 2, 1, 2])                   # cmd, byte count, data
  assert tx[-1] != sim.calc_checksum(tx[:-1])


def _cmd0_reply(corrupt=False):
  raw = FakeSlave()._handle(sim.build_short_frame(0, 0))
  if corrupt:
    raw = raw[:-1] + bytes([raw[-1] ^ 0xFF])
  p = sim.parse_response(raw)
  p.update(_command=0, _label="Cmd0", _latency_ms=10.0,
           _decoded=sim.decode_response(0, p["payload"]))
  return p


def test_cmd0_reply_with_bad_checksum_does_not_set_unique_id(app, window):
  window._on_response(_cmd0_reply(corrupt=True))
  assert window._unique_id is None and window._le_unique_id.text() == ""
  window._on_response(_cmd0_reply())
  assert window._unique_id == UNIQUE_ADDR


def test_reply_for_other_command_is_flagged(app, window):
  p = _cmd0_reply()
  p["_command"] = 1
  window._on_response(p)
  assert "request was Cmd1" in window._log.toPlainText()


def _stopped_worker_window(window):
  window._worker.stop()
  slave = FakeSlave()
  slave.is_open = True
  window._worker._port = slave
  window._connected = True
  window._cb_addr_mode.setCurrentIndex(1)


def test_long_mode_without_unique_id_is_refused(app, window):
  _stopped_worker_window(window)
  window._send_command(1, b"", "Cmd1")
  assert window._worker._queue.empty()
  assert "unique ID" in window._log.toPlainText()


def test_invalid_unique_id_text_is_refused(app, window):
  _stopped_worker_window(window)
  window._unique_id = UNIQUE_ADDR
  window._le_unique_id.setText("12 34")
  window._send_command(1, b"", "Cmd1")
  assert window._worker._queue.empty()


def test_cmd6_button_asks_for_address_and_loop_mode(app, window, monkeypatch):
  from PyQt5.QtWidgets import QInputDialog, QPushButton
  monkeypatch.setattr(QInputDialog, "getInt", staticmethod(lambda *a, **k: (5, True)))
  monkeypatch.setattr(QInputDialog, "getItem", staticmethod(lambda *a, **k: (a[3][0], True)))
  window._worker.stop()
  slave = FakeSlave()
  slave.is_open = True
  window._worker._port = slave
  window._connected = True
  btn = next(b for b in window._grp_commands.findChildren(QPushButton)
             if b.text().startswith("Cmd6 "))
  btn.click()
  item = window._worker._queue.get_nowait()
  assert (item[1], item[2]) == (6, bytes([5, 1]))


def test_successful_cmd6_reply_updates_poll_address(app, window):
  raw = FakeSlave()._handle(sim.build_long_frame(UNIQUE_ADDR, 6, bytes([5, 1])))
  p = sim.parse_response(raw)
  p.update(_command=6, _label="Cmd6", _latency_ms=10.0,
           _decoded=sim.decode_response(6, p["payload"]))
  window._on_response(p)
  assert window._spin_addr.value() == 5


def test_saved_log_has_status_lines_of_manual_replies(app, window):
  window._on_response(_cmd0_reply())
  saved = "\n".join(window._session_log)
  assert "  └─ CMD=0" in saved and "     Status: " in saved


def test_saved_log_has_status_and_data_lines_of_scenario_steps(app, window):
  name = next(n for n in SCENARIOS if n.startswith("10 - "))
  _run_in_gui(app, window, name, FakeSlave())
  saved = "\n".join(window._session_log)
  assert "     Status: " in saved and "     Data: " in saved


@pytest.mark.parametrize("timestamps", [False, True])
def test_saved_frame_headers_follow_timestamps_checkbox_and_parse(app, window, tmp_path,
                                                                 timestamps):
  pytest.importorskip("docx")
  sys.path.insert(0, os.path.join(os.path.dirname(HERE), "docs"))
  import make_hart_test_report as report
  window._chk_timestamps.setChecked(timestamps)
  name = next(n for n in SCENARIOS if n.startswith("10 - "))
  window._log_info("Connected to COM9")
  window._run_all_title = "RUN SELECTED"
  _run_in_gui(app, window, name, FakeSlave())
  headers = [l.split("\n")[0] for l in window._session_log if "──▶ TX" in l or "◀── RX" in l]
  assert headers
  # Same as on screen: "[HH:MM:SS.mmm] ──▶ TX ..." only with Timestamps ticked
  stamped = re.compile(r"^\[\d\d:\d\d:\d\d\.\d{3}\] (──▶ TX|◀── RX)")
  plain = re.compile(r"^(──▶ TX|◀── RX)[^\[\]]*$")
  assert all((stamped if timestamps else plain).match(l) for l in headers), headers[:2]
  path = tmp_path / "log.txt"
  path.write_text("\n".join(window._session_log), encoding="utf-8")
  res = report.parse_log(str(path))
  scns = res[0] if isinstance(res, tuple) else res
  steps = scns[0]["steps"]
  assert len(steps) == len(SCENARIOS[name]["steps"]) and all(st["tx"] for st in steps)


def test_annotation_of_a_frame_with_expansion_bytes(window):
  frame = sim.build_long_frame(bytes(5), 0, b"\x01", 2, expansion=b"\xaa\xbb")
  _, names = window._get_aligned_annotations(frame, "TX")
  assert names.split() == ["PRE", "PRE", "DLM", "A0", "A1", "A2", "A3", "A4", "E0", "E1",
                           "CMD", "CNT", "D0", "CS"]


@pytest.mark.parametrize("lead, names", [
  (b"\xf0\x3f\xcf\xff", "?? ?? ?? PRE"),
  (b"\xff\xff\xff\x07\xff\xff", "PRE PRE PRE ?? PRE PRE"),
  (bytes(5), "?? ?? ?? ?? ??"),
], ids=lambda value: value.hex() if isinstance(value, bytes) else "")
def test_annotation_of_a_request_behind_other_bytes(window, lead, names):
  frame = lead + sim.build_short_frame(0, 0, preamble_count=0)
  _, line = window._get_aligned_annotations(frame, "TX")
  assert line.split() == names.split() + "DLM ADR CMD CNT CS".split()


def test_stray_bytes_of_a_manual_reply_are_named_in_the_log(app, window):
  slave = FakeSlave(stray=b"\x7e")
  slave.is_open = True
  window._worker._port, window._connected = slave, True
  window._worker._process((0, 0, b"", False, None, "Cmd0"))
  app.processEvents()
  assert "Stray bytes received after the request: 7e." in "\n".join(window._session_log)


def test_hint_for_a_missing_answer_is_shown_also_with_stray_bytes(app, window):
  name = next(n for n in SCENARIOS if n.startswith("10 - "))
  _run_in_gui(app, window, name, FakeSlave(poll_addr=7, stray=b"\x7e"))
  assert "check: baud/parity" in window._scenario_hints.toPlainText()


def test_scenario_log_is_not_shaded_like_the_live_frame_before_it(app, window):
  def shade(block):
    return block.blockFormat().background()
  window._on_frame_logged("TX", "DEV LIVE Cmd3 #1", sim.build_short_frame(0, 3), 0.0)
  log = window._log.document()
  assert shade(log.lastBlock().previous()).color().name() == sim.LOG_AUTO_BAND_BG
  first = log.blockCount()
  _run_in_gui(app, window, next(n for n in SCENARIOS if n.startswith("10 - ")), FakeSlave())
  lines = [log.findBlockByNumber(i) for i in range(first, log.blockCount())]
  assert len(lines) > 50
  assert [b.text() for b in lines if shade(b).style() != sim.Qt.NoBrush] == []


def test_frame_log_is_bounded_by_qt_block_limit(app, window):
  assert window._log.document().maximumBlockCount() >= 10000


def test_frame_log_does_not_jump_to_bottom_while_scrolled_up(app, window):
  window.show()
  for i in range(300):
    window._append_log(f"line {i}")
  app.processEvents()
  sb = window._log.verticalScrollBar()
  assert sb.maximum() > 0
  sb.setValue(0)                          # operator scrolled up to read
  for i in range(20):
    window._append_log(f"more {i}")
  app.processEvents()
  assert sb.value() == 0
  sb.setValue(sb.maximum())               # back at the bottom: follow new lines
  window._append_log("tail")
  app.processEvents()
  assert sb.value() == sb.maximum()


def _fake_ports(monkeypatch, names):
  from types import SimpleNamespace
  monkeypatch.setattr(sim.serial.tools.list_ports, "comports",
                      lambda: [SimpleNamespace(device=n) for n in names])


def test_port_list_not_rebuilt_when_unchanged(app, window, monkeypatch):
  _fake_ports(monkeypatch, ["COM3", "COM7"])
  window._refresh_ports()
  window._cb_port.setCurrentText("COM7")
  changes = []
  window._cb_port.currentIndexChanged.connect(changes.append)
  window._refresh_ports()
  assert changes == [] and window._cb_port.currentText() == "COM7"


def test_port_list_not_rebuilt_while_dropdown_is_open(app, window, monkeypatch):
  _fake_ports(monkeypatch, ["COM3"])
  window._refresh_ports()
  view = window._cb_port.view()
  monkeypatch.setattr(view, "isVisible", lambda: True)
  _fake_ports(monkeypatch, ["COM3", "COM9"])
  window._refresh_ports()
  assert window._cb_port.count() == 1


def test_timing_rows_sorted_numerically_and_slow_replies_flagged(app, window):
  from PyQt5.QtGui import QColor
  from PyQt5.QtWidgets import QLabel
  for cmd, lat in [(11, 50.0), (2, 60.0), (1, 300.0)]:
    p = _cmd0_reply()
    p.update(cmd=cmd, _command=cmd, _latency_ms=lat, _decoded=None)
    window._on_response(p)
  t = window._timing_table
  assert [t.item(r, 0).text() for r in range(t.rowCount())] == ["CMD 1", "CMD 2", "CMD 11"]
  orange = QColor("#ff9800")
  assert t.item(0, 3).foreground().color() == orange          # 300 ms > STO
  assert t.item(1, 3).foreground().color() != orange
  texts = [l.text() for l in window.findChildren(QLabel)]
  assert any("28 character times" in s and "257 ms" in s for s in texts)


def test_custom_frame_preview_follows_address_mode_master_and_preambles(app, window):
  window._spin_custom_cmd.setValue(1)
  window._cb_addr_mode.setCurrentIndex(1)
  window._le_unique_id.setText(UNIQUE_ADDR.hex(" "))
  window._cb_master.setCurrentIndex(1)
  window._spin_preambles.setValue(7)
  expected = sim.build_long_frame(UNIQUE_ADDR, 1, b"", 7, "secondary")
  assert window._lbl_frame_preview.text() == "Frame:  " + expected.hex(" ").upper()


def test_custom_frame_refuses_more_than_255_data_bytes(app, window):
  _stopped_worker_window(window)
  window._cb_addr_mode.setCurrentIndex(0)
  window._le_custom_data.setText("00 " * 256)
  window._send_custom()
  assert window._worker._queue.empty()
  assert "255" in window._lbl_frame_preview.text()


def test_window_fits_a_small_laptop_screen(app, window):
  assert window.minimumWidth() <= 1024 and window.minimumHeight() <= 640
  assert window.minimumSizeHint().height() <= 720       # left panel scrolls
  timing, scenarios = window._tabs.widget(5), window._tabs.widget(1)
  assert window._tabs.tabText(5).startswith("Timing")
  assert timing.minimumSizeHint().width() <= scenarios.minimumSizeHint().width()


def test_finished_scenario_keeps_its_step_results_when_shown_again(app, window, monkeypatch):
  monkeypatch.setattr(sim.HartMasterSim, "RUN_ALL_GAP_MS", 0)
  first, second = (next(n for n in SCENARIOS if n.startswith(p + " - ")) for p in ("10", "11"))
  slave = FakeSlave()
  slave.is_open = True
  window._worker._port = slave
  window._connected = True
  window._set_all_scenarios_checked(False)
  for n in (first, second):
    window._scn_list.item(window._scn_rows[n], 0).setCheckState(sim.Qt.Checked)
  window._run_selected_scenarios()
  _wait_run_finished(app, window)
  window._show_scenario(first)                 # what clicking its row does
  n = len(SCENARIOS[first]["steps"])
  assert all(window._scenario_table.item(i, 2).text().startswith("✓") for i in range(n))
  assert all(window._scenario_table.item(i, 3).text().endswith("ms") for i in range(n))
  assert window._lbl_scenario_summary.text().startswith("Done: %d/%d OK" % (n, n))


@pytest.fixture
def new_window(app, monkeypatch, tmp_path):
  """new_window(width, height) -> the program, started on a screen of this size, with its
  Scenarios tab shown."""
  from types import SimpleNamespace
  from PyQt5.QtCore import QRect
  if "Courier New" not in QFontDatabase().families():
    pytest.skip("no Courier New on this PC: the widths would be others")
  monkeypatch.setattr(sim.HartMasterSim, "SETTINGS_PATH", str(tmp_path / "settings.json"))
  windows = []

  def make(width, height):
    screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, width, height))
    monkeypatch.setattr(sim.QApplication, "primaryScreen", staticmethod(lambda: screen))
    w = sim.HartMasterSim()
    windows.append(w)
    w.show()
    w._tabs.setCurrentIndex(1)
    app.processEvents()
    return w
  yield make
  for w in windows:
    w._worker.stop()
    w.close()


def test_scenario_names_are_not_cut_off(app, new_window):
  w = new_window(1920, 1040)
  table = w._scn_list
  name = next(iter(SCENARIOS))
  for result in ("", "⏳ running", "✓ PASS", "✗ FAIL", "ABORTED", "SKIPPED"):
    w._set_scn_result(name, result, "260/260", "#94a3b8")
    app.processEvents()
    assert table.columnWidth(0) >= table.sizeHintForColumn(0), result


def test_manual_scenarios_are_marked_as_skipped_without_repeating_their_name(app, window,
                                                                             monkeypatch):
  monkeypatch.setattr(sim.HartMasterSim, "RUN_ALL_GAP_MS", 0)
  rows = _run_all_in_gui(app, window, FakeSlave())
  skipped = {n for n, result in rows.items() if result == "SKIPPED"}
  assert skipped == {n for n in SCENARIOS if SCENARIOS[n].get("manual_only")}
  assert all("manual)" in n for n in skipped)


def test_steps_stay_readable_next_to_the_scenarios_on_a_small_screen(new_window):
  w = new_window(1366, 728)
  assert w.width() == 1366
  assert w._scenario_table.width() >= 450
  assert w._scn_list.width() >= 450


def _too_short(window, app):
  """Shown window, then made too short for the left panel."""
  window.show()
  app.processEvents()
  window.resize(1200, 600)
  app.processEvents()
  bar = window._left_scroll.verticalScrollBar()
  assert bar.maximum() > 0                      # precondition: panel scrolls
  return bar


def test_window_grows_to_show_whole_left_panel(window, app):
  bar = _too_short(window, app)
  window._fit_left_panel(avail_height=5000)
  app.processEvents()
  assert bar.maximum() == 0


def test_left_panel_fit_stops_at_screen_height(window, app):
  bar = _too_short(window, app)
  window._fit_left_panel(avail_height=650)
  app.processEvents()
  assert window.frameGeometry().height() <= 650
  assert bar.maximum() > 0                      # still scrolls on a small screen


def test_report_ignores_manual_frames_outside_scenarios(app, window, tmp_path):
  pytest.importorskip("docx")
  sys.path.insert(0, os.path.join(os.path.dirname(HERE), "docs"))
  import make_hart_test_report as report
  manual = sim.build_short_frame(0, 123, b"", 5)      # a command no scenario 10 step sends
  window._log_info("Connected to COM9")
  window._log_frame("TX", "Cmd123 - manual, before the run", manual, 0)
  name = next(n for n in SCENARIOS if n.startswith("10 - "))
  window._run_all_title = "RUN SELECTED"
  _run_in_gui(app, window, name, FakeSlave())
  window._log_frame("TX", "Cmd123 - manual, after the run", manual, 0)
  path = tmp_path / "log.txt"
  path.write_text("\n".join(window._session_log), encoding="utf-8")
  res = report.parse_log(str(path))
  scns = res[0] if isinstance(res, tuple) else res
  steps = scns[0]["steps"]
  assert len(steps) == len(SCENARIOS[name]["steps"])
  assert all(st["tx"] not in (manual, manual.lstrip(b"\xff")) for st in steps)


def test_save_log_dialog_opens_in_logs_folder(app, window, tmp_path, monkeypatch):
  logs = tmp_path / "logs"                      # does not exist yet
  monkeypatch.setattr(sim, "LOG_DIR", str(logs))
  seen = {}
  def fake_dialog(parent, caption, path, filters):
    seen["path"] = path
    return "", ""                                # operator cancels
  monkeypatch.setattr(sim.QFileDialog, "getSaveFileName", fake_dialog)
  window._save_log()
  assert os.path.dirname(seen["path"]) == str(logs)
  assert os.path.basename(seen["path"]).startswith("hart_log_")
  assert logs.is_dir()


def test_left_panel_squeezes_button_gaps_before_scrolling(window, app):
  """A window up to 39 px (13 button gaps x 3 px) too short for the left panel
  closes the gaps between the command buttons, as v1.1.x did, instead of scrolling."""
  window.show()
  for _ in range(2):                # the status bar gets its final height in the second pass
    app.processEvents()
  scroll = window._left_scroll
  natural = scroll.widget().layout().minimumSize().height()
  chrome = window.height() - scroll.viewport().height()
  window.resize(window.width(), natural - 30 + chrome)
  app.processEvents()
  assert scroll.viewport().height() == natural - 30         # precondition
  assert scroll.verticalScrollBar().maximum() == 0
  grp = window._grp_commands
  buttons = sorted((b for b in grp.findChildren(sim.QPushButton)), key=lambda b: b.y())
  assert all(b.height() == 22 for b in buttons)               # buttons keep their height
  assert buttons[-1].geometry().bottom() < grp.height()       # nothing cut off


def test_left_panel_gets_its_preferred_width(window, app):
  window.resize(3000, 860)          # the tabs need more width in the font of other PCs
  window.show()
  app.processEvents()
  window._fit_left_panel(avail_height=5000)       # no vertical scroll bar taking width
  app.processEvents()
  assert window._left_scroll.verticalScrollBar().maximum() == 0
  left = window._left_scroll.widget()
  assert left.width() == min(left.sizeHint().width(), left.maximumWidth())
