"""The time that a scenario takes, estimated from its steps before it runs."""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import hart_master_simulator as sim  # noqa: E402
from lib.scenarios import SCENARIOS  # noqa: E402
from fake_slave import UNIQUE_ADDR  # noqa: E402
from test_restore import Line, clock  # noqa: E402,F401  (clock is a fixture)
from test_simulator import operator  # noqa: E402


def real_s(clock, name, preambles, timeout):
  """Duration at a device behind a real line; the operator loses no time."""
  slave = Line(clock)
  runner = sim.ScenarioRunner(port=slave, steps=SCENARIOS[name]["steps"], unique_id=UNIQUE_ADDR,
                              poll_addr=slave.default_poll, preambles=preambles, timeout=timeout)
  runner.manual_prompt.connect(lambda i, text: (operator(slave, text), runner.confirm_manual(True)))
  begin = clock.now
  runner.run()
  return clock.now - begin


@pytest.mark.parametrize("preambles, timeout", [(5, 2.0), (5, 0.5), (20, 2.0)])
def test_estimated_times_are_close_to_the_real_ones(clock, preambles, timeout):
  total = total_real = 0
  for name, scn in SCENARIOS.items():
    real = real_s(clock, name, preambles, timeout)
    estimate = sum(sim.step_time_s(st, preambles, timeout, Line(clock).default_poll)
                   for st in scn["steps"])
    assert estimate == pytest.approx(real, rel=0.08, abs=1.5), name
    total, total_real = total + estimate, total_real + real
  assert total == pytest.approx(total_real, rel=0.03)


def test_times_are_shown_in_minutes_and_seconds():
  assert [sim.min_s(s) for s in (0, 7.4, 59.6, 83, 3900)] == ["0:00", "0:07", "1:00", "1:23", "65:00"]


def test_estimated_times_are_rounded_to_5_seconds():
  assert [sim.about(s) for s in (0.4, 7.2, 62, 197.3)] == ["~0:05", "~0:05", "~1:00", "~3:15"]
