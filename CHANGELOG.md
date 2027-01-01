# Version History

The [releases on GitHub](https://github.com/vengin/hart_master_simulator/releases) have more detailed notes. The scenarios are described in [docs/Features.md](docs/Features.md#list-of-scenarios).

## v1.4.0 (2027-01-01)

- New scenarios with checks of the HART Test System: 21 (data link layer), 22 (regressions) and 23 (power cycle). Scenario 17 (universal commands) checks much more.
- Older scenarios corrected where they demanded what a HART 7 device must not do.
- Time of each scenario and of the whole run, estimated before and measured after it.
- *Timeout* is now the time in which an answer must begin. Before, the whole answer had to fit, and settings below about 0.9 s cut off long answers.
- Stray bytes in front of an answer no longer end the wait for it.
- The window opens wide enough for the names of the scenarios.

## v1.3.0 (2026-12-12)

- Device tab: overview of the connected device, with Refresh, Live and Edit.

## v1.2.0 (2026-12-11)

- *Preambles*, *Master type* and *Timeout* can be changed while connected. Scenarios use the *Timeout* that is set.
- ABORT restores the configuration of the device.
- No manual commands while a scenario runs.
- Response codes in words for each command.
- Cmd6 asks for address and loop current mode.
- The window fits on a 1366x768 screen.
- The Windows taskbar button shows the progress of a run.

## v1.1.11 (2026-11-25)

- Auto-poll: transactions are numbered and every second one is shaded. STOP acts at once.

## v1.1.10 (2026-11-16)

- Scenarios use the number of *Preambles* that is set.
- Numbered scenario lines in the Frame Log.

## v1.1.9 (2026-11-14)

- Common Practice tab: 21 commands with a button, a field for the request data and a decoded answer.
- New scenarios 18 and 19 (configuration after a power cycle) and 20 (common practice commands).
- Scenarios tab with check boxes, RUN SELECTED and an overall result.
- Tests that need no device.

## v1.1.3 (2026-11-10)

- New scenario 17 (universal commands).
- More parts of the window can be resized with the mouse.

## v1.0.0 (2026-06-24)

- First version.
