import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock

from openpilot.selfdrive.ui.bp.lib.lightning_energy import LIGHTNING, SOC, LightningEnergy
from openpilot.selfdrive.ui.bp.lib.lightning_range import (
  DriveReview, M_PER_MILE, Projection, RollingRange, Snapshot, WINDOWS, preference, review,
)
from openpilot.selfdrive.ui.bp.tests.test_lightning_energy import Bus, IPC, PCT, START, event, frame

SECOND = 1_000_000_000
SPEED = M_PER_MILE / 100  # 0.01 mi per sample


def trip(count=500, every=10):
  r = RollingRange()
  for i in range(count + 1):
    r.update(START + i * SECOND, SPEED, 2160 - i // every)
  return r


class TestRange(unittest.TestCase):
  def test_warmup_and_auto(self):
    r = RollingRange()
    for i in range(3001):
      s = r.update(START + i * SECOND, SPEED, 2160 - i // 10)
      if i in (0, 499, 500, 1499, 1500, 2999, 3000):
        self.assertEqual([p.window for p in s.projections], [w for w in WINDOWS if i >= 100*w])
        if i < 500:
          self.assertIsNone(s.pick(0))
        else:
          self.assertEqual(s.pick(0).window, 30 if i >= 3000 else 15 if i >= 1500 else 5)
          self.assertAlmostEqual(s.pick(0).efficiency, 2)
    self.assertEqual([s.pick(w).miles for w in WINDOWS], [186, 186, 186])
    self.assertIn("Last 30 mi · 2.00 mi/kWh", s.description())
    self.assertIsNone(s.pick(20))

  def test_windows_are_recent_not_cumulative(self):
    r = RollingRange()
    for i in range(3501):
      # First 5 miles roll off. The last 30 use 7.5, 10 and 2 kWh respectively.
      used = min(i, 500)//4 + max(0, min(i, 2000)-500)//10 + max(0, min(i, 3000)-2000)//5 + max(0, i-3000)*2//25
      s = r.update(START + i * SECOND, SPEED, 2515 - used)
    self.assertAlmostEqual(s.pick(5).efficiency, 5/2)
    self.assertAlmostEqual(s.pick(15).efficiency, 15/12)
    self.assertAlmostEqual(s.pick(30).efficiency, 30/19.5)
    self.assertEqual([s.pick(w).miles for w in WINDOWS], [250, 125, 153])
    self.assertEqual(s.pick(0), s.pick(30))

  def test_history_pruning(self):
    r = trip(9000)
    self.assertLessEqual(len(r.points), 3100)
    self.assertAlmostEqual(r.distance, 90)
    self.assertAlmostEqual(r.snapshot.pick(30).efficiency, 2)
    self.assertEqual(r.snapshot.pick(30).miles, 126)

  def test_irregular_sample_rate(self):
    r = RollingRange()
    for i in range(501):
      # Alternating speeds and timestamp intervals. Each pair covers 0.02 mi.
      ns = i*SECOND + (500_000_000 if i % 2 else 0)
      s = r.update(START + ns, SPEED*(1.2 if i%2 else .8), 2050 - i//10)
    self.assertAlmostEqual(r.distance, 5)
    self.assertEqual(s.pick(5), Projection(5, 2.0, 200))
    self.assertIsNone(s.pick(15))

  def test_tiny_loss_flat_or_net_regeneration(self):
    for delta in (-5, 0, 5, 19, 20):
      r = RollingRange()
      for i in range(501):
        s = r.update(START + i * SECOND, SPEED, 1000 - (i*delta)//500)
      if delta == 20:
        self.assertAlmostEqual(s.pick(0).efficiency, 5)
      else:
        self.assertIsNone(s.pick(0))
        self.assertIn("No reliable net energy use", s.description())

  def test_stops_loads_charging_and_park(self):
    r = trip()
    r.update(r.last_ns + SECOND, SPEED, 2110, stopped=True)
    dist = r.distance
    for _ in range(10):
      s = r.update(r.last_ns + SECOND, SPEED, r.energy-1, stopped=True)
    self.assertEqual(dist, r.distance)
    self.assertLess(s.pick(0).miles, 185)
    self.assertTrue(r.update(r.last_ns + SECOND, 0, 2101).projections)
    self.assertFalse(r.update(r.last_ns + SECOND, 0, 2102).projections)
    self.assertEqual(r.distance, 0)
    r.update(r.last_ns + SECOND, SPEED, 2102)
    self.assertEqual(r.update(r.last_ns + SECOND, 0, 2102, parked=True), Snapshot())
    self.assertFalse(r.points)

  def test_outage_duplicate_and_reversal(self):
    r = trip()
    self.assertIs(r.update(r.last_ns, SPEED, r.energy), r.snapshot)
    self.assertAlmostEqual(r.distance, 5)
    for delta in (3*SECOND, -SECOND):
      r = trip()
      self.assertEqual(r.update(r.last_ns + delta, SPEED, r.energy), Snapshot())
      self.assertEqual(r.distance, 0)
    r = trip()
    self.assertEqual(r.update(r.last_ns + SECOND, SPEED, r.energy - 10), Snapshot())
    for speed, energy in ((float("nan"), 1600), (101, 1600), (-2, 1600), (1, None), (1, 3001), (1, -1)):
      r = trip()
      self.assertEqual(r.update(r.last_ns + SECOND, speed, energy), Snapshot())
      self.assertFalse(r.points)

  def test_energy_recovery_offsets_consumption(self):
    r = RollingRange()
    for i in range(501):
      e = 2000 - min(i, 400)//5 + max(0, i - 400)//5
      s = r.update(START + i*SECOND, SPEED, e)
    self.assertAlmostEqual(s.pick(5).efficiency, 5/3)
    self.assertEqual(s.pick(5).miles, 161)

  def test_settings(self):
    for value, expected in ((5,5), (15,15), ("30",30), (0,0), (10,0), (None,0), ("x",0)):
      self.assertEqual(preference(Obj(get=Mock(return_value=value))), expected)
    self.assertEqual(preference(Obj(get=Mock(side_effect=Exception("UnknownKeyName")))), 0)

  def test_parked_review(self):
    parked = DriveReview()
    parked.start(40)
    parked.remember(trip(3000).snapshot, "93.0")
    parked.remember(Snapshot(), "--")
    parked.remember(trip(2).snapshot, "92.5")
    parked.start(40)
    self.assertIn("Last 30 mi · 2.00 mi/kWh", parked.describe())
    self.assertIn("93.0 kWh remaining", parked.describe())
    parked.start(41)
    self.assertFalse(parked.last.projections)


class TestEndToEnd(unittest.TestCase):
  def setUp(self):
    self.ipc = IPC()
    self.bus = Bus()
    self.bus["carState"] = Obj(canValid=True, vEgo=SPEED, standstill=False, gearShifter="drive", canTimeout=False)
    self.state = Obj(sm=self.bus, started=True, started_frame=41, CP=Obj(carFingerprint=LIGHTNING))
    self.now = START
    self.reader = LightningEnergy(self.ipc, lambda: self.now)
    review.start(-1)

  def feed(self, i, raw, window=0):
    self.now = START + i*SECOND
    self.bus.logMonoTime = {"carState": self.now - 42*SECOND}
    payload = b"\x01\x00\x00" + (raw << 4).to_bytes(2, "big") + bytes(3)
    self.ipc.queue.append(event(frame(payload), frame(PCT, SOC), t=self.now))
    return self.reader.poll(self.state, True, window)

  def test_kwh_visible_during_warmup_and_manual_selection(self):
    for i in range(501):
      reading = self.feed(i, 1300 - i//10)
      if i == 0:
        self.assertEqual((reading.soc_text, reading.kwh_text, reading.range_text), ("50%", "65.0", "-- mi"))
    self.assertEqual((reading.soc_text, reading.kwh_text, reading.range_text), ("50%", "62.5", "~125 mi"))
    self.assertEqual(self.reader.poll(self.state, True, 15).range_text, "-- mi")
    self.assertEqual(self.reader.poll(self.state, True, 5).range_text, "~125 mi")
    self.bus["carState"].gearShifter = "park"
    parked = self.feed(501, 1250)
    self.assertEqual((parked.kwh_text, parked.range_text), ("62.5", "-- mi"))
    self.assertIn("125 mi left", review.describe())
    self.assertIn("62.5 kWh remaining", review.describe())
    self.state.started_frame += 1
    self.bus["carState"].gearShifter = "drive"
    self.assertEqual(self.feed(502, 1250).range_text, "-- mi")
    self.assertNotIn("125 mi", review.describe())

  def test_timestamps_timeout_and_expiry(self):
    for i in range(501):
      self.feed(i, 1300 - i//10)
    self.assertIsNotNone(self.reader.rolling.snapshot.pick(0))
    self.bus["carState"].canTimeout = True
    self.assertIsNone(self.feed(501, 1250).projection)
    self.bus["carState"].canTimeout = False
    self.bus.logMonoTime = {}
    self.assertEqual(self.reader.poll(self.state, True).kwh_text, "62.5")
    self.now += 3*SECOND
    missing = self.reader.poll(self.state, True)
    self.assertEqual((missing.soc_text, missing.kwh_text, missing.range_text), ("--%", "--", "-- mi"))
