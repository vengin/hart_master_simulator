"""In-memory HART 7 field device used to test the simulator offline.

FakeSlave models the Ectron BUOS firmware behaviour (V2.38) that the scenarios
check: HART 7.3.3 per-master status bits, NV persistence, broadcast rules, frame
reception byte by byte, addresses, bad check bytes, C0-C22, C38, C42, C48 and the
common practice commands. It also acts as the serial port given to ScenarioRunner.
tests/test_emulator.py runs the same scenarios on the real firmware.

`faults` injects known defects so tests can prove a scenario detects them:
  no_persistence        configuration is lost on reset / power cycle
  shared_config_flag    one Config Changed bit for both masters
  c38_clears_both       C38 clears both masters' Config Changed bits
  shared_cold_start     one Cold Start bit, cleared by the first response
  no_cold_start         Cold Start never reported
  wrong_master_bit      response master bit not echoed (always primary)
  broadcast_any_cmd     answers every command on the Broadcast Address
  c38_no_counter_check  C38 ignores the counter (never RC 9)
  counter_on_rc5        a rejected (RC 5) write still increments the counter
  no_c6_persistence     polling address not persisted
  missing_cmd48         Cmd48 not implemented (RC 64)
  wp_not_enforced       reports write protect but still accepts writes
  cmd9_no_timestamp_pad Cmd9 slots one byte short (bad layout)
  c33_always_4_slots    Cmd33 returns 4 slots whatever was requested (old BUOS)
  c33_no_rc5            Cmd33 without request bytes answered RC 0 (old BUOS)
  c54_short             Cmd54 23 bytes, no Acquisition Period/Properties (old BUOS)
  c50_unmapped          Cmd50 returns 0,0,0,0 (old BUOS)
  c44_any_unit          Cmd44 accepts any units code (old BUOS)
  c49_no_rc5            Cmd49 accepts a short request (old BUOS)
  c40_accepted          Cmd34-37/40/43/45-47/51/108/109 acknowledged although
                        the device does not apply them (old BUOS)
  short_write_stored    a write with too few bytes is stored although RC 5 is returned
  hart5_revision        Cmd0 reports HART revision 5
  short_identity        Cmd0 with 12 data bytes, as in HART 5: no response preambles
Faults that the HART Test System looks for, with its test:
  many_preambles_ignored  requests with more than 20 preambles not answered (DLL001A)
  one_preamble          one preamble is enough (DLL001C/D)
  preamble_count_kept   a damaged byte does not restart the count (DLL001D)
  five_preambles        fewer than 5 preambles are not enough (DLL001E)
  false_delimiter_deaf  after a damaged byte nothing is received until the line is
                        silent (DLL001E)
  false_delimiter_deaf_twice  ... the next transmission is not received either (DLL001D)
  flipped_preamble      a preamble with one wrong bit counts (DLL001F)
  phys_type_dropped     STX with physical layer type 1-3 not answered (DLL002)
  answers_non_stx       ACK / BACK frames answered like requests (DLL002)
  expansion_answered    requests with expansion bytes answered (DLL002)
  embedded_frame_answered  a frame with expansion bytes is not read to its end: a
                        request inside it is answered (DLL003)
  foreign_frame_not_read  ... nor is any frame for another device (DLL015)
  short_any_cmd         every command answered on a short address (DLL004)
  burst_bit_echoed      burst bit of the request returned (DLL006)
  burst_bit_refused     requests with the burst bit not answered (DLL006)
  device_id_ignored     only the device type of the long address compared (DLL007)
  byte_count_ignored    a frame that is too short for its byte count is answered with
                        0x88 (DLL009)
  no_gap_time_out       ... and its missing bytes taken from the next request
  bad_check_silent      frame with a bad check byte dropped silently (DLL009, DLL012)
  bad_check_executed    ... answered with 0x88, but the command was executed
  bad_check_broadcast   ... answered even on the Broadcast Address
  buffer_overflow       more than 24 data bytes: communication status 0x82 (DLL014)
  dribble_byte          one byte more after the check byte (DLL020)
  any_polling_address   answers at every polling address (DLL032)
  polling_bit_<n>_ignored  bit n (0-5) of the polling address not compared (DLL032)
  lost_preambles        2 response preambles missing (DLL035)
  extra_preamble        now and then one response preamble more (DLL035)
  c59_any_number        Cmd59 accepts any number of preambles (DLL035)
  second_frame_answered  a frame directly behind another one is answered whatever its
                        address and type (DLL041)
  late_status           device status built before the command runs, so changes
                        show one reply late (UAL003C/E, UAL038C)
  counter_on_same_value a write of the stored value counts as a change (UAL038A)
  c38_short_accepted    Cmd38 with 1 byte accepted (UAL038B)
  c38_rc9_with_counter  Cmd38 RC 9 returns the counter (UAL038B)
  c9_rc30_8_slots       Cmd9 with 9 codes: 8 slots but RC 30 (UAL011A)
  frozen_timestamp      Cmd9 time stamp does not run (UAL011C)
  c33_ff_accepted       Cmd33 accepts codes 251 / 255 (CAL033)
  c48_no_msa            More Status Available never set (UAL048B/C)
  c48_zero_data         More Status Available set, but Cmd48 has no bit set (UAL048C)
  c48_short_rc14        Cmd48 with 1-13 bytes: RC 14 with data (UAL048B)
  c48_confirm_clears_both  confirming Cmd48 clears both masters' bits
  zero_device_id        no serial number programmed, Device ID 0 (UAL014)

`write_protect=True` makes the device write protected (Cmd15 byte 15 = 1,
writes return RC 7). `cond` is Cmd48 byte 0 (device conditions); tests change it
to simulate a condition change. power_off() / power_on() cut the power; like the
BUOS, the device then needs a while to notice again that there is no speed signal.

Process data commands (Cmd1/2/3/8/9/14/15) return fixed, layout-correct
values so the Universal Command Conformance scenario can run offline
(Cmd3: loop current and Device Variables 0-3 as PV-QV).

Common Practice commands follow the BUOS firmware: Cmd33/41/44/48/49/50/54/59
implemented; Device Variables 0-3 with the fixed mapping PV-QV = 0-3;
Cmd34-37, 40, 43, 45-47, 51, 108, 109 not implemented (RC 64).
"""
import copy
import struct
import time

PRIMARY = 0x80
SECONDARY = 0x40
ST_CONFIG_CHANGED = 0x40
ST_COLD_START = 0x20
ST_MORE_STATUS = 0x10
ST_LOOP_FIXED = 0x08

COMM_BAD_CHECK_BYTE = 0x88   # communication status: longitudinal parity error
COMM_BUFFER_OVERFLOW = 0x82
NO_SPEED_SIGNAL = 0x02       # bit of Cmd48 byte 0 (`cond`)
C48_LEN = 14
TICKS_PER_DAY = 24 * 3600 * 32000      # Cmd9 time stamp: 1/32 ms since midnight

EXP_DEV_TYPE = 0xE78B
DEVICE_ID = bytes([0x01, 0x23, 0x45])


def _long_address(device_id):
  return bytes([(EXP_DEV_TYPE >> 8) & 0x3F, EXP_DEV_TYPE & 0xFF]) + device_id


UNIQUE_ADDR = _long_address(DEVICE_ID)

PV_UNITS = 38            # Hz (Common Table 2)
PV_VALUE = 1234.5
LOOP_MA = 12.0
PERCENT = 50.0
NAN = b"\x7f\xa0\x00\x00"
# Device Variables 0-3 (PV-QV) and standard codes: (units, value)
DEV_VARS = {0: (PV_UNITS, PV_VALUE), 1: (PV_UNITS, 110.0), 2: (PV_UNITS, 10.0), 3: (52, 5.5),
            244: (57, PERCENT), 245: (39, LOOP_MA)}
ACQ_PERIOD = {0: 7, 1: 0xFFFFFFFF, 2: 0xFFFFFFFF, 3: 320}
CP_NOT_IMPLEMENTED = (34, 35, 36, 37, 40, 43, 45, 46, 47, 51, 108, 109)


# Classification (Common Table 21), like the BUOS: % variables 0 (Not Yet
# Classified), hours 70 (Time)
CLASS = {0: 0, 1: 0, 2: 0, 3: 70}


def _cls(code):
  return CLASS.get(code - 246 if 246 <= code <= 249 else code, 0)


def _dv(code):
  """Device Variable for a code; 246-249 = PV-QV = Device Variables 0-3."""
  return DEV_VARS.get(code - 246 if 246 <= code <= 249 else code)


def _f(v):
  return struct.pack(">f", v)


def _xor(data):
  cs = 0
  for b in data:
    cs ^= b
  return cs


class VirtualClock:
  """Stands in for the `time` module of the simulator: waiting costs no real time,
  and a busy PC cannot turn an immediate answer into a time-out."""
  def __init__(self):
    self.now = 0.0

  def perf_counter(self):
    return self.now

  def sleep(self, seconds):
    self.now += seconds

  def __getattr__(self, name):
    return getattr(time, name)


def make_gated(slave):
  """Hold the first write until slave.gate is set; slave.entered is set when a
  write is waiting at the gate (lets a test act while a step is in flight)."""
  import threading
  slave.gate, slave.entered = threading.Event(), threading.Event()
  orig = slave.write

  def write(frame):
    slave.entered.set()
    slave.gate.wait(10)
    return orig(frame)
  slave.write = write
  return slave


class FakeSlave:
  def __init__(self, faults=(), poll_addr=0, echo=False, write_protect=False, cond=0, stray=b""):
    """echo: emulate a half-duplex modem that echoes the request on RX
    (True = exact copy, "short" = copy with only 2 preambles, a number = copy
    without that many bytes at its beginning).
    stray: bytes that the modem of the PC picks up after each request."""
    self.faults = set(faults)
    self.echo = echo
    self.stray = stray
    self.write_protect = write_protect
    self.cond = cond                    # Cmd48 byte 0
    self.powered = True
    self.clock = 0                      # Cmd9 time stamp; one second per frame
    self.device_id = bytes(3) if "zero_device_id" in self.faults else DEVICE_ID
    self.unique_addr = _long_address(self.device_id)
    self.confirmed = {}                 # Cmd48 data last confirmed, per master
    self.default_poll = poll_addr
    self.nv = self._defaults()          # what is in EEPROM
    self.ram = copy.deepcopy(self.nv)
    self.cold = PRIMARY | SECONDARY
    self.pending_save = False
    self.rx_buf = b""
    self.partial = b""                  # frame that waits for its rest (fault no_gap_time_out)
    self.deaf = False                   # fault false_delimiter_deaf_twice
    self.answers = 0
    self.log = []                       # (request cmd, responded) for debugging
    self.resets = 0

  # ---------------------------------------------------------------- config
  def _defaults(self):
    return {
      "poll": self.default_poll if hasattr(self, "default_poll") else 0,
      "loop": 1,
      "ccc": 0,
      "ccflag": 0,
      "tag": bytes([0x08, 0x55, 0x53, 0x7C, 0xD3, 0x71]),   # packed "BEUS_MM1"
      "desc": bytes(range(1, 13)),
      "date": bytes([9, 11, 126]),
      "msg": bytes(range(40, 64)),
      "fan": bytes([0, 0, 7]),
      "long_tag": b"Ectron Back Up Overspeed Monitor",
      "tsn": bytes(3),
      "pre": 5,
    }

  def _save(self):
    self.pending_save = True
    self._commit()

  def _commit(self):
    if "no_persistence" in self.faults:
      return
    keep_poll = self.nv["poll"], self.nv["loop"]
    self.nv = copy.deepcopy(self.ram)
    if "no_c6_persistence" in self.faults:
      self.nv["poll"], self.nv["loop"] = keep_poll
    self.pending_save = False

  def _config_change(self):
    self.ram["ccflag"] = PRIMARY | SECONDARY
    self.ram["ccc"] = (self.ram["ccc"] + 1) & 0xFFFF
    self._save()

  def reset(self, power_cycle=False):
    """Device Reset / power-up: RAM reloaded from NV, Cold Start for both."""
    self.resets += 1
    if "no_persistence" in self.faults:
      self.nv = self._defaults()
    self.ram = copy.deepcopy(self.nv)
    self.cold = PRIMARY | SECONDARY
    self.confirmed = {}
    self.cond &= ~NO_SPEED_SIGNAL
    self.rx_buf = b""

  def power_off(self):
    self.powered = False

  def power_on(self):
    self.powered = True
    self.reset(power_cycle=True)

  # ------------------------------------------------------------ serial API
  @property
  def in_waiting(self):
    return len(self.rx_buf)

  def read(self, n):
    data, self.rx_buf = self.rx_buf[:n], self.rx_buf[n:]
    return data

  def reset_input_buffer(self):
    self.rx_buf = b""

  def flush(self):
    pass

  def close(self):
    self.is_open = False

  def write(self, frame):
    if getattr(self, "is_open", True) is False:
      raise IOError("Attempting to use a port that is not open")
    frame = bytes(frame)
    if self.echo:
      self.rx_buf += (b"\xff\xff" + frame.lstrip(b"\xff") if self.echo == "short"
                      else frame if self.echo is True else frame[self.echo:])
    self.rx_buf += self.stray
    resp = self._handle(frame)
    if resp:
      self.rx_buf += resp
    return len(frame)

  # -------------------------------------------------------------- protocol
  def _handle(self, sent):
    """Answer to one transmission of the master, None = silence."""
    if not self.powered:
      return None
    self.clock = (self.clock + 32000) % TICKS_PER_DAY
    for n, frame in enumerate(self._frames(bytes(sent))):
      answer = self._answer(frame, behind_another=n > 0)
      if answer:                             # it does not listen while it answers
        return answer
    return None

  def _frames(self, sent):
    """Receive byte by byte: the frames in `sent`, which has no gaps, each from its
    delimiter on. A frame needs 2 preambles; the byte count says where it ends. One that
    is still incomplete when the line falls silent is dropped."""
    f = self.faults
    needed = 1 if "one_preamble" in f else 5 if "five_preambles" in f else 2
    sent, self.partial = self.partial + sent, b""
    frames, preambles, i = [], 0, 0
    if self.deaf:
      self.deaf = False
      return frames
    while i < len(sent):
      byte = sent[i]
      if byte == 0xFF or "flipped_preamble" in f and byte.bit_count() == 7:
        preambles, i = preambles + 1, i + 1
        continue
      enough = preambles >= needed and not ("many_preambles_ignored" in f and preambles > 20)
      if not enough or byte & 0x07 not in (0x01, 0x02, 0x06):       # no delimiter: search on
        if enough and "false_delimiter_deaf" in f:
          break
        if enough and "false_delimiter_deaf_twice" in f:
          self.deaf = True
          break
        if "preamble_count_kept" not in f:
          preambles = 0
        i += 1
        continue
      preambles = 0
      if (byte & 0x60 and "embedded_frame_answered" in f
          or "foreign_frame_not_read" in f and not self._addressed(sent[i:])):
        i += 1
        continue
      count_at = i + (7 if byte & 0x80 else 3) + (byte >> 5 & 3)
      end = count_at + sent[count_at] + 2 if count_at < len(sent) else len(sent) + 1
      if end > len(sent):
        if "no_gap_time_out" in f:
          self.partial = b"\xff\xff" + sent[i:]
        if "byte_count_ignored" in f:
          frames.append(sent[i:])
        break
      frames.append(sent[i:end])
      i = end
    return frames

  def _addressed(self, frame):
    """A request (STX) that has this device's long or polling address."""
    mine = self.unique_addr if frame[0] & 0x80 else bytes([self.ram["poll"]])
    return frame[0] & 0x07 == 0x02 and bytes([frame[1] & 0x3F]) + frame[2:1 + len(mine)] == mine

  def _answer(self, frame, behind_another=False):
    """Answer to one frame (from its delimiter on), None = silence."""
    delim = frame[0]
    n_expansion = delim >> 5 & 3
    if n_expansion and "expansion_answered" not in self.faults:
      return None
    if delim & 0x18 and "phys_type_dropped" in self.faults:
      return None
    never_mind = behind_another and "second_frame_answered" in self.faults
    if delim & 0x07 != 0x02 and not never_mind and "answers_non_stx" not in self.faults:
      return None                            # only STX requests
    is_long = bool(delim & 0x80)
    alen = 5 if is_long else 1
    addr = frame[1:1 + alen]
    body_at = 1 + alen + n_expansion
    cmd, n = frame[body_at:body_at + 2]
    data = frame[body_at + 2:body_at + 2 + n]
    bad_check = frame[body_at + 2 + n:] != bytes([_xor(frame[:body_at + 2 + n])])
    if bad_check and "bad_check_silent" in self.faults:
      return None
    if addr[0] & 0x40 and "burst_bit_refused" in self.faults:
      return None
    master = PRIMARY if addr[0] & 0x80 else SECONDARY

    broadcast = False
    if is_long:
      a = bytes([addr[0] & 0x3F]) + addr[1:]
      compared = 2 if "device_id_ignored" in self.faults else 5
      if a == bytes(5):
        broadcast = True
        if cmd not in (11, 21) and "broadcast_any_cmd" not in self.faults:
          return None
        if bad_check and "bad_check_broadcast" not in self.faults:
          return None                        # every device on the loop would answer
      elif a[:compared] != self.unique_addr[:compared] and not never_mind:
        return None
    else:
      ignored = sum(1 << n for n in range(6) if f"polling_bit_{n}_ignored" in self.faults)
      if (addr[0] ^ self.ram["poll"]) & 0x3F & ~ignored and "any_polling_address" not in self.faults:
        return None
      if self.ram["poll"] == 63:
        return None
      if cmd != 0 and "short_any_cmd" not in self.faults:
        return None                          # only Cmd0 has a short address

    if "wrong_master_bit" in self.faults:
      mbit = 0x80
    else:
      mbit = 0x80 if master == PRIMARY else 0x00
    if is_long:
      raddr = (bytes([mbit]) + bytes(4) if broadcast
               else bytes([mbit | self.unique_addr[0]]) + self.unique_addr[1:])
    else:
      raddr = bytes([mbit | self.ram["poll"]])   # address of the request
    if "burst_bit_echoed" in self.faults:
      raddr = bytes([raddr[0] | addr[0] & 0x40]) + raddr[1:]

    too_long = len(data) > 24 and "buffer_overflow" in self.faults
    if bad_check or too_long:
      if "bad_check_executed" in self.faults:
        self._command(cmd, data, master)
      rc, payload, status = COMM_BAD_CHECK_BYTE, b"", self._status(master, served=False)
      if too_long:
        rc = COMM_BUFFER_OVERFLOW
    else:
      status = None
      if "late_status" in self.faults and cmd not in (11, 21, 38):
        status = self._status(master)
      body = self._command(cmd, data, master)
      self.log.append((cmd, body is not None))
      if body is None:
        return None
      rc, payload = body
      if status is None:
        status = self._status(master)
    out = bytes([0x86 if is_long else 0x06]) + raddr + bytes([cmd, len(payload) + 2, rc, status]) + payload
    self.answers += 1
    preambles = self.ram["pre"] - (2 if "lost_preambles" in self.faults else 0)
    if "extra_preamble" in self.faults and self.answers % 7 == 0:
      preambles += 1
    resp = bytes([0xFF] * preambles) + out + bytes([_xor(out)]) + bytes("dribble_byte" in self.faults)
    if cmd == 42 and rc == 0:
      self._after_c42()
    return resp

  def _after_c42(self):
    self.reset()

  def _status(self, master, served=True):
    """Device status byte. served: a real response, so Cold Start is reset."""
    st = 0
    if "shared_cold_start" in self.faults:
      if self.cold:
        st |= ST_COLD_START
      if served:
        self.cold = 0
    elif "no_cold_start" not in self.faults:
      if self.cold & master:
        st |= ST_COLD_START
      if served:
        self.cold &= ~master
    flag = self.ram["ccflag"]
    if "shared_config_flag" in self.faults:
      if flag:
        st |= ST_CONFIG_CHANGED
    elif flag & master:
      st |= ST_CONFIG_CHANGED
    if self.ram["loop"] == 0:
      st |= ST_LOOP_FIXED
    if "c48_no_msa" not in self.faults:
      if self.confirmed.get(master, bytes(C48_LEN)) != self._c48_data():
        st |= ST_MORE_STATUS
    return st

  def _c48_data(self):
    return bytes([self.cond]) + bytes(C48_LEN - 1)

  def _c0_data(self):
    r = self.ram
    revision = 5 if "hart5_revision" in self.faults else 7
    data = bytes([254, EXP_DEV_TYPE >> 8, EXP_DEV_TYPE & 0xFF, 5, revision, 7, 26, (5 << 3), 0]) + self.device_id + \
      bytes([r["pre"], 3, r["ccc"] >> 8, r["ccc"] & 0xFF, 0, 0x61, 0xF6, 0x61, 0xF6, 1])
    return data[:12] if "short_identity" in self.faults else data

  def _write(self, data, need, apply):
    if self.write_protect and "wp_not_enforced" not in self.faults:
      return 7, b""
    if len(data) < need:
      if "counter_on_rc5" in self.faults:
        self._config_change()
      if "short_write_stored" in self.faults:
        apply((bytes(data) + bytes(need))[:need])
      return 5, b""
    self._apply(lambda: apply(data[:need]))
    return 0, bytes(data[:need])

  def _apply(self, change):
    """Run a write; only a real change is a configuration change."""
    before = copy.deepcopy(self.ram)
    change()
    if self.ram != before or "counter_on_same_value" in self.faults:
      self._config_change()

  def _command(self, cmd, data, master):
    r = self.ram
    if cmd == 0:
      return 0, self._c0_data()
    if cmd == 1:
      return 0, bytes([PV_UNITS]) + _f(PV_VALUE)
    if cmd == 2:
      return 0, _f(LOOP_MA) + _f(PERCENT)
    if cmd == 3:                             # loop current + PV, SV, TV, QV
      return 0, _f(LOOP_MA) + b"".join(bytes([DEV_VARS[n][0]]) + _f(DEV_VARS[n][1])
                                       for n in range(4))
    if cmd == 8:
      return 0, bytes([CLASS[n] for n in range(4)])
    if cmd == 9:
      if not data:
        return 5, b""
      codes = data[:8]                         # further codes are extra bytes
      if 251 in codes or 255 in codes:
        return 2, b""
      slot_len = 7 if "cmd9_no_timestamp_pad" in self.faults else 8
      out = bytes([0])
      for code in codes:
        dv = _dv(code)
        if dv:
          slot = bytes([code, _cls(code), dv[0]]) + _f(dv[1]) + bytes([0xC0])
        else:
          slot = bytes([code, 0, 250]) + NAN + bytes([0x30])
        out += slot[:slot_len]
      ticks = 0 if "frozen_timestamp" in self.faults else self.clock
      rc = 30 if len(data) > 8 and "c9_rc30_8_slots" in self.faults else 0
      return rc, out + ticks.to_bytes(4, "big")
    if cmd == 14:
      return 0, r["tsn"] + bytes([PV_UNITS]) + _f(30000.0) + _f(0.0) + _f(1.0)
    if cmd == 15:
      wp = 1 if self.write_protect else 251    # 251 = None, as the BUOS firmware reports
      return 0, bytes([0, 0, PV_UNITS]) + _f(30000.0) + _f(0.0) + _f(0.0) + bytes([wp, 250, 0])
    if cmd == 48:
      if "missing_cmd48" in self.faults:
        return 64, b""
      now = bytes(C48_LEN) if "c48_zero_data" in self.faults else self._c48_data()
      if 0 < len(data) < C48_LEN and "c48_short_rc14" not in self.faults:
        return 5, b""
      if data and bytes(data[:C48_LEN]) != now:
        return 14, now                         # warning: status bytes mismatch
      if data:
        for m in (PRIMARY, SECONDARY) if "c48_confirm_clears_both" in self.faults else (master,):
          self.confirmed[m] = self._c48_data()
      return 0, now
    if cmd == 6:
      if self.write_protect and "wp_not_enforced" not in self.faults:
        return 7, b""
      if len(data) < 1:
        return 5, b""
      mode = data[1] if len(data) >= 2 else (1 if data[0] == 0 else 0)
      if data[0] > 63:
        return 2, b""
      if mode > 1:
        return 12, b""
      self._apply(lambda: r.update(poll=data[0], loop=mode))
      return 0, bytes([data[0], mode])
    if cmd == 7:
      return 0, bytes([r["poll"], r["loop"]])
    if cmd in (11, 21):
      want = r["tag"] if cmd == 11 else r["long_tag"]
      if len(data) < len(want) or bytes(data[:len(want)]) != want:
        return None
      return 0, self._c0_data()
    if cmd == 12:
      return 0, r["msg"]
    if cmd == 13:
      return 0, r["tag"] + r["desc"] + r["date"]
    if cmd == 16:
      return 0, r["fan"]
    if cmd == 17:
      return self._write(data, 24, lambda d: r.__setitem__("msg", bytes(d)))
    if cmd == 18:
      def apply18(d):
        r["tag"], r["desc"], r["date"] = bytes(d[:6]), bytes(d[6:18]), bytes(d[18:21])
      return self._write(data, 21, apply18)
    if cmd == 19:
      return self._write(data, 3, lambda d: r.__setitem__("fan", bytes(d)))
    if cmd == 20:
      return 0, r["long_tag"]
    if cmd == 22:
      return self._write(data, 32, lambda d: r.__setitem__("long_tag", bytes(d)))
    if cmd == 38:
      ccc = bytes([r["ccc"] >> 8, r["ccc"] & 0xFF])
      if len(data) == 1 and "c38_short_accepted" not in self.faults:
        return 5, b""
      if len(data) >= 2 and "c38_no_counter_check" not in self.faults:
        if ((data[0] << 8) | data[1]) != r["ccc"]:
          return 9, ccc if "c38_rc9_with_counter" in self.faults else b""
      if r["ccflag"] & (PRIMARY if master == PRIMARY else SECONDARY):
        if "c38_clears_both" in self.faults:
          r["ccflag"] = 0
        else:
          r["ccflag"] &= ~master
        self._save()
      return 0, ccc
    if cmd == 42:
      return 0, b""
    return self._common_practice(cmd, data)

  def _common_practice(self, cmd, data):
    r = self.ram
    if cmd == 33:
      if not data and "c33_no_rc5" not in self.faults:
        return 5, b""
      codes = list(data[:4])
      if (251 in codes or 255 in codes) and "c33_ff_accepted" not in self.faults:
        return 2, b""
      if "c33_always_4_slots" in self.faults:
        codes = (codes + [0xCC] * 4)[:4]       # stale bytes, like the old firmware
      out = b""
      for code in codes:
        dv = _dv(code)
        out += bytes([code]) + (bytes([dv[0]]) + _f(dv[1]) if dv else bytes([250]) + NAN)
      return 0, out
    if cmd == 41:
      return 0, b""
    if cmd == 44:
      if not data:
        return 5, b""
      if self.write_protect:
        return 7, b""
      if data[0] != PV_UNITS and "c44_any_unit" not in self.faults:
        return 2, b""
      return 0, bytes([data[0]])
    if cmd == 49:
      if len(data) < 3 and "c49_no_rc5" not in self.faults:
        return 5, b""
      return self._write((list(data) + [0xEE] * 3)[:3], 3, lambda d: r.__setitem__("tsn", bytes(d)))
    if cmd == 50:
      return 0, bytes(4) if "c50_unmapped" in self.faults else bytes([0, 1, 2, 3])
    if cmd == 54:
      if not data:
        return 5, b""
      code = data[0]
      num = code - 246 if 246 <= code <= 249 else code
      if num not in ACQ_PERIOD:
        return 2, b""
      unit = DEV_VARS[num][0]
      tsn = r["tsn"] if num == 0 else bytes(3)
      out = bytes([code]) + tsn + bytes([unit]) + NAN + NAN + _f(0.0) + NAN + bytes([CLASS[num], 250])
      if "c54_short" in self.faults:
        return 0, out
      return 0, out + ACQ_PERIOD[num].to_bytes(4, "big") + bytes([0])
    if cmd == 59:
      if not data:
        return 5, b""
      if data[0] > 20 and "c59_any_number" not in self.faults:
        return 3, b""
      if data[0] < 5 and "c59_any_number" not in self.faults:
        return 4, b""
      return self._write(data, 1, lambda d: r.__setitem__("pre", d[0]))
    if cmd in CP_NOT_IMPLEMENTED and "c40_accepted" in self.faults:
      return 0, bytes(data)
    return 64, b""
