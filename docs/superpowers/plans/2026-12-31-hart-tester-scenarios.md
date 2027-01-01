# HART Test System Scenarios Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Run the FieldComm HART Test System checks that found BUOS faults as scenarios of the simulator, and make the existing scenarios agree with firmware V2.32 and later.

**Architecture:** Scenarios stay lists of step dicts in `lib/scenarios.py`; `ScenarioRunner` / `evaluate_step` get a few new keys. `tests/fake_slave.py` follows V2.37 with each old fault selectable, and a new test module runs every scenario on the real firmware in the board emulator, in virtual time.

**Tech Stack:** Python 3, PyQt5, pyserial, pytest; board emulator `solar481/dev/buos_src/emu` (compiled firmware).

**Spec:** `docs/superpowers/specs/2026-12-31-hart-tester-scenarios-design.md`

## Global Constraints

- 2-space indentation; names of scenarios 1-20 unchanged (the settings file and logs refer to them).
- Expected device behaviour comes only from the compliance report and the firmware notes; undocumented tester expectations are not tested.
- Every step label of 17, 21, 22, 23 carries the tester's test ID.
- A scenario that writes restores the original values at the end, also after ABORT / Cancel (`RESTORE_FROM`).
- No version bump, no new screenshots, no commit or push (not requested).
- The tests write nothing into the firmware tree except the emulator's own build output (`emu/build`, ignored by git), which the emulator renews by itself when a source is newer.

## Review Focus

1. The device already holds a scenario's test values (an earlier run was cut off): writes must still be real changes and the counter checks must pass. → Task 3, 6
2. A Cmd48 condition is active from the start (normal on a bench without a speed signal), or already confirmed by one master: 17, 22, 23 must pass. → Task 4, 6, 7
3. The device is not at polling address 0: 17, 21, 22, 23 must pass and end at the original address. → Task 4-7
4. ABORT with 18 response preambles or loop current signaling off, Cancel at any prompt of 23: original values restored. → Task 5-7
5. A half-duplex modem echoes the request, also malformed frames with an embedded request: silence is still recognised. → Task 5

---

### Task 1: Engine - frame options and new checks

**Files:** Modify `hart_master_simulator.py` (frame builders, step-key comment, `STEP_EXPECT_KEYS`, `resolve_ref`, `evaluate_step`, `ScenarioRunner.run/_exchange`, hint in `_on_scenario_step_result`). Test: `tests/test_simulator.py`.

**Interfaces - Produces:**
- `build_short_frame(..., delimiter=0x02, expansion=b"")`, `build_long_frame(..., delimiter=0x82, expansion=b"")`: 0-3 expansion bytes after the address, their count in delimiter bits 6-5, `ValueError` above 3.
- Step keys: `delimiter`, `expansion`; `timeout` (seconds, can only shorten the run's timeout); `save_status_as` (bytes `[response code, device status]`); `expect_comm_error` (exact communication status, reply without data); `expect_preambles` (exact count). The two `expect_*` keys make a step strict.
- A ref (`data_from`, `expect_payload`, ...) may also be a callable `(saved) -> bytes`. `resolve_ref` raises `KeyError(name)`; both callers word the message.

- [x] **Step 1: Write the failing tests**
  - `test_frame_builders_delimiter_and_expansion_bytes`: `build_long_frame(uid, 0, b"\x01", 5, "primary", delimiter=0x86, expansion=b"\xaa\xbb")` = `FF*5, C6, addr, AA BB, 00, 01, 01, check byte`; 4 expansion bytes raise `ValueError`.
  - `test_eval_expect_comm_error`: 0x88 without data passes; 0x90, 0x88 with data, RC 0 and no reply fail, the last with `"0x88"` in the reason; a comm error without the key still fails.
  - `test_eval_expect_preambles`: 5 of 5 passes, 3 of 5 fails.
  - `test_ref_may_be_a_callable`, `test_missing_saved_value_is_named` (reason contains the missing name for str, tuple and callable refs).
  - `test_runner_step_timeout_only_shortens`: `hart_exchange` gets `min(step timeout, run timeout)`.
  - `test_runner_saves_status`: `saved["st"] == bytes([rc, st2])`.
- [x] **Step 2:** `python -m pytest -q tests/test_simulator.py` → the new tests fail.
- [x] **Step 3: Implement.** An empty expected value is shown as `(none)`. The hint "Conformant slave must silently discard corrupted frames" goes; the general "got a response" hint points to the step's note.
- [x] **Step 4:** the same command → all pass.

### Task 2: Fake device follows V2.37

**Files:** Modify `tests/fake_slave.py`. Test: `tests/test_simulator.py`.

**Interfaces - Produces:** `FakeSlave(cond=0)` (Cmd48 byte 0), `power_off()` / `power_on()`, `device_id`, and the faults below. Behaviour: "Firmware behaviour" in the compliance report sections 2-4 and `CHANGES_V2.34_DLL.md`.

| Fault | Old behaviour |
|---|---|
| `phys_type_dropped`, `answers_non_stx`, `embedded_frame_answered` | delimiter handling (DLL002, DLL003) |
| `short_any_cmd` | any command answered on a short address (DLL004) |
| `bad_check_silent`, `bad_check_executed`, `bad_check_broadcast` | bad check byte (DLL009/012) |
| `lost_preambles` | 2 response preambles missing (DLL035) |
| `late_status` | status built before the command (UAL003C/E, UAL038C) |
| `counter_on_same_value` | every write raises the counter (UAL038A) |
| `c38_short_accepted`, `c38_rc9_with_counter` | UAL038B |
| `c9_rc30_8_slots`, `frozen_timestamp` | UAL011A, UAL011C |
| `c33_ff_accepted` | CAL033 |
| `c48_no_msa`, `c48_short_rc14`, `c48_confirm_clears_both` | UAL048B/C |
| `zero_device_id` | UAL014 |

- [x] **Step 1: Write the failing test** `test_fake_slave_follows_v237`: the exact request/reply pairs of the report (Cmd6 `00 00` → status 0x08; Cmd9 9 codes → RC 0, 8 slots; Cmd17 same value → counter unchanged; Cmd33 `FF*4` → RC 2, BC 2; Cmd38 1 byte → RC 5, wrong counter → RC 9, both BC 2; Cmd48 1 byte → RC 5, 14 matching bytes → status 0x10 cleared for that master only; short Cmd1 silent; bad check byte → 0x88, BC 2).
- [x] **Step 2:** run it → fails. **Step 3:** implement. **Step 4:** it passes; only the scenarios fixed in tasks 3 and 4 still fail.

### Task 3: Fix scenarios 3, 5-10, 12, 13

**Files:** Modify `lib/scenarios.py`, `tests/test_simulator.py`, `tests/test_gui_smoke.py`.

**Interfaces - Produces:** `_other(name, value)`: ref giving `value`, or `value` with bit 0 of its first byte toggled if the saved response `name` already equals it (still valid packed ASCII / Latin-1).

- [x] **Step 1: Write the failing tests:** `STRICT` = every scenario number; `test_only_cmd0_uses_the_short_address` over all scenarios (exception: steps that expect silence); 12 in the restore tests; `test_scenario_passes_when_test_values_are_already_stored` for 11, 12, 18; `DETECTS += ("7", "bad_check_silent"), ("7", "bad_check_executed")`.
- [x] **Step 2:** run → these fail. **Step 3: Implement:** long address except for Cmd0 (3, 5, 8, 9, 10, 13); 5 alternates short Cmd0 with long Cmd0/1/3; 6 starts with a discover step; 7 expects 0x88; 13 requests `00`; 12 writes `_other("orig13", NV_C18)` and restores it (`RESTORE_FROM["12"]`); 11 and 18 write through `_other`. **Step 4:** pass.

### Task 4: Scenario 17 checks what the tester checks

**Files:** Modify `lib/scenarios.py` (`_ual_steps` and its helpers), `tests/test_simulator.py`.

- [x] **Step 1: Write the failing tests:** 17 passes on a conformant device, with `cond=0x02`, and at polling address 7; restores everything; on a write-protected device only the short polls at a new address fail; `DETECTS` for 17: `zero_device_id`, `frozen_timestamp`, `cmd9_no_timestamp_pad`, `missing_cmd48`, `wrong_master_bit`.
- [x] **Step 2:** run → fail. **Step 3: Implement** per spec: write-protect code first; original values re-read, never assumed; per UAL number the reads, the write with echo, read-back, one missing byte (RC 5) and one extra byte (accepted); UAL001 and UAL011B compare values with a tolerance of 2 % of span; UAL003A at 0, 1, 15, 16, 62, 63; UAL048A ten equal replies. Then drop what nothing uses any more (`_u`, `_save`, `_data_from`). **Step 4:** pass.

### Task 5: Scenario 21 - Data Link Layer

**Files:** Modify `lib/scenarios.py` (`_dll_steps`, `SCENARIOS`, `RESTORE_FROM["21"]`), `tests/test_simulator.py`.

- [x] **Step 1: Write the failing tests:** passes on a conformant device, with both echo kinds and at polling address 7; `test_dll002_covers_all_delimiters_without_expansion_bytes` (64 different delimiters, exactly the 8 STX ones expect an answer); restores after ABORT at 18 preambles; `DETECTS` for 21: the eight delimiter, short-address, check-byte and preamble faults of task 2.
- [x] **Step 2:** run → fail. **Step 3: Implement.** Silent steps wait 0.6 s (slave time-out 256 ms). DLL003: long ACK frame with 1, 2, 3 expansion bytes whose data is a complete long Cmd0 request to this device. **Step 4:** pass.

### Task 6: Scenario 22 - UAL/CAL regressions

**Files:** as task 5 (`_reg_steps`, `RESTORE_FROM["22"]`).

- [x] **Step 1: Write the failing tests:** passes with `cond` 0 and 0x02, with `cond` confirmed by one master before, at polling address 7, and with its test message already stored; restores after ABORT with loop current signaling off; `DETECTS` for 22: `late_status`, `counter_on_same_value`, `c38_short_accepted`, `c38_rc9_with_counter`, `c38_clears_both`, `c9_rc30_8_slots`, `c33_ff_accepted`, `c44_any_unit`, `c48_short_rc14`, `c48_confirm_clears_both` (with `cond=0x02`).
- [x] **Step 2:** run → fail. **Step 3: Implement** the requests listed in the spec. **Step 4:** pass.

### Task 7: Scenario 23 - power cycle and condition change (manual)

**Files:** as task 5 (`RESTORE_FROM["23"]`, `"manual_only": True`).

The three prompts start with "Remove power", "Restore power" and "Change a condition". The condition on the BUOS is "no engine speed signal": 30 s after power-up without a signal.

- [x] **Step 1: Write the failing tests:** an operator callback that acts on the prompt text (power off, power on, change `cond`) → passes; a prompt answered without removing the power fails the silence step; no condition change → fails exactly the UAL048 steps after the prompt; Cancel at each prompt restores the polling address; `DETECTS` for 23: `no_c6_persistence`, `shared_cold_start`, `no_cold_start`, `c48_no_msa`, `c48_confirm_clears_both`.
- [x] **Step 2:** run → fail. **Step 3: Implement.** **Step 4:** pass.

### Task 8: All scenarios on the real firmware

**Files:** Create `tests/emu_port.py`, `tests/test_emulator.py`.

**Interfaces - Produces:** `load_emulator()`, `EmulatedBoard(buos_emu, identity=True, speed_hz=0)` (serial-port API of the runner, `operator(text)`), `BoardClock(emu)` (replaces `sim.time`). Firmware tree: env `BUOS_SRC`, default `../solar481/dev/buos_src`; the module is skipped if the tree or its built emulator is missing.

- [x] **Step 1: Write the tests:** each scenario on a powered, programmed unit; operator prompts act on the emulator (`power_off`, `power_on`, `set_speed`). V2.37 (the firmware tree since 2026-12-31) fails nothing; V2.36 fails exactly `[UAL038B] Cmd38 - counter -2`, `[UAL038B] Cmd38 - counter +1` (22) and `[UAL048B] Cmd48 - 1 byte` (22, 23).
- [x] **Step 2:** run → fix the scenario or the test until this holds; a firmware behaviour that contradicts the report is reported, not hidden.

### Task 9: Documentation, report generator, settings

**Files:** Modify `Readme.md`, `lib/scenarios.py` and `hart_master_simulator.py` (key lists), `lib/hart_rc.py` (Cmd48: 14), `docs/make_hart_test_report.py` (expansion bytes in `split_frame`, delimiters, and the statements about manual scenarios, required silence and response preambles taken from the log), `hart_master_simulator_settings.json` (the three new names ticked). Create `tests/test_report.py`.

- [x] **Step 1:** save a RUN ALL log of the GUI on the emulated V2.37 board, run the unchanged generator on it → note what is wrong. **Step 2:** tests for that, then the change. **Step 3:** run again on this log and on the V2.30 log → true statements for the new one, the old one keeps its own.

### Task 10: Review fixes

One independent review of the whole change (19 findings, each checked against the code before it was fixed). Test-first; order as in the review.

**Files:** Modify `hart_master_simulator.py`, `lib/scenarios.py`, `docs/make_hart_test_report.py`, `tests/`. Create `tests/test_restore.py`.

**Interfaces - Produces:** `hart_exchange(port, frame, timeout_s, stop_evt=None, hurry_evt=None)`: `stop_evt` ends the exchange at once, `hurry_evt` only once no answer has begun after 306 ms. `ScenarioRunner`: `_skip_evt` (ABORT / Cancel: only the restore steps are left), `_stop_evt` (disconnect: nothing is sent any more). `_if_known(name, value)`: a ref that needs the saved original.

- [x] **Lost answers, ABORT, Cancel** leave no test value in the device: test values depend on the saved original; restore steps are not interrupted and are repeated without an answer, twice at most (after a power cycle for up to 45 s).
- [x] **Faulty devices that passed:** RC 0 is the default; HART revision, Cmd9 / 12 / 13 / 14 data, short writes that are stored (UAL003E), More Status Available without a Cmd48 bit (FP 3540).
- [x] **Correct devices that failed:** scenario 20 with loop current signaling off or its test serial number stored; scenario 23 if OK came later than 18 s after the power-up (now 23 s; the prompt asks for 15 s).
- [x] **Report generator:** logs with missing or cut-off answers; statements that the log does not support.
- [x] **Emulator tests:** firmware that does not compile is an error, not a skip.
- Left as it is: a write-protected device fails the polling address steps of 17 (the BUOS has no write protection); slave time-out and requests to another long address are named as not covered.

### Task 11: Verification

- [x] Full test suite, in parallel parts → all pass.
- [x] V2.33 firmware (scratch copy): 21 and 22 fail where the tester failed (0x0A; UAL003C/E, 011A, 038A/B/C, 048B, CAL033); the emulator has no modem, so DLL035 cannot show.
- [x] V2.37 (firmware tree): every scenario passes. V2.36 (scratch copy): only the steps named in task 8 fail.
- [x] Real-time runs of 17, 21 and 22 over the emulator's TCP port: silent steps, duration.
- [x] Remove `tests/__pycache__/`; `git status` shows only the intended files.

### Task 12: Firmware V2.38 and the second report

The report of 2026-12-31 has a DLL test matrix (Appendix C) that says what every test sends, and firmware V2.38 answers later (first preamble about 47 ms after the request). Checked first, without any change: all 582 tests pass on V2.38; the UAL and CAL results are the same as in the first report, so 17, 22 and 23 stay as they are.

**Files:** Modify `hart_master_simulator.py`, `lib/scenarios.py` (`_dll_steps`), `hart_master_simulator_settings.json` (new name of 21), `docs/make_hart_test_report.py`, `tests/`, `Readme.md`, the spec.

**Interfaces - Produces:** step key `frame` (ref: the exact bytes to send, preambles included; `cmd`, `use_long`, `master` describe the expected answer). `request_start(sent)`: index of the delimiter in sent bytes. `stray_bytes(raw, request)`; `parse_response()["trailing"]`. Report: `split_frame(raw, is_req)` with `lead` and `rest`, `has_preambles(steps)`, `examples(cmd, steps)`. The label names of task 5 are replaced.

- [x] **Reception:** stray bytes between request and answer do not end it and are named in the result (`MAX_STRAY_BYTES`, `NO_ANSWER_S`); tests with a port that delivers bytes at given times.
- [x] **Offline device:** reads byte by byte like the firmware; one named fault for each new DLL test, and `DETECTS` shows that 21 finds it.
- [x] **Scenario 21:** 260 steps from the test matrix; a test compares the frames with the matrix, others count the 88 delimiters and the 40 answers of DLL035.
- [x] **Report generator:** bytes in front of and behind a frame, wrong byte counts, burst bit, Cmd255, reasons for silence; DLL035 is no longer described as corrected in V2.34. Old logs: only four lines of the report change.
- [x] **Review fixes** (one independent review): echo without its first bytes; response preambles only changed if they can be restored; DLL032 relative to the device's own polling address; a normal Cmd1 after every ignored frame of DLL001C/D/F and DLL004; the time-out is for the start of an answer (`MAX_ANSWER_S`); inaccurate sentences.
- [x] **Verification:** full test suite; RUN ALL in the GUI on the emulated V2.38 and V2.37 (all pass), V2.36 (only the steps named in task 8 fail) and V2.33 (in 21 only the six DLL002 steps that the tester failed); real-time runs of 21 (200 s) and of 22 with the shortest time-out; reports of these logs and of the three bench logs.
