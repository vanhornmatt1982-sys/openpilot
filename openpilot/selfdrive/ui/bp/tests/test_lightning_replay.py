"""CPU unit tests for the replay window, consent, ignition gates, and GL bindings."""
import sys
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from openpilot.selfdrive.ui.bp.lib.lightning_replay import LIGHTNING, LightningReplay, _parked, _road_visible, _viewer
from openpilot.selfdrive.ui.bp.lib.lightning_replay_gpu import (
  ATLAS_H, ATLAS_W, DRAW, DRAW_BINDING, HEIGHT, READ, READ_BINDING, SAMPLES, SLOTS, TILE_H, TILE_W, VIEWPORT, WIDTH, ReplayGPU, tile,
)

RECT = Obj(x=0, y=0, width=WIDTH, height=HEIGHT)


class Messages(dict):
  def __init__(self):
    super().__init__(carState=Obj(standstill=True), deviceState=Obj(started=True),
                     carParams=Obj(carFingerprint=LIGHTNING), selfdriveState=Obj(alertType=""))
    self.valid = {key: True for key in self}
    self.alive = self.valid.copy()
    self.recv_frame = {"carParams": 21}


class Memory:
  def __init__(self):
    self.closed = False
    self.writes = []

  def capture(self, slot):
    self.writes.append(slot)
    return True

  def close(self):
    self.closed = True


class TestReplay(unittest.TestCase):
  def setUp(self):
    self.state = Obj(sm=Messages(), started=True, ignition=True, started_frame=20, CP=Obj(carFingerprint=LIGHTNING))
    self.now = 0.
    self.visible = True
    self.r = LightningReplay(factory=Memory, clock=lambda: self.now, visible=lambda: self.visible)
    self.r.prepare()

  def take(self, t, alert="", rect=RECT):
    self.now = t
    self.state.sm["selfdriveState"].alertType = alert
    self.r.capture(self.state, rect, True)

  def test_off_never_allocates_and_clears(self):
    r = LightningReplay(factory=Mock(side_effect=AssertionError))
    r.capture(self.state, RECT, False)
    r.factory.assert_not_called()
    self.take(0, "driverDistracted1/warning")
    gpu = self.r.gpu
    self.r.capture(self.state, RECT, False)
    self.assertTrue(gpu.closed)
    self.assertFalse(self.r.available())
    self.assertFalse(self.r.timeline.bookmark)
    self.take(1)
    self.assertFalse(self.r.available())

  def test_sampling_and_gaps(self):
    for i in range(1200):
      self.take(i / 10.)
    self.assertEqual(len(self.r.gpu.writes), 240)
    self.assertEqual(len(self.r.timeline.history), 120)
    self.assertEqual(self.r.timeline.history[0].stamp, 60.)
    self.take(240.)
    self.assertEqual(len(self.r.timeline.history), 1)
    self.assertEqual(len(self.r.gpu.writes), 241)

  def test_alert_survives_multiple_wraps_without_overwrite(self):
    for i in range(4000):
      self.take(i / 2., "driverUnresponsive2/warning" if 40 <= i <= 45 else "")
    history, saved = self.r.timeline.history, self.r.timeline.bookmark
    self.assertEqual([f.stamp for f in saved], [i / 2 for i in range(30, 50)])
    self.assertEqual(len(history), 120)
    self.assertEqual(len(self.r.gpu.writes), 4000)
    self.assertEqual(len({f.slot for f in (*history, *saved)}), SLOTS)
    for frame in saved:
      self.assertNotIn(frame.slot, self.r.gpu.writes[int(frame.stamp*2) + 1:])
    self.take(2000., "driverDistracted1/warning")
    self.assertEqual(self.r.timeline.incident, 2000.)
    self.assertEqual(saved[0].stamp, 1995.)
    self.assertIn("attention", self.r.status())

  def test_stale_or_irrelevant_alert_is_never_bookmarked(self):
    self.take(1, "steerRequired/warning")
    self.take(2, "driverUnresponsive4/warning")
    self.state.sm.valid["selfdriveState"] = False
    self.take(3, "driverUnresponsive1/warning")
    self.state.sm.alive["selfdriveState"] = False
    self.state.sm.valid["selfdriveState"] = True
    self.take(4, "driverDistracted1/warning")
    self.assertFalse(self.r.timeline.bookmark)

  def test_session_ends_and_restarts(self):
    self.take(2, "driverDistracted1/warning")
    self.state.started = False
    self.now = 90.
    self.r.transition(self.state)
    self.assertFalse(self.r.timeline.history)
    self.assertTrue(self.r.timeline.bookmark)
    self.state.started_frame = 50
    self.state.started = True
    self.r.transition(self.state)
    self.assertFalse(self.r.available())
    self.take(100)
    self.assertFalse(self.r.available())  # stale carParams from prior session
    self.state.sm.recv_frame["carParams"] = 52
    self.take(101)
    self.assertEqual(len(self.r.timeline.history), 1)
    self.assertFalse(self.r.timeline.bookmark)

  def test_only_fullscreen_current_lightning(self):
    self.take(1, rect=Obj(x=200, y=0, width=1960, height=HEIGHT))
    self.visible = False
    self.take(2)
    self.visible = True
    self.state.CP.carFingerprint = "other"
    self.take(3)
    self.state.CP.carFingerprint = LIGHTNING
    self.state.sm["carParams"].carFingerprint = "other"
    self.take(4)
    self.state.sm["carParams"].carFingerprint = LIGHTNING
    self.state.sm.valid["carParams"] = False
    self.take(5)
    self.state.sm.valid["carParams"] = True
    self.state.ignition = False
    self.take(6)
    self.assertEqual(self.r.gpu.writes, [])

  def test_ignition_off_and_stopped_only(self):
    self.assertFalse(_parked(self.state))
    self.state.started = False
    self.assertFalse(_parked(self.state))
    self.state.ignition = False
    self.assertFalse(_parked(self.state))
    self.state.sm["deviceState"].started = False
    self.state.sm["carState"].standstill = False
    self.assertFalse(_parked(self.state))
    self.state.sm["carState"].standstill = True
    self.assertTrue(_parked(self.state))
    self.state.sm.alive["carState"] = False
    self.assertTrue(_parked(self.state))  # carState stops after ignition off
    self.state.sm.valid["deviceState"] = False
    self.assertFalse(_parked(self.state))

  def test_settings_cabin_and_unknown_widgets_are_excluded(self):
    main = Obj(_current_mode=None)
    app = Obj(get_active_widget=lambda: main)
    rl = Mock()
    streams = Obj(VISION_STREAM_WIDE_ROAD=2, VISION_STREAM_NARROW_ROAD=0)
    modules = {"pyray": rl, "openpilot.system.ui.lib.application": Obj(gui_app=app),
               "openpilot.cereal.visionipc": Obj(VisionStreamType=streams)}
    with patch.dict(sys.modules, modules):
      self.assertFalse(_road_visible())
      main._current_mode = Obj(name="SETTINGS")
      self.assertFalse(_road_visible())
      mode = type("Mode", (), {"name": "ONROAD"})()
      main._current_mode = mode
      main._layouts = {mode: Obj(stream_type=1)}
      self.assertFalse(_road_visible())
      for stream in (0, 2):
        main._layouts[mode].stream_type = stream
        self.assertTrue(_road_visible())
      self.assertEqual(rl.rl_draw_render_batch_active.call_count, 2)

  def test_viewer_pauses_seeks_and_closes_on_ignition(self):
    self.take(10, "driverDistracted1/warning")
    self.take(10.5)
    self.state.started = self.state.ignition = self.state.sm["deviceState"].started = False
    self.r.gpu.draw = Mock()
    rl = Mock()
    rl.Rectangle.side_effect = lambda x, y, w, h: Obj(x=x, y=y, width=w, height=h)
    rl.check_collision_point_rec.side_effect = lambda p, r: r.x <= p.x < r.x+r.width and r.y <= p.y < r.y+r.height
    app = Mock()
    modules = {"pyray": rl, "openpilot.system.ui.lib.application": Obj(TextAlignment=Obj(CENTER=1)),
               "openpilot.system.ui.widgets": Obj(Widget=object), "openpilot.system.ui.widgets.label": Obj(gui_label=Mock())}
    with patch.dict(sys.modules, modules):
      viewer = _viewer(self.r, self.state, app)
      app.get_active_widget.return_value = viewer
      viewer._render(RECT)
      self.r.gpu.draw.assert_called_once()
      viewer._handle_mouse_release(Obj(x=100, y=1000))
      self.assertFalse(viewer.playing)
      viewer._handle_mouse_release(Obj(x=1600, y=1010))
      self.assertGreater(viewer.position, .5)
      viewer._handle_mouse_release(Obj(x=940, y=60))
      self.assertTrue(viewer.alert)
      self.state.ignition = True
      viewer._render(RECT)
      app.pop_widget.assert_called_once()
      self.r.gpu.draw.assert_called_once()

  def test_fail_closed(self):
    gpu = self.r.gpu
    gpu.capture = Mock(side_effect=RuntimeError)
    self.take(0)
    self.assertTrue(gpu.closed)
    self.assertTrue(self.r.failed)
    self.assertFalse(self.r.available())
    self.take(1)
    self.assertEqual(gpu.capture.call_count, 1)
    r = LightningReplay(factory=Mock(side_effect=OSError))
    r.prepare()
    self.assertTrue(r.failed)
    self.assertIn("unavailable", r.status())


class TestReplayGPU(unittest.TestCase):
  def test_fixed_storage(self):
    self.assertLess((ATLAS_W * ATLAS_H + WIDTH * HEIGHT) * 4, 49 * 1024 * 1024)
    self.assertLessEqual(max(ATLAS_W, ATLAS_H), 4096)
    self.assertEqual(len({tile(slot) for slot in range(SLOTS)}), SLOTS)
    x, y = tile(SLOTS - 1)
    self.assertEqual((x + TILE_W, y + TILE_H), (ATLAS_W, ATLAS_H))
    with self.assertRaises(ValueError):
      tile(SLOTS)

  def test_restores_bindings_even_if_blit_fails(self):
    gpu = ReplayGPU.__new__(ReplayGPU)
    gpu.targets = (12, 13)
    gpu.current = lambda: True
    state = {SAMPLES: 4, VIEWPORT: (0, 0, WIDTH, HEIGHT)}
    gpu.integer = lambda key: state.get(key, 0)
    gpu.error = lambda: 0
    gpu.bind = Mock()
    gpu.blit = Mock(side_effect=[None, RuntimeError("blit")])
    with self.assertRaises(RuntimeError):
      gpu.capture(0)
    self.assertEqual([args.args for args in gpu.bind.call_args_list][-2:], [(READ, 0), (DRAW, 0)])
    for binding in (READ_BINDING, DRAW_BINDING):
      state[binding] = 8
      self.assertFalse(gpu.capture(1))
      state[binding] = 0
    self.assertEqual(gpu.blit.call_count, 2)
