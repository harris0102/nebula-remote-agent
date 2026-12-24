"""Strips a leading "Nebula" (the app/AI's name) from a transcript before it reaches the
intent classifier, the fast-path matcher, or the LLM.

Nebula is how the user ADDRESSES the assistant, not a wake trigger — hold-to-talk is the
trigger (docs/ROADMAP.md Phase 3). Commands work identically with or without the name:
"Nebula, open Chrome" and "open Chrome" resolve to the same action. That asymmetry drives
every decision in this module: a **false negative costs nothing** (the name stays in the
text and the command still runs), while a **false positive eats a real command word** and
breaks the command outright. So everything here is tuned to under-match, and there is a
hard guard (`_COMMAND_WORDS`) that refuses to strip anything that could be a command verb
no matter how well it scores.

Real-device testing found this matching on ZERO commands (`wake_word_found=False` every
time), because the previous implementation compared the leading word to "nebula" with
`difflib` alone. What Whisper actually produced was not near-miss spellings — it was
"Hakuri", "curie", "Thirann Hakuri", "have security". No string-similarity threshold
loose enough to catch "Hakuri" could ever be safe: "Hakuri" and "nebula" share almost
nothing, and a threshold low enough to link them would also link half the command
vocabulary. Three changes, addressing three different reasons a match was being missed:

1. **The observed manglings are listed explicitly** (`_KNOWN_MISHEARS`). Whisper's errors
   on a rare proper noun are not random — the same handful recur, and a literal list is
   the only thing that catches an acoustically-plausible-but-textually-unrelated one.
   This is a lookup table of *evidence*, extended by observation, not by guesswork.
2. **Multi-word manglings are handled** ("Thirann Hakuri", "have security" — Whisper
   splitting one spoken word into two). The leading ONE word was all that was ever
   examined before, so a two-word mangling could not match under any threshold.
3. **Matching is phonetic as well as textual** (engine/phonetics.py). "Nebular",
   "Neblua", "Nebeula" and friends all reduce to nearly the same consonant skeleton as
   "Nebula" (NBLR / NBL / NBL vs NBL), while the command vocabulary does not come close
   — measured on this codebase's own scorer, real variants score 86-100 and every
   command word in `_COMMAND_WORDS` scores under 45. The threshold sits at 75, which is
   a wide margin on both sides rather than a value squeezed between two near-collisions.
"""

from __future__ import annotations

import re

from rapidfuzz import fuzz

from .phonetics import phonetic_key

_WAKE_WORD = "nebula"
_WAKE_WORD_KEY = phonetic_key(_WAKE_WORD)

# Combined textual/phonetic similarity (0-100) a leading token must reach. See the
# module docstring for the measured separation this sits in the middle of; the numbers
# themselves are asserted in tests/test_wake_word.py so a future retune can't silently
# close the gap.
_SIMILARITY_THRESHOLD = 75.0

# Mistranscriptions observed in real-device logs, plus the near-miss spellings from the
# original Phase 3 spec. Matched literally (and, for multi-word entries, as a two-word
# prefix) because most of these are not reachable by ANY similarity threshold that is
# also safe — "hakuri" is not string-similar or sound-similar to "nebula", it is simply
# what this microphone, this voice and this model produced for it, repeatedly.
_KNOWN_MISHEARS = frozenset({
    # --- Phase 3 spec near-misses ---
    "nebular", "neblua", "nebeula", "nebyula", "nebulae", "nebulah", "nebla", "nabla",
    # --- observed in real-device logs (FIX 6) ---
    "hakuri", "curie", "thirann hakuri", "have security", "hakuri.", "the beluga",
    "nebulous", "nevada", "nebulaa", "kuri", "hakuru", "hakari", "makuri",
    "security", "thirann", "cheerin hakuri", "nebiula", "nebulla", "nabula",
})

# Two-word manglings need the whole pair consumed, not just the first word.
_MULTIWORD_MISHEARS = frozenset(m for m in _KNOWN_MISHEARS if " " in m)
_MAX_MISHEAR_WORDS = max((len(m.split()) for m in _KNOWN_MISHEARS), default=1)

# The hard guard: words that carry command meaning are NEVER stripped, whatever they
# score. This is what makes loosening the matcher safe — the cost of a false positive
# (silently deleting the user's verb) is capped at zero for anything the agent can
# actually act on. "pause"/"play"/"next"/"back" are here because they are entire
# commands on their own: eating one leaves an empty transcript.
_COMMAND_WORDS = frozenset({
    "open", "launch", "start", "run", "close", "quit", "exit",
    "scroll", "click", "press", "type", "search", "find", "go", "navigate",
    "volume", "mute", "unmute", "louder", "quieter",
    "play", "pause", "stop", "resume", "next", "previous", "prev", "skip", "back",
    "forward", "minimize", "maximize", "restore", "undo", "redo", "tag", "untag",
    "show", "list", "read", "tell", "what", "where", "when", "who", "how", "why",
    "please", "set", "turn", "make", "take", "give", "put", "move", "switch",
    "delete", "remove", "add", "create", "save", "copy", "paste", "cut", "select",
    "the", "my", "a", "an", "this", "that", "it",
})

_LEADING_PUNCTUATION_RE = re.compile(r"^[\s,.:;!?—–-]+")
_WORD_RE = re.compile(r"\w+", re.UNICODE)


def _similarity(candidate: str) -> float:
    """Best of textual and phonetic similarity to "nebula", 0-100."""
    return max(
        fuzz.ratio(candidate, _WAKE_WORD),
        fuzz.ratio(phonetic_key(candidate), _WAKE_WORD_KEY),
    )


def _looks_like_wake_word(candidate: str) -> bool:
    if not candidate:
        return False
    if candidate in _COMMAND_WORDS:
        return False  # hard guard — never strip a command word, however it scores
    if candidate == _WAKE_WORD or candidate in _KNOWN_MISHEARS:
        return True
    if " " in candidate:
        # Multi-word prefixes are only ever accepted from the observed-mangling list.
        # Scoring an arbitrary two-word phrase against a one-word name is exactly how a
        # real command ("have a look") would get eaten.
        return False
    return _similarity(candidate) >= _SIMILARITY_THRESHOLD


def strip_wake_word(transcript: str) -> tuple[str, bool]:
    """Returns `(remaining_text, wake_word_found)`.

    If the transcript OPENS with "Nebula" — exactly, as a known mistranscription (one or
    two words), or as a close textual/phonetic match — those words and any immediately
    following punctuation are removed and `wake_word_found=True`. Otherwise the
    transcript comes back unchanged with `wake_word_found=False`.

    Either way the caller processes the command: this only strips a name, it never gates
    anything (see the module docstring). Never strips the ENTIRE transcript — a
    transcript consisting of nothing but the assistant's name is the user addressing it
    with no command, and returning "" would look identical to silence.
    """
    stripped = transcript.strip()
    if not stripped:
        return stripped, False

    # Longest prefix first, so "thirann hakuri" is consumed as one mangling rather than
    # "thirann" alone matching and leaving "hakuri" sitting in front of the command.
    for word_count in range(min(_MAX_MISHEAR_WORDS, 2), 0, -1):
        words = _WORD_RE.findall(stripped)
        if len(words) < word_count:
            continue
        candidate = " ".join(w.lower() for w in words[:word_count])
        if not _looks_like_wake_word(candidate):
            continue

        # Consume up to and including the last matched word, plus trailing punctuation.
        end = 0
        for match in _WORD_RE.finditer(stripped):
            end = match.end()
            word_count -= 1
            if word_count == 0:
                break
        remainder = _LEADING_PUNCTUATION_RE.sub("", stripped[end:])
        if not remainder:
            # Nothing but the name was said — keep the text so the caller can respond to
            # it rather than treating the utterance as empty.
            return stripped, True
        return remainder, True

    return stripped, False
