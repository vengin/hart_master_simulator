# Each scenario is a list of steps executed sequentially by ScenarioRunner.
# Step dict keys:
#   label      str   – shown in log
#   cmd        int   – HART command number
#   data       bytes – command data payload
#   use_long   bool  – use long (unique-ID) address frame
#   preambles  int|None – override preamble count for this step
#                            (omitted = "Preambles" value from the GUI)
#   master     str|None – "primary" | "secondary" (address byte bit 7)
#   delay_pre  float – sleep BEFORE sending (seconds)
#   delay_post float – sleep AFTER response received (seconds)
#   note       str   – diagnostic hint shown in log before step
#
# Optional keys (described above STEP_EXPECT_KEYS in hart_master_simulator.py):
#   checks:   expect_rc, reject_rc, expect_status_set, expect_status_clear,
#             expect_payload, expect_payload_one_of, payload_slice, expect_u16,
#             check, expect_no_response, expect_comm_error, expect_preambles
#   saving:   save_as, save_status_as
#   request:  data_from, data_u16, broadcast, delimiter, expansion, frame,
#             timeout, retries, retry_delay, _addr, _corrupt_cs
#   operator: manual, restore (still runs after ABORT / operator Cancel, see
#             RESTORE_FROM). A scenario with "manual_only" needs an operator and
#             is skipped by RUN ALL.

import functools
import math
import operator
import struct

from lib.hart_codec import encode_packed_ascii, encode_date, encode_latin1

# Device Status bits (Field Device Status byte)
ST_CONFIG_CHANGED = 0x40
ST_COLD_START     = 0x20
ST_MORE_STATUS    = 0x10
ST_LOOP_FIXED     = 0x08

# Communication status of a response to a request with a bad check byte:
# communication error + longitudinal parity error
COMM_BAD_CHECK_BYTE = 0x88

# C0 response data: bytes 14-15 = Configuration Change Counter
CCC_OFFSET = 14

# Test values written by the configuration / NV scenarios (originals are read
# first and restored at the end of each scenario)
NV_TAG       = encode_packed_ascii("NVTEST01", 6)
NV_DESC      = encode_packed_ascii("NV PERSIST TEST", 12)
NV_DATE      = encode_date(13, 11, 2026)
NV_C18       = NV_TAG + NV_DESC + NV_DATE
NV_MSG       = encode_packed_ascii("HART NV PERSISTENCE TEST MESSAGE", 24)
NV_FAN       = bytes([0x12, 0x34, 0x56])
NV_LONG_TAG  = encode_latin1("Ectron NV persistence test tag", 32)
WRONG_TAG    = encode_packed_ascii("NOSUCHTG", 6)

# Time for the device to store a change in EEPROM (HART NV writer: <= 1 byte per
# main-loop pass, up to 5 ms each).
NV_SAVE_WAIT_S = 1.5

# Wait for an answer that must not come: a slave starts to answer within 256 ms
# (slave time-out), so there is no need for the full timeout of the GUI.
SILENCE_S = 0.6


def _s(label, cmd, data=b"", **kw):
  """Step with HART 7 defaults: long frame, primary master, GUI preamble count."""
  step = {"label": label, "cmd": cmd, "data": data, "use_long": True,
          "master": "primary", "delay_pre": 0.3, "delay_post": 0.3}
  step.update(kw)
  return step


# What a scenario overwrites must have been read before. If the answer to that read was
# lost, _other() and _if_known() raise KeyError: the step fails and sends nothing, and
# the device keeps its value.

def _other(name, value):
  """Request data that is certainly a change: `value`, or a variant of it if the
  device already holds it (saved as `name`), e.g. after a run that was cut off
  before its restore steps. Only a real change raises the counter (UAL038A)."""
  def ref(saved):
    return value if saved[name][:len(value)] != value else bytes([value[0] ^ 1]) + value[1:]
  return ref


def _if_known(own, value):
  """Request data `value`, sent only if the device's own value is known: `own` is the name
  of the saved answer, or a ref that raises KeyError if the value is not in it."""
  def ref(saved):
    own(saved) if callable(own) else saved[own]
    return value
  return ref


def _own_preambles(name):
  """Number of response preambles in the Cmd0 answer saved as `name` (byte 12). Not known if
  the device does not tell it (HART 5) or if Cmd59 could not set it again (valid: 5-20)."""
  def ref(saved):
    own = saved[name][12:13]
    if not own or not 5 <= own[0] <= 20:
      raise KeyError("response preambles, Cmd0 byte 12")
    return own
  return ref


def _short(ref, n):
  """The first `n` bytes of the write `ref`, each of them altered: if a device stores them
  although the request is too short, it no longer holds what was written before."""
  return lambda saved: bytes(b ^ 1 for b in ref(saved)[:n])


# Test values of scenarios 11, 12 and 18; the originals are saved as "orig<Cmd>"
W_MSG      = _other("orig12", NV_MSG)
W_C18      = _other("orig13", NV_C18)
W_FAN      = _other("orig16", NV_FAN)
W_LONG_TAG = _other("orig20", NV_LONG_TAG)


# For the prompts of the scenarios that have something to restore
BEFORE_CANCEL = "Do this before Cancel as well, so that the original values can be restored."


def _discover(note="Short-frame Cmd0 at the configured polling address: learns the long address."):
  return {"label": "Cmd0 short addr - discover device", "cmd": 0, "data": b"",
          "use_long": False, "master": "primary",
          "delay_pre": 0.5, "delay_post": 0.3, "expect_rc": 0, "note": note}


def _cycle_power(note=""):
  """Operator step: CyclePower (HCF_TEST-003 rev 5.1 / HCF_TEST-004 rev 7.0
  Annex A.1). The test specifications replaced every Device Reset (Cmd42)
  with a power cycle, so the scenarios do not send Cmd42."""
  text = ("Remove power from the device for at least 5 seconds, restore power and "
          "wait until it has booted (about 3 s).")
  return {"label": "Operator: power-cycle the device (CyclePower)",
          "manual": text + (" " + note if note else ""), "delay_post": 1.0}


def _after_reset(label, master="primary", **kw):
  """First Cmd0 after a power cycle: retried until the device
  has booted; Cold Start must be set for this master (proves the reset)."""
  kw.setdefault("expect_status_set", 0)
  kw["expect_status_set"] |= ST_COLD_START
  return _s(label, 0, master=master, expect_rc=0, retries=20, retry_delay=0.5, **kw)


# ---------------------------------------------------------------------------
# Scenario 17: Universal Command Conformance (HART Test System, UAL tests)
# ---------------------------------------------------------------------------
# Test values - edit here if you want different write patterns.
UAL_C18      = (encode_packed_ascii("UALTAG01", 6) + encode_packed_ascii("UAL CONFORMANCE", 12)
                + encode_date(6, 11, 2026))
UAL_MSG      = encode_packed_ascii("UAL CONFORMANCE TEST MESSAGE", 24)
UAL_FAN      = bytes([0x01, 0x23, 0x45])
UAL_LONG_TAG = encode_latin1("UAL-CONFORMANCE-LONG-TAG-0001", 32)
WRONG_LONG_TAG = encode_latin1("NO SUCH LONG TAG", 32)
UAL_POLL_ADDRESSES = (0, 1, 15, 16, 62, 63)       # the limits of HART 5, 6 and 7

UNITS_PERCENT, UNITS_MA = 57, 39                   # Common Table 2
CMD9_RC = [0, 14]                                  # 14 = warning, all data returned
MA_TOL = 0.02 * 16.0                               # 2 % of 4-20 mA
TICKS_PER_S = 32000                                # Cmd9 time stamp: 1/32 ms
TICKS_PER_DAY = 24 * 3600 * TICKS_PER_S


def _payload(parsed):
  return parsed.get("payload", b"")


def _f32(data, offset):
  return struct.unpack(">f", data[offset:offset + 4])[0]


def _near(a, b, tol):
  """Two live values agree; NaN (not available) only with NaN."""
  return abs(a - b) <= tol or (math.isnan(a) and math.isnan(b))


def _pv_tol(saved):
  """The PV may move between two commands: 2 % of its range (Cmd15)."""
  span = abs(_f32(saved["c15"], 3) - _f32(saved["c15"], 7))
  return 0.02 * span if 0 < span < math.inf else 0.5


def _protected(saved):
  """Write protect is on: Cmd15 (saved as "c15") data byte 15 = 1. Common Table 7:
  0 = No, 1 = Yes, 250 = Not Used, 251 = None (device has no write protection)."""
  return saved["c15"][15] == 1


def _wp_expect(rc=0, show_info=False):
  """expect_rc of a write request: `rc`, but RC 7 from a write-protected device.
  A request that is wrong as well (rc != 0) may be refused for either reason."""
  def fn(saved):
    if _protected(saved):
      return [7, rc] if rc else [7], ""
    info = ("Write protect is OFF (code %d) - writes succeeded; RC 7 behaviour NOT tested. "
            "Enable write protect and rerun." % saved["c15"][15])
    return [rc], info if show_info else ""
  return fn


def _wp_echo(ref):
  """Expected response data of a write: the written data (a ref); nothing from a
  write-protected device, because an error response carries no data."""
  def fn(saved):
    if _protected(saved):
      return b""
    return saved[ref] if isinstance(ref, str) else ref if isinstance(ref, bytes) else ref(saved)
  return fn


def _wp_stored(key, new):
  """What the device holds after a write of `new` (a ref); the original, saved as
  `key`, if it is write-protected."""
  return lambda saved: saved[key] if _protected(saved) else _wp_echo(new)(saved)


def _all(*fns):
  """Combine content checks: first failure wins, infos are concatenated."""
  def fn(parsed, saved):
    infos = []
    for f in fns:
      ok, msg = f(parsed, saved)
      if not ok:
        return False, msg
      if msg:
        infos.append(msg)
    return True, " ".join(infos)
  return fn


def _chk_len(*lengths):
  def fn(parsed, saved):
    n = len(_payload(parsed))
    return n in lengths, "" if n in lengths else f"{n} data bytes, expected {' or '.join(map(str, lengths))}"
  return fn


def _chk_cmd0_len(parsed, saved):
  """Cmd0-format response (Cmd0/11/21): HART 7 needs 22 data bytes, HART 6 needs 17."""
  p = _payload(parsed)
  if not p or p[0] != 0xFE:
    return True, ""                      # legacy HART 5 format, not checked here
  rev = p[4] if len(p) > 4 else 0
  need = 22 if rev >= 7 else 17
  if len(p) < need:
    miss = (" (manufacturer ID, private-label distributor code and device profile missing)"
            if rev >= 7 and len(p) >= 17 else "")
    return False, "HART %d identity response has %d data bytes, expected %d%s" % (rev, len(p), need, miss)
  return True, ""


def _chk_revision(parsed, saved):
  """Byte 4 of Cmd0 is the HART revision; it is reported as a remark as well."""
  revision = (_payload(parsed)[4:5] or b"\x00")[0]
  ok = revision in (6, 7)
  return ok, f"HART revision {revision}" + ("" if ok else ", expected 6 or 7")


def _chk_cmd0_fields(parsed, saved):
  """UAL014: every field of a HART 7 identity response has a valid value."""
  p = _payload(parsed)
  if len(p) < 22:
    return False, f"{len(p)} data bytes, expected 22"
  bad = [text for text, is_bad in (
    (f"expansion code {p[0]}, expected 254", p[0] != 254),
    (f"HART revision {p[4]}, expected 7", p[4] != 7),
    ("Expanded Device Type is 0", not any(p[1:3])),
    (f"minimum request preambles {p[3]}", not 2 <= p[3] <= 20),
    ("Device ID is 0 (program the serial number of the unit)", not any(p[9:12])),
    (f"response preambles {p[12]} (allowed: 5-20)", not 5 <= p[12] <= 20),
    ("Manufacturer ID is 0", not any(p[17:19])),
    ("Private Label Distributor is 0", not any(p[19:21])),
    ("Device Profile is 0", p[21] == 0),
  ) if is_bad]
  return not bad, "; ".join(bad)


def _identity(p):
  return p[:14] + p[17:]                 # skip config counter (14-15) + ext. status (16)


def _chk_same_id(key):
  """Identity data must equal the response saved under `key` (counter/ext status ignored)."""
  def fn(parsed, saved):
    ref, p = saved[key], _payload(parsed)
    if _identity(p) != _identity(ref):
      diff = [i for i in range(max(len(p), len(ref)))
              if i not in (14, 15, 16) and p[i:i + 1] != ref[i:i + 1]]
      return False, "Identity differs from the reference response at data byte(s) %s" % diff
    return True, ""
  return fn


def _chk_counter(key, changes):
  """Config Change Counter (Cmd0) = the one saved under `key` + `changes`; a
  write-protected device counts nothing."""
  def fn(parsed, saved):
    before, now = (int.from_bytes(p[CCC_OFFSET:CCC_OFFSET + 2], "big") for p in (saved[key], _payload(parsed)))
    want = (before + (0 if _protected(saved) else changes)) & 0xFFFF
    return now == want, "" if now == want else f"counter {now}, expected {want} (was {before})"
  return fn


def _chk_config_changed(parsed, saved):
  """Configuration Changed is set after the writes; a write-protected device made none."""
  if parsed["st2"] & ST_CONFIG_CHANGED or _protected(saved):
    return True, ""
  return False, "Configuration Changed is not set after the writes above"


def _chk_cmd3(parsed, saved):
  """UAL001: loop current of Cmd2, then 1-4 dynamic variables starting with the PV of Cmd1."""
  p, c1, c2 = _payload(parsed), saved["c1"], saved["c2"]
  if len(p) not in (9, 14, 19, 24):
    return False, f"{len(p)} data bytes, expected 4 + 5 per dynamic variable"
  if not _near(_f32(p, 0), _f32(c2, 0), MA_TOL):
    return False, f"loop current {_f32(p, 0):.3f} mA, Cmd2 {_f32(c2, 0):.3f} mA"
  if p[4] != c1[0]:
    return False, f"PV units {p[4]}, Cmd1 {c1[0]}"
  if not _near(_f32(p, 5), _f32(c1, 1), _pv_tol(saved)):
    return False, f"PV {_f32(p, 5):g}, Cmd1 {_f32(c1, 1):g}"
  return True, ""


def _chk_units_of_cmd1(offset):
  def fn(parsed, saved):
    units, pv = _payload(parsed)[offset], saved["c1"][0]
    return units == pv, "" if units == pv else f"units code {units} differs from the PV units code {pv} (Cmd1)"
  return fn


def _chk_wp_code(parsed, saved):
  code = _payload(parsed)[15]
  ok = code in (0, 1, 250, 251)
  return ok, "" if ok else f"write-protect code {code} is not in Common Table 7 (0, 1, 250, 251)"


def _chk_cmd9(codes):
  """Cmd9: ext. device status (1) + 8 bytes/slot (code, class, units, value, status) [+ 4-byte timestamp]."""
  n = len(codes)
  def fn(parsed, saved):
    p = _payload(parsed)
    base = 1 + 8 * n
    if len(p) not in (base, base + 4):
      return False, ("Cmd9 for %d variable(s) returned %d data bytes, expected %d (or %d with timestamp): "
                     "ext. device status + 8 bytes per slot (code, classification, units, value, status)"
                     % (n, len(p), base, base + 4))
    for i, c in enumerate(codes):
      got = p[1 + 8 * i]
      if got != c:
        return False, "Slot %d: device variable code %d, requested %d" % (i, got, c)
    return True, ""
  return fn


def _chk_cmd9_status(parsed, saved):
  """The status (last byte of each slot) says more than 0x00 for at least one variable."""
  ok = any(_payload(parsed)[8:-4:8])
  return ok, "" if ok else "the status of every device variable is 0x00"


def _chk_cmd9_values(parsed, saved):
  """UAL011B: codes 244 / 245 = percent of range / loop current of Cmd2, 246-249 =
  the dynamic variables of Cmd3. The request must be 244-249 in this order."""
  p, c2, c3 = _payload(parsed), saved["c2"], saved["c3"]
  want = [("percent of range", UNITS_PERCENT, _f32(c2, 4), 2.0), ("loop current", UNITS_MA, _f32(c2, 0), MA_TOL)]
  for i, name in enumerate(("PV", "SV", "TV", "QV")[:(len(c3) - 4) // 5]):
    value = _f32(c3, 5 + 5 * i)
    want.append((name, c3[4 + 5 * i], value, _pv_tol(saved) if i == 0 else 0.02 * abs(value) + 0.5))
  for i, (name, units, value, tol) in enumerate(want):
    slot = p[1 + 8 * i:9 + 8 * i]
    if slot[2] != units or not _near(_f32(slot, 3), value, tol):
      return False, (f"{name}: {_f32(slot, 3):g} units {slot[2]}, "
                     f"{'Cmd2' if i < 2 else 'Cmd3'} {value:g} units {units}")
  return True, ""


def _chk_time_stamp(parsed, saved):
  """UAL011C: the time stamp (last 4 data bytes, 1/32 ms since midnight) runs."""
  now, before = (int.from_bytes(p[-4:], "big") for p in (_payload(parsed), saved["t1"]))
  passed = (now - before) % TICKS_PER_DAY / TICKS_PER_S
  if passed == 0:
    return False, "the time stamp has not advanced since the previous response"
  if passed > 60:
    return False, f"the time stamp advanced by {passed:.0f} s between two responses"
  return True, ""


def _chk_cmd8(parsed, saved):
  """Cmd8: four classification codes; valid = 0, 64..127 (Common Table 21 area) or 250 (not used)."""
  p = _payload(parsed)
  if len(p) < 4:
    return False, "Cmd8 returned %d data bytes, expected 4" % len(p)
  bad = [c for c in p[:4] if not (c == 0 or 64 <= c <= 127 or c == 250)]
  if bad:
    return False, "Classification code(s) %s are not valid Device Variable Classification codes" % bad
  return True, ""


def _chk_cmd48(parsed, saved):
  """UAL048A: 9-25 data bytes, Device Operating Mode (byte 7) is reserved."""
  p = _payload(parsed)
  if not 9 <= len(p) <= 25:
    return False, f"{len(p)} data bytes, expected 9-25"
  if p[7] != 0:
    return False, f"Device Operating Mode {p[7]}, expected 0 (reserved)"
  if parsed["st2"] & ST_MORE_STATUS and not any(p):
    return True, "More Status Available is set but no Cmd48 bit: a condition has cleared since it was confirmed"
  return True, ""


def _write_test(step, uid, rd, wr, what, key, value):
  """What the tester checks for every write command: echo, one byte missing (RC 5) and
  one byte too many (accepted), neither changing anything. key: name of the saved original."""
  new = _other(key, value)
  stored = _wp_stored(key, new)
  return [
    step(f"[{uid}] Cmd{wr} - write {what}", wr, data_from=new, expect_rc=_wp_expect(),
         expect_payload=_wp_echo(new)),
    step(f"[{uid}] Cmd{wr} - one byte missing", wr, data_from=_short(new, -1),
         expect_rc=_wp_expect(5), expect_payload=b"", note="RC 5, no data, nothing written."),
    step(f"[{uid}] Cmd{rd} - read back", rd, expect_rc=0, expect_payload=stored,
         note="The first write is stored, the short one is not."),
    step(f"[{uid}] Cmd{wr} - one extra byte is accepted", wr, data_from=lambda saved: new(saved) + b"\x00",
         expect_rc=_wp_expect(), expect_payload=_wp_echo(new),
         note="Masters of a later revision may send more bytes; the device ignores them."),
    step(f"[{uid}] Cmd{rd} - unchanged", rd, expect_rc=0, expect_payload=stored),
  ]


def _ual_steps():
  step = functools.partial(_s, delay_pre=0.2, delay_post=0.1)
  same_id = _all(_chk_cmd0_len, _chk_same_id("c0"))
  S = [
    dict(_discover("Learns the long address used below. The address in the GUI must be the device's own."),
         save_as="c0"),
    step("[Setup] Cmd15 - write-protect code, PV range", 15, check=_chk_len(17, 18), save_as="c15"),
    step("[Setup] Cmd7 - original polling address", 7, expect_rc=0, save_as="poll"),
    step("[Setup] Cmd12 - original message", 12, expect_rc=0, save_as="msg"),
    step("[Setup] Cmd13 - original tag/descriptor/date", 13, expect_rc=0, save_as="tag"),
    step("[Setup] Cmd16 - original final assembly no.", 16, expect_rc=0, save_as="asm"),
    step("[Setup] Cmd20 - original long tag", 20, expect_rc=0, save_as="ltag"),
  ]

  # ---- 3.1 UAL000: every universal command is implemented. Valid requests; the
  # write commands send the stored values back, so nothing changes. ----
  for cmd, data in [(0, b""), (1, b""), (2, b""), (3, b""), (6, "poll"), (7, b""), (8, b""),
                    (9, bytes([0, 1, 2, 3])), (11, ("tag", 0, 6)), (12, b""), (13, b""), (14, b""),
                    (15, b""), (16, b""), (17, "msg"), (18, "tag"), (19, "asm"), (20, b""),
                    (21, "ltag"), (22, "ltag"), (38, b""), (48, b"")]:
    S.append(step(f"[3.1 UAL000] Cmd{cmd}", cmd, data_from=data, reject_rc=[64],
                  note="Must be implemented (not RC 64). Response codes are checked in the tests below."))

  # ---- 3.2 UAL001: process values agree ----
  S += [
    step("[3.2 UAL001] Cmd1 - PV", 1, check=_chk_len(5), save_as="c1"),
    step("[3.2 UAL001] Cmd2 - loop current, percent of range", 2, check=_chk_len(8), save_as="c2"),
    step("[3.2 UAL001] Cmd3 - agrees with Cmd1 and Cmd2", 3, check=_chk_cmd3,
         note="Same PV units, PV and loop current within 2 % of the range."),
    step("[3.2 UAL001] Cmd14 - units agree with Cmd1", 14, check=_all(_chk_len(16), _chk_units_of_cmd1(3))),
  ]

  # ---- 3.3 UAL003: polling address ----
  poll = functools.partial(_if_known, "poll")
  for n in UAL_POLL_ADDRESSES:
    loop = bytes([n, 1])
    S += [
      step(f"[3.3 UAL003A] Cmd6 - polling address {n}", 6, data_from=poll(loop), expect_rc=_wp_expect(),
           expect_payload=_wp_echo(loop)),
      step(f"[3.3 UAL003A] Cmd7 - polling address {n}", 7, expect_rc=0, expect_payload=_wp_stored("poll", loop)),
    ]
    if n != 63:                          # the BUOS does not answer 63 on a short frame
      S.append(step(f"[3.3 UAL003A] Cmd0 short addr {n}", 0, use_long=False, _addr=n, expect_rc=0,
                    note="The device answers at its new polling address."))
  S += [
    step("[3.3 UAL003B] Cmd6 - polling address 64 is invalid", 6, data_from=poll(bytes([64, 1])),
         expect_rc=_wp_expect(2), expect_payload=b""),
    step("[3.3 UAL003B] Cmd6 - no request data", 6, data_from=poll(b""), expect_rc=_wp_expect(5),
         expect_payload=b""),
    step("[3.3 UAL003B] Cmd6 - loop current mode 2 is invalid", 6, data_from=poll(bytes([1, 2])),
         expect_rc=_wp_expect(12), expect_payload=b""),
    step("[3.3 UAL003B] Cmd7 - unchanged", 7, expect_rc=0, expect_payload=_wp_stored("poll", loop)),
    step("[3.3 UAL003B] Cmd6 - original address, one extra byte is accepted", 6,
         data_from=lambda saved: saved["poll"] + b"\x00", expect_rc=_wp_expect(), expect_payload=_wp_echo("poll")),
    step("[3.3 UAL003B] Cmd0 short addr - answers at the original address", 0, use_long=False, expect_rc=0),
  ]

  # ---- 3.4 UAL004: Cmd11 ----
  S += [
    step("[3.4 UAL004] Cmd11 - matching tag", 11, data_from=("tag", 0, 6), check=same_id,
         note="Same identity data as Cmd0."),
    step("[3.4 UAL004] Cmd11 - wrong tag (expect NO response)", 11, WRONG_TAG, expect_no_response=True,
         timeout=SILENCE_S),
  ]

  # ---- 3.5-3.8: write commands and their read commands ----
  # The counter is checked before the message is sent again with an extra byte: whether an
  # unchanged value may count is UAL038A's question (scenario 22)
  message = _write_test(step, "3.5 UAL005", 12, 17, "message", "msg", UAL_MSG)
  S.append(step("[3.5 UAL005] Cmd0 - counter before", 0, expect_rc=0, save_as="c0_msg"))
  S += message[:3]
  S.append(step("[3.5 UAL005] Cmd0 - one configuration change counted", 0, check=_chk_counter("c0_msg", 1),
                note="The write counts, the short request does not."))
  S += message[3:]
  S += _write_test(step, "3.6 UAL006", 13, 18, "tag/descriptor/date", "tag", UAL_C18)
  S += [
    step("[3.7 UAL007] Cmd14 - transducer information", 14, check=_chk_len(16)),
    step("[3.7 UAL007] Cmd15 - output information", 15,
         check=_all(_chk_len(17, 18), _chk_units_of_cmd1(2), _chk_wp_code),
         note="Range units as Cmd1 and Cmd14, valid write-protect code."),
  ]
  S += _write_test(step, "3.8 UAL008", 16, 19, "final assembly no.", "asm", UAL_FAN)

  # ---- 3.9 UAL009: write protect ----
  for cmd, key in ((6, "poll"), (17, "msg"), (18, "tag"), (19, "asm"), (22, "ltag")):
    S.append(step(f"[3.9 UAL009] Cmd{cmd} write attempt", cmd, data_from=key,
                  expect_rc=_wp_expect(show_info=cmd == 6), expect_payload=_wp_echo(key),
                  note="Original value. RC 7 and no data if write-protected (Cmd15 byte 15 = 1)."))

  # ---- 3.10 UAL010: Cold Start (set after power-up: scenarios 15 and 23) ----
  S += [
    step("[3.10 UAL010] Cmd0 primary - Cold Start clear", 0, expect_rc=0, expect_status_clear=ST_COLD_START,
         note="This master has been answered many times."),
    step("[3.10 UAL010] Cmd0 secondary - may still be set", 0, master="secondary", expect_rc=0),
    step("[3.10 UAL010] Cmd0 secondary - Cold Start clear", 0, master="secondary", expect_rc=0,
         expect_status_clear=ST_COLD_START),
  ]

  # ---- 3.11 UAL011: Cmd9 ----
  # RC 14 = warning "Dynamic Variables Returned for Device Variables": the full
  # response is still returned (device maps codes 0-3 to PV..QV)
  for what, codes in (("codes 0..3", [0, 1, 2, 3]), ("codes 246..249 (PV..QV)", [246, 247, 248, 249]),
                      ("one code", [0])):
    S.append(step(f"[3.11 UAL011A] Cmd9 - {what}", 9, bytes(codes), expect_rc=CMD9_RC, check=_chk_cmd9(codes)))
  dynamic = [244, 245, 246, 247, 248, 249]
  S += [
    step("[3.11 UAL011B] Cmd2 - loop current, percent of range", 2, check=_chk_len(8), save_as="c2"),
    step("[3.11 UAL011B] Cmd3 - dynamic variables", 3, check=_chk_len(9, 14, 19, 24), save_as="c3"),
    step("[3.11 UAL011B] Cmd9 - agrees with Cmd2 and Cmd3", 9, bytes(dynamic), expect_rc=CMD9_RC,
         check=_all(_chk_cmd9(dynamic), _chk_cmd9_values), note="Codes 244-249: %, mA, PV, SV, TV, QV."),
    step("[3.11 UAL011C] Cmd9 - time stamp", 9, b"\x00", expect_rc=CMD9_RC, check=_chk_len(13), save_as="t1"),
    step("[3.11 UAL011C] Cmd9 - time stamp has advanced", 9, b"\x00", expect_rc=CMD9_RC,
         check=_all(_chk_len(13), _chk_time_stamp)),
  ]

  # ---- 3.12 - 3.15 ----
  S.append(step("[3.12 UAL012] Cmd8 - dynamic variable classification", 8, check=_chk_cmd8))
  S += _write_test(step, "3.13 UAL013A", 20, 22, "long tag", "ltag", UAL_LONG_TAG)
  S += [
    step("[3.14 UAL014] Cmd0 short", 0, use_long=False, check=_all(_chk_cmd0_fields, same_id)),
    step("[3.14 UAL014] Cmd0 long", 0, check=_all(_chk_cmd0_fields, same_id),
         note="Every field valid. Device ID 0: the unit has no serial number programmed."),
    step("[3.14 UAL014] Cmd0 secondary master", 0, master="secondary", check=same_id),
    step("[3.15 UAL015] Cmd20 - current long tag", 20, expect_rc=0, save_as="ltag_now"),
    step("[3.15 UAL015] Cmd21 - matching long tag", 21, data_from="ltag_now", check=same_id,
         note="Same identity data as Cmd0."),
    step("[3.15 UAL015] Cmd21 - wrong long tag (expect NO response)", 21, WRONG_LONG_TAG,
         expect_no_response=True, timeout=SILENCE_S),
  ]

  # ---- 3.16 UAL038: Configuration Changed (details: scenarios 12 and 22) ----
  counter = {"offset": CCC_OFFSET, "ref": "c0_cfg", "delta": 0}
  S += [
    step("[3.16 UAL038] Cmd0 primary - Configuration Changed set", 0, check=_chk_config_changed,
         save_as="c0_cfg"),
    step("[3.16 UAL038] Cmd38 primary", 38, expect_rc=0, expect_status_clear=ST_CONFIG_CHANGED,
         expect_payload=("c0_cfg", CCC_OFFSET, CCC_OFFSET + 2)),
    step("[3.16 UAL038] Cmd0 primary - clear, counter unchanged", 0, expect_rc=0,
         expect_status_clear=ST_CONFIG_CHANGED, expect_u16=counter),
    step("[3.16 UAL038] Cmd0 secondary - still set", 0, master="secondary", check=_chk_config_changed),
    step("[3.16 UAL038] Cmd38 secondary", 38, master="secondary", expect_rc=0,
         expect_status_clear=ST_CONFIG_CHANGED),
    step("[3.16 UAL038] Cmd0 secondary - clear", 0, master="secondary", expect_rc=0,
         expect_status_clear=ST_CONFIG_CHANGED),
  ]

  # ---- 3.17 UAL048A: ten equal Cmd48 responses ----
  S.append(step("[3.17 UAL048A] Cmd48 - 1 of 10", 48, check=_chk_cmd48, save_as="c48"))
  S += [step(f"[3.17 UAL048A] Cmd48 - {i} of 10", 48, delay_pre=0.05, delay_post=0.0, expect_rc=0,
             expect_payload="c48", note="Same data as the first response.") for i in range(2, 11)]

  # ---- restore ----
  for cmd, key, what in ((6, "poll", "original polling address"), (17, "msg", "original message"),
                         (18, "tag", "original tag/descriptor/date"), (19, "asm", "original final assembly no."),
                         (22, "ltag", "original long tag")):
    S.append(step(f"[Restore] Cmd{cmd} - {what}", cmd, data_from=key, expect_rc=_wp_expect(),
                  expect_payload=_wp_echo(key)))
  S += [
    step("[Restore] Cmd38 primary - clear Configuration Changed", 38, expect_rc=0),
    step("[Restore] Cmd38 secondary - clear Configuration Changed", 38, master="secondary", expect_rc=0),
    step("[Restore] Cmd0 short addr - final check", 0, use_long=False, expect_rc=0, delay_post=NV_SAVE_WAIT_S),
  ]
  return S


# ---------------------------------------------------------------------------
# Helpers for scenario 20 (Common Practice commands)
# ---------------------------------------------------------------------------
CP_NAN = b"\x7f\xa0\x00\x00"
CP_TSN = bytes([0x12, 0x34, 0x56])

# Commands the BUOS does not implement (RC 64): the 4-20 mA output belongs to
# the overspeed monitor, the Dynamic Variable mapping is fixed, no burst mode.
# Request data is valid, so a device that implements them would answer RC 0.
CP_NOT_IMPLEMENTED = [
  (34, "Write PV Damping", bytes.fromhex("00000000")),
  (35, "Write PV Range Values", bytes([57]) + bytes.fromhex("42f00000 00000000")),
  (36, "Set PV Upper Range Value", b""),
  (37, "Set PV Lower Range Value", b""),
  (40, "Enter Fixed Current Mode 4 mA", bytes.fromhex("40800000")),
  (45, "Trim Loop Current Zero (after Cmd40 4 mA)", bytes.fromhex("40800000")),
  (40, "Enter Fixed Current Mode 20 mA", bytes.fromhex("41a00000")),
  (46, "Trim Loop Current Gain (after Cmd40 20 mA)", bytes.fromhex("41a00000")),
  (40, "Exit Fixed Current Mode", bytes.fromhex("00000000")),
  (43, "Set PV Zero", b""),
  (47, "Write PV Transfer Function (linear)", b"\x00"),
  (51, "Write Dynamic Variable Assignments", bytes([0, 1, 2, 3])),
  (108, "Write Burst Mode Command Number (Cmd1)", bytes([0, 1, 0])),
  (109, "Burst Mode Control (enable)", bytes([1, 0])),
]


def _cp_slots(codes):
  """Cmd33 check: exactly one 6-byte slot per requested code, codes echoed,
  units/value of unsupported codes = 250 / NaN."""
  def check(parsed, saved):
    p = parsed.get("payload", b"")
    if len(p) != 6 * len(codes):
      return False, f"{len(p)} data bytes, expected {6 * len(codes)} (Table 5)"
    for i, code in enumerate(codes):
      slot = p[6 * i:6 * i + 6]
      if slot[0] != code:
        return False, f"slot {i}: code {slot[0]}, expected {code}"
      if slot[1] == 250 and slot[2:6] != CP_NAN:
        return False, f"slot {i}: units 250 but value {slot[2:6].hex(' ')} (expected NaN)"
    return True, ""
  return check


def _cp_c54(code, tsn=None):
  """Cmd54 check: HART 7 layout (28 bytes), code echoed, units = Cmd33 units
  of the same variable, transducer S/N = `tsn` (saved values -> 3 bytes).
  Classification 0 (Not Yet Classified) is reported as info."""
  def check(parsed, saved):
    p = parsed.get("payload", b"")
    if len(p) != 28:
      return False, f"{len(p)} data bytes, expected 28 (Acquisition Period, Properties)"
    if p[0] != code:
      return False, f"code {p[0]}, expected {code}"
    c33 = saved.get("c33_all")
    if c33 and code <= 3 and p[4] != c33[6 * code + 1]:
      return False, f"units {p[4]} differ from Cmd33 units {c33[6 * code + 1]}"
    if tsn is not None and p[1:4] != tsn(saved):
      return False, f"transducer S/N {p[1:4].hex(' ')}, expected {tsn(saved).hex(' ')}"
    info = "" if p[21] else "classification 0 (Not Yet Classified)"
    return True, info
  return check


def _chk_status_kept(bit, name, key):
  """This device status bit is as in the response whose status was saved under `key`."""
  def fn(parsed, saved):
    before, now = ("set" if status & bit else "clear" for status in (saved[key][1], parsed["st2"]))
    return now == before, "" if now == before else f"{name} is {now}, was {before}"
  return fn


def _cp_steps():
  tsn = _other("orig14", CP_TSN)
  own_preambles = _own_preambles("c0_before")
  preambles = functools.partial(_if_known, own_preambles)
  steps = [
    _discover(),
    _s("[Setup] Cmd0 - counter, preambles", 0, expect_rc=0, save_as="c0_before"),
    _s("[Setup] Cmd14 - original PV transducer S/N", 14, expect_rc=0, save_as="orig14"),
    _s("[Setup] Cmd1 - PV units", 1, expect_rc=0, save_as="c1", save_status_as="st_before"),
    # ---- 7.1 Cmd33 ----
    _s("[33] Cmd33 - 4 Device Variables 0..3", 33, bytes([0, 1, 2, 3]),
       check=_cp_slots([0, 1, 2, 3]), save_as="c33_all"),
    _s("[33] Cmd33 - 1 slot -> 6 bytes", 33, bytes([0]), check=_cp_slots([0])),
    _s("[33] Cmd33 - 2 slots -> 12 bytes", 33, bytes([1, 2]), check=_cp_slots([1, 2])),
    _s("[33] Cmd33 - 3 slots -> 18 bytes", 33, bytes([3, 244, 245]), check=_cp_slots([3, 244, 245])),
    _s("[33] Cmd33 - PV..QV codes 246-249", 33, bytes([246, 247, 248, 249]),
       check=_cp_slots([246, 247, 248, 249])),
    _s("[33] Cmd33 - unsupported code -> units 250, NaN", 33, bytes([100]),
       expect_rc=0, expect_payload=bytes([100, 250]) + CP_NAN),
    _s("[33] Cmd33 - no request bytes -> RC 5", 33, b"", expect_rc=5),
    # ---- 7.16 Cmd50 ----
    _s("[50] Cmd50 - Dynamic Variable assignments", 50, expect_rc=0,
       expect_payload=bytes([0, 1, 2, 3]),
       note="BUOS: fixed mapping PV-QV = Device Variables 0-3."),
    # ---- 7.20 Cmd54 ----
    _s("[54] Cmd54 - Device Variable 0", 54, bytes([0]), check=_cp_c54(0, lambda saved: saved["orig14"][:3])),
    _s("[54] Cmd54 - Device Variable 1", 54, bytes([1]), check=_cp_c54(1)),
    _s("[54] Cmd54 - Device Variable 2", 54, bytes([2]), check=_cp_c54(2)),
    _s("[54] Cmd54 - Device Variable 3", 54, bytes([3]), check=_cp_c54(3)),
    _s("[54] Cmd54 - code 246 (PV)", 54, bytes([246]), check=_cp_c54(246)),
    _s("[54] Cmd54 - unsupported code -> RC 2", 54, bytes([100]), expect_rc=2),
    _s("[54] Cmd54 - no request bytes -> RC 5", 54, b"", expect_rc=5),
    # ---- 7.8 Cmd41 / 7.14 Cmd48 ----
    _s("[41] Cmd41 - Perform Self-Test", 41, expect_rc=[0, 32],
       note="Busy (RC 32) allowed while the self-test runs."),
    _s("[41] Cmd48 - self-test results", 48, expect_rc=0, delay_pre=1.0),
    # ---- 7.10 Cmd44 ----
    _s("[44] Cmd44 - current PV units accepted", 44, data_from=("c1", 0, 1), expect_rc=0,
       expect_payload=("c1", 0, 1)),
    _s("[44] Cmd44 - units 250 (Not Used) -> RC 2", 44, data_from=_if_known("c1", bytes([250])), expect_rc=2),
    _s("[44] Cmd44 - no request bytes -> RC 5", 44, b"", expect_rc=5),
    _s("[44] Cmd1 - PV units unchanged", 1, expect_rc=0, payload_slice=(0, 1),
       expect_payload=("c1", 0, 1)),
    # ---- 7.15 Cmd49 ----
    _s("[49] Cmd0 - counter before Cmd49", 0, expect_rc=0, save_as="c0_pre49"),
    _s("[49] Cmd49 - write test transducer S/N", 49, data_from=tsn, expect_rc=0, expect_payload=tsn),
    _s("[49] Cmd49 - 2 bytes -> RC 5", 49, data_from=_short(tsn, 2), expect_rc=5),
    _s("[49] Cmd0 - counter +1, Config Changed set", 0, expect_rc=0,
       expect_status_set=ST_CONFIG_CHANGED,
       expect_u16={"offset": CCC_OFFSET, "ref": "c0_pre49", "delta": 1}),
    _s("[49] Cmd14 - PV transducer S/N", 14, expect_rc=0, payload_slice=(0, 3),
       expect_payload=tsn, note="The first write is stored, the short one is not."),
    _s("[49] Cmd54 - transducer S/N of Device Variable 0", 54, bytes([0]), check=_cp_c54(0, tsn)),
    # ---- 7.23 Cmd59 ----
    _s("[59] Cmd59 - 21 preambles -> RC 3", 59, data_from=preambles(bytes([21])), expect_rc=3),
    _s("[59] Cmd59 - 4 preambles -> RC 4", 59, data_from=preambles(bytes([4])), expect_rc=4),
    _s("[59] Cmd59 - no request bytes -> RC 5", 59, data_from=preambles(b""), expect_rc=5),
    _s("[59] Cmd59 - 8 preambles", 59, data_from=preambles(bytes([8])), expect_rc=0, expect_payload=bytes([8])),
    _s("[59] Cmd0 - response preambles = 8", 0, expect_rc=0, payload_slice=(12, 13),
       expect_payload=bytes([8])),
  ]
  # ---- not implemented by the BUOS ----
  for cmd, name, data in CP_NOT_IMPLEMENTED:
    steps.append(_s(f"[NI] Cmd{cmd} - {name} -> RC 64", cmd, data, expect_rc=64,
                    note="BUOS: not implemented (the device would not apply it)."))
  steps += [
    _s("[NI] Cmd2 - device still answers, loop current not fixed", 2, expect_rc=0,
       check=_chk_status_kept(ST_LOOP_FIXED, "Loop Current Fixed", "st_before"),
       note="Loop Current Fixed as before (it is set if Cmd6 has turned loop current signaling off)."),
    # ---- restore ----
    _s("[Restore] Cmd49 - original transducer S/N", 49, data_from=("orig14", 0, 3),
       expect_rc=0, expect_payload=("orig14", 0, 3)),
    _s("[Restore] Cmd44 - original PV units", 44, data_from=("c1", 0, 1), expect_rc=0,
       expect_payload=("c1", 0, 1), note="Only a change if the device has accepted other units."),
    _s("[Restore] Cmd59 - original response preambles", 59, data_from=own_preambles,
       expect_rc=0, expect_payload=own_preambles),
    _s("[Restore] Cmd38 primary - clear Config Changed", 38, expect_rc=0),
    _s("[Restore] Cmd38 secondary - clear Config Changed", 38, master="secondary",
       expect_rc=0, delay_post=NV_SAVE_WAIT_S),
  ]
  return steps


# ---------------------------------------------------------------------------
# Scenario 21: data link layer (HART Test System, DLL tests)
# ---------------------------------------------------------------------------
STX, LONG_STX, LONG_BACK, LONG_ACK = 0x02, 0x82, 0x81, 0x86
FRAME_TYPES = {1: "BACK", 2: "STX", 6: "ACK"}      # delimiter bits 2-0
PRIMARY, BURST = 0x80, 0x40                        # bits 7 and 6 of the first address byte


def _xor(data):
  return functools.reduce(operator.xor, data)


# Addresses, from the identity of the device (Cmd0, "c0") and its polling address (Cmd7, "orig7")

def _own(saved, flags=PRIMARY):
  c0 = saved["c0"]
  return bytes([flags | c0[1] & 0x3F, c0[2]]) + c0[9:12]


def _neighbour(saved):
  """Long address of the same type of device with another serial number."""
  own = _own(saved)
  return own[:-1] + bytes([own[-1] ^ 1])


def _wrong_byte(i):
  """The device's long address with byte `i` one too high."""
  def ref(saved):
    own = bytearray(_own(saved))
    own[i] = own[i] + 1 & 0xFF if i else PRIMARY | own[0] + 1 & 0x3F
    return bytes(own)
  return ref


def _polling(flags=PRIMARY, change=0):
  """The device's polling address; change=1: that of a neighbour."""
  return lambda saved: bytes([flags | saved["orig7"][0] ^ change])


def _frame(address, cmd, data=b"", delimiter=LONG_STX, preambles=5, lead=b"", byte_count=None):
  """A step's "frame": other bytes (`lead`) and preambles in front of a frame with a correct
  check byte. address, data: bytes or callable(saved); byte_count: instead of the true one."""
  def ref(saved):
    addr, payload = (x(saved) if callable(x) else x for x in (address, data))
    body = bytes([delimiter]) + addr + bytes([cmd, len(payload) if byte_count is None else byte_count]) + payload
    return lead + b"\xff" * preambles + body + bytes([_xor(body)])
  return ref


# A complete request to this device, to be hidden in the data of another frame
HIDDEN_REQUEST = _frame(_own, 0)


def _count_too_small(saved):
  """Cmd1 with 2 data bytes and byte count 1: the second one is where the device expects
  the check byte, and is never the right one."""
  head = bytes([LONG_STX]) + _own(saved) + b"\x01\x01\x00"
  return b"\xff" * 5 + head + bytes([_xor(head) ^ 0x55, 0x55])


def _chk_no_burst_bit(parsed, saved):
  return not parsed["is_burst"], "burst bit set in the answer" if parsed["is_burst"] else ""


def _chk_no_dribble(parsed, saved):
  extra = parsed["trailing"]
  return not extra, f"after the check byte: {extra.hex(' ')}" if extra else ""


def _dll_steps():
  step = functools.partial(_s, delay_pre=0.1, delay_post=0.0)
  silent = functools.partial(step, expect_no_response=True, timeout=SILENCE_S)
  answered = functools.partial(step, expect_rc=0)
  bad_check = functools.partial(step, _corrupt_cs=True, expect_comm_error=COMM_BAD_CHECK_BYTE)

  def still_answers(test):
    return answered(f"[{test}] Cmd1 - answered again", 1,
                    note="What had to be ignored must not disturb the next request.")

  def each_followed(test, steps):
    """The tester sends a normal Cmd1 after each of these frames."""
    return [st for ignored in steps for st in (ignored, still_answers(test))]

  S = [
    dict(_discover(), save_as="c0"),
    answered("[Setup] Cmd7 - polling address", 7, save_as="orig7"),
    answered("[Setup] Cmd12 - original message", 12, save_as="orig12"),
    answered("[Setup] Cmd13 - own tag", 13, save_as="orig13"),
  ]

  # ---- DLL001: preambles ----
  for n in (5, 29):
    S += [answered(f"[DLL001A] Cmd0 short, {n} preambles - answered", 0, use_long=False, preambles=n),
          answered(f"[DLL001A] Cmd1 long, {n} preambles - answered", 1, preambles=n)]
  S += each_followed("DLL001C", [
    silent(f"[DLL001C] {n} preamble{'s'[n:]} after {lead} - silent", 1,
           frame=_frame(_own, 1, preambles=n, lead=bytes.fromhex(lead)),
           note="A frame starts with at least 2 preambles.")
    for lead in ("F0 3F CF", "F0 3F 30") for n in (0, 1)])
  S += each_followed("DLL001D", [
    silent(f"[DLL001D] {n} preambles, then {bad} - silent", 1,
           frame=_frame(_own, 1, preambles=0, lead=b"\xff" * n + bytes.fromhex(bad)),
           note="After a damaged byte the preambles are counted from the beginning.")
    for n in (3, 4) for bad in ("07", "07 FF", "87", "87 FF")])
  damaged = b"\xff\xff\xff\x07"
  S += [
    answered("[DLL001E] Cmd0 short, 07 and 2 preambles - answered", 0, use_long=False,
             frame=_frame(_polling(), 0, delimiter=STX, preambles=2, lead=damaged),
             note="2 good preambles after the damaged byte are enough."),
    answered("[DLL001E] Cmd1 long, secondary master, 07 and 2 preambles - answered", 1, master="secondary",
             frame=_frame(functools.partial(_own, flags=0), 1, preambles=2, lead=damaged)),
  ]
  S += each_followed("DLL001F", [
    silent(f"[DLL001F] five bytes {value:02X} instead of preambles - silent", 1,
           frame=_frame(_own, 1, preambles=0, lead=bytes([value] * 5)), note="Only 0xFF is a preamble.")
    for value in (0x00, 0xFE, 0xFD, 0xFB, 0xF7, 0xEF, 0xDF, 0xBF, 0x7F)])

  # ---- DLL002: frame type (bits 2-0), physical layer type (4-3), expansion bytes (6-5) ----
  for is_long in (False, True):
    for n_exp in range(4):
      for phys in range(4):
        for ftype in range(8) if n_exp == 0 else [STX]:
          kw = {"use_long": is_long, "delimiter": is_long << 7 | phys << 3 | ftype}
          name = (f"[DLL002] delimiter 0x{kw['delimiter'] | n_exp << 5:02X} ({'long' if is_long else 'short'} "
                  f"{FRAME_TYPES.get(ftype, 'reserved type')}")
          if n_exp:
            S.append(silent(f"{name}, {n_exp} expansion byte{'s'[:n_exp - 1]}) - silent", 0,
                            expansion=bytes(n_exp), note="A request with expansion bytes is ignored.", **kw))
          elif ftype == STX:
            S.append(answered(name + ") - answered", 0,
                              note="A request is answered whatever the physical layer type (bits 4-3).", **kw))
          else:
            # frames of a slave carry a response code and a device status
            S.append(silent(name + ") - silent", 0, bytes(2) if ftype in FRAME_TYPES else b"",
                            note="Not a request: a field device answers only STX frames.", **kw))

  # ---- DLL003 ----
  for n in (1, 2, 3):
    S.append(silent(f"[DLL003] request hidden in a frame with {n} expansion byte{'s'[:n - 1]} - silent", 0,
                    frame=_frame(lambda saved, n=n: _neighbour(saved) + bytes(n), 0, HIDDEN_REQUEST, LONG_ACK | n << 5),
                    note="A frame of another device; its data looks like preambles and a request to this one. "
                         "The device must read the frame to its end and ignore all of it."))
  S.append(still_answers("DLL003"))

  # ---- DLL004 to DLL007: addresses ----
  S += each_followed("DLL004", [
    silent(f"[DLL004] Cmd{cmd} on the short address - silent", cmd, use_long=False, **kw,
           note="Cmd0 is the only command answered on a short (polling) address.")
    for cmd, kw in ((1, {}), (2, {}), (3, {}), (11, {"data_from": ("orig13", 0, 6)}), (20, {}), (109, {}),
                    (255, {}))])
  S += [answered(f"[DLL005] Cmd0 {'long' if is_long else 'short'}, {master} master - its master bit returned", 0,
                 use_long=is_long, master=master)
        for is_long in (False, True) for master in ("primary", "secondary")]
  burst_note = "A master never sets this bit; the device answers and does not return it."
  S += [
    answered("[DLL006] Cmd0 short with the burst bit - answered without it", 0, use_long=False, master="secondary",
             frame=_frame(_polling(BURST), 0, delimiter=STX), check=_chk_no_burst_bit, note=burst_note),
    answered("[DLL006] Cmd0 long with the burst bit - answered without it", 0,
             frame=_frame(functools.partial(_own, flags=PRIMARY | BURST), 0), check=_chk_no_burst_bit,
             note=burst_note),
  ]
  S += [silent(f"[DLL007] Cmd1, byte {i} of the long address wrong - silent", 1, frame=_frame(_wrong_byte(i), 1))
        for i in range(5)]
  S.append(still_answers("DLL007"))

  # ---- DLL009, DLL012, DLL014: byte count, check byte, more data than needed ----
  for n in (1, 10):
    S += [silent(f"[DLL009] byte count {n} too high - silent", 1, frame=_frame(_own, 1, byte_count=n),
                 note="The rest never comes: the device drops the frame after the gap."),
          still_answers("DLL009")]
  S += [
    step("[DLL009] byte count 1 too low - bad check byte", 1, frame=_count_too_small,
         expect_comm_error=COMM_BAD_CHECK_BYTE, note="A data byte is in the place of the check byte: status 0x88."),
    still_answers("DLL009"),
    bad_check("[DLL012] Cmd0 short, bad check byte", 0, use_long=False,
              note="Communication status 0x88 (longitudinal parity error), no data."),
    bad_check("[DLL012] Cmd0 long, bad check byte", 0),
    bad_check("[DLL012] Cmd0 long, bad check byte, secondary master", 0, master="secondary"),
    bad_check("[DLL012] Cmd3 long, bad check byte", 3),
    bad_check("[DLL012] Cmd17 write message, bad check byte", 17, data_from=W_MSG),
    answered("[DLL012] Cmd12 - message was not written", 12, expect_payload="orig12",
             note="A command with a communication error must not be executed."),
    silent("[DLL012] Cmd11 broadcast, own tag, bad check byte - silent", 11, data_from=("orig13", 0, 6),
           broadcast=True, _corrupt_cs=True,
           note="The tag cannot be trusted: every device on the loop would answer."),
    answered("[DLL012] Cmd0 - answered again", 0),
  ]
  S += [answered(f"[DLL014] Cmd{cmd} with {n} data byte{'s' * (n > 1)} too many - answered", cmd, bytes(n),
                 use_long=cmd != 0, check=check, note="Data that a command does not need is ignored.")
        for cmd, n, check in ((0, 1, _chk_same_id("c0")), (0, 35, _chk_same_id("c0")),
                              (3, 1, _chk_len(9, 14, 19, 24)), (3, 31, _chk_len(9, 14, 19, 24)))]

  # ---- DLL015, DLL041: frames of others on the loop ----
  hidden = "The data holds preambles and a request to this device: part of the data, no request."
  S += [
    silent("[DLL015] Cmd3 to another device, request in its data - silent", 0,
           frame=_frame(_neighbour, 3, HIDDEN_REQUEST), note=hidden),
    silent("[DLL015] Cmd0 to another polling address, request in its data - silent", 0, use_long=False,
           frame=_frame(_polling(change=1), 0, HIDDEN_REQUEST, STX), note=hidden),
    silent("[DLL015] answer of another device, request in its data - silent", 0,
           frame=_frame(_neighbour, 3, HIDDEN_REQUEST, LONG_ACK), note=hidden),
    answered("[DLL015] Cmd3 to this device, request in its data - Cmd3 answered", 3,
             frame=_frame(_own, 3, HIDDEN_REQUEST), note=hidden),
    still_answers("DLL015"),
    silent("[DLL041] answer and burst frame of other devices without a gap - silent", 1,
           frame=lambda saved: (_frame(_neighbour, 1, bytes(7), LONG_ACK)(saved)
                                + _frame(b"\xff\xff\xe7\x8b\x00", 1, bytes(7), LONG_BACK)(saved))),
    still_answers("DLL041"),
  ]

  # ---- DLL020 ----
  S += [answered(f"[DLL020] Cmd{cmd} {'long' if is_long else 'short'} - no byte after the check byte", cmd,
                 use_long=is_long, check=_chk_no_dribble,
                 note="One more: from the device, or from the modem of this PC when the carrier ends.")
        for cmd, is_long in ((0, True), (0, False), (3, True), (12, True), (13, True))]

  # ---- DLL032 ----
  S.append(answered("[DLL032] Cmd0 secondary, own polling address - answered", 0, use_long=False, master="secondary"))
  S += [silent(f"[DLL032] Cmd0 secondary, {bits} of the polling address changed - silent", 0, use_long=False,
               master="secondary", frame=_frame(_polling(0, change), 0, delimiter=STX),
               note="Only the device's own polling address is answered.")
        for bits, change in [*((f"bit {n}", 1 << n) for n in range(6)), ("all bits", 63)]]

  # ---- DLL035 ----
  own_preambles = _own_preambles("c0")

  def set_preambles(n):
    return answered(f"[DLL035] Cmd59 - {n} preambles", 59, data_from=_if_known(own_preambles, bytes([n])),
                    expect_payload=bytes([n]))

  def refused(n, rc, setting):
    return [step(f"[DLL035] Cmd59 - {n} preamble{'s' * (n > 1)}, refused", 59,
                 data_from=_if_known(own_preambles, bytes([n])), expect_rc=rc, expect_payload=b""),
            answered(f"[DLL035] Cmd0 - still {setting} preambles", 0, expect_preambles=setting,
                     payload_slice=(12, 13), expect_payload=bytes([setting]))]

  for n in (5, 10, 18, 20):
    S.append(set_preambles(n))
    S += [answered(f"[DLL035] Cmd3 - {n} preambles, answer {k} of 10", 3, expect_preambles=n,
                   note="Fewer: the first ones are lost, in the device while its carrier is still starting or in "
                        "the modem of this PC. More: a false 0xFF received after the request has joined them.")
          for k in range(1, 11)]
    S += refused(1, 4, 5) if n == 5 else refused(21, 3, 20) if n == 20 else []

  S += [
    answered("[Restore] Cmd59 - original response preambles", 59, data_from=own_preambles,
             expect_payload=own_preambles),
    answered("[Restore] Cmd17 - original message", 17, data_from="orig12", expect_payload="orig12",
             note="Only a change if the frame with the bad check byte was executed."),
    answered("[Restore] Cmd38 primary - clear Config Changed", 38),
    answered("[Restore] Cmd38 secondary - clear Config Changed", 38, master="secondary",
             delay_post=NV_SAVE_WAIT_S),
  ]
  return S


# ---------------------------------------------------------------------------
# Scenario 22: the requests behind the UAL and CAL tests that the BUOS failed
# ---------------------------------------------------------------------------
CMD9_TRUNCATED = 30                                # response code of Cmd9


def _chk_cmd9_slots(n):
  """UAL011A: a device returns up to 8 variables per request; a ninth code is an extra
  byte. Only one that serves no more than 4 to 7 may truncate the response (RC 30)."""
  def fn(parsed, saved):
    served = min(n, 8)
    if parsed["st1"] == CMD9_TRUNCATED:
      served = (len(_payload(parsed)) - 5) // 8
      if not 4 <= served <= 7 or served >= n:
        return False, f"RC 30 with {served} of {n} variables: only allowed for a device that serves 4 to 7"
    return _chk_cmd9(bytes(served))(parsed, saved)
  return fn


def _write_step(step, uid, cmd, data, what, **kw):
  """Write `data` (a ref); by default the response must return the same data."""
  kw.setdefault("expect_payload", data)
  return step(f"[{uid}] Cmd{cmd} {what}", cmd, data_from=data, expect_rc=0, **kw)


_chk_more_status_kept = functools.partial(_chk_status_kept, ST_MORE_STATUS, "More Status Available")


def _chk_condition_reported(parsed, saved):
  """Remark if the handshake that follows has nothing to clear."""
  if parsed["st2"] & ST_MORE_STATUS:
    return True, ""
  return True, "More Status Available is already clear (scenario 23 changes a condition)"


def _reg_steps():
  step = functools.partial(_s, delay_pre=0.1, delay_post=0.05)
  write = functools.partial(_write_step, step)
  poll = functools.partial(_if_known, "orig7")
  counter = (CCC_OFFSET, CCC_OFFSET + 2)

  def clear_flags(uid):
    return [step(f"[{uid}] Cmd38 {master} - clear Configuration Changed", 38, master=master, expect_rc=0)
            for master in ("primary", "secondary")]

  S = [dict(_discover(), save_as="c0")]
  S += [step(f"[Setup] Cmd{cmd} - {what}", cmd, expect_rc=0, save_as=key) for cmd, what, key in (
    (7, "original polling address, loop current mode", "orig7"), (12, "original message", "orig12"),
    (13, "tag/descriptor/date", "orig13"), (16, "final assembly no.", "orig16"), (20, "long tag", "orig20"),
    (14, "transducer S/N", "orig14"), (1, "PV units", "c1"), (15, "range units", "c15"))]

  # ---- loop current signaling: the reply to Cmd6 must show the new state ----
  same_reply = "Loop Current Fixed must be right in this reply, not in the next one."
  S += [
    write("UAL003C", 6, poll(b"\x00\x00"), "00 00 - loop current signaling off",
          expect_status_set=ST_LOOP_FIXED, note=same_reply),
    step("[UAL003C] Cmd7 - signaling off", 7, expect_rc=0, expect_payload=b"\x00\x00",
         expect_status_set=ST_LOOP_FIXED),
    write("UAL003C", 6, poll(b"\x01\x01"), "01 01 - loop current signaling on",
          expect_status_clear=ST_LOOP_FIXED, expect_status_set=ST_CONFIG_CHANGED, note=same_reply),
    write("UAL003E", 6, poll(b"\x01"), "01 (HART 5 master) - signaling off", expect_payload=b"\x01\x00",
          expect_status_set=ST_LOOP_FIXED, note="Without a mode byte an address other than 0 turns it off."),
    write("UAL003E", 6, poll(b"\x00"), "00 (HART 5 master) - signaling on", expect_payload=b"\x00\x01",
          expect_status_clear=ST_LOOP_FIXED),
    write("UAL003E", 6, "orig7", "- original polling address"),
  ]

  # ---- Cmd9: number of variables ----
  S += [step(f"[UAL011A] Cmd9 - {n} variable{'s'[:n - 1]}", 9, bytes(n), expect_rc=CMD9_RC + [CMD9_TRUNCATED],
             check=_chk_cmd9_slots(n), note="A ninth code is an extra byte." if n == 9 else "")
        for n in range(1, 10)]
  S += [step(f"[UAL011A] Cmd9 - code {code} is invalid", 9, bytes([0, code]), expect_rc=2, expect_payload=b"")
        for code in (251, 255)]

  # ---- only a real change counts ----
  S += clear_flags("UAL038A")
  S.append(step("[UAL038A] Cmd0 - counter before", 0, expect_rc=0, save_as="c0_same"))
  S += [write("UAL038A", cmd, ref, "- stored value again", expect_status_clear=ST_CONFIG_CHANGED,
              note="Not a change: no Configuration Changed, counter stays.")
        for cmd, ref in ((6, "orig7"), (17, "orig12"), (18, "orig13"), (19, "orig16"), (22, "orig20"),
                         (49, ("orig14", 0, 3)), (59, ("c0", 12, 13)))]
  S.append(step("[UAL038A] Cmd0 - counter unchanged", 0, expect_rc=0, expect_status_clear=ST_CONFIG_CHANGED,
                expect_u16={"offset": CCC_OFFSET, "ref": "c0_same", "delta": 0}))

  # ---- one Configuration Changed flag per master ----
  S += clear_flags("UAL038C")
  S += [
    step("[UAL038C] Cmd0 - counter before", 0, expect_rc=0, save_as="c0_c"),
    write("UAL038C", 17, W_MSG, "- new message", expect_status_set=ST_CONFIG_CHANGED,
          note="Configuration Changed must be set in this reply."),
    step("[UAL038C] Cmd0 primary - set, counter +1", 0, expect_rc=0, expect_status_set=ST_CONFIG_CHANGED,
         expect_u16={"offset": CCC_OFFSET, "ref": "c0_c", "delta": 1}),
    step("[UAL038C] Cmd0 secondary - set", 0, master="secondary", expect_rc=0, expect_status_set=ST_CONFIG_CHANGED),
    step("[UAL038C] Cmd38 secondary", 38, master="secondary", expect_rc=0, expect_status_clear=ST_CONFIG_CHANGED),
    step("[UAL038C] Cmd0 primary - still set", 0, expect_rc=0, expect_status_set=ST_CONFIG_CHANGED),
    step("[UAL038C] Cmd0 secondary - clear", 0, master="secondary", expect_rc=0,
         expect_status_clear=ST_CONFIG_CHANGED),
  ]

  # ---- Cmd38 with the configuration change counter ----
  S += [
    write("UAL038B", 17, "orig12", "- original message (a change again)"),
    step("[UAL038B] Cmd0 - counter", 0, expect_rc=0, expect_status_set=ST_CONFIG_CHANGED, save_as="c0_b"),
    step("[UAL038B] Cmd38 - 1 byte", 38, b"\x01", expect_rc=5, expect_payload=b"",
         expect_status_set=ST_CONFIG_CHANGED, note="RC 5, no data; the flag stays set."),
  ]
  S += [step(f"[UAL038B] Cmd38 - counter {delta:+d}", 38,
             data_u16={"ref": "c0_b", "offset": CCC_OFFSET, "delta": delta},
             expect_rc=9, expect_payload=b"", expect_status_set=ST_CONFIG_CHANGED,
             note="RC 9, no data (not even the counter); the flag stays set.") for delta in (-2, 1)]
  S += [
    step("[UAL038B] Cmd38 - matching counter", 38, data_from=("c0_b", *counter), expect_rc=0,
         expect_payload=("c0_b", *counter), expect_status_clear=ST_CONFIG_CHANGED),
    step("[UAL038B] Cmd0 - clear, counter unchanged", 0, expect_rc=0, expect_status_clear=ST_CONFIG_CHANGED,
         expect_u16={"offset": CCC_OFFSET, "ref": "c0_b", "delta": 0}),
  ]

  # ---- Cmd48: a master resets More Status Available by sending the data back ----
  S += [
    step("[UAL048B] Cmd48 - status bytes", 48, check=_all(_chk_cmd48, _chk_condition_reported), save_as="c48",
         save_status_as="st48"),
    step("[UAL048B] Cmd0 secondary - More Status Available before", 0, master="secondary", expect_rc=0,
         save_status_as="st_sec"),
    step("[UAL048B] Cmd48 - 1 byte", 48, data_from=("c48", 0, 1), expect_rc=5, expect_payload=b"",
         check=_chk_more_status_kept("st48"), note="RC 5, no data; More Status Available stays as it is."),
    step("[UAL048B] Cmd48 - one bit differs", 48,
         data_from=lambda saved: bytes([saved["c48"][0] ^ 0x80]) + saved["c48"][1:],
         expect_rc=14, expect_payload="c48", check=_chk_more_status_kept("st48"),
         note="RC 14 (warning) with the current data; More Status Available stays as it is."),
    step("[UAL048B] Cmd48 - all bytes sent back", 48, data_from="c48", expect_rc=0, expect_payload="c48",
         expect_status_clear=ST_MORE_STATUS, note="Resets More Status Available for this master."),
    step("[UAL048B] Cmd0 - More Status Available clear", 0, expect_rc=0, expect_status_clear=ST_MORE_STATUS),
    step("[UAL048B] Cmd0 secondary - More Status Available unchanged", 0, master="secondary",
         check=_chk_more_status_kept("st_sec")),
  ]

  # ---- common practice commands ----
  S += [
    step("[CAL033] Cmd33 FF FF FF FF - invalid", 33, b"\xff" * 4, expect_rc=2, expect_payload=b""),
    step("[CAL033] Cmd33 - code 251 is invalid", 33, bytes([0, 251]), expect_rc=2, expect_payload=b""),
    step("[CAL033] Cmd33 - 5 codes, 4 variables returned", 33, bytes([0, 1, 2, 3, 0]), check=_cp_slots([0, 1, 2, 3])),
  ]
  S += [step(f"[CAL044] Cmd44 - units code {code} ({name}) is refused", 44, expect_rc=2, expect_payload=b"",
             data_from=_if_known("c1", bytes([code])), note="BUOS: only the current PV units are accepted.")
        for code, name in ((6, "psi"), (32, "degC"), (39, "mA"), (250, "not used"))]
  S += [
    step("[CAL044] Cmd44 - current units, one extra byte is accepted", 44,
         data_from=lambda saved: saved["c1"][:1] + b"\x00", expect_rc=0, expect_payload=("c1", 0, 1)),
    step("[CAL044] Cmd1 - units unchanged", 1, expect_rc=0, payload_slice=(0, 1), expect_payload=("c1", 0, 1)),
    step("[CAL044] Cmd15 - units unchanged", 15, expect_rc=0, payload_slice=(2, 3), expect_payload=("c15", 2, 3)),
  ]

  S += [
    write("Restore", 6, "orig7", "- original polling address"),
    write("Restore", 17, "orig12", "- original message"),
    write("Restore", 44, ("c1", 0, 1), "- original PV units"),
    step("[Restore] Cmd38 primary - clear Configuration Changed", 38, expect_rc=0),
    step("[Restore] Cmd38 secondary - clear Configuration Changed", 38, master="secondary", expect_rc=0),
    step("[Restore] Cmd0 short addr - final check", 0, use_long=False, expect_rc=0, delay_post=NV_SAVE_WAIT_S),
  ]
  return S


# ---------------------------------------------------------------------------
# Scenario 23: the UAL tests that need an operator
# ---------------------------------------------------------------------------
def _prompt(what, text):
  return {"label": f"Operator: {what}", "manual": text, "delay_post": 1.0}


def _chk_new_condition(parsed, saved):
  if parsed["st2"] & ST_MORE_STATUS:
    return True, ""
  return False, "More Status Available is clear: no condition has changed since the Cmd48 data was confirmed"


def _chk_new_bit(parsed, saved):
  """Cmd48 shows the condition that has set More Status Available (UAL048C, FP 3540)."""
  ok = any(now & ~before for now, before in zip(_payload(parsed), saved["c48"]))
  return ok, "" if ok else "no bit is set that was clear when the data was confirmed"


def _power_steps():
  step = functools.partial(_s, delay_pre=0.2, delay_post=0.1)
  write = functools.partial(_write_step, step)
  second = functools.partial(step, master="secondary")
  poll = functools.partial(_if_known, "orig7")
  S = [
    _discover(),
    step("[Setup] Cmd7 - original polling address, loop current mode", 7, expect_rc=0, save_as="orig7"),
    second("[Setup] Cmd0 secondary - serve secondary once", 0, expect_rc=0),
    write("UAL003D", 6, poll(b"\x05\x01"), "05 01 - polling address 5"),
    write("UAL003D", 6, poll(b"\x05\x00"), "05 00 - loop current signaling off"),
    step("[UAL038A] Cmd0 - counter, Configuration Changed set", 0, expect_rc=0,
         expect_status_set=ST_CONFIG_CHANGED, save_as="c0_before", delay_post=NV_SAVE_WAIT_S,
         note="Then wait until the device has stored the changes."),

    # Two prompts, not one power cycle: in the tester run on V2.37 UAL010 failed only
    # because the power was still on
    _prompt("remove power", "Remove power from the device and leave it off."),
    step("[UAL010] Cmd0 - silent without power", 0, expect_no_response=True, timeout=SILENCE_S,
         note="An answer means that the device still has power."),
    _prompt("restore power", "Restore power, wait until the device has booted (about 3 s) and press OK within "
            "15 s: a BUOS without a speed signal reports that 30 s after power-up, and this must come later as "
            "the new condition. " + BEFORE_CANCEL),
    _after_reset("[UAL010] Cmd0 primary - Cold Start set"),
    step("[UAL010] Cmd0 primary - Cold Start clear", 0, expect_rc=0, expect_status_clear=ST_COLD_START),
    second("[UAL010] Cmd0 secondary - Cold Start set", 0, expect_rc=0, expect_status_set=ST_COLD_START,
           note="Answering the primary master must not clear it."),
    second("[UAL010] Cmd0 secondary - Cold Start clear", 0, expect_rc=0, expect_status_clear=ST_COLD_START),
  ]

  # ---- both masters confirm the Cmd48 data; a new condition must be reported to both.
  # The BUOS needs no speed signal source for it: "no speed signal" (byte 0, 0x02) appears
  # 30 s after the power-up above, so confirm before that and let the operator wait. ----
  def confirm(uid, master, data, note=""):
    return step(f"[{uid}] Cmd48 {master} - all bytes sent back", 48, master=master, data_from=data, expect_rc=0,
                expect_payload=data, expect_status_clear=ST_MORE_STATUS,
                note="Resets More Status Available for this master." + note)

  too_late = " RC 14: a condition has just changed; run the scenario again."
  S += [
    step("[UAL048C] Cmd48 - status bytes", 48, check=_chk_cmd48, save_as="c48"),
    confirm("UAL048C", "primary", "c48", too_late),
    confirm("UAL048C", "secondary", "c48", too_late),

    step("[UAL038A] Cmd0 primary - Configuration Changed and counter kept", 0, expect_rc=0,
         expect_status_set=ST_CONFIG_CHANGED, expect_u16={"offset": CCC_OFFSET, "ref": "c0_before", "delta": 0}),
    second("[UAL038A] Cmd0 secondary - Configuration Changed kept", 0, expect_rc=0,
           expect_status_set=ST_CONFIG_CHANGED),
    step("[UAL003D] Cmd7 - address 5 and signaling off kept", 7, expect_rc=0, expect_payload=b"\x05\x00",
         expect_status_set=ST_LOOP_FIXED),
    step("[UAL003D] Cmd0 short addr 5 - answered", 0, use_long=False, _addr=5, expect_rc=0),
    write("UAL003D", 6, "orig7", "- original polling address"),

    _prompt("change a condition", "Change a condition that Cmd48 reports. BUOS: disconnect the engine speed "
            "signal, if there is one, and wait 35 s: the condition \"no speed signal\" then appears. "
            "Cancel skips only these last tests."),
    step("[UAL048C] Cmd0 primary - More Status Available set", 0, check=_chk_new_condition,
         note="BUOS: byte 0 bit 0x02 = no speed signal, 30 s after power-up. If it was set before the prompt, "
              "run the scenario again and press OK sooner after restoring the power."),
    second("[UAL048C] Cmd0 secondary - More Status Available set", 0, check=_chk_new_condition),
    step("[UAL048C] Cmd48 - status bytes with the new condition", 48, check=_all(_chk_cmd48, _chk_new_bit),
         save_as="c48_new", note="The condition is one of the Cmd48 bits."),
    step("[UAL048B] Cmd48 - 1 byte", 48, data_from=("c48_new", 0, 1), expect_rc=5, expect_payload=b"",
         expect_status_set=ST_MORE_STATUS, note="RC 5, no data; More Status Available stays set."),
    confirm("UAL048B", "primary", "c48_new"),
    second("[UAL048B] Cmd0 secondary - More Status Available still set", 0, expect_rc=0,
           expect_status_set=ST_MORE_STATUS),
    confirm("UAL048B", "secondary", "c48_new"),

    write("Restore", 6, "orig7", "- original polling address"),
    step("[Restore] Cmd38 primary - clear Configuration Changed", 38, expect_rc=0),
    second("[Restore] Cmd38 secondary - clear Configuration Changed", 38, expect_rc=0),
    step("[Restore] Cmd0 short addr - final check", 0, use_long=False, expect_rc=0, delay_post=NV_SAVE_WAIT_S),
  ]
  return S


SCENARIOS = {
  "1 - Cold-Start Enumeration (Rockwell style)": {
    "description": (
      "Mimics Rockwell 5094-IF4IHSXT startup sequence:\n"
      "• 20 preambles (Rockwell default)\n"
      "• Short-addr Cmd0 to discover unique ID\n"
      "• Switch to long-addr Cmd0 to confirm\n"
      "• Cmd1/Cmd2/Cmd3 with long addr\n"
      "Diagnoses: slave ignores long addr, wrong preamble count,\n"
      "           no response to addr=0 short frame."
    ),
    "steps": [
      {"label": "Cmd0 short addr (20 preambles)", "cmd": 0, "data": b"",
       "use_long": False, "preambles": 20, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.3,
       "note": "Rockwell sends 20 preambles on init. If slave needs ≥5 this is fine."},
      {"label": "Cmd0 long addr (20 preambles)", "cmd": 0, "data": b"",
       "use_long": True,  "preambles": 20, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.3,
       "note": "Long addr uses unique ID from previous step. Slave must accept both."},
      {"label": "Cmd1 PV (long addr)", "cmd": 1, "data": b"",
       "use_long": True,  "preambles": 20, "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.2,
       "note": "Normal PV read with long addr."},
      {"label": "Cmd2 Current+% (long addr)", "cmd": 2, "data": b"",
       "use_long": True,  "preambles": 20, "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.2,
       "note": "Loop current + percent of range."},
      {"label": "Cmd3 Dynamic vars (long addr)", "cmd": 3, "data": b"",
       "use_long": True,  "preambles": 20, "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.2,
       "note": "All dynamic variables."},
      {"label": "Cmd48 Ext Status (long addr)", "cmd": 48, "data": b"",
       "use_long": True,  "preambles": 20, "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.2,
       "note": "Extended device status - PLCs poll this on startup."},
    ]
  },

  "2 - Preamble Count Sweep (3/5/8/16/20)": {
    "description": (
      "Sends Cmd0 with increasing preamble counts.\n"
      "Slave must respond to ≥5 preambles (HART spec minimum).\n"
      "3 preambles: slave MAY ignore (below spec).\n"
      "Rockwell uses 20, Emerson Trex uses 5.\n"
      "Diagnoses: slave preamble detector threshold."
    ),
    "steps": [
      {"label": "Cmd0 - 3 preambles", "cmd": 0, "data": b"",
       "use_long": False, "preambles": 3, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "3 preambles - BELOW spec minimum. Slave may legitimately ignore."},
      {"label": "Cmd0 - 5 preambles", "cmd": 0, "data": b"",
       "use_long": False, "preambles": 5, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "5 preambles - HART spec minimum. Slave MUST respond."},
      {"label": "Cmd0 - 8 preambles", "cmd": 0, "data": b"",
       "use_long": False, "preambles": 8, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "8 preambles - common default."},
      {"label": "Cmd0 - 16 preambles", "cmd": 0, "data": b"",
       "use_long": False, "preambles": 16, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "16 preambles - conservative industrial default."},
      {"label": "Cmd0 - 20 preambles", "cmd": 0, "data": b"",
       "use_long": False, "preambles": 20, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "20 preambles - Rockwell 5094 default. Slave must handle."},
    ]
  },

  "3 - Secondary Master Probe (Emerson Trex)": {
    "description": (
      "Emerson Trex communicates as secondary master: address byte bit 7 = 0\n"
      "(primary master: bit 7 = 1). The delimiter is STX 0x02/0x82 for both.\n"
      "Sends Cmd0 first as primary then as secondary.\n"
      "Slave must respond to both, echoing the master bit in its response.\n"
      "Diagnoses: slave rejects secondary master requests,\n"
      "           or answers the wrong master."
    ),
    "steps": [
      {"label": "Cmd0 - primary master", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "Baseline: primary master (address bit 7 = 1)."},
      {"label": "Cmd0 - secondary master", "cmd": 0, "data": b"",
       "use_long": False, "master": "secondary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "Secondary master (address bit 7 = 0). Slave must also respond."},
      {"label": "Cmd1 PV - secondary master", "cmd": 1, "data": b"",
       "use_long": True,  "master": "secondary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "Normal read via secondary master (long addr: only Cmd0 is answered on a short one)."},
      {"label": "Cmd3 Dynamic - secondary master", "cmd": 3, "data": b"",
       "use_long": True,  "master": "secondary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "All vars via secondary master."},
    ]
  },

  "4 - Multi-Drop Address Sweep (addr 0–15)": {
    "description": (
      "Polls Cmd0 at every short address 0–15.\n"
      "Standard multi-drop enumeration - PLCs do this on bus startup.\n"
      "Diagnoses: slave responds on wrong address,\n"
      "           does not respond on its configured address,\n"
      "           or responds to broadcast address 0 only."
    ),
    "steps": [
      {"label": f"Cmd0 - addr {addr}", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "_addr": addr,
       "delay_pre": 0.2, "delay_post": 0.4,
       "note": f"Poll address {addr}. Only the device at this address should respond."}
      for addr in range(16)
    ]
  },

  "5 - Short/Long Address Interleave": {
    "description": (
      "Alternates between short-addr (Cmd0) and long-addr frames.\n"
      "Some slaves mis-handle address mode switches mid-session.\n"
      "Diagnoses: slave confuses address mode, loses sync,\n"
      "           or fails to echo correct delimiter in response."
    ),
    "steps": [
      {"label": "Cmd0 short addr", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.4, "delay_post": 0.3,
       "note": "Short address frame. Response delimiter should be 0x06."},
      {"label": "Cmd0 long addr", "cmd": 0, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.4, "delay_post": 0.3,
       "note": "Long address frame. Response delimiter should be 0x86."},
      {"label": "Cmd0 short addr #2", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "Back to short addr (only Cmd0 is answered there)."},
      {"label": "Cmd1 long addr", "cmd": 1, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "Long addr again."},
      {"label": "Cmd0 short addr #3", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "Short addr after a long-addr read."},
      {"label": "Cmd3 long addr", "cmd": 3, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "Long addr, all variables."},
    ]
  },

  "6 - Rapid-Fire Stress (gap/timing)": {
    "description": (
      "Sends Cmd1 repeatedly with short inter-frame gaps.\n"
      "Tests slave's ability to handle back-to-back requests.\n"
      "1200 baud = ~8.33ms/byte. HART spec requires ≥2 char times gap.\n"
      "Diagnoses: slave buffer overrun, missed frames,\n"
      "           wrong 'overrun error' bit in status byte."
    ),
    "steps": [_discover()] + [
      {"label": f"Cmd1 rapid #{i+1}", "cmd": 1, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.05, "delay_post": 0.0,
       "note": "Minimal inter-frame gap (50ms). Tests slave receiver reset speed."}
      for i in range(10)
    ]
  },

  "7 - Bad Checksum Injection × 3 then Valid": {
    "description": (
      "Sends 3 frames with corrupted checksums, then a valid Cmd0.\n"
      "Slave must:\n"
      "  • Answer a bad-CheckSum frame with communication status 0x88\n"
      "    (longitudinal parity error) and no data (DLL012)\n"
      "  • Recover and respond to the valid frame\n"
      "Diagnoses: slave drops the bad frame silently, answers it as if it were\n"
      "           valid, or locks up after it. More cases: scenario 21."
    ),
    "steps": [
      {"label": "BAD CheckSum frame #1", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "Checksum XOR'd with 0xFF - slave must report the communication error.",
       "_corrupt_cs": True, "expect_comm_error": COMM_BAD_CHECK_BYTE},
      {"label": "BAD CheckSum frame #2", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "Second bad-CS frame.",
       "_corrupt_cs": True, "expect_comm_error": COMM_BAD_CHECK_BYTE},
      {"label": "BAD CheckSum frame #3", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "note": "Third bad-CS frame.",
       "_corrupt_cs": True, "expect_comm_error": COMM_BAD_CHECK_BYTE},
      {"label": "VALID Cmd0 - recovery check", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.8, "delay_post": 0.5,
       "note": "Valid frame after 3 bad ones. Slave MUST respond - tests recovery."},
    ]
  },

  "8 - HART Revision Probe (Cmd0 → check revision byte)": {
    "description": (
      "Sends Cmd0 and inspects HART revision field.\n"
      "HART 5 = 0x05, HART 6 = 0x06, HART 7 = 0x07.\n"
      "Rockwell 5094 requires HART 6 or 7.\n"
      "Emerson Trex supports HART 5/6/7.\n"
      "Diagnoses: slave reports HART 5 to a HART 7 master\n"
      "           causing master to abort session."
    ),
    "steps": [
      {"label": "Cmd0 - check HART revision", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "check": _chk_revision, "save_as": "c0",
       "note": "Byte 4 of the response data (counted from 0): 5=HARTv5, 6=HARTv6, 7=HARTv7."},
      {"label": "Cmd0 long - cross-check", "cmd": 0, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.5,
       "payload_slice": (4, 5), "expect_payload": ("c0", 4, 5),
       "note": "Long addr repeat - confirm same revision reported."},
      {"label": "Cmd48 - extended status", "cmd": 48, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.4, "delay_post": 0.4,
       "note": "HART 7 devices must implement Cmd48 (only HART 5 may answer RC 64)."},
    ]
  },

  "9 - Full PLC Session (Rockwell + Emerson combined)": {
    "description": (
      "Full realistic session combining both device patterns:\n"
      "Phase 1 (Rockwell): 20 preambles, primary master, long addr\n"
      "Phase 2 (Emerson):  5 preambles, secondary master, short addr for Cmd0\n"
      "Phase 3: rapid polling as primary\n"
      "Comprehensive end-to-end compatibility check."
    ),
    "steps": [
      # Phase 1: Rockwell
      {"label": "[Rockwell] Cmd0 short (20 pre)", "cmd": 0, "data": b"",
       "use_long": False, "preambles": 20, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.4,
       "note": "Rockwell phase: discover device."},
      {"label": "[Rockwell] Cmd0 long (20 pre)", "cmd": 0, "data": b"",
       "use_long": True,  "preambles": 20, "master": "primary",
       "delay_pre": 0.4, "delay_post": 0.4,
       "note": "Rockwell phase: confirm long addr."},
      {"label": "[Rockwell] Cmd1 PV", "cmd": 1, "data": b"",
       "use_long": True,  "preambles": 20, "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "Rockwell phase: read PV."},
      {"label": "[Rockwell] Cmd2 Current", "cmd": 2, "data": b"",
       "use_long": True,  "preambles": 20, "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "Rockwell phase: read loop current."},
      {"label": "[Rockwell] Cmd48 Ext Status", "cmd": 48, "data": b"",
       "use_long": True,  "preambles": 20, "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.5,
       "note": "Rockwell phase: extended status."},
      # Phase 2: Emerson Trex
      {"label": "[Emerson] Cmd0 short (5 pre, secondary)", "cmd": 0, "data": b"",
       "use_long": False, "preambles": 5, "master": "secondary",
       "delay_pre": 0.6, "delay_post": 0.4,
       "note": "Emerson Trex phase: secondary master, 5 preambles."},
      {"label": "[Emerson] Cmd13 Tag/Descriptor", "cmd": 13, "data": b"",
       "use_long": True,  "preambles": 5, "master": "secondary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "Emerson reads tag/descriptor."},
      {"label": "[Emerson] Cmd14 PV Info", "cmd": 14, "data": b"",
       "use_long": True,  "preambles": 5, "master": "secondary",
       "delay_pre": 0.3, "delay_post": 0.3,
       "note": "Emerson reads PV transducer info."},
      # Phase 3: rapid primary poll
      {"label": "[Poll] Cmd1 #1", "cmd": 1, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.2, "delay_post": 0.1,
       "note": "Rapid poll phase."},
      {"label": "[Poll] Cmd1 #2", "cmd": 1, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.2, "delay_post": 0.1,
       "note": "Rapid poll phase."},
      {"label": "[Poll] Cmd1 #3", "cmd": 1, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.2, "delay_post": 0.1,
       "note": "Rapid poll phase."},
    ]
  },

  "10 - Identity Read (Cmd12/13/14)": {
    "description": (
      "Reads device identity information in the order PLCs use during commissioning:\n"
      "• Cmd0  – identify device, learn unique ID\n"
      "• Cmd12 – read message string (32-char packed ASCII)\n"
      "• Cmd13 – read tag, descriptor, date\n"
      "• Cmd14 – read PV transducer info (units, upper/lower limits, min span)\n"
      "Diagnoses: slave omits optional identity commands, returns wrong packed-ASCII,\n"
      "           or rejects Cmd14 on non-pressure devices."
    ),
    "steps": [
      {"label": "Cmd0 - identify device", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.3,
       "note": "Baseline identification. Unique ID learned for long-addr steps."},
      {"label": "Cmd12 - read message", "cmd": 12, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3, "check": _chk_len(24),
       "note": "Read 32-char packed-ASCII message field. Must return 24 bytes payload."},
      {"label": "Cmd13 - tag/descriptor/date", "cmd": 13, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3, "check": _chk_len(21),
       "note": "Read tag (8 char), descriptor (16 char), date (3 bytes). Must return 21 bytes."},
      {"label": "Cmd14 - PV transducer info", "cmd": 14, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3, "check": _chk_len(16), "save_as": "c14",
       "note": "Transducer S/N, PV units, upper/lower sensor limits, min span. Must return 16 bytes."},
      {"label": "Cmd14 - repeat", "cmd": 14, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3, "expect_rc": 0, "expect_payload": "c14",
       "note": "Same read again – the response must be the same."},
    ]
  },

  "11 - Write Commands (Cmd17/18/19) - echo, counter, restore": {
    "description": (
      "Writes Message (Cmd17), Tag/Descriptor/Date (Cmd18) and Final Assembly\n"
      "Number (Cmd19) with valid packed-ASCII / date values, then:\n"
      "• response must echo the written data (RC 0)\n"
      "• too-short requests must return RC 5 and change nothing\n"
      "• Config Change Counter +1 per accepted write, Config Changed set\n"
      "• Cmd12/13/16 read back the new values; originals restored at the end\n"
      "Write protect is not implemented in this device (Cmd15 reports 251), so\n"
      "RC 7 (In Write Protect Mode) cannot be provoked here."
    ),
    "steps": [
      _discover(),
      _s("Cmd0 - counter before", 0, expect_rc=0, save_as="c0_before"),
      _s("Cmd12 - read original message", 12, expect_rc=0, save_as="orig12"),
      _s("Cmd13 - read original tag/descriptor/date", 13, expect_rc=0, save_as="orig13"),
      _s("Cmd16 - read original final assembly number", 16, expect_rc=0, save_as="orig16"),
      _s("Cmd17 - write message", 17, data_from=W_MSG, expect_rc=0, expect_payload=W_MSG,
         note="Response must echo the 24 data bytes actually stored."),
      _s("Cmd18 - write tag/descriptor/date", 18, data_from=W_C18, expect_rc=0, expect_payload=W_C18),
      _s("Cmd19 - write final assembly number", 19, data_from=W_FAN, expect_rc=0, expect_payload=W_FAN),
      _s("Cmd17 - 10 bytes only (expect RC 5)", 17, data_from=_short(W_MSG, 10), expect_rc=5),
      _s("Cmd18 - 5 bytes only (expect RC 5)", 18, data_from=_short(W_C18, 5), expect_rc=5),
      _s("Cmd19 - 2 bytes only (expect RC 5)", 19, data_from=_short(W_FAN, 2), expect_rc=5),
      _s("Cmd0 - counter +3, Config Changed set", 0, expect_rc=0,
         expect_status_set=ST_CONFIG_CHANGED,
         expect_u16={"offset": CCC_OFFSET, "ref": "c0_before", "delta": 3},
         note="Only the 3 accepted writes count; RC 5 requests must not change the counter."),
      _s("Cmd12 - read back message", 12, expect_rc=0, expect_payload=W_MSG),
      _s("Cmd13 - read back tag/descriptor/date", 13, expect_rc=0, expect_payload=W_C18),
      _s("Cmd16 - read back final assembly number", 16, expect_rc=0, expect_payload=W_FAN),
      _s("Cmd17 - restore message", 17, data_from="orig12", expect_rc=0, expect_payload="orig12"),
      _s("Cmd18 - restore tag/descriptor/date", 18, data_from="orig13", expect_rc=0, expect_payload="orig13"),
      _s("Cmd19 - restore final assembly number", 19, data_from="orig16", expect_rc=0,
         expect_payload="orig16"),
      _s("Cmd38 primary - clear Config Changed", 38, expect_rc=0),
      _s("Cmd38 secondary - clear Config Changed", 38, master="secondary", expect_rc=0,
         delay_post=NV_SAVE_WAIT_S),
    ]
  },

  "12 - Configuration Changed per Master + Cmd38": {
    "description": (
      "HART 7.3.3: one Configuration Changed bit per master. A configuration\n"
      "write sets it for BOTH masters; Cmd38 clears it only for the master that\n"
      "sends it, and only if the (optional) counter matches (else RC 9).\n"
      "Cmd0 does NOT clear it. Cmd18 writes a test tag, because only a real\n"
      "change counts (UAL038A); the original is restored at the end.\n"
      "Diagnoses: single shared bit, Cmd38 clearing both masters,\n"
      "           counter check missing, bit cleared by other commands."
    ),
    "steps": [
      _discover(),
      _s("Cmd13 - read tag/descriptor/date", 13, expect_rc=0, save_as="orig13"),
      _s("Cmd18 - write test tag/descriptor/date", 18, data_from=W_C18, expect_rc=0,
         expect_payload=W_C18, note="Differs from the stored values: a configuration change."),
      _s("Cmd0 primary - Config Changed set", 0, expect_rc=0,
         expect_status_set=ST_CONFIG_CHANGED, save_as="c0_a"),
      _s("Cmd0 primary again - still set (Cmd0 must not clear it)", 0, expect_rc=0,
         expect_status_set=ST_CONFIG_CHANGED),
      _s("Cmd0 secondary - Config Changed set", 0, master="secondary", expect_rc=0,
         expect_status_set=ST_CONFIG_CHANGED),
      _s("Cmd38 primary - wrong counter (expect RC 9)", 38,
         data_u16={"ref": "c0_a", "offset": CCC_OFFSET, "delta": 1}, expect_rc=9,
         expect_status_set=ST_CONFIG_CHANGED,
         expect_payload_one_of=[b"", ("c0_a", CCC_OFFSET, CCC_OFFSET + 2)],
         note="Device counter + 1 never matches. Bit must stay set. The response may carry the counter."),
      _s("Cmd38 primary - matching counter", 38, data_from=("c0_a", CCC_OFFSET, CCC_OFFSET + 2),
         expect_rc=0, expect_status_clear=ST_CONFIG_CHANGED,
         expect_payload=("c0_a", CCC_OFFSET, CCC_OFFSET + 2),
         note="Bit is reset immediately, i.e. already clear in this response."),
      _s("Cmd0 primary - Config Changed clear", 0, expect_rc=0,
         expect_status_clear=ST_CONFIG_CHANGED,
         expect_u16={"offset": CCC_OFFSET, "ref": "c0_a", "delta": 0},
         note="Cmd38 must not change the Config Change Counter."),
      _s("Cmd0 secondary - still set", 0, master="secondary", expect_rc=0,
         expect_status_set=ST_CONFIG_CHANGED,
         note="Cmd38 from the primary master must not affect the secondary master's bit."),
      _s("Cmd38 secondary - no counter (HART 6 style)", 38, master="secondary", expect_rc=0,
         expect_status_clear=ST_CONFIG_CHANGED),
      _s("Cmd0 secondary - Config Changed clear", 0, master="secondary", expect_rc=0,
         expect_status_clear=ST_CONFIG_CHANGED),
      _s("Cmd18 - restore tag/descriptor/date", 18, data_from="orig13", expect_rc=0,
         expect_payload="orig13"),
      _s("Cmd38 primary - clear Config Changed", 38, expect_rc=0),
      _s("Cmd38 secondary - clear Config Changed", 38, master="secondary", expect_rc=0,
         delay_post=NV_SAVE_WAIT_S),
    ]
  },

  "13 - Device Variable Commands (Cmd9/33)": {
    "description": (
      "HART 7 device variable commands:\n"
      "• Cmd9  – read device variables with status (up to 4 variable codes)\n"
      "• Cmd33 – read device variables (HART 5/6 compatible subset)\n"
      "• Cmd3  – fallback all-vars read for comparison\n"
      "Diagnoses: HART 7 slave does not implement Cmd9 (returns RC=64),\n"
      "           variable status byte always 0x00 (no status support),\n"
      "           or returns wrong variable count."
    ),
    "steps": [
      {"label": "Cmd0 - check HART revision", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary",
       "delay_pre": 0.5, "delay_post": 0.3,
       "note": "Byte 4 of the response data = HART revision. 7: Cmd9 is required; "
               "a HART 5/6 device may fail below with RC 64."},
      # Cmd9: request 4 device variable codes (0=PV,1=SV,2=TV,3=QV)
      {"label": "Cmd9 - device vars with status (PV/SV/TV/QV)", "cmd": 9,
       "data": bytes([0x00, 0x01, 0x02, 0x03]),
       "use_long": True,  "master": "primary",
       "delay_pre": 0.4, "delay_post": 0.3,
       "expect_rc": CMD9_RC, "check": _all(_chk_cmd9([0, 1, 2, 3]), _chk_cmd9_status),
       "note": "HART7 Cmd9: request variable codes 0,1,2,3. Each var returns 8 bytes, the last one is its status."},
      {"label": "Cmd9 - just PV (code 0)", "cmd": 9,
       "data": bytes([0x00]),
       "use_long": True,  "master": "primary",
       "delay_pre": 0.4, "delay_post": 0.3, "expect_rc": CMD9_RC, "check": _chk_cmd9([0]),
       "note": "Cmd9 with only PV requested. Minimal variable read."},
      {"label": "Cmd33 - read device variables", "cmd": 33,
       "data": bytes([0x00]),  # slot 0
       "use_long": True,  "master": "primary",
       "delay_pre": 0.4, "delay_post": 0.3, "check": _cp_slots([0]),
       "note": "Cmd33: HART 5/6/7 compatible device variable read."},
      {"label": "Cmd3 - all dynamic vars (baseline)", "cmd": 3, "data": b"",
       "use_long": True,  "master": "primary",
       "delay_pre": 0.3, "delay_post": 0.3, "check": _chk_len(9, 14, 19, 24),
       "note": "Cmd3 as baseline - compare values against Cmd9/33 results."},
    ]
  },

  "14 - Broadcast Address (long frame 00 00 00 00 00)": {
    "description": (
      "HART 7 Broadcast Address = the all-zero 38-bit long frame address.\n"
      "Only identity commands Cmd11/Cmd21 may use it (and answer only if the\n"
      "tag matches); the response must carry the same (broadcast) address.\n"
      "• Cmd0/Cmd1/Cmd6 to the broadcast address: device must stay silent\n"
      "• Cmd11 with the device's tag: response, Cmd0 data\n"
      "• Cmd11 with a wrong tag: no response\n"
      "Note: short polling address 63 is a valid HART 7 polling address (0-63)\n"
      "and is not a broadcast address; it is not tested here."
    ),
    "steps": [
      _discover(),
      _s("Cmd13 - read own tag", 13, expect_rc=0, save_as="orig13"),
      _s("Cmd0 - to broadcast addr (expect NO response)", 0, broadcast=True,
         expect_no_response=True, delay_post=0.5),
      _s("Cmd1 - to broadcast addr (expect NO response)", 1, broadcast=True,
         expect_no_response=True, delay_post=0.5),
      _s("Cmd6 - to broadcast addr (expect NO response)", 6, b"\x00\x01", broadcast=True,
         expect_no_response=True, delay_post=0.5,
         note="A broadcast write would re-address every device on the loop."),
      _s("Cmd11 - broadcast, matching tag", 11, data_from=("orig13", 0, 6), broadcast=True,
         expect_rc=0, save_as="c11_bcast",
         note="Response address must be the broadcast address (same as request)."),
      _s("Cmd11 - broadcast, wrong tag (expect NO response)", 11, WRONG_TAG, broadcast=True,
         expect_no_response=True, delay_post=0.5),
      _s("Cmd11 - own long address, matching tag", 11, data_from=("orig13", 0, 6), expect_rc=0,
         expect_payload=("c11_bcast", 0, 14), payload_slice=[0, 14],
         note="Same identity data as the broadcast answer (bytes 0-13)."),
      _s("Cmd0 - recovery check", 0, expect_rc=0),
    ]
  },

  "15 - Cold Start per Master after Power Cycle (manual)": {
    "manual_only": True,
    "description": (
      "HART 7.3.3: one Cold Start bit per master, both set at power-up;\n"
      "the first response to each master clears that master's bit only.\n"
      "• operator power-cycles the device (CyclePower)\n"
      "• primary: 1st Cmd0 Cold Start set, 2nd clear\n"
      "• secondary: 1st Cmd0 Cold Start still set, 2nd clear\n"
      "Diagnoses: single shared Cold Start bit, bit never set, bit never cleared."
    ),
    "steps": [
      _discover(),
      _cycle_power(),
      _after_reset("Cmd0 primary - Cold Start set"),
      _s("Cmd0 primary - Cold Start clear", 0, expect_rc=0, expect_status_clear=ST_COLD_START),
      _s("Cmd0 secondary - Cold Start still set", 0, master="secondary", expect_rc=0,
         expect_status_set=ST_COLD_START,
         note="Serving the primary master must not clear the secondary master's bit."),
      _s("Cmd0 secondary - Cold Start clear", 0, master="secondary", expect_rc=0,
         expect_status_clear=ST_COLD_START),
    ]
  },

  "16 - Invalid Command Exception Handling": {
    "description": (
      "Injects unimplemented command code to monitor slave's response logic:\n"
      "• Sends invalid Cmd 99\n"
      "• Expects response code 64 ('Command not implemented')\n"
      "• Verifies slave doesn't freeze up under invalid inputs."
    ),
    "steps": [
      _discover(),
      _s("Send Unimplemented Cmd 99 (long frame)", 99, b"", expect_rc=64,
         note="Slave must respond with error code 64, not time out. Long frame: in HART 7 only "
              "Cmd0 may be answered on a short (polling) address."),
      _s("Cmd0 - still alive", 0, expect_rc=0),
    ]
  },

  "17 - Universal Command Conformance (UAL 3.1-3.17)": {
    "description": (
      "What the HART Test System checks for the universal commands (UAL000-UAL048A):\n"
      "• every command implemented; values agree between Cmd1/2/3/9/14/15\n"
      "• writes: echo, read back, counter, missing byte (RC 5), extra byte (accepted)\n"
      "• Cmd6: polling addresses 0, 1, 15, 16, 62, 63; invalid address and mode\n"
      "• Cmd11/21: same identity as Cmd0, silence for a wrong tag\n"
      "• Cmd0: every field valid - fails if the Device ID is 0 (no serial number)\n"
      "• Cmd9 time stamp, ten equal Cmd48 responses, Cmd38 per master\n"
      "• write-protected device: every write must return RC 7 (UAL009)\n"
      "WRITES to the device; polling address, tag, descriptor, date, message, assembly\n"
      "no. and long tag are restored. Poll addr in the GUI must be the device's own."
    ),
    "steps": _ual_steps()
  },

  "18 - NV Persistence across Power Cycle (manual)": {
    "manual_only": True,
    "description": (
      "HART 7 configuration must survive a power loss (CyclePower):\n"
      "• read originals (Cmd12/13/16/20), write new Message, Tag/Descriptor/Date,\n"
      "  Final Assembly Number and Long Tag (Cmd17/18/19/22)\n"
      "• Config Change Counter +4, Config Changed set for both masters\n"
      "• primary clears its Config Changed bit with Cmd38\n"
      "• operator power-cycles the device; Cold Start set proves the restart\n"
      "• after power-up: all values, the counter and the per-master Config Changed\n"
      "  bits (primary clear, secondary set) must be as before\n"
      "• originals restored at the end (the counter keeps counting)"
    ),
    "steps": [
      _discover(),
      _s("Cmd0 secondary - serve secondary once", 0, master="secondary", expect_rc=0),
      _s("Cmd12 - read original message", 12, expect_rc=0, save_as="orig12"),
      _s("Cmd13 - read original tag/descriptor/date", 13, expect_rc=0, save_as="orig13"),
      _s("Cmd16 - read original final assembly number", 16, expect_rc=0, save_as="orig16"),
      _s("Cmd20 - read original long tag", 20, expect_rc=0, save_as="orig20"),
      _s("Cmd0 - counter before", 0, expect_rc=0, save_as="c0_before"),
      _s("Cmd17 - write message", 17, data_from=W_MSG, expect_rc=0, expect_payload=W_MSG),
      _s("Cmd18 - write tag/descriptor/date", 18, data_from=W_C18, expect_rc=0, expect_payload=W_C18),
      _s("Cmd19 - write final assembly number", 19, data_from=W_FAN, expect_rc=0, expect_payload=W_FAN),
      _s("Cmd22 - write long tag", 22, data_from=W_LONG_TAG, expect_rc=0, expect_payload=W_LONG_TAG),
      _s("Cmd0 - counter +4, Config Changed set", 0, expect_rc=0,
         expect_status_set=ST_CONFIG_CHANGED, save_as="c0_written",
         expect_u16={"offset": CCC_OFFSET, "ref": "c0_before", "delta": 4}),
      _s("Cmd38 primary - reset Config Changed (counter check)", 38,
         data_from=("c0_written", CCC_OFFSET, CCC_OFFSET + 2), expect_rc=0,
         expect_status_clear=ST_CONFIG_CHANGED),
      _s("Cmd0 secondary - Config Changed still set", 0, master="secondary", expect_rc=0,
         expect_status_set=ST_CONFIG_CHANGED, delay_post=NV_SAVE_WAIT_S,
         note="Then wait for the EEPROM save to finish."),
      _cycle_power(BEFORE_CANCEL),
      _after_reset("Cmd0 primary after power-up - counter, Config Changed clear",
                   expect_status_clear=ST_CONFIG_CHANGED,
                   expect_u16={"offset": CCC_OFFSET, "ref": "c0_written", "delta": 0},
                   note="Cold Start set = the device really restarted (RAM was cleared)."),
      _after_reset("Cmd0 secondary after power-up - Config Changed still set", master="secondary",
                   expect_status_set=ST_CONFIG_CHANGED,
                   expect_u16={"offset": CCC_OFFSET, "ref": "c0_written", "delta": 0}),
      _s("Cmd12 - message persisted", 12, expect_rc=0, expect_payload=W_MSG),
      _s("Cmd13 - tag/descriptor/date persisted", 13, expect_rc=0, expect_payload=W_C18),
      _s("Cmd16 - final assembly number persisted", 16, expect_rc=0, expect_payload=W_FAN),
      _s("Cmd20 - long tag persisted", 20, expect_rc=0, expect_payload=W_LONG_TAG),
      _s("Cmd17 - restore message", 17, data_from="orig12", expect_rc=0, expect_payload="orig12"),
      _s("Cmd18 - restore tag/descriptor/date", 18, data_from="orig13", expect_rc=0, expect_payload="orig13"),
      _s("Cmd19 - restore final assembly number", 19, data_from="orig16", expect_rc=0, expect_payload="orig16"),
      _s("Cmd22 - restore long tag", 22, data_from="orig20", expect_rc=0, expect_payload="orig20"),
      _s("Cmd38 primary - clear Config Changed", 38, expect_rc=0),
      _s("Cmd38 secondary - clear Config Changed", 38, master="secondary", expect_rc=0,
         delay_post=NV_SAVE_WAIT_S),
    ]
  },

  "19 - NV Persistence of Polling Address (Cmd6, manual)": {
    "manual_only": True,
    "description": (
      "Cmd6 polling address and loop current mode must survive a power cycle.\n"
      "Cmd6/Cmd7 use the long address, so the scenario can always restore\n"
      "the original address even if a step fails.\n"
      "• Cmd6 -> polling address 5 (loop current mode kept enabled)\n"
      "• device answers at 5, not at the configured address\n"
      "• power cycle: still at 5 after power-up; Cmd7 reads 5\n"
      "• original address restored"
    ),
    "steps": [
      _discover("Device must be at the polling address set in the GUI (not 5)."),
      _s("Cmd7 - read original loop configuration", 7, expect_rc=0, save_as="orig7"),
      _s("Cmd6 - polling address 5", 6, data_from=_if_known("orig7", b"\x05\x01"), expect_rc=0,
         expect_payload=b"\x05\x01"),
      {"label": "Cmd0 short addr 5 - answers", "cmd": 0, "data": b"", "use_long": False,
       "master": "primary", "_addr": 5, "delay_pre": 0.3, "delay_post": 0.3,
       "expect_rc": 0},
      {"label": "Cmd0 short configured addr - silent", "cmd": 0, "data": b"", "use_long": False,
       "master": "primary", "delay_pre": 0.3, "delay_post": NV_SAVE_WAIT_S,
       "expect_no_response": True},
      _cycle_power(BEFORE_CANCEL),
      {"label": "Cmd0 short addr 5 after power-up - answers, Cold Start", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary", "_addr": 5,
       "delay_pre": 0.3, "delay_post": 0.3, "expect_rc": 0,
       "expect_status_set": ST_COLD_START, "retries": 20, "retry_delay": 0.5},
      {"label": "Cmd0 short configured addr after power-up - silent", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary", "delay_pre": 0.3,
       "delay_post": 0.3, "expect_no_response": True},
      _s("Cmd7 - polling address 5 persisted", 7, expect_rc=0, expect_payload=b"\x05\x01"),
      _s("Cmd6 - restore original loop configuration", 6, data_from="orig7", expect_rc=0,
         expect_payload="orig7"),
      {"label": "Cmd0 short configured addr - answers again", "cmd": 0, "data": b"",
       "use_long": False, "master": "primary", "delay_pre": 0.3,
       "delay_post": 0.3, "expect_rc": 0},
      _s("Cmd38 primary - clear Config Changed", 38, expect_rc=0),
      _s("Cmd38 secondary - clear Config Changed", 38, master="secondary", expect_rc=0,
         delay_post=NV_SAVE_WAIT_S),
    ]
  },

  "20 - Common Practice Command Conformance (BUOS)": {
    "description": (
      "Common Practice commands, HCF_SPEC-151 sections 7.1-7.72:\n"
      "• Cmd33: 1-4 slots return exactly 6/12/18/24 bytes; unsupported = 250/NaN; RC 5\n"
      "• Cmd50: fixed mapping 0,1,2,3   • Cmd54: 28-byte layout, units = Cmd33, RC 2/5\n"
      "• Cmd41 + Cmd48   • Cmd44: current units only, RC 2/5\n"
      "• Cmd49: echo, counter +1, Cmd14/Cmd54 S/N, RC 5\n"
      "• Cmd59: RC 3/4/5, Cmd0 byte 12\n"
      "• Cmd34-37, 40, 43, 45-47, 51, 108, 109: not implemented in the BUOS (RC 64)\n"
      "Restores the transducer S/N and preamble count, clears Config Changed."
    ),
    "steps": _cp_steps()
  },

  "21 - Data Link Layer Conformance (DLL001-DLL041)": {
    "description": (
      "Data link layer checks of the HART Test System (KIT-192), about 3 minutes:\n"
      "• DLL001: 5 to 29 preambles are answered, fewer than 2 good ones are not\n"
      "• DLL002: only requests (STX) without expansion bytes are answered\n"
      "• DLL003/015/041: frames of other devices are not, even with a request inside\n"
      "• DLL004-007/032: short address only for Cmd0, master and burst bit, other addresses\n"
      "• DLL009/012/014: wrong byte count; bad check byte: 0x88, not executed; extra data\n"
      "• DLL020/035: no byte after the check byte; 5, 10, 18, 20 response preambles (Cmd59)\n"
      "Not covered: parity, framing errors and gaps (DLL010/011/018), burst mode, stress\n"
      "test (DLL039). Reply times: tab Timing / Stats. Restores the preambles.\n"
      "Sends unusual frames: only this device on the loop."
    ),
    "steps": _dll_steps()
  },

  "22 - Tester Regressions (UAL003/011/038/048, CAL033/044)": {
    "description": (
      "The requests with which the HART Test System found faults in V2.32-V2.36:\n"
      "• UAL003C/E: Cmd6 shows Loop Current Fixed in the same reply\n"
      "• UAL011A: Cmd9 with 1-9 codes; RC 30 only from a device that serves 4-7\n"
      "• UAL038A: writing the stored value again is no configuration change\n"
      "• UAL038C: a write sets Configuration Changed for both masters at once\n"
      "• UAL038B: Cmd38 with 1 byte (RC 5) or a wrong counter (RC 9), without data\n"
      "• UAL048B: Cmd48 with 1 byte (RC 5); all bytes back: More Status Available clear\n"
      "• CAL033: Cmd33 codes 251, 255 (RC 2)   • CAL044: Cmd44 foreign units (RC 2)\n"
      "Turns loop current signaling off for a moment: only this device on the loop.\n"
      "Restores the polling address, the loop current mode and the message."
    ),
    "steps": _reg_steps()
  },

  "23 - Power Cycle and Cmd48 Condition Change (manual)": {
    "manual_only": True,
    "description": (
      "The tests of the HART Test System that need an operator:\n"
      "• UAL003D: polling address 5 and the loop current mode survive a power cycle\n"
      "• UAL010: silent without power (an answer: the power was not removed), then\n"
      "  Cold Start set in the first response to each master\n"
      "• UAL038A: Configuration Changed and its counter survive a power cycle\n"
      "• UAL048B/C: a new condition sets More Status Available for both masters;\n"
      "  each master resets its own by sending the Cmd48 data back\n"
      "Condition on the BUOS: no engine speed signal for 30 s, no signal source needed.\n"
      "Restores the polling address and the loop current mode, also after Cancel."
    ),
    "steps": _power_steps()
  },
}


# Teardown of the scenarios that write to the device: from this step on, every
# step is marked "restore" and still runs after ABORT or an operator Cancel
# (ScenarioRunner then skips only the remaining test steps), so the device is
# not left with test values such as polling address 5. A lost frame must not do
# that either: a restore request without an intact answer is sent again, twice at
# most (the first one 20 times if the power may still be off). Then the step fails.
RESTORE_FROM = {
  "11": "Cmd17 - restore message",
  "12": "Cmd18 - restore tag/descriptor/date",
  "17": "[Restore] Cmd6 - original polling address",
  "18": "Cmd17 - restore message",
  "19": "Cmd6 - restore original loop configuration",
  "20": "[Restore] Cmd49 - original transducer S/N",
  "21": "[Restore] Cmd59 - original response preambles",
  "22": "[Restore] Cmd6 - original polling address",
  "23": "[Restore] Cmd6 - original polling address",
}
for _name, _sc in SCENARIOS.items():
  _first = RESTORE_FROM.get(_name.split(" - ")[0])
  if _first:
    _steps = _sc["steps"]
    _i = next(k for k, st in enumerate(_steps) if st["label"] == _first)
    for _st in _steps[_i:]:
      _st.update(restore=True, retries=2)
    if _sc.get("manual_only"):             # after Cancel the power may still be off
      _steps[_i]["retries"] = 20
