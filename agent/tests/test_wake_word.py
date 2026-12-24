"""Tests for engine/wake_word.py — stripping the leading "Nebula" address.

Covers the Phase 3 spec's near-miss spellings AND the FIX 6 widening: real-device logs
showed `wake_word_found=False` on every single command, because what Whisper actually
produced ("Hakuri", "curie", "Thirann Hakuri", "have security") is nowhere near "Nebula"
as a string. The tests below pin both halves of the fix — the observed manglings now
match, and the command vocabulary still doesn't, with a measured margin between them.
"""

from __future__ import annotations

import pytest

from remote_agent.engine.wake_word import (
    _COMMAND_WORDS,
    _SIMILARITY_THRESHOLD,
    _similarity,
    strip_wake_word,
)


class TestExactAndKnownMishears:
    def test_exact_nebula(self):
        text, found = strip_wake_word("Nebula, open Chrome")
        assert found is True
        assert text == "open Chrome"

    def test_lowercase_nebula(self):
        text, found = strip_wake_word("nebula open chrome")
        assert found is True
        assert text == "open chrome"

    def test_nebular_mishearing(self):
        text, found = strip_wake_word("Nebular pause")
        assert found is True
        assert text == "pause"

    def test_neblua_mishearing(self):
        text, found = strip_wake_word("Neblua scroll down")
        assert found is True
        assert text == "scroll down"

    def test_trailing_comma_after_wake_word(self):
        text, found = strip_wake_word("Nebula, minimize this")
        assert found is True
        assert text == "minimize this"


class TestObservedRealDeviceManglings:
    """FIX 6: every one of these was logged as wake_word_found=False."""

    @pytest.mark.parametrize(
        "transcript,remainder",
        [
            ("Hakuri, scroll down", "scroll down"),
            ("curie open chrome", "open chrome"),
            ("Thirann Hakuri scroll down", "scroll down"),
            ("have security volume up", "volume up"),
            ("Hakuri. Open Crow.", "Open Crow."),
        ],
    )
    def test_mangling_is_stripped(self, transcript, remainder):
        text, found = strip_wake_word(transcript)
        assert found is True
        assert text == remainder

    def test_a_two_word_mangling_consumes_both_words(self):
        # "thirann" alone must not match and leave "hakuri" in front of the command.
        text, _ = strip_wake_word("Thirann Hakuri open chrome")
        assert text == "open chrome"


class TestPhoneticMatching:
    @pytest.mark.parametrize(
        "variant", ["nebulaa", "nebulla", "nebiula", "nebulah", "nebla"]
    )
    def test_sound_alike_variants_match(self, variant):
        _text, found = strip_wake_word(f"{variant} pause")
        assert found is True


class TestNeverEatsACommand:
    """A false positive silently deletes the user's verb; a false negative costs
    nothing. Everything here must come back untouched."""

    @pytest.mark.parametrize(
        "transcript",
        [
            "open Chrome",
            "scroll down",
            "volume up",
            "pause",
            "play",
            "next",
            "back",
            "close this",
            "search for burpsuite and open the first url",
            "tag this as tonight's assignment",
            "the downloads folder",
            "what is the weather like today",
        ],
    )
    def test_command_is_unchanged(self, transcript):
        text, found = strip_wake_word(transcript)
        assert found is False
        assert text == transcript

    def test_every_command_word_is_hard_guarded(self):
        # Belt-and-braces beyond the threshold: no command word may ever be stripped,
        # whatever it scores.
        for word in _COMMAND_WORDS:
            _text, found = strip_wake_word(f"{word} something")
            assert found is False, f"{word!r} was stripped as a wake word"


class TestThresholdSeparation:
    """The numbers the threshold sits between — asserted so a future retune can't
    silently close the gap the docstring claims exists."""

    def test_real_variants_score_well_above_the_threshold(self):
        for variant in ("nebular", "neblua", "nebeula", "nebulah", "nabula"):
            assert _similarity(variant) >= 85.0

    def test_every_command_word_scores_well_below_the_threshold(self):
        worst = max(_similarity(word) for word in _COMMAND_WORDS)
        assert worst < _SIMILARITY_THRESHOLD - 25, (
            f"command vocabulary reaches {worst:.1f}, too close to the "
            f"{_SIMILARITY_THRESHOLD} threshold"
        )


class TestNoWakeWord:
    def test_command_without_wake_word_is_unchanged(self):
        text, found = strip_wake_word("open Chrome")
        assert found is False
        assert text == "open Chrome"

    def test_empty_transcript(self):
        text, found = strip_wake_word("")
        assert found is False
        assert text == ""

    def test_whitespace_only_transcript(self):
        text, found = strip_wake_word("   ")
        assert found is False
        assert text == ""


class TestNeverGates:
    def test_returns_command_regardless_of_wake_word_presence(self):
        with_wake, _ = strip_wake_word("Nebula pause")
        without_wake, _ = strip_wake_word("pause")
        assert with_wake == without_wake == "pause"

    def test_the_name_alone_is_not_stripped_to_nothing(self):
        # Addressing the assistant with no command must not look like silence.
        text, found = strip_wake_word("Nebula")
        assert found is True
        assert text == "Nebula"
