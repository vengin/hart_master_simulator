"""Report generator (docs/make_hart_test_report.py): the frames of the data link tests, the
statements that depend on the log, and whole documents from logs of the GUI."""
import os
import re
import sys
from types import SimpleNamespace

import pytest

import hart_master_simulator as sim
from lib.scenarios import SCENARIOS
from fake_slave import FakeSlave
from test_gui_smoke import _run_all_in_gui, app, window  # noqa: F401  (fixtures)

docx = pytest.importorskip("docx")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs"))
import make_hart_test_report as report  # noqa: E402

UID = bytes.fromhex("1234567890")
BROADCAST = bytes(5)
OK = b"\x00\x00"                          # response code 0, no status bits
CMD0 = sim.build_long_frame(UID, 0)


def identity(preambles):
  """Data of Cmd0 for a device that sends this number of response preambles (byte 12)."""
  return bytes(12) + bytes([preambles]) + bytes(9)


def reply(request, data, preambles=5):
  f = report.split_frame(request)
  body = bytes([f["delim"] & 0x80 | 6]) + f["addr"] + bytes([f["cmd"], len(data)]) + data
  return b"\xff" * preambles + body + bytes([report.xor(body)])


def parse(tmp_path, *transactions, skipped=""):
  """Steps and header data of a saved log with these (request, response[, result[, label]])."""
  lines = [f"  > Skipped (operator interaction needed, use RUN SELECTED): {skipped}"] if skipped else []
  lines.append("  > ═══ SCENARIO 21 START [1/1]: Data Link Layer ═══")
  for n, step in enumerate(transactions, 1):
    tx, rx, result, label = (*step, *("PASS", f"step {n}")[len(step) - 2:])
    lines.append(f"  >   [{n}] {label}")
    if tx:
      lines += ["──▶ TX  request", "  " + tx.hex(" ").upper()]
    if rx:
      lines += ["◀── RX  response", "  " + rx.hex(" ").upper()]
    lines.append("  >      Result: " + result)
  lines.append("  > ═══ SCENARIO 21 DONE: PASS ═══")
  path = tmp_path / "log.txt"
  path.write_text("\n".join(lines), encoding="utf-8")
  scenarios, meta, _ = report.parse_log(str(path))
  return scenarios[0]["steps"], meta


# ------------------------------------------------------------------ frames
def test_expansion_bytes_lie_between_address_and_command():
  frame = sim.build_long_frame(UID, 3, b"\x01\x02", delimiter=0xC6, expansion=b"\x0a\x0b")
  f = report.split_frame(frame)
  assert (f["expansion"], f["cmd"], f["data"]) == (b"\x0a\x0b", 3, b"\x01\x02")
  assert f["complete"] and f["cs"] == f["cs_calc"]
  rows = [row[:3] for row in report.frame_rows(frame, True)]
  assert ("11–12", "Expansion", "0A 0B") in rows and ("13", "Command", "03") in rows


def test_frame_without_expansion_bytes_has_no_expansion_row():
  assert "Expansion" not in [row[1] for row in report.frame_rows(CMD0, True)]


@pytest.mark.parametrize("delimiter, text", [
  (0x02, "STX, short (polling) address – master to field device"),
  (0x0A, "STX, short (polling) address, physical layer type 1"),
  (0x81, "BACK, long (unique) address"),
  (0x13, "reserved frame type 3, short (polling) address, physical layer type 2"),
  (0xE6, "ACK, long (unique) address, 3 expansion bytes"),
])
def test_delimiter_is_described_by_its_bits(delimiter, text):
  assert report.delimiter_text(delimiter) == text


def test_communication_error_is_named():
  rows = report.frame_rows(reply(CMD0, b"\x88\x00", 5), False)
  assert ("Response code", "88", "136 – communication error: Longitudinal parity error") in [r[1:] for r in rows]


def test_frame_of_a_log_without_preambles():
  frame = CMD0.lstrip(b"\xff")
  assert report.frame_rows(frame, True)[0] == ("–", "Preamble", "–", "not in the log")


CUT = reply(CMD0, OK + identity(5))


@pytest.mark.parametrize("length, last_row", [
  (4, ("0–3", "Incomplete frame", "FF FF FF FF", "no complete frame header")),
  (12, ("0–11", "Incomplete frame", CUT[:12].hex(" ").upper(), "no complete frame header")),
  (13, ("–", "Checksum", "–", "missing, the frame is cut off: 0 of 24 bytes after the byte count")),
  (14, ("–", "Checksum", "–", "missing, the frame is cut off: 1 of 24 bytes after the byte count")),
  (15, ("–", "Checksum", "–", "missing, the frame is cut off: 2 of 24 bytes after the byte count")),
  (len(CUT) - 1, ("–", "Checksum", "–", "missing, the frame is cut off: 24 of 24 bytes after the byte count")),
])
def test_answer_that_is_cut_off(tmp_path, length, last_row):
  steps, _ = parse(tmp_path, (CMD0, CUT[:length], "FAIL - invalid frame"))
  assert (steps[0]["rc"], steps[0]["status"]) == ((0, 0) if length >= 15 else (None, None))
  assert report.frame_rows(CUT[:length], False)[-1] == last_row


def test_step_without_a_request(tmp_path):
  # its data was not known, or it is a prompt for the operator
  steps, _ = parse(tmp_path, (CMD0, CUT), (None, None, "FAIL - no saved value 'orig7' to send"))
  assert (steps[1]["cmd"], steps[1]["rc"], report.variant(steps[1])) == (None, None, "no request")
  assert report.silence_text(steps) == "These steps sent no request (reason in the log): S21-T002."


# ------------------------------------------------------- response preambles
LOST_PREAMBLES = ("The first preambles are lost while the carrier is still starting (test DLL035 of the "
                  "HART Test System, corrected in firmware V2.34). A receiver needs only 2 preambles "
                  "to synchronise (R2), so the frames are valid.")


def test_all_preambles_received(tmp_path):
  cmd59 = sim.build_long_frame(UID, 59, b"\x08")
  steps, _ = parse(tmp_path, (CMD0, reply(CMD0, OK + identity(5), 5)),
                   (cmd59, reply(cmd59, OK + b"\x08", 5)),       # may still have the old number
                   (CMD0, reply(CMD0, OK + identity(8), 8)))
  assert report.preamble_text(steps) == (
    "Every response arrived with all preamble bytes set in the DUT "
    "(Command 0 byte 12 / Command 59): 5 and 8.")


def test_one_preamble_lost_in_most_responses(tmp_path):
  steps, _ = parse(tmp_path, (CMD0, reply(CMD0, OK + identity(5), 4)),
                   (CMD0, reply(CMD0, OK + identity(5), 4)), (CMD0, reply(CMD0, OK + identity(5), 5)))
  assert report.preamble_text(steps) == (
    "Responses carry fewer preamble bytes than the number set in the DUT (Command 0 byte 12 / "
    "Command 59): 4 bytes received for the setting 5; the full count was received in S21-T003. "
    + LOST_PREAMBLES)


def test_several_preambles_lost_in_one_response(tmp_path):
  steps, _ = parse(tmp_path, (CMD0, reply(CMD0, OK + identity(18), 18)),
                   (CMD0, reply(CMD0, OK + identity(18), 18)), (CMD0, reply(CMD0, OK + identity(18), 14)))
  assert report.preamble_text(steps) == (
    "The responses arrived with all preamble bytes set in the DUT (Command 0 byte 12 / Command 59), "
    "except S21-T003: 14 bytes received for the setting 18. " + LOST_PREAMBLES)


def test_more_preambles_than_set(tmp_path):
  steps, _ = parse(tmp_path, (CMD0, reply(CMD0, OK + identity(5), 5)), (CMD0, reply(CMD0, OK + identity(5), 6)))
  assert report.preamble_text(steps) == (
    "Every response arrived with at least the number of preamble bytes set in the DUT (Command 0 byte 12 / "
    "Command 59): 5. More arrived in S21-T002 (6 bytes for the setting 5).")
  steps, _ = parse(tmp_path, (CMD0, reply(CMD0, OK + identity(5), 4)), (CMD0, reply(CMD0, OK + identity(5), 6)))
  assert report.preamble_text(steps) == (
    "Responses carry fewer preamble bytes than the number set in the DUT (Command 0 byte 12 / Command 59): "
    "4 bytes received for the setting 5. More arrived in S21-T002 (6 bytes for the setting 5). " + LOST_PREAMBLES)


def test_log_saved_without_preambles(tmp_path):
  steps, _ = parse(tmp_path, (CMD0.lstrip(b"\xff"), reply(CMD0, OK + identity(5), 0)))
  text = report.preamble_text(steps)
  assert "Show preambles" in text and "fewer" not in text


# ---------------------------------------------------- requests without answer
@pytest.mark.parametrize("request_frame, reason", [
  (sim.build_short_frame(7, 0), "no device at that polling address"),
  (sim.build_short_frame(0, 1), "command other than 0 on the short address"),
  (sim.build_long_frame(BROADCAST, 1), "broadcast address with a command that must not be answered"),
  (sim.build_long_frame(BROADCAST, 11, bytes(6)), "wrong tag"),
  (sim.build_long_frame(UID, 11, bytes(6)), "wrong tag"),
  (sim.build_long_frame(UID, 21, bytes(32)), "wrong tag"),
  (sim.build_long_frame(UID, 0)[:-1] + b"\x55", "bad checksum"),
  (sim.build_long_frame(BROADCAST, 11, bytes(6))[:-1] + b"\x55", "bad checksum on the broadcast address"),
  (sim.build_long_frame(UID, 0, delimiter=0x81), "frame that is not a request"),
  (sim.build_long_frame(UID, 0), "address of another device"),
], ids=lambda value: value if isinstance(value, str) else "")
def test_reason_for_silence(tmp_path, request_frame, reason):
  steps, _ = parse(tmp_path, (request_frame, None, "PASS - silent (expected)"))
  assert report.silence_reason(steps[0]) == reason


def test_requests_without_answer(tmp_path):
  short = [sim.build_short_frame(a, 0) for a in (7, 8)]
  steps, _ = parse(tmp_path, (CMD0, reply(CMD0, OK + identity(5), 5)),
                   (short[0], None, "PASS - silent (no device at this address)"),
                   (short[1], None, "PASS - silent (no device at this address)"),
                   (sim.build_short_frame(0, 1), None, "PASS - silent (expected)"))
  text = ("The other 3 requests were negative tests where silence is the required behaviour "
          "(no device at that polling address, command other than 0 on the short address).")
  assert report.silence_text(steps) == text
  steps, _ = parse(tmp_path, (short[0], None, "PASS - silent (no device at this address)"),
                   (short[1], None, "PASS - silent (no device at this address)"),
                   (sim.build_short_frame(0, 1), None, "PASS - silent (expected)"),
                   (CMD0, None, "FAIL - no response"))
  assert report.silence_text(steps) == text + " These requests need an answer but got none: S21-T004."


# ---------------------------------------------- statements taken from the log
def test_checksum_text(tmp_path):
  bad_request = CMD0[:-1] + bytes([CMD0[-1] ^ 0xFF])
  good, other = CUT, reply(sim.build_long_frame(UID, 1), OK + bytes(5))
  steps, _ = parse(tmp_path, (CMD0, good), (bad_request, None), (None, None, "FAIL - no saved value"))
  assert report.checksum_text(steps) == (
    "Every checksum in the log was re-computed by the report generator, independently of the test tool: "
    "1 of 1 response checksums are valid; 1 request checksums are valid and 1 requests (S21-T002) carry a "
    "deliberately wrong checksum. Every response echoes the command number and the address of its request.")
  steps, _ = parse(tmp_path, (CMD0, good), (CMD0, good[:-1] + b"\x00"), (CMD0, good[:-3]), (CMD0, b"\xff" * 4),
                   (CMD0, other))
  assert report.checksum_text(steps) == (
    "Every checksum in the log was re-computed by the report generator, independently of the test tool: "
    "2 of 5 response checksums are valid (wrong or missing: S21-T002, S21-T003, S21-T004); "
    "5 request checksums are valid and 0 requests (none) carry a deliberately wrong checksum. Every response "
    "echoes the command number and the address of its request, except S21-T005.")


CMD12, CMD17 = sim.build_long_frame(UID, 12), sim.build_long_frame(UID, 17, b"\x11" * 24)
OLD_MESSAGE, NEW_MESSAGE = OK + b"\x22" * 24, OK + b"\x11" * 24
READ_OLD = (CMD12, reply(CMD12, OLD_MESSAGE))
READ_NEW = (CMD12, reply(CMD12, NEW_MESSAGE))
WRITE_NEW = (CMD17, reply(CMD17, NEW_MESSAGE))
WRITE_OLD = (CMD17, reply(CMD17, OLD_MESSAGE))
LOST_WRITE = (CMD17, None, "FAIL - no response")


@pytest.mark.parametrize("log, step", [
  ([READ_OLD, WRITE_NEW, READ_NEW], 0),
  ([(CMD12, None, "FAIL - no response"), READ_OLD, WRITE_NEW], 1),
  ([(CMD12, READ_NEW[1][:-1] + b"\x00"), READ_OLD], 1),         # damaged answer
  ([(CMD17, reply(CMD17, b"\x05\x00")), READ_OLD], 1),           # refused: nothing written
  ([WRITE_NEW, READ_NEW], None),
  ([LOST_WRITE, READ_NEW], None),                               # may have been written
  ([(CMD17, WRITE_NEW[1][:-1] + b"\x00", "FAIL - checksum"), READ_NEW], None),
  ([(CMD17[:-1] + b"\x00", None, "PASS - silent"), READ_OLD], 1),
])
def test_value_before_the_test_wrote_it(tmp_path, log, step):
  steps, _ = parse(tmp_path, *log)
  assert report.value_before(steps, 12) is (None if step is None else steps[step])


@pytest.mark.parametrize("log, text", [
  ([READ_OLD], ""),
  ([READ_OLD, WRITE_NEW, READ_NEW, WRITE_OLD],
   "The values that the test wrote (message) were restored: the last value of each in the log is the first one."),
  ([READ_OLD, WRITE_NEW, LOST_WRITE],
   "The log does not show that these values were restored: message (last seen in S21-T002)."),
  ([WRITE_NEW, WRITE_NEW],
   "The log does not show that these values were restored: message (last seen in S21-T002)."),
])
def test_restored_values(tmp_path, log, text):
  steps, _ = parse(tmp_path, *log)
  assert report.restored_text(steps) == text


def test_every_value_that_the_scenarios_write_is_checked_for_its_restoring():
  written = {st["cmd"] for scenario in SCENARIOS.values() for st in scenario["steps"]
             if "restore" in st["label"].lower() and st.get("cmd", 0) not in (0, 38)}
  assert written == {write for _name, write, _read, _place in report.WRITTEN}


COLD, WARM = b"\x00\x20", b"\x00\x00"
SECOND0 = sim.build_long_frame(UID, 0, b"", 5, "secondary")


@pytest.mark.parametrize("log, text", [
  ([(CMD0, WARM), (CMD0, WARM, "PASS", "[3.10 UAL010] Cmd0")],
   "Step S21-T002 passed. The Cold Start bit (0x20) was not set in any response, so the log does not show "
   "the cold start behaviour."),
  ([(CMD0, COLD), (SECOND0, COLD), (SECOND0, WARM), (CMD0, WARM, "PASS", "[3.10 UAL010] Cmd0"),
    (SECOND0, WARM, "PASS", "[3.10 UAL010] Cmd0")],
   "Steps S21-T004 and S21-T005 passed. The Cold Start bit (0x20) was set only in the first response to the "
   "primary master (S21-T001) and to the secondary master (S21-T002). The log does not show when the DUT was "
   "last powered up, so the cold start behaviour of both masters after a power cycle is not demonstrated."),
  ([(CMD0, WARM), (CMD0, COLD, "FAIL - Cold Start set", "[3.10 UAL010] Cmd0"),
    (CMD0, None, "FAIL - no response", "[3.10 UAL010] Cmd0")],
   "Steps S21-T002 and S21-T003 failed. The Cold Start bit (0x20) was also set after the first response to a "
   "master (S21-T002): the DUT restarted during the run or does not clear the bit."),
])
def test_cold_start_text(tmp_path, log, text):
  steps, _ = parse(tmp_path, *[(tx, data and reply(tx, data + identity(5)), *more) for tx, data, *more in log])
  assert report.cold_start_text(steps) == text


def test_status_bits_of_a_damaged_answer_are_no_evidence(tmp_path):
  steps, _ = parse(tmp_path, (CMD0, CUT), (CMD0, reply(CMD0, COLD + identity(5))[:-1] + b"\x00", "FAIL - checksum"))
  assert "was not set in any response" in report.cold_start_text(steps)


def test_unclassified_variables(tmp_path):
  def cmd54(code, classification):
    tx = sim.build_long_frame(UID, 54, bytes([code]))
    return tx, reply(tx, OK + bytes([code]) + bytes(20) + bytes([classification]) + bytes(6))
  tx = sim.build_long_frame(UID, 54, b"\x07")
  refused = tx, reply(tx, b"\x02\x00")
  steps, _ = parse(tmp_path, cmd54(0, 0), cmd54(1, 0), cmd54(3, 70), cmd54(0, 0), refused, (tx, None))
  assert report.unclassified(steps) == [0, 1]


def test_scenario_description_only_for_unchanged_steps():
  name = next(n for n in SCENARIOS if n.startswith("7 - "))
  labels = [st["label"] for st in SCENARIOS[name]["steps"]]
  logged = lambda labels: {"no": 7, "steps": [{"label": x} for x in labels]}
  assert report.description(logged(labels)) == SCENARIOS[name]["description"]
  assert report.description(logged(labels[:2])) == SCENARIOS[name]["description"]        # aborted run
  assert report.description(logged(labels + ["Cmd0 - removed since"])) is None
  assert report.description({"no": 99, "steps": []}) is None


# --------------------------------------------------------- manual scenarios
def test_manual_scenarios_are_taken_from_the_log(tmp_path):
  names = [n for n, scenario in SCENARIOS.items() if scenario.get("manual_only")]
  _, meta = parse(tmp_path, (CMD0, None), skipped="; ".join(names))
  assert report.manual_scenarios(meta) == [int(n.split()[0]) for n in names]


def test_and_list():
  assert [report.and_list(x) for x in ([], [7], [7, 21], [15, 18, 19])] == ["", "7", "7 and 21", "15, 18 and 19"]


# --------------------------------------------------------------- documents
@pytest.fixture(scope="module")
def template(tmp_path_factory):
  """Stand-in for the Word template, which is not in this repository."""
  d = docx.Document()
  for n in (1, 2):
    d.styles.add_style(f"toc {n}", docx.enum.style.WD_STYLE_TYPE.PARAGRAPH)
  for text in ("", "", "Hardware Architecture Specification", "subtitle", "product"):
    d.add_paragraph().add_run(text)
  for rows, cols in ((5, 2), (2, 4), (2, 4)):
    for row in d.add_table(rows=rows, cols=cols).rows:
      for cell in row.cells:
        cell.paragraphs[0].add_run("x")
    d.add_paragraph()
  d.add_paragraph("Contents")
  path = tmp_path_factory.mktemp("template") / "template.docx"
  d.save(path)
  return str(path)


class DamagedLine(FakeSlave):
  """The first answer to each command is lost, or arrives only in part."""
  def __init__(self):
    super().__init__()
    self.answered = set()

  def write(self, frame):
    n = super().write(frame)
    cmd = report.split_frame(bytes(frame))["cmd"]
    if self.rx_buf and cmd not in self.answered:
      self.answered.add(cmd)
      self.rx_buf = self.rx_buf[:(0, 4, 14, -1)[cmd % 4]]
    return n


@pytest.mark.parametrize("slave_type", [FakeSlave, DamagedLine])
def test_document_of_a_run_all_run(app, window, tmp_path, monkeypatch, template, slave_type):  # noqa: F811
  slave, good = slave_type(), slave_type is FakeSlave
  preambles = good                              # the log of the damaged run has none
  configuration = {k: v for k, v in slave.ram.items() if k not in ("ccc", "ccflag")}
  monkeypatch.setattr(sim.HartMasterSim, "RUN_ALL_GAP_MS", 0)
  window._chk_show_preamble.setChecked(preambles)
  _run_all_in_gui(app, window, slave)
  assert {k: slave.ram[k] for k in configuration} == configuration
  log = tmp_path / "hart_log_20261231_120000.txt"
  log.write_text("\n".join(window._session_log), encoding="utf-8")
  out = tmp_path / "report.docx"
  report.build(SimpleNamespace(log=str(log), template=template, fw="2.37", out=str(out)))
  body = docx.Document(str(out)).element.body
  text = "\n".join(t.text or "" for t in body.iter(report.qn("w:t")))
  scenarios, _meta, _n = report.parse_log(str(log))
  steps = [st for s in scenarios for st in s["steps"]]
  passed = sum(st["result"].startswith("PASS") for st in steps)
  assert (passed == len(steps)) is good
  assert f"Result of the run: {passed} of {len(steps)} steps passed, {len(steps) - passed} failed." in text
  # every step is in the table of its scenario, every request in the table of its command
  ids = re.findall(r"^S\d\d-T\d{3}$", text, re.M)
  assert all(ids.count(st["id"]) == (2 if st["txf"] else 1) for st in steps)
  assert ("the first preamble byte" in text) is preambles
  assert ") were restored: the last value of each in the log is the first one." in text
  assert ("sent no request" in text) is not good
