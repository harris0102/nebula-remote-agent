"""The one place a spoken command is tidied up before anything tries to match it.

Real logs, not theory. In a single session the command "close" was said five different
ways and matched none of them:

    "Close."          trailing punctuation Whisper adds to every utterance
    "Close the window" an article and a noun the pattern didn't allow for
    "Closing"          a gerund, because that is how people narrate what they are doing
    "close it"         a pronoun standing in for the window
    "Close, please"    politeness

Every one of those means alt+F4, and every one of them fell through to the reasoning
engine as `intent=other rule=no_rule` — a ~2-5s model round trip, and often a wrong
answer, for a command the fast path already knew how to do in microseconds. The bug was
never in the close handler; it was that five spellings of one word reached a pattern
written for one spelling.

The fix belongs HERE rather than in each pattern, because the alternative is every
pattern in `fast_path.py` and every rule in `intent.py` growing its own optional-article,
optional-gerund, optional-politeness clauses — which is both unreadable and, more to the
point, guaranteed to be applied inconsistently. Both layers call `normalize()`, so both
see the same string, which is what makes the two layers' behaviour explainable at all.

What is deliberately NOT done here:
  * No stemming or spell-correction. This normalizes GRAMMAR, not vocabulary; guessing at
    what a word should have been is how a command becomes a different command.
  * The gerund map is a fixed table, not an "-ing" rule. Stripping "-ing" generically
    turns "ring" into "r" and "settings" into "sett" — and "setting" is a real word in a
    real command ("open display settings"). Only verbs that actually begin a fast-path
    command are converted, and only in the leading position.
"""

from __future__ import annotations

import re

# Gerund -> base verb, applied ONLY to the first word (see the module docstring for why
# this is a table and not an "-ing" rule). Every entry is a verb that begins a command
# this codebase can execute.
_GERUNDS: dict[str, str] = {
    "closing": "close",
    "shutting": "shut",
    "opening": "open",
    "launching": "launch",
    "starting": "start",
    "running": "run",
    "clicking": "click",
    "pressing": "press",
    "tapping": "tap",
    "selecting": "select",
    "scrolling": "scroll",
    "minimizing": "minimize",
    "minimising": "minimize",
    "maximizing": "maximize",
    "maximising": "maximize",
    "refreshing": "refresh",
    "reloading": "reload",
    "playing": "play",
    "pausing": "pause",
    "muting": "mute",
    "unmuting": "unmute",
    "saving": "save",
    "copying": "copy",
    "pasting": "paste",
    "cutting": "cut",
    "searching": "search",
    "typing": "type",
    "going": "go",
    "switching": "switch",
    "zooming": "zoom",
    "deleting": "delete",
    "undoing": "undo",
    "redoing": "redo",
}

# Politeness and hedging that wraps a command without changing it. Stripped from both
# ends. "Can you close the window for me" is "close the window".
_LEAD_FILLER_RE = re.compile(
    r"^(?:"
    r"(?:hey|ok|okay|umm?|uh|so|now|please|just)\s+|"
    r"(?:can|could|would|will)\s+you\s+(?:please\s+)?|"
    r"(?:i\s+want\s+you\s+to|i'?d\s+like\s+you\s+to|i\s+need\s+you\s+to)\s+|"
    r"(?:let'?s|lets)\s+"
    r")+",
    re.IGNORECASE,
)
_TRAIL_FILLER_RE = re.compile(
    r"(?:\s+(?:please|thanks|thank\s+you|for\s+me|now|will\s+you|would\s+you|ok|okay))+$",
    re.IGNORECASE,
)

# Trailing sentence punctuation. Whisper adds a full stop to almost every utterance, and
# an anchored `$` pattern matches none of them without this.
_TRAILING_PUNCT_RE = re.compile(r"[.,!?;:\s]+$")
_LEADING_PUNCT_RE = re.compile(r"^[.,!?;:\s]+")


def degerund(text: str) -> str:
    """"closing the window" -> "close the window". Leading word only."""
    if not text:
        return text
    head, _, tail = text.partition(" ")
    base = _GERUNDS.get(head)
    if base is None:
        return text
    return f"{base} {tail}".strip() if tail else base


def normalize(text: str) -> str:
    """Lowercase, de-punctuate, de-filler, de-gerund, collapse whitespace.

    Idempotent and total: any string in, a matchable string out (possibly empty). Callers
    anchor their patterns with `^...$` against the result, so anything this fails to strip
    is a real no-match rather than a near-miss.
    """
    text = _LEADING_PUNCT_RE.sub("", text.strip().lower())
    text = _TRAILING_PUNCT_RE.sub("", text)
    text = re.sub(r"\s+", " ", text)

    # Filler stripping runs before AND after de-gerunding: "please closing it" needs the
    # lead filler gone to see the gerund, and "closing it please" needs the gerund
    # handled before the trailing strip leaves a clean two-word command.
    text = _LEAD_FILLER_RE.sub("", text)
    text = _TRAIL_FILLER_RE.sub("", text)
    text = degerund(text)
    text = _TRAIL_FILLER_RE.sub("", text)
    return _TRAILING_PUNCT_RE.sub("", text).strip()


# An optional trailing object: the articles, pronouns and generic nouns people attach to
# a verb without changing what it does. "close", "close it", "close the window",
# "close this tab", "minimize that app" are one command with five spellings.
#
# Bounded to at most three words on purpose. An unbounded `(?:\s+\w+)*` would both
# backtrack badly and quietly swallow a real target — "close the settings window" must
# not become a plain "close", because a genuinely different command is hiding in it.
OPTIONAL_OBJECT = (
    r"(?:\s+(?:it|this|that|the|a|my|current|active|whole|window|windows|tab|app|"
    r"application|program|thing|one|screen|page)){0,3}"
)
