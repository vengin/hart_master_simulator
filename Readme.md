# HART Master Simulator

Diagnostic and simulation tool for testing HART slave devices and monitoring protocol exchange. Simulates master controller behaviors to validate field device conformity and physical layer compatibility.

## Features

- **Diagnostic Scenarios**: Pre-configured sequences ranging from standard cold-start enumeration to stress testing and invalid command injection.
- **Scenarios tab**: scenario list with a checkbox per row (Check All / Clear All); RUN SELECTED runs the ticked scenarios, RUN ALL runs every automatic one. Each run shows an overall PASS/FAIL plus a result per scenario. On start the ticked set is read from `hart_master_simulator_settings.json` next to the script (the repository includes this file) and every change is saved back to it; without the file no scenario is ticked. In the Frame Log every scenario is framed by `═══ SCENARIO 11 START [17/17]: <title> ═══` and `═══ SCENARIO 11 DONE: ... ═══`. On Windows the taskbar button shows the progress of the whole run: green while it passes, red after the first failed step, yellow after ABORT. A clean PASS hides it; FAIL and ABORT stay visible until the next run.
- **Checked results**: steps can require response codes, Device Status bits, response data (also compared with earlier responses) and Config Change Counter deltas; per-master (primary/secondary) checks of Configuration Changed, Cold Start and Cmd38. Stray bytes that arrive between the request and the answer are skipped and named in the log; only a false 0xFF directly in front of the answer cannot be told from a preamble and counts as one.
- **HART Test System checks** (17, 21, 22, 23): what the FieldComm Group HART Test System (KIT-192) checks and found on the BUOS, to be run on the bench before a tester run. Each step is named after the test it comes from, e.g. `[UAL038B] ...`. Firmware V2.38 passes all of them in the board emulator; that says nothing about the response preambles (DLL035), because the emulator has no modem that could lose or add one. A pre-check, not a replacement for the tester. Original values are restored at the end, also after ABORT or a lost answer. DISCONNECT and closing the window stop at once and restore nothing. Only one device on the loop.
  - 17 - universal commands (UAL000-UAL048A): response codes, data and agreement between commands; writes with echo, read-back, a missing and an extra byte. A unit without a serial number (Device ID 0) fails `[UAL014]`.
  - 21 - data link layer (DLL001-DLL041, about 3 minutes): requests with up to 29, missing or damaged preambles; frame type, physical layer type and expansion bytes in the delimiter; requests hidden in frames of other devices; addresses, master bit and burst bit; wrong byte count, bad check byte, more data than needed; 40 answers with 5, 10, 18 or 20 response preambles. Not covered: parity and framing errors inside a frame (DLL010/011), gaps inside an answer (DLL018), burst mode, 16-bit command numbers, the long runs (DLL001B, DLL039), DLL040 (content unknown), and the reply time (DLL024; the Timing / Stats tab shows it).
  - 22 - regressions: the requests behind the faults found in V2.32-V2.36 (UAL003C/E, UAL011A, UAL038A/B/C, UAL048B, CAL033) and CAL044.
  - 23 - manual: power removed and restored (UAL003D, UAL010, UAL038A), new Cmd48 condition (UAL048B/C). The condition on the BUOS is "no engine speed signal": it comes 30 s after power-up without a signal, no signal source is needed.
- **Power-cycle scenarios** (15, 18, 19, manual): Cold Start per master (15) and NV persistence of the configuration (18) and polling address (19). The operator power-cycles the device (CyclePower). Cmd42 is not used: the HART test specifications (HCF_TEST-003 rev 5.1, HCF_TEST-004 rev 7.0) replaced every Device Reset with CyclePower. Cold Start proves the restart; original values are restored. RUN ALL skips these scenarios and 23; tick them and use RUN SELECTED.
- **Common Practice commands**: "Common Practice" tab with every command of HCF_SPEC-151 sections 7.1-7.72 that the spec folder covers (Cmd33-59, 108, 109): request data entered as text, responses decoded (`lib/hart_cp.py`). Scenario 20 checks the BUOS implementation (Cmd33/41/44/48/49/50/54/59; Cmd34-37, 40, 43, 45-47, 51, 108, 109 must answer RC 64) and restores the transducer serial number and preamble count.
- **Device tab**: one-screen overview of the connected device, laid out like the Microflex HART Device Host: ID, HART, Rev and Status panels on the left; Loop, PV, SV, TV, QV on the right. **Refresh** reads Cmd0 with the address selected on the left, then Cmd7, 12, 13, 14, 15, 16, 20, 50, 2 and 3 as long frames to the address Cmd0 returned; the status line counts the answers (`Last read 14:02:31 — 11/11 OK`) and is coloured by the result (green all OK, amber some failed, red no device). Refresh also runs by itself the first time the tab is shown after a connect. **Live** repeats Cmd2 + Cmd3 (loop current, PV–QV), about once a second at 1200 baud; it pauses while another tab is shown and switches off on disconnect and when a scenario starts. The **Traffic** panel below (can be hidden) lists the tab's own frames: time, TX / RX and the frame bytes without preambles; TX blue, RX green, no response or a wrong checksum red. A field the device does not answer shows "—" with the reason (e.g. the response code) as tooltip. The ID panel's **Edit…** writes Tag/Descriptor/Date (Cmd18), Message (Cmd17), Final Assembly No. (Cmd19) and Long Tag (Cmd22) — only the groups that changed — and then reads everything again. Its traffic shows in the Frame Log with `DEV` labels; the tab is locked while a scenario runs.
- **Configurable Physical Layer Parameters**: Supports adjustable preamble counts, parity selection (`8O1`), and exact 1200 baud timing. The GUI "Preambles" value applies to manual commands and to every scenario step, except where the count is part of the test: scenarios 1 and 9 send 20 preambles (Rockwell-style host), scenario 2 sweeps 3/5/8/16/20 and scenario 21 sets its own count (0 to 29) in many steps. "Timeout" is the time within which an answer must begin; it is then read to its end, however long it is. A HART device begins within 0.26 s, so that even the smallest Timeout (0.5 s) cuts no answer off: it only shortens the wait where no device answers, e.g. at the 15 unused addresses of scenario 4.
- **Dual-Master Simulation**: Toggle between primary and secondary master: bit 7 of the (first) address byte (1 = primary, 0 = secondary); the delimiter is `0x02`/`0x82` for both.
- **Robust Address Validation**: Supports both short (polling address 0) and long (unique-ID) addressing schemes.
- **Custom UI Skinning**: Integrated QSS styling for dark-mode workspace execution.

## File Structure

- `hart_master_simulator.py`: Main PyQt5 application, serial interface worker thread, and GUI logic.
- `lib/`: helper modules, imported by the GUI, the tests and the report generator (no PyQt except `device_tab.py`):
  - `scenarios.py`: Dictionary definitions containing step-by-step diagnostic test routines (step keys documented at the top of the file and in `ScenarioRunner`).
  - `hart_codec.py`: HART Packed ASCII / Date / Latin-1 encoding shared by the GUI and the scenarios.
  - `hart_cp.py`: Common Practice command table, request encoders and response decoders (Cmd33-59, 108, 109).
  - `hart_rc.py`: command-specific response code texts (from the HART command specifications).
  - `hart_tables.py`: HART code tables (units, alarm selection, write protect, device status bits, physical signaling).
  - `device_model.py`: Device tab model: replies to field values and display text, write requests of the Edit dialog.
  - `device_tab.py`: the Device tab (PyQt5 widget and Edit dialog).
- `tests/`: offline tests (no serial port): `fake_slave.py` models the HART 7 device, `test_simulator.py` runs every scenario against it and against fault-injected variants, `test_restore.py` checks that no test value stays in the device after lost answers, ABORT or Cancel, `test_gui_smoke.py` runs scenarios through the GUI off-screen, `test_device_model.py` / `test_device_tab.py` test the Device tab, `test_report.py` the report generator (needs `python-docx`). Run with `python -m pytest -q tests`.
  - `test_emulator.py` runs every scenario on the real BUOS firmware, compiled into the board emulator of the solar481 repository (`dev/buos_src/emu`), in virtual time (`emu_port.py`). It looks for the firmware in `../solar481/dev/buos_src` or in the folder that the environment variable `BUOS_SRC` names, and is skipped if it is not there; the emulator is built with `setuptools` and the MSVC Build Tools. Firmware that does not compile is an error, not a skip.
- `style.qss`: StyleSheet providing unified dark theme across interface components.
- `docs/screenshots/`: GUI screenshots used below.
- `docs/`: maintenance scripts:
  - `make_hart_test_report.py`: generates the BUOS HART functional test report (BUOS-FTR-001, .docx) from the saved log of a RUN ALL run (with "Show preambles" ticked before the run, or the report cannot show the response preambles); the log file is embedded in Appendix A. For an old log, use the repository version that recorded it: a scenario whose steps have changed since is reported without its description. Needs `python-docx` and the template `docs/BUOS-HWAS-001_HWArchitecture_RevA_2026-11-12.docx` (not in the repository; `--template` to use another). `python docs/make_hart_test_report.py --log "logs/<log>.txt" --fw X.YY [--out <file.docx>]`; document number, revision, date and author are set in the `DOC` dict at the top of the script.
  - `retitle.py`: updates the window-title version in all screenshots (see *Releasing a new version*). Needs `numpy` and `Pillow`.
  - `device_screenshot.py`: retakes the Device tab screenshot with a made-up demo device (no real device data), in the window frame of the Frame Log screenshot. Needs `numpy` and `Pillow`.
  - `png_min.py`: lossless PNG re-encoder (smallest RGB PNG, pixel-identical); `python docs/png_min.py docs/screenshots/*.png`. Needs `numpy` and `Pillow`.
- `logs/`: frame logs saved from the GUI (Save Log).

## Requirements

```bash
pip install PyQt5 pyserial

```

## Usage

```bash
python hart_master_simulator.py

```

1. Select active COM port.
2. Connect.
3. Run individual commands or scenarios.
4. Analyze output and status.


## Releasing a new version

1. Change the version in `setWindowTitle("HART Master Simulator  vX.Y.Z")` in `hart_master_simulator.py`
   and in `TOOL` in `docs/make_hart_test_report.py`.
2. Run `python -m pytest -q tests`.
3. Run `python docs/retitle.py` (add `--dry-run` to only check). It reads the new version from
   `hart_master_simulator.py` (fallback: `--version X.Y.Z`), lets Windows draw the new title in a
   temporary window and pastes it over the old title in every screenshot. The old version is found
   from the git history (or given with `--old X.Y.Z`); a screenshot is only changed if its title is
   pixel-identical to that old title rendered the same way, and nothing but the title changes.
   Needs Windows at 100 % scaling with the light title bar; don't use mouse/keyboard while it runs.
   Screenshots whose content changed still have to be retaken.
   If the Device tab changed, first run `python docs/device_screenshot.py` (it copies the old title,
   which retitle.py then updates).
4. Commit and tag (`git tag vX.Y.Z`).

## Screenshots

<b>Hart Master Simulator - Frame Log:</b>
![Hart Master Simulator - Frame Log](./docs/screenshots/0_Hart_Master_Simulator__Frame_Log.png)

<b>Hart Master Simulator - Decoded Response:</b>
![Hart Master Simulator - Decoded Response](./docs/screenshots/1_Hart_Master_Simulator__Decoded_Response.png)

<b>Hart Master Simulator - Custom Frame:</b>
![Hart Master Simulator - Custom Frame](./docs/screenshots/2_Hart_Master_Simulator__Custom_Frame.png)

<b>Hart Master Simulator - Timing Stats:</b>
![Hart Master Simulator - Timing Stats](./docs/screenshots/3_Hart_Master_Simulator__Timing_Stats.png)

<b>Hart Master Simulator - Scenarios:</b>
![Hart Master Simulator - Scenarios](./docs/screenshots/4_Hart_Master_Simulator__Scenarios.png)

<b>Hart Master Simulator - Scenarios in Frame Log:</b>
![Hart Master Simulator - Scenarios in Frame Log](./docs/screenshots/5_Hart_Master_Simulator__Frame_Log_Scenarios.png)

<b>Hart Master Simulator - Device (demo device, Live):</b>
![Hart Master Simulator - Device](./docs/screenshots/6_Hart_Master_Simulator__Device.png)
