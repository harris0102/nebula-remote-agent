# COMPATIBILITY.md — Why every component works with every other

> Each pick was checked against the others it actually touches. When you change a
> version in `COMPONENTS.md`, re-verify the affected rows here.

---

## 1. The critical compatibility chain (agent)

The agent is one asyncio process. Everything in it must coexist on **one Python
interpreter** and **one event loop**. That is the real constraint — not "does library X
exist," but "do X, Y, Z all install on Python 3.12 and cooperate under asyncio."

```
Python 3.12
├── websockets ≥13    (asyncio)      ── independent, plays nice — carries control AND video
├── ollama client     (httpx/async)  ── independent
├── playwright ≥1.47  (async API)    ── own browser process, isolated
├── faster-whisper    (CTranslate2)  ── CPU/GPU, NO torch  ← must offload to thread pool
├── bettercam ≥1.0.0  (sync, Win)    ── WindowsController's primary capture backend
├── mss               (sync)         ── call in executor; cross-platform fallback (Linux later, or if bettercam init fails)
├── pillow ≥10.0      (sync)         ── call in executor; screen frame WebP/JPEG encode
├── pynput            (sync)         ── call in executor
├── pywinauto         (sync, Win)    ── WindowsController only
├── aiosqlite         (asyncio)      ── independent
└── pydantic 2        (sync)         ── validation, no loop interaction
```

**Key insight:** the sync libraries (mss, pillow, pynput, pywinauto, faster-whisper) must
be called via `loop.run_in_executor(...)` or a process pool so they never block the
websockets event loop. This is a coding rule, and it's why `CLAUDE.md §5` says "async
everywhere, offload CPU-bound work."

**aiortc is no longer in this chain.** It was pulled in for a WebRTC screen path that
turned out not to work over the Cloudflare tunnel (see §2 and §4 below) and was replaced
by compressed frames over the WebSocket. It is still listed in
`pyproject.toml` and collected by the installer spec, but nothing in the codebase imports
it, so it is a candidate for removal.

---

## 2. Pairwise checks that matter

| A | B | Compatible? | Why / caveat |
|---|---|---|---|
| Python 3.12 | faster-whisper | ✅ | CTranslate2 ships 3.12 wheels for Windows. No PyTorch, so no torch/Python matrix to satisfy. |
| Python 3.12 | playwright ≥1.47 | ✅ | Wheels for 3.12; browsers installed separately via `playwright install`. |
| faster-whisper | Ollama | ✅ (resource caveat) | Both can use the GPU. On a modest laptop, run **faster-whisper on CPU (int8)** so it doesn't contend with Ollama for VRAM. Config flag controls device. |
| Ollama client | Ollama server | ✅ | Client is a thin HTTP wrapper over `127.0.0.1:11434`. Version-tolerant. Plain httpx is an acceptable substitute. |
| bettercam | Windows / Pillow | ✅ | DirectX Desktop Duplication via `comtypes` + `numpy`; requested in `output_color="BGRA"` so bettercam does zero color conversion itself (no OpenCV dependency) and hands back the exact byte layout Pillow's `Image.frombuffer(..., "raw", "BGRA")` already expects — same downstream code path as mss. |
| bettercam | GPU driver / session state | ⚠️ can fail to init | Needs a GPU driver with Desktop Duplication support; fails over some RDP/virtualized/secure-desktop states. `WindowsController.__init__` catches this and falls back to mss automatically (logged, not silent). |
| mss | Pillow | ✅ | mss returns raw BGRA frames; Pillow loads them directly (`Image.frombuffer(..., "raw", "BGRA")`), resizes, and encodes to WebP/JPEG — all in the executor (`media/screen.py`). |
| pynput | Windows | ✅ | Works on Windows for mouse/keyboard synthesis. |
| pywinauto | Windows only | ⚠️ Windows-only | Correct and intended — isolated in `WindowsController`. Never imported elsewhere. |
| cloudflared | websockets | ✅ | **WebSockets pass through Cloudflare Tunnel by default** (on since 2022, no flag). This is what lets the control channel — and now the screen stream riding on it — work. |
| cloudflared | WebRTC (aiortc) | ❌ not used | A Quick Tunnel forwards exactly the one HTTP(S)/WSS port it's given; it does **not** forward the separate UDP/TCP media ports WebRTC's ICE negotiates. Without a STUN/TURN relay (which costs money — ruled out by the $0 constraint), a phone on a different network than the laptop has no path to those candidates. **Decision: no WebRTC anywhere in this project.** The screen streams as compressed frames over the WebSocket instead — see §4. |
| PyInstaller | faster-whisper / Pillow | ⚠️ needs hooks | Native deps (CTranslate2, Pillow's image codecs) need PyInstaller hooks / `--collect-all`. Documented in `installer/`. Test the frozen exe, not just the dev run. |

---

## 3. The critical compatibility chain (phone)

```
Flutter 3.44 (Dart)
├── web_socket_channel ≥3   ── pure Dart, no native caveats; carries the screen too
├── mobile_scanner ≥5       ── needs CAMERA permission
├── flutter_tts ≥4          ── native Android TTS, no extra service
├── record ≥5               ── needs RECORD_AUDIO permission
└── permission_handler ≥11  ── declares/requests the above
```

| A | B | Compatible? | Why / caveat |
|---|---|---|---|
| Plugins | Android minSdk | ⚠️ | A dependency requires **API 24**, so `android/app/build.gradle.kts` declares 24. |
| Plugins | release APK | ⚠️ | Classes reached reflectively need **R8 keep rules** (`android/app/proguard-rules.pro`), or the release build strips them. |
| mobile_scanner + record | permission_handler | ✅ | Declare `CAMERA` and `RECORD_AUDIO` in the manifest; request at runtime. |

---

## 4. Cross-stack: does the phone decode what the agent encodes?

**Yes, trivially — this is the whole point of the pivot away from WebRTC (§2 pairwise
table, `ARCHITECTURE.md §2`).** The agent sends each screen frame as ordinary JPEG or
WebP bytes behind a 19-byte header, in one binary WebSocket message (`PROTOCOL.md`). Both formats decode natively on Android — no negotiation, no codec
matching, no ICE, no STUN/TURN, nothing to interoperate:

- **Format:** JPEG by default — measured 2-3x faster to encode than Pillow's WebP on the
  agent's hardware (fps was the bottleneck, not bandwidth; see the Phase 2 fps build
  report), at ~20-30% larger frames. WebP remains selectable via `media.codec` when
  smaller frames matter more than encode speed. Android decodes both via its standard
  image APIs (`BitmapFactory` or Flutter's `Image.memory`) — no extra plugin required on
  the phone side.
- **Transport:** the frame rides the same WebSocket connection already used for control
  messages, through the same tunnel — no separate signaling, no separate media
  connection, no new NAT-traversal problem to solve.
- **Trade-off, stated plainly:** this is a sequence of independently-compressed still
  images, not a real video codec — no inter-frame (delta) compression, more bytes per
  second of motion than VP8 would use, and each frame pays full JPEG/WebP header
  overhead. That's the deliberate trade: less bandwidth-efficient, in exchange for
  actually working across any network the control channel already reaches, at $0
  recurring cost.

---

## 5. Failure modes to watch (and the guardrail for each)

| Risk | Guardrail |
|---|---|
| Blocking the event loop with Whisper/screenshot/frame encode | Always `run_in_executor`; enforced by review + a lint note in `agent/CLAUDE.md`. |
| PyInstaller misses a native binary | Installer build step rasterizes/tests the frozen exe end-to-end before release. |
| A slow/cellular link makes the frame pump fall behind | Drop-to-latest backpressure (`transport/control.py`): never queue frames, always send the most recently captured one — see `PROTOCOL.md`. |
| Frame bytes fill a slow link (no inter-frame compression) | `media.quality`/`media.max_width`/`media.fps` are config knobs specifically so this can be tuned down for real cellular conditions once measured. |
| Whisper vs Ollama VRAM contention | Device is a config flag; default Whisper→CPU on modest hardware. |
| Version drift over time | This file + COMPONENTS.md are the gate. No silent upgrades. |

---

## 6. Verification log

| Date | Checked | Result |
|---|---|---|
| 2026-08 | Python 3.12 ↔ faster-whisper/playwright wheels | All ship 3.12 wheels |
| 2026-08 | cloudflared WebSocket passthrough | Default-on since 2022 |
| 2026-08 | cloudflared UDP support | None public — confirmed this rules out WebRTC media entirely for this project, not just "TCP fallback." **Decision reversed:** screen streams as compressed frames over the WebSocket instead (no WebRTC anywhere). See §2/§4. |
| 2026-08 | mss BGRA → Pillow → WebP/JPEG | Live-tested: real screen capture → downscale → compress → decode round-trip works (see agent build report for this phase). |
