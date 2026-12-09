"""Offline tests for the HART master simulator (no serial port, no GUI window).

- protocol helpers: frame builders, parse_response, decode_cmd0, packed ASCII
- evaluate_step: the single pass/fail decision used by ScenarioRunner
- every scenario runs against FakeSlave (a model of the BUOS HART 7 device);
  the configuration/NV scenarios must pass completely, and must FAIL against a
  FakeSlave with the defect each scenario is meant to detect.

Run:  python -m pytest -q tests
"""
import os
import sys
import time

import pytest

_REAL_SLEEP = time.sleep          # the offline tests patch time.sleep away

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import hart_master_simulator as sim  # noqa: E402
from lib.hart_codec import encode_packed_ascii, decode_packed_ascii  # noqa: E402
from lib.scenarios import SCENARIOS  # noqa: E402
from fake_slave import FakeSlave, UNIQUE_ADDR  # noqa: E402

_REAL_TX_TIME = sim.frame_tx_time_s

# The QApplication is created in conftest.py


_REAL_RUNNER_SLEEP = sim.ScenarioRunner.__dict__.get("_sleep")


@pytest.fixture(autouse=True)
def no_delays(monkeypatch):
  monkeypatch.setattr(sim.time, "sleep", lambda s: None)
  monkeypatch.setattr(sim.ScenarioRunner, "_sleep", lambda self, s: None, raising=False)
  monkeypatch.setattr(sim, "frame_tx_time_s", lambda frame: 0.0)
  monkeypatch.setattr(sim.ScenarioRunner, "RESPONSE_TIMEOUT_S", 0.005)


def scenario(prefix):
  names = [n for n in SCENARIOS if n.startswith(prefix + " - ")]
  assert len(names) == 1, prefix
  return names[0]


def run_scenario(name, slave, poll_addr=0, on_manual=None):
  """Run a scenario synchronously; returns (ok, fail, [(idx, label, ok, reason)])."""
  steps = SCENARIOS[name]["steps"]
  runner = sim.ScenarioRunner(port=slave, steps=list(steps), unique_id=None, poll_addr=poll_addr)
  results, done = [], []
  runner.step_result.connect(lambda i, ok, r: results.append((i, steps[i]["label"], ok, r)))
  runner.step_error.connect(lambda i, lbl, msg: results.append((i, lbl, False, "IO error: " + msg)))
  runner.scenario_done.connect(lambda ok, fail: done.append((ok, fail)))

  def manual(idx, text):
    if on_manual:
      on_manual(slave)
    runner.confirm_manual(True)
  runner.manual_prompt.connect(manual)
  runner.run()
  assert done, "scenario_done not emitted"
  return done[0][0], done[0][1], results


def failures(results):
  return [(i, lbl, r) for i, lbl, ok, r in results if not ok]


# ---------------------------------------------------------------------------
# Protocol helpers
# ---------------------------------------------------------------------------

def test_short_frame_master_bit_in_address_not_delimiter():
  p = sim.build_short_frame(5, 0, b"", 5, "primary")
  s = sim.build_short_frame(5, 0, b"", 5, "secondary")
  assert p[5] == 0x02 and s[5] == 0x02          # STX for both masters
  assert p[6] == 0x80 | 5 and s[6] == 5         # bit 7 = primary
  assert p[-1] == sim.calc_checksum(p[5:-1])


def test_long_frame_uses_6_lsbs_and_never_sets_burst_bit():
  f = sim.build_long_frame(bytes([0xE7, 0x8B, 1, 2, 3]), 0, b"", 5, "secondary")
  assert f[5] == 0x82
  assert f[6] == 0x27                           # 0xE7 & 0x3F, secondary, burst bit 0
  f = sim.build_long_frame(bytes([0x27, 0x8B, 1, 2, 3]), 0, b"", 5, "primary")
  assert f[6] == 0xA7


def test_decode_cmd0_hart7_fields_and_long_address():
  payload = FakeSlave()._c0_data()
  d = sim.decode_cmd0(payload)
  assert d["_unique_id"] == UNIQUE_ADDR == bytes([0x27, 0x8B, 0x01, 0x23, 0x45])
  assert d["Expanded Device Type"] == "0xE78B"
  assert d["Manufacturer ID"].startswith("0x61F6")
  assert d["Last Device Variable code"] == 3 and d["Device Profile"] == 1


def test_parse_response_reads_master_and_burst_bits_from_address():
  out = bytes([0x06, 0x80 | 0x40 | 3, 1, 2, 0, 0])
  raw = bytes([0xFF] * 5) + out + bytes([sim.calc_checksum(out)])
  p = sim.parse_response(raw)
  assert p["is_ack"] and p["is_primary"] and p["is_burst"] and p["cs_ok"]
  assert (p["address"][0] & 0x3F) == 3


def test_parse_response_skips_echo_of_own_request():
  req = sim.build_short_frame(0, 1, b"", 5, "primary")
  out = bytes([0x06, 0x80, 1, 2, 0, 0])
  raw = req + bytes([0xFF] * 5) + out + bytes([sim.calc_checksum(out)])
  p = sim.parse_response(raw)
  assert p["is_ack"] and p["cmd"] == 1 and p["cs_ok"]


def test_comm_error_bits():
  out = bytes([0x06, 0x80, 1, 2, 0x80 | 0x10 | 0x08, 0])
  p = sim.parse_response(bytes([0xFF] * 5) + out + bytes([sim.calc_checksum(out)]))
  assert p["comm_error"]
  assert "Framing error" in p["status_text"] and "Longitudinal parity error" in p["status_text"]


def test_packed_ascii_matches_hart_rule():
  assert encode_packed_ascii("TAG1", 6).hex() == "5011f1820820"
  assert decode_packed_ascii(bytes.fromhex("5011f1820820")) == "TAG1    "
  assert sim._encode_packed_ascii("TAG1") == encode_packed_ascii("TAG1", 6)


# ---------------------------------------------------------------------------
# evaluate_step
# ---------------------------------------------------------------------------

def _resp(cmd=0, rc=0, st=0, data=b"", addr=0x80, delim=0x06):
  out = bytes([delim, addr, cmd, len(data) + 2, rc, st]) + data
  raw = bytes([0xFF] * 5) + out + bytes([sim.calc_checksum(out)])
  return raw, sim.parse_response(raw)


def ev(step, raw, parsed, saved=None, poll=0):
  return sim.evaluate_step(step, raw, parsed, poll, saved or {})


def test_eval_rc_and_status_checks():
  raw, p = _resp(rc=5, st=0x40)
  assert not ev({"cmd": 0, "expect_rc": 0}, raw, p)[0]
  assert ev({"cmd": 0, "expect_rc": [0, 5]}, raw, p)[0]
  assert ev({"cmd": 0, "expect_status_set": 0x40}, raw, p)[0]
  assert not ev({"cmd": 0, "expect_status_set": 0x20}, raw, p)[0]
  assert not ev({"cmd": 0, "expect_status_clear": 0x40}, raw, p)[0]


def test_eval_rejects_bad_checksum_wrong_cmd_and_wrong_master():
  raw, p = _resp()
  bad = raw[:-1] + bytes([raw[-1] ^ 1])
  assert not ev({"cmd": 0}, bad, sim.parse_response(bad))[0]
  assert not ev({"cmd": 1}, raw, p)[0]
  assert not ev({"cmd": 0, "master": "secondary"}, raw, p)[0]


def test_eval_multidrop_answer_at_wrong_address_fails():
  raw, p = _resp(addr=0x80 | 3)
  ok, reason = ev({"cmd": 0, "_addr": 3}, raw, p, poll=0)
  assert not ok and "answered" in reason
  assert ev({"cmd": 0, "_addr": 3}, b"", None, poll=0)[0]          # silence is right
  assert not ev({"cmd": 0, "_addr": 3, "expect_rc": 0}, b"", None, poll=0)[0]  # strict


def test_eval_payload_and_u16_refs():
  raw, p = _resp(data=bytes(14) + b"\x00\x07")
  saved = {"before": bytes(14) + b"\x00\x05"}
  assert ev({"cmd": 0, "expect_u16": {"offset": 14, "ref": "before", "delta": 2}}, raw, p, saved)[0]
  assert not ev({"cmd": 0, "expect_u16": {"offset": 14, "ref": "before", "delta": 1}}, raw, p, saved)[0]
  assert ev({"cmd": 0, "expect_payload": b"\x00\x07", "payload_slice": [14, 16]}, raw, p)[0]
  assert ev({"cmd": 0, "expect_payload": ("before", 0, 14), "payload_slice": [0, 14]}, raw, p, saved)[0]
  ok, reason = ev({"cmd": 0, "expect_payload": "missing"}, raw, p)
  assert not ok and "missing" in reason


def test_extract_reply_strips_echo_of_request():
  req = sim.build_short_frame(0, 1, b"", 5, "primary")
  raw, _ = _resp(cmd=1)
  assert sim.extract_reply(req + raw, req) == raw                      # exact echo
  assert sim.extract_reply(b"\xff\xff" + req.lstrip(b"\xff") + raw, req) == raw  # fewer preambles
  assert sim.extract_reply(req, req) == b""                             # echo only = silence
  assert sim.extract_reply(b"\xff\xff\xff", req) == b""
  assert sim.extract_reply(raw, req) == raw                             # no echo


def test_parse_response_without_preambles():
  raw, _ = _resp(cmd=1)
  p = sim.parse_response(raw.lstrip(b"\xff"))
  assert p["ok"] and p["cmd"] == 1 and p["cs_ok"]


def test_runner_data_u16_builds_counter_plus_delta():
  slave = FakeSlave()
  slave.ram["ccc"] = 0xFFFF
  steps = [
    {"label": "c0", "cmd": 0, "use_long": False, "expect_rc": 0, "save_as": "c0"},
    {"label": "c38", "cmd": 38, "use_long": True, "expect_rc": 9,
     "data_u16": {"ref": "c0", "offset": 14, "delta": 1}},
  ]
  runner = sim.ScenarioRunner(port=slave, steps=steps, unique_id=None, poll_addr=0)
  sent = []
  runner.step_done.connect(lambda i, lbl, tx, rx, lat: sent.append(tx))
  runner.run()
  c38 = sent[1].lstrip(b"\xff")
  assert c38[8:10] == b"\x00\x00"     # 0xFFFF + 1 wraps to 0x0000 (never matches 0xFFFF)


def test_eval_expect_no_response():
  raw, p = _resp()
  assert ev({"cmd": 0, "expect_no_response": True}, b"", None)[0]
  assert not ev({"cmd": 0, "expect_no_response": True}, raw, p)[0]


# ---------------------------------------------------------------------------
# Scenarios against a conformant device model
# ---------------------------------------------------------------------------

STRICT = ["11", "12", "14", "15", "16", "17", "18", "19", "20"]


@pytest.mark.parametrize("prefix", STRICT)
def test_strict_scenario_passes_on_conformant_device(prefix):
  slave = FakeSlave()
  ok, fail, results = run_scenario(scenario(prefix), slave,
                                   on_manual=lambda s: s.reset(power_cycle=True))
  assert fail == 0, failures(results)
  assert ok == len(SCENARIOS[scenario(prefix)]["steps"])


@pytest.mark.parametrize("prefix", ["11", "12", "18", "19", "20"])
def test_scenario_restores_device_configuration(prefix):
  slave = FakeSlave()
  before = dict(slave.ram)
  run_scenario(scenario(prefix), slave, on_manual=lambda s: s.reset(power_cycle=True))
  after = dict(slave.ram)
  for key in ("poll", "loop", "tag", "desc", "date", "msg", "fan", "long_tag", "tsn", "pre"):
    assert after[key] == before[key], key
  assert after["ccflag"] == 0      # both masters' Config Changed cleared again


@pytest.mark.parametrize("echo", [True, "short"])
@pytest.mark.parametrize("prefix", STRICT)
def test_strict_scenario_passes_through_echoing_modem(prefix, echo):
  # Half-duplex modem echoing our request: silence checks must still work
  slave = FakeSlave(echo=echo)
  ok, fail, results = run_scenario(scenario(prefix), slave,
                                   on_manual=lambda s: s.reset(power_cycle=True))
  assert fail == 0, failures(results)


# ---------------------------------------------------------------------------
# Scenario 17 (Universal Command Conformance, upstream v1.1.x step keys:
# reject_rc, callable expect_rc, check, _save, _data_from)
# ---------------------------------------------------------------------------

def _ual(**kw):
  slave = FakeSlave(**kw)
  ok, fail, results = run_scenario(scenario("17"), slave)
  return slave, fail, results


def test_ual_write_protected_device_rc7_checks_pass_and_is_restored():
  slave = FakeSlave(write_protect=True)
  before = dict(slave.ram)
  ok, fail, results = run_scenario(scenario("17"), slave)
  failed = [lbl for i, lbl, r in failures(results)]
  # Known scenario limitation: setup cannot write the test tag / long tag /
  # polling address on a write-protected device, so Cmd11/21 (tag search) and
  # the short poll at the new address correctly get no answer.
  assert failed == ["[3.1 UAL000] Cmd11", "[3.1 UAL000] Cmd21",
                    "[3.3 UAL003] Cmd0 short @ new addr 1",
                    "[3.4 UAL004] Cmd11 - matching tag (long)",
                    "[3.15 UAL015] Cmd21 - matching long tag"], failed
  assert all(ok for i, lbl, ok, r in results if lbl.startswith("[3.9 UAL009]"))
  for key in ("poll", "tag", "desc", "date", "msg", "fan", "long_tag"):
    assert slave.ram[key] == before[key], key


def test_ual_restores_device_configuration():
  slave = FakeSlave()
  before = dict(slave.ram)
  run_scenario(scenario("17"), slave)
  for key in ("poll", "loop", "tag", "desc", "date", "msg", "fan", "long_tag"):
    assert slave.ram[key] == before[key], key


def test_ual_write_protect_off_is_reported_as_info():
  _, fail, results = _ual()
  assert fail == 0
  infos = [r for i, lbl, ok, r in results if ok and sim.INFO_SEP in r]
  assert any("RC 7 behaviour NOT tested" in r for r in infos), infos


@pytest.mark.parametrize("kw, step", [
  ({"faults": {"missing_cmd48"}}, "[3.1 UAL000] Cmd48"),
  ({"write_protect": True, "faults": {"wp_not_enforced"}}, "[3.9 UAL009] Cmd17 write attempt"),
  ({"faults": {"cmd9_no_timestamp_pad"}}, "[3.11 UAL011] Cmd9 - slots 0..3"),
])
def test_ual_detects_fault(kw, step):
  _, fail, results = _ual(**kw)
  assert step in [lbl for i, lbl, r in failures(results)], failures(results)


def test_ual_cmd9_rc14_warning_accepted_but_errors_fail():
  # RC 14 (Dynamic Variables Returned for Device Variables) is a warning with
  # full data (older BUOS firmware answered Cmd9 for codes 0-3 with it)
  step = next(st for st in SCENARIOS[scenario("17")]["steps"]
              if st["label"].startswith("[3.11 UAL011] Cmd9 - slots"))
  rc, data = FakeSlave()._command(9, bytes([0, 1, 2, 3]), 0x80)
  raw, parsed = _resp(cmd=9, rc=14, data=data)
  assert sim.evaluate_step(step, raw, parsed, 0, {})[0]
  raw, parsed = _resp(cmd=9, rc=2)            # an error code must still fail
  assert not sim.evaluate_step(step, raw, parsed, 0, {})[0]


def test_ual_missing_saved_value_fails_the_data_from_step():
  # Cmd7 (poll addr) read fails -> every step sending _data_from="poll" must fail,
  # not send stale/empty data
  slave = FakeSlave()
  steps = [st for st in SCENARIOS[scenario("17")]["steps"]
           if not st["label"].startswith("[Setup] Cmd7")]
  runner = sim.ScenarioRunner(port=slave, steps=steps, unique_id=None, poll_addr=0)
  res = []
  runner.step_result.connect(lambda i, ok, r: res.append((steps[i], ok, r)))
  runner.run()
  dep = [(ok, r) for st, ok, r in res if st.get("_data_from") == "poll"]
  assert dep and all(not ok and "no saved value 'poll'" in r for ok, r in dep), dep


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_every_scenario_runs_without_io_errors(name):
  ok, fail, results = run_scenario(name, FakeSlave(),
                                   on_manual=lambda s: s.reset(power_cycle=True))
  assert ok + fail == len(SCENARIOS[name]["steps"])
  assert not [r for r in results if r[3].startswith("IO error")]


def test_power_cycle_scenarios_never_send_cmd42():
  # HCF_TEST-003 rev 5.1 / HCF_TEST-004 rev 7.0 replaced Device Reset (Cmd42)
  # with CyclePower: no scenario may restart the device with Cmd42
  for name, sc in SCENARIOS.items():
    assert not [st for st in sc["steps"] if st.get("cmd") == 42], name
  for prefix in ("15", "18", "19"):
    sc = SCENARIOS[scenario(prefix)]
    assert sc.get("manual_only"), prefix
    slave = FakeSlave()
    run_scenario(scenario(prefix), slave, on_manual=lambda s: s.reset(power_cycle=True))
    assert slave.resets == 1, prefix   # exactly the operator's power cycle


# ---------------------------------------------------------------------------
# Scenarios must detect the defects they target
# ---------------------------------------------------------------------------

DETECTS = [
  ("18", "no_persistence"),
  ("18", "shared_config_flag"),
  ("18", "c38_clears_both"),
  ("18", "no_cold_start"),
  ("19", "no_c6_persistence"),
  ("19", "no_persistence"),
  ("12", "shared_config_flag"),
  ("12", "c38_clears_both"),
  ("12", "c38_no_counter_check"),
  ("15", "shared_cold_start"),
  ("15", "no_cold_start"),
  ("14", "broadcast_any_cmd"),
  ("11", "counter_on_rc5"),
  ("3", "wrong_master_bit"),
  ("12", "wrong_master_bit"),
  ("20", "c33_always_4_slots"),
  ("20", "c33_no_rc5"),
  ("20", "c54_short"),
  ("20", "c50_unmapped"),
  ("20", "c44_any_unit"),
  ("20", "c49_no_rc5"),
  ("20", "c40_accepted"),
]


@pytest.mark.parametrize("prefix,fault", DETECTS)
def test_scenario_detects_defect(prefix, fault):
  slave = FakeSlave(faults={fault})
  ok, fail, results = run_scenario(scenario(prefix), slave,
                                   on_manual=lambda s: s.reset(power_cycle=True))
  assert fail > 0, f"scenario {prefix} did not detect '{fault}'"


# ---------------------------------------------------------------------------
# Serial port shared by the worker and the scenario runner
# ---------------------------------------------------------------------------

class LockCheckingSlave(FakeSlave):
  """Records whether the shared I/O lock was held for every write."""
  def __init__(self, lock, **kw):
    super().__init__(**kw)
    self.lock, self.locked_on_write = lock, []

  def write(self, frame):
    self.locked_on_write.append(self.lock.locked())
    return super().write(frame)


def test_runner_exchanges_hold_the_shared_io_lock():
  import threading
  lock = threading.Lock()
  slave = LockCheckingSlave(lock)
  steps = list(SCENARIOS[scenario("10")]["steps"])
  runner = sim.ScenarioRunner(port=slave, steps=steps, unique_id=None, poll_addr=0,
                              io_lock=lock)
  runner.run()
  assert slave.locked_on_write and all(slave.locked_on_write)


def test_worker_exchange_holds_the_shared_io_lock():
  worker = sim.HartWorker()
  slave = LockCheckingSlave(worker.io_lock)
  slave.is_open = True
  worker._port, worker._preambles, worker._master_type, worker._timeout = slave, 5, "primary", 0.01
  worker._process((0, 0, b"", False, None, "Cmd0"))
  assert slave.locked_on_write == [True]


# ---------------------------------------------------------------------------
# Abort
# ---------------------------------------------------------------------------

def test_runner_sleep_returns_at_once_after_abort():
  import time as _t
  runner = sim.ScenarioRunner(port=FakeSlave(), steps=[], unique_id=None, poll_addr=0)
  runner.abort()
  t0 = _t.perf_counter()
  _REAL_RUNNER_SLEEP(runner, 5.0)
  assert _t.perf_counter() - t0 < 0.5


def test_exchange_stops_waiting_when_stop_event_is_set():
  import threading
  import time as _t
  silent = FakeSlave(poll_addr=7)               # never answers address 0
  stop = threading.Event()
  stop.set()
  t0 = _t.perf_counter()
  reply, _lat, _raw = sim.hart_exchange(silent, sim.build_short_frame(0, 0), 5.0, stop_evt=stop)
  assert reply == b"" and _t.perf_counter() - t0 < 0.5


# ---------------------------------------------------------------------------
# Restore steps run even after ABORT / operator Cancel
# ---------------------------------------------------------------------------

RESTORE_FIRST = {
  "11": "Cmd17 - restore message",
  "17": "[Restore] Cmd6 - original polling address",
  "18": "Cmd17 - restore message",
  "19": "Cmd6 - restore original loop configuration",
  "20": "[Restore] Cmd49 - original transducer S/N",
}


@pytest.mark.parametrize("prefix", sorted(RESTORE_FIRST))
def test_scenario_teardown_is_marked_restore(prefix):
  steps = SCENARIOS[scenario(prefix)]["steps"]
  first = next(i for i, st in enumerate(steps) if st["label"] == RESTORE_FIRST[prefix])
  assert all(st.get("restore") for st in steps[first:])
  assert not any(st.get("restore") for st in steps[:first])


def _run_with_abort(prefix, slave, abort_after_label=None, cancel_manual=False, hard=False):
  steps = list(SCENARIOS[scenario(prefix)]["steps"])
  runner = sim.ScenarioRunner(port=slave, steps=steps, unique_id=None, poll_addr=0)
  ran = []

  def on_result(i, ok, reason):
    ran.append(steps[i]["label"])
    if steps[i]["label"] == abort_after_label:
      runner.abort(restore=not hard)
  runner.step_result.connect(on_result)
  runner.manual_prompt.connect(lambda i, t: runner.confirm_manual(not cancel_manual))
  runner.run()
  return steps, ran


def test_abort_skips_remaining_tests_but_runs_restore_steps():
  slave = FakeSlave()
  original = dict(slave.ram)
  steps, ran = _run_with_abort("11", slave, abort_after_label="Cmd19 - write final assembly number")
  assert "Cmd12 - read back message" not in ran                 # test steps skipped
  assert ran[-1] == steps[-1]["label"]                           # teardown ran to the end
  assert (slave.ram["msg"], slave.ram["fan"]) == (original["msg"], original["fan"])


def test_hard_abort_runs_nothing_more():
  slave = FakeSlave()
  _steps, ran = _run_with_abort("11", slave, abort_after_label="Cmd19 - write final assembly number",
                                hard=True)
  assert ran[-1] == "Cmd19 - write final assembly number"


def test_operator_cancel_at_power_cycle_still_restores_polling_address():
  slave = FakeSlave()
  steps, ran = _run_with_abort("19", slave, cancel_manual=True)
  assert slave.ram["poll"] == 0                                  # not stranded at 5
  assert ran[-1] == steps[-1]["label"]


# ---------------------------------------------------------------------------
# Manual (worker) replies
# ---------------------------------------------------------------------------

class CannedPort:
  """Answers every request with the same bytes."""
  is_open = True

  def __init__(self, reply):
    self.reply, self.rx = reply, b""

  @property
  def in_waiting(self):
    return len(self.rx)

  def read(self, n):
    d, self.rx = self.rx[:n], self.rx[n:]
    return d

  def reset_input_buffer(self):
    self.rx = b""

  def flush(self):
    pass

  def write(self, frame):
    self.rx += self.reply
    return len(frame)


def test_worker_decodes_by_reply_command():
  cmd1_reply = FakeSlave()._handle(sim.build_short_frame(0, 1))
  worker = sim.HartWorker()
  worker._port, worker._timeout = CannedPort(cmd1_reply), 0.01
  got = []
  worker.response_ready.connect(got.append)
  worker._process((0, 0, b"", False, None, "Cmd0"))      # request Cmd0, reply Cmd1
  assert got[0]["cmd"] == 1 and "PV unit code" in got[0]["_decoded"]


def test_worker_refuses_long_frame_without_unique_id():
  slave = FakeSlave()
  slave.is_open = True
  worker = sim.HartWorker()
  worker._port, worker._timeout = slave, 0.01
  errors = []
  worker.error_occurred.connect(errors.append)
  worker._process((0, 0, b"", True, None, "Cmd0"))
  assert slave.log == [] and errors


def test_decode_cmd15_device_information():
  raw = FakeSlave()._handle(sim.build_short_frame(0, 15))
  d = sim.decode_response(15, sim.parse_response(raw)["payload"])
  assert "error" not in d
  assert {"PV alarm selection", "PV transfer function", "PV range units",
          "PV upper range value", "PV lower range value", "PV damping",
          "Write protect", "PV analog channel flags"} <= set(d)
  assert d["PV transfer function"].startswith("0 (Linear)")


# ---------------------------------------------------------------------------
# Command-specific response code text (HART spec tables)
# ---------------------------------------------------------------------------

def test_response_code_text_is_command_specific():
  assert sim.response_code_text(9, 14) == "Warning: Dynamic Variables Returned for Device Variables"
  assert sim.response_code_text(18, 9) == "Invalid Date Code Detected"
  assert sim.response_code_text(38, 9) == "Configuration Change Counter Mismatch"
  assert sim.response_code_text(1, 64) == "Command not implemented"      # single meaning
  assert sim.response_code_text(1, 9) == "Response code 9 (undefined for Cmd1)"
  assert sim.response_code_text(130, 5) == "Too few data bytes received"  # device-specific cmd


def test_parse_response_and_evaluate_step_use_command_specific_text():
  raw, p = _resp(cmd=9, rc=14)
  assert p["status_text"] == "Warning: Dynamic Variables Returned for Device Variables"
  ok, reason = ev({"cmd": 9, "expect_rc": 0}, raw, p)
  assert not ok and "Dynamic Variables Returned" in reason


# ---------------------------------------------------------------------------
# Latency = end of our transmission -> first reply byte
# ---------------------------------------------------------------------------

class TimedPort:
  """The reply becomes readable `latency_s` after the request has left the
  wire. native=True: write() blocks until the frame is sent (native UART);
  False: it returns at once (USB adapter buffers the frame)."""
  is_open = True

  def __init__(self, reply, latency_s, native):
    self.reply, self.latency_s, self.native = reply, latency_s, native
    self.t_ready, self.taken = None, False

  def write(self, frame):
    t0 = time.perf_counter()
    on_wire = len(frame) * sim.HART_BITS_PER_CHAR / sim.HART_BAUD
    if self.native:
      _REAL_SLEEP(on_wire)
    self.t_ready = t0 + on_wire + self.latency_s
    return len(frame)

  def flush(self):
    pass

  def reset_input_buffer(self):
    pass

  @property
  def in_waiting(self):
    ready = self.t_ready is not None and time.perf_counter() >= self.t_ready
    return len(self.reply) if ready and not self.taken else 0

  def read(self, n):
    self.taken = True
    return self.reply


@pytest.mark.parametrize("native", [False, True], ids=["usb_adapter", "native_uart"])
def test_latency_measured_from_end_of_transmission(monkeypatch, native):
  monkeypatch.setattr(sim.time, "sleep", _REAL_SLEEP)
  monkeypatch.setattr(sim, "frame_tx_time_s", _REAL_TX_TIME)
  frame = sim.build_short_frame(0, 1)
  reply = FakeSlave()._handle(frame)
  got, latency_ms, _raw = sim.hart_exchange(TimedPort(reply, 0.150, native), frame, 1.0)
  assert got == reply
  assert abs(latency_ms - 150) < 20, latency_ms


def test_long_tag_strips_nul_and_space_padding():
  assert sim.decode_cmd20(b"ABC" + bytes(29))["Long Tag"] == "ABC"
  assert sim.decode_cmd20(b"ABC" + b" " * 29)["Long Tag"] == "ABC"
