"""In-memory per-session conversational context — groundwork for Phase 4.

Keeps the last N exchanges (transcript + action taken + outcome) for one session, so a
future Phase 4 LLM loop can resolve references like "click the second one" / "now do
that again". Phase 3 only ever WRITES here — nothing reads it back yet; this is pure
groundwork, exposed as a clean interface so Phase 4 can consume it without touching
Phase 3's code.

Deliberately in-memory, not persisted: this is live conversational short-term memory,
not an audit trail (see store/db.py's action_log for the durable, persisted record) — it
should NOT survive an agent restart or even a reconnect; a fresh session starts clean.
One `SessionContext` per `_Connection` (transport/control.py) is enough, since this
codebase mints a brand-new session token on every `pair.hello` — sessions are never
resumed across reconnects, so "per session" and "per connection" are the same thing here.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Exchange:
    transcript: str  # what the user said, after wake-word stripping
    action_name: str | None  # fast-path action name, or None if nothing matched
    success: bool | None  # execution outcome, or None if not applicable (no match)
    ts: float = field(default_factory=time.time)


class SessionContext:
    """Ring buffer of the last `max_exchanges` exchanges. Not thread-safe beyond
    Python's GIL — used from a single asyncio connection handler, never shared."""

    def __init__(self, max_exchanges: int = 10) -> None:
        self._exchanges: deque[Exchange] = deque(maxlen=max_exchanges)
        # The last file this session actually opened. "tag this as tonight's assignment"
        # has no filename in it at all — "this" means whatever was just opened — so
        # something has to remember what that was, and it belongs with the rest of the
        # session's short-term memory rather than in the tag store (which holds durable
        # user data, not "what were we just doing").
        self._last_file: str | None = None

    def record_file(self, path: str) -> None:
        self._last_file = path

    @property
    def last_file(self) -> str | None:
        return self._last_file

    def record(
        self, transcript: str, action_name: str | None, success: bool | None
    ) -> None:
        self._exchanges.append(
            Exchange(transcript=transcript, action_name=action_name, success=success)
        )

    @property
    def recent(self) -> list[Exchange]:
        """Oldest first, most recent last — at most `max_exchanges` entries."""
        return list(self._exchanges)

    @property
    def last(self) -> Exchange | None:
        return self._exchanges[-1] if self._exchanges else None

    def clear(self) -> None:
        self._exchanges.clear()
        self._last_file = None
