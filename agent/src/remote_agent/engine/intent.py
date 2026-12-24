"""Intent classification — decides WHAT KIND of thing the user asked for, before
anything tries to work out the specifics.

This layer did not exist, and its absence was the single root cause behind a cluster of
real-device failures that looked unrelated:

    "open the first URL"            -> launched an app called "the first URL"
    "open youtube on edge.exe"      -> launched an app called "youtube on edge.exe"
    "volume 200"                    -> launched an app called "volume 200"
    "open <spoken PDF filename>"    -> launched an app called <the whole sentence>

One symptom, one cause: every command that started with "open" fell through to
`launch_app`, because "open <something>" was the only pattern claiming them and it had
no opinion about what `<something>` was. `ShellExecuteEx` then got the literal sentence.
The fix is not more patterns for the launcher — it is asking a different question first:
*what kind of thing is this?* A URL, a browser action, a volume level, a file, and an
application are five different destinations, and only one of them is the app launcher.

Deterministic layers first (agent/CLAUDE.md, and the same rationale as engine/router.py:
the 3B classifies inconsistently even on repeated identical input, so it cannot be
trusted to route). Everything here is regex + table lookup, running in microseconds and
producing the same answer every time. `Intent.OTHER` is the honest "this needs real
reasoning" outcome, and it is what hands the command to the LLM — not a fallback the
classifier reaches for when it is unsure of the details, but a genuine judgement that
none of the known shapes fit.

Classification is deliberately separate from EXECUTION (engine/commands.py runs the
handlers): the classifier touches no disk, no catalog, no network and no model, so it is
exhaustively testable on its own, and a routing bug can never be confused with a
handler bug.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

from . import utterance, web_targets
from .spoken import looks_like_filename, normalize_spoken_filename


class Intent(str, Enum):
    LAUNCH_APP = "launch_app"  # an installed application
    WEB_DESTINATION = "web_destination"  # a website, in a browser
    BROWSER_ACTION = "browser_action"  # act on/inside the browser (search, open a result)
    VOLUME = "volume"  # system output level
    FILE_OPEN = "file_open"  # a document/file on disk
    FOLDER_OPEN = "folder_open"  # a known user folder
    TAG = "tag"  # create/list/remove a file tag (see engine/tags.py)
    SCREEN_READ = "screen_read"  # "what's on my screen" — describe what's displayed
    CLICK_ELEMENT = "click_element"  # click a named control on screen
    MEMORY = "memory"  # inspect/forget/correct what the agent has learned
    SHELL_LOCATION = "shell_location"  # This PC, a drive, a Settings page (engine/shell_targets.py)
    SEND_MESSAGE = "send_message"  # send a file/message to a person (messaging/)
    WORKFLOW = "workflow"  # create/list/run/delete a named sequence (engine/workflows.py)
    TRIGGER = "trigger"  # create/list/delete an event -> action rule (engine/triggers.py)
    OTHER = "other"  # not a known shape -> the reasoning engine


class BrowserAction(str, Enum):
    SEARCH = "search"
    OPEN_RESULT = "open_result"  # open the Nth result of what's already on screen
    SEARCH_AND_OPEN = "search_and_open"  # search, then open the Nth result


class TagAction(str, Enum):
    SET = "set"
    OPEN = "open"
    LIST = "list"
    REMOVE = "remove"


class WorkflowAction(str, Enum):
    CREATE = "create"  # steps stated in the command
    CREATE_FROM_RECENT = "create_from_recent"  # "remember this as ..." — read the log
    RUN = "run"
    LIST = "list"
    DELETE = "delete"


class TriggerAction(str, Enum):
    CREATE = "create"
    LIST = "list"
    DELETE = "delete"


class MemoryAction(str, Enum):
    LIST = "list"  # "what have you learned"
    FORGET = "forget"  # "forget that whazzap means WhatsApp"
    FORGET_ALL = "forget_all"
    CORRECT = "correct"  # "no, I meant WhatsApp"


@dataclass(frozen=True)
class Classification:
    intent: Intent
    # Slots are intent-specific and only ever read by that intent's handler.
    slots: dict[str, object] = field(default_factory=dict)
    matched_rule: str = ""  # which rule claimed it — for logs and for tests

    def get(self, key: str, default=None):
        return self.slots.get(key, default)


# ---------------------------------------------------------------------------
# Shared vocabulary
# ---------------------------------------------------------------------------

# Ordinal words -> 1-based index, for "open the first/second/third result".
_ORDINALS: dict[str, int] = {
    "first": 1, "1st": 1, "one": 1, "top": 1,
    "second": 2, "2nd": 2, "two": 2,
    "third": 3, "3rd": 3, "three": 3,
    "fourth": 4, "4th": 4, "four": 4,
    "fifth": 5, "5th": 5, "five": 5,
    "last": -1,
}
_ORDINAL_RE = "|".join(sorted(_ORDINALS, key=len, reverse=True))

# Number words the volume patterns accept, because Whisper writes small spoken numbers
# either way ("volume down to 20" / "volume down to twenty").
_NUMBER_WORDS: dict[str, int] = {
    "zero": 0, "ten": 10, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "one hundred": 100, "a hundred": 100, "hundred": 100, "max": 100, "maximum": 100,
    "full": 100, "half": 50, "mute": 0, "minimum": 0,
}
_NUMBER_WORD_RE = "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True))

# Folder words that make "... in downloads" a location rather than part of a name.
_FOLDER_WORDS = (
    "downloads", "download", "documents", "document", "desktop", "pictures",
    "picture", "photos", "music", "videos", "video", "movies",
)
_FOLDER_WORD_RE = "|".join(_FOLDER_WORDS)

# Trailing type words that mark a target as a FILE even with no ".ext" spoken, which is
# how people actually refer to documents out loud: "the assignment 2 PDF", "that
# spreadsheet". Without this, "open the software engineering assignment 2 PDF" is
# indistinguishable from an app name.
_FILE_TYPE_WORDS = (
    "pdf", "pdfs", "doc", "docs", "docx", "document", "documents", "spreadsheet",
    "spreadsheets", "presentation", "slides", "deck", "csv", "txt", "text file",
    "image", "photo", "picture", "screenshot", "video", "song", "file",
)
_FILE_TYPE_RE = "|".join(sorted(_FILE_TYPE_WORDS, key=len, reverse=True))

# A conjunction inside a target means the utterance describes more than one step, which
# no single-intent handler can honestly satisfy — with the deliberate exception of the
# "search X and open the first result" shape, which is claimed explicitly BEFORE this
# guard is consulted because it is one recognized browser action, not two steps.
_MULTI_STEP_RE = re.compile(r"\b(and then|then|after that|before that)\b", re.IGNORECASE)
_BARE_AND_RE = re.compile(r"\band\b", re.IGNORECASE)

# Whisper routinely hears the short unstressed preposition "in" as "and" — live testing
# produced "Open the software engineering assignment 2 PDF **and** downloads" for a
# spoken "in downloads". Left alone that single word is catastrophic rather than cosmetic:
# the "and" trips the multi-step guard above, so a plain file-open stops looking like one
# command and gets handed to the planner model instead (measured: 90s, no answer).
#
# A trailing "and <known folder>" is never a second step — there is no verb after it — so
# rewriting it back to "in <folder>" is safe. Deliberately anchored to the END of the
# utterance and to the known-folder vocabulary: "open chrome and search for cats" has a
# verb after the "and" and must keep going to the planner.
_MISHEARD_IN_RE = re.compile(
    rf"\b(?:and|an|end)\s+((?:my |the )?(?:{_FOLDER_WORD_RE})(?:\s+(?:folder|directory))?)\s*$",
    re.IGNORECASE,
)


def _repair_misheard_in(target: str) -> str:
    return _MISHEARD_IN_RE.sub(lambda m: f"in {m.group(1)}", target)

_OPEN_VERBS = r"(?:open|launch|start|run|go to|goto|visit|show me|bring up|pull up)"

# Leading articles/possessives that carry no meaning in a target phrase.
_ARTICLE_RE = re.compile(r"^(?:the|my|a|an|that|this|some)\s+", re.IGNORECASE)

# "the file tagged tonight's assignment" / "the document called X" — an explicit pointer
# at a file BY REFERENCE. Kept separate from the bare-noun case below because the words
# after "tagged"/"called" are the whole reference: including "the file" in it would score
# those two words against every filename in the folder.
_FILE_REFERENCE_RE = re.compile(
    r"^(?:the\s+|my\s+|a\s+|an\s+)?(?:file|document|attachment|pdf)\s+"
    r"(?:tagged|called|named|labelled|labeled)\s+(.+)$",
    re.IGNORECASE,
)
_FILE_NOUN_RE = re.compile(
    r"^(?:the\s+|my\s+|a\s+|an\s+)?(?:file|document|attachment)\s+(.+)$", re.IGNORECASE
)

# Words that make "... on whatsapp" a destination app rather than part of a name. The
# vocabulary itself lives in messaging/registry.py — one definition, so a second app is
# added there and understood here for free.
_VIA_RE = re.compile(r"^(.+?)\s+(?:on|via|through|using|in)\s+(.+)$", re.IGNORECASE)

# Startup phrasings, kept here because they are SPEECH, not engine vocabulary; mapping
# the phrase to a supported event is engine/triggers.py's job (and it is what says
# honestly when an event isn't supported yet).
_WORKFLOW_NOUNS = r"(?:workflow|routine|sequence|macro)"


def normalize(text: str) -> str:
    """Delegates to engine/utterance.py, which engine/fast_path.py also uses.

    These two layers used to carry separate copies of the same three lines and drifted:
    a gerund or a trailing "please" could be tolerated by one and not the other, which
    made "why did THAT one work" unanswerable. One definition now, applied identically —
    and it is what makes "Closing." reach the close handler at all.
    """
    return utterance.normalize(text)


def _number(raw: str) -> int | None:
    raw = raw.strip().lower().rstrip("%")
    if raw.isdigit():
        return int(raw)
    return _NUMBER_WORDS.get(raw)


# ---------------------------------------------------------------------------
# Rules, tried in order — first match wins. Order is load-bearing and is asserted in
# tests/test_intent.py: "open the first URL" MUST reach the browser rules before the
# generic "open <x>" rules can claim it as an app or a file.
# ---------------------------------------------------------------------------


def _classify_tag(text: str) -> Classification | None:
    if re.fullmatch(r"(?:list|show|what are)(?: my| the)? tags", text):
        return Classification(Intent.TAG, {"action": TagAction.LIST}, "tag.list")

    m = re.fullmatch(r"(?:untag|remove(?: the)? tag|delete(?: the)? tag|forget)(?: from)? (.+)", text)
    if m:
        return Classification(
            Intent.TAG, {"action": TagAction.REMOVE, "tag": m.group(1).strip()}, "tag.remove"
        )

    # "tag this as tonight's assignment" — no filename, meaning the most recent file the
    # session touched (engine/commands.py resolves "this").
    m = re.fullmatch(r"tag (?:this|that|it)(?: one)? as (.+)", text)
    if m:
        return Classification(
            Intent.TAG, {"action": TagAction.SET, "target": None, "tag": m.group(1).strip()},
            "tag.set_current",
        )

    m = re.fullmatch(r"tag (.+?) as (.+)", text)
    if m:
        return Classification(
            Intent.TAG,
            {"action": TagAction.SET, "target": m.group(1).strip(), "tag": m.group(2).strip()},
            "tag.set_named",
        )
    return None


def _classify_volume(text: str) -> Classification | None:
    # Absolute level, in all the shapes people actually say it. Tried before the
    # relative up/down pattern so a trailing target level is never dropped.
    m = re.fullmatch(
        rf"(?:set |turn |put )?(?:the )?volume(?: (?:up|down))?(?: to| at)? "
        rf"(\d{{1,3}}%?|{_NUMBER_WORD_RE})(?: percent)?",
        text,
    )
    if m:
        value = _number(m.group(1))
        if value is not None:
            return Classification(
                Intent.VOLUME, {"mode": "absolute", "percent": value}, "volume.absolute"
            )

    m = re.fullmatch(r"(?:turn |set )?(?:the )?volume (up|down)(?: a bit| a little)?", text)
    if m:
        return Classification(
            Intent.VOLUME, {"mode": "relative", "direction": m.group(1)}, "volume.relative"
        )

    m = re.fullmatch(r"(?:turn |set )?(?:the )?(?:sound |volume )?(mute|unmute)(?: it| the sound)?", text)
    if m:
        return Classification(
            Intent.VOLUME,
            {"mode": "absolute", "percent": 0} if m.group(1) == "mute"
            else {"mode": "relative", "direction": "up"},
            "volume.mute",
        )
    return None


def _classify_browser_action(text: str) -> Classification | None:
    # "search for burpsuite and open the first URL" — ONE browser action expressed with
    # a conjunction. Claimed here, ahead of the multi-step guard, because splitting it
    # into two independent steps is exactly what made it unreliable before.
    m = re.fullmatch(
        rf"(?:search|google|look up|search for)(?: for)? (.+?) "
        rf"(?:and |then )+(?:open|click|go to)(?: the)? ({_ORDINAL_RE})"
        rf"(?: (?:url|link|result|one|hit))?",
        text,
    )
    if m:
        return Classification(
            Intent.BROWSER_ACTION,
            {
                "action": BrowserAction.SEARCH_AND_OPEN,
                "query": m.group(1).strip(),
                "index": _ORDINALS[m.group(2)],
            },
            "browser.search_and_open",
        )

    # "open the first URL" / "click the second link" — acts on the page already showing.
    m = re.fullmatch(
        rf"(?:{_OPEN_VERBS}|click)(?: the| that)? ({_ORDINAL_RE})"
        rf" (?:url|link|result|search result|one|hit)",
        text,
    )
    if m:
        return Classification(
            Intent.BROWSER_ACTION,
            {"action": BrowserAction.OPEN_RESULT, "index": _ORDINALS[m.group(1)]},
            "browser.open_result",
        )

    m = re.fullmatch(r"(?:search|google|look up|search for)(?: for)? (.+)", text)
    if m:
        query = m.group(1).strip()
        # "search for X on youtube" names where to search, not part of the query.
        site = None
        site_match = re.fullmatch(r"(.+?) (?:on|in|using) (.+)", query)
        if site_match and web_targets.lookup_web_target(site_match.group(2)):
            query, site = site_match.group(1).strip(), site_match.group(2).strip()
        return Classification(
            Intent.BROWSER_ACTION,
            {"action": BrowserAction.SEARCH, "query": query, "site": site},
            "browser.search",
        )
    return None


def _split_on_browser(target: str) -> tuple[str, str] | None:
    """Splits "youtube on chrome" into ("youtube", "chrome") — but only when the
    right-hand side really is a browser. "the report on climate change" must not split,
    which is why this consults the browser table instead of trusting the preposition."""
    m = re.fullmatch(r"(.+?) (?:on|in|with|using|through) (.+)", target)
    if not m:
        return None
    destination, browser = m.group(1).strip(), m.group(2).strip()
    if web_targets.lookup_browser(browser) is None:
        return None
    return destination, browser


def _looks_like_file_target(target: str, normalized_target: str) -> bool:
    """The weaker file signals: a named location or a trailing type word. `open.file`
    checks an explicit filename separately and earlier — see `_classify_open`."""
    return bool(
        looks_like_filename(normalized_target)
        or re.search(rf"\b(?:in|from|inside|under)(?: my| the)? (?:{_FOLDER_WORD_RE})\b", target)
        or re.search(rf"\b(?:{_FILE_TYPE_RE})$", target)
    )


def split_folder(target: str) -> tuple[str, str | None]:
    """Peels a trailing "... in downloads" off a file target, returning
    (name, folder). The folder is a spoken alias, resolved to a real path later by
    `PlatformController.resolve_known_folder` — never guessed at here.

    PUBLIC because more than one intent's target can carry a location. It was private,
    and the tag handler consequently had no way to peel one off: "tag the latest file in
    my downloads as today's assignment" reached `file_resolver` with the whole phrase as
    a NAME and no folder at all, which is how a Desktop file came back at a confident
    85.5 (engine/file_resolver.py's docstring has the full autopsy). One definition of
    "where did they say to look", used by every handler whose target can name a place.
    """
    m = re.fullmatch(
        rf"(.+?)\s+(?:in|from|inside|under)(?: my| the)? ({_FOLDER_WORD_RE})\b\s*(?:folder|directory)?",
        target,
    )
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return target.strip(), None


def _classify_open(text: str) -> Classification | None:
    m = re.fullmatch(rf"{_OPEN_VERBS} (.+)", text)
    if not m:
        return None
    target = _repair_misheard_in(m.group(1).strip())

    # "open X on <browser>" — two independent resolutions, not one long name.
    split = _split_on_browser(target)
    if split is not None:
        destination, browser = split
        url = web_targets.lookup_web_target(destination)
        return Classification(
            Intent.WEB_DESTINATION if url else Intent.LAUNCH_APP,
            {"url": url, "destination": destination, "browser": browser}
            if url
            else {"name": destination, "browser": browser},
            "open.on_browser",
        )

    url = web_targets.lookup_web_target(target)
    if url:
        return Classification(
            Intent.WEB_DESTINATION,
            {"url": url, "destination": target, "browser": None},
            "open.web_target",
        )

    normalized_target = normalize_spoken_filename(target)

    # An explicit filename ("...validated.pdf") is unambiguous even inside a longer
    # sentence, so it is claimed before the multi-step guard below — a real filename can
    # legitimately contain "and", and refusing it for that would be a regression.
    if looks_like_filename(normalized_target):
        name, folder = split_folder(normalized_target)
        return Classification(
            Intent.FILE_OPEN, {"name": name, "folder": folder, "spoken": target}, "open.file"
        )

    # A conjunction in a plain "open <x>" target means more than one step; decline and
    # let the reasoning engine handle it rather than launching an app with a sentence
    # for a name (the original bug, in its mildest form). This sits ABOVE the weaker
    # file signals — "open my downloads folder and tell me the newest file" ends in the
    # word "file", which would otherwise make a two-step command look like one file.
    if _MULTI_STEP_RE.search(target) or _BARE_AND_RE.search(target):
        return None

    # Weaker file signals: a location ("in downloads") or a trailing type word ("... 2
    # PDF"). Real ways people name documents out loud, but ambiguous enough that they
    # only apply to a single-step command.
    if _looks_like_file_target(target, normalized_target):
        name, folder = split_folder(normalized_target)
        return Classification(
            Intent.FILE_OPEN, {"name": name, "folder": folder, "spoken": target}, "open.file"
        )

    folder_only = re.fullmatch(
        rf"(?:my |the )?({_FOLDER_WORD_RE})(?: folder| directory)?", target
    )
    if folder_only:
        return Classification(
            Intent.FOLDER_OPEN, {"folder": folder_only.group(1)}, "open.folder"
        )

    return Classification(Intent.LAUNCH_APP, {"name": target, "browser": None}, "open.app")


def _classify_memory(text: str) -> Classification | None:
    """Inspecting and correcting what the agent has auto-learned.

    These rules run FIRST, ahead of the tag rules, for one specific collision: the tag
    vocabulary already owns a bare "forget <x>" (it means "remove that tag"). A memory
    forget therefore has to be recognizable by its own phrasing — "forget that ...",
    "forget what you learned about ..." — rather than by competing for the same words.
    A bare "forget X" is left alone and still means the tag; `engine/commands.py` falls
    through to memory only when no such tag exists, which is the honest ordering: the
    user's explicit tag outranks the agent's inference about the same phrase.
    """
    if re.fullmatch(
        r"(?:what (?:have|did) you learn(?:ed|t)?|what do you (?:know|remember)|"
        r"(?:list|show)(?: me)?(?: your| the)? (?:memory|memories|what you(?:'ve| have)? learned)|"
        r"what have you remembered)"
        r"(?: about (?P<about>.+))?",
        text,
    ):
        match = re.fullmatch(r".*? about (?P<about>.+)", text)
        return Classification(
            Intent.MEMORY,
            {"action": MemoryAction.LIST, "about": match.group("about") if match else None},
            "memory.list",
        )

    if re.fullmatch(
        r"forget everything(?: you(?:'ve| have)? learned| you know)?|"
        r"clear (?:your )?(?:memory|memories)|start over(?: with)? (?:your )?memory",
        text,
    ):
        return Classification(Intent.MEMORY, {"action": MemoryAction.FORGET_ALL}, "memory.forget_all")

    m = re.fullmatch(
        r"forget (?:that |what you (?:learned|know)(?: about)? |everything about |"
        r"(?:the )?(?:alias|shortcut|fact|memory)(?: for| about)? )(.+)",
        text,
    )
    if m:
        return Classification(
            Intent.MEMORY, {"action": MemoryAction.FORGET, "subject": m.group(1).strip()},
            "memory.forget",
        )

    # "no, I meant WhatsApp" — a correction of whatever just happened. The referent is
    # the PREVIOUS command, which this layer deliberately doesn't know about: resolving
    # "it" is engine/commands.py's job, since only it holds the session context.
    m = re.fullmatch(
        r"(?:no[, ]+|nope[, ]+|actually[, ]+)?i (?:meant|said)(?: to open| to)? (.+)",
        text,
    )
    if m:
        return Classification(
            Intent.MEMORY, {"action": MemoryAction.CORRECT, "correction": m.group(1).strip()},
            "memory.correct",
        )
    return None


def _classify_screen_read(text: str) -> Classification | None:
    """"What's on my screen" — answer from the accessibility tree, not from the model.

    Claimed deterministically because it is one of the highest-frequency things anyone
    says to a screen-sharing assistant, and because the answer is a fact the agent can
    simply read: routing it to the planner would spend seconds deciding to call a tool
    whose output is already the whole answer.
    """
    if re.fullmatch(
        r"(?:what(?:'s| is| are)?|tell me what(?:'s| is)?)"
        r"(?: (?:on|showing on|displayed on|visible on|in front on))?"
        r"(?: (?:my|the|this))? (?:screen|display|window|monitor)"
        r"(?: right now| at the moment| now)?",
        text,
    ):
        return Classification(Intent.SCREEN_READ, {}, "screen.what_is_on_screen")

    if re.fullmatch(
        r"(?:what (?:do|can) you see|what am i (?:looking at|seeing)|"
        r"(?:read|describe|check)(?: me)?(?: the| my| this)? (?:screen|display|window|page)|"
        r"what(?:'s| is) (?:showing|displayed|visible|open|in front)|"
        r"look at (?:the |my )?screen)"
        r"(?: right now| at the moment| now)?",
        text,
    ):
        return Classification(Intent.SCREEN_READ, {}, "screen.what_do_you_see")
    return None


def _classify_click_element(text: str) -> Classification | None:
    """"Click the settings button" — a named control on screen.

    Runs AFTER `_classify_browser_action`, which owns "click the second link" (an
    ordinal into search results, not a label to look up), and BEFORE `_classify_open`,
    whose "open <x>" would otherwise treat a control name as an app name. Both orderings
    are asserted in tests/test_intent.py.

    A bare "click" with no target is NOT claimed here: it means "click where the pointer
    is", which is one keystroke-equivalent with nothing to resolve, and it belongs to
    engine/fast_path.py.
    """
    m = re.fullmatch(r"(?:click|press|tap|hit|push)(?: on)? (.+)", text)
    if not m:
        return None
    target = m.group(1).strip()
    if _MULTI_STEP_RE.search(target) or _BARE_AND_RE.search(target):
        return None  # more than one step — the planner's problem, not one click
    return Classification(
        Intent.CLICK_ELEMENT, {"description": target}, "screen.click_element"
    )

def _strip_article(text: str) -> str:
    return _ARTICLE_RE.sub("", text.strip()).strip()


def _split_via_app(target: str) -> tuple[str, str | None]:
    """Peels a trailing "... on WhatsApp" off a target, returning (target, app).

    Consults `messaging/registry.py` rather than trusting the preposition, exactly as
    `_split_on_browser` consults the browser table: "send the report on climate change to
    Connor" must not be read as sending "the report" via an app called "climate change".
    """
    from ..messaging import registry as messaging_registry

    match = _VIA_RE.fullmatch(target.strip())
    if not match:
        return target.strip(), None
    head, tail = match.group(1).strip(), match.group(2).strip()
    if not messaging_registry.is_known_app(tail):
        return target.strip(), None
    return head, tail


def _file_slots(what: str) -> dict[str, object]:
    """A spoken description of a file -> the slots the send handler resolves it from.

    Everything here is a NAME to be resolved later (tag, then literal path, then fuzzy
    match) — this layer never touches the disk, so "which file" stays one decision made
    in one place (messaging/flow.py) rather than being half-made here.
    """
    text = normalize_spoken_filename(what.strip())
    reference = _FILE_REFERENCE_RE.fullmatch(text) or _FILE_NOUN_RE.fullmatch(text)
    name = reference.group(1).strip() if reference else _strip_article(text)
    name, folder = split_folder(name)
    return {"file": name, "folder": folder}


def _classify_shell_location(text: str) -> Classification | None:
    """"open this pc", "open local disk E", "bluetooth settings" — system locations and
    drives, which are not applications.

    Runs BEFORE `_classify_open`, and that ordering is the entire fix for a real class of
    failure: "this pc" and "local disk f" were reaching the installed-app resolver, which
    can only answer approximately, and it answered "Local Security Policy" at 85.5. These
    have exact answers (`engine/shell_targets.py`), so they must never reach a matcher.

    A BARE phrase is claimed only for an exact table hit. "this pc" on its own is
    unmistakable; a bare drive phrase like "new volume" is left to the rest of the ladder
    unless a verb makes the intent explicit, because a stray noun phrase in a voice
    session is more often a fragment than a command.
    """
    from . import shell_targets

    match = re.fullmatch(rf"{_OPEN_VERBS} (.+)", text)
    if match:
        target = match.group(1).strip()
        if shell_targets.is_shell_target(target):
            return Classification(
                Intent.SHELL_LOCATION, {"target": target}, "shell.open"
            )
        return None

    if shell_targets.classify(text) is not None:
        return Classification(Intent.SHELL_LOCATION, {"target": text}, "shell.bare")
    return None


def _classify_send(text: str) -> Classification | None:
    """"send <something> to <someone> [on <app>]" and its message-shaped variants.

    The "saying ..." forms are tried FIRST: "send a message to Connor saying I'm late"
    also matches the generic "send X to Y" shape, where X would be "a message" and Y
    would be "Connor saying I'm late" — a plausible-looking parse that would try to
    resolve a file called "a message" and send it to a person who doesn't exist.
    """
    for pattern in (
        (
            r"(?:send|write)(?:\s+(?:a|an))?\s+(?:message|text|note)\s+to\s+(?P<who>.+?)"
            r"\s+(?:saying|that says|which says|with the message)\s+(?P<message>.+)"
        ),
        (
            r"(?:message|text|whatsapp)\s+(?P<who>.+?)"
            r"\s+(?:saying|and say|that says|with the message)\s+(?P<message>.+)"
        ),
        r"send\s+(?P<who>.+?)\s+(?:a|an)\s+(?:message|text)\s+saying\s+(?P<message>.+)",
    ):
        match = re.fullmatch(pattern, text, re.IGNORECASE)
        if match:
            who, app = _split_via_app(match.group("who"))
            return Classification(
                Intent.SEND_MESSAGE,
                {"contact": _strip_article(who), "app": app,
                 "message": match.group("message").strip(), "file": None, "folder": None},
                "send.text",
            )

    match = re.fullmatch(r"(?:send|share|forward)\s+(?P<what>.+?)\s+to\s+(?P<who>.+)",
                         text, re.IGNORECASE)
    if match:
        who, app = _split_via_app(match.group("who"))
        slots: dict[str, object] = {
            "contact": _strip_article(who), "app": app, "message": None
        }
        slots.update(_file_slots(match.group("what")))
        return Classification(Intent.SEND_MESSAGE, slots, "send.file")
    return None


def _classify_workflow(text: str) -> Classification | None:
    """Named sequences: create (from a command, or from what just happened), run, list,
    delete.

    Runs BEFORE `_classify_open`, which owns the verb "run" — "run my morning setup"
    would otherwise be an app called "morning setup". The reverse mistake is handled at
    execution time rather than here: a RUN whose name matches no saved workflow makes
    `engine/commands.py` re-classify the utterance with these rules excluded, so "run
    notepad" still opens Notepad.
    """
    if re.fullmatch(rf"(?:list|show|what are)(?:\s+my|\s+the)?\s+{_WORKFLOW_NOUNS}s", text) \
            or re.fullmatch(rf"what {_WORKFLOW_NOUNS}s do i have", text):
        return Classification(Intent.WORKFLOW, {"action": WorkflowAction.LIST}, "workflow.list")

    match = re.fullmatch(
        rf"(?:delete|remove|forget)(?:\s+the|\s+my)?\s+{_WORKFLOW_NOUNS}"
        rf"(?:\s+(?:called|named))?\s+(?P<name>.+)",
        text,
    )
    if match:
        return Classification(
            Intent.WORKFLOW,
            {"action": WorkflowAction.DELETE, "name": _strip_article(match.group("name"))},
            "workflow.delete",
        )

    # "remember this as my morning setup" — the steps are whatever just happened.
    match = re.fullmatch(
        rf"(?:remember|save|keep)\s+(?:this|that|these|those)"
        rf"(?:\s+{_WORKFLOW_NOUNS})?(?:\s+as)?\s+(?:a\s+{_WORKFLOW_NOUNS}\s+)?"
        rf"(?:called\s+|named\s+)?(?P<name>.+)",
        text,
    )
    if match:
        return Classification(
            Intent.WORKFLOW,
            {"action": WorkflowAction.CREATE_FROM_RECENT,
             "name": _strip_article(match.group("name"))},
            "workflow.create_from_recent",
        )

    match = re.fullmatch(
        rf"(?:create|make|define|set up|add)\s+(?:a\s+|the\s+)?(?:new\s+)?{_WORKFLOW_NOUNS}"
        rf"(?:\s+(?:called|named))?\s+(?P<name>.+?)"
        rf"\s+(?:that|which|to)\s+(?:does|do|runs|run|opens)\s+(?P<steps>.+)",
        text,
    )
    if match:
        return Classification(
            Intent.WORKFLOW,
            {"action": WorkflowAction.CREATE,
             "name": _strip_article(match.group("name")),
             "steps": split_steps(match.group("steps"))},
            "workflow.create",
        )

    match = re.fullmatch(
        rf"(?:create|make|define|set up|add)\s+(?:a\s+|the\s+)?(?:new\s+)?{_WORKFLOW_NOUNS}"
        rf"(?:\s+(?:called|named))?\s+(?P<name>.+)",
        text,
    )
    if match:
        return Classification(
            Intent.WORKFLOW,
            {"action": WorkflowAction.CREATE, "name": _strip_article(match.group("name")),
             "steps": []},
            "workflow.create_empty",
        )

    match = re.fullmatch(
        rf"(?:run|do|start|execute|perform)\s+(?:the\s+|my\s+)?{_WORKFLOW_NOUNS}"
        rf"(?:\s+(?:called|named))?\s+(?P<name>.+)",
        text,
    )
    if match:
        return Classification(
            Intent.WORKFLOW,
            {"action": WorkflowAction.RUN, "name": _strip_article(match.group("name"))},
            "workflow.run_named",
        )

    # "do my morning setup" / "run my morning setup" — no workflow noun spoken. Requires
    # the possessive/article so a bare "run notepad" isn't claimed at all, and even then
    # the handler falls back when there is no such workflow.
    match = re.fullmatch(
        rf"(?:run|do|start|execute|perform)\s+(?:my|the)\s+(?P<name>.+?)"
        rf"(?:\s+{_WORKFLOW_NOUNS})?",
        text,
    )
    if match:
        return Classification(
            Intent.WORKFLOW,
            {"action": WorkflowAction.RUN, "name": match.group("name").strip()},
            "workflow.run_possessive",
        )
    return None


def _classify_trigger(text: str) -> Classification | None:
    """"message me on my phone whenever my computer starts" — an event -> action rule.

    The EVENT is passed through as the raw spoken phrase. Deciding which events exist,
    and saying honestly when one doesn't, belongs to `engine/triggers.py`: a classifier
    that silently declined unsupported events would turn "notify me when a download
    finishes" into "I didn't catch that", which is a worse answer than "I can't watch for
    that yet".
    """
    if re.fullmatch(
        r"(?:list|show|what are)(?:\s+my|\s+the)?\s+(?:triggers|alerts|automations)"
        r"|what (?:triggers|alerts|automations) do i have"
        r"|what(?:'s| is) automatic",
        text,
    ):
        return Classification(Intent.TRIGGER, {"action": TriggerAction.LIST}, "trigger.list")

    match = re.fullmatch(
        r"(?:stop|don't|do not|never)\s+(?:messaging|texting|notifying|alerting|telling)"
        r"\s+me\s+(?:when|whenever|every time)\s+(?P<event>.+)",
        text,
    )
    if match:
        return Classification(
            Intent.TRIGGER,
            {"action": TriggerAction.DELETE, "event": match.group("event").strip()},
            "trigger.delete",
        )

    match = re.fullmatch(
        r"(?:delete|remove|cancel|stop)(?:\s+the|\s+my)?\s+(?:trigger|alert)s?"
        r"(?:\s+(?:for|when|about))?\s+(?P<event>.+)",
        text,
    )
    if match:
        return Classification(
            Intent.TRIGGER,
            {"action": TriggerAction.DELETE, "event": match.group("event").strip()},
            "trigger.delete",
        )

    match = re.fullmatch(
        r"(?:message|text|notify|alert|ping)\s+me(?:\s+on\s+(?:my\s+)?phone)?"
        r"(?:\s+saying\s+(?P<message>.+?))?"
        r"\s+(?:when|whenever|every time|any time|each time)\s+(?P<event>.+)",
        text,
    )
    if match:
        return Classification(
            Intent.TRIGGER,
            {"action": TriggerAction.CREATE, "event": match.group("event").strip(),
             "message": (match.group("message") or "").strip() or None},
            "trigger.create",
        )
    return None


def split_steps(text: str) -> list[str]:
    """"open chrome, open spotify and open my email" -> three commands.

    Splits on commas and conjunctions, which is how people dictate a list. PUBLIC because
    `engine/workflows.py` needs the identical split when a workflow is edited later, and
    two implementations of "where does one step end" would eventually disagree about the
    same sentence.
    """
    parts = re.split(r"\s*,\s*|\s+and then\s+|\s+then\s+|\s+and\s+", text.strip(),
                     flags=re.IGNORECASE)
    return [step.strip(" .") for step in parts if step.strip(" .")]


# Order is load-bearing and asserted in tests/test_intent.py:
#   * memory before tag        — a bare "forget <x>" belongs to tags; only the explicit
#                                "forget that ..." phrasings are memory commands.
#   * screen before browser    — "what's on my screen" must not look like a search.
#   * browser before click     — "click the second link" is an ordinal into results,
#                                not a control labelled "the second link".
#   * click before open        — a control name must not be treated as an app name.
#   * trigger before send     — "message me ... when my computer starts" is a rule to
#                                remember, not a message to send to someone called "me".
#   * workflow before open     — "run my morning setup" must not be an app called
#                                "morning setup"; a RUN with no such workflow is
#                                re-classified with these rules excluded (see `classify`).
#   * shell before open        — "this pc", "local disk E" and "bluetooth" have EXACT
#                                answers (engine/shell_targets.py). Letting the app
#                                resolver see them is what produced "local disk f" ->
#                                Local Security Policy at 85.5.
_RULES = (
    _classify_memory,
    _classify_tag,
    _classify_volume,
    _classify_screen_read,
    _classify_trigger,
    _classify_send,
    _classify_workflow,
    _classify_browser_action,
    _classify_click_element,
    _classify_shell_location,
    _classify_open,
)


def classify(command_text: str, *, skip_rules: tuple[str, ...] = ()) -> Classification:
    """Classifies a (wake-word-stripped) command. Pure and deterministic — no disk, no
    catalog, no network, no model. Returns `Intent.OTHER` when no known shape fits,
    which is the signal to hand the command to the reasoning engine.

    `skip_rules` names rule prefixes to ignore (matched against `matched_rule`), which
    exists for exactly one situation: a rule that can only be validated against STATE the
    classifier deliberately cannot see. "run my morning setup" is a workflow if that
    workflow exists and an app launch otherwise, and the classifier touches no database —
    so `engine/commands.py` asks the store, and on a miss re-classifies with
    `skip_rules=("workflow",)`. Re-running the ladder minus one rule keeps every other
    ordering guarantee intact, which a hand-written fallback would not.
    """
    text = normalize(command_text)
    if not text:
        return Classification(Intent.OTHER, {}, "empty")

    for rule in _RULES:
        result = rule(text)
        if result is None:
            continue
        if any(result.matched_rule.startswith(prefix) for prefix in skip_rules):
            continue
        return result

    return Classification(Intent.OTHER, {}, "no_rule")
