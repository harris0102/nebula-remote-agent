# CLAUDE.md — Agent (Windows laptop, Python)

> Rules specific to the agent. Inherits everything in the root `../CLAUDE.md`.

## Golden rules

1. **Async everywhere.** The process is one asyncio loop (websockets + ollama).
   Never block it. Wrap sync/CPU-bound work (`mss`, `pynput`, `pywinauto`,
   `faster-whisper`) in `loop.run_in_executor(...)` or a process pool.

2. **Portability boundary.** Only `platform/windows.py` may import `pywinauto`, `win32*`,
   or other Windows-only modules. Everything else calls `PlatformController`. If you find
   yourself importing a Windows API elsewhere, stop — route it through the controller.

3. **Pinned deps only.** Use versions from `../docs/COMPONENTS.md`. No silent upgrades.
   aiortc is pure-Python (≥1.12) so **no C compiler is needed** — if a build wants MSVC,
   something is wrong (likely a bad version).

4. **Security gate is real from P1.** Every inbound actionable message passes
   `security/` (token + seq + tier). The Ollama model only *suggests*; the agent decides
   and gates. See `../docs/SECURITY.md`.

5. **Validate protocol with pydantic.** Messages conform to `../docs/PROTOCOL.md`. Bad
   messages get an `error` reply, never a crash.

## Layout

```
src/remote_agent/
  platform/  base.py (contract) · windows.py (only Windows-specific file)
  transport/ tunnel.py (cloudflared) · control.py (websocket + envelope + frame pump)
  media/     screen.py (capture → downscale → JPEG/WebP; no WebRTC)
  engine/    utterance · wake_word · intent · commands (the router) · matching ·
             app/file/element resolvers · screen_context · memory · tags ·
             workflows · triggers · fast_path · loop · ollama_client
  tools/     browser.py (Playwright) · filesystem.py · apps.py · screen.py
  messaging/ base.py (contract) · whatsapp.py (the only file that clicks) ·
             registry.py · flow.py (order of operations + the confirmation gate)
  security/  pairing.py · sessions.py · tiers.py
  stt/       whisper.py (faster-whisper, in executor)
  store/     db.py (aiosqlite: pairings, sessions, log, tags, memory,
             workflows, triggers, notifications)
  __main__.py entrypoint: fire startup trigger → start tunnel → show QR → serve
              (also --install-startup / --uninstall-startup / --startup-status)
```

## Two rules the newer subsystems add

6. **A saved sequence is not a permission.** `engine/workflows.py` stores the user's
   UTTERANCES and re-runs them through `engine/commands.py`, so a sensitive step inside a
   workflow hits the same `agent.confirm` gate it would have hit spoken aloud. Never
   "optimize" this into stored resolved actions.

7. **Nothing leaves this machine without an approved confirmation.** `messaging/flow.py`
   reads `security/tiers.py`'s classification and refuses outright when it has no way to
   ask. If you add a second messaging app, implement `messaging/base.py` and nothing
   else — every safety property lives in `flow.py`, above the driver.

## Packaging

8. **Any change under `src/` invalidates the frozen exe.** `installer/nebula.spec` bakes
   a copy of the source into `dist/Nebula`, so the packaged app keeps running the old code
   until it is rebuilt — with no error and no warning, because every import still works.
   After changing agent source, rebuild and re-verify:

   ```powershell
   agent\.venv\Scripts\python.exe -m PyInstaller installer\nebula.spec --noconfirm `
       --distpath agent\dist --workpath agent\build\pyinstaller
   agent\.venv\Scripts\python.exe installer\verify_build.py
   ```

   `verify_build.py` asserts BEHAVIOUR as well as imports (the desktop controls exist, the
   Pairing tab shows a copyable address, `input.key` is not stubbed out, every canonical
   key name resolves on the FROZEN pynput, the rate-limit text is current, a crash reports
   its real cause), so a stale binary fails there rather than in front of a user. Close any running `Nebula.exe` first — it holds
   `dist\Nebula\_internal` open and the rebuild fails with "Device or resource busy".

9. **The phone has the same rule, and its own checker.** `phone/tool/verify_apk.py` reads
   the BUILT APK and asserts the controls are in it. Use it after every
   `flutter build apk --release`, for the same reason: a feature can be correct in source,
   green in tests, and absent from the artifact that gets installed.

10. **Things only a real desktop can answer.** `scripts/live_key_check.py` presses the
    Windows key and Alt+Tab and asks the OS what happened. `PlatformController.key`
    resolves a name by attribute lookup on `pynput.keyboard.Key`, so a wrong name is not a
    caught error — it is a `ValueError` inside an executor at the moment the user taps the
    button. That is how "escape" (pynput calls it `esc`) shipped.

    `scripts/live_text_check.py` is the same idea for characters, the absolute pointer and
    `input.reset`: it runs a real `ControlServer`, connects a real WebSocket, and types the
    whole printable set at a window, reading back what arrived. Two things it learned the
    hard way and encodes: **it owns its receiver** (a plain Tk `Entry`, read directly)
    because Windows 11's Notepad applies autocorrect to what is typed into it and
    corrupted 3/3 runs where Chrome and a plain control corrupted 0/3; and it never
    clears-and-reads between characters, because that measures the script's own Tk
    round-trip and produces convincing "this character does not arrive" reports that name
    a different character every run.

## Don'ts

- Don't call `faster_whisper` or `mss` directly in an async coroutine — executor only.
- Don't hardcode the laptop resolution; inputs arrive as normalized 0..1 coords.
- Don't add WebRTC: the tunnel carries one WebSocket, nothing else (`../docs/ARCHITECTURE.md §2`).
- Don't log secrets/tokens/keys.
- Don't add an OS-specific dependency to `pyproject.toml` without gating it (`; sys_platform == "win32"`).
