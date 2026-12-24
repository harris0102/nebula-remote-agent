"""Tests for the desktop window (`remote_agent/desktop/`).

Two things are worth testing here and one is not. The layout is not: pixel positions in a
Tk window are the toolkit's business, and asserting them produces tests that break when
someone changes a padding. What IS worth testing:

  * **The bridge**, because it is the seam between two event loops and a mistake there is
    a hang or a crash in a background thread, which is exactly the class of bug nobody
    notices until a user reports "it just stopped".
  * **The window's reaction to agent events** — that a status event moves the status
    line, that a memory event fills the table, that a log line lands in the activity
    view. These are what the window is FOR, and they can be checked without a human
    looking.

Tk needs a display. Every test that builds a window is skipped when there isn't one,
which is how this stays runnable in a headless CI while still being real on a desktop.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading

import pytest

from remote_agent.desktop.bridge import UiBridge, UiLogHandler
from remote_agent.desktop.starfield import Starfield
from remote_agent.desktop.theme import PALETTE, state_color

tk = pytest.importorskip("tkinter")


#: ONE Tk root for the whole module, created at import and never replaced.
#:
#: Tk keeps interpreter-global state, so repeatedly creating and destroying `Tk()`
#: instances in one process is unreliable — a later root can find `tcl_findLibrary`
#: already torn down by an earlier one, which is exactly what happened when each test
#: made its own. That is a property of Tk, not of anything here, so the tests work with
#: it: one root, every widget under test a child of it, and it outlives them all.
_ROOT: tk.Tk | None
try:
    _ROOT = tk.Tk()
    _ROOT.withdraw()
except tk.TclError:
    _ROOT = None


def _has_display() -> bool:
    return _ROOT is not None


needs_display = pytest.mark.skipif(
    not _has_display(), reason="no display available for Tk"
)


# ---------------------------------------------------------------------------
# The bridge — no Tk needed
# ---------------------------------------------------------------------------


class TestBridge:
    def test_events_cross_in_order(self):
        bridge = UiBridge()
        bridge.post("log", message="first")
        bridge.post("log", message="second")
        events = bridge.drain()
        assert [e.data["message"] for e in events] == ["first", "second"]

    def test_draining_is_bounded_so_one_tick_stays_short(self):
        bridge = UiBridge()
        for i in range(500):
            bridge.post("log", message=str(i))
        assert len(bridge.drain(limit=50)) == 50
        assert len(bridge.drain(limit=1000)) == 450

    def test_a_backlog_drops_the_oldest_rather_than_growing_forever(self):
        # A UI that isn't draining (minimised, wedged) must not turn into a memory leak
        # in the agent. Losing the oldest log lines is the right thing to lose.
        bridge = UiBridge()
        for i in range(3000):
            bridge.post("log", message=str(i))
        drained = bridge.drain(limit=5000)
        assert len(drained) <= 2000
        assert bridge.dropped > 0
        # What survived is the RECENT end.
        assert drained[-1].data["message"] == "2999"

    def test_posting_never_raises(self):
        bridge = UiBridge()
        bridge.post("status", weird=object())  # not JSON-able; must still not raise

    def test_calling_the_agent_before_its_loop_exists_is_survivable(self):
        bridge = UiBridge()

        async def never_runs():
            pass

        bridge.call(never_runs())  # must not raise, must not warn a coroutine into a leak

    def test_a_coroutine_runs_on_the_agent_loop(self):
        bridge = UiBridge()
        ran = threading.Event()
        result: list[str] = []

        def agent_thread():
            async def main():
                bridge.bind_loop(asyncio.get_running_loop())
                await asyncio.sleep(0.4)

            asyncio.run(main())

        thread = threading.Thread(target=agent_thread, daemon=True)
        thread.start()
        assert bridge.wait_ready(2.0)

        async def work():
            result.append("done on the agent loop")
            ran.set()

        bridge.call(work())
        assert ran.wait(2.0)
        assert result == ["done on the agent loop"]
        thread.join(timeout=2.0)

    def test_the_log_handler_forwards_records(self):
        import logging

        bridge = UiBridge()
        logger = logging.getLogger("test.bridge.forwarding")
        logger.propagate = False
        handler = UiLogHandler(bridge)
        logger.addHandler(handler)
        try:
            logger.warning("something %s", "happened")
        finally:
            logger.removeHandler(handler)

        events = bridge.drain()
        assert events[0].kind == "log"
        assert events[0].data["message"] == "something happened"
        assert events[0].data["level"] == "WARNING"


class TestTheme:
    def test_every_state_has_a_colour(self):
        for state in ("live", "thinking", "stopped", "waiting"):
            assert state_color(state).startswith("#")

    def test_an_unknown_state_falls_back_rather_than_failing(self):
        assert state_color("something-new") == PALETTE.muted


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------


@pytest.fixture
def tk_root():
    if _ROOT is None:
        pytest.skip("no display available for Tk")
    return _ROOT


@pytest.fixture
def canvas(tk_root):
    frame = tk.Canvas(tk_root, width=400, height=300)
    frame.pack()
    yield frame
    with contextlib.suppress(tk.TclError):
        frame.destroy()


@pytest.fixture
def window(tk_root):
    from remote_agent.desktop.app import NebulaWindow

    bridge = UiBridge()
    win = NebulaWindow(
        bridge,
        root=tk_root,
        config={
            "ollama": {"model_fast": "llama3.2:3b", "model_planner": "qwen3:8b"},
            "stt": {"model": "tiny"},
            "media": {"quality": 60, "fps": 15},
        },
        reduced_motion=True,  # deterministic: no animation timer racing the assertions
    )
    win.root.update()
    yield win, bridge
    win.quit()


def pump(win, bridge, times: int = 3) -> None:
    """Let the window process what the bridge is holding."""
    for _ in range(times):
        win._drain()
        win.root.update()


@needs_display
class TestWindowReactsToTheAgent:
    def test_it_builds_with_every_tab(self, window):
        win, _bridge = window
        tabs = [win._tabs.tab(i, "text").strip() for i in range(win._tabs.index("end"))]
        assert tabs == ["Status", "Pairing", "Memory", "Activity", "Settings"]

    def test_a_status_event_updates_the_status_line(self, window):
        win, bridge = window
        bridge.post("status", state="live", detail="paired",
                    tunnel_url="https://x-y-z.trycloudflare.com", device="phone-1")
        pump(win, bridge)

        assert "live" in win._status_label.cget("text")
        assert "x-y-z" in win._status_rows["tunnel"].cget("text")
        assert "phone-1" in win._status_rows["device"].cget("text")

    def test_the_status_dot_takes_the_state_colour(self, window):
        win, bridge = window
        bridge.post("status", state="stopped")
        pump(win, bridge)
        assert win._status_dot.itemcget(win._dot, "fill") == state_color("stopped")

    def test_a_log_event_lands_in_the_activity_view(self, window):
        win, bridge = window
        bridge.post("log", level="WARNING", logger="remote_agent.engine.memory",
                    message="refused to learn 'local disk f'")
        pump(win, bridge)

        text = win._log_text.get("1.0", "end")
        assert "refused to learn" in text
        # The `remote_agent.` prefix is stripped — it is on every line and carries nothing.
        assert "engine.memory" in text
        assert "remote_agent.engine.memory" not in text

    def test_the_activity_view_is_bounded(self, window):
        win, _ = window
        for i in range(2600):
            win._append_log(f"line {i}", "INFO")
        lines = int(win._log_text.index("end-1c").split(".")[0])
        assert lines <= 2100, f"the activity view grew to {lines} lines"

    def test_memory_rows_are_shown_with_their_status(self, window):
        win, bridge = window
        bridge.post("memory", rows=[
            {"kind": "alias", "key": "whazzap", "subject": "whazzap", "value": "WhatsApp",
             "evidence": "fuzzy", "status": "promoted", "sightings": 3},
            {"kind": "alias", "key": "maybe", "subject": "maybe", "value": "Something",
             "evidence": "model", "status": "provisional", "sightings": 1},
        ])
        pump(win, bridge)

        rows = win._memory_tree.get_children()
        assert len(rows) == 2
        values = {win._memory_tree.item(r, "values")[2]: win._memory_tree.item(r, "values")
                  for r in rows}
        assert values["whazzap"][0] == "in use"
        # A provisional fact is labelled as recorded-not-applied, which is the whole
        # point of showing it at all.
        assert values["maybe"][0] == "recorded"

    def test_the_pairing_qr_is_drawn(self, window):
        win, bridge = window
        bridge.post("pairing", payload="https://a-b-c.trycloudflare.com|secret", ttl=120)
        pump(win, bridge)

        modules = win._qr_canvas.find_all()
        assert len(modules) > 100, "the QR does not look like a real code"
        assert "120" in win._qr_hint.cget("text")

    def test_an_empty_pairing_payload_clears_rather_than_crashing(self, window):
        win, bridge = window
        bridge.post("pairing", payload="", ttl=0)
        pump(win, bridge)
        assert win._qr_canvas.find_all() == ()

    def test_closing_the_window_hides_it_instead_of_quitting(self, window):
        # The agent is a background service; closing the window by accident must not
        # silently stop the phone working.
        win, _bridge = window
        win.hide_to_tray()
        win.root.update()
        assert win.root.state() == "withdrawn"
        assert not win._closing


@needs_display
class TestStarfieldIsCheap:
    def test_items_are_created_once_and_reused(self, canvas):
        """The property that makes the animation affordable: a frame MOVES items, it does
        not recreate them. A regression here is invisible on screen and expensive in CPU,
        so it is pinned."""
        field = Starfield(canvas, width=400, height=300)
        field.build()
        before = len(canvas.find_all())

        field._running = True
        for _ in range(30):
            field._advance()

        assert len(canvas.find_all()) == before

    def test_reduced_motion_still_paints_but_never_animates(self, canvas):
        field = Starfield(canvas, width=400, height=300, reduced_motion=True)
        field.build()
        assert len(canvas.find_all()) > 0  # the sky is there
        field.start()
        assert field._after_id is None  # ...and no timer was scheduled

    def test_stopping_cancels_the_timer(self, canvas):
        field = Starfield(canvas, width=400, height=300)
        field.build()
        field.start()
        assert field._after_id is not None
        field.stop()
        assert field._after_id is None

    def test_state_changes_are_eased_rather_than_jumped(self, canvas):
        field = Starfield(canvas, width=400, height=300)
        field.build()
        field.set_state("idle")
        for _ in range(50):
            field._advance()
        calm = field._energy

        field.set_state("thinking")
        field._advance()
        assert field._energy > calm  # it moved...
        assert field._energy < field._target_energy  # ...but did not jump there

    def test_a_resize_rebuilds_for_the_new_size(self, canvas):
        field = Starfield(canvas, width=400, height=300)
        field.build()
        field.resize(900, 700)
        assert field.width == 900
        assert all(star.x <= 900 for star in field._stars)

    def test_a_trivial_resize_is_ignored(self, canvas):
        # Drag-resizing fires <Configure> continuously; rebuilding on every pixel would
        # be far more expensive than the animation itself.
        field = Starfield(canvas, width=400, height=300)
        field.build()
        first = list(field._stars)
        field.resize(403, 301)
        assert field._stars == first

    def test_a_nudge_raises_energy_immediately(self, canvas):
        field = Starfield(canvas, width=400, height=300)
        field.build()
        before = field._energy
        field.nudge(0.5)
        assert field._energy > before


class TestLifecycleControls:
    """Stop / Start / Restart / Retry now / New tunnel, on the Status tab.

    Added after a session where the tunnel retried on a 4/8/16/32s backoff with no way to
    cancel it: the only ways out were waiting out the whole sequence or killing the app.
    """

    def test_every_control_is_present(self, window):
        win, _ = window
        assert set(win._control_buttons) == {
            "stop", "start", "restart", "retry", "newtunnel"
        }

    def test_a_press_reaches_the_action_handler(self, window):
        win, _ = window
        seen = []
        win.set_action_handler(lambda action, payload: seen.append(action))

        for key in ("stop", "start", "restart", "retry", "newtunnel"):
            win._control_buttons[key].invoke()

        assert seen == [
            "stop_agent", "start_agent", "restart_agent",
            "retry_tunnel_now", "restart_tunnel",
        ]

    def test_start_is_the_only_one_enabled_once_stopped(self, window):
        """A Stop button that does nothing because it is already stopped teaches people
        the buttons are unreliable."""
        win, bridge = window
        bridge.post("status", state="stopped", detail="stopped", agent_running=False)
        pump(win, bridge)

        assert "disabled" in win._control_buttons["stop"].state()
        assert "disabled" not in win._control_buttons["start"].state()
        assert "disabled" in win._control_buttons["newtunnel"].state()

    def test_the_tunnel_controls_come_back_when_it_runs_again(self, window):
        win, bridge = window
        bridge.post("status", state="stopped", agent_running=False)
        pump(win, bridge)
        bridge.post("status", state="waiting", agent_running=True)
        pump(win, bridge)

        assert "disabled" not in win._control_buttons["retry"].state()
        assert "disabled" not in win._control_buttons["newtunnel"].state()
        assert "disabled" in win._control_buttons["start"].state()

    def test_a_stop_reason_is_shown_in_full(self, window):
        """The reported bug: the UI said "the agent stopped — see Activity" and Activity
        could not show the traceback either."""
        win, bridge = window
        bridge.post("status", state="error", agent_running=False,
                    detail="RuntimeError: cloudflared exited: network is unreachable")
        pump(win, bridge)

        shown = win._status_rows["state"].cget("text")
        assert "RuntimeError" in shown
        assert "network is unreachable" in shown

    def test_the_cost_of_a_new_tunnel_is_stated(self, window):
        """A new tunnel means the phone must re-pair. That is not obvious, and the
        consequence lands somewhere the user is not looking."""
        win, _ = window
        texts = []

        def walk(widget):
            for child in widget.winfo_children():
                with contextlib.suppress(Exception):
                    texts.append(str(child.cget("text")))
                walk(child)

        walk(win.root)
        blob = " ".join(texts).lower()
        assert "scan" in blob and "again" in blob
