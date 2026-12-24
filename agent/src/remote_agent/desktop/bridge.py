"""Two event loops, safely.

The agent is one asyncio loop that must never block (agent/CLAUDE.md's first rule): it is
serving a WebSocket, pumping compressed screen frames at up to 15fps, and running Whisper
in an executor. Tk is a second, entirely separate event loop that owns the UI thread. They
cannot be merged, and the usual shortcut — calling `root.update()` from an asyncio task —
is a trap: it runs Tk's event handling *inside* an asyncio callback, so a modal dialog or
a slow redraw stalls the frame pump.

So they run properly side by side:

    MAIN THREAD          Tk's mainloop. Owns every widget. Never awaits anything.
    AGENT THREAD         its own asyncio loop, running the whole agent unchanged.

and everything crossing between them goes through this module:

    agent -> UI   `post()` puts an immutable event on a `queue.Queue`; Tk drains it from
                  an `after()` tick. `queue.Queue` is the one primitive that is safe in
                  both worlds — asyncio-side it never blocks because the queue is
                  unbounded, Tk-side it is a plain non-blocking `get_nowait` loop.
    UI -> agent   `call()` uses `asyncio.run_coroutine_threadsafe`, which is exactly what
                  it is for, and returns a `concurrent.futures.Future` the UI can ignore
                  or poll without blocking.

The one rule this module enforces by construction: **no Tk object ever crosses into the
agent thread, and no coroutine is ever awaited on the UI thread.**
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
import traceback
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

#: How often Tk drains the queue. 20/second is imperceptible for status text and log
#: lines, and cheap.
DRAIN_INTERVAL_MS = 50

#: A cap on the backlog. If the UI is not draining (minimised, or wedged), the agent must
#: not accumulate an unbounded list of log lines in memory — the oldest are dropped, which
#: for a live activity view is the right thing to lose.
MAX_PENDING = 2000


@dataclass(frozen=True)
class Event:
    """One thing the agent wants the UI to know. Immutable and plain — it crosses a
    thread boundary, so it must not be a live object with methods that touch agent
    state."""

    kind: str  # "status" | "log" | "pairing" | "memory" | "notify"
    data: dict[str, Any] = field(default_factory=dict)
    at: float = field(default_factory=time.time)


class UiBridge:
    """The queue in one direction and the loop handle in the other."""

    def __init__(self) -> None:
        self._events: queue.Queue[Event] = queue.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._dropped = 0

    # ---- agent side ----------------------------------------------------------

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Called once from the agent thread, as soon as its loop exists."""
        self._loop = loop
        self._ready.set()

    def post(self, kind: str, **data: Any) -> None:
        """Send an event to the UI. Safe from any thread; never blocks; never raises.

        Called from the agent's hot paths (every status change, every log line), so it
        cannot be allowed to fail or stall — a UI problem must not become an agent
        problem.
        """
        if self._events.qsize() >= MAX_PENDING:
            try:
                self._events.get_nowait()  # drop the oldest
                self._dropped += 1
            except queue.Empty:
                pass
        try:
            self._events.put_nowait(Event(kind, data))
        except Exception:  # pragma: no cover - Queue.put_nowait on an unbounded queue
            log.debug("could not post %s to the UI", kind, exc_info=True)

    # ---- UI side -------------------------------------------------------------

    def drain(self, limit: int = 200) -> list[Event]:
        """Take up to `limit` pending events. Called from Tk's `after` tick.

        Bounded so a burst (a workflow running twenty steps) can't turn one UI tick into
        a long one; whatever is left arrives on the next tick, 50ms later.
        """
        events: list[Event] = []
        for _ in range(limit):
            try:
                events.append(self._events.get_nowait())
            except queue.Empty:
                break
        return events

    def call(
        self, coro: Coroutine[Any, Any, Any], *, on_done: Callable[[Any], None] | None = None
    ) -> None:
        """Run a coroutine on the AGENT's loop from the UI thread.

        Fire-and-forget by default. `on_done` receives the result (or the exception) and
        is invoked on the agent thread, so a UI callback must marshal itself back with
        `post()` rather than touching widgets directly — which is why it takes a plain
        value and not a widget.
        """
        if self._loop is None:
            log.warning("UI asked the agent to do something before its loop existed")
            coro.close()
            return

        future = asyncio.run_coroutine_threadsafe(coro, self._loop)

        if on_done is not None:
            def _done(fut) -> None:
                try:
                    on_done(fut.result())
                except Exception as error:  # surfaced, never swallowed into a dead future
                    log.warning("UI-initiated call failed: %s", error, exc_info=True)

            future.add_done_callback(_done)
        else:
            def _log_failure(fut) -> None:
                error = fut.exception()
                if error is not None:
                    log.warning("UI-initiated call failed: %s", error, exc_info=error)

            future.add_done_callback(_log_failure)

    @property
    def dropped(self) -> int:
        """How many events were discarded because the UI wasn't draining. Shown in the
        log view rather than hidden — a number that climbs means the UI is wedged."""
        return self._dropped

    def wait_ready(self, timeout: float = 10.0) -> bool:
        return self._ready.wait(timeout)


class UiLogHandler(logging.Handler):
    """Feeds the standard logging module into the UI's activity view.

    Attached to the root logger, so the Logs tab shows what the agent is really doing
    rather than a curated subset someone has to remember to update. Formatting stays on
    the UI side; this only forwards the fields.
    """

    def __init__(self, bridge: UiBridge) -> None:
        super().__init__()
        self._bridge = bridge

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            # `record.getMessage()` is the format string only — it does NOT include the
            # traceback. Dropping `exc_info` here is how "the agent stopped unexpectedly"
            # became the entire story: `log.exception(...)` had the real cause attached,
            # it went to stderr, and stderr is None in the packaged windowed build. The
            # Activity tab was the only place left to look and it was the one place the
            # traceback could not reach.
            if record.exc_info:
                message = f"{message}\n{''.join(traceback.format_exception(*record.exc_info))}"
            elif record.exc_text:
                message = f"{message}\n{record.exc_text}"
            self._bridge.post(
                "log",
                level=record.levelname,
                logger=record.name,
                message=message,
                created=record.created,
            )
        except Exception:  # noqa: BLE001, S110 - logging must never raise into
            pass          # the code being logged, whatever went wrong in here.
