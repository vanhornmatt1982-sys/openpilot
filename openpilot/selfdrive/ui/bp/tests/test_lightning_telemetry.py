"""Passive Lightning pack readings. No vehicle or network required."""
from types import SimpleNamespace as Obj
import unittest

from openpilot.selfdrive.ui.bp.lib.lightning_energy import (
  CELLS, CURRENT, LIGHTNING, MAX_AGE_NS, POWER_AGE_NS, POWER_SKEW_NS, VOLTAGE, EnergyStream, LightningEnergy,
  Reading, decode_current, decode_temperatures, decode_voltage,
)
from openpilot.selfdrive.ui.bp.tests.test_lightning_energy import Bus, IPC, START, event, frame


def pack_current(tenths: int) -> bytes:
  # Motorola 4|14 with unrelated bits set to catch adjacent-field leakage.
  return (0xe0007f | ((tenths & 0x3fff) << 7)).to_bytes(3, "big") + bytes(5)


# 379 V and 24–26 C examples from BluePilot's dc_charge tests.
V379 = bytes.fromhex("00 00 02 f6 00 00 00 00")
MODULES = bytes.fromhex("a8 40 42 3d ca 3d f8 00")


def signals(tenths: int, stamp=START):
  return event(frame(V379, VOLTAGE), frame(pack_current(tenths), CURRENT), frame(MODULES, CELLS), t=stamp)


class TestTelemetry(unittest.TestCase):
  def test_voltage_and_signed_current(self):
    self.assertEqual(decode_voltage(V379), 758)
    for raw in range(1024):
      data = bytes.fromhex("01 02") + (0xfc00 | raw).to_bytes(2, "big") + bytes(4)
      self.assertEqual(decode_voltage(data), raw if 0 < raw <= 1021 else None)
    for tenths in range(-8192, 8192):
      self.assertEqual(decode_current(pack_current(tenths)), tenths)

  def test_module_extrema(self):
    self.assertEqual(decode_temperatures(MODULES), (24, 26))
    self.assertEqual(Reading(pack_temp_c=(24, 26)).temp_text, "75–79°F")
    self.assertEqual(Reading(pack_temp_c=(-30, -25)).temp_text, "-22–-13°F")
    self.assertIsNone(decode_temperatures(bytes.fromhex("a8 42 40 3d ca 3d f8 00")))
    self.assertIsNone(decode_temperatures(bytes.fromhex("a8 40 ff 3d ca 3d f8 00")))

  def test_invalid_data_and_bus(self):
    stream = EnergyStream()
    for data in (b"", V379[:7], V379 + b"x", bytes(8), b"\xff"*8):
      self.assertIsNone(decode_voltage(data))
      self.assertIsNone(decode_current(data))
      self.assertIsNone(decode_temperatures(data))
    for src in (1, 2, 128):
      stream.ingest(event(frame(V379, VOLTAGE, src), frame(pack_current(100), CURRENT, src),
                          frame(MODULES, CELLS, src)), START)
    self.assertEqual(stream.read(START), Reading())

  def test_missing_and_zero_are_distinct(self):
    stream = EnergyStream()
    stream.ingest(event(frame(V379, VOLTAGE)), START)
    self.assertEqual(stream.read(START).power_text, "-- kW")
    stream.ingest(signals(0), START)
    self.assertEqual(stream.read(START).power_text, "0.0 kW")
    stream.ingest(signals(-1), START)
    self.assertEqual(stream.read(START).power_text, "0.0 kW")
    stream.ingest(signals(1000), START)
    self.assertEqual(stream.read(START).power_kw, 37.9)
    self.assertEqual(stream.read(START).power_text, "Draw 37.9 kW")
    stream.ingest(signals(-4000), START)
    self.assertEqual(stream.read(START).power_kw, -151.6)
    self.assertEqual(stream.read(START).power_text, "In 151.6 kW")

  def test_power_pair_skew_and_age(self):
    stream = EnergyStream()
    stream.ingest(signals(1000), START)
    self.assertEqual(stream.read(START + POWER_AGE_NS).power_kw, 37.9)
    self.assertIsNone(stream.read(START + POWER_AGE_NS + 1).power_kw)
    self.assertEqual(stream.read(START + MAX_AGE_NS).pack_temp_c, (24, 26))
    self.assertEqual(stream.read(START + MAX_AGE_NS + 1).temp_text, "--°F")
    t = START + POWER_SKEW_NS + 1
    stream.ingest(event(frame(pack_current(-4000), CURRENT), t=t), t)
    self.assertIsNone(stream.read(t).power_kw)
    stream.ingest(event(frame(V379, VOLTAGE), t=t), t)
    self.assertEqual(stream.read(t).power_kw, -151.6)
    self.assertIsNone(stream.read(t - 1).power_kw)

  def test_bad_signal_clears_only_its_reading(self):
    stream = EnergyStream()
    stream.ingest(signals(1000), START)
    stream.ingest(event(frame(bytes(8), CELLS)), START)
    self.assertEqual(stream.read(START), Reading(power_kw=37.9))
    stream.ingest(signals(1000), START)
    stream.ingest(event(frame(bytes(8), VOLTAGE)), START)
    self.assertEqual(stream.read(START), Reading(pack_temp_c=(24, 26)))
    stream.ingest(event(valid=False), START)
    self.assertEqual(stream.read(START), Reading())

  def test_parked_charging_is_not_regen_and_timeout_blanks_gauge(self):
    ipc = IPC()
    sm = Bus()
    sm.logMonoTime = {"carState": START - 32_000_000_000}
    car = Obj(canValid=True, canTimeout=False, vEgo=15.0, gearShifter="drive", standstill=False)
    sm["carState"] = car
    state = Obj(sm=sm, started=True, started_frame=41, CP=Obj(carFingerprint=LIGHTNING))
    reader = LightningEnergy(ipc, lambda: START)
    ipc.queue.append(signals(-1000))
    value = reader.poll(state, True)
    self.assertEqual(value.power_text, "Regen 37.9 kW")
    self.assertEqual(value.temp_text, "75–79°F")
    self.assertIsNone(value.energy)
    car.standstill = True
    self.assertEqual(reader.poll(state, True).power_text, "In 37.9 kW")
    car.standstill = False
    car.gearShifter = "park"
    self.assertEqual(reader.poll(state, True).power_text, "In 37.9 kW")
    car.canTimeout = True
    self.assertEqual(reader.poll(state, True), Reading())
    self.assertEqual(ipc.connects, [("can", False)])
