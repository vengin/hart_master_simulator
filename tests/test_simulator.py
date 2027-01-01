"""Offline tests for the HART master simulator (no serial port, no GUI window).

- protocol helpers: frame builders, parse_response, decode_cmd0, packed ASCII
- evaluate_step: the single pass/fail decision used by ScenarioRunner
- every scenario runs against FakeSlave (a model of the BUOS HART 7 device);
  the configuration/NV scenarios must pass completely, and must FAIL against a
  FakeSlave with the defect each scenario is meant to detect.

Run:  python -m pytest -q tests
"""
import os
import struct
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import hart_master_simulator as sim  # noqa: E402
from lib.hart_codec import encode_packed_ascii, decode_packed_ascii  # noqa: E402
from lib import scenarios as scn  # noqa: E402
from lib.scenarios import SCENARIOS  # noqa: E402
from fake_slave import (NO_SPEED_SIGNAL, PRIMARY, SECONDARY, FakeSlave, UNIQUE_ADDR,  # noqa: E402
                        VirtualClock)

_REAL_TX_TIME = sim.frame_tx_time_s

# The QApplication is created in conftest.py


_REAL_RUNNER_SLEEP = sim.ScenarioRunner.__dict__.get("_sleep")


@pytest.fixture(autouse=True)
def no_delays(monkeypatch):
  monkeypatch.setattr(sim, "time", VirtualClock())
  monkeypatch.setattr(sim.ScenarioRunner, "_sleep", lambda self, s: None, raising=False)
  monkeypatch.setattr(sim, "frame_tx_time_s", lambda frame: 0.0)


def scenario(prefix):
  names = [n for n in SCENARIOS if n.startswith(prefix + " - ")]
  assert len(names) == 1, prefix
  return names[0]


def operator(slave, text):
  """Does what the prompt of a manual step asks for."""
  if text.startswith("Remove power from the device for at least"):
    slave.reset(power_cycle=True)
  elif text.startswith("Remove power"):
    slave.power_off()
  elif text.startswith("Restore power"):
    slave.power_on()
  elif text.startswith("Change a condition"):
    slave.cond |= NO_SPEED_SIGNAL
  else:
    raise AssertionError("unknown prompt: " + text)


def run_scenario(name, slave, poll_addr=0, on_manual=operator):
  """Run a scenario synchronously; returns (ok, fail, [(idx, label, ok, reason)]).
  on_manual(slave, prompt text) stands in for the operator."""
  steps = SCENARIOS[name]["steps"]
  runner = sim.ScenarioRunner(port=slave, steps=list(steps), unique_id=None, poll_addr=poll_addr)
  results, done, errors = [], [], []
  runner.step_result.connect(lambda i, ok, r: results.append((i, steps[i]["label"], ok, r)))
  runner.step_error.connect(lambda i, lbl, msg: results.append((i, lbl, False, "IO error: " + msg)))
  runner.scenario_done.connect(lambda ok, fail: done.append((ok, fail)))

  def manual(idx, text):
    try:
      on_manual(slave, text)
    except Exception as ex:                # raised in a Qt slot it would end the whole test run
      errors.append(ex)
    runner.confirm_manual(not errors)
  runner.manual_prompt.connect(manual)
  runner.run()
  if errors:
    raise errors[0]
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


def test_frame_builders_delimiter_and_expansion_bytes():
  uid = bytes([0x27, 0x8B, 1, 2, 3])
  f = sim.build_long_frame(uid, 0, b"\x01", 5, "primary", delimiter=0x86, expansion=b"\xaa\xbb")
  body = bytes.fromhex("c6 a7 8b 01 02 03 aa bb 00 01 01")     # bits 6-5 = 2 expansion bytes
  assert f == b"\xff" * 5 + body + bytes([sim.calc_checksum(body)])
  f = sim.build_short_frame(5, 0, b"", 5, "secondary", delimiter=0x0A)
  assert f[5:-1] == bytes.fromhex("0a 05 00 00")
  with pytest.raises(ValueError):
    sim.build_short_frame(0, 0, expansion=bytes(4))              # the count has only 2 bits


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
  raw, p = _resp(st=0x40)
  assert ev({"cmd": 0, "expect_status_set": 0x40}, raw, p)[0]
  assert not ev({"cmd": 0, "expect_status_set": 0x20}, raw, p)[0]
  assert not ev({"cmd": 0, "expect_status_clear": 0x40}, raw, p)[0]


def test_eval_response_code_must_be_0_unless_the_step_says_otherwise():
  step = {"cmd": 1, "use_long": False}
  data = b"\x26" + bytes(4)
  assert ev(step, *_resp(cmd=1, data=data))[0]
  ok, reason = ev(step, *_resp(cmd=1, rc=64))
  assert not ok and reason.startswith("RC 64")
  assert ev(dict(step, expect_rc=64), *_resp(cmd=1, rc=64))[0]
  assert ev(dict(step, reject_rc=[64]), *_resp(cmd=1, rc=8, data=data))[0]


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


def test_eval_expect_comm_error():
  step = {"cmd": 0, "expect_comm_error": 0x88}
  raw, p = _resp(rc=0x88)
  assert ev(step, raw, p)[0]
  assert not ev({"cmd": 0}, raw, p)[0]                    # without the key: still a failure
  raw, p = _resp(rc=0x90)
  ok, reason = ev(step, raw, p)
  assert not ok and "0x90" in reason and "0x88" in reason
  raw, p = _resp(rc=0x88, data=b"\x01")                   # an error reply carries no data
  assert not ev(step, raw, p)[0]
  raw, p = _resp(rc=0)
  assert not ev(step, raw, p)[0]
  ok, reason = ev(step, b"", None)                        # the device must answer
  assert not ok and "0x88" in reason
  raw, p = _resp(rc=0x88, st=0x20)
  assert not ev(dict(step, expect_status_clear=0x20), raw, p)[0]   # status is checked too


def test_eval_expect_preambles():
  raw, p = _resp()                                        # 5 preambles
  assert ev({"cmd": 0, "expect_preambles": 5}, raw, p)[0]
  short = raw[2:]
  ok, reason = ev({"cmd": 0, "expect_preambles": 5}, short, sim.parse_response(short))
  assert not ok and "3 preambles" in reason and "5" in reason


def test_ref_may_be_a_callable_and_missing_values_are_named():
  raw, p = _resp(data=b"\x01\x02")
  saved = {"a": b"\x01\x01"}
  plus_one = lambda s: s["a"][:1] + bytes([s["a"][1] + 1])
  assert ev({"cmd": 0, "expect_payload": plus_one}, raw, p, saved)[0]
  for ref in ("nope", ("nope", 0, 1), lambda s: s["nope"]):
    ok, reason = ev({"cmd": 0, "expect_payload": ref}, raw, p, saved)
    assert not ok and "'nope'" in reason, reason


def test_empty_data_is_shown_as_none_in_the_reason():
  raw, p = _resp(rc=9, data=b"\x01\x23")
  ok, reason = ev({"cmd": 0, "expect_rc": 9, "expect_payload": b""}, raw, p)
  assert not ok and "01 23" in reason and "(none)" in reason


def _run_steps(steps, slave, **kw):
  """Run a plain step list; returns (runner, [(ok, reason)], [request frames])."""
  runner = sim.ScenarioRunner(port=slave, steps=steps, unique_id=None, poll_addr=0, **kw)
  results, sent = [], []
  runner.step_result.connect(lambda i, ok, r: results.append((ok, r)))
  runner.step_done.connect(lambda i, lbl, tx, rx, lat: sent.append(tx))
  runner.run()
  return runner, results, sent


def test_runner_saves_status_and_names_missing_request_data():
  slave = FakeSlave()
  runner, results, sent = _run_steps([
    {"label": "c0", "cmd": 0, "expect_rc": 0, "save_as": "c0", "save_status_as": "st"},
    {"label": "c1", "cmd": 1, "use_long": True, "data_from": lambda s: s["c0"][14:16]},
    {"label": "c1", "cmd": 1, "use_long": True, "data_from": ("gone", 0, 1)},
    {"label": "c1", "cmd": 1, "use_long": True, "data_u16": {"ref": "gone"}},
  ], slave)
  assert runner._saved["st"] == bytes([0, 0x20])                    # RC 0, Cold Start
  assert sent[1].lstrip(b"\xff")[7:9] == b"\x02\x00" and len(sent) == 2
  assert [r for ok, r in results[2:]] == ["no saved value 'gone' to send (the earlier read failed)"] * 2


def test_runner_step_timeout_can_only_shorten(monkeypatch):
  used = []
  monkeypatch.setattr(sim, "hart_exchange",
                      lambda port, frame, timeout, **events: used.append(timeout) or (b"", 0.0, b""))
  steps = [{"label": "a", "cmd": 0}, {"label": "b", "cmd": 0, "timeout": 0.6},
           {"label": "c", "cmd": 0, "timeout": 9.0}]
  _run_steps(steps, FakeSlave(), timeout=2.0)
  assert used == [2.0, 0.6, 2.0]


def test_runner_sends_delimiter_and_expansion_bytes():
  _r, _res, sent = _run_steps([
    {"label": "c0", "cmd": 0},
    {"label": "ack", "cmd": 0, "use_long": True, "delimiter": 0x86, "expansion": b"\x00",
     "data": bytes(2), "expect_no_response": True},
  ], FakeSlave())
  assert sent[1].lstrip(b"\xff")[:1] == b"\xa6"


def test_runner_sends_a_complete_frame_of_the_step():
  without_preambles = lambda saved: b"\xf0\x3f" + sim.build_short_frame(saved["c0"][13], 0, preamble_count=0)
  _r, results, sent = _run_steps([
    {"label": "c0", "cmd": 0, "save_as": "c0"},
    {"label": "bytes", "cmd": 0, "frame": b"\xff\xff\x02\x80\x00\x00\x82"},
    {"label": "long", "cmd": 0, "use_long": True, "frame": sim.build_long_frame(UNIQUE_ADDR, 0)},
    {"label": "made from an answer", "cmd": 0, "frame": without_preambles, "expect_no_response": True},
    {"label": "nothing saved", "cmd": 0, "frame": lambda saved: saved["gone"]},
  ], FakeSlave())
  assert sent[1:] == [b"\xff\xff\x02\x80\x00\x00\x82", sim.build_long_frame(UNIQUE_ADDR, 0),
                      b"\xf0\x3f\x02\x83\x00\x00\x81"]
  assert [ok for ok, r in results[:4]] == [True] * 4, results
  assert results[4] == (False, "no saved value 'gone' to send (the earlier read failed)")


def test_request_start_finds_the_frame_behind_other_bytes():
  one = sim.build_long_frame(UNIQUE_ADDR, 1)
  body = one.lstrip(b"\xff")
  inner = sim.build_long_frame(UNIQUE_ADDR, 3, one)               # the data is a whole request
  for lead in (b"", b"\xff" * 5, b"\xff\xff\xff\x07\xff\xff", bytes(5), _resp(cmd=3)[0] + b"\xff" * 5,
               b"\xf0\x3f\xcf",                     # these three XOR to 0: no frame of type 0
               b"\xfe" * 5):                        # the last four XOR to 0: no ACK with expansion bytes
    assert sim.request_start(lead + body) == len(lead), lead.hex()
  assert sim.request_start(inner) == 5
  burst = sim.build_long_frame(UNIQUE_ADDR, 1, bytes(7), delimiter=0x81)
  assert sim.request_start(_resp(cmd=3)[0] + burst) == len(_resp(cmd=3)[0]) + 5      # no request at all
  # no frame with a correct check byte: the first byte that is no preamble
  assert sim.request_start(_bad_check(one)) == 5
  assert sim.request_start(one[:-3]) == 5
  assert sim.request_start(b"\xff\xff") == 2 and sim.request_start(b"") == 0


def test_extract_reply_strips_echo_of_request():
  req = sim.build_short_frame(0, 1, b"", 5, "primary")
  raw, _ = _resp(cmd=1)
  assert sim.extract_reply(req + raw, req) == raw                      # exact echo
  assert sim.extract_reply(b"\xff\xff" + req.lstrip(b"\xff") + raw, req) == raw  # fewer preambles
  assert sim.extract_reply(req, req) == b""                             # echo only = silence
  assert sim.extract_reply(b"\xff\xff\xff", req) == b""
  assert sim.extract_reply(raw, req) == raw                             # no echo


@pytest.mark.parametrize("lead", [b"\xff" * 5, b"\xf0\x3f\xcf", b"\xff\xff\xff\x07", b"\xfe" * 5,
                                  _resp(cmd=3)[0] + b"\xff" * 5], ids=lambda b: b[:5].hex())
def test_extract_reply_strips_an_echo_that_lost_its_first_bytes(lead):
  # a modem that is still changing direction does not hear the beginning of our own frame
  req = lead + sim.build_short_frame(0, 1, delimiter=0x01 if len(lead) > 5 else 0x02).lstrip(b"\xff")
  raw, _ = _resp(cmd=1)
  for lost in range(len(lead) + 1):
    assert sim.extract_reply(req[lost:] + raw, req) == raw, lost
    assert sim.extract_reply(req[lost:], req) == b"" and sim.stray_bytes(req[lost:], req) == b"", lost


@pytest.mark.parametrize("stray", [b"\x7e", b"\x00\x7e", b"\xff\x7e"], ids=lambda b: b.hex())
def test_extract_reply_drops_stray_bytes_in_front_of_the_answer(stray):
  req = sim.build_short_frame(0, 1)
  raw, _ = _resp(cmd=1)
  for received in (stray + raw, req + stray + raw):                     # the second through an echoing modem
    assert sim.extract_reply(received, req) == raw
    assert sim.stray_bytes(received, req) == stray
  assert sim.stray_bytes(raw, req) == sim.stray_bytes(req + raw, req) == b""


def test_a_stray_byte_or_two_are_no_answer_but_a_damaged_frame_is():
  req = sim.build_short_frame(0, 1)
  for stray in (b"\x7e", b"\x7e\xff", b"\x12\x34", b"\xff\xff\xff"):
    assert sim.extract_reply(stray, req) == b"" and sim.stray_bytes(stray, req) == stray
  damaged = _resp(cmd=1)[0].replace(b"\x06", b"\x4e")                   # no delimiter of an answer
  assert sim.extract_reply(damaged, req) == damaged and sim.stray_bytes(damaged, req) == b""


def test_runner_names_stray_bytes_without_judging_them():
  silent = {"label": "c1", "cmd": 1, "expect_no_response": True}
  info = " | info: Stray bytes received after the request: 7e."
  _r, results, _sent = _run_steps([{"label": "c0", "cmd": 0, "save_as": "c0"}, silent], FakeSlave(stray=b"\x7e"))
  assert results == [(True, "OK (RC 0, status 0x20)" + info), (True, "silent (expected)" + info)]
  _r, results, _sent = _run_steps([{"label": "c0", "cmd": 0}], FakeSlave(poll_addr=7, stray=b"\x7e"))
  assert results == [(False, "no response" + info)]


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
# The device model itself: the exchanges of the HART Test System logs
# (BUOS HART Compliance Summary V2.35-V2.38)
# ---------------------------------------------------------------------------

class Talker:
  """Sends single frames to a FakeSlave; answers = (RC, device status, data) or None."""
  def __init__(self, slave):
    self.slave = slave

  def frame(self, raw):
    self.slave.write(raw)
    p = sim.parse_response(self.slave.read(999))
    if p is None:
      return None
    assert p["cs_ok"] and p["is_ack"], p
    self.preambles = p["preamble_count"]
    return p["st1"], p["st2"], p["payload"]

  def ask(self, cmd, data=b"", master="primary", **kw):
    return self.frame(sim.build_long_frame(self.slave.unique_addr, cmd, data, 5, master, **kw))


def _bad_check(frame):
  return frame[:-1] + bytes([frame[-1] ^ 0xFF])


def test_fake_slave_status_follows_the_command_in_the_same_reply():
  t = Talker(FakeSlave())
  assert t.ask(0)[1] == 0x20                                   # Cold Start, once per master
  assert t.ask(0)[1] == 0 and t.ask(0, master="secondary")[1] == 0x20
  assert t.ask(6, b"\x00\x00") == (0, 0x48, b"\x00\x00")        # UAL003C: Loop Current Fixed
  assert t.ask(6, b"\x01\x01") == (0, 0x40, b"\x01\x01")
  assert t.ask(6, b"\x01") == (0, 0x48, b"\x01\x00")            # UAL003E: 1-byte masters
  assert t.ask(6, b"\x00") == (0, 0x40, b"\x00\x01")
  assert [t.ask(6, d)[0] for d in (b"", b"\x40", b"\x00\x02", b"\x00\x01\xaa")] == [5, 2, 12, 0]


def test_fake_slave_configuration_counter_and_cmd38():
  slave = FakeSlave()
  t = Talker(slave)
  t.ask(0), t.ask(0, master="secondary")
  same = {6: bytes([0, 1]), 17: slave.ram["msg"], 19: slave.ram["fan"], 22: slave.ram["long_tag"],
          18: slave.ram["tag"] + slave.ram["desc"] + slave.ram["date"], 49: slave.ram["tsn"],
          59: bytes([slave.ram["pre"]])}
  for cmd, data in same.items():                               # UAL038A: no change, no count
    assert t.ask(cmd, data) == (0, 0, data), cmd
  assert slave.ram["ccc"] == 0
  assert t.ask(17, bytes(24)) == (0, 0x40, bytes(24))          # UAL038C: flag in the same reply
  assert slave.ram["ccc"] == 1
  assert t.ask(38, b"\x01") == (5, 0x40, b"")                  # UAL038B: errors carry no data
  assert t.ask(38, b"\x00\x02") == (9, 0x40, b"")
  assert t.ask(38, b"\x00\x01") == (0, 0, b"\x00\x01")
  assert t.ask(0, master="secondary")[1] == 0x40               # the other master's flag stays


def test_fake_slave_cmd9_and_cmd33_slots():
  t = Talker(FakeSlave())
  rc, _st, data = t.ask(9, bytes(9))                           # UAL011A: 9 codes, 8 slots, RC 0
  assert rc == 0 and len(data) == 1 + 8 * 8 + 4
  assert t.ask(9, b"\x00\xff")[0::2] == (2, b"") and t.ask(9)[0::2] == (5, b"")
  a, b = t.ask(9, b"\x00")[2][-4:], t.ask(9, b"\x00")[2][-4:]
  assert a != b                                                # UAL011C: the time stamp runs
  assert t.ask(33, b"\xff" * 4)[0::2] == (2, b"")              # CAL033
  assert len(t.ask(33, bytes(5))[2]) == 4 * 6


def test_fake_slave_cmd48_more_status_available_per_master():
  t = Talker(FakeSlave(cond=0x02))
  data = b"\x02" + bytes(13)
  t.ask(0), t.ask(0, master="secondary")                       # Cold Start served
  assert t.ask(48) == (0, 0x10, data)
  assert t.ask(48, b"\x02") == (5, 0x10, b"")                  # UAL048B: 1 byte
  assert t.ask(48, bytes(14)) == (14, 0x10, data)              # mismatch: warning with data
  assert t.ask(48, data) == (0, 0, data)
  assert t.ask(0, master="secondary")[1] == 0x10
  t.slave.cond = 0                                             # UAL048C: any change sets it again
  assert t.ask(0)[1] == 0x10
  assert Talker(FakeSlave()).ask(48) == (0, 0x20, bytes(14))   # no condition: not set


def test_fake_slave_data_link_layer():
  slave = FakeSlave()
  t = Talker(slave)
  short = lambda cmd, **kw: t.frame(sim.build_short_frame(0, cmd, **kw))
  assert short(1) is None and short(0)[0] == 0                 # DLL004
  assert [short(0, delimiter=d) is not None for d in (0x0A, 0x12, 0x1A, 0x06, 0x01, 0x09, 0x0E)] == \
    [True] * 3 + [False] * 4                                   # DLL002
  inner = sim.build_long_frame(slave.unique_addr, 0)
  assert t.ask(0, inner, delimiter=0x86, expansion=b"\x00") is None         # DLL003
  assert t.frame(_bad_check(sim.build_short_frame(0, 0)))[0::2] == (0x88, b"")   # DLL012
  assert t.frame(_bad_check(sim.build_long_frame(slave.unique_addr, 17, bytes(24)))) == (0x88, 0, b"")
  assert slave.ram["msg"] != bytes(24)                         # not executed
  assert t.frame(_bad_check(sim.build_long_frame(bytes(5), 11, slave.ram["tag"]))) is None
  t.ask(59, b"\x12"), t.ask(0)
  assert t.preambles == 18                                     # DLL035
  slave.ram["poll"] = 63
  assert t.frame(sim.build_short_frame(63, 0)) is None         # 63 is never answered


def test_fake_slave_receives_byte_by_byte():
  t = Talker(FakeSlave())
  heard = lambda sent: t.frame(sent) is not None
  request = sim.build_long_frame(UNIQUE_ADDR, 1, preamble_count=0)
  # DLL001: 2 or more preambles directly in front of the delimiter
  assert [n for n in (0, 1, 2, 5, 29) if heard(b"\xff" * n + request)] == [2, 5, 29]
  assert not heard(b"\xff\xff\xff\x07" + request) and not heard(b"\xff\xff\xff\x87\xff" + request)
  assert heard(b"\xff\xff\xff\x07\xff\xff" + request)
  assert not any(heard(bytes([b]) * 5 + request) for b in range(255))
  # DLL015, DLL041: a frame ends where its byte count says; what it contains is no request
  other = bytes([UNIQUE_ADDR[0], UNIQUE_ADDR[1], 0, 0, 1])
  whole = b"\xff" * 5 + request
  for delimiter in (0x82, 0x86, 0x81):
    assert not heard(sim.build_long_frame(other, 3, whole, delimiter=delimiter))
    assert heard(sim.build_long_frame(other, 3, whole, delimiter=delimiter) + whole)   # the one behind it is
  assert t.frame(sim.build_long_frame(UNIQUE_ADDR, 3, whole))[0] == 0 and t.preambles == 5
  # DLL009: a frame that stays incomplete is dropped, and does not disturb the next one
  assert not heard(whole[:-1]) and not heard(whole[:-2] + b"\x05" + whole[-1:]) and heard(whole)


def test_fake_slave_looks_at_the_whole_address_but_not_at_the_burst_bit():
  t = Talker(FakeSlave())
  for i in range(5):                                           # DLL007
    address = bytearray(UNIQUE_ADDR)
    address[i] ^= 1
    assert t.frame(sim.build_long_frame(bytes(address), 1)) is None, i
  for frame in (b"\xff\xff\x02\x40\x00\x00\x42", b"\xff\xff\x82\xe7" + UNIQUE_ADDR[1:] + b"\x00\x00"):
    frame += b"" if len(frame) == 7 else bytes([sim.calc_checksum(frame)])
    t.slave.write(frame)
    reply = sim.parse_response(t.slave.read(999))
    assert reply["cs_ok"] and not reply["is_burst"]            # DLL006


def test_fake_slave_without_power_is_silent_and_starts_cold():
  slave = FakeSlave()
  t = Talker(slave)
  t.ask(0)
  slave.power_off()
  assert t.ask(0) is None
  slave.power_on()
  assert t.ask(0)[1] == 0x20 and slave.resets == 1


# ---------------------------------------------------------------------------
# Scenarios against a conformant device model
# ---------------------------------------------------------------------------

NUMBERS = [n.split(" - ")[0] for n in SCENARIOS]


@pytest.mark.parametrize("prefix", NUMBERS)
def test_scenario_passes_on_conformant_device(prefix):
  slave = FakeSlave()
  ok, fail, results = run_scenario(scenario(prefix), slave)
  assert fail == 0, failures(results)
  assert ok == len(SCENARIOS[scenario(prefix)]["steps"])


@pytest.mark.parametrize("prefix", NUMBERS)
def test_scenario_passes_with_an_active_cmd48_condition(prefix):
  # normal on a bench without a speed signal: More Status Available set from the start
  ok, fail, results = run_scenario(scenario(prefix), FakeSlave(cond=0x02))
  assert fail == 0, failures(results)


@pytest.mark.parametrize("prefix", NUMBERS)
def test_scenario_passes_at_another_polling_address(prefix):
  slave = FakeSlave(poll_addr=7)
  ok, fail, results = run_scenario(scenario(prefix), slave, poll_addr=7)
  assert fail == 0, failures(results)
  assert slave.ram["poll"] == 7


@pytest.mark.parametrize("prefix", ["11", "12", "17", "18", "19", "20", "21", "22", "23"])
def test_scenario_restores_device_configuration(prefix):
  slave = FakeSlave()
  before = dict(slave.ram)
  run_scenario(scenario(prefix), slave)
  after = dict(slave.ram)
  for key in ("poll", "loop", "tag", "desc", "date", "msg", "fan", "long_tag", "tsn", "pre"):
    assert after[key] == before[key], key
  assert after["ccflag"] == 0      # both masters' Config Changed cleared again


@pytest.mark.parametrize("echo", [True, "short", 3])
@pytest.mark.parametrize("prefix", NUMBERS)
def test_scenario_passes_through_echoing_modem(prefix, echo):
  # Half-duplex modem echoing our request: silence checks must still work
  slave = FakeSlave(echo=echo)
  ok, fail, results = run_scenario(scenario(prefix), slave)
  assert fail == 0, failures(results)


@pytest.mark.parametrize("prefix", NUMBERS)
def test_scenario_passes_with_a_stray_byte_after_each_request(prefix):
  ok, fail, results = run_scenario(scenario(prefix), FakeSlave(stray=b"\x7e"))
  assert fail == 0, failures(results)


@pytest.mark.parametrize("prefix", NUMBERS)
def test_only_dll035_counts_a_stray_0xff_as_a_preamble(prefix):
  # what the receiver of the HART Test System recorded with firmware V2.37
  _ok, _fail, results = run_scenario(scenario(prefix), FakeSlave(stray=b"\x7e\xff"))
  assert {lbl.split("]")[0] for i, lbl, r in failures(results)} == ({"[DLL035"} if prefix == "21" else set())


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_only_cmd0_is_sent_on_a_short_address(name):
  # DLL004: a device answers nothing else there, so such a step can only expect silence
  wrong = [st["label"] for st in SCENARIOS[name]["steps"]
           if st.get("cmd", 0) != 0 and not st.get("use_long") and not st.get("expect_no_response")]
  assert not wrong


@pytest.mark.parametrize("prefix", ["11", "12", "18", "22"])
def test_scenario_passes_when_its_test_values_are_already_stored(prefix):
  # an earlier run was cut off (disconnect): rewriting the same values would be no change
  slave = FakeSlave()
  slave.ram.update(msg=scn.NV_MSG, tag=scn.NV_TAG, desc=scn.NV_DESC, date=scn.NV_DATE,
                   fan=scn.NV_FAN, long_tag=scn.NV_LONG_TAG)
  slave._save()
  before = dict(slave.ram)
  ok, fail, results = run_scenario(scenario(prefix), slave)
  assert fail == 0, failures(results)
  assert [slave.ram[k] for k in ("msg", "tag", "desc", "date", "fan", "long_tag")] == \
    [before[k] for k in ("msg", "tag", "desc", "date", "fan", "long_tag")]


# ---------------------------------------------------------------------------
# Scenario 17 (Universal Command Conformance)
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
  # Known scenario limitation: the polling address of a write-protected device
  # cannot be changed, so a short poll at a new address correctly gets no answer.
  assert failed == [f"[3.3 UAL003A] Cmd0 short addr {n}" for n in (1, 15, 16, 62)], failed
  assert all(ok for i, lbl, ok, r in results if lbl.startswith("[3.9 UAL009]"))
  for key in ("poll", "tag", "desc", "date", "msg", "fan", "long_tag"):
    assert slave.ram[key] == before[key], key


def test_ual_write_protect_off_is_reported_as_info():
  _, fail, results = _ual()
  assert fail == 0
  infos = [r for i, lbl, ok, r in results if ok and sim.INFO_SEP in r]
  assert any("RC 7 behaviour NOT tested" in r for r in infos), infos


@pytest.mark.parametrize("kw, step", [
  ({"faults": {"missing_cmd48"}}, "[3.1 UAL000] Cmd48"),
  ({"write_protect": True, "faults": {"wp_not_enforced"}}, "[3.9 UAL009] Cmd17 write attempt"),
  ({"faults": {"cmd9_no_timestamp_pad"}}, "[3.11 UAL011A] Cmd9 - codes 0..3"),
  ({"faults": {"frozen_timestamp"}}, "[3.11 UAL011C] Cmd9 - time stamp has advanced"),
  ({"faults": {"zero_device_id"}}, "[3.14 UAL014] Cmd0 long"),
  ({"faults": {"hart5_revision"}}, "[3.14 UAL014] Cmd0 long"),
  ({"faults": {"short_write_stored"}}, "[3.5 UAL005] Cmd12 - read back"),
  ({"faults": {"short_write_stored"}}, "[3.6 UAL006] Cmd13 - read back"),
  ({"faults": {"short_write_stored"}}, "[3.8 UAL008] Cmd16 - read back"),
  ({"faults": {"short_write_stored"}}, "[3.13 UAL013A] Cmd20 - read back"),
  ({"faults": {"counter_on_rc5"}}, "[3.5 UAL005] Cmd0 - one configuration change counted"),
  ({"faults": {"c38_clears_both"}}, "[3.16 UAL038] Cmd0 secondary - still set"),
])
def test_ual_detects_fault(kw, step):
  _, fail, results = _ual(**kw)
  assert step in [lbl for i, lbl, r in failures(results)], failures(results)


def test_ual005_does_not_judge_unchanged_writes():
  # V2.34 counted them and passed UAL005 on the tester: a finding of UAL038A (scenario 22)
  _, fail, results = _ual(faults={"counter_on_same_value"})
  assert fail == 0, failures(results)


def test_ual_cmd9_rc14_warning_accepted_but_errors_fail():
  # RC 14 (Dynamic Variables Returned for Device Variables) is a warning with
  # full data (older BUOS firmware answered Cmd9 for codes 0-3 with it)
  step = next(st for st in SCENARIOS[scenario("17")]["steps"]
              if st["label"].startswith("[3.11 UAL011A] Cmd9 - codes 0..3"))
  slave = FakeSlave()
  _rc, data = slave._command(9, bytes([0, 1, 2, 3]), 0x80)
  addr = bytes([0x80 | UNIQUE_ADDR[0]]) + UNIQUE_ADDR[1:]

  def verdict(rc, data=b""):
    out = b"\x86" + addr + bytes([9, len(data) + 2, rc, 0]) + data
    raw = b"\xff" * 5 + out + bytes([sim.calc_checksum(out)])
    return sim.evaluate_step(step, raw, sim.parse_response(raw), 0, {})[0]
  assert verdict(14, data) and verdict(0, data)
  assert not verdict(2)                       # an error code must still fail


def test_ual_missing_saved_value_fails_every_step_that_needs_it():
  # Cmd7 (polling address) read fails -> the steps sending it must fail, not send
  # stale / empty data; no step may be passed because its reference is missing
  slave = FakeSlave()
  steps = [st for st in SCENARIOS[scenario("17")]["steps"]
           if not st["label"].startswith("[Setup] Cmd7")]
  _runner, results, _sent = _run_steps(steps, slave)
  dep = [(ok, r) for st, (ok, r) in zip(steps, results) if st["cmd"] == 6]
  assert dep and all(not ok and "no saved value 'poll'" in r for ok, r in dep), dep


def test_ual_agreement_checks_compare_values_not_only_formats():
  # UAL001 / UAL011B: a device whose commands report different values must fail
  def failed(patch):
    slave = FakeSlave()
    orig = slave._command
    slave._command = lambda cmd, data, master: patch(cmd, orig(cmd, data, master))
    _ok, _fail, results = run_scenario(scenario("17"), slave)
    return [lbl for i, lbl, r in failures(results)]

  def patch_value(cmd, at, value):
    def fn(c, body):
      if c != cmd or body is None or not body[1]:
        return body
      rc, d = body
      return rc, d[:at] + value + d[at + len(value):]
    return fn
  f = lambda v: struct.pack(">f", v)
  assert "[3.2 UAL001] Cmd3 - agrees with Cmd1 and Cmd2" in failed(patch_value(1, 1, f(9999.0)))   # PV
  assert "[3.2 UAL001] Cmd3 - agrees with Cmd1 and Cmd2" in failed(patch_value(2, 0, f(4.0)))      # mA
  assert "[3.11 UAL011B] Cmd9 - agrees with Cmd2 and Cmd3" in failed(patch_value(2, 4, f(90.0)))   # %
  assert "[3.11 UAL011B] Cmd9 - agrees with Cmd2 and Cmd3" in failed(patch_value(3, 15, f(77.0)))  # TV
  assert "[3.7 UAL007] Cmd15 - output information" in failed(patch_value(15, 2, b"\x06"))          # units


def test_ual_time_stamp_may_wrap_at_midnight():
  slave = FakeSlave()
  steps = [st for st in SCENARIOS[scenario("17")]["steps"] if "UAL011C" in st["label"]]
  slave.clock = 24 * 3600 * 32000 - 2 * 32000            # wraps between the two requests
  _runner, results, _sent = _run_steps([scn._discover()] + steps, slave)
  assert len(steps) == 2 and all(ok for ok, r in results), results


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_every_scenario_runs_without_io_errors(name):
  ok, fail, results = run_scenario(name, FakeSlave())
  assert ok + fail == len(SCENARIOS[name]["steps"])
  assert not [r for r in results if r[3].startswith("IO error")]


def test_power_cycle_scenarios_never_send_cmd42():
  # HCF_TEST-003 rev 5.1 / HCF_TEST-004 rev 7.0 replaced Device Reset (Cmd42)
  # with CyclePower: no scenario may restart the device with Cmd42
  for name, sc in SCENARIOS.items():
    assert not [st for st in sc["steps"] if st.get("cmd") == 42], name
  for prefix in ("15", "18", "19", "23"):
    sc = SCENARIOS[scenario(prefix)]
    assert sc.get("manual_only"), prefix
    slave = FakeSlave()
    run_scenario(scenario(prefix), slave)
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
  ("7", "bad_check_silent"),
  ("12", "wrong_master_bit"),
  ("20", "c33_always_4_slots"),
  ("20", "c33_no_rc5"),
  ("20", "c54_short"),
  ("20", "c50_unmapped"),
  ("20", "c44_any_unit"),
  ("20", "c49_no_rc5"),
  ("20", "c40_accepted"),
  ("8", "hart5_revision"),
]


@pytest.mark.parametrize("prefix,fault", DETECTS)
def test_scenario_detects_defect(prefix, fault):
  slave = FakeSlave(faults={fault})
  ok, fail, results = run_scenario(scenario(prefix), slave)
  assert fail > 0, f"scenario {prefix} did not detect '{fault}'"


def test_scenario_11_detects_every_short_write_that_is_stored():
  _ok, _fail, results = run_scenario(scenario("11"), FakeSlave(faults={"short_write_stored"}))
  assert {lbl.split(" - ")[0] for i, lbl, r in failures(results)} == {"Cmd12", "Cmd13", "Cmd16"}, failures(results)


def _answering(body):
  """A device that answers every command but Cmd0 with this (response code, data)."""
  slave = FakeSlave()
  command = slave._command
  slave._command = lambda cmd, data, master: body if cmd else command(cmd, data, master)
  return slave


@pytest.mark.parametrize("prefix", ["1", "3", "5", "6", "8", "9", "10", "13"])
def test_scenario_fails_when_only_cmd0_is_implemented(prefix):
  _ok, _fail, results = run_scenario(scenario(prefix), _answering((64, b"")))
  reads = [lbl for st, (i, lbl, ok, r) in zip(SCENARIOS[scenario(prefix)]["steps"], results) if st["cmd"]]
  assert [lbl for i, lbl, r in failures(results)] == reads


@pytest.mark.parametrize("prefix", ["10", "13"])
def test_scenario_fails_when_the_answers_carry_no_data(prefix):
  _ok, _fail, results = run_scenario(scenario(prefix), _answering((0, b"")))
  reads = [lbl for st, (i, lbl, ok, r) in zip(SCENARIOS[scenario(prefix)]["steps"], results) if st["cmd"]]
  assert [lbl for i, lbl, r in failures(results)] == reads


def test_scenario_13_detects_a_device_without_variable_status():
  slave = FakeSlave()
  command = slave._command

  def without_status(cmd, data, master):
    rc, d = command(cmd, data, master)
    if cmd == 9:                                     # 8 bytes per slot, the last one is the status
      d = bytes(0 if 0 < i < len(d) - 4 and i % 8 == 0 else b for i, b in enumerate(d))
    return rc, d
  slave._command = without_status
  _ok, _fail, results = run_scenario(scenario("13"), slave)
  assert [r for i, lbl, r in failures(results)] == ["the status of every device variable is 0x00"]


def test_scenario_8_reports_the_revision_in_byte_4():
  _ok, _fail, results = run_scenario(scenario("8"), FakeSlave())
  assert results[0][3].endswith(sim.INFO_SEP + "HART revision 7")
  _ok, _fail, results = run_scenario(scenario("8"), FakeSlave(faults={"hart5_revision"}))
  assert "HART revision 5" in results[0][3]


@pytest.mark.parametrize("state", [{"loop": 0}, {"tsn": scn.CP_TSN}], ids=["loop signaling off", "test S/N stored"])
def test_scenario_20_passes_whatever_state_the_device_is_in(state):
  slave = FakeSlave()
  slave.ram.update(state)
  slave._save()
  _ok, fail, results = run_scenario(scenario("20"), slave)
  assert fail == 0, failures(results)
  assert {key: slave.ram[key] for key in state} == state


def test_emerson_phase_of_scenario_9_sends_5_preambles():
  steps = [st for st in SCENARIOS[scenario("9")]["steps"] if st["label"].startswith("[Emerson]")]
  assert len(steps) == 3 and all(st["preambles"] == 5 for st in steps)


# ---------------------------------------------------------------------------
# Scenarios 21-23: a fault fails the steps of the HART Test System test that
# found it, and no others
# ---------------------------------------------------------------------------

def failed_test_ids(results):
  return {lbl[1:lbl.index("]")] for i, lbl, r in failures(results)}


@pytest.mark.parametrize("prefix,fault,test_ids", [
  ("21", "many_preambles_ignored", {"DLL001A"}),
  ("21", "one_preamble", {"DLL001C", "DLL001D"}),
  ("21", "preamble_count_kept", {"DLL001D"}),
  ("21", "five_preambles", {"DLL001E"}),
  ("21", "false_delimiter_deaf", {"DLL001E"}),
  ("21", "false_delimiter_deaf_twice", {"DLL001D", "DLL001E"}),
  ("21", "flipped_preamble", {"DLL001F"}),
  ("21", "phys_type_dropped", {"DLL002"}),
  ("21", "answers_non_stx", {"DLL002"}),
  ("21", "expansion_answered", {"DLL002"}),
  ("21", "embedded_frame_answered", {"DLL003"}),
  ("21", "foreign_frame_not_read", {"DLL003", "DLL015"}),
  ("21", "short_any_cmd", {"DLL004"}),
  ("21", "wrong_master_bit", {"DLL001E", "DLL005", "DLL006", "DLL012", "DLL032", "Restore"}),
  ("21", "burst_bit_echoed", {"DLL006"}),
  ("21", "burst_bit_refused", {"DLL006"}),
  ("21", "device_id_ignored", {"DLL007", "DLL015"}),
  ("21", "byte_count_ignored", {"DLL009"}),
  ("21", "no_gap_time_out", {"DLL009"}),
  ("21", "bad_check_silent", {"DLL009", "DLL012"}),
  ("21", "bad_check_executed", {"DLL012"}),
  ("21", "bad_check_broadcast", {"DLL012"}),
  ("21", "buffer_overflow", {"DLL014"}),
  ("21", "dribble_byte", {"DLL020"}),
  ("21", "any_polling_address", {"DLL015", "DLL032"}),
  ("21", "lost_preambles", {"DLL035"}),
  ("21", "extra_preamble", {"DLL035"}),
  ("21", "c59_any_number", {"DLL035"}),
  ("21", "second_frame_answered", {"DLL041"}),
  ("22", "late_status", {"UAL003C", "UAL003E", "UAL038C", "UAL048B"}),
  ("22", "c9_rc30_8_slots", {"UAL011A"}),
  ("22", "counter_on_same_value", {"UAL038A"}),
  ("22", "c38_clears_both", {"UAL038C"}),
  ("22", "c38_short_accepted", {"UAL038B"}),
  ("22", "c38_rc9_with_counter", {"UAL038B"}),
  ("22", "c38_no_counter_check", {"UAL038B"}),
  ("22", "c48_short_rc14", {"UAL048B"}),
  ("22", "c48_confirm_clears_both", {"UAL048B"}),
  ("22", "c33_ff_accepted", {"CAL033"}),
  ("22", "c44_any_unit", {"CAL044"}),
  ("23", "no_c6_persistence", {"UAL003D"}),
  ("23", "no_persistence", {"UAL003D", "UAL038A"}),
  ("23", "no_cold_start", {"UAL010"}),
  ("23", "shared_cold_start", {"UAL010"}),
  ("23", "c48_no_msa", {"UAL048B", "UAL048C"}),
  ("23", "c48_zero_data", {"UAL048B", "UAL048C"}),
  ("23", "c48_short_rc14", {"UAL048B"}),
  ("23", "c48_confirm_clears_both", {"UAL048B"}),
])
def test_tester_scenario_reports_the_fault_under_its_test_id(prefix, fault, test_ids):
  _ok, _fail, results = run_scenario(scenario(prefix), FakeSlave(faults={fault}, cond=0x02))
  assert failed_test_ids(results) == test_ids, failures(results)


def _sent_frames(prefix, slave):
  """{step label: request as sent} of a scenario; a label used again keeps the first one."""
  steps = SCENARIOS[scenario(prefix)]["steps"]
  runner = sim.ScenarioRunner(port=slave, steps=steps, unique_id=None, poll_addr=slave.default_poll)
  sent = {}
  runner.step_done.connect(lambda i, label, tx, rx, latency: sent.setdefault(label, tx))
  runner.run()
  return sent


def test_dll002_sends_every_delimiter_without_and_every_request_with_expansion_bytes():
  sent = {label: tx.lstrip(b"\xff") for label, tx in _sent_frames("21", FakeSlave()).items() if "[DLL002]" in label}
  assert sorted(f[0] for f in sent.values()) == [d for d in range(256) if not d & 0x60 or d & 0x07 == 0x02]
  answered = {f[0] for label, f in sent.items() if label.endswith(" - answered")}
  assert answered == {0x02, 0x0A, 0x12, 0x1A, 0x82, 0x8A, 0x92, 0x9A}
  for label, f in sent.items():
    count_at = (7 if f[0] & 0x80 else 3) + (f[0] >> 5 & 3)             # the frame agrees with its delimiter
    assert len(f) == count_at + f[count_at] + 2 and sim.calc_checksum(f) == 0, label


def test_scenario_21_sends_the_frames_of_the_test_matrix():
  # Appendix C of the compliance summary; the device: polling address 7, long address 27 8B 01 23 45
  sent = _sent_frames("21", FakeSlave(poll_addr=7))
  cmd1, own0 = "82 a7 8b 01 23 45 01 00 c8", "82 a7 8b 01 23 45 00 00 c9"
  requests = {}
  for label, tx in sent.items():
    requests.setdefault(label.split("]")[0][1:], []).append(tx.hex(" "))
  ignored = {test: [f for f in requests[test] if f != "ff ff ff ff ff " + cmd1] for test in requests}
  assert ignored["DLL001C"] == ["f0 3f cf " + cmd1, "f0 3f cf ff " + cmd1, "f0 3f 30 " + cmd1, "f0 3f 30 ff " + cmd1]
  assert ignored["DLL001D"] == [f"{'ff ' * n}{bad} {cmd1}" for n in (3, 4) for bad in ("07", "07 ff", "87", "87 ff")]
  assert requests["DLL001E"] == ["ff ff ff 07 ff ff 02 87 00 00 85", "ff ff ff 07 ff ff 82 27 8b 01 23 45 01 00 48"]
  assert ignored["DLL001F"] == [f"{b} {b} {b} {b} {b} {cmd1}" for b in "00 fe fd fb f7 ef df bf 7f".split()]
  inside = "ff ff ff ff ff " + own0                                      # a request in the data of another frame
  frames = {test: [f[15:] for f in requests[test] if f.startswith("ff " * 5)] for test in requests}
  for n, delimiter in enumerate(("a6", "c6", "e6"), 1):
    body = bytes.fromhex(f"{delimiter} a7 8b 01 23 44 {'00' * n} 00 0e {inside}")
    assert frames["DLL003"][n - 1] == (body + bytes([sim.calc_checksum(body)])).hex(" ")
  assert frames["DLL005"] == ["02 87 00 00 85", "02 07 00 00 05", own0, "82 27 8b 01 23 45 00 00 49"]
  assert frames["DLL006"] == ["02 47 00 00 45", "82 e7 8b 01 23 45 00 00 89"]
  assert [f[3:17] for f in frames["DLL007"][:5]] == ["a8 8b 01 23 45", "a7 8c 01 23 45", "a7 8b 02 23 45",
                                                     "a7 8b 01 24 45", "a7 8b 01 23 46"]
  assert [f[18:] for f in frames["DLL009"] if f != cmd1] == ["01 01 c9", "01 0a c2", "01 01 00 9c 55"]
  assert [f[:20] for f in frames["DLL015"][:4]] == ["82 a7 8b 01 23 44 03", "02 86 00 0e ff ff ff",
                                                   "86 a7 8b 01 23 44 03", "82 a7 8b 01 23 45 03"]
  assert all(inside in f for f in frames["DLL015"][:4])
  first, second = frames["DLL041"][0].split(" ff ff ff ff ff ")
  assert first.startswith("86 a7 8b 01 23 44 01 07 ") and second.startswith("81 ff ff e7 8b 00 01 07 ")
  # its own polling address, then every bit of it changed, then all of them
  assert frames["DLL032"] == [f"02 {7 ^ a:02x} 00 00 {7 ^ a ^ 2:02x}" for a in (0, 1, 2, 4, 8, 16, 32, 63)]


@pytest.mark.parametrize("test", ["DLL001C", "DLL001D", "DLL001F", "DLL004"])
def test_a_normal_request_follows_each_frame_that_must_be_ignored(test):
  steps = SCENARIOS[scenario("21")]["steps"]
  after = [following for st, following in zip(steps, steps[1:])
           if st["label"].startswith(f"[{test}]") and st.get("expect_no_response")]
  assert after and all(st["label"] == f"[{test}] Cmd1 - answered again" and st["expect_rc"] == 0 for st in after)


@pytest.mark.parametrize("bit", range(6))
@pytest.mark.parametrize("poll_addr", [0, 5, 62])
def test_dll032_finds_an_ignored_bit_of_the_polling_address(poll_addr, bit):
  slave = FakeSlave({f"polling_bit_{bit}_ignored"}, poll_addr=poll_addr)
  _ok, _fail, results = run_scenario(scenario("21"), slave, poll_addr=poll_addr)
  assert "DLL032" in failed_test_ids(results), failures(results)


@pytest.mark.parametrize("prefix", ["20", "21"])
@pytest.mark.parametrize("own", [None, 4, 21], ids=["not told", "4", "21"])
def test_response_preambles_are_not_changed_if_they_could_not_be_restored(prefix, own):
  # the device does not tell their number (Cmd0 byte 12), or tells one that Cmd59 refuses
  slave = FakeSlave({"short_identity"} if own is None else ())
  slave.ram["pre"] = slave.nv["pre"] = own or 5
  _ok, _fail, results = run_scenario(scenario(prefix), slave)
  assert slave.ram["pre"] == (own or 5)
  unsent = [lbl for _i, lbl, r in failures(results) if r.startswith("no saved value 'response preambles")]
  assert unsent == [st["label"] for st in SCENARIOS[scenario(prefix)]["steps"] if st["cmd"] == 59]


def test_dll035_counts_the_preambles_of_40_answers():
  steps = [st for st in SCENARIOS[scenario("21")]["steps"] if st["label"].startswith("[DLL035] Cmd3")]
  assert [st["expect_preambles"] for st in steps] == [n for n in (5, 10, 18, 20) for _ in range(10)]


def _requests(prefix, slave):
  """Run a scenario; returns [(test ID, command, request data)] of its frames."""
  steps = SCENARIOS[scenario(prefix)]["steps"]
  runner = sim.ScenarioRunner(port=slave, steps=steps, unique_id=None, poll_addr=0)
  sent = []

  def on_sent(i, label, tx, rx, latency):
    frame = tx.lstrip(b"\xff")
    k = 6 if frame[0] & 0x80 else 2                 # delimiter, 5 or 1 address bytes
    sent.append((label[1:].split("]")[0], frame[k], frame[k + 2:-1]))
  runner.step_done.connect(on_sent)
  runner.run()
  return sent


def test_scenario_22_repeats_the_requests_of_the_tester_logs():
  slave = FakeSlave(cond=0x02)
  slave.ram["ccc"] = 0x0183
  sent = _requests("22", slave)
  counter = next(d for t, c, d in reversed(sent) if (t, c) == ("UAL038B", 38))
  below = (int.from_bytes(counter, "big") - 2).to_bytes(2, "big")
  c48 = b"\x02" + bytes(len(slave._c48_data()) - 1)
  for test_id, cmd, requests in (
      ("UAL003C", 6, [b"\x00\x00", b"\x01\x01"]),
      ("UAL003E", 6, [b"\x01", b"\x00"]),
      ("UAL011A", 9, [bytes(9)]),
      ("UAL038B", 38, [b"\x01", below, counter]),
      ("UAL048B", 48, [b"", b"\x02", c48]),
      ("CAL033", 33, [b"\xff\xff\xff\xff"])):
    got = [d for t, c, d in sent if (t, c) == (test_id, cmd)]
    assert [d for d in got if d in requests] == requests, (test_id, got)


@pytest.mark.parametrize("cond, confirmed", [
  (0x02, {PRIMARY: 0x02}), (0x02, {SECONDARY: 0x02}), (0x02, {PRIMARY: 0x02, SECONDARY: 0x02}),
  (0x00, {PRIMARY: 0x02, SECONDARY: 0x02}),       # confirmed, then the condition cleared
])
def test_scenario_22_passes_whatever_was_confirmed_before(cond, confirmed):
  slave = FakeSlave(cond=cond)
  rest = slave._c48_data()[1:]
  slave.confirmed = {master: bytes([byte0]) + rest for master, byte0 in confirmed.items()}
  _ok, fail, results = run_scenario(scenario("22"), slave)
  assert fail == 0, failures(results)


@pytest.mark.parametrize("n_codes, rc, slots, passes", [
  (3, 0, 3, True), (8, 0, 8, True), (9, 0, 8, True), (9, 14, 8, True),
  (9, 30, 7, True), (5, 30, 4, True),             # a device that serves only 4-7 variables
  (9, 30, 8, False), (4, 30, 4, False), (9, 30, 3, False), (8, 0, 7, False), (9, 0, 9, False),
])
def test_cmd9_slot_rules(n_codes, rc, slots, passes):
  step = next(st for st in SCENARIOS[scenario("22")]["steps"] if st.get("data") == bytes(n_codes)
              and st["label"].startswith("[UAL011A]"))
  data = b"\x00" + bytes([0, 0, 57, 0, 0, 0, 0, 0xC0]) * slots + bytes(4)
  raw, p = _resp(cmd=9, rc=rc, data=data, addr=0x80, delim=0x06)
  assert ev(dict(step, use_long=False), raw, p)[0] == passes


def test_abort_of_scenario_22_turns_the_loop_current_signaling_on_again():
  slave = FakeSlave()
  _run_with_abort("22", slave, abort_after_label="[UAL003C] Cmd6 00 00 - loop current signaling off")
  assert (slave.ram["poll"], slave.ram["loop"], slave.ram["ccflag"]) == (0, 1, 0)


def test_scenario_23_fails_when_the_power_was_not_removed():
  # UAL010 on V2.37: the operator confirmed the prompt, but the device kept its power
  def operator_misses_the_power(slave, text):
    if not text.startswith(("Remove power", "Restore power")):
      operator(slave, text)
  _ok, _fail, results = run_scenario(scenario("23"), FakeSlave(), on_manual=operator_misses_the_power)
  assert failed_test_ids(results) == {"UAL010"}
  label, reason = failures(results)[0][1:]
  assert label == "[UAL010] Cmd0 - silent without power" and "expected silence" in reason


def test_scenario_23_fails_when_no_condition_changed():
  # UAL048B/C on the certification bench: no speed signal source
  def operator_changes_nothing(slave, text):
    if not text.startswith("Change a condition"):
      operator(slave, text)
  _ok, _fail, results = run_scenario(scenario("23"), FakeSlave(cond=0x02), on_manual=operator_changes_nothing)
  assert failed_test_ids(results) == {"UAL048B", "UAL048C"}
  assert "no condition has changed" in failures(results)[0][2], failures(results)
  prompt = next(i for i, st in enumerate(SCENARIOS[scenario("23")]["steps"])
                if st.get("manual", "").startswith("Change a condition"))
  assert min(i for i, _lbl, _r in failures(results)) > prompt


@pytest.mark.parametrize("stored", [(5, 0), (5, 1), (0, 0)])
def test_scenario_23_when_the_device_already_holds_the_test_values(stored):
  slave = FakeSlave(poll_addr=stored[0])
  slave.ram["loop"] = slave.nv["loop"] = stored[1]
  _ok, fail, results = run_scenario(scenario("23"), slave, poll_addr=stored[0])
  assert fail == 0, failures(results)
  assert (slave.ram["poll"], slave.ram["loop"]) == stored


class LatePowerSlave(FakeSlave):
  """Gets its power back only after some unanswered requests."""
  def write(self, frame):
    if not self.powered:
      self.unanswered = getattr(self, "unanswered", 0) + 1
      if self.unanswered > 5:
        self.power_on()
    return super().write(frame)


@pytest.mark.parametrize("cancel_at", [1, 2, 3])
def test_cancel_at_any_prompt_of_scenario_23_restores_the_polling_address(cancel_at):
  # Cancel at the 2nd prompt: the device is still without power
  slave = LatePowerSlave()
  steps, ran = _run_with_abort("23", slave, cancel_at=cancel_at)
  assert ran[-1] == steps[-1]["label"]
  assert slave.powered
  assert [slave.nv[k] for k in ("poll", "loop", "ccflag")] == [0, 1, 0]


def test_operator_error_fails_the_test_and_not_the_whole_run():
  def confused(slave, text):
    raise AssertionError("unknown prompt")
  with pytest.raises(AssertionError, match="unknown prompt"):
    run_scenario(scenario("23"), FakeSlave(), on_manual=confused)


def test_scenario_23_restores_the_address_before_the_long_last_prompt():
  steps = SCENARIOS[scenario("23")]["steps"]
  last_prompt = max(i for i, st in enumerate(steps) if "manual" in st)
  before = [st for st in steps[:last_prompt] if st.get("cmd") == 6]
  assert before[-1]["data_from"] == "orig7"


def test_abort_of_scenario_21_restores_the_response_preambles():
  slave = FakeSlave()
  _run_with_abort("21", slave, abort_after_label="[DLL035] Cmd59 - 18 preambles")
  assert slave.ram["pre"] == 5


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


def test_exchange_stops_waiting_when_stop_event_is_set(monkeypatch):
  import threading
  import time as _t
  monkeypatch.setattr(sim, "time", time)        # real time: is the wait really cut short?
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
  "12": "Cmd18 - restore tag/descriptor/date",
  "17": "[Restore] Cmd6 - original polling address",
  "18": "Cmd17 - restore message",
  "19": "Cmd6 - restore original loop configuration",
  "20": "[Restore] Cmd49 - original transducer S/N",
  "21": "[Restore] Cmd59 - original response preambles",
  "22": "[Restore] Cmd6 - original polling address",
  "23": "[Restore] Cmd6 - original polling address",
}


@pytest.mark.parametrize("prefix", sorted(RESTORE_FIRST))
def test_scenario_teardown_is_marked_restore(prefix):
  steps = SCENARIOS[scenario(prefix)]["steps"]
  first = next(i for i, st in enumerate(steps) if st["label"] == RESTORE_FIRST[prefix])
  assert all(st.get("restore") for st in steps[first:])
  assert not any(st.get("restore") for st in steps[:first])


def _run_with_abort(prefix, slave, abort_after_label=None, cancel_at=None, hard=False):
  """cancel_at: the operator does what the prompts say, but cancels this one (1 = first)."""
  steps = list(SCENARIOS[scenario(prefix)]["steps"])
  assert abort_after_label is None or abort_after_label in [st["label"] for st in steps]
  runner = sim.ScenarioRunner(port=slave, steps=steps, unique_id=None, poll_addr=0)
  ran = []

  def on_result(i, ok, reason):
    ran.append(steps[i]["label"])
    if steps[i]["label"] == abort_after_label:
      runner.abort(restore=not hard)
  runner.step_result.connect(on_result)
  prompts, errors = [], []

  def on_prompt(i, text):
    prompts.append(text)
    try:
      if len(prompts) != cancel_at:
        operator(slave, text)
    except Exception as ex:
      errors.append(ex)
    runner.confirm_manual(len(prompts) != cancel_at and not errors)
  runner.manual_prompt.connect(on_prompt)
  runner.run()
  assert not errors and (cancel_at is None or len(prompts) == cancel_at), errors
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
  steps, ran = _run_with_abort("19", slave, cancel_at=1)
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


def test_worker_ends_when_stopped_right_after_its_start():
  # Window closed at once, or a busy PC: stop() comes before the thread's first line
  from PyQt5.QtCore import QThread
  worker = sim.HartWorker()
  worker.wait = lambda: QThread.wait(worker, 2000)       # the program waits without a limit
  worker.start()
  worker.stop()
  ended = worker.isFinished()
  worker.stop()                 # a running thread must not outlive the test
  assert ended


def test_worker_decodes_by_reply_command():
  cmd1_reply = FakeSlave()._handle(sim.build_long_frame(UNIQUE_ADDR, 1))
  worker = sim.HartWorker()
  worker._port, worker._timeout = CannedPort(cmd1_reply), 0.01
  got = []
  worker.response_ready.connect(got.append)
  worker._process((0, 0, b"", False, None, "Cmd0"))      # request Cmd0, reply Cmd1
  assert got[0]["cmd"] == 1 and "PV unit code" in got[0]["_decoded"]


def test_worker_names_stray_bytes():
  answer = FakeSlave()._handle(sim.build_short_frame(0, 0))
  got = []
  for received in (b"\x7e", b"\x7e" + answer, answer):
    worker = sim.HartWorker()
    worker._port, worker._timeout = CannedPort(received), 0.01
    worker.response_ready.connect(got.append)
    worker._process((0, 0, b"", False, None, "Cmd0"))
  assert got[0]["error"] == "No response. Stray bytes received after the request: 7e."
  assert got[1]["cmd"] == 0 and got[1]["_stray"] == b"\x7e"
  assert got[2]["cmd"] == 0 and not got[2]["_stray"]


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
  raw = FakeSlave()._handle(sim.build_long_frame(UNIQUE_ADDR, 15))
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
  assert sim.response_code_text(48, 14) == "Warning: Status Bytes Mismatch"
  assert sim.response_code_text(48, 5) == "Too few data bytes received"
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
  """`received` = [(seconds after the request has left the wire, bytes)], in this
  order. native=True: write() blocks until the frame is sent (native UART);
  False: it returns at once (USB adapter buffers the frame). Runs on the
  simulator's clock, like the exchange it times."""
  is_open = True

  def __init__(self, received, native=False):
    self.received, self.native, self.sent_at = list(received), native, None

  def write(self, frame):
    t0 = sim.time.perf_counter()
    on_wire = len(frame) * sim.HART_BITS_PER_CHAR / sim.HART_BAUD
    if self.native:
      sim.time.sleep(on_wire)
    self.sent_at = t0 + on_wire
    return len(frame)

  def flush(self):
    pass

  def reset_input_buffer(self):
    pass

  def _ready(self):
    return [data for at, data in self.received if sim.time.perf_counter() >= self.sent_at + at]

  @property
  def in_waiting(self):
    return sum(map(len, self._ready()))

  def read(self, n):
    ready = self._ready()
    del self.received[:len(ready)]
    return b"".join(ready)


CMD1 = sim.build_long_frame(UNIQUE_ADDR, 1)
CMD1_REPLY = FakeSlave()._handle(CMD1)


@pytest.fixture
def since_request(monkeypatch):
  """Seconds since the last byte of CMD1, sent at time 0, has left the wire."""
  monkeypatch.setattr(sim, "frame_tx_time_s", _REAL_TX_TIME)
  return lambda: sim.time.perf_counter() - _REAL_TX_TIME(CMD1)


@pytest.mark.parametrize("native", [False, True], ids=["usb_adapter", "native_uart"])
def test_latency_measured_from_end_of_transmission(since_request, native):
  got, latency_ms, _raw = sim.hart_exchange(TimedPort([(0.150, CMD1_REPLY)], native), CMD1, 1.0)
  assert got == CMD1_REPLY
  assert abs(latency_ms - 150) < 20, latency_ms


# The receiver of a half-duplex modem may pick up a byte or two while the line settles
# after our own request, long before the device answers (BUOS V2.38: after 47 ms)

@pytest.mark.parametrize("stray", [[(0.004, b"\x7e")], [(0.004, b"\x7e"), (0.013, b"\x00")],
                                   [(0.010, b"\x12\x34\x56\x78")]], ids=["1 byte", "2 bytes", "4 bytes"])
@pytest.mark.parametrize("answer_at", [0.056, 0.250], ids=["56 ms", "250 ms"])
def test_stray_bytes_do_not_end_the_wait_for_the_answer(since_request, answer_at, stray):
  port = TimedPort(stray + [(answer_at, CMD1_REPLY)])
  got, latency_ms, _raw = sim.hart_exchange(port, CMD1, 1.0)
  assert got == CMD1_REPLY
  assert abs(latency_ms - answer_at * 1000) < 25, latency_ms       # of the answer, not of the stray byte
  assert since_request() < answer_at + 0.1                         # and nothing is waited for after it


def test_stray_bytes_alone_are_no_response(since_request):
  got, latency_ms, raw = sim.hart_exchange(TimedPort([(0.004, b"\x7e\xff")]), CMD1, 1.0)
  assert got == b"" and raw == b"\x7e\xff"
  assert latency_ms >= 1000                                        # a slow answer could still have come


def test_abort_does_not_wait_longer_because_of_a_stray_byte(since_request):
  import threading
  hurry = threading.Event()
  hurry.set()
  got, _latency, _raw = sim.hart_exchange(TimedPort([(0.004, b"\x7e")]), CMD1, 2.0, hurry_evt=hurry)
  assert got == b"" and sim.NO_ANSWER_S <= since_request() < sim.NO_ANSWER_S + 0.05


def test_damaged_answer_ends_the_exchange_after_the_slave_time_out(since_request):
  # its first bytes are lost, so it cannot be told from stray bytes before the line stays silent
  damaged = CMD1_REPLY.lstrip(b"\xff")[1:]
  got, latency_ms, _raw = sim.hart_exchange(TimedPort([(0.056, damaged)]), CMD1, 2.0)
  assert got == damaged and abs(latency_ms - 56) < 20
  assert since_request() < sim.NO_ANSWER_S + 0.1


def _byte_by_byte(start, data):
  return [(start + i * sim.HART_BITS_PER_CHAR / sim.HART_BAUD, bytes([b])) for i, b in enumerate(data)]


@pytest.mark.parametrize("start", [0.056, 0.250, 0.480], ids=["56 ms", "250 ms", "480 ms"])
def test_answer_that_has_begun_before_the_time_out_is_read_to_its_end(since_request, start):
  answer = b"\xff" * 20 + FakeSlave()._handle(sim.build_long_frame(UNIQUE_ADDR, 20)).lstrip(b"\xff")
  on_line = _byte_by_byte(start, answer)                            # 62 characters, 570 ms
  got, latency_ms, _raw = sim.hart_exchange(TimedPort(on_line), CMD1, 0.5)
  assert got == answer and abs(latency_ms - start * 1000) < 25
  assert since_request() < on_line[-1][0] + 0.15


def test_time_out_without_an_answer_is_not_exceeded(since_request):
  got, _latency, _raw = sim.hart_exchange(TimedPort(_byte_by_byte(0.560, CMD1_REPLY)), CMD1, 0.5)
  assert got == b"" and since_request() < 0.52


def test_noise_without_an_end_does_not_keep_the_exchange_going(since_request):
  noise = _byte_by_byte(0.0, b"\x55" * 1000)                         # 9 s
  sim.hart_exchange(TimedPort(noise), CMD1, 0.5)
  assert 0.5 + sim.MAX_ANSWER_S <= since_request() < 0.5 + sim.MAX_ANSWER_S + 0.1


def test_long_tag_strips_nul_and_space_padding():
  assert sim.decode_cmd20(b"ABC" + bytes(29))["Long Tag"] == "ABC"
  assert sim.decode_cmd20(b"ABC" + b" " * 29)["Long Tag"] == "ABC"
