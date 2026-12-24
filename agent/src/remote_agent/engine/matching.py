"""Fuzzy matching with an explicit CONFIDENCE RULE — the shared decision layer behind
app resolution (engine/app_resolver.py) and partial filename matching
(engine/file_resolver.py).

The matcher is the easy half. The half that matters is deciding whether a match is good
enough to ACT on, because the failure mode being designed against is not "no match
found" — it's confidently doing the wrong thing. A user saying "Teams" and getting Steam
launched is worse than being asked "did you mean Teams or Steam?", and a plain
"highest score wins" matcher produces exactly that: on this codebase's own scorer,
"teams" scores 90 against "Microsoft Teams" and 80 against "Steam" — a real but narrow
gap that a top-1 rule would silently spend.

So a decision needs BOTH an absolute and a relative justification:

  RESOLVED  the winner is strong on its own AND clearly ahead of the runner-up
            (score >= STRONG_SCORE and margin >= STRONG_MARGIN)
            ... or it is merely plausible but the field is not close at all
            (score >= MODERATE_SCORE and margin >= MODERATE_MARGIN)
  AMBIGUOUS anything else that still has plausible candidates (score >= FLOOR_SCORE) —
            the caller escalates (to the LLM, or to the user), never guesses
  NONE      nothing crosses FLOOR_SCORE — say so honestly

The second RESOLVED clause is what lets a badly-mangled word still land: Whisper's
"whazzap" scores only ~77 against "WhatsApp", but the runner-up is under 20, so there is
nothing to be ambiguous *between*. The first clause is what stops the Teams/Steam case:
90 is a strong score, but an 10-point margin over a live alternative is not clearance,
so it escalates rather than guessing. Both numbers are exercised directly in
tests/test_matching.py against those exact cases.

Scoring combines three channels and takes the best, because a spoken name can be wrong
in three different ways and any one of them alone leaves a real gap:
  * `WRatio` — rapidfuzz's general-purpose textual scorer (handles word order, partial
    containment, length differences: "chrome" vs "Google Chrome")
  * compacted `ratio` — punctuation/space-insensitive ("what's app" vs "WhatsApp")
  * phonetic `ratio` (engine/phonetics.py), discounted slightly so a genuine textual
    match always outranks a merely sound-alike one — this is the channel that rescues
    Whisper manglings ("whazzap" -> "WhatsApp")
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from rapidfuzz import fuzz

from .phonetics import phonetic_key

# --- the confidence rule's constants (see module docstring) ---
STRONG_SCORE = 85.0
STRONG_MARGIN = 8.0
MODERATE_SCORE = 62.0
MODERATE_MARGIN = 25.0
FLOOR_SCORE = 55.0

# Sound-alike matches are discounted so an equally-scoring textual match always wins.
_PHONETIC_WEIGHT = 0.9

_COMPACT_RE = re.compile(r"[^a-z0-9]+")

# Very short candidates score spuriously well against much longer queries: every scorer
# here rewards a shared letter or two, and a two-letter name has little else to be wrong
# about. On this machine's real catalog the App Paths stems "py", "wab" and "wt" all
# scored 60 against "whazzap" — noise, but noise sitting in the runner-up slot, which is
# exactly where the confidence rule reads its evidence from. A tiny name is only a
# credible match for something of comparable size (or an exact hit, handled before any
# scoring happens at all).
_TINY_LABEL_LEN = 3
_TINY_LABEL_RATIO = 2.0


def _compact(text: str) -> str:
    return _COMPACT_RE.sub("", text.lower())


def score(query: str, candidate: str) -> float:
    """Similarity of `query` to `candidate` on a 0-100 scale (see module docstring for
    the three channels). Pure and deterministic — no I/O, no model."""
    q, c = query.strip().lower(), candidate.strip().lower()
    if not q or not c:
        return 0.0
    if q == c:
        return 100.0

    cq, cc = _compact(q), _compact(c)
    if cq and cc:
        shorter, longer = sorted((len(cq), len(cc)))
        if shorter <= _TINY_LABEL_LEN and longer > shorter * _TINY_LABEL_RATIO:
            return 0.0

    textual = fuzz.WRatio(q, c)
    compact = fuzz.ratio(cq, cc)
    phonetic = fuzz.ratio(phonetic_key(q), phonetic_key(c)) * _PHONETIC_WEIGHT
    return max(textual, compact, phonetic)


class Confidence(str, Enum):
    RESOLVED = "resolved"  # act on it
    AMBIGUOUS = "ambiguous"  # plausible candidates, but no clear winner — escalate
    NONE = "none"  # nothing plausible at all


@dataclass(frozen=True)
class Scored[T]:
    item: T
    label: str  # the string that was matched against (for prompts/questions)
    score: float


@dataclass(frozen=True)
class MatchResult[T]:
    confidence: Confidence
    best: Scored[T] | None  # populated for RESOLVED, and for AMBIGUOUS as candidates[0]
    candidates: tuple[Scored[T], ...] = ()  # best-first, already filtered to >= FLOOR

    @property
    def resolved(self) -> bool:
        return self.confidence is Confidence.RESOLVED


def decide(best: float, runner_up: float) -> Confidence:
    """The confidence rule itself, as a pure function of two scores.

    Public because it is the rule, not an implementation detail: `best_match` applies it
    to a list it scored itself, while engine/element_resolver.py scores on-screen labels
    through its own synonym-aware scorer (a button reading "Preferences" has to be able
    to win for a spoken "settings") and then applies THIS to the result. One definition,
    two callers — which is the point, since the whole design rests on those thresholds
    being the same everywhere.
    """
    margin = best - runner_up
    if best >= STRONG_SCORE and margin >= STRONG_MARGIN:
        return Confidence.RESOLVED
    if best >= MODERATE_SCORE and margin >= MODERATE_MARGIN:
        return Confidence.RESOLVED
    if best >= FLOOR_SCORE:
        return Confidence.AMBIGUOUS
    return Confidence.NONE


def best_match[T](
    query: str,
    items: list[tuple[T, str]],
    *,
    max_candidates: int = 5,
) -> MatchResult[T]:
    """Applies the confidence rule to `items` (each an `(item, label)` pair — the label
    is what gets scored and what a follow-up question would quote back).

    An EXACT (case-insensitive) label match short-circuits to RESOLVED regardless of
    margin: if the user said precisely what something is called, there is nothing to be
    uncertain about — this is the "exact match" layer of the resolution ladder, and it's
    why "steam" opens Steam even with "Microsoft Teams" sitting nearby in the catalog.
    """
    if not query.strip() or not items:
        return MatchResult(Confidence.NONE, None)

    q = query.strip().lower()
    exact = [(item, label) for item, label in items if label.strip().lower() == q]
    if exact:
        item, label = exact[0]
        return MatchResult(
            Confidence.RESOLVED,
            Scored(item, label, 100.0),
            (Scored(item, label, 100.0),),
        )

    scored = sorted(
        (Scored(item, label, score(q, label)) for item, label in items),
        key=lambda s: (-s.score, s.label),
    )
    best = scored[0]

    # The runner-up must be a DIFFERENT item, not merely the next row. The same thing
    # can legitimately appear more than once in `items`: engine/file_resolver.py scores
    # every file under both its full name and its stem, and a catalog can list one app
    # twice. Taking `scored[1]` blindly would then compare the winner against ITSELF,
    # collapse the margin to nearly zero, and report a perfectly clear match as
    # ambiguous — the confidence rule firing on an artifact of how the list was built
    # rather than on any real competition.
    runner_up = next((s.score for s in scored[1:] if s.item != best.item), 0.0)
    confidence = decide(best.score, runner_up)

    # Deduplicate the candidate list for the same reason: one file offered twice is not
    # a choice between two.
    seen: list[T] = []
    candidates: list[Scored[T]] = []
    for s in scored:
        if s.score < FLOOR_SCORE or s.item in seen:
            continue
        seen.append(s.item)
        candidates.append(s)
        if len(candidates) >= max_candidates:
            break

    if confidence is Confidence.NONE:
        return MatchResult(Confidence.NONE, None, ())
    return MatchResult(confidence, best, tuple(candidates) or (best,))


def top_candidates[T](
    query: str, items: list[tuple[T, str]], *, limit: int = 12
) -> tuple[Scored[T], ...]:
    """The `limit` best-scoring items, best first, WITHOUT the FLOOR_SCORE filter.

    `best_match` deliberately discards weak candidates because it is deciding whether to
    act. This is for the escalation path instead, where the caller has already accepted
    that it can't decide and is handing the choice to the LLM or the user — there, a
    too-short list is the bigger risk. "open my code editor" scores badly against every
    literal app name (nothing is *called* "code editor"), so the only way the LLM can
    map it to Visual Studio Code is by being shown Visual Studio Code at all.
    """
    if not query.strip() or not items:
        return ()
    q = query.strip().lower()
    scored = sorted(
        (Scored(item, label, score(q, label)) for item, label in items),
        key=lambda s: (-s.score, s.label),
    )
    return tuple(scored[:limit])
