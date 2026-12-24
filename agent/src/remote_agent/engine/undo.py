"""undo — reverses the most recent logged action where genuinely possible.

Reads the durable `action_log` (store/db.py) for the pairing's last action and either
performs a concrete best-effort reversal (documented per action below) or says plainly
that the action can't be undone, rather than pretending success (CLAUDE.md Phase 6: "be
honest about limits").

Routed through the fast path with NO model call — "undo"/"undo that" is pattern-matched
directly (see `is_undo_command` below), same speed/reliability rationale as every other
fast-path command (engine/fast_path.py). Deliberately NOT reusing "go back"/"back":
those already mean browser/window back-navigation in fast_path.py (tested since Phase
3) — repurposing them for undo would silently change existing, shipped voice-command
behavior for a different meaning.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass

from ..platform.base import PlatformController
from ..store.db import Store

_SCROLL_STEPS = 3

_UNDO_RE = re.compile(r"^undo(?: that| it| this)?$", re.IGNORECASE)


def is_undo_command(text: str) -> bool:
    """Pure pattern match, no model — mirrors fast_path._normalize's trim/lowercase so
    it works on the same wake-word-stripped transcript fast_path.match() receives."""
    normalized = re.sub(r"[.,!?;:]+$", "", text.strip().lower())
    normalized = re.sub(r"\s+", " ", normalized)
    return bool(_UNDO_RE.match(normalized))


@dataclass(frozen=True)
class UndoResult:
    performed: bool  # True if a concrete reversal was executed
    message: str  # what to tell the user either way


def _reverse_scroll(direction: str) -> Callable[[PlatformController], None]:
    dy = -_SCROLL_STEPS if direction == "down" else _SCROLL_STEPS
    return lambda controller: controller.scroll(0, dy)


def _reverse_nav(direction: str) -> Callable[[PlatformController], None]:
    key = "right" if direction == "back" else "left"
    return lambda controller: controller.key(key, mods=["alt"])


def _reverse_volume(direction: str) -> Callable[[PlatformController], None]:
    key = "media_volume_down" if direction == "up" else "media_volume_up"
    return lambda controller: controller.key(key)


def _reverse_track(direction: str) -> Callable[[PlatformController], None]:
    key = "media_previous" if direction == "next" else "media_next"
    return lambda controller: controller.key(key)


def _close_window(controller: PlatformController) -> None:
    controller.key("f4", mods=["alt"])


def _toggle_play_pause(controller: PlatformController) -> None:
    controller.key("media_play_pause")


# action name -> (reverse fn, message to speak once it's been run)
_UNDO_TABLE: dict[str, tuple[Callable[[PlatformController], None], str]] = {
    "scroll_down": (_reverse_scroll("down"), "Scrolled back up."),
    "scroll_up": (_reverse_scroll("up"), "Scrolled back down."),
    "go_back": (_reverse_nav("back"), "Went forward again."),
    "go_forward": (_reverse_nav("forward"), "Went back again."),
    "volume_up": (_reverse_volume("up"), "Turned the volume back down."),
    "volume_down": (_reverse_volume("down"), "Turned the volume back up."),
    "play_pause": (_toggle_play_pause, "Toggled play/pause again."),
    "track_next": (_reverse_track("next"), "Skipped back to the previous track."),
    "track_previous": (_reverse_track("previous"), "Skipped to the next track again."),
    "open_app": (_close_window, "Closed the app I just opened."),
    "fs_open": (_close_window, "Closed the window I just opened."),
    "browser_open": (_reverse_nav("back"), "Navigated back."),
    "browser_navigate": (_reverse_nav("back"), "Navigated back."),
    "browser_search": (_reverse_nav("back"), "Navigated back."),
    "browser_open_result": (_reverse_nav("back"), "Navigated back to the results."),
}

# Explicitly documented as NOT reversible — say so plainly rather than guessing.
_NOT_REVERSIBLE_MESSAGES: dict[str, str] = {
    "close_window": "I can't reopen a window I already closed — that one isn't undoable.",
    "minimize_window": "Minimizing doesn't have a reliable undo — you'll need to restore it from the taskbar.",
    "maximize_window": "Maximizing doesn't have a reliable undo — you'll need to restore it manually.",
    "click_element": "I don't know what that click changed, so I can't safely undo it.",
    "browser_click": "I don't know what that click changed, so I can't safely undo it.",
    "fs_list": "That only looked at files — there's nothing to undo.",
    "fs_read": "That only read a file — there's nothing to undo.",
    "browser_read_text": "That only read the page — there's nothing to undo.",
    "no_match": "There's nothing to undo — the last thing I heard didn't match a command.",
    "ask_user": "There's nothing to undo — I only asked a question.",
    "cannot_do": "There's nothing to undo — I didn't do anything.",
    "done": "There's nothing more to undo from that.",
    "declined": "There's nothing to undo — that action was never approved.",
    "step_cap_reached": "There's nothing clean to undo from a stopped multi-step command.",
    # Restoring the previous level would need the level from BEFORE the change, which
    # isn't recorded — and guessing one ("put it back to 50") would be inventing a
    # number the user never asked for. Say what it can't do instead.
    "set_volume": "I didn't note what the volume was before, so I can't put it back — tell me a level and I'll set it.",
    "tag_set": "Tags aren't something I undo — say 'untag <name>' to remove one.",
    "tag_remove": "I can't bring a deleted tag back — tag the file again to recreate it.",
    "tag_list": "That only listed your tags — there's nothing to undo.",
    "tag_open": "I didn't manage to open that, so there's nothing to undo.",
}


async def perform_undo(
    store: Store,
    controller: PlatformController,
    pairing_id: int,
    loop: asyncio.AbstractEventLoop,
) -> UndoResult:
    recent = await store.get_recent_actions(pairing_id, limit=1)
    if not recent:
        return UndoResult(performed=False, message="There's nothing to undo yet.")

    last = recent[0]
    action = last["action"]

    if last["outcome"] != "success":
        return UndoResult(
            performed=False,
            message="The last thing I tried didn't succeed, so there's nothing to undo.",
        )

    entry = _UNDO_TABLE.get(action)
    if entry is not None:
        reverse_fn, message = entry
        # pynput calls are sync/blocking — never call them directly on the event loop.
        await loop.run_in_executor(None, reverse_fn, controller)
        return UndoResult(performed=True, message=message)

    message = _NOT_REVERSIBLE_MESSAGES.get(action, f"I don't have a safe way to undo '{action}'.")
    return UndoResult(performed=False, message=message)
