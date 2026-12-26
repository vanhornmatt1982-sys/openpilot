"""Local history for the Lightning display. Called only on panel transitions or explicit actions."""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from time import time

from openpilot.selfdrive.ui.bp.lib.lightning_range import CHOICES, SETTING

HISTORY = "BPLightningDisplayHistory"
LIMIT = 10
SCHEMA = 2
_OVERLAY = "BPLightningCleanOverlay"

# Deliberately narrower than Params' BACKUP flag, which includes connection and driving settings.
_FLAGS = ("FordPrefHybridBatteryStatus", "FordPrefHybridPowerFlow", "BPRainbowLines",
          "BPShowConfidenceBall", "BPAnimateSteeringWheel", _OVERLAY)
_OPTIONS = {
  SETTING: CHOICES,
  "BPLightningDetails": (0, 1, 2, 3),
  "FordPrefGaugeStyle": (0, 1),
  "FordPrefHybridDriveGaugeSize": (1, 2),
  "FordPrefRadarOverlaySize": (0, 1, 2),
}
_KEYS = (*_FLAGS, *_OPTIONS)


@dataclass(frozen=True)
class Version:
  number: int
  saved: int
  values: tuple[bool | int, ...]

  @property
  def label(self) -> str:
    stamp = datetime.fromtimestamp(self.saved).strftime("%b %d, %Y %H:%M")
    return f"#{self.number} · {stamp}"


def _values(data: dict) -> tuple[bool | int, ...]:
  if not isinstance(data, dict) or data.keys() != set(_KEYS):
    raise ValueError("Unexpected display keys")
  if any(type(data[key]) is not bool for key in _FLAGS):
    raise ValueError("Invalid display switch")
  if any(type(data[key]) is not int or data[key] not in options for key, options in _OPTIONS.items()):
    raise ValueError("Invalid display choice")
  return tuple(data[key] for key in _KEYS)


def _current(params) -> tuple[bool | int, ...]:
  return _values({key: params.get(key, return_default=True) for key in _KEYS})


def _history(params) -> list[Version]:
  data = params.get(HISTORY)
  if data is None:
    return []
  if (not isinstance(data, dict) or set(data) != {"schema", "versions"}
      or type(data["schema"]) is not int or data["schema"] not in (1, SCHEMA)):
    raise ValueError("Unknown display backup format")
  if not isinstance(data["versions"], list) or len(data["versions"]) > LIMIT:
    raise ValueError("Invalid display history length")
  rows: list[Version] = []
  for row in data["versions"]:
    if not isinstance(row, dict) or set(row) != {"number", "saved", "settings"}:
      raise ValueError("Invalid display backup")
    number, saved = row["number"], row["saved"]
    if type(number) is not int or number <= (rows[-1].number if rows else 0) or type(saved) is not int or not 0 <= saved < 4102444800:
      raise ValueError("Invalid display backup metadata")
    settings = row["settings"]
    if data["schema"] == 1:
      # Old snapshots used the original camera layout. Upgrade on the next changed save.
      if not isinstance(settings, dict) or _OVERLAY in settings:
        raise ValueError("Invalid legacy display backup")
      settings = {**settings, _OVERLAY: False}
    rows.append(Version(number, saved, _values(settings)))
  return rows


def _save(params, versions: list[Version], current: tuple[bool | int, ...], is_offroad: Callable[[], bool]) -> bool:
  if versions and versions[-1].values == current:
    return True
  number = versions[-1].number + 1 if versions else 1
  rows = [*versions, Version(number, int(time()), current)][-LIMIT:]
  data = [{"number": v.number, "saved": v.saved, "settings": dict(zip(_KEYS, v.values, strict=True))} for v in rows]
  if not is_offroad():
    return False
  # Native Params replaces a key atomically. Check that the write persisted before relying on it for undo.
  params.put(HISTORY, {"schema": SCHEMA, "versions": data}, block=True)
  return _history(params) == rows


def snapshot(params, is_offroad: Callable[[], bool]) -> bool:
  """Save only a changed set of display options. An older Params registry must not break the UI."""
  try:
    return is_offroad() and _save(params, _history(params), _current(params), is_offroad)
  except Exception:
    return False


def choices(params, is_offroad: Callable[[], bool]) -> tuple[Version, ...]:
  """Return the newest saved version of each distinct alternative in descending order."""
  try:
    if not is_offroad():
      return ()
    seen = {_current(params)}
    options = []
    for version in reversed(_history(params)):
      if version.values not in seen:
        seen.add(version.values)
        options.append(version)
    return tuple(options)
  except Exception:
    return ()


def previous(params, is_offroad: Callable[[], bool]) -> Version | None:
  return next(iter(choices(params, is_offroad)), None)


def restore(params, target: Version, is_offroad: Callable[[], bool], *, confirmed: bool = False) -> bool:
  """Restore only a confirmed local version, with the previous state preserved for undo."""
  changed = []
  try:
    if confirmed is not True or not is_offroad():
      return False
    versions = _history(params)
    # Use only validated data read from storage, never settings supplied by the caller.
    saved = next((v for v in versions if v == target), None)
    current = _current(params)
    if saved is None or current == saved.values or not _save(params, versions, current, is_offroad):
      return False
    for key, old, new in zip(_KEYS, current, saved.values, strict=True):
      if old != new:
        if not is_offroad():
          return False
        changed.append((key, old))
        params.put(key, new, block=True)
        if params.get(key) != new:
          raise OSError("Display setting did not persist")
    return True
  except Exception:
    # Params has no multi-key transaction. Keep the saved version even if a write or rollback fails.
    for key, old in reversed(changed):
      try:
        if not is_offroad():
          break
        params.put(key, old, block=True)
      except Exception:
        continue
    return False
