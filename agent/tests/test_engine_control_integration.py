"""Integration tests wiring engine/loop.py through transport/control.py end to end:
the fast-path-miss -> engine-loop dispatch, the agent.confirm/agent.confirm_reply
round-trip over the real envelope protocol, and control.stop cancelling an in-flight
engine loop command (docs/PROTOCOL.md §4 — must abort immediately, mid-step).
"""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

import pytest_asyncio
from shared.protocol.messages import AudioMessageFormat, pack_audio_message

from remote_agent.security.pairing import PairingManager
from remote_agent.security.sessions import SessionManager
from remote_agent.stt.whisper import TranscriptionResult
from remote_agent.transport.control import ControlServer, _Connection
from tests.test_loop import FakeBrowserTool, FakeOllama

PROTOCOL_VERSION = 1


class FakeTranscriber:
    def __init__(self, text: str = "open chrome") -> None:
        self.text = text

    async def transcribe(self, loop, audio_bytes: bytes) -> TranscriptionResult:
        return TranscriptionResult(text=self.text, language="en", audio_duration_s=1.0, elapsed_s=0.01)


def _envelope(type_: str, data: dict, *, seq: int, session: str | None = None) -> str:
    return json.dumps(
        {
            "v": PROTOCOL_VERSION, "type": type_, "id": str(uuid4()),
            "seq": seq, "ts": int(time.time() * 1000), "session": session, "data": data,
        }
    )


def _audio_message() -> bytes:
    return pack_audio_message(
        sample_rate=16000, channels=1, format=AudioMessageFormat.WAV_PCM16,
        audio_bytes=b"RIFF....fake-wav-bytes",
    )


@pytest_asyncio.fixture
async def fake_ollama():
    return FakeOllama()


@pytest_asyncio.fixture
async def engine_server(store, controller, fake_ollama):
    srv = ControlServer(
        port=0, controller=controller,
        pairing=PairingManager(ttl_s=120), sessions=SessionManager(store, idle_timeout_s=900),
        store=store, transcriber=FakeTranscriber(), media_fps=15, media_max_width=1280,
        media_quality=60, media_format="webp", autostart_video=False,
        ollama=fake_ollama, browser=FakeBrowserTool(), engine_max_steps=6, confirm_timeout_s=5.0,
    )
    srv.loop = asyncio.get_running_loop()
    return srv


@pytest_asyncio.fixture
async def engine_connection(engine_server, make_connection_for):
    conn, ws = make_connection_for(engine_server)
    secret = engine_server.pairing.issue_secret()
    await conn.handle_message(
        _envelope("pair.hello", {"secret": secret, "device_name": "phone", "pubkey": "pk"}, seq=0)
    )
    token = next(m for m in ws.sent if m["type"] == "pair.ok")["data"]["session"]
    return conn, ws, token


@pytest_asyncio.fixture
async def make_connection_for():
    from tests.conftest import FakeWebSocket

    conns: list[_Connection] = []

    def _make(server):
        ws = FakeWebSocket()
        conn = _Connection(server, ws)
        conns.append(conn)
        return conn, ws

    yield _make
    for conn in conns:
        await conn._stop_media_pumps()
        await conn._cancel_command_task()


async def _run_audio_command(conn: _Connection, seq_ignore=None) -> None:
    await conn.handle_message(_audio_message())
    if conn._command_task is not None:
        await conn._command_task


class TestFastPathMissEngagesEngine:
    async def test_engine_loop_runs_and_executes_a_tool(self, engine_connection, controller, fake_ollama):
        conn, ws, _token = engine_connection
        conn._server.transcriber.text = "do something about my browser"  # no fast-path match
        fake_ollama.queue(fake_ollama.model_fast, '{"tool": "open_app", "args": {"name": "chrome"}}')
        fake_ollama.queue(fake_ollama.model_fast, '{"tool": "done", "args": {"message": "Opened chrome."}}')

        await _run_audio_command(conn)

        assert controller.launched_apps == ["chrome"]
        say_msgs = [m for m in ws.sent if m["type"] == "agent.say"]
        assert say_msgs[-1]["data"]["text"] == "Opened chrome."

    async def test_no_ollama_configured_falls_back_to_i_didnt_catch_that(
        self, store, controller
    ):
        srv = ControlServer(
            port=0, controller=controller, pairing=PairingManager(ttl_s=120),
            sessions=SessionManager(store, idle_timeout_s=900), store=store,
            transcriber=FakeTranscriber(), media_fps=15, media_max_width=1280,
            media_quality=60, media_format="webp", autostart_video=False,
        )
        srv.loop = asyncio.get_running_loop()
        from tests.conftest import FakeWebSocket

        conn = _Connection(srv, FakeWebSocket())
        secret = srv.pairing.issue_secret()
        await conn.handle_message(
            _envelope("pair.hello", {"secret": secret, "device_name": "phone", "pubkey": "pk"}, seq=0)
        )
        conn._server.transcriber.text = "do something about my browser"

        await _run_audio_command(conn)

        say_msgs = [m for m in conn._ws.sent if m["type"] == "agent.say"]
        assert say_msgs[-1]["data"]["text"] == "I didn't catch that."
        await conn._stop_media_pumps()
        await conn._cancel_command_task()


class TestConfirmRoundTrip:
    async def test_confirm_then_approve_executes_the_tool(
        self, engine_connection, controller, fake_ollama, tmp_path
    ):
        conn, ws, token = engine_connection
        conn._server.transcriber.text = "please check on that risky file"
        # A real file — see test_loop.py's note: fs_open only ShellExecutes a path that
        # actually exists, and resolves anything else as a partial filename instead.
        risky = tmp_path / "risky.exe"
        risky.write_bytes(b"MZ")
        fake_ollama.queue(
            fake_ollama.model_fast,
            json.dumps({"tool": "fs_open", "args": {"path": str(risky)}}),
        )

        # Start the command as a background task (mirroring how a real inbound binary
        # frame is handled) so we can inject the confirm_reply while it's paused waiting.
        await conn.handle_message(_audio_message())
        command_task = conn._command_task
        assert command_task is not None

        # Wait for the agent.confirm to be sent (a couple of scheduler ticks is enough:
        # transcribe -> status -> plan_step -> confirm request, all fake/instant).
        # A real sleep, not `sleep(0)`. The engine now builds its context from the
        # learned-memory store (a real aiosqlite round trip) and the screen (two
        # executor hops) before the first model call, so "a couple of scheduler ticks"
        # is no longer a reliable way to reach the confirm — yielding to the loop is not
        # the same as waiting for a thread. Polling on a real interval with a deadline
        # is robust to how many awaits happen to sit in front of the confirm.
        for _ in range(200):
            if any(m["type"] == "agent.confirm" for m in ws.sent):
                break
            await asyncio.sleep(0.01)
        confirm_msg = next(
            (m for m in ws.sent if m["type"] == "agent.confirm"), None
        )
        assert confirm_msg is not None, f"no agent.confirm was sent; got {ws.sent}"
        assert confirm_msg["data"]["action"] == "fs_open"
        request_id = confirm_msg["data"]["request_id"]

        await conn.handle_message(
            _envelope(
                "agent.confirm_reply", {"request_id": request_id, "approved": True},
                seq=1, session=token,
            )
        )
        await command_task

        assert controller.launched_apps == [str(risky)]
        say_msgs = [m for m in ws.sent if m["type"] == "agent.say"]
        assert say_msgs[-1]["data"]["text"] == "Opened risky.exe."

    async def test_confirm_then_decline_never_executes(self, engine_connection, controller, fake_ollama):
        conn, ws, token = engine_connection
        conn._server.transcriber.text = "please check on that risky file"
        fake_ollama.queue(fake_ollama.model_fast, '{"tool": "fs_open", "args": {"path": "C:\\\\risky.exe"}}')

        await conn.handle_message(_audio_message())
        command_task = conn._command_task

        # Same real-interval poll as the approve case above — see the note there.
        for _ in range(200):
            if any(m["type"] == "agent.confirm" for m in ws.sent):
                break
            await asyncio.sleep(0.01)
        confirm_msg = next(
            (m for m in ws.sent if m["type"] == "agent.confirm"), None
        )
        assert confirm_msg is not None, f"no agent.confirm was sent; got {ws.sent}"
        request_id = confirm_msg["data"]["request_id"]

        await conn.handle_message(
            _envelope(
                "agent.confirm_reply", {"request_id": request_id, "approved": False},
                seq=1, session=token,
            )
        )
        await command_task

        assert controller.launched_apps == []
        say_msgs = [m for m in ws.sent if m["type"] == "agent.say"]
        assert "not doing" in say_msgs[-1]["data"]["text"].lower()


class TestControlStopCancelsEngineLoop:
    async def test_stop_mid_engine_loop_cancels_it(self, engine_connection, controller, fake_ollama):
        conn, ws, token = engine_connection
        conn._server.transcriber.text = "do something about my browser"

        class NeverRespondingOllama(FakeOllama):
            async def plan_step(self, *, model, context_block, user_command):
                await asyncio.sleep(30)
                raise AssertionError("should have been cancelled")

        conn._server.ollama = NeverRespondingOllama()

        await conn.handle_message(_audio_message())
        command_task = conn._command_task
        assert command_task is not None
        await asyncio.sleep(0)  # let it get into the (fake) model call

        await conn.handle_message(
            _envelope("control.stop", {}, seq=1, session=token)
        )

        assert command_task.cancelled() or command_task.done()
        assert controller.launched_apps == []
        statuses = [m["data"]["state"] for m in ws.sent if m["type"] == "agent.status"]
        assert statuses[-1] == "stopped"
