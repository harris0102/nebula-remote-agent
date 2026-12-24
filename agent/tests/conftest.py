"""Shared test fixtures: a fake PlatformController and a fake WebSocket connection so the
control channel can be exercised without a real OS backend or a real network socket."""

from __future__ import annotations

import json
from typing import Any

import pytest
import pytest_asyncio

from remote_agent.platform.base import (
    AppEntry,
    CursorInfo,
    Frame,
    PlatformController,
    ScreenElement,
    ScreenInfo,
)
from remote_agent.security.pairing import PairingManager
from remote_agent.security.sessions import SessionManager
from remote_agent.store.db import Store
from remote_agent.transport.control import ControlServer, _Connection


#: Test modules that need something a clean CI machine does not have. Everything still runs
#: by default; CI deselects these by marker (.github/workflows/ci.yml, CONTRIBUTING.md).
_MODULE_MARKERS = {
    "test_windows_controller": "needs_desktop",
    "test_windows_app_resolution": "needs_desktop",
    "test_whisper": "needs_model",
    "test_ollama_live": "needs_ollama",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        marker = _MODULE_MARKERS.get(item.path.stem)
        if marker is not None:
            item.add_marker(getattr(pytest.mark, marker))


class FakeController(PlatformController):
    """Minimal PlatformController stand-in; records mouse moves for assertions.

    `capture()` returns a real, correctly-sized BGRA buffer (not an empty stub) so
    media/screen.py's conversion path is genuinely exercised by anything that calls it.
    """

    def __init__(self, width: int = 1920, height: int = 1080) -> None:
        self.moves: list[tuple[float, float]] = []
        self.clicks: list[tuple[str, float, float]] = []
        self.relative_moves: list[tuple[float, float]] = []
        self.mouse_downs: list[str] = []
        self.mouse_ups: list[str] = []
        self.double_clicks: list[str] = []
        self.scrolls: list[tuple[int, int]] = []
        self.keys: list[tuple[str, list[str]]] = []
        self.typed_text: list[str] = []
        self.reset_input_calls = 0
        self.launched_apps: list[str] = []
        self.clicked_elements: list[str] = []
        self._width = width
        self._height = height
        self.capture_count = 0
        self.cursor_position_calls = 0
        # Tests can override this to exercise different positions/shapes.
        self.cursor_info = CursorInfo(x=0.5, y=0.5, shape="arrow")
        # Tests can override these to exercise fast_path's success/failure branches.
        self.launch_app_result = True
        self.click_element_result = True
        # Phase 4 fix: alias -> real path, test-configurable (empty by default, so
        # anything not explicitly set up resolves to None — "not a known folder" —
        # same as the real PlatformController.resolve_known_folder default).
        self.known_folders: dict[str, str] = {}
        self.volume_calls: list[float] = []
        self.set_volume_result = True
        # Installed-app catalog, test-configurable. Empty by default (same as
        # PlatformController's own default) so existing tests keep exercising the
        # "nothing to fuzzy-match against, fall back to launch_app" path.
        self.apps: tuple[AppEntry, ...] = ()
        self.launched_targets: list[str] = []
        self.launched_with_args: list[tuple[str, str]] = []
        self.launch_target_result = True
        # Screen understanding: empty by default (same as PlatformController's own
        # default — "this backend can't see the screen"), so every pre-existing test
        # keeps exercising the no-screen path. Tests that care set `screen_elements`.
        self.screen_elements: list[ScreenElement] = []
        self.window_title = ""
        self.clicked_element_labels: list[str] = []
        self.click_element_at_result = True
        # Targeted lookup (PlatformController.find_elements). Answered from
        # `screen_elements` with the same filters the real controller pushes down into
        # UI Automation, so a test exercises the same query semantics the driver relies
        # on. `element_children` supplies the `within=` subtree for scoped lookups.
        self.element_children: dict[tuple[int, ...], list[ScreenElement]] = {}
        self.find_calls: list[dict] = []
        # Window focus. Defaults to succeeding and to reporting the focused title back
        # through `window_title`, which is what `foreground_window_title` returns —
        # so a driver that verifies focus by title sees a consistent world.
        self.focused_windows: list[str] = []
        self.focus_window_result = True
        self.focused_elements: list[str] = []
        self.focus_element_result = True
        # Autostart registration (PlatformController.set_run_at_startup).
        self.startup_command: str | None = None
        self.set_run_at_startup_result = True

    @property
    def os_name(self) -> str:
        return "fake"

    def screen_info(self) -> ScreenInfo:
        return ScreenInfo(width=self._width, height=self._height)

    def capture(self) -> Frame:
        self.capture_count += 1
        # Solid-color BGRA buffer, correctly sized — enough to exercise reformat/scale.
        data = bytes((100, 150, 200, 255)) * (self._width * self._height)
        return Frame(width=self._width, height=self._height, data=data)

    def move_mouse(self, nx: float, ny: float) -> None:
        self.moves.append((nx, ny))

    def click(self, button: str, nx: float, ny: float) -> None:
        self.clicks.append((button, nx, ny))

    def get_cursor_position(self) -> CursorInfo:
        self.cursor_position_calls += 1
        return self.cursor_info

    def move_mouse_relative(self, dx: float, dy: float) -> None:
        self.relative_moves.append((dx, dy))

    def mouse_down(self, button: str) -> None:
        self.mouse_downs.append(button)

    def mouse_up(self, button: str) -> None:
        self.mouse_ups.append(button)

    def double_click(self, button: str) -> None:
        self.double_clicks.append(button)

    def scroll(self, dx: int, dy: int) -> None:
        self.scrolls.append((dx, dy))

    def key(self, key: str, mods: list[str] | None = None) -> None:
        self.keys.append((key, list(mods) if mods else []))

    def type_text(self, text: str) -> None:
        self.typed_text.append(text)

    def reset_input(self) -> None:
        # Records the call AND runs the portable base implementation, so a test asserting
        # "the reset released the mouse buttons" is asserting on the real contract in
        # base.py rather than on a stub that only remembers being called.
        self.reset_input_calls += 1
        super().reset_input()

    def launch_app(self, name: str) -> bool:
        self.launched_apps.append(name)
        return self.launch_app_result

    def click_element(self, description: str) -> bool:
        self.clicked_elements.append(description)
        return self.click_element_result

    def resolve_known_folder(self, name: str) -> str | None:
        return self.known_folders.get(name.strip().lower())

    def set_volume(self, percent: float) -> bool:
        self.volume_calls.append(percent)
        return self.set_volume_result

    def app_catalog(self) -> tuple[AppEntry, ...]:
        return self.apps

    def launch_app_target(self, target: str) -> bool:
        # Records BOTH ways: `launched_targets` for tests about resolved targets, and
        # `launched_apps` (via the base implementation's contract) so the many existing
        # assertions on launch_app keep working unchanged.
        self.launched_targets.append(target)
        self.launched_apps.append(target)
        return self.launch_target_result

    def launch_app_with_args(self, entry: AppEntry, arguments: str) -> bool:
        target = entry.exec_target or entry.target
        self.launched_with_args.append((target, arguments))
        return self.launch_target_result

    def get_screen_elements(self, *, max_elements: int = 400) -> tuple[ScreenElement, ...]:
        return tuple(self.screen_elements[:max_elements])

    def foreground_window_title(self) -> str:
        return self.window_title

    def click_element_at(self, element: ScreenElement) -> bool:
        # Records the element rather than synthesizing a click, and does NOT go through
        # the base class's coordinate fallback — a test asserting "it clicked Settings"
        # should be asserting on the element chosen, which is the decision under test,
        # not on a pair of pixel coordinates derived from it.
        self.clicked_element_labels.append(element.label())
        return self.click_element_at_result

    def find_elements(
        self,
        *,
        control_types: tuple[str, ...] = (),
        name_contains: str = "",
        within: ScreenElement | None = None,
        limit: int = 50,
    ) -> tuple[ScreenElement, ...]:
        self.find_calls.append(
            {"control_types": control_types, "name_contains": name_contains,
             "within": within.label() if within is not None else None}
        )
        pool = (
            self.element_children.get(within.handle, [])
            if within is not None
            else self.screen_elements
        )
        needle = name_contains.strip().lower()
        matches = [
            element
            for element in pool
            if (not control_types or element.control_type in control_types)
            and (not needle or needle in element.name.lower())
        ]
        return tuple(matches[:limit])

    def focus_element(self, element: ScreenElement) -> bool:
        # Recorded separately from `clicked_element_labels`: focusing a field and
        # activating a control are different intentions, and a test about typing should
        # be able to assert the field was FOCUSED rather than invoked.
        self.focused_elements.append(element.label())
        return self.focus_element_result

    def focus_window(self, title: str) -> bool:
        self.focused_windows.append(title)
        if self.focus_window_result:
            self.window_title = title
        return self.focus_window_result

    def set_run_at_startup(self, enabled: bool, command: str = "") -> bool:
        if not self.set_run_at_startup_result:
            return False
        self.startup_command = command if enabled else None
        return True

    def runs_at_startup(self) -> bool:
        return self.startup_command is not None


class FakeWebSocket:
    """Stand-in for a websockets ServerConnection: records sent frames, tracks close().

    `send()` accepts both JSON envelope messages (str) and binary video frames (bytes) —
    matching real websockets.Connection.send's dual text/binary behavior — and files them
    into separate lists so tests can assert on either without decoding binary as JSON.
    """

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.sent_binary: list[bytes] = []
        self.closed = False
        self.close_code: int | None = None
        self.close_reason: str | None = None

    async def send(self, message: str | bytes) -> None:
        if isinstance(message, (bytes, bytearray)):
            self.sent_binary.append(bytes(message))
        else:
            self.sent.append(json.loads(message))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code
        self.close_reason = reason

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


@pytest_asyncio.fixture
async def store(tmp_path):
    s = Store(str(tmp_path / "test.sqlite"))
    await s.connect()
    yield s
    await s.close()


@pytest.fixture
def clock():
    """A mutable fake monotonic clock: call clock.advance(seconds) to move it forward."""

    class _Clock:
        def __init__(self) -> None:
            self.t = 1000.0

        def __call__(self) -> float:
            return self.t

        def advance(self, seconds: float) -> None:
            self.t += seconds

    return _Clock()


@pytest.fixture
def pairing(clock):
    return PairingManager(ttl_s=120, clock=clock)


@pytest_asyncio.fixture
async def sessions(store):
    return SessionManager(store, idle_timeout_s=900)


@pytest.fixture
def controller():
    return FakeController()


@pytest_asyncio.fixture
async def server(store, pairing, sessions, controller):
    srv = ControlServer(
        port=0, controller=controller, pairing=pairing, sessions=sessions, store=store,
        media_fps=15, media_max_width=1280, media_quality=60, media_format="webp",
        # Pairing would otherwise kick off a real background frame-pump task on every
        # test that pairs, racing arbitrary `video.frame` sends into `ws.sent` and
        # making `ws.sent[-1]`-style assertions flaky. Tests that specifically exercise
        # the pump start it explicitly (see test_frame_pump.py).
        autostart_video=False,
    )
    import asyncio

    srv.loop = asyncio.get_running_loop()
    return srv


@pytest_asyncio.fixture
async def make_connection(server):
    conns: list[_Connection] = []

    def _make() -> tuple[_Connection, FakeWebSocket]:
        ws = FakeWebSocket()
        conn = _Connection(server, ws)
        conns.append(conn)
        return conn, ws

    yield _make

    # Belt-and-braces: stop any media pumps a test started explicitly, so no background
    # capture/encode/cursor task outlives the test's event loop.
    for conn in conns:
        await conn._stop_media_pumps()
