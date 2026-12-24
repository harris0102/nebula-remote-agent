"""Turning "everything on screen" into the twenty things worth spending tokens on.

`PlatformController.get_screen_elements()` reports faithfully — containers, decorative
panes, duplicates, static text, the lot. A real browser window is 58 elements after
Windows' own control-view pruning, and a rich desktop app several hundred. Handing that
to the model is not an option, and the reason is arithmetic rather than taste:

    uncached prompt eval on this hardware  ~45 tok/s (llama3.2:3b) · ~15 tok/s (qwen3:8b)
    400 tokens of screen data              ~9s (3B) · ~27s (8B) BEFORE the first output token

Nine seconds of silence before the agent starts answering is a broken voice assistant, so
filtering is not an optimization here, it is the feature working at all. This module is
where that happens, and it is deliberately OS-agnostic: the same policy must apply to
whatever a future `linux.py` reports, and it must be testable without a desktop.

The layers, in order (`filter_elements`):

  1. STRUCTURAL   drop what cannot be meant: invisible, disabled, zero-area, off the
                  screen, unnamed non-interactive, decorative container types, and
                  exact duplicates.
  2. PRIORITIZE   interactive controls outrank static text. A button named "Settings" is
                  what "click settings" means; a paragraph containing the word settings
                  is not.
  3. RELEVANCE    score what survives against the command, KEEPING NEAR-MISSES — the
                  user says "settings", the button says "Preferences". A pure similarity
                  filter deletes exactly that case (they score ~28 against each other),
                  so relevance also consults a small synonym table and never drops an
                  interactive element while there is room for it.
  4. CAP          ~20 elements. When truncating, interactive ones stay.
  5. WIDEN        if what is left contains nothing plausibly matching the command, redo
                  the whole thing with the structural rules relaxed rather than handing
                  back a confident-looking list of the wrong things. Widening is how this
                  module says "I'm not sure" — the alternative is a guess.

Nothing here decides to CLICK anything; that is `engine/element_resolver.py`, under the
same confidence rule as app and file resolution. This module only decides what gets
looked at.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from ..platform.base import ScreenElement, ScreenInfo, ScreenSnapshot
from . import matching

log = logging.getLogger(__name__)

# The cap. ~20 elements renders to roughly 120-200 tokens of context (see
# `estimate_tokens`), i.e. ~3-4s of prompt eval on the 3B — the most that can be spent
# on "what's on screen" before the agent stops feeling responsive.
DEFAULT_MAX_ELEMENTS = 20

# Below this, an element is not a plausible reading of the command and the filtered set
# counts as having found nothing — which triggers widening rather than a guess.
PLAUSIBLE_SCORE = 55.0

# A near-miss worth keeping when the list has to be cut. Deliberately far below
# `PLAUSIBLE_SCORE`: this is the "settings"/"Preferences" threshold, where the right
# answer scores badly on text alone and is rescued by the synonym table below.
NEAR_MISS_SCORE = 35.0

# Never cut the list below this many interactive elements, however badly they score. A
# command can name something by a word that appears nowhere on screen ("click the thing
# that saves it"), and the model can only find it if it is shown something.
MIN_INTERACTIVE_KEPT = 6

# How much bigger than the screen an element may be before it is treated as a container
# rather than a control. Full-window panes and document roots match this.
_CONTAINER_AREA_FRACTION = 0.85

# Structure, not content. These types exist to hold other elements; a user never refers
# to one. Dropped unless they are BOTH named and interactive (a "group" that is really a
# clickable card in a Chromium UI is a real thing, and this is how it survives).
_DECORATIVE_TYPES = frozenset({
    "pane", "group", "custom", "image", "graphic", "separator", "thumb", "title bar",
    "scroll bar", "tool tip", "window", "region", "generic", "unknown", "status bar",
    "tool bar", "menu bar", "header", "document", "data grid", "table", "list", "tree",
    "tab", "spinner", "progress bar",
})

# Types that are interactive but whose NAME is usually machine noise rather than a label
# a user would say. Kept, but never allowed to crowd out a properly-labelled control.
_LOW_VALUE_TYPES = frozenset({"slider", "scroll bar", "progress bar"})

# Words that mean the same thing to a user and nothing to a similarity scorer. This
# table is the entire answer to "the user says settings, the button says Preferences":
# no amount of fuzzy matching connects those two strings (they score ~28), and no local
# model call is affordable just to notice they are the same idea.
#
# Kept small and UI-generic on purpose. It is a synonym table for *interface vocabulary*,
# not a thesaurus — every entry is a pair of words that label the same control in real
# software, and adding domain words here would start creating matches that aren't real.
_SYNONYMS: tuple[frozenset[str], ...] = (
    frozenset({"settings", "preferences", "options", "configuration", "config", "setup"}),
    frozenset({"close", "exit", "quit", "dismiss", "cancel"}),
    frozenset({"ok", "okay", "accept", "confirm", "apply", "yes", "done"}),
    frozenset({"search", "find", "look up", "query", "filter"}),
    frozenset({"back", "previous", "return", "undo"}),
    frozenset({"next", "forward", "continue", "proceed"}),
    frozenset({"save", "store", "keep", "download"}),
    frozenset({"delete", "remove", "discard", "trash", "clear"}),
    frozenset({"new", "create", "add", "compose", "plus"}),
    frozenset({"menu", "more", "options", "overflow"}),
    frozenset({"play", "start", "resume", "watch"}),
    frozenset({"pause", "stop", "halt"}),
    frozenset({"account", "profile", "sign in", "log in", "login", "user"}),
    frozenset({"send", "submit", "post", "publish"}),
    frozenset({"edit", "modify", "change", "rename"}),
    frozenset({"help", "support", "about", "info"}),
    frozenset({"refresh", "reload", "update", "sync"}),
    frozenset({"volume", "sound", "audio", "mute"}),
    frozenset({"fullscreen", "full screen", "maximize", "expand"}),
    frozenset({"minimize", "collapse", "hide", "shrink"}),
)

# Filler in a spoken target that no on-screen label ever carries.
_TARGET_NOISE_RE = re.compile(
    r"\b(please|the|a|an|my|this|that|on|onto|for|me|now|button|icon|link|tab|menu item|"
    r"item|option|control|field|box|checkbox|thing|one)\b",
    re.IGNORECASE,
)
_CLICK_VERB_RE = re.compile(
    r"^\s*(?:click|press|tap|hit|select|choose|push|open|activate)(?:\s+on)?\s+",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FilterStats:
    """Why the list came out the size it did — for logging, tests, and the benchmark.

    Kept as real counts rather than a debug string because the filtering layers are the
    part of this feature most likely to be tuned later, and "which layer dropped it" is
    the only question worth asking when a control the user can see doesn't appear.
    """

    total: int = 0
    dropped_invisible: int = 0
    dropped_disabled: int = 0
    dropped_offscreen: int = 0
    dropped_decorative: int = 0
    dropped_unnamed: int = 0
    dropped_duplicate: int = 0
    dropped_irrelevant: int = 0
    dropped_truncated: int = 0
    kept_interactive: int = 0
    kept_static: int = 0


@dataclass(frozen=True)
class FilterResult:
    elements: tuple[ScreenElement, ...]
    stats: FilterStats = field(default_factory=FilterStats)
    widened: bool = False  # structural rules were relaxed because nothing looked plausible
    best_score: float = 0.0  # relevance of the best element to the command, 0 if no command

    @property
    def plausible(self) -> bool:
        return self.best_score >= PLAUSIBLE_SCORE


# ---------------------------------------------------------------------------
# Relevance
# ---------------------------------------------------------------------------


def normalize_target(text: str) -> str:
    """A spoken click target reduced to the words a label could plausibly contain.

    "click on the settings button please" -> "settings". Runs before scoring so a
    perfectly good match isn't diluted by five words that appear on no button anywhere.
    """
    stripped = _CLICK_VERB_RE.sub("", text.strip())
    stripped = _TARGET_NOISE_RE.sub(" ", stripped)
    stripped = re.sub(r"[^\w\s'-]+", " ", stripped)
    return " ".join(stripped.split()).strip().lower()


def _synonyms_of(text: str) -> set[str]:
    """Every UI-vocabulary word that means the same as something in `text`."""
    words = set(text.lower().split())
    phrase = text.lower().strip()
    out: set[str] = set()
    for group in _SYNONYMS:
        if phrase in group or (words & group):
            out |= group
    return out - words


def relevance(element: ScreenElement, target: str) -> float:
    """How well `element` answers `target`, 0-100.

    Three readings are taken and the best wins, because a label can relate to what was
    said in three different ways:
      * the whole label against the whole target ("Settings" vs "settings")
      * the label against a synonym of the target ("Preferences" vs settings->preferences)
      * the label against any single word of the target, so a long spoken phrase still
        matches a one-word button
    """
    label = element.label()
    if not label or not target:
        return 0.0

    best = matching.score(target, label)

    for synonym in _synonyms_of(target):
        best = max(best, matching.score(synonym, label))
        if best >= 100.0:
            return 100.0

    for word in target.split():
        if len(word) < 3:
            continue
        best = max(best, matching.score(word, label))

    return best


# ---------------------------------------------------------------------------
# The layers
# ---------------------------------------------------------------------------


def _is_decorative(element: ScreenElement) -> bool:
    if element.control_type not in _DECORATIVE_TYPES:
        return False
    # A named, interactive "group" is a real clickable card in Chromium/Electron UIs.
    return not (element.interactive and element.name)


def _structural_pass(
    elements: tuple[ScreenElement, ...],
    screen: ScreenInfo | None,
    stats: dict[str, int],
    *,
    relaxed: bool,
) -> list[ScreenElement]:
    """Layer 1. `relaxed` is the widening mode: it keeps disabled controls, unnamed
    interactive ones, and decorative-but-named containers, because when the strict pass
    found nothing plausible the honest next move is to look at MORE, not to guess from
    less."""
    screen_area = (screen.width * screen.height) if screen else 0
    kept: list[ScreenElement] = []
    seen: set[tuple[str, str, int, int, int, int]] = set()

    for element in elements:
        if not element.visible or element.width <= 0 or element.height <= 0:
            stats["dropped_invisible"] += 1
            continue

        if not element.enabled and not relaxed:
            stats["dropped_disabled"] += 1
            continue

        if screen is not None:
            fully_outside = (
                element.right <= 0
                or element.bottom <= 0
                or element.left >= screen.width
                or element.top >= screen.height
            )
            if fully_outside:
                stats["dropped_offscreen"] += 1
                continue
            # A rectangle covering essentially the whole screen is a container, not a
            # control — even when it is technically "interactive" (document roots and
            # web page bodies routinely are).
            if screen_area and element.area >= _CONTAINER_AREA_FRACTION * screen_area:
                stats["dropped_decorative"] += 1
                continue

        if _is_decorative(element) and not relaxed:
            stats["dropped_decorative"] += 1
            continue

        # An unnamed control is unaddressable by voice: there is no word the user could
        # say that would pick it. Kept only when widening, where its position and type
        # may still be the answer.
        label = element.label()
        if not label and not (relaxed and element.interactive):
            stats["dropped_unnamed"] += 1
            continue

        key = (
            label.lower(), element.control_type,
            element.left, element.top, element.right, element.bottom,
        )
        if key in seen:
            stats["dropped_duplicate"] += 1
            continue
        seen.add(key)
        kept.append(element)

    return _drop_wrapper_duplicates(kept, stats)


def _drop_wrapper_duplicates(
    elements: list[ScreenElement], stats: dict[str, int]
) -> list[ScreenElement]:
    """Accessibility trees routinely publish the same control several times: a Button
    named "Settings" wrapping a Text named "Settings" wrapping an Image named "Settings".
    Three rows, one thing, and — worse — three rows that look to a confidence rule like
    genuine ambiguity between three candidates. Keep the interactive one; failing that,
    the smallest, which is the actual control rather than its container.
    """
    by_label: dict[str, list[ScreenElement]] = {}
    for element in elements:
        by_label.setdefault(element.label().lower(), []).append(element)

    keep: set[int] = set()
    for group in by_label.values():
        if len(group) == 1:
            keep.add(id(group[0]))
            continue
        interactive = [e for e in group if e.interactive]
        pool = interactive or group
        best = min(pool, key=lambda e: (e.area if e.area else 1 << 30))
        keep.add(id(best))
        stats["dropped_duplicate"] += len(group) - 1

    return [e for e in elements if id(e) in keep]


def _rank(
    elements: list[ScreenElement], target: str
) -> list[tuple[ScreenElement, float]]:
    """Layers 2 + 3 combined into one ordering: interactive first, then by relevance to
    the command, then by a stable tiebreak.

    They are combined rather than applied in sequence because they are not independent —
    the whole point of prioritizing interactive controls is that it must survive the
    relevance sort, and sorting twice would let a highly-scoring paragraph of static text
    displace the button the user actually meant.
    """
    scored = [
        (element, relevance(element, target) if target else 0.0) for element in elements
    ]
    scored.sort(
        key=lambda pair: (
            not pair[0].interactive,
            pair[0].control_type in _LOW_VALUE_TYPES,
            -pair[1],
            pair[0].area,
            pair[0].label().lower(),
        )
    )
    return scored


def _apply_cap(
    scored: list[tuple[ScreenElement, float]],
    max_elements: int,
    target: str,
    stats: dict[str, int],
) -> list[ScreenElement]:
    """Layers 3 (the dropping half) + 4.

    Relevance only ever REMOVES anything once the list is over the cap — under it,
    showing a near-miss costs a few tokens and might be the answer. Over it, weak static
    text goes first and interactive controls are protected down to
    `MIN_INTERACTIVE_KEPT`, so truncation can never leave the model with a screen full of
    prose and no buttons.
    """
    if len(scored) <= max_elements:
        return [element for element, _ in scored]

    interactive = [(e, s) for e, s in scored if e.interactive]
    static = [(e, s) for e, s in scored if not e.interactive]

    if target:
        relevant_interactive = [(e, s) for e, s in interactive if s >= NEAR_MISS_SCORE]
        if len(relevant_interactive) >= MIN_INTERACTIVE_KEPT:
            stats["dropped_irrelevant"] += len(interactive) - len(relevant_interactive)
            interactive = relevant_interactive
        static = [(e, s) for e, s in static if s >= NEAR_MISS_SCORE]

    kept = interactive[:max_elements]
    room = max_elements - len(kept)
    if room > 0:
        kept += static[:room]

    stats["dropped_truncated"] += len(scored) - len(kept)
    return [element for element, _ in kept]


def filter_elements(
    elements: tuple[ScreenElement, ...],
    *,
    command: str | None = None,
    screen: ScreenInfo | None = None,
    max_elements: int = DEFAULT_MAX_ELEMENTS,
) -> FilterResult:
    """Run every layer. See the module docstring for what each one is for.

    `command` is optional: with one, the result is the screen as it relates to that
    request; without one ("what's on my screen"), it is simply the most addressable
    things visible, which is the right answer to a question with no target.
    """
    target = normalize_target(command) if command else ""
    result = _filter_once(elements, target, screen, max_elements, relaxed=False)

    # Layer 5. Only widening when a command was actually given: with no target there is
    # nothing to be implausible about, and re-running would just add noise.
    if target and not result.plausible:
        widened = _filter_once(
            elements, target, screen, max_elements + max_elements // 2, relaxed=True
        )
        log.info(
            "screen filter widened for %r (strict best=%.0f, widened best=%.0f)",
            target, result.best_score, widened.best_score,
        )
        return FilterResult(
            elements=widened.elements,
            stats=widened.stats,
            widened=True,
            best_score=max(widened.best_score, result.best_score),
        )
    return result


def _filter_once(
    elements: tuple[ScreenElement, ...],
    target: str,
    screen: ScreenInfo | None,
    max_elements: int,
    *,
    relaxed: bool,
) -> FilterResult:
    counters: dict[str, int] = {
        "dropped_invisible": 0, "dropped_disabled": 0, "dropped_offscreen": 0,
        "dropped_decorative": 0, "dropped_unnamed": 0, "dropped_duplicate": 0,
        "dropped_irrelevant": 0, "dropped_truncated": 0,
    }

    survivors = _structural_pass(elements, screen, counters, relaxed=relaxed)
    scored = _rank(survivors, target)
    best_score = max((score for _, score in scored), default=0.0)
    kept = _apply_cap(scored, max_elements, target, counters)

    stats = FilterStats(
        total=len(elements),
        kept_interactive=sum(1 for e in kept if e.interactive),
        kept_static=sum(1 for e in kept if not e.interactive),
        **counters,
    )
    return FilterResult(elements=tuple(kept), stats=stats, widened=relaxed, best_score=best_score)


# ---------------------------------------------------------------------------
# Rendering — what the model and the user actually see
# ---------------------------------------------------------------------------

# Long labels are usually a whole paragraph published as one accessible name (a video
# title, a tooltip). The first few words identify it; the rest is pure token cost.
_MAX_LABEL_CHARS = 60


def _short(label: str) -> str:
    label = " ".join(label.split())
    if len(label) <= _MAX_LABEL_CHARS:
        return label
    return label[: _MAX_LABEL_CHARS - 1].rstrip() + "…"


def render_for_model(
    elements: tuple[ScreenElement, ...], window_title: str = ""
) -> str:
    """The screen as a context block for the planner, in as few tokens as it can be said.

    One line per element, `type "label"`, interactive ones first (the ordering the filter
    already established, preserved deliberately — the model reads top-down and the useful
    things should be at the top). No coordinates: the model never needs them, it names an
    element and `click_element` resolves it, and four numbers per row would roughly double
    the block for information nothing consumes.
    """
    if not elements:
        return ""
    lines = [f'Screen — window "{_short(window_title)}":'] if window_title else ["Screen:"]
    for element in elements:
        label = _short(element.label())
        if not label:
            continue
        suffix = "" if element.enabled else " (disabled)"
        lines.append(f'- {element.control_type} "{label}"{suffix}')
    return "\n".join(lines)


def describe_for_user(snapshot: ScreenSnapshot, elements: tuple[ScreenElement, ...]) -> str:
    """A spoken answer to "what's on my screen".

    Spoken, so shaped by what is bearable to LISTEN to rather than what is complete: the
    window first (which is most of the answer most of the time), then a handful of the
    controls, then a count of the rest. Reading twenty labels aloud is not an answer, it
    is a punishment.
    """
    window = _short(snapshot.window_title) if snapshot.window_title else ""
    if not elements:
        if window:
            return f"{window} is in front, but I can't read any controls on it."
        return "I can't see anything readable on the screen right now."

    # Reading order, not relevance order. `render_for_model` deliberately puts the most
    # relevant thing first because a model reads top-down and stops; a PERSON asking
    # "what's on my screen" is picturing the screen, so naming controls top-to-bottom,
    # left-to-right is the description that matches what they are looking at.
    ordered = sorted(elements, key=lambda e: (e.top // 40, e.left))
    interactive = [e for e in ordered if e.interactive and e.label()]
    static = [e for e in ordered if not e.interactive and e.label()]

    parts: list[str] = []
    if window:
        parts.append(f"{window} is in front.")

    if interactive:
        named = [_short(e.label()) for e in interactive[:5]]
        listed = ", ".join(named[:-1]) + f", and {named[-1]}" if len(named) > 1 else named[0]
        remaining = len(interactive) - len(named)
        more = f", plus {remaining} more" if remaining > 0 else ""
        parts.append(f"I can see {listed}{more}.")
    elif static:
        named = [_short(e.label()) for e in static[:3]]
        parts.append("I can see text reading " + "; ".join(named) + ".")

    return " ".join(parts)


def estimate_tokens(text: str) -> int:
    """A deliberately crude token estimate — ~4 characters per token.

    Crude is correct here: this feeds a budget check and a benchmark line, not a billing
    system, and the alternative (loading the model's real tokenizer to count a 200-token
    block) would cost more than the tokens it is measuring. It reads slightly high on
    label-heavy text, which is the safe direction for a budget.
    """
    return (len(text) + 3) // 4
