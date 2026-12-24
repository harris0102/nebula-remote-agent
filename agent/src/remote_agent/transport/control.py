"""The control channel — WebSocket server behind the Cloudflare tunnel.

Every inbound frame is parsed as the `Envelope` from `shared/protocol/messages.py` (see
docs/PROTOCOL.md). Validation order matters and mirrors the protocol doc:

1. malformed JSON / not an object          -> error "invalid_envelope"
2. `v` != PROTOCOL_VERSION                 -> error "version_mismatch"
3. `type` not a recognized message type    -> error "unknown_type"
4. envelope fails full schema validation   -> error "invalid_envelope"
5. `pair.hello` is handled specially (no session required yet); everything else needs a
   valid session token and a strictly-increasing `seq`, or is rejected fail-closed:
   -> error "unauthorized" / "replay", then the connection is closed to force re-pairing
   (docs/SECURITY.md §4: "Fail closed... never fail open").

Nothing in here ever raises out of the connection handler — nothing about a single bad
message may crash the server or drop other connections.

This is also where the screen stream lives. There is no WebRTC and no separate media
connection (see docs/ARCHITECTURE.md §2 for why: a Cloudflare Quick Tunnel can't carry
WebRTC's separately-negotiated media path across networks without a paid TURN relay).
Once a session is paired, a per-connection frame pump task captures, compresses, and
sends `video.frame` messages over this same WebSocket at `media.fps`, with drop-to-latest
backpressure on slow links.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import time
from typing import Any
from uuid import uuid4

from pydantic import ValidationError
from shared.protocol.messages import (
    PROTOCOL_VERSION,
    AgentConfirmReply,
    BinaryFrameFormat,
    Envelope,
    MouseClick,
    MouseDoubleClick,
    MouseDown,
    MouseMove,
    MouseMoveRel,
    MouseUp,
    MsgType,
    PairHello,
    Scroll,
    TextInput,
    VideoSetPaused,
    KeyPress,
    normalize_key,
    normalize_mods,
    pack_binary_frame,
    unpack_audio_message,
)
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from ..engine import fast_path, undo
from ..engine import memory as memory_module
from ..engine import triggers as triggers_module
from ..engine.commands import CommandRouter, Handled
from ..engine.loop import AgentLoop
from ..engine.memory import Memory
from ..engine.ollama_client import OllamaClient
from ..engine.session import SessionContext
from ..engine.wake_word import strip_wake_word
from ..media.screen import ScreenEncoder
from ..platform.base import PlatformController
from ..security.pairing import PairingManager, ResumeManager
from ..security.sessions import SessionManager
from ..store.db import Store
from ..stt.whisper import Transcriber
from ..tools.browser import BrowserTool

log = logging.getLogger(__name__)


class _AdaptiveQuality:
    """Bounded, logged, DAMPED JPEG/WebP quality adaptation for the frame pump.

    The idea is unchanged: if sends are falling behind pace, reduce quality rather than
    let effective framerate collapse; restore once caught up. What changed is that it no
    longer reacts to noise. Real-device logs show it oscillating continuously —
    60 -> 50 -> 40 -> 30 -> 40 -> 50 -> 60 -> ... — driven by tick overruns of 58-90ms
    on a 15fps (66ms) pump. Those overruns are the pump doing its job at the edge of its
    budget, not a link that can't keep up, and every one of those transitions is a
    visible change in picture quality for the user plus a WARNING in the log. Constant
    adjustment was strictly worse than never adjusting.

    Three standard damping mechanisms, each addressing a different way the old version
    reacted to nothing:

    1. **A dead band.** Dropping needs a real overrun (`behind_threshold_s`, now well
       clear of the observed 58-90ms noise floor); restoring needs genuine slack
       (`recover_threshold_s`), not merely "not behind". Between the two, nothing
       happens at all. Previously a single threshold served both roles, so ticks
       straddling it flipped the decision every time.
    2. **Asymmetric evidence.** Dropping quality is cheap to get wrong and easy to
       reverse; restoring it while the link is still marginal puts you straight back
       into the overrun that caused the drop. So restoring demands a much longer
       unbroken run of good ticks than dropping demands of bad ones.
    3. **A cooldown.** After any change, no further change for `cooldown_ticks`. This is
       what actually breaks an oscillation: a change alters the very quantity being
       measured (smaller frames send faster), so measuring immediately after one and
       acting on the result is a feedback loop measuring its own echo.

    Still bounded (never below `min_quality`, never above `base_quality`) and still
    logged, for the same reason as before: it must never be able to silently spiral to
    unusable output. See docs/PROTOCOL.md "Screen video (binary)".
    """

    def __init__(
        self,
        base_quality: int,
        min_quality: int = 30,
        step: int = 10,
        behind_threshold_s: float = 0.15,
        recover_threshold_s: float = 0.02,
        behind_streak_to_drop: int = 5,
        ahead_streak_to_restore: int = 25,
        cooldown_ticks: int = 20,
    ) -> None:
        self.base_quality = base_quality
        self.min_quality = min(min_quality, base_quality)
        self.step = step
        self._behind_threshold_s = behind_threshold_s
        # Restoring requires real slack, and the gap between the two thresholds is the
        # dead band. Clamped so a caller passing an odd pair can't invert it into a
        # negative band, which would restore the very thrash this exists to prevent.
        self._recover_threshold_s = max(0.0, recover_threshold_s)
        self._behind_streak_to_drop = behind_streak_to_drop
        self._ahead_streak_to_restore = ahead_streak_to_restore
        self._cooldown_ticks = cooldown_ticks
        self.current = base_quality
        self._behind_streak = 0
        self._ahead_streak = 0
        self._cooldown_remaining = 0

    def record_tick(self, behind_by_s: float) -> None:
        """Call once per pump tick with how far behind pace this tick ran (negative or
        zero means keeping up / ahead of pace). May adjust `self.current`."""
        if self._cooldown_remaining > 0:
            # Still settling after the last change: keep counting time, but don't let
            # measurements taken during the transient drive another one.
            self._cooldown_remaining -= 1
            self._behind_streak = 0
            self._ahead_streak = 0
            return

        if behind_by_s > self._behind_threshold_s:
            self._behind_streak += 1
            self._ahead_streak = 0
            if self._behind_streak >= self._behind_streak_to_drop and self.current > self.min_quality:
                old = self.current
                self.current = max(self.min_quality, self.current - self.step)
                log.warning(
                    "frame pump falling behind pace (behind by %.0fms for %d ticks) — "
                    "reducing quality %d -> %d",
                    behind_by_s * 1000, self._behind_streak, old, self.current,
                )
                self._start_cooldown()
        elif behind_by_s < -self._recover_threshold_s:
            self._ahead_streak += 1
            self._behind_streak = 0
            if self._ahead_streak >= self._ahead_streak_to_restore and self.current < self.base_quality:
                old = self.current
                self.current = min(self.base_quality, self.current + self.step)
                log.info(
                    "frame pump comfortably ahead for %d ticks — restoring quality %d -> %d",
                    self._ahead_streak, old, self.current,
                )
                self._start_cooldown()
        else:
            # Inside the dead band: near enough to pace that this tick is evidence of
            # nothing. Streaks decay rather than reset, so a run of good ticks with the
            # odd neutral one in it still counts toward restoring.
            self._behind_streak = max(0, self._behind_streak - 1)
            self._ahead_streak = max(0, self._ahead_streak - 1)

    def _start_cooldown(self) -> None:
        self._behind_streak = 0
        self._ahead_streak = 0
        self._cooldown_remaining = self._cooldown_ticks


#: Longest string one `input.text` may carry. pynput types character by character, so
#: an unbounded string is an unbounded executor job — and a phone's text field is a
#: sentence, not a paste of a log file.
MAX_INPUT_TEXT_CHARS = 4096

_VALID_TYPES = {m.value for m in MsgType}

# Known message types not implemented yet — acknowledged distinctly from a truly
# unrecognized type so the phone can tell "not wired up yet" from "protocol error".
_NOT_IMPLEMENTED_TYPES = {
    MsgType.VOICE_AUDIO,
    MsgType.VOICE_FINAL,
}


def _now_ms() -> int:
    return int(time.time() * 1000)


class _Connection:
    """Per-connection state: session identity + outbound/inbound seq tracking."""

    def __init__(self, server: ControlServer, ws: Any) -> None:
        self._server = server
        self._ws = ws
        self.session_token: str | None = None
        self._pairing_id: int | None = None
        self._last_seq: int | None = None
        self._out_seq = 0
        self._pump_task: asyncio.Task | None = None
        self._cursor_task: asyncio.Task | None = None
        self._session_context = SessionContext()
        # Phase 4: the currently in-flight voice command (transcribe -> fast-path/engine
        # dispatch), tracked so control.stop can cancel it immediately, mid-step, without
        # blocking on it here in __init__/run()'s own message-read loop (docs/PROTOCOL.md
        # §4 — control.stop "must never be blocked behind a busy event loop").
        self._command_task: asyncio.Task | None = None
        # request_id -> Future[bool], resolved by _handle_agent_confirm_reply.
        self._pending_confirms: dict[str, asyncio.Future[bool]] = {}

    async def run(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    await self.handle_message(raw)
                except Exception:
                    log.exception("unhandled error processing message")
                    await self._send_error(None, "internal_error", "unexpected server error")
        except ConnectionClosed:
            pass
        finally:
            await self._stop_media_pumps()
            await self._cancel_command_task()

    # ---- outbound helpers ----
    async def _send(self, type_: MsgType, data: dict[str, Any]) -> None:
        env = Envelope(
            v=PROTOCOL_VERSION,
            type=type_,
            id=str(uuid4()),
            seq=self._out_seq,
            ts=_now_ms(),
            session=self.session_token,
            data=data,
        )
        self._out_seq += 1
        await self._ws.send(env.model_dump_json())

    async def _send_error(self, _in_reply_to: str | None, code: str, message: str) -> None:
        await self._send(MsgType.ERROR, {"code": code, "message": message})

    # ---- inbound ----
    async def handle_message(self, raw: str | bytes) -> None:
        # The WebSocket carries JSON envelopes (text frames) and binary payloads on the
        # same connection: agent->phone binary frames are screen video (never received
        # here — the agent only ever SENDS those); phone->agent binary is a complete
        # voice utterance (docs/PROTOCOL.md "Voice audio (binary)"). Direction alone
        # disambiguates which is which; no envelope wrapping needed either way.
        if isinstance(raw, (bytes, bytearray)):
            await self._handle_audio_message(bytes(raw))
            return

        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
            await self._send_error(None, "invalid_envelope", "malformed JSON")
            return

        if not isinstance(parsed, dict):
            await self._send_error(None, "invalid_envelope", "envelope must be a JSON object")
            return

        if parsed.get("v") != PROTOCOL_VERSION:
            await self._send_error(
                parsed.get("id"), "version_mismatch", f"expected v={PROTOCOL_VERSION}"
            )
            return

        type_str = parsed.get("type")
        if type_str not in _VALID_TYPES:
            await self._send_error(
                parsed.get("id"), "unknown_type", f"unrecognized type: {type_str!r}"
            )
            return

        try:
            env = Envelope.model_validate(parsed)
        except ValidationError as e:
            await self._send_error(parsed.get("id"), "invalid_envelope", str(e))
            return

        if env.type == MsgType.PAIR_HELLO:
            await self._handle_pair_hello(env)
            return

        # Everything past this point requires an established, valid session.
        if (
            self.session_token is None
            or env.session != self.session_token
            or not await self._server.sessions.validate(self.session_token)
        ):
            await self._send_error(env.id, "unauthorized", "missing or invalid session")
            await self._ws.close(code=4401, reason="unauthorized")
            return

        if self._last_seq is not None and env.seq <= self._last_seq:
            await self._send_error(env.id, "replay", "seq must strictly increase")
            await self._ws.close(code=4409, reason="replay")
            return
        self._last_seq = env.seq

        await self._dispatch(env)

    async def _handle_pair_hello(self, env: Envelope) -> None:
        try:
            payload = PairHello.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad pair.hello payload")
            return

        # Two ways in, tried cheapest-and-least-privileged first. A `resume` token was
        # earned by a previous successful QR pairing with THIS process and is rotated on
        # use (security/pairing.py's ResumeManager); the QR secret is the only way to get
        # a first one. Both failing is one `pair.reject` — the phone cannot tell which
        # credential it got wrong, and does not need to.
        pairing_id: int | None = None
        via = "qr"
        if payload.resume:
            pairing_id = self._server.resume.consume(payload.resume)
            if pairing_id is not None:
                via = "resume"
                log.info("phone %r reconnected with a resume token", payload.device_name)

        if pairing_id is None:
            if not self._server.pairing.validate_and_consume(payload.secret):
                await self._send(
                    MsgType.PAIR_REJECT, {"reason": "invalid or expired secret"}
                )
                return
            pairing_id = await self._server.store.add_pairing(
                payload.device_name, payload.pubkey
            )

        token = await self._server.sessions.create_session(pairing_id)
        # A fresh reconnect token every time, including on a reconnect: the one just
        # presented has been burned, so failing to hand out a new one would silently make
        # this the phone's LAST free reconnect.
        resume_token = self._server.resume.issue(pairing_id)

        self.session_token = token
        self._pairing_id = pairing_id
        self._last_seq = env.seq

        await self._send(
            MsgType.PAIR_OK,
            {
                "session": token,
                "agent_name": self._server.agent_name,
                "capabilities": self._server.capabilities,
                "resume": resume_token,
            },
        )
        log.info("paired with %r via %s", payload.device_name, via)

        # Per docs/ARCHITECTURE.md §5: the screen stream starts as soon as a session is
        # established — no negotiation needed, it just starts sending frames. The cursor
        # pump starts alongside it (docs/PROTOCOL.md "Cursor position").
        if self._server.autostart_video:
            self._start_media_pumps()

        # Anything a trigger raised while no phone was connected is delivered now — this
        # is the first and only moment it can be (engine/triggers.py).
        await self._flush_notifications()

    # ---- voice (Phase 3 fast path + Phase 4 engine loop): docs/PROTOCOL.md "Voice
    # audio (binary)" ----
    async def _handle_audio_message(self, data: bytes) -> None:
        # Runs as a tracked background task rather than being awaited inline here:
        # `run()`'s `async for raw in self._ws` loop must keep reading concurrently so a
        # `control.stop` sent WHILE this command is still transcribing/reasoning/acting
        # is received and can cancel it immediately — awaiting it inline here would block
        # the socket read loop for the whole command, violating docs/PROTOCOL.md §4's
        # "must never be blocked behind a busy event loop." Only one command runs at a
        # time per connection: a new one cancels whatever's still in flight (last command
        # wins) rather than running two concurrently against the same controller/browser.
        if self._command_task is not None and not self._command_task.done():
            self._command_task.cancel()
        self._command_task = asyncio.ensure_future(self._guarded_command(data))

    async def _guarded_command(self, data: bytes) -> None:
        """Runs one command and makes sure a failure is VISIBLE.

        The wrapper exists because of a real, expensive-to-diagnose bug. This task was
        created with a bare `ensure_future` and nothing watching it, so anything raised
        after transcription disappeared: no traceback, no reply to the phone, and the last
        thing in the log was `intent=other rule=no_rule` from the classifier correctly
        declining a fast-path command. Every such report therefore pointed at the intent
        layer, which was working. A silent failure is not just a missing error message —
        it sends every future investigation to the wrong place.

        Cancellation is re-raised untouched: `control.stop` and "a newer command
        supersedes this one" both cancel deliberately, and apologising for a command the
        user themselves stopped would be wrong.
        """
        try:
            await self._process_audio_command(data)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("command failed after transcription")
            with contextlib.suppress(Exception):
                await self._send(MsgType.AGENT_STATUS, {"state": "done", "message": ""})
                await self._send(
                    MsgType.AGENT_SAY,
                    {"text": "Something went wrong running that — it's in the log."},
                )

    async def _process_audio_command(self, data: bytes) -> None:
        # Same fail-closed rule as any other actionable inbound message
        # (SECURITY.md §4) — binary messages carry no session token of their own, so
        # gate on this connection having completed pairing at all.
        if self.session_token is None or self._pairing_id is None:
            log.warning("dropped binary audio message: not paired")
            return
        pairing_id = self._pairing_id
        session_token = self.session_token

        try:
            audio_msg = unpack_audio_message(data)
        except ValueError as e:
            await self._send_error(None, "invalid_audio_message", str(e))
            return

        loop = self._server.loop
        try:
            result = await self._server.transcriber.transcribe(loop, audio_msg.audio_bytes)
        except Exception:
            log.exception("transcription failed")
            await self._send(MsgType.AGENT_SAY, {"text": "Sorry, I couldn't hear that."})
            return

        await self._send(MsgType.AGENT_TRANSCRIPT, {"text": result.text})
        command_text, wake_word_found = strip_wake_word(result.text)
        log.info(
            "transcript=%r wake_word_found=%s command=%r "
            "(audio=%.1fs, transcribe=%.2fs, confidence=%s)",
            result.text, wake_word_found, command_text,
            result.audio_duration_s, result.elapsed_s,
            f"{result.confidence:.2f}" if result.confidence is not None else "unknown",
        )

        # Open a learning window for THIS utterance. Everything the command teaches is
        # attributable to it from here on, which is what makes retraction possible, and
        # the transcription confidence rides along so the layers that learn don't each
        # have to be handed it (engine/memory.py).
        await self._begin_learning(command_text, result.confidence)

        await self._send(MsgType.AGENT_STATUS, {"state": "thinking", "message": ""})

        # "undo"/"undo that" is its own pattern-matched (no-model) fast path — see
        # engine/undo.py's docstring on why it isn't folded into fast_path.match's
        # existing "back"/"go back" patterns (those already mean something else).
        if undo.is_undo_command(command_text):
            # Undoing an action also withdraws what it taught: the user is saying the
            # thing that happened was not what they wanted, which is the same evidence a
            # rephrase carries (engine/memory.py).
            if self._server.memory is not None:
                await self._server.memory.retract_last_command("the user undid it")
            undo_result = await undo.perform_undo(
                self._server.store, self._server.controller, pairing_id, loop
            )
            self._session_context.record(command_text, "undo", undo_result.performed)
            await self._server.store.log_action(
                pairing_id, session_token,
                action="undo",
                outcome="success" if undo_result.performed else "failure",
                transcript=command_text,
            )
            await self._send(MsgType.AGENT_STATUS, {"state": "done", "message": ""})
            await self._send(MsgType.AGENT_SAY, {"text": undo_result.message})
            return

        # Intent classification, ahead of the fast path: "open youtube", "volume 200",
        # "open the first URL" and a spoken PDF filename are all shaped like the fast
        # path's `^open (.+)$` / volume rules but are not app launches, and routing them
        # by shape alone is what sent every one of them to ShellExecuteEx verbatim (see
        # engine/commands.py). Anything this doesn't claim falls through untouched.
        router = CommandRouter(
            controller=self._server.controller,
            browser=self._server.browser,
            store=self._server.store,
            session_context=self._session_context,
            loop=loop,
            ollama=self._server.ollama,
            memory=self._server.memory,
            status=lambda state, message: self._send(
                MsgType.AGENT_STATUS, {"state": state, "message": message}
            ),
            # The confirmation channel for sensitive router actions (a message send).
            # This connection IS the channel, which is why it is wired here rather than
            # inside the router: a router with no way to ask refuses instead of assuming.
            confirm=self._request_confirm,
            # What a workflow step falls through to when no router intent claims it.
            fallback=self._run_fast_path_step,
            pairing_id=pairing_id,
        )
        handled = await router.try_handle(command_text)
        if handled is not None:
            self._session_context.record(command_text, handled.action, handled.success)
            await self._server.store.log_action(
                pairing_id, session_token,
                action=handled.action,
                outcome="success" if handled.success else "failure",
                args={"command": command_text},
                transcript=command_text,
            )
            await self._send(MsgType.AGENT_STATUS, {"state": "done", "message": ""})
            await self._send(MsgType.AGENT_SAY, {"text": handled.message})
            return

        fp_result = fast_path.match(command_text)
        if fp_result.matched:
            action = fp_result.action
            assert action is not None
            await self._send(MsgType.AGENT_STATUS, {"state": "running_tool", "message": action.name})

            success = await loop.run_in_executor(
                None, fast_path.execute_sync, self._server.controller, action
            )

            self._session_context.record(command_text, action.name, success)
            await self._server.store.log_action(
                pairing_id, session_token,
                action=action.name,
                outcome="success" if success else "failure",
                args={"command": command_text},
                transcript=command_text,
            )

            await self._send(MsgType.AGENT_STATUS, {"state": "done", "message": ""})
            say_text = action.say_success if success else "Sorry, that didn't work."
            await self._send(MsgType.AGENT_SAY, {"text": say_text})
            return

        # No fast-path match: fall through to the Phase 4 reasoning engine (Ollama +
        # tools) — only reached when the rule-based fast path found nothing, exactly the
        # signal engine/fast_path.py's docstring says it's designed to produce.
        if self._server.ollama is None:
            self._session_context.record(command_text, None, None)
            await self._server.store.log_action(
                pairing_id, session_token, action="no_match", outcome="no_match",
                transcript=command_text,
            )
            await self._send(MsgType.AGENT_STATUS, {"state": "done", "message": ""})
            await self._send(MsgType.AGENT_SAY, {"text": "I didn't catch that."})
            return

        engine_loop = AgentLoop(
            ollama=self._server.ollama,
            controller=self._server.controller,
            browser=self._server.browser,
            store=self._server.store,
            session_context=self._session_context,
            pairing_id=pairing_id,
            session_token=session_token,
            say=lambda text: self._send(MsgType.AGENT_SAY, {"text": text}),
            status=lambda state, message: self._send(
                MsgType.AGENT_STATUS, {"state": state, "message": message}
            ),
            confirm=self._request_confirm,
            loop=loop,
            max_steps=self._server.engine_max_steps,
            memory=self._server.memory,
        )
        await engine_loop.run(command_text)

    # ---- learning windows and the signals that close them (engine/memory.py) ----
    async def _begin_learning(self, command_text: str, confidence: float | None) -> None:
        """Start this command's learning window, retracting the previous one if the user
        has just told us it was wrong.

        The signal is a REPHRASE: saying nearly the same thing again, seconds later,
        because the first answer wasn't what you wanted. The real log is
        "local disk f" -> "local disc e" -> "open new volume E", and under the old rules
        the first two each wrote a permanent alias to an application the user had never
        heard of. Behaviour outranks the matcher's own confidence, so the earlier fact
        goes.
        """
        memory = self._server.memory
        if memory is None:
            return

        previous = self._session_context.last

        # Open the new window FIRST. `begin_command` shifts what the last command wrote
        # into the retractable slot, so the retraction below has something to aim at —
        # doing it the other way round retracts the window before last, which is to say
        # nothing at all.
        memory.begin_command(confidence=confidence)

        if previous is not None and previous.transcript:
            gap = max(0.0, time.time() - previous.ts)
            if memory_module.looks_like_rephrase(
                previous.transcript, command_text, gap_s=gap
            ):
                removed = await memory.retract_last_command(
                    f"rephrased {previous.transcript!r} as {command_text!r} after {gap:.0f}s"
                )
                if removed:
                    log.info("dropped %d fact(s) the rephrased command had taught", removed)

    async def _retract_learning(self, reason: str) -> None:
        """Undo what the command in flight taught — a decline, a stop."""
        memory = self._server.memory
        if memory is not None:
            await memory.retract_current_command(reason)

    async def _run_fast_path_step(self, command_text: str) -> Handled | None:
        """A workflow step the router didn't claim, tried against the fixed fast path.

        Deliberately the fast path and NOT the reasoning engine. A workflow step is
        supposed to be a command the deterministic ladder can answer — an LLM plan inside
        a saved sequence would make one command's latency unbounded, and (worse) make
        what a workflow does on Tuesday differ from what it did on Monday. A step that
        neither layer claims fails honestly, naming the step, rather than being handed to
        something that might improvise.
        """
        result = fast_path.match(command_text)
        if not result.matched or result.action is None:
            return None
        action = result.action
        success = await self._server.loop.run_in_executor(
            None, fast_path.execute_sync, self._server.controller, action
        )
        return Handled(
            action.name, success,
            action.say_success if success else "Sorry, that didn't work.",
        )

    # ---- unprompted notifications (engine/triggers.py) ----
    async def _flush_notifications(self) -> None:
        """Send everything that was queued while no phone was connected.

        Called right after pairing, which is the only moment this agent can reach the
        phone at all (docs/PROTOCOL.md "Notifications" — there is no push). Each one is
        marked delivered only AFTER the send returns, so a socket that dies mid-flush
        leaves the rest genuinely undelivered rather than recorded as sent.
        """
        try:
            pending = await self._server.triggers.pending()
        except Exception:
            log.exception("couldn't read queued notifications")
            return
        for notification_id, notification in pending:
            try:
                await self._send(MsgType.AGENT_NOTIFY, notification.to_payload())
            except (ConnectionClosed, OSError, RuntimeError):
                # The socket went away mid-flush. Stop rather than continuing: the rest
                # of the backlog is genuinely undelivered and must stay that way in the
                # store, ready for the next pairing.
                log.warning("notification %s could not be delivered", notification_id)
                return
            await self._server.triggers.mark_delivered(notification_id)
            log.info("delivered queued notification %s (%s)",
                     notification_id, notification.event)

    # ---- sensitive-action confirmation gate (docs/SECURITY.md §3, PROTOCOL.md) ----
    async def _request_confirm(
        self, action: str, prompt: str, details: dict[str, str] | None = None
    ) -> bool:
        """Ask the phone to approve a sensitive action, and wait.

        `details` are the same facts as `prompt`, split into labelled rows the phone
        renders as a table (shared/protocol/messages.py's AgentConfirm). For a message
        send that is the resolved contact and the resolved file path, and it is the part
        the user is actually meant to CHECK — a sentence is easy to approve on autopilot,
        a labelled "Send to: <name>" row is what makes a wrong name visible.
        """
        request_id = str(uuid4())
        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending_confirms[request_id] = fut
        await self._send(
            MsgType.AGENT_CONFIRM,
            {
                "action": action,
                "prompt": prompt,
                "request_id": request_id,
                "details": details or {},
            },
        )
        try:
            approved = await asyncio.wait_for(fut, timeout=self._server.confirm_timeout_s)
        except TimeoutError:
            # Fail closed (docs/SECURITY.md §4) — no answer within the window is treated
            # as declined, never as approved.
            approved = False
        finally:
            self._pending_confirms.pop(request_id, None)

        if not approved:
            # The user rejecting the action rejects the resolution behind it. Anything
            # this command learned on the way to proposing it is not evidence about them
            # (engine/memory.py) — a declined confirmation is a negative signal, not a
            # neutral one.
            await self._retract_learning(f"declined {action}")
        return approved

    async def _handle_agent_confirm_reply(self, env: Envelope) -> None:
        try:
            payload = AgentConfirmReply.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad agent.confirm_reply payload")
            return
        fut = self._pending_confirms.get(payload.request_id)
        if fut is None or fut.done():
            return  # unknown/expired/already-resolved request_id — nothing to do
        fut.set_result(payload.approved)

    async def _cancel_command_task(self) -> None:
        if self._command_task is not None and not self._command_task.done():
            self._command_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._command_task
        self._command_task = None
        # Any confirm still awaiting a reply for a command that's being aborted must not
        # hang — resolve it as declined so `_request_confirm`'s awaiter unblocks promptly.
        for fut in self._pending_confirms.values():
            if not fut.done():
                fut.set_result(False)
        self._pending_confirms.clear()

    async def _dispatch(self, env: Envelope) -> None:
        if env.type == MsgType.SESSION_PING:
            await self._send(MsgType.SESSION_PONG, {})
            return

        if env.type == MsgType.SESSION_END:
            await self._stop_media_pumps()
            await self._ws.close(code=1000, reason="session ended")
            return

        if env.type == MsgType.CONTROL_STOP:
            # docs/PROTOCOL.md §4: cancels the in-flight engine loop/tool call
            # immediately, mid-step (whatever await it's suspended at raises
            # CancelledError), then returns control to direct input mode. The media
            # pumps also come down, matching this connection's existing kill-switch
            # contract (see test_frame_pump.py's test_control_stop_stops_the_pumps).
            await self._cancel_command_task()
            await self._retract_learning("the user pressed stop")
            await self._stop_media_pumps()
            await self._send(MsgType.AGENT_STATUS, {"state": "stopped", "message": ""})
            return

        if env.type == MsgType.VIDEO_SET_PAUSED:
            # Idle mode. The phone has stopped being visible, so the frame pump stops
            # and everything else stays: the session, the control channel, the cursor
            # position. Coming back is then instant instead of a re-pair, and a session
            # left connected all afternoon costs almost nothing.
            try:
                payload = VideoSetPaused.model_validate(env.data)
            except ValidationError:
                await self._send_error(
                    env.id, "invalid_envelope", "bad video.set_paused payload"
                )
                return
            if payload.paused:
                await self._stop_media_pumps()
                log.info("video paused at the phone's request")
            else:
                self._start_media_pumps()
                log.info("video resumed at the phone's request")
            return

        if env.type == MsgType.CONTROL_CANCEL:
            # Cancel the command in flight and nothing else. Unlike `control.stop` this
            # leaves the session, the screen stream and the cursor pump alone — the user
            # changed their mind about one command, they did not ask to be disconnected.
            # The engine loop is cancelled the same way, so a multi-step plan stops
            # mid-step rather than finishing the step it was on.
            cancelled = (
                self._command_task is not None and not self._command_task.done()
            )
            await self._cancel_command_task()
            await self._retract_learning("the user cancelled the command")
            await self._send(MsgType.AGENT_STATUS, {"state": "done", "message": ""})
            if cancelled:
                await self._send(MsgType.AGENT_SAY, {"text": "Stopped that."})
            return

        if env.type == MsgType.AGENT_CONFIRM_REPLY:
            await self._handle_agent_confirm_reply(env)
            return

        if env.type == MsgType.INPUT_MOUSE_MOVE:
            await self._handle_mouse_move(env)
            return

        if env.type == MsgType.INPUT_MOUSE_CLICK:
            await self._handle_mouse_click(env)
            return

        if env.type == MsgType.INPUT_RESET:
            await self._handle_input_reset(env)
            return

        if env.type == MsgType.INPUT_MOUSE_MOVE_REL:
            await self._handle_mouse_move_rel(env)
            return

        if env.type == MsgType.INPUT_MOUSE_DOWN:
            await self._handle_mouse_down(env)
            return

        if env.type == MsgType.INPUT_MOUSE_UP:
            await self._handle_mouse_up(env)
            return

        if env.type == MsgType.INPUT_MOUSE_DOUBLE_CLICK:
            await self._handle_mouse_double_click(env)
            return

        if env.type == MsgType.INPUT_SCROLL:
            await self._handle_scroll(env)
            return

        if env.type == MsgType.INPUT_KEY:
            await self._handle_key(env)
            return

        if env.type == MsgType.INPUT_TEXT:
            await self._handle_text(env)
            return

        if env.type == MsgType.VIDEO_FRAME:
            # video.frame is agent->phone only (docs/PROTOCOL.md); the phone must never
            # send one back.
            await self._send_error(
                env.id, "unexpected_direction", "video.frame is agent->phone only"
            )
            return

        if env.type == MsgType.AGENT_NOTIFY:
            # agent.notify is agent->phone only (docs/PROTOCOL.md); same rule as
            # video.frame and cursor.position below.
            await self._send_error(
                env.id, "unexpected_direction", "agent.notify is agent->phone only"
            )
            return

        if env.type == MsgType.CURSOR_POSITION:
            # cursor.position is agent->phone only (docs/PROTOCOL.md); same rule as
            # video.frame above.
            await self._send_error(
                env.id, "unexpected_direction", "cursor.position is agent->phone only"
            )
            return

        if env.type in _NOT_IMPLEMENTED_TYPES:
            await self._send_error(
                env.id, "not_implemented", f"{env.type.value} is not handled yet"
            )
            return

        await self._send_error(env.id, "not_implemented", f"{env.type.value} is not handled yet")

    async def _handle_mouse_move(self, env: Envelope) -> None:
        try:
            payload = MouseMove.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad input.mouse_move payload")
            return

        loop = self._server.loop
        # pynput is sync/blocking — never call it directly on the event loop.
        await loop.run_in_executor(
            None, self._server.controller.move_mouse, payload.x, payload.y
        )

    async def _handle_mouse_click(self, env: Envelope) -> None:
        """Click at an absolute normalized position — direct-touch mode's tap.

        Defined since Phase 1 and answered `not_implemented` until direct-touch pointer
        mode needed it, which is the same shape of gap `input.key`/`input.text` had: a
        message type the phone could send, a handler that politely refused, and no layer
        in between looking wrong. The controller does the move and the click as one call
        so a concurrent `cursor.position` read or another input message cannot land
        between them and move the click somewhere else.
        """
        try:
            payload = MouseClick.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad input.mouse_click payload")
            return

        loop = self._server.loop
        await loop.run_in_executor(
            None, self._server.controller.click, payload.button, payload.x, payload.y
        )

    async def _handle_input_reset(self, env: Envelope) -> None:
        """The phone's soft reset: let go of everything the desktop is still holding.

        This is deliberately not `control.stop`. Stop is the panic button — it cancels the
        engine, tears down the stream and leaves the phone looking at nothing. The problem
        this answers is much smaller and much more common: a drag whose `mouse_up` was
        lost, or a chord interrupted with a modifier down, after which every later click
        rubber-bands and every later letter is a shortcut. The session, the engine task
        and the media pumps all survive it untouched.

        The `agent.status` reply is what lets the phone tell "the agent never heard me"
        apart from "the agent reset and the picture still has not come back" — which are
        different problems with different fixes, and the phone says so.
        """
        loop = self._server.loop
        await loop.run_in_executor(None, self._server.controller.reset_input)
        log.info("input state reset at the phone's request")
        await self._send(
            MsgType.AGENT_STATUS, {"state": "done", "message": "input reset"}
        )

    async def _handle_mouse_move_rel(self, env: Envelope) -> None:
        try:
            payload = MouseMoveRel.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad input.mouse_move_rel payload")
            return

        loop = self._server.loop
        await loop.run_in_executor(
            None, self._server.controller.move_mouse_relative, payload.dx, payload.dy
        )

    async def _handle_mouse_down(self, env: Envelope) -> None:
        try:
            payload = MouseDown.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad input.mouse_down payload")
            return

        loop = self._server.loop
        await loop.run_in_executor(None, self._server.controller.mouse_down, payload.button)

    async def _handle_mouse_up(self, env: Envelope) -> None:
        try:
            payload = MouseUp.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad input.mouse_up payload")
            return

        loop = self._server.loop
        await loop.run_in_executor(None, self._server.controller.mouse_up, payload.button)

    async def _handle_mouse_double_click(self, env: Envelope) -> None:
        try:
            payload = MouseDoubleClick.model_validate(env.data)
        except ValidationError:
            await self._send_error(
                env.id, "invalid_envelope", "bad input.mouse_double_click payload"
            )
            return

        loop = self._server.loop
        await loop.run_in_executor(None, self._server.controller.double_click, payload.button)

    async def _handle_scroll(self, env: Envelope) -> None:
        try:
            payload = Scroll.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad input.scroll payload")
            return

        # The wire carries fractional wheel-step units; round here rather than forcing
        # the phone to track a fractional-step remainder across messages. A drag too
        # small to round to a whole step is a legitimate no-op, not an error.
        dx, dy = round(payload.dx), round(payload.dy)
        if dx == 0 and dy == 0:
            return

        loop = self._server.loop
        await loop.run_in_executor(None, self._server.controller.scroll, dx, dy)

    # ---- keyboard (docs/PROTOCOL.md "Input") ----

    async def _handle_key(self, env: Envelope) -> None:
        """Press one key, optionally with modifiers.

        The names are normalized and CHECKED against the protocol's vocabulary
        (`shared/protocol/messages.py`) before anything is pressed. That check is the
        whole security value of this handler: `PlatformController.key` resolves a name it
        does not recognise by typing the literal string, so an unvalidated `key` field
        would turn "press one key" into "type anything", and the phone's rejected message
        would be indistinguishable from a working one.
        """
        try:
            payload = KeyPress.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad input.key payload")
            return

        key = normalize_key(payload.key)
        mods = normalize_mods(payload.mods)
        if key is None or mods is None:
            await self._send_error(
                env.id,
                "invalid_envelope",
                f"unknown key {payload.key!r} or modifier in {payload.mods!r}",
            )
            return

        loop = self._server.loop
        await loop.run_in_executor(None, self._server.controller.key, key, mods)

    async def _handle_text(self, env: Envelope) -> None:
        """Type a string. Bounded, because one message should not be able to hold the
        executor for a minute — a phone's text field is a sentence, not a file."""
        try:
            payload = TextInput.model_validate(env.data)
        except ValidationError:
            await self._send_error(env.id, "invalid_envelope", "bad input.text payload")
            return

        text = payload.text
        if not text:
            return
        if len(text) > MAX_INPUT_TEXT_CHARS:
            await self._send_error(
                env.id,
                "invalid_envelope",
                f"input.text is limited to {MAX_INPUT_TEXT_CHARS} characters",
            )
            return

        loop = self._server.loop
        await loop.run_in_executor(None, self._server.controller.type_text, text)

    # ---- media pumps: screen video (binary) + cursor position (docs/PROTOCOL.md) ----

    def _start_media_pumps(self) -> None:
        if self._pump_task is None:
            self._pump_task = asyncio.ensure_future(self._frame_pump_loop())
        if self._cursor_task is None:
            self._cursor_task = asyncio.ensure_future(self._cursor_pump_loop())

    async def _stop_media_pumps(self) -> None:
        for attr in ("_pump_task", "_cursor_task"):
            task: asyncio.Task | None = getattr(self, attr)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            setattr(self, attr, None)

    async def _send_binary(self, data: bytes) -> None:
        await self._ws.send(data)

    async def _cursor_pump_loop(self) -> None:
        """Sends `cursor.position` at `media.cursor_fps` — deliberately much higher than
        the video frame rate. DirectX Desktop Duplication never captures the cursor
        (hardware overlay), so without this the phone has no idea where the pointer
        actually is; running it on its own fast, decoupled schedule means the cursor
        stays smooth and responsive even while video itself runs choppy on a slow link
        (docs/PROTOCOL.md "Cursor position")."""
        interval = 1.0 / max(1, self._server.cursor_fps)
        loop = asyncio.get_running_loop()
        last_sent: tuple[float, float, str] | None = None

        while True:
            tick_start = time.monotonic()

            try:
                info = await loop.run_in_executor(None, self._server.controller.get_cursor_position)
            except Exception:
                log.exception("cursor position read failed; skipping this tick")
                await asyncio.sleep(interval)
                continue

            current = (info.x, info.y, info.shape)
            if current != last_sent:  # skip redundant sends when the cursor hasn't moved
                try:
                    await self._send(
                        MsgType.CURSOR_POSITION, {"x": info.x, "y": info.y, "shape": info.shape}
                    )
                except ConnectionClosed:
                    return
                last_sent = current

            sleep_for = interval - (time.monotonic() - tick_start)
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)

    async def _frame_pump_loop(self) -> None:
        encoder = ScreenEncoder(
            self._server.controller,
            max_width=self._server.media_max_width,
            quality=self._server.media_quality,
            image_format=self._server.media_format,
        )
        binary_format = (
            BinaryFrameFormat.WEBP
            if self._server.media_format == "webp"
            else BinaryFrameFormat.JPEG
        )
        interval = 1.0 / max(1, self._server.media_fps)
        loop = asyncio.get_running_loop()
        frame_seq = 0
        quality = _AdaptiveQuality(base_quality=self._server.media_quality)

        async def capture():
            return await loop.run_in_executor(None, encoder.capture_frame)

        # Kick off the very first capture; every subsequent capture (below) is started
        # immediately after the previous one resolves, so it runs CONCURRENTLY with that
        # frame's send — overlap, not strict serial capture-then-send-then-capture. Only
        # ever one capture in flight: still drop-to-latest, just less overhead per frame.
        next_capture = asyncio.ensure_future(capture())

        try:
            while True:
                loop_start = time.monotonic()

                try:
                    frame = await next_capture
                except Exception:
                    log.exception("frame capture/encode failed; skipping this tick")
                    next_capture = asyncio.ensure_future(capture())
                    await asyncio.sleep(interval)
                    continue

                # Apply the (possibly just-adjusted) quality to the capture this starts —
                # takes effect a tick or two after backpressure is detected, not
                # instantly, since the capture that's about to run was already the
                # "next" one in flight; see _AdaptiveQuality's docstring.
                encoder.quality = quality.current
                next_capture = asyncio.ensure_future(capture())

                if frame is not None:
                    frame_seq += 1
                    payload = pack_binary_frame(
                        seq=frame_seq,
                        ts_ms=frame.captured_at_ms,
                        width=frame.width,
                        height=frame.height,
                        format=binary_format,
                        image_bytes=frame.data,
                    )
                    try:
                        # No queue: only ever one frame in flight. If this send is slow
                        # (a slow/cellular link), the next capture is already running
                        # concurrently (see above) but its result just waits its turn —
                        # drop-to-latest backpressure, so a slow link degrades effective
                        # fps instead of piling up stale frames.
                        await self._send_binary(payload)
                    except ConnectionClosed:
                        next_capture.cancel()
                        return

                sleep_for = interval - (time.monotonic() - loop_start)
                quality.record_tick(-sleep_for)
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)
        finally:
            next_capture.cancel()


class PortUnavailable(RuntimeError):
    """The control port could not be bound.

    Its own type because it is the one startup failure that is entirely the user's to
    fix, and the window treats it differently from a crash: it is a setting to change,
    not a bug to report.
    """


class ControlServer:
    def __init__(
        self,
        port: int,
        controller: PlatformController,
        pairing: PairingManager,
        sessions: SessionManager,
        store: Store,
        resume: ResumeManager | None = None,
        transcriber: Transcriber | None = None,
        agent_name: str | None = None,
        media_fps: int = 15,
        media_max_width: int = 1280,
        media_quality: int = 60,
        media_format: str = "jpeg",
        cursor_fps: int = 30,
        autostart_video: bool = True,
        ollama: OllamaClient | None = None,
        browser: BrowserTool | None = None,
        engine_max_steps: int = 6,
        confirm_timeout_s: float = 60.0,
    ) -> None:
        self.port = port
        self.controller = controller
        self.pairing = pairing
        self.sessions = sessions
        self.store = store
        # Reconnect credentials. Defaulted rather than required so every existing
        # caller (tests, scripts, --no-gui) keeps working; the TTL matches the
        # phone's own "is this pairing still worth trying" window.
        self.resume = resume if resume is not None else ResumeManager(ttl_s=12 * 3600)
        # Lazily-loading Transcriber is cheap to construct (no model load until first
        # use — see stt/whisper.py) so a default instance here is harmless even for
        # tests/servers that never exercise voice.
        self.transcriber = transcriber or Transcriber()
        self.agent_name = agent_name or socket.gethostname()
        self.media_fps = media_fps
        self.media_max_width = media_max_width
        self.media_quality = media_quality
        self.media_format = media_format
        self.cursor_fps = cursor_fps
        self.autostart_video = autostart_video
        # Phase 4: None disables the reasoning engine entirely (falls back to
        # fast_path's "I didn't catch that") — tests/servers that don't exercise it can
        # simply omit these. `browser` is a single shared BrowserTool for the agent's
        # whole lifetime (one desktop, one visible browser — see tools/browser.py).
        self.ollama = ollama
        self.browser = browser or BrowserTool()
        self.engine_max_steps = engine_max_steps
        self.confirm_timeout_s = confirm_timeout_s
        # One Memory for the whole process, not one per connection: what the agent has
        # learned about this machine is a property of the machine, and re-pairing a phone
        # is not a reason to forget that "whazzap" means WhatsApp. It wraps the same
        # `Store` everything else uses, so it inherits its lifecycle for free.
        self.memory = Memory(store)
        # One TriggerEngine for the process, same reasoning as Memory: what this computer
        # is set to alert about is a property of the computer, not of a phone's session.
        self.triggers = triggers_module.TriggerEngine(store)
        self.capabilities = {
            "os": controller.os_name,
            "ollama": ollama is not None,
            "browser": True,
            "tts": False,
            "stt": True,
        }
        self._server = None
        self.loop: asyncio.AbstractEventLoop | None = None

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        try:
            self._server = await serve(self._handler, "0.0.0.0", self.port)
        except OSError as exc:
            # Port 8080 is a popular default, and on Windows a busy one surfaces as
            # WinError 10013 ("forbidden by its access permissions") — which reads like a
            # privileges problem and sends people hunting for an administrator prompt
            # that will not help. Say what it actually is and what to do about it, since
            # in the packaged app the only other trace is a traceback in a log tab.
            raise PortUnavailable(
                f"Port {self.port} is not available, so the phone has nothing to "
                "connect to.\n\nSomething else on this computer is already using "
                "it. Pick a different port in Settings (or set `port` under "
                "[server] in config.local.toml) and start Nebula again."
                f"\n\nWindows reported: {exc}"
            ) from exc
        log.info("control server listening on port %d", self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        await self.browser.close()

    async def _handler(self, ws: ServerConnection) -> None:
        conn = _Connection(self, ws)
        await conn.run()
