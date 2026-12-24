"""Tests for store/db.py's action_log table — the durable audit trail Phase 4's
"undo that" will read from. Uses the `store` fixture from conftest.py (a real
aiosqlite database in a tmp_path, per-test)."""

from __future__ import annotations


class TestLogAction:
    async def test_log_and_read_back(self, store):
        pairing_id = await store.add_pairing("test-phone", "pk")

        await store.log_action(
            pairing_id,
            "sess-token",
            action="open_app",
            outcome="success",
            args={"command": "open Chrome"},
            transcript="open Chrome",
        )

        actions = await store.get_recent_actions(pairing_id)
        assert len(actions) == 1
        entry = actions[0]
        assert entry["action"] == "open_app"
        assert entry["outcome"] == "success"
        assert entry["args"] == {"command": "open Chrome"}
        assert entry["transcript"] == "open Chrome"
        assert entry["session_token"] == "sess-token"

    async def test_args_and_transcript_default_to_none(self, store):
        pairing_id = await store.add_pairing("test-phone", "pk")
        await store.log_action(pairing_id, "sess-token", action="no_match", outcome="no_match")

        entry = (await store.get_recent_actions(pairing_id))[0]
        assert entry["args"] is None
        assert entry["transcript"] is None

    async def test_recent_actions_ordered_newest_first(self, store):
        pairing_id = await store.add_pairing("test-phone", "pk")
        await store.log_action(pairing_id, "s", action="scroll_down", outcome="success")
        await store.log_action(pairing_id, "s", action="go_back", outcome="success")
        await store.log_action(pairing_id, "s", action="close_window", outcome="success")

        actions = await store.get_recent_actions(pairing_id)
        assert [a["action"] for a in actions] == ["close_window", "go_back", "scroll_down"]

    async def test_limit_is_respected(self, store):
        pairing_id = await store.add_pairing("test-phone", "pk")
        for i in range(5):
            await store.log_action(pairing_id, "s", action=f"action_{i}", outcome="success")

        actions = await store.get_recent_actions(pairing_id, limit=2)
        assert len(actions) == 2

    async def test_actions_scoped_to_pairing(self, store):
        pairing_a = await store.add_pairing("phone-a", "pk-a")
        pairing_b = await store.add_pairing("phone-b", "pk-b")
        await store.log_action(pairing_a, "s", action="open_app", outcome="success")
        await store.log_action(pairing_b, "s", action="scroll_down", outcome="success")

        actions_a = await store.get_recent_actions(pairing_a)
        assert len(actions_a) == 1
        assert actions_a[0]["action"] == "open_app"

    async def test_no_match_outcome(self, store):
        pairing_id = await store.add_pairing("test-phone", "pk")
        await store.log_action(
            pairing_id, "s", action="no_match", outcome="no_match", transcript="what time is it"
        )
        entry = (await store.get_recent_actions(pairing_id))[0]
        assert entry["outcome"] == "no_match"
