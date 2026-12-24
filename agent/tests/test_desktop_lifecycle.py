"""The window's Stop/Start/Restart controls, and showing a real reason when it stops.

The reported bug: `desktop.runner` caught every exception and posted the fixed string
"the agent stopped — see Activity". Activity could not show it either, because
`UiLogHandler` forwarded only `record.getMessage()` and dropped `exc_info` — so the
traceback went to stderr, which is `None` in the packaged windowed build. A crash
produced no recoverable information anywhere.
"""

from __future__ import annotations

import logging
import threading
import time

from remote_agent.desktop.bridge import UiBridge, UiLogHandler
from remote_agent.desktop.runner import DesktopRunner, _describe


def drain_kinds(bridge: UiBridge, kind: str) -> list[dict]:
    return [event.data for event in bridge.drain(limit=500) if event.kind == kind]


# --------------------------------------------------------------------------------
# The traceback actually reaching the UI
# --------------------------------------------------------------------------------


class TestTracebacksReachTheUi:
    def test_exc_info_is_forwarded_not_dropped(self):
        """The root cause. `log.exception` must arrive with its traceback attached."""
        bridge = UiBridge()
        handler = UiLogHandler(bridge)
        logger = logging.getLogger("nebula-test-exc")
        logger.addHandler(handler)
        logger.propagate = False
        try:
            try:
                raise ValueError("the tunnel died and took everything with it")
            except ValueError:
                logger.exception("the agent stopped")
        finally:
            logger.removeHandler(handler)

        messages = [row["message"] for row in drain_kinds(bridge, "log")]
        assert messages, "nothing was forwarded at all"
        blob = "\n".join(messages)
        assert "the agent stopped" in blob
        assert "ValueError" in blob, "the exception type must survive"
        assert "the tunnel died" in blob, "the message must survive"
        assert "Traceback" in blob, "the traceback must survive"

    def test_a_plain_log_line_is_unchanged(self):
        bridge = UiBridge()
        handler = UiLogHandler(bridge)
        logger = logging.getLogger("nebula-test-plain")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)  # or the root level filters it before the handler
        logger.propagate = False
        try:
            logger.info("tunnel is live: %s", "https://x.trycloudflare.com")
        finally:
            logger.removeHandler(handler)

        rows = drain_kinds(bridge, "log")
        assert rows[0]["message"] == "tunnel is live: https://x.trycloudflare.com"
        assert "Traceback" not in rows[0]["message"]

    def test_logging_never_raises_into_the_agent(self):
        """A UI problem must not become an agent problem, traceback formatting included."""
        bridge = UiBridge()
        handler = UiLogHandler(bridge)
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", None, None)
        record.exc_info = ("not", "a valid", "exc_info triple")  # type: ignore[assignment]
        handler.emit(record)  # must not raise


class TestDescribe:
    def test_it_names_the_type_and_the_message(self):
        assert _describe(RuntimeError("no route to host")) == "RuntimeError: no route to host"

    def test_an_empty_message_still_names_the_type(self):
        """`str(KeyError())` and friends are empty, which is how a status line became a
        blank space where the reason should be."""
        assert _describe(RuntimeError()) == "RuntimeError"

    def test_a_keyerror_is_legible(self):
        assert _describe(KeyError("tunnel")) == "KeyError: 'tunnel'"


# --------------------------------------------------------------------------------
# Stop / Start / Restart
# --------------------------------------------------------------------------------


class TestLifecycleReporting:
    """The runner's thread wrapper, driven with a stub agent so no tunnel is involved."""

    @staticmethod
    def _runner_with_agent(monkeypatch, body):
        runner = DesktopRunner({}, start_hidden=True)
        from remote_agent import __main__ as entrypoint

        async def fake_run_agent(cfg, *, ui=None, stop_event=None):
            await body(ui, stop_event)

        monkeypatch.setattr(entrypoint, "run_agent", fake_run_agent)
        return runner

    def test_a_crash_reports_the_real_reason_not_a_fixed_string(self, monkeypatch):
        """The reported bug, end to end through the runner's thread."""
        async def explode(ui, stop_event):
            raise RuntimeError("cloudflared exited: network is unreachable")

        runner = self._runner_with_agent(monkeypatch, explode)
        runner.start_agent()
        runner._thread.join(timeout=5)

        statuses = drain_kinds(runner.bridge, "status")
        errors = [s for s in statuses if s.get("state") == "error"]
        assert errors, "no error status was published"
        detail = errors[-1]["detail"]
        assert "RuntimeError" in detail
        assert "network is unreachable" in detail
        assert "see Activity" not in detail
        assert errors[-1]["agent_running"] is False

    def test_stop_is_immediate_even_while_the_agent_is_busy(self, monkeypatch):
        """The reported bug: Stop did nothing until startup finished, so during a
        4/8/16/32s retry sequence it looked broken for up to a minute."""
        import asyncio

        entered = threading.Event()

        async def long_startup(ui, stop_event):
            entered.set()
            await asyncio.sleep(300)  # stands in for the tunnel retry sequence

        runner = self._runner_with_agent(monkeypatch, long_startup)
        runner.start_agent()
        assert entered.wait(timeout=5)

        started = time.monotonic()
        runner.stop_agent()
        elapsed = time.monotonic() - started

        assert elapsed < 5.0, f"stop took {elapsed:.1f}s — it should be immediate"
        assert runner._thread is None
        statuses = drain_kinds(runner.bridge, "status")
        assert any(s.get("state") == "stopped" for s in statuses)
        assert statuses[-1]["agent_running"] is False

    def test_the_agents_own_teardown_still_runs_on_stop(self, monkeypatch):
        """Cancellation must unwind through `run_agent`'s `finally`, or Stop leaves a
        cloudflared subprocess and an open store behind."""
        import asyncio

        torn_down = threading.Event()
        entered = threading.Event()

        async def with_teardown(ui, stop_event):
            entered.set()
            try:
                await asyncio.sleep(300)
            finally:
                torn_down.set()

        runner = self._runner_with_agent(monkeypatch, with_teardown)
        runner.start_agent()
        assert entered.wait(timeout=5)
        runner.stop_agent()

        assert torn_down.is_set(), "teardown was skipped"

    def test_restart_stops_then_starts_again(self, monkeypatch):
        import asyncio

        starts = []
        entered = threading.Event()

        async def counting(ui, stop_event):
            starts.append(1)
            entered.set()
            await asyncio.sleep(300)

        runner = self._runner_with_agent(monkeypatch, counting)
        runner.start_agent()
        assert entered.wait(timeout=5)
        entered.clear()

        runner.restart_agent()
        assert entered.wait(timeout=5)
        assert len(starts) == 2
        runner.stop_agent()

    def test_starting_twice_does_not_start_two_agents(self, monkeypatch):
        import asyncio

        starts = []
        entered = threading.Event()

        async def counting(ui, stop_event):
            starts.append(1)
            entered.set()
            await asyncio.sleep(300)

        runner = self._runner_with_agent(monkeypatch, counting)
        runner.start_agent()
        assert entered.wait(timeout=5)
        runner.start_agent()  # a second press of Start
        time.sleep(0.2)

        assert len(starts) == 1
        runner.stop_agent()

    def test_stop_on_an_agent_that_is_not_running_is_harmless(self):
        DesktopRunner({}, start_hidden=True).stop_agent()  # must not raise


class TestTunnelActions:
    def test_retry_now_reaches_the_supervisor(self):
        runner = DesktopRunner({}, start_hidden=True)
        calls = []

        class FakeSupervisor:
            def retry_now(self):
                calls.append(1)

        runner.attach_tunnel(FakeSupervisor())
        runner.retry_tunnel_now()
        assert calls == [1]

    def test_retry_now_without_a_tunnel_is_harmless(self):
        DesktopRunner({}, start_hidden=True).retry_tunnel_now()  # must not raise

    def test_lifecycle_actions_do_not_block_the_caller(self, monkeypatch):
        """`handle_action` runs on Tk's thread; a Stop that joined the agent thread there
        would freeze the window for the duration of its own shutdown."""
        import asyncio

        entered = threading.Event()

        async def slow(ui, stop_event):
            entered.set()
            await asyncio.sleep(300)

        runner = DesktopRunner({}, start_hidden=True)
        from remote_agent import __main__ as entrypoint

        async def fake_run_agent(cfg, *, ui=None, stop_event=None):
            await slow(ui, stop_event)

        monkeypatch.setattr(entrypoint, "run_agent", fake_run_agent)

        runner.start_agent()
        assert entered.wait(timeout=5)

        started = time.monotonic()
        runner.handle_action("stop_agent", {})
        assert time.monotonic() - started < 0.5, "handle_action blocked the UI thread"

        for _ in range(50):
            if runner._thread is None:
                break
            time.sleep(0.1)
        assert runner._thread is None
