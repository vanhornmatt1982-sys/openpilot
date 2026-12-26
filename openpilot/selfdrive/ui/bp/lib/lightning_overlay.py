"""Camera HUD layout for the 3X. All values come from the existing Lightning display."""
from openpilot.selfdrive.ui.bp.lib import lightning_trip as trip
from openpilot.selfdrive.ui.bp.lib.lightning_energy import LIGHTNING, Reading

HEIGHT = 112
SIDE_MARGIN = 300  # driver monitor, controls and blind spot edges
MIN_COLUMN = 150
COLUMN = 228


def active(enabled: bool, fingerprint: str | None, *, hidden: bool, cabin: bool, themed: bool) -> bool:
  return enabled and fingerprint == LIGHTNING and not (hidden or cabin or themed)


def strip_width(available: float, expanded: bool, small: bool) -> float:
  """Keep both ends of the camera view clear, even with the sidebar and confidence ball."""
  count = 6 if expanded else 3
  width = min(available - SIDE_MARGIN * 2, count * (COLUMN - 30 if small else COLUMN))
  return width if width >= count * MIN_COLUMN else 0


def columns(state, reading: Reading, mode: int) -> tuple[tuple[str, str], ...]:
  """Use the same verified sample and arrival calculation as the regular gauges."""
  base = (("CHARGE", reading.soc_text), ("ENERGY", f"{reading.kwh_text} kWh"), ("RANGE", reading.range_text))
  if mode == trip.COMPACT:
    return base

  miles = None if mode == trip.PACK else trip.route_miles(state)
  estimate = trip.arrival(reading, miles)
  efficiency = ("EFFICIENCY", f"{reading.projection.efficiency:.2f} mi/kWh" if reading.projection else "-- mi/kWh")
  if mode == trip.TRIP:
    if miles is None:
      return (*base, ("ARRIVAL", "--"), ("FORECAST", "No live route"), efficiency)
    distance = ("TO GO", f"{miles:.1f} mi")
    if estimate is None:
      return (*base, ("ARRIVAL", "--"), ("FORECAST", "Need history"), distance)
    if estimate.kwh < 0:
      return (*base, ("ROUTE", "Deficit"), ("SHORT BY", estimate.energy.removeprefix("Short ")), distance)
    charge = f"~{estimate.charge}" if estimate.percent is not None else "--%"
    return (*base, ("ARRIVAL", charge), ("AT ARRIVAL", estimate.energy), distance)

  direction, _, value = reading.power_text.partition(" ")
  power = (direction.upper(), value) if direction in ("Draw", "Regen", "In") else ("POWER", reading.power_text)
  last = efficiency
  if estimate is not None:
    if estimate.kwh < 0:
      last = ("SHORT BY", estimate.energy.removeprefix("Short "))
    else:
      last = (f"ARRIVAL ~{estimate.charge}" if estimate.percent is not None else "ARRIVAL", estimate.energy)
  return (*base, power, ("PACK TEMP", reading.temp_text), last)
