"""`nebula_facts.txt` — the things the user tells Nebula outright.

Everything else in `engine/memory.py` is the agent inferring something about the user and
then trying to work out whether it was right. This file is the opposite: the user writing
a fact down. So it outranks all of it, unconditionally and permanently, and **nothing the
agent works out for itself can overwrite a line in here.**

That ordering is the whole point. The logs that motivated the memory rewrite show the
agent learning `'local disk f' -> 'Local Security Policy'` from a similarity score; a
user who has been bitten by that once needs somewhere to say "F is my projects drive" and
have it *stay* said. A hand-written fact that a guess could overturn would be worse than
no facts file at all.

**Format.** One fact per line, `subject = value`, with `#` comments and blank lines
ignored. A leading `[section]` sets the KIND of the facts under it:

    [aliases]           what the user calls things — "jotter = my WhatsApp self-chat"
    [drives]            what a drive letter or label means — "F = projects drive"
    [places]            where a project or folder lives — "thesis = D:\\uni\\thesis"
    [names]             how to spell a name Whisper mangles — "connor allan = Connor Allan"
    [notes]             anything else worth injecting as context

Sections are a convenience, not a constraint: an unrecognized section is read as
`[notes]`, and a file with no section header at all is read as `[aliases]`, because that
is what people write first. A malformed line is REPORTED and skipped — never guessed at,
and never fatal, because a typo in a text file must not stop the agent starting.

**Reloaded, not merged.** The file is the authority for its own facts, so a reload
deletes the previous file-sourced rows before inserting the current ones. Deleting a line
from the file therefore actually forgets it, which is the behaviour anyone editing a text
file expects. Facts the agent learned for itself are untouched by this.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .. import paths
from .memory import Kind, Memory, normalize_key

log = logging.getLogger(__name__)

#: The file's name, looked for beside the agent's working directory.
FILENAME = "nebula_facts.txt"

#: Section -> the memory Kind its facts are stored as. `aliases` and `names` both become
#: aliases: "what this phrase means" and "how this name is spelled" are the same lookup.
_SECTIONS: dict[str, Kind] = {
    "aliases": Kind.ALIAS,
    "alias": Kind.ALIAS,
    "names": Kind.ALIAS,
    "contacts": Kind.ALIAS,
    "drives": Kind.ENV,
    "places": Kind.ENV,
    "paths": Kind.ENV,
    "projects": Kind.ENV,
    "notes": Kind.ENV,
}
_DEFAULT_SECTION = "aliases"

_SECTION_RE = re.compile(r"^\[([^\]]+)\]$")
_COMMENT_RE = re.compile(r"^\s*[#;]")
_MAX_VALUE_CHARS = 200


@dataclass(frozen=True)
class FactLine:
    section: str
    subject: str
    value: str
    line_number: int

    @property
    def kind(self) -> Kind:
        return _SECTIONS.get(self.section, Kind.ENV)

    def key(self) -> str:
        """The storage key. Drive and place facts are namespaced so a drive called
        "downloads" can never collide with the remembered Downloads folder path — the
        same collision `engine/memory.py`'s `_missing_app_key` exists to avoid."""
        if self.section in ("drives",):
            return normalize_key(f"drive {self.subject}")
        if self.section in ("places", "paths", "projects"):
            return normalize_key(f"place {self.subject}")
        if self.section == "notes":
            return normalize_key(f"note {self.subject}")
        return normalize_key(self.subject)

    def subject_for_display(self) -> str:
        if self.section in ("drives",):
            return f"drive {self.subject}"
        if self.section in ("places", "paths", "projects"):
            return self.subject
        return self.subject


@dataclass(frozen=True)
class ParseResult:
    facts: tuple[FactLine, ...] = ()
    problems: tuple[str, ...] = ()  # human-readable, with line numbers


def parse(text: str) -> ParseResult:
    """Parse the file's contents. Pure — no disk, no store, fully testable.

    Never raises. A bad line becomes a reported problem and the rest of the file is still
    read, because the alternative is one typo silently costing the user every fact they
    wrote.
    """
    facts: list[FactLine] = []
    problems: list[str] = []
    section = _DEFAULT_SECTION

    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or _COMMENT_RE.match(line):
            continue

        header = _SECTION_RE.match(line)
        if header:
            name = header.group(1).strip().lower()
            if name not in _SECTIONS:
                problems.append(
                    f"line {number}: unknown section [{name}] — reading it as [notes]"
                )
                section = "notes"
            else:
                section = name
            continue

        if "=" not in line:
            problems.append(
                f"line {number}: {line!r} has no '=' — expected 'subject = value'"
            )
            continue

        subject, _, value = line.partition("=")
        subject, value = subject.strip(), value.strip()
        if not subject or not value:
            problems.append(f"line {number}: {line!r} is missing a subject or a value")
            continue
        if len(value) > _MAX_VALUE_CHARS:
            problems.append(
                f"line {number}: the value for {subject!r} is longer than "
                f"{_MAX_VALUE_CHARS} characters — facts are references, not documents"
            )
            continue

        facts.append(FactLine(section, subject, value, number))

    return ParseResult(tuple(facts), tuple(problems))


def default_path(base: Path | None = None) -> Path:
    """Where the facts file lives.

    Defaults to `paths.data_dir()` — the working directory from source, and the writable
    per-user data folder when frozen, where it survives an upgrade. The Start-menu
    shortcut the installer creates points at the same place.
    """
    return (base or paths.data_dir()) / FILENAME


STARTER_FILE = """\
# nebula_facts.txt — things you tell Nebula outright.
#
# Anything in here OUTRANKS everything Nebula works out for itself, permanently.
# Nebula's own guesses can never overwrite a line in this file; delete a line and it
# genuinely forgets it. Edit freely — the file is re-read every time the agent starts.
#
# Format:  subject = value        (one per line, '#' starts a comment)
# Sections set what kind of fact follows. Unknown sections are read as [notes].

[aliases]
# What you call things. The left side is what you SAY; the right is what it means.
# jotter = my WhatsApp self-chat
# the big screen = Display Settings
# my editor = Visual Studio Code

[names]
# Spellings Whisper gets wrong. Left side as it's heard, right side as it's written.
# connor allan = Connor Allan
# whazzap = WhatsApp

[drives]
# What your drive letters and labels actually are. Nebula reads the letters and labels
# from Windows itself; this is for what they MEAN to you.
# F = projects drive
# E = media drive

[places]
# Where things live. Use full paths.
# thesis = D:\\uni\\thesis
# screenshots = C:\\Users\\me\\Pictures\\Screenshots

[notes]
# Anything else worth Nebula knowing. Kept short — these are facts, not documents.
# work hours = I'm usually in meetings 9-11 on weekdays
"""


def write_starter(path: Path) -> bool:
    """Create a commented starter file if none exists. Returns whether it wrote one."""
    try:
        if path.exists():
            return False
        path.write_text(STARTER_FILE, encoding="utf-8")
    except OSError:
        log.warning("couldn't create %s", path, exc_info=True)
        return False
    log.info("created %s", path)
    return True


@dataclass(frozen=True)
class LoadReport:
    loaded: int = 0
    removed: int = 0
    problems: tuple[str, ...] = ()
    path: str = ""
    created: bool = False

    def summary(self) -> str:
        if not self.path:
            return "No facts file."
        parts = [f"{self.loaded} fact(s) from {self.path}"]
        if self.removed:
            parts.append(f"{self.removed} removed")
        if self.problems:
            parts.append(f"{len(self.problems)} problem(s)")
        return ", ".join(parts)


async def load(memory: Memory, path: Path | None = None, *, create: bool = True) -> LoadReport:
    """Read the facts file into `memory`, replacing whatever it contributed last time.

    Replace rather than merge: the file is the authority for its own facts, so deleting a
    line from it has to actually forget the fact. Merging would make the file additive
    only — you could add a fact but never remove one, which is not how anyone expects a
    text file to behave.

    Only rows whose evidence is `FACTS_FILE` are cleared, so nothing the agent learned for
    itself is disturbed.
    """
    target = path or default_path()
    created = write_starter(target) if create else False

    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return LoadReport(path=str(target), created=created)
    except OSError as error:
        log.warning("couldn't read %s: %s", target, error)
        return LoadReport(path=str(target), problems=(f"couldn't read the file: {error}",))

    result = parse(text)
    removed = await memory.forget_from_facts_file()

    loaded = 0
    for fact in result.facts:
        ok = await memory.learn_from_facts_file(
            fact.kind, fact.key(), fact.value, fact.subject_for_display()
        )
        loaded += 1 if ok else 0

    for problem in result.problems:
        log.warning("%s: %s", FILENAME, problem)
    log.info("loaded %d fact(s) from %s (replaced %d)", loaded, target, removed)
    return LoadReport(
        loaded=loaded, removed=removed, problems=result.problems,
        path=str(target), created=created,
    )
