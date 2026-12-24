"""Auto-learning as it actually happens: through the app resolver and the command router.

test_memory.py tests the store and its policy in isolation. This tests the part that
makes it worth having — that a resolution the agent had to WORK for is written back, that
the next identical phrase is an exact hit with no scoring and no model call, that a stale
fact corrects itself against reality, and that the user can see and fix all of it by
voice.
"""

from __future__ import annotations

import asyncio

import pytest

from remote_agent.engine import memory as memory_module
from remote_agent.engine.commands import CommandRouter
from remote_agent.engine.memory import Kind, Memory
from remote_agent.engine.session import SessionContext
from remote_agent.platform.base import AppEntry
from remote_agent.tools import apps as apps_tool

CATALOG = (
    AppEntry("WhatsApp", "aumid:whatsapp", "apps_folder"),
    AppEntry("Visual Studio Code", "C:/code.exe", "start_menu"),
    AppEntry("Spotify", "C:/spotify.exe", "app_paths"),
    AppEntry("Google Chrome", "aumid:chrome", "apps_folder", exec_target="C:/chrome.exe"),
)


class CountingOllama:
    """Records every escalation so a test can assert the SECOND lookup didn't need one.

    The whole point of remembering a resolution is that the expensive rung is not paid
    again; counting calls is the only way to prove that rather than merely assert the
    right answer came back.
    """

    model_fast = "fast"
    model_planner = "planner"

    def __init__(self, answer: str | None = None) -> None:
        self.answer = answer
        self.calls = 0

    async def choose(self, *, model, question, options, allow_none=True):
        self.calls += 1
        return self.answer


class FakeBrowser:
    async def search(self, args):
        raise AssertionError("not used")


@pytest.fixture
def memory(store):
    return Memory(store)


@pytest.fixture
def router(controller, store, memory):
    controller.apps = CATALOG
    return CommandRouter(
        controller=controller,
        browser=FakeBrowser(),
        store=store,
        session_context=SessionContext(),
        loop=asyncio.get_event_loop(),
        memory=memory,
    )


async def learn_promoted(memory, spoken: str, resolved: str) -> None:
    """Make `memory` actually BELIEVE an alias, the way repeated use would."""
    for _ in range(memory_module.PROMOTION_SIGHTINGS):
        memory.begin_command(confidence=0.95)
        await memory.learn_alias(spoken, resolved)


async def resolve_in_a_command(memory, *args, confidence: float = 0.95, **kwargs):
    """One `resolve_app` call inside a learning window, the way `transport/control.py`
    runs it: a fresh window per utterance, carrying the transcription confidence."""
    memory.begin_command(confidence=confidence)
    return await apps_tool.resolve_app(*args, memory=memory, **kwargs)


class TestAliasesAreProvisionalUntilTheUserBacksThemUp:
    """The rewritten contract, and the reason it was rewritten.

    A fuzzy resolution used to be committed the first time it happened, on nothing but
    the matcher's own score. Real logs show what that produced: "local disk f" ->
    **Local Security Policy** and "all the local deaths" -> **MiniTool Partition
    Wizard**, both at a bare 85.5, both permanent, and the second one a mistranscription
    of something the user never said.

    So a resolution the agent inferred is now RECORDED but not APPLIED until several
    separate commands have produced the same answer. These tests pin both halves: that
    one sighting changes nothing, and that three do.
    """

    async def test_one_fuzzy_resolution_is_noted_but_not_applied(self, controller, memory):
        controller.apps = CATALOG
        entry, _ = await resolve_in_a_command(
            memory, asyncio.get_event_loop(), controller, "whazzap"
        )
        assert entry is not None and entry.name == "WhatsApp"

        # Recorded...
        fact = await memory.get(Kind.ALIAS, "whazzap")
        assert fact is not None and fact.value == "WhatsApp"
        assert not fact.applied
        # ...but not acted on.
        assert await memory.resolve_alias("whazzap") is None

    async def test_the_same_answer_three_times_is_promoted(self, controller, memory):
        controller.apps = CATALOG
        for _ in range(memory_module.PROMOTION_SIGHTINGS):
            await resolve_in_a_command(
                memory, asyncio.get_event_loop(), controller, "whazzap"
            )
        assert await memory.resolve_alias("whazzap") == "WhatsApp"

    async def test_a_mistranscription_never_becomes_a_fact(self, controller, memory):
        # The exact sequence from the log, replayed. "all the local deaths" scored 85.5
        # against MiniTool Partition Wizard; nothing about that is evidence, and it must
        # not survive even if it happens repeatedly.
        controller.apps = CATALOG + (
            AppEntry("MiniTool Partition Wizard", "C:/minitool.exe", "start_menu"),
            AppEntry("Local Security Policy", "C:/secpol.exe", "start_menu"),
        )
        for _ in range(5):
            await resolve_in_a_command(
                memory, asyncio.get_event_loop(), controller, "all the local deaths"
            )
        assert await memory.resolve_alias("all the local deaths") is None
        assert await memory.all_facts(Kind.ALIAS) == []

    async def test_a_low_confidence_transcript_teaches_nothing(self, controller, memory):
        controller.apps = CATALOG
        for _ in range(5):
            await resolve_in_a_command(
                memory, asyncio.get_event_loop(), controller, "whazzap", confidence=0.3
            )
        assert await memory.all_facts(Kind.ALIAS) == []

    async def test_a_rephrase_retracts_what_the_last_command_learned(
        self, controller, memory
    ):
        # "local disk f" ... "local disc e" — a person trying again, seconds later.
        controller.apps = CATALOG + (
            AppEntry("Local Security Policy", "C:/secpol.exe", "start_menu"),
        )
        memory.begin_command(confidence=0.95)
        await memory.learn_alias("my security thing", "Local Security Policy")
        assert await memory.get(Kind.ALIAS, "my security thing") is not None

        # The next utterance arrives, and it is the same request again.
        assert memory_module.looks_like_rephrase(
            "my security thing", "my security thingy", gap_s=4
        )
        # `begin_command` shifts current -> previous, which is exactly what
        # `transport/control.py` does before deciding whether to retract.
        memory.begin_command(confidence=0.95)
        removed = await memory.retract_last_command("rephrased")

        assert removed == 1
        assert await memory.get(Kind.ALIAS, "my security thing") is None


class TestAliasesAreLearnedAndReused:
    async def test_a_repeated_fuzzy_resolution_is_written_back(self, controller, memory):
        controller.apps = CATALOG
        for _ in range(memory_module.PROMOTION_SIGHTINGS):
            entry, _ = await resolve_in_a_command(
                memory, asyncio.get_event_loop(), controller, "whazzap"
            )
        assert entry is not None and entry.name == "WhatsApp"
        assert await memory.resolve_alias("whazzap") == "WhatsApp"

    async def test_an_exact_name_teaches_nothing(self, controller, memory):
        # The catalog already resolves it. Storing it would add a row that only ever
        # re-confirms itself.
        controller.apps = CATALOG
        await apps_tool.resolve_app(
            asyncio.get_event_loop(), controller, "Spotify", memory=memory
        )
        assert await memory.all_facts(Kind.ALIAS) == []

    async def test_the_second_lookup_skips_the_model_entirely(self, controller, memory):
        # "my music player" is a DESCRIPTION, not a name: nothing in the catalog is
        # called that, so no similarity score can ever resolve it and the model is the
        # only rung that can. That is exactly the resolution worth remembering.
        controller.apps = CATALOG
        ollama = CountingOllama(answer="Spotify")

        # The model is consulted until the answer has been seen often enough to trust —
        # PROMOTION_SIGHTINGS times. That is the cost of not committing on one guess, and
        # it is bounded: after promotion the expensive rung is never paid again.
        for _ in range(memory_module.PROMOTION_SIGHTINGS):
            first, _ = await resolve_in_a_command(
                memory, asyncio.get_event_loop(), controller, "my music player",
                ollama=ollama, model="fast",
            )
            assert first is not None and first.name == "Spotify"
        calls_while_learning = ollama.calls

        second, _ = await resolve_in_a_command(
            memory, asyncio.get_event_loop(), controller, "my music player",
            ollama=ollama, model="fast",
        )
        assert second is not None and second.name == "Spotify"
        assert ollama.calls == calls_while_learning  # ...and not paid again

    async def test_without_memory_the_model_is_asked_every_time(self, controller):
        # The control case: this is the behaviour memory exists to remove, and it must
        # remain exactly what happens when no memory is passed.
        controller.apps = CATALOG
        ollama = CountingOllama(answer="Spotify")
        for _ in range(2):
            await apps_tool.resolve_app(
                asyncio.get_event_loop(), controller, "my music player",
                ollama=ollama, model="fast",
            )
        assert ollama.calls == 2


class TestStaleFactsCorrectThemselves:
    async def test_an_alias_to_an_uninstalled_app_is_dropped_at_lookup(
        self, controller, memory
    ):
        controller.apps = CATALOG
        await memory.learn_alias("my chat thing", "Slack")  # Slack is not in the catalog

        entry, _ = await apps_tool.resolve_app(
            asyncio.get_event_loop(), controller, "my chat thing", memory=memory
        )

        # It didn't resolve to a phantom app, and the fact was counted as failed rather
        # than left to fail identically forever.
        assert entry is None
        fact = await memory.get(Kind.ALIAS, "my chat thing")
        assert fact is None or fact.failures > 0

    async def test_a_missing_app_fact_is_dropped_once_the_app_is_installed(
        self, controller, memory
    ):
        controller.apps = CATALOG
        await memory.learn_missing_app("Spotify")
        assert await memory.is_app_missing("Spotify")

        # Resolving it successfully is proof the fact was false.
        await apps_tool.resolve_app(
            asyncio.get_event_loop(), controller, "Spotify", memory=memory
        )
        assert await memory.is_app_missing("Spotify") is False

    async def test_a_name_that_is_also_a_website_is_remembered_as_missing(self, router, memory):
        # "There is no YouTube app here" is only worth storing because of what it
        # implies: next time, use the browser.
        handled = await router.try_handle("open youtube app")
        assert handled is not None
        assert await memory.is_app_missing("youtube app") or await memory.is_app_missing("youtube")


class TestInspectAndCorrectByVoice:
    async def test_what_have_you_learned_lists_facts(self, router, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        handled = await router.try_handle("what have you learned")
        assert handled is not None
        assert "whazzap" in handled.message and "WhatsApp" in handled.message

    async def test_forget_that_x_removes_it(self, router, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        handled = await router.try_handle("forget that whazzap means WhatsApp")
        assert handled.success
        assert await memory.resolve_alias("whazzap") is None

    async def test_forget_everything_clears_the_store(self, router, memory):
        await memory.learn_alias("whazzap", "WhatsApp")
        await memory.learn_default_browser("Google Chrome")
        handled = await router.try_handle("forget everything you've learned")
        assert handled.success
        assert await memory.all_facts() == []

    async def test_a_bare_forget_still_means_a_tag_when_one_exists(self, router, store, memory):
        # Tag vocabulary owns "forget <x>". An explicit tag the user created outranks an
        # inference the agent made about the same words.
        await store.set_tag("tonight's assignment", r"C:\work\essay.docx")
        handled = await router.try_handle("forget tonight's assignment")
        assert handled.action == "tag_remove"
        assert handled.success

    async def test_a_bare_forget_falls_through_to_memory_when_no_tag_matches(
        self, router, memory
    ):
        # ...but "there was no such tag" is a dead end when a learned fact by that name
        # does exist. Tags first, memory second, neither silently.
        await learn_promoted(memory, "whazzap", "WhatsApp")
        handled = await router.try_handle("forget whazzap")
        assert handled.action == "memory_forget"
        assert await memory.resolve_alias("whazzap") is None

    async def test_no_i_meant_x_learns_the_correction_and_does_it(self, router, memory, controller):
        # The wrong thing happened first...
        await router.try_handle("open spotifer")
        # `transport/control.py` records each exchange; the router alone does not, and
        # `_apply_correction` reads the PREVIOUS transcript from there to know what the
        # correction is about. Recording it here is what makes this test exercise the
        # correction path rather than (as it silently used to) the fuzzy alias that the
        # first command wrote.
        router._session.record("open spotifer", "open_app", True)
        # ...then the user corrects it.
        handled = await router.try_handle("no, I meant Spotify")

        assert handled is not None
        # Case-insensitive: speech carries no capitalization, and the correction is
        # re-recorded against the catalog's own spelling when the redo lands on a real
        # app (engine/commands.py).
        assert (await memory.resolve_alias("spotifer") or "").lower() == "spotify"
        # And the corrected command actually ran, rather than being merely filed.
        assert "C:/spotify.exe" in controller.launched_targets

    async def test_the_correction_makes_the_next_attempt_an_exact_hit(self, router, memory):
        await router.try_handle("open spotifer")
        router._session.record("open spotifer", "open_app", True)
        await router.try_handle("no, I meant Spotify")
        # Case-insensitive: speech carries no capitalization, and the correction is
        # re-recorded against the catalog's own spelling when the redo lands on a real
        # app (engine/commands.py).
        assert (await memory.resolve_alias("spotifer") or "").lower() == "spotify"


class TestRelevanceGatesInjection:
    async def test_an_unrelated_command_injects_nothing(self, memory):
        await memory.learn_alias("whazzap", "WhatsApp")
        await memory.learn_folder_path("downloads", r"C:\Users\test\OneDrive\Downloads")
        assert await memory.relevant("play some music") == []

    async def test_a_related_command_injects_only_the_related_fact(self, memory):
        await memory.learn_alias("whazzap", "WhatsApp")
        await memory.learn_folder_path("downloads", r"C:\Users\test\OneDrive\Downloads")
        facts = await memory.relevant("open my downloads folder")
        assert len(facts) == 1
        assert "Downloads" in facts[0].value

    async def test_the_injected_block_reads_as_observations_not_orders(self, memory):
        # Framing matters: a remembered fact that has gone stale must be able to LOSE to
        # what the model can currently see, and phrasing it as a rule would invert that.
        await learn_promoted(memory, "whazzap", "WhatsApp")
        block = memory_module.render_for_model(await memory.relevant("open whazzap"))
        assert "learned" in block.lower()
        assert "must" not in block.lower()
