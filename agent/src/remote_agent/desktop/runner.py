"""Starting the agent and the window together, without either blocking the other.

Tk must own the main thread — on Windows it is not reliably usable from anywhere else —
and the agent must own an asyncio loop that is never stalled. So:

    main thread     builds the window, runs `mainloop()`, and does nothing else
    agent thread    runs `asyncio.run(...)` over the ordinary agent startup

with `bridge.py` between them. The agent code itself is unchanged and unaware of the UI:
it is fed to the bridge through the logging handler and a handful of explicit `post()`
calls, which is why running headless (`--no-gui`) is still exactly the old behaviour
rather than a second code path.

Shutting down is the fiddly half and is handled explicitly: closing the window signals
the agent thread, waits briefly for it to unwind its own teardown (tunnel, browser,
store), and only then lets the process exit. A tray application that leaves a cloudflared
subprocess behind is a worse bug than a slow exit.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from typing import Any

from .. import paths
from ..engine.memory import Memory
from ..transport.control import PortUnavailable
from .bridge import UiBridge, UiLogHandler

log = logging.getLogger(__name__)

#: How long to wait for the agent thread to finish its own teardown before giving up on
#: a clean exit. Long enough for cloudflared to be terminated and the store closed.
SHUTDOWN_GRACE_S = 8.0


class DesktopRunner:
    """Owns both threads and the handful of actions the UI can ask the agent to take."""

    def __init__(self, config: dict[str, Any], *, start_hidden: bool = False) -> None:
        self._config = config
        self._start_hidden = start_hidden
        self.bridge = UiBridge()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._supervisor = None
        self._running = False
        self._store = None
        self._memory: Memory | None = None
        self._pairing = None
        self._controller = None
        self._window = None

    # ---- the agent thread ----------------------------------------------------

    def _agent_thread(self) -> None:
        from .. import __main__ as entrypoint

        async def main() -> None:
            loop = asyncio.get_running_loop()
            self.bridge.bind_loop(loop)
            self._loop = loop
            # Run the agent as a TASK rather than awaiting it directly, so Stop can
            # cancel it. Awaiting it directly left `stop_event` — a polled flag, only
            # looked at in the idle loop — as the only way out, which meant Stop did
            # nothing at all until startup finished. During a 4/8/16/32s tunnel retry
            # sequence that is up to a minute of a button that appears broken.
            task = asyncio.create_task(
                entrypoint.run_agent(self._config, ui=self, stop_event=self._stop),
                name="nebula-agent",
            )
            self._task = task
            await task

        try:
            asyncio.run(main())
            self._publish_agent_state(False, "stopped", "the agent finished")
        except (asyncio.CancelledError, KeyboardInterrupt):
            log.info("the agent stopped at your request")
            self._publish_agent_state(False, "stopped", "stopped — press Start to run it again")
        except PortUnavailable as exc:
            # Not a crash — a setting the user can change. Shown in full rather than as
            # "see Activity", because the whole point is that the fix is in the message.
            log.error("%s", exc)
            self._publish_agent_state(False, "error", str(exc))
        except BaseException as exc:
            # The real cause, in the UI, always. The previous message was the constant
            # string "the agent stopped — see Activity", and Activity could not show the
            # traceback either (`UiLogHandler` dropped `exc_info`), so a crash produced
            # no recoverable information anywhere. `log.exception` keeps the traceback
            # for the log; the status line carries the type and message, which is what
            # fits on one line and is usually enough to know what happened.
            # `log.exception` attaches the traceback, which already names the type.
            log.exception("the agent stopped")
            self._publish_agent_state(False, "error", _describe(exc))
        finally:
            self._task = None
            self._loop = None
            self._supervisor = None

    def _guarded(self, action: str, fn) -> None:
        """Run a lifecycle action on a worker thread, reporting a failure instead of
        dying silently in a thread nobody is watching."""
        try:
            fn()
        except Exception as exc:
            log.exception("%s failed", action)
            self.bridge.post("status", state="error", detail=f"{action} failed — {_describe(exc)}")

    def _publish_agent_state(self, running: bool, state: str, detail: str) -> None:
        self._running = running
        self.bridge.post("status", state=state, detail=detail, agent_running=running)

    # ---- start / stop / restart, on demand -----------------------------------

    def start_agent(self) -> None:
        """Start the agent thread. Safe to call when one is already running (no-op)."""
        if self._thread is not None and self._thread.is_alive():
            log.debug("start requested but the agent is already running")
            return
        self._stop.clear()
        self._running = True
        self.bridge.post("status", state="starting", detail="starting", agent_running=True)
        self._thread = threading.Thread(
            target=self._agent_thread, name="nebula-agent", daemon=True
        )
        self._thread.start()

    def stop_agent(self) -> None:
        """Stop the agent and wait for it to unwind. **Never call this from the UI thread**
        — it blocks for up to `SHUTDOWN_GRACE_S`; `handle_action` runs it on a worker.

        Both signals are sent, deliberately. `stop_event` is the cooperative one the idle
        loop polls and the console path also honours; cancelling the task is the one that
        works when the agent is somewhere else entirely — inside a tunnel retry backoff,
        waiting on DNS, or loading a Whisper model. Cancellation unwinds through
        `run_agent`'s `finally`, so the tunnel, the control server and the store are all
        closed properly rather than abandoned.
        """
        self._stop.set()
        loop, task = self._loop, self._task
        if loop is not None and task is not None and loop.is_running():
            with contextlib.suppress(Exception):
                loop.call_soon_threadsafe(task.cancel)
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=SHUTDOWN_GRACE_S)
            if thread.is_alive():
                log.warning("the agent thread did not stop within %.0fs", SHUTDOWN_GRACE_S)
        self._thread = None
        self._running = False

    def restart_agent(self) -> None:
        """Stop, then start. The heavy option — it reloads Whisper and reopens the store.

        For "Cloudflare is rate-limiting me and I have switched networks", `restart_tunnel`
        is the right one and this is overkill; both are offered because only the user knows
        which of the two things is wedged.
        """
        log.info("restarting the agent")
        self.stop_agent()
        self.start_agent()

    def retry_tunnel_now(self) -> None:
        """Collapse the remaining backoff of an in-flight tunnel retry."""
        supervisor = self._supervisor
        if supervisor is None:
            log.info("no tunnel retry in progress to skip")
            return
        log.info("skipping the tunnel backoff at your request")
        supervisor.retry_now()

    def attach_tunnel(self, supervisor) -> None:
        """Handed over by `run_agent` BEFORE the first tunnel attempt, so the retry
        controls work during the very sequence someone wants to interrupt."""
        self._supervisor = supervisor

    def shutdown(self) -> None:
        """Ask the agent thread to stop, and give it time to unwind. Called on quit."""
        self.stop_agent()

    # ---- what the agent hands back -------------------------------------------

    def attach(self, *, store, memory, pairing, controller) -> None:
        """Called from the agent thread once its collaborators exist, so UI actions have
        something to act on. Plain references; every use is marshalled back onto the
        agent loop by `bridge.call`."""
        self._store = store
        self._memory = memory
        self._pairing = pairing
        self._controller = controller

    # ---- actions the UI can request ------------------------------------------

    def handle_action(self, action: str, payload: dict) -> None:
        """Runs on the UI thread. Dispatches and returns at once — never blocks Tk."""
        # Lifecycle actions cannot go through `bridge.call`: it marshals onto the agent's
        # loop, and the whole point of Start (and half the point of Restart) is that
        # there is no agent loop to marshal onto. They also block — `stop_agent` joins
        # the agent thread for up to 8 seconds — so they get a worker thread rather than
        # freezing the window for the duration of their own shutdown.
        lifecycle = {
            "start_agent": self.start_agent,
            "stop_agent": self.stop_agent,
            "restart_agent": self.restart_agent,
            "retry_tunnel_now": self.retry_tunnel_now,
        }.get(action)
        if lifecycle is not None:
            threading.Thread(
                target=self._guarded, args=(action, lifecycle),
                name=f"nebula-{action}", daemon=True,
            ).start()
            return

        if action == "restart_tunnel":
            supervisor = self._supervisor
            if supervisor is None:
                log.info("no tunnel to restart — is the agent running?")
                return
            self.bridge.call(supervisor.restart())
            return

        handler = {
            "refresh_memory": self._refresh_memory,
            "forget_facts": self._forget_facts,
            "promote_facts": self._promote_facts,
            "new_pairing": self._new_pairing,
            "set_autostart": self._set_autostart,
            "set_reduced_motion": self._set_reduced_motion,
            "save_settings": self._save_settings,
        }.get(action)
        if handler is None:
            log.debug("unknown UI action %r", action)
            return
        self.bridge.call(handler(payload))

    async def _refresh_memory(self, _payload: dict) -> None:
        if self._memory is None:
            return
        rows = []
        for fact in await self._memory.all_facts():
            rows.append({
                "kind": fact.kind.value, "key": fact.key, "subject": fact.subject,
                "value": fact.value, "evidence": fact.evidence.value,
                "status": fact.status.value, "sightings": fact.sightings,
            })
        rows.sort(key=lambda row: (row["status"] != "promoted", row["kind"], row["subject"]))
        self.bridge.post("memory", rows=rows)

    async def _forget_facts(self, payload: dict) -> None:
        if self._store is None:
            return
        for kind, key in payload.get("facts", []):
            with contextlib.suppress(Exception):
                await self._store.delete_memory(kind, key)
        await self._refresh_memory({})

    async def _promote_facts(self, payload: dict) -> None:
        """"Yes, that one is right" — the user confirming a provisional fact by hand.

        Recorded as CONFIRMED evidence rather than merely flipping the status, so a later
        negative signal can't retract something the user explicitly endorsed
        (`engine/memory.py` treats strong evidence as final).
        """
        if self._store is None:
            return
        for kind, key in payload.get("facts", []):
            with contextlib.suppress(Exception):
                await self._store.promote_memory(kind, key, evidence="confirmed")
        await self._refresh_memory({})

    async def _new_pairing(self, _payload: dict) -> None:
        if self._pairing is None:
            return
        secret = self._pairing.issue_secret()
        url = getattr(self, "_tunnel_url", "")
        if url:
            self.publish_pairing(url, secret)

    async def _set_autostart(self, payload: dict) -> None:
        from .. import __main__ as entrypoint

        if self._controller is None:
            return
        enabled = bool(payload.get("enabled"))
        command = entrypoint._startup_command() if enabled else ""
        ok = self._controller.set_run_at_startup(enabled, command)
        log.info("autostart %s%s", "enabled" if enabled else "disabled",
                 "" if ok else " (failed)")

    async def _set_reduced_motion(self, payload: dict) -> None:
        self._write_config_values({"ui.reduced_motion": bool(payload.get("enabled"))})

    async def _save_settings(self, payload: dict) -> None:
        self._write_config_values(payload.get("values", {}))

    def _write_config_values(self, values: dict) -> None:
        """Merge settings into `config.local.toml`.

        Written as a small hand-rolled TOML emitter rather than pulling in a writer
        library: the file is a two-level table of scalars, the agent already reads it with
        stdlib `tomllib`, and a dependency whose only job is to write five lines is not
        worth the freeze surface.
        """
        path = paths.data_file("config.local.toml")
        existing: dict[str, dict[str, Any]] = {}
        if path.exists():
            import tomllib

            with contextlib.suppress(Exception), path.open("rb") as handle:
                existing = tomllib.load(handle)

        for dotted, value in values.items():
            section, _, key = dotted.partition(".")
            if not key:
                continue
            existing.setdefault(section, {})[key] = value

        lines = [
            "# Written by Nebula's Settings tab. Values here override config.toml.",
            "",
        ]
        for section, table in sorted(existing.items()):
            if not isinstance(table, dict):
                continue
            lines.append(f"[{section}]")
            for key, value in sorted(table.items()):
                lines.append(f"{key} = {_toml_value(value)}")
            lines.append("")
        try:
            path.write_text("\n".join(lines), encoding="utf-8")
            log.info("saved settings to %s", path.resolve())
        except OSError:
            log.warning("could not write %s", path, exc_info=True)

    # ---- what the agent pushes to the UI -------------------------------------

    def publish_status(self, **fields) -> None:
        self.bridge.post("status", **fields)

    def publish_pairing(self, url: str, secret: str, ttl: int = 0) -> None:
        self._tunnel_url = url
        self.bridge.post("pairing", payload=f"{url}|{secret}", ttl=ttl)
        self.bridge.post("status", tunnel_url=url)

    def publish_notification(self, title: str, body: str = "") -> None:
        self.bridge.post("notify", title=title, body=body)

    async def publish_memory_counts(self) -> None:
        if self._memory is None:
            return
        facts = await self._memory.all_facts()
        counts = {
            "learned": sum(1 for f in facts if f.applied),
            "provisional": sum(1 for f in facts if not f.applied),
        }
        with contextlib.suppress(Exception):
            counts["tags"] = len(await self._store.list_tags())
            counts["workflows"] = len(await self._store.list_workflows())
            counts["triggers"] = len(await self._store.list_triggers())
        self.bridge.post("status", counts=counts)


def _describe(exc: BaseException) -> str:
    """One line naming what actually went wrong.

    `str(exc)` alone is often empty (a bare `KeyError`, a cancelled future), which is how
    an error message becomes a blank space in the UI. The type is always there.
    """
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    # Numeric strings from a combobox are written as numbers: `fps = "15"` would be a
    # string in TOML and the config reader expects an int.
    if text.isdigit():
        return text
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def run_desktop(config: dict[str, Any], *, start_hidden: bool = False) -> int:
    """Entry point: build the window, start the agent, hand over to Tk."""
    from .app import NebulaWindow

    runner = DesktopRunner(config, start_hidden=start_hidden)

    handler = UiLogHandler(runner.bridge)
    handler.setLevel(logging.INFO)
    logging.getLogger().addHandler(handler)

    window = NebulaWindow(
        runner.bridge,
        config=config,
        on_quit=runner.shutdown,
        start_hidden=start_hidden,
        reduced_motion=bool(config.get("ui", {}).get("reduced_motion", False)),
    )
    window.set_action_handler(runner.handle_action)
    runner._window = window

    runner.start_agent()
    try:
        window.run()
    finally:
        logging.getLogger().removeHandler(handler)
        runner.shutdown()
    return 0
