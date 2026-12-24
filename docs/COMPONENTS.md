# COMPONENTS.md — Locked component list

> Every technology this project depends on, with its **version** and **role**. These are
> verified compatible (see `COMPATIBILITY.md`). **Do not change a version without
> re-checking the matrix and updating both files.**

Versions reflect what is current and mutually compatible as of **August 2026**.
Where a range is given, it is the tested-safe range; pin the lower bound in lockfiles.

---

## Agent (Windows laptop — Python)

| Component | Version | Role | Notes |
|---|---|---|---|
| **Python** | 3.12.x | Runtime for the whole agent | 3.12 is the sweet spot: all deps ship wheels; 3.13/3.14 also OK but 3.12 is most battle-tested. Avoid 3.15 (pre-release). |
| **aiortc** | ≥ 1.13, < 2.0 | **Unused.** Left from the original WebRTC design | Nothing imports it. The installer spec still collects it, so removing it means changing `pyproject.toml`, `installer/nebula.spec` and `installer/verify_build.py` together. |
| **websockets** | ≥ 13.0 | The one channel: commands, status, voice and screen frames | asyncio-native. |
| **cloudflared** | latest stable binary | Quick Tunnel rendezvous | **Not a pip package** — bundled as an .exe with the installer; launched as a subprocess. |
| **ollama** (server) | latest | Local LLM runtime | Installed separately by the user; agent talks to its HTTP API on `127.0.0.1:11434`. |
| **ollama** (python client) | ≥ 0.3 | Talks to the Ollama server | Or plain `httpx` — see COMPATIBILITY note. |
| **playwright** | ≥ 1.47 | Browser automation tool | `playwright install chromium` post-install. Async API. |
| **faster-whisper** | ≥ 1.0 | Speech-to-text | CTranslate2 backend; **CPU-capable**, ~4× faster & lighter than openai-whisper. No PyTorch dependency. Called with `language="en"` forced, not auto-detected — see `stt/whisper.py`. |
| **rapidfuzz** | ≥ 3.9 | Fuzzy string matching for app/file name resolution | Pure C++ extension with wheels for every supported platform, no build step. Used by `engine/matching.py` for the scoring half of the confidence rule; the *thresholds* are ours. Chosen over stdlib `difflib` (only one scorer, ~10-50× slower) and over `thefuzz` (a rapidfuzz wrapper with a GPL-adjacent lineage). Phonetic matching is implemented in-tree (`engine/phonetics.py`) rather than adding `jellyfish`/`metaphone` for one ~100-line algorithm. |
| **bettercam** | ≥ 1.0.0 | Windows screen capture (primary) | **Windows-only — only ever imported inside `WindowsController`.** DirectX Desktop Duplication; ~1ms/grab vs. mss's ~150-700ms GDI capture on real hardware (measured). Falls back to mss automatically if it can't initialize (e.g. RDP/secure-desktop sessions) — see `platform/windows.py`. |
| **mss** | ≥ 9.0 | Screen capture (cross-platform fallback) | The documented cross-platform path — what a future `LinuxController` would use, and Windows' automatic fallback if bettercam is unavailable. |
| **pynput** | ≥ 1.7 | Mouse/keyboard injection | Cross-platform → aids portability. |
| **pywinauto** | ≥ 0.6.9 | Windows GUI automation (semantic clicks) | **Windows-only — only ever imported inside `WindowsController`.** |
| **cryptography** | ≥ 43 | **Reserved** for the planned payload encryption (`SECURITY.md §5`) | Not used by the agent today. Also a transitive aiortc dep. |
| **pydantic** | ≥ 2.7 | Message schema validation | Shared with protocol definitions. |
| **aiosqlite** | ≥ 0.20 | Async access to the SQLite store | Pairing records, sessions, logs. |
| **qrcode** | ≥ 7.4 | Render the pairing QR in the agent UI/console | With `pillow` for image output. |
| **PyInstaller** | ≥ 6.10 | Freeze agent to a Windows executable | Feeds the Inno Setup installer. |
| **tkinter** | stdlib (Python 3.12) | The desktop window (`desktop/`) | **Stdlib, so it adds nothing to the freeze and nothing to pin.** Its canvas is retained-mode — the starfield moves ~130 existing items with `coords()` per frame instead of repainting, which is what keeps an animated background off the CPU. See `desktop/app.py` for the full comparison against the alternatives. |
| **pystray** | ≥ 0.19 | Tray icon, so closing the window does not stop the agent | Needs Pillow. The backend (`pystray._win32`) is picked by name at import, so it is a hidden import in the spec. |
| **pillow** | ≥ 10.0 | Tray icon bitmap, and the `.ico` builder | Already required by `qrcode`. |
| **Inno Setup** | 6.7.x | Wraps the frozen output into one installer .exe | **Not a pip package** — a build-time tool. `winget install --id JRSoftware.InnoSetup --source winget`. |

**FFmpeg**: required at runtime by faster-whisper for audio decoding. Bundle the
`ffmpeg.exe` binary with the installer (do not rely on the user having it on PATH).

---

## Phone (Android — Flutter)

| Component | Version | Role | Notes |
|---|---|---|---|
| **Flutter SDK** | 3.44.x (stable) | App framework | Current stable line. |
| **Dart** | bundled with Flutter | Language | Ships with the Flutter SDK. |
| **web_socket_channel** | ≥ 3.0 | The one channel to the agent, including screen frames | Official Dart package. JPEG/WebP frames decode with Flutter's built-in image codecs, so there is no video plugin. |
| **mobile_scanner** | ≥ 5.0 | Scan the pairing QR | Camera-based QR reader. |
| **flutter_tts** | ≥ 4.0 | Speak agent responses | Uses native Android TTS. |
| **record** | ≥ 5.0 | Capture a hold-to-talk recording (16 kHz mono WAV) | Sent whole, as one binary message. |
| **permission_handler** | ≥ 11.0 | Runtime permissions (mic, camera) | |
| **flutter_foreground_task** | ≥ 8.0 | Keeps the connection alive when the screen is off | Android foreground service + its notification. Honest limits are documented in `lib/service/connection_service.dart` — a force-stop or a swipe from Recents still kills it, and no service can survive the agent restarting under a new tunnel hostname. |
| **shared_preferences** | ≥ 2.3 | Remembers computers so a reconnect needs no QR | Stores the address, the pairing secret and the current resume token — **never** the session token. |

**Min Android:** API 24 (Android 7.0) — the effective floor of the current dependency set, confirmed from the merged manifest of a release build.
**Target Android:** current target SDK for Play/sideload compliance.

---

## Infrastructure

| Component | Choice | Cost | Notes |
|---|---|---|---|
| Rendezvous | Cloudflare **Quick Tunnel** (`trycloudflare.com`) | $0 | Accountless, ephemeral URL, NAT-proof. URL carried in pairing QR each session. |
| Persistence | SQLite (file, on the laptop) | $0 | No DB server. |

---

## Deliberately NOT used (and why)

| Rejected | In favor of | Reason |
|---|---|---|
| openai-whisper | faster-whisper | Pulls heavy PyTorch; slower; more VRAM. faster-whisper runs fine CPU-only and won't fight Ollama for the GPU. |
| Whisper language auto-detection | `language="en"` forced | A 1-2s spoken command carries too little evidence for the detector: real-device logs show English detected as hi/te/tr/nl/pl/ur at low confidence and then decoded *as that language*. Forcing it also halved per-utterance latency (`scripts/bench_whisper.py`). Still configurable per-user (`[stt] language`). |
| `difflib` for app/file matching | rapidfuzz + in-tree metaphone | difflib offers one similarity measure; matching speech needs several (word-order-insensitive, punctuation-insensitive, and *phonetic*) because a spoken name can be wrong in several different ways. See `engine/matching.py`. |
| `jellyfish` / `metaphone` packages | `engine/phonetics.py` | One well-specified ~100-line algorithm with no data files — not worth a pinned dependency, and keeping it in-tree lets it be documented alongside the reason it exists. |
| pywin32 for input | pynput | pynput is cross-platform → keeps the portability seam clean. pywin32 stays only for deep Windows GUI work inside WindowsController. |
| ngrok | Cloudflare Quick Tunnel | ngrok free tier is more limited and its URL/session handling is worse for this pattern. |
| Named Cloudflare Tunnel | Quick Tunnel | Named tunnels need a **paid domain**. Breaks the $0 rule. |
| WebRTC for the screen | Compressed frames over the WebSocket | A Quick Tunnel forwards one WebSocket port, not the UDP/TCP ports WebRTC negotiates, and a TURN relay costs money. See `ARCHITECTURE.md §2`. |
| PostgreSQL / MongoDB | SQLite | No server, no ops, single user. |
| React Native | Flutter | Already chosen; better fit for the live-video + touch UI here. |
| PyQt / PySide for the desktop window | tkinter | Qt is the better toolkit in the abstract and the wrong one here. It is ~50MB frozen against tkinter's ~5MB, it is the single most common source of PyInstaller plugin-path breakage (`platforms/qwindows.dll`), and PySide6's LGPL terms are a real question for a distributed binary. Nebula's window is five tabs, a table and a canvas — none of it needs a widget set tkinter lacks. |
| An embedded webview (pywebview / Electron-style UI) | tkinter | It would have made the cosmic UI trivial to write, and it drags a browser engine into a $0, offline-first, locally-installed tool. `pywebview` on Windows also depends on the WebView2 runtime being present, which is one more thing to detect, bundle or fail on. |
| A separate GUI process talking to the agent over IPC | one process, agent on a thread | Two processes means two lifetimes, a second port and a class of "the UI thinks it is connected and it is not" bugs. The window instead owns an asyncio loop on a worker thread and talks to it through one queue (`desktop/bridge.py`), so Tk never blocks the loop and the loop never touches a widget. |
| A code-signing certificate | (unsigned, documented) | It is the correct fix for Smart App Control blocking the installer, and it is an annual fee — the project's rule is $0 recurring. The consequence is documented in `SETUP.md` rather than hidden. |
