"""Resolves a PARTIAL or approximate filename to a real file on disk.

Users do not know their own filenames. They know roughly what a file is: "the Software
Engineering assignment 2 PDF", "that yum brands ESG thing". Requiring the exact name
would make voice file-opening useless, but *guessing* at which file was meant is worse
than useless — opening the wrong document is silent, plausible, and hard to notice.

So this reuses engine/matching.py's confidence rule verbatim, for exactly the reason it
exists: a clear winner opens immediately, and anything close or weak becomes a question
instead of an action. The same rule that refuses to pick between Teams and Steam refuses
to pick between "assignment 1.pdf" and "assignment 2.pdf" — which is precisely the case
where a wrong guess is most likely and least visible.

Scoring runs against **both** the full filename and the stem (extension removed),
keeping the better of the two. A user saying "the assignment 2 PDF" is naming the stem
and the type separately, so scoring only against "SE_assignment_2.pdf" would penalize
them for a `.pdf` they did say, just not in that position.

Search is scoped to the folder the user named (or a small set of standard folders when
they didn't), never the whole disk: an unscoped search is slow, and it widens the
candidate field enough that the confidence rule would reject almost everything as
ambiguous — the opposite of helpful.

**A NAMED FOLDER CONSTRAINS THE SEARCH BEFORE ANY SCORING HAPPENS**, and that ordering
is load-bearing rather than an optimization. Real-device logs caught the failure it
prevents: "tag the latest file in my downloads as today's assignment" tagged a file on
the DESKTOP, at a confident-looking 85.5. Nothing was wrong with the scorer — the folder
had simply never reached it, so "the latest file in my downloads" was fuzzy-matched as a
NAME against every file in every default folder, and a Desktop filename happened to share
enough letters with the words "file" and "downloads" to win. A stated location is not a
hint to be weighed against similarity; it is a filter that runs first, and if nothing in
that folder matches, the honest answer is "nothing in Downloads matches" — never a
better-scoring file somewhere else.

The same command exposed a second gap: "the latest file" is not a name at all. It is a
SELECTOR — the user is pointing at a position in the folder's ordering, not describing
what the file is called. Fuzzy-matching a selector against filenames is meaningless
(nothing is *called* "the latest file"), so selectors are recognized up front and
answered from the directory ordering the resolver already has, which is both exact and
unambiguous. See `_SELECTOR_RE`.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ..platform.base import PlatformController
from . import matching

log = logging.getLogger(__name__)

# Folders searched when the user names no location. Ordered by how likely a spoken-about
# file lives there; every one is resolved through the controller's known-folder API, so
# an OneDrive-redirected Documents is followed correctly rather than guessed at.
DEFAULT_SEARCH_FOLDERS = ("downloads", "desktop", "documents")

# Per-folder cap on files considered. A Downloads folder with 4000 files should not turn
# one voice command into a 4000-way comparison; the newest files are overwhelmingly the
# ones people mean when speaking about a document.
MAX_FILES_PER_FOLDER = 400

MAX_QUESTION_CANDIDATES = 3

# A SELECTOR is a position in the folder's ordering ("the latest file", "the most recent
# download"), not a name. It is answered from the listing itself rather than scored,
# because scoring it is meaningless: no file is called "the latest file", so the best a
# matcher can do is find whichever filename accidentally shares the most letters with the
# words "latest" and "file" — which is exactly the wrong answer, delivered confidently.
_SELECTOR_RE = re.compile(
    r"^(?:the\s+)?(?:latest|newest|most\s+recent(?:ly\s+\w+)?|last(?:\s+downloaded)?)"
    r"(?:\s+(?P<noun>[a-z0-9 ]+?))?$",
    re.IGNORECASE,
)

# Nouns a selector may end in. The generic ones just confirm it was a selector; the
# type words additionally FILTER by extension, so "the newest PDF" skips the .jpg that
# happens to be newer.
_SELECTOR_GENERIC_NOUNS = frozenset(
    {"", "file", "files", "one", "item", "thing", "download", "downloads", "document"}
)
_SELECTOR_TYPE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "pdf": (".pdf",),
    "pdfs": (".pdf",),
    "doc": (".doc", ".docx", ".odt"),
    "docs": (".doc", ".docx", ".odt"),
    "docx": (".docx",),
    "spreadsheet": (".xls", ".xlsx", ".csv", ".ods"),
    "csv": (".csv",),
    "presentation": (".ppt", ".pptx", ".odp"),
    "slides": (".ppt", ".pptx", ".odp"),
    "text file": (".txt", ".md"),
    "txt": (".txt", ".md"),
    "image": (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"),
    "photo": (".png", ".jpg", ".jpeg", ".heic"),
    "picture": (".png", ".jpg", ".jpeg", ".heic"),
    "screenshot": (".png", ".jpg", ".jpeg"),
    "video": (".mp4", ".mov", ".mkv", ".avi"),
    "song": (".mp3", ".m4a", ".wav", ".flac"),
    "zip": (".zip", ".7z", ".rar"),
}


def selector_extensions(name: str) -> tuple[str, ...] | None:
    """`None` if `name` isn't a selector; otherwise the extensions it restricts to
    (empty tuple for a generic selector like "the latest file").

    Pure and side-effect-free so `engine/intent.py`-level callers and tests can ask the
    question without touching a disk.
    """
    match = _SELECTOR_RE.fullmatch(" ".join(name.strip().split()))
    if match is None:
        return None
    noun = (match.group("noun") or "").strip().lower()
    if noun in _SELECTOR_GENERIC_NOUNS:
        return ()
    return _SELECTOR_TYPE_EXTENSIONS.get(noun)


class Outcome(str, Enum):
    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"
    NONE = "none"


@dataclass(frozen=True)
class FileResolution:
    outcome: Outcome
    path: Path | None
    candidates: tuple[Path, ...] = ()
    searched: tuple[str, ...] = ()  # folders actually searched, for honest messages
    detail: str = ""

    @property
    def resolved(self) -> bool:
        return self.outcome is Outcome.RESOLVED


def resolve_folder(controller: PlatformController, folder: str | None) -> list[Path]:
    """Spoken folder alias -> real directories to search. SYNC — call in executor.

    An unrecognized alias yields nothing rather than falling back to the defaults: if
    the user named a place, searching somewhere else and opening a file from there would
    be answering a different question than the one asked.
    """
    if folder:
        resolved = controller.resolve_known_folder(folder)
        if resolved:
            return [Path(resolved)]
        candidate = Path(folder).expanduser()
        return [candidate] if candidate.is_dir() else []

    folders: list[Path] = []
    for alias in DEFAULT_SEARCH_FOLDERS:
        resolved = controller.resolve_known_folder(alias)
        if resolved and Path(resolved).is_dir():
            folders.append(Path(resolved))
    return folders


def list_files(folders: list[Path]) -> list[Path]:
    """Files (not directories) in `folders`, newest first, capped per folder.
    SYNC — call in executor."""
    files: list[Path] = []
    for folder in folders:
        try:
            entries = [p for p in folder.iterdir() if p.is_file()]
        except OSError:
            log.warning("couldn't list %s", folder, exc_info=True)
            continue
        try:
            entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            pass  # a file vanishing mid-sort is not worth failing the command over
        files.extend(entries[:MAX_FILES_PER_FOLDER])
    return files


def _labels(path: Path) -> tuple[str, str]:
    return path.name, path.stem


def resolve(
    controller: PlatformController, name: str, folder: str | None = None
) -> FileResolution:
    """Finds the file `name` refers to. SYNC (does real directory I/O) — call in
    executor. Applies engine/matching.py's confidence rule; never returns a best guess
    disguised as a match."""
    query = " ".join(name.strip().split())
    if not query:
        return FileResolution(Outcome.NONE, None, detail="empty name")

    folders = resolve_folder(controller, folder)
    searched = tuple(str(f) for f in folders)
    if not folders:
        return FileResolution(
            Outcome.NONE, None, detail=f"couldn't find a folder called {folder!r}"
        )

    files = list_files(folders)
    if not files:
        return FileResolution(
            Outcome.NONE, None, searched=searched,
            detail=f"no files in {_where(searched)}" if folder else "no files there",
        )

    # A selector ("the latest file") is answered from the ordering, before any scoring —
    # see the module docstring. `files` is already newest-first per folder; re-sorting
    # here is what makes it newest-first ACROSS folders when the user named none.
    extensions = selector_extensions(query)
    if extensions is not None:
        return _resolve_selector(query, files, extensions, searched, folder)

    # Both labels for every file, so a match on either wins; `best_match` picks the
    # highest-scoring entry regardless of which label produced it.
    items: list[tuple[Path, str]] = []
    for path in files:
        full, stem = _labels(path)
        items.append((path, full))
        if stem and stem != full:
            items.append((path, stem))

    result = matching.best_match(query, items, max_candidates=8)

    if result.confidence is matching.Confidence.RESOLVED and result.best is not None:
        log.info("file %r -> %s (score %.1f)", query, result.best.item, result.best.score)
        return FileResolution(
            Outcome.RESOLVED, result.best.item, (result.best.item,), searched,
            f"clear match at {result.best.score:.0f}",
        )

    # `best_match` already deduplicates by item, so a file scored under both its full
    # name and its stem appears once here — and, importantly, was never treated as its
    # own competition when the margin was computed (see its runner-up note).
    candidates = [scored.item for scored in result.candidates]

    if result.confidence is matching.Confidence.AMBIGUOUS:
        detail = ", ".join(p.name for p in candidates[:3])
        log.info("file %r ambiguous — not guessing. candidates: %s", query, detail)
        return FileResolution(
            Outcome.AMBIGUOUS, None, tuple(candidates), searched, f"no clear winner ({detail})"
        )

    log.info("file %r matched nothing across %d files", query, len(files))
    return FileResolution(Outcome.NONE, None, (), searched, "no plausible match")


def _where(searched: tuple[str, ...]) -> str:
    """The searched folders, named the way a person would say them back."""
    names = [Path(f).name or f for f in searched]
    if not names:
        return "the usual folders"
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " or " + names[-1]


def _newest_first(files: list[Path]) -> list[Path]:
    def mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0  # a file that vanished mid-command sorts last, never crashes

    return sorted(files, key=mtime, reverse=True)


def _resolve_selector(
    query: str,
    files: list[Path],
    extensions: tuple[str, ...],
    searched: tuple[str, ...],
    folder: str | None,
) -> FileResolution:
    """"the latest file [in <folder>]" — the newest file in what was searched.

    RESOLVED with no confidence rule applied, deliberately: the confidence rule exists to
    decide between plausible *interpretations of a name*, and there is no such ambiguity
    here. One file is the newest one; either it exists or the folder is empty of things
    the selector could mean, and both of those are stated plainly.
    """
    candidates = files
    if extensions:
        candidates = [p for p in files if p.suffix.lower() in extensions]
    candidates = _newest_first(candidates)

    if not candidates:
        kind = f" matching {'/'.join(extensions)}" if extensions else ""
        log.info("selector %r matched no files%s in %s", query, kind, searched)
        return FileResolution(
            Outcome.NONE, None, (), searched,
            detail=f"nothing{kind} in {_where(searched)}",
        )

    newest = candidates[0]
    log.info("selector %r -> %s (newest of %d in %s)", query, newest, len(candidates), searched)
    return FileResolution(
        Outcome.RESOLVED, newest, (newest,), searched,
        detail=f"newest file in {_where(searched)}",
    )


def clarifying_question(name: str, resolution: FileResolution) -> str:
    """Names the real alternatives rather than shrugging — the user can answer a choice
    between two filenames, but cannot usefully answer "I'm not sure"."""
    named = [p.name for p in resolution.candidates[:MAX_QUESTION_CANDIDATES]]
    if not named:
        return f"I couldn't find anything matching '{name}' in {_where(resolution.searched)}."
    if len(named) == 1:
        return f"I'm not sure — did you mean {named[0]}?"
    return f"I found a few: {', '.join(named[:-1])}, or {named[-1]}. Which one?"
