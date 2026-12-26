"""Opt-in, ignition-off review of the 3X road display. No files, audio, exports or cabin input."""
from collections import deque
from typing import NamedTuple
import time

from openpilot.selfdrive.ui.bp.lib.lightning_energy import LIGHTNING
from openpilot.selfdrive.ui.bp.lib.lightning_replay_gpu import HEIGHT, SLOTS, WIDTH, ReplayGPU

INTERVAL = 0.5
HISTORY = 60
BOOKMARK = 10
WARNINGS = frozenset(f"driver{kind}{level}" for kind in ("Distracted", "Unresponsive") for level in (1, 2, 3))


class Frame(NamedTuple):
  stamp: float
  slot: int


class Timeline:
  """Last minute plus one 5 s before / 5 s after bookmark sharing the original frame slots."""
  def __init__(self):
    self.history: deque[Frame] = deque(maxlen=int(HISTORY / INTERVAL))
    self.bookmark: deque[Frame] = deque(maxlen=int(BOOKMARK / INTERVAL))
    self.incident: float | None = None
    self.alerting = False
    self.next = 0

  def expire(self, now):
    while self.history and self.history[0].stamp <= now - HISTORY:
      self.history.popleft()

  def free_slot(self):
    used = {f.slot for f in self.history}
    used.update(f.slot for f in self.bookmark)
    for _ in range(SLOTS):
      slot = self.next
      self.next = (slot + 1) % SLOTS
      if slot not in used:
        return slot
    return None

  def append(self, stamp, slot, warning):
    frame = Frame(stamp, slot)
    if warning and not self.alerting:
      self.incident = stamp
      self.bookmark.clear()
      self.bookmark.extend(f for f in self.history if f.stamp >= stamp - BOOKMARK / 2)
    self.alerting = warning
    self.history.append(frame)
    if self.incident is not None and stamp < self.incident + BOOKMARK / 2:
      self.bookmark.append(frame)


def _clock():
  return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


def _parked(state):
  # Fresh device state and independent ignition gate. Once offroad, carState can stop.
  sm = state.sm
  if state.started or state.ignition or not sm.valid["deviceState"] or not sm.alive["deviceState"] or sm["deviceState"].started:
    return False
  return not sm.alive["carState"] or (sm.valid["carState"] and sm["carState"].standstill)


def _road_visible():
  import pyray as rl
  from openpilot.cereal.visionipc import VisionStreamType
  from openpilot.system.ui.lib.application import gui_app

  main = gui_app.get_active_widget()
  mode = getattr(main, "_current_mode", None)
  if getattr(mode, "name", None) != "ONROAD":
    return False
  if main._layouts[mode].stream_type not in (VisionStreamType.VISION_STREAM_WIDE_ROAD, VisionStreamType.VISION_STREAM_NARROW_ROAD):
    return False
  # Flush any queued border draw. On older bindings EndScissorMode also flushes the raylib batch.
  getattr(rl, "rl_draw_render_batch_active", rl.end_scissor_mode)()
  return True


class LightningReplay:
  def __init__(self, factory=ReplayGPU, clock=_clock, visible=_road_visible):
    self.factory, self.clock, self.visible = factory, clock, visible
    self.gpu = None
    self.timeline = Timeline()
    self.session = None
    self.due = 0.0
    self.failed = False
    self.registered = False

  def prepare(self):
    """Called from UI setup or a settings action. Never allocate an atlas per driving frame."""
    if self.gpu is not None:
      return
    try:
      if not self.registered and self.factory is ReplayGPU:
        from openpilot.selfdrive.ui.ui_state import ui_state
        ui_state.add_offroad_transition_callback(lambda: self.transition(ui_state))
        self.registered = True
      self.gpu = self.factory()
      self.failed = False
    except Exception:
      self.failed = True

  def clear(self):
    old, self.gpu = self.gpu, None
    self.timeline = Timeline()
    self.session, self.due, self.failed = None, 0.0, False
    if old is not None:
      try:
        old.close()
      except Exception:
        pass

  def transition(self, state):
    if state.started:
      if self.session != state.started_frame:
        self.timeline = Timeline()
        self.session, self.due = state.started_frame, 0.0
    else:
      self.timeline.expire(self.clock())

  def capture(self, state, rect, enabled):
    if not enabled:
      if self.gpu is not None:
        self.clear()
      return
    if self.gpu is None:
      return
    try:
      if not state.started or not state.ignition:
        return
      if self.session != state.started_frame:
        self.transition(state)
      now = self.clock()
      if now < self.due:
        return
      self.due = now + INTERVAL
      self.timeline.expire(now)
      if (rect.x, rect.y, rect.width, rect.height) != (0, 0, WIDTH, HEIGHT):
        return
      sm = state.sm
      if getattr(state.CP, "carFingerprint", None) != LIGHTNING or not sm.valid["carParams"]:
        return
      if sm.recv_frame["carParams"] <= state.started_frame or sm["carParams"].carFingerprint != LIGHTNING:
        return
      if not self.visible():
        return
      warning = sm.alive["selfdriveState"] and sm.valid["selfdriveState"] and sm["selfdriveState"].alertType.split("/", 1)[0] in WARNINGS
      slot = self.timeline.free_slot()
      if slot is not None and self.gpu.capture(slot):
        self.timeline.append(now, slot, warning)
    except Exception:
      # Disable the optional recorder for this session. Never propagate through the road renderer.
      self.clear()
      self.failed = True

  def available(self):
    return self.gpu is not None and bool(self.timeline.history or self.timeline.bookmark)

  def status(self):
    if self.failed:
      return "Screen replay unavailable on this display."
    if not self.available():
      return "No road frames yet."
    notes = []
    if self.timeline.history:
      notes.append(f"{len(self.timeline.history)} road frames")
    if self.timeline.bookmark:
      notes.append("Last attention alert saved in memory")
    return " · ".join(notes)

  def open(self):
    """Settings callback. Recheck ignition on every displayed frame, even during a pause."""
    try:
      from openpilot.selfdrive.ui.ui_state import ui_state
      from openpilot.system.ui.lib.application import gui_app
      if self.available() and _parked(ui_state) and self.gpu.current():
        gui_app.push_widget(_viewer(self, ui_state, gui_app))
        return True
    except Exception:
      self.clear()
      self.failed = True
    return False


def _viewer(source, state, app):
  import pyray as rl
  from openpilot.system.ui.lib.application import TextAlignment
  from openpilot.system.ui.widgets import Widget
  from openpilot.system.ui.widgets.label import gui_label

  class Review(Widget):
    def __init__(self):
      super().__init__()
      self.timeline = source.timeline
      self.frames = ()
      self.buttons = []
      self.erasing = False
      self.select(not self.timeline.history)

    def select(self, alert):
      self.alert = alert
      self.frames = tuple(self.timeline.bookmark if alert else self.timeline.history)
      self.position = 0.0
      self.duration = self.frames[-1].stamp - self.frames[0].stamp + INTERVAL
      self.ticked = source.clock()
      self.playing = True

    def exit_review(self):
      if app.get_active_widget() is self:
        app.pop_widget()

    def _handle_mouse_release(self, pos):
      for rect, action in self.buttons:
        if rl.check_collision_point_rec(pos, rect):
          if action == "close":
            self.exit_review()
          elif action == "erase":
            self.erasing = True  # wait until the last draw batch has finished
          elif action == "toggle":
            if self.position >= self.duration:
              self.position = 0.0
            self.playing = not self.playing
          elif action == "seek":
            self.playing = False
            self.position = min(self.duration, max(0.0, self.duration * (pos.x - rect.x) / rect.width))
          else:
            self.select(action == "alert")
          break

    def _render(self, rect):
      try:
        if not _parked(state) or source.timeline is not self.timeline or not source.available():
          self.exit_review()
          return
        if self.erasing:
          source.clear()
          source.prepare()
          self.exit_review()
          return
        self.paint()
      except Exception:
        self.exit_review()
        source.clear()
        source.failed = True

    def paint(self):
      now = source.clock()
      if self.playing:
        self.position = min(self.duration, self.position + max(0.0, now - self.ticked))
        self.playing = self.position < self.duration
      self.ticked = now
      stamp = self.frames[0].stamp + self.position
      frame = next(f for f in reversed(self.frames) if f.stamp <= stamp)
      self.buttons = []
      bg, dim, accent = rl.Color(9, 22, 35, 255), rl.Color(31, 52, 69, 255), rl.Color(54, 226, 195, 255)
      rl.draw_rectangle(0, 0, WIDTH, HEIGHT, bg)
      if stamp - frame.stamp < 1.0:
        source.gpu.draw(rl, frame.slot, rl.Rectangle(240, 112, 1680, 840))
      else:
        gui_label(rl.Rectangle(0, 390, WIDTH, 160), "No frame during this gap", font_size=55, alignment=TextAlignment.CENTER)

      def button(action, label, x, y, w, selected=False):
        r = rl.Rectangle(x, y, w, 86)
        self.buttons.append((r, action))
        rl.draw_rectangle_rounded(r, .28, 8, accent if selected else dim)
        gui_label(r, label, font_size=34, color=bg if selected else rl.WHITE, alignment=TextAlignment.CENTER)

      gui_label(rl.Rectangle(48, 12, 450, 86), "ROAD REPLAY", font_size=38, color=accent)
      if self.timeline.history:
        button("minute", "Last minute", 490, 12, 330, not self.alert)
      if self.timeline.bookmark:
        button("alert", "Last alert", 840, 12, 320, self.alert)
      button("erase", "Erase", 1600, 12, 230)
      button("close", "Close", 1850, 12, 265)
      button("toggle", "Pause" if self.playing else "Play", 45, 974, 230)
      self.buttons.append((rl.Rectangle(320, 972, 1450, 92), "seek"))
      rl.draw_rectangle(320, 1013, 1450, 10, dim)
      progress = int(1450 * self.position / self.duration)
      rl.draw_rectangle(320, 1013, progress, 10, accent)
      rl.draw_circle(320 + progress, 1018, 17.0, rl.WHITE)
      label = f"{self.position:.1f} / {self.duration:.1f} s"
      gui_label(rl.Rectangle(1790, 974, 335, 86), label, font_size=33, alignment=TextAlignment.CENTER)

  return Review()


replay = LightningReplay()
