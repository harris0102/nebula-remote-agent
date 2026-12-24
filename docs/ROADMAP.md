# Roadmap

Nebula was built in thin vertical slices, each running **end to end** before the next.
This page keeps that history, because code comments refer to phases by number, and lists
what is still open.

## Open

- [ ] End-to-end encryption and key exchange between phone and agent (`SECURITY.md §5`)
- [ ] A button to revoke a paired phone, using the existing `session.revoke` message
- [ ] Listen on loopback only instead of all interfaces
- [ ] Installation test on a machine with no development tools
- [ ] Remove the unused `aiortc` dependency
- [ ] Code signing. Unsigned builds trigger SmartScreen and Smart App Control. A
      certificate is an annual cost, which breaks the project's $0-recurring rule.

---

## Phase 0 — Foundations  *(done)*

**Goal:** scaffold + connectivity primitives, no features yet.

- [x] Repo structure per `CLAUDE.md §3`, empty modules with docstrings.
- [x] `agent/pyproject.toml` with pinned deps from `COMPONENTS.md`.
- [x] `platform/base.py` — `PlatformController` abstract interface.
- [x] `platform/windows.py` — skeleton implementing the interface (stubs OK).
- [x] `transport/tunnel.py` — launch `cloudflared` as subprocess, capture the
      `trycloudflare.com` URL from its output, expose it to the app.
- [x] `store/` — SQLite schema for pairings/sessions.
- [x] Confirm laptop specs → pick Ollama model (see `SETUP.md`).

**Done when:** running the agent prints a live tunnel URL and a QR to the console; the
`PlatformController` interface is defined and imported by nothing OS-specific outside
`windows.py`.

---

## Phase 1 — The pipe (prove cross-network control)  *(done)*

**Goal:** phone on a *different* network moves the mouse on the laptop (the two not sharing
a network — test with the phone on cellular, which is the strictest case).

- [x] `transport/control.py` — WebSocket server; envelope + seq validation.
- [x] `security/` — minimal pairing (`pair.hello`/`pair.ok`) + session token + seq replay
      check. (Encryption is still open — see above.)
- [x] Phone: QR scan (`mobile_scanner`) → open WebSocket → `pair.hello`.
- [x] Phone: a debug button sending `input.mouse_move`.
- [x] Agent: `WindowsController.move_mouse` via `pynput` (in executor).

**Done when:** scan QR on a phone that is NOT on the laptop's network (use cellular for the
strictest test), tap the button, laptop mouse moves.
**This proves the hardest problem — reaching the laptop across networks/NAT — is solved.**

---

## Phase 2 — See the screen  *(done)*

**Goal:** live laptop screen on the phone + touch/keyboard control.

- [x] `media/screen.py` — `mss` capture → downscale → WebP/JPEG compressed frame.
      (Not WebRTC — see `ARCHITECTURE.md §2` for why that was tried and reversed.)
- [x] Per-session frame pump in `transport/control.py` sends binary frame messages over
      the same WebSocket control channel, at `media.fps`, with drop-to-latest
      backpressure. No signaling needed — it just starts sending once paired.
- [x] Phone: decode each frame (JPEG/WebP) and render it — no video plugin needed, just an
      image view.
- [x] Phone: touch on the video → normalized coords → `input.mouse_*`. Delivered in two
      halves: **trackpad mode** (relative deltas)
      came first and deliberately did NOT send normalized absolute coordinates, because a
      finger covers the target it is aiming at. **Direct-touch mode** finished the original
      sentence in Phase 5 — a toggle, absolute `input.mouse_move`/`input.mouse_click`, and
      the letterbox/crop-aware mapping that "normalized coords" quietly requires (the
      fraction across the touch surface is not the fraction across the desktop). Same
      pattern as the keyboard below: `input.mouse_click` was answered `not_implemented`
      until the mode that needed it existed.
- [x] Phone: on-screen keyboard → `input.key` / `input.text`. Finished LATE, in Phase 5:
      the panel was built here, but the agent answered both message types with
      `not_implemented` until then, so the keyboard existed and did nothing. See Phase 5's
      entry — the honest version of this checkbox was "the UI is done", and that is not the
      same thing as the feature.

**Done when:** phone shows the live screen and can drive mouse+keyboard by touch, with the
phone on a different network (test on cellular).

---

## Phase 3 — Voice  *(done)*

**Goal:** speak a fixed command, laptop obeys.

- [x] Phone: hold-to-talk (`record`) → one complete recording as a binary message over the
      same WebSocket (`PROTOCOL.md` "Voice audio").
- [x] `stt/whisper.py` — `faster-whisper` in executor; emit `agent.transcript`.
- [x] A small fixed command map ("pause", "open chrome", "scroll down") → actions.
- [x] Phone: show transcript; speak simple confirmations (`flutter_tts`).

**Done when:** holding the mic, saying "open chrome", opens Chrome on the laptop, and the
transcript shows on the phone.

---

## Phase 4 — The agent (intelligence)  *(done)*

**Goal:** fuzzy intent → correct actions, with spoken answers.

- [x] `engine/ollama_client.py` — talk to local Ollama; tool-calling prompt.
- [x] `engine/loop.py` — observe→reason→act→observe loop.
- [x] `tools/browser.py` (Playwright), `tools/filesystem.py`, `tools/apps.py`.
- [x] Wire `agent.status` / `agent.say` so the phone narrates progress via TTS.
- [x] Sensitive-action path: `agent.confirm` round-trip before risky tools.

**Done when:** "open my downloads folder and tell me the newest file" works: agent lists
the dir, Ollama picks the newest, phone speaks the answer, screen shows Explorer.

---

## Phase 5 — Harden & package  *(current)*

**Goal:** shippable, secure, installable.

- [x] Robust reconnect — `transport/reconnect.dart` (exponential backoff + jitter) plus an
      address book (`phone/lib/pairing/connection_store.dart`) and a rotating reconnect
      token (`docs/SECURITY.md §2.2a`), so a dropped connection resumes without the QR.
      **This claim was wrong when first written.** The persisted pairing stored the QR
      secret, which the agent burns on first use, so every resume was rejected — the
      feature could only ever have worked if the first pairing had failed. The token is
      what makes it true. The tunnel URL still changes on agent restart, which no amount of
      client retry can fix; the phone says so instead of retrying forever.
- [x] `installer/nebula.spec` — `collect_all` for every package with compiled parts or
      data files, `cloudflared.exe` + `ffmpeg.exe` bundled, `nebula_launcher.py` as the
      entry point (a frozen `__main__.py` cannot use relative imports).
- [x] `installer/verify_build.py` — 13 checks run **inside** the frozen exe. Not optional:
      PyInstaller failures appear only at runtime in the frozen build.
- [x] `installer/setup.iss` → `dist/NebulaSetup-1.0.0.exe` (154 MB). Per-user install,
      optional autostart, Ollama presence check, autostart removed on uninstall.
- [x] `paths.py` — the frozen build reads nothing relative to the working directory.
- [x] Phone: **release APK** with R8/ProGuard on (65.8 MB), `minSdk 24`, verified with
      `aapt` for package name, label, launcher activity and permissions.
- [x] Three things found only by using it, and fixed with the check that would have caught
      each: **special characters** (the text path was already faithful — proven by
      `agent/scripts/live_text_check.py` typing the whole printable set at a real window —
      so the fix went where a character could actually vanish: the phone's own text field,
      whose IME autocorrect/suggestions/smart-quotes are now off, plus a symbol row that
      sends each character as its own `input.text`); **a pointer-mode toggle** (above); and
      **a soft refresh** (`input.reset` + a stream restart, keeping the session — with an
      honest "this needs a reconnect instead" when it cannot help).

Windows 11's Smart App Control refuses to run
unsigned executables it does not recognise, which is every build of `Nebula.exe`. There is
no exclusion mechanism; the fixes are a code-signing certificate (an annual fee, against
the $0-recurring rule) or turning SAC off (which Windows cannot undo without a PC reset).
See `SETUP.md` and `installer/README.md`. It does not affect running from source.

**Done when:** a fresh machine + phone can install the two artifacts, pair by QR, and use
voice control with no dev tooling present.

---

## Global "definition of done" for any task

1. Runs on the target (Windows agent / Android phone), not just in theory.
2. Has a test where testable (protocol handlers, tools, tier classification).
3. Honors the async rule (no blocking the loop).
4. Respects the portability boundary (no Windows imports outside `windows.py`).
5. Doesn't weaken the security rules in `SECURITY.md`.

---

## Phase 4.5 — Real-device hardening  *(done)*

**Goal:** close the cluster of failures a real phone + real voice surfaced once Phase 4
was actually driven by speech rather than by test strings. One root cause dominated:
every "open ..." command reached the app launcher, because nothing ever asked what KIND
of thing was being opened.

- [x] `stt/whisper.py` — force the decode language (`[stt] language`, default `en`)
      instead of auto-detecting. Re-benchmarked tiny vs base with it forced
      (`scripts/bench_whisper.py`, 42 utterances): tiny stays the default on evidence.
- [x] `platform/windows.py` — enumerate `shell:AppsFolder` so Microsoft Store / UWP apps
      are in the catalog at all, launchable by AppUserModelID; deduplicate the catalog so
      one app can't appear as its own competing alternative.
- [x] `engine/matching.py` — fuzzy matching (rapidfuzz) + phonetics + an explicit
      **confidence rule**: act on a clear winner, ask when it's close. Shared by app and
      file resolution.
- [x] `engine/intent.py` + `engine/commands.py` — classify intent BEFORE choosing a
      handler; route web destinations, browser actions, volume, files and folders away
      from the app launcher.
- [x] `engine/tool_registry.py` — a real JSON Schema for tool calls, passed to Ollama's
      structured-output `format`, so invented argument names are unemittable.
- [x] `engine/wake_word.py` — widened to the manglings Whisper actually produces, with
      phonetic matching and a hard guard against ever eating a command word.
- [x] `engine/file_resolver.py` — partial/fuzzy filename matching under the same
      confidence rule.
- [x] `engine/tags.py` + `store/db.py` — user-named file tags, resolved before fuzzy
      search, with an explicit "the tagged file is gone" outcome.
- [x] `tools/browser.py` — clean shutdown; "open the first result".
- [x] `transport/control.py` — damped frame-pump quality adaptation (dead band,
      asymmetric streaks, cooldown) so it stops oscillating on tick noise.

**Done when:** every previously-failing command works on real speech end to end, with no
failed `ShellExecuteEx` calls and no Windows dialogs — verified by
`scripts/live_check.py` and `scripts/live_voice_check.py`.

---

## Phase 4.6 — Acting on the user's behalf  *(done)*

**Goal:** the agent can do things that leave this machine, run saved sequences, and act
without being asked — each with the honesty and confirmation discipline that makes those
safe to have.

- [x] `messaging/` — send a file or a message to a contact through a desktop messaging
      app's GUI (WhatsApp first), split into a driver (`whatsapp.py`), a contract
      (`base.py`), a registry, and an app-agnostic `flow.py` that owns the order of
      operations and the confirmation gate. See `ARCHITECTURE.md §4c`.
- [x] `security/tiers.py` — `classify_action`, and `send_message` classified **sensitive**.
      The gate reads the classification rather than hardcoding "always confirm".
- [x] Contact resolution under `engine/matching.py`'s confidence rule, **tightened**: a
      contact must have every word the user said IN its name, and no confusable twin.
      ("Connor Allan" scores 90.0 against "Conor Allen" — the plain rule would send.)
- [x] `platform/` — `find_elements`/`find_element` (a targeted accessibility query, for
      trees too big to enumerate: WhatsApp is 14,065 elements / ~21s) and `focus_window`
      (launching an app does not focus it, and focus can be taken away mid-sequence).
- [x] `engine/workflows.py` + `store/db.py` — named sequences of UTTERANCES, created by
      voice or from the action log ("remember this as my morning setup"), run through the
      ordinary router so a sensitive step still hits the gate, with honest partial-failure
      reporting.
- [x] `engine/triggers.py` + `notifications` queue + `agent.notify` — event → action, with
      startup as the first event; queued in SQLite and flushed at the next pairing.
      **Not push**, and `PROTOCOL.md` says exactly what that does and doesn't promise.
- [x] `--install-startup` / `--uninstall-startup` / `--startup-status` — the startup
      trigger cannot fire unless the agent runs at login.
- [x] `engine/file_resolver.py` + the tag handler — a stated folder CONSTRAINS the search
      before any fuzzy matching, and "the latest file" is a selector answered from the
      directory ordering rather than a name to score. (Regression: "tag the latest file in
      my downloads as today's assignment" tagged a Desktop file at 85.5.)
- [x] Phone: confirmation details rendered as labelled rows; `agent.notify` shown as a
      pinned banner that says when a queued event actually happened.

**Done when:** a send asks before it sends, refuses when it cannot ask, verifies what it
did, and says so honestly when it cannot — verified by
`scripts/live_messaging_workflow_check.py` against the real WhatsApp on this machine, and
by `tests/test_messaging.py` with no desktop at all.


---

## Phase 4.7 — Correctness, identity and the desktop app  *(done)*

**Goal:** stop the agent teaching itself wrong things, give both platforms a real
identity, and make the laptop half usable without a phone in your hand.

- [x] `engine/memory.py` — evidence levels, provisional vs. promoted facts, a token-overlap
      guard, retraction on rephrase/undo/decline, and `purge_unsupported()` to clean out
      what the old rules recorded. See `ARCHITECTURE.md §5c`. (Regression: *"open local
      disk F"* was learned as **Local Security Policy** at 85.5 and consulted ever after.)
- [x] `engine/facts.py` + `nebula_facts.txt` — a plain file the user owns that outranks
      everything inferred. Deleting a line forgets it.
- [x] `engine/shell_targets.py` — "this pc", "recycle bin", "local disk E" are *places*,
      classified before the app resolver ever sees them. Drives are enumerated live via
      `list_drives()`; an ambiguous label asks which letter rather than guessing.
- [x] `stt/whisper.py` — per-utterance confidence, and long utterances routed to a bigger
      model (measured: the 4.0s threshold, not assumed).
- [x] `transport/control.py` — `_guarded_command`, which is what actually broke the "fast
      path": an unguarded `ensure_future` was swallowing every exception silently.
- [x] `transport/tunnel.py` — DNS queried against 1.1.1.1/8.8.8.8 directly, so a VPN
      resolver that will not answer for a fresh hostname no longer looks like a dead tunnel.
- [x] `desktop/` — the Nebula window: Status, Pairing, Memory, Activity, Settings, an
      animated starfield, and a tray icon. One process, one rule (`ARCHITECTURE.md §3b`).
- [x] Phone: renamed to Nebula (`com.nebula.phone`), cosmic animated UI, landscape layout
      that genuinely fills, in-flight cancel wired to the engine, a foreground service for
      screen-off persistence, and queued notifications that say how long ago the event
      happened.
- [x] Phone: the keyboard, **actually end to end this time**. A toggle in the app bar and
      the landscape rail (hidden by default, an overlay when shown), Esc/Tab/Enter/
      Backspace/arrows and Ctrl+C/V/A/Z, and the Windows and Alt+Tab keys as their own
      controls outside the panel. The agent half — `input.key` / `input.text` handlers and
      a validated key vocabulary — is the part that was missing; `scripts/live_key_check.py`
      presses the two system keys against the real desktop rather than assuming.
- [x] Phone: connection URL management — the address book above, a URL bar that accepts a
      pasted address, the current address shown and copyable (phone Settings sheet and the
      window's Pairing tab), per-entry delete with a "last used" age, and a dead address
      reported in words with the fix rather than as a spinner.
- [x] `phone/tool/verify_apk.py` — the phone's answer to `verify_build.py`. Asserts the
      keyboard toggle, the Windows button, the URL bar and the rest are in the BUILT
      artifact, because "reported as implemented, present in source, absent from the APK"
      is a failure this project has already paid for once.

**Done when:** the poisoning sequence replays with nothing learned, the five regressed
commands reach a keystroke, a hand-written fact beats a fuzzy guess, and the frozen exe
opens a tunnel from a working directory that is not its own — all verified by
`scripts/live_final_check.py` (33/33) and `installer/verify_build.py` (13/13).
