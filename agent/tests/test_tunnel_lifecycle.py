"""Stopping, restarting and surviving a network change.

Two bugs from real use, and the tests that pin them:

1. **There was no way to stop the agent.** The tunnel retries on a 4/8/16/32s backoff and
   nothing could interrupt it, so the documented workaround for Cloudflare's rate
   limiting — switch Wi-Fi networks — meant sitting through the rest of a retry sequence
   that was computed for a condition the user had already fixed.

2. **A dead tunnel killed the whole agent.** cloudflared exits when the network changes
   under it; nothing was watching, so the exception took down the store, the control
   server and the window with it, reported as "the agent stopped unexpectedly".

Nothing here spawns cloudflared. `start_tunnel` is substituted, because what is under
test is the retry/supervision/teardown logic around it, not Cloudflare.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from remote_agent.transport import tunnel as tunnel_module
from remote_agent.transport import tunnel_supervisor as supervisor_module
from remote_agent.transport.tunnel import TunnelControl
from remote_agent.transport.tunnel_supervisor import TunnelSupervisor


class FakeProc:
    """Stands in for the cloudflared subprocess: it exits when told to."""

    def __init__(self) -> None:
        self.returncode: int | None = None
        self._exited = asyncio.Event()
        self.terminated = False
        self.killed = False

    def terminate(self) -> None:
        self.terminated = True
        self.die(0)

    def kill(self) -> None:
        self.killed = True
        self.die(-9)

    def die(self, code: int = 1) -> None:
        """What a Wi-Fi change does to cloudflared."""
        if self.returncode is None:
            self.returncode = code
            self._exited.set()

    async def wait(self) -> int:
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode


def make_tunnel(url: str = "https://a-b-c-d.trycloudflare.com") -> tunnel_module.Tunnel:
    return tunnel_module.Tunnel(url=url, _proc=FakeProc())


# --------------------------------------------------------------------------------
# TunnelControl — "Retry now"
# --------------------------------------------------------------------------------


class TestRetryNow:
    async def test_backoff_waits_when_nobody_interrupts(self):
        control = TunnelControl()
        control.bind(asyncio.get_running_loop())
        loop = asyncio.get_running_loop()
        started = loop.time()
        skipped = await control.wait_backoff(0.15)
        assert skipped is False
        assert loop.time() - started >= 0.12

    async def test_retry_now_collapses_the_wait(self):
        """The whole point: a 32-second backoff must not outlive the reason for it."""
        control = TunnelControl()
        control.bind(asyncio.get_running_loop())
        loop = asyncio.get_running_loop()

        loop.call_later(0.05, control.retry_now)
        started = loop.time()
        skipped = await control.wait_backoff(30.0)

        assert skipped is True
        assert loop.time() - started < 1.0, "it should not have waited out the backoff"

    async def test_a_stale_retry_now_does_not_skip_the_next_backoff(self):
        """Pressing Retry now while nothing is waiting must not bank a free skip that
        silently eats a legitimate later backoff."""
        control = TunnelControl()
        control.bind(asyncio.get_running_loop())
        control.retry_now()
        await asyncio.sleep(0)  # let call_soon_threadsafe land

        assert await control.wait_backoff(0.1) is False

    async def test_retry_now_is_safe_before_a_loop_is_bound(self):
        control = TunnelControl()
        control.retry_now()  # must not raise


class TestStartTunnelRetries:
    async def test_the_backoff_is_interruptible(self, monkeypatch):
        """`start_tunnel` must route its wait through the control, not `asyncio.sleep`."""
        attempts = []

        async def attempt(local_port, resolved_path, timeout):
            attempts.append(1)
            if len(attempts) < 3:
                raise tunnel_module._TunnelAttemptFailed("nope", [])
            proc = FakeProc()
            return "https://w-x-y-z.trycloudflare.com", proc, []

        monkeypatch.setattr(tunnel_module, "_attempt_tunnel", attempt)
        monkeypatch.setattr(tunnel_module, "_wait_until_resolvable",
                            lambda *a, **k: asyncio.sleep(0))

        control = TunnelControl()
        loop = asyncio.get_running_loop()
        # Enormous backoff; if it were a plain sleep this test would time out.
        for delay in (0.02, 0.08):
            loop.call_later(delay, control.retry_now)

        started = loop.time()
        result = await tunnel_module.start_tunnel(
            local_port=1, cloudflared_path="x", retry_backoff_base_s=300.0,
            retry_backoff_max_s=300.0, control=control,
        )
        assert result.url.endswith(".trycloudflare.com")
        assert len(attempts) == 3
        assert loop.time() - started < 2.0

    async def test_cancelling_mid_backoff_aborts_immediately(self, monkeypatch):
        """Stop must be instant, not "instant once this 32-second sleep finishes"."""
        async def always_fail(local_port, resolved_path, timeout):
            raise tunnel_module._TunnelAttemptFailed("nope", [])

        monkeypatch.setattr(tunnel_module, "_attempt_tunnel", always_fail)

        task = asyncio.create_task(tunnel_module.start_tunnel(
            local_port=1, cloudflared_path="x",
            retry_backoff_base_s=300.0, retry_backoff_max_s=300.0,
        ))
        await asyncio.sleep(0.05)
        task.cancel()

        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert loop.time() - started < 1.0


# --------------------------------------------------------------------------------
# The supervisor — surviving a network change
# --------------------------------------------------------------------------------


class TestSupervisor:
    @staticmethod
    def _patch_open(monkeypatch, tunnels: list):
        """Hand out the given tunnels, one per `start_tunnel` call."""
        handed = []

        async def fake_start(**kwargs):
            if not tunnels:
                raise RuntimeError("no more tunnels")
            tunnel = tunnels.pop(0)
            handed.append(tunnel)
            return tunnel

        monkeypatch.setattr(supervisor_module, "start_tunnel", fake_start)
        return handed

    async def test_a_dead_tunnel_is_replaced_and_the_agent_is_not_stopped(self, monkeypatch):
        """The bug: switching Wi-Fi killed cloudflared, and the whole agent went with it."""
        first, second = make_tunnel("https://one-one-one-one.trycloudflare.com"), \
            make_tunnel("https://two-two-two-two.trycloudflare.com")
        self._patch_open(monkeypatch, [first, second])

        announced: list[tuple[str, bool]] = []
        lost: list[int | None] = []

        async def on_ready(url, restarted):
            announced.append((url, restarted))

        sup = TunnelSupervisor(
            local_port=1, cloudflared_path="x", on_ready=on_ready,
            on_lost=lost.append, resettle_delay_s=0.01,
        )
        await sup.start()
        assert announced == [(first.url, False)]

        first._proc.die(1)                      # the network changed
        await asyncio.sleep(0.3)

        assert lost == [1], "the loss must be reported, not swallowed"
        assert announced[-1] == (second.url, True)
        assert sup.url == second.url
        await sup.aclose()

    async def test_a_replacement_is_flagged_as_a_restart(self, monkeypatch):
        """`restarted=True` is what tells the caller to issue a NEW pairing QR — the old
        hostname is gone and the phone cannot find its way back to it."""
        first, second = make_tunnel(), make_tunnel("https://e-f-g-h.trycloudflare.com")
        self._patch_open(monkeypatch, [first, second])
        seen = []

        async def on_ready(url, restarted):
            seen.append(restarted)

        sup = TunnelSupervisor(local_port=1, cloudflared_path="x", on_ready=on_ready,
                               resettle_delay_s=0.01)
        await sup.start()
        first._proc.die()
        await asyncio.sleep(0.25)
        await sup.aclose()

        assert seen == [False, True]

    async def test_restart_replaces_the_tunnel_on_demand(self, monkeypatch):
        """"I switched networks; give me a new address" without restarting the agent."""
        first, second = make_tunnel(), make_tunnel("https://i-j-k-l.trycloudflare.com")
        self._patch_open(monkeypatch, [first, second])

        async def on_ready(url, restarted):
            pass

        sup = TunnelSupervisor(local_port=1, cloudflared_path="x", on_ready=on_ready,
                               resettle_delay_s=0.01)
        await sup.start()
        await sup.restart()
        await asyncio.sleep(0.25)

        assert sup.url == second.url
        assert first._proc.terminated
        await sup.aclose()

    async def test_a_failed_reopen_keeps_supervising_instead_of_dying(
        self, monkeypatch, caplog
    ):
        """Out of retries on the new network is not a reason to stop the agent — the user
        may be halfway through switching."""
        first = make_tunnel()
        third = make_tunnel("https://m-n-o-p.trycloudflare.com")
        calls = {"n": 0}

        async def fake_start(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return first
            if calls["n"] == 2:
                raise RuntimeError("could not establish a tunnel")
            return third

        monkeypatch.setattr(supervisor_module, "start_tunnel", fake_start)

        async def on_ready(url, restarted):
            pass

        sup = TunnelSupervisor(local_port=1, cloudflared_path="x", on_ready=on_ready,
                               resettle_delay_s=0.01)
        with caplog.at_level(logging.ERROR):
            await sup.start()
            first._proc.die()
            await asyncio.sleep(0.4)

        assert sup.url == third.url, "it must have tried again after the failure"
        assert any("could not reopen the tunnel" in r.message for r in caplog.records)
        await sup.aclose()

    async def test_aclose_stops_supervising_and_does_not_reopen(self, monkeypatch):
        """Quitting must not race the supervisor into opening a tunnel nobody wants."""
        first, spare = make_tunnel(), make_tunnel()
        self._patch_open(monkeypatch, [first, spare])

        async def on_ready(url, restarted):
            pass

        sup = TunnelSupervisor(local_port=1, cloudflared_path="x", on_ready=on_ready,
                               resettle_delay_s=0.01)
        await sup.start()
        await sup.aclose()
        await asyncio.sleep(0.15)

        assert sup.generation == 1, "no replacement should have been opened"
        assert first._proc.terminated

    async def test_aclose_is_idempotent(self, monkeypatch):
        self._patch_open(monkeypatch, [make_tunnel()])

        async def on_ready(url, restarted):
            pass

        sup = TunnelSupervisor(local_port=1, cloudflared_path="x", on_ready=on_ready)
        await sup.start()
        await sup.aclose()
        await sup.aclose()  # must not raise


class TestRateLimitGuidance:
    def test_the_hint_names_what_actually_works_here(self):
        """Measured on this machine: waiting it out is unreliable and switching networks
        is not, which points at IP-based limiting. The message used to say only "waiting
        a few minutes typically resolves it"."""
        hint = tunnel_module._TRANSIENT_TIMEOUT_HINT.lower()
        assert "switching wi-fi" in hint or "switching networks" in hint
        assert "public ip" in hint or "ip" in hint
        assert "rate limit" in hint
