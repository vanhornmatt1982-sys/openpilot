import json
import unittest
from unittest.mock import Mock

from openpilot.selfdrive.ui.bp.lib import lightning_backup as history

DISPLAY = {
  "FordPrefHybridBatteryStatus": False, "FordPrefHybridPowerFlow": False, "BPRainbowLines": False,
  "BPShowConfidenceBall": True, "BPAnimateSteeringWheel": True, "BPLightningRangeMiles": 0,
  "BPLightningDetails": 1, "FordPrefGaugeStyle": 0, "FordPrefHybridDriveGaugeSize": 1, "FordPrefRadarOverlaySize": 1,
  "BPLightningCleanOverlay": False,
}


class LocalParams:
  """Emulate the typed JSON/BOOL/INT interface including a fresh decode on each get."""
  def __init__(self):
    self.data = {}
    self.writes = []
    self.reads = set()
    self.skip = None
    self.fail = None

  def get(self, key, return_default=False):
    self.reads.add(key)
    if key == self.fail:
      raise KeyError(key)
    default = DISPLAY[key] if return_default else None
    return json.loads(json.dumps(self.data.get(key, default)))

  def put(self, key, value, block=False):
    if not block:
      raise AssertionError("Write must be synchronous")
    if key != history.HISTORY and type(value) is not type(DISPLAY[key]):
      raise TypeError(key)
    self.writes.append(key)
    if key != self.skip:
      self.data[key] = json.loads(json.dumps(value))


class TestDisplayHistory(unittest.TestCase):
  def setUp(self):
    self.params = LocalParams()
    self.offroad = Mock(return_value=True)

  def target(self):
    self.assertTrue(history.snapshot(self.params, self.offroad))
    self.params.data.update(FordPrefHybridBatteryStatus=True, BPLightningRangeMiles=15, BPLightningDetails=3)
    return history.previous(self.params, self.offroad)

  def test_allowlist_defaults_and_no_duplicate_writes(self):
    self.params.data.update(GithubSshKeys="secret", WifiFavoriteSSID="private", AlwaysOnDM=True, FordPrefLateralControl=1)
    self.assertTrue(history.snapshot(self.params, self.offroad))
    self.assertTrue(history.snapshot(self.params, self.offroad))
    self.assertEqual(self.params.writes, [history.HISTORY])
    self.assertEqual(self.params.reads, set(DISPLAY) | {history.HISTORY})
    self.assertEqual(self.params.data[history.HISTORY]["versions"][0]["settings"], DISPLAY)
    self.assertIsNone(history.previous(self.params, self.offroad))

  def test_undo_after_change_and_restore(self):
    target = self.target()
    self.assertIn("#1", target.label)
    self.assertTrue(history.restore(self.params, target, self.offroad, confirmed=True))
    self.assertEqual(self.params.data["BPLightningRangeMiles"], 0)
    self.assertEqual(self.params.data["BPLightningDetails"], 1)
    self.assertIs(self.params.data["FordPrefHybridBatteryStatus"], False)
    self.assertEqual(set(self.params.writes),
                     {history.HISTORY, "BPLightningRangeMiles", "BPLightningDetails", "FordPrefHybridBatteryStatus"})
    undo = history.previous(self.params, self.offroad)
    self.assertEqual(undo.number, 2)
    self.assertTrue(history.restore(self.params, undo, self.offroad, confirmed=True))
    self.assertEqual(self.params.data["BPLightningRangeMiles"], 15)
    self.assertEqual(self.params.data["BPLightningDetails"], 3)
    self.assertIs(self.params.data["FordPrefHybridBatteryStatus"], True)

  def test_legacy_restore_and_overlay_undo(self):
    settings = DISPLAY.copy()
    del settings["BPLightningCleanOverlay"]
    self.params.data[history.HISTORY] = {"schema": 1, "versions": [{"number": 6, "saved": 100, "settings": settings}]}
    self.assertTrue(history.snapshot(self.params, self.offroad))
    self.assertFalse(self.params.writes)
    self.params.data["BPLightningCleanOverlay"] = True
    target = history.previous(self.params, self.offroad)
    self.assertEqual(target.number, 6)
    self.assertTrue(history.restore(self.params, target, self.offroad, confirmed=True))
    self.assertIs(self.params.data["BPLightningCleanOverlay"], False)
    data = self.params.data[history.HISTORY]
    self.assertEqual(data["schema"], 2)
    self.assertEqual(data["versions"][0]["settings"], DISPLAY)
    undo = history.previous(self.params, self.offroad)
    self.assertEqual(undo.number, 7)
    self.assertTrue(history.restore(self.params, undo, self.offroad, confirmed=True))
    self.assertIs(self.params.data["BPLightningCleanOverlay"], True)

  def test_strict_keys_for_both_schemas(self):
    legacy = DISPLAY.copy()
    del legacy["BPLightningCleanOverlay"]
    incomplete = legacy.copy()
    del incomplete["BPShowConfidenceBall"]
    for schema, settings in ((1, incomplete), (1, DISPLAY), (1, {**legacy, "WifiFavoriteSSID": "test"}), (2, legacy)):
      with self.subTest(schema=schema, settings=settings):
        self.params.data[history.HISTORY] = {"schema": schema, "versions": [{"number": 1, "saved": 10, "settings": settings}]}
        self.assertFalse(history.snapshot(self.params, self.offroad))
        self.assertEqual(history.choices(self.params, self.offroad), ())
        self.assertFalse(self.params.writes)

  def test_newest_first_bounded_history_and_evicted_version(self):
    stale = self.target()
    for i in range(12):
      self.params.data.update(BPLightningRangeMiles=(0, 5, 15, 30)[i // 4], BPLightningDetails=i % 4)
      self.assertTrue(history.snapshot(self.params, self.offroad))
    self.assertEqual(len(self.params.data[history.HISTORY]["versions"]), 10)
    self.assertEqual([v.number for v in history.choices(self.params, self.offroad)], list(range(12, 3, -1)))
    self.assertFalse(history.restore(self.params, stale, self.offroad, confirmed=True))

  def test_no_reads_or_writes_onroad_and_confirmation_required(self):
    target = self.target()
    self.params.writes.clear()
    self.params.reads.clear()
    self.assertFalse(history.restore(self.params, target, self.offroad))
    self.assertFalse(history.restore(self.params, target, self.offroad, confirmed=1))
    self.offroad.return_value = False
    self.assertFalse(history.snapshot(self.params, self.offroad))
    self.assertFalse(history.restore(self.params, target, self.offroad, confirmed=True))
    self.assertEqual(history.choices(self.params, self.offroad), ())
    self.assertFalse(self.params.writes or self.params.reads)

  def test_recheck_offroad_after_confirmation(self):
    target = self.target()
    self.offroad.side_effect = [True, True, False]
    self.assertFalse(history.restore(self.params, target, self.offroad, confirmed=True))
    self.assertEqual(set(self.params.writes), {history.HISTORY})

  def test_invalid_and_foreign_data_block_restore(self):
    target = self.target()
    version = self.params.data[history.HISTORY]["versions"][0]
    self.params.writes.clear()
    for invalid in ({"WifiFavoriteSSID": "anything"}, {"FordPrefHybridBatteryStatus": 1}, {"BPLightningCleanOverlay": 1},
                    {"BPLightningRangeMiles": 6}, {"BPLightningDetails": False}, {"FordPrefGaugeStyle": 2}):
      version["settings"] = {**DISPLAY, **invalid}
      self.assertEqual(history.choices(self.params, self.offroad), ())
      self.assertFalse(history.restore(self.params, target, self.offroad, confirmed=True))
    version["settings"] = DISPLAY.copy()
    self.params.data[history.HISTORY]["schema"] = 3
    self.assertFalse(history.snapshot(self.params, self.offroad))
    self.assertFalse(self.params.writes)

  def test_invalid_current_or_older_registry(self):
    self.params.fail = history.HISTORY
    self.assertFalse(history.snapshot(self.params, self.offroad))
    self.assertEqual(history.choices(self.params, self.offroad), ())
    self.params.fail = None
    self.params.data["BPLightningRangeMiles"] = "30"
    self.assertFalse(history.snapshot(self.params, self.offroad))
    self.assertFalse(self.params.writes)

  def test_undo_must_be_durable_before_restore(self):
    target = self.target()
    self.params.skip = history.HISTORY
    self.assertFalse(history.restore(self.params, target, self.offroad, confirmed=True))
    self.assertTrue(self.params.data["FordPrefHybridBatteryStatus"])
    self.assertEqual(set(self.params.writes), {history.HISTORY})

  def test_partial_failure_rolls_back_previous_writes(self):
    target = self.target()
    self.params.skip = "BPLightningDetails"
    self.assertFalse(history.restore(self.params, target, self.offroad, confirmed=True))
    self.assertTrue(self.params.data["FordPrefHybridBatteryStatus"])
    self.assertEqual(self.params.data["BPLightningRangeMiles"], 15)
    self.assertEqual(self.params.data["BPLightningDetails"], 3)
