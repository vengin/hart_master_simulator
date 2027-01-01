"""The real BUOS firmware as the device under test.

The firmware repository has a board emulator (dev/buos_src/emu): the production
sources compiled for the PC, a simulated board and virtual time. This module puts
it behind the serial port functions that the simulator uses, so a scenario of one
minute takes about a second.

BUOS_SRC (environment variable) selects the firmware tree; default:
../solar481/dev/buos_src next to this repository. The emulator is built with setuptools
and the MSVC Build Tools.
"""
import contextlib
import io
import os
import re
import sys

from fake_slave import VirtualClock

HERE = os.path.dirname(os.path.abspath(__file__))
BUOS_SRC = os.path.abspath(os.environ.get("BUOS_SRC") or
                           os.path.join(HERE, "..", "..", "solar481", "dev", "buos_src"))

SPEED_HZ = 5000                 # half of the rated speed: normal operation


class FirmwareError(Exception):
  """The compiler or the linker rejected the firmware."""


def load_emulator():
  """Import buos_emu; its firmware library is built if a source is newer.
  Raises ImportError (no emulator there), RuntimeError (nothing to build it with)
  or FirmwareError (the firmware does not compile)."""
  path, no_bytecode = list(sys.path), sys.dont_write_bytecode
  sys.path.insert(0, os.path.join(BUOS_SRC, "emu"))
  sys.dont_write_bytecode = True                    # leave no files in the firmware tree
  output = io.StringIO()                            # the build prints its reasons
  try:
    with contextlib.redirect_stdout(output):
      import buos_emu
      buos_emu.build_emu.ensure_built()
  except RuntimeError as ex:
    text = output.getvalue()
    rejected = re.search(r"\berror (C|LNK)\d+", text)
    raise (FirmwareError if rejected else RuntimeError)(f"{ex}\n{text}") from None
  finally:
    sys.path[:], sys.dont_write_bytecode = path, no_bytecode
  print(output.getvalue(), end="")
  return buos_emu


class BoardClock(VirtualClock):
  """The simulator's clock is the board's: while it waits, the firmware runs."""
  def __init__(self, emu):
    self._emu = emu

  def perf_counter(self):
    return self._emu.now

  def sleep(self, seconds):
    self._emu.run_for(max(seconds, 0))


class EmulatedBoard:
  """A BUOS with set points and, unless identity=False, a serial number, powered for
  more than 30 s: without a speed signal (speed_hz=0, as on the certification bench)
  Cmd48 reports that from the start."""
  is_open = True

  def __init__(self, buos_emu, identity=True, speed_hz=0):
    self.emu, self._hart, self._rx = buos_emu.BuosEmulator(build=False), buos_emu.HART, b""
    self.clock = BoardClock(self.emu)
    self.emu.run_for(0.3)
    self.emu.osm_program_setpoints(rated_hz=2 * SPEED_HZ, overspeed=11000, open_probe=1000, health=5000,
                                   part_number="1234567", dash_number="01")
    if identity:
      self.emu.osm_identity_write(67145, 481600)
    self.emu.set_speed(speed_hz)
    self.emu.run_for(32)

  def close(self):
    self.emu.close()

  # ------------------------------------------------------------ serial port
  def write(self, frame):
    self.emu.write(self._hart, bytes(frame))
    return len(frame)

  def flush(self):
    pass

  def reset_input_buffer(self):
    self.emu.read(self._hart)
    self._rx = b""

  @property
  def in_waiting(self):
    self._rx += self.emu.read(self._hart)
    return len(self._rx)

  def read(self, n):
    data, self._rx = self._rx[:n], self._rx[n:]
    return data

  # --------------------------------------------------------------- operator
  def operator(self, text):
    """Does what the prompt of a manual step asks for."""
    if text.startswith("Remove power from the device for at least"):
      self.emu.power_cycle(5.0)
    elif text.startswith("Remove power"):
      self.emu.power_off()
    elif text.startswith("Restore power"):
      self.emu.power_on()
      self.emu.run_for(3)
    elif text.startswith("Change a condition"):
      self.emu.set_speed(0)
      self.emu.run_for(35)
    else:
      raise AssertionError("unknown prompt: " + text)
