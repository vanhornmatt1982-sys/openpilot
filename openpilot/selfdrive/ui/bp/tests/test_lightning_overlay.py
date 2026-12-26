import unittest
from dataclasses import replace
from unittest.mock import patch

from openpilot.selfdrive.ui.bp.lib import lightning_overlay as overlay, lightning_trip as trip
from openpilot.selfdrive.ui.bp.lib.lightning_energy import LIGHTNING, Reading
from openpilot.selfdrive.ui.bp.lib.lightning_range import Projection

SAMPLE = Reading(1560, 120, Projection(5, 2.0, 156), 26.3, (12, 16), True)


def fields(mode, reading=SAMPLE, miles=None):
  with patch.object(trip, "route_miles", return_value=miles):
    return overlay.columns(None, reading, mode)


class TestLightningOverlay(unittest.TestCase):
  def test_only_requested_live_road(self):
    options = dict(hidden=False, cabin=False, themed=False)
    self.assertTrue(overlay.active(True, LIGHTNING, **options))
    self.assertFalse(overlay.active(False, LIGHTNING, **options))
    for identity in (None, "", "FORD_BRONCO"):
      self.assertFalse(overlay.active(True, identity, **options))
    for condition in options:
      self.assertFalse(overlay.active(True, LIGHTNING, **{**options, condition: True}))

  def test_driver_and_blind_spot_clearance(self):
    for screen in (2100, 1680, 1500, 1050):
      for offset in (0, 100, 180):
        for expanded in (True, False):
          for small in (True, False):
            available = screen - offset
            width = overlay.strip_width(available, expanded, small)
            self.assertGreaterEqual((available - width) / 2, 300)
            if width:
              self.assertGreaterEqual(width / (6 if expanded else 3), overlay.MIN_COLUMN)
    self.assertGreater(overlay.strip_width(1680 - 100, True, False), 0)
    self.assertEqual(overlay.strip_width(1050, True, False), 0)

  def test_basic_and_missing(self):
    self.assertEqual(fields(trip.COMPACT), (("CHARGE", "60%"), ("ENERGY", "78.0 kWh"), ("RANGE", "~156 mi")))
    self.assertEqual([v for _, v in fields(trip.AUTO, Reading())],
                     ["--%", "-- kWh", "-- mi", "-- kW", "--°F", "-- mi/kWh"])
    self.assertEqual(fields(trip.COMPACT, Reading(0, 0))[:2], (("CHARGE", "0%"), ("ENERGY", "0.0 kWh")))

  def test_pack_incoming_energy_and_temperatures(self):
    self.assertEqual(fields(trip.PACK, miles=52)[3:], (("DRAW", "26.3 kW"), ("PACK TEMP", "54–61°F"), ("EFFICIENCY", "2.00 mi/kWh")))
    self.assertEqual(fields(trip.AUTO, replace(SAMPLE, power_kw=-30))[3], ("REGEN", "30.0 kW"))
    self.assertEqual(fields(trip.PACK, replace(SAMPLE, power_kw=-30, moving=False))[3], ("IN", "30.0 kW"))
    self.assertEqual(fields(trip.PACK, replace(SAMPLE, power_kw=0))[3], ("POWER", "0.0 kW"))

  def test_arrival_charge_and_energy_are_distinct(self):
    self.assertEqual(fields(trip.AUTO, miles=52)[-1], ("ARRIVAL ~40%", "52.0 kWh"))
    self.assertEqual(fields(trip.AUTO, replace(SAMPLE, half_percent=None), 52)[-1], ("ARRIVAL", "52.0 kWh"))
    self.assertEqual(fields(trip.TRIP, miles=52)[3:], (("ARRIVAL", "~40%"), ("AT ARRIVAL", "52.0 kWh"), ("TO GO", "52.0 mi")))

  def test_no_forecast_or_insufficient_energy(self):
    self.assertEqual(fields(trip.TRIP)[4], ("FORECAST", "No live route"))
    self.assertEqual(fields(trip.TRIP, Reading(), 50)[4], ("FORECAST", "Need history"))
    self.assertEqual(fields(trip.TRIP, miles=156.01)[3:5], (("ROUTE", "Deficit"), ("SHORT BY", "0.1 kWh")))
    self.assertEqual(fields(trip.AUTO, miles=160)[-1], ("SHORT BY", "2.0 kWh"))
