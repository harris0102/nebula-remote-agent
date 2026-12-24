# ARCHITECTURE.md

> How the system fits together. Read before writing any code that spans two components.
> The engineering reference for the system as built.

> **Network assumption (important):** the phone and laptop **may or may not be on the same
> network — usually not.** The design assumes *no direct reachability* between them and is
> agnostic to the phone's network (cellular, home/café Wi-Fi, tethered, VPN). The tunnel is
> what makes this true, so **never write code that assumes a particular network, a shared
> LAN, or a reachable laptop IP.** Cellular is simply the strictest case to test against.

---

## 1. Three parts

```
📱 ANDROID APP (Flutter)  ──►  ☁ CLOUDFLARE QUICK TUNNEL  ──►  💻 WINDOWS AGENT (Python)
   voice · screen viewer          random-name.trycloudflare.com      owns the machine
   touch · keyboard · 🛑              (free, NAT-proof)               ├── Ollama (local LLM)
                                                                     ├── PlatformController
                                                                     ├── tools (browser/fs/app)
                                                                     └── faster-whisper (STT)
```

- The **agent owns the laptop.** Ollama is one tool it consults; the model never touches
  the OS directly. Every action passes the agent's permission check.
- The **phone** is a thin client: microphone in, screen + audio out, touch/keys as
  fallback. It holds no logic beyond UI, capture, and the protocol.
- **Cloudflare** is only a pipe, but it is a pipe that can see inside: TLS ends at its edge
  and there is no end-to-end encryption on top yet (`SECURITY.md §2.3`).

---

## 2. One channel — and why there isn't a second one

Everything — voice audio, mouse/keys, agent messages, status, the kill switch, and the
**live screen** — rides the single WebSocket control channel, through the Cloudflare
Quick Tunnel. There is no separate media connection.

| Channel | Carries | Transport | Notes |
|---|---|---|---|
| **Control (+ screen)** | voice audio, mouse, keys, agent messages, status, kill switch, **compressed screen frames** | WebSocket over the tunnel | The one connection that has to work; everything rides it. |

**This was not the original design.** Phase 2 originally used WebRTC (aiortc ↔
flutter_webrtc, VP8) for the screen, with SDP/ICE exchanged over the control channel as
signaling. That doesn't actually work for this project: WebRTC's media path is a
*separate* UDP/TCP connection, negotiated by ICE — it is not carried by the WebSocket or
the tunnel that carries it. A Cloudflare Quick Tunnel forwards exactly one HTTP(S)/WSS
port; it does not forward the arbitrary ports ICE gathers candidates for. Without a
STUN/TURN relay, a phone on a different network (cellular vs. the laptop's Wi-Fi — the
normal case for this project, see the note at the top of this file) has no path to reach
those candidates at all, and a TURN relay costs money and violates the **$0 recurring,
no paid relay** constraint (`CLAUDE.md §2`). So: no WebRTC, anywhere in this project.

**What we do instead:** the agent captures the screen, downscales and compresses each
frame (JPEG default, WebP optional — see `COMPATIBILITY.md §4`), and sends it as a binary message (a 19-byte header, then the image) on the same
WebSocket the control channel already uses successfully across networks — because
`cloudflared` reliably tunnels WebSocket traffic (`COMPATIBILITY.md §2`). This trades
some latency and bandwidth efficiency (no delta/temporal compression, no true video
codec, per-frame framing overhead) for something WebRTC-over-this-tunnel could not
deliver at all: it actually works, on any network the control channel already reaches,
at zero recurring cost. See `PROTOCOL.md`'s screen video section for the message shape,
and `media/screen.py` / `transport/control.py`'s frame pump for the implementation.

---

## 3. The agent, internally

```
┌────────────────────────── WINDOWS AGENT (asyncio) ──────────────────────────┐
│                                                                             │
│  transport/                                                                 │
│   ├── tunnel.py        launch cloudflared, get public URL                   │
│   ├── tunnel_supervisor.py  a dead tunnel restarts the TUNNEL, not the agent│
│   └── control.py       websocket server: recv commands, send status         │
│         │                                                                   │
│  security/             pairing · session token check · permission tiers     │
│         │  (every inbound command passes through here)                      │
│         ▼                                                                   │
│  engine/                                                                    │
│   ├── wake_word.py     strip a leading "Nebula" (fuzzy + phonetic)          │
│   ├── utterance.py     ONE normalizer: punctuation, politeness, gerunds     │
│   ├── intent.py        WHAT KIND of request is this? (deterministic)        │
│   ├── commands.py      router: intent → handler, model only when stuck      │
│   ├── matching.py      fuzzy score + the CONFIDENCE RULE (ask, don't guess) │
│   ├── app_resolver.py  spoken name → installed app (exact→fuzzy→LLM)        │
│   ├── file_resolver.py partial name → real file (same confidence rule)      │
│   ├── element_resolver.py spoken description → on-screen control (same rule)│
│   ├── screen_context.py  raw elements → the ~20 worth spending tokens on    │
│   ├── memory.py        what the agent has learned, and how to unlearn it    │
│   ├── tags.py          user-named file tags (resolve before fuzzy search)   │
│   ├── facts.py        nebula_facts.txt — what the USER states outright     │
│   ├── shell_targets.py "this pc" / "local disk E" — places, not apps       │
│   ├── workflows.py     named sequences of UTTERANCES (not resolved)         │
│   ├── triggers.py      event → action + the notification queue              │
│   ├── fast_path.py     fixed single-verb commands, no model                 │
│   ├── loop.py          observe → reason → act → observe                     │
│   └── ollama_client.py ask the local model which tool to use                │
│         │                                                                   │
│         ├──► tools/browser.py     (Playwright)                              │
│         ├──► tools/filesystem.py                                            │
│         ├──► tools/apps.py        (launch/focus apps)                       │
│         ├──► tools/screen.py      (read the screen / click a named control) │
│         ├──► messaging/           (send a file/message — see §4c)           │
│         └──► platform/            (mouse/keys/screenshot/UIA via controller)│
│                                                                             │
│  media/                                                                     │
│   └── screen.py        mss → downscale → WebP/JPEG compressed frame         │
│         │                                                                   │
│         └──► transport/control.py's per-session frame pump sends           │
│              binary frames over the same WebSocket (no WebRTC — §2)         │
│                                                                             │
│  stt/                                                                       │
│   └── whisper.py       faster-whisper, runs in executor                     │
│                                                                             │
│  platform/                                                                  │
│   ├── base.py          PlatformController (the contract) + ScreenElement    │
│   └── windows.py       WindowsController (the only Windows-specific code,   │
│                        incl. ALL UI Automation — see §4b)                   │
│                                                                             │
│  store/                sqlite: pairings, sessions, logs, tags, memory       │
│                                                                             │
│  paths.py              where files live — differs frozen vs. from source     │
│                                                                             │
│  desktop/              the window (Tk). Runs the loop above on a worker      │
│   ├── app.py           five tabs; never touches the loop directly            │
│   ├── bridge.py        the ONLY crossing between Tk and asyncio              │
│   ├── starfield.py     the animated background                               │
│   ├── runner.py        owns the agent thread and the tray icon               │
│   └── theme.py         one palette, shared with the phone's                  │
└─────────────────────────────────────────────────────────────────────────────┘
```

**Threading model:** one event loop runs transport, the screen frame pump, ollama calls,
and the engine. Blocking work (screenshot grab + downscale + compress, Whisper
inference, pynput synthesis, pywinauto queries) is pushed to an executor. Never block
the loop.

### 3b. The window, and the one rule that makes it safe

The agent is the product's engine; the window is how a person sees it without a phone in
their hand. They are **one process**, because two would mean two lifetimes, a second
port, and a whole class of "the UI thinks it is connected and it is not" bugs.

One process means two schedulers in the same address space, and Tk and asyncio are both
loops that want to own the thread. The rule that keeps them apart is absolute and it is
worth stating as a rule rather than a convention:

> **Tk never touches the event loop, and the event loop never touches a widget.**
> Everything crosses through `desktop/bridge.py`.

Concretely: the agent runs on a worker thread with its own loop; the window keeps the
main thread, because Tk requires it. Agent to UI is a `queue.Queue` that Tk drains on a
50ms `after()` tick, so a burst of log lines coalesces into one redraw instead of
starving the loop. UI to agent is `run_coroutine_threadsafe`, so a button press becomes a
coroutine on the agent's loop rather than a cross-thread mutation. The queue is bounded
and drops oldest: a UI that has stopped draining must not grow until the agent dies.

This is also why the window is not optional-but-bolted-on. `run_agent(cfg, ui=...)` is the
same function the console path calls; the window passes itself as `ui` and receives
status the same way the phone does. `--no-gui` runs the identical agent with no window,
which is what the live-check scripts and any headless use want.

### 3b-ii. The tunnel's lifetime is not the agent's lifetime

A laptop moves. Switching Wi-Fi pulls the address out from under cloudflared's long-lived
connections to Cloudflare's edge; cloudflared exits, and until now nothing was watching —
so the exception took the store, the control server and the window down with it, reported
as "the agent stopped unexpectedly". Nothing else in the agent cares which network the
laptop is on.

`transport/tunnel_supervisor.py` holds the rule: **a dead tunnel restarts the tunnel, and
never stops the agent.** It owns only the tunnel and reports through one callback, because
the whole point is that the two lifetimes are now separate.

The honest cost is that a Quick Tunnel cannot keep its hostname. A replacement is a new
address, so the phone must scan a new QR — the supervisor issues a fresh pairing and says
so, rather than reconnecting quietly and leaving someone wondering why their phone is
dead. Better than the process exiting; not the same as seamless.

The flip side is worth stating just as plainly, because it was being wasted: **while the
process lives, the hostname does not change.** Disconnecting deliberately, closing the app,
switching networks — none of those alter the address. What stopped a phone using that was
the credential, not the address: the QR secret is single-use, so every reconnect was
rejected. `security/pairing.py`'s `ResumeManager` closes that gap with a rotating,
never-displayed reconnect token (`SECURITY.md §2.2a`), and the phone keeps an address book
of the computers it has met (`phone/lib/pairing/connection_store.dart`). Returning an hour
later is now a tap. Returning after the agent restarts still needs a QR, and the phone says
exactly that rather than spinning.

The same seam gives the window its controls. `TunnelControl.retry_now()` collapses the
4/8/16/32s backoff — the fix for Cloudflare's IP-based rate limiting is to switch networks,
after which there is nothing left to wait for — and Stop cancels the agent task outright,
so it is immediate mid-backoff rather than up to 32 seconds later.

### 3c. Where files live

`paths.py` exists because "the working directory" is a coherent answer from a source
checkout and an incoherent one from an installed .exe: a Start-menu shortcut, the
autostart Run entry and a double-clicked icon each start the process somewhere different,
and none of those places is the install folder. It splits two things the source tree
conflates — `bundle_dir()`, the read-only payload replaced on every upgrade, and
`data_dir()` (`%LOCALAPPDATA%\Nebula`), which is writable even when the program is
installed into Program Files and which *survives* upgrades. The store, the facts file and
the user's setting overrides live in the second; the `config.toml` template and the
bundled binaries in the first. From source both collapse to the working directory.

---

## 4. The portability boundary (non-negotiable)

`engine/`, `tools/` (except where a tool is inherently OS-specific), `transport/`,
`media/`, and `security/` must be **OS-agnostic**. They call `PlatformController`.

Only `platform/windows.py` may import `pywinauto`, `win32*`, `comtypes`, or touch Windows
internals. To add Linux later: write `platform/linux.py` implementing the same contract.
Nothing else changes. This is the whole portability strategy — see `COMPATIBILITY.md §1`
for why mss/pynput were chosen (already cross-platform) to minimize what each new
controller must reimplement.

### 4a-ii. Input: two pointer modes, one recognizer, and one way back

The phone drives the pointer two ways, and the choice is the user's because neither is
right for every moment:

- **Trackpad** (default) reports RELATIVE deltas. Nothing is hidden behind a fingertip,
  and a small movement can be scaled for precision. Crossing the desktop costs a swipe.
- **Direct touch** is ABSOLUTE: the cursor goes to the point you touched. One tap crosses
  the whole desktop, and the price is exactly what trackpad mode avoids — your finger
  covers a target on a desktop scaled down five times or more.

They share **one gesture recognizer** (`phone/lib/input/touchpad.dart`). The mode changes
only what a recognized gesture reports, never how it is recognized. A second widget for
direct mode would have meant two long-press timeouts, two double-tap windows and two
definitions of "moved far enough to not be a tap" — and the second copy is the one nobody
notices is wrong. Trackpad stays the default because the failure modes are not symmetric:
a mis-swipe costs another swipe, a mis-tap clicks something you could not see.

Mapping a touch to a normalized coordinate is genuinely not "x divided by width": the
touch surface fills its box, but the picture inside it is letterboxed or cropped by the
chosen `ScreenFit`. It goes through the same `imageRect` the cursor overlay uses, so both
agree about where the desktop actually is.

**And one way back.** Every input message in the protocol adds state to the desktop — a
press, a hold, a chord — and nothing removes it if the message that would have never
arrives. `input.reset` (`PROTOCOL.md`) is the phone's soft reset: release every button and
modifier, keep everything else. It is what makes the phone's refresh control a *soft*
reset rather than a re-pair, and it is implemented as a portable default in
`platform/base.py` with the OS-specific modifier list overridden in `platform/windows.py`
— the same boundary rule as everything else here.

### 4b. Screen understanding, and why the split falls where it does

The agent can read the screen semantically: `PlatformController.get_screen_elements()`
returns `ScreenElement` values — name, control type, rectangle, enabled/visible, and
whether the thing can be acted on — sourced on Windows from UI Automation and on any
future OS from that OS's accessibility layer. `read_screen()` pairs those with the
foreground window title; `click_element_at()` activates one of them.

The division of labour is deliberate and is the reason this stays portable:

| Layer | Owns | Why there |
|---|---|---|
| `platform/windows.py` | enumeration, and activating an element | UIA is Windows-only, and a single cached bulk fetch is the only way to make it fast (~0.2s vs ~3.1s per window) |
| `engine/screen_context.py` | which elements are worth showing anyone | pure policy, identical on every OS, and testable with no desktop at all |
| `engine/element_resolver.py` | which one the user meant, or whether to ask | the confidence rule from `engine/matching.py`, unchanged |

The controller reports faithfully and says nothing about relevance. That is what stops a
future `linux.py` from having to re-derive a filtering policy, and it is what makes the
policy testable — every filtering layer is exercised against synthetic elements in
`tests/test_screen_context.py`, with no window on screen.

**Filtering is not an optimization here, it is the feature working at all.** Uncached
prompt eval on this hardware is ~45 tok/s (3B) / ~15 tok/s (8B). A real browser window
renders to ~1,650 tokens unfiltered — 37 seconds of silence on the 3B before a single
output token. The same window filtered is ~180 tokens. See `screen_context.py`'s
docstring for the five layers and `scripts/bench_screen.py` for the measurements.

---

### 4c. Messaging, and why it is layered the way it is

WhatsApp has no automation API for personal accounts, so "send the file tagged tonight's
assignment to Connor Allan" is GUI automation over the same accessibility layer §4b
describes. It is also the highest-consequence action in the system — the failure mode is
not "nothing happened", it is a private file arriving at a stranger — so the layering
exists to keep the dangerous part small and the deciding part testable with no desktop:

| Layer | Owns | Why there |
|---|---|---|
| `messaging/base.py` | the contract: open, find contacts, open a conversation, send, **verify** | no app, OS or UI vocabulary — a second app implements this and nothing else |
| `messaging/whatsapp.py` | every click | the only file that knows what WhatsApp's controls are called |
| `messaging/registry.py` | spoken app name → driver | so `flow.py` never names WhatsApp |
| `messaging/flow.py` | the ORDER, the confidence rule, and the **confirmation gate** | app-agnostic, so a second app inherits every safety property |

Two things about the flow are load-bearing rather than stylistic. First, **the gate is
data-driven**: `security/tiers.py` classifies `send_message` as sensitive and the flow
reads that classification, so the tier table is the single fact both the gate and its
tests depend on. There is no code path from a resolved contact to a keystroke that skips
an approved confirmation, and a session with no way to ask refuses rather than assumes.

Second, **contact resolution is the one place the confidence rule is deliberately
tightened** rather than reused as-is. `engine/matching.py`'s "plausible with no
competition" clause exists to rescue a Whisper-mangled app name ("whazzap" → WhatsApp);
applied to people it is dangerous, because on this scorer "Connor Allan" scores **90.0**
against "Conor Allen" and **85.5** against "Connor Mate IT Grp". Alone in a candidate list
either would resolve, and a private file would reach the wrong person silently. So a
contact additionally requires that every word the user said actually APPEARS in the name,
and that no other plausible candidate is confusable with the winner. Both extra conditions
produce a question, never a different answer.

The driver could not have been written from documentation. Measured against the real
application on this machine: WhatsApp Desktop is a WebView2 whose accessibility tree is
**14,065 elements**, making one full `get_screen_elements()` enumeration **~21s** —
unusable in a voice loop. The same UI Automation layer answers a targeted question in
**0.07s**, which is why `PlatformController` grew `find_elements`/`find_element` (a narrow
query pushed down into the OS) alongside the bulk enumeration §4b describes. Launching the
app also does not focus it, and focus can be taken away mid-sequence by another
application — hence `focus_window`, and hence a focus re-check before every step that
types rather than once at the start.

### 4d. Triggers: the first thing the agent does on its own

Everything above starts with the user's voice. `engine/triggers.py` starts with an event
(today: the agent starting, i.e. the computer being turned on) and is therefore the first
component that has to cope with **nobody listening**. It does so by separating firing from
delivery: a fired trigger writes an undelivered row to SQLite, and `transport/control.py`
flushes the queue when a phone actually pairs, marking each row delivered only after the
socket accepted it. That is reliable delivery *at the next pairing*, not push — see
`PROTOCOL.md`'s Notifications section for what it can and cannot promise, and why real
push is ruled out by `CLAUDE.md §2` rather than quietly half-built.

`engine/workflows.py` sits alongside it and shares one design decision worth stating here:
a workflow stores the user's **utterances**, not resolved actions, and running one
re-enters `engine/commands.py` per step. That is what stops a saved sequence from becoming
a way to pre-authorize anything — a step that sends a file hits the same confirmation gate
it would have hit spoken aloud.

## 5. Connection lifecycle

```
1. Agent starts → launches cloudflared → gets https://<rand>.trycloudflare.com
2. Agent generates a session pairing secret → renders QR = {url, secret}
3. Phone scans QR → opens WebSocket to url, authenticates with secret
4. security/ validates → issues a session token
5. Agent starts a per-session frame pump → binary screen frames begin flowing to the
   phone over the same WebSocket (no separate negotiation — it just starts sending)
6. Steady state:
      phone ──(voice audio)──► agent ──► Whisper ──► text ──► engine ──► Ollama
                                                                  │
                                                          tool decision
                                                                  │
                                              permission check ──► execute ──► result

   Inside "engine", a command descends a ladder of increasing cost, and Ollama is the
   LAST rung, not the first (see §7):
      undo? → intent classification → the handler for that intent → LLM if unclaimed
      agent ──(status / TTS text)──► phone      agent ──(screen frames)──► phone
7. 🛑 kill switch or idle timeout → agent halts actions, stops the frame pump, tears
   down session
```

---

## 5b. How a spoken command becomes an action

Every layer below is cheaper than the one after it, and **every layer is allowed to
decline**. Declining is not failure — it is what routes the command to something better
equipped, and at the bottom of the ladder it is what makes the agent ask instead of
guess.

```
transcript
  │
  ├─ utterance.py      ONE normalization: trailing punctuation, politeness, gerunds
  ├─ wake_word.py      strip a leading "Nebula" (never strips a command word)
  ├─ undo.py           "undo that"                                    → done
  ├─ intent.py         WHAT KIND of request? regex + tables, no model
  │                    memory · tag · volume · screen-read · trigger · send ·
  │                    workflow · browser-action · click-element · launch ·
  │                    web · file · folder
  │                    ...or OTHER, meaning "this needs real reasoning"
  ├─ commands.py       the handler for that intent. Inside a handler:
  │                      memory      already resolved once             → done
  │                      tags        an exact statement of user intent  → done
  │                      web table   a site is a site                   → done
  │                      exact match catalog/filename says so            → done
  │                      fuzzy+rule  clear winner (matching.py)          → done
  │                      LLM choose  ambiguous or semantic               → done
  │                      ask         still unresolved                   → question
  ├─ fast_path.py      fixed single-keystroke commands, no model       → done
  └─ loop.py           OTHER, or nothing claimed it            → Ollama + tools
```

`engine/utterance.py` sits above everything because it is what makes the rest reachable.
Real logs showed "Close." said five times in one session and matched zero times — the
close handler worked perfectly, but five spellings of one word reached a pattern written
for one spelling. Both `fast_path.py` and `intent.py` now normalize through the same
module, so a gerund or a trailing "please" cannot be tolerated by one layer and not the
other.

`engine/memory.py` adds a rung ABOVE the whole ladder for anything it has resolved
before: a phrase resolved once ("whazzap") is an exact dictionary hit the next time, with
no scoring and no model call. It learns automatically, injects only facts relevant to the
current command (a latency budget, not a container), drops facts that fail in practice,
and is inspectable and correctable by voice — "what have you learned", "forget that X",
"no, I meant Y".

**The confidence rule is the load-bearing part** (`engine/matching.py`). A fuzzy match is
acted on only when it is both strong on its own *and* clearly ahead of the runner-up —
or plausible with no competition at all. "Teams" scoring 90 against Microsoft Teams and
80 against Steam is not a winner, it is a question, and the agent asks. Guessing wrong
launches the wrong application, silently; asking costs two seconds.

---

## 5c. What the agent is allowed to learn

Learning is the feature most likely to make the agent worse over time, and for a while it
did. The observed failure: saying *"open local disk F"* resolved to **Local Security
Policy** at a fuzzy score of 85.5, and the agent wrote that down as a fact. *"all the
local deaths"* — itself a misheard utterance — became **MiniTool Partition Wizard** the
same way. Once written, those were consulted before fuzzy matching on every later
command, so a single bad guess became permanent and self-reinforcing. A system that
learns from its own guesses does not converge on the truth; it converges on its first
mistake.

So the question is not "did that work?" but **"is this evidence?"** Every fact carries an
`Evidence` value saying where it came from, and they are not equal:

| Evidence | Meaning | Believed |
|---|---|---|
| `FACTS_FILE` | the user wrote it in `nebula_facts.txt` | at once, and nothing may overwrite it |
| `CORRECTION` | the user said "no, I meant…" | at once |
| `CONFIRMED` | the user approved it at a confirm prompt | at once |
| `EXACT` / `OBSERVED` | an unambiguous match, or something read off the screen | at once |
| `FUZZY` / `MODEL` | the agent guessed, or the LLM did | **provisionally** |

A guess is recorded as `provisional` and is *not* consulted while resolving anything. It
becomes a belief only after being independently arrived at three times (`PROMOTION_SIGHTINGS`),
and provisional rows expire after 30 days. Three consistent accidents are unlikely; one
is routine.

Three further guards sit in front of that, because the promotion rule alone would still
learn a consistently-repeated mishearing:

- **A token-overlap guard** (`supports_alias`). An alias must plausibly *be* the thing:
  it shares a content word, or matches phonetically as a whole or word-by-word, or is a
  recognised description ("my code editor"). `local disk f` shares nothing with `Local
  Security Policy` except the stopword-adjacent "local", so it is refused outright — no
  amount of repetition promotes it.
- **Nothing is learned from a bad hearing**, or from a long utterance. Low-confidence
  transcription and sentences over four words are not alias evidence.
- **Negative signals retract.** Rephrasing within 90 seconds, declining a confirmation,
  saying stop, or undoing all delete whatever the last command taught. The user does not
  have to know the agent was learning in order to stop it.

And above all of it, `nebula_facts.txt` — a plain text file the user owns — outranks
everything the agent inferred. Deleting a line forgets it, because the loader replaces
exactly the rows it wrote. When the agent is wrong about something the user cares about,
the fix should not require talking to the agent at all.

On upgrade, `purge_unsupported()` runs the modern guards over everything the old rules
recorded and reports what it removed, by name — the poisoned entries do not survive the
fix silently.

---

## 6. How it was built

In thin vertical slices, each one running end to end before the next: the control channel
across two networks, then the screen stream and touch input, then voice, then the Ollama
engine and its tools, then packaging. [`ROADMAP.md`](ROADMAP.md) has what shipped and what
is still open.
