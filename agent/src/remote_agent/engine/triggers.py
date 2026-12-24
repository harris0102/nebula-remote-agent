"""Event → action rules: the first thing this agent does without being asked.

Everything else in the system starts with the user's voice. A trigger starts with
something HAPPENING, which makes it architecturally different in one specific way: there
may be nobody listening. "Message me when my computer starts" fires at login, when the
phone app is almost certainly closed and — because a Cloudflare Quick Tunnel gets a new
hostname on every agent start — cannot reconnect on its own even if it were open.

So delivery is split from the trigger firing:

    event  ->  Trigger  ->  a NOTIFICATION row in SQLite  ->  delivered when a phone is
                            (undelivered until proven         actually connected
                             otherwise)

`store/db.py`'s `notifications.delivered_at` is the honesty mechanism: it is set after
the socket accepted the message, not when we decided to send one, so "queued but never
delivered" is a state the system can see and report rather than a silent hole. What this
path can and cannot promise is documented in docs/PROTOCOL.md ("Notifications") and, in
short: it is reliable delivery *at the next pairing*, not push. Real push to a closed app
needs FCM — a Google project, a service-account credential on the laptop, and a new
Flutter dependency — which is outside `CLAUDE.md §2`'s constraints, so it is not built
and not pretended.

The event vocabulary is deliberately wider than what fires today. `Event` names three
kinds of thing and `SUPPORTED_EVENTS` says which one is actually wired, so "notify me
when a download finishes" gets "I can't watch for that yet" — a true answer that names
the gap — instead of a rule that is stored and never fires, or an "I didn't catch that"
that blames the user's phrasing for a missing feature.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from enum import Enum

from ..store.db import Store
from . import matching

log = logging.getLogger(__name__)


class Event(str, Enum):
    """Things that can happen. Adding one means adding a phrase list below, something
    that calls `TriggerEngine.fire`, and an entry in `SUPPORTED_EVENTS`."""

    STARTUP = "startup"  # the agent started — i.e. the computer was turned on
    APP_OPENED = "app_opened"  # designed for; nothing watches for it yet
    DOWNLOAD_FINISHED = "download_finished"  # designed for; nothing watches for it yet


#: The events something actually raises today. Everything else is recognized so it can be
#: DECLINED honestly by name (see the module docstring).
SUPPORTED_EVENTS = frozenset({Event.STARTUP})


class Action(str, Enum):
    """What a trigger does when its event fires."""

    NOTIFY_PHONE = "notify_phone"


#: How people say each event out loud. Scored, not matched literally, because this
#: arrives through Whisper like every other command.
_EVENT_PHRASES: dict[Event, tuple[str, ...]] = {
    Event.STARTUP: (
        "my computer starts", "my computer starts up", "my computer boots",
        "my computer turns on", "my laptop starts", "my laptop turns on",
        "my pc starts", "the computer starts", "windows starts", "my computer is on",
        "i turn on my computer", "my computer wakes up", "startup", "boot",
    ),
    Event.APP_OPENED: (
        "an app opens", "an application opens", "a program starts", "an app is opened",
    ),
    Event.DOWNLOAD_FINISHED: (
        "a download finishes", "a download completes", "a file finishes downloading",
        "my download is done", "a download ends",
    ),
}

# The floor for the "several phrasings of one event" fallback in `match_event`. Set at
# the shared rule's own STRONG_SCORE: below it, a phrase is not a mangled way of saying
# this event, it is a different sentence that happens to share some short words.
_EVENT_FALLBACK_SCORE = matching.STRONG_SCORE

# The shortest token treated as carrying meaning. Below this everything is scaffolding
# ("my", "the", "is", "on") that two unrelated sentences share for free — see
# `_shares_a_content_word`.
_CONTENT_WORD_LEN = 4
_WORD_RE = re.compile(r"[a-z0-9]+")


def _content_words(text: str) -> set[str]:
    return {word for word in _WORD_RE.findall(text.lower()) if len(word) >= _CONTENT_WORD_LEN}


def _shares_a_content_word(phrase: str, event: Event) -> bool:
    """Does `phrase` share a real word with any way of saying `event`?

    The sanity check on top of the confidence rule, for the same reason contact
    resolution has one (messaging/flow.py's `names_the_contact`): the rule's
    "strong with no competition" clause is built for a mangled version of the RIGHT
    phrase, and it cannot tell that from a different sentence entirely. Measured here:
    "my cat sneezes" scores **85.5** against "i turn on my computer" — the phonetic
    channel doing its job on words that happen to rhyme — and with nothing else above the
    floor it resolves, silently arming a trigger nobody asked for.

    Sharing an actual content word ("computer", "download", "starts") is weak evidence on
    its own, which is why it is a filter on top of the score rather than a matcher of its
    own. Together they mean: it must both SOUND like the event and be ABOUT it.
    """
    said = _content_words(phrase)
    if not said:
        return False
    return any(said & _content_words(spoken) for spoken in _EVENT_PHRASES[event])

DEFAULT_STARTUP_TITLE = "Your computer started"
_UNSUPPORTED_DETAIL = {
    Event.APP_OPENED: "watch for an app opening",
    Event.DOWNLOAD_FINISHED: "watch for a download finishing",
}


@dataclass(frozen=True)
class Notification:
    """One thing to tell the user about. `created_at` is when the EVENT happened, which
    is not when it gets delivered — a startup alert read four hours later is only
    meaningful if it says when it was raised."""

    event: str
    title: str
    body: str = ""
    created_at: float = 0.0
    queued: bool = False

    def to_payload(self) -> dict:
        return {
            "event": self.event,
            "title": self.title,
            "body": self.body,
            "created_at": int(self.created_at * 1000),
            "queued": self.queued,
        }


def match_event(phrase: str) -> tuple[Event | None, bool]:
    """Spoken phrase -> (event, supported). `(None, False)` when nothing matches.

    Returns the event even when it isn't supported, because "I can't watch for a download
    finishing yet" and "I didn't understand that" are different answers and only one of
    them is true.
    """
    items: list[tuple[Event, str]] = []
    for event, phrases in _EVENT_PHRASES.items():
        for spoken in phrases:
            items.append((event, spoken))

    result = matching.best_match(phrase, items)
    event: Event | None = None
    if result.resolved and result.best is not None:
        event = result.best.item
    elif result.best is not None and result.best.score >= _EVENT_FALLBACK_SCORE:
        # AMBIGUOUS across phrasings of the SAME event is not ambiguity about the event
        # — "when my computer boots" scores 95 against two different startup phrasings,
        # which is one answer, not two. The score floor is what stops this branch from
        # rescuing a genuine non-match: "my cat sneezes" scores 60 against "my computer
        # starts" (three shared short words) and must NOT become a startup trigger the
        # user never asked for.
        distinct = {scored.item for scored in result.candidates}
        if len(distinct) == 1:
            event = next(iter(distinct))
    if event is None or not _shares_a_content_word(phrase, event):
        if event is not None:
            log.info("event phrase %r scored well against %s but shares no word with it",
                     phrase, event.value)
        return None, False
    return event, event in SUPPORTED_EVENTS


class TriggerEngine:
    """Policy around `store/db.py`'s `triggers` and `notifications` tables."""

    def __init__(self, store: Store) -> None:
        self._store = store

    # ---- manage ---------------------------------------------------------------

    async def create(self, event_phrase: str, message: str | None = None) -> tuple[bool, str]:
        event, supported = match_event(event_phrase)
        if event is None:
            return False, (
                f"I don't know how to watch for '{event_phrase}'. Right now I can tell "
                f"you when this computer starts."
            )
        if not supported:
            what = _UNSUPPORTED_DETAIL.get(event, "watch for that")
            return False, (
                f"I can't {what} yet — the only thing I can watch for so far is this "
                f"computer starting."
            )

        existing = await self._store.list_triggers(event.value)
        if existing:
            return True, (
                f"I'm already set to message you when {_spoken(event)}."
            )

        payload: dict[str, str] = {}
        if message:
            payload["message"] = message
        await self._store.add_trigger(event.value, Action.NOTIFY_PHONE.value, payload)
        log.info("trigger created: %s -> %s", event.value, Action.NOTIFY_PHONE.value)
        return True, (
            f"Done — I'll message your phone when {_spoken(event)}. Two things to know: "
            f"I have to be running for that to fire, and if your phone isn't connected "
            f"the message waits until it is."
        )

    async def delete(self, event_phrase: str) -> tuple[bool, str]:
        event, _supported = match_event(event_phrase)
        if event is None:
            return False, f"I don't have a trigger for '{event_phrase}'."
        rows = await self._store.list_triggers(event.value, enabled_only=False)
        if not rows:
            return False, f"I wasn't set to message you when {_spoken(event)}."
        for row in rows:
            await self._store.delete_trigger(row["id"])
        return True, f"Okay — I won't message you when {_spoken(event)} any more."

    async def list_message(self) -> str:
        rows = await self._store.list_triggers()
        pending = await self._store.undelivered_count()
        if not rows:
            return "You don't have any triggers set up."
        described = []
        for row in rows:
            try:
                event = Event(row["event"])
                described.append(f"message your phone when {_spoken(event)}")
            except ValueError:
                described.append(f"{row['action']} on {row['event']}")
        summary = "I'm set to " + ", and ".join(described) + "."
        if pending:
            summary += (
                f" {pending} notification{'s' if pending != 1 else ''} "
                f"{'are' if pending != 1 else 'is'} still waiting to reach your phone."
            )
        return summary

    # ---- fire -----------------------------------------------------------------

    async def fire(self, event: Event, *, body: str = "") -> list[int]:
        """Run every enabled trigger for `event`. Returns the notification ids queued.

        Queuing rather than sending is the whole point: this runs at agent startup, where
        there is no session and no phone. Delivery is `transport/control.py`'s job, at the
        moment a phone is actually connected.
        """
        rows = await self._store.list_triggers(event.value)
        queued: list[int] = []
        for row in rows:
            if row["action"] != Action.NOTIFY_PHONE.value:
                log.warning("trigger %s has unknown action %r — skipped",
                            row["id"], row["action"])
                continue
            payload = row["payload"] or {}
            title = str(payload.get("message") or _default_title(event))
            notification_id = await self._store.enqueue_notification(
                event.value, title, body or _default_body(event)
            )
            await self._store.note_trigger_fired(row["id"])
            queued.append(notification_id)
            log.info("trigger %s fired for %s -> notification %s",
                     row["id"], event.value, notification_id)
        return queued

    # ---- deliver ---------------------------------------------------------------

    async def pending(self) -> list[tuple[int, Notification]]:
        """Everything waiting for a phone, oldest first, as (id, notification)."""
        rows = await self._store.pending_notifications()
        return [
            (
                row["id"],
                Notification(
                    event=row["event"], title=row["title"], body=row["body"],
                    created_at=row["created_at"], queued=True,
                ),
            )
            for row in rows
        ]

    async def mark_delivered(self, notification_id: int) -> None:
        await self._store.mark_notification_delivered(notification_id)


def _spoken(event: Event) -> str:
    return {
        Event.STARTUP: "this computer starts",
        Event.APP_OPENED: "an app opens",
        Event.DOWNLOAD_FINISHED: "a download finishes",
    }[event]


def _default_title(event: Event) -> str:
    return {
        Event.STARTUP: DEFAULT_STARTUP_TITLE,
        Event.APP_OPENED: "An app was opened",
        Event.DOWNLOAD_FINISHED: "A download finished",
    }[event]


def _default_body(event: Event) -> str:
    if event is Event.STARTUP:
        return (
            "The agent started, which means this computer was turned on or signed in to "
            f"at {time.strftime('%H:%M on %d %b')}."
        )
    return ""
