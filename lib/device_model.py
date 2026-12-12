"""Qt-free model of the Device tab.

DeviceState holds what the tab knows about the connected device: one value per
field key (filled from the replies of the read commands in READS) and, for the
fields without a value, the reason why. display() turns a field into the text
and tooltip the tab shows. plan_writes() turns the values of an Edit dialog
into the write requests for the groups that changed.
"""
import math
import struct
from dataclasses import dataclass, field

from lib.hart_codec import (decode_packed_ascii, encode_packed_ascii, encode_date,
                            encode_latin1)
from lib.hart_cp import TRANSFER_FUNCTIONS
from lib.hart_tables import (UNIT_CODES, DEVICE_STATUS_BITS, ALARM_SELECTION,
                             WRITE_PROTECT, PHYSICAL_SIGNALING)

DASH = "—"

# Refresh: Cmd0 first (it gives the long address), then the rest as long frames
READS = [
  (0, "DEV Cmd0 - Read Unique Identifier"),
  (7, "DEV Cmd7 - Read Loop Configuration"),
  (12, "DEV Cmd12 - Read Message"),
  (13, "DEV Cmd13 - Read Tag/Descriptor/Date"),
  (14, "DEV Cmd14 - Read PV Transducer Info"),
  (15, "DEV Cmd15 - Read Device Info"),
  (16, "DEV Cmd16 - Read Final Assembly Number"),
  (20, "DEV Cmd20 - Read Long Tag"),
  (50, "DEV Cmd50 - Read Dynamic Variable Assignments"),
  (2, "DEV Cmd2 - Read Loop Current + %"),
  (3, "DEV Cmd3 - Read Dynamic Variables"),
]

# Field keys filled by each read command
FIELDS = {
  0: ("type", "manufacturer", "long_address", "device_id", "phys_signaling", "preambles_req",
      "hart_rev", "device_rev", "software_rev", "hardware_rev", "flags", "preambles_resp",
      "last_dv", "config_change_count", "ext_status"),
  7: ("poll_address", "loop_mode"),
  12: ("message",),
  13: ("tag", "descriptor", "date"),
  14: ("transducer_sn",),
  15: ("alarm", "transfer_function", "range_units", "upper_range", "lower_range", "damping",
       "write_protect"),
  16: ("final_assembly",),
  20: ("long_tag",),
  50: ("pv_code", "sv_code", "tv_code", "qv_code"),
  2: ("loop_ma", "loop_pct"),
  3: ("pv_value", "pv_unit", "sv_value", "sv_unit", "tv_value", "tv_unit", "qv_value", "qv_unit"),
}

# Shortest usable reply data (bytes after the two status bytes)
MIN_LEN = {0: 12, 7: 2, 12: 24, 13: 21, 14: 3, 15: 16, 16: 3, 20: 32, 50: 4, 2: 8, 3: 9}

DYN_VARS = ("pv", "sv", "tv", "qv")


@dataclass
class DeviceState:
  values: dict = field(default_factory=dict)    # field key -> value
  missing: dict = field(default_factory=dict)   # field key -> why it shows "—"
  unique_id: bytes | None = None   # long address as sent: byte 0 masked with 0x3F
  device_status: int | None = None  # second status byte of the latest reply


# ----------------------------------------------------------------- parsers
def _f32(b: bytes) -> float:
  return struct.unpack(">f", b)[0]


def _u(b: bytes) -> int:
  return int.from_bytes(b, "big")


def _c0(p):
  out = {
    "type": _u(p[1:3]), "long_address": bytes(p[1:3]) + bytes(p[9:12]),
    "device_id": _u(p[9:12]), "preambles_req": p[3], "hart_rev": p[4],
    "device_rev": p[5], "software_rev": p[6], "hardware_rev": p[7] >> 3,
    "phys_signaling": p[7] & 0x07, "flags": p[8],
    # HART 7: 16-bit Manufacturer ID in bytes 17-18; older: 8-bit in byte 1
    "manufacturer": _u(p[17:19]) if len(p) >= 19 else p[1],
  }
  if len(p) > 12:
    out["preambles_resp"] = p[12]
  if len(p) > 13:
    out["last_dv"] = p[13]
  if len(p) > 15:
    out["config_change_count"] = _u(p[14:16])
  if len(p) > 16:
    out["ext_status"] = p[16]
  return out


def _c3(p):
  out = {}
  for i, name in enumerate(DYN_VARS):
    off = 4 + 5 * i
    if off + 5 > len(p):
      break
    out[f"{name}_unit"] = p[off]
    out[f"{name}_value"] = _f32(p[off + 1:off + 5])
  return out


PARSERS = {
  0: _c0,
  7: lambda p: {"poll_address": p[0], "loop_mode": p[1]},
  12: lambda p: {"message": decode_packed_ascii(p[:24]).rstrip()},
  13: lambda p: {"tag": decode_packed_ascii(p[0:6]).rstrip(),
                 "descriptor": decode_packed_ascii(p[6:18]).rstrip(),
                 "date": (1900 + p[20], p[19], p[18])},
  14: lambda p: {"transducer_sn": _u(p[0:3])},
  15: lambda p: {"alarm": p[0], "transfer_function": p[1], "range_units": p[2],
                 "upper_range": _f32(p[3:7]), "lower_range": _f32(p[7:11]),
                 "damping": _f32(p[11:15]), "write_protect": p[15]},
  16: lambda p: {"final_assembly": _u(p[0:3])},
  20: lambda p: {"long_tag": p[:32].decode("latin-1").rstrip(" \x00")},
  50: lambda p: {f"{n}_code": p[i] for i, n in enumerate(DYN_VARS)},
  2: lambda p: {"loop_ma": _f32(p[0:4]), "loop_pct": _f32(p[4:8])},
  3: _c3,
}


def apply_reply(state: DeviceState, cmd: int, payload: bytes, status_text: str) -> bool:
  """Store the fields of one read reply. payload = data after the status
  bytes (b"" when there was no usable reply). status_text = why the fields
  are missing when the reply is not usable (e.g. "RC 64 Command not
  implemented", "No response"); empty -> "unexpected CmdN reply (n bytes)".
  Returns True if the reply had the command's data."""
  if cmd not in PARSERS:
    return False
  keys, p = FIELDS[cmd], bytes(payload)
  if len(p) < MIN_LEN[cmd] or (cmd == 0 and p[0] != 254):
    reason = status_text or f"unexpected Cmd{cmd} reply ({len(p)} bytes)"
    for k in keys:
      state.values.pop(k, None)
      state.missing[k] = reason
    if cmd == 0:
      state.unique_id = None      # no device answered: writes must not go to the old one
    return False
  got = PARSERS[cmd](p)
  absent = f"not in the Cmd0 reply ({len(p)} bytes)" if cmd == 0 else f"not in the Cmd{cmd} reply"
  for k in keys:
    if k in got:
      state.values[k] = got[k]
      state.missing.pop(k, None)
    else:
      state.values.pop(k, None)
      state.missing[k] = absent
  if cmd == 0:
    state.unique_id = bytes([p[1] & 0x3F, p[2]]) + p[9:12]
  return True


# ----------------------------------------------------------------- display
CODED = {
  "alarm": ALARM_SELECTION, "transfer_function": TRANSFER_FUNCTIONS,
  "write_protect": WRITE_PROTECT, "phys_signaling": PHYSICAL_SIGNALING,
  "range_units": UNIT_CODES, **{f"{n}_unit": UNIT_CODES for n in DYN_VARS},
}


def wire_address(long_address: bytes, master_type: str) -> bytes:
  """The 5 address bytes of a request: the top 2 bits of byte 0 become the
  master bit (1 = primary) and the burst bit (0 in requests)."""
  master = 0x80 if master_type == "primary" else 0x00
  return bytes([master | (long_address[0] & 0x3F)]) + bytes(long_address[1:])


def _hex(data: bytes) -> str:
  return " ".join(f"{b:02X}" for b in data)


def display(state: DeviceState, key: str, master_type: str = "primary") -> tuple[str, str]:
  """(text, tooltip) of one field."""
  if key == "device_status":
    v = state.device_status
    if v is None:
      return DASH, "not read yet"
    names = [name for bit, name in DEVICE_STATUS_BITS.items() if v & bit]
    return f"0x{v:02X}", ", ".join(names) or "no bits set"
  if key in state.missing:
    return DASH, state.missing[key]
  if key not in state.values:
    return DASH, "not read yet"
  v = state.values[key]
  if isinstance(v, float):
    if math.isnan(v):
      return DASH, "not applicable (NaN)"
    text = f"{v:.6g}"
    if key == "damping":
      text += " s"
    elif key in ("upper_range", "lower_range") and "range_units" in state.values:
      units = state.values["range_units"]
      text += " " + UNIT_CODES.get(units, str(units))
    return text, ""
  if key in CODED:
    return CODED[key].get(v, str(v)), f"code {v}"
  if key == "type":
    return f"0x{v:04X}", ""
  if key == "manufacturer":
    return (f"0x{v:04X}" if v > 0xFF else f"0x{v:02X}"), ""
  if key in ("flags", "ext_status"):
    return f"0x{v:02X}", ""
  if key == "device_id":
    return f"{v} (0x{v:06X})", ""
  if key == "long_address":
    return _hex(v), f"Sent as {_hex(wire_address(v, master_type))} ({master_type} master)"
  if key == "date":
    return f"{v[0]:04d}-{v[1]:02d}-{v[2]:02d}", ""
  if key == "loop_mode":
    return ("Enabled" if v else "Disabled"), ""
  return str(v), ""


# ----------------------------------------------------------------- writes
WRITE_LABELS = {
  17: "DEV Cmd17 - Write Message",
  18: "DEV Cmd18 - Write Tag/Descriptor/Date",
  19: "DEV Cmd19 - Write Final Assembly Number",
  22: "DEV Cmd22 - Write Long Tag",
}

# Field keys written together, in send order
WRITE_GROUPS = [
  (18, ("tag", "descriptor", "date")),
  (17, ("message",)),
  (19, ("final_assembly",)),
  (22, ("long_tag",)),
]

PACKED_KEYS = ("tag", "descriptor", "message")


def packed_ascii_ok(text: str) -> bool:
  """True if HART Packed ASCII can hold the text (upper-cased: 0x20-0x5F)."""
  return all(0x20 <= ord(ch) <= 0x5F for ch in text.upper())


def _packed(text: str, max_chars: int, name: str) -> str:
  """The text as stored: upper case (counted after upper-casing: "ß" -> "SS")."""
  if not packed_ascii_ok(text):
    bad = "".join(sorted({ch for ch in text if not packed_ascii_ok(ch)}))
    raise ValueError(f"{name}: Packed ASCII cannot hold {bad!r} (A-Z, 0-9, space, punctuation)")
  stored = text.upper().rstrip()
  if len(stored) > max_chars:
    raise ValueError(f"{name}: at most {max_chars} characters")
  return stored


def _u24(n: int, name: str) -> bytes:
  if not 0 <= n <= 0xFFFFFF:
    raise ValueError(f"{name}: 0 to 16777215")
  return n.to_bytes(3, "big")


def _cmd18(tag, descriptor, date):
  year, month, day = date
  if not 1900 <= year <= 2155:
    raise ValueError("Date: year 1900 to 2155")
  return (encode_packed_ascii(_packed(tag, 8, "Tag"), 6)
          + encode_packed_ascii(_packed(descriptor, 16, "Descriptor"), 12)
          + encode_date(day, month, year))


def _cmd22(long_tag):
  long_tag = long_tag.rstrip()
  if len(long_tag) > 32:
    raise ValueError("Long Tag: at most 32 characters")
  try:
    long_tag.encode("latin-1")
  except UnicodeEncodeError:
    raise ValueError("Long Tag: Latin-1 characters only") from None
  return encode_latin1(long_tag, 32)


ENCODERS = {
  17: lambda message: encode_packed_ascii(_packed(message, 32, "Message"), 24),
  18: _cmd18,
  19: lambda n: _u24(n, "Final Assembly No."),
  22: _cmd22,
}


def build_write(cmd: int, *values) -> bytes:
  """Request data of a write command. Raises ValueError on bad input."""
  if cmd not in ENCODERS:
    raise ValueError(f"Cmd{cmd}: not a write of the Device tab")
  return ENCODERS[cmd](*values)


def _norm(key, v):
  """Compare form: what the device would store."""
  if key in PACKED_KEYS:
    return v.upper().rstrip()
  if key == "long_tag":
    return v.rstrip(" \x00")
  return v


def plan_writes(state: DeviceState, edits: dict) -> list[tuple[int, bytes, str]]:
  """(cmd, data, label) for every write group with a field in `edits` that
  differs from the device's value (unknown = differs). The group's other
  fields come from `edits`, else from the device. Raises ValueError on bad
  input or when a field of a changed group is unknown."""
  out = []
  for cmd, keys in WRITE_GROUPS:
    changed = any(k in edits and (k not in state.values
                                  or _norm(k, edits[k]) != _norm(k, state.values[k]))
                  for k in keys)
    if not changed:
      continue
    args = []
    for k in keys:
      if k in edits:
        args.append(edits[k])
      elif k in state.values:
        args.append(state.values[k])
      else:
        raise ValueError(f"{k.replace('_', ' ')} unknown - press Refresh first")
    out.append((cmd, build_write(cmd, *args), WRITE_LABELS[cmd]))
  return out


def result_text(cmd: int, rc: int | None, status_text: str) -> str:
  """One write's result for the status line."""
  if rc is None:
    return f"Cmd{cmd}: {status_text}"
  if rc == 0:
    return f"Cmd{cmd}: OK"
  return f"Cmd{cmd}: RC {rc} {status_text}"
