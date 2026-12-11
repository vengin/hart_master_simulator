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


# --- reading replies (Task 2) ------------------------------------------------

import struct  # noqa: E402

from lib.device_model import DeviceState, apply_reply, display  # noqa: E402
from lib.hart_codec import encode_packed_ascii  # noqa: E402
from lib.hart_cp import NAN_BYTES  # noqa: E402


def f32(v):
  return struct.pack(">f", v)


# HART 7 Cmd0 of the BUOS: Expanded Device Type E78B, Device ID 01 23 45,
# HW rev 5 / Bell 202 Current, config change count 137, Manufacturer 61F6
C0 = bytes([254, 0xE7, 0x8B, 5, 7, 1, 29, 5 << 3, 0, 0x01, 0x23, 0x45,
            5, 3, 0x00, 0x89, 0, 0x61, 0xF6, 0x61, 0xF6, 1])
UID = bytes([0x27, 0x8B, 0x01, 0x23, 0x45])
C13 = (encode_packed_ascii("BUOS_481", 6) + encode_packed_ascii("SOME DESCRIPTOR", 12)
       + bytes([27, 11, 126]))
C12 = encode_packed_ascii("BUOS HART7 SLAVE DEVICE DEMO", 24)
C15 = bytes([0, 0, 57]) + f32(120) + f32(0) + f32(0) + bytes([251, 250, 0])
C3 = (f32(4) + bytes([57]) + f32(0) + bytes([57]) + f32(90) + bytes([57]) + f32(10)
      + bytes([52]) + f32(0.0109))


def _text(s, key):
  return display(s, key)[0]


def test_cmd0_hart7_fields():
  s = DeviceState()
  assert apply_reply(s, 0, C0, "Success") is True
  assert _text(s, "type") == "0xE78B"
  assert _text(s, "manufacturer") == "0x61F6"
  assert _text(s, "long_address") == "E7 8B 01 23 45"
  assert _text(s, "device_id") == "74565 (0x012345)"
  assert _text(s, "phys_signaling") == "Bell 202 Current"
  assert _text(s, "software_rev") == "29"
  assert _text(s, "hardware_rev") == "5"
  assert _text(s, "config_change_count") == "137"
  assert display(s, "long_address")[1] == "Sent as A7 8B 01 23 45 (primary master)"
  assert display(s, "long_address", "secondary")[1] == "Sent as 27 8B 01 23 45 (secondary master)"
  assert s.unique_id == UID


def test_cmd0_hart5_reply():
  s = DeviceState()
  assert apply_reply(s, 0, C0[:12], "Success") is True
  assert _text(s, "manufacturer") == "0xE7"
  assert display(s, "preambles_resp") == ("—", "not in the Cmd0 reply (12 bytes)")
  assert s.unique_id == UID


def test_cmd0_without_254_is_unusable():
  s = DeviceState()
  assert apply_reply(s, 0, bytes(12), "Success") is False
  assert s.unique_id is None
  assert _text(s, "type") == "—"


def test_failed_command_marks_its_fields():
  s = DeviceState()
  assert apply_reply(s, 14, bytes([0, 0, 7]) + bytes(13), "Success") is True
  assert _text(s, "transducer_sn") == "7"
  assert apply_reply(s, 14, b"", "RC 64 Command not implemented") is False
  assert display(s, "transducer_sn") == ("—", "RC 64 Command not implemented")


def test_not_read_yet():
  assert display(DeviceState(), "tag") == ("—", "not read yet")


def test_strings_and_date():
  s = DeviceState()
  assert apply_reply(s, 13, C13, "Success")
  assert _text(s, "tag") == "BUOS_481"
  assert _text(s, "descriptor") == "SOME DESCRIPTOR"
  assert _text(s, "date") == "2026-11-27"
  assert apply_reply(s, 12, C12, "Success")
  assert _text(s, "message") == "BUOS HART7 SLAVE DEVICE DEMO"
  assert apply_reply(s, 20, b"ABC" + bytes(29), "Success")
  assert _text(s, "long_tag") == "ABC"


def test_cmd15_codes_and_units():
  s = DeviceState()
  assert apply_reply(s, 15, C15, "Success")
  assert _text(s, "alarm") == "High"
  assert _text(s, "transfer_function") == "Linear"
  assert _text(s, "upper_range") == "120 %"
  assert _text(s, "lower_range") == "0 %"
  assert _text(s, "damping") == "0 s"
  assert _text(s, "write_protect") == "None"
  apply_reply(s, 15, bytes([99]) + C15[1:], "Success")
  assert display(s, "alarm") == ("99", "code 99")


def test_cmd3_values_units_nan():
  s = DeviceState()
  assert apply_reply(s, 3, C3, "Success")
  assert _text(s, "pv_value") == "0"
  assert _text(s, "sv_value") == "90"
  assert _text(s, "tv_value") == "10"
  assert _text(s, "qv_value") == "0.0109"
  assert _text(s, "qv_unit") == "h"
  assert apply_reply(s, 3, C3[:9], "Success")
  assert display(s, "sv_value") == ("—", "not in the Cmd3 reply")
  assert apply_reply(s, 3, f32(4) + bytes([250]) + NAN_BYTES, "Success")
  assert display(s, "pv_value") == ("—", "not applicable (NaN)")


def test_small_commands():
  s = DeviceState()
  assert apply_reply(s, 2, f32(4) + f32(0), "Success")
  assert _text(s, "loop_ma") == "4" and _text(s, "loop_pct") == "0"
  assert apply_reply(s, 7, bytes([0, 1]), "Success")
  assert _text(s, "poll_address") == "0" and _text(s, "loop_mode") == "Enabled"
  assert apply_reply(s, 50, bytes([0, 1, 2, 3]), "Success")
  assert _text(s, "qv_code") == "3"
  assert apply_reply(s, 16, bytes(3), "Success")
  assert _text(s, "final_assembly") == "0"


def test_device_status_display():
  s = DeviceState()
  s.device_status = 0x40
  assert display(s, "device_status") == ("0x40", "Configuration changed")
