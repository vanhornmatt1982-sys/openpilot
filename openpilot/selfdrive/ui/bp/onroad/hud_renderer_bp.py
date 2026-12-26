import pyray as rl
from openpilot.common.params import Params
from openpilot.cereal import custom
from openpilot.bluepilot.ui.lib.bp_shaders import draw_shader_circle_gradient
from openpilot.selfdrive.ui.onroad.hud_renderer import UI_CONFIG, FONT_SIZES, COLORS
from openpilot.selfdrive.ui.sunnypilot.onroad.hud_renderer import HudRendererSP
from openpilot.selfdrive.ui.bp.onroad.steering_wheel_bp import SteeringWheelBP
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.selfdrive.ui.bp.lib.ui_debug_logger import bp_ui_log

LateralMode = custom.ControllerStateBP.LateralMode

# BluePilot: Y center for speed display (matching upstream hardcoded values)
SPEED_CENTER_Y = 180
SPEED_UNIT_CENTER_Y = 290
# BluePilot: wheel icon layout, BP7's values (upstream's UIConfig dropped these)
BORDER_SIZE = 30
BUTTON_SIZE = 192
WHEEL_ICON_SIZE = 144


class HudRendererBP(HudRendererSP):
  """BluePilot HudRenderer with brake status display.

  Note: Torque bar is rendered by TorqueBarRendererBP in AugmentedRoadViewBP,
  not here. This keeps the torque bar above gauges in draw order and allows
  repositioning above the battery/power flow gauges.
  """

  def __init__(self):
    super().__init__()
    # BluePilot: the 3X wheel icon where upstream's removed experimental-mode button was
    self._steering_wheel = SteeringWheelBP(WHEEL_ICON_SIZE)
    self._bp_params = Params()
    self._brakes_on = False
    self.speed_right = 0
    self.clean_overlay = False
    self._gradient_rect = None  # BluePilot: Full-width rect for header gradient

    # BluePilot: Cache params to avoid per-frame disk I/O (refresh every ~60 frames)
    self._param_counter = 0
    self._show_brake_status = self._bp_params.get_bool("ShowBrakeStatus")
    self._hide_v_ego_ui = self._bp_params.get_bool("HideVEgoUI")
    self._show_lateral_control = self._bp_params.get_bool("BpShowLateralControl")
    # BluePilot: actual mode from controllerStateBP (None = not published, e.g. non-Ford)
    self._lateral_mode = None

  def set_gradient_rect(self, rect: rl.Rectangle):
    """Set full-width rect for header gradient (when HUD renders offset for confidence ball)."""
    self._gradient_rect = rect

  def get_speed_right(self) -> int:
    return self.speed_right

  def _update_state(self) -> None:
    super()._update_state()

    # BluePilot: Refresh cached params periodically (~1s at 20fps)
    self._param_counter += 1
    if self._param_counter >= 60:
      self._param_counter = 0
      self._show_brake_status = self._bp_params.get_bool("ShowBrakeStatus")
      self._hide_v_ego_ui = self._bp_params.get_bool("HideVEgoUI")
      self._show_lateral_control = self._bp_params.get_bool("BpShowLateralControl")

    if self._show_lateral_control:
      sm = ui_state.sm
      self._lateral_mode = sm['controllerStateBP'].activeLateralMode if sm.alive['controllerStateBP'] else None

    # Check brake status if enabled
    if self._show_brake_status:
      sm = ui_state.sm
      if sm.valid['carStateBP']:
        try:
          car_state_bp = sm['carStateBP']
          brake_light_status = car_state_bp.brakeLightStatus
          self._brakes_on = brake_light_status.dataAvailable and brake_light_status.brakeLightsOn
        except (KeyError, AttributeError):
          self._brakes_on = False
      else:
        self._brakes_on = False
    else:
      self._brakes_on = False

    bp_ui_log.state("HudRendererBP", "brakes_on", self._brakes_on)

  @staticmethod
  def draw_camera_shade(rect: rl.Rectangle) -> None:
    """Only tint the header of the camera image, below model and blind spot layers."""
    rl.draw_rectangle_gradient_v(int(rect.x), int(rect.y), int(rect.width), UI_CONFIG.header_height,
                                 rl.Color(11, 19, 30, 198), rl.Color(11, 19, 30, 0))

  def _render(self, rect: rl.Rectangle) -> None:
    # BluePilot: Draw header gradient at full content width (not offset by confidence ball)
    gradient_rect = self._gradient_rect if self._gradient_rect else rect
    if not self.clean_overlay:
      rl.draw_rectangle_gradient_v(
        int(gradient_rect.x), int(gradient_rect.y), int(gradient_rect.width),
        UI_CONFIG.header_height,
        COLORS.HEADER_GRADIENT_START, COLORS.HEADER_GRADIENT_END,
      )

    # HUD elements use the (possibly offset) rect for positioning
    if self.is_cruise_available:
      self._draw_set_speed(rect)
    self._draw_current_speed(rect)

    button_x = rect.x + rect.width - BORDER_SIZE - BUTTON_SIZE
    button_y = rect.y + BORDER_SIZE
    self._steering_wheel.render(rl.Rectangle(button_x, button_y, BUTTON_SIZE, BUTTON_SIZE))
    self._draw_lateral_control_overlay(
      button_x + BUTTON_SIZE / 2,
      button_y + BUTTON_SIZE / 2,
      BUTTON_SIZE,
    )

    # SP additions (dev UI, road name, speed limit, SCC, turn signals, circular alerts, rocket fuel)
    self.developer_ui.render(rect)
    self.road_name_renderer.render(rect)
    self.speed_limit_renderer.render(rect)
    self.smart_cruise_control_renderer.render(rect)
    self.turn_signal_controller.render(rect)
    self.circular_alerts_renderer.render(rect)
    self.rocket_fuel.render(rect, ui_state.sm)

  def _draw_lateral_control_overlay(self, center_x: float, center_y: float, wheel_size: int) -> None:
    """Draw the current lateral control mode over the steering wheel icon."""
    if not self._show_lateral_control or self._lateral_mode is None:
      return

    text_size = int(wheel_size * 0.4)
    if self._lateral_mode == LateralMode.angle:
      letter, color = "A", rl.Color(50, 100, 255, 220)
    elif self._lateral_mode == LateralMode.curvature:
      letter, color = "C", rl.Color(255, 165, 0, 220)
    else:
      letter, color = "OP", rl.Color(100, 100, 100, 220)

    text_dims = measure_text_cached(self._font_bold, letter, text_size)
    text_pos = rl.Vector2(center_x - text_dims.x / 2, center_y - text_dims.y / 2)

    top = rl.Color(250, 250, 250, 200)
    bottom = rl.Color(200, 200, 200, 200)
    draw_shader_circle_gradient(center_x, center_y, text_size / 2, top, bottom)
    rl.draw_text_ex(self._font_bold, letter, text_pos, text_size, 0, color)

  def _draw_current_speed(self, rect: rl.Rectangle) -> None:
    """Override to add brake status red coloring and track speed_right."""
    # BluePilot: Respect "Speedometer: Hide from Onroad Screen" (HideVEgoUI) from Visuals.
    if self._hide_v_ego_ui:
      self.speed_right = 0
      return
    # BluePilot: sunnypilot's speed value, which follows TrueVEgoUI (the stock self.speed is always the cluster speed)
    speed_text = str(round(self.speed_renderer.speed))
    font = self._font_semi_bold if self.clean_overlay else self._font_bold
    pixels = 156 if self.clean_overlay else FONT_SIZES.current_speed
    center = rect.y + 102 if self.clean_overlay else SPEED_CENTER_Y
    speed_text_size = measure_text_cached(font, speed_text, pixels)
    speed_pos = rl.Vector2(
      rect.x + rect.width / 2 - speed_text_size.x / 2,
      center - speed_text_size.y / 2
    )
    self.speed_right = speed_pos.x + speed_text_size.x

    # BluePilot: Show red when braking if brake status is enabled
    speed_color = rl.Color(255, 60, 60, 255) if self._brakes_on else COLORS.WHITE
    if self.clean_overlay:
      shadow = rl.Vector2(speed_pos.x + 2, speed_pos.y + 3)
      rl.draw_text_ex(font, speed_text, shadow, pixels, 0, rl.Color(0, 0, 0, 105))
    rl.draw_text_ex(font, speed_text, speed_pos, pixels, 0, speed_color)

    unit_text = "km/h" if ui_state.is_metric else "mph"
    if self.clean_overlay and not ui_state.is_metric:
      unit_text = "MPH"
    unit_pixels = 41 if self.clean_overlay else FONT_SIZES.speed_unit
    unit_center = rect.y + 202 if self.clean_overlay else SPEED_UNIT_CENTER_Y
    unit_text_size = measure_text_cached(self._font_medium, unit_text, unit_pixels)
    unit_pos = rl.Vector2(rect.x + rect.width / 2 - unit_text_size.x / 2, unit_center - unit_text_size.y / 2)
    # Draw drop shadow for readability over camera feed
    shadow_offset = 2
    shadow_pos = rl.Vector2(unit_pos.x + shadow_offset, unit_pos.y + shadow_offset)
    rl.draw_text_ex(self._font_medium, unit_text, shadow_pos, unit_pixels, 0, rl.Color(0, 0, 0, 150))
    unit_color = COLORS.WHITE if self.clean_overlay else COLORS.WHITE_TRANSLUCENT
    rl.draw_text_ex(self._font_medium, unit_text, unit_pos, unit_pixels, 0, unit_color)
