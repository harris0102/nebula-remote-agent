"""Tests for media/screen.py — confirms the capture -> scale -> compress path works end
to end against a FakeController, without needing a real display or a WebRTC encoder."""

from __future__ import annotations

from PIL import Image

from remote_agent.media.screen import ScreenEncoder
from remote_agent.platform.base import Frame


def _decode(frame) -> Image.Image:
    import io

    return Image.open(io.BytesIO(frame.data))


class RepeatingController:
    """A controller double whose capture() returns a pre-set sequence of Frame objects
    by identity — standing in for WindowsController's "same object == unchanged screen"
    contract (see platform/windows.py) without needing real bettercam."""

    def __init__(self, frames: list[Frame]) -> None:
        self._frames = list(frames)
        self._i = 0
        self.capture_count = 0

    @property
    def os_name(self) -> str:
        return "fake"

    def capture(self) -> Frame:
        self.capture_count += 1
        frame = self._frames[min(self._i, len(self._frames) - 1)]
        self._i += 1
        return frame


class TestScreenEncoderCapture:
    def test_capture_frame_produces_a_decodable_webp(self, controller):
        encoder = ScreenEncoder(controller, max_width=1280, quality=60, image_format="webp")
        frame = encoder.capture_frame()

        assert frame.format == "webp"
        assert controller.capture_count == 1
        img = _decode(frame)
        assert img.format == "WEBP"
        assert img.size == (frame.width, frame.height)

    def test_capture_frame_produces_a_decodable_jpeg(self, controller):
        encoder = ScreenEncoder(controller, max_width=1280, quality=60, image_format="jpeg")
        frame = encoder.capture_frame()

        assert frame.format == "jpeg"
        img = _decode(frame)
        assert img.format == "JPEG"
        assert img.size == (frame.width, frame.height)

    def test_downscales_to_configured_max_width(self, controller):
        # FakeController defaults to 1920x1080 (see conftest.py).
        encoder = ScreenEncoder(controller, max_width=1280)
        frame = encoder.capture_frame()

        assert frame.width == 1280
        # Aspect ratio preserved: 1920x1080 -> 1280x720.
        assert frame.height == 720

    def test_leaves_small_screens_unscaled(self, controller):
        encoder = ScreenEncoder(controller, max_width=1920)
        frame = encoder.capture_frame()

        assert frame.width == 1920
        assert frame.height == 1080

    def test_captured_at_ms_is_a_real_timestamp(self, controller):
        import time

        before = int(time.time() * 1000)
        frame = ScreenEncoder(controller).capture_frame()
        after = int(time.time() * 1000)

        assert before <= frame.captured_at_ms <= after

    def test_higher_quality_produces_larger_or_equal_output(self, controller):
        low = ScreenEncoder(controller, quality=10, image_format="jpeg").capture_frame()
        high = ScreenEncoder(controller, quality=95, image_format="jpeg").capture_frame()

        assert len(high.data) >= len(low.data)

    async def test_capture_runs_off_the_event_loop(self, controller, monkeypatch):
        """capture_frame() itself is sync; the caller (the frame pump) must invoke it via
        run_in_executor, never inline on the event loop (agent/CLAUDE.md golden rule #1).
        This test proves the executor call actually crosses a thread boundary."""
        import asyncio
        import threading

        calling_thread: list[int] = []
        real_capture = controller.capture

        def spy_capture():
            calling_thread.append(threading.get_ident())
            return real_capture()

        monkeypatch.setattr(controller, "capture", spy_capture)
        encoder = ScreenEncoder(controller)

        loop = asyncio.get_running_loop()
        frame = await loop.run_in_executor(None, encoder.capture_frame)

        assert frame is not None
        assert calling_thread[0] != threading.get_ident()


class TestScreenEncoderScaling:
    def test_scaled_size_preserves_reasonable_dims(self, controller):
        encoder = ScreenEncoder(controller, max_width=1281)  # odd max_width on purpose
        w, h = encoder._scaled_size(1920, 1081)  # odd source height on purpose
        assert w % 2 == 0
        assert h % 2 == 0

    def test_scaled_size_no_op_below_threshold(self, controller):
        encoder = ScreenEncoder(controller, max_width=1280)
        w, h = encoder._scaled_size(800, 600)
        assert (w, h) == (800, 600)


class TestScreenEncoderValidation:
    def test_rejects_unknown_format(self, controller):
        import pytest

        with pytest.raises(ValueError, match="unsupported image_format"):
            ScreenEncoder(controller, image_format="bmp")


class TestScreenEncoderSkipUnchanged:
    def test_identical_frame_object_yields_none(self):
        same_frame = Frame(width=20, height=10, data=bytes(20 * 10 * 4))
        rc = RepeatingController([same_frame, same_frame, same_frame])
        encoder = ScreenEncoder(rc, skip_unchanged=True)

        first = encoder.capture_frame()
        second = encoder.capture_frame()
        third = encoder.capture_frame()

        assert first is not None
        assert second is None
        assert third is None
        assert rc.capture_count == 3  # capture() is still called every tick

    def test_new_frame_object_after_unchanged_is_encoded(self):
        f1 = Frame(width=20, height=10, data=bytes(20 * 10 * 4))
        f2 = Frame(width=20, height=10, data=bytes(20 * 10 * 4))
        rc = RepeatingController([f1, f1, f2])
        encoder = ScreenEncoder(rc, skip_unchanged=True)

        assert encoder.capture_frame() is not None  # f1: new
        assert encoder.capture_frame() is None  # f1 again: unchanged
        assert encoder.capture_frame() is not None  # f2: new again

    def test_skip_unchanged_disabled_encodes_every_call(self):
        same_frame = Frame(width=20, height=10, data=bytes(20 * 10 * 4))
        rc = RepeatingController([same_frame, same_frame])
        encoder = ScreenEncoder(rc, skip_unchanged=False)

        assert encoder.capture_frame() is not None
        assert encoder.capture_frame() is not None

    def test_default_controller_never_dedups(self, controller):
        # The shared FakeController (mss-like: always a fresh Frame object) must never
        # trigger the skip — this is the "backend can't tell, so don't skip" default.
        encoder = ScreenEncoder(controller)
        assert encoder.capture_frame() is not None
        assert encoder.capture_frame() is not None
