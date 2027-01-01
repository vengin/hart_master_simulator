# HART Test System tests as scenarios — design

Date: 2026-12-31 · Approved in conversation (design as proposed, plus the
board emulator for testing) · Updated the same day for firmware V2.38

Plan: `docs/superpowers/plans/2026-12-31-hart-tester-scenarios.md`

## Goal

Catch on the bench, before a KIT-192 run, what the FieldComm HART Test System
would find on the BUOS. Source: `dbg/BUOS_HART_Compliance_Summary_V2.35-V2.38_2026-12-31.docx`
("the report"; the first version of this design used the one of 2026-12-30 for V2.37).
A pre-check, not a replacement for the tester.

Not a goal: burst mode, 16-bit commands and the other tests the tester aborts
as not applicable; a version bump; retaking screenshots.

## What was found first

The 20 existing scenarios were run on the real V2.36 firmware in the board
emulator (`solar481/dev/buos_src/emu`). Ten fail, and in every case the
scenario is wrong, not the firmware:

| Scenarios | Reason |
|---|---|
| 3, 5, 6, 8, 9, 10, 13, 17 | send commands other than Cmd0 on a short address; since V2.32 only Cmd0 is answered there (DLL004) |
| 7 | expects silence after a bad check byte; since V2.32 the device answers with communication status 0x88 (DLL009/012) |
| 12 | rewrites the stored values and expects a configuration change; since V2.35 only a real change counts (UAL038A) |

17 also accepts any well-formed reply in most steps, even an error code; so do
1-10 and 13.

## Approaches

1. **Scenarios plus a few new step keys (chosen).** The tests become ordinary
   steps in `lib/scenarios.py`, visible and runnable in the GUI like the rest.
   Costs a few new keys in `ScenarioRunner` / `evaluate_step`.
2. A separate command-line script, like the bench harness. No change to the
   engine, but a second tool, not in the GUI, its log not usable by the report
   generator.
3. Copy the tester's own scripts. Not possible: the report does not contain
   them, and the DLL test specification is not on this PC.

## Scenarios

Every step label starts with the tester's test ID. Scenarios that write
restore the original values at the end, also after ABORT, Cancel or a lost
answer: a test value is written only if the original was read before and can be
written back, ABORT lets an answer that has begun arrive, and restore steps are never
cut short and are sent up to 3 times until the device answers (the first one up to 21
times if the power may still be off). If it never answers, the step fails. DISCONNECT and
closing the window stop at once.
A step without a response code of its own requires RC 0.

- **Fix 3, 5, 6, 7, 8, 9, 10, 12, 13** for the reasons above; names unchanged.
- **17, tightened:** long address except for Cmd0; response codes, read-back
  data, echo, status bits, and agreement between commands (Cmd1/2/3/9/14/15);
  invalid, short and long requests; a zero Device ID fails (UAL014).
- **21 - Data Link Layer Conformance (DLL001-DLL041):** most tests of the DLL suite
  that apply to the BUOS, as Appendix C of the report describes them (see Limits for
  the others): request preambles (DLL001A/C/D/E/F), delimiters (DLL002), frames of
  other devices, also with a request inside (DLL003/015/041), addresses
  (DLL004/007/032), master and burst bit (DLL005/006), byte count, check byte and
  surplus data (DLL009/012/014), a byte after the answer (DLL020), response
  preambles (DLL035). 260 steps, 130 of them expect silence, about 3 minutes.
  Fewer repetitions than the tester's: 10 answers per preamble setting instead of 100,
  9 false preamble values instead of 255, 7 commands on the short address instead of 255.
  The silence on a broadcast Cmd11 with a bad check byte is not in the report; it is what
  the firmware does, because every device on the loop would answer otherwise.
- **22 - Tester regressions (UAL/CAL):** the requests behind UAL003C/E,
  UAL011A, UAL038A/B/C, UAL048B, CAL033 and the missing CAL044 steps.
- **23 - Power cycle and Cmd48 condition change (manual):** UAL003D, UAL010,
  UAL038A, UAL048C. Power off and power on are separate prompts with a silence
  check between them, because the V2.37 run failed UAL010 when the power was
  not removed. The condition change comes last, so Cancel there loses nothing
  else. The condition on the BUOS is "no engine speed signal", which comes 30 s
  after power-up without a signal: no signal source is needed.

The tests of 21 need frames that the frame builders cannot make (bytes in front of the
preambles, a wrong byte count, two frames in one). Their steps give the bytes to send
(`frame`); `cmd`, `use_long` and `master` then only describe the expected answer.

The report generator (`docs/make_hart_test_report.py`) had fixed sentences that
the new scenarios make wrong (manual scenarios, required silence, response
preambles); it now takes them from the log, also from one with missing or cut-off
answers. "Restored" is a comparison of the first and the last value in the log, not
a claim. A scenario whose steps have changed since the log was recorded is reported
without its description, because the present one describes other steps.

## Firmware V2.38

V2.38 changes only the reply timing: 45 ms of silence after the request, then 2-3 ms of
carrier; the first preamble comes about 47 ms after the request (V2.34-V2.37: about
20 ms). No scenario depended on the old timing. But the reason for the change, bytes
that a receiver records after its own request, showed a weakness of the simulator: a
stray byte followed by 50 ms of silence ended the reception before the answer came.
Now only an answer that has begun, or a time in which none may begin any more, ends it.
The stray bytes are named in the result; they are no fault of the device. A false 0xFF
directly in front of the answer cannot be told from a preamble and counts as one.

The later answer also made an old weakness worse: the time-out of the GUI was for the
whole answer, so below about 0.9 s it cut off long answers of a correct device. Now it is
the time within which the answer must begin.

## Limits

- Expectations come only from the report and the firmware notes; the DLL test
  specification and the tester's log files are not on this PC.
- DLL002: 88 of the 256 delimiters. Frames that are no requests are sent only
  without expansion bytes.
- UAL003A: boundary addresses 0, 1, 15, 16, 62, 63 instead of all 64.
- DLL010/011 (parity/framing errors inside a frame) are left out: unreliable
  over a USB adapter, and the emulator does not model line errors. So are DLL018
  (gaps inside an answer), the long runs DLL001B and DLL039, and DLL040 (content
  unknown). The preambles of ordinary answers (DLL017) are checked in the DLL035 steps.
- 21 and 22 disable loop current signaling or send malformed frames: one
  device on the loop, bench use. On the BUOS the 4-20 mA output is unaffected.
- Not checked: the slave time-out (256 ms, DLL024). A reply on a PC can be late
  because the PC is busy, so a check would fail correct devices; the Timing / Stats
  tab shows slow replies.
- The emulator passes bytes, not a modulated signal: it cannot show lost or additional
  preambles (DLL035). On the bench the modem decides what arrives; the one of the BUOS
  bench received V2.38's preambles exactly (report, section 11). The tester's own
  receiver adds a false one after its requests, which that modem does not: only a tester
  run confirms DLL035.

## Testing

- `tests/fake_slave.py` follows the documented V2.38 behaviour; each old fault
  is a named fault, and a test shows that a scenario detects it.
- `tests/test_restore.py`: a line that takes real transmission times and garbles
  colliding frames, and a device with unusual settings. Nothing may be changed after
  any lost answer, or after ABORT or Cancel at any step.
- `tests/test_emulator.py` runs every scenario on the real firmware in virtual
  time (seconds). Skipped where the firmware tree or the compiler is missing;
  firmware that does not compile is an error. V2.36 must fail exactly the steps
  V2.37 fixes (UAL038B wrong counter, UAL048B 1 byte).
- `tests/test_report.py`: the statements one by one, and a whole document from the
  log of a RUN ALL run, once good and once with lost and cut-off answers.
- Once, by hand: V2.33 firmware, which must fail where the tester failed.

## Left to the builder

Step wording, delays, tolerances for comparing live values, helper names.
