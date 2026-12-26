"""Read the Lightning's pack telemetry from the local CAN stream. No diagnostic requests.

Frame layout from BluePilotDev/bluepilot 27ee5d0de4df,
bluepilot/selfdrive/dc_charge/can_signals.py. Do not infer usable range or
pack capacity from the reported state of charge.
"""
from dataclasses import dataclass, replace
import time

from openpilot.selfdrive.ui.bp.lib.lightning_range import Projection, RollingRange, review

LIGHTNING = "FORD_F_150_LIGHTNING_MK1"
ENERGY = 0x458  # Battery_Traction_6_FD1, Motorola 31|12, 0.05 kWh
SOC = 0x24C     # Battery_Traction_4_FD1, displayed SOC, byte 6, 0.5%
VOLTAGE = 0x07A   # BattTrac_U_Actl, Motorola 17|10, 0.5 V
CURRENT = 0x07B   # Lightning pack current, Motorola signed 4|14, 0.1 A positive out
CELLS = 0x444     # Coldest and warmest modules in bytes 1 and 2, offset -40 C
MAX_AGE_NS = 2_000_000_000
POWER_AGE_NS = 500_000_000
POWER_SKEW_NS = 250_000_000
MAX_BATCHES = 12  # Bound nonblocking work per UI frame. The can service publishes at 100 Hz.


def decode_energy(data: bytes) -> int | None:
  """Return 50 Wh units. 150 kWh is a plausibility guard for this model, not a capacity estimate."""
  if len(data) != 8 or not any(data):
    return None
  raw = (data[3] << 4) | (data[4] >> 4)
  return raw if raw <= 3000 else None


def decode_percent(data: bytes) -> int | None:
  if len(data) != 8 or not any(data) or data[6] > 200:
    return None
  return data[6]


def decode_voltage(data: bytes) -> int | None:
  """Pack voltage in 0.5 V counts, excluding zero and codes outside the DBC range."""
  if len(data) != 8:
    return None
  raw = ((data[2] & 3) << 8) | data[3]
  return raw if 0 < raw <= 1021 else None


def decode_current(data: bytes) -> int | None:
  """Tenths of an amp. This Lightning signal is positive on discharge."""
  if len(data) != 8 or data == b'\xff' * 8 or not any(data):
    return None
  raw = ((data[0] & 31) << 9) | (data[1] << 1) | (data[2] >> 7)
  return raw - 16384 if raw & 8192 else raw


def decode_temperatures(data: bytes) -> tuple[int, int] | None:
  """Module extrema in Celsius, independent of coolant and charging-port temperatures."""
  if len(data) != 8 or not any(data):
    return None
  low, high = data[1] - 40, data[2] - 40
  return (low, high) if -40 <= low <= high <= 125 else None


_DECODERS = {ENERGY: decode_energy, SOC: decode_percent, VOLTAGE: decode_voltage, CURRENT: decode_current}


@dataclass(frozen=True)
class Reading:
  energy: int | None = None
  half_percent: int | None = None
  projection: Projection | None = None
  power_kw: float | None = None
  pack_temp_c: tuple[int, int] | None = None
  moving: bool = False

  @property
  def power_text(self) -> str:
    if self.power_kw is None:
      return "-- kW"
    magnitude = f"{abs(self.power_kw):.1f}"
    if magnitude == "0.0":
      return "0.0 kW"
    direction = "Draw" if self.power_kw > 0 else ("Regen" if self.moving else "In")
    return f"{direction} {magnitude} kW"

  @property
  def temp_text(self) -> str:
    if self.pack_temp_c is None:
      return "--°F"
    low, high = (round(c * 9 / 5 + 32) for c in self.pack_temp_c)
    return f"{low}–{high}°F"

  @property
  def range_text(self) -> str:
    return f"~{self.projection.miles} mi" if self.projection is not None else "-- mi"

  @property
  def kwh_text(self) -> str:
    if self.energy is None:
      return "--"
    tenths = (self.energy + 1) // 2
    return f"{tenths // 10}.{tenths % 10}"

  @property
  def soc_text(self) -> str:
    return "--%" if self.half_percent is None else f"{(self.half_percent + 1) // 2}%"


class EnergyStream:
  def __init__(self):
    self.samples: dict[int, tuple[int, int | None]] = {}
    self.temperatures: tuple[int, tuple[int, int] | None] = (0, None)
    self.newest = 0

  def ingest(self, event, now: int) -> None:
    stamp = int(event.logMonoTime)
    if stamp <= 0 or stamp < self.newest or not 0 <= now - stamp <= MAX_AGE_NS:
      return
    self.newest = stamp
    if not event.valid:
      self.samples.clear()
      self.temperatures = (0, None)
      return
    for frame in event.can:
      if frame.src != 0:
        continue
      address = frame.address
      if address == CELLS:
        self.temperatures = stamp, decode_temperatures(frame.dat)
      elif address in _DECODERS:
        self.samples[address] = stamp, _DECODERS[address](frame.dat)

  def read(self, now: int) -> Reading:
    def fresh(address, max_age=MAX_AGE_NS):
      stamp, value = self.samples.get(address, (0, None))
      return value if 0 <= now - stamp <= max_age else None
    energy, percent = fresh(ENERGY), fresh(SOC)
    # Some software variants may leave the energy field at its default.
    # Report a zero only if a fresh dashboard value also confirms depletion.
    if energy == 0 and percent != 0:
      energy = None
    power = None
    voltage, current = fresh(VOLTAGE, POWER_AGE_NS), fresh(CURRENT, POWER_AGE_NS)
    if voltage is not None and current is not None:
      # Do not pair a fresh current spike with voltage from before a dropout.
      if abs(self.samples[VOLTAGE][0] - self.samples[CURRENT][0]) <= POWER_SKEW_NS:
        power = voltage * current / 20_000  # 0.5 V × 0.1 A / 1000 W per kW
    stamp, temps = self.temperatures
    return Reading(energy, percent, power_kw=power, pack_temp_c=temps if 0 <= now - stamp <= MAX_AGE_NS else None)


def _now_ns():
  # pandad stamps the batch with nanos_since_boot(), including time spent suspended.
  return time.clock_gettime_ns(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


class LightningEnergy:
  """One subscriber shared by the two 3X gauge styles. None preserves the stock gauge."""
  def __init__(self, ipc=None, clock=_now_ns):
    self.ipc = ipc
    self.clock = clock
    self.rolling = RollingRange()
    self.reset()

  def reset(self):
    self.rolling.reset()
    self.sock = None
    self.session = None
    self.stream = EnergyStream()
    self.retry_at = 0

  def poll(self, state, enabled: bool, window: int = 0) -> Reading | None:
    if not enabled or not state.started or getattr(getattr(state, "CP", None), "carFingerprint", None) != LIGHTNING:
      if self.session is not None:
        self.reset()
      return None
    now = self.clock()
    if self.session != state.started_frame:
      self.reset()
      self.session = state.started_frame
      review.start(self.session)
    if now < self.retry_at:
      return Reading()
    try:
      sm = state.sm
      # CarParamsPersistent can refer to another vehicle after moving a device.
      # Wait for the running car interface to confirm this session's fingerprint.
      if sm.recv_frame["carParams"] < state.started_frame or not sm.valid["carParams"] or sm["carParams"].carFingerprint != LIGHTNING:
        self.reset()
        return Reading()
      if not (sm.alive["carState"] and sm.valid["carState"] and sm.recv_frame["carState"] > state.started_frame
              and sm["carState"].canValid and not getattr(sm["carState"], "canTimeout", False)):
        self.reset()
        return Reading()
      if self.sock is None:
        if self.ipc is None:
          from openpilot.cereal import messaging
          self.ipc = messaging
        self.sock = self.ipc.sub_sock("can", conflate=False)
      for _ in range(MAX_BATCHES):
        event = self.ipc.recv_one_or_none(self.sock)
        if event is None:
          break
        self.stream.ingest(event, self.clock())
      values = self.stream.read(self.clock())
      snapshot = self.rolling.sample(sm, values.energy)
      review.remember(snapshot, values.kwh_text)
      car = sm["carState"]
      # Parked charging is incoming pack power, not regenerative braking.
      moving = (values.power_kw is not None and values.power_kw < 0 and
                str(getattr(car, "gearShifter", "")) in ("drive", "low", "reverse", "sport", "brake") and
                not getattr(car, "standstill", True) and abs(getattr(car, "vEgo", 0.0)) > 0.5)
      return replace(values, projection=snapshot.pick(window), moving=moving)
    except Exception:
      # A missing subscription or malformed message must not interrupt the road UI.
      self.sock = None
      self.stream = EnergyStream()
      self.rolling.reset()
      self.retry_at = now + 1_000_000_000
      return Reading()
