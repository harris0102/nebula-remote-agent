"""Tests for engine/memory.py — auto-learning, and every guardrail around it.

Auto-learning without the guardrails is a liability rather than a feature, so the
guardrails get as much coverage as the learning: relevance-limited injection (a memory
that costs more prompt-eval time than it saves is a net loss), inspection and correction
by voice, stale-fact self-correction, and the refusal to store anything secret-shaped.
"""

from __future__ import annotations

import pytest

from remote_agent.engine import memory as memory_module
from remote_agent.engine.memory import Kind, Memory


@pytest.fixture
def memory(store):
    return Memory(store)


async def learn_promoted(memory, spoken: str, resolved: str) -> bool:
    """Learn an alias the way the user's own behaviour would: the same answer, from
    several separate commands, all confidently transcribed and none of them retracted.

    Most tests here are about what happens to a fact the agent BELIEVES, so they need one
    — and under the current rules a single fuzzy resolution deliberately doesn't produce
    one (engine/memory.py: an 85.5 score is not evidence about the user). The promotion
    rule itself is tested directly in `TestProvisionalLearning`.
    """
    ok = False
    for _ in range(memory_module.PROMOTION_SIGHTINGS):
        memory.begin_command(confidence=0.95)
        ok = await memory.learn_alias(spoken, resolved)
    return ok


class TestAliases:
    async def test_learn_and_resolve(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        assert await memory.resolve_alias("whazzap") == "WhatsApp"

    async def test_lookup_is_case_and_punctuation_insensitive(self, memory):
        # Whisper's capitalization is arbitrary and it punctuates freely, so the stored
        # key has to survive both.
        await learn_promoted(memory, "whazzap", "WhatsApp")
        assert await memory.resolve_alias("Whazzap.") == "WhatsApp"

    async def test_an_alias_identical_to_the_app_name_is_not_stored(self, memory):
        # It teaches nothing: the catalog already resolves it exactly, and storing it
        # would fill the table with rows that only ever re-confirm themselves.
        assert await memory.learn_alias("WhatsApp", "WhatsApp", confidence=0.95) is False
        assert await memory.resolve_alias("whatsapp") is None

    async def test_an_unknown_phrase_resolves_to_nothing(self, memory):
        assert await memory.resolve_alias("never heard of it") is None


class TestCorrections:
    async def test_a_correction_is_stored_and_resolvable(self, memory):
        await memory.learn_correction("spotifer", "Spotify")
        assert await memory.resolve_alias("spotifer") == "Spotify"

    async def test_a_correction_outranks_an_inferred_alias(self, memory):
        # The agent inferred one thing; the user then said another. The user is the one
        # input that is definitionally right, so it must win on the next lookup.
        await learn_promoted(memory, "my music thing", "Windows Media Player")
        await memory.learn_correction("my music thing", "Spotify")
        assert await memory.resolve_alias("my music thing") == "Spotify"

    async def test_a_correction_is_visible_when_listing(self, memory):
        await memory.learn_correction("spotifer", "Spotify")
        described = await memory.describe()
        assert "spotifer" in described
        assert "Spotify" in described


class TestEnvironmentFacts:
    async def test_a_missing_app_is_remembered_with_what_to_do_instead(self, memory):
        await memory.learn_missing_app("YouTube")
        assert await memory.is_app_missing("youtube")
        assert "browser" in (await memory.describe()).lower()

    async def test_a_folder_path_is_remembered(self, memory):
        await memory.learn_folder_path("downloads", r"C:\Users\test\OneDrive\Downloads")
        facts = await memory.relevant("open my downloads folder")
        assert any("OneDrive" in fact.value for fact in facts)

    async def test_the_default_browser_is_remembered(self, memory):
        await memory.learn_default_browser("Google Chrome")
        fact = await memory.get(Kind.ENV, "default browser")
        assert fact is not None and fact.value == "Google Chrome"


class TestRelevanceBasedInjection:
    async def test_only_relevant_facts_are_returned(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        await learn_promoted(memory, "my code editor", "Visual Studio Code")
        await memory.learn_default_browser("Google Chrome")

        facts = await memory.relevant("open whazzap")
        assert [fact.value for fact in facts] == ["WhatsApp"]

    async def test_an_unrelated_command_injects_nothing(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        assert await memory.relevant("what time is it") == []

    async def test_injection_is_capped(self, memory):
        # The cap is a latency budget, not a nicety: every injected token is prompt-eval
        # time on a model that manages ~45 tok/s uncached.
        for i in range(20):
            # Realistic alias shapes — a nickname that is a fragment of the real name.
            # Synthetic "thing N"/"Application N" pairs share nothing and are refused
            # outright now (engine/memory.py's supports_alias), which would make this
            # test about the guard rather than about the speech budget.
            await learn_promoted(memory, f"chrome {i}", f"Google Chrome {i}")
        facts = await memory.relevant("open thing")
        assert len(facts) <= memory_module.MAX_INJECTED_FACTS

    async def test_the_rendered_block_stays_small(self, memory):
        for i in range(20):
            # Realistic alias shapes — a nickname that is a fragment of the real name.
            # Synthetic "thing N"/"Application N" pairs share nothing and are refused
            # outright now (engine/memory.py's supports_alias), which would make this
            # test about the guard rather than about the speech budget.
            await learn_promoted(memory, f"chrome {i}", f"Google Chrome {i}")
        block = memory_module.render_for_model(await memory.relevant("open thing"))
        assert len(block) < memory_module.MAX_INJECTED_CHARS + 100

    async def test_an_empty_command_injects_nothing(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        assert await memory.relevant("   ") == []

    def test_rendering_no_facts_is_empty(self):
        assert memory_module.render_for_model([]) == ""


class TestStaleFactSelfCorrection:
    async def test_a_repeatedly_failing_fact_is_dropped(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        for _ in range(memory_module.MAX_FAILURES - 1):
            assert await memory.note_failure(Kind.ALIAS, "whazzap") is False
        assert await memory.note_failure(Kind.ALIAS, "whazzap") is True
        assert await memory.resolve_alias("whazzap") is None

    async def test_a_success_resets_the_failure_count(self, memory):
        # One failure is often the world being briefly odd (an app mid-update); only a
        # RUN of failures is evidence the fact itself is wrong.
        await learn_promoted(memory, "whazzap", "WhatsApp")
        await memory.note_failure(Kind.ALIAS, "whazzap")
        await memory.note_success(Kind.ALIAS, "whazzap")
        assert await memory.note_failure(Kind.ALIAS, "whazzap") is False
        assert await memory.resolve_alias("whazzap") == "WhatsApp"

    async def test_a_missing_app_fact_is_dropped_once_the_app_appears(self, memory):
        # Checked, not counted: the catalog containing the app is proof the fact is
        # false, and proof shouldn't have to fail twice before it's believed.
        await memory.learn_missing_app("Slack")
        assert await memory.is_app_missing("Slack")
        assert await memory.forget_env_missing_app("Slack") is True
        assert await memory.is_app_missing("Slack") is False

    async def test_relearning_the_same_fact_clears_a_bad_record(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        await memory.note_failure(Kind.ALIAS, "whazzap")
        await learn_promoted(memory, "whazzap", "WhatsApp Desktop")  # corrected value
        fact = await memory.get(Kind.ALIAS, "whazzap")
        assert fact is not None and fact.failures == 0


class TestInspectionAndForgetting:
    async def test_describe_reports_nothing_learned_yet(self, memory):
        assert "haven't learned anything" in await memory.describe()

    async def test_describe_lists_what_was_learned(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        described = await memory.describe()
        assert "whazzap" in described and "WhatsApp" in described

    async def test_describe_can_be_scoped_to_a_subject(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        await learn_promoted(memory, "my code editor", "Visual Studio Code")
        described = await memory.describe(about="whazzap")
        assert "WhatsApp" in described
        assert "Visual Studio Code" not in described

    async def test_describe_is_bounded_for_speech(self, memory):
        # This gets read ALOUD. Twenty facts is not an answer, it is a punishment.
        for i in range(20):
            # Realistic alias shapes — a nickname that is a fragment of the real name.
            # Synthetic "thing N"/"Application N" pairs share nothing and are refused
            # outright now (engine/memory.py's supports_alias), which would make this
            # test about the guard rather than about the speech budget.
            await learn_promoted(memory, f"chrome {i}", f"Google Chrome {i}")
        described = await memory.describe()
        assert "more" in described

    async def test_forget_removes_a_fact(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        removed, message = await memory.forget("whazzap")
        assert removed == 1
        assert "Forgotten" in message
        assert await memory.resolve_alias("whazzap") is None

    async def test_forget_matches_the_phrase_the_user_would_actually_say(self, memory):
        # The user says "forget that whazzap thing", not the normalized key the agent
        # filed it under. Fuzzy matching is safe here in a way it is not when acting:
        # the worst outcome is relearning something already known.
        await learn_promoted(memory, "whazzap", "WhatsApp")
        removed, _ = await memory.forget("whazzap means whatsapp")
        assert removed == 1

    async def test_forget_does_not_take_unrelated_facts_with_it(self, memory):
        """Found in live testing, and a defect in the guardrail itself.

        The original fuzzy clause scored "my browser thing means Google Chrome" at 86
        against the unrelated fact "default browser" — over `STRONG_SCORE` — purely on
        the shared token "browser", and silently deleted both. Forgetting is how the user
        corrects the agent; a correction with collateral damage is worse than one that
        occasionally has to be repeated.
        """
        await learn_promoted(memory, "my browser thing", "Google Chrome")
        await memory.learn_default_browser("Google Chrome")

        removed, message = await memory.forget("my browser thing means Google Chrome")

        assert removed == 1
        assert await memory.resolve_alias("my browser thing") is None
        assert await memory.get(Kind.ENV, "default browser") is not None
        assert "my browser thing" in message

    async def test_forgetting_several_things_names_them(self, memory):
        # If forgetting ever removes more than the user meant, the only way they can
        # notice is if it says what it removed. A count is not an answer.
        await learn_promoted(memory, "whazzap", "WhatsApp")
        await memory.learn_correction("whazzap", "WhatsApp Desktop")
        removed, message = await memory.forget("whazzap")
        assert removed >= 2
        assert "WhatsApp" in message

    async def test_forget_something_never_learned_says_so(self, memory):
        removed, message = await memory.forget("quantum mechanics")
        assert removed == 0
        assert "hadn't learned" in message

    async def test_forget_all_clears_everything(self, memory):
        await learn_promoted(memory, "whazzap", "WhatsApp")
        await memory.learn_default_browser("Google Chrome")
        removed, message = await memory.forget_all()
        assert removed == 2
        assert await memory.all_facts() == []
        assert "Forgotten everything" in message

    async def test_forget_all_on_an_empty_memory_says_so(self, memory):
        removed, message = await memory.forget_all()
        assert removed == 0
        assert "hadn't learned anything" in message


class TestNeverStoresSecrets:
    @pytest.mark.parametrize(
        "value",
        [
            "the password is hunter2",
            "api_key = abcdef",
            "Bearer eyJhbGciOiJIUzI1NiJ9",
            "-----BEGIN PRIVATE KEY-----",
            "ssh-rsa AAAAB3Nza",
            "fake_live_51H8xKjKgYtQwErTyUiOpAsDfGhJkLzXcVbNm",  # token-shaped
        ],
    )
    async def test_credential_shaped_values_are_refused(self, memory, value):
        assert await memory.learn_env("some key", value, "some subject") is False
        assert await memory.all_facts() == []

    async def test_file_content_sized_values_are_refused(self, memory):
        # A blunt second guard: this module stores REFERENCES. Anything long enough to
        # be content is refused whatever the caller thought it was doing.
        assert await memory.learn_env("notes", "x" * 500, "notes") is False

    async def test_a_credential_shaped_SUBJECT_is_also_refused(self, memory):
        assert await memory.learn_alias("my password", "hunter2", confidence=0.95) is False


class TestCommandShape:
    def test_the_shape_is_the_first_two_words(self):
        assert memory_module.command_shape("open spotify please") == "open spotify"

    def test_two_commands_of_the_same_kind_share_a_shape(self):
        assert (
            memory_module.command_shape("search for cats")
            == memory_module.command_shape("search for dogs")
        )
