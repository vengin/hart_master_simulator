"""Offline tests of lib/device_model.py (the Device tab's Qt-free model) and
lib/hart_tables.py (HART code tables shared by the GUI and lib modules).

Run:  python -m pytest -q tests
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import hart_master_simulator as sim  # noqa: E402
from lib import hart_tables  # noqa: E402


def test_tables_shared_with_main_script():
  assert sim.UNIT_CODES is hart_tables.UNIT_CODES
  assert sim.DEVICE_STATUS_BITS is hart_tables.DEVICE_STATUS_BITS
  assert sim.ALARM_SELECTION is hart_tables.ALARM_SELECTION
  assert sim.WRITE_PROTECT is hart_tables.WRITE_PROTECT
  assert hart_tables.UNIT_CODES[57] == "%" and hart_tables.WRITE_PROTECT[251] == "None"
  assert hart_tables.PHYSICAL_SIGNALING[0] == "Bell 202 Current"
