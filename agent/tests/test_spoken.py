"""Tests for engine/spoken.py — turning spoken punctuation back into a real filename.

Anchored on the exact real-device failure: a PDF filename read aloud, arriving as a
15-word sentence and reaching ShellExecuteEx verbatim.
"""

from __future__ import annotations

import pytest

from remote_agent.engine.spoken import looks_like_filename, normalize_spoken_filename


class TestTheRealDeviceCase:
    def test_the_exact_failing_utterance(self):
        spoken = (
            "yum underscore brands underscore ESG underscore sources underscore "
            "validated dot PDF in downloads"
        )
        assert normalize_spoken_filename(spoken) == (
            "yum_brands_ESG_sources_validated.pdf in downloads"
        )

    def test_case_is_preserved_in_the_name_but_not_the_extension(self):
        # Filenames carry case ("ESG" must not become "esg"); extensions are
        # conventionally lowercase and matched case-insensitively anyway.
        assert normalize_spoken_filename("ESG dot PDF") == "ESG.pdf"


class TestSpokenPunctuation:
    @pytest.mark.parametrize(
        "spoken,expected",
        [
            ("report underscore final", "report_final"),
            ("report under score final", "report_final"),
            ("report dash final", "report-final"),
            ("report hyphen final", "report-final"),
            ("notes dot txt", "notes.txt"),
            ("archive dot 7z", "archive.7z"),
            ("readme dot md", "readme.md"),
            ("a plus b", "a+b"),
            ("q1 percent growth", "q1%growth"),
        ],
    )
    def test_conversions(self, spoken, expected):
        assert normalize_spoken_filename(spoken) == expected

    def test_multiple_underscores_chain(self):
        assert normalize_spoken_filename("a underscore b underscore c") == "a_b_c"

    def test_trailing_sentence_punctuation_survives_on_the_extension(self):
        assert normalize_spoken_filename("notes dot txt.") == "notes.txt."


class TestDotIsOnlyPunctuationBeforeAnExtension:
    @pytest.mark.parametrize(
        "text",
        [
            "dot the i and cross the t",
            "connect the dots",
            "dot to dot",
        ],
    )
    def test_ordinary_prose_is_left_alone(self, text):
        assert normalize_spoken_filename(text) == text

    def test_dot_followed_by_a_long_word_is_not_an_extension(self):
        assert normalize_spoken_filename("dot everything") == "dot everything"


class TestPassThrough:
    @pytest.mark.parametrize("text", ["open chrome", "scroll down", "volume up", ""])
    def test_commands_without_spoken_punctuation_are_unchanged(self, text):
        assert normalize_spoken_filename(text) == text.strip()

    def test_an_already_written_filename_is_unchanged(self):
        assert normalize_spoken_filename("yum_brands.pdf") == "yum_brands.pdf"


class TestLooksLikeFilename:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("yum_brands_ESG.pdf", True),
            ("notes.txt", True),
            ("my report.docx in downloads", True),
            ("open chrome", False),
            ("the software engineering assignment 2 PDF", False),
            ("scroll down", False),
        ],
    )
    def test_detection(self, text, expected):
        assert looks_like_filename(text) is expected
