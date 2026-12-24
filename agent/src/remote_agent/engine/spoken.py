"""Turns a SPOKEN filename back into a real one.

Nobody says "underscore" out loud for fun — when a user reads a filename aloud they
pronounce its punctuation, and Whisper faithfully writes those pronunciations down as
words. Real-device testing hit exactly this:

    heard:  "Open yum underscore brands underscore ESG underscore sources underscore
             validated dot PDF in downloads"
    meant:  yum_brands_ESG_sources_validated.pdf

Every layer downstream of the transcript was then working with a 15-word sentence where
a filename belonged, which is why it reached `ShellExecuteEx` verbatim and failed. This
module is the small, deterministic translation that has to happen first — and it is
deliberately narrow: it converts spoken punctuation and nothing else. It does not guess
at spelling, does not correct words, and does not decide whether the result exists (that
is engine/file_resolver.py's job, working from whatever this produces).

The one judgement call is "dot": "dot pdf" is punctuation, but "dot" also appears in
ordinary speech. So a spoken dot only becomes a `.` when what follows it looks like a
file extension — a short alphanumeric run — which is the case for every real filename
and essentially never for prose.
"""

from __future__ import annotations

import re

# Spoken punctuation -> the character it stands for. Multi-word forms are listed
# explicitly because Whisper splits them unpredictably ("underscore" / "under score").
_SPOKEN_PUNCTUATION: dict[str, str] = {
    "underscore": "_",
    "under score": "_",
    "under-score": "_",
    "dash": "-",
    "hyphen": "-",
    "minus": "-",
    "plus": "+",
    "ampersand": "&",
    "at sign": "@",
    "hash": "#",
    "hashtag": "#",
    "percent": "%",
    "tilde": "~",
    "open paren": "(",
    "close paren": ")",
    "open bracket": "[",
    "close bracket": "]",
}

_SPOKEN_DOT = frozenset({"dot", "point", "period", "full stop"})

# A "dot" only becomes punctuation when followed by something extension-shaped. Kept as
# a shape test rather than a fixed extension list so an unusual-but-real extension isn't
# silently left as the word "dot" — the shape (short, alphanumeric) is what actually
# distinguishes "dot pdf" from "dot the i's".
_EXTENSION_SHAPE_RE = re.compile(r"^[a-z0-9]{1,5}$")

# ...except that a handful of very common English words are also extension-shaped, and
# "dot the i's" / "dot com and so on" must not turn into punctuation. Excluding these by
# name is safer than tightening the shape rule, which would start rejecting real
# extensions (.md, .py, .7z).
_NOT_AN_EXTENSION = frozenset({
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "at", "is", "it", "i",
    "my", "me", "us", "we", "he", "she", "they", "them", "this", "that", "then",
    "all", "any", "so", "if", "as", "by", "for", "not", "no", "yes", "up", "out",
})

# Word forms that are already-punctuated in the transcript, e.g. Whisper writing
# "yum_brands" itself. Nothing to do for those; this only fires on the spoken forms.
_MULTIWORD_KEYS = tuple(k for k in (*_SPOKEN_PUNCTUATION, *_SPOKEN_DOT) if " " in k)

_TRAILING_PUNCT_RE = re.compile(r"[.,!?;:]+$")


def _clean_token(token: str) -> str:
    return _TRAILING_PUNCT_RE.sub("", token)


def normalize_spoken_filename(text: str) -> str:
    """Converts spoken punctuation in `text` into real characters.

    Returns the text with spoken punctuation applied and the surrounding spaces
    consumed, so "yum underscore brands" becomes "yum_brands" (one token) rather than
    "yum _ brands" (three). Case is PRESERVED — filenames are case-carrying and "ESG"
    should not become "esg" here; matching against real files is case-insensitive
    downstream, which is the right place for that.
    """
    if not text.strip():
        return ""

    # Normalize multi-word spoken forms into single tokens first, so the token walk
    # below only ever has to look at one word at a time.
    working = text
    for phrase in _MULTIWORD_KEYS:
        working = re.sub(
            rf"\b{re.escape(phrase)}\b", phrase.replace(" ", "-"), working, flags=re.IGNORECASE
        )

    tokens = working.split()
    out: list[str] = []
    pending_glue: str | None = None  # punctuation waiting for its right-hand side

    i = 0
    while i < len(tokens):
        raw = tokens[i]
        word = _clean_token(raw).lower()
        canonical = word.replace("-", " ") if word.replace("-", " ") in _SPOKEN_PUNCTUATION else word

        if canonical in _SPOKEN_PUNCTUATION:
            pending_glue = _SPOKEN_PUNCTUATION[canonical]
            i += 1
            continue

        dot_word = word.replace("-", " ")
        if (word in _SPOKEN_DOT or dot_word in _SPOKEN_DOT) and i + 1 < len(tokens):
            nxt = _clean_token(tokens[i + 1])
            if _EXTENSION_SHAPE_RE.match(nxt.lower()) and nxt.lower() not in _NOT_AN_EXTENSION:
                # "dot PDF" -> ".pdf"; extensions are conventionally lowercase and
                # matching is case-insensitive anyway, so normalizing here is safe and
                # makes the result look like a real filename.
                glued = f".{nxt.lower()}"
                if out:
                    out[-1] = out[-1] + glued
                else:
                    out.append(glued)
                # Carry any trailing punctuation the transcript had on the extension.
                trailing = tokens[i + 1][len(nxt):]
                if trailing:
                    out[-1] = out[-1] + trailing
                i += 2
                pending_glue = None
                continue

        if pending_glue is not None and out:
            out[-1] = out[-1] + pending_glue + raw
            pending_glue = None
        else:
            if pending_glue is not None:
                out.append(pending_glue + raw)
                pending_glue = None
            else:
                out.append(raw)
        i += 1

    if pending_glue is not None and out:
        out[-1] = out[-1] + pending_glue

    return " ".join(out)


def looks_like_filename(text: str) -> bool:
    """True if `text` contains a token that reads as a filename (has an extension).

    Used by engine/intent.py to tell "open <a file>" from "open <an app>" without
    touching the disk — an app name never carries an extension in speech, and a spoken
    filename almost always does once `normalize_spoken_filename` has run.
    """
    return bool(re.search(r"\b[\w][\w\-. ]*\.[a-z0-9]{1,5}\b", text, re.IGNORECASE))
