"""Command tier classification (safe vs sensitive) — see docs/SECURITY.md §3.

The model/UI never decides tier; only this module does. Phase 1 only ever dispatches
safe-tier input messages, but `control.py` consults this so adding a sensitive action
later is a one-line change here, not a rewrite of the dispatch path. Unknown types
default to sensitive — "when in doubt, sensitive" (SECURITY.md).

Phase 4 adds a second classification: engine tool CALLS (not just protocol message
types). Every Part 4 tool (open_app, browser_*, fs_list, fs_read) is a read/launch-only
action matching SECURITY.md's own "safe" examples ("open app", "browse a URL") — except
`fs_open`, which launches a path the MODEL resolved from a directory listing rather than
a human-typed app name, and could be any file type including an executable/script. That
is meaningfully less constrained than `open_app`'s fixed vetted-name case, so it is
classified sensitive and gated behind `agent.confirm` (engine/loop.py). An unknown tool
name defaults to sensitive, same fail-closed rule as message types — though
`tool_registry.parse_and_validate` should already have rejected any tool name not in the
registry before classification is ever consulted.

A THIRD classification arrives with messaging: `classify_action`, for the deterministic
router's own action names (`engine/commands.py`), which never pass through
`tool_registry` at all. `send_message` is sensitive there, and is the most consequential
thing this module classifies — see the ACTIONS block below for why it is in a different
league from the on-machine actions above it.

The screen tools stay SAFE, and deliberately so. `screen_read` is SECURITY.md's own "read
screen" example verbatim, and `screen_click` is a mouse click — also named safe there —
with strictly MORE constraint than the raw `input.mouse_click` the phone can already send
unprompted: it can only land on a control the accessibility layer named, and only when
the confidence rule found a clear winner. Gating it behind a confirmation while leaving
arbitrary coordinate clicks ungated would be security theatre rather than security. What
the click ultimately triggers is out of scope for tier classification either way — that is
true of every keystroke the agent already sends.
"""

from __future__ import annotations

from shared.protocol.messages import SAFE_TYPES, MsgType, Tier

from ..engine import tool_registry

SENSITIVE_TOOLS = frozenset({"fs_open"})

# ---------------------------------------------------------------------------
# ACTIONS — the third thing this module classifies, alongside message types and engine
# tool calls. An "action" is what a `engine/commands.py` handler reports doing
# ("open_app", "send_message"): the deterministic router's own vocabulary, which never
# passes through `tool_registry` and so was never covered by `classify_tool`.
#
# `send_message` is the reason this exists, and it is the highest-consequence action in
# the system. Every other sensitive action is destructive on THIS machine and visible to
# the person sitting at it; a message sends a file or words to another human being, and a
# wrong contact cannot be undone, noticed late, or contained. SECURITY.md's rule ("when
# in doubt, sensitive") is not in doubt here.
#
# Being in `SENSITIVE_ACTIONS` is what makes `messaging/flow.py` demand an approved
# `agent.confirm` round-trip before anything is typed into a conversation. The flow reads
# this table rather than hardcoding "always confirm", so the classification is the single
# fact both the gate and its tests depend on.
# ---------------------------------------------------------------------------

SENSITIVE_ACTIONS = frozenset({
    "send_message",  # a message/file leaves this machine, to another person
    "fs_open",  # opens a path the agent resolved — could be any file type (see above)
})

#: Actions the router can report that are read/launch-only on this machine, matching
#: SECURITY.md §3's own "safe" examples. Listed explicitly so that an action added later
#: and forgotten here classifies as SENSITIVE rather than silently as safe.
SAFE_ACTIONS = frozenset({
    "open_app", "browser_open", "browser_search", "browser_open_result",
    "set_volume", "volume_up", "volume_down",
    "read_screen", "click_element",
    "tag_set", "tag_list", "tag_remove", "tag_open",
    "memory_list", "memory_forget", "memory_correct",
    "workflow_create", "workflow_list", "workflow_delete", "workflow_run",
    "trigger_create", "trigger_list", "trigger_delete",
    "undo", "no_match",
})


def classify(msg_type: MsgType) -> Tier:
    return Tier.SAFE if msg_type in SAFE_TYPES else Tier.SENSITIVE


def classify_tool(tool_name: str) -> Tier:
    if tool_name not in tool_registry.TOOLS:
        return Tier.SENSITIVE
    return Tier.SENSITIVE if tool_name in SENSITIVE_TOOLS else Tier.SAFE


def classify_action(action: str) -> Tier:
    """Tier for a router action name (see the ACTIONS block above).

    Fails closed exactly like `classify_tool`: an action this module has never heard of
    is SENSITIVE. A new action is then gated until someone deliberately lists it as safe,
    which is the correct direction for the mistake to fall in.
    """
    if action in SENSITIVE_ACTIONS:
        return Tier.SENSITIVE
    if action in SAFE_ACTIONS:
        return Tier.SAFE
    return Tier.SENSITIVE
