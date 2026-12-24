"""Metaphone-style phonetic keys — "does this SOUND like that?", for matching speech.

Everything the agent matches on arrives via Whisper, which makes mistakes that are
*acoustically* close but textually far. Pure string similarity has no way to see that:
"whazzap" and "whatsapp" share barely half their characters, but reduce to nearly the
same sound. Encoding both to a consonant skeleton ("WSP" / "WTSP") and comparing THOSE
is what closes that gap, and it's the extra signal engine/matching.py mixes in alongside
the textual scorers (see its module docstring for how the channels combine).

This is Lawrence Philips' original Metaphone (1990), implemented directly rather than
pulled in as a dependency: it is ~100 lines of well-specified letter rules, it needs no
data files, and the alternative packages (jellyfish, metaphone) would each add a pinned
dependency to docs/COMPONENTS.md for this one job. Metaphone rather than Soundex because
Soundex keeps the first letter verbatim and only distinguishes four consonant classes —
far too coarse here ("Nebula" and "Notepad" collide as N134/N131-ish neighbours), while
Metaphone models digraphs (PH->F, GH, TCH, SCH) that speech mistakes actually turn on.

Not a full Double Metaphone: the secondary/alternate encoding matters mostly for names
of non-English origin, which is not what this codebase matches against (app names,
command words, filenames). One key per word, cheap and deterministic.
"""

from __future__ import annotations

import re
from functools import lru_cache

_VOWELS = frozenset("AEIOU")
_NON_ALPHA_RE = re.compile(r"[^A-Z]")


def _is_vowel(text: str, i: int) -> bool:
    return 0 <= i < len(text) and text[i] in _VOWELS


@lru_cache(maxsize=4096)
def metaphone(word: str) -> str:
    """Phonetic key for a single word. Returns "" for anything with no letters in it.

    Deterministic and pure, so it's `lru_cache`d — the same handful of app/command words
    get encoded on every single voice command.
    """
    text = _NON_ALPHA_RE.sub("", word.upper())
    if not text:
        return ""

    # Collapse doubled letters (except C, where -CC- genuinely encodes differently).
    deduped = [text[0]]
    for ch in text[1:]:
        if ch != deduped[-1] or ch == "C":
            deduped.append(ch)
    text = "".join(deduped)

    # Silent/transformed initial digraphs.
    if text[:2] in ("AE", "GN", "KN", "PN", "WR"):
        text = text[1:]
    elif text[:1] == "X":
        text = "S" + text[1:]
    elif text[:2] == "WH":
        text = "W" + text[2:]

    key: list[str] = []
    n = len(text)
    for i, ch in enumerate(text):
        prev = text[i - 1] if i > 0 else ""
        nxt = text[i + 1] if i + 1 < n else ""
        nxt2 = text[i + 2] if i + 2 < n else ""

        if ch in _VOWELS:
            # Vowels are kept only when they lead the word — interior vowels carry
            # almost no discriminating signal and are exactly what speech garbles.
            if i == 0:
                key.append(ch)
            continue

        if ch == "B":
            if not (i == n - 1 and prev == "M"):  # silent in "-mb"
                key.append("B")
        elif ch == "C":
            if nxt == "I" and nxt2 == "A":
                key.append("X")
            elif nxt == "H":
                key.append("K" if prev == "S" else "X")  # "school" vs "church"
            elif nxt in ("I", "E", "Y"):
                if prev != "S":  # "science" — the C after S is silent
                    key.append("S")
            else:
                key.append("K")
        elif ch == "D":
            if nxt == "G" and nxt2 in ("E", "Y", "I"):
                key.append("J")
            else:
                key.append("T")
        elif ch == "G":
            if nxt == "H":
                if not (i + 2 >= n or _is_vowel(text, i + 2)):
                    continue  # silent "-gh"
                key.append("K")
            elif nxt == "N":
                continue  # silent "-gn"
            elif nxt in ("I", "E", "Y"):
                key.append("J")
            else:
                key.append("K")
        elif ch == "H":
            # Silent after a vowel with no vowel following, and after the digraphs
            # already consumed above.
            if _is_vowel(text, i - 1) and not _is_vowel(text, i + 1):
                continue
            if prev in ("C", "S", "P", "T", "G"):
                continue
            key.append("H")
        elif ch in ("J",):
            key.append("J")
        elif ch == "K":
            if prev != "C":
                key.append("K")
        elif ch in ("L", "M", "N", "R"):
            key.append(ch)
        elif ch == "P":
            key.append("F" if nxt == "H" else "P")
        elif ch == "Q":
            key.append("K")
        elif ch == "S":
            if nxt == "H" or (nxt == "I" and nxt2 in ("O", "A")):
                key.append("X")
            else:
                key.append("S")
        elif ch == "T":
            if nxt == "I" and nxt2 in ("O", "A"):
                key.append("X")
            elif nxt == "H":
                key.append("0")  # voiceless "th"
            elif not (nxt == "C" and nxt2 == "H"):  # silent in "-tch"
                key.append("T")
        elif ch == "V":
            key.append("F")
        elif ch == "W":
            if _is_vowel(text, i + 1):
                key.append("W")
        elif ch == "X":
            key.extend("KS")
        elif ch == "Y":
            if _is_vowel(text, i + 1):
                key.append("Y")
        elif ch == "Z":
            key.append("S")
        elif ch == "F":
            key.append("F")

    # Collapse any runs the rules themselves produced (e.g. "KK" from "-cck-").
    out: list[str] = []
    for ch in key:
        if not out or ch != out[-1]:
            out.append(ch)
    return "".join(out)


def phonetic_key(phrase: str) -> str:
    """Phonetic key for a whole PHRASE — each word encoded, joined by spaces.

    Kept word-by-word rather than encoding the phrase as one blob so that word order and
    word count still register in the similarity score: "microsoft teams" and "teams"
    should be close but not identical.
    """
    words = [w for w in re.split(r"\s+", phrase.strip()) if w]
    return " ".join(k for k in (metaphone(w) for w in words) if k)
