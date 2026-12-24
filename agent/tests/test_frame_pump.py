"""Tests for the per-session media pumps in transport/control.py: the binary screen
frame pump and the cursor position pump.

The shared `server` fixture disables autostart (see conftest.py) so ordinary pairing
tests aren't polluted by background pumps racing sends into `ws.sent`/`ws.sent_binary`.
These tests start the pumps explicitly and check their actual behavior: the frame pump
produces valid binary frames at roughly the configured fps, overlaps capture with send
while still never queuing more than one frame ahead, adapts quality under sustained
backpressure, and tears down cleanly on control.stop / session.end / socket drop. The
cursor pump runs at its own (faster) rate, decoupled from video, and dedupes unchanged
positions.
"""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

import pytest
from shared.protocol.messages import BINARY_FRAME_HEADER_SIZE, unpack_binary_frame

from remote_agent.platform.base import CursorInfo, Frame
from remote_agent.transport.control import ControlServer, _AdaptiveQuality, _Connection

PROTOCOL_VERSION = 1


class ChangingThenStaticController:
    """capture() returns `num_changes` distinct Frame objects, then repeats the last one
    forever by identity — simulates a screen that changes a few times and then goes
    static, exactly like WindowsController's DXcam-backed "unchanged" contract."""

    def __init__(self, num_changes: int = 3, width: int = 320, height: int = 240) -> None:
        self._frames = [
            Frame(width=width, height=height, data=bytes([i]) * (width * height * 4))
            for i in range(num_changes)
        ]
        self._i = 0
        self.capture_count = 0

    @property
    def os_name(self) -> str:
        return "fake"

    def capture(self) -> Frame:
        self.capture_count += 1
        idx = min(self._i, len(self._frames) - 1)
        self._i += 1
        return self._frames[idx]

    def get_cursor_position(self) -> CursorInfo:
        return CursorInfo(x=0.5, y=0.5, shape="arrow")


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
    return next(m for m in ws.sent if m["type"] == "pair.ok")["data"]["session"]


class SlowFakeWebSocket:
    """Stand-in websocket whose send() blocks on a controllable gate — simulates a
    backed-up/slow (cellular) link so backpressure behavior can be tested
    deterministically instead of racing real wall-clock timing. Handles both JSON (str)
    and binary (bytes) sends, like the real websockets.Connection."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.sent_binary: list[bytes] = []
        self.closed = False
        self.send_started = asyncio.Event()  # set at the start of each send() call
        self._gate = asyncio.Event()
        self._gate.set()  # sends complete immediately until block_next_send() is called

    def block_next_send(self) -> None:
        self._gate.clear()

    def release(self) -> None:
        self._gate.set()

    async def send(self, message: str | bytes) -> None:
        self.send_started.set()
        await self._gate.wait()
        if isinstance(message, (bytes, bytearray)):
            self.sent_binary.append(bytes(message))
        else:
            self.sent.append(json.loads(message))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


@pytest.fixture
def slow_ws():
    return SlowFakeWebSocket()


class TestFramePumpSkipsUnchanged:
    async def test_unchanged_frames_are_not_resent(self, store, pairing, sessions):
        controller = ChangingThenStaticController(num_changes=3, width=64, height=48)
        server = ControlServer(
            port=0, controller=controller, pairing=pairing, sessions=sessions, store=store,
            media_fps=50, media_max_width=64, media_quality=40, media_format="jpeg",
            autostart_video=False,
        )
        server.loop = asyncio.get_running_loop()

        from tests.conftest import FakeWebSocket

        ws = FakeWebSocket()
        conn = _Connection(server, ws)
        await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        # 50fps for 0.4s -> ~20 pump ticks, but only 3 genuinely distinct frames.
        await asyncio.sleep(0.4)
        await conn._stop_media_pumps()

        frames = [unpack_binary_frame(b) for b in ws.sent_binary]
        assert controller.capture_count > 3, "test didn't run long enough to prove anything"
        assert len(frames) == 3, (
            f"expected exactly 3 binary frame sends (one per genuinely new frame), "
            f"got {len(frames)} across {controller.capture_count} pump ticks"
        )
        assert [f.seq for f in frames] == [1, 2, 3]

    async def test_pump_keeps_running_through_unchanged_ticks(self, store, pairing, sessions):
        # A long static stretch must not stall or crash the pump — it should just keep
        # pacing quietly and resume sending the moment something changes.
        controller = ChangingThenStaticController(num_changes=2, width=64, height=48)
        server = ControlServer(
            port=0, controller=controller, pairing=pairing, sessions=sessions, store=store,
            media_fps=100, media_max_width=64, media_quality=40, media_format="jpeg",
            autostart_video=False,
        )
        server.loop = asyncio.get_running_loop()

        from tests.conftest import FakeWebSocket

        ws = FakeWebSocket()
        conn = _Connection(server, ws)
        await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        await asyncio.sleep(0.3)
        assert conn._pump_task is not None and not conn._pump_task.done()
        await conn._stop_media_pumps()

        assert len(ws.sent_binary) == 2


class TestFramePumpProducesFrames:
    async def test_pump_sends_valid_binary_frames(self, make_connection, pairing):
        conn, ws = make_connection()
        token = await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        try:
            for _ in range(50):
                if ws.sent_binary:
                    break
                await asyncio.sleep(0.02)
        finally:
            await conn._stop_media_pumps()

        assert ws.sent_binary, "no binary frame messages were sent"
        assert token  # session was established at all (sanity)

        f = unpack_binary_frame(ws.sent_binary[0])
        assert f.format.name.lower() in ("webp", "jpeg")
        assert f.width > 0 and f.height > 0
        assert f.seq == 1
        assert len(f.image_bytes) > 0

    async def test_frame_seq_is_monotonic(self, make_connection, pairing):
        conn, ws = make_connection()
        await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        try:
            for _ in range(100):
                if len(ws.sent_binary) >= 2:
                    break
                await asyncio.sleep(0.02)
        finally:
            await conn._stop_media_pumps()

        frames = [unpack_binary_frame(b) for b in ws.sent_binary]
        assert len(frames) >= 2
        seqs = [f.seq for f in frames]
        assert seqs == sorted(seqs)
        assert seqs == list(range(1, len(seqs) + 1))

    async def test_pump_runs_at_roughly_the_configured_fps(
        self, store, pairing, sessions, controller
    ):
        # High fps + a short real-time window: fast, still a meaningful pacing check.
        server = ControlServer(
            port=0, controller=controller, pairing=pairing, sessions=sessions, store=store,
            media_fps=20, media_max_width=640, media_quality=40, media_format="jpeg",
            autostart_video=False,
        )
        server.loop = asyncio.get_running_loop()

        from tests.conftest import FakeWebSocket

        ws = FakeWebSocket()
        conn = _Connection(server, ws)
        await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        await asyncio.sleep(0.5)
        await conn._stop_media_pumps()

        frame_count = len(ws.sent_binary)
        # 20fps * 0.5s = 10 target frames; generous tolerance for CPU-bound capture/
        # encode cost and CI scheduling jitter.
        assert 3 <= frame_count <= 15, f"expected ~10 frames in 0.5s, got {frame_count}"

    async def test_binary_frame_header_never_carries_json_or_base64_overhead(
        self, make_connection, pairing
    ):
        # Regression guard for the actual optimization: the wire bytes ARE the raw
        # image, not a base64-text-inflated copy of it wrapped in a JSON envelope.
        conn, ws = make_connection()
        await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        try:
            for _ in range(50):
                if ws.sent_binary:
                    break
                await asyncio.sleep(0.02)
        finally:
            await conn._stop_media_pumps()

        raw = ws.sent_binary[0]
        f = unpack_binary_frame(raw)
        # header + raw image bytes, nothing else — no JSON braces/quotes, no base64
        # alphabet-only inflation.
        assert len(raw) == BINARY_FRAME_HEADER_SIZE + len(f.image_bytes)
        assert raw[:2] not in (b"{\"", b"{'")  # not accidentally JSON-shaped


class TestFramePumpOverlap:
    """Fix 3: capture N+1 is started concurrently with sending frame N, instead of
    waiting for the send to finish first. Verified via a controlled slow sink."""

    async def test_next_capture_overlaps_the_blocked_send(
        self, store, pairing, sessions, controller, slow_ws
    ):
        server = ControlServer(
            port=0, controller=controller, pairing=pairing, sessions=sessions, store=store,
            media_fps=100, media_max_width=640, media_quality=40, media_format="jpeg",
            autostart_video=False,
        )
        server.loop = asyncio.get_running_loop()
        conn = _Connection(server, slow_ws)
        await _pair(conn, slow_ws, pairing.issue_secret())

        # Both the frame pump AND the cursor pump send through this same gated socket,
        # so `send_started` alone can't tell us WHICH one blocked first — poll
        # `capture_count` (frame-pump-specific) instead of relying on that event for
        # the initial checkpoint.
        slow_ws.block_next_send()
        conn._start_media_pumps()

        for _ in range(200):
            if controller.capture_count >= 1:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("first frame capture never happened")
        assert controller.capture_count == 1

        # The overlap design starts the NEXT capture immediately once the first is
        # handed off to send() — give it a moment to actually run (fast fake capture).
        await asyncio.sleep(0.1)
        assert controller.capture_count == 2, (
            "the next capture should overlap the in-flight (blocked) send — expected "
            "exactly one prefetched capture ahead of the blocked send, got "
            f"{controller.capture_count}"
        )

        # Crucially: still no unbounded queueing. Holding the send blocked further must
        # NOT let capture_count climb past 2 — the pump can't advance past "one frame
        # sending + one frame prefetched" until the send actually completes.
        await asyncio.sleep(0.2)
        assert controller.capture_count == 2, (
            "capture_count grew past the single-prefetch bound while the send was "
            "still blocked — frames are being queued instead of overlap-then-wait"
        )
        assert slow_ws.sent_binary == []

        slow_ws.release()
        for _ in range(200):
            if slow_ws.sent_binary:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("frame send never completed after releasing the gate")

        await conn._stop_media_pumps()
        assert len(slow_ws.sent_binary) >= 1
        assert controller.capture_count >= 2

    async def test_fast_sink_delivers_multiple_frames_without_unbounded_backlog(
        self, store, pairing, sessions, controller
    ):
        server = ControlServer(
            port=0, controller=controller, pairing=pairing, sessions=sessions, store=store,
            media_fps=30, media_max_width=640, media_quality=40, media_format="jpeg",
            autostart_video=False,
        )
        server.loop = asyncio.get_running_loop()

        from tests.conftest import FakeWebSocket

        ws = FakeWebSocket()
        conn = _Connection(server, ws)
        await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        await asyncio.sleep(0.3)
        await conn._stop_media_pumps()

        # At most one capture may be "ahead" of what's been sent at any snapshot: one
        # in-flight/just-finished prefetch beyond the frames already sent — the overlap
        # pipeline's single extra stage, not unbounded queueing.
        assert controller.capture_count <= len(ws.sent_binary) + 2


class TestAdaptiveQuality:
    def test_starts_at_base_quality(self):
        q = _AdaptiveQuality(base_quality=60)
        assert q.current == 60

    def test_reduces_quality_after_a_sustained_behind_streak(self):
        q = _AdaptiveQuality(base_quality=60, min_quality=30, step=10, behind_streak_to_drop=3)
        for _ in range(3):
            q.record_tick(0.3)  # well past the drop threshold each tick
        assert q.current == 50

    def test_does_not_reduce_on_a_brief_blip(self):
        q = _AdaptiveQuality(base_quality=60, behind_streak_to_drop=3)
        q.record_tick(0.3)
        q.record_tick(-0.05)  # caught up again — streak resets
        q.record_tick(0.3)
        assert q.current == 60

    def test_never_drops_below_min_quality(self):
        q = _AdaptiveQuality(
            base_quality=60, min_quality=30, step=10,
            behind_streak_to_drop=1, cooldown_ticks=0,
        )
        for _ in range(20):
            q.record_tick(0.5)
        assert q.current == 30

    def test_restores_toward_base_after_a_sustained_ahead_streak(self):
        q = _AdaptiveQuality(
            base_quality=60, min_quality=30, step=10,
            behind_streak_to_drop=1, ahead_streak_to_restore=5, cooldown_ticks=0,
        )
        q.record_tick(0.5)  # one drop: 60 -> 50
        assert q.current == 50
        for _ in range(5):
            q.record_tick(-0.05)  # comfortably ahead of pace each tick
        assert q.current == 60

    def test_never_exceeds_base_quality(self):
        q = _AdaptiveQuality(
            base_quality=60, step=10, ahead_streak_to_restore=1, cooldown_ticks=0
        )
        for _ in range(20):
            q.record_tick(-0.5)
        assert q.current == 60


class TestAdaptiveQualityDamping:
    """The oscillation fix. Real-device logs showed quality cycling
    60 -> 50 -> 40 -> 30 -> 40 -> 50 -> 60 continuously on tick overruns of only
    58-90ms — noise around a 15fps pump's 66ms budget, not a link failing to keep up.
    Each test below pins one of the three damping mechanisms that stops that."""

    def test_small_overruns_never_change_quality(self):
        # THE regression test: the exact overrun range observed in the logs, sustained
        # for far longer than the old code needed to start cycling.
        q = _AdaptiveQuality(base_quality=60)
        for i in range(200):
            q.record_tick(0.058 + (i % 4) * 0.008)  # 58-82ms, the observed noise band
        assert q.current == 60

    def test_dead_band_ticks_neither_drop_nor_restore(self):
        # Between the two thresholds a tick is evidence of nothing at all.
        q = _AdaptiveQuality(base_quality=60, behind_threshold_s=0.15, recover_threshold_s=0.02)
        for _ in range(100):
            q.record_tick(0.01)  # behind, but not meaningfully; also not ahead
        assert q.current == 60

    def test_alternating_good_and_bad_ticks_do_not_oscillate(self):
        # The pathological input for the old implementation: every tick flipped the
        # decision because a single threshold served both directions.
        q = _AdaptiveQuality(base_quality=60)
        for i in range(200):
            q.record_tick(0.2 if i % 2 else -0.2)
        assert q.current == 60

    def test_cooldown_blocks_an_immediate_second_change(self):
        # A quality change alters the very thing being measured, so acting on the ticks
        # right after one is a feedback loop measuring its own echo.
        q = _AdaptiveQuality(
            base_quality=60, min_quality=20, step=10,
            behind_streak_to_drop=2, cooldown_ticks=10,
        )
        for _ in range(2):
            q.record_tick(0.5)
        assert q.current == 50
        for _ in range(10):  # sustained overload, but inside the cooldown window
            q.record_tick(0.5)
        assert q.current == 50, "dropped again before the cooldown expired"
        for _ in range(2):
            q.record_tick(0.5)
        assert q.current == 40, "never dropped again after the cooldown expired"

    def test_restoring_needs_far_more_evidence_than_dropping(self):
        q = _AdaptiveQuality(
            base_quality=60, min_quality=30, step=10,
            behind_streak_to_drop=5, ahead_streak_to_restore=25, cooldown_ticks=0,
        )
        for _ in range(5):
            q.record_tick(0.5)
        assert q.current == 50
        for _ in range(24):  # one short of the restore streak
            q.record_tick(-0.5)
        assert q.current == 50
        q.record_tick(-0.5)
        assert q.current == 60

    def test_a_genuinely_slow_link_still_reduces_quality(self):
        # Damping must not become deafness: sustained, real overload still acts.
        q = _AdaptiveQuality(base_quality=60, min_quality=30, step=10)
        for _ in range(200):
            q.record_tick(0.6)
        assert q.current == 30

    async def test_pump_reduces_quality_under_sustained_backpressure(
        self, store, pairing, sessions, controller, slow_ws
    ):
        # End-to-end: a persistently slow sink must eventually show up as a logged
        # quality reduction, not an ever-collapsing framerate.
        server = ControlServer(
            port=0, controller=controller, pairing=pairing, sessions=sessions, store=store,
            media_fps=100, media_max_width=640, media_quality=60, media_format="jpeg",
            autostart_video=False,
        )
        server.loop = asyncio.get_running_loop()
        conn = _Connection(server, slow_ws)
        await _pair(conn, slow_ws, pairing.issue_secret())

        # A consistent (not fully blocking) delay on every send, well beyond the 100fps
        # pump's 10ms budget, so every tick registers as "behind pace".
        orig_send = slow_ws.send

        async def delayed_send(message):
            await asyncio.sleep(0.08)
            await orig_send(message)

        slow_ws.send = delayed_send

        conn._start_media_pumps()
        await asyncio.sleep(1.2)
        await conn._stop_media_pumps()

        assert len(slow_ws.sent_binary) >= 3
        first = unpack_binary_frame(slow_ws.sent_binary[0])
        last = unpack_binary_frame(slow_ws.sent_binary[-1])
        # We can't directly read back JPEG "quality", but a real quality drop shows up
        # as later frames being smaller for the same synthetic (solid-color) content.
        assert len(last.image_bytes) <= len(first.image_bytes)


class TestFramePumpTeardown:
    async def test_control_stop_stops_the_pumps(self, make_connection, pairing):
        conn, ws = make_connection()
        token = await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        await asyncio.sleep(0.05)
        assert conn._pump_task is not None
        assert conn._cursor_task is not None

        await conn.handle_message(_envelope("control.stop", {}, seq=1, session=token))

        assert conn._pump_task is None
        assert conn._cursor_task is None
        status = next(m for m in ws.sent if m["type"] == "agent.status")
        assert status["data"]["state"] == "stopped"

        sent_before = len(ws.sent) + len(ws.sent_binary)
        await asyncio.sleep(0.1)
        assert len(ws.sent) + len(ws.sent_binary) == sent_before, "pumps kept sending after control.stop"

    async def test_session_end_stops_the_pumps(self, make_connection, pairing):
        conn, ws = make_connection()
        token = await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        await asyncio.sleep(0.05)
        assert conn._pump_task is not None
        assert conn._cursor_task is not None

        await conn.handle_message(_envelope("session.end", {}, seq=1, session=token))

        assert conn._pump_task is None
        assert conn._cursor_task is None
        assert ws.closed is True

    async def test_run_stops_the_pumps_on_disconnect(self, make_connection, pairing):
        conn, ws = make_connection()
        await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        await asyncio.sleep(0.05)
        assert conn._pump_task is not None
        assert conn._cursor_task is not None

        # ws.__anext__ raises StopAsyncIteration immediately, so run() returns right
        # away — its `finally` must still stop both pumps.
        await conn.run()

        assert conn._pump_task is None
        assert conn._cursor_task is None

    async def test_double_start_is_a_no_op(self, make_connection, pairing):
        conn, ws = make_connection()
        await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        first_frame_task = conn._pump_task
        first_cursor_task = conn._cursor_task
        conn._start_media_pumps()

        assert conn._pump_task is first_frame_task
        assert conn._cursor_task is first_cursor_task
        await conn._stop_media_pumps()


class TestVideoFrameDirection:
    async def test_phone_sending_video_frame_is_rejected(self, make_connection, pairing):
        conn, ws = make_connection()
        token = await _pair(conn, ws, pairing.issue_secret())

        await conn.handle_message(
            _envelope(
                "video.frame",
                {"seq": 1, "ts": 0, "format": "webp", "width": 1, "height": 1, "data": ""},
                seq=1,
                session=token,
            )
        )
        assert ws.sent[-1]["type"] == "error"
        assert ws.sent[-1]["data"]["code"] == "unexpected_direction"


class TestCursorPositionDirection:
    async def test_phone_sending_cursor_position_is_rejected(self, make_connection, pairing):
        conn, ws = make_connection()
        token = await _pair(conn, ws, pairing.issue_secret())

        await conn.handle_message(
            _envelope("cursor.position", {"x": 0.5, "y": 0.5, "shape": "arrow"}, seq=1, session=token)
        )
        assert ws.sent[-1]["type"] == "error"
        assert ws.sent[-1]["data"]["code"] == "unexpected_direction"


class TestCursorPump:
    async def test_sends_cursor_position_messages(self, make_connection, pairing):
        conn, ws = make_connection()
        await _pair(conn, ws, pairing.issue_secret())

        conn._start_media_pumps()
        try:
            for _ in range(50):
                if any(m["type"] == "cursor.position" for m in ws.sent):
                    break
                await asyncio.sleep(0.02)
        finally:
            await conn._stop_media_pumps()

        msg = next(m for m in ws.sent if m["type"] == "cursor.position")
        assert msg["data"]["x"] == 0.5
        assert msg["data"]["y"] == 0.5
        assert msg["data"]["shape"] == "arrow"

    async def test_cursor_pump_runs_faster_than_video_pump(
        self, store, pairing, sessions, controller
    ):
        server = ControlServer(
            port=0, controller=controller, pairing=pairing, sessions=sessions, store=store,
            media_fps=5, media_max_width=640, media_quality=40, media_format="jpeg",
            cursor_fps=50, autostart_video=False,
        )
        server.loop = asyncio.get_running_loop()

        from tests.conftest import FakeWebSocket

        ws = FakeWebSocket()
        conn = _Connection(server, ws)
        await _pair(conn, ws, pairing.issue_secret())

        # Make the cursor visibly moving each tick so dedup doesn't hide the rate —
        # otherwise a stationary fake cursor would collapse to one send total.
        positions = iter(
            (i / 1000.0, i / 1000.0, "arrow") for i in range(100000)
        )
        controller.get_cursor_position = lambda: CursorInfo(*next(positions))

        conn._start_media_pumps()
        await asyncio.sleep(0.4)
        await conn._stop_media_pumps()

        cursor_count = sum(1 for m in ws.sent if m["type"] == "cursor.position")
        frame_count = len(ws.sent_binary)
        assert cursor_count > frame_count, (
            f"cursor pump ({cursor_count} sends) should run faster than the video pump "
            f"({frame_count} sends) — that decoupling is the whole point of Fix 2"
        )

    async def test_dedupes_unchanged_cursor_position(self, make_connection, pairing, controller):
        conn, ws = make_connection()
        await _pair(conn, ws, pairing.issue_secret())
        controller.cursor_info = CursorInfo(x=0.3, y=0.3, shape="arrow")

        conn._start_media_pumps()
        await asyncio.sleep(0.3)  # stationary cursor the whole time
        await conn._stop_media_pumps()

        cursor_msgs = [m for m in ws.sent if m["type"] == "cursor.position"]
        # Many ticks ran (cursor_fps default 30 * 0.3s ~= 9 ticks), but the position
        # never changed, so only the first send should have gone out.
        assert len(cursor_msgs) == 1
        assert controller.cursor_position_calls > len(cursor_msgs)

    async def test_resends_when_shape_changes_even_if_position_does_not(
        self, make_connection, pairing, controller
    ):
        conn, ws = make_connection()
        await _pair(conn, ws, pairing.issue_secret())

        shapes = iter(["arrow", "arrow", "text", "text", "hand"])

        def next_info():
            try:
                shape = next(shapes)
            except StopIteration:
                shape = "hand"
            return CursorInfo(x=0.5, y=0.5, shape=shape)

        controller.get_cursor_position = next_info

        conn._start_media_pumps()
        await asyncio.sleep(0.3)
        await conn._stop_media_pumps()

        cursor_msgs = [m for m in ws.sent if m["type"] == "cursor.position"]
        shapes_seen = [m["data"]["shape"] for m in cursor_msgs]
        # Same position throughout, but shape changed twice (arrow->text->hand) — each
        # change must produce a send even though x/y never moved.
        assert "text" in shapes_seen
        assert "hand" in shapes_seen
