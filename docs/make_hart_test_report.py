"""Build the HART communication functional test report (.docx) from a
HART Master Simulator log, in the style of the BUOS document template.

    python docs/make_hart_test_report.py --log "logs/<log>.txt" --fw X.YY [--out <file.docx>]

Tick "Show preambles" before the run, or the report cannot show the response preambles.
Document number, revision, date and author are set in DOC below. Needs python-docx and
the template docs/BUOS-HWAS-001_HWArchitecture_RevA_2026-11-12.docx, which is not in the
repository (--template to use another).

Every frame is decoded again here, byte by byte, and every checksum is
re-computed, independent of the verdicts written by the simulator.

The scenario descriptions in the report are the present ones: for an old log, run
the repository version that recorded it (a scenario whose steps have changed since
gets no description, and the program says so).
"""
import argparse
import copy
import datetime
import hashlib
import os
import re
import struct
import sys

import docx
from docx.enum.text import WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from lib.hart_codec import decode_packed_ascii                    # noqa: E402
from hart_master_simulator import (UNIT_CODES, response_code_text,   # noqa: E402
                                   COMM_STATUS_BITS, DEVICE_STATUS_BITS,
                                   KNOWN_MANUFACTURERS_16, request_start)
from lib import scenarios as SCN                                  # noqa: E402

TOOL = "HART Master Simulator v1.4.0"

# --------------------------------------------------------------- doc settings
DOC = {
  "number": "BUOS-FTR-001",
  "rev": "A",
  "date": "2026-12-09",
  "title": "HART Communication Functional Test Report",
  "subtitle": "HART command request/response record – unit functional testing, firmware V{fw}",
  "status": "Released for review",
  "phase": "Verification – unit functional test (BUOS-TP-001)",
  "tuv_items": "To be assigned",
  "author_role": "Author (Firmware / Test)",
  "author_name": "Anton Makarevich",
}

OLD = {"number": "BUOS-HWAS-001", "date": "2026-11-12",
       "title": "Hardware Architecture Specification"}

# --------------------------------------------------------------- HART tables
CMD_NAMES = {
  0: "Read Unique Identifier", 1: "Read Primary Variable",
  2: "Read Loop Current and Percent of Range",
  3: "Read Dynamic Variables and Loop Current", 6: "Write Polling Address",
  7: "Read Loop Configuration", 8: "Read Dynamic Variable Classifications",
  9: "Read Device Variables with Status",
  11: "Read Unique Identifier Associated with Tag", 12: "Read Message",
  13: "Read Tag, Descriptor, Date",
  14: "Read Primary Variable Transducer Information",
  15: "Read Device Information", 16: "Read Final Assembly Number",
  17: "Write Message", 18: "Write Tag, Descriptor, Date",
  19: "Write Final Assembly Number", 20: "Read Long Tag",
  21: "Read Unique Identifier Associated with Long Tag", 22: "Write Long Tag",
  33: "Read Device Variables", 34: "Write Primary Variable Damping Value",
  35: "Write Primary Variable Range Values",
  36: "Set Primary Variable Upper Range Value",
  37: "Set Primary Variable Lower Range Value",
  38: "Reset Configuration Changed Flag", 40: "Enter/Exit Fixed Current Mode",
  41: "Perform Self Test", 43: "Set Primary Variable Zero",
  44: "Write Primary Variable Units", 45: "Trim Loop Current Zero",
  46: "Trim Loop Current Gain", 47: "Write Primary Variable Transfer Function",
  48: "Read Additional Device Status",
  49: "Write Primary Variable Transducer Serial Number",
  50: "Read Dynamic Variable Assignments",
  51: "Write Dynamic Variable Assignments",
  54: "Read Device Variable Information",
  59: "Write Number of Response Preambles",
  99: "(undefined command number)",
  108: "Write Burst Mode Command Number", 109: "Burst Mode Control",
  255: "(undefined command number)",
}
UNIVERSAL = {0, 1, 2, 3, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20,
             21, 22, 38, 48}

def cmd_class(c):
  if c in UNIVERSAL:
    return "Universal"
  if c in (99, 255):
    return "Invalid (negative test)"
  return "Common Practice"

def rc_text(cmd, rc):
  """Response code meaning for this command (hart_rc.py, from the HART spec)."""
  return response_code_text(cmd, rc)

DELIMITERS = {
  0x02: "STX, short (polling) address – master to field device",
  0x82: "STX, long (unique) address – master to field device",
  0x06: "ACK, short (polling) address – field device to master",
  0x86: "ACK, long (unique) address – field device to master",
}
FRAME_TYPES = {1: "BACK", 2: "STX", 6: "ACK"}         # delimiter bits 2-0

def delimiter_text(d):
  """Meaning of a delimiter; the ones of the data link tests from their bits."""
  if d in DELIMITERS:
    return DELIMITERS[d]
  parts = [FRAME_TYPES.get(d & 7, f"reserved frame type {d & 7}"),
           "long (unique) address" if d & 0x80 else "short (polling) address"]
  phys, exp = d >> 3 & 3, d >> 5 & 3
  if phys:
    parts.append(f"physical layer type {phys}")
  if exp:
    parts.append(f"{exp} expansion byte{'s'[:exp - 1]}")
  return ", ".join(parts)

CLASSIFICATION = {0: "Not classified", 64: "Temperature", 65: "Pressure",
                  66: "Volumetric flow", 67: "Velocity", 68: "Volume", 69: "Length",
                  70: "Time", 71: "Mass"}
WP_CODES = {0: "Not write protected", 1: "Write protected", 250: "Not used",
            251: "None (write protect not implemented)"}
TRANSFER = {0: "Linear", 1: "Square root", 250: "Not used", 251: "None"}
PROFILE = {1: "HART process automation device"}
CMD48_BYTES = {6: "Extended device status", 7: "Device operating mode",
               8: "Standardized status 0", 9: "Standardized status 1",
               10: "Analog channel saturated", 11: "Standardized status 2",
               12: "Standardized status 3", 13: "Analog channel fixed"}


# --------------------------------------------------------------- value formats
def f32(b):
  if b == b"\x7f\xa0\x00\x00":
    return "NaN (0x7FA00000, not applicable)"
  v = struct.unpack(">f", b)[0]
  return f"{v:g}"

def unit(b):
  return f"{b[0]} = {UNIT_CODES.get(b[0], 'unknown')}"

def pascii(b):
  return '"' + decode_packed_ascii(b).rstrip() + '"'

def latin(b):
  return '"' + b.decode("latin-1").rstrip() + '"'

def u(b):
  v = int.from_bytes(b, "big")
  return f"{v} (0x{v:06X})" if len(b) == 3 else str(v)

PDS = {0: "bad", 1: "poor accuracy", 2: "fixed (manual)", 3: "good"}
LIMIT = {0: "not limited", 1: "low limited", 2: "high limited", 3: "constant"}

def dvstatus(b):
  v = b[0]
  return (f"0x{v:02X}: process data {PDS[v >> 6]}, {LIMIT[(v >> 4) & 3]}"
          + (", more device variable status available" if v & 8 else "")
          + (f", device-family bits 0x{v & 7:X}" if v & 7 else ""))

def hx(b):
  return "0x" + b.hex().upper()

def date3(b):
  return f"{b[0]:02d}.{b[1]:02d}.{1900 + b[2]} (day.month.year)"

def hwrev(b):
  return f"HW revision {b[0] >> 3}; physical signalling code {b[0] & 7}" + \
         (" (Bell 202 current)" if b[0] & 7 == 0 else "")

def mfr(b):
  v = int.from_bytes(b, "big")
  return f"0x{v:04X} ({KNOWN_MANUFACTURERS_16.get(v, 'unknown')})"

def code(table):
  return lambda b: f"{b[0]} ({table.get(b[0], 'see device documentation')})"

def loopmode(b):
  return f"{b[0]} ({'enabled' if b[0] else 'disabled'})"

def stat_bits(v):
  names = [n for bit, n in DEVICE_STATUS_BITS.items() if v & bit]
  return ", ".join(names) if names else "no bits set"

def timestamp(b):
  v = int.from_bytes(b, "big")
  return f"{v} (1/32 ms units = {v / 32000.0:.3f} s)"

def acq(b):
  v = int.from_bytes(b, "big")
  return "0xFFFFFFFF (not calculated)" if v == 0xFFFFFFFF else f"{v / 32.0:.3f} ms"


# --------------------------------------------------------------- data layouts
# Each layout = list of (field name, length, formatter). length None = repeat
# block handled by a function.
CMD0 = [
  ("Expansion code (fixed 254)", 1, u), ("Expanded device type", 2, hx),
  ("Min. number of request preambles", 1, u), ("Universal command revision", 1, u),
  ("Device revision", 1, u), ("Software revision", 1, u),
  ("HW revision / physical signalling code", 1, hwrev), ("Flags", 1, hx),
  ("Device ID", 3, hx), ("Min. number of response preambles", 1, u),
  ("Max. number of device variables", 1, u),
  ("Configuration change counter", 2, u), ("Extended field device status", 1, hx),
  ("Manufacturer ID", 2, mfr), ("Private label distributor", 2, mfr),
  ("Device profile", 1, code(PROFILE)),
]
TDD = [("Tag (packed ASCII, 8 char)", 6, pascii),
       ("Descriptor (packed ASCII, 16 char)", 12, pascii), ("Date", 3, date3)]
MSG = [("Message (packed ASCII, 32 char)", 24, pascii)]
LTAG = [("Long tag (ISO Latin-1, 32 char)", 32, latin)]
FAN = [("Final assembly number", 3, u)]
DV4 = [("PV device variable code", 1, u), ("SV device variable code", 1, u),
       ("TV device variable code", 1, u), ("QV device variable code", 1, u)]

def repeat(block, name_fmt, tail=()):
  """Repeated slots of `block` (fields of name_fmt % i), then `tail` fields."""
  def build(data):
    blen = sum(n for _, n, _ in block)
    tlen = sum(n for _, n, _ in tail)
    slots = max(0, (len(data) - tlen) // blen) if blen else 0
    out = []
    for i in range(slots):
      out += [(name_fmt % i + " – " + f, n, fn) for f, n, fn in block]
    return out + list(tail)
  return build

def lead_repeat(lead, block, name_fmt, tail=()):
  def build(data):
    llen = sum(n for _, n, _ in lead)
    return list(lead) + repeat(block, name_fmt, tail)(data[llen:])
  return build

def cmd3_layout(data):
  out = [("Loop current (mA)", 4, f32)]
  for i, v in enumerate(["PV", "SV", "TV", "QV"]):
    if 4 + 5 * (i + 1) <= len(data):
      out += [(f"{v} units", 1, unit), (f"{v} value", 4, f32)]
  return out

def cmd48_layout(data):
  return [(CMD48_BYTES.get(i, f"Device-specific status {i}"), 1, hx)
          for i in range(len(data))]

def cmd108_req(data):
  if len(data) == 1:
    return [("Burst command number (HART 5/6 form)", 1, u)]
  return [("Burst command number", 2, u), ("Burst message", 1, u)]

def cmd109_req(data):
  return [("Burst mode control code", 1, u), ("Burst message", 1, u)][:max(1, len(data))]

RESP = {
  0: CMD0, 11: CMD0, 21: CMD0,
  1: [("PV units", 1, unit), ("PV value", 4, f32)],
  2: [("Loop current (mA)", 4, f32), ("PV percent of range (%)", 4, f32)],
  3: cmd3_layout,
  6: [("Polling address", 1, u), ("Loop current mode", 1, loopmode)],
  7: [("Polling address", 1, u), ("Loop current mode", 1, loopmode)],
  8: [("PV classification", 1, code(CLASSIFICATION)), ("SV classification", 1, code(CLASSIFICATION)),
      ("TV classification", 1, code(CLASSIFICATION)), ("QV classification", 1, code(CLASSIFICATION))],
  9: lead_repeat([("Extended field device status", 1, hx)],
                 [("device variable code", 1, u), ("classification", 1, code(CLASSIFICATION)),
                  ("units", 1, unit), ("value", 4, f32), ("device variable status", 1, dvstatus)],
                 "Slot %d", tail=[("Slot 0 data time stamp", 4, timestamp)]),
  12: MSG, 17: MSG, 13: TDD, 18: TDD,
  14: [("Transducer serial number", 3, u), ("Limits / min. span units", 1, unit),
       ("Upper transducer limit", 4, f32), ("Lower transducer limit", 4, f32),
       ("Minimum span", 4, f32)],
  15: [("PV alarm selection code", 1, u), ("PV transfer function", 1, code(TRANSFER)),
       ("PV range values units", 1, unit), ("PV upper range value", 4, f32),
       ("PV lower range value", 4, f32), ("PV damping value (s)", 4, f32),
       ("Write protect code", 1, code(WP_CODES)), ("Reserved (250)", 1, u),
       ("PV analog channel flags", 1, hx)],
  16: FAN, 19: FAN, 20: LTAG, 22: LTAG,
  33: repeat([("device variable code", 1, u), ("units", 1, unit), ("value", 4, f32)], "Slot %d"),
  34: [("PV damping value (s)", 4, f32)],
  35: [("Range values units", 1, unit), ("Upper range value", 4, f32), ("Lower range value", 4, f32)],
  38: [("Configuration change counter", 2, u)],
  40: [("Actual fixed current (mA)", 4, f32)],
  44: [("PV units", 1, unit)],
  45: [("Actual measured current (mA)", 4, f32)],
  46: [("Actual measured current (mA)", 4, f32)],
  47: [("PV transfer function", 1, code(TRANSFER))],
  48: cmd48_layout,
  49: [("PV transducer serial number", 3, u)],
  50: DV4, 51: DV4,
  54: [("Device variable code", 1, u), ("Transducer serial number", 3, u),
       ("Limits / min. span units", 1, unit), ("Upper transducer limit", 4, f32),
       ("Lower transducer limit", 4, f32), ("Damping value (s)", 4, f32),
       ("Minimum span", 4, f32), ("Classification", 1, code(CLASSIFICATION)),
       ("Device family", 1, u), ("Acquisition period", 4, acq), ("Properties", 1, hx)],
  59: [("Number of response preambles", 1, u)],
  108: cmd108_req, 109: cmd109_req,
}
REQ = {
  6: [("Polling address", 1, u), ("Loop current mode", 1, loopmode)],
  9: repeat([("device variable code", 1, u)], "Slot %d"),
  11: [("Tag (packed ASCII, 8 char)", 6, pascii)],
  17: MSG, 18: TDD, 19: FAN, 21: LTAG, 22: LTAG,
  33: repeat([("device variable code", 1, u)], "Slot %d"),
  34: [("PV damping value (s)", 4, f32)],
  35: [("Range values units", 1, unit), ("Upper range value", 4, f32), ("Lower range value", 4, f32)],
  38: [("Configuration change counter", 2, u)],
  40: [("Fixed current level (mA, 0 = exit)", 4, f32)],
  44: [("PV units", 1, unit)],
  45: [("Measured current (mA)", 4, f32)],
  46: [("Measured current (mA)", 4, f32)],
  47: [("PV transfer function", 1, code(TRANSFER))],
  49: [("PV transducer serial number", 3, u)],
  51: DV4,
  54: [("Device variable code", 1, u)],
  59: [("Number of response preambles", 1, u)],
  108: cmd108_req, 109: cmd109_req,
}


def layout_rows(layout, data, off):
  """Split `data` (starting at frame offset `off`) into field rows:
  (byte range, field, raw hex, value)."""
  if callable(layout):
    layout = layout(data)
  rows, i = [], 0
  for name, n, fn in layout or []:
    if i >= len(data):
      break
    chunk = data[i:i + n]
    if len(chunk) < n:
      rows.append((brange(off + i, len(chunk)), name, sp(chunk),
                   f"incomplete field ({len(chunk)} of {n} bytes)"))
    else:
      rows.append((brange(off + i, n), name, sp(chunk), fn(chunk)))
    i += n
  if i < len(data):
    rest = data[i:]
    rows.append((brange(off + i, len(rest)), "Data" if not layout else "Additional data",
                 sp(rest), f"{len(rest)} byte(s)"))
  return rows


def sp(b):
  return " ".join(f"{x:02X}" for x in b)

def brange(start, n):
  return str(start) if n == 1 else f"{start}–{start + n - 1}"


# --------------------------------------------------------------- frame decode
def xor(b):
  c = 0
  for x in b:
    c ^= x
  return c

def split_frame(raw, is_req=False):
  """Byte-level fields of a frame, with the other bytes in front of it ("lead", only for
  requests) and behind it ("rest"). Returns dict or None."""
  i = request_start(raw) if is_req else len(raw) - len(raw.lstrip(b"\xff"))
  if i + 4 > len(raw):
    return None
  lead = raw[:i].rstrip(b"\xff")
  d = raw[i]
  alen = 5 if d & 0x80 else 1
  a = i + 1
  e = a + alen
  c = e + (d >> 5 & 3)               # after the expansion bytes
  if c + 2 > len(raw):
    return None
  bc = raw[c + 1]
  data = raw[c + 2:c + 2 + bc]
  cs = raw[c + 2 + bc] if c + 2 + bc < len(raw) else None
  return {"lead": lead, "pre": i - len(lead), "delim": d, "addr": raw[a:e], "a_off": a,
          "expansion": raw[e:c], "cmd": raw[c], "c_off": c, "bc": bc, "data": data, "d_off": c + 2,
          "cs": cs, "cs_off": c + 2 + bc, "cs_calc": xor(raw[i:c + 2 + bc]), "rest": raw[c + 3 + bc:],
          "complete": len(data) == bc and cs is not None, "long": bool(d & 0x80)}


def is_broadcast(f):
  return f["long"] and not f["addr"][0] & 0x3F and not any(f["addr"][1:])


def addr_text(f):
  a = f["addr"]
  master = "primary master" if a[0] & 0x80 else "secondary master"
  burst = "; burst bit set" if a[0] & 0x40 else ""
  if not f["long"]:
    return f"Bit 7 = {a[0] >> 7}: {master}{burst}; polling address {a[0] & 0x3F}"
  if is_broadcast(f):
    return f"Bit 7 = {a[0] >> 7}: {master}{burst}; broadcast address (all 38 bits 0)"
  return (f"Bit 7 = {a[0] >> 7}: {master}{burst}; expanded device type bits "
          f"0x{a[0] & 0x3F:02X} {a[1]:02X}, device ID {a[2]:02X} {a[3]:02X} {a[4]:02X}")


def frame_rows(raw, is_req):
  """Field table rows of a frame; an answer may be cut off anywhere."""
  f = split_frame(raw, is_req)
  if not f:
    return [(brange(0, len(raw)), "Incomplete frame", sp(raw), "no complete frame header")]
  n_lead, pre = len(f["lead"]), f["pre"]
  rows = [(brange(0, n_lead), "Other bytes", sp(f["lead"]), "in front of the frame")] if n_lead else []
  rows += [(brange(n_lead, pre), "Preamble", f"FF ×{pre}", f"{pre} preamble byte{'s'[:pre - 1]}")
           if pre else ("–", "Preamble", "–", "none" if n_lead else "not in the log"),
           (str(n_lead + pre), "Delimiter", f"{f['delim']:02X}", delimiter_text(f["delim"])),
           (brange(f["a_off"], len(f["addr"])), "Address", sp(f["addr"]), addr_text(f))]
  if f["expansion"]:
    n = len(f["expansion"])
    rows.append((brange(f["c_off"] - n, n), "Expansion", sp(f["expansion"]),
                 "announced by bits 6–5 of the delimiter"))
  rows += [(str(f["c_off"]), "Command", f"{f['cmd']:02X}",
            f"{f['cmd']} – {CMD_NAMES.get(f['cmd'], 'unknown')}"),
           (str(f["c_off"] + 1), "Byte count", f"{f['bc']:02X}",
            f"{f['bc']} byte(s) follow" + ("" if is_req else " (2 status bytes + data)"))]
  data, off = f["data"], f["d_off"]
  if is_req:
    rows += layout_rows(REQ.get(f["cmd"]), data, off) if data else []
  else:
    for rc in data[:1]:
      rc_meaning = ("communication error: "
                    + ", ".join(name for bit, name in COMM_STATUS_BITS.items() if rc & bit)
                    if rc & 0x80 else rc_text(f["cmd"], rc))
      rows.append((str(off), "Response code", f"{rc:02X}", f"{rc} – {rc_meaning}"))
    for st in data[1:2]:
      rows.append((str(off + 1), "Field device status", f"{st:02X}", stat_bits(st)))
    rows += layout_rows(RESP.get(f["cmd"]), data[2:], off + 2)
  if f["cs"] is None:
    return rows + [("–", "Checksum", "–", f"missing, the frame is cut off: {len(data)} of {f['bc']} bytes "
                                          "after the byte count")]
  ok = f["cs"] == f["cs_calc"]
  rows.append((str(f["cs_off"]), "Checksum", f"{f['cs']:02X}",
               ("valid" if ok else f"INVALID – correct value would be {f['cs_calc']:02X}")
               + " (XOR of delimiter through last data byte)"))
  if f["rest"]:
    rows.append((brange(f["cs_off"] + 1, len(f["rest"])), "Other bytes", sp(f["rest"]), "behind the checksum"))
  return rows


# --------------------------------------------------------------- log parsing
HEX_LINE = re.compile(r"^  ([0-9A-F]{2})( [0-9A-F]{2})*\s*$")
# Frame headers start with "[HH:MM:SS.mmm] " when Timestamps was ticked
TIMESTAMP = re.compile(r"^\[\d\d:\d\d:\d\d\.\d{3}\] (?=──▶ TX|◀── RX)")

def parse_log(path):
  lines = [TIMESTAMP.sub("", ln) for ln in open(path, encoding="utf-8").read().splitlines()]
  scns, cur, step, meta = [], None, None, {"skipped": "", "port": ""}
  i = 0
  while i < len(lines):
    ln = lines[i]
    m = re.match(r"  > ═══ SCENARIO (\d+) START \[(\d+)/(\d+)\]: (.*) ═══", ln)
    if m:
      cur = {"no": int(m.group(1)), "seq": int(m.group(2)), "title": m.group(4).strip(),
             "steps": [], "line": i + 1, "done": ""}
      scns.append(cur)
      step = None
    elif (m := re.match(r"  > ═══ SCENARIO (\d+) DONE: (.*) ═══", ln)):
      cur["done"] = m.group(2)
      step = None          # frames after this are manual commands, not steps
    elif (m := re.match(r"  >   \[(\d+)\] (.*)", ln)):
      step = {"n": int(m.group(1)), "label": m.group(2).strip(), "tx": None, "rx": None,
              "result": "", "info": "", "line": i + 1, "scn": cur["no"],
              "id": f"S{cur['no']:02d}-T{int(m.group(1)):03d}"}
      cur["steps"].append(step)
    elif ln.startswith(("──▶ TX", "◀── RX")):
      j, hexs = i + 1, []
      while j < len(lines) and HEX_LINE.match(lines[j]):
        hexs.append(lines[j].strip())
        j += 1
      if step is not None:     # manual frames outside a scenario step are not reported
        step["tx" if ln.startswith("──▶") else "rx"] = bytes.fromhex(" ".join(hexs))
        step["tx_line" if ln.startswith("──▶") else "rx_line"] = i + 2
      i = j - 1
    elif (m := re.match(r"  >      Result: (.*)", ln)):
      res = m.group(1)
      if " | info: " in res:
        res, step["info"] = res.split(" | info: ", 1)
      step["result"] = res.strip()
      step["end_line"] = i + 1
    elif "Skipped (operator interaction" in ln:
      meta["skipped"] = ln.split(":", 1)[1].strip()
    elif (m := re.match(r"  > Connected to (\S+)", ln)):
      meta["port"] = m.group(1)
    i += 1
  for s in scns:
    for st in s["steps"]:
      st["txf"] = split_frame(st["tx"], True) if st["tx"] else None    # None: the step sent nothing
      st["cmd"] = st["txf"]["cmd"] if st["txf"] else None
      st["rxf"] = split_frame(st["rx"]) if st["rx"] else None
      both = st["rxf"] and len(st["rxf"]["data"]) >= 2           # an answer may be cut off
      st["rc"], st["status"] = st["rxf"]["data"][:2] if both else (None, None)
  return scns, meta, len(lines)


def passed(st):
  return st["result"].startswith("PASS")

def undamaged(st):
  return bool(st["rxf"]) and st["rxf"]["cs"] == st["rxf"]["cs_calc"]

def valid(st):
  """RC 0 in an undamaged answer: its data can be used."""
  return undamaged(st) and st["rc"] == 0

def resp_data(st):
  """Data of an answer, without the two status bytes."""
  return st["rxf"]["data"][2:]

def data_byte(st, i):
  """Byte i of the data of a valid answer, or None."""
  data = resp_data(st) if valid(st) else b""
  return data[i] if i < len(data) else None


def short_result(st):
  r = st["result"]
  if "silent" in r:
    why = r.split("silent", 1)[1].strip(" ()-")
    return f"PASS – no response ({why})"
  m = re.match(r"(PASS|FAIL)\b", r)
  return m.group(1) if m else r

def variant(st):
  f = st["txf"]
  if not f:
    return "no request"
  a = f["addr"][0]
  master = "P" if a & 0x80 else "S"
  if not f["long"]:
    addr = f"short {a & 0x3F}"
  elif is_broadcast(f):
    addr = "long, broadcast"
  else:
    addr = "long"
  pre = f", {f['pre']} pre." if f["pre"] or f["lead"] else ""
  extra = ", incomplete" if f["cs"] is None else "" if f["cs"] == f["cs_calc"] else ", bad checksum"
  return f"{addr}, {master}{pre}{extra}"


# --------------------------------------------------------------- docx helpers
NAVY, LIGHT, HEXFILL = "1D4F6E", "E6EDF2", "F2F2F2"
W_TEXT = 10080

def shade(cell, fill):
  tcPr = cell._tc.get_or_add_tcPr()
  sh = OxmlElement("w:shd")
  sh.set(qn("w:val"), "clear")
  sh.set(qn("w:color"), "auto")
  sh.set(qn("w:fill"), fill)
  tcPr.append(sh)

def set_width(cell, w):
  tcPr = cell._tc.get_or_add_tcPr()
  tcW = tcPr.find(qn("w:tcW"))
  if tcW is None:
    tcW = OxmlElement("w:tcW")
    tcPr.insert(0, tcW)
  tcW.set(qn("w:w"), str(w))
  tcW.set(qn("w:type"), "dxa")

def para_fmt(p, after=20, before=None, keep=False):
  pf = p.paragraph_format
  pf.space_after = Pt(after / 20)
  if before is not None:
    pf.space_before = Pt(before / 20)
  if keep:
    pf.keep_with_next = True

def add_run(p, text, bold=False, italic=False, size=16, color=None, mono=False):
  r = p.add_run(text)
  r.bold, r.italic = bold or None, italic or None
  r.font.size = Pt(size / 2)
  if color:
    r.font.color.rgb = docx.shared.RGBColor.from_string(color)
  if mono:
    r.font.name = "Consolas"
    r._element.rPr.rFonts.set(qn("w:hAnsi"), "Consolas")
    r._element.rPr.rFonts.set(qn("w:cs"), "Consolas")
  return r

def cell_text(cell, text, bold=False, size=16, color=None, mono=False, italic=False):
  p = cell.paragraphs[0]
  para_fmt(p)
  lines = str(text).split("\n")
  for k, t in enumerate(lines):
    r = add_run(p, t, bold=bold, size=size, color=color, mono=mono, italic=italic)
    if k < len(lines) - 1:
      r.add_break()

def row_flags(row, header=False):
  trPr = row._tr.get_or_add_trPr()
  trPr.append(OxmlElement("w:cantSplit"))
  if header:
    trPr.append(OxmlElement("w:tblHeader"))
  jc = OxmlElement("w:jc")
  jc.set(qn("w:val"), "center")
  trPr.append(jc)


class Builder:
  def __init__(self, doc):
    self.d = doc
    self.body = doc.element.body
    self.sect = self.body[-1]          # final sectPr stays last
    self.tables = {}                   # section number -> table counter
    self.section = 0

  def _move(self, el):
    self.sect.addprevious(el)

  def heading(self, text, level):
    p = self.d.add_paragraph(text, style=f"Heading {level}")
    self._move(p._p)
    if level == 1:
      self.section += 1 if not text.startswith("Appendix") else 0
    return p

  def para(self, text="", italic=False, size=None, after=None, keep=False, bold=False):
    p = self.d.add_paragraph()
    self._move(p._p)
    if text:
      r = p.add_run(text)
      r.italic, r.bold = italic or None, bold or None
      if size:
        r.font.size = Pt(size / 2)
    if after is not None:
      para_fmt(p, after)
    if keep:
      p.paragraph_format.keep_with_next = True
    return p

  def bullet(self, text):
    p = self.d.add_paragraph(text, style="List Bullet")
    self._move(p._p)
    return p

  def source(self, text):
    p = self.para()
    add_run(p, text, italic=True, size=15)

  def caption(self, key, text):
    n = self.tables.get(key, 0) + 1
    self.tables[key] = n
    p = self.para(after=40, keep=True)
    add_run(p, f"Table {key}-{n} {text}", bold=True, size=17)
    return f"Table {key}-{n}"

  def page_break(self):
    p = self.para()
    p.add_run().add_break(WD_BREAK.PAGE)

  def table(self, header, rows, widths, label_col=False, mono_cols=(), size=16,
            header_size=None):
    t = self.d.add_table(rows=0, cols=len(widths))
    self._move(t._tbl)
    t.style = self.d.styles["Table Grid"]
    tblPr = t._tbl.tblPr
    jc = OxmlElement("w:jc")
    jc.set(qn("w:val"), "center")
    tblPr.find(qn("w:tblW")).addnext(jc)           # schema order: tblW, jc, ...
    lay = OxmlElement("w:tblLayout")
    lay.set(qn("w:type"), "fixed")
    look = tblPr.find(qn("w:tblLook"))
    if look is not None:
      look.addprevious(lay)                         # ..., tblLayout, tblLook
    else:
      tblPr.append(lay)
    grid = t._tbl.tblGrid
    for gc, w in zip(grid.findall(qn("w:gridCol")), widths):
      gc.set(qn("w:w"), str(w))
    if header:
      r = t.add_row()
      row_flags(r, header=True)
      for c, h, w in zip(r.cells, header, widths):
        set_width(c, w)
        shade(c, NAVY)
        cell_text(c, h, bold=True, size=header_size or size, color="FFFFFF")
    for vals in rows:
      r = t.add_row()
      row_flags(r)
      for k, (c, v, w) in enumerate(zip(r.cells, vals, widths)):
        set_width(c, w)
        if label_col and k == 0:
          shade(c, LIGHT)
          cell_text(c, v, bold=True, size=size)
        else:
          cell_text(c, v, size=size, mono=k in mono_cols)
    self.para(after=0)
    return t

  def hexbox(self, title, raw):
    p = self.para(after=20, keep=True)
    add_run(p, title, bold=True, size=16)
    t = self.d.add_table(rows=1, cols=1)
    self._move(t._tbl)
    t.style = self.d.styles["Table Grid"]
    c = t.rows[0].cells[0]
    set_width(c, W_TEXT)
    shade(c, HEXFILL)
    row_flags(t.rows[0])
    cell_text(c, sp(raw) if raw else "(no response)", size=16, mono=bool(raw))
    self.para(after=0)

  def toc(self):
    p = self.para()
    p.style = self.d.styles["toc 1"]
    def fld(kind, text=None):
      r = OxmlElement("w:r")
      if kind == "instr":
        it = OxmlElement("w:instrText")
        it.set(qn("xml:space"), "preserve")
        it.text = text
        r.append(it)
      elif kind == "text":
        t = OxmlElement("w:t")
        t.text = text
        r.append(t)
      else:
        fc = OxmlElement("w:fldChar")
        fc.set(qn("w:fldCharType"), kind)
        if kind == "begin":
          fc.set(qn("w:dirty"), "true")
        r.append(fc)
      p._p.append(r)
    fld("begin")
    fld("instr", ' TOC \\o "1-2" \\h \\z \\u ')
    fld("separate")
    fld("text", "Press F9 (or right-click > Update Field) to build the table of contents.")
    fld("end")


# --------------------------------------------------------------- template prep
def replace_text(part_element, mapping):
  for t in part_element.iter(qn("w:t")):
    if t.text:
      for a, b in mapping.items():
        t.text = t.text.replace(a, b)

def prepare_template(path, fw, log_name):
  d = docx.Document(path)
  mapping = {OLD["number"]: DOC["number"], OLD["date"]: DOC["date"],
             OLD["title"]: DOC["title"]}
  for s in d.sections:
    for hf in (s.header, s.footer, s.first_page_header, s.first_page_footer,
               s.even_page_header, s.even_page_footer):
      replace_text(hf._element, mapping)

  paras = d.paragraphs
  # cover block: title, document title, subtitle, product line
  paras[2].runs[0].text = DOC["title"]
  for r in paras[3].runs[1:]:
    r.text = ""
  paras[3].runs[0].text = DOC["subtitle"].format(fw=fw)

  ctl, appr, hist = d.tables[0], d.tables[1], d.tables[2]
  vals = {
    "Document number": DOC["number"],
    "Revision / date": f"Rev {DOC['rev']}, {DOC['date']}",
    "Status": DOC["status"],
    "Lifecycle phase": DOC["phase"],
    "TÜV list items": DOC["tuv_items"],
  }
  for row in ctl.rows:
    key = row.cells[0].text.strip()
    if key in vals:
      set_cell(row.cells[1], vals[key])
  set_cell(appr.rows[1].cells[0], DOC["author_role"])
  set_cell(appr.rows[1].cells[1], DOC["author_name"])
  set_cell(hist.rows[1].cells[0], DOC["rev"])
  set_cell(hist.rows[1].cells[1], DOC["date"])
  set_cell(hist.rows[1].cells[2],
           f"Initial release for review. Generated from test log {log_name} "
           f"with firmware V{fw}.")
  set_cell(hist.rows[1].cells[3], "")

  # Drop everything after the "Contents" heading (keep the final sectPr)
  body = d.element.body
  start = None
  for el in list(body):
    if start is None:
      if el.tag == qn("w:p") and "".join(el.xpath(".//w:t/text()")).strip() == "Contents":
        start = el
      continue
    if el.tag != qn("w:sectPr"):
      body.remove(el)

  # Ask Word to refresh the TOC and PAGE fields on open
  settings = d.settings.element
  uf = OxmlElement("w:updateFields")
  uf.set(qn("w:val"), "true")
  after = ("hdrShapeDefaults", "footnotePr", "endnotePr", "compat", "docVars", "rsids",
           "mathPr", "attachedSchema", "themeFontLang", "clrSchemeMapping",
           "doNotIncludeSubdocsInStats", "doNotAutoCompressPictures", "forceUpgrade",
           "captions", "readModeInkLockDown", "smartTagType", "schemaLibrary",
           "shapeDefaults", "doNotEmbedSmartTags", "decimalSymbol", "listSeparator")
  nxt = next((el for el in settings if el.tag.split("}")[1] in after), None)
  if nxt is not None:
    nxt.addprevious(uf)                             # schema order of w:settings
  else:
    settings.append(uf)
  return d


def set_cell(cell, text):
  p = cell.paragraphs[0]
  runs = p.runs
  if runs:
    runs[0].text = text
    for r in runs[1:]:
      r.text = ""
  else:
    add_run(p, text, size=18)
  for extra in cell.paragraphs[1:]:
    extra._p.getparent().remove(extra._p)


# --------------------------------------------------------------- embedded file
# The log is embedded the way Word does it with Insert > Object > Create from
# File > Display as icon: an OLE "Package" object (a compound file holding the
# file bytes in its \x01Ole10Native stream) shown by an EMF icon picture.
ENDCHAIN, FREE, FATSECT, NOSTREAM = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD, 0xFFFFFFFF
PACKAGE_CLSID = bytes.fromhex("0c00030000000000c000000000000046")  # {0003000C-...-46}
# \x01CompObj and \x03ObjInfo exactly as Word writes them for a package
PACKAGE_COMPOBJ = bytes.fromhex(
  "0100feff030a0000ffffffff0c00030000000000c0000000000000460c0000004f4c45205061636b"
  "6167650000000000080000005061636b61676500f439b271000000000000000000000000")
PACKAGE_OBJINFO = bytes.fromhex("400003000100")
ICON_EMF = os.path.join(HERE, "embedded_file_icon.emf")    # Word's package icon


def compound_file(streams, clsid):
  """Minimal MS-CFB v3 file: the given (name, bytes) streams under the root."""
  SS, MS, CUTOFF = 512, 64, 4096
  pad = lambda b, n: b + b"\0" * (-len(b) % n)
  mini, mfat, entries = b"", [], []
  for name, data in streams:            # small streams live in the mini stream
    if len(data) < CUTOFF:
      k = -(-len(data) // MS)
      start = len(mini) // MS if k else ENDCHAIN
      mfat += [len(mini) // MS + i + 1 for i in range(k - 1)] + [ENDCHAIN] * bool(k)
      mini += pad(data, MS)
      entries.append([name, start, len(data)])
    else:
      entries.append([name, None, len(data)])
  nd = -(-(len(streams) + 1) // 4)                       # 4 entries per sector
  nmf = -(-len(mfat) * 4 // SS)
  nms = -(-len(mini) // SS)
  nbig = sum(-(-len(d) // SS) for _n, d in streams if len(d) >= CUTOFF)
  nfat = 1
  while nfat * SS // 4 < nfat + nd + nmf + nms + nbig:
    nfat += 1
  assert nfat <= 109, "file too large for a header-only DIFAT"
  fat, sectors = [], []
  def alloc(blob, mark=None):
    first, k = len(fat), max(1, -(-len(blob) // SS))
    fat.extend([mark] * k if mark else [first + i + 1 for i in range(k - 1)] + [ENDCHAIN])
    sectors.append(pad(blob, SS) if blob else b"\0" * SS)
    return first
  alloc(b"\0" * SS * nfat, FATSECT)                     # placeholder, filled below
  dir_at = len(fat)
  fat.extend([dir_at + i + 1 for i in range(nd - 1)] + [ENDCHAIN])
  sectors.append(None)                                   # directory, filled below
  mfat += [FREE] * (-len(mfat) % (SS // 4))
  mfat_at = alloc(b"".join(struct.pack("<I", x) for x in mfat)) if mfat else ENDCHAIN
  mini_at = alloc(mini) if mini else ENDCHAIN
  for e, (_n, data) in zip(entries, streams):
    if e[1] is None:
      e[1] = alloc(data)
  fat += [FREE] * (nfat * SS // 4 - len(fat))
  # directory: children of the root as a balanced tree (red-black valid: the
  # deepest level red when it is not full, everything else black)
  order = sorted(range(len(entries)), key=lambda i: (len(entries[i][0]),
                                                     entries[i][0].upper()))
  links = {}
  def tree(lo, hi, depth):
    if lo >= hi:
      return NOSTREAM, depth
    mid = (lo + hi) // 2
    left, dl = tree(lo, mid, depth + 1)
    right, dr = tree(mid + 1, hi, depth + 1)
    links[order[mid]] = [left, right, depth]
    return order[mid] + 1, max(dl, dr)
  top, maxd = tree(0, len(order), 0)
  full = len(order) == (1 << (maxd)) - 1
  def dirent(name, typ, color, left, right, child, start, size, cls=b"\0" * 16):
    n = name.encode("utf-16-le")
    return (n + b"\0" * (64 - len(n)) + struct.pack("<HBBIII", len(n) + 2, typ, color,
            left, right, child) + cls + b"\0" * 20 + struct.pack("<IQ", start, size))
  d = dirent("Root Entry", 5, 1, NOSTREAM, NOSTREAM, top, mini_at, len(mini), clsid)
  for i, (name, start, size) in enumerate(entries):
    left, right, depth = links[i]
    red = not full and depth == maxd - 1
    d += dirent(name, 2, 0 if red else 1, left, right, NOSTREAM, start, size)
  empty = b"\0" * 64 + struct.pack("<HBBIII", 0, 0, 0, NOSTREAM, NOSTREAM, NOSTREAM) + b"\0" * 48
  d += empty * (nd * 4 - len(entries) - 1)
  sectors[1] = d
  fatb = b"".join(struct.pack("<I", x) for x in fat)
  sectors[0] = fatb
  difat = list(range(nfat)) + [FREE] * (109 - nfat)
  head = (bytes.fromhex("d0cf11e0a1b11ae1") + b"\0" * 16
          + struct.pack("<HHHHH6xIIIIIIIII", 0x3E, 3, 0xFFFE, 9, 6, 0, nfat, dir_at, 0,
                        CUTOFF, mfat_at, nmf, ENDCHAIN, 0)
          + struct.pack("<109I", *difat))
  return head + b"".join(sectors)


def ole_package(path):
  """Compound file of an OLE Package object holding the file at `path`. Only the
  file name is stored as label and path, no local directory."""
  name = os.path.basename(path)
  a = name.encode("mbcs" if os.name == "nt" else "latin-1", "replace") + b"\0"
  w = lambda s: struct.pack("<I", len(s)) + s.encode("utf-16-le")
  data = open(path, "rb").read()
  native = (struct.pack("<H", 2) + a + a + struct.pack("<HHI", 0, 3, len(a)) + a
            + struct.pack("<I", len(data)) + data + w(name) + w(name) + w(name))
  return compound_file([("\x01Ole10Native", struct.pack("<I", len(native)) + native),
                        ("\x01CompObj", PACKAGE_COMPOBJ),
                        ("\x03ObjInfo", PACKAGE_OBJINFO)], PACKAGE_CLSID)


def icon_emf(label):
  """Word's package icon picture with `label` as the caption (two lines, the
  second clipped to the icon width, as Word draws it)."""
  emf = open(ICON_EMF, "rb").read()
  recs, o = [], 0
  while o < len(emf):
    typ, size = struct.unpack_from("<II", emf, o)
    recs.append(bytearray(emf[o:o + size]))
    o += size
  texts = [r for r in recs if struct.unpack_from("<I", r)[0] == 84]       # EXTTEXTOUTW
  width, ref_y = {}, []
  for r in texts:
    n, offs = struct.unpack_from("<II", r, 44)
    s = bytes(r[offs:offs + 2 * n]).decode("utf-16-le")
    width.update(zip(s, struct.unpack_from(f"<{n}i", r, struct.unpack_from("<I", r, 72)[0])))
    ref_y.append(struct.unpack_from("<i", r, 40)[0])
  box = struct.unpack_from("<i", texts[0], 64)[0] - 1          # clip rectangle right
  w = lambda s: sum(width.get(ch, 6) for ch in s)
  cut = max((i + 1 for i, ch in enumerate(label) if ch in "_ -.(" and w(label[:i + 1]) <= box),
            default=len(label))
  lines = [label] if w(label) <= box or cut >= len(label) else [label[:cut], label[cut:]]
  def text_rec(tmpl, s, y):
    x = max(0, (box - w(s)) // 2)
    sb = s.encode("utf-16-le")
    sb += b"\0" * (-len(sb) % 4)
    r = bytearray(tmpl[:76])
    struct.pack_into("<4i", r, 8, x, y, min(x + w(s) - 1, box), y + 12)
    struct.pack_into("<2iII", r, 36, x, y, len(s), 76)
    struct.pack_into("<I", r, 72, 76 + len(sb))
    r += sb + struct.pack(f"<{len(s)}i", *(width.get(ch, 6) for ch in s))
    struct.pack_into("<I", r, 4, len(r))
    return r
  out = []
  for r in recs:
    typ = struct.unpack_from("<I", r)[0]
    if typ == 84:
      if r is texts[0]:
        out += [text_rec(r, s, y) for s, y in zip(lines, ref_y)]
      continue
    if typ == 70 and len(r) > 40:                      # GDI comment with the old label
      body = (label + "\0").encode("utf-16-le")
      body += b"\0" * (-len(body) % 4)
      r = bytearray(struct.pack("<III", 70, 12 + len(body), len((label + "\0")) * 2) + body)
    out.append(r)
  struct.pack_into("<II", out[0], 48, sum(map(len, out)), len(out))
  return b"".join(out)


def embed_file(doc, paragraph, path):
  """Insert `path` into `paragraph` as an embedded file shown as an icon."""
  from docx.opc.constants import RELATIONSHIP_TYPE as RT
  from docx.opc.packuri import PackURI
  from docx.opc.part import Part
  from docx.oxml import parse_xml
  pkg, part = doc.part.package, doc.part
  ole = Part(PackURI(pkg.next_partname("/word/embeddings/oleObject%d.bin")),
             "application/vnd.openxmlformats-officedocument.oleObject", ole_package(path), pkg)
  pic = Part(PackURI(pkg.next_partname("/word/media/image%d.emf")), "image/x-emf",
             icon_emf(os.path.basename(path)), pkg)
  rid_ole, rid_pic = part.relate_to(ole, RT.OLE_OBJECT), part.relate_to(pic, RT.IMAGE)
  paragraph._p.append(parse_xml(
    '<w:r xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<w:object w:dxaOrig="1532" w:dyaOrig="991">'
    '<v:shapetype id="_x0000_t75" coordsize="21600,21600" o:spt="75" o:preferrelative="t" '
    'path="m@4@5l@4@11@9@11@9@5xe" filled="f" stroked="f"><v:stroke joinstyle="miter"/>'
    '<v:formulas><v:f eqn="if lineDrawn pixelLineWidth 0"/><v:f eqn="sum @0 1 0"/>'
    '<v:f eqn="sum 0 0 @1"/><v:f eqn="prod @2 1 2"/><v:f eqn="prod @3 21600 pixelWidth"/>'
    '<v:f eqn="prod @3 21600 pixelHeight"/><v:f eqn="sum @0 0 1"/><v:f eqn="prod @6 1 2"/>'
    '<v:f eqn="prod @7 21600 pixelWidth"/><v:f eqn="sum @8 21600 0"/>'
    '<v:f eqn="prod @7 21600 pixelHeight"/><v:f eqn="sum @10 21600 0"/></v:formulas>'
    '<v:path o:extrusionok="f" gradientshapeok="t" o:connecttype="rect"/>'
    '<o:lock v:ext="edit" aspectratio="t"/></v:shapetype>'
    '<v:shape id="_x0000_i1025" type="#_x0000_t75" style="width:79.2pt;height:50.4pt" o:ole="">'
    f'<v:imagedata r:id="{rid_pic}" o:title=""/></v:shape>'
    '<o:OLEObject Type="Embed" ProgID="Package" ShapeID="_x0000_i1025" DrawAspect="Icon" '
    f'ObjectID="_1000000001" r:id="{rid_ole}"/></w:object></w:r>'))


# --------------------------------------------------------------- content
def desc_blocks(text):
  """Re-flow the hard-wrapped scenario description into paragraphs/bullets."""
  blocks = []
  for raw in text.splitlines():
    ln = raw.strip()
    if not ln:
      continue
    if ln.startswith("•"):
      blocks.append(["bullet", ln.lstrip("• ").strip()])
    elif blocks and (raw[:1].isspace() and blocks[-1][0] == "bullet"
                     or blocks[-1][0] == "para" and not blocks[-1][1].endswith((".", ":"))
                     and not ln.startswith(("Diagnoses", "Phase", "Note", "Checked",
                                                     "Comprehensive"))):
      sep = " | " if "|" in ln and "|" in blocks[-1][1] else " "
      blocks[-1][1] += sep + ln
    else:
      blocks.append(["para", ln])
  return blocks


def and_list(items):
  """15, 18 and 19"""
  items = [str(x) for x in items]
  return " and ".join(filter(None, [", ".join(items[:-1]), *items[-1:]]))


def id_list(ids):
  """Transaction IDs in a sentence; only the first ones of a long list."""
  return and_list(ids if len(ids) <= 10 else [*ids[:9], f"{len(ids) - 9} more"])


def manual_scenarios(meta):
  """Numbers of the scenarios that RUN ALL skipped, as the log names them."""
  return [int(n) for n in re.findall(r"(?:^|; )(\d+) - ", meta["skipped"])]


def has_preambles(steps):
  """False: the log was saved without "Show preambles". It still has the preambles behind
  other bytes."""
  return any(st["txf"] and st["txf"]["pre"] and not st["txf"]["lead"] for st in steps)


def byte_0_text(steps):
  """What the first byte of a frame in the log is."""
  other = any(st["txf"] and st["txf"]["lead"] for st in steps)
  return (("the first preamble byte" if has_preambles(steps) else "the delimiter")
          + (", or the first of other bytes sent in front of it" if other else ""))


def preamble_text(steps):
  """What the log shows about the number of response preambles."""
  if not has_preambles(steps):
    return ("The log was saved without preamble bytes (\"Show preambles\" was not ticked in the "
            "test tool), so it does not show how many preambles the DUT sends.")
  setting, seen = None, {}                       # (set, received) -> transaction IDs
  for st in steps:
    if st["cmd"] == 59 and st["rc"] in (0, None):
      setting = data_byte(st, 0)                 # this response may still have the old number
      continue
    if st["cmd"] in (0, 11, 21) and data_byte(st, 12) is not None:
      setting = data_byte(st, 12)
    if setting is not None and st["rxf"]:
      seen.setdefault((setting, st["rxf"]["pre"]), []).append(st["id"])
  short = {k: ids for k, ids in sorted(seen.items()) if k[1] < k[0]}
  more = "".join(f" More arrived in {id_list(ids)} ({got} bytes for the setting {n})."
                 for (n, got), ids in sorted(seen.items()) if got > n)
  extra = (" A false byte 0xFF that the modem receives in front of a response counts as a preamble."
           if more else "")
  dll035 = (" Test DLL035 of the HART Test System counts the preambles as well; firmware V2.34 and V2.38 "
            "changed the start of the response because of it.")
  set_in = "set in the DUT (Command 0 byte 12 / Command 59)"
  if not short:
    return (f"Every response arrived with {'at least the number of' if more else 'all'} preamble bytes "
            f"{set_in}: " + and_list(sorted({n for n, _ in seen})) + "."
            + (more + extra + dll035 if more else ""))
  less = [i for ids in short.values() for i in ids]
  full = [i for (n, got), ids in seen.items() if got == n for i in ids]
  counts = ", ".join(f"{got} bytes received for the setting {n}" if k == 0 else f"{got} for the setting {n}"
                     for k, (n, got) in enumerate(short))
  if len(less) < len(full):
    text = f"The responses arrived with all preamble bytes {set_in}, except {id_list(less)}: {counts}"
  else:
    text = (f"Responses carry fewer preamble bytes than the number {set_in}: {counts}"
            + (f"; the full count was received in {id_list(full)}" if full else ""))
  return (text + "." + more + " Preambles at the beginning are lost if the carrier of the DUT or the receiver "
          "of the modem is not ready yet; 2 are enough for a receiver to synchronise (R2), so the frames are "
          "valid." + extra + dll035)


def silence_reason(st):
  """Why the DUT must not answer this request."""
  f = st["txf"]
  if FRAME_TYPES.get(f["delim"] & 7) != "STX":
    return "frame that is not a request"
  if f["pre"] < 2 and (f["pre"] or f["lead"]):
    return "fewer than 2 preambles"
  if f["expansion"]:
    return "request with expansion bytes"
  if f["cs"] is None:
    return "incomplete frame"
  if f["cs"] != f["cs_calc"]:
    return "bad checksum" + (" on the broadcast address" if is_broadcast(f) else "")
  if f["long"] and f["cmd"] in (11, 21):
    return "wrong tag"
  if is_broadcast(f):
    return "broadcast address with a command that must not be answered"
  if f["long"]:
    return "address of another device"
  return ("command other than 0 on the short address" if f["cmd"]
          else "no device at that polling address")


def silence_text(steps):
  """The steps without an answer: required silence, missing answers, and steps that sent nothing."""
  silent = [st for st in steps if st["txf"] and not st["rx"]]
  missing = [st["id"] for st in silent if not passed(st)]
  unsent = [st["id"] for st in steps if not st["txf"]]
  reasons = dict.fromkeys(silence_reason(st) for st in silent if passed(st))
  text = []
  if reasons:
    text.append(f"The other {len(silent) - len(missing)} requests were negative tests where silence "
                f"is the required behaviour ({', '.join(reasons)}).")
  if missing:
    text.append(f"These requests need an answer but got none: {', '.join(missing)}.")
  if unsent:
    text.append(f"These steps sent no request (reason in the log): {', '.join(unsent)}.")
  return " ".join(text)


def echoed(f):
  """What a response repeats: command and address without the burst bit, which only a field
  device in burst mode sets."""
  return f["cmd"], f["addr"][0] & 0xBF, f["addr"][1:]


def frame_checks(steps):
  """IDs of the responses with a wrong or missing checksum, of the requests with a wrong
  one, and of the undamaged responses that do not repeat the command and the address."""
  return ([st["id"] for st in steps if st["rx"] and not undamaged(st)],
          [st["id"] for st in steps if st["txf"] and st["txf"]["cs"] != st["txf"]["cs_calc"]],
          [st["id"] for st in steps if undamaged(st) and echoed(st["rxf"]) != echoed(st["txf"])])


def checksum_text(steps):
  bad_rx, bad_tx, no_echo = frame_checks(steps)
  n_rx, n_tx = (sum(bool(st[k]) for st in steps) for k in ("rx", "tx"))
  wrong_count = any(f["cs"] is None or f["rest"] for f in (st["txf"] for st in steps) if f)
  burst = any(f["addr"][0] & 0x40 for st in steps if undamaged(st) for f in (st["txf"], st["rxf"]))
  return ("Every checksum in the log was re-computed by the report generator, independently "
          f"of the test tool: {n_rx - len(bad_rx)} of {n_rx} response checksums are valid"
          + (f" (wrong or missing: {', '.join(bad_rx)})" if bad_rx else "")
          + f"; {n_tx - len(bad_tx)} request checksums are valid and {len(bad_tx)} requests "
          f"({', '.join(bad_tx) or 'none'}) carry a deliberately wrong checksum"
          f"{' or byte count' if wrong_count else ''}. Every response "
          f"echoes the command number and the address of its request{' (the burst bit is not compared)' * burst}"
          + (f", except {and_list(no_echo)}." if no_echo else "."))


# Values that the scenarios write: name, write command, read command, place in the data read
WRITTEN = [
  ("polling address and loop current mode", 6, 7, slice(0, 2)), ("message", 17, 12, slice(0, 24)),
  ("tag, descriptor and date", 18, 13, slice(0, 21)), ("final assembly number", 19, 16, slice(0, 3)),
  ("long tag", 22, 20, slice(0, 32)), ("PV units", 44, 1, slice(0, 1)),
  ("transducer serial number", 49, 14, slice(0, 3)), ("number of response preambles", 59, 0, slice(12, 13)),
]


def value_before(steps, cmd):
  """The first valid answer to the read command `cmd`, if the test had not written that value yet."""
  writes = [write for _name, write, read, _place in WRITTEN if read == cmd]
  for st in steps:
    if st["cmd"] in writes:
      refused = st["rc"] != 0 if undamaged(st) else not st["rx"] and passed(st)
      if not refused:                            # written, or perhaps (its answer was lost)
        return None
    if st["cmd"] == cmd and valid(st):
      return st
  return None


def restored_text(steps):
  """Does the DUT have its old values again? From the frames, not from the verdicts."""
  written, changed = [], []
  for name, write, read, place in WRITTEN:
    seen = [st for st in steps if st["cmd"] in (write, read) and valid(st)]
    values = [resp_data(st) if st["cmd"] == write else resp_data(st)[place] for st in seen]
    if any(st["cmd"] == write for st in seen):
      written.append(name)
      if seen[0]["cmd"] == write or values[0] != values[-1]:
        changed.append(f"{name} (last seen in {seen[-1]['id']})")
  if changed:
    return f"The log does not show that these values were restored: {and_list(changed)}."
  return (f"The values that the test wrote ({', '.join(written)}) were restored: the last value of each "
          "in the log is the first one." if written else "")


def cold_start_text(steps):
  """What the log shows of the Cold Start bit, which each master gets once after a power-up."""
  text = []
  for verdict in (True, False):
    ids = [st["id"] for st in steps if "UAL010" in st["label"] and passed(st) is verdict]
    if ids:
      text.append(f"Step{'s' * (len(ids) > 1)} {and_list(ids)} {'passed' if verdict else 'failed'}.")
  at_first, later = [], []
  for master in ("primary", "secondary"):
    answers = [st for st in steps if undamaged(st) and st["status"] is not None
               and (st["txf"]["addr"][0] >= 0x80) is (master == "primary")]
    at_first += [f"to the {master} master ({st['id']})" for st in answers[:1] if st["status"] & 0x20]
    later += [st["id"] for st in answers[1:] if st["status"] & 0x20]
  if later:
    text.append("The Cold Start bit (0x20) was also set after the first response to a master "
                f"({id_list(later)}): the DUT restarted during the run or does not clear the bit.")
  elif at_first:
    text.append(f"The Cold Start bit (0x20) was set only in the first response {and_list(at_first)}. The "
                "log does not show when the DUT was last powered up, so the cold start behaviour of both "
                "masters after a power cycle is not demonstrated.")
  else:
    text.append("The Cold Start bit (0x20) was not set in any response, so the log does not show the "
                "cold start behaviour.")
  return " ".join(text)


def unclassified(steps):
  """Device variables with classification 0 in Command 54."""
  return sorted({data_byte(st, 0) for st in steps if st["cmd"] == 54 and data_byte(st, 21) == 0})


def description(scn):
  """Present description of a logged scenario; None if its steps have changed since."""
  now = next((v for k, v in SCN.SCENARIOS.items() if int(k.split(" ")[0]) == scn["no"]), None)
  if now and {st["label"] for st in scn["steps"]} <= {st["label"] for st in now["steps"]}:
    return now.get("description", "")
  return None


def first(steps, pred):
  for s in steps:
    if pred(s):
      return s
  return None


def examples(cmd, steps):
  """The transactions of a command that the report shows decoded: a representative one, one for
  each other response code and one for each address and reason without an answer; of Command 0
  also the long address and the secondary master."""
  answered = [s for s in steps if s["rx"]]
  rep = (first(answered, lambda s: s["rc"] == 0 and bool(s["txf"]["data"]) is (cmd in REQ))
         or first(answered, lambda s: s["rc"] == 0) or first(answered, bool) or steps[0])
  shown = [rep]
  for rc in sorted({s["rc"] for s in answered if s["rc"] is not None} - {rep["rc"]}):
    shown.append(first(answered, lambda s, rc=rc: s["rc"] == rc))
  if cmd == 0:
    for pred in (lambda s: s["txf"]["long"], lambda s: not s["txf"]["addr"][0] & 0x80):
      x = first(answered, pred)
      if x and x not in shown:
        shown.append(x)
  silent = {}
  for s in steps:
    if not s["rx"]:
      silent.setdefault((variant(s).split(",")[0], silence_reason(s) if passed(s) else "missing"), s)
  return shown + [s for s in silent.values() if s not in shown]


def build(args):
  log_sha = hashlib.sha256(open(args.log, "rb").read()).hexdigest()
  log_name = os.path.basename(args.log)
  m = re.match(r"hart_log_(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)", log_name)
  if not m:
    sys.exit(f"cannot read the recording time from the log file name {log_name!r} "
             "(expected hart_log_YYYYMMDD_HHMMSS...)")
  rec_date, rec_time = "-".join(m.group(1, 2, 3)), ":".join(m.group(4, 5))
  scns, meta, nlines = parse_log(args.log)
  manual = manual_scenarios(meta)
  if not manual or any(s["no"] in manual for s in scns):
    print("WARNING: not the log of just one RUN ALL run (skipped scenarios: "
          f"{and_list(manual) or 'none'}), but the text of this report is written for one")
  steps = [st for s in scns for st in s["steps"]]
  sent = [st for st in steps if st["txf"]]
  by_cmd = {}
  for st in sent:
    by_cmd.setdefault(st["cmd"], []).append(st)
  cmds = sorted(by_cmd)
  c0 = value_before(steps, 0)
  if not c0 or data_byte(c0, 6) is None:
    sys.exit("no valid answer to Command 0 in the log: the device under test is not known")
  sw_rev = data_byte(c0, 6)
  descs = {s["no"]: description(s) for s in scns}
  changed = [no for no, text in descs.items() if text is None]
  if changed:
    print(f"WARNING: scenarios changed since the log was recorded: {and_list(changed)}. Their "
          "descriptions are left out; the repository version that recorded the log has them")
  n_rx = sum(1 for st in steps if st["rx"])
  n_pass = sum(1 for st in steps if passed(st))
  n_fail = len(steps) - n_pass

  d = prepare_template(args.template, args.fw, log_name)
  B = Builder(d)
  B.toc()
  B.page_break()

  # ---------------------------------------------------------------- 1
  B.heading("1  Purpose and scope", 1)
  B.para(f"This document is {DOC['number']} \"{DOC['title']}\", Rev {DOC['rev']}, dated "
         f"{DOC['date']}. It records the HART communication unit functional test of the 481 "
         f"Back-Up Overspeed Module (BUOS) with firmware V{args.fw}: for every HART command "
         "that was sent to the device, the request frame, the response frame and their "
         "byte-by-byte meaning.")
  B.para(f"The test was run with the {TOOL} (Ectron in-house HART master) in \"Run All\" mode: "
         f"{len(scns)} automatic test scenarios, {len(sent)} request/response transactions, "
         f"{len(cmds)} different command numbers. All frames in this document are copied from "
         f"the raw test log ({log_name}); the log file itself is embedded in Appendix A.")
  B.para("The device identity read during the test is in Section 4, the results summary in "
         "Section 5, the command-by-command record in Section 6 and the scenario-by-scenario "
         "record in Section 7. Section 8 lists what this test does not cover.")
  B.heading("1.1  Reference documents", 2)
  B.caption(1, "Reference documents")
  B.table(["ID", "Document", "Revision / date"], [
    ("R1", "HCF_SPEC-13 HART Communication Protocol Specification", "HART 7"),
    ("R2", "HCF_SPEC-81 Token-Passing Data Link Layer Specification (frame format, checksum)", "HART 7"),
    ("R3", "HCF_SPEC-127 Universal Command Specification", "HART 7"),
    ("R4", "HCF_SPEC-151 Common Practice Command Specification", "HART 7"),
    ("R5", "HCF_SPEC-183 Common Tables Specification (units, classification codes)", "HART 7"),
    ("R6", "BUOS-TP-001 Verification & Validation Test Plan", "Draft B, 2026-11-12"),
    ("R7", f"Test log {log_name}", f"Recorded {rec_date} {rec_time}; SHA-256 {log_sha}"),
    ("R8", f"{TOOL}, scenario definitions scenarios.py (repository hart_master_simulator)",
     TOOL.rsplit(" ", 1)[1]),
  ], [720, 6624, 2736])
  B.heading("1.2  Terms", 2)
  for t in [
    "DUT: device under test – the BUOS with firmware V%s." % args.fw,
    "Master / field device: the HART master (test tool) sends requests (STX frames); the field "
    "device (DUT) answers with ACK frames.",
    "Primary / secondary master: identified by bit 7 of the first address byte (1 = primary).",
    "Short address: 1-byte polling address (0–63). Long address: 5-byte unique address "
    "(expanded device type + device ID); all zero = broadcast address.",
    "RC: response code, first status byte of a response. Status: field device status, second "
    "status byte.",
    "PV, SV, TV, QV: primary, secondary, tertiary, quaternary dynamic variable.",
    "Transaction ID Sxx-Tnnn: scenario xx, step nnn of the test log (step [nnn] after the "
    "line \"SCENARIO xx START\" in the log file of Appendix A). Every frame in this document "
    "carries this ID; it is the same in Sections 6 and 7.",
    "Universal / Common Practice: HART command classes defined in R3 / R4.",
  ]:
    B.bullet(t)

  # ---------------------------------------------------------------- 2
  B.heading("2  Test setup", 1)
  B.caption(2, "Test setup")
  B.table(None, [
    ("Device under test", "481 Back-Up Overspeed Module (BUOS), Ectron Model M1334 (481C), "
                          "P/N 481-500-02, digital board 481-600d Rev D3"),
    ("Firmware", f"V{args.fw} (reported by Command 0 as software revision {sw_rev})"),
    ("Test tool", f"{TOOL}, HART primary/secondary master on a PC"),
    ("Physical layer", f"HART FSK modem on serial port {meta['port'] or '(not named in the log)'}, "
                       "1200 bit/s, 8 data bits, odd parity, 1 stop bit"),
    ("Run mode", "Run All – automatic scenarios in sequence, no operator action"),
    ("Scenarios run", f"{len(scns)} of {len(scns) + len(manual)} (see Section 8 for the "
                      f"{len(manual)} manual ones)"),
    ("Test date", f"{rec_date}, start {rec_time} (from the log file name)"),
    ("Raw evidence", f"{log_name}\n{nlines} lines\nSHA-256 {log_sha}"),
  ], [2880, 7200], label_col=True)
  B.para("The SHA-256 hash identifies the log file this report was generated from. Any change "
         "to the log changes the hash.")

  # ---------------------------------------------------------------- 3
  B.heading("3  How to read the frame records", 1)
  preambles = has_preambles(sent)
  B.para("Each HART frame is shown twice: first as the raw bytes exactly as logged "
         "(hexadecimal, in transmission order), then as a field table. In the field table, "
         f"\"Byte\" is the position in the frame counted from 0 ({byte_0_text(sent)}), "
         "\"Raw\" are the bytes of the field and \"Value / meaning\" is the decoded content.")
  B.caption(3, "HART frame structure (R2)")
  B.table(["Field", "Length", "Content"], [
    ("Preamble", "2 or more bytes", "0xFF bytes for receiver synchronisation"),
    ("Delimiter", "1 byte", "Frame type and address format: 0x02 / 0x82 request (STX), "
                            "0x06 / 0x86 response (ACK); bit 7 = long address, bits 6–5 = "
                            "number of expansion bytes, bits 4–3 = physical layer type"),
    ("Address", "1 or 5 bytes", "Bit 7 of the first byte = master (1 primary, 0 secondary), "
                                "bit 6 = burst mode. Short: polling address in bits 5–0. "
                                "Long: expanded device type (14 bits) + 3-byte device ID"),
    ("Expansion", "0–3 bytes", "Only if the delimiter announces it"),
    ("Command", "1 byte", "Command number"),
    ("Byte count", "1 byte", "Number of bytes between the byte count and the checksum"),
    ("Response code", "1 byte", "Responses only. 0 = success; bit 7 set (128 and more) = "
                                "communication error, the request was not executed; other "
                                "values see R3/R4"),
    ("Field device status", "1 byte", "Responses only. Bit 7 malfunction, 6 configuration "
                                       "changed, 5 cold start, 4 more status available, "
                                       "3 loop current fixed, 2 loop current saturated, "
                                       "1 non-PV out of limits, 0 PV out of limits"),
    ("Data", "0–n bytes", "Command-specific request or response data"),
    ("Checksum", "1 byte", "XOR of all bytes from the delimiter through the last data byte"),
  ], [1800, 1440, 6840])
  B.para("Floating-point values are IEEE 754 single precision, most significant byte first. "
         "Text fields are HART packed ASCII (6 bits per character) unless stated otherwise. "
         "Units are HART unit codes (R5). The \"Variant\" column of the transaction tables "
         "gives the address mode (short n / long / broadcast), the master (P primary, "
         f"S secondary){' and the number of request preambles' if preambles else ''}.")
  B.para(preamble_text(steps))
  B.para(checksum_text(steps))

  # ---------------------------------------------------------------- 4
  B.heading("4  Device identification", 1)
  B.para("Values reported by the DUT before the test wrote them; the last column names the "
         "transaction. " + restored_text(steps))
  ident = []
  def add_ident(cmd, pick=None):
    st = value_before(steps, cmd)
    for (_b, name, _raw, val) in layout_rows(RESP[cmd], resp_data(st), 0) if st else []:
      if not name.startswith("Expansion") and (not pick or name in pick):
        ident.append((name, val, f"Cmd {cmd}, {st['id']}"))
  for cmd in (0, 7, 12, 13, 20, 16, 14):
    add_ident(cmd)
  add_ident(15, pick={"PV range values units", "PV upper range value", "PV lower range value",
                      "PV damping value (s)", "Write protect code", "PV transfer function"})
  add_ident(50)
  B.caption(4, "DUT identification as read over HART")
  B.table(["Parameter", "Value", "Source"], ident, [3240, 4680, 2160], label_col=True)
  fw_ok = args.fw.split(".")[-1].lstrip("0") == str(sw_rev)
  B.para(f"The software revision reported by Command 0 ({sw_rev}) "
         + ("matches" if fw_ok else "DOES NOT MATCH") + f" the firmware under test, V{args.fw}.")
  if not fw_ok:
    print(f"WARNING: Command 0 software revision {sw_rev} does not match --fw {args.fw}")

  # ---------------------------------------------------------------- 5
  B.heading("5  Results summary", 1)
  B.para(f"Result of the run: {n_pass} of {len(steps)} steps passed, {n_fail} failed. "
         f"The DUT answered {n_rx} requests. {silence_text(steps)}")
  B.caption(5, "Results per scenario")
  rows = []
  for s in scns:
    np_ = sum(1 for st in s["steps"] if passed(st))
    rows.append((str(s["no"]), s["title"], str(len(s["steps"])), str(np_),
                 str(len(s["steps"]) - np_), "PASS" if np_ == len(s["steps"]) else "FAIL"))
  rows.append(("", "Total", str(len(steps)), str(n_pass), str(n_fail),
               "PASS" if not n_fail else "FAIL"))
  B.table(["No.", "Scenario", "Steps", "Passed", "Failed", "Result"], rows,
          [720, 5400, 900, 1020, 1020, 1020])
  B.source(f"Scenarios {and_list(manual)} need operator action (power cycle) and are not part "
           "of this run; see Section 8.")

  B.caption(5, "Command coverage")
  rows = []
  for c in cmds:
    sts = by_cmd[c]
    rcs = sorted({st["rc"] for st in sts if st["rc"] is not None})
    silent = sum(1 for st in sts if not st["rx"])
    impl = ("No (RC 64)" if rcs == [64] else "Yes") if rcs else "–"
    rc_s = ", ".join(str(r) for r in rcs) + (f"; no reply ×{silent}" if silent else "")
    rows.append((str(c), CMD_NAMES.get(c, "?"), cmd_class(c), str(len(sts)), rc_s, impl,
                 f"6.{cmds.index(c) + 1}"))
  B.table(["Cmd", "Name", "Class", "Count", "Response codes seen", "Implemented",
           "Section"], rows, [600, 3480, 1500, 760, 1700, 1180, 860], size=15)
  absent = [c for c in cmds if c in UNIVERSAL and {st["rc"] for st in by_cmd[c]} - {None} == {64}]
  B.source("Implemented = the DUT executes the command; \"No (RC 64)\" = the DUT answers "
           "\"Command not implemented\" as required for commands the BUOS does not support."
           + (f" Every field device must implement the Universal commands; missing: {and_list(absent)}."
              if absent else ""))

  # ---------------------------------------------------------------- 6
  B.page_break()
  B.heading("6  Command record", 1)
  B.para("One subsection per command number, in numerical order. Each subsection shows one "
         "representative transaction fully decoded, one decoded example for each other "
         "response code that occurred and for each kind of request without an answer, and a "
         "list of all transactions with this command.")
  FIELD_W = [900, 2700, 2340, 4140]
  for k, c in enumerate(cmds, 1):
    sts = by_cmd[c]
    B.heading(f"6.{k}  Command {c} – {CMD_NAMES.get(c, '?')}", 2)
    B.para(f"Class: {cmd_class(c)}. Transactions in this run: {len(sts)}.")
    for ex_n, st in enumerate(examples(c, sts)):
      what = "Representative transaction" if ex_n == 0 else "Further example"
      res = short_result(st)
      B.para(f"{what} {st['id']} – \"{st['label']}\" – {res}", bold=True, after=40, keep=True)
      B.hexbox(f"Request (master → DUT), {len(st['tx'])} bytes:", st["tx"])
      B.caption(6, f"Command {c} request, {st['id']}")
      B.table(["Byte", "Field", "Raw", "Value / meaning"], frame_rows(st["tx"], True),
              FIELD_W, mono_cols=(2,), size=15)
      if st["rx"]:
        B.hexbox(f"Response (DUT → master), {len(st['rx'])} bytes:", st["rx"])
        B.caption(6, f"Command {c} response, {st['id']}")
        B.table(["Byte", "Field", "Raw", "Value / meaning"], frame_rows(st["rx"], False),
                FIELD_W, mono_cols=(2,), size=15)
      else:
        B.para("Response: none within the response time-out – "
               + ("this is the required behaviour for this request."
                  if passed(st) else "this request needs an answer."), after=60)
      if st["info"]:
        B.source("Test tool note: " + st["info"])
    B.caption(6, f"All Command {c} transactions")
    rows = [(st["id"], st["label"], variant(st),
             "–" if st["rc"] is None else str(st["rc"]),
             "–" if st["status"] is None else f"0x{st['status']:02X}", short_result(st))
            for st in sts]
    B.table(["ID", "Step", "Variant", "RC", "Status", "Result"], rows,
            [1080, 3600, 1980, 500, 720, 2200], size=15)

  # ---------------------------------------------------------------- 7
  B.page_break()
  B.heading("7  Scenario record", 1)
  B.para("The scenarios in the order they were run. The purpose text is the scenario "
         "description from the test tool. The frames of every step are in the test log "
         "embedded in Appendix A; decoded examples are in Section 6.")
  for s in scns:
    B.heading(f"7.{s['seq']}  Scenario {s['no']} – {s['title']}", 2)
    if descs[s["no"]] is None:
      B.source("The test tool has changed this scenario since the log was recorded; its present "
               "description does not apply and is left out.")
    for kind, text in desc_blocks(descs[s["no"]] or ""):
      if kind == "bullet":
        B.bullet(text)
      else:
        B.para(text, after=40)
    B.caption(7, f"Scenario {s['no']} steps")
    rows = [(st["id"], st["label"], "–" if st["cmd"] is None else str(st["cmd"]), variant(st),
             "–" if st["rc"] is None else str(st["rc"]),
             "–" if st["status"] is None else f"0x{st['status']:02X}", short_result(st))
            for st in s["steps"]]
    B.table(["ID", "Step", "Cmd", "Variant", "RC", "Status", "Result"], rows,
            [1080, 3240, 540, 1980, 500, 720, 2020], size=15)
    B.source(f"Test tool verdict: {s['done']}.")

  # ---------------------------------------------------------------- 8
  B.heading("8  Limitations and open items", 1)
  B.para("The following points are not covered by this test run. They are listed so that the "
         "coverage of this report is not over-stated.")
  rc7 = [st["id"] for st in steps if st["rc"] == 7]
  oi = [
    ("FTR-OI-01", "Write protection (RC 7 \"In write-protect mode\")",
     "The BUOS does not implement write protection: Command 15 reports write protect code "
     "251 (\"None\"). RC 7 cannot be produced, so the write-protect behaviour of the write "
     "commands is not tested. " + (f"RC 7 in this run: {id_list(rc7)}." if rc7 else
                                   "No request of this run was answered with RC 7."),
     "Open – not applicable unless write protection is added"),
    ("FTR-OI-02", "Power Cycle (manual) scenarios not run",
     "Scenarios that need an operator to power-cycle the DUT were skipped in Run All mode: "
     + meta["skipped"] + ". Not covered: Cold Start bit per master after power-up; "
     "non-volatile storage of message, tag, descriptor, date, final assembly number, long "
     "tag, configuration change counter, Configuration Changed bits and polling address "
     "across a power cycle"
     + ("; loop current mode across a power cycle; More Status Available for a new condition "
        "in Command 48" if 23 in manual else "") + ".",
     f"Open – run scenarios {', '.join(map(str, manual))} and issue as an addendum"),
  ]
  oi.append(("FTR-OI-03", "Cold Start bit (UAL010)",
             cold_start_text(steps) + " Covered by FTR-OI-02 (scenario 15).",
             "Open – together with FTR-OI-02"))
  if unclassified(steps):
    oi.append(("FTR-OI-04", "Command 54 classification",
               "Command 54 reports classification 0 (\"Not classified\") for device variable "
               f"{and_list(unclassified(steps))}. This is the device's design value, recorded for "
               "information.", "Information"))
  B.caption(8, f"{DOC['number']} open items")
  B.table(["ID", "Item", "Description", "Status"], oi, [1180, 1980, 5120, 1800], size=16)

  # ---------------------------------------------------------------- App A
  B.page_break()
  B.heading("Appendix A  Test log transcript", 1)
  B.para(f"Here is the full test log {log_name} with all {len(sent)} transactions, "
         "unchanged (double-click the icon to open it). Its SHA-256 hash is given in "
         "Section 2.")
  p = B.para()
  p.alignment = 1                                   # centred
  embed_file(d, p, args.log)

  # drop the template's figures: they are no longer referenced by the body
  xml = d.element.xml
  for rid, rel in list(d.part.rels.items()):
    if rel.reltype.endswith("/image") and f'"{rid}"' not in xml:
      d.part.drop_rel(rid)
  d.save(args.out)
  bad_rx, bad_tx, no_echo = frame_checks(steps)
  print(f"wrote {args.out}: {len(scns)} scenarios, {len(sent)} transactions, "
        f"{len(cmds)} commands; rx checksum errors {bad_rx}; bad tx {bad_tx}; "
        f"echo errors {no_echo}")


def main():
  ap = argparse.ArgumentParser(description=__doc__)
  ap.add_argument("--log", required=True)
  ap.add_argument("--template", default=os.path.join(
      HERE, "BUOS-HWAS-001_HWArchitecture_RevA_2026-11-12.docx"))
  ap.add_argument("--fw", default="2.30")
  ap.add_argument("--out", default=None)
  a = ap.parse_args()
  if not a.out:
    a.out = os.path.join(HERE, f"{DOC['number']}_HARTFunctionalTest_Rev{DOC['rev']}_"
                               f"{DOC['date']}.docx")
  build(a)


if __name__ == "__main__":
  main()
