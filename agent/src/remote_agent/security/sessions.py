"""Session token issuance and validation.

A session is created only after a successful `pair.hello` (see pairing.py). Every
subsequent message from the phone must carry the issued token; `validate()` is the fail-
closed gate — any ambiguity (unknown token, idle timeout) returns False, never a guess.
Backed by `store/db.py` so sessions survive... nothing yet (Phase 1 keeps it simple, no
reconnect-without-repair), but the persistence seam is there for later phases.
"""

from __future__ import annotations

import secrets
import time

from ..store.db import Store


class SessionManager:
    def __init__(self, store: Store, idle_timeout_s: float) -> None:
        self._store = store
        self._idle_timeout_s = idle_timeout_s

    async def create_session(self, pairing_id: int) -> str:
        token = secrets.token_urlsafe(32)
        await self._store.add_session(token, pairing_id)
        return token

    async def validate(self, token: str) -> bool:
        row = await self._store.get_session(token)
        if row is None:
            return False
        if time.time() - row["last_seen_at"] > self._idle_timeout_s:
            return False
        await self._store.touch_session(token)
        return True
