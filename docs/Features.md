# Features in Detail

The options of the program and the list of all scenarios. For an overview and the screenshots see the [Readme](../Readme.md).

## Connection

The serial port always runs at 1200 baud with 8 data bits, odd parity and 1 stop bit (`8O1`). The settings in this table can also be changed while connected:

| Setting | Values | Meaning |
|---|---|---|
| Preambles | 2 to 30 | Number of preambles in front of each request. Scenarios use it as well, except where the number is part of the test (1, 2, 9 and 21). |
| Master type | primary, secondary | Bit 7 of the first address byte. Scenarios do not use this setting: each of their steps names its master. |
| Timeout | 0.5 to 10 s | Time in which an answer must begin; it is then read to its end. A HART device begins within 0.26 s, so a short Timeout cuts no answer off. It only shortens the wait where no device answers. |
| Address mode | short, long | Polling address (0 to 63) or unique ID. The unique ID is learned from the answer to Cmd0 or entered by hand. Scenarios use the polling address that is set here. |

## Commands and Answers

- **Buttons on the left**: Cmd0 to 3, 6, 11 to 16, 20, 48 and 54. Cmd6, 11 and 54 ask for their data first.
- **Common Practice**: a button for each of 21 commands (33 to 38, 40, 41, 43 to 51, 54, 59, 108 and 109). The request data is entered as decimal numbers; the tooltip of the field names them. Most of these commands change the configuration or the output current of the device.
- **Custom Frame**: any command number (0 to 255) with up to 255 data bytes, entered in hex. *Send bad checksum* sends the frame with a wrong check byte.
- **Auto-Poll**: repeats Cmd0, 1, 2 or 3 every 0.5 to 30 s.
- **Decoded Response**: status bytes, device flags, check byte, reply time and data of the last answer. Response codes are explained in words for each command.
- **Timing / Stats**: last, shortest and longest reply time of each command. Times above 257 ms (28 character times, the limit of HART) are orange.
- **Frame Log**: all frames with the name of each byte. Preambles and timestamps can be switched on, the names off. *Save log…* writes a text file. Bytes between a request and its answer that belong to neither are skipped and named in the log.

## Device Tab

- **Refresh** reads identification, status and process values (Cmd0, 7, 12 to 16, 20, 50, 2 and 3). It also runs by itself when the tab is shown for the first time after connecting.
- **Live** repeats Cmd2 and Cmd3 about once a second while the tab is shown.
- **Edit…** changes tag, descriptor, date, message, final assembly number and long tag. Only the commands with a change are sent, then everything is read again.
- **Traffic** shows the frames of this tab.
- A value that the device does not report is shown as "—", with the reason as tooltip.

## Scenarios

A scenario is a sequence of commands. Each step has a check: response code, status bits, data, number of preambles, or that the device stays silent. A scenario passes if all of its steps pass.

- **RUN SELECTED** runs the ticked scenarios. The selection is saved in `hart_master_simulator_settings.json`.
- **RUN ALL** runs all scenarios that need no operator. This takes about 10 minutes.
- **ABORT** ends the run. What the scenario has written to the device is restored first.
- *Time* is an estimate before the run (`~3:15`) and the measured time after it (`3:18`).
- In the Frame Log each scenario has a line at its start and at its end. The results of all scenarios follow at the end of the run.
- On Windows the taskbar button shows the progress: green, red after a failed step, yellow after ABORT.
- In scenarios marked "(manual)" a dialog tells the operator what to do, for example to remove the power.

**Scenarios that write to the device** read the original values first and restore them at the end, also after ABORT or a lost answer. Only the configuration change counter of the device stays higher. During the run some of them change the polling address (17, 19, 22 and 23) or switch off the loop current signaling (22 and 23). DISCONNECT and closing the window stop at once and restore nothing.

Connect only the device under test to the loop, at least for 21 and 22.

### List of Scenarios

| No. | Scenario | Writes | What it does |
|---|---|---|---|
| 1 | Cold-Start Enumeration (Rockwell style) |  | Start-up of a Rockwell 5094-IF4IHSXT: 20 preambles, Cmd0 with the short and the long address, then Cmd1, 2, 3 and 48. |
| 2 | Preamble Count Sweep (3/5/8/16/20) |  | Cmd0 with different numbers of preambles. |
| 3 | Secondary Master Probe (Emerson Trex) |  | Requests of a secondary master, like those of a handheld communicator. The answer must return the master bit. |
| 4 | Multi-Drop Address Sweep (addr 0–15) |  | Cmd0 at the polling addresses 0 to 15. The device may answer only at its own. |
| 5 | Short/Long Address Interleave |  | Short and long frames in turn. Each answer must have the frame type of its request. |
| 6 | Rapid-Fire Stress (gap/timing) |  | Ten requests with pauses of only 50 ms. Each one must be answered. |
| 7 | Bad Checksum Injection × 3 then Valid |  | Three frames with a wrong check byte, then a valid one. The device must report the communication error and recover. |
| 8 | HART Revision Probe (Cmd0 → check revision byte) |  | The HART revision in the answer to Cmd0 must be 6 or 7. |
| 9 | Full PLC Session (Rockwell + Emerson combined) |  | Session of a primary and then of a secondary master, followed by fast polling. |
| 10 | Identity Read (Cmd12/13/14) |  | Message, tag, descriptor, date and PV information, as read during commissioning. |
| 11 | Write Commands (Cmd17/18/19) - echo, counter, restore | yes | Writes message, tag, descriptor, date and assembly number. Checks echo, stored values and change counter, and requests that are too short. |
| 12 | Configuration Changed per Master + Cmd38 | yes | Each master has its own Configuration Changed bit. Cmd38 may reset only that of its sender and must check the counter. |
| 13 | Device Variable Commands (Cmd9/33) |  | Reads device variables with Cmd9, 33 and 3. |
| 14 | Broadcast Address (long frame 00 00 00 00 00) |  | Cmd0, 1, 6 and 11 to all devices. Only Cmd11 with the right tag may be answered. |
| 15 | Cold Start per Master after Power Cycle (manual) |  | After a power cycle the device must report Cold Start once to each master. |
| 16 | Invalid Command Exception Handling |  | Cmd99 must be answered with "Command not implemented" (64). The device must work normally afterwards. |
| 17 | Universal Command Conformance (UAL 3.1-3.17) | yes | All universal commands: response codes, data, agreement between commands, stored values, requests with a missing or an extra byte. |
| 18 | NV Persistence across Power Cycle (manual) | yes | Message, tag, descriptor, date, assembly number, long tag and Configuration Changed must survive a power cycle. |
| 19 | NV Persistence of Polling Address (Cmd6, manual) | yes | Polling address and loop current mode must survive a power cycle. |
| 20 | Common Practice Command Conformance (BUOS) | yes | Common practice commands, for the command set of one device (see [Other Devices](#other-devices)). |
| 21 | Data Link Layer Conformance (DLL001-DLL041) | yes | Missing and damaged preambles, frame types, addresses, frames of other devices, wrong byte counts and check bytes, number of response preambles. |
| 22 | Tester Regressions (UAL003/011/038/048, CAL033/044) | yes | Single requests with which the HART Test System has found faults. |
| 23 | Power Cycle and Cmd48 Condition Change (manual) | yes | No answer without power, then Cold Start and the stored polling address. A new condition must be reported to both masters. |

### HART Test System

Scenarios 17, 21, 22 and 23 repeat tests of the FieldComm Group HART Test System (KIT-192): data link layer (DLL), universal commands (UAL) and common practice commands (CAL). Each step is named after its test, for example `[UAL038B]`. They help to find faults before the official test, but do not replace it.

Not covered: parity and framing errors inside a frame (DLL010, DLL011), gaps inside an answer (DLL018), long runs (DLL001B, DLL039), DLL040, burst mode and 16-bit command numbers. The reply time (DLL024) is on the Timing / Stats tab.

### Other Devices

The scenarios expect a HART 7 device. 19 of the 23 use only universal commands, which every HART 7 device has. The other four also use optional commands, and some steps were written for one particular device (BUOS):

- **13** needs Cmd33, **21** needs Cmd59 (to change the number of response preambles), **22** needs Cmd33, 44, 49 and 59. On a device without them these steps fail.
- **20** expects the command set of the BUOS: Cmd33, 41, 44, 48, 49, 50, 54 and 59 work, and Cmd34 to 37, 40, 43, 45 to 47, 51, 108 and 109 are not implemented.
- **22** expects that Cmd44 refuses psi, °C and mA.
- **23** works with any condition that the device reports with Cmd48. The hints name the one of the BUOS.

To adapt a scenario, change its steps in `lib/scenarios.py`. The keys of a step are explained at the top of that file.

## Tests and Scripts

- `python -m pytest -q tests` runs the tests (needs `pytest`). They need no device, because a simulated one answers (`tests/fake_slave.py`). `tests/test_emulator.py` runs the scenarios on the firmware of the BUOS and is skipped without it.
- `docs/screenshots.py` retakes the screenshots of the Readme with a made-up device (needs `numpy` and `Pillow`).
- `docs/make_hart_test_report.py` makes a Word test report from a saved log (needs `python-docx`). It is written for the report template of the BUOS, which is not in this repository.
