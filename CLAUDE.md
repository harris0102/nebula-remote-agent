# CLAUDE.md — Master context for Claude Code

> Read this file first, every session. It is the single source of truth for **what**
> we are building, **which** components are locked, and **how** to work in this repo.
> If anything here conflicts with your assumptions, this file wins.

---

## 1. What this project is

**Voice-First Remote Computer Agent.** A personal tool that turns an Android phone into
a remote control for a Windows laptop when the two **may or may not be on the same
network — usually not** (e.g. laptop on Wi-Fi, phone on cellular or a different Wi-Fi).
The design assumes no direct reachability and works regardless of the phone's network.
The user speaks a command → it travels over the internet → the laptop executes it → the
laptop's live screen streams back to the phone. Mouse and keyboard are fallbacks;
**voice is the primary interface**.

A local AI agent (Ollama) on the laptop interprets intent ("open my project and run it")
and chooses actions, rather than requiring the user to drive every click.

**Read `docs/ARCHITECTURE.md` before writing any cross-component code.**

---

## 2. Hard scope (do NOT expand without being asked)

| Decision | Locked choice |
|---|---|
| Pairing | **One phone ↔ one laptop.** No multi-device, no accounts. |
| Phone OS | **Android only.** No iOS code, ever, unless explicitly asked. |
| Laptop OS | **Windows first.** Code stays portable behind `PlatformController` (see §4). |
| Rendezvous | **Cloudflare Quick Tunnel** (accountless, free). URL delivered via pairing QR. |
| Cost | **$0 recurring.** No VPS, no domain, no paid TURN/relay. |
| AI | **Local Ollama** on the laptop. Pluggable via config. |
| Distribution | Windows **.exe** installer + Android **APK**. |

If a task seems to require breaking one of these, STOP and ask.

---

## 3. Repository layout

```
remote-agent/
├── CLAUDE.md                  ← you are here (root context)
├── README.md                  ← human-facing overview
├── docs/                      ← design & reference (READ before building)
│   ├── ARCHITECTURE.md
│   ├── COMPONENTS.md          ← locked component list + versions
│   ├── COMPATIBILITY.md       ← the compatibility matrix + why each pick
│   ├── PROTOCOL.md            ← phone↔laptop message contract
│   ├── SECURITY.md
│   ├── ROADMAP.md             ← phased build plan
│   └── SETUP.md               ← dev environment bootstrap
├── agent/                     ← Windows laptop agent (Python)
│   ├── CLAUDE.md              ← agent-specific rules
│   ├── pyproject.toml
│   ├── src/remote_agent/
│   │   ├── platform/          ← PlatformController + WindowsController
│   │   ├── transport/         ← websocket + tunnel
│   │   ├── media/             ← compressed screen frames (no WebRTC — ARCHITECTURE §2)
│   │   ├── engine/            ← the command ladder, memory, tags, workflows, triggers
│   │   ├── tools/             ← browser, filesystem, app-launch, screen
│   │   ├── messaging/         ← send a file/message via a desktop app (ARCHITECTURE §4c)
│   │   ├── security/          ← pairing, sessions, permission tiers
│   │   ├── store/             ← SQLite (tags, memory, workflows, triggers, log)
│   │   └── stt/               ← faster-whisper wrapper
│   ├── scripts/               ← benchmarks + live end-to-end checks
│   └── tests/
├── phone/                     ← Android app (Flutter)
│   ├── CLAUDE.md              ← phone-specific rules
│   ├── pubspec.yaml
│   └── lib/
├── shared/
│   └── protocol/              ← shared message schema (JSON contracts)
└── installer/                 ← PyInstaller spec + Inno Setup script
```

---

## 4. The one abstraction that must never be violated

Everything OS-specific lives behind `agent/src/remote_agent/platform/base.py` →
`PlatformController`. The agent engine talks ONLY to this interface. Never call
`pywinauto`, `win32api`, or any Windows-only API from the engine, tools, or transport
layers — only from inside `WindowsController`. This is what keeps the project portable.

---

## 5. Working rules for Claude Code

- **Versions are pinned.** Use exactly the versions in `docs/COMPONENTS.md`. Do not
  upgrade, downgrade, or substitute a library without updating that file and checking
  `docs/COMPATIBILITY.md` first.
- **Verify before assuming.** If you're about to rely on an API detail of a pinned
  library and you're not certain, check its docs rather than guessing.
- **One phase at a time.** Follow `docs/ROADMAP.md`. Do not build Phase 3 code while
  Phase 1 is unproven. Each phase must run end-to-end before the next.
- **Security is not optional, even in the MVP.** No raw "port → execute" endpoints, ever.
  Everything goes through the authenticated channel and the permission check.
- **Async everywhere on the agent.** The agent is asyncio-based (websockets + ollama). Do not introduce blocking calls in the event loop; offload
  CPU-bound work (Whisper, screenshot encoding) to a thread/process pool.
- **Tests accompany features.** Every tool and protocol handler gets a test.
- **Ask when scope is ambiguous.** Prefer one clarifying question over a wrong direction.

---

## 6. Current status

**Phases 0–4.7 are built and running end to end.** A phone on cellular pairs by QR, sees
the laptop screen, drives it by trackpad/keyboard, and speaks commands the agent resolves
and executes. Both halves now have a real identity and UI: **Nebula**, a window on the
laptop and an app on the phone. Phase 5 is packaged; what is left of it is in `docs/ROADMAP.md`.

What exists today, beyond the phase list:

- **The command ladder** (`ARCHITECTURE.md §5b`): utterance normalization → wake word →
  undo → deterministic intent classification → a handler → fast path → Ollama. Every rung
  may decline, and the confidence rule (`engine/matching.py`) means a close call becomes a
  question rather than a wrong action.
- **Learning that is allowed to be wrong once, not forever** (`§5c`). Facts carry an
  evidence level; anything the agent merely *guessed* is provisional, is not consulted
  while resolving, and needs three independent sightings to be believed. A token-overlap
  guard refuses implausible aliases outright, and rephrasing, undoing or declining
  retracts what the last command taught. `nebula_facts.txt` — a plain file the user owns —
  outranks all of it.
- **Places are not apps** (`engine/shell_targets.py`). "this pc", "the recycle bin",
  "local disk E" resolve against a curated shell table and a **live** drive enumeration
  before the app resolver ever sees them.
- **Two pointer modes, one recognizer** (`ARCHITECTURE.md §4a-ii`). Trackpad (relative,
  the default — a finger covers the target it is aiming at) and direct touch (absolute —
  tap where you want to click). One gesture state machine serves both, so the two cannot
  drift apart; the mode is shown on the video, toggled in one tap in either orientation,
  and remembered across launches. Direct mode is what finally uses `input.mouse_move` /
  `input.mouse_click`, defined in Phase 1 and answered `not_implemented` until now.
- **A soft reset** (`input.reset`, `PROTOCOL.md`). Every other input message adds state to
  the desktop; nothing removed it when the closing `mouse_up` was lost, so a stuck button
  turned every later tap into a rubber-band selection with nothing on screen to say why.
  The phone's refresh control releases that, restarts the frame pump, and keeps the
  session — and when it cannot help (a dead tunnel, a stopped agent) it says so and offers
  the reconnect instead of spinning.
- **A keyboard the phone's own IME cannot rewrite.** `input.text` carries every printable
  character faithfully — measured, not assumed: `agent/scripts/live_text_check.py` types
  the whole set at a real window and reads back what arrived. The one place a character
  could vanish untraceably was the phone's text field, where Android's autocorrect,
  suggestions and smart quotes were all on; they are off now, and a symbol row sends each
  character as its own `input.text` with no IME in the path at all. (A finding worth
  keeping: Windows 11's Notepad rewrites what is typed into it. Nebula types faithfully;
  the receiving application may not leave it alone.)
- **A keyboard that actually reaches the desktop** (`input.key` / `input.text`). Both
  message types were defined from Phase 1 and answered `not_implemented` until now, so the
  phone's keyboard panel sent messages the agent politely refused — every layer looked
  right and nothing happened. Key names are validated against a fixed vocabulary before
  anything is pressed (`shared/protocol/messages.py`), because `PlatformController.key`
  types an unrecognized name as a literal string. The Windows key and Alt+Tab are their own
  controls outside the keyboard panel, and `scripts/live_key_check.py` presses them against
  the real desktop rather than trusting that they work.
- **Screen understanding** via UI Automation, filtered above the portability boundary
  (`§4b`), plus a targeted `find_elements` query for applications whose trees are too big
  to enumerate (WhatsApp's is 14,065 elements / ~21s).
- **Learned memory, file tags, named workflows, and triggers**, all in SQLite
  (`store/db.py`), all inspectable and correctable by voice — and now also from the
  window's Memory tab, which shows provisional and promoted facts separately.
- **Messaging** (`messaging/`, `§4c`): sending a file or message to a contact through
  WhatsApp's GUI, behind a mandatory confirmation gate. This is the highest-consequence
  action in the system and the one place the confidence rule is deliberately tightened.
- **The agent's first autonomous behaviour** (`engine/triggers.py`, `§4d`): a startup
  trigger that queues a phone notification, delivered at the next pairing. It is not push,
  and `PROTOCOL.md` says so explicitly rather than implying otherwise.
- **A desktop window** (`desktop/`, `§3b`): Status, Pairing, Memory, Activity, Settings,
  in one process with the agent. Tk on the main thread, the agent's loop on a worker, and
  exactly one crossing between them (`desktop/bridge.py`). `--no-gui` is the same agent
  without it.
- **A packaged build**: `dist/NebulaSetup-1.0.0.exe` (154 MB) and a release APK (65.8 MB).
  `installer/verify_build.py` tests the frozen exe from the inside, because PyInstaller
  failures only ever appear at runtime in the frozen build.

**Known limits worth knowing before you build on this** (each is documented where it
lives, not just here):

- Notifications reach the phone only when it next pairs. The phone can now reconnect on its
  own **while the agent keeps running** — it remembers every address it has used and holds a
  rotating reconnect token (`docs/SECURITY.md §2.2a`), so returning an hour later is a tap
  rather than a walk to the laptop. What still cannot be recovered from is the agent
  restarting or its tunnel being replaced: a Quick Tunnel cannot keep its hostname, so the
  address and the token both die and the phone has to scan a new QR. It says so plainly
  instead of spinning. The foreground service survives the screen going off and an app
  switch; it does **not** survive a force-stop or a swipe from Recents.
- A startup trigger only fires if the agent runs at login (`--install-startup`).
- Workflow steps run through the deterministic ladder and the fast path, never the LLM, so
  a step that needs reasoning fails by name instead of improvising.
- The WhatsApp driver is GUI automation against labels Meta can change without notice — it
  verifies what it did and reports honestly when it cannot, but it will need maintenance.
- Transcription confidence is a coarse floor for garbled audio, not a quality gate: on
  short commands the correct and misheard populations overlap (measured 0.42 vs 0.475), so
  it is set at 0.35 and `tests/test_whisper.py` pins that limitation rather than hiding it.
- **The frozen exe is unsigned, and Windows 11's Smart App Control blocks unsigned
  executables it does not recognise.** There is no exclusion list; the options are a
  code-signing certificate (an annual fee, against the $0-recurring rule) or turning SAC
  off, which Windows cannot undo without resetting the PC. This is a decision, not a bug —
  see `docs/SETUP.md`. Running from source is unaffected.

The Ollama model sizes are chosen and benchmarked for this laptop (see `config.toml` and
`scripts/bench_*.py`); `docs/SETUP.md §Ollama` explains how to re-pick them on different
hardware. Whisper routes short utterances to `tiny` and long ones (>4.0s) to `base`; the
threshold was measured across the benchmark corpus, not guessed.
