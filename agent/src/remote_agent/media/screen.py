"""Screen capture, compressed for the WebSocket control channel.

No WebRTC. `ScreenEncoder.capture_frame()` pulls one raw BGRA frame from
`PlatformController.capture()` — the same portability-boundary interface `platform/
base.py` defines — downscales it to `media.max_width`, and compresses it to WebP
(preferred) or JPEG (fallback) via Pillow. `transport/control.py`'s per-session frame
pump calls this once per tick and sends the result as a `video.frame` message
(docs/PROTOCOL.md) over the same WebSocket the control channel already uses.

See `docs/ARCHITECTURE.md §2` for why this replaced an earlier WebRTC design: a
Cloudflare Quick Tunnel only forwards the one WebSocket port, so WebRTC's separately-
negotiated media connection has no path across networks without a paid TURN relay. This
module knows nothing about the tunnel or the WebSocket either, by design — it only
produces bytes; `transport/control.py` owns pacing, sending, and backpressure.

Capture, resize, and encode are synchronous/CPU-bound (screen-capture backend + Pillow)
— always run via `loop.run_in_executor(...)`, never on the event loop (agent/CLAUDE.md,
COMPATIBILITY.md §1). `PlatformController.capture()` is no longer the bottleneck on
Windows (bettercam/DirectX Desktop Duplication measures <1ms/grab — see
`platform/windows.py`); this module's own convert/resize/encode work is now the dominant
cost, so it still treats capture as potentially slow, since the portability boundary
means a future backend could be anything.

**Default codec is JPEG, not WebP** — measured on real captured frames on this hardware
(libjpeg-turbo via Pillow), JPEG encode is consistently 2-3x faster than Pillow's WebP
encoder at method=0, the fastest WebP setting (e.g. ~56ms vs ~184ms median for a
1920x1200 -> 1280x800 frame at quality 60), at the cost of ~20-30% larger frames. Since
bandwidth is not the constraint for this project (the WebSocket already tolerates
cellular links; see `docs/COMPATIBILITY.md §5`) but frame *rate* was, this trade is
worth it. WebP remains fully supported and selectable via `codec` in config — this is a
default, not a removal.

**Convert-before-resize order is intentional, not incidental** — resizing the raw BGRA/
RGBA (4-channel, alpha-aware) image before converting to RGB was tried and measured
*slower* than converting first (dropping the alpha channel) and then resizing the
3-channel RGB image, on this Pillow build: Pillow's resize on RGBA pays a real,
non-trivial alpha-handling cost that outweighs doing the resize on fewer total pixels.
Do not "optimize" this by reordering without re-measuring.

Unchanged-screen optimization: if the platform controller signals "nothing changed since
the last capture" by returning the *same* `Frame` object it returned last time (an
identity check, not a byte comparison — see `platform/windows.py`'s docstring for why
that's cheap and safe), `capture_frame()` returns `None` instead of re-encoding and
re-sending a byte-identical frame. `transport/control.py`'s frame pump treats `None` as
"nothing to send this tick" and just paces to the next one. A controller that can't tell
whether the screen changed (e.g. mss) simply never returns identity-equal frames, so this
degrades to "encode every frame" automatically — no special-casing needed.
"""

from __future__ import annotations

import io
import time
from dataclasses import dataclass

from PIL import Image

from ..platform.base import Frame, PlatformController

# WebP encode `method` trades compression ratio for CPU time (0=fastest, 6=slowest/best).
# Real-time delivery matters more than a few percent smaller frames here — see the build
# report's timing breakdown for why method 0 was chosen over Pillow's default.
_WEBP_METHOD = 0


@dataclass(frozen=True)
class CompressedFrame:
    format: str  # "webp" | "jpeg"
    width: int
    height: int
    data: bytes  # compressed image bytes
    captured_at_ms: int


class ScreenEncoder:
    """Captures and compresses one screen frame per `capture_frame()` call.

    Stateless besides its config (no aiortc-style track lifecycle) — `transport/
    control.py`'s frame pump owns pacing and calls this once per tick.
    """

    def __init__(
        self,
        controller: PlatformController,
        max_width: int = 1280,
        quality: int = 60,
        image_format: str = "jpeg",
        skip_unchanged: bool = True,
    ) -> None:
        if image_format not in ("webp", "jpeg"):
            raise ValueError(f"unsupported image_format: {image_format!r}")
        self._controller = controller
        self._max_width = max(2, max_width)
        self._quality = quality
        self._format = image_format
        self._skip_unchanged = skip_unchanged
        self._last_shot: Frame | None = None

    @property
    def quality(self) -> int:
        return self._quality

    @quality.setter
    def quality(self, value: int) -> None:
        # Mutable so the frame pump's adaptive-quality controller (transport/control.py)
        # can dial encode quality down/up between ticks in response to send backpressure,
        # without recreating the encoder (which would also drop the unchanged-frame
        # dedup's last-shot cache for no reason).
        self._quality = value

    def capture_frame(self) -> CompressedFrame | None:
        """SYNC — must only ever be called via run_in_executor. Grabs one frame, scales
        it to at most `max_width` wide (aspect preserved), and compresses it. Returns
        `None` if `skip_unchanged` is on and the controller signaled an identical screen
        (see module docstring) — there is nothing new to send this tick."""
        shot = self._controller.capture()

        if self._skip_unchanged and shot is self._last_shot:
            return None
        self._last_shot = shot

        img = Image.frombuffer(
            "RGBA", (shot.width, shot.height), shot.data, "raw", "BGRA", 0, 1
        ).convert("RGB")

        target_w, target_h = self._scaled_size(shot.width, shot.height)
        if (target_w, target_h) != (shot.width, shot.height):
            img = img.resize((target_w, target_h), Image.BILINEAR)

        buf = io.BytesIO()
        if self._format == "webp":
            img.save(buf, format="WEBP", quality=self._quality, method=_WEBP_METHOD)
        else:
            img.save(buf, format="JPEG", quality=self._quality)

        return CompressedFrame(
            format=self._format,
            width=target_w,
            height=target_h,
            data=buf.getvalue(),
            captured_at_ms=int(time.time() * 1000),
        )

    def _scaled_size(self, width: int, height: int) -> tuple[int, int]:
        if width > self._max_width:
            scale = self._max_width / width
            width = self._max_width
            height = max(2, round(height * scale))
        # Even dimensions aren't required by WebP/JPEG, but keeping them avoids any
        # off-by-one surprises if a future format does need them.
        width -= width % 2
        height -= height % 2
        return max(2, width), max(2, height)
