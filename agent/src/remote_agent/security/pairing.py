"""One-time pairing secret lifecycle.

The agent mints a single random secret at startup (embedded in the console QR alongside
the tunnel URL). `pair.hello` must present it verbatim within its TTL. It is consumed
(invalidated) the moment it is successfully matched, so it can never be replayed — a
fresh secret requires an agent restart. See docs/SECURITY.md §2.1.

`ResumeManager` below is the other half: the credential a phone that has already paired
uses to come back to the same running agent without a new QR (docs/SECURITY.md §2.2a).
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable


class PairingManager:
    def __init__(self, ttl_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl_s = ttl_s
        self._clock = clock
        self._secret: str | None = None
        self._expires_at: float = 0.0

    def issue_secret(self) -> str:
        """Mint a new one-time secret, replacing any unconsumed previous one."""
        self._secret = secrets.token_urlsafe(18)
        self._expires_at = self._clock() + self._ttl_s
        return self._secret

    def validate_and_consume(self, candidate: str) -> bool:
        """Return True iff `candidate` matches the live secret; consumes it either way
        once it has expired, and consumes it on a successful match (single-use)."""
        if self._secret is None:
            return False
        if self._clock() > self._expires_at:
            self._secret = None  # expired — never usable again
            return False
        if not secrets.compare_digest(candidate, self._secret):
            return False
        self._secret = None  # single-use: burn it on success
        return True


class ResumeManager:
    """Reconnect credentials for a phone that has ALREADY paired with THIS agent process.

    The QR secret above is single-use on purpose: it is displayed on a screen, so anyone
    who can see the laptop can read it, and it must stop working the moment it is used.
    That is correct, and it is also why a phone could never come back on its own — every
    reconnect re-presented a secret the agent had already burned, got `pair.reject`, and
    the user had to walk to the laptop for a new QR. For the most common reason to
    reconnect (the user closed the app for an hour and came back) that is a pointless trip,
    because nothing about the agent changed: the Quick Tunnel keeps its hostname for as
    long as the process lives (docs/ARCHITECTURE.md §3b-ii).

    So a successful pairing also mints a *resume token*, and the phone stores it next to
    the URL. Four properties make it a reconnect credential rather than a weakening of §2:

      * **It is never displayed.** It exists only in the agent's memory and in the phone
        that earned it by presenting a valid QR secret in the first place.
      * **It rotates.** `consume()` invalidates the token it accepted, and the caller
        issues a fresh one in `pair.ok`. A stolen token is good for one reconnect and only
        until the real phone reconnects — after which it is simply gone.
      * **It dies with the agent**, deliberately in memory rather than in SQLite. That is
        the same lifetime as the tunnel hostname it is paired with: when the agent
        restarts there is no address to reconnect to anyway, so a durable token would only
        create the illusion of one.
      * **It expires.** `ttl_s` bounds an agent left running for weeks.

    `revoke_all()` is the lost-phone answer (SECURITY.md §2.7) — every stored token stops
    working and the QR becomes the only way back in.
    """

    def __init__(self, ttl_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl_s = ttl_s
        self._clock = clock
        #: token -> (pairing_id, expires_at)
        self._tokens: dict[str, tuple[int, float]] = {}

    def issue(self, pairing_id: int) -> str:
        self._prune()
        token = secrets.token_urlsafe(32)
        self._tokens[token] = (pairing_id, self._clock() + self._ttl_s)
        return token

    def consume(self, candidate: str) -> int | None:
        """Return the pairing id `candidate` belongs to and invalidate it, or None.

        Compared in constant time against every live token: a dict lookup on the raw
        candidate would leak, through timing, whether a guessed prefix was on the right
        track.
        """
        self._prune()
        if not candidate:
            return None
        for token, (pairing_id, _expires) in list(self._tokens.items()):
            if secrets.compare_digest(candidate, token):
                del self._tokens[token]
                return pairing_id
        return None

    def revoke_all(self) -> None:
        self._tokens.clear()

    def _prune(self) -> None:
        now = self._clock()
        for token, (_pairing_id, expires_at) in list(self._tokens.items()):
            if now > expires_at:
                del self._tokens[token]
