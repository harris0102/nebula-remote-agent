"""Characters, the absolute pointer, and the soft reset — the three gaps found in use.

Split out of `test_input_keys.py` because it answers a different question. That file asks
"is this key NAME one the agent will press?"; this one asks "does every character a person
can type actually arrive, and can the phone put the desktop back when something is stuck?"

The reported failure was *"typing @ does nothing"*, with two suggested causes: the key
vocabulary rejecting symbols, or characters being routed as key names. Both are checked
here, and the interesting result is that neither is true at this layer — which is exactly
why the tests are worth keeping. A regression report that names a symptom is only useful
if the layers underneath it can each say, on demand, whether they are the one at fault:

  * `normalize_key` passes a single printable character through untouched (that is how a
    chord names its `c`), so the vocabulary is not a filter on characters;
  * `input.text` is never checked against that vocabulary at all, so nothing there can
    drop a character on its way to the desktop;
  * and what the phone sends arrives at the controller byte-for-byte.

Above this sits the phone's own text field (`phone/test/keyboard_test.dart`) and below it
the OS backend (`agent/scripts/live_text_check.py`, which types into a real window and
reads the result back). Those three checks together cover the whole path; this one covers
the middle of it.
"""

from __future__ import annotations

import json
import time
from uuid import uuid4

import pytest
from shared.protocol.messages import normalize_key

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


#: Every printable ASCII symbol the phone's keyboard can produce. Listed one character at
#: a time rather than as a single blob so a failure names the character that broke — "the
#: special characters test failed" is not an actionable report, and this table exists
#: because of a bug report of exactly that shape.
PRINTABLE_SYMBOLS = [
    "@", "#", "$", "%", "&", "*", "(", ")", "_", "-", "+", "=",
    "[", "]", "{", "}", ";", ":", "'", '"', "\\", "|", "/",
    "<", ">", "?", "~", "`", "!", "^", ",", ".", " ",
]
DIGITS = list("0123456789")

#: `input.text` carries a Python/Dart string, not bytes, so non-ASCII is a transport
#: non-issue — but whether it can be TYPED is a backend question, answered live by
#: `scripts/live_text_check.py`. What is asserted here is only that nothing in the
#: protocol layer mangles or refuses it.
NON_ASCII = ["é", "ü", "ñ", "€", "£", "—", "…", "中", "🙂"]


class TestEveryPrintableCharacterGoesThroughTheTextPath:
    @pytest.mark.parametrize("ch", PRINTABLE_SYMBOLS + DIGITS)
    def test_the_key_vocabulary_does_not_reject_a_printable_character(self, ch):
        assert normalize_key(ch) == ch

    @pytest.mark.parametrize("ch", PRINTABLE_SYMBOLS + DIGITS + NON_ASCII)
    async def test_one_character_arrives_verbatim(
        self, ch, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.text", {"text": ch}, seq=1, session=session)
        )
        assert not [m for m in ws.sent if m["type"] == "error"], f"{ch!r} was rejected"
        assert controller.typed_text[-1] == ch

    async def test_an_email_address_survives_its_at_sign(
        self, make_connection, pairing, controller
    ):
        # The exact case from the report, kept as its own named test: "@ in the middle of
        # a word" is what a person actually types, and a per-character table would still
        # pass if the surrounding string were being split or trimmed somewhere.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope(
                "input.text", {"text": "test.user.60@example.com"}, seq=1, session=session
            )
        )
        assert controller.typed_text[-1] == "test.user.60@example.com"

    async def test_the_whole_symbol_set_in_one_message(
        self, make_connection, pairing, controller
    ):
        blob = "".join(PRINTABLE_SYMBOLS)
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.text", {"text": blob}, seq=1, session=session)
        )
        assert controller.typed_text[-1] == blob

    @pytest.mark.parametrize("ch", PRINTABLE_SYMBOLS + DIGITS)
    async def test_a_single_character_sent_as_a_key_is_still_accepted(
        self, ch, make_connection, pairing, controller
    ):
        # One character through `input.key` is legal and must STAY legal — it is how a
        # chord names its letter. What it must never become is a second, unvalidated text
        # channel, which is what the next test pins down.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.key", {"key": ch, "mods": []}, seq=1, session=session)
        )
        assert controller.keys[-1] == (ch, [])

    async def test_a_string_of_characters_is_still_not_a_key(
        self, make_connection, pairing, controller
    ):
        # The line that must not move while fixing routing. `PlatformController.key`
        # types an unrecognised name as a literal string, so widening `input.key` to
        # accept multi-character values would turn "press one key" into "type anything,
        # unvalidated" — the reason the vocabulary exists at all.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        before = len(controller.keys)
        await conn.handle_message(
            _envelope(
                "input.key", {"key": "@example.com", "mods": []}, seq=1, session=session
            )
        )
        assert ws.sent[-1]["data"]["code"] == "invalid_envelope"
        assert len(controller.keys) == before


class TestAbsolutePointer:
    """`input.mouse_move` / `input.mouse_click` — what direct-touch pointer mode sends.

    `input.mouse_click` was defined from Phase 1 and answered `not_implemented` for as
    long as trackpad mode was the only mode. That is the same shape of gap `input.key`
    had before it: a message the phone can send, a handler that politely refuses, and no
    layer in between looking wrong.
    """

    async def test_an_absolute_click_reaches_the_controller(
        self, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope(
                "input.mouse_click",
                {"button": "left", "x": 0.25, "y": 0.75},
                seq=1,
                session=session,
            )
        )
        assert controller.clicks[-1] == ("left", 0.25, 0.75)
        assert not [m for m in ws.sent if m["type"] == "error"]

    async def test_a_right_click_carries_its_button(
        self, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope(
                "input.mouse_click",
                {"button": "right", "x": 0.5, "y": 0.5},
                seq=1,
                session=session,
            )
        )
        assert controller.clicks[-1][0] == "right"

    async def test_an_absolute_move_reaches_the_controller(
        self, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.mouse_move", {"x": 0.1, "y": 0.9}, seq=1, session=session)
        )
        assert controller.moves[-1] == (0.1, 0.9)

    async def test_it_is_no_longer_reported_as_not_implemented(
        self, make_connection, pairing
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope(
                "input.mouse_click",
                {"button": "left", "x": 0.1, "y": 0.1},
                seq=1,
                session=session,
            )
        )
        codes = [m["data"].get("code") for m in ws.sent if m["type"] == "error"]
        assert "not_implemented" not in codes

    async def test_an_out_of_range_coordinate_is_refused(
        self, make_connection, pairing, controller
    ):
        # Absolute coordinates ARE bounded 0..1, unlike relative deltas, which are
        # deliberately not: a fast swipe can legitimately exceed 1.0 in one delta, but a
        # click outside the screen is a bug on the sender.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        before = len(controller.clicks)
        await conn.handle_message(
            _envelope(
                "input.mouse_click",
                {"button": "left", "x": 1.4, "y": 0.5},
                seq=1,
                session=session,
            )
        )
        assert ws.sent[-1]["data"]["code"] == "invalid_envelope"
        assert len(controller.clicks) == before


class TestInputReset:
    """`input.reset` — the phone's soft reset.

    The state this undoes is the only state in the protocol nothing else can clear,
    because every other input message adds to it. It is also state a user cannot diagnose
    from the screen: a left button left down turns every later tap into a rubber-band
    selection, with nothing on the desktop to say why.
    """

    async def test_it_releases_every_mouse_button(
        self, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(_envelope("input.reset", {}, seq=1, session=session))
        assert controller.reset_input_calls == 1
        # Asserted through the portable contract in platform/base.py rather than the call
        # counter alone: what matters is that the buttons were released, not that a method
        # was reached.
        assert controller.mouse_ups[-3:] == ["left", "right", "middle"]

    async def test_it_acknowledges_so_silence_is_distinguishable(
        self, make_connection, pairing
    ):
        # "The agent never heard me" and "the agent reset and the picture still has not
        # come back" are different problems with different fixes, and the phone tells them
        # apart by whether this reply arrives.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(_envelope("input.reset", {}, seq=1, session=session))
        status = [m for m in ws.sent if m["type"] == "agent.status"]
        assert status[-1]["data"] == {"state": "done", "message": "input reset"}

    async def test_it_recovers_a_drag_whose_mouse_up_never_arrived(
        self, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.mouse_down", {"button": "left"}, seq=1, session=session)
        )
        assert controller.mouse_downs == ["left"]
        await conn.handle_message(_envelope("input.reset", {}, seq=2, session=session))
        assert "left" in controller.mouse_ups

    async def test_it_does_not_stop_the_stream_or_the_session(
        self, make_connection, pairing
    ):
        # The whole point of it being SOFT. `control.stop` tears the picture down, and
        # needing the panic button to unstick a mouse button is the trade this avoids.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(_envelope("input.reset", {}, seq=1, session=session))
        assert not ws.closed
        assert conn.session_token == session
        assert not [m for m in ws.sent if m["type"] == "error"]

    async def test_unauthenticated_reset_is_refused(self, make_connection, controller):
        # Fail closed (docs/SECURITY.md §4). Releasing input is harmless in itself, but
        # "harmless" is not a category this transport has — everything needs a session.
        conn, ws = make_connection()
        await conn.handle_message(_envelope("input.reset", {}, seq=1, session="nope"))
        assert ws.sent[-1]["type"] == "error"
        assert controller.reset_input_calls == 0
