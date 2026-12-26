"""One private GLES 3 texture atlas. Only call on the UI thread with its current EGL context.

No pixel readback, CPU encoder, texture upload, GPU wait, filesystem, or network.
The drawing target is never the app's framebuffer during a blit.
"""
import ctypes as ct

WIDTH, HEIGHT = 2160, 1080
TILE_W, TILE_H = 384, 192
COLUMNS, ROWS = 10, 14
SLOTS = COLUMNS * ROWS
ATLAS_W, ATLAS_H = TILE_W * COLUMNS, TILE_H * ROWS
READ, DRAW = 0x8CA8, 0x8CA9
READ_BINDING, DRAW_BINDING = 0x8CAA, 0x8CA6
TEXTURE, TEXTURE_BINDING = 0x0DE1, 0x8069
NEAREST, LINEAR = 0x2600, 0x2601
RGBA8, COLOR, COLOR_ATTACHMENT = 0x8058, 0x4000, 0x8CE0
VIEWPORT, SCISSOR_TEST, MAX_TEXTURE, SAMPLES, MAJOR = 0x0BA2, 0x0C11, 0x0D33, 0x80A9, 0x821B


def tile(slot):
  if not 0 <= slot < SLOTS:
    raise ValueError("Replay index out of bounds")
  return (slot % COLUMNS) * TILE_W, (slot // COLUMNS) * TILE_H


def _load(name):
  try:
    return ct.CDLL(name + ".so")
  except OSError:
    return ct.CDLL(name + (".so.1" if name == "libEGL" else ".so.2"))


def _bind(lib, name, result, *args):
  fn = getattr(lib, name)
  fn.argtypes, fn.restype = args, result
  return fn


class ReplayGPU:
  def __init__(self):
    self.context = _bind(_load("libEGL"), "eglGetCurrentContext", ct.c_void_p)
    self.owner = self.context()
    if not self.owner:
      raise RuntimeError("No active display context")
    gl = _load("libGLESv2")
    u, i = ct.c_uint, ct.c_int
    self.get = _bind(gl, "glGetIntegerv", None, u, ct.POINTER(i))
    self.error = _bind(gl, "glGetError", u)
    self.bind = _bind(gl, "glBindFramebuffer", None, u, u)
    self.bind_texture = _bind(gl, "glBindTexture", None, u, u)
    self.allocate_texture = _bind(gl, "glGenTextures", None, i, ct.POINTER(u))
    self.allocate_frame = _bind(gl, "glGenFramebuffers", None, i, ct.POINTER(u))
    self.free_texture = _bind(gl, "glDeleteTextures", None, i, ct.POINTER(u))
    self.free_frame = _bind(gl, "glDeleteFramebuffers", None, i, ct.POINTER(u))
    self.storage = _bind(gl, "glTexStorage2D", None, u, i, u, i, i)
    self.parameter = _bind(gl, "glTexParameteri", None, u, u, i)
    self.attach = _bind(gl, "glFramebufferTexture2D", None, u, u, u, u, i)
    self.complete = _bind(gl, "glCheckFramebufferStatus", u, u)
    self.blit = _bind(gl, "glBlitFramebuffer", None, *(8 * [i]), u, u)
    self.textures, self.targets = (u * 2)(), (u * 2)()
    if self.integer(MAJOR) < 3 or self.integer(MAX_TEXTURE) < max(ATLAS_W, ATLAS_H):
      raise RuntimeError("Replay requires GLES 3 and a sufficiently large texture")
    old_texture, old_draw = self.integer(TEXTURE_BINDING), self.integer(DRAW_BINDING)
    if self.error():
      raise RuntimeError("Display initialization unavailable")
    try:
      self.allocate_texture(2, self.textures)
      self.allocate_frame(2, self.targets)
      if not all(self.targets) or not all(self.textures):
        raise RuntimeError("No display storage")
      # Resolve the app's 4x MSAA buffer without changing sample geometry, then scale once.
      for idx, (w, h) in enumerate(((ATLAS_W, ATLAS_H), (WIDTH, HEIGHT))):
        self.bind_texture(TEXTURE, self.textures[idx])
        self.storage(TEXTURE, 1, RGBA8, w, h)
        self.parameter(TEXTURE, 0x2801, LINEAR)  # minification
        self.parameter(TEXTURE, 0x2800, LINEAR)  # magnification
        self.bind(DRAW, self.targets[idx])
        self.attach(DRAW, COLOR_ATTACHMENT, TEXTURE, self.textures[idx], 0)
        if self.complete(DRAW) != 0x8CD5 or self.error():
          raise RuntimeError("Incomplete replay buffer")
    except Exception:
      self.close()
      raise
    finally:
      self.bind_texture(TEXTURE, old_texture)
      self.bind(DRAW, old_draw)

  def integer(self, name):
    # GL_VIEWPORT returns four values. All other keys used here return one.
    values = (ct.c_int * 4)()
    self.get(name, values)
    return tuple(values) if name == VIEWPORT else values[0]

  def current(self):
    return self.owner is not None and self.context() == self.owner

  def close(self):
    if self.current():
      self.free_frame(2, self.targets)
      self.free_texture(2, self.textures)
    self.owner = None

  def capture(self, slot, source=0):
    if not self.current():
      raise RuntimeError("Display context changed")
    x, y = tile(slot)
    # Only the normal fullscreen driving target. Never copy an unrelated offscreen texture.
    if source in self.targets or self.integer(READ_BINDING) != source or self.integer(DRAW_BINDING) != source or self.integer(SCISSOR_TEST):
      return False
    if self.integer(VIEWPORT) != (0, 0, WIDTH, HEIGHT) or self.error():
      return False
    try:
      if self.integer(SAMPLES):
        self.bind(DRAW, self.targets[1])
        self.blit(0, 0, WIDTH, HEIGHT, 0, 0, WIDTH, HEIGHT, COLOR, NEAREST)
        self.bind(READ, self.targets[1])
      self.bind(DRAW, self.targets[0])
      self.blit(0, 0, WIDTH, HEIGHT, x, y, x + TILE_W, y + TILE_H, COLOR, LINEAR)
      if self.error():
        raise RuntimeError("Display copy unsupported")
      return True
    finally:
      self.bind(READ, source)
      self.bind(DRAW, source)

  def draw(self, rl, slot, dest):
    if not self.current():
      raise RuntimeError("Display context changed")
    x, y = tile(slot)
    # RGBA8, one mip level. Sample inside tile edges, with the framebuffer Y axis inverted.
    tex = rl.Texture(self.textures[0], ATLAS_W, ATLAS_H, 1, 7)
    src = rl.Rectangle(x + .5, y + .5, TILE_W - 1, -(TILE_H - 1))
    rl.draw_texture_pro(tex, src, dest, rl.Vector2(0, 0), 0.0, rl.WHITE)
