"""File tags — a user-assigned name for one exact file.

Fuzzy matching (engine/file_resolver.py) guesses at what a description refers to. A tag
is the opposite: the user has already told the agent exactly which file they mean, once,
and named it themselves. So tags are consulted BEFORE any fuzzy search — an exact
statement of intent should never lose to a similarity score — and resolving one involves
no matching at all, just a lookup.

    "tag this as tonight's assignment"     -> remembers the file just opened
    "tag <partial name> as tonight's ..."  -> resolves the file once, then remembers it
    "open tonight's assignment"            -> opens that exact path
    "list my tags" / "untag ..."           -> manage them

The interesting case is a tag whose file has since moved or been deleted, which will
happen — Downloads gets cleaned, assignments get submitted and filed away. Reporting that
as a generic open failure ("Couldn't open C:\\Users\\...\\a.pdf") is unhelpful and, worse,
leaves a dead tag silently in place. So a missing target is detected explicitly, named
plainly ("I have a tag for that, but the file isn't there any more"), and the stale tag
is reported rather than resolved — the user can re-tag, which is one short sentence.

Storage lives in store/db.py's `file_tags` table (durable, not per-session); this module
holds the behavior around it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ..store.db import Store

log = logging.getLogger(__name__)


class TagLookup(str, Enum):
    FOUND = "found"  # tag exists and its file is still there
    MISSING_FILE = "missing_file"  # tag exists, file has moved or been deleted
    NO_TAG = "no_tag"  # no such tag


@dataclass(frozen=True)
class TagResolution:
    status: TagLookup
    path: Path | None = None
    display_tag: str = ""
    stale_path: str = ""  # populated for MISSING_FILE, so the message can be specific

    @property
    def found(self) -> bool:
        return self.status is TagLookup.FOUND


async def resolve_tag(store: Store, tag: str) -> TagResolution:
    """Looks up `tag` and checks its target still exists.

    The existence check is what separates "you never tagged that" from "that tag points
    at a file that's gone" — two different problems with two different fixes, which the
    user can only act on if told which one they have.
    """
    row = await store.get_tag(tag)
    if row is None:
        return TagResolution(TagLookup.NO_TAG)

    path = Path(row["path"])
    try:
        exists = path.exists()
    except OSError:
        exists = False
    if not exists:
        log.info("tag %r points at a missing file: %s", tag, row["path"])
        return TagResolution(
            TagLookup.MISSING_FILE, None, row["display_tag"], stale_path=row["path"]
        )

    await store.touch_tag(tag)
    return TagResolution(TagLookup.FOUND, path, row["display_tag"])


def missing_file_message(resolution: TagResolution) -> str:
    """What to say when a tag outlives its file. Names the file so the user knows what
    happened, and says plainly that the tag is the thing to fix."""
    name = Path(resolution.stale_path).name or resolution.stale_path
    return (
        f"I have '{resolution.display_tag}' saved, but {name} isn't there any more — "
        f"it looks like it was moved or deleted. Tag it again once you know where it is."
    )


async def set_tag(store: Store, tag: str, path: Path) -> str:
    """Stores `tag` -> `path` (absolute) and returns what to say. Absolute because a
    relative path would be meaningless the moment the agent's working directory changed,
    which for a service that starts at login is essentially always."""
    absolute = str(path.resolve())
    await store.set_tag(tag, absolute)
    log.info("tagged %s as %r", absolute, tag)
    return f"Tagged {path.name} as '{tag.strip()}'."


async def list_tags_message(store: Store) -> str:
    """A spoken summary of every tag. Names the files too — a bare list of labels the
    user chose weeks ago is hard to act on without knowing what each points at."""
    rows = await store.list_tags()
    if not rows:
        return "You haven't tagged any files yet."
    described = [f"{row['display_tag']} ({Path(row['path']).name})" for row in rows]
    if len(described) == 1:
        return f"You have one tag: {described[0]}."
    return f"You have {len(described)} tags: " + ", ".join(described) + "."


async def remove_tag_message(store: Store, tag: str) -> tuple[bool, str]:
    """Removes `tag`, returning (removed, what to say). Says plainly when there was
    nothing to remove rather than reporting a success that didn't happen."""
    removed = await store.delete_tag(tag)
    if removed:
        return True, f"Removed the tag '{tag.strip()}'."
    return False, f"You don't have a tag called '{tag.strip()}'."
