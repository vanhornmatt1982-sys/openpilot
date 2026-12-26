import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from openpilot.selfdrive.ui.bp.lib.lightning_energy import Reading
from openpilot.selfdrive.ui.bp.lib.lightning_range import M_PER_MILE, Projection
from openpilot.selfdrive.ui.bp.lib import lightning_trip as trip

DATA = Reading(1560, 120, Projection(5, 2.0, 156), 26.3, (10, 15), True)


class Messages(dict):
  def __init__(self):
    super().__init__(navInstruction=Obj(distanceRemaining=52*M_PER_MILE), gpsLocation=Obj(hasFix=True),
                     gpsLocationExternal=Obj(hasFix=False))
    self.alive = dict.fromkeys(self, True)
    self.valid = dict.fromkeys(self, True)
    self.recv_frame = dict.fromkeys(self, 20)
    self.recv_time = dict.fromkeys(self, 99.0)


class TestTrip(unittest.TestCase):
  def setUp(self):
    self.sm = Messages()
    self.state = Obj(sm=self.sm, started=True, started_frame=10, navigation_enabled=True, nav_destination_set=True)

  def test_projection(self):
    estimate = trip.arrival(DATA, 52)
    self.assertEqual(estimate, trip.Arrival(52, 40))
    self.assertEqual(estimate.summary, "Arr ~40%  52.0 kWh")
    self.assertEqual(trip.arrival(DATA, 156), trip.Arrival(0, 0))
    self.assertEqual(trip.arrival(DATA, 160).energy, "Short 2.0 kWh")
    self.assertEqual(trip.arrival(DATA, 156.01).energy, "Short 0.1 kWh")
    self.assertIsNone(trip.arrival(DATA, 160).percent)
    self.assertIsNone(trip.arrival(Reading(1560, None, DATA.projection), 52).percent)
    self.assertEqual(trip.arrival(Reading(1560, None, DATA.projection), 52).energy, "52.0 kWh")

  def test_no_estimate(self):
    for value in (0, -1, None, float("inf"), float("nan")):
      self.assertIsNone(trip.arrival(DATA, value))
    for reading in (Reading(), Reading(1560, 120), Reading(None, 120, DATA.projection),
                    Reading(1560, 120, Projection(5, 0, 0))):
      self.assertIsNone(trip.arrival(reading, 10))

  def test_valid_route(self):
    self.assertAlmostEqual(trip.route_miles(self.state, 100), 52)
    self.sm["gpsLocation"].hasFix = False
    self.assertIsNone(trip.route_miles(self.state, 100))
    self.sm["gpsLocationExternal"].hasFix = True
    self.assertAlmostEqual(trip.route_miles(self.state, 100), 52)
    self.sm.recv_time["gpsLocationExternal"] = 98
    self.assertIsNone(trip.route_miles(self.state, 100))

  def test_missing_invalid_or_old_navigation(self):
    for key in ("navigation_enabled", "started", "nav_destination_set"):
      with patch.object(self.state, key, False):
        self.assertIsNone(trip.route_miles(self.state, 100))
    for field, value in (("alive",False), ("valid",False), ("recv_frame",10), ("recv_time",97), ("recv_time",101)):
      with patch.dict(getattr(self.sm, field), navInstruction=value):
        self.assertIsNone(trip.route_miles(self.state, 100))
    for m in (-1, 0, float("nan"), float("inf"), 21e6):
      self.sm["navInstruction"].distanceRemaining = m
      self.assertIsNone(trip.route_miles(self.state, 100))
    self.assertIsNone(trip.route_miles(Obj(), 100))

  @patch.object(trip.time, "monotonic", return_value=100)
  def test_modes(self, _clock):
    self.assertEqual(trip.details(self.state, DATA, trip.COMPACT), ())
    self.assertEqual(trip.details(self.state, DATA, trip.AUTO), ("Draw 26.3 kW", "Pack 50–59°F", "Arr ~40%  52.0 kWh"))
    self.assertEqual(trip.details(self.state, DATA, trip.PACK)[2], "2.00 mi/kWh")
    self.assertEqual(trip.details(self.state, DATA, trip.TRIP), ("Arrival ~40%", "52.0 kWh", "52.0 mi to go"))
    self.assertEqual(trip.details(self.state, Reading(1560,120), trip.TRIP)[1], "Need history")
    self.sm["navInstruction"].distanceRemaining = 160*M_PER_MILE
    self.assertEqual(trip.details(self.state, DATA, trip.TRIP)[1], "Short 2.0 kWh")
    self.state.nav_destination_set = False
    self.assertEqual(trip.details(self.state, DATA, trip.TRIP)[1], "No live route")
    self.assertEqual(trip.details(self.state, DATA, trip.AUTO)[2], "2.00 mi/kWh")
    self.assertEqual(trip.details(self.state, None, trip.AUTO), ())

  def test_preference(self):
    self.assertEqual(trip.detail_preference(Obj()), trip.COMPACT)
    for value in (0, 1, 2, 3, None, -5, 10, True):
      self.assertEqual(trip.detail_preference(Obj(get=Mock(return_value=value))),
                       value if type(value) is int and 0 <= value < 4 else trip.AUTO)
