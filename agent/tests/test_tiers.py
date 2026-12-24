"""Tests for security/tiers.py — safe vs sensitive classification for both protocol
message types (pre-existing) and Phase 4 engine tool calls. "Unknown defaults to
sensitive" is the fail-closed rule this whole module exists to enforce."""

from __future__ import annotations

from shared.protocol.messages import MsgType, Tier

from remote_agent.security import tiers


class TestMessageTypeClassification:
    def test_mouse_move_is_safe(self):
        assert tiers.classify(MsgType.INPUT_MOUSE_MOVE) == Tier.SAFE

    def test_session_ping_defaults_to_sensitive(self):
        # session.ping isn't in SAFE_TYPES — "when in doubt, sensitive".
        assert tiers.classify(MsgType.SESSION_PING) == Tier.SENSITIVE


class TestToolClassification:
    def test_open_app_is_safe(self):
        assert tiers.classify_tool("open_app") == Tier.SAFE

    def test_browser_tools_are_safe(self):
        for name in ("browser_open", "browser_navigate", "browser_search", "browser_click", "browser_read_text"):
            assert tiers.classify_tool(name) == Tier.SAFE

    def test_fs_list_and_read_are_safe(self):
        assert tiers.classify_tool("fs_list") == Tier.SAFE
        assert tiers.classify_tool("fs_read") == Tier.SAFE

    def test_fs_open_is_sensitive(self):
        # Launches a path the MODEL resolved (e.g. from a directory listing) rather
        # than a human-typed app name — meaningfully less constrained than open_app.
        assert tiers.classify_tool("fs_open") == Tier.SENSITIVE

    def test_escape_hatches_are_safe(self):
        assert tiers.classify_tool("ask_user") == Tier.SAFE
        assert tiers.classify_tool("cannot_do") == Tier.SAFE
        assert tiers.classify_tool("done") == Tier.SAFE

    def test_unknown_tool_defaults_to_sensitive(self):
        assert tiers.classify_tool("run_shell_command") == Tier.SENSITIVE
        assert tiers.classify_tool("delete_file") == Tier.SENSITIVE
