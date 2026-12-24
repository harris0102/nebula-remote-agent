"""Tests for engine/matching.py's confidence rule and engine/phonetics.py.

The confidence rule is the safety-critical part of app and file resolution: it decides
when a fuzzy score is good enough to ACT on. These tests pin the exact cases the rule was
designed around — above all Teams vs Steam, where a plain top-1 matcher launches the
wrong application on a 10-point margin.
"""

from __future__ import annotations

import pytest

from remote_agent.engine.matching import (
    FLOOR_SCORE,
    MODERATE_MARGIN,
    MODERATE_SCORE,
    STRONG_MARGIN,
    STRONG_SCORE,
    Confidence,
    best_match,
    score,
    top_candidates,
)
from remote_agent.engine.phonetics import metaphone, phonetic_key

INSTALLED = [
    "Microsoft Teams", "Steam", "WhatsApp", "Visual Studio Code", "Google Chrome",
    "Microsoft Edge", "Spotify", "Discord", "Telegram", "Notepad", "Calculator",
]
CATALOG = [(name, name) for name in INSTALLED]


class TestPhonetics:
    @pytest.mark.parametrize(
        "word,key",
        [
            ("nebula", "NBL"),
            ("whatsapp", "WTSP"),
            ("whazzap", "WSP"),
            ("teams", "TMS"),
            ("steam", "STM"),
            ("phone", "FN"),
            ("knight", "NT"),
            ("chrome", "XRM"),
        ],
    )
    def test_known_keys(self, word, key):
        assert metaphone(word) == key

    def test_sound_alikes_share_a_key(self):
        assert metaphone("neblua") == metaphone("nebula")

    def test_phrase_keys_are_per_word(self):
        assert phonetic_key("microsoft teams") == "MKRSFT TMS"

    def test_no_letters_yields_empty(self):
        assert metaphone("123") == ""
        assert phonetic_key("  ") == ""

    def test_is_deterministic(self):
        assert metaphone("spotify") == metaphone("spotify")


class TestScore:
    def test_identical_is_100(self):
        assert score("chrome", "chrome") == 100.0

    def test_case_and_space_insensitive(self):
        assert score("  ChRoMe ", "chrome") == 100.0

    def test_punctuation_insensitive_via_compact_channel(self):
        # "what's app" is textually quite different from "WhatsApp"; compacting both
        # makes them identical, which is what the compact channel is for.
        assert score("what's app", "WhatsApp") >= 95.0

    def test_phonetic_channel_rescues_a_whisper_mangling(self):
        # Purely textually, "whazzap" vs "whatsapp" scores in the 60s. The phonetic
        # channel lifts it — that lift is the whole reason the channel exists.
        assert score("whazzap", "WhatsApp") > 70.0

    def test_unrelated_words_score_low(self):
        assert score("chrome", "Calculator") < FLOOR_SCORE

    def test_empty_inputs_score_zero(self):
        assert score("", "chrome") == 0.0
        assert score("chrome", "") == 0.0


class TestConfidenceRuleTeamsVsSteam:
    """The named failure mode: 'guessing Steam when the user said Teams'."""

    def test_teams_resolves_to_microsoft_teams_not_steam(self):
        result = best_match("teams", CATALOG)
        assert result.confidence is Confidence.RESOLVED
        assert result.best.item == "Microsoft Teams"

    def test_steam_resolves_to_steam_exactly(self):
        result = best_match("steam", CATALOG)
        assert result.confidence is Confidence.RESOLVED
        assert result.best.item == "Steam"

    def test_an_ambiguous_shortening_refuses_to_guess(self):
        # "team" scores ~90 against Microsoft Teams and ~89 against Steam. Strong, but
        # a 1-point margin is not clearance — this MUST escalate, not pick.
        result = best_match("team", CATALOG)
        assert result.confidence is Confidence.AMBIGUOUS
        assert result.best is not None
        labels = [c.label for c in result.candidates]
        assert "Microsoft Teams" in labels and "Steam" in labels

    def test_exact_match_wins_regardless_of_a_close_neighbour(self):
        # Saying precisely what something is called removes all ambiguity, even with a
        # near-identical name sitting next to it in the catalog.
        result = best_match("Steam", [("a", "Steam"), ("b", "Steams"), ("c", "Steam ")])
        assert result.confidence is Confidence.RESOLVED
        assert result.best.item == "a"


class TestConfidenceRuleOutcomes:
    def test_strong_score_with_clear_margin_resolves(self):
        result = best_match("chrome", CATALOG)
        assert result.confidence is Confidence.RESOLVED
        assert result.best.item == "Google Chrome"

    def test_moderate_score_with_no_competition_resolves(self):
        # "whazzap" scores well below STRONG_SCORE, but nothing else is remotely close,
        # so there is no ambiguity to protect against.
        result = best_match("whazzap", CATALOG)
        assert result.confidence is Confidence.RESOLVED
        assert result.best.item == "WhatsApp"
        assert result.best.score < STRONG_SCORE
        assert result.best.score >= MODERATE_SCORE

    def test_semantic_phrase_is_ambiguous_not_a_guess(self):
        # No app is CALLED "my code editor" — no score can find it, and inventing one
        # would be a guess. This is the case that must reach the LLM.
        result = best_match("my code editor", CATALOG)
        assert result.confidence is not Confidence.RESOLVED

    def test_nothing_plausible_returns_none(self):
        result = best_match("xyzzy plugh frobozz", CATALOG)
        assert result.confidence is Confidence.NONE
        assert result.best is None
        assert result.candidates == ()

    def test_empty_query_returns_none(self):
        assert best_match("   ", CATALOG).confidence is Confidence.NONE

    def test_empty_catalog_returns_none(self):
        assert best_match("chrome", []).confidence is Confidence.NONE

    def test_single_candidate_still_needs_to_clear_a_threshold(self):
        # With only one option there is no runner-up, so the margin is maximal — but a
        # genuinely poor match must still not resolve.
        assert best_match("chrome", [("x", "Calculator")]).confidence is Confidence.NONE

    def test_candidates_are_ordered_best_first(self):
        result = best_match("team", CATALOG)
        scores = [c.score for c in result.candidates]
        assert scores == sorted(scores, reverse=True)


class TestThresholdsAreCoherent:
    """Guards against a future retune quietly reopening the gap these numbers close."""

    def test_strong_is_above_moderate_is_above_floor(self):
        assert STRONG_SCORE > MODERATE_SCORE > FLOOR_SCORE

    def test_moderate_demands_a_bigger_margin_than_strong(self):
        # A weaker match must be more clearly unopposed to be acted on, not less.
        assert MODERATE_MARGIN > STRONG_MARGIN

    def test_teams_margin_is_actually_inside_the_strong_rule(self):
        # If a retune pushed STRONG_MARGIN past this gap, "open teams" would silently
        # start asking instead of working. Documented here so that's a deliberate choice.
        teams = score("teams", "Microsoft Teams")
        steam = score("teams", "Steam")
        assert teams - steam >= STRONG_MARGIN
        assert teams >= STRONG_SCORE


class TestTopCandidates:
    def test_returns_weak_matches_the_floor_would_discard(self):
        # The escalation path needs real options even when nothing scores well.
        candidates = top_candidates("my code editor", CATALOG, limit=5)
        assert len(candidates) == 5
        assert "Visual Studio Code" in [c.label for c in candidates]

    def test_respects_the_limit(self):
        assert len(top_candidates("chrome", CATALOG, limit=3)) == 3

    def test_empty_inputs(self):
        assert top_candidates("", CATALOG) == ()
        assert top_candidates("chrome", []) == ()
