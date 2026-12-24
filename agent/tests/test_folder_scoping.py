"""Regression tests for the folder-scoping bug found in real-device logs.

    "Tag the latest file in my downloads as today's assignment"
        -> tagged a file on the DESKTOP, at score 85.5

Two separate defects produced one wrong answer, and both are covered here:

1. **The stated folder never reached the resolver.** `engine/commands.py`'s tag handler
   passed `folder=None` unconditionally, so "the latest file in my downloads" was scored
   as a NAME across every default folder. A Desktop shortcut called "Downloads" then
   scored 85.5 — not a scoring bug at all, but a search that was never scoped.

2. **"the latest file" is not a name.** No file is called that, so the best any matcher
   can do is find whichever filename accidentally shares the most letters with the words
   "latest" and "file" — a confident wrong answer by construction.

The fixture reproduces the exact conditions rather than an abstraction of them: a
Desktop containing a "Downloads" shortcut (the thing that scored 85.5) alongside a
Downloads folder with a genuinely newest file.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from remote_agent.engine import file_resolver
from remote_agent.engine.commands import CommandRouter
from remote_agent.engine.file_resolver import Outcome
from remote_agent.engine.session import SessionContext
from remote_agent.tools.browser import BrowserTool


@pytest.fixture
def machine(tmp_path, controller):
    """Downloads + a Desktop holding the decoy that won last time."""
    downloads = tmp_path / "Downloads"
    desktop = tmp_path / "Desktop"
    documents = tmp_path / "Documents"
    for folder in (downloads, desktop, documents):
        folder.mkdir()

    # Oldest first, so mtimes are unambiguous and "the latest" has one answer.
    for index, name in enumerate(
        ("old notes.txt", "lecture slides.pptx", "assignment brief.pdf")
    ):
        path = downloads / name
        path.write_text("x", encoding="utf-8")
        os.utime(path, (time.time() - 10_000 + index * 100,) * 2)

    newest = downloads / "SE_assignment_3_final.pdf"
    newest.write_text("x", encoding="utf-8")
    os.utime(newest, (time.time(),) * 2)

    # The decoy: a Desktop shortcut named after the folder the user mentioned. This is
    # what scored 85.5 against "the latest file in my downloads" — the word "downloads"
    # is in the query, and a short candidate that the query contains scores extremely
    # well on a partial match.
    decoy = desktop / "Downloads.lnk"
    decoy.write_text("x", encoding="utf-8")
    os.utime(decoy, (time.time() + 1000,) * 2)  # NEWER than anything in Downloads

    controller.known_folders = {
        "downloads": str(downloads), "download": str(downloads),
        "desktop": str(desktop), "documents": str(documents),
    }
    return {"downloads": downloads, "desktop": desktop, "newest": newest, "decoy": decoy}


@pytest.fixture
def router(controller, store):
    return CommandRouter(
        controller=controller,
        browser=BrowserTool(),
        store=store,
        session_context=SessionContext(),
        loop=asyncio.get_event_loop(),
    )


class TestTheExactCommand:
    """The utterance from the log, end to end through the router."""

    async def test_tags_the_newest_file_in_downloads_not_the_desktop(
        self, router, store, machine
    ):
        handled = await router.try_handle(
            "Tag the latest file in my downloads as today's assignment"
        )

        assert handled is not None
        assert handled.action == "tag_set"
        assert handled.success, handled.message

        row = await store.get_tag("today's assignment")
        assert row is not None, "the tag was never written"
        tagged = row["path"]
        assert tagged == str(machine["newest"]), (
            f"tagged {tagged!r}; expected the newest file in Downloads"
        )
        assert str(machine["desktop"]) not in tagged, (
            "the folder constraint was ignored — a Desktop file was tagged again"
        )

    async def test_the_spoken_confirmation_names_the_right_file(self, router, machine):
        handled = await router.try_handle(
            "Tag the latest file in my downloads as today's assignment"
        )
        assert "SE_assignment_3_final.pdf" in handled.message
        assert "Downloads.lnk" not in handled.message


class TestFolderConstrainsBeforeMatching:
    """A named folder is a filter, not a hint to weigh against similarity."""

    def test_a_named_folder_excludes_better_scoring_files_elsewhere(
        self, controller, machine
    ):
        # The decoy outscores everything in Downloads for this query and is newer than
        # all of it. Scoping is what keeps it out of the running entirely.
        resolution = file_resolver.resolve(
            controller, "the latest file", "downloads"
        )
        assert resolution.outcome is Outcome.RESOLVED
        assert resolution.path == machine["newest"]
        assert resolution.searched == (str(machine["downloads"]),)

    def test_an_unknown_folder_refuses_rather_than_searching_elsewhere(
        self, controller, machine
    ):
        resolution = file_resolver.resolve(controller, "assignment", "briefcase")
        assert resolution.outcome is Outcome.NONE
        assert "briefcase" in resolution.detail

    def test_nothing_matching_in_the_named_folder_says_so_by_name(
        self, controller, machine
    ):
        resolution = file_resolver.resolve(
            controller, "quarterly revenue spreadsheet", "downloads"
        )
        assert resolution.outcome is Outcome.NONE
        question = file_resolver.clarifying_question(
            "quarterly revenue spreadsheet", resolution
        )
        assert "Downloads" in question


class TestSelectors:
    """"the latest file" is answered from the ordering, never scored."""

    @pytest.mark.parametrize(
        "phrase",
        [
            "the latest file", "latest file", "the newest file", "the most recent file",
            "the newest download", "the last file", "the most recent one",
        ],
    )
    def test_recognized_selectors(self, phrase):
        assert file_resolver.selector_extensions(phrase) == ()

    @pytest.mark.parametrize(
        "phrase", ["assignment 2", "the software engineering brief", "latest_report.pdf"]
    )
    def test_ordinary_names_are_not_selectors(self, phrase):
        assert file_resolver.selector_extensions(phrase) is None

    def test_a_type_word_filters_by_extension(self, controller, machine):
        resolution = file_resolver.resolve(controller, "the newest pdf", "downloads")
        assert resolution.outcome is Outcome.RESOLVED
        assert resolution.path.suffix == ".pdf"

    def test_a_selector_with_no_matching_type_says_so(self, controller, machine):
        resolution = file_resolver.resolve(controller, "the latest spreadsheet", "downloads")
        assert resolution.outcome is Outcome.NONE
        assert "Downloads" in resolution.detail

    def test_selector_without_a_folder_still_searches_only_the_defaults(
        self, controller, machine
    ):
        # No folder named: the defaults apply, and the decoy legitimately wins because
        # it IS the newest file across them. The point being asserted is that the search
        # is bounded, not that the decoy is always wrong.
        resolution = file_resolver.resolve(controller, "the latest file", None)
        assert resolution.outcome is Outcome.RESOLVED
        assert set(resolution.searched) <= {
            str(machine["downloads"]), str(machine["desktop"]),
            str(machine["desktop"].parent / "Documents"),
        }


class TestTaggingByPartialNameStillWorks:
    """The fix must not have narrowed ordinary tagging."""

    async def test_partial_name_with_a_folder(self, router, store, machine):
        handled = await router.try_handle(
            "tag the lecture slides in downloads as monday lecture"
        )
        assert handled.success, handled.message
        row = await store.get_tag("monday lecture")
        assert row["path"].endswith("lecture slides.pptx")

    async def test_partial_name_without_a_folder(self, router, store, machine):
        handled = await router.try_handle("tag assignment brief as the brief")
        assert handled.success, handled.message
        row = await store.get_tag("the brief")
        assert row["path"].endswith("assignment brief.pdf")

    async def test_an_ambiguous_name_still_asks(self, router, store, tmp_path, controller):
        folder = tmp_path / "Downloads2"
        folder.mkdir()
        for name in ("assignment 1.pdf", "assignment 2.pdf", "assignment 3.pdf"):
            (folder / name).write_text("x", encoding="utf-8")
        controller.known_folders = {"downloads": str(folder)}

        handled = await router.try_handle("tag the assignment in downloads as homework")
        assert not handled.success
        assert "assignment" in handled.message.lower()
        assert await store.get_tag("homework") is None
