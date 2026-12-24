"""Tests for WindowsController's screen capture backend: bettercam (DirectX Desktop
Duplication) as primary, mss as automatic fallback.

Real-backend tests run for real against this machine's actual display (this suite only
runs on Windows anyway — the portability boundary is what keeps the rest of the codebase
from caring). Failure-path tests (init failure, mid-session grab failure, warm-up
exhaustion) inject failures by patching `bettercam.create`, since forcing an actual GPU/
driver failure isn't something a unit test can do — this still exercises the exact code
path `WindowsController` runs, just with a controlled double standing in for the camera.
"""

from __future__ import annotations

import numpy as np
import pytest
from pynput import mouse as _mouse

from remote_agent.platform.windows import WindowsController


class FakeCam:
    """Stands in for a bettercam camera. `grab_values` is consumed in order; once
    exhausted, returns None forever — matching real bettercam's "unchanged screen"
    semantics (it signals no-new-frame with None, not by repeating the last array)."""

    def __init__(self, grab_values: list) -> None:
        self._queue = list(grab_values)
        self.grab_calls = 0

    def grab(self, region=None):
        self.grab_calls += 1
        if self._queue:
            return self._queue.pop(0)
        return None


def _arr(h: int = 10, w: int = 20) -> np.ndarray:
    return np.zeros((h, w, 4), dtype=np.uint8)


# ---------------------------------------------------------------------------
# Real backend (this machine)
# ---------------------------------------------------------------------------

class TestRealBackend:
    def test_controller_initializes_with_a_working_backend(self):
        controller = WindowsController()
        # Whichever backend actually won on this machine, init must leave the
        # controller in a fully usable state.
        assert controller._cam is not None or controller._sct is not None

    def test_capture_returns_a_valid_frame(self):
        controller = WindowsController()
        frame = controller.capture()

        info = controller.screen_info()
        assert frame.width == info.width
        assert frame.height == info.height
        assert len(frame.data) == frame.width * frame.height * 4

    def test_screen_info_matches_capture_dimensions_repeatedly(self):
        controller = WindowsController()
        f1 = controller.capture()
        f2 = controller.capture()
        assert f1.width == f2.width
        assert f1.height == f2.height


# ---------------------------------------------------------------------------
# "Only new frames": unchanged grab must never crash or produce a black/empty frame
# ---------------------------------------------------------------------------

class TestUnchangedFrameHandling:
    def test_none_grab_returns_cached_last_frame(self, monkeypatch):
        first = _arr()
        cam = FakeCam([first])  # warm-up consumes this; every grab() after is None
        monkeypatch.setattr("bettercam.create", lambda **kw: cam)

        controller = WindowsController()
        assert controller._cam is cam

        frame_a = controller.capture()  # grab() -> None -> cached warm-up frame
        frame_b = controller.capture()  # grab() -> None again -> same cached object

        assert frame_a is frame_b
        assert frame_b.width == 20
        assert frame_b.height == 10
        assert len(frame_b.data) == 20 * 10 * 4

    def test_new_frame_after_unchanged_grabs_is_a_distinct_frame(self, monkeypatch):
        first = _arr(10, 20)
        second = _arr(10, 20)
        cam = FakeCam([first])
        monkeypatch.setattr("bettercam.create", lambda **kw: cam)

        controller = WindowsController()
        frame_a = controller.capture()

        cam._queue.append(second)
        frame_b = controller.capture()

        assert frame_a is not frame_b

    def test_never_returns_none_to_caller(self, monkeypatch):
        # grab() returns None forever except the very first warm-up call.
        cam = FakeCam([_arr()])
        monkeypatch.setattr("bettercam.create", lambda **kw: cam)

        controller = WindowsController()
        for _ in range(10):
            frame = controller.capture()
            assert frame is not None
            assert len(frame.data) > 0


# ---------------------------------------------------------------------------
# mss fallback: init failure and mid-session grab failure
# ---------------------------------------------------------------------------

class TestMssFallback:
    def test_falls_back_to_mss_if_create_raises(self, monkeypatch):
        def boom(**kw):
            raise RuntimeError("simulated: no GPU driver support for duplication")

        monkeypatch.setattr("bettercam.create", boom)

        controller = WindowsController()
        assert controller._cam is None
        assert controller._sct is not None

        frame = controller.capture()
        assert frame.width > 0 and frame.height > 0
        assert len(frame.data) == frame.width * frame.height * 4

    def test_falls_back_to_mss_if_create_returns_none(self, monkeypatch):
        monkeypatch.setattr("bettercam.create", lambda **kw: None)

        controller = WindowsController()
        assert controller._cam is None
        assert controller._sct is not None
        assert controller.capture() is not None

    def test_falls_back_to_mss_if_warmup_never_gets_a_frame(self, monkeypatch):
        cam = FakeCam([])  # grab() always returns None -> warm-up exhausts and gives up
        monkeypatch.setattr("bettercam.create", lambda **kw: cam)
        monkeypatch.setattr(
            "remote_agent.platform.windows._DXCAM_WARMUP_ATTEMPTS", 3
        )
        monkeypatch.setattr(
            "remote_agent.platform.windows._DXCAM_WARMUP_INTERVAL_S", 0.0
        )

        controller = WindowsController()
        assert controller._cam is None
        assert controller._sct is not None
        assert cam.grab_calls == 3
        assert controller.capture() is not None

    def test_mid_session_grab_failure_falls_back_without_crashing(self, monkeypatch):
        cam = FakeCam([_arr()])
        monkeypatch.setattr("bettercam.create", lambda **kw: cam)

        controller = WindowsController()
        assert controller._cam is cam

        def boom(region=None):
            raise RuntimeError("simulated: DXGI_ERROR_DEVICE_REMOVED")

        monkeypatch.setattr(cam, "grab", boom)

        frame = controller.capture()  # must not raise
        assert frame is not None
        assert controller._cam is None  # dropped to mss for the rest of the session
        assert controller._sct is not None

        # subsequent captures keep working via mss
        frame2 = controller.capture()
        assert frame2 is not None


# ---------------------------------------------------------------------------
# Portability: capture() output shape is identical regardless of backend
# ---------------------------------------------------------------------------

class FakeMouse:
    """Stands in for pynput's mouse.Controller — records calls, tracks position, so
    pointer/button/scroll logic can be tested without touching the real OS cursor."""

    def __init__(self, start: tuple[int, int] = (0, 0)) -> None:
        self._pos = start
        self.pressed: list = []
        self.released: list = []
        self.clicked: list[tuple] = []
        self.scrolled: list[tuple[int, int]] = []

    @property
    def position(self):
        return self._pos

    @position.setter
    def position(self, pos):
        self._pos = pos

    def press(self, button) -> None:
        self.pressed.append(button)

    def release(self, button) -> None:
        self.released.append(button)

    def click(self, button, count: int = 1) -> None:
        self.clicked.append((button, count))

    def scroll(self, dx, dy) -> None:
        self.scrolled.append((dx, dy))


# ---------------------------------------------------------------------------
# Relative pointer movement (trackpad-style) — docs/PROTOCOL.md
# ---------------------------------------------------------------------------

class TestMoveMouseRelative:
    def test_moves_by_normalized_delta_converted_to_pixels(self):
        controller = WindowsController()
        controller._mouse = FakeMouse(start=(100, 100))

        controller.move_mouse_relative(0.1, 0.05)

        expected_x = 100 + round(0.1 * controller._w)
        expected_y = 100 + round(0.05 * controller._h)
        assert controller._mouse.position == (expected_x, expected_y)

    def test_negative_delta_moves_the_other_way(self):
        controller = WindowsController()
        controller._mouse = FakeMouse(start=(500, 500))

        controller.move_mouse_relative(-0.05, -0.05)

        expected_x = 500 - round(0.05 * controller._w)
        expected_y = 500 - round(0.05 * controller._h)
        assert controller._mouse.position == (expected_x, expected_y)

    def test_clamps_to_screen_bounds_at_the_low_edge(self):
        controller = WindowsController()
        controller._mouse = FakeMouse(start=(5, 5))

        controller.move_mouse_relative(-10.0, -10.0)  # absurdly large — must clamp, not error

        assert controller._mouse.position == (0, 0)

    def test_clamps_to_screen_bounds_at_the_high_edge(self):
        controller = WindowsController()
        controller._mouse = FakeMouse(start=(controller._w - 5, controller._h - 5))

        controller.move_mouse_relative(10.0, 10.0)

        assert controller._mouse.position == (controller._w - 1, controller._h - 1)

    def test_repeated_small_deltas_move_in_the_right_direction(self):
        controller = WindowsController()
        controller._mouse = FakeMouse(start=(0, 0))

        for _ in range(5):
            controller.move_mouse_relative(0.01, 0.0)

        expected_x = round(0.01 * controller._w) * 5
        assert controller._mouse.position[0] > 0
        assert controller._mouse.position[1] == 0
        # Independent per-call rounding can drift slightly from the naive product.
        assert abs(controller._mouse.position[0] - expected_x) <= 5


# ---------------------------------------------------------------------------
# Button press/release/double-click — the primitives a drag/click/right-click
# gesture composes from (docs/PROTOCOL.md "Relative pointer")
# ---------------------------------------------------------------------------

class TestPointerButtons:
    def test_mouse_down_presses_at_current_position_without_moving(self):
        controller = WindowsController()
        controller._mouse = FakeMouse(start=(42, 42))

        controller.mouse_down("left")

        assert controller._mouse.pressed == [_mouse.Button.left]
        assert controller._mouse.position == (42, 42)

    def test_mouse_up_releases(self):
        controller = WindowsController()
        controller._mouse = FakeMouse()

        controller.mouse_up("right")

        assert controller._mouse.released == [_mouse.Button.right]

    def test_double_click_sends_two_clicks_of_the_given_button(self):
        controller = WindowsController()
        controller._mouse = FakeMouse()

        controller.double_click("left")

        assert controller._mouse.clicked == [(_mouse.Button.left, 2)]

    def test_middle_button_is_supported(self):
        controller = WindowsController()
        controller._mouse = FakeMouse()

        controller.mouse_down("middle")
        controller.mouse_up("middle")

        assert controller._mouse.pressed == [_mouse.Button.middle]
        assert controller._mouse.released == [_mouse.Button.middle]

    def test_unrecognized_button_defaults_to_left(self):
        controller = WindowsController()
        controller._mouse = FakeMouse()

        controller.mouse_down("bogus")

        assert controller._mouse.pressed == [_mouse.Button.left]


# ---------------------------------------------------------------------------
# Scroll — two-finger drag on the phone
# ---------------------------------------------------------------------------

class TestScroll:
    def test_scroll_forwards_wheel_steps_unchanged(self):
        controller = WindowsController()
        controller._mouse = FakeMouse()

        controller.scroll(2, -3)

        assert controller._mouse.scrolled == [(2, -3)]


class TestGetCursorPosition:
    def test_returns_normalized_position_matching_mouse(self):
        controller = WindowsController()
        controller._mouse = FakeMouse(start=(controller._w // 2, controller._h // 4))

        info = controller.get_cursor_position()

        assert info.x == pytest.approx(0.5, abs=0.01)
        assert info.y == pytest.approx(0.25, abs=0.01)

    def test_clamps_out_of_bounds_position(self):
        controller = WindowsController()
        controller._mouse = FakeMouse(start=(-100, controller._h + 500))

        info = controller.get_cursor_position()

        assert info.x == 0.0
        assert info.y == 1.0

    def test_shape_is_one_of_the_documented_set_on_real_hardware(self):
        # Integration-style, like TestRealBackend above: exercises the real
        # GetCursorInfo/LoadCursorW ctypes call on this machine.
        controller = WindowsController()
        info = controller.get_cursor_position()
        assert info.shape in {"arrow", "text", "hand", "resize", "wait", "unknown"}

    def test_shape_falls_back_to_arrow_if_get_cursor_info_reports_failure(self, monkeypatch):
        from remote_agent.platform import windows as windows_module

        monkeypatch.setattr(windows_module._user32, "GetCursorInfo", lambda *a: 0)
        controller = WindowsController()
        assert controller._cursor_shape() == "arrow"

    def test_shape_falls_back_to_arrow_on_unexpected_exception(self, monkeypatch):
        from remote_agent.platform import windows as windows_module

        def boom(*a):
            raise OSError("simulated ctypes failure")

        monkeypatch.setattr(windows_module._user32, "GetCursorInfo", boom)
        controller = WindowsController()
        assert controller._cursor_shape() == "arrow"


class TestBackendOutputParity:
    def test_dxcam_and_mss_frames_have_the_same_shape(self, monkeypatch):
        cam = FakeCam([_arr(h=15, w=25)])
        monkeypatch.setattr("bettercam.create", lambda **kw: cam)
        dxcam_controller = WindowsController()
        dxcam_frame = dxcam_controller.capture()

        monkeypatch.setattr("bettercam.create", lambda **kw: (_ for _ in ()).throw(
            RuntimeError("force mss")
        ))
        mss_controller = WindowsController()
        mss_frame = mss_controller.capture()

        # Different actual dimensions (fake vs. real display), but same *shape of
        # contract*: both are Frame(width, height, data) with data sized w*h*4.
        assert len(dxcam_frame.data) == dxcam_frame.width * dxcam_frame.height * 4
        assert len(mss_frame.data) == mss_frame.width * mss_frame.height * 4
        assert isinstance(dxcam_frame.data, bytes)
        assert isinstance(mss_frame.data, bytes)
