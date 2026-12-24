"""`input.key` / `input.text` — the vocabulary, and the handlers that enforce it.

Both message types were defined in the protocol from Phase 1 and sat in
`transport/control.py`'s `_NOT_IMPLEMENTED_TYPES` until now, so the phone's keyboard panel
sent messages the agent answered with `not_implemented`. Every layer looked right in
isolation and the feature did nothing — which is the failure this file exists to stop
recurring.

The most important test here is `TestVocabularyMatchesPynput`. `PlatformController.key`
resolves a name with `getattr(pynput.keyboard.Key, name)`, so a canonical name pynput does
not have is not a caught error, it is a `ValueError` raised inside an executor at the
moment the user presses a button. That is exactly what happened: the vocabulary said
`escape`, pynput calls it `esc`, and only pressing the key on a real desktop revealed it.
"""

from __future__ import annotations

import json
import time
from uuid import uuid4

import pytest
from shared.protocol.messages import (
    CANONICAL_KEYS,
    KEY_ALIASES,
    MODIFIER_KEYS,
    normalize_key,
    normalize_mods,
)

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


class TestVocabularyMatchesPynput:
    """Every canonical name must be a real key on the library that presses it."""

    def test_every_canonical_name_exists_in_pynput(self):
        pynput_keyboard = pytest.importorskip("pynput.keyboard")
        names = {k.name for k in pynput_keyboard.Key}
        missing = sorted(name for name in CANONICAL_KEYS if name not in names)
        assert not missing, (
            f"these canonical key names do not exist in pynput: {missing}. "
            "PlatformController.key resolves names by attribute lookup, so each of these "
            "raises ValueError in an executor when the user presses the button."
        )

    def test_every_alias_resolves_to_a_canonical_name(self):
        unresolved = sorted(
            f"{alias} -> {target}"
            for alias, target in KEY_ALIASES.items()
            if target not in CANONICAL_KEYS
        )
        assert not unresolved, f"aliases pointing at nothing: {unresolved}"

    def test_modifiers_are_canonical_too(self):
        # `mods` are pressed with the same attribute lookup as `key`.
        assert MODIFIER_KEYS <= CANONICAL_KEYS

    def test_the_escape_regression_specifically(self):
        # Pinned by name because this one shipped: the panel's Esc button sent "escape",
        # which pynput rejects.
        assert normalize_key("escape") == "esc"
        assert normalize_key("esc") == "esc"


class TestNormalization:
    def test_the_windows_key_has_one_canonical_name_and_many_spellings(self):
        for spelling in ("cmd", "win", "windows", "super", "meta", "start", "Windows"):
            assert normalize_key(spelling) == "cmd", spelling

    def test_a_single_printable_character_passes_through(self):
        assert normalize_key("c") == "c"
        assert normalize_key("Z") == "Z"
        assert normalize_key("7") == "7"

    def test_a_control_character_is_not_a_key(self):
        # It would be "pressed" as garbage rather than rejected.
        assert normalize_key("\x00") is None
        assert normalize_key("\n") is None

    def test_an_unknown_name_is_refused_rather_than_typed(self):
        # This is the security property: PlatformController.key falls back to treating an
        # unrecognized name as a literal string, so an unvalidated field would turn
        # "press one key" into "type anything".
        assert normalize_key("rm -rf /") is None
        assert normalize_key("f99") is None
        assert normalize_key("") is None

    def test_spacing_and_case_are_tolerated(self):
        assert normalize_key("Page Down") == "page_down"
        assert normalize_key("page-down") == "page_down"

    def test_mods_are_deduplicated_and_order_stable(self):
        assert normalize_mods(["ctrl", "Shift", "ctrl"]) == ["ctrl", "shift"]

    def test_one_bad_mod_fails_the_whole_list(self):
        # Dropping the offender would silently send a bare `c` where `ctrl+c` was meant.
        assert normalize_mods(["ctrl", "bogus"]) is None


class TestKeyHandler:
    async def test_a_named_key_reaches_the_controller(self, make_connection, pairing, controller):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.key", {"key": "esc", "mods": []}, seq=1, session=session)
        )
        assert controller.keys[-1] == ("esc", [])

    async def test_the_windows_key(self, make_connection, pairing, controller):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.key", {"key": "cmd", "mods": []}, seq=1, session=session)
        )
        assert controller.keys[-1] == ("cmd", [])

    async def test_alt_tab(self, make_connection, pairing, controller):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.key", {"key": "tab", "mods": ["alt"]}, seq=1, session=session)
        )
        assert controller.keys[-1] == ("tab", ["alt"])

    async def test_a_chord(self, make_connection, pairing, controller):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        for seq, letter in enumerate(("c", "v", "a", "z"), start=1):
            await conn.handle_message(
                _envelope(
                    "input.key", {"key": letter, "mods": ["ctrl"]}, seq=seq, session=session
                )
            )
        assert controller.keys[-4:] == [
            ("c", ["ctrl"]),
            ("v", ["ctrl"]),
            ("a", ["ctrl"]),
            ("z", ["ctrl"]),
        ]

    async def test_the_arrow_keys(self, make_connection, pairing, controller):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        for seq, name in enumerate(("up", "down", "left", "right"), start=1):
            await conn.handle_message(
                _envelope("input.key", {"key": name, "mods": []}, seq=seq, session=session)
            )
        assert [k for k, _ in controller.keys[-4:]] == ["up", "down", "left", "right"]

    async def test_an_alias_is_normalized_before_it_reaches_the_controller(
        self, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.key", {"key": "win", "mods": []}, seq=1, session=session)
        )
        # The controller sees pynput's name, never the phone's spelling.
        assert controller.keys[-1] == ("cmd", [])

    async def test_an_unknown_key_is_an_error_and_presses_nothing(
        self, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        before = len(controller.keys)
        await conn.handle_message(
            _envelope(
                "input.key", {"key": "self destruct", "mods": []}, seq=1, session=session
            )
        )
        assert ws.sent[-1]["type"] == "error"
        assert ws.sent[-1]["data"]["code"] == "invalid_envelope"
        assert len(controller.keys) == before

    async def test_an_unknown_modifier_is_an_error(self, make_connection, pairing, controller):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        before = len(controller.keys)
        await conn.handle_message(
            _envelope("input.key", {"key": "c", "mods": ["hyper"]}, seq=1, session=session)
        )
        assert ws.sent[-1]["data"]["code"] == "invalid_envelope"
        assert len(controller.keys) == before

    async def test_it_is_no_longer_reported_as_not_implemented(
        self, make_connection, pairing
    ):
        # The actual regression: the type was defined, routed, and answered with
        # "not_implemented" — so the phone's keyboard did nothing at all.
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.key", {"key": "tab", "mods": []}, seq=1, session=session)
        )
        codes = [m["data"].get("code") for m in ws.sent if m["type"] == "error"]
        assert "not_implemented" not in codes


class TestTextHandler:
    async def test_text_reaches_the_controller(self, make_connection, pairing, controller):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        await conn.handle_message(
            _envelope("input.text", {"text": "hello laptop"}, seq=1, session=session)
        )
        assert controller.typed_text[-1] == "hello laptop"

    async def test_empty_text_is_a_no_op_not_an_error(
        self, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        before = len(controller.typed_text)
        await conn.handle_message(
            _envelope("input.text", {"text": ""}, seq=1, session=session)
        )
        assert len(controller.typed_text) == before
        assert not [m for m in ws.sent if m["type"] == "error"]

    async def test_an_enormous_paste_is_refused(self, make_connection, pairing, controller):
        # pynput types character by character, so an unbounded string is an unbounded
        # executor job — one message should not be able to hold the pool for a minute.
        from remote_agent.transport.control import MAX_INPUT_TEXT_CHARS

        conn, ws = make_connection()
        session = await _pair(conn, ws, pairing.issue_secret())
        before = len(controller.typed_text)
        await conn.handle_message(
            _envelope(
                "input.text",
                {"text": "x" * (MAX_INPUT_TEXT_CHARS + 1)},
                seq=1,
                session=session,
            )
        )
        assert ws.sent[-1]["data"]["code"] == "invalid_envelope"
        assert len(controller.typed_text) == before

    async def test_unauthenticated_text_is_refused(self, make_connection, controller):
        # Fail closed (docs/SECURITY.md §4): typing is an action like any other.
        conn, ws = make_connection()
        before = len(controller.typed_text)
        await conn.handle_message(
            _envelope("input.text", {"text": "hello"}, seq=1, session="not-a-token")
        )
        assert ws.sent[-1]["type"] == "error"
        assert len(controller.typed_text) == before
