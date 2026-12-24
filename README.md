# Nebula

**Control your Windows laptop from your Android phone by voice, from any network.**

Say "open Chrome" and your laptop does it, while its live screen streams back to your phone.
Speech recognition and the language model run on your own laptop. There is no account, no
server to rent and no subscription.

[![CI](https://github.com/harris0102/nebula-remote-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/harris0102/nebula-remote-agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![Flutter 3.44+](https://img.shields.io/badge/flutter-3.44%2B-02569B?logo=flutter&logoColor=white)
![Platform: Windows and Android](https://img.shields.io/badge/platform-Windows%20%7C%20Android-555)

## Demo

**Phone demo GIF coming soon.**

The laptop side, waiting for a phone to pair (the QR code and address are hidden on purpose):

| Pairing | Status |
|---|---|
| ![Pairing tab of the Nebula window](docs/media/desktop-pairing.png) | ![Status tab of the Nebula window](docs/media/desktop-status.png) |

Voice commands going through the real speech recognition and command router. For this recording
the speech was synthesized, and the final actions were logged instead of performed:

```text
heard   'Nebula, open Notepad.'
action  launch shell:AppsFolder\Microsoft.WindowsNotepad_8wekyb3d8bbwe!App
reply   'Opened Notepad.'   (4.9 s)

heard   'Search for Mechanical Keyboards.'
action  browser: https://duckduckgo.com/?q=mechanical+keyboards
reply   'Searched for mechanical keyboards.'   (1.9 s)

heard   'Set the volume to 30.'
action  set volume to 30%
reply   'Volume set to 30 percent.'   (1.8 s)

heard   'Scroll down.'
action  scroll 0,3
reply   'Scrolled down'   (1.7 s)

typed on the phone keyboard
action  type 'Hello from my phone'
```

More in [docs/media](docs/media/README.md).

## Features

- **Live screen** on the phone, with the laptop's cursor drawn on top so it stays responsive
  when the video is slow.
- **Two pointer modes.** Trackpad (drag anywhere to move the cursor) and direct touch (tap
  where you want to click). Both support drag, right-click, double-click and scrolling.
- **A full keyboard**, including Esc, Tab, arrows, Ctrl shortcuts, the Windows key and
  Alt+Tab. Phone autocorrect is turned off, so what you type is what arrives.
- **Voice commands**, transcribed on the laptop with
  [faster-whisper](https://github.com/SYSTRAN/faster-whisper).
- **Rules first, model second.** Common commands are matched by rules in milliseconds. Only
  what the rules cannot handle goes to a local [Ollama](https://ollama.com) model.
- **It asks instead of guessing.** If two apps, files or contacts are close matches, you get
  a question, not a wrong action.
- **Screen understanding** through Windows UI Automation: "what's on my screen", "click
  Continue".
- **WhatsApp messages and files**, always behind an approval on your phone that shows the
  contact and the full file path.
- **Workflows** ("create a workflow called morning setup that does …") and a **startup alert**
  that tells your phone the laptop was turned on.
- **Memory you can inspect.** Nebula learns your names for things. You can review, correct or
  delete what it learned, or write your own facts in a text file that always wins.

## How it works

```mermaid
flowchart LR
    subgraph phone["Android phone (Flutter)"]
        UI["Screen, touch, keyboard"]
        MIC["Hold to talk"]
    end

    CF(["Cloudflare Quick Tunnel"])

    subgraph laptop["Windows laptop (Python agent)"]
        WS["Control server<br/>pairing, sessions, replay check"]
        STT["faster-whisper"]
        ROUTER["Command router<br/>rules and fast paths"]
        LLM["Ollama<br/>local model"]
        TIER{"Safe or<br/>sensitive?"}
        PC["PlatformController<br/>portability seam"]
        WIN["Windows: input, capture,<br/>UI Automation"]
    end

    UI -- "control: JSON" --> CF
    MIC -- "voice: binary WAV" --> CF
    CF -- "screen: binary JPEG,<br/>19-byte header" --> UI
    CF <-- "one WebSocket" --> WS
    WS --> STT --> ROUTER
    WS -- "touch and keys" --> PC
    ROUTER -- "only if no rule matches" --> LLM
    LLM -- "proposes an action" --> TIER
    ROUTER --> TIER
    TIER -- "safe" --> PC
    TIER -. "sensitive: approve on phone" .-> WS
    PC --> WIN
```

Everything travels over one WebSocket. The laptop opens an outbound tunnel to Cloudflare, so
neither device needs a public address, port forwarding or a shared network.

- **Control messages** are JSON: touch, keys, status and approvals.
- **Screen frames** are binary messages: a 19-byte header followed by a JPEG. If the link is
  slow, old frames are dropped instead of queued, so the picture stays current.
- **`PlatformController`** is the only layer that knows about Windows. The rest of the agent
  calls that interface, so another OS means one new file.

More detail: [architecture](docs/ARCHITECTURE.md), [protocol](docs/PROTOCOL.md),
[components](docs/COMPONENTS.md).

## Security model

You are giving a phone control of a computer over the internet, so read this part.

- **Pairing** uses a random secret in the QR code. It works once and expires after 2 minutes.
- **Reconnecting** uses a separate token that changes on every use and disappears when the
  agent stops.
- **Replay protection:** every message carries a sequence number that must increase.
- **Safe and sensitive actions:** sending a message to someone, or the model choosing a file
  to open, needs your approval on the phone. Actions the agent does not recognise count as
  sensitive.
- **Input limits:** key names come from a fixed list, and text is capped at 4096 characters
  per message.
- **The language model is untrusted.** It can only propose actions from a fixed tool list.
  The agent validates them, and the model cannot approve anything.

What it does **not** do:

- **There is no end-to-end encryption.** Traffic is encrypted to and from Cloudflare, but
  Cloudflare could read it.
- **The agent's port is also open on your local network**, without TLS. Pairing is still
  required, but block the port in Windows Firewall on networks you do not trust.
- **A paired phone has full mouse and keyboard control**, with no approval step.

Full details: [docs/SECURITY.md](docs/SECURITY.md). To report a problem:
[SECURITY.md](SECURITY.md).

## Requirements

| | |
|---|---|
| **Laptop** | Windows 10 or 11, 64-bit |
| **Phone** | Android 7.0 or newer |
| **Internet** | On both devices. They do not need to share a network. |
| **[Ollama](https://ollama.com)** | Optional. Needed for commands the rules do not cover. |

Development and benchmarks were done on an i7-1265U with 32 GB of RAM and no GPU.

## Quick start

1. Download `NebulaSetup-1.0.0.exe` and `app-release.apk` from the
   [Releases](https://github.com/harris0102/nebula-remote-agent/releases) page. Check them
   against `SHA256SUMS.txt`.
2. **Laptop:** run the installer and start Nebula. Windows will warn that the publisher is
   unknown, because the build is [not signed](#limitations).
3. **Phone:** open the APK and allow installation from this source.
4. On the laptop, open the **Pairing** tab and wait for the QR code. The first tunnel can take
   a minute.
5. In the phone app, tap **Scan the pairing code**.
6. Hold **Hold to talk** and say "open Notepad".

For multi-step commands, install Ollama and pull the two default models:

```powershell
ollama pull llama3.2:3b
ollama pull qwen3:8b
```

The first voice command also downloads a small Whisper model, so it takes longer.

## Build from source

You need Python 3.12, Flutter 3.44 or newer, and the Android SDK.
[docs/SETUP.md](docs/SETUP.md) has the full guide.

**Agent**

```powershell
cd agent
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[windows,dev]"
playwright install chromium
# put cloudflared.exe and ffmpeg.exe in agent\bin\
python -m remote_agent
```

**Phone**

```powershell
cd phone
flutter pub get
flutter build apk --release
python tool\verify_apk.py
```

**Installer** (needs [Inno Setup 6](https://jrsoftware.org/isinfo.php)): see
[installer/README.md](installer/README.md).

## Configuration

Defaults are in [`agent/config.toml`](agent/config.toml), with a comment on each setting. Do
not edit that file. Put your changes in `config.local.toml`:

| Running from | Location of `config.local.toml` |
|---|---|
| The installer | `%LOCALAPPDATA%\Nebula\` |
| Source | `agent\` |

```toml
[ollama]
model_planner = "llama3.2:3b"   # use a smaller model for multi-step commands

[media]
fps = 10                        # lighter on a slow mobile connection
quality = 50
```

The window's **Settings** tab writes the same file. Restart Nebula to apply changes.

### Personal facts

`nebula_facts.txt` tells Nebula your own names for things: apps, contacts, drives and folders.
It overrides anything Nebula learned by itself. The format is shown in
[docs/personal-setup.example.txt](docs/personal-setup.example.txt).

The real file lives in `%LOCALAPPDATA%\Nebula\`. It is personal, so it is git-ignored and must
never be committed.

## Project layout

```
agent/        Windows agent (Python, asyncio)
  src/remote_agent/
    transport/   WebSocket server, tunnel, screen frames
    security/    pairing, sessions, safe/sensitive tiers
    engine/      command router, fast paths, Ollama loop, memory, workflows
    platform/    PlatformController and its Windows implementation
    messaging/   WhatsApp driver and the approval flow
    desktop/     the desktop window
  scripts/       benchmarks and checks against a real desktop
  tests/
phone/        Android app (Flutter)
shared/       message definitions
installer/    PyInstaller spec, Inno Setup script, build checks
docs/         architecture, protocol, security, setup
```

## Limitations

- **Windows and Android only**, and one phone with one laptop.
- **The address changes when the agent restarts**, so you scan a new QR code. Reconnecting
  while the agent keeps running is one tap.
- **Cloudflare can rate-limit Quick Tunnels.** They are free and come with no uptime
  guarantee.
- **The builds are not signed.** SmartScreen will warn. Smart App Control on Windows 11 may
  block the program entirely, with no way to add an exception.
- **Antivirus HTTPS inspection can break the tunnel**, and some products quarantine
  `cloudflared.exe`. Exclude the install folder.
- **Startup alerts are not push notifications.** They wait until the phone next connects.
- **A VPN's DNS may not resolve new tunnel addresses.** Nebula asks public DNS servers
  directly, but a VPN that blocks those still gets in the way.
- **WhatsApp sending drives the desktop app's interface**, so a WhatsApp update can break it.
- **Voice commands are English** by default.

## Troubleshooting

| Problem | Try this |
|---|---|
| No QR code appears | Wait a minute, then check the **Activity** tab. If Cloudflare is rate-limiting you, switch networks and press **Retry now** on the Status tab. |
| The tunnel never starts | Check that `cloudflared.exe` is not 0 bytes. Antivirus may have emptied it. Exclude the folder and reinstall. |
| The phone cannot find the address | The agent probably restarted. Scan the new QR code. If you use a VPN, disconnect it and try again. |
| The app does not start on Windows 11 | Smart App Control may be blocking it. See [docs/SETUP.md](docs/SETUP.md). |
| Clicks or keys behave as if something is held down | Tap **Refresh** in the phone app. It releases all buttons and modifier keys. |
| Multi-step commands do nothing | Check that Ollama is running and both models are pulled. |
| The Android build fails with "PKIX path validation failed" | Antivirus HTTPS scanning. See [docs/SETUP.md](docs/SETUP.md). |

## Roadmap

Next up: end-to-end encryption between phone and laptop, a button to revoke a paired phone,
and listening on loopback only. The full list is in [docs/ROADMAP.md](docs/ROADMAP.md).

Contributions are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE).

The installer also includes two separate programs under their own licenses:
[cloudflared](https://github.com/cloudflare/cloudflared) (Apache 2.0) and an
[FFmpeg](https://ffmpeg.org) build (GPL v3). WhatsApp, Windows, Android and Cloudflare are
trademarks of their owners. This project is not affiliated with any of them.
