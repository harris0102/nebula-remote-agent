# Contributing

Thanks for helping. For anything bigger than a small fix, open an issue first so we can agree
on the approach.

## Setup

[docs/SETUP.md](docs/SETUP.md) covers the full environment. The short version:

```powershell
cd agent
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[windows,dev]"

cd ..\phone
flutter pub get
```

## Tests

| What | Command | Run from |
|---|---|---|
| Agent tests, same set as CI | `pytest -m "not needs_desktop and not needs_model and not needs_ollama"` | `agent\` |
| All agent tests | `pytest` | `agent\` |
| Phone checks | `flutter analyze`, then `flutter test` | `phone\` |
| Frozen agent build | `python installer\verify_build.py` | repository root |
| Release APK | `python phone\tool\verify_apk.py` | repository root |

The markers are assigned in `agent/tests/conftest.py`:

- `needs_desktop`: uses the real screen, input devices or installed apps
- `needs_model`: downloads and runs a Whisper model
- `needs_ollama`: talks to a running Ollama server (skipped if there is none)

The scripts in `agent/scripts/live_*.py` act on your real desktop. Read one before you run it.

## Rules

1. **Keep the platform seam.** Only `agent/src/remote_agent/platform/windows.py` may import
   Windows-only modules. Everything else calls `PlatformController`. A test enforces this.
2. **Do not relax assertions.** If a test fails, fix the code. If the test itself is wrong,
   explain why in the pull request.
3. **Do not bypass the security checks.** Every action goes through the authenticated channel
   and the safe/sensitive check in `security/tiers.py`. See
   [docs/SECURITY.md](docs/SECURITY.md).
4. **Do not block the event loop.** Run slow or CPU-heavy work in an executor.
5. **Keep both sides of the protocol in step.** A message change touches
   `shared/protocol/messages.py`, `phone/lib/protocol/messages.dart` and
   [docs/PROTOCOL.md](docs/PROTOCOL.md).
6. **Add a test with each feature or fix.**
7. **Rebuild before testing a packaged build.** The installer and APK contain a copy of the
   source. The two verify scripts catch stale builds.

## Never commit personal data

No pairing codes, tunnel addresses, real contacts, phone numbers, user names in paths, or
screenshots with private content. Use placeholders such as `Test Contact`, `<user>` and
`test@example.com`. `nebula_facts.txt`, `config.local.toml`, databases, logs and build output
are git-ignored. Please keep them that way.
