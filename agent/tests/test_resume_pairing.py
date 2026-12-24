"""Reconnecting to a still-running agent without a new QR (docs/SECURITY.md §2.2a).

Why this exists at all: the QR secret is single-use, and correctly so. The consequence was
that the phone's "remember the last pairing and resume" path could never work — the second
`pair.hello` presented a secret the agent had already burned and got `pair.reject`. The
stored-pairing feature was therefore dead on arrival for every case except one where the
FIRST pairing had failed, which is not the case anyone has.

So the tests here are as much about what a resume token must NOT be as what it is. It is
not a second QR secret (it is never displayed), not a session token (those expire on idle
and do not survive a socket drop), and not durable (an agent restart takes the tunnel
hostname with it, so a token that outlived the process would only promise a reconnect that
cannot happen).
"""

from __future__ import annotations

import json
import time
from uuid import uuid4

from remote_agent.security.pairing import ResumeManager

PROTOCOL_VERSION = 1


def _envelope(type_: str, data: dict, *, seq: int, session: str | None = None) -> str:
    return json.dumps(
        {
            "v": PROTOCOL_VERSION,
            "type": type_,
            "id": str(uuid4()),
            "seq": seq,
            "ts": int(time.time() * 1000),
            "session": session,
            "data": data,
        }
    )


def _hello(secret: str = "", resume: str = "") -> dict:
    return {
        "secret": secret,
        "device_name": "test-phone",
        "pubkey": "abc123",
        "resume": resume,
    }


def _reply(ws, type_: str) -> dict:
    return next(m for m in reversed(ws.sent) if m["type"] == type_)["data"]


class TestResumeManager:
    def test_a_token_works_once(self):
        manager = ResumeManager(ttl_s=60)
        token = manager.issue(pairing_id=7)
        assert manager.consume(token) == 7
        assert manager.consume(token) is None, "a spent token must not work twice"

    def test_an_unknown_token_is_refused(self):
        manager = ResumeManager(ttl_s=60)
        manager.issue(pairing_id=1)
        assert manager.consume("not-a-real-token") is None
        assert manager.consume("") is None

    def test_tokens_expire(self):
        # A settable clock rather than a scripted sequence: how many times `_prune` reads
        # the clock is an implementation detail, and a test that depends on it breaks on
        # a refactor that changed nothing about the behaviour.
        now = [0.0]
        manager = ResumeManager(ttl_s=60, clock=lambda: now[0])
        token = manager.issue(pairing_id=3)
        assert manager.consume(token) == 3, "should work inside the TTL"

        token = manager.issue(pairing_id=3)
        now[0] = 10_000.0
        assert manager.consume(token) is None

    def test_revoking_kills_every_token(self):
        # The lost-phone answer (SECURITY.md §2.7).
        manager = ResumeManager(ttl_s=60)
        tokens = [manager.issue(pairing_id=i) for i in range(3)]
        manager.revoke_all()
        assert all(manager.consume(t) is None for t in tokens)

    def test_tokens_are_long_and_unique(self):
        manager = ResumeManager(ttl_s=60)
        tokens = {manager.issue(pairing_id=1) for _ in range(50)}
        assert len(tokens) == 50
        assert all(len(t) >= 32 for t in tokens)


class TestResumePairing:
    async def test_pair_ok_hands_out_a_resume_token(self, make_connection, pairing):
        conn, ws = make_connection()
        await conn.handle_message(
            _envelope("pair.hello", _hello(secret=pairing.issue_secret()), seq=0)
        )
        assert _reply(ws, "pair.ok")["resume"], "no reconnect token was issued"

    async def test_the_qr_secret_still_cannot_be_replayed(self, make_connection, pairing):
        # The property that made a stored pairing useless is unchanged and deliberate.
        secret = pairing.issue_secret()
        first, ws1 = make_connection()
        await first.handle_message(_envelope("pair.hello", _hello(secret=secret), seq=0))
        assert any(m["type"] == "pair.ok" for m in ws1.sent)

        second, ws2 = make_connection()
        await second.handle_message(_envelope("pair.hello", _hello(secret=secret), seq=0))
        assert any(m["type"] == "pair.reject" for m in ws2.sent)

    async def test_a_resume_token_reconnects_without_a_new_qr(self, make_connection, pairing):
        first, ws1 = make_connection()
        await first.handle_message(
            _envelope("pair.hello", _hello(secret=pairing.issue_secret()), seq=0)
        )
        token = _reply(ws1, "pair.ok")["resume"]

        # A completely fresh connection, an hour later, with no QR anywhere in sight.
        second, ws2 = make_connection()
        await second.handle_message(_envelope("pair.hello", _hello(resume=token), seq=0))
        ok = _reply(ws2, "pair.ok")
        assert ok["session"], "reconnect did not produce a session"

    async def test_the_token_rotates_so_a_captured_one_dies(self, make_connection, pairing):
        first, ws1 = make_connection()
        await first.handle_message(
            _envelope("pair.hello", _hello(secret=pairing.issue_secret()), seq=0)
        )
        token = _reply(ws1, "pair.ok")["resume"]

        second, ws2 = make_connection()
        await second.handle_message(_envelope("pair.hello", _hello(resume=token), seq=0))
        rotated = _reply(ws2, "pair.ok")["resume"]
        assert rotated and rotated != token

        # The one that was just spent is worthless now.
        third, ws3 = make_connection()
        await third.handle_message(_envelope("pair.hello", _hello(resume=token), seq=0))
        assert any(m["type"] == "pair.reject" for m in ws3.sent)

        # ...and the rotated one is what works.
        fourth, ws4 = make_connection()
        await fourth.handle_message(_envelope("pair.hello", _hello(resume=rotated), seq=0))
        assert any(m["type"] == "pair.ok" for m in ws4.sent)

    async def test_a_reconnected_session_can_actually_act(
        self, make_connection, pairing, controller
    ):
        """A session is not proof of anything until it moves the mouse."""
        first, ws1 = make_connection()
        await first.handle_message(
            _envelope("pair.hello", _hello(secret=pairing.issue_secret()), seq=0)
        )
        token = _reply(ws1, "pair.ok")["resume"]

        second, ws2 = make_connection()
        await second.handle_message(_envelope("pair.hello", _hello(resume=token), seq=0))
        session = _reply(ws2, "pair.ok")["session"]

        await second.handle_message(
            _envelope("input.key", {"key": "cmd", "mods": []}, seq=1, session=session)
        )
        assert controller.keys[-1] == ("cmd", [])

    async def test_a_bogus_resume_token_falls_back_to_the_qr_secret(
        self, make_connection, pairing
    ):
        # A phone holding a token from a PREVIOUS agent process must still be able to
        # pair by scanning, rather than being locked out by its own stale credential.
        conn, ws = make_connection()
        await conn.handle_message(
            _envelope(
                "pair.hello",
                _hello(secret=pairing.issue_secret(), resume="stale-from-last-boot"),
                seq=0,
            )
        )
        assert any(m["type"] == "pair.ok" for m in ws.sent)

    async def test_neither_credential_is_one_rejection(self, make_connection):
        conn, ws = make_connection()
        await conn.handle_message(
            _envelope("pair.hello", _hello(secret="wrong", resume="also-wrong"), seq=0)
        )
        assert any(m["type"] == "pair.reject" for m in ws.sent)
        # The phone is not told WHICH credential was wrong; it cannot act on the
        # difference and the distinction is an oracle.
        assert not any(m["type"] == "pair.ok" for m in ws.sent)

    async def test_an_empty_resume_field_is_not_a_credential(self, make_connection, server):
        # The empty string must never match "no tokens issued yet".
        conn, ws = make_connection()
        await conn.handle_message(_envelope("pair.hello", _hello(resume=""), seq=0))
        assert any(m["type"] == "pair.reject" for m in ws.sent)

    async def test_tokens_do_not_survive_the_process(self, server):
        # Held in memory deliberately: an agent restart takes the tunnel hostname with it,
        # so a durable token would promise a reconnect that cannot happen.
        token = server.resume.issue(pairing_id=1)
        assert server.resume.consume(token) == 1
        fresh = ResumeManager(ttl_s=60)  # stands in for the next agent process
        assert fresh.consume(token) is None
