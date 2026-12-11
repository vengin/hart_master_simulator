"""HART code tables (Common Tables) shared by the simulator GUI and the lib
modules (no PyQt). hart_master_simulator imports them under the same names."""

UNIT_CODES = {
  # Pressure
  1: "inH2O @ 68°F", 2: "inHg @ 0°C", 3: "ftH2O @ 68°F", 4: "mmH2O @ 68°F",
  5: "mmHg @ 0°C", 6: "psi", 7: "bar", 8: "mbar", 9: "g/cm²", 10: "kg/cm²",
  11: "Pa", 12: "kPa", 13: "torr", 14: "atm",
  # Volumetric flow / velocity
  15: "ft³/min", 16: "gal/min", 17: "l/min", 18: "impgal/min", 19: "m³/h",
  20: "ft/s", 21: "m/s", 22: "gal/s", 23: "Mgal/day", 24: "l/s", 25: "Ml/day",
  26: "ft³/s", 27: "ft³/day", 28: "m³/s", 29: "m³/day", 30: "impgal/h",
  31: "impgal/day",
  # Temperature, electrical
  32: "°C", 33: "°F", 34: "°R", 35: "K", 36: "mV", 37: "Ω", 38: "Hz", 39: "mA",
  # Volume, length, time
  40: "gal", 41: "l", 42: "impgal", 43: "m³", 44: "ft", 45: "m", 46: "bbl",
  47: "in", 48: "cm", 49: "mm", 50: "min", 51: "s", 52: "h", 53: "d",
  # Misc
  54: "cSt", 55: "cP", 56: "µS", 57: "%", 58: "V", 59: "pH",
  # Mass
  60: "g", 61: "kg", 62: "t", 63: "lb", 64: "short ton", 65: "long ton",
  237: "MPa",
  250: "Not used", 251: "None", 252: "Unknown", 253: "Special",
  # Codes 170-219 are unit-code expansion (meaning depends on the device
  # variable classification, Common Table 21) and are not decoded here.
}


DEVICE_STATUS_BITS = {
  0x80: "Device malfunction",
  0x40: "Configuration changed",
  0x20: "Cold start",
  0x10: "More status available",
  0x08: "Analog output fixed",
  0x04: "Analog output saturated",
  0x02: "Non-primary variable OOR",
  0x01: "Primary variable OOR",
}


# Common Table 6 (Alarm Selection Codes) and Common Table 7 (Write Protect Codes)
ALARM_SELECTION = {0: "High", 1: "Low", 239: "Hold Last Output Value", 250: "Not Used",
                   251: "None", 252: "Unknown", 253: "Special"}
WRITE_PROTECT = {0: "No", 1: "Yes", 250: "Not Used", 251: "None", 252: "Unknown",
                 253: "Special"}

# Common Table 10 (Physical Signaling Codes), subset
PHYSICAL_SIGNALING = {0: "Bell 202 Current", 1: "Bell 202 Voltage", 2: "RS-485", 3: "RS-232"}
