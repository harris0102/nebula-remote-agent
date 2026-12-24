r"""Keeping a tunnel up across a network change.

`start_tunnel` opens one tunnel and returns it. That was the whole story while the agent
was something you started, paired with, and stopped — but a laptop moves. Switching Wi-Fi
pulls the address out from under cloudflared's long-lived QUIC connections to Cloudflare's
edge, cloudflared gives up and exits, and *nothing in the agent was watching for that*.

The observed failure, which is what this module exists for: the tunnel came up on attempt
5, the user switched networks, and the whole agent stopped — store closed, control server
gone, window showing "the agent stopped unexpectedly". Everything else about the agent was
perfectly healthy. The screen capture, the store, the Whisper model, the paired session:
none of that cares which Wi-Fi network the laptop is on. Only the tunnel does.

So the tunnel gets a supervisor, and the rule is:

> **A dead tunnel restarts the tunnel. It never stops the agent.**

## What a restart honestly costs

A new Quick Tunnel is a NEW HOSTNAME. There is no reconnecting to the old one and no way
to keep it — that is what "quick" and "accountless" buy. So a restart means:

* the phone's current connection is gone, and it cannot find its way back on its own;
* a new pairing QR is issued, and the phone must scan it again;
* anything queued for the phone stays queued, which is what `triggers.py` already assumes.

The supervisor says all of that out loud (an `on_lost` report, then a fresh pairing)
rather than quietly reconnecting and leaving someone wondering why their phone is dead.
It is a better outcome than the process exiting, and it is not the same as seamless.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from .tunnel import Tunnel, TunnelControl, start_tunnel

log = logging.getLogger(__name__)

#: Wait between a tunnel dying and trying to replace it. A network change is not
#: instantaneous — the interface goes down, DHCP happens, DNS settles — and immediately
#: spawning cloudflared into a half-configured stack just burns one of the retry attempts
#: on a failure that was going to resolve itself a second later.
RESETTLE_DELAY_S = 3.0

#: Callback shape: (url, restarted) -> awaitable. `restarted` is False for the first
#: tunnel and True for every replacement, because those need a new pairing QR and the
#: first one is merely startup.
ReadyCallback = Callable[[str, bool], Awaitable[None]]


class TunnelSupervisor:
    """Owns the tunnel for the lifetime of the agent, across as many restarts as needed.

    Deliberately owns *only* the tunnel. It has no reference to the control server, the
    store or the UI — it reports through one callback — because the entire point is that
    the tunnel's lifetime and the agent's lifetime are no longer the same thing.
    """

    def __init__(
        self,
        *,
        local_port: int,
        cloudflared_path: str,
        on_ready: ReadyCallback,
        on_lost: Callable[[int | None], None] | None = None,
        timeout: float = 30.0,
        dns_timeout: float = 90.0,
        retry_attempts: int = 5,
        retry_backoff_base_s: float = 4.0,
        retry_backoff_max_s: float = 32.0,
        control: TunnelControl | None = None,
        resettle_delay_s: float = RESETTLE_DELAY_S,
    ) -> None:
        self._open_args: dict[str, Any] = {
            "local_port": local_port,
            "cloudflared_path": cloudflared_path,
            "timeout": timeout,
            "dns_timeout": dns_timeout,
            "retry_attempts": retry_attempts,
            "retry_backoff_base_s": retry_backoff_base_s,
            "retry_backoff_max_s": retry_backoff_max_s,
        }
        self.control = control or TunnelControl()
        self._on_ready = on_ready
        self._on_lost = on_lost
        self._resettle_delay_s = resettle_delay_s
        self._tunnel: Tunnel | None = None
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._generation = 0

    # ---- lifecycle -----------------------------------------------------------

    @property
    def url(self) -> str:
        return self._tunnel.url if self._tunnel is not None else ""

    @property
    def generation(self) -> int:
        """How many tunnels have been opened. 1 after a clean start."""
        return self._generation

    async def start(self) -> Tunnel:
        """Open the first tunnel, then supervise it in the background.

        The first one is awaited rather than supervised into existence, because if the
        tunnel cannot be opened at all that is a startup failure the caller should see —
        not something to retry silently forever behind a window that says "starting".
        """
        tunnel = await self._open()
        self._task = asyncio.create_task(self._supervise(), name="tunnel-supervisor")
        return tunnel

    async def aclose(self) -> None:
        """Stop supervising and close the tunnel. Idempotent."""
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        tunnel, self._tunnel = self._tunnel, None
        if tunnel is not None:
            with contextlib.suppress(Exception):
                await tunnel.close()

    async def restart(self) -> None:
        """Throw this tunnel away and get another.

        Exposed because "switch networks, then get a new tunnel" is the actual fix for
        Cloudflare's IP-based rate limiting, and doing it by restarting the whole agent
        means reloading Whisper and reopening the store for no reason.

        Closing the current tunnel is enough: the supervisor is already waiting on it and
        treats a close it did not ask for exactly like a network-induced death.
        """
        self.control.retry_now()
        tunnel, self._tunnel = self._tunnel, None
        if tunnel is not None:
            log.info("restarting the tunnel at your request")
            with contextlib.suppress(Exception):
                await tunnel.close()

    def retry_now(self) -> None:
        """Skip the remaining backoff of an in-flight retry. Safe from any thread."""
        self.control.retry_now()

    # ---- the loop ------------------------------------------------------------

    async def _open(self) -> Tunnel:
        tunnel = await start_tunnel(control=self.control, **self._open_args)
        self._tunnel = tunnel
        await self._on_ready(tunnel.url, self._generation > 0)
        self._generation += 1
        return tunnel

    async def _supervise(self) -> None:
        while not self._stopping:
            tunnel = self._tunnel
            code: int | None = None
            if tunnel is not None:
                code = await tunnel.wait_closed()
                if self._stopping:
                    return
                log.warning(
                    "the tunnel exited (code %s). This is what a Wi-Fi change looks "
                    "like: cloudflared's connections to Cloudflare's edge died with the "
                    "old address. Restarting the tunnel — the agent keeps running.",
                    code,
                )
            if self._on_lost is not None:
                with contextlib.suppress(Exception):
                    self._on_lost(code)

            await asyncio.sleep(self._resettle_delay_s)
            if self._stopping:
                return
            try:
                await self._open()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Out of retries on the new network too. Keep supervising rather than
                # dying: the user may be mid-way through switching, and the next attempt
                # costs nothing but a log line. This is the loop that used to be an
                # unhandled exception killing the process.
                log.exception(
                    "could not reopen the tunnel. Trying again in %.0fs — "
                    "switching networks is the fix that works here.",
                    self._resettle_delay_s,
                )
                self._tunnel = None
