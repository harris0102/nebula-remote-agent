"""Tests for file tagging (Feature B): store/db.py's `file_tags` table and
engine/tags.py's behavior around it.

The case that gets the most attention here is the tag whose file has since moved or been
deleted — it WILL happen (Downloads gets cleaned, assignments get filed away), and the
requirement is that it says so plainly rather than failing obscurely.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from remote_agent.engine import tags as tags_module
from remote_agent.engine.tags import TagLookup


@pytest.fixture
def tagged_file(tmp_path):
    path = tmp_path / "Software Engineering Assignment 2.pdf"
    path.write_text("x", encoding="utf-8")
    return path


class TestStoreRoundTrip:
    async def test_set_then_get(self, store, tagged_file):
        await store.set_tag("tonight's assignment", str(tagged_file))
        row = await store.get_tag("tonight's assignment")
        assert row["path"] == str(tagged_file)

    async def test_lookup_is_case_and_punctuation_insensitive(self, store, tagged_file):
        # Speech has no capitalization and Whisper's is arbitrary.
        await store.set_tag("Tonight's Assignment", str(tagged_file))
        assert await store.get_tag("tonight's assignment") is not None
        assert await store.get_tag("TONIGHT'S ASSIGNMENT.") is not None

    async def test_the_users_own_wording_is_kept_for_speaking_back(self, store, tagged_file):
        await store.set_tag("Tonight's Assignment", str(tagged_file))
        row = await store.get_tag("tonight's assignment")
        assert row["display_tag"] == "Tonight's Assignment"

    async def test_retagging_replaces_rather_than_erroring(self, store, tmp_path):
        first, second = tmp_path / "a.pdf", tmp_path / "b.pdf"
        for f in (first, second):
            f.write_text("x", encoding="utf-8")
        await store.set_tag("homework", str(first))
        await store.set_tag("homework", str(second))
        row = await store.get_tag("homework")
        assert row["path"] == str(second)
        assert len(await store.list_tags()) == 1

    async def test_unknown_tag_is_none(self, store):
        assert await store.get_tag("never used this") is None

    async def test_list_is_newest_first(self, store, tmp_path):
        for name in ("a", "b", "c"):
            f = tmp_path / f"{name}.pdf"
            f.write_text("x", encoding="utf-8")
            await store.set_tag(name, str(f))
        assert [r["tag"] for r in await store.list_tags()] == ["c", "b", "a"]

    async def test_delete_reports_whether_anything_was_removed(self, store, tagged_file):
        await store.set_tag("homework", str(tagged_file))
        assert await store.delete_tag("homework") is True
        assert await store.delete_tag("homework") is False

    async def test_tags_survive_a_reconnect(self, tmp_path):
        # Tags are durable user data, not session state — see store/db.py's docstring.
        from remote_agent.store.db import Store

        db = tmp_path / "tags.sqlite"
        target = tmp_path / "x.pdf"
        target.write_text("x", encoding="utf-8")

        first = Store(str(db))
        await first.connect()
        await first.set_tag("homework", str(target))
        await first.close()

        second = Store(str(db))
        await second.connect()
        assert (await second.get_tag("homework"))["path"] == str(target)
        await second.close()


class TestResolveTag:
    async def test_found_when_the_file_exists(self, store, tagged_file):
        await store.set_tag("tonight's assignment", str(tagged_file))
        resolution = await tags_module.resolve_tag(store, "tonight's assignment")
        assert resolution.status is TagLookup.FOUND
        assert resolution.path == tagged_file

    async def test_no_tag_when_never_tagged(self, store):
        resolution = await tags_module.resolve_tag(store, "something else")
        assert resolution.status is TagLookup.NO_TAG

    async def test_missing_file_is_distinguished_from_no_tag(self, store, tagged_file):
        await store.set_tag("tonight's assignment", str(tagged_file))
        tagged_file.unlink()
        resolution = await tags_module.resolve_tag(store, "tonight's assignment")
        assert resolution.status is TagLookup.MISSING_FILE
        assert resolution.path is None
        assert resolution.stale_path.endswith("Assignment 2.pdf")

    async def test_missing_file_message_names_the_file_and_the_tag(self, store, tagged_file):
        await store.set_tag("tonight's assignment", str(tagged_file))
        tagged_file.unlink()
        resolution = await tags_module.resolve_tag(store, "tonight's assignment")
        message = tags_module.missing_file_message(resolution)
        assert "tonight's assignment" in message
        assert "Assignment 2.pdf" in message
        assert "moved or deleted" in message

    async def test_successful_resolution_records_use(self, store, tagged_file):
        await store.set_tag("homework", str(tagged_file))
        await tags_module.resolve_tag(store, "homework")
        assert (await store.get_tag("homework"))["used_at"] is not None


class TestMessages:
    async def test_set_tag_stores_an_absolute_path(self, store, tagged_file):
        message = await tags_module.set_tag(store, "homework", tagged_file)
        assert "Assignment 2.pdf" in message
        assert Path((await store.get_tag("homework"))["path"]).is_absolute()

    async def test_list_with_no_tags(self, store):
        assert "haven't tagged" in await tags_module.list_tags_message(store)

    async def test_list_names_the_files_too(self, store, tagged_file):
        await store.set_tag("tonight's assignment", str(tagged_file))
        message = await tags_module.list_tags_message(store)
        assert "tonight's assignment" in message
        assert "Assignment 2.pdf" in message

    async def test_remove_an_existing_tag(self, store, tagged_file):
        await store.set_tag("homework", str(tagged_file))
        removed, message = await tags_module.remove_tag_message(store, "homework")
        assert removed is True
        assert "Removed" in message

    async def test_removing_a_tag_that_isnt_there_says_so(self, store):
        removed, message = await tags_module.remove_tag_message(store, "homework")
        assert removed is False
        assert "don't have a tag" in message
