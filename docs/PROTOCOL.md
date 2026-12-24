# PROTOCOL.md — Phone ↔ Agent message contract

> The transport (WebSocket over the tunnel) is reused; **the messages and permissions are
> ours.** This file is the contract. Both sides validate against it (pydantic on the
> agent, hand-written models on the phone). Keep them in sync via `shared/protocol/`.

---

## 1. Envelope

Every message is a JSON object with a common envelope:

```json
{
  "v": 1,                    // protocol version
  "type": "input.mouse_move",// dotted type, see registry below
  "id": "uuid",              // message id (for ack/correlation)
  "seq": 42,                 // monotonic per-session sequence (replay protection)
  "ts": 1734200000000,       // client ms timestamp
  "session": "token",        // session token (omitted only on pairing messages)
  "data": { }                // type-specific payload
}
```

Rules:
- `seq` must strictly increase per session. The agent rejects out-of-order / replayed
  `seq`. (Replay protection — see `SECURITY.md`.)
- Unknown `type` → agent replies `error` with `code: "unknown_type"`, does not crash.
- `v` mismatch → agent replies `error` with `code: "version_mismatch"`.

---

## 2. Message registry

### Pairing (no session token yet)

| type | direction | data | purpose |
|---|---|---|---|
| `pair.hello` | phone→agent | `{ secret, device_name, pubkey, resume }` | Present a credential + phone identity |
| `pair.ok` | agent→phone | `{ session, agent_name, capabilities, resume }` | Issue session token + the NEXT reconnect token |
| `pair.reject` | agent→phone | `{ reason }` | Neither credential was valid |

#### Two credentials, and why there are two

`pair.hello` carries two fields either of which can get the phone in, and the agent tries
`resume` first:

- **`secret`** — the one-time value off the QR. Consumed on first successful use
  (`security/pairing.py`), so it can never be replayed. This is the ONLY way to pair with
  an agent this phone has not met.
- **`resume`** — a reconnect token the agent minted in a previous `pair.ok`. Never
  displayed anywhere, **rotated on every use**, held only in the agent's memory, and gone
  when the agent process stops.

The second exists because the first, correctly, made reconnecting impossible. A phone that
had paired once held a burnt secret; every later `pair.hello` was rejected, so "remember
the address and come back later" could not work at all — the user had to walk to the
laptop for a new QR even though nothing about the agent had changed. A Quick Tunnel keeps
its hostname for the life of the agent process (`ARCHITECTURE.md §3b-ii`), so the address
was still good; only the credential was missing.

`pair.ok` always carries a **fresh** `resume`, including on a reconnect — the one just
presented has been burnt. The phone must store the new one immediately or it has spent its
last free reconnect. An agent too old to issue them sends `""`, which is not an error: that
phone simply reconnects by QR. See `SECURITY.md §2.2a` for what this is and is not.

`capabilities` example: `{ "ollama": true, "browser": true, "os": "windows", "tts": false }`
— the phone UI adapts to this (portability / graceful degradation).

### Session control

| type | direction | data | purpose |
|---|---|---|---|
| `session.ping` / `session.pong` | both | `{}` | Keepalive / liveness |
| `session.end` | both | `{ reason }` | Clean teardown |
| `session.revoke` | agent→phone | `{}` | Agent unpaired this phone. Handled by the phone; **the agent does not send it yet** |

### Input (fallback control)

| type | direction | data | tier |
|---|---|---|---|
| `input.mouse_move` | phone→agent | `{ x, y }` normalized 0..1 | safe |
| `input.mouse_click` | phone→agent | `{ button, x, y }` | safe |
| `input.mouse_move_rel` | phone→agent | `{ dx, dy }` normalized deltas | safe |
| `input.mouse_down` | phone→agent | `{ button }` | safe |
| `input.mouse_up` | phone→agent | `{ button }` | safe |
| `input.mouse_double_click` | phone→agent | `{ button }` | safe |
| `input.scroll` | phone→agent | `{ dx, dy }` wheel-step units | safe |
| `input.key` | phone→agent | `{ key, mods }` | safe |
| `input.text` | phone→agent | `{ text }` | safe |
| `input.reset` | phone→agent | `{}` | safe |

#### Characters go through `input.text`. Named keys go through `input.key`.

This is a rule, not a habit, and it is worth stating before the vocabulary below because
getting it backwards is subtle: it *appears* to work.

- A **character** is a value: `@`, `#`, `é`, `7`, `A`. It is typed verbatim, and
  `input.text` is the only channel for it. Nothing validates it against any vocabulary,
  because there is nothing to validate — every printable character is typable.
- A **named key** is a name: `esc`, `f5`, `page_up`. It has no character to type, so it
  goes through `input.key` and is checked against `CANONICAL_KEYS` first.

`input.key` does accept a single printable character, and must keep doing so — that is how
`ctrl+c` names its `c`. What makes the wrong routing tempting is exactly that: sending `@`
as a key name works, right up until someone tries to send `@example.com` the same way and
"fixes" it by widening the vocabulary. At that point `input.key` is an unvalidated
"type anything" channel and the check that `PlatformController.key` depends on is gone.

Neither the vocabulary nor anything else in this protocol filters characters, and that is
asserted rather than asserted-in-prose: `agent/tests/test_input_characters.py` pushes the
whole printable set through `input.text` a character at a time, and
`agent/scripts/live_text_check.py` types the same set at a real window and reads back what
arrived. The phone's half — that a symbol leaves on the right channel, and that the phone's
own IME is not allowed to rewrite it first — is `phone/test/keyboard_test.dart`.

#### `input.key` — the key vocabulary

`input.key` carries a key **name**, not a scancode, because a scancode is one OS's private
vocabulary and this protocol has to survive a second `PlatformController`. The names are
**pynput's**, deliberately: pynput is already the cross-platform layer every controller
uses (`COMPATIBILITY.md §1`), so a controller resolves a canonical name with a plain
attribute lookup and reimplements nothing.

- `key` is either **one printable character** (`"c"` — that is how `ctrl+c` names its `c`)
  or a name in `CANONICAL_KEYS` (`shared/protocol/messages.py`, the source of truth):
  `esc` `tab` `enter` `backspace` `delete` `space` `insert` · `up` `down` `left` `right` ·
  `home` `end` `page_up` `page_down` · `f1`–`f12` · `caps_lock` `num_lock` `scroll_lock`
  `print_screen` `pause` `menu` · the media keys · and the modifiers below.
- `mods` is any of `ctrl` `alt` `shift` `cmd`.
- **`cmd` is the Windows / Command / Super key.** pynput calls it `cmd` on every OS, so
  that is its canonical name here; `win`, `windows`, `super`, `meta` and `start` are
  accepted aliases and normalized to `cmd` before the controller sees them.

Anything else is answered with `error` / `invalid_envelope` and **nothing is pressed**.
That check is the security property, not a nicety: `PlatformController.key` falls back to
typing an unrecognized name as a literal string, so an unvalidated `key` field would turn
"press one key" into "type anything".

Two traps worth stating outright, both of which have cost real time:

- **The escape key is `esc`, not `escape`.** There is no `Key.escape` in pynput, so the
  obvious spelling reaches the desktop as a `ValueError` raised inside an executor — a
  button correct at every layer that does nothing on the laptop.
- **A canonical name must be a real pynput member.** `agent/tests/test_input_keys.py`
  asserts the whole set against the installed library rather than trusting this document.

`input.text` types a string in one message rather than one message per keystroke, and is
capped at `MAX_INPUT_TEXT_CHARS` (4096) — pynput types character by character, so an
unbounded string is an unbounded executor job.

#### `input.reset` — the soft reset

`{}`, no payload. Releases every mouse button and every modifier key the desktop may still
be holding, and changes nothing else.

It exists because every other input message in this protocol *adds* state — a press, a
hold, a chord — and nothing takes it away if the message that would have never arrives. A
drag whose `mouse_up` was lost to a dropped socket, or a chord interrupted with Ctrl down,
leaves a desktop that no longer responds sanely to anything: every later tap is a
rubber-band selection, every later letter is a shortcut. There is nothing on screen to say
why, and until this existed the only way out was to touch the laptop.

It is deliberately **not** `control.stop`. Stop is the panic button: it cancels the engine
and tears the screen stream down, so the phone is left looking at nothing. This keeps the
session, the engine task, the frame pump and the cursor pump exactly as they were. It is
also idempotent — releasing a button that is not down is a no-op on every backend — so it
is safe to send whenever the user asks, which matters because the situation that calls for
it is precisely the one where the agent's belief about what is held is already wrong.

The agent replies `agent.status {state: "done", message: "input reset"}`. That reply is
what lets the phone tell "the agent never heard me" apart from "the agent reset and the
picture still has not come back" — different problems, different fixes, and the phone says
which one it is rather than spinning.

`PlatformController.reset_input()` implements it: the portable part (the three mouse
buttons) lives in `platform/base.py` so a future controller inherits it, and the
OS-specific part (which modifier keys exist and how to release them) is overridden in
`platform/windows.py`.

#### Two pointer modes, and which messages each sends

The phone has a toggle (`phone/lib/input/pointer_settings.dart`) and both sets of pointer
messages are live:

| mode | how a touch is interpreted | messages |
|---|---|---|
| **trackpad** (default) | relative deltas, like a laptop's own trackpad | `input.mouse_move_rel`, `input.mouse_down`/`up`, `input.mouse_double_click`, `input.scroll` |
| **direct touch** | absolute: the cursor goes to the point you touched | `input.mouse_move`, `input.mouse_click`, plus the same double-click / drag / scroll messages |

`input.mouse_move` / `input.mouse_click` are the **absolute** originals: coordinates are
normalized 0..1 and mapped to laptop resolution agent-side. They were defined in Phase 1
and unused while trackpad mode was the only mode — which is why `input.mouse_click` sat in
`transport/control.py`'s not-implemented set until direct mode needed it, the same shape of
gap `input.key`/`input.text` had before them.

Mapping a touch to a normalized coordinate is the phone's job and is not trivial: the touch
surface fills its box, but the *picture* inside it is letterboxed or cropped according to
the chosen `ScreenFit`, so the fraction across the surface is not the fraction across the
desktop. See `phone/lib/input/touchpad.dart`'s `normalizedTouchPoint`.

Trackpad remains the default because the failure modes are not symmetric: a mis-swipe costs
a second swipe, while a mis-tap in direct mode clicks something you could not see under
your fingertip.

#### Relative pointer (trackpad-style) — what the phone actually sends

Touching the screen-view image and moving the laptop cursor to that exact spot is wrong on
a phone: the user's finger covers the very area they're trying to see. The phone instead
behaves like a laptop trackpad — dragging a finger anywhere moves the cursor **relative**
to that movement; the cursor stays put until the finger moves, then moves by the delta.

- **`input.mouse_move_rel` `{ dx, dy }`** — move the pointer by this much from wherever it
  currently is. **Units: `dx` is a fraction of the laptop's screen WIDTH, `dy` a fraction
  of its screen HEIGHT** — the same normalized-coordinate convention as the absolute x/y
  fields above, just applied to a delta instead of a position, so trackpad feel stays
  consistent regardless of phone or laptop resolution. Deliberately **unbounded** (no 0..1
  clamp) — a fast swipe can exceed 1.0 in a single delta; the agent clamps the resulting
  *cursor position* to the screen, never the delta itself.
- **`input.mouse_down` / `input.mouse_up` `{ button }`** — press/release a button
  (`"left"|"right"|"middle"`) at the pointer's *current* position (no coordinates — that's
  the point of relative mode). Together these express a **drag**: down, a stream of
  `mouse_move_rel`, then up.
- **`input.mouse_double_click` `{ button }`** — double-click at the current position. A
  distinct message rather than two `mouse_down`/`mouse_up` pairs because the phone's
  gesture recognizer already *knows* it saw a double-tap — letting the agent's native
  double-click synthesis handle it is more reliable than reconstructing one from two
  timed click pairs and hoping the OS's own double-click-time window agrees.

None of the relative-mode messages carry `x`/`y` — they all act on the pointer's current
position, exactly like a real trackpad's driver only ever reports deltas and button
states, never absolute screen coordinates.

`input.scroll` `{ dx, dy }` — **wheel-step units**, fractional on the wire (the agent
rounds to whole steps before calling the platform scroll API). **Positive `dy` means
content follows the finger toward later content** (natural/touch-style scrolling, matching
how the phone's own screen scrolls) — a two-finger drag up reveals content below. Positive
`dx` means content follows the finger scrolling rightward.

### Voice & agent

| type | direction | data | purpose |
|---|---|---|---|
| `agent.transcript` | agent→phone | `{ text }` | What Whisper heard, **before** wake-word stripping (show to user verbatim) |
| `agent.status` | agent→phone | `{ state, message }` | "thinking", "running_tool", "done" |
| `agent.say` | agent→phone | `{ text }` | Text for the phone to speak via TTS — a short confirmation ("Opening Chrome", "Scrolled down", "I didn't catch that") |
| `agent.confirm` | agent→phone | `{ action, prompt, request_id, details }` | Ask user to approve a **sensitive** action |
| `agent.confirm_reply` | phone→agent | `{ request_id, approved }` | User's answer |
| `agent.notify` | agent→phone | `{ event, title, body, created_at, queued }` | An **unprompted** alert (see Notifications below) |

`agent.confirm.details` is a `{label: value}` map carrying the same facts as `prompt`, as
separately labelled rows the phone renders as a table. It exists because of message
sending: the resolved contact and the resolved file path are the whole decision, and a
wrong contact name is far easier to catch on its own labelled line than inside a
sentence. The phone still decides nothing — `details` is display data, and the agent
alone classifies the tier.

`voice.audio`/`voice.final` (streamed-chunk audio) are **superseded** by the binary
voice audio message below — kept defined in `shared/protocol/messages.py` for
reference/possible future streaming use, not sent today. Hold-to-talk means a bounded,
complete utterance; there's nothing to stream.

### Voice audio (binary — phone → agent)

> Same reasoning as the screen's binary frame format below: hold-to-talk means the
> phone records a COMPLETE, BOUNDED utterance locally and sends the whole thing in
> **one** binary WebSocket message on release — never a stream of chunks. Streaming
> transcription is unnecessary complexity for a hold-to-talk UX. Reuses the same
> "small header + raw payload, no base64/JSON" approach established for video, for the
> same reason: no encoding overhead for what can be a meaningfully large payload (a
> multi-second recording).

**Layout** — network byte order, 8-byte fixed header followed immediately by the
complete audio file bytes (struct format `"!BBBIB"`; see `shared/protocol/messages.py`'s
`pack_audio_message`/`unpack_audio_message`, the source of truth):

| offset | size | field | meaning |
|---|---|---|---|
| 0 | 1 | `magic` | always `0xA1` — sanity-checks this is really an audio message |
| 1 | 1 | `version` | audio message format version (currently `1`) |
| 2 | 1 | `format` | `1` = WAV (16-bit PCM) |
| 3 | 4 | `sample_rate` | uint32, Hz — informational; the WAV header itself is authoritative for actually decoding |
| 7 | 1 | `channels` | uint8 — same caveat |
| 8 | … | *(audio)* | complete audio file bytes (WAV container, header included), verbatim |

The phone records at **16kHz mono** (faster-whisper's native rate — no server-side
resampling needed) directly to a WAV container via `record`'s built-in WAV encoder, so
the payload is self-describing and needs no extra format hints to decode. On receipt the
agent transcribes the complete recording (`stt/whisper.py`, faster-whisper, executor-run,
with the decode **language forced** rather than auto-detected — see that module for the
misdetections that motivated it and `scripts/bench_whisper.py` for the model choice),
strips a leading "Nebula" (fuzzy AND phonetic — Whisper mangles it badly; see
`engine/wake_word.py`), and replies `agent.transcript` with the raw heard text.

The stripped command then descends a ladder of increasing cost, where **every rung may
decline** (`ARCHITECTURE.md §5b` has the full picture):

1. `engine/undo.py` — "undo that".
2. `engine/intent.py` — what KIND of request is this? Deterministic regex/table
   classification into launch · web-destination · browser-action · volume · file ·
   folder · tag, or `OTHER`. No model, microseconds. This is what stops "open youtube",
   "volume 200" and a spoken PDF filename from all being treated as app launches.
3. `engine/commands.py` — the handler for that intent. Within a handler, resolution is
   again cheapest-first: user tags, then exact match, then fuzzy matching under a
   confidence rule (`engine/matching.py`), then the local model, then a question.
4. `engine/fast_path.py` — the fixed single-verb command map (scroll, close, media keys).
5. `engine/loop.py` — Ollama plus tools, for anything none of the above claimed.

If nothing resolves, the agent asks a clarifying question or replies "I didn't catch
that" via `agent.say` — it does not act on a guess. `agent.status` messages bracket the
whole thing so the phone can show "thinking" / "running_tool" / "done".

### Screen video (binary frames over this same channel)

> **No WebRTC.** The screen is streamed as compressed still frames over the same
> WebSocket the control channel already uses — not a separate WebRTC/media connection.
> See `ARCHITECTURE.md §2` for why: WebRTC's UDP/TCP media path cannot traverse the
> Cloudflare Quick Tunnel without a TURN relay, which the project's $0/no-relay
> constraint rules out. This trades some latency/efficiency for working over any network
> the control channel already reaches.

**Frames are sent as raw binary WebSocket messages, NOT the JSON envelope.** The
original design used a JSON `video.frame` message with base64-encoded image bytes
(`{ seq, ts, format, width, height, data }`, still defined in `shared/protocol/
messages.py` as `VideoFramePayload`/`MsgType.VIDEO_FRAME` for reference) — profiling
identified base64 (~33% size inflation, real CPU cost both ends encoding/decoding) plus
JSON serialization as the dominant per-frame overhead once capture itself stopped being
the bottleneck (BetterCam/DirectX Desktop Duplication captures in <1ms). The agent now
sends the compressed image bytes directly as a **binary** WebSocket frame with a compact
fixed header — WebSocket natively supports binary messages alongside the text/JSON ones
on the same connection, so no new connection or negotiation is needed. The JSON envelope
is still used for every other message type (pairing, input, status, cursor, control).

**Binary frame layout** — network byte order, 19-byte fixed header followed immediately
by the raw compressed image bytes (struct format `"!BBBIQHH"`; see
`shared/protocol/messages.py`'s `pack_binary_frame`/`unpack_binary_frame`, the source of
truth):

| offset | size | field | meaning |
|---|---|---|---|
| 0 | 1 | `magic` | always `0xF1` — sanity-checks this is really a frame |
| 1 | 1 | `version` | binary frame format version (currently `1`) |
| 2 | 1 | `format` | `1` = jpeg, `2` = webp |
| 3 | 4 | `seq` | uint32, monotonic frame counter (video-stream-scoped, same role the old `video.frame.seq` had) |
| 7 | 8 | `ts_ms` | uint64, capture time, ms since epoch |
| 15 | 2 | `width` | uint16, pixel width of the image that follows |
| 17 | 2 | `height` | uint16, pixel height of the image that follows |
| 19 | … | *(image)* | raw JPEG/WebP bytes, verbatim |

Once a session is established, the agent starts an internal per-session frame pump that
captures, compresses, and sends binary frames at up to `media.fps`. Capture of the
*next* frame is overlapped with sending the *current* one (they run concurrently) rather
than strictly serially, but drop-to-latest backpressure is preserved: at most one
captured-but-unsent frame is ever held, and a newer capture completing while a send is
still in flight replaces it rather than queuing — a slow/cellular link still degrades to
a lower effective fps instead of accumulating latency, it just does so with less
overhead per frame now. The pump also adapts JPEG/WebP quality within a bounded, logged
range (never below a configured floor) if it detects it's falling behind pace, and
restores quality once it catches back up. That adaptation is **damped**: it uses a dead
band between the drop and restore thresholds, requires a much longer run of good ticks to
restore than of bad ticks to drop, and holds a cooldown after any change. Without those,
it oscillated continuously (60→50→40→30→40→50→60) on tick overruns of 58-90ms — noise
around a 15fps pump's 66ms budget, not a link failing to keep up — and every transition
was a visible change in picture quality. The pump stops on `control.stop`, `session.end`,
or the socket dropping.

### Cursor position (separate from, and faster than, video frames)

DirectX Desktop Duplication (the agent's screen-capture backend) captures the cursor as
a hardware overlay — it never appears in the captured pixels, so the phone can't see
where the pointer is from the video stream alone. The agent does **not** composite a
cursor into frame pixels; instead it sends the cursor's position as its own tiny,
frequent message, and the phone draws it as an overlay on top of the rendered video.

| type | direction | data | purpose |
|---|---|---|---|
| `cursor.position` | agent→phone | `{ x, y, shape }` | Current pointer position + shape |

- `x` / `y` — normalized 0..1 against the agent's own screen (same convention as every
  other coordinate in this protocol) — valid regardless of whatever downscaled
  width/height the concurrent video frame is using.
- `shape` — `"arrow"` (default) `| "text" | "hand" | "resize" | "wait" | "unknown"`,
  read cheaply via a single `GetCursorInfo`/`LoadCursor` comparison on Windows. The
  phone currently renders a distinct glyph for `"arrow"` and `"text"` (an I-beam) and
  falls back to the arrow glyph for the others — a good-enough generic cursor rather
  than a fully differentiated set, per the original ask.

Sent as an ordinary JSON envelope message (its payload is tiny — two floats and a short
string — so base64/binary overhead isn't worth the complexity here) on its **own pacing
loop at `media.cursor_fps`** (default well above `media.fps`), completely decoupled from
the video frame pump. This is deliberate and is the main UX win: a laggy screen with a
responsive cursor feels far better than both being slow together. Redundant sends are
skipped (the pump only sends when position or shape actually changed since the last
send). Starts/stops alongside the video frame pump.

### Notifications (`agent.notify`) — and what this path can and cannot promise

Every other message in this protocol answers something the user did. `agent.notify` is
the one the agent sends because **it** decided to: a trigger fired (`engine/triggers.py`).
The first producer is the startup event — "message me on my phone whenever my computer
starts".

| field | meaning |
|---|---|
| `event` | which trigger event raised it (`"startup"`) |
| `title` | the headline, spoken by the phone's TTS |
| `body` | optional detail |
| `created_at` | ms since epoch, when the **event happened** — not when it was sent |
| `queued` | `true` if it waited in the agent's store for a phone to connect |

**What actually works.** The agent raises the event at startup and writes a notification
row to SQLite immediately (before the tunnel is opened, deliberately — the tunnel is the
flakiest part of startup and a security alert that only survives a successful tunnel is
not a security alert). When a phone pairs, the agent flushes every undelivered
notification, oldest first, and marks each delivered only **after** the socket accepted
it. Nothing is recorded as delivered because we tried.

**What does not work, and why.** This is *not* push. The phone can only be reached over
an active paired WebSocket, so an alert raised while the app is closed waits until the
phone next connects. For a *startup* alert that means the user opening the app and scanning
a QR, because a Cloudflare Quick Tunnel gets a **new hostname every time the agent
starts**, so the address the phone stored no longer works. In practice a startup alert
is read when the user next opens the app, and the UI says how long ago the event actually
happened so a four-hour-old alert cannot be mistaken for a live one.

Reaching a closed app needs a push service. The only free option is FCM, and it needs a
Google/Firebase project, a service-account credential stored on the laptop, a new Flutter
dependency, and the phone registering a token with the agent. That is outside
`CLAUDE.md §2` (no accounts, no new infrastructure), so it is **not built** — and a
queue that silently never fires would be worse than saying so. `trigger.create`'s spoken
reply states both limits up front: the agent has to be running, and the message waits if
the phone isn't connected.

**For a startup trigger to fire at all**, the agent must run at login:
`python -m remote_agent --install-startup` (per-user `HKCU\...\Run`, no admin rights),
`--startup-status` to check, `--uninstall-startup` to remove.

### Safety

| type | direction | data | purpose |
|---|---|---|---|
| `control.stop` | phone→agent | `{}` | 🛑 **Kill switch** — halt all agent actions NOW |
| `control.cancel` | phone→agent | `{}` | Abort the command in flight, and nothing else |
| `video.set_paused` | phone→agent | `{ paused }` | Stop/resume the screen stream, keeping the session |
| `error` | agent→phone | `{ code, message }` | Any rejected/failed message |

**`control.cancel` is not `control.stop`.** Stop is the panic button: it halts everything
*and* tears down the screen stream, so on a phone the picture goes away. Cancel means "I
changed my mind about THIS command" — it cancels the engine task, retracts whatever that
command taught (`ARCHITECTURE.md §5c` — a command the user stopped is not evidence), replies
`agent.status: done`, and leaves the session, the frame pump and the cursor pump running.
Making people use the panic button for a misheard command meant either waiting it out or
losing the video. Cancelling when nothing is running is a no-op that still clears the
status, so tapping it as a command finishes does not apologise for stopping nothing.

**`video.set_paused`** is idle mode: the phone sends `{paused: true}` when it stops being
visible. A JPEG stream at 15fps is by far the most expensive thing on the link and the
control channel is nearly free, so the stream stops while nobody is looking and the socket
stays up — which is what makes coming back instant instead of a re-pair.

It has a second user now: the phone's **refresh** control pauses and immediately resumes to
restart a stalled frame pump. That is deliberately the same path idle mode already takes
every time the app is backgrounded, rather than a new "restart the stream" message — a
well-travelled code path is a better bet than a fresh one in the exact situation where
something has already gone wrong. Paired with `input.reset` (above), those two messages are
the whole of a soft refresh: nothing is torn down, nothing is re-paired.

---

## 3. Command tiers (enforced agent-side)

Every actionable message carries an implicit tier. The permission layer classifies it:

- **safe** → execute immediately (mouse, keys, text, read screen, open app, play/pause).
- **sensitive** → agent emits `agent.confirm` and waits for `agent.confirm_reply`
  before executing (**sending a message or file to another person**, the model choosing a
  file to open, and any action the classifier does not recognise).

`send_message` is the most consequential of these and is classified sensitive in
`security/tiers.py` (`SENSITIVE_ACTIONS`). Its confirmation carries `details` with the
resolved contact and the resolved absolute file path, and there is no code path from a
resolved contact to a keystroke that skips an approved `agent.confirm_reply` — including
the path a saved workflow takes, because a workflow step re-enters the router exactly
like a spoken command. If a session has no way to ask at all, the send is refused rather
than assumed (SECURITY.md §4, fail closed).

The phone never decides the tier; the **agent** does. The phone only renders the
confirmation prompt.

---

## 4. `control.stop` is special

`control.stop` bypasses normal queueing and is honored immediately, even mid-tool. It:
1. cancels the current engine task,
2. aborts any in-flight tool (browser/subprocess),
3. returns control to direct input mode,
4. replies `agent.status: {state: "stopped"}`.

It must never be blocked behind a busy event loop — the handler runs at high priority.

---

## 5. Versioning

Bump `v` only on breaking changes. Add new optional `type`s freely (old clients ignore
unknown types and the agent replies `error`/`unknown_type` for anything it can't handle).
Keep `shared/protocol/` the single source; generate/mirror both sides from it.
