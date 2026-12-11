# Device tab Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A "Device" tab (last in the tab bar) that shows the connected HART device's state like the Microflex HART Device Host overview and writes the editable parameters.

**Architecture:** A Qt-free model (`lib/device_model.py`) turns reply payloads into a `DeviceState`, formats fields and encodes writes. A Qt widget (`lib/device_tab.py`) shows the panels, runs Refresh / Live / write sequences and talks to the main window only through callbacks and `on_reply()`. The main window sends the tab's requests on the existing `HartWorker` queue (label prefix `DEV `) and forwards the replies.

**Tech Stack:** Python 3, PyQt5, pyserial, pytest (off-screen Qt via `tests/conftest.py`), `tests/fake_slave.py`.

**Spec:** `docs/superpowers/specs/2026-12-11-device-host-tab-design.md`

## MVP scope (user request, 2026-12-11)

Build the MVP first; the rest stays in this plan as phase 2.

- **In:** Task 1; Task 2; Task 3 limited to Cmd17/18/19/22 (`build_write`, `plan_writes` with the groups 18, 17, 19, 22, `result_text`, `packed_ascii_ok`); Task 4 (overview + Refresh, no Live checkbox); Task 5 limited to the ID panel's Edit… (`IdDialog`, `apply_edits`) with `setMaxLength` only — bad characters are reported by `build_write`'s `ValueError` in the status line instead of validators; Task 7.
- **Phase 2:** Live and everything else in Task 6 (incl. Refresh on first show after connect); HART / PV / Variable Assignments dialogs and the writes Cmd6, 34, 35, 44, 47, 49, 51, 59; `PackedAsciiValidator` / `Latin1Validator`.
- Tests of the deferred parts are dropped from the MVP tasks; Review Focus lines 2 (`test_unchanged_dialogs_plan_no_writes` for `IdDialog` only), 4 (`test_refresh_twice_counts_once`, `test_worker_error_unsticks` move into Task 4) and 1 stay; line 3 (Cmd6) and the validator part of line 5 move to phase 2.

## Global Constraints

- No new dependencies. 2-space indentation, like the existing files.
- `lib/hart_tables.py` and `lib/device_model.py` import no Qt.
- Every request from the tab has a label starting `DEV `; Live labels are exactly `DEV LIVE Cmd2 #<n>` / `DEV LIVE Cmd3 #<n>`.
- The Device tab is the last tab, title `Device`. Other tabs, the left panel and the window title (`HART Master Simulator  v1.2.0`) stay unchanged; no version bump; `docs/*.png` untouched.
- Missing data shows `—` (U+2014) with the reason as tooltip.
- Work on branch `device-host-tab`. Before every commit run `git diff --cached --stat` (the user stages own files) and commit only this task's paths: `git commit -m "..." -- <paths>`.
- Test command: `python -m pytest -q tests`. Baseline before Task 1: `192 passed`.

## Review Focus

- Device at a non-zero poll address, or left panel in long mode with a typed Unique ID: Refresh's Cmd0 must go to that address and the rest as long frames → Task 4 `test_refresh_at_poll_address_5_uses_long_frames`.
- Edit dialog opened and closed with OK without changes: nothing is written (packed text compared case- and padding-blind, floats compared as float32) → Task 3 `test_plan_writes_ignores_case_padding_and_float32`, Task 5 `test_unchanged_dialogs_plan_no_writes`.
- Poll address written via Cmd6: the following Refresh must reach the device at its new address → Task 5 `test_poll_address_write_follows_device`.
- Refresh pressed again while one runs, or the worker failing mid-sequence ("Port not open"): the tab must not stay busy or double-count → Task 6 `test_refresh_twice_counts_once`, `test_worker_error_unsticks`.
- Text the device cannot store (lower case → upper-cased; `{`, `é` in Packed ASCII; `€` in Long Tag; too long) must be refused in the dialog, never sent → Task 3 `test_build_write_rejects`, Task 5 `test_validators`.

---

### Task 1: Shared code tables in `lib/hart_tables.py`

**Files:**
- Create: `lib/hart_tables.py`
- Modify: `hart_master_simulator.py` (remove `UNIT_CODES` ~l.71-94, `DEVICE_STATUS_BITS` ~l.107-116, `ALARM_SELECTION` / `WRITE_PROTECT` ~l.567-572; add the import)
- Test: `tests/test_device_model.py` (new)

**Interfaces:**
- Produces: `lib.hart_tables.UNIT_CODES`, `DEVICE_STATUS_BITS`, `ALARM_SELECTION`, `WRITE_PROTECT` (moved verbatim, comments included) and new `PHYSICAL_SIGNALING = {0: "Bell 202 Current", 1: "Bell 202 Voltage", 2: "RS-485", 3: "RS-232"}`. `hart_master_simulator` keeps the same module-level names via `from lib.hart_tables import ...`.

- [ ] **Step 1: Write the failing test** in `tests/test_device_model.py` (module docstring: offline tests of `lib/device_model.py` and `lib/hart_tables.py`; same `sys.path` setup as `tests/test_simulator.py`):

```python
import hart_master_simulator as sim
from lib import hart_tables

def test_tables_shared_with_main_script():
  assert sim.UNIT_CODES is hart_tables.UNIT_CODES
  assert sim.DEVICE_STATUS_BITS is hart_tables.DEVICE_STATUS_BITS
  assert sim.ALARM_SELECTION is hart_tables.ALARM_SELECTION
  assert sim.WRITE_PROTECT is hart_tables.WRITE_PROTECT
  assert hart_tables.UNIT_CODES[57] == "%" and hart_tables.WRITE_PROTECT[251] == "None"
  assert hart_tables.PHYSICAL_SIGNALING[0] == "Bell 202 Current"
```

- [ ] **Step 2: Run it** — `python -m pytest -q tests/test_device_model.py` → FAIL (`No module named 'lib.hart_tables'`).
- [ ] **Step 3: Create `lib/hart_tables.py`** (docstring: HART Common Tables shared by the GUI and lib modules, no Qt) and move the four tables; import them in `hart_master_simulator.py` next to the other `lib` imports.
- [ ] **Step 4: Run** `python -m pytest -q tests` → `193 passed`.
- [ ] **Step 5: Commit** — `git commit -m "HART code tables moved to lib/hart_tables.py (shared with the Device tab)" -- lib/hart_tables.py hart_master_simulator.py tests/test_device_model.py` (after `git add` of the new files).

---

### Task 2: Model — reading replies (`lib/device_model.py`)

**Files:**
- Create: `lib/device_model.py`
- Test: `tests/test_device_model.py`

**Interfaces:**
- Consumes: `lib.hart_tables` (Task 1); `lib.hart_codec.decode_packed_ascii`; `lib.hart_cp.TRANSFER_FUNCTIONS`, `NAN_BYTES`.
- Produces:
  - `READS: list[tuple[int, str]]` — Refresh order and labels: `(0, "DEV Cmd0 - Read Unique Identifier")`, `(7, "DEV Cmd7 - Read Loop Configuration")`, `(12, "DEV Cmd12 - Read Message")`, `(13, "DEV Cmd13 - Read Tag/Descriptor/Date")`, `(14, "DEV Cmd14 - Read PV Transducer Info")`, `(15, "DEV Cmd15 - Read Device Info")`, `(16, "DEV Cmd16 - Read Final Assembly Number")`, `(20, "DEV Cmd20 - Read Long Tag")`, `(50, "DEV Cmd50 - Read Dynamic Variable Assignments")`, `(2, "DEV Cmd2 - Read Loop Current + %")`, `(3, "DEV Cmd3 - Read Dynamic Variables")`.
  - `FIELDS: dict[int, tuple[str, ...]]` — field keys per read command:
    - 0: `type, manufacturer, long_address, device_id, phys_signaling, preambles_req, hart_rev, device_rev, software_rev, hardware_rev, flags, preambles_resp, last_dv, config_change_count, ext_status`
    - 7: `poll_address, loop_mode` · 12: `message` · 13: `tag, descriptor, date` · 14: `transducer_sn`
    - 15: `alarm, transfer_function, range_units, upper_range, lower_range, damping, write_protect`
    - 16: `final_assembly` · 20: `long_tag` · 50: `pv_code, sv_code, tv_code, qv_code` · 2: `loop_ma, loop_pct`
    - 3: `pv_value, pv_unit, sv_value, sv_unit, tv_value, tv_unit, qv_value, qv_unit`
  - `@dataclass DeviceState`: `values: dict[str, object]`, `missing: dict[str, str]` (key → reason), `unique_id: bytes | None = None` (5 bytes as sent in frames: byte 0 masked with 0x3F), `device_status: int | None = None`.
  - `apply_reply(state: DeviceState, cmd: int, payload: bytes, status_text: str) -> bool` — True if the payload had the command's minimum length (0: 12 and byte 0 == 254; 7: 2; 12: 24; 13: 21; 14: 3; 15: 16; 16: 3; 20: 32; 50: 4; 2: 8; 3: 9). On True it sets the values it can and puts the rest of that command's keys in `missing` (Cmd0 bytes past the end: `"not in the Cmd0 reply (<n> bytes)"`; SV/TV/QV absent from Cmd3: `"not in the Cmd3 reply"`). On False every key of the command goes to `missing` with `status_text`. Cmd0 success also sets `state.unique_id = bytes([p[1] & 0x3F, p[2]]) + p[9:12]`.
  - Stored value types: `date` = `(year, month, day)`; `long_address` = 5 unmasked bytes `p[1:3] + p[9:12]`; `manufacturer` = `(p[17] << 8) | p[18]` if the payload has ≥ 19 bytes, else `p[1]`; floats as Python floats (NaN kept); strings with trailing spaces (and NUL for the long tag) stripped; codes as ints.
  - `display(state: DeviceState, key: str, master_type: str = "primary") -> tuple[str, str]` — `(text, tooltip)` per the spec's display rules: never read → `("—", "not read yet")`; in `missing` → `("—", reason)`; NaN → `("—", "not applicable (NaN)")`; floats `f"{v:.6g}"`; `damping` adds `" s"`; `upper_range`/`lower_range` add `" " + unit name of range_units`; unit keys and coded keys (`alarm`, `transfer_function`, `write_protect`, `phys_signaling`) → name or `str(code)`, tooltip `f"code {code}"`; `type` `0x%04X`; `manufacturer` `0x%04X` if > 0xFF else `0x%02X`; `flags`, `ext_status`, `device_status` `0x%02X` (device_status tooltip: set bit names from `DEVICE_STATUS_BITS` joined by ", ", or `"no bits set"`); `device_id` `"74565 (0x012345)"`; `long_address` `"E7 8B 01 23 45"`, tooltip `"Sent as A7 8B 01 23 45 (primary master)"`; `date` `"2026-11-27"`; `loop_mode` `Enabled`/`Disabled`.
  - `wire_address(long_address: bytes, master_type: str) -> bytes` — first byte `(0x80 if primary else 0x00) | (b0 & 0x3F)`, rest unchanged.

- [ ] **Step 1: Write the failing tests** (helpers `f32 = lambda v: struct.pack(">f", v)`; `C0 = bytes([254, 0xE7, 0x8B, 5, 7, 1, 29, 5 << 3, 0, 0x01, 0x23, 0x45, 5, 3, 0x00, 0x89, 0, 0x61, 0xF6, 0x61, 0xF6, 1])`):
  - `test_cmd0_hart7_fields`: `apply_reply(s, 0, C0, "Success")` is True; display texts: `type` `0xE78B`, `manufacturer` `0x61F6`, `long_address` `E7 8B 01 23 45`, `device_id` `74565 (0x012345)`, `phys_signaling` `Bell 202 Current`, `software_rev` `29`, `hardware_rev` `5`, `config_change_count` `137`; `display(s, "long_address", "secondary")[1] == "Sent as 27 8B 01 23 45 (secondary master)"`; `s.unique_id == bytes([0x27, 0x8B, 1, 0x23, 0x45])`.
  - `test_cmd0_hart5_reply`: `C0[:12]` → True; `manufacturer` text `0xE7`; `display(s, "preambles_resp") == ("—", "not in the Cmd0 reply (12 bytes)")`; unique_id as above.
  - `test_cmd0_without_254_is_unusable`: `bytes(12)` → False, `s.unique_id is None`, `display(s, "type")[0] == "—"`.
  - `test_failed_command_marks_its_fields`: after a good Cmd14, `apply_reply(s, 14, b"", "RC 64 Command not implemented")` is False and `display(s, "transducer_sn") == ("—", "RC 64 Command not implemented")`.
  - `test_not_read_yet`: `display(DeviceState(), "tag") == ("—", "not read yet")`.
  - `test_strings_and_date`: Cmd13 `encode_packed_ascii("BUOS_481", 6) + encode_packed_ascii("SOME DESCRIPTOR", 12) + bytes([27, 11, 126])` → `tag` `BUOS_481`, `descriptor` `SOME DESCRIPTOR`, `date` `2026-11-27`; Cmd12 `encode_packed_ascii("BUOS HART7 SLAVE DEVICE DEMO", 24)` → that text; Cmd20 `b"ABC" + bytes(29)` → `ABC`.
  - `test_cmd15_codes_and_units`: `bytes([0, 0, 57]) + f32(120) + f32(0) + f32(0) + bytes([251, 250, 0])` → `alarm` `High`, `transfer_function` `Linear`, `upper_range` `120 %`, `lower_range` `0 %`, `damping` `0 s`, `write_protect` `None`; with alarm byte 99 → `display(s, "alarm") == ("99", "code 99")`.
  - `test_cmd3_values_units_nan`: `f32(4) + bytes([57]) + f32(0) + bytes([57]) + f32(90) + bytes([57]) + f32(10) + bytes([52]) + f32(0.0109)` → `pv_value` `0`, `sv_value` `90`, `tv_value` `10`, `qv_value` `0.0109`, `qv_unit` `h`; first 9 bytes only → `display(s, "sv_value") == ("—", "not in the Cmd3 reply")`; `f32(4) + bytes([250]) + NAN_BYTES` → `display(s, "pv_value") == ("—", "not applicable (NaN)")`.
  - `test_small_commands`: Cmd2 `f32(4) + f32(0)` → `loop_ma` `4`, `loop_pct` `0`; Cmd7 `bytes([0, 1])` → `poll_address` `0`, `loop_mode` `Enabled`; Cmd50 `bytes([0, 1, 2, 3])` → `qv_code` `3`; Cmd16 `bytes(3)` → `final_assembly` `0`.
  - `test_device_status_display`: `s.device_status = 0x40` → `("0x40", "Configuration changed")`.
- [ ] **Step 2: Run** `python -m pytest -q tests/test_device_model.py` → FAIL (`No module named 'lib.device_model'`).
- [ ] **Step 3: Implement** `READS`, `FIELDS`, `DeviceState`, `apply_reply`, `display`, `wire_address` in `lib/device_model.py` (module docstring: Qt-free model of the Device tab). One parser per command in a dict keyed by command number, each returning `{key: value}`.
- [ ] **Step 4: Run** `python -m pytest -q tests/test_device_model.py` → all pass.
- [ ] **Step 5: Commit** — `"Device tab model: replies to DeviceState, display formatting"` with `lib/device_model.py tests/test_device_model.py`.

---

### Task 3: Model — writes (`lib/device_model.py`)

**Files:**
- Modify: `lib/device_model.py`
- Test: `tests/test_device_model.py`

**Interfaces:**
- Consumes: Task 2's `DeviceState`; `lib.hart_codec.encode_packed_ascii`, `encode_date`, `encode_latin1`.
- Produces:
  - `WRITE_LABELS: dict[int, str]` — `6: "DEV Cmd6 - Write Polling Address"`, `17: "DEV Cmd17 - Write Message"`, `18: "DEV Cmd18 - Write Tag/Descriptor/Date"`, `19: "DEV Cmd19 - Write Final Assembly Number"`, `22: "DEV Cmd22 - Write Long Tag"`, `34: "DEV Cmd34 - Write PV Damping"`, `35: "DEV Cmd35 - Write PV Range Values"`, `44: "DEV Cmd44 - Write PV Units"`, `47: "DEV Cmd47 - Write PV Transfer Function"`, `49: "DEV Cmd49 - Write PV Transducer Serial Number"`, `51: "DEV Cmd51 - Write Dynamic Variable Assignments"`, `59: "DEV Cmd59 - Write Response Preambles"`.
  - `packed_ascii_ok(text: str) -> bool` — every character of `text.upper()` in 0x20–0x5F.
  - `build_write(cmd: int, *values) -> bytes` — raises `ValueError` on bad input. Arguments and limits: 6 `(poll 0-63, loop_mode 0|1)`; 17 `(message ≤32, packed)`; 18 `(tag ≤8 packed, descriptor ≤16 packed, (year 1900-2155, month, day))`; 19 `(0..0xFFFFFF)`; 22 `(long_tag ≤32, Latin-1)`; 34 `(seconds)`; 35 `(units 0-255, upper, lower)`; 44 `(units 0-255)`; 47 `(code 0-255)`; 49 `(0..0xFFFFFF)`; 51 `(pv, sv, tv, qv each 0-255)`; 59 `(5-20)`. Floats big-endian IEEE single.
  - `WRITE_GROUPS` (order = send order): `18: (tag, descriptor, date)`, `17: (message,)`, `19: (final_assembly,)`, `22: (long_tag,)`, `6: (poll_address, loop_mode)`, `59: (preambles_resp,)`, `44: (pv_unit,)`, `35: (upper_range, lower_range)`, `34: (damping,)`, `47: (transfer_function,)`, `49: (transducer_sn,)`, `51: (pv_code, sv_code, tv_code, qv_code)`.
  - `plan_writes(state: DeviceState, edits: dict) -> list[tuple[int, bytes, str]]` — `(cmd, data, WRITE_LABELS[cmd])` for each group with a key in `edits` whose value differs from `state.values` (absent in state = differs). Comparison: Packed ASCII fields `upper().rstrip()`, long tag `rstrip()`, floats as float32 bytes. A group's other keys come from `edits`, else `state.values`; if neither has one → `ValueError`. Cmd35's units = `edits["pv_unit"]` if given, else state `pv_unit`, else state `range_units`.
  - `result_text(cmd: int, rc: int | None, status_text: str) -> str` — `"Cmd18: OK"` for RC 0; `"Cmd34: RC 64 Command not implemented"`; `rc is None` → `"Cmd34: No response"` (uses `status_text`).

- [ ] **Step 1: Write the failing tests:**
  - `test_build_write_encodings`: `build_write(6, 3, 1) == bytes([3, 1])`; `build_write(17, "hello") == encode_packed_ascii("HELLO", 24)`; `build_write(18, "buos_481", "some descriptor", (2026, 11, 27)) == encode_packed_ascii("BUOS_481", 6) + encode_packed_ascii("SOME DESCRIPTOR", 12) + bytes([27, 11, 126])`; `build_write(19, 74565) == bytes([1, 0x23, 0x45])`; `build_write(22, "Ectron") == b"Ectron" + b" " * 26`; `build_write(34, 1.5) == f32(1.5)`; `build_write(35, 57, 120.0, 0.0) == bytes([57]) + f32(120) + f32(0)`; `build_write(44, 57) == bytes([57])`; `build_write(47, 1) == bytes([1])`; `build_write(49, 7) == bytes([0, 0, 7])`; `build_write(51, 0, 1, 2, 3) == bytes([0, 1, 2, 3])`; `build_write(59, 5) == bytes([5])`.
  - `test_build_write_rejects` (parametrized, each raises `ValueError`): `(6, (64, 1))`, `(6, (0, 2))`, `(17, ("x" * 33,))`, `(17, ("a{b",))`, `(18, ("TOOLONGTAG", "", (2026, 1, 1)))`, `(18, ("T", "", (1899, 1, 1)))`, `(19, (1 << 24,))`, `(22, ("x" * 33,))`, `(22, ("€",))`, `(44, (256,))`, `(49, (-1,))`, `(59, (4,))`, `(59, (21,))`.
  - `test_packed_ascii_ok`: True for `"buos_481 @[]^_ 09"`; False for `"a{b"` and `"é"`.
  - `test_plan_writes_only_changed_groups`: state from Task 2's Cmd13/Cmd12 payloads; `plan_writes(s, {"tag": "BUOS_481", "descriptor": "NEW DESC", "date": (2026, 11, 27), "message": "BUOS HART7 SLAVE DEVICE DEMO"}) == [(18, build_write(18, "BUOS_481", "NEW DESC", (2026, 11, 27)), "DEV Cmd18 - Write Tag/Descriptor/Date")]`.
  - `test_plan_writes_ignores_case_padding_and_float32`: same state, `{"tag": "buos_481 ", "descriptor": "some descriptor", "date": (2026, 11, 27)}` → `[]`; state with Cmd15 damping `f32(0.1)`, `{"damping": 0.1}` → `[]`.
  - `test_plan_writes_units_then_range`: state with Cmd3 (pv_unit 57) and Cmd15 (range 120/0); `{"pv_unit": 32, "upper_range": 100.0, "lower_range": 0.0}` → commands `[44, 35]`, Cmd35 data `build_write(35, 32, 100.0, 0.0)`.
  - `test_plan_writes_missing_state_counts_as_changed`: `plan_writes(DeviceState(), {"final_assembly": 0})` → commands `[19]`; `plan_writes(DeviceState(), {"poll_address": 3})` raises `ValueError` (no loop_mode).
  - `test_result_text`: the three examples above.
- [ ] **Step 2: Run** → FAIL (`cannot import name 'build_write'`).
- [ ] **Step 3: Implement** the interfaces above in `lib/device_model.py`.
- [ ] **Step 4: Run** `python -m pytest -q tests/test_device_model.py` → all pass.
- [ ] **Step 5: Commit** — `"Device tab model: write encoders and change detection"` with `lib/device_model.py tests/test_device_model.py`.

---

### Task 4: Device tab with Refresh, wired into the main window

**Files:**
- Create: `lib/device_tab.py`, `tests/test_device_tab.py`
- Modify: `hart_master_simulator.py` (`_build_ui`, `_send_command`, new `_send_device`, `_on_response`, `_on_error`, `_do_connect`, `_do_disconnect`), `tests/fake_slave.py` (Cmd3)

**Interfaces:**
- Consumes: Tasks 2-3 (`READS`, `FIELDS`, `DeviceState`, `apply_reply`, `display`).
- Produces:
  - `class DeviceTab(QWidget)` in `lib/device_tab.py`:
    - `__init__(self, send, drop_queued, master_type, is_connected, parent=None)` — `send(cmd: int, data: bytes, label: str, unique_id: bytes | None) -> bool` (None = left panel address, else long frame to that address); `drop_queued(prefix: str) -> int`; `master_type() -> str`; `is_connected() -> bool`.
    - `state: DeviceState`; `refresh() -> None`; `on_reply(parsed: dict) -> None` (ignores labels it is not waiting for); `on_worker_error(msg: str) -> None`; `on_connected() -> None`; `on_disconnected() -> None`; `busy() -> bool` (requests of the tab not yet answered); `field_text(key: str) -> str` / `field_tip(key: str) -> str` (what the panel label shows; also key `host_type` → `Primary`/`Secondary`, `device_status`); `status_text() -> str` (status line).
  - Main window: `self._device_tab`; `_send_command(...) -> bool` (True when queued); `_send_device(cmd, data, label, unique_id) -> bool`.
- Behaviour fixed here (spec "Data flow"): Refresh = `drop_queued("DEV ")`, clear pending, send `READS[0]` with `unique_id=None`; on a usable Cmd0 reply send `READS[1:]` with `state.unique_id`; else status `f"Cmd0: {reason}"` and stop. A reply is usable when `cs_ok`, `is_ack`, `complete` are true, `comm_error` is false and there is no `"error"` key; then `state.device_status = parsed["st2"]` and the payload goes to `apply_reply`; otherwise `apply_reply(state, cmd, b"", reason)`. Reason: `parsed["error"]` if present (e.g. `No response`), `"frame error"` for an unusable frame, `f"RC {st1} {status_text}"` for a non-zero RC, else `status_text`. When the 11th reply arrives: status `f"Last read {HH:MM:SS} — {ok}/11 OK"` plus `f" ({first failing read as Cmd<n>: reason})"` when ok < 11.
- Layout (spec "Layout"): toolbar (Refresh button, Live checkbox — wired in Task 6, status QLabel); left column QGroupBoxes ID, HART, Rev, Status; right column Loop (mA, %, QProgressBar 0-100), PV, SV, TV, QV; one value QLabel per field key with the tooltip from `display()`; PV-QV value QLabel with a larger font (point size 20). Edit… buttons are added in Task 5.

- [ ] **Step 1: Extend FakeSlave Cmd3** to `loop + (unit, value)` for Device Variables 0-3 from `DEV_VARS`; update its docstring line. Run `python -m pytest -q tests` → all pass, 0 failed (no scenario checks the Cmd3 length).
- [ ] **Step 2: Write the failing tests** in `tests/test_device_tab.py` — `window` fixture copied from `tests/test_gui_smoke.py` (same monkeypatches, timeout 0.005); helpers `_connect(w, slave)` (`slave.is_open = True; w._worker._port = slave; w._connected = True`) and `_wait_idle(app, tab)` (process events until `not tab.busy()`, 10 s deadline, then one more `processEvents()`):
  - `test_device_tab_is_last_and_locked_during_scenarios`: last tab text `Device`; `_set_run_buttons(True)` disables `_device_tab`, `False` enables it.
  - `test_refresh_fills_every_panel`: FakeSlave defaults → `type` `0xE78B`, `manufacturer` `0x61F6`, `long_address` `E7 8B 01 23 45`, `tag` `BUOS_481`, `date` `2026-11-09`, `long_tag` `Ectron Back Up Overspeed Monitor`, `final_assembly` `7`, `poll_address` `0`, `write_protect` `None`, `loop_ma` `12`, `pv_value` `1234.5`, `pv_unit` `Hz`, `qv_value` `5.5`, `qv_unit` `h`, `host_type` `Primary`; `"11/11 OK" in tab.status_text()`; `[c for c, _ in slave.log] == [0, 7, 12, 13, 14, 15, 16, 20, 50, 2, 3]`.
  - `test_refresh_at_poll_address_5_uses_long_frames`: `FakeSlave(poll_addr=5)`, `window._spin_addr.setValue(5)`; wrap `slave.write` to record the delimiter (first byte after the 0xFF preambles) → `[0x02] + [0x82] * 10`; `"11/11 OK"` in status.
  - `test_unsupported_read_shows_rc`: FakeSlave whose `_command` returns `(64, b"")` for cmd 14 → `field_text("transducer_sn") == "—"`, `field_tip("transducer_sn") == "RC 64 Command not implemented"`, `"10/11 OK (Cmd14: RC 64 Command not implemented)" in status_text()`.
  - `test_refresh_stops_without_cmd0`: `FakeSlave(poll_addr=9)`, left address 0 → `status_text() == "Cmd0: No response"`, `slave.log == []`.
- [ ] **Step 3: Run** `python -m pytest -q tests/test_device_tab.py` → FAIL (`no attribute '_device_tab'`).
- [ ] **Step 4: Implement `DeviceTab`** (interfaces above) in `lib/device_tab.py`.
- [ ] **Step 5: Wire it in `hart_master_simulator.py`:**
  - `_build_ui`: create `self._device_tab = DeviceTab(self._send_device, self._worker.drop_queued, self._master_type, lambda: self._connected)` and `addTab(..., "Device")` after "Timing / Stats"; append it to `_run_locked_widgets`.
  - `_send_command`: return `False` where it returns early, `True` after `queue_command`.
  - `_send_device`: `unique_id is None` → `return self._send_command(cmd, data, label)`; else `_can_send()` check, `queue_command(0, cmd, data, use_long=True, unique_id=unique_id, label=label)`, `return True`.
  - `_on_response`: after the existing handling on both paths (the early `"error"` return and the normal end), `if parsed.get("_label", "").startswith("DEV "): self._device_tab.on_reply(parsed)`.
  - `_on_error`: also `self._device_tab.on_worker_error(msg)`.
  - `_do_connect` (success) → `self._device_tab.on_connected()`; `_do_disconnect` → `self._device_tab.on_disconnected()`.
- [ ] **Step 6: Run** `python -m pytest -q tests` → all pass.
- [ ] **Step 7: Commit** — `"Device tab: overview panels and Refresh"` with `lib/device_tab.py hart_master_simulator.py tests/test_device_tab.py tests/fake_slave.py`.

---

### Task 5: Edit dialogs and writes

**Files:**
- Modify: `lib/device_tab.py`
- Test: `tests/test_device_tab.py`

**Interfaces:**
- Consumes: Task 3 (`plan_writes`, `WRITE_LABELS`, `result_text`, `packed_ascii_ok`); Task 4's `DeviceTab`.
- Produces:
  - `DeviceTab.apply_edits(edits: dict) -> None` — no `state.unique_id` → status `"No long address yet - press Refresh"`; `plan_writes` empty → status `"Nothing changed"`; `ValueError` → status `f"Not written: {e}"`; else pause Live (Task 6 hook: `drop_queued("DEV LIVE ")`), send each write with `state.unique_id`, collect `result_text` per reply (usable reply → `st1`/`status_text`; else `rc=None` with the reason); after the last write reply run `refresh()` and keep the write results at the front of the status line: `"Cmd18: OK · Last read 14:02:31 — 11/11 OK"`.
  - Dialogs (`QDialog`), each built from a `DeviceState` and with `values() -> dict` returning all of its keys: `IdDialog` (`tag`, `descriptor`, `date` as `(y, m, d)` from a `QDateEdit` with calendar popup, `message`, `final_assembly`, `long_tag`), `HartDialog` (`poll_address`, `loop_mode`, `preambles_resp`), `PvDialog` (`pv_unit` — editable QComboBox of `UNIT_CODES` shown `"57 - %"`, any typed code number accepted; `upper_range`, `lower_range`, `damping`, `transfer_function` — QComboBox of `TRANSFER_FUNCTIONS`; `transducer_sn`), `AssignDialog` (`pv_code`, `sv_code`, `tv_code`, `qv_code`). Fields without a value in the state start empty/0.
  - `PackedAsciiValidator(QValidator)` (upper-cases the input; `Invalid` if `packed_ascii_ok` fails) and `Latin1Validator(QValidator)`; `setMaxLength` 8 / 16 / 32 on Tag / Descriptor / Message, 32 on Long Tag.
  - Edit… buttons: ID, HART, PV panels open their dialog; SV, TV, QV open `AssignDialog`; on accept → `apply_edits(dialog.values())`.

- [ ] **Step 1: Write the failing tests:**
  - `test_edit_descriptor_writes_and_rereads`: after a Refresh, `tab.apply_edits({"tag": "BUOS_481", "descriptor": "new desc", "date": (2026, 11, 9)})`, wait idle → `decode_packed_ascii(slave.ram["desc"]).rstrip() == "NEW DESC"`, `field_text("descriptor") == "NEW DESC"`, `status_text().startswith("Cmd18: OK")`, `"11/11 OK" in status_text()`, Cmd18 sent once.
  - `test_unsupported_write_shows_rc64`: `apply_edits({"damping": 1.5})` → `"Cmd34: RC 64 Command not implemented" in status_text()` and `"11/11 OK"` in it.
  - `test_write_protected_device_rc7`: `FakeSlave(write_protect=True)`, `apply_edits({"final_assembly": 9})` → `"Cmd19: RC 7" in status_text()`.
  - `test_poll_address_write_follows_device`: `apply_edits({"poll_address": 3, "loop_mode": 1})` → `window._spin_addr.value() == 3`, `field_text("poll_address") == "3"`, `"11/11 OK"` in status.
  - `test_edit_before_refresh_is_refused`: fresh tab, `apply_edits({"final_assembly": 1})` → status `"No long address yet - press Refresh"`, worker queue empty.
  - `test_unchanged_dialogs_plan_no_writes`: after a Refresh, for each of `IdDialog`, `HartDialog`, `PvDialog`, `AssignDialog`: `plan_writes(tab.state, Dialog(tab.state).values()) == []`.
  - `test_validators`: `PackedAsciiValidator().validate("abc", 3)` → state `Acceptable`, text `"ABC"`; `validate("a{", 2)` → `Invalid`; `Latin1Validator().validate("€", 1)` → `Invalid`.
- [ ] **Step 2: Run** `python -m pytest -q tests/test_device_tab.py` → the new tests FAIL.
- [ ] **Step 3: Implement** `apply_edits`, the dialogs, validators and Edit… buttons.
- [ ] **Step 4: Run** `python -m pytest -q tests` → all pass.
- [ ] **Step 5: Commit** — `"Device tab: Edit dialogs write the changed parameters and re-read"` with `lib/device_tab.py tests/test_device_tab.py`.

---

### Task 6: Live, tab visibility and lifecycle

**Files:**
- Modify: `lib/device_tab.py`, `hart_master_simulator.py` (`_auto_band`, `_set_run_buttons`)
- Test: `tests/test_device_tab.py`

**Interfaces:**
- Consumes: Tasks 4-5.
- Produces: `DeviceTab.stop_live() -> None` (unticks Live); `DeviceTab._chk_live: QCheckBox`.
- Behaviour (spec "Live", "Other parts of the app"):
  - Live ticked → if nothing pending: no `unique_id` → `refresh()` (which starts Live when it completes), else send the pair `DEV LIVE Cmd2 #n`, `DEV LIVE Cmd3 #n` with `state.unique_id`; the Cmd3 reply (usable or not) → `QTimer.singleShot(0, ...)` next pair if Live is still ticked, the tab visible and no Refresh/write pending. Live replies go through `apply_reply` like Refresh replies.
  - Unticked, `hideEvent` → `drop_queued("DEV LIVE ")` and forget pending Live labels (checkbox state unchanged on hide). `showEvent` → `refresh()` if `on_connected()` was called since the last Refresh, else resume Live if ticked.
  - `refresh()` and `apply_edits()` also drop pending Live requests; a completed Refresh restarts Live if ticked and visible.
  - `on_disconnected()` → forget pending, `stop_live()`, status `"Disconnected"`. `on_worker_error(msg)` while busy → forget pending, status `f"Stopped: {msg}"`.
  - Main window: `_auto_band` also bands labels starting `"DEV LIVE "`; `_set_run_buttons(True)` calls `self._device_tab.stop_live()`.

- [ ] **Step 1: Write the failing tests** (`window.show()` and `window._tabs.setCurrentWidget(tab)` first where visibility matters; `_count3(slave)` = number of Cmd3 entries in `slave.log`; `_pump(app, s)` = process events for `s` seconds):
  - `test_live_cycles_and_stops_when_unticked`: after a Refresh, tick Live, pump until `_count3 >= 4` (10 s deadline); untick, pump 0.2 s, `n = _count3`; pump 0.2 s → unchanged; `not window._worker.has_queued("DEV LIVE")`.
  - `test_live_pauses_on_another_tab`: Live running; `setCurrentIndex(0)` → count stable over 0.2 s, checkbox still ticked; back to the Device tab → count grows.
  - `test_live_off_on_disconnect_and_scenario_start`: Live ticked → `window._do_disconnect()` → unticked, `status_text() == "Disconnected"`; reconnect, tick → `window._set_run_buttons(True)` → unticked.
  - `test_refresh_twice_counts_once`: `tab.refresh(); tab.refresh()`, wait idle → `"11/11 OK"` in status.
  - `test_worker_error_unsticks`: `window._connected = True`, `window._worker._port = None`, `tab.refresh()`, pump until not busy → `"Port not open" in status_text()`.
  - `test_first_show_after_connect_refreshes`: window shown on tab 0, connect FakeSlave + `tab.on_connected()` → `slave.log == []`; switch to the Device tab, wait idle → `slave.log[0][0] == 0`; switch away and back → still exactly one Cmd0.
  - `test_live_frames_banded`: `sim.HartMasterSim._auto_band("DEV LIVE Cmd3 #3") == sim.LOG_AUTO_BAND_BG` and `... "#4") is None`.
- [ ] **Step 2: Run** `python -m pytest -q tests/test_device_tab.py` → the new tests FAIL.
- [ ] **Step 3: Implement** the behaviour above.
- [ ] **Step 4: Run** `python -m pytest -q tests` → all pass.
- [ ] **Step 5: Commit** — `"Device tab: Live updates, pause off-tab, stop on disconnect / scenario"` with `lib/device_tab.py hart_master_simulator.py tests/test_device_tab.py`.

---

### Task 7: README and final check

**Files:**
- Modify: `Readme.md`

- [ ] **Step 1: Add a "Device tab" section** to `Readme.md` next to the other tab descriptions: what it shows, Refresh / Live, Edit… dialogs, long-frame addressing after Cmd0, `DEV` labels in the Frame Log, and that fields a device does not support show "—" with the response code as tooltip.
- [ ] **Step 2: Render the tab off-screen** against FakeSlave and look at it: a throwaway script outside the repo (e.g. `%TEMP%\device_tab_shot.py`) that builds `HartMasterSim`, connects a `FakeSlave`, runs `refresh()`, waits until idle, selects the Device tab and saves `window.grab()` to `%TEMP%\device_tab.png`. Check with the Read tool that every panel is filled and nothing is clipped at 1482x860; fix layout issues in `lib/device_tab.py`.
- [ ] **Step 3: Run** `python -m pytest -q tests` → all pass (count = 192 + the new tests).
- [ ] **Step 4: Commit** — `"README: Device tab"` with `Readme.md` (plus `lib/device_tab.py` if Step 2 changed it).
