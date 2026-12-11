# Device tab (Microflex "HART Device Host"-style overview) — design

Date: 2026-12-11 · Branch: `device-host-tab`

## Goal

A new **Device** tab, last in the tab bar, that shows the connected device's
overall state on one screen, laid out like the overview of the Microflex
"HART Device Host" (see `dbg/Microflex HART Device Host.png`), and lets the
user change the writable parameters (Tag, Descriptor, Date, ...).

The simulator is a universal HART master: nothing in the tab is specific to
BUOS. Fields the device does not support show "—" (with the response code in
the tooltip); the rest of the tab still fills in.

Out of scope: Microflex's "Read Device Variables" (Cmd9 slots) and "Trend
Chart" windows; device-specific commands (BUOS Cmd128–136); a version bump;
retaking the `docs/` screenshots (needed at merge: the tab bar gains a label).

## Layout

Toolbar on top, then two columns of panels:

```
[⟳ Refresh]  [☐ Live]     Last read 14:02:31 — 11/11 OK
┌ ID ───────────────────┐ ┌ Loop ─────────────────┐
│ ...            [Edit…]│ │ 4.000 mA   0.0 %  ▕▁▁▁▏│
├ HART ─────────────────┤ ├ PV ───────────────────┤
│ ...            [Edit…]│ │        0 %     [Edit…]│
├ Rev ──────────────────┤ ├ SV ───────── [Edit…] ─┤
├ Status ───────────────┤ ├ TV ───────── [Edit…] ─┤
└───────────────────────┘ └ QV ───────── [Edit…] ─┘
```

The PV/SV/TV/QV panels show their value large with the unit next to it.

## Fields and the commands behind them

| Panel | Field | Read | Write |
|---|---|---|---|
| ID | Type (Expanded Device Type; HART 5: Mfr ID + Device Type) | Cmd0 | — |
| | Manufacturer ID (HART 7: Cmd0 bytes 17–18; older: byte 1, 8-bit) | Cmd0 | — |
| | Tag, Descriptor, Date | Cmd13 | Cmd18 |
| | Message | Cmd12 | Cmd17 |
| | Final Assembly No. | Cmd16 | Cmd19 |
| | Long Tag | Cmd20 | Cmd22 |
| HART | Poll Address, Loop Current Mode | Cmd7 | Cmd6 |
| | Long Address, Device ID, Physical Signaling, Preambles Request | Cmd0 | — |
| | Preambles Response | Cmd0 | Cmd59 |
| | Host Type | left panel "Master type" | — |
| Rev | HART, Device, Software, Hardware | Cmd0 | — |
| Status | Last Device Variable, Config Change Count, Flags, Extended Device Status | Cmd0 | — |
| | Write Protect | Cmd15 | — |
| | Device Status (second status byte of the latest `DEV` reply) | every reply | — |
| Loop | Loop current (mA), % of range, 0–100 % bar | Cmd2 | — |
| PV | Value + unit | Cmd3 | Units: Cmd44 |
| | Variable code | Cmd50 | Cmd51 |
| | Upper / Lower Range + units | Cmd15 | Cmd35 |
| | Damping | Cmd15 | Cmd34 |
| | Transfer Function | Cmd15 | Cmd47 |
| | Alarm Action | Cmd15 | — |
| | Transducer S/N | Cmd14 | Cmd49 |
| SV / TV / QV | Value + unit | Cmd3 | — |
| | Variable code | Cmd50 | Cmd51 |

### Display rules

- IDs are raw hex: Type `0xE78B`, Manufacturer ID `0x61F6`, Flags, Extended
  Device Status and Device Status as `0x..` (Device Status tooltip lists the
  set bits by name).
- Long Address is shown as Microflex does, Expanded Device Type + Device ID
  without masking: `E7 8B 01 23 45`. Tooltip: the bytes actually sent, i.e.
  with the top 2 bits of the first byte replaced by the master and burst bits
  (`A7 8B 01 23 45` for a primary master).
- Device ID: decimal and hex, `74565 (0x012345)`.
- Date: ISO, `2026-11-27`.
- Coded fields (Units, Transfer Function, Alarm Action, Write Protect,
  Physical Signaling) show the name from our tables, or the raw number when
  the code is not in the table.
- Floats: up to 6 significant digits; the "not applicable" NaN (`7F A0 00 00`)
  shows "—".
- A field with no data shows "—"; its tooltip says why (no response yet, no
  response, or the response code text, e.g. "RC 64 Command not implemented").

## Data flow

The tab never touches the port. It asks the main window to send; the main
window puts the request on the existing `HartWorker` queue. All tab traffic
is labelled `DEV …`:

- Refresh reads: `DEV Cmd13 - Read Tag/Descriptor/Date`
- Live reads: `DEV LIVE Cmd3 #12`
- Writes: `DEV Cmd18 - Write Tag/Descriptor/Date`

So the Frame Log, Decoded Response and Timing / Stats tabs show the tab's
traffic like any other, and the worker's port lock keeps it off the bus while
a scenario exchanges frames.

### Addressing

Refresh sends Cmd0 with the left panel's address (short poll address, or long
Unique ID in long mode) and takes the long address from the reply. Every
other request from the tab is a long frame to that address, whatever the left
panel's address mode (HART 6/7 devices only have to answer Cmd0 to a short
frame). The other tabs keep using the left panel's address mode.

### Refresh

1. Drop `DEV` requests still waiting in the worker queue.
2. Send Cmd0.
3. On a valid Cmd0 reply, store the long address and queue the other ten
   reads as long frames: Cmd7, 12, 13, 14, 15, 16, 20, 50, 2, 3.
4. If Cmd0 gets no valid reply, stop; the status line says so
   ("Cmd0: no response").
5. The status line counts the replies:
   `Last read 14:02:31 — 10/11 OK (Cmd14: RC 64 …)`.
6. Pressing Refresh again always starts over, so it cannot get stuck.

Refresh also runs by itself the first time the tab is shown after a connect.

### Live

- Checkbox, off by default. Sends Cmd2 + Cmd3; when the Cmd3 reply (or its
  failure) arrives, sends the next pair. No interval setting: about 1 s per
  update at 1200 baud.
- If no long address is known yet, it runs a Refresh first.
- Pauses while another tab is showing (the checkbox stays ticked) and resumes
  when the Device tab is shown again.
- Switches off on disconnect and when a scenario starts.
- Live frames get the alternating Frame Log background that auto-poll uses.

### Replies

The main window's reply handler runs unchanged, then passes every `DEV` reply
to the tab, including "No response" ones. If a reply has the expected data
length, its fields are filled in (also with warning codes such as RC 8);
otherwise that command's fields show "—" with the status text as tooltip.

The existing main-window behaviour still applies to the tab's traffic: a Cmd0
reply updates the left panel's "Learned" Unique ID, and an accepted Cmd6 moves
the left panel's poll address to the new one.

### Other parts of the app

- Auto-poll keeps working alongside the tab (both just add to the queue).
- The Device tab is disabled while a scenario runs (added to
  `_run_locked_widgets`).
- On disconnect the values stay on screen, the status line says
  "Disconnected" and Live switches off.

## Editing

Each panel with writable fields has an **Edit…** button that opens a modal
dialog filled in with the current values. OK writes only the groups that
changed, one after another (Live paused meanwhile); the status line lists each
write's result; then one Refresh runs, also after a failed write, and Live
resumes if it was on. Cancel sends nothing. The Edit… buttons stay enabled
when the device reports Write Protect, so RC 7 can be seen.

| Dialog | Fields | Write |
|---|---|---|
| ID | Tag (8 chars), Descriptor (16), Date (calendar) | Cmd18 |
| | Message (32 chars) | Cmd17 |
| | Final Assembly No. (0–16 777 215) | Cmd19 |
| | Long Tag (32 chars, Latin-1) | Cmd22 |
| HART | Poll Address (0–63) + Loop Current Mode (Enabled / Disabled) | Cmd6 |
| | Response Preambles (5–20) | Cmd59 |
| PV | Units (drop-down of known units, any code number can be typed) | Cmd44 |
| | Upper / Lower Range, in the selected units (sent after Cmd44) | Cmd35 |
| | Damping (s) | Cmd34 |
| | Transfer Function (drop-down) | Cmd47 |
| | Transducer S/N (0–16 777 215) | Cmd49 |
| SV / TV / QV | Variable Assignments: PV, SV, TV, QV codes (0–255); all three Edit… buttons open this dialog | Cmd51 |

Packed ASCII fields (Tag, Descriptor, Message) upper-case what is typed,
refuse characters Packed ASCII cannot hold (outside 0x20–0x5F after
upper-casing) and enforce the maximum length while typing.

## Files

- `lib/hart_tables.py` (new, no Qt): `UNIT_CODES`, `ALARM_SELECTION`,
  `WRITE_PROTECT`, `DEVICE_STATUS_BITS` moved out of
  `hart_master_simulator.py`, which imports them back under the same names
  (no behaviour change). Needed because `lib/` cannot import the main script.
  Also the Physical Signaling names (Common Table 10: 0 Bell 202 Current,
  1 Bell 202 Voltage, 2 RS-485, 3 RS-232).
- `lib/device_model.py` (new, no Qt): `DeviceState`;
  `apply_reply(state, cmd, payload, status_text)`; write encoders for
  Cmd 6, 17, 18, 19, 22, 34, 35, 44, 47, 49, 51, 59; display formatting.
  Reuses `lib/hart_codec.py` (Packed ASCII, date, Latin-1) and
  `lib/hart_cp.py` (`TRANSFER_FUNCTIONS`, `NAN_BYTES`).
- `lib/device_tab.py` (new, Qt): the panels, Edit… dialogs and the
  Refresh / Live / write sequencing. Talks to the main window only through a
  send callback and `on_reply()`.
- `hart_master_simulator.py` (about 50 lines): create the tab; a
  `_send_device()` helper (short or long frame); pass `DEV` replies to the
  tab; add the tab to `_run_locked_widgets`; band Live frames; stop Live on
  disconnect / scenario start; Refresh on first show after a connect.
- `Readme.md`: short "Device tab" section.

## Tests

- `tests/test_device_model.py`: parsing of every read command, including a
  short payload, an error response code and a HART 5 Cmd0; encoding of every
  write (Packed ASCII, date, floats, value limits).
- `tests/test_device_tab.py`, off-screen against `tests/fake_slave.py`:
  Refresh fills every panel; editing the Descriptor changes the slave and the
  re-read shows it; a command the slave does not support (e.g. Cmd34) shows
  its response code; Live keeps cycling and stops when unticked and on
  disconnect.
- The existing suite (`pytest tests`) still passes.
