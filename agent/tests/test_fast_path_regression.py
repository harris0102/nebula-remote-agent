"""Regression tests for the five commands that stopped working, and for the reason
nobody could tell why.

Real session logs showed `Close`, `Close.`, `Maximize`, `Scroll down.` and `Go back.`
producing one log line — `intent=other rule=no_rule` — and then nothing at all. Both
halves of that are bugs, and only one of them is in the fast path:

1. **`intent=other rule=no_rule` is the CORRECT and expected outcome for these
   commands.** The intent classifier deliberately declines them; `engine/fast_path.py`
   owns them. But it was the last thing logged, so a working classifier looked like the
   failure, and the layer that actually handles them logged nothing at all.

2. **The command task swallowed exceptions.** `_process_audio_command` runs as a bare
   `asyncio.ensure_future(...)` with no done-callback, so anything raised after
   transcription vanished — no traceback, no error to the phone, just silence after that
   same misleading log line. The whole class of "it fell to no_rule" reports is
   unfalsifiable while that is true.

So these tests pin the exact strings from the log at every layer they pass through, and
`TestCommandTaskFailuresAreVisible` pins the diagnosability fix that makes any future
version of this reportable.
"""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

import pytest
import pytest_asyncio
from shared.protocol.messages import AudioMessageFormat, MsgType, pack_audio_message

from remote_agent.engine import fast_path, intent, utterance
from remote_agent.engine.wake_word import strip_wake_word
from remote_agent.security.pairing import PairingManager
from remote_agent.security.sessions import SessionManager
from remote_agent.stt.whisper import TranscriptionResult
from remote_agent.transport.control import ControlServer, _Connection

PROTOCOL_VERSION = 1

#: The exact strings from the log, with the punctuation Whisper actually produced, and
#: the action each one must reach.
REGRESSED = [
    ("Close", "close_window"),
    ("Close.", "close_window"),
    ("Maximize", "maximize_window"),
    ("Scroll down.", "scroll_down"),
    ("Go back.", "go_back"),
]

#: Spellings of the same five that the tolerance work was supposed to buy. Kept here
#: rather than in test_fast_path_tolerance.py because these are the ones a user was
#: observed saying when the short form didn't appear to work.
VARIANTS = [
    ("close it", "close_window"),
    ("Closing.", "close_window"),
    ("close the window", "close_window"),
    ("please close", "close_window"),
    ("Maximise", "maximize_window"),
    ("maximize the window", "maximize_window"),
    ("scroll down a bit", "scroll_down"),
    ("Scroll Down", "scroll_down"),
    ("go back", "go_back"),
    ("Back.", "go_back"),
]


class FakeTranscriber:
    def __init__(self, text: str = "") -> None:
        self.text = text

    async def transcribe(self, loop, audio_bytes: bytes) -> TranscriptionResult:
        return TranscriptionResult(
            text=self.text, language="en", audio_duration_s=1.0, elapsed_s=0.01
        )


def _envelope(type_: str, data: dict, *, seq: int, session: str | None = None) -> str:
    return json.dumps({
        "v": PROTOCOL_VERSION, "type": type_, "id": str(uuid4()),
        "seq": seq, "ts": int(time.time() * 1000), "session": session, "data": data,
    })


def _audio() -> bytes:
    return pack_audio_message(
        sample_rate=16000, channels=1, format=AudioMessageFormat.WAV_PCM16,
        audio_bytes=b"RIFF....fake-wav-bytes",
    )


@pytest_asyncio.fixture
async def voice_server(store, controller):
    srv = ControlServer(
        port=0, controller=controller,
        pairing=PairingManager(ttl_s=120),
        sessions=SessionManager(store, idle_timeout_s=900),
        store=store, transcriber=FakeTranscriber(),
        media_fps=15, media_max_width=1280, media_quality=60, media_format="jpeg",
        autostart_video=False,
        # No ollama: anything the fast path fails to claim ends at "I didn't catch that"
        # rather than a model call, which is exactly what makes a miss visible here.
        ollama=None,
    )
    srv.loop = asyncio.get_running_loop()
    return srv


@pytest_asyncio.fixture
async def paired(voice_server):
    from tests.conftest import FakeWebSocket

    ws = FakeWebSocket()
    conn = _Connection(voice_server, ws)
    secret = voice_server.pairing.issue_secret()
    await conn.handle_message(_envelope(
        "pair.hello", {"secret": secret, "device_name": "phone", "pubkey": "pk"}, seq=1
    ))
    yield conn, ws
    await conn._stop_media_pumps()
    await conn._cancel_command_task()


async def _speak(conn, ws, text: str) -> None:
    """Drive one utterance through the REAL production path: binary audio message ->
    transcribe -> the whole ladder. Awaits the command task so assertions are not racing
    it."""
    conn._server.transcriber.text = text
    await conn.handle_message(_audio())
    if conn._command_task is not None:
        await conn._command_task


# ---------------------------------------------------------------------------
# Layer by layer, so a future failure says WHICH layer
# ---------------------------------------------------------------------------


class TestNormalization:
    @pytest.mark.parametrize("said,_action", REGRESSED + VARIANTS)
    def test_normalization_produces_something_matchable(self, said, _action):
        assert utterance.normalize(said).strip(), f"{said!r} normalized to nothing"

    @pytest.mark.parametrize("said,_action", REGRESSED)
    def test_the_wake_word_stripper_leaves_these_alone(self, said, _action):
        stripped, found = strip_wake_word(said)
        assert not found
        assert stripped == said


class TestIntentDeclinesThemDeliberately:
    """`intent=other rule=no_rule` is CORRECT here — it is the classifier saying "not
    mine", which is what routes these to the fast path. Pinned so nobody "fixes" it by
    making the classifier claim them."""

    @pytest.mark.parametrize("said,_action", REGRESSED)
    def test_the_classifier_declines(self, said, _action):
        classification = intent.classify(said)
        assert classification.intent is intent.Intent.OTHER
        assert classification.matched_rule == "no_rule"


class TestFastPathClaimsThem:
    @pytest.mark.parametrize("said,action", REGRESSED)
    def test_the_exact_strings_from_the_log(self, said, action):
        result = fast_path.match(said)
        assert result.matched, f"{said!r} reached no fast-path pattern"
        assert result.action.name == action

    @pytest.mark.parametrize("said,action", VARIANTS)
    def test_the_spellings_the_tolerance_work_bought(self, said, action):
        result = fast_path.match(said)
        assert result.matched, f"{said!r} reached no fast-path pattern"
        assert result.action.name == action


# ---------------------------------------------------------------------------
# End to end, through the real connection
# ---------------------------------------------------------------------------


class TestEndToEndThroughTheVoicePath:
    """The layer tests above all passed while the feature was broken in the field, which
    is why these exist: they drive the real `_process_audio_command`, so a break anywhere
    between the transcript and the keystroke is caught."""

    @pytest.mark.parametrize("said,action", REGRESSED)
    async def test_the_keystroke_actually_happens(self, paired, controller, said, action):
        conn, ws = paired
        before = len(controller.keys) + len(controller.scrolls)

        await _speak(conn, ws, said)

        after = len(controller.keys) + len(controller.scrolls)
        assert after > before, f"{said!r} produced no input at all"

    @pytest.mark.parametrize("said,action", REGRESSED)
    async def test_the_action_is_logged_under_its_own_name(
        self, paired, store, said, action
    ):
        conn, ws = paired
        await _speak(conn, ws, said)

        rows = await store.get_recent_actions(conn._pairing_id, limit=5)
        assert rows, f"{said!r} logged no action at all"
        assert rows[0]["action"] == action
        assert rows[0]["outcome"] == "success"

    @pytest.mark.parametrize("said,action", REGRESSED)
    async def test_the_user_is_told_it_worked(self, paired, said, action):
        conn, ws = paired
        await _speak(conn, ws, said)

        spoken = [m for m in ws.sent if m["type"] == MsgType.AGENT_SAY.value]
        assert spoken, f"{said!r} produced no spoken reply"
        assert "didn't catch" not in spoken[-1]["data"]["text"].lower()

    async def test_an_unclaimable_command_still_says_so(self, paired):
        conn, ws = paired
        await _speak(conn, ws, "florble the wibbit")
        spoken = [m for m in ws.sent if m["type"] == MsgType.AGENT_SAY.value]
        assert "didn't catch" in spoken[-1]["data"]["text"].lower()


class TestCommandTaskFailuresAreVisible:
    """The diagnosability half of the bug.

    `_process_audio_command` ran as a bare `ensure_future` with nothing watching it, so
    an exception after transcription produced silence — and the last log line was the
    intent classifier's, which is how a working classifier came to look like the culprit.
    A failure must now reach the user AND the log.
    """

    async def test_an_exception_reaches_the_user_instead_of_vanishing(
        self, paired, monkeypatch, caplog
    ):
        conn, ws = paired

        async def explode(self, command_text, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            "remote_agent.engine.commands.CommandRouter.try_handle", explode
        )
        with caplog.at_level("ERROR"):
            await _speak(conn, ws, "Close.")

        spoken = [m for m in ws.sent if m["type"] == MsgType.AGENT_SAY.value]
        assert spoken, "the failure was silent — nothing was said"
        assert "went wrong" in spoken[-1]["data"]["text"].lower()
        assert any("boom" in record.getMessage() or record.exc_info
                   for record in caplog.records), "the traceback was never logged"

    async def test_the_status_returns_to_done_after_a_failure(self, paired, monkeypatch):
        conn, ws = paired

        async def explode(self, command_text, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            "remote_agent.engine.commands.CommandRouter.try_handle", explode
        )
        await _speak(conn, ws, "Close.")

        statuses = [m["data"]["state"] for m in ws.sent
                    if m["type"] == MsgType.AGENT_STATUS.value]
        assert statuses[-1] == "done", f"the phone was left showing {statuses[-1]!r}"

    async def test_cancellation_is_not_reported_as_an_error(self, paired, monkeypatch):
        # control.stop cancels the task deliberately; that must stay silent rather than
        # apologising for a command the user themselves stopped.
        conn, ws = paired

        async def hang(self, command_text, **kwargs):
            await asyncio.sleep(30)

        monkeypatch.setattr(
            "remote_agent.engine.commands.CommandRouter.try_handle", hang
        )
        conn._server.transcriber.text = "Close."
        await conn.handle_message(_audio())
        await asyncio.sleep(0)
        await conn._cancel_command_task()

        spoken = [m for m in ws.sent if m["type"] == MsgType.AGENT_SAY.value]
        assert not any("went wrong" in m["data"]["text"].lower() for m in spoken)
