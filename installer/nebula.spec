# PyInstaller spec for Nebula's Windows agent.
#
# Build from `agent/`:
#     .venv\Scripts\python.exe -m PyInstaller ..\installer\nebula.spec --noconfirm
#
# **The whole difficulty here is native dependencies.** PyInstaller finds imports by
# walking Python bytecode, which means it reliably misses three things this project is
# full of: compiled extension modules loaded through a package's own loader, data files
# a library reads at runtime, and binaries that are not Python at all. Each block below
# exists because of one of those, and the comment says which — a spec file without that
# is impossible to maintain, because a missing entry produces a crash at RUNTIME in the
# frozen build only, and never in development.
#
# The rule this file follows: `--collect-all` (i.e. `collect_all`) for anything with
# compiled parts or data files, and a hidden import for anything reached by name.

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

SPEC_DIR = Path(SPECPATH).resolve()
PROJECT = SPEC_DIR.parent
AGENT = PROJECT / "agent"

binaries = []
datas = []
hiddenimports = []


def take(package: str) -> None:
    """Collect everything a package needs: submodules, data files and binaries."""
    package_datas, package_binaries, package_hidden = collect_all(package)
    datas.extend(package_datas)
    binaries.extend(package_binaries)
    hiddenimports.extend(package_hidden)


# --- faster-whisper / CTranslate2 ------------------------------------------------
# CTranslate2 is a C++ extension with its own DLLs, and faster-whisper ships tokenizer
# assets it loads by path at runtime. Neither is discoverable from bytecode.
take("faster_whisper")
take("ctranslate2")
take("tokenizers")

# --- aiortc's native stack -------------------------------------------------------
# PyAV wraps FFmpeg's own DLLs; pylibsrtp and cryptography are compiled. cryptography in
# particular loads its Rust backend module by name.
take("av")
take("aiortc")
take("pylibsrtp")
take("cryptography")

# --- comtypes ---------------------------------------------------------------------
# This is the subtle one. comtypes GENERATES Python modules for COM type libraries at
# runtime and imports them by name — the UI Automation wrapper the whole screen-reading
# feature depends on is one of them. Frozen, it must be able to write and import those,
# so the package is collected whole rather than trusted to be discovered.
take("comtypes")

# --- Windows-only extras ----------------------------------------------------------
take("bettercam")
hiddenimports += collect_submodules("pywinauto")
hiddenimports += ["win32com", "win32com.shell", "pythoncom", "pywintypes"]

# --- Playwright -------------------------------------------------------------------
# The package's driver directory is data, not code. The BROWSER itself is deliberately
# NOT bundled (~150MB) — `setup.iss` runs `playwright install chromium` after install,
# which also keeps the browser patchable independently of Nebula.
datas += collect_data_files("playwright")
hiddenimports += collect_submodules("playwright")

# --- the rest ---------------------------------------------------------------------
hiddenimports += [
    "ollama",
    "aiosqlite",
    "qrcode",
    "PIL",
    "PIL._tkinter_finder",  # Pillow<->Tk bridge, imported by name at runtime
    "pystray",
    "pystray._win32",  # the backend is selected by name at import time
    "rapidfuzz",
    "mss",
    "mss.windows",
    "pynput",
    "pynput.keyboard._win32",
    "pynput.mouse._win32",
    "tkinter",
    "tkinter.ttk",
    "tkinter.font",
    "tkinter.messagebox",
]

# --- our own data ------------------------------------------------------------------
# config.toml ships INSIDE the bundle as the base template, and the agent reads it from
# there (`paths.bundled_file`). The user's own settings go to `config.local.toml` in
# %LOCALAPPDATA%\Nebula, which is writable even for an administrator install into
# Program Files and, more importantly, survives an upgrade replacing the bundle.
datas += [
    (str(AGENT / "config.toml"), "."),
]
for binary_name in ("cloudflared.exe", "ffmpeg.exe"):
    candidate = AGENT / "bin" / binary_name
    if candidate.exists():
        binaries.append((str(candidate), "bin"))
    else:
        print(f"[nebula.spec] WARNING: {candidate} is missing — the installer will not "
              f"be able to bundle it, and the agent needs it at runtime.")


a = Analysis(
    # NOT remote_agent/__main__.py directly. PyInstaller runs the entry script as a
    # top-level `__main__` with no package, which breaks every relative import in it —
    # see the comment in nebula_launcher.py. The launcher imports the package by its
    # absolute name so those resolve.
    [str(SPEC_DIR / "nebula_launcher.py")],
    pathex=[str(AGENT / "src"), str(PROJECT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    # Trimmed because they are large and genuinely unused. Not a guess: each was checked
    # against the import graph, and the frozen build is smoke-tested end to end
    # (`installer/verify_build.py`), which is what would catch a wrong entry here.
    excludes=["matplotlib", "scipy", "pandas", "notebook", "IPython", "pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Nebula",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # UPX-packed binaries are a favourite antivirus false positive, and this
                # project has already lost a day to an antivirus eating cloudflared.exe.
    console=False,  # windowed: the desktop UI is the product, not a console
    icon=str(PROJECT / "installer" / "nebula.ico") if (
        PROJECT / "installer" / "nebula.ico"
    ).exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Nebula",
)
