"""`control.cancel` — aborting the command in flight, and nothing else.

Written during an audit that found this path implemented on both sides, described in the
phone's UI comments, and covered by no test at all. It is worth its own file because
"cancel" and "stop" are one word apart in the source and worlds apart in consequence:

  * `control.stop` is the panic button. It halts everything AND tears down the screen
    stream, which on a phone means the picture goes away.
  * `control.cancel` means "I changed my mind about THIS command". The session, the video
    pump and the cursor pump all keep running.

If cancel ever quietly acquired stop's behaviour, the symptom would be "my video keeps
disappearing" and nothing would point here. So the pumps surviving is asserted explicitly
rather than assumed.
"""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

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


async def _pair(conn, ws, secret: str) -> str:
    await conn.handle_message(
        _envelope(
            "pair.hello",
            {"secret": secret, "device_name": "test-phone", "pubkey": "abc123"},
            seq=0,
        )
    )
    return next(m for m in ws.sent if m["type"] == "pair.ok")["data"]["session"]


def _sent(ws, type_: str) -> list[dict]:
    return [m["data"] for m in ws.sent if m["type"] == type_]


async def _start_endless_command(conn) -> asyncio.Event:
    """Give the connection a command task that will never finish on its own."""
    started = asyncio.Event()

    async def never_finishes():
        started.set()
        await asyncio.sleep(3600)

    conn._command_task = asyncio.ensure_future(never_finishes())
    await started.wait()
    return started


class TestCancel:
    async def test_the_command_in_flight_is_actually_cancelled(
        self, make_connection, pairing
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await _start_endless_command(conn)
        task = conn._command_task

        await conn.handle_message(_envelope("control.cancel", {}, seq=1, session=session))

        assert task.cancelled() or task.done()
        assert conn._command_task is None

    async def test_it_says_it_stopped(self, make_connection, pairing):
        # Silence would be indistinguishable from the cancel being lost.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await _start_endless_command(conn)

        await conn.handle_message(_envelope("control.cancel", {}, seq=1, session=session))

        assert {"state": "done", "message": ""} in _sent(ws, "agent.status")
        assert any("Stopped" in s["text"] for s in _sent(ws, "agent.say"))

    async def test_cancelling_nothing_is_quiet_but_still_clears_the_status(
        self, make_connection, pairing
    ):
        # Tapping cancel just as a command finishes must not apologise for stopping
        # something that had already stopped.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())

        await conn.handle_message(_envelope("control.cancel", {}, seq=1, session=session))

        assert {"state": "done", "message": ""} in _sent(ws, "agent.status")
        assert not _sent(ws, "agent.say")

    async def test_it_does_not_tear_down_the_video_stream(self, make_connection, pairing):
        # THE distinction from `control.stop`. A user who changes their mind about one
        # command has not asked to lose the picture.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        conn._start_media_pumps()
        assert conn._pump_task is not None and conn._cursor_task is not None
        await _start_endless_command(conn)

        await conn.handle_message(_envelope("control.cancel", {}, seq=1, session=session))

        assert conn._pump_task is not None and not conn._pump_task.done()
        assert conn._cursor_task is not None and not conn._cursor_task.done()

    async def test_it_does_not_end_the_session(self, make_connection, pairing, controller):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await _start_endless_command(conn)
        await conn.handle_message(_envelope("control.cancel", {}, seq=1, session=session))

        # The session token still works, which is the whole difference from a teardown.
        await conn.handle_message(
            _envelope("input.key", {"key": "esc", "mods": []}, seq=2, session=session)
        )
        assert controller.keys[-1] == ("esc", [])

    async def test_it_retracts_what_the_cancelled_command_taught(
        self, make_connection, pairing, server
    ):
        # ARCHITECTURE.md §5c: cancelling is a negative signal. A command the user stopped
        # is not evidence that whatever it guessed was right.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())

        retractions: list[str] = []
        original = server.memory.retract_current_command

        async def spy(reason: str) -> None:
            retractions.append(reason)
            await original(reason)

        server.memory.retract_current_command = spy
        await _start_endless_command(conn)

        await conn.handle_message(_envelope("control.cancel", {}, seq=1, session=session))

        assert retractions, "cancelling did not retract what the command taught"
        assert "cancel" in retractions[0].lower()

    async def test_an_unauthenticated_cancel_is_refused(self, make_connection, pairing):
        # Fail closed (docs/SECURITY.md §4). Cancel is cheap, but it is still a lever on
        # someone else's session.
        conn, ws = make_connection()
        await _pair(conn, ws, pairing.issue_secret())
        await _start_endless_command(conn)
        task = conn._command_task

        await conn.handle_message(
            _envelope("control.cancel", {}, seq=1, session="not-a-real-token")
        )

        assert ws.sent[-1]["type"] == "error"
        assert not task.done(), "an unauthenticated message cancelled a real command"
        task.cancel()
