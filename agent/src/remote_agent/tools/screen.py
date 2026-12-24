"""screen_read / screen_click — the reasoning engine's eyes and finger.

`engine/commands.py` already handles "what's on my screen" and "click the settings
button" deterministically, with no model involved, and that remains the fast path for
those exact shapes. These tools exist for the case that layer cannot serve: a multi-step
command where the screen is an OBSERVATION between steps rather than the whole request —
"open settings and turn off notifications" needs to look at what appeared after the first
step before it can know what to click second.

Both go through `PlatformController` only (agent/CLAUDE.md's portability boundary): the
enumeration is the controller's, the filtering is `engine/screen_context.py`'s, and the
decision about WHICH element a description means is `engine/element_resolver.py`'s — the
same confidence rule that governs app and file resolution. Nothing here re-implements any
of that; this module is the adapter that lets a validated tool call reach it.

`screen_click` refuses rather than guesses, exactly as the non-model path does. When the
description is ambiguous the tool result says so and NAMES the candidates, which lands in
the next model call's context — so the planner can pick one from real labels or ask the
user, instead of the tool silently clicking whichever scored highest.
"""

from __future__ import annotations

import asyncio

from ..engine import element_resolver, screen_context
from ..platform.base import PlatformController
from .base import ToolResult


async def _read(
    loop: asyncio.AbstractEventLoop, controller: PlatformController, command: str | None
):
    snapshot = await loop.run_in_executor(None, controller.read_screen)
    screen = await loop.run_in_executor(None, controller.screen_info)
    filtered = screen_context.filter_elements(
        snapshot.elements, command=command, screen=screen
    )
    return snapshot, filtered


async def screen_read(
    loop: asyncio.AbstractEventLoop, controller: PlatformController
) -> ToolResult:
    """What is on screen, as both a spoken summary and a structured observation.

    `data["elements"]` is what the next model call actually reads (folded in by
    engine/loop.py's context builder); `message` is what gets spoken if this turns out to
    be the last step. Both come from one enumeration — reading the screen twice to answer
    the same question would double the only expensive part.
    """
    snapshot, filtered = await _read(loop, controller, None)
    if not snapshot.elements:
        return ToolResult(
            success=False,
            message="I can't read what's on screen right now.",
            data={"elements": []},
        )
    return ToolResult(
        success=True,
        message=screen_context.describe_for_user(snapshot, filtered.elements),
        data={
            "window": snapshot.window_title,
            "elements": [
                {"name": element.label(), "type": element.control_type}
                for element in filtered.elements
            ],
        },
    )


async def screen_click(
    loop: asyncio.AbstractEventLoop, controller: PlatformController, args: dict
) -> ToolResult:
    description = str(args["description"])
    snapshot, filtered = await _read(loop, controller, description)

    if not snapshot.elements:
        return ToolResult(success=False, message="I can't read what's on screen right now.")

    resolution = element_resolver.resolve(description, filtered.elements)

    if resolution.resolved and resolution.element is not None:
        element = resolution.element
        ok = await loop.run_in_executor(None, controller.click_element_at, element)
        label = element.label()
        if ok:
            return ToolResult(
                success=True, message=f"Clicked {label}.",
                data={"element": label, "control_type": element.control_type},
            )
        return ToolResult(success=False, message=f"I found {label} but couldn't click it.")

    if resolution.outcome is element_resolver.Outcome.AMBIGUOUS:
        # Naming the candidates is the useful part: this text becomes an observation in
        # the next model call, so the planner gets to choose from labels that genuinely
        # exist rather than re-guessing from the original wording.
        candidates = [element.label() for element in resolution.candidates]
        return ToolResult(
            success=False,
            message=(
                f"More than one thing on screen could be {description}: "
                + ", ".join(candidates)
                + ". I didn't click any of them."
            ),
            data={"ambiguous": True, "candidates": candidates},
        )

    return ToolResult(
        success=False,
        message=element_resolver.not_found_message(description, snapshot.window_title),
        data={"window": snapshot.window_title},
    )
