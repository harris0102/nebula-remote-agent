# installer/ — Windows packaging

Produces `dist/NebulaSetup-<version>.exe`: the frozen agent, the two bundled binaries and
the Start-menu entries, in one file.

## Pipeline

Run all three, in order, from the repo root:

```powershell
agent\.venv\Scripts\python.exe -m PyInstaller installer\nebula.spec --noconfirm `
    --distpath agent\dist --workpath agent\build\pyinstaller
agent\.venv\Scripts\python.exe installer\verify_build.py
& "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" installer\setup.iss
```

**Re-freeze after every source change**, including ones that touch nothing in this
directory. The exe embeds a copy of `src/`, so editing the agent and not rebuilding gives
you a binary that runs the old code — silently, with every import check still passing.
"The packaging config didn't change" is not a reason to skip the rebuild; the packaging
config is not what got stale.

**Step 2 is not optional.** PyInstaller finds imports by walking bytecode, so it misses
compiled extensions loaded by a package's own loader, data files read by path, and
binaries that are not Python at all — and each of those fails at *runtime, in the frozen
build only*. A build that "succeeded" can still be an exe that cannot load CTranslate2.
`verify_build.py` imports each one inside the real exe and reports what happened.

## Files

| File | What it is |
|---|---|
| `nebula.spec` | PyInstaller spec. `take()` = `collect_all` for anything with compiled parts or data files. |
| `nebula_launcher.py` | The frozen entry point. **Not** `remote_agent/__main__.py` — see below. |
| `verify_build.py` | Smoke-tests the frozen exe: 13 checks, imports run inside the binary. |
| `setup.iss` | Inno Setup script. Per-user install, optional autostart, Ollama check. |
| `make_icon.py` | Builds `nebula.ico` from the phone's launcher mark, so both platforms share one drawing. |

`agent/bin/cloudflared.exe` and `agent/bin/ffmpeg.exe` must exist before building; they
are git-ignored and the spec prints a warning rather than silently shipping without them.

## Three things that will bite you

**The entry point cannot be `remote_agent/__main__.py`.** PyInstaller executes the entry
script as a top-level `__main__` with no package, so every relative import in it raises
`attempted relative import with no known parent package` — at startup, before anything
runs. The build succeeds; the exe simply does not start. In `verify_build.py` this looked
exactly like eleven separate missing native dependencies. `nebula_launcher.py` exists
solely to import the package by its absolute name.

**PyInstaller 6 puts collected files under `_internal/`, not beside the exe.** So
`config.toml` is at `_internal/config.toml` and the binaries at `_internal/bin/`. An
earlier `verify_build.py` looked at the top level and reported three present files as
missing.

**Nothing may be read relative to the working directory.** A Start-menu shortcut, the
autostart Run entry and a double-clicked icon each launch the exe with a different
working directory, and none is the install folder. `remote_agent/paths.py` is the single
place that answers "where is this file", and it splits two questions the source tree
conflates:

- `bundle_dir()` — read-only payload inside the exe (`sys._MEIPASS`): the `config.toml`
  template and `bin/`. Replaced wholesale on upgrade.
- `data_dir()` — `%LOCALAPPDATA%\Nebula`: the store, `nebula_facts.txt` and
  `config.local.toml`. Writable even for an administrator install into Program Files, and
  it survives upgrades, so a user keeps their settings and gets the new template.

From source both collapse to the working directory, so development is unchanged.

## Smart App Control

Windows 11 enables Smart App Control on clean installs and it refuses to run unsigned
executables with no cloud reputation — which every build of `Nebula.exe` is. It presents
as `[WinError 4551] An Application Control policy has blocked this file`, or as nothing
happening at all. There is no exclusion list by design. The only fixes are a code-signing
certificate from a CA (an annual cost) or turning Smart App Control off, **which Windows
cannot undo without resetting the PC**. See `docs/SETUP.md`.

This does not affect running from source, and it does not affect building — only
launching the frozen exe on a machine where SAC is enforcing.

## Phone side

```powershell
cd phone; flutter build apk --release
```

ProGuard/R8 keep rules are in `android/app/proguard-rules.pro` and minification is on, so
the release build genuinely differs from debug — test the release APK, not just debug.
`minSdk` is **24** (declared and merged; see `phone/CLAUDE.md`). No Play Store needed.

## Ollama

Installed separately by the user — it is its own installer plus a multi-gigabyte model
download. `setup.iss` checks for it at the end of installation and offers the download
page if it is missing, rather than letting the first complicated command fail
mysteriously.
