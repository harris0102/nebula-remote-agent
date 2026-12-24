"""Tests for transport/control.py — envelope validation, replay rejection, pairing.

Exercises `_Connection.handle_message` directly against a FakeWebSocket so no real
socket/network is needed (see conftest.py). This is the same code path a real
websockets ServerConnection drives.
"""

from __future__ import annotations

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


async def _pair(conn, ws, secret: str, seq: int = 0) -> str:
    await conn.handle_message(
        _envelope(
            "pair.hello",
            {"secret": secret, "device_name": "test-phone", "pubkey": "abc123"},
            seq=seq,
        )
    )
    reply = next(m for m in ws.sent if m["type"] == "pair.ok")
    return reply["data"]["session"]


# ---------------------------------------------------------------------------
# (a) envelope validation
# ---------------------------------------------------------------------------

class TestEnvelopeValidation:
    async def test_malformed_json_gets_invalid_envelope_error(self, make_connection):
        conn, ws = make_connection()
        await conn.handle_message("{not json")
        assert ws.sent[-1]["type"] == "error"
        assert ws.sent[-1]["data"]["code"] == "invalid_envelope"

    async def test_non_object_json_gets_invalid_envelope_error(self, make_connection):
        conn, ws = make_connection()
        await conn.handle_message(json.dumps([1, 2, 3]))
        assert ws.sent[-1]["data"]["code"] == "invalid_envelope"

    async def test_version_mismatch(self, make_connection):
        conn, ws = make_connection()
        await conn.handle_message(
            json.dumps(
                {
                    "v": 99,
                    "type": "session.ping",
                    "id": "x",
                    "seq": 0,
                    "ts": 0,
                    "data": {},
                }
            )
        )
        assert ws.sent[-1]["type"] == "error"
        assert ws.sent[-1]["data"]["code"] == "version_mismatch"

    async def test_unknown_type(self, make_connection):
        conn, ws = make_connection()
        await conn.handle_message(
            json.dumps(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "totally.bogus",
                    "id": "x",
                    "seq": 0,
                    "ts": 0,
                    "data": {},
                }
            )
        )
        assert ws.sent[-1]["data"]["code"] == "unknown_type"

    async def test_schema_violation_gets_invalid_envelope(self, make_connection):
        conn, ws = make_connection()
        # valid type/v but missing required envelope fields (id, seq, ts)
        await conn.handle_message(
            json.dumps({"v": PROTOCOL_VERSION, "type": "session.ping", "data": {}})
        )
        assert ws.sent[-1]["data"]["code"] == "invalid_envelope"

    async def test_bad_input_never_crashes_the_handler(self, make_connection):
        conn, ws = make_connection()
        # A pile of garbage should each just produce an error, not raise.
        for junk in ["", "null", "42", '{"v": 1}', "{}"]:
            await conn.handle_message(junk)
        assert all(m["type"] == "error" for m in ws.sent)


# ---------------------------------------------------------------------------
# (b) seq replay rejection
# ---------------------------------------------------------------------------

class TestSeqReplay:
    async def test_replayed_seq_is_rejected_and_connection_closed(
        self, make_connection, pairing
    ):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope("input.mouse_move", {"x": 0.5, "y": 0.5}, seq=1, session=token)
        )
        assert ws.sent[-1]["type"] != "error"
        assert conn._server.controller.moves == [(0.5, 0.5)]

        # Replay the same seq again.
        await conn.handle_message(
            _envelope("input.mouse_move", {"x": 0.9, "y": 0.9}, seq=1, session=token)
        )
        assert ws.sent[-1]["type"] == "error"
        assert ws.sent[-1]["data"]["code"] == "replay"
        assert ws.closed is True
        # The replayed move must never have reached the controller.
        assert conn._server.controller.moves == [(0.5, 0.5)]

    async def test_out_of_order_lower_seq_is_rejected(self, make_connection, pairing):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=5)

        await conn.handle_message(
            _envelope("input.mouse_move", {"x": 0.1, "y": 0.1}, seq=3, session=token)
        )
        assert ws.sent[-1]["data"]["code"] == "replay"
        assert ws.closed is True

    async def test_message_without_session_is_unauthorized(self, make_connection):
        conn, ws = make_connection()
        await conn.handle_message(
            _envelope("input.mouse_move", {"x": 0.1, "y": 0.1}, seq=0, session=None)
        )
        assert ws.sent[-1]["data"]["code"] == "unauthorized"
        assert ws.closed is True

    async def test_wrong_session_token_is_unauthorized(self, make_connection, pairing):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope(
                "input.mouse_move", {"x": 0.1, "y": 0.1}, seq=1, session="not-the-real-token"
            )
        )
        assert ws.sent[-1]["data"]["code"] == "unauthorized"
        assert ws.closed is True


# ---------------------------------------------------------------------------
# (c) pairing success
# ---------------------------------------------------------------------------

class TestPairingSuccess:
    async def test_pair_hello_with_correct_secret_issues_session(
        self, make_connection, pairing
    ):
        conn, ws = make_connection()
        secret = pairing.issue_secret()

        await conn.handle_message(
            _envelope(
                "pair.hello",
                {"secret": secret, "device_name": "harry-phone", "pubkey": "pk"},
                seq=0,
            )
        )

        reply = next(m for m in ws.sent if m["type"] == "pair.ok")
        assert reply["data"]["session"]
        assert reply["data"]["capabilities"]["os"] == "fake"
        assert conn.session_token == reply["data"]["session"]
        # Frame pump autostart is off for this fixture (see conftest.py) so pairing here
        # produces exactly one message — the screen stream's own behavior is covered by
        # test_frame_pump.py.
        assert [m["type"] for m in ws.sent] == ["pair.ok"]

    async def test_pair_hello_with_wrong_secret_is_rejected(self, make_connection, pairing):
        conn, ws = make_connection()
        pairing.issue_secret()

        await conn.handle_message(
            _envelope(
                "pair.hello",
                {"secret": "definitely-wrong", "device_name": "x", "pubkey": "pk"},
                seq=0,
            )
        )
        assert ws.sent[-1]["type"] == "pair.reject"
        assert conn.session_token is None

    async def test_secret_is_single_use(self, make_connection, pairing):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        await _pair(conn, ws, secret, seq=0)

        # A second connection trying the same (now-consumed) secret must fail.
        conn2, ws2 = make_connection()
        await conn2.handle_message(
            _envelope(
                "pair.hello", {"secret": secret, "device_name": "y", "pubkey": "pk2"}, seq=0
            )
        )
        assert ws2.sent[-1]["type"] == "pair.reject"


# ---------------------------------------------------------------------------
# (d) pairing-secret expiry
# ---------------------------------------------------------------------------

class TestPairingExpiry:
    async def test_expired_secret_is_rejected(self, make_connection, pairing, clock):
        conn, ws = make_connection()
        secret = pairing.issue_secret()  # ttl_s=120, fixture clock starts at t=1000

        clock.advance(121)  # past the TTL

        await conn.handle_message(
            _envelope(
                "pair.hello", {"secret": secret, "device_name": "x", "pubkey": "pk"}, seq=0
            )
        )
        assert ws.sent[-1]["type"] == "pair.reject"
        assert conn.session_token is None

    async def test_secret_still_valid_just_before_ttl(self, make_connection, pairing, clock):
        conn, ws = make_connection()
        secret = pairing.issue_secret()

        clock.advance(119)  # still inside the 120s TTL

        await conn.handle_message(
            _envelope(
                "pair.hello", {"secret": secret, "device_name": "x", "pubkey": "pk"}, seq=0
            )
        )
        assert any(m["type"] == "pair.ok" for m in ws.sent)


# ---------------------------------------------------------------------------
# (e) relative pointer input — trackpad-style (docs/PROTOCOL.md)
# ---------------------------------------------------------------------------

class TestRelativeInput:
    async def test_mouse_move_rel_dispatches_to_controller(self, make_connection, pairing):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope("input.mouse_move_rel", {"dx": 0.02, "dy": -0.01}, seq=1, session=token)
        )

        assert ws.sent[-1]["type"] != "error"
        assert conn._server.controller.relative_moves == [(0.02, -0.01)]

    async def test_mouse_move_rel_accepts_deltas_outside_0_1(self, make_connection, pairing):
        # Deliberately unbounded on the wire — a fast swipe can exceed 1.0 in a single
        # delta; only the resulting cursor *position* gets clamped, agent-side.
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope("input.mouse_move_rel", {"dx": 1.5, "dy": -2.3}, seq=1, session=token)
        )

        assert ws.sent[-1]["type"] != "error"
        assert conn._server.controller.relative_moves == [(1.5, -2.3)]

    async def test_mouse_move_rel_missing_fields_is_invalid_envelope(
        self, make_connection, pairing
    ):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope("input.mouse_move_rel", {"dx": 0.1}, seq=1, session=token)
        )

        assert ws.sent[-1]["type"] == "error"
        assert ws.sent[-1]["data"]["code"] == "invalid_envelope"
        assert conn._server.controller.relative_moves == []

    async def test_mouse_down_and_up_dispatch_with_button(self, make_connection, pairing):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope("input.mouse_down", {"button": "left"}, seq=1, session=token)
        )
        await conn.handle_message(
            _envelope("input.mouse_up", {"button": "left"}, seq=2, session=token)
        )

        assert conn._server.controller.mouse_downs == ["left"]
        assert conn._server.controller.mouse_ups == ["left"]

    async def test_mouse_down_defaults_button_to_left(self, make_connection, pairing):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(_envelope("input.mouse_down", {}, seq=1, session=token))

        assert conn._server.controller.mouse_downs == ["left"]

    async def test_mouse_down_right_button_for_right_click_gesture(
        self, make_connection, pairing
    ):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope("input.mouse_down", {"button": "right"}, seq=1, session=token)
        )
        await conn.handle_message(
            _envelope("input.mouse_up", {"button": "right"}, seq=2, session=token)
        )

        assert conn._server.controller.mouse_downs == ["right"]
        assert conn._server.controller.mouse_ups == ["right"]

    async def test_mouse_double_click_dispatches_to_controller(self, make_connection, pairing):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope("input.mouse_double_click", {"button": "left"}, seq=1, session=token)
        )

        assert conn._server.controller.double_clicks == ["left"]

    async def test_scroll_dispatches_rounded_wheel_steps(self, make_connection, pairing):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope("input.scroll", {"dx": 0.0, "dy": 2.6}, seq=1, session=token)
        )

        assert ws.sent[-1]["type"] != "error"
        assert conn._server.controller.scrolls == [(0, 3)]

    async def test_scroll_that_rounds_to_zero_is_a_silent_no_op(self, make_connection, pairing):
        conn, ws = make_connection()
        secret = pairing.issue_secret()
        token = await _pair(conn, ws, secret, seq=0)

        await conn.handle_message(
            _envelope("input.scroll", {"dx": 0.2, "dy": -0.3}, seq=1, session=token)
        )

        assert ws.sent[-1]["type"] != "error"
        assert conn._server.controller.scrolls == []
