"""Read-only arrival estimate using the on-device route. Distances never leave this UI."""
from dataclasses import dataclass
import math
import time

from openpilot.selfdrive.ui.bp.lib.lightning_energy import Reading
from openpilot.selfdrive.ui.bp.lib.lightning_range import M_PER_MILE, MAX_EFFICIENCY

DETAIL_SETTING = "BPLightningDetails"
COMPACT, AUTO, PACK, TRIP = range(4)


def detail_preference(params) -> int:
  try:
    mode = params.get(DETAIL_SETTING, return_default=True)
    return mode if type(mode) is int and mode in (COMPACT, AUTO, PACK, TRIP) else AUTO
  except Exception:
    return COMPACT


def route_miles(state, now: float | None = None) -> float | None:
  """Reject a cached route from a previous session, missing GPS or a stopped nav daemon."""
  try:
    if not state.started or not state.navigation_enabled or not state.nav_destination_set:
      return None
    sm = state.sm
    now = time.monotonic() if now is None else now
    nav = "navInstruction"
    if not (sm.valid[nav] and sm.alive[nav] and sm.recv_frame[nav] > state.started_frame
            and 0 <= now - sm.recv_time[nav] < 3):
      return None
    if not any(sm.valid[gps] and sm[gps].hasFix and sm.recv_frame[gps] > state.started_frame
               and 0 <= now - sm.recv_time[gps] < 2 for gps in ("gpsLocation", "gpsLocationExternal")):
      return None
    meters = float(sm[nav].distanceRemaining)
    if math.isfinite(meters) and 0 < meters <= 20_000_000:
      return meters / M_PER_MILE
  except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
    pass
  return None


@dataclass(frozen=True)
class Arrival:
  kwh: float  # negative means a predicted deficit
  percent: int | None

  @property
  def energy(self) -> str:
    # A shortfall must never become zero through rounding.
    if self.kwh < 0:
      return f"Short {math.ceil(-self.kwh * 10 - 1e-9) / 10:.1f} kWh"
    return f"{math.floor(self.kwh * 10 + 1e-9) / 10:.1f} kWh"

  @property
  def charge(self) -> str:
    return "--%" if self.percent is None else f"{self.percent}%"

  @property
  def summary(self) -> str:
    if self.kwh < 0:
      return self.energy
    return f"Arr ~{self.charge}  {self.energy}" if self.percent is not None else f"Arr ~{self.energy}"


def arrival(reading: Reading, miles: float | None) -> Arrival | None:
  if miles is None or not math.isfinite(miles) or miles <= 0 or reading.energy is None or reading.projection is None:
    return None
  rate = reading.projection.efficiency
  if not 0 < rate <= MAX_EFFICIENCY + 1e-8:
    return None
  current = reading.energy / 20
  remaining = current - miles / rate
  if not math.isfinite(remaining):
    return None
  if abs(remaining) < 1e-9:
    remaining = 0.0
  # The displayed SOC is a different signal. Forecast proportionally using the
  # current pair, without assuming new-pack capacity or a fixed inaccessible reserve.
  soc = None
  if current > 0 and reading.half_percent is not None and 0 < reading.half_percent <= 200 and remaining >= 0:
    soc = math.floor(reading.half_percent * 0.5 * remaining / current + 1e-9)
  return Arrival(remaining, soc)


def details(state, reading: Reading | None, mode: int) -> tuple[str, ...]:
  if reading is None or mode == COMPACT:
    return ()
  rate = reading.projection
  efficiency = f"{rate.efficiency:.2f} mi/kWh" if rate else "-- mi/kWh"
  distance = None if mode == PACK else route_miles(state)
  estimate = arrival(reading, distance)
  if mode == TRIP:
    if distance is None:
      return ("Arrival", "No live route", efficiency)
    if estimate is None:
      return ("Arrival", "Need history", f"{distance:.1f} mi to go")
    label = "Route deficit" if estimate.kwh < 0 else ("Arrival ~" + estimate.charge if estimate.percent is not None else "Arrival")
    return (label, estimate.energy, f"{distance:.1f} mi to go")
  return (reading.power_text, f"Pack {reading.temp_text}", estimate.summary if estimate else efficiency)
