"""End-to-end tests for the Phase 3 voice pipeline: a binary audio message in ->
transcribe -> wake-word strip -> fast-path match -> action execution -> agent.transcript
/ agent.status / agent.say out, plus session-context recording and action-log
persistence. Uses a FakeTranscriber (no real model load — that's covered separately by
test_whisper.py) so this stays fast and deterministic.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from uuid import uuid4

import pytest_asyncio
from shared.protocol.messages import AudioMessageFormat, pack_audio_message

from remote_agent.security.pairing import PairingManager
from remote_agent.security.sessions import SessionManager
from remote_agent.stt.whisper import TranscriptionResult
from remote_agent.transport.control import ControlServer, _Connection

PROTOCOL_VERSION = 1


@dataclass
class FakeTranscriber:
    """Deterministic stand-in for stt.whisper.Transcriber — returns whatever text the
    test configures, never touches faster-whisper/PyAV."""

    text: str = "Nebula, open Chrome"

    async def transcribe(self, loop, audio_bytes: bytes) -> TranscriptionResult:
        return TranscriptionResult(
            text=self.text, language="en", audio_duration_s=1.0, elapsed_s=0.01
        )


def _envelope(type_: str, data: dict, *, seq: int, session: str | None = None) -> str:
    return json.dumps(
        {
            "v": PROTOCOL_VERSION,
            "type": type_,
            "id": str(uuid4()),
            "seq": seq,
            "ts": int(time.time() * 1000),
            "session": session,
            "data": data,
        }
    )


def _audio_message(text: str = "hello") -> bytes:
    return pack_audio_message(
        sample_rate=16000, channels=1, format=AudioMessageFormat.WAV_PCM16, audio_bytes=b"RIFF....fake-wav-bytes"
    )


async def _handle_audio(conn: _Connection, data: bytes) -> None:
    """`handle_message` for a binary audio payload only SCHEDULES the command as a
    background task (see transport/control.py's docstring on `_handle_audio_message` —
    this keeps the connection's read loop free to receive a concurrent control.stop).
    Tests want the command's side effects to be visible synchronously, so this awaits
    that task to completion, same as a real caller would eventually observe."""
    await conn.handle_message(data)
    if conn._command_task is not None:
        await conn._command_task


@pytest_asyncio.fixture
async def voice_server(store, controller):
    srv = ControlServer(
        port=0,
        controller=controller,
        pairing=PairingManager(ttl_s=120),
        sessions=SessionManager(store, idle_timeout_s=900),
        store=store,
        transcriber=FakeTranscriber(),
        media_fps=15,
        media_max_width=1280,
        media_quality=60,
        media_format="webp",
        autostart_video=False,
    )
    srv.loop = asyncio.get_running_loop()
    return srv


@pytest_asyncio.fixture
async def voice_connection(voice_server, make_connection_for):
    conn, ws = make_connection_for(voice_server)
    secret = voice_server.pairing.issue_secret()
    await conn.handle_message(
        _envelope(
            "pair.hello", {"secret": secret, "device_name": "test-phone", "pubkey": "pk"}, seq=0
        )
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


class TestVoicePipelineHappyPath:
    async def test_wake_word_command_executes_and_confirms(self, voice_connection, controller):
        conn, ws, _token = voice_connection
        voice_connection[0]._server.transcriber.text = "Nebula, open Chrome"

        await _handle_audio(conn, _audio_message())

        # "open Chrome" is now classified as LAUNCH_APP and resolved through the app
        # ladder (engine/commands.py). FakeController advertises an empty app_catalog,
        # so the ladder finds nothing to fuzzy-match and falls back to the controller's
        # own launch_app — which is what keeps curated shell aliases working, and is
        # why the name still arrives lowercased from intent normalization.
        assert controller.launched_apps == ["chrome"]

        transcript_msgs = [m for m in ws.sent if m["type"] == "agent.transcript"]
        assert transcript_msgs[-1]["data"]["text"] == "Nebula, open Chrome"

        say_msgs = [m for m in ws.sent if m["type"] == "agent.say"]
        assert say_msgs[-1]["data"]["text"] == "Opened chrome."

        statuses = [m["data"]["state"] for m in ws.sent if m["type"] == "agent.status"]
        assert "running_tool" in statuses
        assert statuses[-1] == "done"

    async def test_command_without_wake_word_still_executes(self, voice_connection, controller):
        conn, ws, _token = voice_connection
        conn._server.transcriber.text = "scroll down"

        await _handle_audio(conn, _audio_message())

        assert controller.scrolls == [(0, 3)]
        say_msgs = [m for m in ws.sent if m["type"] == "agent.say"]
        assert say_msgs[-1]["data"]["text"] == "Scrolled down"

    async def test_session_context_records_the_exchange(self, voice_connection):
        conn, _ws, _token = voice_connection
        conn._server.transcriber.text = "Nebula, go back"

        await _handle_audio(conn, _audio_message())

        last = conn._session_context.last
        assert last.transcript == "go back"
        assert last.action_name == "go_back"
        assert last.success is True

    async def test_action_is_persisted_to_the_action_log(self, voice_connection, store):
        conn, _ws, _token = voice_connection
        conn._server.transcriber.text = "Nebula, open Chrome"

        await _handle_audio(conn, _audio_message())

        actions = await store.get_recent_actions(conn._pairing_id)
        assert actions[0]["action"] == "open_app"
        assert actions[0]["outcome"] == "success"
        assert actions[0]["transcript"] == "open Chrome"


class TestVoicePipelineNoMatch:
    async def test_unrecognized_command_says_i_didnt_catch_that(self, voice_connection):
        conn, ws, _token = voice_connection
        conn._server.transcriber.text = "what is the weather like today"

        await _handle_audio(conn, _audio_message())

        say_msgs = [m for m in ws.sent if m["type"] == "agent.say"]
        assert say_msgs[-1]["data"]["text"] == "I didn't catch that."

    async def test_no_match_is_logged_with_no_match_outcome(self, voice_connection, store):
        conn, _ws, _token = voice_connection
        conn._server.transcriber.text = "what is the weather like today"

        await _handle_audio(conn, _audio_message())

        actions = await store.get_recent_actions(conn._pairing_id)
        assert actions[0]["outcome"] == "no_match"

    async def test_no_match_still_records_session_context(self, voice_connection):
        conn, _ws, _token = voice_connection
        conn._server.transcriber.text = "what is the weather like today"

        await _handle_audio(conn, _audio_message())

        last = conn._session_context.last
        assert last.action_name is None
        assert last.success is None


class TestVoicePipelineGuards:
    async def test_binary_message_before_pairing_is_dropped_silently(
        self, voice_server, make_connection_for
    ):
        conn, ws = make_connection_for(voice_server)
        await _handle_audio(conn, _audio_message())
        assert ws.sent == []
        assert ws.sent_binary == []

    async def test_malformed_audio_message_sends_error(self, voice_connection):
        conn, ws, _token = voice_connection
        await _handle_audio(conn, b"not a valid audio message")
        assert ws.sent[-1]["type"] == "error"
        assert ws.sent[-1]["data"]["code"] == "invalid_audio_message"

    async def test_transcription_failure_sends_apology_not_a_crash(self, voice_connection):
        conn, ws, _token = voice_connection

        async def _boom(loop, audio_bytes):
            raise RuntimeError("model exploded")

        conn._server.transcriber.transcribe = _boom

        await _handle_audio(conn, _audio_message())

        say_msgs = [m for m in ws.sent if m["type"] == "agent.say"]
        assert say_msgs[-1]["data"]["text"] == "Sorry, I couldn't hear that."
