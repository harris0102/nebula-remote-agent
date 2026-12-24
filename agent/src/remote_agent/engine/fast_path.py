"""Rule-based fast path — the fixed command map AND the Phase 4 router design.

Pattern-matches a (post-wake-word-stripping) transcript directly to a
`PlatformController` action, with no model and no network involved — this must be
genuinely fast (milliseconds), so it's pure regex matching plus a direct call into the
existing sync `PlatformController` methods, run in an executor by the caller (this
module never touches the event loop itself).

Designed so Phase 4 can fall through to the LLM when nothing matches: `match()` returns
a clear `FastPathResult(matched=False)` — never a guess, never a "best effort" partial
match — so the caller knows unambiguously whether to execute a fast-path action or hand
the transcript to (future) Ollama-backed reasoning instead.

**The tolerance audit.** Real session logs showed common commands falling through to the
LLM as `intent=other rule=no_rule` — "Close." said five times in one session and matched
zero times, along with bare "click", "closing", and "close the window". Those were not
missing FEATURES: `_close()` existed and worked. They were spellings the patterns didn't
allow. Two changes fix the class rather than the instances:

  1. Normalization moved into `engine/utterance.py`, shared with `engine/intent.py`, and
     now strips trailing punctuation, politeness, and leading gerunds ("closing" ->
     "close"). One definition, both layers.
  2. Patterns accept `utterance.OPTIONAL_OBJECT` — up to three of the articles, pronouns
     and generic nouns people attach to a verb ("it", "the window", "this tab") — instead
     of enumerating one or two by hand.

The same audit added the commands that were reaching the model with no tool able to serve
them at all: bare/right/double click, refresh, tab management, clipboard and save,
named keys, zoom, window switching, and scroll-to-edge. Each is one keystroke; paying a
2-5s model round trip to decide to press ctrl+C was never defensible.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from ..platform.base import PlatformController
from . import utterance

# A handful of wheel steps reads as a deliberate "page-ish" scroll for a voice command
# (as opposed to the phone's own fine-grained touch-driven scroll deltas).
_SCROLL_STEPS = 3

# "open <app name>" and "click <element>" are otherwise unbounded captures (".+") that
# would greedily swallow a much longer, multi-step voice command too — e.g. the
# Phase 4 roadmap's own golden path, "open my downloads folder and tell me the newest
# file", would otherwise get misread as "launch an app named 'my downloads folder and
# tell me the newest file'" instead of falling through to the reasoning engine that can
# actually handle it. A conjunction in the captured target is the same signal
# engine/router.py uses to route to the planner model — reused here, at the pattern
# level, to decline the match entirely rather than mis-firing a plain app launch.
_MULTI_STEP_RE = re.compile(r"\b(and|then|after that|before that)\b", re.IGNORECASE)


@dataclass(frozen=True)
class FastPathAction:
    """A recognized command, ready to execute against a `PlatformController`."""

    name: str  # short id, e.g. "scroll_down" — used for logging/the action log
    say_success: str  # agent.say confirmation on success, e.g. "Scrolled down"
    run: Callable[[PlatformController], bool]  # SYNC — executes; True on success


@dataclass(frozen=True)
class FastPathResult:
    matched: bool
    action: FastPathAction | None = None


def _normalize(text: str) -> str:
    """Delegates to engine/utterance.py so this layer and engine/intent.py see the
    IDENTICAL string. They used to carry separate copies of the same three lines, which
    is how "closing" could be handled by one and not the other."""
    return utterance.normalize(text)


def _scroll(direction: str) -> FastPathAction:
    dy = _SCROLL_STEPS if direction == "down" else -_SCROLL_STEPS

    def run(controller: PlatformController) -> bool:
        controller.scroll(0, dy)
        return True

    return FastPathAction(f"scroll_{direction}", f"Scrolled {direction}", run)


def _nav(direction: str) -> FastPathAction:
    key = "left" if direction == "back" else "right"

    def run(controller: PlatformController) -> bool:
        controller.key(key, mods=["alt"])
        return True

    return FastPathAction(f"go_{direction}", f"Going {direction}", run)


def _close() -> FastPathAction:
    def run(controller: PlatformController) -> bool:
        controller.key("f4", mods=["alt"])
        return True

    return FastPathAction("close_window", "Closing this", run)


def _minimize() -> FastPathAction:
    def run(controller: PlatformController) -> bool:
        controller.key("down", mods=["cmd"])
        return True

    return FastPathAction("minimize_window", "Minimized", run)


def _maximize() -> FastPathAction:
    def run(controller: PlatformController) -> bool:
        controller.key("up", mods=["cmd"])
        return True

    return FastPathAction("maximize_window", "Maximized", run)


def _open_app(match: re.Match) -> FastPathAction | None:
    app_name = match.group(1).strip()
    if _MULTI_STEP_RE.search(app_name):
        return None  # decline — let match() fall through (ultimately to the engine)

    def run(controller: PlatformController) -> bool:
        # Folders are not apps — "open my downloads folder" has no application to
        # launch at all. Real-device testing found this literally launching an app
        # named "my downloads folder" (Windows "cannot find" dialog). Try resolving a
        # known-folder alias FIRST; only treat `app_name` as an app name if it isn't
        # one (see platform/base.py's resolve_known_folder / windows.py's real
        # SHGetKnownFolderPath-backed implementation).
        folder_path = controller.resolve_known_folder(app_name)
        if folder_path is not None:
            return controller.launch_app(folder_path)
        return controller.launch_app(app_name)

    return FastPathAction("open_app", f"Opening {app_name}", run)


def _volume_absolute(match: re.Match) -> FastPathAction | None:
    """"volume up to 80" / "set volume to 80" — a real supported pattern rather than
    being left for the model to guess at. Real-device testing found this exact phrase
    reaching the reasoning engine (no fast-path pattern claimed it — `^volume
    (up|down)$` is strictly anchored with no room for "to 80") with no volume-setting
    tool available, and the model hallucinated `open_app(name="volume")` — a
    schema-VALID but semantically wrong tool call, which `tool_registry.py` has no way
    to catch (it validates shape, not intent). Handling this here, before the model
    ever sees it, closes that gap for the one phrasing it's known to happen on."""
    percent = int(match.group(1))
    if not 0 <= percent <= 100:
        return None  # out of range — decline rather than clamping silently

    def run(controller: PlatformController) -> bool:
        # Honest either way: on a controller without absolute volume control,
        # set_volume() itself returns False (platform/base.py's default) — never
        # mistaken for an app name (the original bug: "volume up to 80" was captured
        # by the fast path's generic patterns and launched an app called "volume").
        return controller.set_volume(percent)

    return FastPathAction("set_volume", f"Volume set to {percent} percent", run)


def _click_element(match: re.Match) -> FastPathAction | None:
    description = match.group(1).strip()
    if _MULTI_STEP_RE.search(description):
        return None

    def run(controller: PlatformController) -> bool:
        return controller.click_element(description)

    return FastPathAction("click_element", f"Clicking {description}", run)


def _volume(direction: str) -> FastPathAction:
    key = "media_volume_up" if direction == "up" else "media_volume_down"

    def run(controller: PlatformController) -> bool:
        controller.key(key)
        return True

    return FastPathAction(f"volume_{direction}", f"Volume {direction}", run)


def _play_pause() -> FastPathAction:
    def run(controller: PlatformController) -> bool:
        controller.key("media_play_pause")
        return True

    return FastPathAction("play_pause", "Play, pause", run)


def _track(direction: str) -> FastPathAction:
    key = "media_next" if direction == "next" else "media_previous"

    def run(controller: PlatformController) -> bool:
        controller.key(key)
        return True

    return FastPathAction(f"track_{direction}", direction.capitalize(), run)


def _keystroke(name: str, key: str, mods: list[str] | None, say: str) -> FastPathAction:
    """The generic "this command is one keystroke" action.

    Most of the commands added after the first real-usage audit are exactly this — copy,
    paste, save, refresh, new tab, escape — and writing a bespoke closure for each would
    be twelve near-identical functions. The keystroke IS the command here; anything that
    needs more than one is not a fast-path command.
    """

    def run(controller: PlatformController) -> bool:
        controller.key(key, mods=mods)
        return True

    return FastPathAction(name, say, run)


def _click_here(button: str = "left") -> FastPathAction:
    """A bare "click" with no target: click wherever the pointer already is.

    This is not a degenerate case of `click <element>`, it is a different command with a
    different meaning, and it was landing in the LLM because no pattern claimed it. The
    user is watching the cursor on the screen stream and has usually just moved it there
    with the trackpad; "click" means click THAT, and there is nothing to resolve.
    """

    def run(controller: PlatformController) -> bool:
        controller.mouse_down(button)
        controller.mouse_up(button)
        return True

    return FastPathAction(f"click_{button}", "Clicked", run)


def _double_click_here() -> FastPathAction:
    def run(controller: PlatformController) -> bool:
        controller.double_click("left")
        return True

    return FastPathAction("double_click", "Double clicked", run)


def _scroll_edge(direction: str) -> FastPathAction:
    """"scroll to the top" / "go to the bottom" — ctrl+Home / ctrl+End rather than a very
    large wheel scroll, which is both slow and never quite arrives."""
    key = "home" if direction == "top" else "end"
    return _keystroke(f"scroll_{direction}", key, ["ctrl"], f"At the {direction}")

# Spoken key name -> the `PlatformController.key` name. Only the keys people actually ask
# for by name out loud; anything else is a phrase, not a key.
_SPOKEN_KEYS = {
    "enter": "enter", "escape": "esc", "esc": "esc", "tab": "tab",
    "space": "space", "backspace": "backspace", "delete": "delete",
}


def _press_key(spoken: str) -> FastPathAction | None:
    key = _SPOKEN_KEYS.get(spoken)
    if key is None:
        return None
    return _keystroke(f"press_{key}", key, None, f"Pressed {spoken}")


# Tried in order, first match wins. Each pattern is anchored (^...$) against the
# NORMALIZED utterance (engine/utterance.py: lowercased, de-punctuated, politeness and
# gerunds removed) — the fast path matches a whole command, not a substring buried in a
# sentence, and a transcript that doesn't cleanly reduce to one of these is a genuine
# no-match, which is exactly the signal the LLM fallback needs.
#
# ORDER IS LOAD-BEARING in three places, each marked below: a specific command must be
# tried before the general pattern that would otherwise swallow it.
_OBJ = utterance.OPTIONAL_OBJECT

_PATTERNS: list[tuple[re.Pattern[str], Callable[[re.Match[str]], FastPathAction | None]]] = [
    # --- scrolling ---
    (re.compile(r"^scroll(?: to)?(?: the)? (top|bottom)$"), lambda m: _scroll_edge(m.group(1))),
    # The verb is REQUIRED. Making it optional would claim a bare "up"/"down", which in a
    # voice session is far more likely to be an answer to a question the agent just asked
    # than a scroll request.
    (re.compile(rf"^(?:scroll|move) (up|down)(?: a bit| a little| some more| more| a lot)?{_OBJ}$"),
     lambda m: _scroll(m.group(1))),
    (re.compile(r"^page (up|down)$"), lambda m: _keystroke(
        f"page_{m.group(1)}", f"page_{m.group(1)}", None, f"Page {m.group(1)}")),

    # --- window ---
    # "close tab" BEFORE the general close: ctrl+W and alt+F4 are different commands and
    # the general pattern's optional object would otherwise absorb the word "tab".
    (re.compile(r"^close(?: the| this| current)? tab$"),
     lambda m: _keystroke("close_tab", "w", ["ctrl"], "Closed the tab")),
    (re.compile(rf"^(?:close|shut|dismiss|exit|quit){_OBJ}$"), lambda m: _close()),
    (re.compile(rf"^minimi[sz]e{_OBJ}$"), lambda m: _minimize()),
    (re.compile(rf"^maximi[sz]e{_OBJ}$"), lambda m: _maximize()),
    (re.compile(rf"^(?:restore|unmaximi[sz]e){_OBJ}$"), lambda m: _maximize()),
    (re.compile(r"^(?:switch|change|next)(?: to(?: the)?)? (?:window|app)s?$"),
     lambda m: _keystroke("switch_window", "tab", ["alt"], "Switching window")),
    (re.compile(r"^(?:show|go to)(?: the)? desktop$"),
     lambda m: _keystroke("show_desktop", "d", ["cmd"], "Showing the desktop")),
    (re.compile(rf"^(?:full ?screen|go full ?screen){_OBJ}$"),
     lambda m: _keystroke("fullscreen", "f11", None, "Full screen")),

    # --- navigation ---
    (re.compile(rf"^(?:go )?(back|forward){_OBJ}$"), lambda m: _nav(m.group(1))),
    (re.compile(rf"^(?:refresh|reload){_OBJ}$"),
     lambda m: _keystroke("refresh", "f5", None, "Refreshing")),
    (re.compile(r"^(?:new|open a new)(?: browser)? tab$"),
     lambda m: _keystroke("new_tab", "t", ["ctrl"], "New tab")),
    (re.compile(r"^(?:reopen|restore)(?: the)?(?: last| closed)+ tab$"),
     lambda m: _keystroke("reopen_tab", "t", ["ctrl", "shift"], "Reopened the tab")),
    (re.compile(r"^(?:next|previous|last) tab$"), lambda m: _keystroke(
        "switch_tab", "tab",
        ["ctrl"] if m.group(0).startswith("next") else ["ctrl", "shift"],
        "Switched tab")),

    # --- clipboard and editing ---
    (re.compile(rf"^(?:copy|copy that){_OBJ}$"),
     lambda m: _keystroke("copy", "c", ["ctrl"], "Copied")),
    (re.compile(rf"^paste{_OBJ}$"), lambda m: _keystroke("paste", "v", ["ctrl"], "Pasted")),
    (re.compile(rf"^cut{_OBJ}$"), lambda m: _keystroke("cut", "x", ["ctrl"], "Cut")),
    (re.compile(r"^select all$"),
     lambda m: _keystroke("select_all", "a", ["ctrl"], "Selected everything")),
    (re.compile(rf"^save{_OBJ}$"), lambda m: _keystroke("save", "s", ["ctrl"], "Saved")),
    (re.compile(r"^redo$"), lambda m: _keystroke("redo", "y", ["ctrl"], "Redone")),
    (re.compile(r"^(?:press |hit )?(enter|escape|esc|tab|space|backspace|delete)$"),
     lambda m: _press_key(m.group(1))),
    # ctrl+"=" rather than ctrl+"+" for zoom in: "+" is a shifted key on most layouts, so
    # synthesizing it under a held ctrl produces ctrl+shift+= on some and nothing on
    # others. Every browser and editor accepts ctrl+= as zoom-in for exactly this reason.
    (re.compile(r"^zoom (in|out)$"), lambda m: _keystroke(
        f"zoom_{m.group(1)}", "=" if m.group(1) == "in" else "-", ["ctrl"],
        f"Zoomed {m.group(1)}")),
    (re.compile(r"^(?:reset|actual)(?: the)? (?:zoom|size)$"),
     lambda m: _keystroke("zoom_reset", "0", ["ctrl"], "Zoom reset")),

    # --- pointer ---
    # A bare/pronoun click BEFORE the element-click pattern: "click" and "click it" name
    # no element to resolve, and `^click (.+)$` would otherwise capture "it" as a label
    # and go looking for a control called "it".
    (re.compile(rf"^(?:left )?click(?:{_OBJ})?$"), lambda m: _click_here()),
    (re.compile(rf"^double[ -]?click{_OBJ}$"), lambda m: _double_click_here()),
    (re.compile(rf"^right[ -]click{_OBJ}$"), lambda m: _click_here("right")),

    # --- targets (unbounded captures — always last of their kind) ---
    (re.compile(r"^open (.+)$"), _open_app),
    (re.compile(r"^(?:click|press|tap|hit|select) (?:on )?(.+)$"), _click_element),

    # --- volume and media ---
    # Absolute level BEFORE bare up/down so a trailing target ("to 80") isn't dropped —
    # see _volume_absolute's docstring for the exact bug this ordering fixes.
    (re.compile(r"^(?:set )?(?:the )?volume(?: (?:up|down))? to (\d{1,3})%?$"), _volume_absolute),
    (re.compile(rf"^(?:turn (?:the )?)?volume (up|down){_OBJ}$"), lambda m: _volume(m.group(1))),
    (re.compile(r"^(?:play ?/? ?pause|play|pause|resume)$"), lambda m: _play_pause()),
    (re.compile(r"^(?:next|skip)(?: track| song)?$"), lambda m: _track("next")),
    (re.compile(r"^(?:previous|prev|back track)(?: track| song)?$"), lambda m: _track("previous")),
]


def match(text: str) -> FastPathResult:
    """Pattern-matches `text` (already wake-word-stripped) against the fixed command
    map. Pure, synchronous, no model/network — returns in microseconds. A clear
    `matched=False` when nothing fits; never a guess."""
    normalized = _normalize(text)
    if not normalized:
        return FastPathResult(matched=False)

    for pattern, builder in _PATTERNS:
        m = pattern.match(normalized)
        if m is not None:
            action = builder(m)
            if action is None:
                continue  # matched the shape but declined (e.g. a multi-step target) —
                # keep trying other patterns rather than mis-firing
            return FastPathResult(matched=True, action=action)

    return FastPathResult(matched=False)


def execute_sync(controller: PlatformController, action: FastPathAction) -> bool:
    """SYNC — callers MUST invoke this via `loop.run_in_executor` (agent/CLAUDE.md);
    it calls straight into `PlatformController`, which is itself sync-by-design."""
    return action.run(controller)
