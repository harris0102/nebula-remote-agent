"""Resolves a SPOKEN description to one on-screen element — or refuses.

The sibling of `engine/app_resolver.py`, and deliberately built to the same shape,
because it is the same problem with a worse failure mode. Launching the wrong app is
visible and closeable; clicking the wrong control is neither. "Delete" and "Details" sit
next to each other in a context menu, and a matcher that takes the top score will
eventually take the wrong one silently.

So the confidence rule is not re-invented here — it is `engine/matching.py`'s, unchanged,
the same thresholds that decide whether a spoken app name is a match:

    RESOLVED   strong and clearly ahead of the runner-up, or plausible with no real
               competition                                            -> click it
    AMBIGUOUS  plausible candidates, no clear winner                   -> ASK the user
    NONE       nothing on screen is close                              -> say so

Two things are specific to screen elements and are handled before scoring begins:

  * **A named control type is a filter, not a hint.** "The settings BUTTON" said out loud
    is a statement that the target is a button. When any button matches, the static text
    that happens to contain the word "Settings" stops being a candidate at all — which
    removes a whole class of false ambiguity rather than trying to out-score it.
  * **Interactive beats static on a tie.** If a button and a label share a name, the user
    meant the button. Clicking a label does nothing, so preferring it is never right.

Everything here is pure: no I/O, no model, no OS. It takes `ScreenElement` values and
returns a decision.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum

from ..platform.base import ScreenElement
from . import matching, screen_context

log = logging.getLogger(__name__)

# How many alternatives a spoken question may offer. Same reasoning as app_resolver's:
# a question listing six controls is unusable by voice; two or three is a real choice.
MAX_QUESTION_CANDIDATES = 3

# Spoken control-type words -> the `ScreenElement.control_type` values they mean. Used
# to filter candidates when the user names a kind of control (see the module docstring).
_SPOKEN_CONTROL_TYPES: dict[str, frozenset[str]] = {
    "button": frozenset({"button", "split button", "app bar button"}),
    "link": frozenset({"hyperlink"}),
    "hyperlink": frozenset({"hyperlink"}),
    "checkbox": frozenset({"check box"}),
    "check box": frozenset({"check box"}),
    "tab": frozenset({"tab item"}),
    "menu": frozenset({"menu", "menu item"}),
    "menu item": frozenset({"menu item"}),
    "field": frozenset({"edit", "combo box"}),
    "box": frozenset({"edit", "combo box", "check box"}),
    "textbox": frozenset({"edit"}),
    "text box": frozenset({"edit"}),
    "dropdown": frozenset({"combo box"}),
    "drop down": frozenset({"combo box"}),
    "list item": frozenset({"list item"}),
    "option": frozenset({"radio button", "menu item", "list item"}),
    "toggle": frozenset({"check box", "button"}),
    "slider": frozenset({"slider"}),
    "icon": frozenset({"button", "image", "graphic"}),
}
_SPOKEN_TYPE_RE = re.compile(
    r"\b(" + "|".join(sorted(_SPOKEN_CONTROL_TYPES, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


class Outcome(str, Enum):
    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"  # plausible candidates exist but none is a clear winner
    NONE = "none"  # nothing on screen is even close


@dataclass(frozen=True)
class ElementResolution:
    outcome: Outcome
    element: ScreenElement | None  # the element to click, when RESOLVED
    candidates: tuple[ScreenElement, ...] = ()  # alternatives, best first
    detail: str = ""  # short human/log explanation of why this outcome

    @property
    def resolved(self) -> bool:
        return self.outcome is Outcome.RESOLVED


def spoken_control_type(description: str) -> frozenset[str] | None:
    """The control types a spoken description names, if it names one.

    Returns the LAST match, because English puts the type noun at the end of the phrase:
    in "the button in the options menu" the head noun is "menu", and matching on the
    first hit would filter to buttons on the strength of a modifier.
    """
    matches = _SPOKEN_TYPE_RE.findall(description)
    if not matches:
        return None
    return _SPOKEN_CONTROL_TYPES[matches[-1].lower()]


def _label_for(element: ScreenElement) -> str:
    return element.label()


def resolve(
    description: str, elements: tuple[ScreenElement, ...]
) -> ElementResolution:
    """Apply the confidence rule to `elements`. Pure — no model, no I/O, no clicking."""
    target = screen_context.normalize_target(description)
    if not target or not elements:
        return ElementResolution(Outcome.NONE, None, (), "empty description or empty screen")

    pool = list(elements)

    wanted_types = spoken_control_type(description)
    if wanted_types:
        typed = [e for e in pool if e.control_type in wanted_types]
        if typed:
            pool = typed

    # Interactive controls first. Not a score adjustment but a genuine preference: if
    # anything actionable matches, a static label with the same text is not what was
    # meant, and leaving it in the pool would manufacture ambiguity out of a duplicate.
    interactive = [e for e in pool if e.interactive]
    if interactive:
        pool = interactive

    # Score through screen_context.relevance (synonyms and per-word readings included) by
    # handing best_match a label that ALREADY reflects that scoring. matching.best_match
    # scores label text directly, so the synonym rescue for "settings" -> "Preferences"
    # has to happen before it, not inside it.
    items = [(element, _label_for(element)) for element in pool if _label_for(element)]
    if not items:
        return ElementResolution(Outcome.NONE, None, (), "no labelled elements on screen")

    scored = sorted(
        (
            (element, label, screen_context.relevance(element, target))
            for element, label in items
        ),
        key=lambda row: (-row[2], not row[0].interactive, row[0].area),
    )

    best_element, best_label, best_score = scored[0]
    runner_up = next(
        (score for element, _, score in scored[1:] if element is not best_element), 0.0
    )
    confidence = matching.decide(best_score, runner_up)

    candidates = tuple(
        element for element, _, score in scored if score >= matching.FLOOR_SCORE
    )[:MAX_QUESTION_CANDIDATES]

    if confidence is matching.Confidence.RESOLVED:
        log.info(
            "element %r -> %r (%s, score %.1f, runner-up %.1f)",
            target, best_label, best_element.control_type, best_score, runner_up,
        )
        return ElementResolution(
            Outcome.RESOLVED,
            best_element,
            candidates or (best_element,),
            f"clear match at {best_score:.0f}",
        )

    if confidence is matching.Confidence.AMBIGUOUS:
        top = ", ".join(f"{label} ({score:.0f})" for _, label, score in scored[:3])
        log.info("element %r ambiguous — not clicking. top: %s", target, top)
        return ElementResolution(
            Outcome.AMBIGUOUS, None, candidates, f"no clear winner ({top})"
        )

    log.info("element %r matched nothing among %d on-screen element(s)", target, len(items))
    return ElementResolution(Outcome.NONE, None, (), "nothing on screen is close")


def clarifying_question(description: str, resolution: ElementResolution) -> str:
    """What to ASK when the rule declined.

    Only strongly-scoring alternatives are named, for the same reason app_resolver only
    names strong ones: reading back three controls that reached the candidate list on
    noise ("did you mean Seek slider, Subtitles, or Share?" for "settings") is not a
    question, it is a list of things the user did not say. When nothing scores well, the
    true and useful answer is that it isn't there.
    """
    target = screen_context.normalize_target(description)
    named = [
        element.label()
        for element in resolution.candidates[:MAX_QUESTION_CANDIDATES]
        if screen_context.relevance(element, target) >= matching.STRONG_SCORE
    ]
    if resolution.outcome is not Outcome.AMBIGUOUS or not named:
        return f"I can't see anything called {description} on screen."
    if len(named) == 1:
        return f"I'm not sure — did you mean {named[0]}?"
    return f"Did you mean {', '.join(named[:-1])}, or {named[-1]}?"


def not_found_message(description: str, window_title: str = "") -> str:
    """What to SAY when nothing on screen matches. Names the window, because the usual
    cause is that the intended app simply isn't the one in front."""
    if window_title:
        return (
            f"I can't see anything called {description} in {window_title}. "
            "Is it on a different window?"
        )
    return f"I can't see anything called {description} on screen."
