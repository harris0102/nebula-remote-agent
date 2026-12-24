"""Resolves a SPOKEN application name to a concrete installed app — cheapest layer
first, the model only when the cheap layers genuinely can't decide.

    1. EXACT      the spoken name is what the app is called -> done, no scoring at all
    2. FUZZY      engine/matching.py's scorer + confidence rule -> done IF the winner is
                  unambiguous ("whazzap" -> WhatsApp; "chrome" -> Google Chrome)
    3. ESCALATE   otherwise hand the top candidates to the LLM, or ask the user
                  ("open my code editor" -> Visual Studio Code; "open team" -> ?)

Ordering matters for latency (a local model call is ~1.5-5s; steps 1-2 are microseconds)
but the confidence rule in step 2 is what matters for CORRECTNESS, and it is deliberately
not this module's own invention — see engine/matching.py, which owns the thresholds and
the reasoning behind them. The rule this module exists to enforce is simply: **a
near-miss is not a match.** If "teams" scores 90 against Microsoft Teams and 80 against
Steam, that is not a clear winner, it is a question — and asking costs the user two
seconds while guessing wrong launches the wrong application.

This module is OS-agnostic (agent/CLAUDE.md's portability boundary): it consumes
`AppEntry` values from `PlatformController.app_catalog()` and never inspects a target,
which may be an .exe path on one OS and an AppUserModelID on another.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum

from ..platform.base import AppEntry
from . import matching

log = logging.getLogger(__name__)

# How many options an escalation offers. Enough for the LLM to find a semantic match
# ("code editor" -> "Visual Studio Code") without burning context on the whole catalog —
# uncached prompt eval is slow on this hardware (engine/ollama_client.py).
MAX_ESCALATION_CANDIDATES = 12

# How many options a QUESTION to the user offers. A spoken question listing twelve apps
# is unusable; two or three is a real choice.
MAX_QUESTION_CANDIDATES = 3


class Outcome(str, Enum):
    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"  # plausible candidates exist but none is a clear winner
    NONE = "none"  # nothing in the catalog is even close


@dataclass(frozen=True)
class AppResolution:
    outcome: Outcome
    entry: AppEntry | None  # the app to launch, when RESOLVED
    candidates: tuple[AppEntry, ...] = ()  # escalation options, best first
    detail: str = ""  # short human/log explanation of why this outcome
    # What the model proposed but wasn't trusted enough to launch unasked — surfaced to
    # the user as a question instead (see `pick_is_plausible`).
    suggestion: AppEntry | None = None

    @property
    def resolved(self) -> bool:
        return self.outcome is Outcome.RESOLVED


# Filler a spoken app phrase carries that a real app name never does. Stripped before
# matching so "open the spotify app" scores as "spotify" rather than losing points to
# three words that mean nothing. Kept separate from platform/windows.py's own copy of
# this idea because this layer must work for any controller, not just Windows.
_PREFIXES = ("the ", "my ", "a ", "an ")
_SUFFIXES = (" app", " application", " program", " please")


def normalize_spoken_app_name(name: str) -> str:
    text = " ".join(name.strip().lower().split())
    changed = True
    while changed:  # "my spotify app" needs both ends stripped
        changed = False
        for prefix in _PREFIXES:
            if text.startswith(prefix):
                text, changed = text.removeprefix(prefix), True
        for suffix in _SUFFIXES:
            if text.endswith(suffix):
                text, changed = text.removesuffix(suffix), True
    return text.strip()


def resolve(name: str, catalog: tuple[AppEntry, ...]) -> AppResolution:
    """Layers 1 and 2 — pure, synchronous, no model and no I/O.

    Returns AMBIGUOUS (with candidates) rather than a best guess whenever the confidence
    rule declines; the caller decides whether to escalate to the LLM or ask the user.
    """
    spoken = normalize_spoken_app_name(name)
    if not spoken or not catalog:
        return AppResolution(Outcome.NONE, None, (), "empty name or empty catalog")

    items = [(entry, entry.name) for entry in catalog]
    result = matching.best_match(spoken, items)

    if result.confidence is matching.Confidence.RESOLVED and result.best is not None:
        log.info(
            "app %r -> %r (score %.1f, source=%s)",
            spoken, result.best.item.name, result.best.score, result.best.item.source,
        )
        return AppResolution(
            Outcome.RESOLVED,
            result.best.item,
            (result.best.item,),
            f"clear match at {result.best.score:.0f}",
        )

    # Not decidable. Build the escalation shortlist from the UNFILTERED ranking — a
    # phrase like "my code editor" matches no app name well, so the floor-filtered
    # candidate list would be empty or misleading, and the whole point of escalating is
    # that something else gets to look at the real options.
    ranked = matching.top_candidates(spoken, items, limit=MAX_ESCALATION_CANDIDATES)
    candidates = tuple(scored.item for scored in ranked)

    if result.confidence is matching.Confidence.AMBIGUOUS:
        top = ", ".join(f"{s.item.name} ({s.score:.0f})" for s in ranked[:3])
        log.info("app %r ambiguous — not guessing. top: %s", spoken, top)
        return AppResolution(Outcome.AMBIGUOUS, None, candidates, f"no clear winner ({top})")

    log.info("app %r matched nothing in a %d-entry catalog", spoken, len(catalog))
    return AppResolution(Outcome.NONE, None, candidates, "no plausible match")


def clarifying_question(name: str, resolution: AppResolution) -> str:
    """The question to ask when even the LLM couldn't pick.

    An alternative is only worth offering if it is genuinely a candidate for what was
    said. Two filters apply:

      * A NONE resolution names nothing. It still CARRIES candidates — `resolve` fills
        them from the unfiltered ranking so the LLM has something to look at — but those
        are the least-bad rows of a list where nothing matched, and reading them back
        ("did you mean Spotify, WhatsApp, or Visual Studio Code?" for "xyzzy") would be
        noise dressed up as a question.
      * Even in an AMBIGUOUS resolution, only strongly-scoring names are offered. Live
        testing on a machine with no Steam installed produced "did you mean System
        Configuration, System Information, or Microsoft Teams?" for "open steam" — three
        entries that reached the candidate list on phonetic near-misses in the 70s.
        "I couldn't find an app called steam" is the true answer there, and the useful
        one: it tells the user the app isn't installed instead of implying they
        misspoke.
    """
    spoken = normalize_spoken_app_name(name)
    named = [
        entry.name
        for entry in resolution.candidates[:MAX_QUESTION_CANDIDATES]
        if matching.score(spoken, entry.name) >= matching.STRONG_SCORE
    ]
    if resolution.outcome is not Outcome.AMBIGUOUS or not named:
        return f"I couldn't find an app called {name}. What's it actually called?"
    if len(named) == 1:
        return f"I'm not sure — did you mean {named[0]}?"
    return f"Did you mean {', '.join(named[:-1])}, or {named[-1]}?"


# Category nouns that turn a spoken phrase from a NAME into a DESCRIPTION. The
# distinction decides how much freedom the model gets on the escalation rung, and it is
# the only thing that reliably separates two cases similarity scores cannot (see
# `is_description` below).
_CATEGORY_NOUNS = frozenset({
    "app", "application", "program", "software", "tool", "client",
    "browser", "editor", "player", "viewer", "reader", "terminal", "console",
    "ide", "spreadsheet", "wordprocessor", "notes", "notepad", "messenger",
    "chat", "email", "mail", "calendar", "calculator", "recorder", "downloader",
    "manager", "explorer", "launcher", "store", "game", "games",
})

# How plausible a model's pick must look when the user NAMED an app (see below).
_NAMED_PICK_MIN_SCORE = matching.MODERATE_SCORE


def is_description(spoken: str) -> bool:
    """True if `spoken` DESCRIBES a kind of app rather than NAMING one.

    This is the line between "open my music player" and "open steam", and it decides how
    far the model is allowed to reach on the escalation rung:

      * A **description** is an invitation to reason semantically. Nothing is called "my
        music player", so no similarity score can ever resolve it — that is exactly what
        the model is for, and its answer has to be taken on trust because there is no
        textual evidence to check it against.
      * A **name** is a claim about what something is called. If it doesn't match an
        installed app, the honest answer is "you don't have that", NOT a different
        application the model free-associated to. Live testing found llama3.2:3b
        answering "open steam" — on a machine with no Steam — with "Avast Secure
        Browser", which is precisely the confidently-wrong action this whole design
        exists to prevent.

    Scores cannot make this distinction: "music player" scores 33 against Spotify (a
    good answer) and "steam" scores 54 against Avast Secure Browser (a bad one). The
    grammar of the request can.
    """
    words = [w.strip(".,!?'\"") for w in spoken.lower().split()]
    return any(word in _CATEGORY_NOUNS for word in words)


def pick_is_plausible(spoken: str, chosen: AppEntry) -> bool:
    """Whether a model's chosen app may be launched without asking first.

    A description gets the benefit of the doubt; a name has to survive a sanity check
    against what was actually said. See `is_description` for why the two differ.
    """
    if is_description(spoken):
        return True
    return matching.score(spoken, chosen.name) >= _NAMED_PICK_MIN_SCORE


def not_installed_message(name: str, suggestion: AppEntry | None = None) -> str:
    """What to say when a NAMED app isn't here. Mentions the model's suggestion as a
    question rather than acting on it — the user can confirm in one word, and a wrong
    guess costs them a launched application they have to notice and close."""
    if suggestion is not None:
        return (
            f"I couldn't find an app called {name} — did you mean {suggestion.name}?"
        )
    return f"I couldn't find an app called {name}. What's it actually called?"


def find_by_name(catalog: tuple[AppEntry, ...], name: str) -> AppEntry | None:
    """Exact (case-insensitive) catalog lookup — used to turn an LLM's chosen NAME back
    into the entry whose target actually launches it. The model returns a name from the
    list it was shown; it never sees or invents a launch target."""
    wanted = name.strip().lower()
    for entry in catalog:
        if entry.name.strip().lower() == wanted:
            return entry
    return None
