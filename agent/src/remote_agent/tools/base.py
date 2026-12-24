"""Shared result type for every tool module — engine/loop.py only ever sees this, never
a tool-specific return shape, so adding a new tool never touches the loop's dispatch code."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolResult:
    success: bool
    message: str  # short human-readable outcome, safe to speak via agent.say
    data: Any = None  # structured observation fed back into the next model call, if any
