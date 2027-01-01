import sys
import os
import json
import re
import time
import struct
import threading
import queue
import serial
import serial.tools.list_ports
from datetime import datetime
from PyQt5.QtWidgets import (
  QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
  QGridLayout, QLabel, QPushButton, QComboBox, QSpinBox, QDoubleSpinBox,
  QTextEdit, QGroupBox, QTabWidget, QLineEdit, QCheckBox, QSplitter,
  QFrame, QScrollArea, QSizePolicy, QStatusBar, QAction, QFileDialog,
  QMessageBox, QTableWidget, QTableWidgetItem, QHeaderView, QProgressBar,
  QStyledItemDelegate
)
from PyQt5.QtCore import Qt, QThread, pyqtSignal, QTimer, QSize
from PyQt5.QtGui import (QFont, QColor, QPalette, QTextCursor, QFontDatabase,
                         QTextBlockFormat)

from lib.scenarios import SCENARIOS
try:                                   # Windows taskbar button progress (Qt 5 only)
  from PyQt5.QtWinExtras import QWinTaskbarButton
except ImportError:
  QWinTaskbarButton = None
from lib.hart_codec import encode_packed_ascii, decode_packed_ascii
from lib.hart_rc import CMD_RESPONSE_CODES, SINGLE_DEFINITION
from lib.hart_tables import UNIT_CODES, DEVICE_STATUS_BITS, ALARM_SELECTION, WRITE_PROTECT
from lib.device_tab import DeviceTab
from lib.hart_cp import (CP_COMMANDS, CP_DECODERS, TRANSFER_FUNCTIONS, encode_cp_request,
                     fmt_float)

# --- HART PROTOCOL CONSTANTS ------------------------------------------------

HART_BAUD = 1200
HART_PARITY = serial.PARITY_ODD
HART_STOPBITS = serial.STOPBITS_ONE
HART_BYTESIZE = serial.EIGHTBITS

# Delimiter byte: bit 7 = long (unique-ID) address, bits 6-5 = number of
# expansion bytes, bits 4-3 = physical layer type, bits 2-0 = frame type.
# Primary vs secondary master is NOT in the delimiter: it is bit 7 of the
# (first) address byte.
FRAME_BACK = 0x01           # burst frame, slave -> masters
FRAME_STX  = 0x02           # master -> slave request (primary AND secondary)
FRAME_ACK  = 0x06           # slave -> master response
DELIM_LONG_BIT = 0x80
DELIM_SHORT_STX = FRAME_STX                    # 0x02
DELIM_LONG_STX  = DELIM_LONG_BIT | FRAME_STX   # 0x82
DELIM_SHORT_ACK = FRAME_ACK                    # 0x06
DELIM_LONG_ACK  = DELIM_LONG_BIT | FRAME_ACK   # 0x86
DELIM_EXPANSION_SHIFT = 5
MAX_EXPANSION_BYTES = 3

# Address byte 0 flags
ADDR_PRIMARY_MASTER_BIT = 0x80  # 1 = primary master, 0 = secondary master
ADDR_BURST_BIT          = 0x40  # set by a slave in burst mode (responses only)
ADDR_MASK               = 0x3F  # short polling address 0-63 / 6 LSBs of long addr

# The byte count is a single byte
MAX_DATA_BYTES = 255

# Long frame Broadcast Address (38 zero bits): only C11/C21 may use it
BROADCAST_UNIQUE_ID = bytes(5)

# Wire time per character: 1 start + 8 data + 1 parity + 1 stop (8O1)
HART_BITS_PER_CHAR = 11

# Slave time-out (Data Link Layer, STO): a slave must start its reply within
# 28 character times of the end of the request = 308 bit times = ~257 ms
HART_STO_CHARS = 28
HART_STO_MS = HART_STO_CHARS * HART_BITS_PER_CHAR / HART_BAUD * 1000.0
NO_ANSWER_S = HART_STO_MS / 1000.0 + 0.05   # ... as seen here, behind a USB adapter

# Longer than any frame (20 preambles, 255 data bytes): an answer that begins before the
# time-out is read to its end, but noise must not go on for ever
MAX_ANSWER_S = 300 * HART_BITS_PER_CHAR / HART_BAUD

# The receiver of a half-duplex modem may pick up a false byte or two while the line
# settles after our own request (the HART Test System records them too). No more than
# this many bytes, 0xFF not counted, are no answer: the shortest one has 7.
MAX_STRAY_BYTES = 2

# Response code byte with bit 7 set = communication error summary
COMM_STATUS_BITS = {
  0x40: "Vertical parity error",
  0x20: "Overrun error",
  0x10: "Framing error",
  0x08: "Longitudinal parity error",
  0x04: "Reserved",
  0x02: "Buffer overflow",
  0x01: "Reserved",
}

RESPONSE_CODES = {
  0:  "No command-specific error",
  1:  "Undefined",
  2:  "Invalid selection",
  3:  "Passed parameter too large",
  4:  "Passed parameter too small",
  5:  "Too few data bytes received",
  6:  "Device-specific command error",
  7:  "In write-protect mode",
  8:  "Update failure",
  9:  "Lower range too high",
  10: "Lower range too low",
  11: "Upper range too high",
  12: "Upper range too low",
  13: "Upper and lower range out of limits",
  14: "Span too small",
  15: "Not in correct mode",
  16: "Access restricted",
  17: "Invalid device variable index",
  18: "Invalid units code",
  19: "Device variable index not allowed",
  20: "Invalid extended device status",
  32: "Device busy",
  33: "Delayed response initiated",
  34: "Delayed response running",
  35: "Delayed response dead",
  36: "Delayed response conflict",
  38: "Tag Mismatch Error",
  64: "Command not implemented",
}


def response_code_text(cmd: int, rc: int) -> str:
  """Meaning of response code `rc` for command `cmd`: the command's own table
  (hart_rc.py, from the HART spec) where there is one, else the generic text."""
  codes = CMD_RESPONSE_CODES.get(cmd)
  if codes is not None:
    if rc in codes:
      return codes[rc]
    if rc in SINGLE_DEFINITION and rc in RESPONSE_CODES:
      return RESPONSE_CODES[rc]
    return f"Response code {rc} (undefined for Cmd{cmd})"
  return RESPONSE_CODES.get(rc, f"Response code {rc}")

# HART 7: 16-bit Manufacturer ID (C0 bytes 17-18)
KNOWN_MANUFACTURERS_16 = {
  0x61F6: "Ectron",
}

# HART 5: 8-bit Manufacturer ID (legacy C0 byte 1)
KNOWN_MANUFACTURERS = {
  0x00: "Unknown",
  0x01: "Emerson/Fisher/Rosemount",
  0x02: "Honeywell",
  0x03: "Yokogawa",
  0x04: "ABB",
  0x06: "Foxboro",
  0x13: "Endress+Hauser",
  0x1A: "Siemens",
  0x26: "Krohne",
  0x31: "Vega",
  0x44: "Pepperl+Fuchs",
  0x5A: "Rockwell/Allen-Bradley",
  0xE8: "Ectron",
}


# --- HART FRAME ENGINE ------------------------------------------------------

def calc_checksum(data: bytes) -> int:
  cs = 0
  for b in data:
    cs ^= b
  return cs


def _master_bit(master_type: str) -> int:
  return ADDR_PRIMARY_MASTER_BIT if master_type == "primary" else 0x00


def _build_frame(delimiter: int, addr_bytes: bytes, command: int, data: bytes,
                 preamble_count: int, expansion: bytes) -> bytes:
  if len(expansion) > MAX_EXPANSION_BYTES:
    raise ValueError(f"{len(expansion)} expansion bytes, maximum {MAX_EXPANSION_BYTES}")
  frame_body = (bytes([delimiter | len(expansion) << DELIM_EXPANSION_SHIFT]) + addr_bytes
                + expansion + bytes([command, len(data)]) + data)
  return bytes([0xFF] * preamble_count) + frame_body + bytes([calc_checksum(frame_body)])


def build_short_frame(address: int, command: int, data: bytes = b"",
                      preamble_count: int = 5, master_type: str = "primary",
                      delimiter: int = DELIM_SHORT_STX, expansion: bytes = b"") -> bytes:
  """STX request with a short (polling) address. The master type is bit 7 of
  the address byte (1 = primary, 0 = secondary); the delimiter is 0x02 for both.
  delimiter / expansion: other frames for data link layer tests; the number of
  expansion bytes is put into the delimiter here."""
  addr_byte = _master_bit(master_type) | (address & ADDR_MASK)
  return _build_frame(delimiter, bytes([addr_byte]), command, data, preamble_count, expansion)


def build_long_frame(unique_id: bytes, command: int, data: bytes = b"",
                     preamble_count: int = 5, master_type: str = "primary",
                     delimiter: int = DELIM_LONG_STX, expansion: bytes = b"") -> bytes:
  """STX request with a long (unique-ID) address.
  unique_id: 5 bytes = HART 7 Expanded Device Type (6 LSBs of MSB, LSB) +
  Device ID[3]; all zeros = Broadcast Address. Byte 0 bit 7 = primary master,
  bit 6 (burst) is always 0 in a master request.
  delimiter / expansion: as in build_short_frame."""
  addr_bytes = bytes([_master_bit(master_type) | (unique_id[0] & ADDR_MASK)]) + bytes(unique_id[1:5])
  return _build_frame(delimiter, addr_bytes, command, data, preamble_count, expansion)


def request_start(sent: bytes) -> int:
  """Index of the delimiter in what we sent: data link layer tests put other bytes, or
  the frame of another device, in front of the request. It is the first STX delimiter (then
  the first one of a slave) from which the rest is one complete frame with a correct check
  byte; if there is none, the first byte that is no preamble."""
  first = len(sent) - len(sent.lstrip(b"\xff"))
  for frame_types in ((FRAME_STX,), (FRAME_ACK, FRAME_BACK)):
    for i in range(first, len(sent)):
      if sent[i] & 0x07 in frame_types:
        count_at = i + (7 if sent[i] & DELIM_LONG_BIT else 3) + (sent[i] >> DELIM_EXPANSION_SHIFT & 0x03)
        if count_at < len(sent) and count_at + sent[count_at] + 2 == len(sent) and not calc_checksum(sent[i:]):
          return i
  return first


def _preamble_runs(raw: bytes) -> list[tuple[int, int]]:
  """(index of the byte after it, length) of every run of 0xFF in front of another byte."""
  return [(m.end(), m.end() - m.start()) for m in re.finditer(rb"\xff+(?=[^\xff])", raw)]


def _answer_start(raw: bytes) -> tuple[int, int] | None:
  """(delimiter index, preamble count) of the first slave frame (ACK or BACK) that
  follows at least 2 preambles, or None. A half-duplex modem may echo our own STX
  request first; that echo is skipped, like stray bytes."""
  for i, preambles in _preamble_runs(raw):
    if preambles >= 2 and raw[i] & 0x07 in (FRAME_ACK, FRAME_BACK):
      return i, preambles
  return None


def _find_frame_start(raw: bytes) -> tuple[int, int]:
  """_answer_start(), or the first byte after a preamble if there is no slave frame. No
  preamble at all (the modem dropped every one): the first byte."""
  leading = len(raw) - len(raw.lstrip(b"\xff"))
  return _answer_start(raw) or next(iter(_preamble_runs(raw)), (leading, leading))


def parse_response(raw: bytes) -> dict | None:
  if not raw:
    return None

  i, preamble_count = _find_frame_start(raw)

  if i >= len(raw):
    return {"error": "Only preamble bytes received", "preamble_count": preamble_count}

  delimiter = raw[i]
  is_long = (delimiter & DELIM_LONG_BIT) != 0
  frame_type = delimiter & 0x07
  n_expansion = (delimiter >> 5) & 0x03

  try:
    addr_len = 5 if is_long else 1
    addr_start = i + 1
    cmd_pos = addr_start + addr_len + n_expansion
    if cmd_pos + 1 >= len(raw):
      return {"error": "Frame too short (%s addr)" % ("long" if is_long else "short"), "raw": raw}
    addr = raw[addr_start:addr_start + addr_len]
    cmd = raw[cmd_pos]
    byte_count = raw[cmd_pos + 1]
    frame_start = i
    data_start = cmd_pos + 2

    actual_payload = raw[data_start:data_start + byte_count]
    checksum_byte = raw[data_start + byte_count] if data_start + byte_count < len(raw) else None

    # Verify checksum (delimiter .. last data byte)
    frame_for_cs = raw[frame_start:data_start + byte_count]
    expected_cs = calc_checksum(frame_for_cs)
    cs_ok = (checksum_byte == expected_cs) if checksum_byte is not None else False
    complete = len(actual_payload) == byte_count

    # Status bytes
    st1 = actual_payload[0] if len(actual_payload) > 0 else 0
    st2 = actual_payload[1] if len(actual_payload) > 1 else 0
    payload = actual_payload[2:] if len(actual_payload) > 2 else b""

    # Response code byte: bit 7 set = communication error summary
    comm_error = (st1 & 0x80) != 0
    if comm_error:
      comm_errors = [desc for bit, desc in COMM_STATUS_BITS.items() if st1 & bit]
      status_text = "COMM ERROR: " + (", ".join(comm_errors) if comm_errors else "unknown")
    else:
      status_text = response_code_text(cmd, st1)

    dev_flags = [desc for bit, desc in DEVICE_STATUS_BITS.items() if st2 & bit]

    return {
      "ok": True,
      "delimiter": delimiter,
      "frame_type": frame_type,
      "is_ack": frame_type == FRAME_ACK,
      "is_long": is_long,
      "is_burst": bool(addr and (addr[0] & ADDR_BURST_BIT)),
      "is_primary": bool(addr and (addr[0] & ADDR_PRIMARY_MASTER_BIT)),
      "address": addr,
      "cmd": cmd,
      "byte_count": byte_count,
      "complete": complete,
      "st1": st1,
      "st2": st2,
      "comm_error": comm_error,
      "status_text": status_text,
      "dev_flags": dev_flags,
      "payload": payload,
      "trailing": raw[data_start + byte_count + 1:],     # received after the check byte
      "checksum_byte": checksum_byte,
      "expected_cs": expected_cs,
      "cs_ok": cs_ok,
      "preamble_count": preamble_count,
      "raw": raw,
    }
  except Exception as e:
    return {"error": str(e), "raw": raw}


def _split_received(raw: bytes, request: bytes) -> tuple[bytes, bytes]:
  """(stray bytes, the slave's answer) in what was received. A half-duplex modem may
  echo our own request on RX (possibly with a different number of preambles, or
  without its first bytes); a leading echo is removed."""
  at = request_start(request)
  k = raw.find(request[at:]) if at < len(request) else -1
  if k >= 0 and request[:at].endswith(raw[:k].lstrip(b"\xff")):
    raw = raw[k + len(request) - at:]
  start = _answer_start(raw)
  if start:
    k = start[0] - start[1]
    return raw[:k], raw[k:]
  # damaged beyond recognition, but still an answer?
  return (b"", raw) if len(raw) - raw.count(0xFF) > MAX_STRAY_BYTES else (raw, b"")


def extract_reply(raw: bytes, request: bytes) -> bytes:
  """The slave's answer in what was received after `request`, from its first preamble on;
  b"" if nothing but an echo of the request, preambles or stray bytes arrived."""
  return _split_received(raw, request)[1]


def stray_bytes(raw: bytes, request: bytes) -> bytes:
  """Bytes received in front of the slave's answer, or instead of one."""
  return _split_received(raw, request)[0]


def _stray_remark(stray: bytes) -> str:
  return f"Stray bytes received after the request: {stray.hex(' ')}."


def frame_tx_time_s(frame: bytes) -> float:
  """Time the frame needs on the wire at 1200 baud, 8O1."""
  return len(frame) * HART_BITS_PER_CHAR / HART_BAUD


def hart_exchange(port, frame: bytes, timeout_s: float,
                  stop_evt: threading.Event | None = None,
                  hurry_evt: threading.Event | None = None) -> tuple[bytes, float, bytes]:
  """Send `frame`, collect the answer. Returns (reply, latency_ms, raw):
  reply = slave bytes without any echo of the request or stray bytes in front
  (b"" = no response), latency from end of our transmission to the first reply
  byte, raw = everything received.
  An answer must begin within `timeout_s`; it is then read to its end.
  Setting `stop_evt` ends the exchange at once (disconnect). Setting `hurry_evt`
  (ABORT) ends it as soon as the line is free for the next request: an answer that
  has begun is read to its end, one that is overdue is not waited for."""
  port.reset_input_buffer()
  # The last bit leaves the wire one frame time after the write starts: a USB
  # adapter's write() returns at once, a native UART's only when (nearly) all
  # is sent - so time it from the start of the write, not from its return.
  t_write = time.perf_counter()
  port.write(frame)
  port.flush()
  t_tx_end = t_write + frame_tx_time_s(frame)
  remaining = t_tx_end - time.perf_counter()
  if remaining > 0:
    time.sleep(remaining)

  raw = b""
  arrivals = []                      # (offset in raw, arrival time) per chunk
  deadline = t_tx_end + timeout_s
  while time.perf_counter() < deadline:
    if stop_evt is not None and stop_evt.is_set():
      break
    waiting = port.in_waiting
    if waiting:
      t_seen = time.perf_counter()
      chunk = port.read(waiting)
      arrivals.append((len(raw), t_seen))
      raw += chunk
      deadline = max(deadline, min(t_seen + 0.2, t_tx_end + timeout_s + MAX_ANSWER_S))
      time.sleep(0.02)
      continue
    reply = extract_reply(raw, frame)
    overdue = time.perf_counter() > t_tx_end + NO_ANSWER_S
    if reply and (_answer_start(reply) or overdue):
      time.sleep(0.05)               # 50 ms of silence: the answer is complete
      if not port.in_waiting:
        break
    elif overdue and hurry_evt is not None and hurry_evt.is_set():
      break
    else:
      time.sleep(0.005)              # waiting for the first byte: fine-grained

  reply = extract_reply(raw, frame)
  if reply:
    first = len(raw) - len(reply)
    t_first = [t for off, t in arrivals if off <= first][-1]
    latency_ms = (t_first - t_tx_end) * 1000.0
  else:
    latency_ms = (time.perf_counter() - t_tx_end) * 1000.0  # timeout, no response
  return reply, latency_ms, raw


# --- COMMAND DECODERS -------------------------------------------------------

# HART 7 Command 0 (22 data bytes; see hart_spec c0_read_unique_identifier)
def decode_cmd0(payload: bytes) -> dict:
  payload_len = len(payload)
  if payload_len < 11:
    return {"error": f"Invalid payload length: {payload_len} bytes. Too short."}

  # HART 6/7 expanded format: byte 0 = 254
  if payload[0] == 254:
    if payload_len < 12:
      return {"error": f"Expanded format error: Minimum 12 bytes required, got {payload_len}"}

    hart_rev = payload[4]
    exp_dev_type = (payload[1] << 8) | payload[2]
    dev_id = payload[9:12]
    p = lambda n: payload[n] if payload_len > n else None
    mfr = ((payload[17] << 8) | payload[18]) if payload_len > 18 else None
    dist = ((payload[19] << 8) | payload[20]) if payload_len > 20 else None
    result = {
      "Protocol Format": f"HART {hart_rev} (Expanded, {payload_len}B)",
      "Expanded Device Type": f"0x{exp_dev_type:04X}",
      "Min preambles (request)": p(3),
      "HART revision": hart_rev,
      "Device revision": payload[5],
      "Software revision": payload[6],
      "Hardware revision": payload[7] >> 3,
      "Physical signaling code": payload[7] & 0x07,
      "Flags": f"0x{payload[8]:02X}",
      "Device ID": f"{dev_id[0]:02X}:{dev_id[1]:02X}:{dev_id[2]:02X}",
      "Response preambles": p(12),
      "Last Device Variable code": p(13),
      "Config Change Count": ((payload[14] << 8) | payload[15]) if payload_len > 15 else None,
      "Extended Device Status": f"0x{payload[16]:02X}" if payload_len > 16 else None,
      "Manufacturer ID": (f"0x{mfr:04X} ({KNOWN_MANUFACTURERS_16.get(mfr, 'unknown')})"
                          if mfr is not None else None),
      "Private Label Distributor": f"0x{dist:04X}" if dist is not None else None,
      "Device Profile": p(21),
      # HART 7 long address: 6 LSBs of Expanded Device Type MSB, its LSB, Device ID
      "_unique_id": bytes([payload[1] & ADDR_MASK, payload[2]]) + bytes(dev_id),
    }
    if hart_rev >= 7 and payload_len < 22:
      result["Warning"] = f"HART 7 Command 0 has 22 data bytes, got {payload_len}"
    return result

  # HART 5 format (12 data bytes): byte 0 = Manufacturer ID, byte 1 = Device Type
  if payload_len < 12:
    if payload_len == 11 and payload[3] <= 6:
      mfr_id = payload[0]
      dev_type = payload[1]
      return {
        "Protocol Format": "Non-standard HART 5 (Truncated)",
        "Manufacturer ID": f"0x{mfr_id:02X}",
        "Device type code": f"0x{dev_type:02X}",
        "HART revision": payload[3],
        "_unique_id": bytes([mfr_id & ADDR_MASK, dev_type]) + payload[8:11]
      }
    return {"error": f"HART 5 format error: Expected 12 bytes, got {payload_len}"}

  hart_rev = payload[3]
  if hart_rev > 5:
    return {"error": f"HART 5 format error: byte 0 is not 254 but HART Revision is {hart_rev}"}

  mfr_id = payload[0]
  dev_type = payload[1]
  dev_id = payload[8:11]
  return {
    "Protocol Format": "HART 5 (Legacy)",
    "Manufacturer ID": f"0x{mfr_id:02X} ({KNOWN_MANUFACTURERS.get(mfr_id, 'unknown')})",
    "Device type code": f"0x{dev_type:02X}",
    "HART revision": hart_rev,
    "Device revision": payload[4],
    "Software revision": payload[5],
    "Hardware revision": payload[6] >> 3,
    "Flags": f"0x{payload[7]:02X}",
    "Device ID": f"{dev_id[0]:02X}:{dev_id[1]:02X}:{dev_id[2]:02X}",
    "_unique_id": bytes([mfr_id & ADDR_MASK, dev_type]) + bytes(dev_id),
  }


def decode_cmd1(payload: bytes) -> dict:
  if len(payload) < 5:
    return {"error": f"Too short: {len(payload)} bytes"}
  unit = payload[0]
  value = struct.unpack(">f", payload[1:5])[0]
  return {
    "PV unit code": f"{unit} ({UNIT_CODES.get(unit, 'unknown')})",
    "PV value": f"{value:.4f}",
  }


def decode_cmd2(payload: bytes) -> dict:
  if len(payload) < 8:
    return {"error": f"Too short: {len(payload)} bytes"}
  current = struct.unpack(">f", payload[0:4])[0]
  pct = struct.unpack(">f", payload[4:8])[0]
  return {
    "Loop current": f"{current:.4f} mA",
    "PV % of range": f"{pct:.2f} %",
  }


def decode_cmd3(payload: bytes) -> dict:
  if len(payload) < 4:
    return {"error": f"Too short: {len(payload)} bytes"}
  result = {}
  current = struct.unpack(">f", payload[0:4])[0]
  result["Loop current"] = f"{current:.4f} mA"
  offset = 4
  var_names = ["PV", "SV", "TV", "QV"]
  for name in var_names:
    if offset + 5 <= len(payload):
      unit = payload[offset]
      val = struct.unpack(">f", payload[offset+1:offset+5])[0]
      result[f"{name} unit"] = f"{unit} ({UNIT_CODES.get(unit, 'unknown')})"
      result[f"{name} value"] = f"{val:.4f}"
      offset += 5
  return result


def decode_cmd6(payload: bytes) -> dict:
  """C6 response / C7: polling address + loop current mode"""
  if len(payload) < 2:
    return {"error": f"Too short: {len(payload)} bytes (need 2)"}
  return {
    "Polling address": payload[0],
    "Loop current mode": f"{payload[1]} ({'enabled' if payload[1] else 'disabled'})",
  }


def decode_cmd12(payload: bytes) -> dict:
  if len(payload) < 24:
    return {"error": f"Too short: {len(payload)} bytes"}
  msg = _decode_packed_ascii(payload[:24])
  return {"Message": msg}


def decode_cmd13(payload: bytes) -> dict:
  if len(payload) < 21:
    return {"error": f"Too short: {len(payload)} bytes"}
  tag = _decode_packed_ascii(payload[:6])
  descriptor = _decode_packed_ascii(payload[6:18])
  day = payload[18]
  month = payload[19]
  year = payload[20]
  return {
    "Tag": tag.strip(),
    "Descriptor": descriptor.strip(),
    "Date": f"{day:02d}/{month:02d}/{1900+year}",
  }


def decode_cmd14(payload: bytes) -> dict:
  """C14: transducer serial[3], limits/min span units, upper, lower, min span"""
  if len(payload) < 16:
    return {"error": f"Too short: {len(payload)} bytes (need 16)"}
  serial_no = (payload[0] << 16) | (payload[1] << 8) | payload[2]
  units = payload[3]
  upper = struct.unpack(">f", payload[4:8])[0]
  lower = struct.unpack(">f", payload[8:12])[0]
  min_span = struct.unpack(">f", payload[12:16])[0]
  return {
    "PV transducer S/N": f"{serial_no}",
    "Limits/min span units": f"{units} ({UNIT_CODES.get(units, 'unknown')})",
    "Upper transducer limit": f"{upper:.4f}",
    "Lower transducer limit": f"{lower:.4f}",
    "Minimum span": f"{min_span:.4f}",
  }


def decode_cmd15(payload: bytes) -> dict:
  """C15 Read Device Information (18 data bytes)."""
  if len(payload) < 18:
    return {"error": f"Too short: {len(payload)} bytes (need 18)"}
  alarm, tf, units, wp = payload[0], payload[1], payload[2], payload[15]
  return {
    "PV alarm selection": f"{alarm} ({ALARM_SELECTION.get(alarm, 'unknown')})",
    "PV transfer function": f"{tf} ({TRANSFER_FUNCTIONS.get(tf, 'unknown')})",
    "PV range units": f"{units} ({UNIT_CODES.get(units, 'unknown')})",
    "PV upper range value": fmt_float(payload[3:7]),
    "PV lower range value": fmt_float(payload[7:11]),
    "PV damping": fmt_float(payload[11:15]) + " s",
    "Write protect": f"{wp} ({WRITE_PROTECT.get(wp, 'unknown')})",
    "Reserved (250)": str(payload[16]),
    "PV analog channel flags": f"0x{payload[17]:02X}",
  }


def decode_cmd16(payload: bytes) -> dict:
  if len(payload) < 3:
    return {"error": f"Too short: {len(payload)} bytes (need 3)"}
  return {"Final assembly number": (payload[0] << 16) | (payload[1] << 8) | payload[2]}


def decode_cmd20(payload: bytes) -> dict:
  if len(payload) != 32:
    return {"error": f"Invalid payload length for Cmd20: {len(payload)} bytes (need 32)"}

  try:
    long_tag = payload.decode('latin-1').rstrip(" \x00").strip()   # space or NUL padded
  except Exception as e:
    return {"error": f"Decoding failed: {str(e)}"}

  return {
    "Long Tag": long_tag
  }


def decode_cmd38(payload: bytes) -> dict:
  if len(payload) < 2:
    return {"error": f"Too short: {len(payload)} bytes (need 2)"}
  return {"Config Change Count": (payload[0] << 8) | payload[1]}


def decode_cmd59(payload: bytes) -> dict:
  if len(payload) < 1:
    return {"error": "No payload"}
  return {"Response preambles": payload[0]}


def decode_cmd48(payload: bytes) -> dict:
  if not payload:
    return {"error": "No payload"}
  lines = {}
  for i, b in enumerate(payload):
    lines[f"Extended status byte {i}"] = f"0x{b:02X} ({b:08b}b)"
  return lines

def _decode_packed_ascii(data: bytes) -> str:
  """Decode HART packed-ASCII (6-bit encoding, 3 bytes -> 4 chars)."""
  return decode_packed_ascii(data)


def _encode_packed_ascii(tag: str) -> bytes:
  """Encode a tag into 6-byte HART Packed ASCII (8 chars, space padded)."""
  return encode_packed_ascii(tag, 6)


def decode_cmd11(payload: bytes) -> dict:
  """Command 11 response data is identical to Command 0 (HART 7 spec)."""
  return decode_cmd0(payload)


def decode_response(cmd: int, payload: bytes) -> dict | None:
  decoders = {
    0:  decode_cmd0,
    1:  decode_cmd1,
    2:  decode_cmd2,
    3:  decode_cmd3,
    6:  decode_cmd6,
    7:  decode_cmd6,
    11: decode_cmd11,
    12: decode_cmd12,
    13: decode_cmd13,
    14: decode_cmd14,
    15: decode_cmd15,
    16: decode_cmd16,
    17: decode_cmd12,   # response echoes the message
    18: decode_cmd13,   # response echoes tag/descriptor/date
    19: decode_cmd16,
    20: decode_cmd20,
    21: decode_cmd0,
    22: decode_cmd20,   # response echoes the long tag
    38: decode_cmd38,
    48: decode_cmd48,
    59: decode_cmd59,
  }
  fn = decoders.get(cmd)
  if fn:
    return fn(payload)
  cp = CP_DECODERS.get(cmd)          # Common Practice commands (hart_cp.py)
  return cp(payload, UNIT_CODES) if cp else None


# --- SERIAL WORKER THREAD ---------------------------------------------------

class HartWorker(QThread):
  frame_logged = pyqtSignal(str, str, bytes, float)  # dir, label, data, latency_ms
  response_ready = pyqtSignal(dict)
  error_occurred = pyqtSignal(str)

  def __init__(self):
    super().__init__()
    self._port = None
    self._queue = queue.Queue()
    self._stop_evt = threading.Event()  # never cleared: stop() also counts before run() starts
    # Held for every request/response on the port; the ScenarioRunner uses the
    # same lock, so two threads never talk on the bus at the same time
    self.io_lock = threading.Lock()
    self._cancel = threading.Event()    # ends an exchange in flight
    self.set_options()

  def set_options(self, preambles: int = 5, master_type: str = "primary",
                  timeout: float = 2.0):
    """Request settings for the next queued commands (may change while connected)."""
    self._preambles = preambles
    self._master_type = master_type
    self._timeout = timeout

  def connect_port(self, port_name: str, preambles: int = 5,
                   master_type: str = "primary", timeout: float = 2.0) -> bool:
    try:
      self._port = serial.Serial(
        port=port_name,
        baudrate=HART_BAUD,
        parity=HART_PARITY,
        stopbits=HART_STOPBITS,
        bytesize=HART_BYTESIZE,
        timeout=timeout
      )
      self.set_options(preambles, master_type, timeout)
      return True
    except Exception as e:
      self.error_occurred.emit(str(e))
      return False

  def disconnect_port(self):
    """Close the port once no exchange is using it (queued requests dropped)."""
    with self._queue.mutex:
      self._queue.queue.clear()
    self._cancel.set()
    with self.io_lock:
      if self._port and self._port.is_open:
        self._port.close()
      self._port = None
    self._cancel.clear()

  def queue_command(self, address, command, data=b"",
                    use_long=False, unique_id=None, label="", corrupt_cs=False):
    """corrupt_cs: send the frame with an inverted checksum (error injection)."""
    self._queue.put((address, command, data, use_long, unique_id, label, corrupt_cs))

  def has_queued(self, label_prefix: str) -> bool:
    """True if a not-yet-sent command whose label starts with label_prefix
    is waiting in the queue."""
    with self._queue.mutex:
      return any(it[5].startswith(label_prefix) for it in self._queue.queue)

  def drop_queued(self, label_prefix: str) -> int:
    """Remove not-yet-sent commands whose label starts with label_prefix.
    Returns how many were dropped. The command in flight is not affected."""
    with self._queue.mutex:
      kept = [it for it in self._queue.queue
              if not it[5].startswith(label_prefix)]
      dropped = len(self._queue.queue) - len(kept)
      self._queue.queue.clear()
      self._queue.queue.extend(kept)
    return dropped

  def run(self):
    while not self._stop_evt.is_set():
      try:
        item = self._queue.get(timeout=0.1)
      except queue.Empty:
        continue
      self._process(item)

  def _process(self, item):
    """Send one queued request and report the answer (worker thread).
    Never raises: an exception escaping QThread.run() aborts the process."""
    address, command, data, use_long, unique_id, label, *rest = item
    corrupt_cs = bool(rest and rest[0])
    try:
      port = self._port
      if not port or not port.is_open:
        self.error_occurred.emit("Port not open")
        return

      if use_long:
        if not unique_id:
          self.error_occurred.emit(f"{label}: long frame needs a unique ID (send Cmd0 first)")
          return
        frame = build_long_frame(unique_id, command, data,
                                 self._preambles, self._master_type)
      else:
        frame = build_short_frame(address, command, data,
                                  self._preambles, self._master_type)
      if corrupt_cs:
        frame = frame[:-1] + bytes([frame[-1] ^ 0xFF])

      self.frame_logged.emit("TX", label, frame, 0.0)
      with self.io_lock:
        raw, latency_ms, received = hart_exchange(port, frame, self._timeout,
                                                  stop_evt=self._cancel)
      stray = stray_bytes(received, frame)
      self.frame_logged.emit("RX", label, raw, latency_ms)

      parsed = parse_response(raw)
      if parsed:
        parsed["_stray"] = stray
        parsed["_command"] = command
        parsed["_label"] = label
        parsed["_latency_ms"] = latency_ms
        if parsed.get("ok"):
          # Decode what the slave answered (a late or foreign reply may be for
          # another command than the request)
          decoded = decode_response(parsed["cmd"], parsed.get("payload", b""))
          if decoded:
            parsed["_decoded"] = decoded
      no_response = "No response" + (". " + _stray_remark(stray) if stray else "")
      self.response_ready.emit(parsed or {"error": no_response, "_label": label})

    except Exception as e:
      self.error_occurred.emit(f"IO error: {e}")

  def stop(self):
    self._stop_evt.set()
    self._cancel.set()
    self.wait()
    self._cancel.clear()


# --- AUTO-POLL WORKER -------------------------------------------------------

class AutoPollWorker(QThread):
  poll_tick = pyqtSignal(int, int, bytes)  # address, command, data

  def __init__(self, commands, interval_s):
    super().__init__()
    self._commands = commands
    self._interval = interval_s
    self._stop_evt = threading.Event()

  def run(self):
    while not self._stop_evt.is_set():
      for addr, cmd, data in self._commands:
        if self._stop_evt.is_set():
          break
        self.poll_tick.emit(addr, cmd, data)
        # Interruptible sleep: stop() wakes this immediately
        if self._stop_evt.wait(self._interval):
          break

  def stop(self):
    self._stop_evt.set()
    self.wait()



# --- STYLE ------------------------------------------------------------------
# Next to this script, so the app also starts from another working directory
STYLE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "style.qss")
# Save Log opens here (next to the script, not the folder the app was started from)
LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")


def load_stylesheet() -> str:
  """Contents of style.qss, or "" (default Qt look) if it can't be read."""
  try:
    with open(STYLE_PATH, "r", encoding="utf-8") as f:
      return f.read()
  except OSError as e:
    print(f"Failed to load {STYLE_PATH}: {e}")
    return ""


# Color tags for log text
LOG_TX_COLOR = "#60a5fa"
LOG_RX_OK_COLOR = "#34d399"
LOG_RX_ERR_COLOR = "#f87171"
LOG_INFO_COLOR = "#fbbf24"
LOG_DECODED_COLOR = "#93c5fd"
LOG_MUTED = "#94a3b8"
# Background band for odd-numbered auto-poll transactions
LOG_AUTO_BAND_BG = "#14213d"


# --- SCENARIO ENGINE --------------------------------------------------------
#
# Optional step keys (besides those listed in scenarios.py):
#   expect_rc            int | list   response code(s) required (default: 0); or a
#                                     callable (saved) -> (code(s), remark)
#   reject_rc            int | list   any response code passes except these
#   expect_status_set    int          device status (st2) bits that must be set
#   expect_status_clear  int          device status bits that must be clear
#   expect_payload       ref          response data must equal ref
#   expect_payload_one_of [ref,...]   response data must equal one of the refs
#   payload_slice        [a, b]       compare only response data[a:b]
#   expect_u16           {offset, ref, ref_offset, delta}
#                                     Unsigned-16 at data[offset] must equal the
#                                     one in saved ref at ref_offset plus delta
#                                     (int or list of ints, modulo 2^16)
#   check                callable     (parsed, saved) -> (ok, message): content check
#                                     of the response
#   expect_no_response   bool         only silence passes
#   expect_comm_error    int          the answer must be a communication error with
#                                     exactly this status byte (0x88 = bad check
#                                     byte) and no data
#   expect_preambles     int          number of preambles before the response
#   save_as              str          store the response data under this name
#   save_status_as       str          store [response code, device status]
#   data_from            ref          request data taken from a saved response
#   data_u16             {ref, offset, delta}
#                                     request data = Unsigned-16 at saved ref
#                                     [offset] plus delta (mod 2^16)
#   broadcast            bool         long frame to the Broadcast Address
#   delimiter            int          send this delimiter instead of 0x02 / 0x82
#   expansion            bytes        0-3 expansion bytes after the address
#   frame                ref          send exactly these bytes, preambles included;
#                                     cmd, use_long and master only say what the
#                                     answer must look like
#   _addr                int          polling address instead of the GUI's
#   _corrupt_cs          bool         send a wrong check byte
#   timeout              float        an answer must begin within this time (can
#                                     only shorten the timeout set in the GUI)
#   retries / retry_delay int / float resend while there is no response
#   manual               str          no frame: ask the operator, wait for OK
#   restore              bool         teardown step: still runs after ABORT or an
#                                     operator Cancel (lib/scenarios.py RESTORE_FROM)
#
# A ref is bytes, a saved name, (name, start, end) for a slice of it, or a
# callable(saved) -> bytes.
# Steps with any expect_*/save_as key are strict: silence is always a failure.

STEP_EXPECT_KEYS = ("expect_rc", "reject_rc", "check", "expect_status_set",
                    "expect_status_clear", "expect_payload", "expect_payload_one_of",
                    "expect_u16", "expect_comm_error", "expect_preambles", "save_as")

# Separates an informational remark (warning that does not fail the step) from
# the result text in evaluate_step()'s reason.
INFO_SEP = " | info: "


def add_info(reason: str, text: str) -> str:
  return reason + (" " if INFO_SEP in reason else INFO_SEP) + text


def resolve_ref(ref, saved: dict) -> bytes:
  """Bytes a ref stands for. KeyError(name) if that response was not saved."""
  if isinstance(ref, (bytes, bytearray)):
    return bytes(ref)
  if callable(ref):
    return ref(saved)
  if isinstance(ref, str):
    return saved[ref]
  if isinstance(ref, (tuple, list)) and len(ref) == 3:
    return resolve_ref(ref[0], saved)[ref[1]:ref[2]]
  raise ValueError(f"bad reference {ref!r}")


def _data_text(data: bytes) -> str:
  return data.hex(" ") or "(none)"


def _bits_text(mask: int) -> str:
  names = [desc for bit, desc in DEVICE_STATUS_BITS.items() if mask & bit]
  return ", ".join(names) if names else f"0x{mask:02X}"


def step_is_strict(step: dict) -> bool:
  return any(k in step for k in STEP_EXPECT_KEYS)


def evaluate_step(step: dict, raw: bytes, parsed: dict | None, poll_addr: int,
                  saved: dict, request_uid: bytes | None = None) -> tuple[bool, str]:
  """Decide whether one scenario step passed. Pure function (no I/O, no Qt).
  Returns (ok, reason)."""
  try:
    return _evaluate_step(step, raw, parsed, poll_addr, saved, request_uid)
  except KeyError as ex:                     # a ref, expect_rc or check needs it
    return False, f"no saved response '{ex.args[0]}' (earlier step failed?)"


def _evaluate_step(step, raw, parsed, poll_addr, saved, request_uid):
  cmd = step.get("cmd")
  use_long = bool(step.get("use_long", False))
  master = step.get("master", "primary")

  if step.get("expect_no_response", False):
    if not raw:
      return True, "silent (expected)"
    return False, "got a response, expected silence"

  step_addr = step.get("_addr", poll_addr)
  if not use_long and step_addr != poll_addr and not step_is_strict(step):
    # Multi-drop sweep: only the configured address may answer
    if not raw:
      return True, "silent (no device at this address)"
    return False, f"device answered at polling address {step_addr} (configured: {poll_addr})"

  exp_comm = step.get("expect_comm_error")
  if not raw:
    if exp_comm is not None:
      return False, f"no response, expected communication status 0x{exp_comm:02X}"
    return False, "no response"
  if not parsed or not parsed.get("ok"):
    return False, f"parse error: {(parsed or {}).get('error', 'unknown')}"
  if not parsed.get("is_ack"):
    return False, f"not an ACK frame (delimiter 0x{parsed['delimiter']:02X})"
  if not parsed.get("complete", True):
    return False, "truncated response"
  if not parsed.get("cs_ok"):
    return False, "checksum error"
  if parsed.get("cmd") != cmd:
    return False, f"response is for command {parsed.get('cmd')}, request was {cmd}"
  if parsed.get("is_long") != use_long:
    return False, "response frame format (short/long) differs from the request"
  if parsed.get("is_primary") != (master == "primary"):
    return False, (f"response addressed to the {'primary' if parsed.get('is_primary') else 'secondary'}"
                   f" master, request came from the {master} master")
  addr = parsed.get("address", b"")
  if not use_long:
    if addr and (addr[0] & ADDR_MASK) != (step_addr & ADDR_MASK):
      return False, f"response polling address {addr[0] & ADDR_MASK}, expected {step_addr}"
  elif request_uid is not None and len(addr) == 5:
    if bytes([addr[0] & ADDR_MASK]) + bytes(addr[1:]) != bytes([request_uid[0] & ADDR_MASK]) + bytes(request_uid[1:5]):
      return False, "response long address differs from the request"
  exp_pre = step.get("expect_preambles")
  if exp_pre is not None and parsed["preamble_count"] != exp_pre:
    return False, f"{parsed['preamble_count']} preambles before the response, expected {exp_pre}"
  if exp_comm is not None:
    if parsed["st1"] != exp_comm:
      return False, f"status 0x{parsed['st1']:02X}, expected communication status 0x{exp_comm:02X}"
    if parsed["payload"]:
      return False, f"communication error response with data {_data_text(parsed['payload'])}"
  elif parsed.get("comm_error"):
    return False, parsed.get("status_text", "communication error")

  rc = parsed["st1"]
  st2 = parsed["st2"]
  infos = []
  exp_rc = step.get("expect_rc")
  if callable(exp_rc):
    # decided at run time from saved responses: (list | None, info)
    exp_rc, info = exp_rc(saved)
    if info:
      infos.append(info)
  rej_rc = step.get("reject_rc")
  if exp_rc is None and rej_rc is None and exp_comm is None:
    exp_rc = 0
  if exp_rc is not None:
    allowed = list(exp_rc) if isinstance(exp_rc, (list, tuple)) else [exp_rc]
    if rc not in allowed:
      return False, f"RC {rc} ({response_code_text(cmd, rc)}), expected {allowed}"
  if rej_rc is not None:
    rejected = list(rej_rc) if isinstance(rej_rc, (list, tuple)) else [rej_rc]
    if rc in rejected:
      return False, f"RC {rc} ({response_code_text(cmd, rc)}), must not be {rejected}"

  set_mask = step.get("expect_status_set", 0)
  if (st2 & set_mask) != set_mask:
    return False, f"device status 0x{st2:02X}: missing {_bits_text(set_mask & ~st2)}"
  clr_mask = step.get("expect_status_clear", 0)
  if st2 & clr_mask:
    return False, f"device status 0x{st2:02X}: unexpected {_bits_text(st2 & clr_mask)}"

  payload = parsed.get("payload", b"")
  sl = step.get("payload_slice")
  view = payload[sl[0]:sl[1]] if sl else payload
  try:
    if "expect_payload" in step:
      ref = resolve_ref(step["expect_payload"], saved)
      if view != ref:
        return False, f"data {_data_text(view)} != expected {_data_text(ref)}"
    if "expect_payload_one_of" in step:
      refs = [resolve_ref(r, saved) for r in step["expect_payload_one_of"]]
      if view not in refs:
        return False, f"data {_data_text(view)} matches none of {len(refs)} expected values"
    if "expect_u16" in step:
      e = step["expect_u16"]
      off = e["offset"]
      ref = resolve_ref(e["ref"], saved)
      roff = e.get("ref_offset", off)
      if len(payload) < off + 2 or len(ref) < roff + 2:
        return False, "data too short for Unsigned-16 check"
      val = (payload[off] << 8) | payload[off + 1]
      base = (ref[roff] << 8) | ref[roff + 1]
      deltas = e.get("delta", 0)
      deltas = list(deltas) if isinstance(deltas, (list, tuple)) else [deltas]
      if ((val - base) & 0xFFFF) not in [d & 0xFFFF for d in deltas]:
        return False, f"value {val} (0x{val:04X}), expected {base} + {deltas}"
  except ValueError as ex:
    return False, str(ex)

  check = step.get("check")
  if check is not None:
    # callable(parsed, saved) -> (ok, message); message on success = info
    ok, msg = check(parsed, saved)
    if not ok:
      return False, msg
    if msg:
      infos.append(msg)

  if exp_comm is not None:
    reason = f"OK (communication status 0x{rc:02X}, status 0x{st2:02X})"
  else:
    reason = f"OK (RC {rc}, status 0x{st2:02X})"
  if infos:
    reason += INFO_SEP + " ".join(infos)
  return True, reason


class TaskbarProgress:
  """Scenario-run progress on the window's taskbar button (Windows 7+).
  Green while running, red once a step failed, yellow when aborted.
  A no-op where QtWinExtras is not available."""
  RANGE = 1000

  def __init__(self, window):
    self._button = QWinTaskbarButton(window) if QWinTaskbarButton else None
    self._progress = None
    self._window = window

  def attach(self):
    """Call once the window is shown (it needs the native window handle)."""
    if self._button is None or self._progress is not None:
      return
    handle = self._window.windowHandle()
    if handle is None:
      return
    self._button.setWindow(handle)
    self._progress = self._button.progress()
    self._progress.setRange(0, self.RANGE)

  def start(self):
    if self._progress is None:
      return
    self._progress.reset()
    self._progress.resume()
    self._progress.setVisible(True)

  def set_fraction(self, fraction: float):
    if self._progress is not None:
      self._progress.setValue(round(max(0.0, min(1.0, fraction)) * self.RANGE))

  def failed(self):
    if self._progress is not None:
      self._progress.stop()            # red

  def finish(self, passed: bool, aborted: bool = False):
    """PASS hides the bar; FAIL stays red, ABORT yellow until the next run."""
    if self._progress is None:
      return
    if aborted:
      self._progress.pause()           # yellow
    elif passed:
      self._progress.setVisible(False)
    else:
      self.set_fraction(1.0)
      self._progress.stop()


# Pauses of a step that names none of its own
DELAY_PRE_S, DELAY_POST_S = 0.3, 0.2
# For the estimated time of a step: characters of a request behind its preambles, and the time
# from its end until the answer has arrived (begun after about 60 ms, 30 characters, 50 ms of silence)
REQUEST_CHARS, ANSWER_S = 10, 0.42


def step_time_s(step: dict, preambles: int, timeout: float, poll_addr: int = 0) -> float:
  """About how long ScenarioRunner takes for a step that passes. Of a manual step only the
  pause behind it counts, not what the operator does."""
  if "manual" in step:
    return step.get("delay_post", 0.0)
  silent = step.get("expect_no_response") or (
    step.get("_addr", poll_addr) != poll_addr and not step_is_strict(step))
  answer = min(step.get("timeout", timeout), timeout) if silent else ANSWER_S
  request = ((step.get("preambles") or preambles) + REQUEST_CHARS) * HART_BITS_PER_CHAR / HART_BAUD
  return step.get("delay_pre", DELAY_PRE_S) + request + answer + step.get("delay_post", DELAY_POST_S)


def min_s(seconds: float) -> str:
  """83.2 -> '1:23'"""
  minutes, rest = divmod(round(seconds), 60)
  return f"{minutes}:{rest:02d}"


def about(seconds: float) -> str:
  """An estimated time, no more exact than it is: 83.2 -> '~1:25'"""
  return "~" + min_s(max(5 * round(seconds / 5), 5))


class ScenarioRunner(QThread):
  """Executes a scenario step list sequentially on the serial port."""
  step_started  = pyqtSignal(int, str, str)       # step_idx, label, note
  step_done     = pyqtSignal(int, str, bytes, bytes, float)  # step_idx, label, tx, rx, latency_ms
  step_result   = pyqtSignal(int, bool, str)       # step_idx, ok, reason
  step_error    = pyqtSignal(int, str, str)        # step_idx, label, error_msg
  uid_learned   = pyqtSignal(bytes)                # long address learned from Cmd0
  manual_prompt = pyqtSignal(int, str)             # step_idx, instruction for the operator
  restoring     = pyqtSignal()                     # aborted: running the restore steps
  scenario_done = pyqtSignal(int, int)             # steps_ok, steps_fail

  RESPONSE_TIMEOUT_S = 2.0

  def __init__(self, port: serial.Serial, steps: list, unique_id: bytes | None,
               poll_addr: int, preambles: int = 5, io_lock=None,
               timeout: float | None = None):
    super().__init__()
    self._port = port
    self._timeout = timeout or self.RESPONSE_TIMEOUT_S
    self._io_lock = io_lock or threading.Lock()   # shared with HartWorker
    self._preambles = preambles   # used by steps without an explicit "preambles"
    self._steps = steps
    self._unique_id = unique_id
    self._poll_addr = poll_addr
    self._skip_evt = threading.Event()  # aborted/cancelled: only restore steps run
    self._stop_evt = threading.Event()  # disconnect/close: nothing runs any more
    self._wake_evt = self._skip_evt     # the one of the two that cuts the current step short
    self._saved = {}
    self._manual_event = threading.Event()
    self._manual_ok = False

  def abort(self, restore: bool = True):
    """Skip the remaining test steps and cut the one in flight short.
    restore=True: the steps marked "restore" (the scenario's teardown) still
    run, with their normal timing, so the device is not left with test values
    (e.g. polling address 5).
    restore=False (disconnect, window close): stop at once."""
    if not restore:
      self._stop_evt.set()
    self._skip_evt.set()
    self._manual_event.set()

  def _sleep(self, seconds: float):
    """Delay that abort() cuts short; in a restore step only abort(restore=False) does."""
    if seconds > 0:
      self._wake_evt.wait(seconds)

  def confirm_manual(self, ok: bool):
    """Called by the GUI when the operator answers a manual step."""
    self._manual_ok = ok
    self._manual_event.set()

  def _exchange(self, frame: bytes, timeout: float) -> tuple[bytes, float, bytes]:
    """(answer, latency in ms, stray bytes)"""
    with self._io_lock:
      reply, latency_ms, received = hart_exchange(self._port, frame, timeout, stop_evt=self._stop_evt,
                                                  hurry_evt=self._wake_evt)
    return reply, latency_ms, stray_bytes(received, frame)

  def _request_data(self, step: dict) -> bytes:
    """Request data of a step: fixed bytes or taken from saved responses."""
    if "data_u16" in step:
      e = step["data_u16"]
      ref = resolve_ref(e["ref"], self._saved)
      off = e.get("offset", 0)
      val = (((ref[off] << 8) | ref[off + 1]) + e.get("delta", 0)) & 0xFFFF
      return bytes([val >> 8, val & 0xFF])
    if "data_from" in step:
      return resolve_ref(step["data_from"], self._saved)
    return step.get("data", b"")

  def _request(self, step: dict, uid: bytes | None) -> bytes:
    """The bytes to send; uid: long address, None = short frame.
    KeyError(name) if a saved response that they are made from is missing."""
    if "frame" in step:
      return resolve_ref(step["frame"], self._saved)
    args = (step["cmd"], self._request_data(step), step.get("preambles") or self._preambles,
            step.get("master", "primary"))
    opts = {k: step[k] for k in ("delimiter", "expansion") if k in step}
    if uid is not None:
      return build_long_frame(uid, *args, **opts)
    return build_short_frame(step.get("_addr", self._poll_addr), *args, **opts)

  def _run_manual(self, idx: int, step: dict) -> tuple[bool, str]:
    self._manual_ok = False
    self._manual_event.clear()
    if not self._skip_evt.is_set():     # else clear() may just have hidden an abort()
      self.manual_prompt.emit(idx, step["manual"])
      self._manual_event.wait()
    if self._skip_evt.is_set() or not self._manual_ok:
      self._skip_evt.set()              # Cancel: go on with the restore steps only
      return False, "cancelled by operator"
    self._sleep(step.get("delay_post", 0.0))
    return True, "confirmed by operator"

  def run(self):
    ok_count = 0
    fail_count = 0

    restoring = False
    for idx, step in enumerate(self._steps):
      if self._stop_evt.is_set():
        break
      restore = step.get("restore", False)
      if self._skip_evt.is_set():
        if not restore:
          continue
        if not restoring:
          restoring = True
          self.restoring.emit()
      self._wake_evt = self._stop_evt if restore else self._skip_evt
      aborted = self._wake_evt.is_set

      label    = step.get("label", f"Step {idx}")
      note     = step.get("note", "")
      self.step_started.emit(idx, label, note)

      if "manual" in step:
        ok, reason = self._run_manual(idx, step)
        ok_count += ok
        fail_count += not ok
        self.step_result.emit(idx, ok, reason)
        continue

      cmd      = step["cmd"]
      use_long = step.get("use_long", False)
      delay_pre  = step.get("delay_pre", DELAY_PRE_S)
      delay_post = step.get("delay_post", DELAY_POST_S)
      corrupt_cs        = step.get("_corrupt_cs", False)
      expect_no_resp    = step.get("expect_no_response", False)
      step_addr = step.get("_addr", self._poll_addr)

      self._sleep(delay_pre)
      if aborted():
        fail_count += 1
        self.step_result.emit(idx, False, "aborted")
        continue

      try:
        uid = None
        if use_long:
          uid = BROADCAST_UNIQUE_ID if step.get("broadcast") else self._unique_id
          if uid is None:
            fail_count += 1
            self.step_result.emit(idx, False, "no unique ID known - run a Cmd0 step first")
            continue
        try:
          frame = self._request(step, uid)
        except KeyError as ex:
          fail_count += 1
          self.step_result.emit(idx, False,
            f"no saved value '{ex.args[0]}' to send (the earlier read failed)")
          continue

        if corrupt_cs:
          frame = frame[:-1] + bytes([frame[-1] ^ 0xFF])

        timeout = min(step.get("timeout", self._timeout), self._timeout)
        attempts = 1 + (0 if expect_no_resp else step.get("retries", 0))
        for attempt in range(attempts):
          raw, latency_ms, stray = self._exchange(frame, timeout)
          parsed = parse_response(raw)
          answered = bool(raw)
          if restore:                   # repeated until the answer arrives intact
            answered = bool(parsed and parsed.get("cs_ok"))
          if answered or aborted():
            break
          if attempt + 1 < attempts:
            self._sleep(step.get("retry_delay", 0.5))
        self.step_done.emit(idx, label, frame, raw, latency_ms)
        if aborted():
          # Interrupted by abort(): the answer (if any) doesn't decide anything
          fail_count += 1
          self.step_result.emit(idx, False, "aborted")
          continue

        ok, reason = evaluate_step(step, raw, parsed, self._poll_addr, self._saved,
                                   request_uid=uid)
        if ok and restore and attempt:
          reason = add_info(reason, f"The request was sent {attempt + 1} times.")
        if stray:
          reason = add_info(reason, _stray_remark(stray))
        if ok and parsed and parsed.get("ok"):
          if "save_as" in step:
            self._saved[step["save_as"]] = parsed.get("payload", b"")
          if "save_status_as" in step:
            self._saved[step["save_status_as"]] = bytes([parsed["st1"], parsed["st2"]])
          # Learn the long address only from a correctly addressed Cmd0 reply
          if (cmd == 0 and not corrupt_cs and not step.get("broadcast")
              and (use_long or step_addr == self._poll_addr)):
            decoded = decode_response(0, parsed.get("payload", b""))
            if decoded and "_unique_id" in decoded:
              self._unique_id = decoded["_unique_id"]
              self.uid_learned.emit(self._unique_id)

        ok_count += ok
        fail_count += not ok
        self.step_result.emit(idx, ok, reason)

        self._sleep(delay_post)

      except Exception as e:
        self.step_error.emit(idx, label, str(e))
        fail_count += 1

    self.scenario_done.emit(ok_count, fail_count)

class StripeDelegate(QStyledItemDelegate):
  """Row striping painted by the delegate. Qt's own alternatingRowColors combined
  with a style sheet shifts the content of every other row by a few pixels."""
  STRIPE = QColor("#0f172a")

  def paint(self, painter, option, index):
    if index.row() % 2:
      painter.fillRect(option.rect, self.STRIPE)
    super().paint(painter, option, index)


class ScenarioTableWidget(QTableWidget):
  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)
    self._last_w = 0
    self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

  def showEvent(self, event):
    super().showEvent(event)
    vw = self.viewport().width()
    others = sum(self.columnWidth(c) for c in range(self.columnCount()) if c != 1)
    self.setColumnWidth(1, max(vw - others, 100))
    self._last_w = vw

  def resizeEvent(self, event):
    super().resizeEvent(event)
    vw = self.viewport().width()
    if self._last_w > 0 and vw != self._last_w:
      delta = vw - self._last_w
      w1 = self.columnWidth(1) + delta
      self.setColumnWidth(1, max(w1, 100))
    self._last_w = vw


class LeftPanel(QWidget):
  """Left column. It may get up to `squeeze` px less height than its layout
  wants: the gaps between the command buttons close up (as in v1.1.x, whose
  860 px window was that much too short) before the scroll area around it
  starts to scroll."""
  def __init__(self):
    super().__init__()
    self.squeeze = 0

  def minimumSizeHint(self):
    s = super().minimumSizeHint()
    return QSize(s.width(), max(s.height() - self.squeeze, 0))


class LeftPanelScroll(QScrollArea):
  """Scroll area that asks for the panel's own width (QScrollArea's default
  hint is narrower, and the splitter then gave the panel only its minimum)."""
  def sizeHint(self):
    s = super().sizeHint()
    panel = self.widget()
    if panel is None:
      return s
    return QSize(panel.sizeHint().width() + 2 * self.frameWidth(), s.height())


# --- MAIN WINDOW ------------------------------------------------------------

class HartMasterSim(QMainWindow):
  RUN_ALL_GAP_MS = 800    # pause between scenarios during Run All
  # Frame Log lines kept on screen (oldest dropped by Qt); the saved log keeps all
  MAX_LOG_BLOCKS = 20000
  # Remembers the ticked scenarios between sessions
  SETTINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "hart_master_simulator_settings.json")

  def __init__(self):
    super().__init__()
    self.setWindowTitle("HART Master Simulator  v1.4.0")
    # Fits a 1366x768 laptop; the left panel scrolls when the window is short
    self.setMinimumSize(1000, 600)
    width, height = 1652, 860      # wide enough for the scenario names and the steps next to them
    screen = QApplication.primaryScreen()
    if screen is not None:
      avail = screen.availableGeometry()
      width, height = min(width, avail.width()), min(height, avail.height() - 40)
    self.resize(max(width, 1000), max(height, 600))
    self._left_fitted = False      # first show grows the window to the left panel

    self._worker = HartWorker()
    self._worker.frame_logged.connect(self._on_frame_logged)
    self._worker.response_ready.connect(self._on_response)
    self._worker.error_occurred.connect(self._on_error)
    self._worker.start()

    self._connected = False
    self._connected_port = ""
    self._unique_id = None  # 5-byte long address learned from Cmd0
    self._auto_poller = None
    self._auto_seq = 0          # auto-poll transaction counter
    self._log_band = None       # background of the transaction being logged
    self._scenario_runner = None
    self._scn_step_view = {}    # scenario name -> results of its last run (step table)
    self._scn_seconds = {}      # scenario name -> measured time in the last run
    self._scn_started = self._run_all_started = time.perf_counter()
    self._run_all_queue = []
    self._run_all_total = 0
    self._run_all_ok = 0
    self._run_all_fail = 0
    self._run_all_current = None
    self._run_all_step = 0      # step that the current scenario is at
    self._run_all_active = False
    self._run_all_results = []
    self._run_all_title = "RUN ALL"
    self._taskbar = TaskbarProgress(self)
    self._session_log = []

    self._build_ui()
    # Uniform row striping on every table (see StripeDelegate)
    for table in self.findChildren(QTableWidget):
      table.setAlternatingRowColors(False)
      table.setItemDelegate(StripeDelegate(table))
    self.setStyleSheet(load_stylesheet())
    # Visual click feedback: briefly flash every button (see style.qss)
    for btn in self.findChildren(QPushButton):
      btn.clicked.connect(lambda _checked=False, b=btn: self._flash_button(b))
    self._refresh_ports()

    self._status_bar = QStatusBar()
    self.setStatusBar(self._status_bar)
    self._status_bar.showMessage("Disconnected  |  HART 1200 baud 8O1")

    self._port_timer = QTimer()
    self._port_timer.timeout.connect(self._refresh_ports)
    self._port_timer.start(3000)

  # -- UI construction ----------------------------------------------------

  def _build_ui(self):
    central = QWidget()
    self.setCentralWidget(central)
    root = QHBoxLayout(central)
    root.setContentsMargins(8, 8, 8, 8)
    root.setSpacing(8)

    splitter = QSplitter(Qt.Horizontal)
    root.addWidget(splitter)

    # Left panel
    left = LeftPanel()
    left.setMaximumWidth(340)
    left.setMinimumWidth(280)
    left_layout = QVBoxLayout(left)
    left_layout.setContentsMargins(0, 0, 0, 0)
    left_layout.setSpacing(6)

    left_layout.addWidget(self._build_connection_panel())
    left_layout.addWidget(self._build_address_panel())
    left_layout.addWidget(self._build_commands_panel())
    left_layout.addWidget(self._build_autopoll_panel())
    left_layout.addStretch()
    cmd_layout = self._grp_commands.layout()
    left.squeeze = (cmd_layout.count() - 1) * cmd_layout.spacing()   # the button gaps

    # The command buttons are taller than a laptop screen: scroll vertically
    left_scroll = self._left_scroll = LeftPanelScroll()
    left_scroll.setWidget(left)
    left_scroll.setWidgetResizable(True)
    left_scroll.setFrameShape(QFrame.NoFrame)
    left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    left_scroll.setMinimumWidth(left.minimumWidth() + 12)
    left_scroll.setMaximumWidth(left.maximumWidth() + 12)
    splitter.addWidget(left_scroll)

    # Right panel: tabs
    right = QWidget()
    right_layout = QVBoxLayout(right)
    right_layout.setContentsMargins(0, 0, 0, 0)

    self._tabs = QTabWidget()
    self._tabs.addTab(self._build_log_tab(), "Frame Log")
    self._tabs.addTab(self._build_scenarios_tab(), "Scenarios")
    self._tabs.addTab(self._build_decode_tab(), "Decoded Response")
    self._tabs.addTab(self._build_common_practice_tab(), "Common Practice")
    self._tabs.addTab(self._build_custom_tab(), "Custom Frame")
    self._tabs.addTab(self._build_timing_tab(), "Timing / Stats")
    self._device_tab = DeviceTab(self._send_device, self._worker.drop_queued,
                                 self._master_type, lambda: self._connected)
    self._tabs.addTab(self._device_tab, "Device")
    self._cb_master.currentIndexChanged.connect(self._device_tab.on_master_type_changed)
    self._tabs.setUsesScrollButtons(True)
    right_layout.addWidget(self._tabs)
    splitter.addWidget(right)

    splitter.setStretchFactor(0, 0)
    splitter.setStretchFactor(1, 1)

    # Disabled while a scenario runs: it owns the port and the device state,
    # and captured these settings when it started
    self._run_locked_widgets = [
      self._cb_port, self._btn_refresh, self._spin_preambles, self._cb_master,
      self._spin_timeout, self._grp_address, self._grp_commands,
      self._grp_autopoll, self._cp_tab, self._custom_tab, self._device_tab,
    ]

  def _build_connection_panel(self):
    grp = QGroupBox("CONNECTION")
    layout = QGridLayout(grp)
    layout.setSpacing(4)

    layout.addWidget(QLabel("Port"), 0, 0)
    self._cb_port = QComboBox()
    self._cb_port.setMinimumWidth(110)
    layout.addWidget(self._cb_port, 0, 1)

    btn_refresh = QPushButton("↺")
    btn_refresh.setFixedWidth(28)
    btn_refresh.setToolTip("Refresh ports")
    btn_refresh.clicked.connect(self._refresh_ports)
    layout.addWidget(btn_refresh, 0, 2)
    self._btn_refresh = btn_refresh

    layout.addWidget(QLabel("Preambles"), 1, 0)
    self._spin_preambles = QSpinBox()
    self._spin_preambles.setRange(2, 30)
    self._spin_preambles.setValue(5)
    self._spin_preambles.setToolTip(
      "HART spec minimum is 5.\nRockwell PLCs often send 20.\nTry increasing if slave doesn't respond.")
    layout.addWidget(self._spin_preambles, 1, 1, 1, 2)

    layout.addWidget(QLabel("Master type"), 2, 0)
    self._cb_master = QComboBox()
    # Value of address byte bit 7 (short labels: the combo sets the panel width)
    self._cb_master.addItems(["Primary (0x80)", "Secondary (0x00)"])
    self._cb_master.setToolTip(
      "The master type is bit 7 of the (first) address byte:\n"
      "1 = primary master, 0 = secondary master.\n"
      "The delimiter is 0x02 (short) / 0x82 (long frame) for both.")
    layout.addWidget(self._cb_master, 2, 1, 1, 2)

    layout.addWidget(QLabel("Timeout (s)"), 3, 0)
    self._spin_timeout = QDoubleSpinBox()
    self._spin_timeout.setRange(0.5, 10.0)
    self._spin_timeout.setValue(2.0)
    self._spin_timeout.setSingleStep(0.5)
    self._spin_timeout.setToolTip(
      "Time in which an answer must begin; it is then read to its end, however long it is.\n"
      "A HART device begins within 0.26 s: even 0.5 s cuts no answer off, it only shortens\n"
      "the wait where no device answers. For manual commands, auto-poll and scenarios.")
    layout.addWidget(self._spin_timeout, 3, 1, 1, 2)

    # Changes apply to the next request, also while connected
    self._spin_preambles.valueChanged.connect(self._apply_link_settings)
    self._cb_master.currentIndexChanged.connect(self._apply_link_settings)
    self._spin_timeout.valueChanged.connect(self._apply_link_settings)

    btn_row = QHBoxLayout()
    self._btn_connect = QPushButton("CONNECT")
    self._btn_connect.setObjectName("btn_connect")
    self._btn_connect.clicked.connect(self._do_connect)
    btn_row.addWidget(self._btn_connect)

    self._btn_disconnect = QPushButton("DISCONNECT")
    self._btn_disconnect.setObjectName("btn_disconnect")
    self._btn_disconnect.setEnabled(False)
    self._btn_disconnect.clicked.connect(self._do_disconnect)
    btn_row.addWidget(self._btn_disconnect)

    layout.addLayout(btn_row, 4, 0, 1, 3)

    self._lbl_conn_status = QLabel("● OFFLINE")
    self._lbl_conn_status.setObjectName("err")
    self._lbl_conn_status.setAlignment(Qt.AlignCenter)
    layout.addWidget(self._lbl_conn_status, 5, 0, 1, 3)


    return grp

  def _build_address_panel(self):
    grp = QGroupBox("DEVICE ADDRESS")
    self._grp_address = grp
    layout = QGridLayout(grp)
    layout.setSpacing(4)

    layout.addWidget(QLabel("Address mode"), 0, 0)
    self._cb_addr_mode = QComboBox()
    self._cb_addr_mode.addItems(["Short (polling addr)", "Long (unique ID)"])
    self._cb_addr_mode.currentIndexChanged.connect(self._update_addr_mode)
    layout.addWidget(self._cb_addr_mode, 0, 1)

    layout.addWidget(QLabel("Poll addr (0-63)"), 1, 0)
    self._spin_addr = QSpinBox()
    self._spin_addr.setRange(0, 63)  # HART 7 polling addresses 0-63
    layout.addWidget(self._spin_addr, 1, 1)

    layout.addWidget(QLabel("Unique ID"), 2, 0)
    self._le_unique_id = QLineEdit()
    self._le_unique_id.setPlaceholderText("e.g. 27 8B 01 23 45")
    self._le_unique_id.setEnabled(False)
    self._le_unique_id.setToolTip(
      "5 bytes hex (HART 7): ExpDevType MSB (6 bits), ExpDevType LSB, DevID[3]\n"
      "Learned automatically from Cmd0 response.\nOr enter manually.")
    layout.addWidget(self._le_unique_id, 2, 1)

    self._lbl_unique_learned = QLabel("(not learned)")
    layout.addWidget(self._lbl_unique_learned, 3, 0, 1, 2)

    return grp

  def _build_commands_panel(self):
    grp = QGroupBox("UNIVERSAL COMMANDS")
    self._grp_commands = grp
    layout = QVBoxLayout(grp)
    layout.setSpacing(3)

    commands = [
      (0, "Cmd0 - Read Unique Identifier"),
      (1, "Cmd1 - Read Primary Variable"),
      (2, "Cmd2 - Read Loop Current + %"),
      (3, "Cmd3 - Read Dynamic Variables"),
      (6, "Cmd6 - Write Polling Address"),
      (11, "Cmd11 - Read Unique ID by Tag"),
      (12, "Cmd12 - Read Message"),
      (13, "Cmd13 - Read Tag/Descriptor/Date"),
      (14, "Cmd14 - Read PV Info"),
      (15, "Cmd15 - Read Output Info"),
      (16, "Cmd16 - Read Final Assembly"),
      (20, "Cmd20 - Read Long Tag"),
      (48, "Cmd48 - Read Additional Status"),
      (54, "Cmd54 - Read Device Variable Info"),
    ]

    for cmd_num, label in commands:
      btn = QPushButton(label)
      btn.setFixedHeight(22)
      if cmd_num == 6:
        btn.clicked.connect(self._send_cmd6_prompt)
      elif cmd_num == 11:
        btn.clicked.connect(self._send_cmd11_prompt)
      elif cmd_num == 54:
        btn.clicked.connect(self._send_cmd54_prompt)
      else:
        btn.clicked.connect(lambda checked, c=cmd_num, l=label: self._send_command(c, b"", l))
      layout.addWidget(btn)

    return grp

  def _send_cmd6_prompt(self):
    """Command 6 - Write Polling Address: new address (0-63) + Loop Current Mode.
    (Without data bytes the device can only answer RC 5.)"""
    from PyQt5.QtWidgets import QInputDialog
    addr, ok = QInputDialog.getInt(self, "Command 6 - Write Polling Address",
                                   "New polling address (0-63):", self._spin_addr.value(),
                                   0, 63, 1)
    if not ok:
      return
    modes = ["1 - Enabled (analog loop current signalling)",
             "0 - Disabled (loop current fixed, multi-drop)"]
    mode, ok = QInputDialog.getItem(self, "Command 6 - Loop Current Mode",
                                    "Loop current mode:", modes, 0, False)
    if not ok:
      return
    self._send_command(6, bytes([addr, int(mode.split(" ", 1)[0])]),
                       "Cmd6 - Write Polling Address")

  def _send_cmd11_prompt(self):
    """Command 11 - Read Unique Identifier by Tag (HART 7).

    Prompts for an 8-character Packed ASCII tag (Bytes 0-5 of request),
    encodes it to 6 bytes Packed ASCII, and sends via broadcast short frame
    (address 0) or long frame if a unique ID is already learned, per spec.
    Response is identical to Command 0.
    """
    from PyQt5.QtWidgets import QInputDialog
    tag_str, ok = QInputDialog.getText(
      self,
      "Command 11 - Read Unique ID by Tag",
      "Enter Tag (up to 8 chars, Packed ASCII, uppercase):",
      text="TAG1"
    )
    if not ok or not self._can_send():
      return
    tag_data = _encode_packed_ascii(tag_str)
    # Spec: the device's long frame address or the Broadcast Address (the
    # all-zero long address). Use the long address if learned, else broadcast.
    if self._unique_id:
      self._worker.queue_command(
        0, 11, tag_data,
        use_long=True, unique_id=self._unique_id,
        label="Cmd11 - Read Unique ID by Tag"
      )
    else:
      self._worker.queue_command(
        0, 11, tag_data,
        use_long=True, unique_id=BROADCAST_UNIQUE_ID,
        label="Cmd11 - Read Unique ID by Tag (broadcast)"
      )
    encoded_hex = " ".join(f"{b:02X}" for b in tag_data)
    self._log_info(
      f"  Cmd11: tag={repr(tag_str.upper().ljust(8)[:8])}  "
      f"packed={encoded_hex}  "
      f"frame={'long' if self._unique_id else 'long broadcast'}"
    )

  def _send_cmd54_prompt(self):
    from PyQt5.QtWidgets import QInputDialog
    # Set Device Variable Code as PV_CODE = 246 by default
    dv_code, ok = QInputDialog.getInt(self, "Command 54", "Enter Device Variable Code (0-255):", 246, 0, 255, 1)
    if ok:
      self._send_command(54, bytes([dv_code]), "Cmd54 - Read Device Variable Info")

  def _build_autopoll_panel(self):
    grp = QGroupBox("AUTO-POLL")
    self._grp_autopoll = grp
    layout = QGridLayout(grp)
    layout.setSpacing(4)

    layout.addWidget(QLabel("Command"), 0, 0)
    self._cb_poll_cmd = QComboBox()
    self._cb_poll_cmd.addItems(["0 - Identify", "1 - PV", "2 - Current+%", "3 - All vars"])
    layout.addWidget(self._cb_poll_cmd, 0, 1)

    layout.addWidget(QLabel("Interval (s)"), 1, 0)
    self._spin_poll_interval = QDoubleSpinBox()
    self._spin_poll_interval.setRange(0.5, 30.0)
    self._spin_poll_interval.setValue(2.0)
    self._spin_poll_interval.setSingleStep(0.5)
    layout.addWidget(self._spin_poll_interval, 1, 1)

    btn_row = QHBoxLayout()
    self._btn_poll_start = QPushButton("▶ START")
    self._btn_poll_start.setObjectName("btn_poll_start")
    self._btn_poll_start.clicked.connect(self._start_autopoll)
    btn_row.addWidget(self._btn_poll_start)

    self._btn_poll_stop = QPushButton("■ STOP")
    self._btn_poll_stop.setObjectName("btn_poll_stop")
    self._btn_poll_stop.setEnabled(False)
    self._btn_poll_stop.clicked.connect(self._stop_autopoll)
    btn_row.addWidget(self._btn_poll_stop)

    layout.addLayout(btn_row, 2, 0, 1, 2)

    return grp

  def _build_log_tab(self):
    w = QWidget()
    layout = QVBoxLayout(w)
    layout.setContentsMargins(4, 4, 4, 4)

    # Toolbar
    tb = QHBoxLayout()
    btn_clear = QPushButton("Clear")
    btn_clear.clicked.connect(self._clear_log)
    tb.addWidget(btn_clear)

    btn_save = QPushButton("Save log…")
    btn_save.clicked.connect(self._save_log)
    tb.addWidget(btn_save)

    self._chk_show_preamble = QCheckBox("Show preambles")
    self._chk_show_preamble.setChecked(False)
    tb.addWidget(self._chk_show_preamble)

    self._chk_timestamps = QCheckBox("Timestamps")
    self._chk_timestamps.setChecked(False)
    tb.addWidget(self._chk_timestamps)

    self._chk_annotate = QCheckBox("Annotate bytes")
    self._chk_annotate.setChecked(True)
    tb.addWidget(self._chk_annotate)

    tb.addStretch()
    layout.addLayout(tb)

    self._log = QTextEdit()
    self._log.setReadOnly(True)
    self._log.document().setMaximumBlockCount(self.MAX_LOG_BLOCKS)
    # Force document-level layout font properties
    font = QFont("Consolas", 10)
    self._log.setFont(font)
    self._log.document().setDefaultFont(font)
    layout.addWidget(self._log)

    return w

  def _build_decode_tab(self):
    w = QWidget()
    layout = QVBoxLayout(w)
    layout.setContentsMargins(4, 4, 4, 4)

    self._decode_table = QTableWidget(0, 2)
    self._decode_table.setHorizontalHeaderLabels(["Field", "Value"])
    self._decode_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
    self._decode_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
    self._decode_table.verticalHeader().setVisible(False)
    self._decode_table.setEditTriggers(QTableWidget.NoEditTriggers)
    layout.addWidget(self._decode_table)

    return w

  def _build_common_practice_tab(self):
    """One row per Common Practice command: button + request data field.
    Sent with the address mode selected on the left (long frame for HART 7)."""
    w = QWidget()
    self._cp_tab = w
    outer = QVBoxLayout(w)
    outer.setContentsMargins(8, 8, 8, 8)
    outer.addWidget(QLabel("HART 7 Common Practice commands (request data, decimal):"))
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    inner = QWidget()
    grid = QGridLayout(inner)
    grid.setSpacing(3)
    self._cp_inputs = {}
    for row, (cmd, label, kind, default, tip) in enumerate(CP_COMMANDS):
      btn = QPushButton(label)
      btn.setFixedHeight(22)
      grid.addWidget(btn, row, 0)
      if kind != "none":
        le = QLineEdit(default)
        le.setToolTip(tip)
        le.setPlaceholderText(tip)
        grid.addWidget(le, row, 1)
        self._cp_inputs[cmd] = le
      btn.clicked.connect(lambda checked, c=cmd, l=label: self._send_cp_command(c, l))
    grid.setColumnStretch(1, 1)
    scroll.setWidget(inner)
    outer.addWidget(scroll)
    return w

  def _send_cp_command(self, cmd: int, label: str):
    le = self._cp_inputs.get(cmd)
    try:
      data = encode_cp_request(cmd, le.text() if le else "")
    except (ValueError, OverflowError) as e:
      self._log_info(f"{label}: bad request data ({e})")
      return
    self._send_command(cmd, data, label)

  def _build_custom_tab(self):
    w = QWidget()
    self._custom_tab = w
    layout = QVBoxLayout(w)
    layout.setContentsMargins(8, 8, 8, 8)
    layout.setSpacing(8)

    layout.addWidget(QLabel("Build and send a raw HART frame:"))

    g1 = QGridLayout()
    g1.addWidget(QLabel("Command (0-255)"), 0, 0)
    self._spin_custom_cmd = QSpinBox()
    self._spin_custom_cmd.setRange(0, 255)
    g1.addWidget(self._spin_custom_cmd, 0, 1)

    g1.addWidget(QLabel("Data bytes (hex)"), 1, 0)
    self._le_custom_data = QLineEdit()
    self._le_custom_data.setPlaceholderText("e.g.  01 02 03  (leave blank for no data)")
    g1.addWidget(self._le_custom_data, 1, 1)

    layout.addLayout(g1)

    # Preview
    self._lbl_frame_preview = QLabel("Frame preview: —")
    self._lbl_frame_preview.setObjectName("val")
    self._lbl_frame_preview.setWordWrap(True)
    layout.addWidget(self._lbl_frame_preview)

    self._spin_custom_cmd.valueChanged.connect(self._update_frame_preview)
    self._le_custom_data.textChanged.connect(self._update_frame_preview)
    # ... and every setting on the left that changes the frame
    for sig in (self._spin_addr.valueChanged, self._cb_addr_mode.currentIndexChanged,
                self._le_unique_id.textChanged, self._spin_preambles.valueChanged,
                self._cb_master.currentIndexChanged):
      sig.connect(self._update_frame_preview)

    btn_row = QHBoxLayout()
    btn_send = QPushButton("▶  SEND CUSTOM FRAME")
    btn_send.setObjectName("btn_send")
    btn_send.clicked.connect(self._send_custom)
    btn_row.addWidget(btn_send)

    btn_inject_bad = QPushButton("Send bad checksum")
    btn_inject_bad.setToolTip("Send frame with deliberate checksum error (tests slave error handling)")
    btn_inject_bad.clicked.connect(self._send_bad_checksum)
    btn_row.addWidget(btn_inject_bad)

    layout.addLayout(btn_row)

    layout.addStretch()
    return w

  def _build_timing_tab(self):
    w = QWidget()
    layout = QVBoxLayout(w)
    layout.setContentsMargins(8, 8, 8, 8)
    layout.setSpacing(8)

    layout.addWidget(QLabel("Response latency statistics (ms):"))

    self._timing_table = QTableWidget(0, 4)
    self._timing_table.setHorizontalHeaderLabels(["Command", "Last (ms)", "Min (ms)", "Max (ms)"])
    self._timing_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
    self._timing_table.verticalHeader().setVisible(False)
    self._timing_table.setEditTriggers(QTableWidget.NoEditTriggers)
    layout.addWidget(self._timing_table)

    self._timing_data = {}  # command number (int) → [latencies]

    lbl_sto = QLabel(
      f"HART slave time-out (STO): the reply must start within {HART_STO_CHARS} character "
      f"times = {HART_STO_MS:.0f} ms at 1200 baud 8O1; slower values are shown in orange.")
    lbl_sto.setWordWrap(True)
    layout.addWidget(lbl_sto)

    layout.addStretch()
    return w

  # -- Slots --------------------------------------------------------------

  def _refresh_ports(self):
    """Port list (timer, every 3 s): rebuilt only when it changed, and not
    while the operator has the drop-down open."""
    ports = [p.device for p in serial.tools.list_ports.comports()] or ["(no ports)"]
    shown = [self._cb_port.itemText(i) for i in range(self._cb_port.count())]
    if ports == shown or self._cb_port.view().isVisible():
      return
    current = self._cb_port.currentText()
    self._cb_port.blockSignals(True)
    self._cb_port.clear()
    self._cb_port.addItems(ports)
    if current in ports:
      self._cb_port.setCurrentText(current)
    elif "COM3" in ports:
      self._cb_port.setCurrentText("COM3")
    self._cb_port.blockSignals(False)

  def _update_addr_mode(self, idx):
    long_mode = idx == 1
    self._spin_addr.setEnabled(not long_mode)
    self._le_unique_id.setEnabled(long_mode)

  def _master_type(self) -> str:
    return "secondary" if self._cb_master.currentIndex() == 1 else "primary"

  def _apply_link_settings(self, *_):
    """Preambles / master type / timeout changed: used from the next request on."""
    self._worker.set_options(self._spin_preambles.value(), self._master_type(),
                             self._spin_timeout.value())
    if self._connected:
      self._show_connected_status()

  def _show_connected_status(self):
    self._status_bar.showMessage(
      f"Connected: {self._connected_port}  |  1200 baud 8O1  |  "
      f"{self._spin_preambles.value()} preambles  |  {self._master_type()} master  |  "
      f"timeout {self._spin_timeout.value():g} s"
    )

  def _do_connect(self):
    port = self._cb_port.currentText()
    if not port or port == "(no ports)":
      self._log_info("No port selected")
      return
    ok = self._worker.connect_port(
      port,
      preambles=self._spin_preambles.value(),
      master_type=self._master_type(),
      timeout=self._spin_timeout.value()
    )
    if ok:
      self._connected = True
      self._connected_port = port
      self._btn_connect.setEnabled(False)
      self._btn_disconnect.setEnabled(True)
      self._lbl_conn_status.setText("● ONLINE")
      self._lbl_conn_status.setObjectName("ok")
      self._lbl_conn_status.setStyleSheet("color: #4caf50;")
      self._show_connected_status()
      self._log_info(f"Connected to {port}")
      self._device_tab.on_connected()

  def _do_disconnect(self):
    self._stop_autopoll()
    self._stop_scenario_run()
    self._worker.disconnect_port()
    self._connected = False
    self._btn_connect.setEnabled(True)
    self._btn_disconnect.setEnabled(False)
    self._lbl_conn_status.setText("● OFFLINE")
    self._lbl_conn_status.setStyleSheet("color: #f44336;")
    self._status_bar.showMessage("Disconnected")
    self._log_info("Disconnected")
    self._device_tab.on_disconnected()

  def _flash_button(self, btn: QPushButton, ms: int = 150):
    """Highlight btn for `ms` milliseconds (QSS: QPushButton[flash="true"])."""
    def _set(on: bool):
      btn.setProperty("flash", on)
      btn.style().unpolish(btn)
      btn.style().polish(btn)
      btn.update()
    _set(True)
    QTimer.singleShot(ms, lambda: _set(False))

  def _run_active(self) -> bool:
    """A scenario batch is running (or its runner thread is still finishing)."""
    r = self._scenario_runner
    return self._run_all_active or (r is not None and r.isRunning())

  def _can_send(self) -> bool:
    """Manual traffic is allowed: connected and no scenario running."""
    if not self._connected:
      self._log_info("Not connected - cannot send")
      return False
    if self._run_active():
      self._log_info("Scenario running - manual commands are disabled until it ends")
      return False
    return True

  def _send_command(self, cmd: int, data: bytes = b"", label: str = "",
                    corrupt_cs: bool = False) -> bool:
    """Queue a request to the address selected on the left; True if queued."""
    if not self._can_send():
      return False
    use_long = self._cb_addr_mode.currentIndex() == 1
    unique_id = self._get_unique_id() if use_long else None
    if use_long and unique_id is None:
      self._log_info("Long address mode: no valid unique ID (5 hex bytes) - send Cmd0 in "
                     "short mode to learn it, or enter it", color=LOG_RX_ERR_COLOR)
      return False
    self._worker.queue_command(
      self._spin_addr.value(), cmd, data,
      use_long=use_long, unique_id=unique_id, label=label or f"CMD {cmd}",
      corrupt_cs=corrupt_cs,
    )
    return True

  def _send_device(self, cmd: int, data: bytes, label: str, unique_id: bytes | None) -> bool:
    """Device tab requests: unique_id None = the address selected on the left
    (Cmd0), else a long frame to that address. True if queued."""
    if unique_id is None:
      return self._send_command(cmd, data, label)
    if not self._can_send():
      return False
    self._worker.queue_command(0, cmd, data, use_long=True, unique_id=unique_id, label=label)
    return True

  def _get_unique_id(self) -> bytes | None:
    """Long address: the Unique ID field if filled in, else the learned one.
    None if there is none or the field is not 5 hex bytes (no silent fallback
    to the learned address: that could be another device)."""
    text = self._le_unique_id.text().strip()
    if not text:
      return self._unique_id
    try:
      parts = [int(x, 16) for x in text.split()]
    except ValueError:
      return None
    if len(parts) != 5 or not all(0 <= p <= 0xFF for p in parts):
      return None
    return bytes(parts)

  def _custom_data(self) -> bytes | None:
    """Custom Frame data bytes, or None (logged) if the hex text is invalid."""
    data_text = self._le_custom_data.text().strip()
    try:
      data = bytes.fromhex(data_text.replace(" ", "")) if data_text else b""
    except ValueError:
      self._log_info("Invalid hex data - check your input")
      return None
    if len(data) > MAX_DATA_BYTES:
      self._log_info(f"Too many data bytes ({len(data)}): the byte count is one byte, "
                     f"max {MAX_DATA_BYTES}")
      return None
    return data

  def _send_custom(self):
    cmd = self._spin_custom_cmd.value()
    data = self._custom_data()
    if data is not None:
      self._send_command(cmd, data, f"CUSTOM CMD {cmd}")

  def _send_bad_checksum(self):
    """The Custom Frame with an inverted checksum, sent like any manual command
    (address mode, master type, preambles); the slave's answer is logged."""
    cmd = self._spin_custom_cmd.value()
    data = self._custom_data()
    if data is None or not self._can_send():
      return
    self._log_info("Injecting BAD CHECKSUM frame - testing slave error response")
    self._send_command(cmd, data, f"BAD CHECKSUM CMD {cmd}", corrupt_cs=True)

  def _update_frame_preview(self, *_):
    """The frame SEND CUSTOM FRAME would send: address mode, unique ID, master
    type and preambles as set on the left."""
    cmd = self._spin_custom_cmd.value()
    data_text = self._le_custom_data.text().strip()
    try:
      data = bytes.fromhex(data_text.replace(" ", "")) if data_text else b""
    except ValueError:
      self._lbl_frame_preview.setText("Frame preview: (invalid hex data)")
      return
    if len(data) > MAX_DATA_BYTES:
      self._lbl_frame_preview.setText(
        f"Frame preview: (too many data bytes: {len(data)}, max {MAX_DATA_BYTES})")
      return
    master, pre = self._master_type(), self._spin_preambles.value()
    if self._cb_addr_mode.currentIndex() == 1:
      uid = self._get_unique_id()
      if uid is None:
        self._lbl_frame_preview.setText("Frame preview: (long address mode - no valid unique ID)")
        return
      frame = build_long_frame(uid, cmd, data, pre, master)
    else:
      frame = build_short_frame(self._spin_addr.value(), cmd, data, pre, master)
    self._lbl_frame_preview.setText("Frame:  " + " ".join(f"{b:02X}" for b in frame))

  def _start_autopoll(self):
    if not self._can_send():
      return
    cmd_map = [0, 1, 2, 3]
    cmd = cmd_map[self._cb_poll_cmd.currentIndex()]
    interval = self._spin_poll_interval.value()
    addr = self._spin_addr.value()
    self._auto_poller = AutoPollWorker([(addr, cmd, b"")], interval)
    self._auto_seq = 0
    self._auto_poller.poll_tick.connect(self._on_autopoll_tick)
    self._auto_poller.start()
    self._btn_poll_start.setEnabled(False)
    self._btn_poll_stop.setEnabled(True)
    self._log_info(f"Auto-poll started: CMD {cmd} every {interval:.1f}s")

  def _on_autopoll_tick(self, addr, cmd, data):
    # A tick queued just before STOP can still arrive afterwards - ignore it
    if self._auto_poller is None:
      return
    # Back-pressure: if the device is slower than the poll interval, don't
    # pile up requests (they would keep going out long after STOP)
    if self._worker.has_queued("AUTO "):
      return
    self._auto_seq += 1
    self._send_command(cmd, data, f"AUTO CMD {cmd} #{self._auto_seq}")

  def _stop_autopoll(self):
    if self._auto_poller:
      self._auto_poller.stop()
      self._auto_poller = None
      dropped = self._worker.drop_queued("AUTO ")
      self._log_band = None
      self._log_info("Auto-poll stopped"
                     + (f" ({dropped} pending request(s) dropped)" if dropped else ""))
    self._btn_poll_start.setEnabled(True)
    self._btn_poll_stop.setEnabled(False)


  def _clear_log(self):
    self._log.clear()
    self._session_log.clear()

  def _save_log(self):
    default_name = f"hart_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    try:
      os.makedirs(LOG_DIR, exist_ok=True)
      default_name = os.path.join(LOG_DIR, default_name)
    except OSError:
      pass                                     # read-only install: current folder
    filename, _ = QFileDialog.getSaveFileName(self, "Save Session Log", default_name, "Text Files (*.txt);;All Files (*)")
    if not filename:
      return
    try:
      with open(filename, "w", encoding="utf-8") as f:
        f.write("\n".join(self._session_log))
      self._log_info(f"Log saved to {filename}")
    except Exception as e:
      QMessageBox.critical(self, "Save Error", f"Could not save log: {e}")
  # -- Signal handlers ----------------------------------------------------

  def _on_frame_logged(self, direction: str, label: str, data: bytes, latency_ms: float):
    # Add empty line before a new TX frame to separate transfer pairs
    if direction == "TX":
      self._log_band = None
      self._append_log("")
      self._log_band = self._auto_band(label)
    self._log_frame(direction, label, data, latency_ms)
    if label.startswith("DEV "):
      self._device_tab.on_frame(direction, data)

  @staticmethod
  def _auto_band(label: str):
    """Odd-numbered auto-poll transactions ("AUTO CMD 1 #17") and Device tab
    Live pairs ("DEV LIVE Cmd3 #17") get a shaded background so consecutive
    identical frames are easy to tell apart."""
    if not label.startswith(("AUTO ", "DEV LIVE ")):
      return None
    try:
      n = int(label.rsplit("#", 1)[1])
    except (IndexError, ValueError):
      return None
    return LOG_AUTO_BAND_BG if n % 2 else None

  def _on_response(self, parsed: dict):
    self._handle_response(parsed)
    if parsed.get("_label", "").startswith("DEV "):
      self._device_tab.on_reply(parsed)

  def _handle_response(self, parsed: dict):
    if "error" in parsed:
      self._log_info(f"⚠  {parsed.get('_label', '')} - {parsed['error']}", color=LOG_RX_ERR_COLOR)
      return

    cmd = parsed.get("cmd", "?")
    label = parsed.get("_label", f"CMD {cmd}")
    latency = parsed.get("_latency_ms", 0)

    # Update timing stats
    self._timing_data.setdefault(cmd, []).append(latency)
    self._refresh_timing_table()

    # Learn unique ID from a valid Cmd0 reply only
    decoded = parsed.get("_decoded")
    frame_ok = (parsed.get("cs_ok") and parsed.get("is_ack") and parsed.get("complete")
                and not parsed.get("comm_error"))
    if cmd == 0 and decoded:
      if "error" in decoded:
        self._log_info(
          f"⚠  Cmd0 decode error: {decoded['error']}",
          color=LOG_RX_ERR_COLOR,
        )
        self._lbl_unique_learned.setText("✗ Decode failed")
        self._lbl_unique_learned.setStyleSheet("color: #f87171;")
      elif not frame_ok:
        self._log_info("⚠  Cmd0 reply not used for the unique ID (checksum / frame error)",
                       color=LOG_RX_ERR_COLOR)
      elif "_unique_id" in decoded:
        uid = decoded["_unique_id"]
        self._unique_id = uid
        uid_str = " ".join(f"{b:02X}" for b in uid)
        self._le_unique_id.setText(uid_str)
        self._lbl_unique_learned.setText(f"✓ Learned: {uid_str}")
        self._lbl_unique_learned.setStyleSheet("color: #4caf50;")

    # Cmd6 accepted: follow the device to its new polling address
    if (cmd == 6 and frame_ok and parsed["st1"] == 0 and parsed.get("payload")
        and (parsed["payload"][0] & ADDR_MASK) != self._spin_addr.value()):
      new_addr = parsed["payload"][0] & ADDR_MASK
      self._spin_addr.setValue(new_addr)
      self._log_info(f"Poll addr set to {new_addr} (Cmd6 accepted by the device)")

    # Append parsed info to log
    cs_status = "✓ Checksum OK" if parsed.get("cs_ok") else "✗ Checksum FAIL"
    cs_color = LOG_RX_OK_COLOR if parsed.get("cs_ok") else LOG_RX_ERR_COLOR

    status_text = parsed['status_text']
    if not parsed.get("cs_ok"):
      status_text += ", CheckSum FAIL"

    lines = [
      (f"  └─ CMD={cmd}  st1=0x{parsed['st1']:02X}  st2=0x{parsed['st2']:02X}  "
       f"{cs_status}  latency={latency:.0f}ms", cs_color),
      (f"     Status: {status_text}", LOG_DECODED_COLOR if parsed.get("cs_ok") else LOG_RX_ERR_COLOR),
    ]
    if parsed["dev_flags"]:
      lines.append((f"     Device: {', '.join(parsed['dev_flags'])}", LOG_INFO_COLOR))
    if parsed.get("_stray"):
      lines.append((f"     {_stray_remark(parsed['_stray'])}", LOG_INFO_COLOR))
    req = parsed.get("_command")
    if req is not None and req != cmd:
      lines.append((f"     ⚠ Reply is for Cmd{cmd}, request was Cmd{req}", LOG_RX_ERR_COLOR))

    for text, color in lines:
      self._append_log(text, color, save=True)

    # Fill decode table
    self._populate_decode_table(parsed)

  def _on_error(self, msg: str):
    self._log_info(f"ERROR: {msg}", color=LOG_RX_ERR_COLOR)
    self._device_tab.on_worker_error(msg)


  # -- Log helpers --------------------------------------------------------
  def _log_frame(self, direction: str, label: str, data: bytes, latency_ms: float,
                 expected_silence: bool = False):
    if not data:
      if expected_silence:
        self._append_log(f"  [{direction}] {label} - (no response, expected)", LOG_RX_OK_COLOR,
                         save=True)
      else:
        self._append_log(f"  [{direction}] {label} - (no data)", LOG_RX_ERR_COLOR, save=True)
      return

    color = LOG_TX_COLOR if direction == "TX" else LOG_RX_OK_COLOR
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    ts_part = f"[{ts}] " if self._chk_timestamps.isChecked() else ""

    # Optionally hide preamble bytes
    display_data = data
    if not self._chk_show_preamble.isChecked():
      i = 0
      while i < len(data) and data[i] == 0xFF:
        i += 1
      display_data = data[i:]

    hex_str = " ".join(f"{b:02X}" for b in display_data)
    dir_arrow = "──▶" if direction == "TX" else "◀──"

    header = f"{dir_arrow} {direction}  {label}  ({len(data)}B)"
    self._append_log(ts_part + header, color)

    if self._chk_annotate.isChecked():
      hex_aligned, ann_aligned = self._get_aligned_annotations(display_data, direction)
      self._append_log(f"  {hex_aligned}", color)
      self._append_log(f"  {ann_aligned}", LOG_MUTED)
    else:
      self._append_log(f"  {hex_str}", color)

    # Saved log: header as on screen (timestamp only with Timestamps ticked), plain hex
    self._session_log.append(f"{ts_part}{header}\n  {hex_str}")


  def _get_aligned_annotations(self, data: bytes, direction: str) -> tuple[str, str]:
    # Preambles; some data link layer tests send other bytes in front of the delimiter too
    i = request_start(data) if direction == "TX" else len(data) - len(data.lstrip(b"\xff"))
    raw_tokens = [f"{b:02X}" for b in data[:i]]
    ann_tokens = ["PRE" if b == 0xFF else "??" for b in data[:i]]

    if i < len(data):
      delimiter = data[i]
      is_long = (delimiter & 0x80) != 0
      raw_tokens.append(f"{delimiter:02X}")
      ann_tokens.append("DLM")
      i += 1

      if is_long:
        for j in range(5):
          if i < len(data):
            raw_tokens.append(f"{data[i]:02X}")
            ann_tokens.append(f"A{j}")
            i += 1
      else:
        if i < len(data):
          raw_tokens.append(f"{data[i]:02X}")
          ann_tokens.append("ADR")
          i += 1

      for j in range((delimiter >> 5) & 0x03):       # expansion bytes
        if i < len(data):
          raw_tokens.append(f"{data[i]:02X}")
          ann_tokens.append(f"E{j}")
          i += 1

      if i < len(data):
        raw_tokens.append(f"{data[i]:02X}")
        ann_tokens.append("CMD")
        i += 1

      if i < len(data):
        raw_tokens.append(f"{data[i]:02X}")
        cnt = data[i]
        ann_tokens.append("CNT")
        i += 1
      else:
        cnt = 0

    # For slave responses: first 2 data bytes are status
      if direction == "RX" and cnt >= 2:
        if i < len(data):
          raw_tokens.append(f"{data[i]:02X}")
          ann_tokens.append("ST1")
          i += 1
        if i < len(data):
          raw_tokens.append(f"{data[i]:02X}")
          ann_tokens.append("ST2")
          i += 1
        cnt -= 2

      for j in range(cnt):
        if i < len(data):
          raw_tokens.append(f"{data[i]:02X}")
          ann_tokens.append(f"D{j}")
          i += 1

      if i < len(data):
        raw_tokens.append(f"{data[i]:02X}")
        ann_tokens.append("CS")
        i += 1

    # Remaining trailing bytes
    while i < len(data):
      raw_tokens.append(f"{data[i]:02X}")
      ann_tokens.append("??")
      i += 1

    hex_out = []
    ann_out = []
    for r, a in zip(raw_tokens, ann_tokens):
      width = max(len(r), len(a))
      hex_out.append(f"{r:<{width}}")
      ann_out.append(f"{a:<{width}}")

    return "  ".join(hex_out), "  ".join(ann_out)


  def _log_info(self, msg: str, color: str = LOG_INFO_COLOR):
    leading = len(msg) - len(msg.lstrip("\n"))
    for _ in range(leading):
      self._append_log("", color)
      self._session_log.append("")
    clean = msg.lstrip("\n")
    self._append_log(f"  > {clean}", color)
    self._session_log.append(f"  > {clean}")

  def _append_log(self, text: str, color: str = "#c8cdd3", save: bool = False):
    """One line in the Frame Log; save=True also puts it in the saved log."""
    if save:
      self._session_log.append(text)
    # Follow new lines only if the view is at the bottom: an operator who
    # scrolled up to read is not pulled down by every new frame
    sb = self._log.verticalScrollBar()
    follow = sb.value() >= sb.maximum() - 2
    cursor = QTextCursor(self._log.document())   # leaves the user's selection alone
    cursor.movePosition(QTextCursor.End)
    fmt = cursor.charFormat()
    fmt.setForeground(QColor(color))
    fmt.setFontFamily("Consolas")
    fmt.setFontPointSize(10)

    cursor.setCharFormat(fmt)
    # Full-width line background (auto-poll odd/even banding)
    bf = QTextBlockFormat()
    if self._log_band:
      bf.setBackground(QColor(self._log_band))
    cursor.setBlockFormat(bf)
    cursor.insertText(text)
    cursor.insertBlock(QTextBlockFormat(), fmt)
    if follow:
      sb.setValue(sb.maximum())


  def _populate_decode_table(self, parsed: dict):
    self._decode_table.setRowCount(0)

    rows = []

    # Header info
    rows.append(("Command", str(parsed.get("cmd", "?"))))
    rows.append(("Address mode", "Long (unique ID)" if parsed.get("is_long") else "Short (polling)"))
    rows.append(("Burst mode", "Yes" if parsed.get("is_burst") else "No"))
    rows.append(("Byte count", str(parsed.get("byte_count", "?"))))
    rows.append(("Status byte 1 (comm)", f"0x{parsed['st1']:02X} - {parsed['status_text']}"))
    rows.append(("Status byte 2 (device)", f"0x{parsed['st2']:02X}"))

    dev_flags = parsed.get("dev_flags", [])
    rows.append(("Device flags", ", ".join(dev_flags) if dev_flags else "(none)"))

    expected_cs_val = parsed.get("expected_cs")
    checksum_byte_val = parsed.get("checksum_byte")

    expected_cs_hex = f"0x{expected_cs_val:02X}" if expected_cs_val is not None else "None"
    checksum_byte_hex = f"0x{checksum_byte_val:02X}" if checksum_byte_val is not None else "None"

    cs_label = "✓ OK" if parsed.get("cs_ok") else f"✗ FAIL (got {checksum_byte_hex}, expected {expected_cs_hex})"
    rows.append(("Checksum", cs_label))
    rows.append(("Preambles received", str(parsed.get("preamble_count", "?"))))
    rows.append(("Latency", f"{parsed.get('_latency_ms', 0):.1f} ms"))
    rows.append(("Raw payload (hex)", parsed.get("payload", b"").hex(" ")))

    decoded = parsed.get("_decoded")
    if decoded:
      rows.append(("", ""))  # separator
      if "error" in decoded:
        rows.append(("⚠ DECODE ERROR", decoded["error"]))
      else:
        rows.append(("-- DECODED FIELDS --", ""))
        for k, v in decoded.items():
          if not k.startswith("_"):
            rows.append((k, str(v)))

    self._decode_table.setRowCount(len(rows))
    for i, (k, v) in enumerate(rows):
      item_k = QTableWidgetItem(k)
      item_v = QTableWidgetItem(v)

      # Boosted key column visibility from #94a3b8 (dark gray) to #cbd5e1 (light gray)
      item_k.setForeground(QColor("#cbd5e1"))

      if k.startswith("--") or k == "":
        item_k.setForeground(QColor("#60a5fa"))
        item_v.setForeground(QColor("#60a5fa"))
      elif "FAIL" in v.upper() or "ERROR" in v.upper():
        if "0x00" in v:
          item_v.setForeground(QColor("#93c5fd"))
        else:
          item_v.setForeground(QColor("#f87171"))
      elif v.startswith("✓"):
        # Boosted green from #34d399 to high-visibility #4ade80
        item_v.setForeground(QColor("#4ade80"))
      else:
        item_v.setForeground(QColor("#f1f5f9"))

      self._decode_table.setItem(i, 0, item_k)
      self._decode_table.setItem(i, 1, item_v)


  def _refresh_timing_table(self):
    self._timing_table.setRowCount(0)
    rows = []
    for cmd, latencies in sorted(self._timing_data.items()):     # numeric order
      rows.append((f"CMD {cmd}", latencies[-1], min(latencies), max(latencies)))
    self._timing_table.setRowCount(len(rows))
    for i, row in enumerate(rows):
      for j, val in enumerate(row):
        item = QTableWidgetItem(val if j == 0 else f"{val:.0f}")
        item.setForeground(QColor("#c8cdd3"))
        if j > 0 and val > HART_STO_MS:
          item.setForeground(QColor("#ff9800"))
        self._timing_table.setItem(i, j, item)

  def _build_scenarios_tab(self):
    w = QWidget()
    layout = QVBoxLayout(w)
    layout.setContentsMargins(8, 8, 8, 8)
    layout.setSpacing(6)

    # Left: scenario list (checkbox per row) | right: details of the shown scenario
    h_split = self._scn_split = QSplitter(Qt.Horizontal)
    layout.addWidget(h_split, 1)

    # ---- Left pane: scenario list ----
    left_w = QWidget()
    left_layout = QVBoxLayout(left_w)
    left_layout.setContentsMargins(0, 0, 0, 0)
    left_layout.setSpacing(6)

    self._scn_list = QTableWidget(0, 4)
    self._scn_list.setHorizontalHeaderLabels(["Scenario", "Result", "Steps OK", "Time"])
    sl_header = self._scn_list.horizontalHeader()
    sl_header.setSectionResizeMode(QHeaderView.Fixed)    # results take no room from the names
    sl_header.setSectionResizeMode(0, QHeaderView.Stretch)
    self._scn_list.setColumnWidth(1, 88)
    self._scn_list.setColumnWidth(2, 78)
    self._scn_list.setColumnWidth(3, 62)
    self._scn_list.verticalHeader().setVisible(False)
    self._scn_list.setEditTriggers(QTableWidget.NoEditTriggers)
    self._scn_list.setSelectionBehavior(QTableWidget.SelectRows)
    self._scn_list.setSelectionMode(QTableWidget.SingleSelection)
    self._scn_list.setToolTip(
      "Tick the scenarios for RUN SELECTED.\nClick a row to show its steps and description.\n"
      "Time (min:s): ~ is estimated for the Preambles and the Timeout set on the left, without\n"
      "the operator's part of a manual scenario. Once a scenario has run, it is the measured time.")
    self._scn_rows = {}                 # scenario name -> row
    checked = self._load_checked_scenarios()
    for row, name in enumerate(SCENARIOS):
      self._scn_list.insertRow(row)
      name_item = QTableWidgetItem(name)
      name_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
      name_item.setCheckState(Qt.Checked if name in checked else Qt.Unchecked)
      if SCENARIOS[name].get("manual_only"):
        name_item.setToolTip("Needs operator action (power cycle) - RUN ALL skips it, "
                             "RUN SELECTED runs it.")
      self._scn_list.setItem(row, 0, name_item)
      self._scn_list.setItem(row, 1, QTableWidgetItem("-"))
      self._scn_list.setItem(row, 2, QTableWidgetItem(""))
      self._scn_list.setItem(row, 3, QTableWidgetItem(""))
      self._scn_rows[name] = row
    self._scn_list.itemChanged.connect(self._on_scn_list_item_changed)
    self._scn_list.currentCellChanged.connect(self._on_scn_list_current_changed)
    left_layout.addWidget(self._scn_list, 1)

    check_row = QHBoxLayout()
    self._btn_scn_check_all = QPushButton("Check All")
    self._btn_scn_check_all.clicked.connect(lambda: self._set_all_scenarios_checked(True))
    check_row.addWidget(self._btn_scn_check_all)
    self._btn_scn_clear_all = QPushButton("Clear All")
    self._btn_scn_clear_all.clicked.connect(lambda: self._set_all_scenarios_checked(False))
    check_row.addWidget(self._btn_scn_clear_all)
    self._chk_random_order = QCheckBox("Random order")
    self._chk_random_order.setToolTip(
      "Shuffle scenario order using a time-based seed.\n"
      "Each run uses a different shuffle.")
    check_row.addWidget(self._chk_random_order)
    check_row.addStretch()
    self._lbl_scn_checked = QLabel("")
    self._lbl_scn_checked.setObjectName("val")
    check_row.addWidget(self._lbl_scn_checked)
    left_layout.addLayout(check_row)
    h_split.addWidget(left_w)

    # ---- Right pane: description, steps, hints ----
    right_w = QWidget()
    right_layout = QVBoxLayout(right_w)
    right_layout.setContentsMargins(0, 0, 0, 0)
    right_layout.setSpacing(6)

    self._lbl_scenario_name = QLabel("")
    self._lbl_scenario_name.setStyleSheet("font-weight: bold;")
    right_layout.addWidget(self._lbl_scenario_name)

    self._lbl_scenario_desc = QTextEdit()
    self._lbl_scenario_desc.setReadOnly(True)
    self._lbl_scenario_desc.setMaximumHeight(100)
    self._lbl_scenario_desc.setStyleSheet(
      "QTextEdit { background: #0f172a; color: #f1f5f9; font-size: 11px; border: 1px solid #334155; }")
    right_layout.addWidget(self._lbl_scenario_desc)

    v_split = QSplitter(Qt.Vertical)
    right_layout.addWidget(v_split, 1)

    steps_w = QWidget()
    steps_layout = QVBoxLayout(steps_w)
    steps_layout.setContentsMargins(0, 0, 0, 0)
    steps_layout.setSpacing(6)

    self._scenario_table = ScenarioTableWidget(0, 4)
    self._scenario_table.setHorizontalHeaderLabels(["#", "Label", "Result", "Latency"])
    header = self._scenario_table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.Interactive)
    self._scenario_table.setColumnWidth(0, 45)
    self._scenario_table.setColumnWidth(1, 500)
    self._scenario_table.setColumnWidth(2, 160)
    self._scenario_table.setColumnWidth(3, 90)
    self._scenario_table.verticalHeader().setVisible(False)
    self._scenario_table.setEditTriggers(QTableWidget.NoEditTriggers)
    steps_layout.addWidget(self._scenario_table)

    self._scenario_progress = QProgressBar()
    self._scenario_progress.setValue(0)
    self._scenario_progress.setTextVisible(True)
    self._scenario_progress.setStyleSheet(
      "QProgressBar { border: 1px solid #334155; background: #0f172a; color: #f1f5f9; height: 16px; }"
      "QProgressBar::chunk { background: #8D49B2; }"
    )
    steps_layout.addWidget(self._scenario_progress)

    # Per-scenario summary (the scenario currently shown / running)
    self._lbl_scenario_summary = QLabel("Ready")
    self._lbl_scenario_summary.setAlignment(Qt.AlignCenter)
    steps_layout.addWidget(self._lbl_scenario_summary)
    v_split.addWidget(steps_w)

    self._scenario_hints = QTextEdit()
    self._scenario_hints.setReadOnly(True)
    self._scenario_hints.setStyleSheet(
      "QTextEdit { background: #0f172a; color: #ffff00; font-size: 11px; border: 1px solid #334155; }")
    palette = self._scenario_hints.palette()
    palette.setColor(QPalette.PlaceholderText, QColor("#d0d064"))
    self._scenario_hints.setPalette(palette)
    self._scenario_hints.setPlaceholderText("Diagnostic hints will appear here as steps run…")
    v_split.addWidget(self._scenario_hints)
    v_split.setStretchFactor(0, 1)
    v_split.setStretchFactor(1, 0)

    h_split.addWidget(right_w)
    h_split.setStretchFactor(0, 0)
    h_split.setStretchFactor(1, 1)        # the widths: _fit_scenario_list

    # ---- Bottom: run buttons, options, overall verdict ----
    btn_row = QHBoxLayout()
    self._btn_scenario_run = QPushButton("▶  RUN SELECTED")
    self._btn_scenario_run.setObjectName("btn_send")
    self._btn_scenario_run.setToolTip("Run the ticked scenarios (including manual ones).")
    self._btn_scenario_run.clicked.connect(self._run_selected_scenarios)
    btn_row.addWidget(self._btn_scenario_run)

    self._btn_scenario_run_all = QPushButton("▶▶  RUN ALL")
    self._btn_scenario_run_all.setObjectName("btn_send")
    self._btn_scenario_run_all.setToolTip(
      "Run every scenario except the manual (power-cycle) ones.")
    self._btn_scenario_run_all.clicked.connect(self._run_all_scenarios)
    btn_row.addWidget(self._btn_scenario_run_all)

    self._btn_scenario_abort = QPushButton("■  ABORT")
    self._btn_scenario_abort.setObjectName("btn_disconnect")
    self._btn_scenario_abort.setEnabled(False)
    self._btn_scenario_abort.clicked.connect(self._abort_scenario)
    btn_row.addWidget(self._btn_scenario_abort)
    layout.addLayout(btn_row)

    # Overall verdict of the last RUN SELECTED / RUN ALL
    self._lbl_run_all_summary = QLabel("")
    self._lbl_run_all_summary.setAlignment(Qt.AlignCenter)
    self._lbl_run_all_summary.setVisible(False)
    layout.addWidget(self._lbl_run_all_summary)

    self._update_checked_count()
    for spin in (self._spin_preambles, self._spin_timeout, self._spin_addr):
      spin.valueChanged.connect(self._show_times)
    self._scn_list.setCurrentCell(0, 0)
    self._show_scenario(next(iter(SCENARIOS)))
    return w

  # --- scenario list / settings ---

  def _fit_scenario_list(self):
    """The list gets the width that its longest name needs, the steps next to it the rest,
    but at least 450 px: only on a small screen are the names cut off."""
    table, steps = self._scn_list, 450
    wanted = (table.sizeHintForColumn(0) + 2 * table.frameWidth()
              + table.verticalScrollBar().sizeHint().width()
              + sum(table.columnWidth(c) for c in range(1, table.columnCount())))
    room = self._tabs.width() - 24                 # without the margins around both
    self._scn_split.setSizes([min(wanted, room - steps), steps])

  def _load_settings(self) -> dict:
    try:
      with open(self.SETTINGS_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
      return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
      return {}

  def _load_checked_scenarios(self) -> set:
    names = self._load_settings().get("checked_scenarios", [])
    return {n for n in names if isinstance(n, str)}

  def _save_checked_scenarios(self):
    data = self._load_settings()
    data["checked_scenarios"] = self._checked_scenarios()
    try:
      with open(self.SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    except OSError as e:
      print(f"Failed to save settings: {e}")

  def _checked_scenarios(self) -> list:
    """Ticked scenario names, in list order."""
    return [name for name, row in self._scn_rows.items()
            if self._scn_list.item(row, 0).checkState() == Qt.Checked]

  def _set_all_scenarios_checked(self, checked: bool):
    self._scn_list.blockSignals(True)
    for row in self._scn_rows.values():
      self._scn_list.item(row, 0).setCheckState(Qt.Checked if checked else Qt.Unchecked)
    self._scn_list.blockSignals(False)
    self._update_checked_count()
    self._save_checked_scenarios()

  def _on_scn_list_item_changed(self, item):
    if item.column() == 0:
      self._update_checked_count()
      self._save_checked_scenarios()

  def _update_checked_count(self):
    self._lbl_scn_checked.setText(f"{len(self._checked_scenarios())}/{len(SCENARIOS)} checked")
    self._show_times()

  @staticmethod
  def _automatic_scenarios() -> list:
    return [n for n in SCENARIOS if not SCENARIOS[n].get("manual_only")]

  def _scenario_s(self, name: str, first_step: int = 0) -> float:
    """Estimated time of a scenario, or of its rest from `first_step` on."""
    link = self._spin_preambles.value(), self._spin_timeout.value(), self._spin_addr.value()
    return sum(step_time_s(step, *link) for step in SCENARIOS[name].get("steps", [])[first_step:])

  def _batch_s(self, names: list) -> float:
    return sum(self._scenario_s(n) + self.RUN_ALL_GAP_MS / 1000 for n in names)

  def _batch_time(self, names: list) -> str:
    """'~10:25 min', or '~1:40 min + operator' with manual scenarios."""
    manual = any(SCENARIOS[n].get("manual_only") for n in names)
    return f"{about(self._batch_s(names))} min{' + operator' if manual else ''}"

  def _show_times(self, *_):
    """Estimated time of each scenario without a measured one, and of both runs."""
    for name, row in self._scn_rows.items():
      if name not in self._scn_seconds:
        self._scn_list.item(row, 3).setText(about(self._scenario_s(name)))
    for button, text, names in (
        (self._btn_scenario_run, "▶  RUN SELECTED", self._checked_scenarios()),
        (self._btn_scenario_run_all, "▶▶  RUN ALL", self._automatic_scenarios())):
      button.setText(f"{text}  ({self._batch_time(names)})" if names else text)

  def _on_scn_list_current_changed(self, row, col, prev_row, prev_col):
    # While a run is active the details pane follows the running scenario
    if self._run_all_active or row < 0:
      return
    self._show_scenario(self._scn_list.item(row, 0).text())

  def _show_scenario(self, name: str):
    """Fill the details pane (description + step table) for `name`."""
    self._shown_scenario = name
    sc = SCENARIOS.get(name, {})
    self._lbl_scenario_name.setText(name)
    self._lbl_scenario_desc.setPlainText(sc.get("description", ""))
    steps = sc.get("steps", [])
    self._scenario_table.setRowCount(len(steps))
    for i, step in enumerate(steps):
      self._scenario_table.setItem(i, 0, QTableWidgetItem(str(i + 1)))
      lbl_item = QTableWidgetItem(step.get("label", ""))
      lbl_item.setForeground(QColor("#f1f5f9"))
      self._scenario_table.setItem(i, 1, lbl_item)
      self._scenario_table.setItem(i, 2, QTableWidgetItem("-"))
      self._scenario_table.setItem(i, 3, QTableWidgetItem("-"))
    self._scenario_progress.setValue(0)
    self._scenario_progress.setMaximum(max(len(steps), 1))
    self._lbl_scenario_summary.setText(f"{len(steps)} steps")
    self._lbl_scenario_summary.setStyleSheet("")
    self._scenario_hints.clear()
    # Results of this scenario's last run (shown again when its row is clicked)
    view = self._scn_step_view.get(name)
    if view:
      for (idx, col), (text, color, tip) in view["cells"].items():
        self._paint_step_cell(idx, col, text, color, tip)
      self._scenario_progress.setValue(view["progress"])
      if view["summary"]:
        self._lbl_scenario_summary.setText(view["summary"][0])
        self._lbl_scenario_summary.setStyleSheet(view["summary"][1])
      self._scenario_hints.setPlainText(view["hints"])

  def _paint_step_cell(self, idx: int, col: int, text: str, color: str, tip: str = ""):
    item = self._scenario_table.item(idx, col)
    if item is None:
      item = QTableWidgetItem()
      self._scenario_table.setItem(idx, col, item)
    item.setText(text)
    item.setForeground(QColor(color))
    item.setToolTip(tip)

  def _set_step_cell(self, idx: int, col: int, text: str, color: str, tip: str = ""):
    """Show a result/latency cell of the running scenario and remember it."""
    self._paint_step_cell(idx, col, text, color, tip)
    view = self._scn_step_view.get(getattr(self, "_active_scn_name", None))
    if view is not None:
      view["cells"][(idx, col)] = (text, color, tip)
      view["progress"] = max(view["progress"], idx + 1)

  @staticmethod
  def _split_scn_name(name: str):
    """'11 - Write Commands ...' -> ('11', 'Write Commands ...')."""
    num, sep, title = name.partition(" - ")
    if sep and num.strip().isdigit():
      return num.strip(), title
    return "", name

  def _set_scn_result(self, name: str, result: str, steps: str, color: str):
    row = self._scn_rows.get(name)
    if row is None:
      return
    res_item = self._scn_list.item(row, 1)
    res_item.setText(result)
    res_item.setForeground(QColor(color))
    self._scn_list.item(row, 2).setText(steps)
    self._scn_list.scrollToItem(res_item)

  def _set_run_buttons(self, running: bool):
    self._btn_scenario_run.setEnabled(not running)
    self._btn_scenario_run_all.setEnabled(not running)
    self._btn_scenario_abort.setEnabled(running)
    for wd in self._run_locked_widgets:
      wd.setEnabled(not running)
    if running:
      # The run needs the bus to itself: no Device tab requests (Refresh, write,
      # Live) between its steps
      self._device_tab.abort("scenario run")

  # --- running ---

  def _start_runner(self, name: str, steps: list, done_slot):
    """Create and start a ScenarioRunner for one scenario of the batch."""
    self._scn_step_view.pop(name, None)          # results of an older run
    self._show_scenario(name)
    self._scn_step_view[name] = {"cells": {}, "progress": 0, "summary": None, "hints": ""}
    row = self._scn_rows.get(name)
    if row is not None:
      self._scn_list.blockSignals(True)
      self._scn_list.setCurrentCell(row, 0)
      self._scn_list.blockSignals(False)
    self._active_steps = list(steps)
    self._active_scn_name = name
    self._active_poll_addr = self._spin_addr.value()

    self._scenario_runner = ScenarioRunner(
      port=self._worker._port,
      steps=self._active_steps,
      unique_id=self._get_unique_id(),
      poll_addr=self._active_poll_addr,
      preambles=self._spin_preambles.value(),
      io_lock=self._worker.io_lock,
      timeout=self._spin_timeout.value(),
    )
    self._scenario_runner.step_started.connect(self._on_scenario_step_start)
    self._scenario_runner.step_done.connect(self._on_scenario_step_done)
    self._scenario_runner.step_result.connect(self._on_scenario_step_result)
    self._scenario_runner.step_error.connect(self._on_scenario_step_error)
    self._scenario_runner.uid_learned.connect(self._on_scenario_uid_learned)
    self._scenario_runner.manual_prompt.connect(self._on_scenario_manual_prompt)
    self._scenario_runner.restoring.connect(self._on_scenario_restoring)
    self._scenario_runner.scenario_done.connect(done_slot)

    self._scenario_progress.setMaximum(len(steps))
    self._scenario_progress.setValue(0)
    self._scn_started = time.perf_counter()
    self._update_taskbar(0)
    self._set_run_buttons(True)
    self._lbl_scenario_summary.setText(f"Running: {name}")
    self._scenario_runner.start()

  def _port_ready(self) -> bool:
    if not self._connected:
      self._log_info("Not connected - cannot run scenarios")
      return False
    if not self._worker._port or not self._worker._port.is_open:
      self._log_info("Port not open")
      return False
    return True

  def _run_selected_scenarios(self):
    names = self._checked_scenarios()
    if not names:
      self._log_info("No scenarios checked - tick one or more in the scenario list")
      return
    self._run_batch("RUN SELECTED", names, [])

  def _run_all_scenarios(self):
    names = self._automatic_scenarios()
    skipped = [n for n in SCENARIOS if SCENARIOS[n].get("manual_only")]
    self._run_batch("RUN ALL", names, skipped)

  def _run_batch(self, title: str, names: list, skipped: list):
    """Run `names` one after another; `skipped` are listed but not run."""
    if not self._port_ready():
      return
    self._stop_autopoll()               # the run needs the bus to itself
    self._log_band = None               # the last Live frame may have been a shaded one

    import random
    names = list(names)
    if self._chk_random_order.isChecked():
      seed = int(time.time() * 1000) & 0xFFFFFFFF
      random.Random(seed).shuffle(names)
      self._log_info(f"\n\n═══ {title}: random order ═══  {self._batch_time(names)}")
      order = list(SCENARIOS.keys())
      self._log_info("Order: " + " → ".join(f"#{order.index(n)+1}" for n in names))
    else:
      self._log_info(f"\n\n═══ {title}: sequential order ═══  {self._batch_time(names)}")
    if skipped:
      self._log_info("Skipped (operator interaction needed, use RUN SELECTED): "
                     + "; ".join(skipped))

    self._run_all_title = title
    self._run_all_queue = names
    self._run_all_total = len(names)
    self._run_all_ok = 0
    self._run_all_fail = 0
    self._run_all_current = None
    self._run_all_active = True
    self._run_all_results = []          # (name, verdict, ok_steps, total_steps)
    self._run_all_started = time.perf_counter()

    # Results column: clear everything, mark what this run will do
    self._scn_seconds.clear()
    self._show_times()
    for n in SCENARIOS:
      self._set_scn_result(n, "", "", "#94a3b8")
    for n in names:
      self._set_scn_result(n, "queued", "", "#94a3b8")
    for n in skipped:
      self._set_scn_result(n, "SKIPPED", "", "#94a3b8")
    self._lbl_run_all_summary.setVisible(True)
    self._update_run_all_summary()

    self._taskbar.start()
    self._set_run_buttons(True)
    self._advance_run_all()

  def _update_taskbar(self, steps_done: int = 0):
    """Overall batch progress: finished scenarios + share of the current one."""
    total = max(self._run_all_total, 1)
    finished = self._run_all_ok + self._run_all_fail
    steps = len(getattr(self, "_active_steps", []) or []) if self._run_all_current else 0
    part = steps_done / steps if steps else 0.0
    self._taskbar.set_fraction((finished + part) / total)

  def _update_run_all_summary(self, final: bool = False, aborted: bool = False):
    """Overall verdict: PASS only if every scenario ran with zero failed steps."""
    title = getattr(self, "_run_all_title", "RUN ALL")
    done = self._run_all_ok + self._run_all_fail
    total = self._run_all_total
    took = f"({min_s(time.perf_counter() - self._run_all_started)} min)"
    if aborted or final:
      self._taskbar.finish(passed=self._run_all_fail == 0, aborted=aborted)
    if aborted:
      text = (f"{title}: ABORTED - {done}/{total} scenarios run, "
              f"{self._run_all_ok} PASS, {self._run_all_fail} FAIL {took}")
      color = "#fbbf24"
    elif final:
      if self._run_all_fail == 0:
        text = f"{title}: PASS - {self._run_all_ok}/{total} scenarios passed {took}"
        color = "#4ade80"
      else:
        text = (f"{title}: FAIL - {self._run_all_fail}/{total} scenarios failed, "
                f"{self._run_all_ok} passed {took}")
        color = "#f87171"
    else:
      current = self._run_all_current
      scn = f"Scenario {current.split(' - ')[0]}; " if current else ""
      left = self._batch_s(self._run_all_queue)
      if current:
        left += self._scenario_s(current, self._run_all_step)
      text = (f"{title}: {scn}running {min(done + 1, total)}/{total} - "
              f"{self._run_all_ok} PASS, {self._run_all_fail} FAIL ({about(left)} min left)")
      color = "#f87171" if self._run_all_fail else "#e2e8f0"
    self._lbl_run_all_summary.setText(text)
    self._lbl_run_all_summary.setStyleSheet(
      f"color: {color}; font-weight: bold; font-size: 14px;")
    return text

  def _log_run_all_results(self, header: str):
    self._log_info(f"\n═══ {header} ═══")
    for name, verdict, ok_steps, total_steps in self._run_all_results:
      steps = f"{ok_steps}/{total_steps}"
      self._log_info(f"  {verdict:<7} {steps:>7} steps {min_s(self._scn_seconds[name]):>6}  {name}",
                     color=LOG_RX_OK_COLOR if verdict == "PASS" else LOG_RX_ERR_COLOR)

  def _advance_run_all(self):
    if self._run_all_queue is None:   # aborted while waiting for the next scenario
      return
    if not self._port_ready():
      # Port gone between two scenarios: end the batch as aborted
      self._run_all_queue = None
      self._run_all_active = False
      self._set_run_buttons(False)
      self._log_run_all_results(self._update_run_all_summary(aborted=True))
      return
    if not self._run_all_queue:
      self._run_all_active = False
      summary = self._update_run_all_summary(final=True)
      self._log_run_all_results(summary)
      self._set_run_buttons(False)
      return

    name = self._run_all_queue.pop(0)
    self._run_all_current, self._run_all_step = name, 0
    remaining = len(self._run_all_queue)
    current = self._run_all_total - remaining

    steps = SCENARIOS.get(name, {}).get("steps", [])
    if not steps:
      self._run_all_total -= 1
      self._run_all_current = None
      self._set_scn_result(name, "SKIPPED (no steps)", "", "#94a3b8")
      self._advance_run_all()
      return

    self._set_scn_result(name, "⏳ running", "", "#fbbf24")
    self._update_run_all_summary()
    num, title = self._split_scn_name(name)
    # Times behind the closing ═══: the test report generator does not read them
    self._log_info(f"\n\n═══ SCENARIO {num + ' ' if num else ''}START [{current}/{self._run_all_total}]: "
                   f"{title} ═══  {about(self._scenario_s(name))} min")
    self._start_runner(name, steps, self._on_run_all_step_done)

  def _on_run_all_step_done(self, ok_count: int, fail_count: int):
    """Called after each scenario of the batch completes."""
    sender = self.sender()
    if sender is not None and sender is not self._scenario_runner:
      return    # a stale runner (aborted earlier) must not count for this batch
    name = self._run_all_current
    self._run_all_current = None
    total_steps = len(getattr(self, "_active_steps", []) or [])
    steps_txt = f"{ok_count}/{total_steps}"
    if name:
      self._scn_seconds[name] = time.perf_counter() - self._scn_started
      self._scn_list.item(self._scn_rows[name], 3).setText(min_s(self._scn_seconds[name]))
    if self._run_all_queue is None:
      # Aborted mid-scenario: record it but don't count it as PASS/FAIL
      self._run_all_active = False
      if name:
        self._set_scn_result(name, "ABORTED", steps_txt, "#fbbf24")
        self._run_all_results.append((name, "ABORTED", ok_count, total_steps))
      self._on_scenario_done(ok_count, fail_count)
      self._lbl_scenario_summary.setText("Aborted")
      self._log_run_all_results(self._update_run_all_summary(aborted=True))
      return

    passed = fail_count == 0
    if passed:
      self._run_all_ok += 1
    else:
      self._run_all_fail += 1
    if name:
      self._set_scn_result(name, "✓ PASS" if passed else "✗ FAIL", steps_txt,
                           "#4ade80" if passed else "#f87171")
      self._run_all_results.append((name, "PASS" if passed else "FAIL",
                                    ok_count, total_steps))
    self._on_scenario_done(ok_count, fail_count)
    # _on_scenario_done re-enables the buttons; keep them locked between scenarios
    self._set_run_buttons(True)
    # Summary line is refreshed when the next scenario starts (or with the final
    # verdict), so it never shows a "running" line without a scenario number
    QTimer.singleShot(self.RUN_ALL_GAP_MS, self._advance_run_all)

  def _abort_scenario(self, restore: bool = True):
    """restore=True (ABORT button): the scenario's restore steps still run."""
    runner = self._scenario_runner
    if runner:
      runner.abort(restore=restore)
    run_all_gap = self._run_all_active and self._run_all_current is None
    self._run_all_queue = None
    self._log_info("═══ SCENARIO ABORTED ═══")
    if run_all_gap:
      # Abort hit in the pause between scenarios: no runner will report back
      self._run_all_active = False
      self._set_run_buttons(False)
      self._lbl_scenario_summary.setText("Aborted")
      self._log_run_all_results(self._update_run_all_summary(aborted=True))
    elif runner is not None and runner.isRunning():
      # RUN stays locked until the runner reports back (scenario_done):
      # it may still be in the middle of a step
      self._btn_scenario_abort.setEnabled(False)
      self._lbl_scenario_summary.setText("Aborting…")
    else:
      self._set_run_buttons(False)
      self._lbl_scenario_summary.setText("Aborted")

  def _stop_scenario_run(self, wait_ms: int = 5000):
    """Abort a running scenario and wait for its thread (disconnect, close)."""
    runner = self._scenario_runner
    if self._run_all_active or (runner is not None and runner.isRunning()):
      self._abort_scenario(restore=False)
    if runner is not None and runner.isRunning():
      runner.wait(wait_ms)

  def _on_scenario_step_start(self, idx: int, label: str, note: str):
    self._run_all_step = idx
    if self._run_all_queue is not None:             # not aborted
      self._update_run_all_summary()
    self._log_band = None      # a Live frame may still have come after the start of the run
    if idx > 0:
      self._append_log("")     # Add empty line before each new step
    self._log_info(f"  [{idx+1}] {label}")
    if note:
      self._scenario_hints.append(f"[{idx+1}] {label}\n    → {note}\n")
      cursor = self._scenario_hints.textCursor()
      cursor.movePosition(QTextCursor.End)
      self._scenario_hints.setTextCursor(cursor)
    self._set_step_cell(idx, 2, "⏳ running", "#fbbf24")

  def _active_step(self, idx: int) -> dict:
    steps = getattr(self, "_active_steps", None) or []
    return steps[idx] if idx < len(steps) else {}

  def _on_scenario_step_done(self, idx: int, label: str,
                              tx: bytes, rx: bytes, latency_ms: float):
    """Log the exchange. Pass/fail is decided by the runner (step_result)."""
    self._scenario_progress.setValue(idx + 1)
    # Feed latency into Timing/Stats tab (same as _on_response does for manual commands)
    if rx:
      parsed_for_timing = parse_response(rx)
      if parsed_for_timing and parsed_for_timing.get("ok"):
        self._timing_data.setdefault(parsed_for_timing["cmd"], []).append(latency_ms)
        self._refresh_timing_table()
    step_def = self._active_step(idx)
    expect_no_resp = step_def.get("expect_no_response", False)
    step_addr = step_def.get("_addr", None)
    addr_mismatch = (step_addr is not None and step_addr != self._active_poll_addr
                     and not step_is_strict(step_def))
    expected_silence = expect_no_resp or (addr_mismatch and not rx)

    self._log_frame("TX", label, tx, 0.0)
    self._log_frame("RX", label, rx, latency_ms, expected_silence=expected_silence)

    self._set_step_cell(idx, 3, f"{latency_ms:.0f} ms" if rx else "timeout", "#e2e8f0")

    parsed = parse_response(rx)

    # Append status/latency summary lines matching manual command output
    if parsed and parsed.get("ok"):
      cmd_num = parsed.get("cmd", "?")
      cs_status = "✓ Checksum OK" if parsed.get("cs_ok") else "✗ Checksum FAIL"
      cs_color = LOG_RX_OK_COLOR if parsed.get("cs_ok") else LOG_RX_ERR_COLOR
      status_text = parsed["status_text"]
      if not parsed.get("cs_ok"):
        status_text += ", CheckSum FAIL"
      summary_lines = [
        (f"  └─ CMD={cmd_num}  st1=0x{parsed['st1']:02X}  st2=0x{parsed['st2']:02X}  "
         f"{cs_status}  latency={latency_ms:.0f}ms", cs_color),
        (f"     Status: {status_text}",
         LOG_DECODED_COLOR if parsed.get("cs_ok") else LOG_RX_ERR_COLOR),
      ]
      if parsed.get("dev_flags"):
        summary_lines.append(
          (f"     Device: {', '.join(parsed['dev_flags'])}", LOG_INFO_COLOR))
      decoded = decode_response(parsed.get("cmd", -1), parsed.get("payload", b""))
      if decoded and "error" not in decoded:
        fields = [f"{k}={v}" for k, v in decoded.items() if not k.startswith("_") and v is not None]
        if fields:
          summary_lines.append(("     Data: " + "; ".join(fields), LOG_DECODED_COLOR))
      for text, color in summary_lines:
        self._append_log(text, color, save=True)

  def _on_scenario_step_result(self, idx: int, ok: bool, reason: str):
    self._scenario_progress.setValue(idx + 1)
    self._update_taskbar(idx + 1)
    if not ok:
      self._taskbar.failed()
    step_def = self._active_step(idx)
    if ok:
      if step_def.get("expect_no_response") or reason.startswith("silent"):
        result_text = "✓ SILENT (expected)"
      else:
        result_text = "✓ OK"
      result_color = "#4ade80"
    else:
      result_text = f"✗ {reason}"
      result_color = "#f87171"
      hint = reason
      if reason.split(INFO_SEP)[0] == "no response":
        hint = "No response - check: baud/parity (1200 8O1), preamble count, address, wiring."
      elif reason.startswith("got a response"):
        hint = ("Slave responded where silence is expected (see the hint of this step above).\n"
                "    With several devices on the loop such an answer collides with others.")
      self._scenario_hints.append(f"  ⚠ Step {idx+1}: {hint}\n")
    if ok and INFO_SEP in reason:
      self._scenario_hints.append(f"  ℹ Step {idx+1}: {reason.split(INFO_SEP, 1)[1]}\n")
    self._log_info(f"     Result: {'PASS' if ok else 'FAIL'} - {reason}",
                   color=LOG_RX_OK_COLOR if ok else LOG_RX_ERR_COLOR)

    self._set_step_cell(idx, 2, result_text, result_color, reason)

  def _on_scenario_uid_learned(self, uid: bytes):
    self._unique_id = uid
    uid_str = " ".join(f"{b:02X}" for b in uid)
    self._le_unique_id.setText(uid_str)
    self._lbl_unique_learned.setText(f"✓ Learned: {uid_str}")
    self._lbl_unique_learned.setStyleSheet("color: #4caf50;")

  def _on_scenario_restoring(self):
    self._log_info("     Skipping the remaining test steps - restoring the device configuration",
                   color=LOG_INFO_COLOR)
    if self._lbl_scenario_summary.text().startswith("Aborting"):
      self._lbl_scenario_summary.setText("Aborting… (restoring the device configuration)")

  def _on_scenario_manual_prompt(self, idx: int, text: str):
    self._log_info(f"     Waiting for operator: {text}")
    answer = QMessageBox.question(
      self, f"Scenario step {idx+1} - operator action", text + "\n\nPress OK when done.",
      QMessageBox.Ok | QMessageBox.Cancel, QMessageBox.Ok)
    if self._scenario_runner:
      self._scenario_runner.confirm_manual(answer == QMessageBox.Ok)

  def _on_scenario_step_error(self, idx: int, label: str, msg: str):
    self._scenario_progress.setValue(idx + 1)
    self._update_taskbar(idx + 1)
    self._taskbar.failed()
    self._set_step_cell(idx, 2, "✗ ERR", "#f87171", msg)
    self._log_info(f"  Step {idx+1} IO error: {msg}", color=LOG_RX_ERR_COLOR)
    self._scenario_hints.append(f"  ⚠ Step {idx+1} IO error: {msg}\n")

  def _on_scenario_done(self, ok_count: int, fail_count: int):
    self._set_run_buttons(False)
    total = ok_count + fail_count
    summary = f"Done: {ok_count}/{total} OK, {fail_count} failed"
    self._lbl_scenario_summary.setText(summary)
    color = "#4ade80" if fail_count == 0 else ("#fbbf24" if ok_count > 0 else "#f87171")
    self._lbl_scenario_summary.setStyleSheet(f"color: {color}; font-weight: bold;")
    view = self._scn_step_view.get(getattr(self, "_active_scn_name", None))
    if view is not None:
      view["summary"] = (summary, f"color: {color}; font-weight: bold;")
      view["hints"] = self._scenario_hints.toPlainText()
    num, _ = self._split_scn_name(getattr(self, "_active_scn_name", "") or "")
    took = min_s(time.perf_counter() - self._scn_started)
    self._log_info(f"═══ SCENARIO {num + ' ' if num else ''}DONE: {summary} ═══  {took} min")

    if fail_count > 0:
      self._scenario_hints.append(
        "\n--- COMMON CAUSES FOR FAILED STEPS ---\n"
        "• Preamble count mismatch (slave needs ≥5, Rockwell sends 20)\n"
        "• HART baud must be exactly 1200, 8O1\n"
        "• Half-duplex: TX echoed back on RX - use RS-485 modem or HART modem\n"
        "• Primary/secondary master is address byte bit 7 (delimiter is 0x02/0x82 for both)\n"
        "• Slave only handles short-addr frames, rejects long-addr\n"
        "• Configuration Changed stays set until Cmd38 (per master); Cold Start clears\n"
        "  after the first response to each master\n"
        "• HART revision mismatch (slave HART5 vs master expects HART7)\n"
      )

  def showEvent(self, event):
    super().showEvent(event)
    self._taskbar.attach()
    if not self._left_fitted:
      self._left_fitted = True
      QTimer.singleShot(0, self._fit_left_panel)   # after the first layout pass
      QTimer.singleShot(0, self._fit_scenario_list)

  def _fit_left_panel(self, avail_height: int = None, passes: int = 3):
    """Grow the window so the left panel shows everything without scrolling,
    as far as the screen height allows (the panel scrolls on smaller screens).
    Checks again after each resize: the first layout pass can still be a pixel off."""
    overflow = self._left_scroll.verticalScrollBar().maximum()
    if overflow <= 0:
      return
    avail, max_h = None, avail_height
    if max_h is None:
      handle = self.windowHandle()
      screen = handle.screen() if handle is not None else QApplication.primaryScreen()
      if screen is None:
        return
      avail = screen.availableGeometry()
      max_h = avail.height()
    title_bar = self.frameGeometry().height() - self.height()
    new_h = min(self.height() + overflow, max_h - title_bar)
    if new_h <= self.height():
      return
    self.resize(self.width(), new_h)
    if avail is not None and self.frameGeometry().bottom() > avail.bottom():
      self.move(self.x(), max(avail.top(), avail.bottom() + 1 - self.frameGeometry().height()))
    if passes > 1:
      QTimer.singleShot(0, lambda: self._fit_left_panel(avail_height, passes - 1))

  def closeEvent(self, event):
    self._stop_autopoll()
    self._stop_scenario_run()
    self._worker.stop()
    self._worker.disconnect_port()
    event.accept()


# --- ENTRY POINT ------------------------------------------------------------

def main():
  app = QApplication(sys.argv)
  app.setApplicationName("HART Master Simulator")
  win = HartMasterSim()
  win.show()
  sys.exit(app.exec_())


if __name__ == "__main__":
  main()
