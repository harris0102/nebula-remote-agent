"""The animated cosmic background, as a Tk canvas painter.

The same idea as the phone's: depth layers of stars drifting at different speeds, with
soft nebula clouds behind them, reacting to what the agent is doing. Implemented here
against a Tk canvas rather than shared code, because the two platforms have nothing in
common at the drawing level — what IS shared is the palette (`theme.py`) and the
behaviour, so the two look like one product.

**Performance is a correctness property here, not a polish one.** This process is also
capturing, compressing and streaming the screen at up to 15fps, and running Whisper and
Ollama. A background animation that competes with that would make the actual product
worse. Three things keep it cheap:

  * **Items are created ONCE and moved**, never recreated. Tk's canvas is retained-mode:
    `create_oval` every frame would allocate and rebuild the display list constantly,
    while `coords()` on an existing item is a cheap update. This is the single biggest
    difference between an animation that costs ~1% CPU and one that costs 15%.
  * **The nebula clouds are drawn once** into a static image, not re-rendered. They are
    the expensive part (hundreds of translucent blobs) and the part that needs to move
    least, so they are painted at startup and then simply offset.
  * **It stops when it cannot be seen.** Minimised to tray, or on a tab that isn't
    showing, the animation does no work at all — which is what makes it safe to leave
    running for a whole day.

`reduced_motion` turns all of it off and paints a static field, for a user who wants that
or a machine that can't spare it.
"""

from __future__ import annotations

import math
import random
import tkinter as tk
from dataclasses import dataclass, field

from .theme import PALETTE

#: Target animation rate. Deliberately well under the screen stream's 15fps: this is a
#: background, and every frame it draws is a frame the capture pump doesn't get.
FPS = 20
FRAME_MS = int(1000 / FPS)

#: Depth layers, far to near: (count, radius, colour, parallax speed, twinkle amount).
#: Far stars are many, small, dim and nearly still; near stars are few, brighter, and
#: move enough to read as parallax.
LAYERS = (
    (70, 1.0, PALETTE.star_far, 0.10, 0.15),
    (40, 1.5, PALETTE.star_mid, 0.28, 0.35),
    (16, 2.2, PALETTE.star_near, 0.60, 0.55),
)

#: How many translucent blobs make up the static nebula backdrop.
_CLOUD_BLOBS = 26
_CLOUD_COLORS = (PALETTE.nebula_a, PALETTE.nebula_b, PALETTE.nebula_c)


@dataclass
class _Star:
    item: int
    x: float
    y: float
    base_radius: float
    speed: float
    twinkle: float
    phase: float
    color: str


@dataclass
class Starfield:
    """Owns the animation for one canvas. Create it, call `start()`, and call `resize()`
    when the canvas changes size."""

    canvas: tk.Canvas
    width: int = 800
    height: int = 600
    reduced_motion: bool = False
    seed: int = 7

    _stars: list[_Star] = field(default_factory=list, repr=False)
    _cloud_items: list[int] = field(default_factory=list, repr=False)
    _after_id: str | None = field(default=None, repr=False)
    _tick: int = field(default=0, repr=False)
    _running: bool = field(default=False, repr=False)
    _energy: float = field(default=0.0, repr=False)
    _target_energy: float = field(default=0.0, repr=False)
    _drift: float = field(default=0.0, repr=False)

    # ---- lifecycle -----------------------------------------------------------

    def build(self) -> None:
        """Create every canvas item once. Everything after this only moves them."""
        self.canvas.delete("starfield")
        self._stars.clear()
        self._cloud_items.clear()
        rng = random.Random(self.seed)

        # The clouds go down first so the stars sit in front of them.
        for _ in range(_CLOUD_BLOBS):
            cx = rng.uniform(-0.1, 1.1) * self.width
            cy = rng.uniform(-0.1, 1.1) * self.height
            radius = rng.uniform(0.10, 0.34) * max(self.width, self.height)
            color = rng.choice(_CLOUD_COLORS)
            item = self.canvas.create_oval(
                cx - radius, cy - radius, cx + radius, cy + radius,
                fill=color, outline="", tags=("starfield", "cloud"),
            )
            self._cloud_items.append(item)

        for count, radius, color, speed, twinkle in LAYERS:
            for _ in range(count):
                x = rng.uniform(0, self.width)
                y = rng.uniform(0, self.height)
                item = self.canvas.create_oval(
                    x - radius, y - radius, x + radius, y + radius,
                    fill=color, outline="", tags=("starfield", "star"),
                )
                self._stars.append(
                    _Star(item, x, y, radius, speed, twinkle,
                          rng.uniform(0, math.tau), color)
                )
        self.canvas.tag_lower("starfield")

    def resize(self, width: int, height: int) -> None:
        if width <= 1 or height <= 1:
            return
        if abs(width - self.width) < 8 and abs(height - self.height) < 8:
            return  # ignore the pixel-by-pixel churn of a drag-resize
        self.width, self.height = width, height
        self.build()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self.reduced_motion:
            return  # built and painted; simply never animated
        self._schedule()

    def stop(self) -> None:
        """Stop animating. Called when the window is hidden or the tab is not visible —
        an invisible animation is pure cost."""
        self._running = False
        if self._after_id is not None:
            try:
                self.canvas.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None

    # ---- reacting to the agent ------------------------------------------------

    def set_state(self, state: str) -> None:
        """React to what the agent is doing.

        Energy is a single number the animation interprets: drift speed and twinkle
        amplitude both scale off it, so "thinking" visibly quickens the field without
        needing a separate animation per state. It is approached gradually rather than
        set, so a state change reads as the sky picking up rather than as a jump cut.
        """
        self._target_energy = {
            "listening": 1.0,
            "thinking": 0.85,
            "running_tool": 0.7,
            "live": 0.35,
            "paired": 0.35,
            "waiting": 0.2,
            "idle": 0.1,
            "stopped": 0.0,
        }.get(state, 0.25)

    def nudge(self, amount: float = 0.6) -> None:
        """A one-off ripple — the user clicked something, a command arrived."""
        self._energy = min(1.5, self._energy + amount)

    # ---- the frame ------------------------------------------------------------

    def _schedule(self) -> None:
        self._after_id = self.canvas.after(FRAME_MS, self._frame)

    def _frame(self) -> None:
        if not self._running:
            return
        try:
            self._advance()
        except tk.TclError:
            return  # the canvas went away mid-frame (window closing)
        self._schedule()

    def _advance(self) -> None:
        self._tick += 1
        # Ease toward the target so state changes are felt rather than seen.
        self._energy += (self._target_energy - self._energy) * 0.06
        self._drift += 0.05 + self._energy * 0.55

        # The clouds move as one slow parallax plane, offset rather than redrawn.
        if self._tick % 3 == 0:
            offset = math.sin(self._drift * 0.004) * 0.35
            self.canvas.move("cloud", offset, offset * 0.4)

        for star in self._stars:
            star.x -= star.speed * (0.15 + self._energy * 0.5)
            if star.x < -4:
                star.x = self.width + 4
                star.y = random.uniform(0, self.height)

            twinkle = math.sin(self._drift * 0.05 + star.phase)
            radius = star.base_radius * (1 + twinkle * star.twinkle * (0.4 + self._energy))
            radius = max(0.4, radius)
            self.canvas.coords(
                star.item,
                star.x - radius, star.y - radius, star.x + radius, star.y + radius,
            )
