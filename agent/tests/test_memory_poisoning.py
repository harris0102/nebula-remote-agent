"""The bad learning sequence from the real logs, replayed end to end.

This is the regression test for the worst bug in the system: the agent learning permanent
facts about the user from its own similarity scores. Two rows that were genuinely in this
machine's database:

    'local disk f'         -> 'Local Security Policy'      (85.5, learned, permanent)
    'all the local deaths' -> 'MiniTool Partition Wizard'  (85.5, learned, permanent)

The second is a **mistranscription**. The user never said those words, and the agent
filed them as something they call an application. And the session log shows what happened
next — "local disk f", then "local disc e", then "open new volume E" — a person trying
three times to open a drive. Their own behaviour said the first two answers were wrong
while the agent was busy committing them.

Everything here drives the real command path (`transport/control.py` -> the router ->
`tools/apps.py` -> `engine/memory.py`) rather than calling the learning API directly,
because the bug was never in one function: it was in what the pipeline treated as
evidence.
"""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

import pytest
import pytest_asyncio
from shared.protocol.messages import AudioMessageFormat, pack_audio_message

from remote_agent.engine import memory as memory_module
from remote_agent.engine.memory import Evidence, Kind, Memory
from remote_agent.platform.base import AppEntry
from remote_agent.security.pairing import PairingManager
from remote_agent.security.sessions import SessionManager
from remote_agent.stt.whisper import TranscriptionResult
from remote_agent.transport.control import ControlServer, _Connection

PROTOCOL_VERSION = 1

#: The catalog as it really is on the machine that produced the log — the two
#: applications the poisoned facts pointed at, plus enough ordinary software that the
#: matcher has something to be wrong between.
REAL_CATALOG = (
    AppEntry("Local Security Policy", "C:/secpol.msc", "start_menu"),
    AppEntry("MiniTool Partition Wizard", "C:/minitool.exe", "start_menu"),
    AppEntry("Google Chrome", "aumid:chrome", "apps_folder", exec_target="C:/chrome.exe"),
    AppEntry("WhatsApp", "aumid:whatsapp", "apps_folder"),
    AppEntry("Spotify", "C:/spotify.exe", "app_paths"),
    AppEntry("Notepad", "C:/notepad.exe", "app_paths"),
)


class ScriptedTranscriber:
    """Returns queued transcripts with a confidence, like the real one."""

    def __init__(self) -> None:
        self.queue: list[tuple[str, float | None]] = []

    def say(self, text: str, confidence: float | None = 0.95) -> None:
        self.queue.append((text, confidence))

    async def transcribe(self, loop, audio_bytes: bytes) -> TranscriptionResult:
        text, confidence = self.queue.pop(0) if self.queue else ("", None)
        return TranscriptionResult(
            text=text, language="en", audio_duration_s=1.2, elapsed_s=0.01,
            confidence=confidence,
        )


def _envelope(type_: str, data: dict, *, seq: int, session: str | None = None) -> str:
    return json.dumps({
        "v": PROTOCOL_VERSION, "type": type_, "id": str(uuid4()),
        "seq": seq, "ts": int(time.time() * 1000), "session": session, "data": data,
    })


def _audio() -> bytes:
    return pack_audio_message(
        sample_rate=16000, channels=1, format=AudioMessageFormat.WAV_PCM16,
        audio_bytes=b"RIFF....fake",
    )


@pytest_asyncio.fixture
async def agent(store, controller):
    controller.apps = REAL_CATALOG
    srv = ControlServer(
        port=0, controller=controller,
        pairing=PairingManager(ttl_s=120),
        sessions=SessionManager(store, idle_timeout_s=900),
        store=store, transcriber=ScriptedTranscriber(),
        media_fps=15, media_max_width=1280, media_quality=60, media_format="jpeg",
        autostart_video=False, ollama=None,
    )
    srv.loop = asyncio.get_running_loop()

    from tests.conftest import FakeWebSocket

    ws = FakeWebSocket()
    conn = _Connection(srv, ws)
    await conn.handle_message(_envelope(
        "pair.hello",
        {"secret": srv.pairing.issue_secret(), "device_name": "phone", "pubkey": "pk"},
        seq=1,
    ))
    yield conn, ws, srv
    await conn._stop_media_pumps()
    await conn._cancel_command_task()


async def speak(conn, text: str, confidence: float | None = 0.95) -> None:
    """One complete utterance through the production path."""
    conn._server.transcriber.say(text, confidence)
    await conn.handle_message(_audio())
    if conn._command_task is not None:
        await conn._command_task


async def aliases(memory: Memory) -> dict[str, str]:
    return {fact.key: fact.value for fact in await memory.all_facts(Kind.ALIAS)}


async def applied_aliases(memory: Memory) -> dict[str, str]:
    return {
        fact.key: fact.value
        for fact in await memory.all_facts(Kind.ALIAS)
        if fact.applied
    }


# ---------------------------------------------------------------------------
# The exact sequence from the log
# ---------------------------------------------------------------------------


class TestTheLoggedSequence:
    """"local disk f" ... "local disc e" ... "open new volume E"."""

    async def test_nothing_is_learned_from_the_whole_sequence(self, agent):
        conn, _ws, srv = agent

        await speak(conn, "open local disk f")
        await speak(conn, "open local disc e")
        await speak(conn, "open new volume E")

        assert await applied_aliases(srv.memory) == {}, (
            "the agent committed a fact from a sequence in which the user was visibly "
            "correcting it"
        )

    async def test_the_specific_poisoned_facts_are_never_written(self, agent):
        conn, _ws, srv = agent

        await speak(conn, "open local disk f")
        await speak(conn, "open all the local deaths")

        learned = await aliases(srv.memory)
        assert "Local Security Policy" not in learned.values()
        assert "MiniTool Partition Wizard" not in learned.values()

    async def test_the_mistranscription_never_becomes_a_fact_however_often_it_happens(
        self, agent
    ):
        # Repetition is the promotion mechanism, so it has to be shown that repetition
        # alone cannot rescue a phrase that has nothing to do with what it matched.
        conn, _ws, srv = agent
        for _ in range(6):
            await speak(conn, "open all the local deaths")

        assert await aliases(srv.memory) == {}

    async def test_a_rephrase_retracts_the_previous_command_s_learning(self, agent):
        conn, _ws, srv = agent
        memory = srv.memory

        # Force a believable fact from the first command, then rephrase immediately.
        memory.begin_command(confidence=0.95)
        await memory.learn_alias("chrom", "Google Chrome")
        assert await memory.get(Kind.ALIAS, "chrom") is not None
        conn._session_context.record("open chrom", "open_app", True)

        await speak(conn, "open chrome")

        assert await memory.get(Kind.ALIAS, "chrom") is None, (
            "the rephrased command's fact survived"
        )


class TestWhatIsStillLearned:
    """The fix must not have turned learning off."""

    async def test_a_repeated_consistent_alias_is_eventually_believed(self, agent):
        conn, _ws, srv = agent
        for _ in range(memory_module.PROMOTION_SIGHTINGS):
            await speak(conn, "open whazzap")
            # Each is a separate, successful command — no rephrase, no undo. The gap
            # keeps them from looking like one utterance repeated in frustration.
            conn._session_context.record(f"unrelated {time.time()}", "noop", True)

        assert await srv.memory.resolve_alias("whazzap") == "WhatsApp"

    async def test_environment_facts_are_still_recorded_immediately(self, agent, controller):
        # An observation of the machine is not an inference about the user, so it is not
        # held provisionally — see engine/memory.py's STRONG_EVIDENCE.
        _conn, _ws, srv = agent
        await srv.memory.learn_folder_path("downloads", r"C:\Users\x\Downloads")
        fact = await srv.memory.get(Kind.ENV, "folder downloads")
        assert fact is not None and fact.applied
        assert fact.evidence is Evidence.OBSERVED

    async def test_a_correction_is_believed_at_once(self, agent):
        _conn, _ws, srv = agent
        await srv.memory.learn_correction("spotifer", "Spotify")
        assert await srv.memory.resolve_alias("spotifer") == "Spotify"


class TestNegativeSignals:
    async def test_stop_retracts_what_the_command_taught(self, agent):
        conn, ws, srv = agent
        memory = srv.memory
        memory.begin_command(confidence=0.95)
        await memory.learn_alias("my music player", "Spotify")
        assert await memory.get(Kind.ALIAS, "my music player") is not None

        token = next(m for m in ws.sent if m["type"] == "pair.ok")["data"]["session"]
        await conn.handle_message(
            _envelope("control.stop", {}, seq=50, session=token)
        )

        assert await memory.get(Kind.ALIAS, "my music player") is None

    async def test_an_undo_retracts_the_previous_command_s_learning(self, agent):
        conn, _ws, srv = agent
        memory = srv.memory
        memory.begin_command(confidence=0.95)
        await memory.learn_alias("my music player", "Spotify")

        # `speak` opens the undo's own learning window, which shifts the fact above into
        # the retractable slot — exactly what happens between two real utterances.
        await speak(conn, "undo that")

        assert await memory.get(Kind.ALIAS, "my music player") is None

    async def test_a_correction_survives_a_later_negative_signal(self, agent):
        # Retraction is about the agent's inferences. What the user themselves stated
        # is not withdrawn because a later command went wrong.
        _conn, _ws, srv = agent
        memory = srv.memory
        memory.begin_command(confidence=0.95)
        await memory.learn_correction("spotifer", "Spotify")
        await memory.retract_current_command("stop")

        assert await memory.resolve_alias("spotifer") == "Spotify"


class TestUpgradePurge:
    """Facts already in the database, learned under the old rules."""

    async def test_existing_garbage_is_purged(self, store):
        memory = Memory(store)
        # Write them exactly as the old code did: promoted, on fuzzy evidence.
        await store.put_memory(
            Kind.ALIAS.value, "local disk f", "Local Security Policy", "local disk f",
            status="promoted", evidence="fuzzy",
        )
        await store.put_memory(
            Kind.ALIAS.value, "all the local deaths", "MiniTool Partition Wizard",
            "all the local deaths", status="promoted", evidence="fuzzy",
        )
        await store.put_memory(
            Kind.ALIAS.value, "whazzap", "WhatsApp", "whazzap",
            status="promoted", evidence="fuzzy",
        )

        removed = await memory.purge_unsupported()

        assert len(removed) == 2
        assert await memory.resolve_alias("local disk f") is None
        assert await memory.resolve_alias("all the local deaths") is None
        # ...and the legitimate one is untouched.
        assert await memory.resolve_alias("whazzap") == "WhatsApp"

    async def test_the_users_own_corrections_are_never_purged(self, store):
        memory = Memory(store)
        # A correction whose words share nothing with the target — perfectly legitimate,
        # because the user said it.
        await store.put_memory(
            Kind.CORRECTION.value, "the thing", "MiniTool Partition Wizard", "the thing",
            status="promoted", evidence="correction",
        )
        assert await memory.purge_unsupported() == []
        assert await memory.resolve_alias("the thing") == "MiniTool Partition Wizard"

    async def test_provisional_facts_expire(self, store):
        memory = Memory(store)
        memory.begin_command(confidence=0.95)
        await memory.learn_alias("whazzap", "WhatsApp")
        # Age it past the TTL.
        await store._c.execute(
            "UPDATE memory SET updated_at = ?",
            (time.time() - memory_module.PROVISIONAL_TTL_S - 10,),
        )
        await store._c.commit()

        assert await memory.expire_provisional() == 1
        assert await memory.all_facts(Kind.ALIAS) == []

    async def test_a_promoted_fact_does_not_expire(self, store):
        memory = Memory(store)
        await memory.learn_correction("spotifer", "Spotify")
        await store._c.execute(
            "UPDATE memory SET updated_at = ?",
            (time.time() - memory_module.PROVISIONAL_TTL_S - 10,),
        )
        await store._c.commit()

        assert await memory.expire_provisional() == 0
        assert await memory.resolve_alias("spotifer") == "Spotify"


class TestRephraseDetection:
    @pytest.mark.parametrize(
        "before,after",
        [
            ("local disk f", "local disc e"),
            ("open whatsapp", "open whazzap"),
            ("open teams", "open microsoft teams"),
            ("open chrome", "open chrome"),  # an exact repeat is also a retry
        ],
    )
    def test_recognized_as_a_second_attempt(self, before, after):
        assert memory_module.looks_like_rephrase(before, after, gap_s=5)

    @pytest.mark.parametrize(
        "before,after",
        [
            ("open chrome", "open spotify"),
            ("close", "scroll down"),
            ("what is on my screen", "open chrome"),
            ("local disk f", "open new volume e"),
        ],
    )
    def test_different_commands_are_not_rephrases(self, before, after):
        assert not memory_module.looks_like_rephrase(before, after, gap_s=5)

    def test_a_similar_command_much_later_is_not_a_rephrase(self):
        assert not memory_module.looks_like_rephrase(
            "local disk f", "local disc e", gap_s=3600
        )


class TestGuards:
    @pytest.mark.parametrize(
        "spoken,resolved",
        [
            ("local disk f", "Local Security Policy"),
            ("all the local deaths", "MiniTool Partition Wizard"),
            ("this pc", "Local Security Policy"),
        ],
    )
    def test_unsupported_pairs_are_refused(self, spoken, resolved):
        assert not memory_module.supports_alias(spoken, resolved)

    @pytest.mark.parametrize(
        "spoken,resolved",
        [
            ("whazzap", "WhatsApp"),
            ("chrome", "Google Chrome"),
            ("vs code", "Visual Studio Code"),
            ("spotifer", "Spotify"),
            ("my code editor", "Visual Studio Code"),
        ],
    )
    def test_real_aliases_are_supported(self, spoken, resolved):
        assert memory_module.supports_alias(spoken, resolved)

    def test_a_long_utterance_is_not_a_nickname(self):
        ok, why = memory_module.is_learnable_utterance(
            "open the software engineering assignment 2 pdf in my downloads", 0.95
        )
        assert not ok and "words" in why

    def test_a_low_confidence_transcript_is_not_learnable(self):
        ok, why = memory_module.is_learnable_utterance("whazzap", 0.3)
        assert not ok and "confidence" in why

    def test_unknown_confidence_is_treated_as_unlearnable(self):
        ok, _why = memory_module.is_learnable_utterance("whazzap", None)
        assert not ok
