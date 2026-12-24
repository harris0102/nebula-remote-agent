"""Tests for engine/undo.py — pattern recognition (no model), the reversible-action
table, and honest refusal for actions that genuinely aren't reversible. Uses the
`store`/`controller` fixtures from conftest.py."""

from __future__ import annotations

import asyncio

from remote_agent.engine import undo


class TestIsUndoCommand:
    def test_undo(self):
        assert undo.is_undo_command("undo")

    def test_undo_that(self):
        assert undo.is_undo_command("undo that")

    def test_undo_it(self):
        assert undo.is_undo_command("undo it")

    def test_case_and_punctuation_insensitive(self):
        assert undo.is_undo_command("Undo that.")

    def test_go_back_is_not_undo(self):
        # Deliberately NOT repurposed — "go back"/"back" already mean browser/window
        # back-navigation in fast_path.py (see undo.py's module docstring).
        assert undo.is_undo_command("go back") is False
        assert undo.is_undo_command("back") is False

    def test_unrelated_text_is_not_undo(self):
        assert undo.is_undo_command("open chrome") is False


class TestPerformUndoReversible:
    async def test_undo_scroll_down_scrolls_up(self, store, controller):
        pairing_id = await store.add_pairing("phone", "pk")
        await store.log_action(pairing_id, "s", action="scroll_down", outcome="success")

        result = await undo.perform_undo(store, controller, pairing_id, asyncio.get_running_loop())

        assert result.performed is True
        assert controller.scrolls == [(0, -3)]

    async def test_undo_open_app_closes_window(self, store, controller):
        pairing_id = await store.add_pairing("phone", "pk")
        await store.log_action(pairing_id, "s", action="open_app", outcome="success")

        result = await undo.perform_undo(store, controller, pairing_id, asyncio.get_running_loop())

        assert result.performed is True
        assert controller.keys == [("f4", ["alt"])]

    async def test_undo_go_back_goes_forward(self, store, controller):
        pairing_id = await store.add_pairing("phone", "pk")
        await store.log_action(pairing_id, "s", action="go_back", outcome="success")

        result = await undo.perform_undo(store, controller, pairing_id, asyncio.get_running_loop())

        assert result.performed is True
        assert controller.keys == [("right", ["alt"])]


class TestPerformUndoNotReversible:
    async def test_close_window_is_honestly_refused(self, store, controller):
        pairing_id = await store.add_pairing("phone", "pk")
        await store.log_action(pairing_id, "s", action="close_window", outcome="success")

        result = await undo.perform_undo(store, controller, pairing_id, asyncio.get_running_loop())

        assert result.performed is False
        assert "not" in result.message.lower() or "can't" in result.message.lower()
        assert controller.keys == []

    async def test_fs_list_says_nothing_to_undo(self, store, controller):
        pairing_id = await store.add_pairing("phone", "pk")
        await store.log_action(pairing_id, "s", action="fs_list", outcome="success")

        result = await undo.perform_undo(store, controller, pairing_id, asyncio.get_running_loop())

        assert result.performed is False


class TestPerformUndoEdgeCases:
    async def test_no_prior_action_says_nothing_to_undo(self, store, controller):
        pairing_id = await store.add_pairing("phone", "pk")

        result = await undo.perform_undo(store, controller, pairing_id, asyncio.get_running_loop())

        assert result.performed is False
        assert "nothing" in result.message.lower()

    async def test_last_action_failed_nothing_to_undo(self, store, controller):
        pairing_id = await store.add_pairing("phone", "pk")
        await store.log_action(pairing_id, "s", action="open_app", outcome="failure")

        result = await undo.perform_undo(store, controller, pairing_id, asyncio.get_running_loop())

        assert result.performed is False
        assert controller.keys == []

    async def test_unknown_action_gets_generic_refusal(self, store, controller):
        pairing_id = await store.add_pairing("phone", "pk")
        await store.log_action(pairing_id, "s", action="some_future_tool", outcome="success")

        result = await undo.perform_undo(store, controller, pairing_id, asyncio.get_running_loop())

        assert result.performed is False
        assert "some_future_tool" in result.message
