# HART Master Simulator

Diagnostic and simulation tool for testing HART slave devices and monitoring protocol exchange. Simulates master controller behaviors to validate field device conformity and physical layer compatibility.

![HART Master Simulator - Frame Log](./docs/screenshots/0_Hart_Master_Simulator__Frame_Log.png)

## Features

- **Test Scenarios**: Ready-made command sequences with PASS/FAIL results, from a cold start to protocol conformance, damaged frames and power cycles.
- **Frame Log**: Every frame sent and received, with the meaning of each byte, the device status and the reply time.
- **Decoded Responses**: Process values, response codes and status bits in plain text.
- **Commands**: Buttons for universal and common practice commands, custom frames for all others.
- **Device Overview**: Identification, process values and loop current of the connected device on one page.
- **Timing Statistics**: Last, shortest and longest reply time of each command.
- **Adjustable Master**: Primary or secondary master, short or long address, number of preambles, timeout.
- **Custom UI Skinning**: Dark theme in a QSS stylesheet.

More details and the list of all scenarios: [docs/Features.md](docs/Features.md)

## Requirements

- Python 3.10 or newer
- Windows (other systems are not tested)
- HART modem on a serial port that switches between sending and receiving by itself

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

Some scenarios write to the device and restore the original values at the end. The [list of scenarios](docs/Features.md#list-of-scenarios) shows which ones.

## Screenshots

The device in the pictures is made up.

### Scenarios

All scenarios with their results and times. The steps of the running or selected scenario are on the right.

![HART Master Simulator - Scenarios](./docs/screenshots/4_Hart_Master_Simulator__Scenarios.png)

### Scenarios in the Frame Log

The end of a run, with the result and the time of each scenario and of the whole run.

![HART Master Simulator - Scenarios in the Frame Log](./docs/screenshots/5_Hart_Master_Simulator__Frame_Log_Scenarios.png)

### Decoded Response

The last answer to a command sent by hand: status bytes, device flags, check byte, reply time and all data fields.

![HART Master Simulator - Decoded Response](./docs/screenshots/1_Hart_Master_Simulator__Decoded_Response.png)

### Common Practice

A button for each command, with a field for its request data. The answer is decoded like that of a universal command.

![HART Master Simulator - Common Practice](./docs/screenshots/7_Hart_Master_Simulator__Common_Practice.png)

### Custom Frame

Any command number with any data bytes, shown as a frame before it is sent. It can also be sent with a wrong check byte.

![HART Master Simulator - Custom Frame](./docs/screenshots/2_Hart_Master_Simulator__Custom_Frame.png)

### Timing / Stats

Last, shortest and longest reply time of each command. Times above the limit of HART (257 ms) are orange.

![HART Master Simulator - Timing / Stats](./docs/screenshots/3_Hart_Master_Simulator__Timing_Stats.png)

### Device

Overview of the connected device. *Live* keeps the process values up to date, *Edit…* changes tag, message and other identification data.

![HART Master Simulator - Device](./docs/screenshots/6_Hart_Master_Simulator__Device.png)

## File Structure

- `hart_master_simulator.py`: Main PyQt5 application with the GUI and the serial interface.
- `lib/`: Scenarios, encoders and decoders of the commands, HART code tables, Device tab.
- `style.qss`: Stylesheet of the dark theme.
- `docs/`: [Features in detail](docs/Features.md), screenshots and helper scripts.
- `tests/`: Tests that need no device.
- `logs/`: Saved frame logs.

## Version History

- **v1.4.0** (2027-01-01): Checks of the HART Test System, time of each scenario.
- **v1.3.0** (2026-12-12): Device tab.
- **v1.2.0** (2026-12-11): Settings can be changed while connected, ABORT restores the device.
- **v1.1.9** (2026-11-14): Common Practice tab, selection of scenarios.
- **v1.0.0** (2026-06-24): First version.

All versions: [CHANGELOG.md](CHANGELOG.md)
