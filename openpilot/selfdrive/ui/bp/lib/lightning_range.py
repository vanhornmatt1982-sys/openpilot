"""Distance-based Lightning energy projections. Local UI only, without route or location data."""
from bisect import bisect_right
from dataclasses import dataclass
from math import floor, isfinite

M_PER_MILE = 1609.344
WINDOWS = (5, 15, 30)
CHOICES = (0, *WINDOWS)  # Auto uses the longest reliable window.
SETTING = "BPLightningRangeMiles"
GAP_NS = 2_000_000_000
POINT_SPACING_MI = 0.01
MAX_EFFICIENCY = 5.0  # Decline to extrapolate a very small net loss on a downhill stretch.


def preference(params) -> int:
  try:
    value = params.get(SETTING, return_default=True)
  except Exception:
    # A stale native Params registry raises UnknownKeyName directly from Exception.
    # The optional preference must never prevent construction of the driving UI.
    return 0
  try:
    miles = int(value)
    return miles if miles in CHOICES else 0
  except (ValueError, TypeError, OverflowError):
    return 0


@dataclass(frozen=True)
class Projection:
  window: int
  efficiency: float
  miles: int


@dataclass(frozen=True)
class Snapshot:
  distance: float = 0.0
  projections: tuple[Projection, ...] = ()

  def pick(self, window: int) -> Projection | None:
    return next((p for p in reversed(self.projections) if not window or p.window == window), None)

  def description(self) -> str:
    rows = []
    for w in WINDOWS:
      p = self.pick(w)
      if p is not None:
        detail = f"{p.efficiency:.2f} mi/kWh · about {p.miles} mi left"
      elif self.distance + 1e-8 < w:
        detail = "Collecting miles"
      else:
        detail = "No reliable net energy use"
      rows.append(f"Last {w} mi · {detail}")
    return "<br>".join(rows)


class DriveReview:
  """Latest valid comparison in this UI session. No persistent drive log."""
  def __init__(self):
    self.session = None
    self.kwh_text = "--"
    self.last = Snapshot()

  def start(self, session):
    if self.session != session:
      self.session = session
      self.kwh_text = "--"
      self.last = Snapshot()

  def remember(self, snapshot: Snapshot, kwh_text: str):
    # A brief reset or parking maneuver must not erase a completed comparison.
    if snapshot.projections or (snapshot.distance > 0 and not self.last.projections):
      self.last = snapshot
      self.kwh_text = kwh_text

  def describe(self) -> str:
    if self.last.distance <= 0:
      return "Turn on Show Hybrid/EV Battery Status in Visuals, then drive at least 5 miles with valid readings."
    return (f"Last sample · {self.kwh_text} kWh remaining<br>" + self.last.description()
            + "<br>Estimates include no arrival reserve. Check the truck's range.")


review = DriveReview()


class RollingRange:
  """Integrate timestamped speed, then compare net reported energy over exact distances.

  Samples use monotonic carState timestamps. Battery freshness is checked separately
  in the CAN clock domain. Energy is in 50 Wh counts, never rounded screen text.
  """
  def __init__(self):
    self.reset()

  def reset(self):
    self.distance = 0.0
    self.points: list[tuple[float, int]] = []
    self.last_ns = 0
    self.speed = 0.0
    self.energy: int | None = None
    self.stopped_energy: int | None = None
    self.snapshot = Snapshot()

  def _begin(self, stamp: int, speed: float, energy: int) -> Snapshot:
    self.reset()
    self.last_ns, self.speed, self.energy = stamp, speed, energy
    self.points.append((0.0, energy))
    self.stopped_energy = energy if speed == 0 else None
    return self.snapshot

  def _estimate(self, width: int, energy: int) -> Projection | None:
    start = self.distance - width
    if start < -1e-8:
      return None
    start = max(0.0, start)
    i = bisect_right(self.points, (start, float("inf"))) - 1
    if i < 0 or i + 1 >= len(self.points):
      return None
    x0, e0 = self.points[i]
    x1, e1 = self.points[i + 1]
    first = e0 + (e1 - e0) * ((start - x0) / (x1 - x0))
    used = (first - energy) / 20
    if used < width / MAX_EFFICIENCY - 1e-9:
      return None
    efficiency = width / used
    return Projection(width, efficiency, floor(energy / 20 * efficiency + 1e-8))

  def update(self, stamp: int, speed: float, energy: int | None, stopped: bool = False, parked: bool = False) -> Snapshot:
    if parked or energy is None or not 0 <= energy <= 3000 or stamp <= 0 or not isfinite(speed) or not -1 <= speed <= 100:
      self.reset()
      return self.snapshot
    speed = 0.0 if stopped else max(0.0, speed)
    gap = stamp - self.last_ns
    if not self.last_ns or gap < 0 or gap > GAP_NS:
      return self._begin(stamp, speed, energy)
    if gap == 0:
      return self.snapshot
    # A 0.5 kWh discontinuity in <= 2 s is not usable for extrapolation.
    if self.energy is None or abs(energy - self.energy) >= 10:
      return self._begin(stamp, speed, energy)
    if speed == 0:
      if self.stopped_energy is None:
        self.stopped_energy = energy
      self.stopped_energy = min(self.stopped_energy, energy)
      if energy - self.stopped_energy >= 2:
        return self._begin(stamp, speed, energy)
    else:
      self.stopped_energy = None

    self.distance += (speed + self.speed) * 0.5 * gap / 1e9 / M_PER_MILE
    changed = self.energy != energy
    self.last_ns, self.speed, self.energy = stamp, speed, energy
    if self.distance - self.points[-1][0] >= POINT_SPACING_MI - 1e-8:
      self.points.append((self.distance, energy))
      # Keep one point before the oldest left boundary. Prune in batches.
      if len(self.points) > 3100:
        keep = bisect_right(self.points, (self.distance - WINDOWS[-1], float("inf"))) - 1
        if keep > 0:
          del self.points[:keep]
    elif not changed and all((self.snapshot.distance + 1e-8 < w) == (self.distance + 1e-8 < w) for w in WINDOWS):
      return self.snapshot
    # Idle accessory loads count while the stop remains in the window. Regen
    # offsets consumption automatically through the change in remaining kWh.
    values = tuple(p for w in WINDOWS if (p := self._estimate(w, energy)) is not None)
    self.snapshot = Snapshot(self.distance, values)
    return self.snapshot

  def sample(self, sm, energy: int | None) -> Snapshot:
    try:
      car = sm["carState"]
      stamp = int(sm.logMonoTime["carState"])
      gear = str(car.gearShifter)
      if car.canTimeout:
        self.reset()
        return self.snapshot
      return self.update(stamp, float(car.vEgo), energy, bool(car.standstill), gear == "park")
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
      self.reset()
      return self.snapshot
