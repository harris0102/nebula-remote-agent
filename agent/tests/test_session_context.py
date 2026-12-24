"""Tests for engine/session.py — the in-memory per-connection exchange ring buffer
(Phase 4 groundwork; nothing consumes it yet in Phase 3)."""

from __future__ import annotations

from remote_agent.engine.session import SessionContext


class TestRecordAndRecall:
    def test_last_is_none_when_empty(self):
        ctx = SessionContext()
        assert ctx.last is None
        assert ctx.recent == []

    def test_record_and_last(self):
        ctx = SessionContext()
        ctx.record("open Chrome", "open_app", True)
        assert ctx.last.transcript == "open Chrome"
        assert ctx.last.action_name == "open_app"
        assert ctx.last.success is True

    def test_recent_is_oldest_first(self):
        ctx = SessionContext()
        ctx.record("scroll down", "scroll_down", True)
        ctx.record("go back", "go_back", True)
        transcripts = [e.transcript for e in ctx.recent]
        assert transcripts == ["scroll down", "go back"]

    def test_no_match_records_none_action_and_none_success(self):
        ctx = SessionContext()
        ctx.record("what is the weather", None, None)
        assert ctx.last.action_name is None
        assert ctx.last.success is None


class TestRingBufferBound:
    def test_caps_at_max_exchanges(self):
        ctx = SessionContext(max_exchanges=3)
        for i in range(5):
            ctx.record(f"command {i}", "noop", True)
        assert len(ctx.recent) == 3
        # Oldest two (0, 1) were evicted; 2, 3, 4 remain, oldest-first.
        assert [e.transcript for e in ctx.recent] == ["command 2", "command 3", "command 4"]

    def test_last_after_overflow_is_the_newest(self):
        ctx = SessionContext(max_exchanges=2)
        ctx.record("first", "a", True)
        ctx.record("second", "b", True)
        ctx.record("third", "c", True)
        assert ctx.last.transcript == "third"


class TestClear:
    def test_clear_empties_the_buffer(self):
        ctx = SessionContext()
        ctx.record("open Chrome", "open_app", True)
        ctx.clear()
        assert ctx.last is None
        assert ctx.recent == []
