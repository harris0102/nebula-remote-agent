"""Rule-based routing — decides which model tier answers a command's next step.

Deliberately NOT model-based: the 3B classifies SIMPLE/COMPLEX inconsistently even on
identical repeated prompts (observed: SIMPLE/COMPLEX/SIMPLE on the same input), so it
can't be trusted to route itself — and using the 8B just to classify would burn most of
the speed advantage routing exists to capture. So routing is pure pattern-matching on
the transcript text, same spirit as engine/fast_path.py: fast, deterministic, no model
call involved.

Rules (in order — first match wins):
  1. A conjunction/sequencing marker ("and then", "then", "after that") -> the command
     names multiple steps explicitly -> PLANNER.
  2. More than one clause joined by a bare "and" -> multiple verbs -> PLANNER.
     ("open chrome and search for cats" has two actions; "open chrome" alone doesn't.)
  3. A pronoun/reference word ("it", "that", "the other one", "again", ...) AND there is
     prior session context to resolve it against -> resolving the reference is exactly
     the kind of reasoning the 3B is unreliable at -> PLANNER.
  4. Otherwise -> FAST. This covers the "single imperative verb + visible target" shape
     the 3B was measured at 100% accuracy on.

A command that reaches PLANNER for one of these reasons stays on the planner model for
the whole command (all its steps) — re-routing per-step would reintroduce the 3B's
classification unreliability mid-command. Escalation (3B validation failure -> retry on
8B -> ask_user) is a SEPARATE, per-call mechanism — see engine/loop.py.
"""

from __future__ import annotations

import re
from enum import Enum

from .session import SessionContext


class Tier(str, Enum):
    FAST = "fast"
    PLANNER = "planner"


_CONJUNCTION_RE = re.compile(r"\b(and then|then|after that|before that|first .+ then)\b", re.IGNORECASE)
_BARE_AND_RE = re.compile(r"\band\b", re.IGNORECASE)
_REFERENCE_RE = re.compile(
    r"\b(it|that|this one|those|these|the other one|the second one|the first one|"
    r"the last one|again|the same)\b",
    re.IGNORECASE,
)


def route(command_text: str, session_context: SessionContext) -> Tier:
    text = command_text.strip().lower()
    if not text:
        return Tier.FAST

    if _CONJUNCTION_RE.search(text):
        return Tier.PLANNER

    if _BARE_AND_RE.search(text):
        return Tier.PLANNER

    if _REFERENCE_RE.search(text) and session_context.last is not None:
        return Tier.PLANNER

    return Tier.FAST
