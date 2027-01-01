"""Every scenario against the real BUOS firmware (emu_port.py). Skipped where the
firmware tree, or the compiler to build its emulator, is missing; firmware that
does not compile is an error.

The emulator passes bytes, not a modulated signal: response preambles that a receiver
loses, or a false one that it adds (DLL035), cannot show here."""
import os
import sys
import tempfile
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import emu_port  # noqa: E402
import hart_master_simulator as sim  # noqa: E402
from lib.scenarios import SCENARIOS  # noqa: E402
from test_simulator import failures, run_scenario, scenario  # noqa: E402

# Software revision (Cmd0) -> steps that fail on it, as the HART Test System found
KNOWN_FAULTS = {
  36: {"[UAL038B] Cmd38 - counter -2", "[UAL038B] Cmd38 - counter +1", "[UAL048B] Cmd48 - 1 byte"},
}


@pytest.fixture(scope="module")
def buos_emu(tmp_path_factory):
  # An emulator loads a copy of its library from the temp folder and first deletes
  # the copies of others there: a folder of our own keeps parallel runs apart
  keep, tempfile.tempdir = tempfile.tempdir, str(tmp_path_factory.mktemp("emulator"))
  try:
    try:
      module = emu_port.load_emulator()
    except (ImportError, RuntimeError) as ex:
      pytest.skip(f"no BUOS emulator in {emu_port.BUOS_SRC}: {ex}")
    yield module
  finally:
    tempfile.tempdir = keep


@pytest.fixture
def make_board(buos_emu, monkeypatch):
  """make_board(...) -> EmulatedBoard; the simulator's waits advance its time."""
  boards = []

  def make(**kw):
    board = emu_port.EmulatedBoard(buos_emu, **kw)
    boards.append(board)
    monkeypatch.setattr(sim, "time", board.clock)
    monkeypatch.setattr(sim.ScenarioRunner, "_sleep", lambda self, s: board.clock.sleep(s))
    return board
  yield make
  for board in boards:
    board.close()


def failed_steps(name, board, on_manual=lambda b, text: b.operator(text)):
  """{label: reason} of the failed steps; the operator does what the prompts say."""
  _ok, _fail, results = run_scenario(name, board, on_manual=on_manual)
  assert len(results) == len(SCENARIOS[name]["steps"])
  return {label: reason for _i, label, reason in failures(results)}


def known_faults(name, board):
  """Labels of the scenario's steps that must fail on this firmware."""
  raw, _latency, _wire = sim.hart_exchange(board, sim.build_short_frame(0, 0), 2.0)
  software_revision = sim.parse_response(raw)["payload"][6]
  return KNOWN_FAULTS.get(software_revision, set()) & {st["label"] for st in SCENARIOS[name]["steps"]}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_scenario_on_the_firmware(make_board, name):
  board = make_board()
  known = known_faults(name, board)
  failed = failed_steps(name, board)
  assert set(failed) == known, failed


@pytest.mark.parametrize("prefix", ["17", "20", "22", "23"])
def test_scenario_on_the_firmware_with_a_speed_signal(make_board, prefix):
  # live values instead of zero; in 23 the operator disconnects the signal
  board = make_board(speed_hz=emu_port.SPEED_HZ)
  known = known_faults(scenario(prefix), board)
  failed = failed_steps(scenario(prefix), board)
  assert set(failed) == known, failed


def test_scenario_23_allows_15_s_after_the_power_up(make_board):
  # as its prompt says: 30 s after the start the firmware reports the missing speed
  # signal, and the status bytes must have been confirmed before that
  def slow_operator(b, text):
    b.operator(text)
    if text.startswith("Restore power"):
      b.emu.run_for(12)                             # 3 s are in operator()
  board = make_board()
  known = known_faults(scenario("23"), board)
  failed = failed_steps(scenario("23"), board, slow_operator)
  assert set(failed) == known, failed


@pytest.mark.parametrize("output, error", [
  ("main.c(12): error C2065: 'x': undeclared identifier", emu_port.FirmwareError),
  ("main.obj : error LNK2019: unresolved external symbol x", emu_port.FirmwareError),
  ("error: Microsoft Visual C++ 14.0 or greater is required.", RuntimeError),
  ("ModuleNotFoundError: No module named 'setuptools'", RuntimeError),
])
def test_firmware_that_does_not_compile_is_no_reason_to_skip(monkeypatch, output, error):
  def ensure_built():
    print(output)
    raise RuntimeError("emulator build failed")
  monkeypatch.setitem(sys.modules, "buos_emu",
                      SimpleNamespace(build_emu=SimpleNamespace(ensure_built=ensure_built)))
  with pytest.raises(error) as ex:
    emu_port.load_emulator()
  assert output in str(ex.value)
  assert not issubclass(emu_port.FirmwareError, (ImportError, RuntimeError))        # these skip


def test_unit_without_a_serial_number_fails_only_ual014(make_board):
  # the certification unit: Device ID 0 is the only finding of scenario 17
  failed = failed_steps(scenario("17"), make_board(identity=False))
  assert failed and all(label.startswith("[3.14 UAL014]") for label in failed), failed
  assert all("serial number" in reason for reason in failed.values()), failed
