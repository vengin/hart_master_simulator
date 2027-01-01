"""Retake all screenshots (docs/screenshots/*.png) with a made-up demo device, so that
they show no real device's data. Run it for every new version.

The demo device is tests/fake_slave.py with another identity (Expanded Device Type
0x1234, Manufacturer 0x5678, tag PT-101, ...), the process values of a pressure
transmitter and the reply times of a real line. The script connects the program to
it instead of a serial port, sends some commands, lets the Device tab read it and
runs three scenarios. Each picture is the window as Qt draws it in the frame that
Windows draws. The window stands outside the screen and is not activated: nothing is
seen of it, and mouse and keyboard can be used. The pictures are written at the end,
and only if everything went as expected.

Usage:  python docs/screenshots.py          (about one minute)
Needs:  PyQt5, numpy, Pillow; Windows at 100 % scaling, a screen at least 1680 px wide.
"""
import ctypes
import os
import struct
import sys
import tempfile
import time
from ctypes import wintypes

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests"), HERE]

import fake_slave  # noqa: E402
from fake_slave import FakeSlave, DEVICE_ID  # noqa: E402
from lib.hart_codec import encode_packed_ascii  # noqa: E402
from png_min import encode  # noqa: E402

SHOTS = os.path.join(HERE, "screenshots")
WINDOW = (1652, 860)             # contents of the window (width, height)
BORDER, TITLE_BAR = 1, 31        # px that Windows draws beside and below them, and above them
SCENARIOS_SHOWN = ("1", "2", "10")

DEMO_TYPE = 0x1234       # made-up Expanded Device Type and Manufacturer ID
DEMO_MANUFACTURER = 0x5678
BAR, DEG_C, VOLT, HOURS = 7, 32, 58, 52           # unit codes (Common Table 2)
URV, LRV = 10.0, 0.0
PV = 6.2458
PCT = (PV - LRV) / (URV - LRV) * 100
LOOP_MA = 4 + 16 * PCT / 100
DYNAMIC = [(BAR, PV), (DEG_C, 21.7), (VOLT, 23.92), (HOURS, 1520.4)]   # PV, SV, TV, QV


def _f(v):
  return struct.pack(">f", v)


class DemoDevice(FakeSlave):
  """FakeSlave with a made-up identity, pressure transmitter values and the
  timing of a real line: 47 ms after the request the answer begins, byte by byte."""

  def __init__(self, frame_time_s):
    super().__init__()
    self.frame_time_s, self.arrivals = frame_time_s, []
    for mem in (self.nv, self.ram):
      mem.update(tag=encode_packed_ascii("PT-101", 6),
                 desc=encode_packed_ascii("PRESSURE XMTR", 12),
                 date=bytes([12, 12, 126]),
                 msg=encode_packed_ascii("HART DEMO DEVICE (SIMULATED)", 24),
                 fan=(1001).to_bytes(3, "big"),
                 long_tag=b"Demo pressure transmitter PT-101".ljust(32),
                 tsn=(12345).to_bytes(3, "big"),
                 ccc=3)

  def write(self, frame):
    count = super().write(frame)
    begin = time.perf_counter() + self.frame_time_s(frame) + 0.047
    self.arrivals = [begin + self.frame_time_s(bytes(i + 1)) for i in range(len(self.rx_buf))]
    return count

  @property
  def in_waiting(self):
    now, left = time.perf_counter(), len(self.rx_buf)
    return sum(t <= now for t in self.arrivals[-left:]) if left else 0

  def _command(self, cmd, data, master):
    if cmd == 0:                          # Manufacturer + Private Label: bytes 17-20
      rc, d = super()._command(cmd, data, master)
      return rc, d[:17] + DEMO_MANUFACTURER.to_bytes(2, "big") * 2 + d[21:]
    if cmd == 2:
      return 0, _f(LOOP_MA) + _f(PCT)
    if cmd == 3:
      return 0, _f(LOOP_MA) + b"".join(bytes([u]) + _f(v) for u, v in DYNAMIC)
    if cmd == 14:
      return 0, self.ram["tsn"] + bytes([BAR]) + _f(25.0) + _f(0.0) + _f(0.01)
    if cmd == 15:                         # High alarm, linear, 0.5 s, not write protected
      return 0, bytes([0, 0, BAR]) + _f(URV) + _f(LRV) + _f(0.5) + bytes([251, 250, 0])
    return super()._command(cmd, data, master)


class _BitmapInfo(ctypes.Structure):
  _fields_ = [("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
              ("planes", wintypes.WORD), ("bits", wintypes.WORD), ("rest", wintypes.DWORD * 6)]


def window_frame(hwnd: int) -> np.ndarray:
  """Picture of the window as RGB (height x width x 3) with the title bar of an active
  window. Outside the screen Windows draws only the frame, the contents are blank."""
  user32, gdi32, dwmapi = (ctypes.WinDLL(n) for n in ("user32", "gdi32", "dwmapi"))
  handle, pointer = ctypes.c_void_p, ctypes.byref
  for f in (gdi32.CreateCompatibleDC, gdi32.CreateDIBSection, gdi32.SelectObject):
    f.restype = handle
  WM_NCACTIVATE, EXTENDED_FRAME_BOUNDS, RENDER_FULL_CONTENT = 0x86, 9, 2
  user32.SendMessageW(handle(hwnd), WM_NCACTIVATE, 1, 0)
  dwmapi.DwmFlush()
  dwmapi.DwmFlush()

  whole, seen = wintypes.RECT(), wintypes.RECT()       # seen: without the invisible border
  user32.GetWindowRect(handle(hwnd), pointer(whole))
  dwmapi.DwmGetWindowAttribute(handle(hwnd), EXTENDED_FRAME_BOUNDS, pointer(seen), ctypes.sizeof(seen))
  width, height = whole.right - whole.left, whole.bottom - whole.top
  info = _BitmapInfo(ctypes.sizeof(_BitmapInfo), width, -height, 1, 32)
  dc, pixels = handle(gdi32.CreateCompatibleDC(None)), handle()
  bitmap = handle(gdi32.CreateDIBSection(dc, pointer(info), 0, pointer(pixels), None, 0))
  before = handle(gdi32.SelectObject(dc, bitmap))
  ok = user32.PrintWindow(handle(hwnd), dc, RENDER_FULL_CONTENT)
  gdi32.GdiFlush()
  bgra = np.frombuffer(ctypes.string_at(pixels, width * height * 4), np.uint8).reshape(height, width, 4)
  gdi32.SelectObject(dc, before)
  gdi32.DeleteObject(bitmap)
  gdi32.DeleteDC(dc)
  if not ok:
    sys.exit("Windows did not draw the window. Nothing written.")
  return bgra[seen.top - whole.top:seen.bottom - whole.top,
              seen.left - whole.left:seen.right - whole.left, 2::-1].copy()


def window_contents(window) -> np.ndarray:
  from PyQt5.QtGui import QImage
  image = window.grab().toImage().convertToFormat(QImage.Format_RGB888)
  pointer = image.constBits()
  pointer.setsize(image.byteCount())
  rows = np.frombuffer(pointer, np.uint8).reshape(image.height(), image.bytesPerLine())
  return rows[:, :image.width() * 3].reshape(image.height(), image.width(), 3).copy()


def main():
  from PyQt5.QtCore import Qt
  from PyQt5.QtWidgets import QApplication, QPushButton, QWidget
  app = QApplication(sys.argv[:1])
  import hart_master_simulator as sim

  # The ticks of the operator stay as they are
  settings = tempfile.TemporaryDirectory()
  sim.HartMasterSim.SETTINGS_PATH = os.path.join(settings.name, "settings.json")
  # The demo identity: FakeSlave answers long frames to UNIQUE_ADDR only
  fake_slave.EXP_DEV_TYPE = DEMO_TYPE
  fake_slave.UNIQUE_ADDR = bytes([(DEMO_TYPE >> 8) & 0x3F, DEMO_TYPE & 0xFF]) + DEVICE_ID
  slave = DemoDevice(sim.frame_tx_time_s)

  def pump(seconds, until=lambda: False, what=None):
    end = time.time() + seconds
    while time.time() < end and not until():
      app.processEvents()
      time.sleep(0.002)
    if what and not until():
      sys.exit(f"{what}. Nothing written.")

  w = sim.HartMasterSim()
  owner = QWidget()                       # owned by a hidden window: no button in the taskbar
  owner.winId()
  w.setParent(owner, w.windowFlags())
  w.setAttribute(Qt.WA_ShowWithoutActivating)
  w.move(-20000, 0)
  w.show()
  pump(0.5)

  pictures = {}

  def shoot(number, name, tab):
    w._tabs.setCurrentIndex([w._tabs.tabText(i) for i in range(w._tabs.count())].index(tab))
    pump(0.3)
    picture, contents = window_frame(int(w.winId())), window_contents(w)
    (height, width), (inner_height, inner_width) = picture.shape[:2], contents.shape[:2]
    if (inner_width, inner_height) != WINDOW or (width, height) != (
        WINDOW[0] + 2 * BORDER, TITLE_BAR + WINDOW[1] + BORDER):
      sys.exit(f"The window has {width} x {height} pixels, its contents {inner_width} x {inner_height}, not "
               f"{WINDOW[0]} x {WINDOW[1]}: screen too small, or scaling not 100 %. Nothing written.")
    picture[TITLE_BAR:-BORDER, BORDER:-BORDER] = contents
    pictures[f"{number}_Hart_Master_Simulator__{name}.png"] = picture

  def connect_port(port_name, preambles=5, master_type="primary", timeout=2.0):
    slave.is_open = True
    w._worker._port = slave
    w._worker.set_options(preambles, master_type, timeout)
    return True
  w._worker.connect_port = connect_port
  w._port_timer.stop()
  w._cb_port.clear()
  w._cb_port.addItem("COM4")
  w._do_connect()

  # Commands sent by hand
  w._chk_show_preamble.setChecked(True)
  w._chk_timestamps.setChecked(True)
  for cmd in ("Cmd0", "Cmd1", "Cmd13", "Cmd3"):
    answers = w._log.toPlainText().count("Checksum OK")
    next(b for b in w._grp_commands.findChildren(QPushButton) if b.text().startswith(cmd + " ")).click()
    pump(5, lambda: w._log.toPlainText().count("Checksum OK") > answers, f"{cmd}: no answer")
    w._cb_addr_mode.setCurrentIndex(1)    # long frames, with the unique ID from Cmd0
  shoot(0, "Frame_Log", "Frame Log")
  shoot(1, "Decoded_Response", "Decoded Response")
  w._spin_custom_cmd.setValue(33)
  w._le_custom_data.setText("00 01 02 03")
  shoot(2, "Custom_Frame", "Custom Frame")
  shoot(7, "Common_Practice", "Common Practice")

  # The Device tab reads the device when it is shown for the first time
  tab = w._device_tab
  w._tabs.setCurrentWidget(tab)
  pump(30, lambda: "11/11 OK" in tab.status_text(), "The Device tab has not read the demo device")
  tab._chk_live.setChecked(True)
  pump(4)
  if not tab.status_text().startswith("Live"):
    sys.exit(f"Live not running: {tab.status_text()}. Nothing written.")
  shoot(6, "Device", "Device")
  tab.stop_live()

  # Scenarios: in the middle of a run, and its end in the Frame Log
  w._chk_show_preamble.setChecked(False)
  w._chk_timestamps.setChecked(False)
  w._set_all_scenarios_checked(False)
  for name, row in w._scn_rows.items():
    if name.split(" - ")[0] in SCENARIOS_SHOWN:
      w._scn_list.item(row, 0).setCheckState(Qt.Checked)
  w._run_selected_scenarios()
  pump(60, lambda: "Scenario 2;" in w._lbl_run_all_summary.text()
       and w._scenario_table.item(2, 2).text().startswith("✓"), "Scenario 2 does not run")
  shoot(4, "Scenarios", "Scenarios")
  pump(60, lambda: not w._run_all_active, "The scenarios did not end")
  if "PASS - 3/3" not in w._lbl_run_all_summary.text():
    sys.exit(f"{w._lbl_run_all_summary.text()}. Nothing written.")
  shoot(5, "Frame_Log_Scenarios", "Frame Log")
  shoot(3, "Timing_Stats", "Timing / Stats")

  w._worker._port = None
  w.close()
  settings.cleanup()
  for name, picture in sorted(pictures.items()):
    path = os.path.join(SHOTS, name)
    Image.fromarray(picture).save(path + ".tmp.png")
    png, _ = encode(path + ".tmp.png")
    with open(path + ".tmp.png", "wb") as f:
      f.write(png)
    os.replace(path + ".tmp.png", path)
    print(f"{name} ({picture.shape[1]} x {picture.shape[0]})")


if __name__ == "__main__":
  main()
