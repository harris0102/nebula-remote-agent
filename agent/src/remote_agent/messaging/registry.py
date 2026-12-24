"""Spoken app name -> messaging driver.

One table and one lookup, so "which app" is answered in exactly one place. The point of
its existing at all is that `flow.py` must not name WhatsApp: everything the flow does —
resolving the contact, gating on a confirmation, verifying the send — is identical for
any app that implements `base.MessagingApp`, and the moment the flow imports one driver
directly, adding a second app means editing the safety logic.

Name matching reuses `engine/matching.py`, not a set of literal strings, for the same
reason app launching does: this arrives via Whisper, which renders "WhatsApp" as
"whazzap", "what's app", and "WhatsUp". The confidence rule applies unchanged — an
unrecognized app name is a question, never a silent fallback to the default, because
"send this on Signal" answered by sending it on WhatsApp is the same class of mistake as
sending it to the wrong person.
"""

from __future__ import annotations

from collections.abc import Callable

from ..engine import matching
from ..platform.base import PlatformController
from .base import MessagingApp
from .whatsapp import WhatsAppDesktop

#: canonical key -> (display name, builder, spoken aliases scored against)
_APPS: dict[str, tuple[str, Callable[[PlatformController], MessagingApp], tuple[str, ...]]] = {
    "whatsapp": (
        "WhatsApp",
        WhatsAppDesktop,
        ("whatsapp", "whats app", "what's app", "whatsapp desktop", "whatsapp web"),
    ),
}

#: What a send goes through when the user names no app. One phone, one messaging app —
#: `CLAUDE.md §2`'s "one phone ↔ one laptop" scope, applied to messaging.
DEFAULT_APP = "whatsapp"


def known_apps() -> tuple[str, ...]:
    """Display names of every app that can be driven, for honest "I can't do that on X"
    messages."""
    return tuple(display for display, _builder, _aliases in _APPS.values())


def resolve(spoken: str | None) -> str | None:
    """Canonical app key for a spoken name, `DEFAULT_APP` for None, or None if the name
    doesn't plausibly match anything installed here.

    Returning None for an unrecognized name (rather than defaulting) is deliberate: see
    the module docstring.
    """
    if spoken is None or not spoken.strip():
        return DEFAULT_APP

    items: list[tuple[str, str]] = []
    for key, (_display, _builder, aliases) in _APPS.items():
        for alias in aliases:
            items.append((key, alias))

    result = matching.best_match(spoken, items)
    if result.resolved and result.best is not None:
        return result.best.item
    # AMBIGUOUS across aliases of the SAME app is not ambiguous about the app — "whats
    # app" scoring evenly against two spellings of WhatsApp is one answer, not two.
    distinct = {scored.item for scored in result.candidates}
    if len(distinct) == 1:
        return next(iter(distinct))
    return None


def display_name(key: str) -> str:
    entry = _APPS.get(key)
    return entry[0] if entry else key


def build(key: str, controller: PlatformController) -> MessagingApp:
    """Construct the driver for `key`. Raises KeyError for an unknown key — callers
    resolve through `resolve()` first, so an unknown key here is a bug, not user input."""
    _display, builder, _aliases = _APPS[key]
    return builder(controller)


def is_known_app(spoken: str) -> bool:
    """Whether `spoken` names a messaging app this agent can drive.

    Used by `engine/intent.py` to decide whether a trailing "... on X" is a destination
    app or part of the thing being sent — the same question `_split_on_browser` asks of
    the browser table, and answered from the same single source as `resolve`.
    """
    return resolve(spoken) is not None and bool(spoken.strip())
