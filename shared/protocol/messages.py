"""Shared protocol schema — single source of truth for the phone↔agent contract.

Mirrors docs/PROTOCOL.md. The agent imports these pydantic models directly; the phone's
Dart models are hand-mirrored from this file. Change here first, then both sides.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any

from pydantic import BaseModel, Field

PROTOCOL_VERSION = 1


class MsgType(str, Enum):
    # pairing
    PAIR_HELLO = "pair.hello"
    PAIR_OK = "pair.ok"
    PAIR_REJECT = "pair.reject"
    # session
    SESSION_PING = "session.ping"
    SESSION_PONG = "session.pong"
    SESSION_END = "session.end"
    SESSION_REVOKE = "session.revoke"
    # input — ABSOLUTE: "put the pointer exactly here", coordinates normalized 0..1
    # against the laptop's own screen. These are what the phone sends in DIRECT-TOUCH
    # pointer mode (docs/PROTOCOL.md "Two pointer modes"): the user touches a point on
    # the video and the cursor goes there. They were defined in Phase 1 and unused for a
    # long time, because relative/trackpad mode was the only mode — which is why
    # `input.mouse_click` sat in transport/control.py's not-implemented set until direct
    # mode needed it.
    INPUT_MOUSE_MOVE = "input.mouse_move"
    INPUT_MOUSE_CLICK = "input.mouse_click"
    # input — RELATIVE/trackpad-style: "move the pointer BY this much". What the phone
    # sends in trackpad mode, which is still the default, because on a phone a finger
    # covers the very target it is aiming at (docs/PROTOCOL.md "Input — relative pointer
    # (trackpad-style)").
    INPUT_MOUSE_MOVE_REL = "input.mouse_move_rel"
    INPUT_MOUSE_DOWN = "input.mouse_down"
    INPUT_MOUSE_UP = "input.mouse_up"
    INPUT_MOUSE_DOUBLE_CLICK = "input.mouse_double_click"
    INPUT_SCROLL = "input.scroll"
    INPUT_KEY = "input.key"
    INPUT_TEXT = "input.text"
    # phone -> agent: "let go of everything you are holding". A drag whose mouse_up was
    # lost to a dropped socket, or a modifier held by a chord that was interrupted, leaves
    # the DESKTOP stuck in a state no further input can explain — every later click is a
    # rubber-band selection, every later letter is a shortcut. Nothing else in this
    # protocol can undo that, because every other input message ADDS state. This is the
    # phone's soft reset (docs/PROTOCOL.md "input.reset"), and it is deliberately NOT
    # `control.stop`: the session, the engine and the stream all survive it.
    INPUT_RESET = "input.reset"
    # voice & agent — VOICE_AUDIO/VOICE_FINAL are SUPERSEDED by the binary audio
    # message format (see AUDIO_MESSAGE_* below and docs/PROTOCOL.md "Voice audio
    # (binary)"), same story as VIDEO_FRAME below: hold-to-talk means the phone
    # sends one COMPLETE, BOUNDED utterance per recording, never a chunk stream,
    # so there's no ongoing "voice.audio chunk after chunk, then voice.final"
    # exchange to model — one binary message says it all. Kept defined for
    # reference/possible future streaming use, not sent today.
    VOICE_AUDIO = "voice.audio"
    VOICE_FINAL = "voice.final"
    AGENT_TRANSCRIPT = "agent.transcript"
    AGENT_STATUS = "agent.status"
    AGENT_SAY = "agent.say"
    AGENT_CONFIRM = "agent.confirm"
    AGENT_CONFIRM_REPLY = "agent.confirm_reply"
    # agent -> phone, UNPROMPTED: something the agent decided to tell the user about
    # rather than an answer to something they said (engine/triggers.py). The first
    # producer is the startup trigger ("message me when my computer starts"). Delivered
    # on the live socket when one exists, and otherwise QUEUED in SQLite and flushed at
    # the next pairing — see docs/PROTOCOL.md "Notifications" for what that can and
    # cannot promise.
    AGENT_NOTIFY = "agent.notify"
    # screen video — SUPERSEDED by the raw binary frame format (see
    # BINARY_FRAME_* below and docs/PROTOCOL.md); kept defined (like the legacy
    # absolute mouse types) but the agent no longer sends this JSON form —
    # base64-in-JSON cost ~33% size inflation plus real CPU on both ends for
    # no benefit over a self-describing binary WebSocket message.
    VIDEO_FRAME = "video.frame"
    # cursor position — agent -> phone, sent on its OWN higher-rate schedule,
    # decoupled from video.frame's ~9-15fps (see docs/PROTOCOL.md "Cursor position")
    CURSOR_POSITION = "cursor.position"
    # safety
    CONTROL_STOP = "control.stop"
    # Cancel the command currently being worked on, WITHOUT tearing the session down.
    # `control.stop` is the panic button: it halts everything and stops the screen
    # stream. Cancelling a command the user has simply changed their mind about is a much
    # smaller thing to want, and making them use the panic button for it means either
    # they don't (and wait out a 30-second plan) or they do (and lose the video). See
    # docs/PROTOCOL.md §4.
    CONTROL_CANCEL = "control.cancel"
    # phone -> agent: stop or resume the screen stream while keeping the control channel.
    # The phone sends this when it stops being visible. The stream is by far the most
    # expensive thing on the link (JPEG frames at up to `media.fps`); the control channel
    # costs almost nothing, so keeping one and dropping the other is what makes a session
    # left connected all afternoon affordable.
    VIDEO_SET_PAUSED = "video.set_paused"
    ERROR = "error"


class Envelope(BaseModel):
    v: int = PROTOCOL_VERSION
    type: MsgType
    id: str
    seq: int = Field(ge=0)
    ts: int
    session: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


# ---- selected payload models (validate data per type) ----

class PairHello(BaseModel):
    """The phone asking to pair.

    `secret` is the one-time value read off the QR (`security/pairing.py` burns it on
    first successful use). `resume` is the OTHER way in: a rolling reconnect token the
    agent handed out in a previous `pair.ok`, which lets a phone that has already paired
    come back to the SAME still-running agent without the laptop showing a new QR. Exactly
    one of them has to be right — `resume` is tried first, and neither being valid is a
    `pair.reject` like any other. See docs/SECURITY.md §2.2a.
    """

    secret: str = ""
    device_name: str
    pubkey: str
    resume: str = ""


class PairOk(BaseModel):
    """The agent accepting.

    `resume` is a freshly-minted reconnect token for the NEXT time this phone comes back.
    It rotates on every use, so a stored one is good for exactly one reconnect and a
    captured one is worthless the moment the real phone reconnects. It dies with the agent
    process, which is the correct lifetime: the Quick Tunnel hostname dies with it too.
    """

    session: str
    agent_name: str
    capabilities: dict[str, Any]
    resume: str = ""


class MouseMove(BaseModel):
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)


class MouseClick(BaseModel):
    """Click at an absolute, normalized position — direct-touch mode's tap.

    Deliberately ONE message rather than `input.mouse_move` followed by
    `input.mouse_down`/`input.mouse_up`: those three can interleave with a concurrent
    move (the pointer is a single shared piece of OS state), and a click that lands a
    few pixels from where the user touched is worse than one that is a little late.
    """

    button: str = "left"
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)


class MouseMoveRel(BaseModel):
    """Relative pointer movement — trackpad-style: moves the cursor BY this
    much from wherever it currently is, rather than jumping to an absolute
    position (docs/PROTOCOL.md).

    Units: `dx` is a fraction of the laptop's screen WIDTH, `dy` a fraction of
    its screen HEIGHT — resolution-independent, same normalization
    convention as the absolute x/y fields elsewhere in this protocol, just
    applied to a delta instead of a position. Deliberately unbounded (no
    0..1 clamp): a single fast swipe can legitimately exceed 1.0 in either
    axis; the agent clamps the *resulting cursor position* to the screen,
    never the delta itself.
    """

    dx: float
    dy: float


class MouseDown(BaseModel):
    button: str = "left"  # "left" | "right" | "middle"


class MouseUp(BaseModel):
    button: str = "left"


class MouseDoubleClick(BaseModel):
    button: str = "left"


class Scroll(BaseModel):
    """Wheel-step units, fractional on the wire (the agent accumulates/rounds
    to whole steps before calling the platform scroll API). Positive `dy`
    means content follows the finger toward LATER content — i.e. natural /
    touch-style scrolling, matching how the phone's own screen scrolls.
    Positive `dx` means content follows the finger scrolling rightward.
    See docs/PROTOCOL.md for the exact sign convention and how it's derived.
    """

    dx: float = 0.0
    dy: float = 0.0


class KeyPress(BaseModel):
    key: str
    mods: list[str] = Field(default_factory=list)


class TextInput(BaseModel):
    """`input.text` — CHARACTERS. Every printable character the user types goes here.

    The split between this and `input.key` is the whole of the phone's keyboard
    contract, and it is not a stylistic one:

      * a **character** — `@`, `#`, `é`, `7`, `A` — is text, and belongs here. It is
        typed verbatim and is never looked up in any vocabulary.
      * a **named key** — `esc`, `f5`, `page_up` — has no character to type, so it goes
        through `input.key` and is checked against `CANONICAL_KEYS` first.

    Sending a character as a key name happens to work for the single-character case
    (`normalize_key` passes one printable character through, which is how `ctrl+c` names
    its `c`), but it is not the channel for typing: it cannot carry more than one
    character, and it invites exactly the "just let any string through" widening that
    `CANONICAL_KEYS` exists to prevent.
    """

    text: str


# ---- the key vocabulary ------------------------------------------------------------
#
# `input.key` carries a NAME, not a scancode, because a scancode is an OS's own private
# vocabulary and this protocol has to survive a second `PlatformController`. The names
# below are pynput's, deliberately: pynput is already the cross-platform layer every
# controller uses (docs/COMPATIBILITY.md §1), so a controller resolves a canonical name
# with a plain attribute lookup and reimplements nothing.
#
# Two rules make this safe rather than a "press whatever string arrives" hole:
#   * a name must be in CANONICAL_KEYS (or be exactly one printable character), and
#   * an alias is resolved HERE, above the portability boundary, so `platform/` never
#     grows a table of spoken/phone spellings.
# Anything else is rejected with an `error`, not pressed — see transport/control.py.

#: Modifiers `input.key.mods` may name. `cmd` is pynput's cross-platform name for the
#: Windows / Command / Super key.
MODIFIER_KEYS = frozenset({"ctrl", "alt", "shift", "cmd"})

#: Named keys `input.key.key` may name (beyond a single printable character).
#:
#: Every name here is a real `pynput.keyboard.Key` member, and that is not a coincidence to
#: be maintained by eye — `agent/tests/test_input_keys.py` asserts it against the installed
#: pynput. It exists because the obvious spelling is not always the right one: the escape
#: key is `esc`, and a canonical "escape" reached the desktop as a `ValueError` out of
#: pynput rather than as a keystroke.
CANONICAL_KEYS = frozenset(
    {
        "esc", "tab", "enter", "backspace", "delete", "space", "insert",
        "up", "down", "left", "right",
        "home", "end", "page_up", "page_down",
        "caps_lock", "num_lock", "scroll_lock", "print_screen", "pause", "menu",
        "media_volume_up", "media_volume_down", "media_volume_mute",
        "media_play_pause", "media_next", "media_previous",
    }
    | {f"f{n}" for n in range(1, 13)}
    | MODIFIER_KEYS
)

#: Spellings a phone (or a person) plausibly sends, mapped to the canonical name. The
#: Windows key is the reason this exists: it is called five things depending on who is
#: asking, and none of them is pynput's `cmd`.
KEY_ALIASES = {
    "escape": "esc",
    "return": "enter",
    "back_space": "backspace", "bksp": "backspace",
    "del": "delete",
    "spacebar": "space",
    "pgup": "page_up", "pageup": "page_up",
    "pgdn": "page_down", "pagedown": "page_down",
    "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
    "control": "ctrl", "ctl": "ctrl",
    "option": "alt",
    "win": "cmd", "windows": "cmd", "super": "cmd", "meta": "cmd",
    "start": "cmd", "os": "cmd", "command": "cmd",
    "capslock": "caps_lock",
    "printscreen": "print_screen", "prtsc": "print_screen",
}


def normalize_key(key: str) -> str | None:
    """Canonical name for `key`, or None if this protocol does not allow it.

    A single printable character passes through as itself (that is how `ctrl+c` names
    its `c`); everything longer must resolve to a name in `CANONICAL_KEYS`.
    """
    if not isinstance(key, str) or not key:
        return None
    if len(key) == 1:
        # One printable character, typed literally. Control characters are not a key
        # name and would be pressed as garbage, so they are refused here.
        return key if key.isprintable() else None
    name = KEY_ALIASES.get(key.strip().lower().replace(" ", "_").replace("-", "_"),
                           key.strip().lower().replace(" ", "_").replace("-", "_"))
    return name if name in CANONICAL_KEYS else None


def normalize_mods(mods: list[str]) -> list[str] | None:
    """Canonical, de-duplicated, order-stable modifier list — or None if any is unknown.

    Fails closed on the whole list rather than dropping the offender: silently pressing
    `c` because `ctrl` was misspelled is a worse outcome than an `error` reply.
    """
    out: list[str] = []
    for m in mods:
        if not isinstance(m, str):
            return None
        name = KEY_ALIASES.get(m.strip().lower(), m.strip().lower())
        if name not in MODIFIER_KEYS:
            return None
        if name not in out:
            out.append(name)
    return out


class AgentStatus(BaseModel):
    state: str  # "thinking" | "running_tool" | "done" | "stopped" | ...
    message: str = ""


class AgentConfirm(BaseModel):
    r"""A sensitive action waiting for the user's explicit approval.

    `prompt` is the whole question as one speakable sentence (it is what TTS reads out).
    `details` carries the SAME facts as separately labelled fields — "Contact": "Connor
    Allan", "File": "C:\...\assignment.pdf" — so the phone can render them as a table
    the user's eye can check line by line. A sentence is easy to skim past; a wrong
    contact name in a labelled row is not, and for a message send that is the difference
    between a private file reaching the right person and reaching a stranger.

    The phone renders both and decides nothing (phone/CLAUDE.md): `details` is display
    data, never a second copy of the decision.
    """

    action: str
    prompt: str
    request_id: str
    details: dict[str, str] = Field(default_factory=dict)


class AgentConfirmReply(BaseModel):
    request_id: str
    approved: bool


class AgentNotify(BaseModel):
    """An unprompted alert from the agent — `agent.notify`.

    Everything else in this protocol is a reply to something the user did. This is the
    one message the agent sends because IT decided to, so it carries the provenance the
    user needs to judge it: which `event` produced it, when that event actually happened
    (`created_at`), and whether it is arriving live or is a queued backlog item
    (`queued`). A "your computer started" alert that arrives four hours late looks like a
    live intrusion alert unless it says when it was raised — so the timestamp is not
    decoration, it is what makes the notification trustworthy.
    """

    event: str  # the trigger event that raised it, e.g. "startup"
    title: str
    body: str = ""
    created_at: int = 0  # ms since epoch, when the EVENT happened (not when sent)
    queued: bool = False  # True if it waited in the store for a phone to connect


class ErrorMsg(BaseModel):
    code: str
    message: str = ""


class VideoSetPaused(BaseModel):
    paused: bool


class CursorPosition(BaseModel):
    """Payload for `cursor.position` — agent -> phone.

    DirectX Desktop Duplication (the agent's screen-capture backend) captures the cursor
    as a hardware overlay, so it never appears in `video.frame`/binary frame pixels — the
    phone can't see where the pointer is from the video alone. This is sent SEPARATELY,
    on its own higher-rate schedule (see `media.cursor_fps` in config.toml — default well
    above `media.fps`), specifically so cursor movement stays smooth and responsive even
    while the video itself runs choppy on a slow link. The phone draws it as an overlay;
    it is never composited into the frame pixels agent-side.

    `x`/`y` are normalized 0..1 against the agent's own screen (same convention as every
    other coordinate in this protocol) — resolution-independent, and valid regardless of
    whatever downscaled width/height a concurrent video frame is using.
    """

    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    shape: str = "arrow"  # "arrow" | "text" | "hand" | "resize" | "wait" | "unknown"


class VideoFramePayload(BaseModel):
    """Payload for `video.frame` — one compressed screen frame, agent -> phone.

    `seq`/`ts` here are video-stream-specific (monotonic per session, independent of the
    envelope's own `seq`/`ts`, which cover replay protection for the whole connection —
    other message types interleave on the same connection and would make envelope `seq`
    useless for detecting dropped/out-of-order *frames* specifically).
    """

    seq: int = Field(ge=0)
    ts: int  # frame capture time, ms since epoch
    format: str  # "webp" | "jpeg"
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    data: str  # base64-encoded compressed image bytes


# ---------------------------------------------------------------------------
# Binary video frame — agent -> phone, raw *binary* WebSocket message (NOT
# wrapped in the JSON envelope above). Replaces `video.frame`/VideoFramePayload
# as the actual delivery mechanism: base64 inflates payload size ~33% and costs
# real CPU on both ends encoding/decoding it, for a message that's the hot path
# running at up to `media.fps`. See docs/PROTOCOL.md "Screen video (binary)".
#
# Layout — network byte order, struct format "!BBBIQHH" (19-byte fixed header),
# followed immediately by the raw compressed image bytes:
#
#   offset  size  field     meaning
#   0       1     magic     always BINARY_FRAME_MAGIC (0xF1) — sanity check
#   1       1     version   BINARY_FRAME_VERSION — bump on any layout change
#   2       1     format    BinaryFrameFormat: 1=jpeg, 2=webp
#   3       4     seq       uint32, monotonic frame counter (video-stream-scoped,
#                           same role as the old VideoFramePayload.seq)
#   7       8     ts_ms     uint64, capture time, ms since epoch
#   15      2     width     uint16, pixel width of the image that follows
#   17      2     height    uint16, pixel height of the image that follows
#   19      ...   image     raw JPEG/WebP bytes, verbatim (no encoding)
# ---------------------------------------------------------------------------

BINARY_FRAME_MAGIC = 0xF1
BINARY_FRAME_VERSION = 1
BINARY_FRAME_HEADER_FORMAT = "!BBBIQHH"
BINARY_FRAME_HEADER_SIZE = struct.calcsize(BINARY_FRAME_HEADER_FORMAT)


class BinaryFrameFormat(IntEnum):
    JPEG = 1
    WEBP = 2


def pack_binary_frame(
    *,
    seq: int,
    ts_ms: int,
    width: int,
    height: int,
    format: BinaryFrameFormat,
    image_bytes: bytes,
) -> bytes:
    """Builds one binary frame message: header + raw image bytes, ready to send as a
    binary WebSocket message (`ws.send(bytes)`, no JSON envelope)."""
    header = struct.pack(
        BINARY_FRAME_HEADER_FORMAT,
        BINARY_FRAME_MAGIC,
        BINARY_FRAME_VERSION,
        int(format),
        seq,
        ts_ms,
        width,
        height,
    )
    return header + image_bytes


@dataclass(frozen=True)
class UnpackedBinaryFrame:
    seq: int
    ts_ms: int
    width: int
    height: int
    format: BinaryFrameFormat
    image_bytes: bytes


def unpack_binary_frame(data: bytes) -> UnpackedBinaryFrame:
    """Inverse of `pack_binary_frame`. Raises ValueError on a too-short buffer, bad
    magic, or an unsupported version — never returns a half-parsed result."""
    if len(data) < BINARY_FRAME_HEADER_SIZE:
        raise ValueError(f"binary frame too short: {len(data)} bytes (need >= {BINARY_FRAME_HEADER_SIZE})")

    magic, version, format_code, seq, ts_ms, width, height = struct.unpack(
        BINARY_FRAME_HEADER_FORMAT, data[:BINARY_FRAME_HEADER_SIZE]
    )
    if magic != BINARY_FRAME_MAGIC:
        raise ValueError(f"bad binary frame magic: {magic:#x} (expected {BINARY_FRAME_MAGIC:#x})")
    if version != BINARY_FRAME_VERSION:
        raise ValueError(f"unsupported binary frame version: {version}")
    try:
        fmt = BinaryFrameFormat(format_code)
    except ValueError:
        raise ValueError(f"unknown binary frame format code: {format_code}") from None

    return UnpackedBinaryFrame(
        seq=seq,
        ts_ms=ts_ms,
        width=width,
        height=height,
        format=fmt,
        image_bytes=data[BINARY_FRAME_HEADER_SIZE:],
    )


# ---------------------------------------------------------------------------
# Voice audio — phone -> agent, raw *binary* WebSocket message (NOT the JSON
# envelope). Hold-to-talk means a COMPLETE, BOUNDED utterance: the phone
# records locally and sends the whole thing in ONE message on release — never
# a stream of chunks (streaming transcription is unnecessary complexity for a
# hold-to-talk UX; see docs/PROTOCOL.md "Voice audio (binary)"). Reuses the
# same "binary WebSocket message with a small header" approach as the
# screen's binary frame format, for the same reason: no base64/JSON overhead
# for a payload that can be a meaningfully large multi-second recording.
#
# Layout — network byte order, struct format "!BBBIB" (8-byte fixed header),
# followed immediately by the complete audio file bytes (a WAV container,
# header included — self-describing, so the agent needs no extra format
# hints to decode it):
#
#   offset  size  field         meaning
#   0       1     magic         always AUDIO_MESSAGE_MAGIC (0xA1)
#   1       1     version       AUDIO_MESSAGE_VERSION — bump on layout change
#   2       1     format        AudioMessageFormat: 1 = WAV (16-bit PCM)
#   3       4     sample_rate   uint32, Hz — informational; the WAV header
#                                itself is authoritative for actually decoding
#   7       1     channels      uint8 — same caveat as sample_rate
#   8       ...   audio         raw audio file bytes (WAV), verbatim
# ---------------------------------------------------------------------------

AUDIO_MESSAGE_MAGIC = 0xA1
AUDIO_MESSAGE_VERSION = 1
AUDIO_MESSAGE_HEADER_FORMAT = "!BBBIB"
AUDIO_MESSAGE_HEADER_SIZE = struct.calcsize(AUDIO_MESSAGE_HEADER_FORMAT)


class AudioMessageFormat(IntEnum):
    WAV_PCM16 = 1


def pack_audio_message(
    *,
    sample_rate: int,
    channels: int,
    format: AudioMessageFormat,
    audio_bytes: bytes,
) -> bytes:
    """Builds one audio message: header + complete audio file bytes, ready to send
    as a binary WebSocket message (`ws.send(bytes)`, no JSON envelope)."""
    header = struct.pack(
        AUDIO_MESSAGE_HEADER_FORMAT,
        AUDIO_MESSAGE_MAGIC,
        AUDIO_MESSAGE_VERSION,
        int(format),
        sample_rate,
        channels,
    )
    return header + audio_bytes


@dataclass(frozen=True)
class UnpackedAudioMessage:
    sample_rate: int
    channels: int
    format: AudioMessageFormat
    audio_bytes: bytes


def unpack_audio_message(data: bytes) -> UnpackedAudioMessage:
    """Inverse of `pack_audio_message`. Raises ValueError on a too-short buffer, bad
    magic, unsupported version, or unknown format code — never returns a half-parsed
    result."""
    if len(data) < AUDIO_MESSAGE_HEADER_SIZE:
        raise ValueError(
            f"audio message too short: {len(data)} bytes (need >= {AUDIO_MESSAGE_HEADER_SIZE})"
        )

    magic, version, format_code, sample_rate, channels = struct.unpack(
        AUDIO_MESSAGE_HEADER_FORMAT, data[:AUDIO_MESSAGE_HEADER_SIZE]
    )
    if magic != AUDIO_MESSAGE_MAGIC:
        raise ValueError(f"bad audio message magic: {magic:#x} (expected {AUDIO_MESSAGE_MAGIC:#x})")
    if version != AUDIO_MESSAGE_VERSION:
        raise ValueError(f"unsupported audio message version: {version}")
    try:
        fmt = AudioMessageFormat(format_code)
    except ValueError:
        raise ValueError(f"unknown audio message format code: {format_code}") from None

    return UnpackedAudioMessage(
        sample_rate=sample_rate,
        channels=channels,
        format=fmt,
        audio_bytes=data[AUDIO_MESSAGE_HEADER_SIZE:],
    )


# Command tiers — the agent classifies inbound actions; the phone never decides tier.
class Tier(str, Enum):
    SAFE = "safe"
    SENSITIVE = "sensitive"


SAFE_TYPES = {
    MsgType.INPUT_MOUSE_MOVE,
    MsgType.INPUT_MOUSE_CLICK,
    MsgType.INPUT_RESET,
    MsgType.INPUT_MOUSE_MOVE_REL,
    MsgType.INPUT_MOUSE_DOWN,
    MsgType.INPUT_MOUSE_UP,
    MsgType.INPUT_MOUSE_DOUBLE_CLICK,
    MsgType.INPUT_SCROLL,
    MsgType.INPUT_KEY,
    MsgType.INPUT_TEXT,
    MsgType.VOICE_AUDIO,
    MsgType.VOICE_FINAL,
}
