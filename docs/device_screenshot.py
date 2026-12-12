"""Take the Device tab screenshot (docs/screenshots/6_Hart_Master_Simulator__Device.png)
with a made-up demo device, so that it shows no real device's data.

The demo device is tests/fake_slave.py with another identity (Expanded Device
Type 0x1234, Manufacturer 0x5678, tag PT-101, ...) and process values of a
pressure transmitter. The script connects the window to it instead of a serial
port, lets the Device tab read it, ticks Live and renders the window contents
at 1480 x 860 like the other screenshots. Qt cannot render the native window
frame (title bar, 1 px borders), so the contents are pasted into the frame of
0_Hart_Master_Simulator__Frame_Log.png: run it BEFORE docs/retitle.py when the
version changes.

Usage:  python docs/device_screenshot.py
Needs:  PyQt5, numpy, Pillow. Shows the window for a few seconds.
"""
import os
import struct
import sys
import time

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
OUT = os.path.join(SHOTS, "6_Hart_Master_Simulator__Device.png")
FRAME_FROM = os.path.join(SHOTS, "0_Hart_Master_Simulator__Frame_Log.png")
WINDOW = (1480, 860)     # window contents in the other screenshots
LEFT, TOP = 1, 31        # their position: 1 px border, 31 px title bar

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
  """FakeSlave with a made-up identity and pressure transmitter values."""

  def __init__(self):
    super().__init__()
    for mem in (self.nv, self.ram):
      mem.update(tag=encode_packed_ascii("PT-101", 6),
                 desc=encode_packed_ascii("PRESSURE XMTR", 12),
                 date=bytes([12, 12, 126]),
                 msg=encode_packed_ascii("HART DEMO DEVICE (SIMULATED)", 24),
                 fan=(1001).to_bytes(3, "big"),
                 long_tag=b"Demo pressure transmitter PT-101".ljust(32),
                 tsn=(12345).to_bytes(3, "big"),
                 ccc=3)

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


def _pump(app, seconds, until=None):
  end = time.time() + seconds
  while time.time() < end and not (until and until()):
    app.processEvents()


def main():
  from PyQt5.QtGui import QImage
  from PyQt5.QtWidgets import QApplication
  app = QApplication(sys.argv[:1])
  import hart_master_simulator as sim

  # The demo identity: FakeSlave answers long frames to UNIQUE_ADDR only
  fake_slave.EXP_DEV_TYPE = DEMO_TYPE
  fake_slave.UNIQUE_ADDR = bytes([(DEMO_TYPE >> 8) & 0x3F, DEMO_TYPE & 0xFF]) + DEVICE_ID
  slave = DemoDevice()

  w = sim.HartMasterSim()

  def connect_port(port_name, preambles=5, master_type="primary", timeout=2.0):
    slave.is_open = True
    w._worker._port = slave
    w._worker.set_options(preambles, master_type, timeout)
    return True
  w._worker.connect_port = connect_port
  w._port_timer.stop()
  w._cb_port.clear()
  w._cb_port.addItem("COM4")
  w.resize(*WINDOW)
  w.show()
  w._tabs.setCurrentWidget(w._device_tab)
  _pump(app, 0.5)
  if (w.width(), w.height()) != WINDOW:
    sys.exit(f"Window is {w.width()} x {w.height()}, not {WINDOW[0]} x {WINDOW[1]} "
             "(screen too small?). Nothing written.")
  tab = w._device_tab
  w._do_connect()                         # the shown Device tab reads the device
  _pump(app, 20, until=lambda: not tab.busy())
  if "11/11 OK" not in tab.status_text():
    sys.exit(f"Refresh failed: {tab.status_text()}. Nothing written.")
  tab._chk_live.setChecked(True)
  _pump(app, 3)
  if not tab.status_text().startswith("Live"):
    sys.exit(f"Live not running: {tab.status_text()}. Nothing written.")

  img = w.grab().toImage().convertToFormat(QImage.Format_RGB888)
  ptr = img.constBits()
  ptr.setsize(img.byteCount())
  body = np.frombuffer(ptr, np.uint8).reshape(img.height(), img.bytesPerLine())
  body = body[:, :img.width() * 3].reshape(img.height(), img.width(), 3)
  shot = np.asarray(Image.open(FRAME_FROM).convert("RGB")).copy()
  if shot.shape[:2] != (TOP + WINDOW[1] + 1, LEFT + WINDOW[0] + 1):
    sys.exit(f"{FRAME_FROM} is not a {WINDOW[0]} x {WINDOW[1]} window. Nothing written.")
  shot[TOP:TOP + WINDOW[1], LEFT:LEFT + WINDOW[0]] = body

  tab.stop_live()
  w._worker._port = None
  w._worker.stop()

  tmp = OUT + ".tmp.png"
  Image.fromarray(shot).save(tmp)
  png, _ = encode(tmp)
  with open(tmp, "wb") as f:
    f.write(png)
  os.replace(tmp, OUT)
  print(f"Written: {OUT} ({shot.shape[1]} x {shot.shape[0]})")


if __name__ == "__main__":
  main()
