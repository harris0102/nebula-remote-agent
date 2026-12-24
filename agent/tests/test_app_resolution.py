"""Tests for engine/app_resolver.py and tools/apps.py — the layered app-resolution
ladder and, most importantly, what it does when it CAN'T decide.

The behavior under test is as much about refusing as resolving: "open teams" must open
Microsoft Teams, "open team" must ask rather than pick, and "open my code editor" must
reach the model rather than being answered by a similarity score that has no way to know
what a code editor is.
"""

from __future__ import annotations

import asyncio

import pytest

from remote_agent.engine import app_resolver
from remote_agent.engine.app_resolver import Outcome
from remote_agent.platform.base import AppEntry
from remote_agent.tools import apps as apps_tool

CATALOG = (
    AppEntry("Microsoft Teams", "aumid:teams", "apps_folder"),
    AppEntry("Steam", "C:/steam.exe", "start_menu"),
    AppEntry("WhatsApp", "aumid:whatsapp", "apps_folder"),
    AppEntry("Visual Studio Code", "aumid:vscode", "apps_folder", exec_target="C:/code.exe"),
    AppEntry("Google Chrome", "aumid:chrome", "apps_folder", exec_target="C:/chrome.exe"),
    AppEntry("Spotify", "C:/spotify.exe", "app_paths"),
    AppEntry("Discord", "C:/discord.exe", "app_paths"),
)


class FakeOllamaChooser:
    """Stands in for OllamaClient.choose — returns a scripted answer and records what
    it was offered, so tests can assert the model was given real options."""

    def __init__(self, answer: str | None = None) -> None:
        self.answer = answer
        self.calls: list[tuple[str, list[str]]] = []
        self.model_fast = "fake-fast"

    async def choose(self, *, model, question, options, allow_none=True):
        self.calls.append((question, list(options)))
        return self.answer


class TestNormalizeSpokenAppName:
    @pytest.mark.parametrize(
        "spoken,expected",
        [
            ("the spotify app", "spotify"),
            ("my calculator", "calculator"),
            ("notepad application", "notepad"),
            ("  Chrome  ", "chrome"),
            ("open spotify please", "open spotify"),
            ("spotify", "spotify"),
        ],
    )
    def test_filler_is_stripped(self, spoken, expected):
        assert app_resolver.normalize_spoken_app_name(spoken) == expected


class TestResolveClearWinners:
    @pytest.mark.parametrize(
        "spoken,expected",
        [
            ("whatsapp", "WhatsApp"),
            ("whazzap", "WhatsApp"),  # the named Whisper-mangling case
            ("what's app", "WhatsApp"),
            ("chrome", "Google Chrome"),
            ("spotify", "Spotify"),
            ("teams", "Microsoft Teams"),  # the named Teams/Steam case
            ("steam", "Steam"),
            ("vs code", "Visual Studio Code"),
        ],
    )
    def test_resolves(self, spoken, expected):
        resolution = app_resolver.resolve(spoken, CATALOG)
        assert resolution.outcome is Outcome.RESOLVED
        assert resolution.entry is not None
        assert resolution.entry.name == expected


class TestResolveRefusesToGuess:
    def test_ambiguous_shortening_does_not_pick(self):
        resolution = app_resolver.resolve("team", CATALOG)
        assert resolution.outcome is Outcome.AMBIGUOUS
        assert resolution.entry is None
        names = [e.name for e in resolution.candidates]
        assert "Microsoft Teams" in names and "Steam" in names

    def test_a_semantic_phrase_the_scorer_cant_reach_does_not_resolve(self):
        # Nothing in the catalog is CALLED a music player, and no similarity score can
        # know that Spotify is one. Resolving anyway would be a guess.
        resolution = app_resolver.resolve("my music player", CATALOG)
        assert resolution.outcome is not Outcome.RESOLVED
        assert resolution.entry is None
        # The escalation shortlist must still contain the right answer, or the model
        # has no way to find it either.
        assert "Spotify" in [e.name for e in resolution.candidates]

    def test_a_descriptive_phrase_the_scorer_CAN_reach_resolves_without_the_model(self):
        # "code editor" overlaps "Visual Studio Code" textually enough to clear the
        # confidence rule on its own — no model call needed. Pinned so a future scorer
        # change that quietly pushes this onto the slow path is visible.
        resolution = app_resolver.resolve("my code editor", CATALOG)
        assert resolution.outcome is Outcome.RESOLVED
        assert resolution.entry.name == "Visual Studio Code"

    def test_empty_catalog_resolves_nothing(self):
        assert app_resolver.resolve("chrome", ()).outcome is Outcome.NONE

    def test_empty_name_resolves_nothing(self):
        assert app_resolver.resolve("   ", CATALOG).outcome is Outcome.NONE


class TestClarifyingQuestion:
    def test_names_the_real_alternatives(self):
        resolution = app_resolver.resolve("team", CATALOG)
        question = app_resolver.clarifying_question("team", resolution)
        assert "Microsoft Teams" in question
        assert "Steam" in question

    def test_nothing_matched_says_so_instead_of_listing_noise(self):
        # A NONE resolution still carries candidates (for the LLM), but reading them
        # back to the user would be a fake question — nothing actually matched.
        resolution = app_resolver.resolve("xyzzy plugh", CATALOG)
        question = app_resolver.clarifying_question("xyzzy plugh", resolution)
        assert "xyzzy plugh" in question
        assert "Spotify" not in question


class TestFindByName:
    def test_case_insensitive(self):
        assert app_resolver.find_by_name(CATALOG, "microsoft teams").name == "Microsoft Teams"

    def test_unknown_returns_none(self):
        assert app_resolver.find_by_name(CATALOG, "Nothing") is None


# ---------------------------------------------------------------------------
# tools/apps.py — the ladder including the LLM escalation and the launch itself
# ---------------------------------------------------------------------------


@pytest.fixture
def catalog_controller(controller):
    controller.apps = CATALOG
    return controller


class TestOpenAppLadder:
    async def test_clear_match_launches_the_resolved_target(self, catalog_controller):
        loop = asyncio.get_running_loop()
        result = await apps_tool.open_app(loop, catalog_controller, {"name": "whatsapp"})
        assert result.success is True
        assert catalog_controller.launched_targets == ["aumid:whatsapp"]
        assert "WhatsApp" in result.message

    async def test_a_whisper_mangling_still_launches_the_right_app(self, catalog_controller):
        loop = asyncio.get_running_loop()
        result = await apps_tool.open_app(loop, catalog_controller, {"name": "whazzap"})
        assert result.success is True
        assert catalog_controller.launched_targets == ["aumid:whatsapp"]

    async def test_teams_does_not_launch_steam(self, catalog_controller):
        loop = asyncio.get_running_loop()
        result = await apps_tool.open_app(loop, catalog_controller, {"name": "teams"})
        assert result.success is True
        assert catalog_controller.launched_targets == ["aumid:teams"]

    async def test_ambiguous_name_asks_instead_of_launching(self, catalog_controller):
        loop = asyncio.get_running_loop()
        result = await apps_tool.open_app(loop, catalog_controller, {"name": "team"})
        assert result.success is False
        assert catalog_controller.launched_targets == [], "guessed instead of asking"
        assert "Microsoft Teams" in result.message and "Steam" in result.message

    async def test_llm_escalation_resolves_a_semantic_name(self, catalog_controller):
        loop = asyncio.get_running_loop()
        chooser = FakeOllamaChooser(answer="Spotify")
        result = await apps_tool.open_app(
            loop, catalog_controller, {"name": "my music player"},
            ollama=chooser, model="fake-fast",
        )
        assert result.success is True
        assert catalog_controller.launched_targets == ["C:/spotify.exe"]
        # The model must have been shown the real option it picked.
        assert "Spotify" in chooser.calls[0][1]

    async def test_the_cheap_layers_resolve_without_calling_the_model(self, catalog_controller):
        # Latency matters: a local model call is seconds, the fuzzy layer is
        # microseconds. Anything the confidence rule can settle must never reach it.
        loop = asyncio.get_running_loop()
        chooser = FakeOllamaChooser(answer="Steam")
        await apps_tool.open_app(
            loop, catalog_controller, {"name": "whatsapp"},
            ollama=chooser, model="fake-fast",
        )
        assert chooser.calls == []

    async def test_llm_declining_produces_a_question_not_a_guess(self, catalog_controller):
        loop = asyncio.get_running_loop()
        chooser = FakeOllamaChooser(answer=None)
        result = await apps_tool.open_app(
            loop, catalog_controller, {"name": "team"},
            ollama=chooser, model="fake-fast",
        )
        assert result.success is False
        assert catalog_controller.launched_targets == []
        assert "Steam" in result.message

    async def test_an_llm_answer_outside_the_catalog_is_refused(self, catalog_controller):
        loop = asyncio.get_running_loop()
        chooser = FakeOllamaChooser(answer="Some App That Vanished")
        result = await apps_tool.open_app(
            loop, catalog_controller, {"name": "team"},
            ollama=chooser, model="fake-fast",
        )
        assert result.success is False
        assert catalog_controller.launched_targets == []

    async def test_unknown_name_falls_back_to_the_controllers_own_aliases(self, controller):
        # An empty catalog is how a controller without app enumeration behaves; the
        # OS's own curated aliases ("settings", "my pc") live behind launch_app and
        # must still be reachable.
        loop = asyncio.get_running_loop()
        result = await apps_tool.open_app(loop, controller, {"name": "settings"})
        assert result.success is True
        assert controller.launched_apps == ["settings"]

    async def test_launch_failure_is_reported_honestly(self, catalog_controller):
        loop = asyncio.get_running_loop()
        catalog_controller.launch_target_result = False
        result = await apps_tool.open_app(loop, catalog_controller, {"name": "whatsapp"})
        assert result.success is False
        assert "couldn't start" in result.message.lower()


class TestNamedVersusDescribed:
    """The gate on the model's freedom. Live testing found llama3.2:3b answering
    "open steam" — on a machine with no Steam installed — with "Avast Secure Browser".
    Similarity scores cannot catch that ("music player" scores 33 against Spotify, a
    GOOD answer; "steam" scores 54 against Avast, a bad one) — the grammar of the
    request can."""

    @pytest.mark.parametrize(
        "spoken", ["my music player", "code editor", "web browser", "a photo editor",
                   "my chat app", "some spreadsheet program"]
    )
    def test_descriptions_are_recognized(self, spoken):
        assert app_resolver.is_description(spoken) is True

    @pytest.mark.parametrize(
        "spoken", ["steam", "teams", "whatsapp", "spotify", "visual studio code", "floobydust"]
    )
    def test_names_are_recognized(self, spoken):
        assert app_resolver.is_description(spoken) is False

    def test_a_description_lets_the_model_reach_semantically(self):
        assert app_resolver.pick_is_plausible("my music player", AppEntry("Spotify", "t")) is True

    def test_a_named_app_rejects_an_unrelated_pick(self):
        # The exact live failure.
        assert app_resolver.pick_is_plausible(
            "steam", AppEntry("Avast Secure Browser", "t")
        ) is False

    def test_a_named_app_accepts_a_related_pick(self):
        assert app_resolver.pick_is_plausible(
            "team", AppEntry("Microsoft Teams", "t")
        ) is True


class TestOpenAppNamedGuard:
    async def test_an_unrelated_llm_pick_is_not_launched(self, catalog_controller):
        loop = asyncio.get_running_loop()
        chooser = FakeOllamaChooser(answer="Google Chrome")
        result = await apps_tool.open_app(
            loop, catalog_controller, {"name": "floobydust"},
            ollama=chooser, model="fake-fast",
        )
        assert result.success is False
        assert catalog_controller.launched_targets == []
        # The suggestion is offered as a question, not acted on.
        assert "Google Chrome" in result.message
        assert result.data["suggestion"] == "Google Chrome"

    async def test_a_description_still_launches_the_llms_pick(self, catalog_controller):
        loop = asyncio.get_running_loop()
        chooser = FakeOllamaChooser(answer="Spotify")
        result = await apps_tool.open_app(
            loop, catalog_controller, {"name": "my music player"},
            ollama=chooser, model="fake-fast",
        )
        assert result.success is True
        assert catalog_controller.launched_targets == ["C:/spotify.exe"]

    async def test_a_weak_candidate_field_is_not_read_back_as_a_question(
        self, catalog_controller
    ):
        # "did you mean System Configuration, System Information, or Microsoft Teams?"
        # for "open steam" is noise dressed as a question — the true answer is that the
        # app isn't installed.
        result = await apps_tool.open_app(
            asyncio.get_running_loop(), catalog_controller, {"name": "xyzzy plugh"}
        )
        assert result.success is False
        assert "xyzzy plugh" in result.message
        assert "did you mean" not in result.message.lower()
