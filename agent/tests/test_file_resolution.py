"""Tests for engine/file_resolver.py and fs_open's partial-name matching (Feature A).

Same confidence rule as app resolution, and the same priority: a clear winner opens, a
close call asks. Opening the wrong document is silent and easy to miss, so the
"assignment 1 vs assignment 2" case gets its own test.
"""

from __future__ import annotations

import asyncio

import pytest

from remote_agent.engine import file_resolver
from remote_agent.engine.file_resolver import Outcome
from remote_agent.tools import filesystem as fs_tool


@pytest.fixture
def downloads(tmp_path, controller):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    for name in (
        "yum_brands_ESG_sources_validated.pdf",
        "Software Engineering Assignment 2.pdf",
        "invoice-2026-03.pdf",
        "holiday photo.jpg",
        "meeting notes.txt",
    ):
        (folder / name).write_text("x", encoding="utf-8")
    controller.known_folders = {"downloads": str(folder), "download": str(folder)}
    return folder


@pytest.fixture
def ambiguous_downloads(tmp_path, controller):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    for name in ("assignment 1.pdf", "assignment 2.pdf", "assignment 3.pdf"):
        (folder / name).write_text("x", encoding="utf-8")
    controller.known_folders = {"downloads": str(folder)}
    return folder


class TestResolveClearWinner:
    def test_exact_filename(self, controller, downloads):
        resolution = file_resolver.resolve(controller, "meeting notes.txt", "downloads")
        assert resolution.outcome is Outcome.RESOLVED
        assert resolution.path.name == "meeting notes.txt"

    def test_the_spoken_pdf_case(self, controller, downloads):
        resolution = file_resolver.resolve(
            controller, "yum_brands_esg_sources_validated.pdf", "downloads"
        )
        assert resolution.outcome is Outcome.RESOLVED
        assert resolution.path.name == "yum_brands_ESG_sources_validated.pdf"

    def test_partial_name_finds_the_file(self, controller, downloads):
        resolution = file_resolver.resolve(
            controller, "software engineering assignment 2", "downloads"
        )
        assert resolution.outcome is Outcome.RESOLVED
        assert resolution.path.name == "Software Engineering Assignment 2.pdf"

    def test_matching_is_case_insensitive(self, controller, downloads):
        resolution = file_resolver.resolve(controller, "MEETING NOTES.TXT", "downloads")
        assert resolution.outcome is Outcome.RESOLVED

    def test_stem_only_matches_even_though_the_type_was_said_separately(
        self, controller, downloads
    ):
        # "the assignment 2 PDF" names the stem and the type as separate words, so
        # scoring must consider the stem as well as the full filename.
        resolution = file_resolver.resolve(controller, "assignment 2 pdf", "downloads")
        assert resolution.outcome is Outcome.RESOLVED
        assert "Assignment 2" in resolution.path.name


class TestResolveRefusesToGuess:
    def test_near_identical_siblings_are_ambiguous(self, controller, ambiguous_downloads):
        # The dangerous case: three files a syllable apart. Opening one silently is
        # exactly the failure this rule exists to prevent.
        resolution = file_resolver.resolve(controller, "assignment", "downloads")
        assert resolution.outcome is Outcome.AMBIGUOUS
        assert resolution.path is None
        assert len(resolution.candidates) >= 2

    def test_an_unambiguous_sibling_still_resolves(self, controller, ambiguous_downloads):
        # Damping must not become refusal: naming which one you mean must still work.
        resolution = file_resolver.resolve(controller, "assignment 2", "downloads")
        assert resolution.outcome is Outcome.RESOLVED
        assert resolution.path.name == "assignment 2.pdf"

    def test_nothing_matching_returns_none(self, controller, downloads):
        resolution = file_resolver.resolve(controller, "quarterly tax return", "downloads")
        assert resolution.outcome is Outcome.NONE
        assert resolution.path is None

    def test_an_unknown_folder_does_not_silently_search_elsewhere(self, controller, downloads):
        # If the user named a place, answering from a different place is answering a
        # different question.
        resolution = file_resolver.resolve(controller, "meeting notes", "nowhere")
        assert resolution.outcome is Outcome.NONE

    def test_empty_name(self, controller, downloads):
        assert file_resolver.resolve(controller, "  ", "downloads").outcome is Outcome.NONE

    def test_empty_folder_reports_no_files(self, controller, tmp_path):
        empty = tmp_path / "Empty"
        empty.mkdir()
        controller.known_folders = {"downloads": str(empty)}
        resolution = file_resolver.resolve(controller, "anything", "downloads")
        assert resolution.outcome is Outcome.NONE


class TestDefaultSearchFolders:
    def test_searches_the_standard_folders_when_none_is_named(self, controller, tmp_path):
        desktop = tmp_path / "Desktop"
        desktop.mkdir()
        (desktop / "budget review.xlsx").write_text("x", encoding="utf-8")
        controller.known_folders = {"desktop": str(desktop)}
        resolution = file_resolver.resolve(controller, "budget review", None)
        assert resolution.outcome is Outcome.RESOLVED
        assert resolution.path.name == "budget review.xlsx"

    def test_directories_are_not_offered_as_files(self, controller, tmp_path):
        folder = tmp_path / "Downloads"
        folder.mkdir()
        (folder / "my report").mkdir()  # a DIRECTORY named like the query
        controller.known_folders = {"downloads": str(folder)}
        resolution = file_resolver.resolve(controller, "my report", "downloads")
        assert resolution.outcome is Outcome.NONE


class TestClarifyingQuestion:
    def test_lists_the_real_candidates(self, controller, ambiguous_downloads):
        resolution = file_resolver.resolve(controller, "assignment", "downloads")
        question = file_resolver.clarifying_question("assignment", resolution)
        assert "assignment 1.pdf" in question
        assert "Which one" in question

    def test_no_match_says_where_it_looked(self, controller, downloads):
        resolution = file_resolver.resolve(controller, "quarterly tax return", "downloads")
        question = file_resolver.clarifying_question("quarterly tax return", resolution)
        assert "quarterly tax return" in question
        assert "Downloads" in question


class TestFsOpenIntegration:
    async def test_a_real_path_opens_directly(self, controller, downloads):
        loop = asyncio.get_running_loop()
        target = downloads / "meeting notes.txt"
        result = await fs_tool.fs_open(loop, controller, {"path": str(target)})
        assert result.success is True
        assert controller.launched_targets == [str(target)]

    async def test_a_partial_name_resolves_then_opens(self, controller, downloads):
        loop = asyncio.get_running_loop()
        result = await fs_tool.fs_open(
            loop, controller, {"path": "software engineering assignment 2"},
            folder="downloads",
        )
        assert result.success is True
        assert controller.launched_targets[0].endswith("Software Engineering Assignment 2.pdf")

    async def test_an_ambiguous_name_asks_and_opens_nothing(
        self, controller, ambiguous_downloads
    ):
        loop = asyncio.get_running_loop()
        result = await fs_tool.fs_open(
            loop, controller, {"path": "assignment"}, folder="downloads"
        )
        assert result.success is False
        assert controller.launched_targets == []
        assert result.data["ambiguous"] is True

    async def test_a_known_folder_alias_still_opens_the_folder(self, controller, downloads):
        loop = asyncio.get_running_loop()
        result = await fs_tool.fs_open(loop, controller, {"path": "downloads"})
        assert result.success is True
        assert controller.launched_targets == [str(downloads)]

    async def test_result_data_carries_the_opened_path_for_tagging(self, controller, downloads):
        # "tag this as X" needs to know what "this" was.
        loop = asyncio.get_running_loop()
        result = await fs_tool.fs_open(
            loop, controller, {"path": "meeting notes"}, folder="downloads"
        )
        assert result.success is True
        assert result.data["path"].endswith("meeting notes.txt")
