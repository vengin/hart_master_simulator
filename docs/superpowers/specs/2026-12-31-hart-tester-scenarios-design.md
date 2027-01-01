# HART Test System tests as scenarios — design

Date: 2026-12-31 · Approved in conversation (design as proposed, plus the
board emulator for testing)

Plan: `docs/superpowers/plans/2026-12-31-hart-tester-scenarios.md`

## Goal

Catch on the bench, before a KIT-192 run, what the FieldComm HART Test System
would find on the BUOS. Source: `dbg/BUOS_HART_Compliance_Summary_V2.35-V2.37_2026-12-30.docx`
("the report"). A pre-check, not a replacement for the tester.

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
answer: a test value is written only if the original was read before, ABORT lets
an answer that has begun arrive, and restore steps are never cut short and are
repeated until the device answers. DISCONNECT and closing the window stop at once.
A step without a response code of its own requires RC 0.

- **Fix 3, 5, 6, 7, 8, 9, 10, 12, 13** for the reasons above; names unchanged.
- **17, tightened:** long address except for Cmd0; response codes, read-back
  data, echo, status bits, and agreement between commands (Cmd1/2/3/9/14/15);
  invalid, short and long requests; a zero Device ID fails (UAL014).
- **21 - Data Link Layer (DLL002/003/004/009/012/035):** every frame type and
  physical layer type without expansion bytes (only STX answered), a request
  embedded in a frame with expansion bytes, short-address rule, bad check byte
  (0x88, command not executed, silence on broadcast), 5/10/18 response
  preambles.
- **22 - Tester regressions (UAL/CAL):** the requests behind UAL003C/E,
  UAL011A, UAL038A/B/C, UAL048B, CAL033 and the missing CAL044 steps.
- **23 - Power cycle and Cmd48 condition change (manual):** UAL003D, UAL010,
  UAL038A, UAL048C. Power off and power on are separate prompts with a silence
  check between them, because the V2.37 run failed UAL010 when the power was
  not removed. The condition change comes last, so Cancel there loses nothing
  else. The condition on the BUOS is "no engine speed signal", which comes 30 s
  after power-up without a signal: no signal source is needed.

The report generator (`docs/make_hart_test_report.py`) had fixed sentences that
the new scenarios make wrong (manual scenarios, required silence, response
preambles); it now takes them from the log, also from one with missing or cut-off
answers. "Restored" is a comparison of the first and the last value in the log, not
a claim. A scenario whose steps have changed since the log was recorded is reported
without its description, because the present one describes other steps.

## Limits

- Expectations come only from the report and the firmware notes. What DLL002
  expects for an STX frame *with* expansion bytes is not documented (the
  tester stopped at 0x0A), so it is not tested.
- UAL003A: boundary addresses 0, 1, 15, 16, 62, 63 instead of all 64.
- DLL010/011 (parity/framing errors inside a frame) are left out: unreliable
  over a USB adapter, and the emulator does not model line errors.
- 21 and 22 disable loop current signaling or send malformed frames: one
  device on the loop, bench use. On the BUOS the 4-20 mA output is unaffected.
- Not checked: requests to the long address of another device, and the slave
  time-out (256 ms). A reply on a PC can be late because the PC is busy, so a check
  would fail correct devices; the Timing / Stats tab shows slow replies.
- The emulator passes bytes, not a modulated signal: it cannot show the lost
  preambles of DLL035. On the bench the modem decides what arrives.

## Testing

- `tests/fake_slave.py` follows the documented V2.37 behaviour; each old fault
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
