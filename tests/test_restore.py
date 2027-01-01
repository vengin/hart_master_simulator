"""A scenario leaves the device as it found it: also after a lost frame, an ABORT at any
moment or a Cancel by the operator."""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import hart_master_simulator as sim  # noqa: E402
from lib.scenarios import RESTORE_FROM, SCENARIOS  # noqa: E402
from fake_slave import FakeSlave, UNIQUE_ADDR, VirtualClock  # noqa: E402
from test_simulator import operator, scenario  # noqa: E402

CONFIG = ("poll", "loop", "tag", "desc", "date", "msg", "fan", "long_tag", "tsn", "pre")


def config(slave):
  """What the scenarios may change and must put back; no Configuration Changed left either."""
  return {key: slave.ram[key] for key in CONFIG}, slave.ram["ccflag"]


class LineClock(VirtualClock):
  """Virtual time with one alarm: `action` is called as soon as the time `at` has passed."""
  at = action = None

  def sleep(self, seconds):
    super().sleep(seconds)
    if self.at is not None and self.now >= self.at:
      self.at = None
      self.action()


class Line(FakeSlave):
  """The device behind a real line: an answer takes its time, and a request sent meanwhile
  collides with it. lose = "request", "reply" or "check byte": spoils the next exchange."""
  ANSWER_AFTER_S, CHAR_S = 0.047, sim.HART_BITS_PER_CHAR / sim.HART_BAUD
  lose = on_write = None

  def __init__(self, clock):
    super().__init__(poll_addr=7)
    self.line_clock, self.answer, self.begin, self.taken = clock, b"", 0.0, 0
    # nothing that a scenario could leave behind by chance
    self.ram.update(loop=0, pre=7, tsn=b"\x00\x00\x09")
    self._save()

  def _arrived(self):
    return min(max(int((self.line_clock.now - self.begin) / self.CHAR_S), 0), len(self.answer))

  def write(self, frame):
    if self.on_write:
      self.on_write(frame)
    lose, self.lose = self.lose, None
    if self._arrived() < len(self.answer) or lose == "request":
      return len(frame)
    self.rx_buf = b""
    super().write(frame)
    self.answer, self.taken = b"" if lose == "reply" else self.rx_buf, 0
    if lose == "check byte" and self.answer:
      self.answer = self.answer[:-1] + bytes([self.answer[-1] ^ 0x55])
    self.begin = self.line_clock.now + sim.frame_tx_time_s(frame) + self.ANSWER_AFTER_S
    return len(frame)

  @property
  def in_waiting(self):
    return self._arrived() - self.taken

  def read(self, n):
    data = self.answer[self.taken:self.taken + min(n, self.in_waiting)]
    self.taken += len(data)
    return data

  def reset_input_buffer(self):
    self.taken = self._arrived()


@pytest.fixture
def clock(monkeypatch):
  clock = LineClock()
  monkeypatch.setattr(sim, "time", clock)
  monkeypatch.setattr(sim.ScenarioRunner, "_sleep",
                      lambda self, s: None if self._wake_evt.is_set() else clock.sleep(s))
  return clock


def run(prefix, slave, on_started=None, on_prompt=None):
  """Run a scenario; the GUI already knows the device. on_started(runner, step index).
  on_prompt(text) -> OK (True) or Cancel. Returns {step index: (ok, reason)}."""
  runner = sim.ScenarioRunner(port=slave, steps=SCENARIOS[scenario(prefix)]["steps"],
                              unique_id=UNIQUE_ADDR, poll_addr=slave.default_poll)
  results, errors = {}, []
  runner.step_result.connect(lambda i, ok, reason: results.__setitem__(i, (ok, reason)))
  if on_started:
    runner.step_started.connect(lambda i, label, note: on_started(runner, i))

  def prompt(i, text):
    try:
      ok = on_prompt(text) if on_prompt else operator(slave, text) is None
    except Exception as ex:                # raised in a Qt slot it would end the whole test run
      errors.append(ex)
      ok = False
    runner.confirm_manual(ok)
  runner.manual_prompt.connect(prompt)
  runner.run()
  assert not errors, errors
  return results


def steps_of(prefix):
  return SCENARIOS[scenario(prefix)]["steps"]


def restore_steps(prefix):
  return [i for i, st in enumerate(steps_of(prefix)) if st.get("restore")]


@pytest.mark.parametrize("prefix", RESTORE_FROM)
def test_nothing_is_left_after_an_undisturbed_run(clock, prefix):
  slave = Line(clock)
  before = config(slave)
  results = run(prefix, slave)
  assert all(ok for ok, _reason in results.values()), results
  assert config(slave) == before


# ---------------------------------------------------------------- lost frames
@pytest.mark.parametrize("lose", ["request", "reply", "check byte"])
@pytest.mark.parametrize("prefix", RESTORE_FROM)
def test_one_lost_frame_leaves_no_test_value(clock, prefix, lose):
  # A value that could not be read must not be overwritten; a lost restore request is repeated
  left = {}
  for i, st in enumerate(steps_of(prefix)):
    if "save_as" in st or st.get("restore"):
      slave = Line(clock)
      before = config(slave)
      run(prefix, slave, on_started=lambda runner, k: setattr(slave, "lose", lose) if k == i else None)
      if config(slave) != before:
        left[st["label"]] = [key for key in CONFIG if config(slave)[0][key] != before[0][key]] or "ccflag"
  assert not left


# --------------------------------------------------------------------- ABORT
@pytest.mark.parametrize("delay", [0.03, 0.15], ids=["before the answer", "during the answer"])
@pytest.mark.parametrize("prefix, label", {
  "11": "Cmd16 - read back final assembly number",
  "12": "Cmd0 secondary - Config Changed clear",
  "17": "[3.17 UAL048A] Cmd48 - 10 of 10",
  "18": "Cmd0 secondary - Config Changed still set",
  "19": "Cmd0 short addr 5 - answers",
  "20": "[NI] Cmd2 - device still answers, loop current not fixed",
  "21": "[DLL035] Cmd3 - 18 preambles, answer 1 of 10",
  "22": "[UAL003C] Cmd7 - signaling off",
  "23": "[UAL038A] Cmd0 - counter, Configuration Changed set",
}.items())
def test_abort_while_an_answer_is_on_its_way(clock, prefix, label, delay):
  slave = Line(clock)
  before = config(slave)
  at = [st["label"] for st in steps_of(prefix)].index(label)

  def started(runner, i):
    def written(frame):
      slave.on_write = None
      clock.at, clock.action = clock.now + sim.frame_tx_time_s(frame) + delay, runner.abort
    if i == at:
      slave.on_write = written
  results = run(prefix, slave, on_started=started)
  assert results[at] == (False, "aborted")
  assert sorted(i for i in results if i > at) == restore_steps(prefix)
  assert all(results[i][0] for i in restore_steps(prefix)), results
  assert config(slave) == before


@pytest.mark.parametrize("prefix", RESTORE_FROM)
def test_abort_at_a_restore_step_does_not_skip_it(clock, prefix):
  for at in restore_steps(prefix):
    slave = Line(clock)
    before = config(slave)
    results = run(prefix, slave, on_started=lambda runner, i: runner.abort() if i == at else None)
    assert all(results[i][0] for i in restore_steps(prefix)), results[at]
    assert config(slave) == before


@pytest.mark.parametrize("prefix", ["18", "19", "23"])
def test_abort_after_cancel_does_not_disturb_the_restore_steps(clock, prefix):
  # Cancel at the first prompt, then ABORT while a restore request is waiting for its answer
  for at in restore_steps(prefix):
    slave = Line(clock)
    before = config(slave)

    def started(runner, i):
      if i == at:
        clock.at, clock.action = clock.now + 0.35, runner.abort
    results = run(prefix, slave, on_started=started, on_prompt=lambda text: False)
    assert all(results[i][0] for i in restore_steps(prefix)), results[at]
    assert config(slave) == before


def test_abort_just_before_a_prompt_does_not_wait_for_the_operator(clock):
  prompts = []
  at = next(i for i, st in enumerate(steps_of("23")) if "manual" in st)
  results = run("23", Line(clock), on_started=lambda runner, i: runner.abort() if i == at else None,
                on_prompt=lambda text: prompts.append(text) or True)
  assert not prompts and results[at][0] is False


def test_disconnect_stops_a_restore_step_at_once(clock):
  slave = Line(clock)
  at = restore_steps("17")[2]
  results = run("17", slave, on_started=lambda runner, i: runner.abort(restore=False) if i == at else None)
  assert max(results) == at and results[at] == (False, "aborted")


def test_abort_does_not_wait_long_for_a_silent_device(clock):
  # Timeout in the GUI up to 10 s; an answer that has not begun after 256 ms does not come
  slave = Line(clock)
  slave.power_off()
  runner = sim.ScenarioRunner(port=slave, steps=steps_of("1"), unique_id=UNIQUE_ADDR, poll_addr=0, timeout=10.0)
  clock.at, clock.action = 1.0, runner.abort
  runner.run()
  assert clock.now < 1.5


# -------------------------------------------------------------------- Cancel
@pytest.mark.parametrize("prefix", ["18", "19", "23"])
def test_cancel_while_the_power_is_still_off(clock, prefix):
  # The restore steps wait until the operator has given the device its power back
  slave = Line(clock)
  before = config(slave)
  prompts = []

  def cancel(text):
    prompts.append(text)
    slave.power_off()
    clock.at, clock.action = clock.now + 15.0, slave.power_on
    return False
  results = run(prefix, slave, on_prompt=cancel)
  assert len(prompts) == 1 and all(results[i][0] for i in restore_steps(prefix)), results
  assert config(slave) == before
