"""The agent must outlive its tunnel.

The reported failure: the tunnel came up on attempt 5, the user switched Wi-Fi networks,
and the whole agent stopped — store closed, control server gone, window saying only "the
agent stopped unexpectedly". Everything except the tunnel was perfectly healthy; nothing
about the store, the screen capture or the paired session cares which network the laptop
is on.

These are integration tests, not unit tests: they run the **real** `run_agent` — real
store, real control server bound to a real port, real `TunnelSupervisor`, real asyncio
teardown. The single substitution is `start_tunnel`, which returns a `Tunnel` wrapping a
real long-lived subprocess instead of a real cloudflared.

That substitution is deliberate and it is the honest boundary of what these can prove.
Cloudflare rate-limits tunnel creation per IP, so a genuine tunnel is not available on
demand — and killing a stand-in subprocess is nevertheless exactly what a Wi-Fi change
does to cloudflared: the process exits and the tunnel is gone. What the agent does *next*
is entirely our code, and that is what is under test here. The end-to-end path with a
genuine cloudflared and a genuine network switch still wants a hands-on run.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import threading

import pytest

from remote_agent import __main__ as entrypoint
from remote_agent.transport import tunnel as tunnel_module
from remote_agent.transport import tunnel_supervisor as supervisor_module


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TunnelStandIn:
    """Hands out `Tunnel`s backed by real subprocesses, and remembers them."""

    def __init__(self, fail_after: int | None = None) -> None:
        self.procs: list[asyncio.subprocess.Process] = []
        self.urls: list[str] = []
        self._fail_after = fail_after

    async def __call__(self, **kwargs):
        if self._fail_after is not None and len(self.procs) >= self._fail_after:
            raise RuntimeError("Could not establish a Cloudflare tunnel after 5 attempts")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(600)",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        self.procs.append(proc)
        url = f"https://stand-in-{len(self.procs)}-abcd.trycloudflare.com"
        self.urls.append(url)
        return tunnel_module.Tunnel(url=url, _proc=proc)

    async def cleanup(self) -> None:
        for proc in self.procs:
            if proc.returncode is None:
                proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()

    @property
    def alive(self) -> list[asyncio.subprocess.Process]:
        return [p for p in self.procs if p.returncode is None]


@pytest.fixture
def agent_config(tmp_path):
    cfg = entrypoint._load_config()
    cfg["server"] = {**cfg.get("server", {}), "port": free_port()}
    cfg["store"] = {**cfg.get("store", {}), "db_path": str(tmp_path / "agent.sqlite")}
    return cfg


@pytest.fixture
async def stand_in(monkeypatch):
    tunnels = TunnelStandIn()
    monkeypatch.setattr(supervisor_module, "start_tunnel", tunnels)
    yield tunnels
    await tunnels.cleanup()


async def wait_until(predicate, timeout: float = 25.0) -> bool:
    """Poll until true. Generous: the supervisor waits `RESETTLE_DELAY_S` on purpose."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


async def run_until_tunnel(cfg, stand_in) -> asyncio.Task:
    task = asyncio.create_task(entrypoint.run_agent(cfg, ui=None, stop_event=threading.Event()))
    started = await wait_until(lambda: bool(stand_in.procs) or task.done())
    if task.done():  # surface the real startup failure rather than a bare assert
        task.result()
    assert started, "the agent never opened a tunnel"
    return task


async def stop(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, TimeoutError):
        await asyncio.wait_for(task, timeout=25)


class TestSurvivingTheTunnelDying:
    async def test_the_agent_keeps_running_when_the_tunnel_dies(self, agent_config, stand_in):
        """The bug, stated as an assertion."""
        task = await run_until_tunnel(agent_config, stand_in)
        try:
            stand_in.procs[0].kill()  # what a Wi-Fi change does to cloudflared

            replaced = await wait_until(lambda: len(stand_in.procs) > 1)
            assert replaced, "the tunnel was not replaced"
            assert not task.done(), (
                "the agent exited when its tunnel died — this is the reported bug"
            )
        finally:
            await stop(task)

    async def test_the_replacement_is_a_different_url(self, agent_config, stand_in):
        """A Quick Tunnel cannot keep its hostname, so a replacement is a new address and
        the phone has to re-pair. Worth pinning: it is the honest cost of surviving."""
        task = await run_until_tunnel(agent_config, stand_in)
        try:
            stand_in.procs[0].kill()
            assert await wait_until(lambda: len(stand_in.urls) > 1)
            assert stand_in.urls[0] != stand_in.urls[1]
        finally:
            await stop(task)

    async def test_it_survives_the_tunnel_dying_repeatedly(self, agent_config, stand_in):
        """Someone walking between networks is not a single event."""
        task = await run_until_tunnel(agent_config, stand_in)
        try:
            for generation in range(1, 4):
                stand_in.procs[-1].kill()
                assert await wait_until(lambda g=generation: len(stand_in.procs) > g), (
                    f"no replacement after death #{generation}"
                )
                assert not task.done(), f"the agent died on network change #{generation}"
        finally:
            await stop(task)

    async def test_a_failed_reopen_still_does_not_stop_the_agent(self, agent_config, monkeypatch):
        """Out of retries on the new network either. The user may be mid-switch; that is
        a reason to keep trying, not to tear down the store and the control server."""
        tunnels = TunnelStandIn(fail_after=1)
        monkeypatch.setattr(supervisor_module, "start_tunnel", tunnels)
        task = await run_until_tunnel(agent_config, tunnels)
        try:
            tunnels.procs[0].kill()
            # Give it well past one resettle cycle to fail and be logged.
            await asyncio.sleep(supervisor_module.RESETTLE_DELAY_S + 3)
            assert not task.done(), "a failed reopen killed the agent"
        finally:
            await stop(task)
            await tunnels.cleanup()


class TestTeardown:
    async def test_stopping_leaves_no_tunnel_process_behind(self, agent_config, stand_in):
        """A tray app that leaks a cloudflared subprocess is a worse bug than a slow exit."""
        task = await run_until_tunnel(agent_config, stand_in)
        await stop(task)
        await wait_until(lambda: not stand_in.alive, timeout=15)
        assert not stand_in.alive, "a tunnel process outlived the agent"

    async def test_cancelling_during_tunnel_startup_still_tears_down(
        self, agent_config, monkeypatch
    ):
        """Stop pressed *during* the retry sequence — the exact moment someone reaches for
        it. The old shape wrapped teardown around the idle loop only, so cancelling here
        left the control server bound and the store open, and the next Start hit
        'port in use'."""
        started = asyncio.Event()

        async def never_finishes(**kwargs):
            started.set()
            await asyncio.sleep(300)

        monkeypatch.setattr(supervisor_module, "start_tunnel", never_finishes)

        task = asyncio.create_task(entrypoint.run_agent(agent_config, ui=None))
        await asyncio.wait_for(started.wait(), timeout=25)
        await stop(task)

        # The port must be free again: bind it to prove the control server really closed.
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            sock.bind(("0.0.0.0", agent_config["server"]["port"]))


class TestTheReasonIsReported:
    """`desktop/runner.py` must publish what actually went wrong. The old code posted the
    constant string "the agent stopped — see Activity", and Activity could not show the
    traceback either, so a crash left no recoverable information anywhere."""

    async def test_a_startup_failure_reaches_the_ui_with_its_real_cause(
        self, agent_config, monkeypatch
    ):
        from remote_agent.desktop.runner import DesktopRunner

        async def rate_limited(**kwargs):
            raise RuntimeError(
                "Could not establish a Cloudflare tunnel after 5 attempts. "
                "Last error: cloudflared exited before emitting a valid tunnel URL"
            )

        monkeypatch.setattr(supervisor_module, "start_tunnel", rate_limited)

        runner = DesktopRunner(agent_config, start_hidden=True)
        runner.start_agent()
        await asyncio.get_running_loop().run_in_executor(None, runner._thread.join, 60)

        statuses = [e.data for e in runner.bridge.drain(limit=1000) if e.kind == "status"]
        errors = [s for s in statuses if s.get("state") == "error"]
        assert errors, "no error was published to the UI"

        detail = errors[-1]["detail"]
        assert "RuntimeError" in detail, f"the exception type is missing from {detail!r}"
        assert "Cloudflare tunnel after 5 attempts" in detail, (
            f"the real cause is missing from {detail!r}"
        )
        assert "stopped unexpectedly" not in detail
        assert "see Activity" not in detail
        assert errors[-1]["agent_running"] is False

    async def test_the_traceback_reaches_the_activity_log(self, agent_config, monkeypatch):
        """Not just the one-line detail — the full traceback must survive the bridge,
        because stderr is None in the packaged windowed build."""
        import logging

        from remote_agent.desktop.bridge import UiLogHandler
        from remote_agent.desktop.runner import DesktopRunner

        async def explode(**kwargs):
            raise ValueError("a very distinctive tunnel failure")

        monkeypatch.setattr(supervisor_module, "start_tunnel", explode)

        runner = DesktopRunner(agent_config, start_hidden=True)
        handler = UiLogHandler(runner.bridge)
        handler.setLevel(logging.INFO)
        logging.getLogger().addHandler(handler)
        try:
            runner.start_agent()
            await asyncio.get_running_loop().run_in_executor(None, runner._thread.join, 60)
        finally:
            logging.getLogger().removeHandler(handler)

        logs = "\n".join(
            e.data.get("message", "") for e in runner.bridge.drain(limit=2000) if e.kind == "log"
        )
        assert "a very distinctive tunnel failure" in logs
        assert "ValueError" in logs
        assert "Traceback" in logs, "the traceback was dropped on the way to the UI"
