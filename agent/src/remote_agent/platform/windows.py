"""WindowsController — the ONLY file allowed to import Windows-specific modules.

Implements PlatformController for Windows. Cross-platform bits (pynput) live here as
concrete choices; Windows-only bits (pywinauto / UI Automation, DirectX Desktop
Duplication via bettercam) are isolated here so the rest of the codebase stays
OS-agnostic — nothing above this file knows or cares which capture backend is in use.

NOTE: methods are sync and may block — callers invoke them via loop.run_in_executor.

Screen understanding: `get_screen_elements` is how the agent stops clicking coordinates
it cannot see the meaning of. It asks Windows UI Automation what is actually on the
foreground window — every control's name, kind, rectangle, enabled/visible state and
whether it can be activated — and returns that as OS-agnostic `ScreenElement` values.
The performance decision that makes it usable in a voice loop is a single
`IUIAutomationCacheRequest`: without one, each property of each element is its own
cross-process COM call, measured here at ~3.1s for one browser window (1.23s to walk 429
elements, 1.91s to read their properties); with one bulk cached fetch the same window is
~0.12s. All of that, plus the per-thread MTA COM setup an executor pool requires, is
below in the "Screen understanding" block and appears nowhere else in the codebase.

Screen capture: bettercam (DirectX Desktop Duplication) is the primary backend — mss's
GDI-based capture measured ~150-700ms/frame on real hardware (see the frame-transport
build report), largely BitBlt/driver overhead; DXGI duplication is ~1ms in the common
case. mss stays a hard fallback: bettercam requires a modern GPU driver with Desktop
Duplication support (fails over RDP/some virtualized/secure-desktop states), so if it
can't initialize at all, `__init__` falls back to mss automatically and logs it — the
`capture()` contract (`Frame`, never `None`) is identical either way, and everything
above this class is unaffected (docs/COMPATIBILITY.md §1/§2).

App launching (`launch_app`): real-device testing found the original Phase-0 stub — a
bare `subprocess.Popen(["cmd", "/c", "start", "", name])` — fires-and-forgets through
`cmd`'s own `start`, which (a) never reports whether the target actually resolved (a
nonexistent target just pops WINDOWS' OWN "cannot find X" dialog, invisible to us, while
`Popen` itself still "succeeds"), and (b) only ever works for a literal executable name,
never a phrase like "file explorer" or "my downloads folder". `launch_app` now resolves
in order — the same order this module's tests exercise — before ever touching the shell:
  1. a curated alias map for common shell views (file explorer, my pc, settings,
     control panel, task manager, notepad, calculator, cmd, ...) that don't correspond
     to a literal .exe name on PATH;
  2. a catalog of actually-installed applications, fuzzy-matched so "chrome" finds
     "Google Chrome", built from THREE live Windows sources (see `_build_app_catalog`):
     the "App Paths" registry key, Start Menu `.lnk` shortcuts, and the
     `shell:AppsFolder` shell namespace;
  3. only then, the raw string as a literal ShellExecute target (covers a full path or
     a bare exe name already on PATH).

`shell:AppsFolder` is the fix for a real reported failure: `launch failed for
file='whatsapp'` against a 172-entry catalog. Microsoft Store / UWP / packaged apps have
**no App Paths registry entry and no classic Start Menu `.lnk`** — the two sources the
catalog originally had — so they were invisible to it no matter how many entries it
held. They live only in the `shell:AppsFolder` virtual folder, where each item's `Path`
is its **AppUserModelID** (e.g. `5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App`), not a
filesystem path. Such an app is launched by handing that AUMID to the same
`ShellExecuteEx` primitive everything else goes through, prefixed with the shell apps
namespace — verified on this machine to report honest success/failure (a bogus AUMID
raises "cannot find the file specified" rather than launching or popping a dialog).

Every one of those goes through `_shell_execute`, which uses `ShellExecuteEx` with
`SEE_MASK_FLAG_NO_UI` — the one flag that actually suppresses Windows' own "cannot find"
error dialog — and reports real success/failure via the call's own return, never a
blind "the subprocess launched fine" guess. If nothing resolves, `launch_app` returns
False cleanly; nothing here ever lets a Windows shell dialog reach the user's screen.

Folders are NOT apps: "open my downloads folder" has no application to launch at all —
see `resolve_known_folder`, which resolves the standard user folders via the real
Windows `SHGetKnownFolderPath` API (never a hardcoded `C:\\Users\\<user>\\...` guess,
which is provably wrong the moment OneDrive redirects Documents/Desktop/Pictures, as it
does on this very machine). Callers (fast_path.py, tools/filesystem.py) try this before
ever treating a folder-ish phrase as an app name.
"""

from __future__ import annotations

import ctypes
import difflib
import logging
import os
import re
import threading
import time
import winreg
from ctypes import POINTER, c_float, c_int, c_void_p, cast, wintypes
from pathlib import Path

import comtypes
import mss  # cross-platform screen capture — hard fallback, see module docstring
import pywintypes
from comtypes import COMMETHOD, GUID, HRESULT
from pynput import keyboard as _kb
from pynput import mouse as _mouse
from win32comext.shell import shell as _shell
from win32comext.shell import shellcon as _shellcon

from .base import (
    AppEntry,
    CursorInfo,
    DriveInfo,
    Frame,
    PlatformController,
    ScreenElement,
    ScreenInfo,
)

# pywinauto is Windows-only and imported lazily inside methods that need it, so that
# importing this module on a non-Windows dev box (to read/edit) doesn't hard-fail.
# bettercam is imported lazily inside __init__ for the same reason, and so a bettercam
# install/init failure can be caught and turned into the mss fallback rather than an
# import-time hard failure.

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# App/shell-view launching — see the module docstring's "App launching" section.
# ---------------------------------------------------------------------------

# Curated phrase -> (ShellExecute file, params). These are shell views / virtual
# namespace items and well-known launchers that either have no discoverable .exe name
# at all (My PC, Recycle Bin — CLSID shell namespace items) or are commonly spoken in a
# form that wouldn't survive fuzzy-matching against the installed-app catalog reliably
# (e.g. "settings" -> the ms-settings: URI, not an app on disk). Tried BEFORE the
# installed-app catalog — see `WindowsController.launch_app`.
# NOTE: the shell NAMESPACE views that used to live here ("this pc", "recycle bin",
# "settings") have moved to `_SHELL_LOCATIONS` above, which `engine/shell_targets.py`
# reaches deterministically and BEFORE any fuzzy matching. What remains is the set of
# things that really are launchable programs, every one with an empty parameter string —
# which is what lets `resolve_app_alias` hand a single target back across the boundary.
_APP_ALIASES: dict[str, tuple[str, str]] = {
    "file explorer": ("explorer.exe", ""),
    "explorer": ("explorer.exe", ""),
    "windows explorer": ("explorer.exe", ""),
    "files": ("explorer.exe", ""),
    "control panel": ("control.exe", ""),
    "task manager": ("taskmgr.exe", ""),
    "notepad": ("notepad.exe", ""),
    "calculator": ("calc.exe", ""),
    "calc": ("calc.exe", ""),
    "command prompt": ("cmd.exe", ""),
    "cmd": ("cmd.exe", ""),
    "command line": ("cmd.exe", ""),
    "powershell": ("powershell.exe", ""),
}

# ---------------------------------------------------------------------------
# System locations — what each of engine/shell_targets.py's stable ids MEANS here.
#
# These are not applications and must never be resolved as if they were. "this pc" fuzzy-
# matched against the installed-app catalog produced an ambiguous question; "local disk f"
# produced **Local Security Policy** at 85.5. Both are exactly answerable, so they get an
# exact table, keyed on ids that carry no Windows vocabulary across the boundary.
#
# The ms-settings: URIs are Microsoft's documented deep links. An unrecognized one opens
# the Settings root rather than failing, which is the right degradation for a Windows
# build that renamed a page.
# ---------------------------------------------------------------------------
_SHELL_LOCATIONS: dict[str, tuple[str, str]] = {
    "this_pc": ("explorer.exe", "shell:MyComputerFolder"),
    "recycle_bin": ("explorer.exe", "shell:RecycleBinFolder"),
    "network": ("explorer.exe", "shell:NetworkPlacesFolder"),
    "control_panel": ("control.exe", ""),
    "task_manager": ("taskmgr.exe", ""),
    "device_manager": ("devmgmt.msc", ""),
    "disk_management": ("diskmgmt.msc", ""),
    "services": ("services.msc", ""),
    "event_viewer": ("eventvwr.msc", ""),
    "registry_editor": ("regedit.exe", ""),
    "system_info": ("msinfo32.exe", ""),
    "settings": ("ms-settings:", ""),
    "settings_display": ("ms-settings:display", ""),
    "settings_sound": ("ms-settings:sound", ""),
    "settings_bluetooth": ("ms-settings:bluetooth", ""),
    "settings_network": ("ms-settings:network", ""),
    "settings_wifi": ("ms-settings:network-wifi", ""),
    "settings_update": ("ms-settings:windowsupdate", ""),
    "settings_apps": ("ms-settings:appsfeatures", ""),
    "settings_power": ("ms-settings:powersleep", ""),
    "settings_storage": ("ms-settings:storagesense", ""),
    "settings_privacy": ("ms-settings:privacy", ""),
    "settings_personalization": ("ms-settings:personalization", ""),
    "settings_printers": ("ms-settings:printers", ""),
    "settings_about": ("ms-settings:about", ""),
}

# GetDriveTypeW's return values, as the coarse kinds DriveInfo exposes.
_DRIVE_TYPES: dict[int, str] = {
    2: "removable", 3: "fixed", 4: "network", 5: "optical", 6: "ram",
}
_VOLUME_NAME_BUFFER = 261  # MAX_PATH + 1, per GetVolumeInformationW's contract

# Leading/trailing filler a spoken app phrase commonly carries that a literal app name
# never does — stripped before both the alias-map lookup and the installed-app fuzzy
# match, so "open the explorer" and "open my calculator app" resolve the same as
# "explorer"/"calculator" instead of missing a match on filler words alone.
_APP_PHRASE_PREFIXES = ("the ", "my ", "a ", "an ")
_APP_PHRASE_SUFFIXES = (" app", " application", " program")

_FUZZY_APP_THRESHOLD = 0.72

# Prefix that turns a bare AppUserModelID into something ShellExecuteEx can open. Store/
# UWP apps have no filesystem path at all — this shell namespace is the only way to
# activate one (see the module docstring's shell:AppsFolder paragraph).
_APPS_FOLDER_PREFIX = "shell:AppsFolder" + chr(92)


# Names that are never what a person means by voice: updaters, uninstallers, crash
# handlers and setup stubs. They are in the shell's own lists, and every one of them is a
# near-duplicate of a real app's name ("ms-teamsupdate" for Teams), so they contribute
# nothing but false competition to the confidence rule. Matched as whole words/suffixes
# rather than substrings so a legitimate app isn't caught by coincidence.
_HELPER_NAME_RE = re.compile(
    r"(?:^|[\s\-_.])(?:update[r]?|uninstall(?:er)?|setup|installer|repair|"
    r"crash\s*handler|crashpad|helper|elevation\s*service|readme|"
    r"release\s*notes|documentation|user\s*help|command\s*prompt)"
    r"(?:$|[\s\-_.\d])"
    # ...and the run-together forms installers like to use, where the suffix is glued
    # straight onto the product name: "ms-teamsupdate", "SpotifyUpdater".
    r"|\w{3,}(?:update[r]?|uninstall(?:er)?|crashhandler)$",
    re.IGNORECASE,
)


def _is_helper_name(name: str) -> bool:
    return bool(_HELPER_NAME_RE.search(name.strip()))


def _exec_key(name: str) -> str:
    """Comparison form for pairing a shell app name with an executable name: lowercase,
    alphanumerics only, with the vendor prefixes that only ONE of the two sources uses
    removed ("Microsoft Edge" vs "msedge", "Microsoft Teams" vs "ms-teams")."""
    key = "".join(ch for ch in name.lower() if ch.isalnum())
    for vendor in ("microsoft", "google", "ms"):
        if key.startswith(vendor) and len(key) > len(vendor) + 2:
            key = key[len(vendor):]
            break
    return key



def _normalize_app_phrase(name: str) -> str:
    text = name.strip().lower()
    for prefix in _APP_PHRASE_PREFIXES:
        text = text.removeprefix(prefix)
    for suffix in _APP_PHRASE_SUFFIXES:
        text = text.removesuffix(suffix)
    return text.strip()


def _fuzzy_find(name: str, catalog: dict[str, str]) -> str | None:
    """Matches `name` against `catalog`'s keys: exact, then substring containment
    (either direction — "chrome" finds "google chrome", and vice versa), then a
    difflib ratio for near-miss typos. Returns the catalog VALUE (a launch target), or
    None if nothing crosses the fuzzy threshold — never a guess passed on regardless."""
    if not name:
        return None
    if name in catalog:
        return catalog[name]

    substring_matches = [
        (key, value) for key, value in catalog.items() if name in key or key in name
    ]
    if substring_matches:
        # Prefer the closest-length match — "chrome" among {"chrome", "chrome canary"}
        # should pick the shorter/exact one, not an unrelated longer superset.
        substring_matches.sort(key=lambda kv: abs(len(kv[0]) - len(name)))
        return substring_matches[0][1]

    best_key, best_ratio = None, 0.0
    for key in catalog:
        ratio = difflib.SequenceMatcher(None, name, key).ratio()
        if ratio > best_ratio:
            best_key, best_ratio = key, ratio
    if best_key is not None and best_ratio >= _FUZZY_APP_THRESHOLD:
        return catalog[best_key]
    return None


# ---------------------------------------------------------------------------
# Screen understanding via Windows UI Automation — see the module docstring's
# "Screen understanding" section. Every UIA call in this project lives below.
# ---------------------------------------------------------------------------

# CLSID_CUIAutomation — the published, stable COM class id for the UIA client.
_CUIAUTOMATION_CLSID = "{ff48dba4-60ef-4201-aa87-54103eef594e}"

# A hard safety cap on ONE enumeration. Not the filtering cap (that is
# engine/screen_context.py's job, and it is ~20) — this exists so a pathological tree (a
# spreadsheet reporting 50,000 cells, a chat log with a decade of history) cannot turn a
# 120ms call into a multi-second one.
_UIA_MAX_ELEMENTS = 400

# TreeScope_Subtree — the window element plus every descendant, fetched in ONE call.
_TREE_SCOPE_SUBTREE = 7
_TREE_SCOPE_DESCENDANTS = 4

# Control types that can be acted on, by KIND rather than by pattern. Patterns are the
# primary signal (see `_uia_is_interactive`) but they under-report: plenty of real
# buttons in Electron/Chromium UIs expose no InvokePattern at all while being perfectly
# clickable, and a list item in a virtualized list exposes SelectionItem only
# intermittently. The control type is the OS's own statement of what the thing IS, and
# it does not flicker.
_UIA_INTERACTIVE_TYPES = frozenset({
    "button", "check box", "combo box", "edit", "hyperlink", "list item", "menu item",
    "radio button", "split button", "tab item", "tree item", "slider", "spinner",
    "data item", "app bar button", "header item",
})

_UIA_THREAD_STATE = threading.local()


def _uia_context():
    """The per-THREAD UI Automation client, created on first use.

    Per-thread and not a module singleton on purpose. `PlatformController` methods are
    invoked via `loop.run_in_executor(None, ...)` (agent/CLAUDE.md), which hands them to
    whichever worker thread in the default pool happens to be free — so no single thread
    "owns" COM here. Each worker initializes its own apartment and creates its own
    `IUIAutomation`; that costs ~0.5s once per thread and nothing afterwards, and a raw
    interface pointer is not safe to share across apartments anyway.

    MTA (`COINIT_MULTITHREADED`) specifically: UI Automation is built for it, and an STA
    thread with no message pump — exactly what an executor worker is — can deadlock on
    cross-process UIA calls.
    """
    existing = getattr(_UIA_THREAD_STATE, "context", None)
    if existing is not None:
        return existing

    import comtypes.client

    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    except OSError:
        # Already initialized on this thread (S_FALSE / RPC_E_CHANGED_MODE). Carry on
        # and let the actual calls fail loudly if the apartment turns out unusable —
        # re-initializing is not something to do behind the caller's back.
        pass

    module = comtypes.client.GetModule("UIAutomationCore.dll")
    client = comtypes.client.CreateObject(
        _CUIAUTOMATION_CLSID, interface=module.IUIAutomation
    )
    context = (client, module)
    _UIA_THREAD_STATE.context = context
    return context


def _split_camel(text: str) -> str:
    """"MenuItem" -> "menu item"; "TitleBar" -> "title bar"."""
    return re.sub(r"(?<!^)(?=[A-Z])", " ", text).lower()


def _uia_control_type_names(module) -> dict[int, str]:
    """{control type id: human name}, built by INTROSPECTING the generated UIA module
    rather than hardcoding a table: every constant there is named
    `UIA_<Something>ControlTypeId`, so `UIA_MenuItemControlTypeId` becomes "menu item".
    A hardcoded table would silently mislabel any control type a later Windows release
    adds; this picks it up for free."""
    cached = getattr(_UIA_THREAD_STATE, "control_types", None)
    if cached is not None:
        return cached
    names: dict[int, str] = {}
    for attr in dir(module):
        match = re.fullmatch(r"UIA_(\w+?)ControlTypeId", attr)
        if not match:
            continue
        value = getattr(module, attr)
        if isinstance(value, int):
            names[value] = _split_camel(match.group(1))
    _UIA_THREAD_STATE.control_types = names
    return names


def _uia_text(value) -> str:
    """UIA string properties arrive as `None` for "not set" and occasionally as a
    non-string variant. Normalize to a whitespace-collapsed `str`, always."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return " ".join(value.split())


class _UiaProps:
    """The property ids read for every element, resolved once per thread.

    All of them go into a single `IUIAutomationCacheRequest`, which is the whole
    performance story of this feature. Without it every property of every element is its
    own cross-process COM call — measured on this machine against one Edge window: 1.23s
    to walk 429 elements plus 1.91s to read their properties, ~3.1s total. With one
    cached bulk fetch the same window enumerates in ~0.12s and reading the cached values
    afterwards costs ~0.003s, because the properties already came back inside the single
    `FindAllBuildCache` round trip.
    """

    def __init__(self, module) -> None:
        self.name = module.UIA_NamePropertyId
        self.control_type = module.UIA_ControlTypePropertyId
        self.rect = module.UIA_BoundingRectanglePropertyId
        self.enabled = module.UIA_IsEnabledPropertyId
        self.offscreen = module.UIA_IsOffscreenPropertyId
        self.automation_id = module.UIA_AutomationIdPropertyId
        self.focusable = module.UIA_IsKeyboardFocusablePropertyId
        self.invoke = module.UIA_IsInvokePatternAvailablePropertyId
        self.toggle = module.UIA_IsTogglePatternAvailablePropertyId
        self.selection_item = module.UIA_IsSelectionItemPatternAvailablePropertyId
        self.expand = module.UIA_IsExpandCollapsePatternAvailablePropertyId
        self.value_available = module.UIA_IsValuePatternAvailablePropertyId
        self.value = module.UIA_ValueValuePropertyId
        self.runtime_id = module.UIA_RuntimeIdPropertyId

    def all(self) -> tuple[int, ...]:
        return (
            self.name, self.control_type, self.rect, self.enabled, self.offscreen,
            self.automation_id, self.focusable, self.invoke, self.toggle,
            self.selection_item, self.expand, self.value_available, self.value,
            self.runtime_id,
        )


def _uia_props(module) -> _UiaProps:
    cached = getattr(_UIA_THREAD_STATE, "props", None)
    if cached is None:
        cached = _UiaProps(module)
        _UIA_THREAD_STATE.props = cached
    return cached


def _uia_control_type_ids(module) -> dict[str, int]:
    """The inverse of `_uia_control_type_names`: normalized lowercase name -> UIA id.

    Built from the same source so the two can't drift — a caller above the boundary says
    `control_types=("edit", "list item")` in the vocabulary `ScreenElement.control_type`
    already speaks, and this is what turns that back into the ids UIA conditions need.
    """
    return {name: type_id for type_id, name in _uia_control_type_names(module).items()}


# UIA can match a name property by case-insensitive SUBSTRING, but only through
# CreatePropertyConditionEx with these flags — the plain CreatePropertyCondition is
# exact-match only. Verified available and working against WhatsApp's WebView2 tree on
# this machine (0.07s to find the search box by "Search or start"). Looked up lazily
# because the constants live on the generated comtypes module, not in this file.
def _match_substring_flags(module) -> int:
    return int(
        module.PropertyConditionFlags_MatchSubstring | module.PropertyConditionFlags_IgnoreCase
    )


def _uia_is_interactive(get_prop, props: _UiaProps, control_type: str) -> bool:
    """Whether this element can actually be acted on.

    Pattern availability OR control type — either is sufficient, because each alone has
    a real false-negative rate (see `_UIA_INTERACTIVE_TYPES`). Keyboard-focusability is
    included as a third signal: anything the user can Tab to is something they can act
    on, whatever it calls itself.
    """
    if control_type in _UIA_INTERACTIVE_TYPES:
        return True
    for prop in (props.invoke, props.toggle, props.selection_item, props.expand):
        if bool(get_prop(prop)):
            return True
    return bool(get_prop(props.focusable))


# ---------------------------------------------------------------------------
# Known folders — see the module docstring's "Folders are NOT apps" section.
# ---------------------------------------------------------------------------

# FOLDERID GUIDs (published, stable Microsoft constants — shell32's KNOWNFOLDERID).
# Resolved through the real SHGetKnownFolderPath API at call time, NEVER hardcoded as
# a `C:\Users\<user>\...`-style path string, which is wrong the moment a folder is
# redirected (e.g. by OneDrive — confirmed on this very machine: Documents/Desktop/
# Pictures resolve under `...\OneDrive\...`, not the classic profile path).
_KNOWN_FOLDER_GUIDS: dict[str, str] = {
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "download": "{374DE290-123F-4565-9164-39C4925E467B}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "document": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "picture": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "photos": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
    "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "video": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "movies": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
}

_FOLDER_PHRASE_PREFIXES = ("my ", "the ")
_FOLDER_PHRASE_SUFFIXES = (" folder", " directory", " dir")


def _normalize_folder_phrase(name: str) -> str:
    text = name.strip().lower()
    for prefix in _FOLDER_PHRASE_PREFIXES:
        text = text.removeprefix(prefix)
    for suffix in _FOLDER_PHRASE_SUFFIXES:
        text = text.removesuffix(suffix)
    return text.strip()


# ---------------------------------------------------------------------------
# Volume — Core Audio `IAudioEndpointVolume` via raw comtypes COM interop (no extra
# pinned dependency — `comtypes` is already present transitively via pywinauto/
# bettercam's own stack; verified directly against this machine's default output
# device). Interfaces are resolved fresh on every call rather than cached: COM
# interface pointers are apartment-affine, and calls here run via
# `loop.run_in_executor` on whichever worker thread the pool hands out, so caching a
# pointer obtained on one thread and reusing it from another is exactly the kind of
# thing that works in testing and breaks intermittently in the field. The COM calls
# themselves are sub-millisecond; there's nothing worth caching.
# ---------------------------------------------------------------------------

_CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_EDATAFLOW_RENDER = 0
_EROLE_MULTIMEDIA = 1


class _IAudioEndpointVolume(comtypes.IUnknown):
    _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
    _methods_ = [  # noqa: RUF012 — comtypes reads this as a class attribute at
        # class-definition time (its metaclass builds the vtable from it); it is
        # never mutated at runtime, so the "mutable default" concern doesn't apply.
        COMMETHOD([], HRESULT, "RegisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
        COMMETHOD([], HRESULT, "UnregisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
        COMMETHOD([], HRESULT, "GetChannelCount", (["out"], POINTER(c_int), "pnChannelCount")),
        COMMETHOD(
            [], HRESULT, "SetMasterVolumeLevel",
            (["in"], c_float, "fLevelDB"), (["in"], c_void_p, "pguidEventContext"),
        ),
        COMMETHOD(
            [], HRESULT, "SetMasterVolumeLevelScalar",
            (["in"], c_float, "fLevel"), (["in"], c_void_p, "pguidEventContext"),
        ),
        COMMETHOD([], HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "pfLevelDB")),
        COMMETHOD([], HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "pfLevel")),
        COMMETHOD(
            [], HRESULT, "SetChannelVolumeLevel",
            (["in"], c_int, "nChannel"), (["in"], c_float, "fLevelDB"), (["in"], c_void_p, "pguidEventContext"),
        ),
        COMMETHOD(
            [], HRESULT, "SetChannelVolumeLevelScalar",
            (["in"], c_int, "nChannel"), (["in"], c_float, "fLevel"), (["in"], c_void_p, "pguidEventContext"),
        ),
        COMMETHOD(
            [], HRESULT, "GetChannelVolumeLevel",
            (["in"], c_int, "nChannel"), (["out"], POINTER(c_float), "pfLevelDB"),
        ),
        COMMETHOD(
            [], HRESULT, "GetChannelVolumeLevelScalar",
            (["in"], c_int, "nChannel"), (["out"], POINTER(c_float), "pfLevel"),
        ),
        COMMETHOD([], HRESULT, "SetMute", (["in"], c_int, "bMute"), (["in"], c_void_p, "pguidEventContext")),
        COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(c_int), "pbMute")),
    ]


class _IMMDevice(comtypes.IUnknown):
    _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
    _methods_ = [  # noqa: RUF012 — see _IAudioEndpointVolume's _methods_ comment
        COMMETHOD(
            [], HRESULT, "Activate",
            (["in"], comtypes.GUID, "iid"),
            (["in"], c_int, "dwClsCtx"),
            (["in"], c_void_p, "pActivationParams"),
            (["out"], POINTER(c_void_p), "ppInterface"),
        ),
    ]


class _IMMDeviceEnumerator(comtypes.IUnknown):
    _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _methods_ = [  # noqa: RUF012 — see _IAudioEndpointVolume's _methods_ comment
        COMMETHOD(
            [], HRESULT, "EnumAudioEndpoints",
            (["in"], c_int, "dataFlow"), (["in"], c_int, "dwStateMask"), (["out"], POINTER(c_void_p), "ppDevices"),
        ),
        COMMETHOD(
            [], HRESULT, "GetDefaultAudioEndpoint",
            (["in"], c_int, "dataFlow"), (["in"], c_int, "role"),
            (["out"], POINTER(POINTER(_IMMDevice)), "ppDevice"),
        ),
    ]


def _get_default_audio_endpoint_volume() -> _IAudioEndpointVolume:
    """SYNC, blocking, COM-affine to the calling thread — only ever call via executor."""
    try:
        comtypes.CoInitialize()
    except OSError:
        pass  # already initialized on this thread — fine, COM ref-counts internally
    enumerator = comtypes.CoCreateInstance(
        _CLSID_MMDeviceEnumerator, _IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER
    )
    device = enumerator.GetDefaultAudioEndpoint(_EDATAFLOW_RENDER, _EROLE_MULTIMEDIA)
    raw_ptr = device.Activate(_IAudioEndpointVolume._iid_, comtypes.CLSCTX_INPROC_SERVER, None)
    return cast(raw_ptr, POINTER(_IAudioEndpointVolume))

_DXCAM_WARMUP_ATTEMPTS = 25
_DXCAM_WARMUP_INTERVAL_S = 0.02  # 25 * 20ms = 500ms worst case before giving up


# ---- cursor shape (Windows-only, ctypes — GetCursorInfo + LoadCursor comparison) ----
# Cheap: one GetCursorInfo call plus a handful of handle comparisons against the
# standard system cursors, no bitmap decoding. See get_cursor_position() below.


class _CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", wintypes.POINT),
    ]


# Per-user autostart. HKCU needs no admin rights and is removable by the user with any
# ordinary autostart tool — see `set_run_at_startup`.
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE_NAME = "NebulaRemoteAgent"

_SW_RESTORE = 9
_FOREGROUND_POLL_ATTEMPTS = 20
_FOREGROUND_POLL_INTERVAL_S = 0.05

_ENUM_WINDOWS_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def _visible_windows() -> list[tuple[int, str]]:
    """Every visible top-level window as (hwnd, title), titles only. Windows-only and
    deliberately kept in this file — `focus_window` is the only caller, and nothing above
    the portability boundary ever sees an hwnd."""
    windows: list[tuple[int, str]] = []
    user32 = ctypes.windll.user32

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        windows.append((hwnd, buffer.value))
        return True

    try:
        user32.EnumWindows(_ENUM_WINDOWS_PROC(callback), 0)
    except Exception:
        log.debug("EnumWindows failed", exc_info=True)
    return windows


def _wait_for_foreground(hwnd: int) -> bool:
    """Whether `hwnd` becomes the foreground window within ~1s. Polled rather than
    assumed: the activation is asynchronous, and `SetForegroundWindow`'s own return value
    does not mean the window is in front (see `focus_window`)."""
    user32 = ctypes.windll.user32
    for _ in range(_FOREGROUND_POLL_ATTEMPTS):
        if user32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(_FOREGROUND_POLL_INTERVAL_S)
    return False


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetCursorInfo.argtypes = [ctypes.POINTER(_CURSORINFO)]
_user32.GetCursorInfo.restype = wintypes.BOOL
_user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
_user32.LoadCursorW.restype = wintypes.HANDLE

# Standard Windows system cursor resource IDs (winuser.h), mapped to the small set of
# shapes docs/PROTOCOL.md defines. Several distinct IDC_SIZE* cursors all map to our
# single "resize" shape — the phone doesn't need directional granularity for a basic
# overlay glyph.
_SYSTEM_CURSOR_IDS: dict[str, tuple[int, ...]] = {
    "arrow": (32512,),  # IDC_ARROW
    "text": (32513,),  # IDC_IBEAM
    "wait": (32514, 32650),  # IDC_WAIT, IDC_APPSTARTING
    "hand": (32649,),  # IDC_HAND
    "resize": (32642, 32643, 32644, 32645, 32646),  # SIZENWSE/NESW/WE/NS/ALL
    "unknown": (32648,),  # IDC_NO — has no dedicated phone glyph (falls back to arrow)
}


# Desktop Duplication refuses with E_ACCESSDENIED when something ELSE already holds the
# duplication for this output — which, during development, is almost always a second copy
# of this very agent still running. It is not a permissions problem in the usual sense and
# no amount of running as administrator fixes it.
_E_ACCESSDENIED = -2147024891


def _capture_failure_hint(error: Exception) -> str:
    """A sentence explaining a capture-backend failure, or "" if there is nothing to add.

    Named cases only. A generic "something went wrong" hint would be worse than none,
    because it invites the user to chase the wrong thing.
    """
    code = getattr(error, "hresult", None) or getattr(error, "winerror", None)
    args = getattr(error, "args", ())
    if code is None and args and isinstance(args[0], int):
        code = args[0]

    if code == _E_ACCESSDENIED:
        return (
            "Windows denied Desktop Duplication access, which normally means another "
            "process already holds it — most often a second copy of this agent. Close "
            "the other one and restart. (It is also expected over RDP and on the secure "
            "desktop, where duplication is unavailable by design.)"
        )
    if isinstance(error, ImportError):
        return "bettercam isn't installed — `pip install -e .[windows]`."
    text = str(error)
    if "no frame from Desktop Duplication" in text:
        return (
            "Desktop Duplication started but never produced a frame, which happens on "
            "some hybrid-GPU setups when the agent runs on the wrong adapter."
        )
    return text


class WindowsController(PlatformController):
    def __init__(self) -> None:
        self._mouse = _mouse.Controller()
        self._kb = _kb.Controller()

        self._cam = None  # bettercam camera, or None if unavailable/falling back
        self._last_frame: Frame | None = None  # last-known-good frame, for both the
        # "grab returned None (unchanged)" case and the optional dedup signal
        # media/screen.py's ScreenEncoder uses (same Frame object == unchanged screen).
        self._sct: mss.MSS | None = None
        self._mon: dict | None = None
        # Lazily built on first use — scanning the Start Menu (100+ .lnk files) and
        # enumerating shell:AppsFolder over COM (~1s on this machine) on every single
        # command would be wasteful for an interactive voice agent. See _app_catalog().
        # `_app_catalog_cache` stays a {normalized name: target} dict for launch_app's
        # own resolution; `_app_entries_cache` is the richer AppEntry list the engine's
        # fuzzy resolver matches against (platform/base.py's app_catalog contract).
        self._app_catalog_cache: dict[str, str] | None = None
        self._app_entries_cache: tuple[AppEntry, ...] | None = None
        # Live UIA element pointers from the most recent `get_screen_elements`,
        # keyed by the opaque handle exposed on each `ScreenElement`. Lets
        # `click_element_at` activate a control through its own UIA pattern
        # rather than a coordinate click. Replaced wholesale on every
        # enumeration — see `get_screen_elements`.
        self._uia_live_elements: dict[tuple[int, ...], object] = {}

        self._init_capture_backend()

    def _init_capture_backend(self) -> None:
        try:
            import bettercam

            cam = bettercam.create(output_idx=0, output_color="BGRA")
            if cam is None:
                raise RuntimeError("bettercam.create() returned None")

            frame = self._warm_up(cam)
            if frame is None:
                raise RuntimeError(
                    f"no frame from Desktop Duplication after "
                    f"{_DXCAM_WARMUP_ATTEMPTS} attempts"
                )

            self._cam = cam
            self._last_frame = frame
            self._w, self._h = frame.width, frame.height
            log.info(
                "screen capture backend: bettercam (DirectX Desktop Duplication), "
                "%dx%d", self._w, self._h,
            )
        except Exception as error:
            # Say WHY, in terms the user can act on. The fallback is silent-but-slower
            # (mss measured at ~150-700ms/frame against DirectX's ~1ms), so a degraded
            # session looks like a performance mystery rather than a configuration
            # problem unless the reason is named.
            log.warning(
                "bettercam unavailable — falling back to mss (GDI capture, ~150-700ms "
                "per frame vs ~1ms). %s See docs/COMPATIBILITY.md §2.",
                _capture_failure_hint(error),
            )
            log.debug("bettercam initialization failure", exc_info=True)
            self._cam = None
            self._capture_backend_detail = _capture_failure_hint(error)
            self._init_mss_fallback()
        else:
            self._capture_backend_detail = ""

    @staticmethod
    def _warm_up(cam) -> Frame | None:
        """DXGI duplication can report 'no new frame yet' on the very first grab(s)
        before the desktop has presented anything since duplication started. Retry
        briefly rather than treating that as failure."""
        import time

        for _ in range(_DXCAM_WARMUP_ATTEMPTS):
            arr = cam.grab()
            if arr is not None:
                h, w = arr.shape[0], arr.shape[1]
                return Frame(width=w, height=h, data=arr.tobytes())
            time.sleep(_DXCAM_WARMUP_INTERVAL_S)
        return None

    def _init_mss_fallback(self) -> None:
        self._sct = mss.MSS()
        mon = self._sct.monitors[1]  # primary display
        self._w = mon["width"]
        self._h = mon["height"]
        self._mon = mon

    @property
    def os_name(self) -> str:
        return "windows"

    @property
    def capture_backend(self) -> str:
        """Which capture backend is actually in use, and why if it degraded. Surfaced by
        the desktop UI so a slow session is explained rather than merely experienced."""
        if getattr(self, "_cam", None) is not None:
            return "DirectX Desktop Duplication"
        detail = getattr(self, "_capture_backend_detail", "")
        return f"mss (GDI) — {detail}" if detail else "mss (GDI)"

    # ---- screen ----
    def screen_info(self) -> ScreenInfo:
        return ScreenInfo(width=self._w, height=self._h)

    def capture(self) -> Frame:
        if self._cam is not None:
            return self._capture_dxcam()
        return self._capture_mss()

    def _capture_dxcam(self) -> Frame:
        try:
            arr = self._cam.grab()
        except Exception:
            # A transient/driver-level failure mid-session: don't crash the pump, and
            # don't keep hammering a broken duplicator — drop to mss for the rest of
            # this run.
            log.warning(
                "bettercam grab() failed; falling back to mss for the rest of this "
                "session", exc_info=True,
            )
            self._cam = None
            self._init_mss_fallback()
            return self._capture_mss()

        if arr is None:
            # "Only new frames": the screen hasn't changed since the last grab. Never
            # return None to callers — return the cached last frame. Returning the same
            # Frame *object* (not just equal bytes) is what lets ScreenEncoder detect
            # "unchanged" cheaply via identity and skip re-encoding/re-sending it.
            assert self._last_frame is not None  # guaranteed by the __init__ warm-up
            return self._last_frame

        h, w = arr.shape[0], arr.shape[1]
        frame = Frame(width=w, height=h, data=arr.tobytes())
        self._last_frame = frame
        return frame

    def _capture_mss(self) -> Frame:
        shot = self._sct.grab(self._mon)
        # shot.bgra is raw BGRA bytes; media layer converts to WebP/JPEG
        return Frame(width=shot.width, height=shot.height, data=bytes(shot.bgra))

    # ---- pointer ----
    def _to_px(self, nx: float, ny: float) -> tuple[int, int]:
        x = max(0, min(self._w - 1, round(nx * self._w)))
        y = max(0, min(self._h - 1, round(ny * self._h)))
        return x, y

    def move_mouse(self, nx: float, ny: float) -> None:
        self._mouse.position = self._to_px(nx, ny)

    def click(self, button: str, nx: float, ny: float) -> None:
        self._mouse.position = self._to_px(nx, ny)
        self._mouse.click(self._to_pynput_button(button))

    def get_cursor_position(self) -> CursorInfo:
        x, y = self._mouse.position
        nx = max(0.0, min(1.0, x / self._w))
        ny = max(0.0, min(1.0, y / self._h))
        return CursorInfo(x=nx, y=ny, shape=self._cursor_shape())

    def _cursor_shape(self) -> str:
        try:
            info = _CURSORINFO()
            info.cbSize = ctypes.sizeof(_CURSORINFO)
            if not _user32.GetCursorInfo(ctypes.byref(info)):
                return "arrow"
            hcursor = info.hCursor
            for shape, resource_ids in _SYSTEM_CURSOR_IDS.items():
                for resource_id in resource_ids:
                    if hcursor == _user32.LoadCursorW(None, resource_id):
                        return shape
            return "arrow"  # a custom app cursor we don't recognize — good generic default
        except Exception:
            log.debug("cursor shape lookup failed; defaulting to arrow", exc_info=True)
            return "arrow"

    def move_mouse_relative(self, dx: float, dy: float) -> None:
        # pynput has no native "move by" — read the current position, add the
        # pixel-converted delta, and clamp to the screen exactly like _to_px does for
        # absolute moves (a fast swipe's dx/dy is intentionally unbounded on the wire;
        # this is where it gets clamped to something the OS will accept).
        cur_x, cur_y = self._mouse.position
        new_x = max(0, min(self._w - 1, round(cur_x + dx * self._w)))
        new_y = max(0, min(self._h - 1, round(cur_y + dy * self._h)))
        self._mouse.position = (new_x, new_y)

    def mouse_down(self, button: str) -> None:
        self._mouse.press(self._to_pynput_button(button))

    def mouse_up(self, button: str) -> None:
        self._mouse.release(self._to_pynput_button(button))

    def double_click(self, button: str) -> None:
        self._mouse.click(self._to_pynput_button(button), 2)

    def scroll(self, dx: int, dy: int) -> None:
        self._mouse.scroll(dx, dy)

    @staticmethod
    def _to_pynput_button(button: str) -> _mouse.Button:
        return {
            "left": _mouse.Button.left,
            "right": _mouse.Button.right,
            "middle": _mouse.Button.middle,
        }.get(button, _mouse.Button.left)

    # ---- keyboard ----
    def key(self, key: str, mods: list[str] | None = None) -> None:
        mods = mods or []
        mod_keys = []
        for m in mods:
            mk = getattr(_kb.Key, m, None)
            if mk is not None:
                mod_keys.append(mk)
        for mk in mod_keys:
            self._kb.press(mk)
        try:
            k = getattr(_kb.Key, key, None) or key  # named key or literal char
            self._kb.press(k)
            self._kb.release(k)
        finally:
            for mk in reversed(mod_keys):
                self._kb.release(mk)

    def type_text(self, text: str) -> None:
        """Type `text` verbatim — the whole printable set, not just the unshifted keys.

        pynput does the right thing here already and it is worth stating why, because it
        is the part people assume is broken when a symbol goes missing. `type()` asks
        `VkKeyScan` what it would take to produce each character on the CURRENT layout: a
        character that needs no modifier is sent as a virtual key code, and anything that
        needs Shift/AltGr — every one of `@ # $ % & * ( ) _ + { } : " | < > ? ~`, and
        every capital letter — is sent as a UTF-16 code unit with `KEYEVENTF_UNICODE`
        instead. The unicode path is layout-independent by construction, which is why `@`
        works the same whether the desktop is on a US, UK or German layout.

        What is added here is that ONE impossible character must not silently swallow the
        rest of the message. `Controller.type` raises on the first character it cannot
        produce and abandons everything after it, so "type my email address" could arrive
        as half an email address with no error anywhere the user can see. Falling back to
        per-character typing costs nothing on the happy path (the fast bulk call is still
        tried first) and turns that into "everything typable was typed, and the log says
        exactly what was not".
        """
        try:
            self._kb.type(text)
            return
        except Exception:
            log.warning(
                "bulk type failed part-way through a %d-character string; "
                "retrying character by character",
                len(text),
                exc_info=True,
            )

        skipped: list[str] = []
        for ch in text:
            try:
                self._kb.type(ch)
            except Exception:
                skipped.append(ch)
        if skipped:
            log.error(
                "could not type %d character(s): %r — everything else was typed",
                len(skipped), "".join(skipped),
            )

    def reset_input(self) -> None:
        """Release the three mouse buttons and every modifier pynput knows about.

        The base class releases the buttons; the modifiers are here because which ones
        exist is a property of the OS's keyboard, not of the protocol. Both left and right
        variants are released as well as the generic one: a chord interrupted mid-flight
        can leave `ctrl_l` down while `ctrl` looks clear, and the desktop only cares that
        SOMETHING is holding it.

        Releasing a key that is not held is a no-op at the Windows level (SendInput just
        posts a KEYUP), so this is safe to call whenever the user asks, not only when the
        agent believes something is stuck — which matters, because the case that motivated
        it is precisely the one where the agent's belief is wrong.
        """
        super().reset_input()
        for name in (
            "ctrl", "ctrl_l", "ctrl_r",
            "alt", "alt_l", "alt_r", "alt_gr",
            "shift", "shift_l", "shift_r",
            "cmd", "cmd_l", "cmd_r",
        ):
            mk = getattr(_kb.Key, name, None)
            if mk is None:
                continue
            try:
                self._kb.release(mk)
            except Exception:
                log.debug("releasing %s failed", name, exc_info=True)

    # ---- apps: alias map -> installed-app catalog -> literal (see module docstring) ----
    def launch_app(self, name: str) -> bool:
        raw = name.strip().lower()
        if not raw:
            return False

        # Alias lookup tries the RAW phrase first — "my pc"/"my computer" are curated
        # aliases where "my "/"the " is a meaningful part of the phrase, not filler,
        # so it must not be stripped before this check (it previously was, and "my
        # pc" fell through to a fuzzy catalog match on an unrelated "...PC App"
        # shortcut instead of hitting the alias). Filler-stripped as a SECOND attempt
        # so phrasings like "the file explorer" still resolve.
        alias = _APP_ALIASES.get(raw) or _APP_ALIASES.get(_normalize_app_phrase(name))
        if alias is not None:
            return self._shell_execute(*alias)

        # The shell namespace views ("this pc", "recycle bin", "bluetooth settings") live
        # in `_SHELL_LOCATIONS` and are normally reached deterministically through
        # `engine/shell_targets.py`, well before anything gets here. This keeps the older
        # `launch_app(name)` entry point working for them too, so a caller that predates
        # that layer doesn't silently lose the capability.
        from ..engine import shell_targets

        location = shell_targets.classify(name)
        if location is not None and location.value in _SHELL_LOCATIONS:
            return self._shell_execute(*_SHELL_LOCATIONS[location.value])

        normalized = _normalize_app_phrase(name)
        resolved = _fuzzy_find(normalized, self._app_catalog())
        if resolved is not None:
            return self._shell_execute(resolved, "")

        # Last resort: maybe `name` is already a literal path or a bare exe name on
        # PATH (e.g. passed straight through from a resolved filesystem path). Still
        # goes through the same honest, dialog-free primitive — never a blind Popen
        # that can't detect failure.
        return self._shell_execute(name, "")

    def _shell_execute(self, file: str, params: str) -> bool:
        """The one place anything gets launched. `SEE_MASK_FLAG_NO_UI` is the flag
        that actually suppresses Windows' own "cannot find X" dialog — without it,
        ShellExecute(Ex) pops that UI itself on a bad target, invisible to us but very
        visible to the user. Reports real success/failure via the call's own result,
        never a "the API call didn't raise" guess (see module docstring)."""
        try:
            result = _shell.ShellExecuteEx(
                fMask=_shellcon.SEE_MASK_FLAG_NO_UI | _shellcon.SEE_MASK_NOCLOSEPROCESS,
                lpVerb="open",
                lpFile=file,
                lpParameters=params,
                nShow=1,
            )
        except pywintypes.error as e:
            log.info("launch failed for file=%r params=%r: %s", file, params, e)
            return False
        # Per the ShellExecute contract, hInstApp > 32 means success; <= 32 is an
        # error code (SE_ERR_*) returned WITHOUT raising, since SEE_MASK_FLAG_NO_UI
        # suppresses the dialog that would otherwise accompany it.
        h_inst_app = result.get("hInstApp", 0)
        if h_inst_app <= 32:
            log.info("launch failed for file=%r params=%r: hInstApp=%d", file, params, h_inst_app)
            return False
        return True

    def _app_catalog(self) -> dict[str, str]:
        """{lowercased name: launch target}, for launch_app's own fuzzy resolution."""
        if self._app_catalog_cache is None:
            self._app_catalog_cache = {
                entry.name.lower(): entry.target for entry in self.app_catalog()
            }
        return self._app_catalog_cache

    def app_catalog(self) -> tuple[AppEntry, ...]:
        """platform/base.py's contract: every launchable app, for the engine's fuzzy
        resolver. Cached — see __init__ for why this isn't rebuilt per command."""
        if self._app_entries_cache is None:
            self._app_entries_cache = self._build_app_entries()
        return self._app_entries_cache

    def refresh_app_catalog(self) -> tuple[AppEntry, ...]:
        """Drops both caches and rebuilds. Not called automatically — an app installed
        mid-session is rare enough that paying the ~1s scan on every command to catch
        it would be the wrong trade — but exposed so an "I just installed it" retry has
        somewhere to go."""
        self._app_entries_cache = None
        self._app_catalog_cache = None
        return self.app_catalog()

    @classmethod
    def _build_app_entries(cls) -> tuple[AppEntry, ...]:
        """Builds the installed-app catalog from THREE real, live Windows sources —
        never a hardcoded app list. Each is one of Windows' own answers to "what is
        installed", and each covers apps the others miss:

          * **App Paths** registry key — what `Win+R` + a bare exe name resolves against.
          * **Start Menu `.lnk`** shortcuts — what Start Menu search lists for classic
            desktop installers.
          * **`shell:AppsFolder`** — the shell's own "All apps" namespace, and the ONLY
            one of the three containing Microsoft Store / UWP / packaged apps. This is
            what a 172-entry catalog was missing when `open whatsapp` failed: WhatsApp
            has neither an App Paths key nor a Start Menu shortcut.

        Entries are deduplicated by lowercased name, first source winning, so the same
        app discovered twice doesn't appear as two candidates — which matters more than
        it sounds: engine/matching.py's confidence rule compares the best score against
        the RUNNER-UP, and a duplicate of the winner sitting in second place looks
        exactly like genuine ambiguity and would suppress an otherwise clear match.

        AppsFolder is scanned FIRST so that where an app appears in several sources the
        AUMID launch path wins — that is the one that reliably activates a packaged app,
        whereas the same app's stub shortcut may not.
        """
        entries: list[AppEntry] = []
        seen: set[str] = set()

        def add(name: str, target: str, source: str) -> None:
            name = (name or "").strip()
            if not name or not target:
                return
            key = name.lower()
            if key in seen:
                return
            seen.add(key)
            entries.append(AppEntry(name=name, target=target, source=source))

        executables: list[tuple[str, str]] = []
        for name, target in cls._scan_apps_folder():
            if _is_helper_name(name):
                continue
            add(name, target, "apps_folder")
        for name, target in cls._scan_app_paths():
            if _is_helper_name(name):
                continue
            add(name, target, "app_paths")
            executables.append((name, target))
        for name, target in cls._scan_start_menu():
            if _is_helper_name(name):
                continue
            add(name, target, "start_menu")
            executables.append((name, target))

        entries, claimed = cls._attach_executables(entries, executables)

        # An entry that became some AppsFolder app's executable IS that app, listed a
        # second time under the name its installer used ("ms-teams" for Microsoft Teams,
        # "chrome" for Google Chrome). Leaving both in the catalog makes one application
        # look like two competing candidates, and engine/matching.py's confidence rule
        # reads competition as ambiguity — measured here, "teams" scored 90 against all
        # three of "Microsoft Teams", "ms-teams" and "ms-teamsupdate", so a perfectly
        # clear request escalated to the model for a question with only one real answer.
        entries = [e for e in entries if e.target not in claimed]

        by_source: dict[str, int] = {}
        for entry in entries:
            by_source[entry.source] = by_source.get(entry.source, 0) + 1
        log.info("built installed-app catalog: %d entries %s", len(entries), by_source)
        return tuple(entries)

    @staticmethod
    def _attach_executables(
        entries: list[AppEntry], executables: list[tuple[str, str]]
    ) -> tuple[list[AppEntry], set[str]]:
        """Fills in `AppEntry.exec_target` for AppsFolder entries that also have a real
        executable somewhere, so those apps can be launched WITH arguments.

        Needed because the two live sources name the same app differently — the shell
        calls it "Google Chrome" and "Microsoft Edge"; App Paths calls the same things
        "chrome" and "msedge". Matching is a deliberately narrow normalized-substring
        test rather than general fuzzy matching: this pairing is only consulted when an
        argument has to be passed, and pairing the WRONG executable would send a URL to
        the wrong program. A miss just leaves `exec_target` empty, which callers already
        handle honestly.
        """
        if not executables:
            return entries, set()

        indexed = [(_exec_key(name), name, target) for name, target in executables]
        indexed = [(key, name, target) for key, name, target in indexed if len(key) >= 4]

        # How many shell-listed apps reduce to each key. A key shared by TWO of them is
        # ambiguous evidence: "Notepad" and "Notepad++" both reduce to "notepad", so an
        # App Paths entry with that key could belong to either, and absorbing it into
        # whichever was scanned first could quietly delete a real application from the
        # catalog. Where a key belongs to exactly one shell app, an executable with the
        # same key is that app's own binary listed a second time, which is precisely
        # what needs absorbing.
        shell_key_counts: dict[str, int] = {}
        for e in entries:
            if e.source == "apps_folder":
                key = _exec_key(e.name)
                shell_key_counts[key] = shell_key_counts.get(key, 0) + 1

        paired: list[AppEntry] = []
        claimed: set[str] = set()
        for entry in entries:
            if entry.source != "apps_folder" or entry.exec_target:
                paired.append(entry)
                continue
            entry_key = _exec_key(entry.name)
            matches = [
                (key, target) for key, _name, target in indexed
                if key and (key in entry_key or entry_key in key)
            ]
            if not matches:
                paired.append(entry)
                continue
            # Closest length wins, same tie-break as _fuzzy_find: "chrome" should pair
            # with chrome.exe, not with a longer unrelated superset.
            matches.sort(key=lambda kv: abs(len(kv[0]) - len(entry_key)))
            exec_target = matches[0][1]

            # Absorb EVERY executable belonging to this app, not just the one chosen to
            # launch it: "Visual Studio Code" pairs with its Start Menu shortcut, but
            # App Paths also lists it as "code", and leaving that behind is what made
            # "vs code" look like a choice between two things that are the same thing.
            for key, target in matches:
                # A strictly-shorter key is unambiguously part of this app's name
                # ("code" inside "visualstudiocode"). An EQUAL key is the same app under
                # its installer's name ("chrome" for "Google Chrome") — but only when no
                # second shell app shares it, per shell_key_counts above.
                if key != entry_key or shell_key_counts.get(key, 0) == 1:
                    claimed.add(target)

            paired.append(
                AppEntry(entry.name, entry.target, entry.source, exec_target=exec_target)
            )
        return paired, claimed

    @staticmethod
    def _scan_apps_folder() -> list[tuple[str, str]]:
        """Enumerates `shell:AppsFolder` — the shell namespace listing BOTH classic and
        Microsoft Store apps. For a packaged app each item's `Path` is its
        AppUserModelID (`Publisher.App_hash!Entry`), which is not a filesystem path and
        can only be launched through the apps namespace — so the namespace prefix is
        baked into the target here and callers never need to know the difference.

        Uses the Shell.Application COM automation object rather than raw IShellFolder:
        it is a documented, stable interface for exactly this, and pywin32 already
        provides it (no new dependency). COM is apartment-affine and this runs on an
        arbitrary executor thread, so it initializes COM on the calling thread itself
        (same reasoning as `_get_default_audio_endpoint_volume`).
        """
        try:
            import pythoncom
            import win32com.client
        except ImportError:
            log.warning("win32com unavailable — Store/UWP apps missing from the catalog")
            return []

        try:
            pythoncom.CoInitialize()
        except Exception:
            # Already initialized on this thread (COM ref-counts internally) — expected
            # whenever the executor reuses a worker, not a problem.
            log.debug("CoInitialize on this thread was already done", exc_info=True)

        found: list[tuple[str, str]] = []
        try:
            shell_app = win32com.client.Dispatch("Shell.Application")
            folder = shell_app.NameSpace("shell:AppsFolder")
            if folder is None:
                log.warning("shell:AppsFolder namespace unavailable")
                return []
            for item in folder.Items():
                try:
                    name, aumid = item.Name, item.Path
                except Exception:
                    # One unreadable shell item must not cost us the whole catalog.
                    log.debug("skipping an unreadable AppsFolder item", exc_info=True)
                    continue
                if name and aumid:
                    found.append((name, _APPS_FOLDER_PREFIX + aumid))
        except Exception:
            # A broken/absent shell namespace must degrade to "no Store apps", never
            # take down app launching entirely — the other two sources still work.
            log.warning("shell:AppsFolder enumeration failed", exc_info=True)
            return []
        return found

    @staticmethod
    def _scan_app_paths() -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                app_paths_key = winreg.OpenKey(
                    hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
                )
            except OSError:
                continue
            with app_paths_key:
                i = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(app_paths_key, i)
                    except OSError:
                        break
                    i += 1
                    try:
                        with winreg.OpenKey(app_paths_key, sub_name) as sub_key:
                            value, _ = winreg.QueryValueEx(sub_key, None)
                    except OSError:
                        continue
                    stem = sub_name[:-4] if sub_name.lower().endswith(".exe") else sub_name
                    found.append((stem, os.path.expandvars(value)))
        return found

    @staticmethod
    def _scan_start_menu() -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        start_menu_roots = [
            Path(os.environ.get("ProgramData", "")) / "Microsoft/Windows/Start Menu/Programs",
            Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
        ]
        for root in start_menu_roots:
            if not root.is_dir():
                continue
            try:
                for shortcut in root.rglob("*.lnk"):
                    found.append((shortcut.stem, str(shortcut)))
            except OSError:
                log.warning("Start Menu scan failed under %s", root, exc_info=True)
        return found

    def launch_app_with_args(self, entry: AppEntry, arguments: str) -> bool:
        """platform/base.py's contract. Uses the paired executable when there is one;
        an AUMID-only app is refused rather than launched without its argument.

        The refusal is the important half: `ShellExecuteEx` on an AppsFolder AUMID with
        `lpParameters` set returns success and opens the app on a blank page, dropping
        the argument entirely (verified here with Edge and a URL). Reporting that as a
        successful "open YouTube in Edge" would be a lie the user can see on screen.
        """
        if entry.exec_target:
            return self._shell_execute(entry.exec_target, arguments)
        if not entry.target.startswith(_APPS_FOLDER_PREFIX):
            return self._shell_execute(entry.target, arguments)
        log.info(
            "%r is a Store app with no paired executable — can't pass arguments to it",
            entry.name,
        )
        return False

    def launch_app_target(self, target: str) -> bool:
        """platform/base.py's contract: launch an already-resolved `AppEntry.target`.

        Every target shape this controller produces — an .exe path, a .lnk path, or an
        AUMID under the shell apps namespace — is a valid `lpFile` for `ShellExecuteEx`,
        so they all go through the same honest, dialog-free primitive with no branching.
        """
        if not target.strip():
            return False
        return self._shell_execute(target, "")

    # ---- folders (see module docstring's "Folders are NOT apps" section) ----
    def resolve_known_folder(self, name: str) -> str | None:
        key = _normalize_folder_phrase(name)
        guid = _KNOWN_FOLDER_GUIDS.get(key)
        if guid is None:
            return None
        try:
            return _shell.SHGetKnownFolderPath(pywintypes.IID(guid), 0, None)
        except pywintypes.error:
            log.warning("known-folder resolution failed for %r", name, exc_info=True)
            return None

    # ---- volume (Core Audio IAudioEndpointVolume — see module docstring) ----
    def resolve_app_alias(self, name: str) -> str | None:
        """platform/base.py's contract: the curated alias table, exact only.

        Tries the RAW phrase before the filler-stripped one, the same ordering (and for
        the same reason) as `launch_app`: in a few of these phrases the possessive is part
        of the name rather than filler.
        """
        raw = " ".join(name.strip().lower().split())
        alias = _APP_ALIASES.get(raw) or _APP_ALIASES.get(_normalize_app_phrase(name))
        return alias[0] if alias is not None else None

    # ---- system locations and drives (engine/shell_targets.py owns the policy) ----
    def supported_shell_locations(self) -> frozenset[str]:
        """platform/base.py's contract: every id in this build's table."""
        return frozenset(_SHELL_LOCATIONS)

    def open_shell_location(self, location_id: str) -> bool:
        """platform/base.py's contract, through the same honest `ShellExecuteEx`
        primitive everything else uses — so a location that cannot be opened reports
        False instead of popping Windows' own error dialog at the user."""
        target = _SHELL_LOCATIONS.get(location_id)
        if target is None:
            log.info("no Windows shell target for %r", location_id)
            return False
        ok = self._shell_execute(*target)
        log.info("shell location %r -> %s%s", location_id, target[0],
                 "" if ok else " (failed)")
        return ok

    def list_drives(self) -> tuple[DriveInfo, ...]:
        """platform/base.py's contract, via `GetLogicalDrives` + `GetVolumeInformationW`.

        Live every time it is called rather than cached at startup: a USB stick appearing
        mid-session is exactly the case where a cached answer is wrong, and the call is
        cheap (a bitmask and one query per letter).

        A volume that refuses `GetVolumeInformationW` — an empty card reader, a BitLocker
        volume that is still locked — is still REPORTED, with an empty label. It exists,
        the user can see it in Explorer, and "open drive D" should reach it; silently
        dropping it would be the controller deciding relevance, which is not its job.
        """
        try:
            kernel32 = ctypes.windll.kernel32
            mask = kernel32.GetLogicalDrives()
        except Exception:
            log.warning("could not enumerate drives", exc_info=True)
            return ()

        drives: list[DriveInfo] = []
        for index in range(26):
            if not (mask >> index) & 1:
                continue
            letter = chr(ord("A") + index)
            root = f"{letter}:" + chr(92)
            label = ""
            kind = "unknown"
            try:
                name_buf = ctypes.create_unicode_buffer(_VOLUME_NAME_BUFFER)
                fs_buf = ctypes.create_unicode_buffer(_VOLUME_NAME_BUFFER)
                serial = ctypes.c_ulong()
                max_component = ctypes.c_ulong()
                flags = ctypes.c_ulong()
                if kernel32.GetVolumeInformationW(
                    ctypes.c_wchar_p(root), name_buf, _VOLUME_NAME_BUFFER,
                    ctypes.byref(serial), ctypes.byref(max_component),
                    ctypes.byref(flags), fs_buf, _VOLUME_NAME_BUFFER,
                ):
                    label = name_buf.value.strip()
                kind = _DRIVE_TYPES.get(
                    int(kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))), "unknown"
                )
            except Exception:
                # One unreadable volume must not cost the whole enumeration — the drive
                # is still real and still openable by letter.
                log.debug("could not read volume information for %s", root, exc_info=True)
            drives.append(DriveInfo(letter=letter, path=root, label=label, kind=kind))

        log.debug("drives: %s", [d.display() for d in drives])
        return tuple(drives)

    def set_volume(self, percent: float) -> bool:
        level = max(0.0, min(100.0, percent)) / 100.0
        try:
            endpoint = _get_default_audio_endpoint_volume()
            endpoint.SetMasterVolumeLevelScalar(level, None)
        except (pywintypes.error, OSError):
            log.warning("set_volume(%s) failed", percent, exc_info=True)
            return False
        return True

    # ---- run at login (see platform/base.py's set_run_at_startup for why) ----
    def set_run_at_startup(self, enabled: bool, command: str = "") -> bool:
        """platform/base.py's contract, via the per-user Run key.

        `HKCU\\...\\CurrentVersion\\Run` rather than Task Scheduler or the Startup folder,
        for three reasons that matter here: it needs no administrator rights (HKCU is the
        current user's own hive), it is trivially inspectable and removable by the user
        through `regedit` or any autostart tool, and it survives no state of its own that
        could get out of sync. The trade-off is that it runs at interactive logon only —
        which is exactly the event "message me when my computer starts" means.
        """
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                if enabled:
                    if not command.strip():
                        log.warning("set_run_at_startup(True) with no command")
                        return False
                    winreg.SetValueEx(key, _RUN_VALUE_NAME, 0, winreg.REG_SZ, command)
                    log.info("registered autostart: %s", command)
                else:
                    try:
                        winreg.DeleteValue(key, _RUN_VALUE_NAME)
                        log.info("removed autostart entry")
                    except FileNotFoundError:
                        pass  # already absent — the requested end state, not a failure
        except OSError:
            log.warning("couldn't update the autostart entry", exc_info=True)
            return False
        return True

    def runs_at_startup(self) -> bool:
        """platform/base.py's contract: is the Run value present?"""
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_QUERY_VALUE
            ) as key:
                value, _type = winreg.QueryValueEx(key, _RUN_VALUE_NAME)
                return bool(value)
        except FileNotFoundError:
            return False
        except OSError:
            log.debug("couldn't read the autostart entry", exc_info=True)
            return False

    # ---- screen understanding via UI Automation (see module docstring) ----
    def get_screen_elements(self, *, max_elements: int = _UIA_MAX_ELEMENTS) -> tuple[ScreenElement, ...]:
        """platform/base.py's contract, implemented with one cached UIA bulk fetch.

        Raw and unfiltered by design — filtering is policy and lives above the
        portability boundary (engine/screen_context.py). What happens here is only:
        walk the foreground window's subtree once, in the control view, skipping
        anything UIA itself already knows is offscreen, and bring every property back in
        that same round trip. Measured on this machine: ~0.12s for a real browser window
        (58 elements after UIA's own control-view pruning), versus ~3.1s for the
        equivalent property-by-property walk.

        Never raises: an app with a broken/absent UIA provider, a window that closed
        mid-enumeration, or a COM failure all produce an EMPTY tuple plus a log line.
        "I couldn't see the screen" has to be distinguishable from a crash, and the
        engine treats empty as "no information" rather than "nothing is there".
        """
        try:
            client, module = _uia_context()
        except Exception:
            log.warning("UI Automation unavailable — screen understanding disabled",
                        exc_info=True)
            return ()

        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return ()

        props = _uia_props(module)
        control_types = _uia_control_type_names(module)

        try:
            root = client.ElementFromHandle(hwnd)
            cache_request = client.CreateCacheRequest()
            for prop_id in props.all():
                cache_request.AddProperty(prop_id)
            # The one UIA-level filter applied here: IsOffscreen. It is not a policy
            # choice, it is the OS stating the element is scrolled/clipped out of view,
            # and pruning it inside UIA means those subtrees never cross the process
            # boundary at all — this is a latency decision, not a relevance one.
            on_screen = client.CreatePropertyCondition(props.offscreen, False)
            found = root.FindAllBuildCache(_TREE_SCOPE_SUBTREE, on_screen, cache_request)
        except Exception:
            log.info("UIA enumeration failed for hwnd=%s", hwnd, exc_info=True)
            return ()

        elements: list[ScreenElement] = []
        live: dict[tuple[int, ...], object] = {}

        try:
            count = min(found.Length, max_elements)
        except Exception:
            # Deliberately broad, here and in the two handlers below. These are COM
            # interop boundaries: comtypes raises `COMError`, `OSError`, `ValueError`
            # and occasionally provider-specific types depending on which application
            # is being inspected, and the correct response to every one of them is the
            # same — report that the screen could not be read, and let the engine treat
            # that as "no information". Narrowing this would trade a clean degradation
            # for a crash in whichever app raises the type nobody predicted.
            log.info("UIA result set was unreadable", exc_info=True)
            return ()

        for index in range(count):
            try:
                raw = found.GetElement(index)
                get_prop = raw.GetCachedPropertyValue
                rect = get_prop(props.rect)
                if not rect or len(rect) != 4:
                    continue
                # UIA's BoundingRectangle is (left, top, WIDTH, HEIGHT) — not a RECT.
                # Getting this wrong yields plausible-looking coordinates that click the
                # wrong place, so it is converted exactly once, here.
                left, top, width, height = (int(v) for v in rect)
                control_type = control_types.get(
                    int(get_prop(props.control_type) or 0), "unknown"
                )
                runtime_id = get_prop(props.runtime_id)
                handle = tuple(int(v) for v in runtime_id) if runtime_id else ()
                element = ScreenElement(
                    name=_uia_text(get_prop(props.name)),
                    control_type=control_type,
                    left=left,
                    top=top,
                    right=left + width,
                    bottom=top + height,
                    enabled=bool(get_prop(props.enabled)),
                    # Everything here survived the IsOffscreen condition, so UIA already
                    # considers it visible; a zero-area rectangle is the remaining way to
                    # be invisible in practice and is reported honestly rather than
                    # silently dropped (filtering is the engine's call, not this layer's).
                    visible=width > 0 and height > 0,
                    interactive=_uia_is_interactive(get_prop, props, control_type),
                    automation_id=_uia_text(get_prop(props.automation_id)),
                    value=_uia_text(get_prop(props.value))
                    if get_prop(props.value_available)
                    else "",
                    handle=handle,
                )
            except Exception:
                # One malformed element must not cost the whole screen.
                log.debug("skipped an unreadable UIA element", exc_info=True)
                continue
            elements.append(element)
            if handle:
                live[handle] = raw

        # Keep the live COM elements from THIS enumeration so `click_element_at` can use
        # an element's own invoke/toggle pattern instead of a coordinate click. Replaced
        # wholesale each time: a stale pointer is worse than none, and the fallback path
        # (a real click at the element's centre) is always available.
        self._uia_live_elements = live
        log.debug("UIA enumerated %d element(s) for hwnd=%s", len(elements), hwnd)
        return tuple(elements)

    def foreground_window_title(self) -> str:
        """platform/base.py's contract. Plain Win32 rather than UIA — a window title is
        one `GetWindowTextW` call, and paying UIA's cross-process cost for it would be
        silly."""
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return ""
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return ""
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            return " ".join(buffer.value.split())
        except Exception:
            log.debug("foreground window title unavailable", exc_info=True)
            return ""

    # ---- targeted lookup (see platform/base.py's find_elements for the measurements) ----
    def find_elements(
        self,
        *,
        control_types: tuple[str, ...] = (),
        name_contains: str = "",
        within: ScreenElement | None = None,
        limit: int = 50,
    ) -> tuple[ScreenElement, ...]:
        """platform/base.py's contract, as a UIA `FindAll`/`FindFirst` with a condition.

        The whole point is that the condition and the scope go to UIA *before* the walk
        happens, rather than being applied to a walk's results here. On WhatsApp's
        14,000-element tree that is the difference between 21s and 0.11s (base.py has the
        numbers), and it is why this exists alongside `get_screen_elements` rather than
        being expressed in terms of it.

        Never raises: every failure mode — no UIA, a closed window, a stale `within`, a
        provider that throws — comes back as an empty tuple plus a log line, same
        contract as `get_screen_elements`.
        """
        if limit <= 0:
            return ()
        try:
            client, module = _uia_context()
        except Exception:
            log.warning("UI Automation unavailable — targeted lookup disabled", exc_info=True)
            return ()

        props = _uia_props(module)
        root = self._lookup_root(client, within)
        if root is None:
            return ()

        try:
            condition = self._build_condition(client, module, props, control_types, name_contains)
            cache_request = client.CreateCacheRequest()
            for prop_id in props.all():
                cache_request.AddProperty(prop_id)
            # TreeScope_Subtree (7) from the window root, TreeScope_Descendants (4) when
            # scoped to an element — a scoped search must not return the container the
            # caller already has.
            scope = _TREE_SCOPE_DESCENDANTS if within is not None else _TREE_SCOPE_SUBTREE
            if limit == 1:
                first = root.FindFirstBuildCache(scope, condition, cache_request)
                found, count = None, 0
                if first is not None:
                    element = self._element_from_cached(first, props, module)
                    return (element,) if element is not None else ()
                return ()
            found = root.FindAllBuildCache(scope, condition, cache_request)
            count = min(found.Length, limit)
        except Exception:
            log.info("UIA targeted lookup failed (types=%s name=%r)",
                     control_types, name_contains, exc_info=True)
            return ()

        elements: list[ScreenElement] = []
        for index in range(count):
            try:
                element = self._element_from_cached(found.GetElement(index), props, module)
            except Exception:
                log.debug("skipped an unreadable UIA element", exc_info=True)
                continue
            if element is not None:
                elements.append(element)
        return tuple(elements)

    def _lookup_root(self, client, within: ScreenElement | None):
        """The element a lookup searches under: a cached live element, or the foreground
        window. A `within` whose live pointer is gone yields None — the caller gets no
        matches, which is the honest answer for "look inside something that isn't there
        any more"."""
        if within is not None:
            raw = getattr(self, "_uia_live_elements", {}).get(within.handle)
            if raw is None:
                log.info("scoped lookup: no live element for %r", within.label())
            return raw
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return None
        try:
            return client.ElementFromHandle(hwnd)
        except Exception:
            log.info("UIA could not attach to hwnd=%s", hwnd, exc_info=True)
            return None

    @staticmethod
    def _build_condition(client, module, props: _UiaProps, control_types, name_contains):
        """`(on screen) AND (any of these types) AND (name contains ...)` as a UIA
        condition tree. Absent clauses are simply omitted, so an empty query scoped to a
        container means "everything inside it"."""
        condition = client.CreatePropertyCondition(props.offscreen, False)

        type_ids = _uia_control_type_ids(module)
        wanted = [type_ids[name] for name in control_types if name in type_ids]
        if wanted:
            type_condition = client.CreatePropertyCondition(props.control_type, wanted[0])
            for type_id in wanted[1:]:
                type_condition = client.CreateOrCondition(
                    type_condition, client.CreatePropertyCondition(props.control_type, type_id)
                )
            condition = client.CreateAndCondition(condition, type_condition)

        if name_contains:
            condition = client.CreateAndCondition(
                condition,
                client.CreatePropertyConditionEx(
                    props.name, name_contains, _match_substring_flags(module)
                ),
            )
        return condition

    def _element_from_cached(self, raw, props: _UiaProps, module) -> ScreenElement | None:
        """One cached UIA element -> `ScreenElement`, registering its live pointer so the
        result can be clicked or used as a `within` scope afterwards.

        Deliberately ADDS to `_uia_live_elements` rather than replacing it the way
        `get_screen_elements` does: a targeted lookup answers part of a sequence (find the
        search box, then the results list, then a row), and each step has to keep working
        after the next one runs.
        """
        control_types = _uia_control_type_names(module)
        get_prop = raw.GetCachedPropertyValue
        try:
            rect = get_prop(props.rect)
        except (ValueError, OSError, comtypes.COMError):
            # "NULL COM pointer access" — the element was found and cached, and has since
            # been destroyed. This is ORDINARY in a live web UI: every WhatsApp lookup
            # produced one of these, each with a full traceback, which is both noise and
            # actively misleading (it reads as a crash in the lookup, not as a row that
            # scrolled away).
            #
            # It is caught HERE, per element, rather than around the whole loop, so one
            # dead element costs one skipped result instead of the entire lookup — the
            # fast path stays fast, and the caller still gets everything that is really
            # there. Logged at debug with no traceback for the same reason.
            log.debug("skipped a UIA element that vanished before it could be read")
            return None
        if not rect or len(rect) != 4:
            return None
        # UIA's BoundingRectangle is (left, top, WIDTH, HEIGHT) — see get_screen_elements.
        left, top, width, height = (int(v) for v in rect)
        try:
            runtime_id = get_prop(props.runtime_id)
            handle = tuple(int(v) for v in runtime_id) if runtime_id else ()
            control_type = control_types.get(int(get_prop(props.control_type) or 0), "unknown")
            name = _uia_text(get_prop(props.name))
            enabled = bool(get_prop(props.enabled))
            interactive = _uia_is_interactive(get_prop, props, control_type)
            automation_id = _uia_text(get_prop(props.automation_id))
            value = (
                _uia_text(get_prop(props.value)) if get_prop(props.value_available) else ""
            )
        except (ValueError, OSError, comtypes.COMError):
            # Same race as the rectangle above: the element can die between any two
            # property reads, not just before the first.
            log.debug("skipped a UIA element that vanished mid-read")
            return None
        element = ScreenElement(
            name=name,
            control_type=control_type,
            left=left,
            top=top,
            right=left + width,
            bottom=top + height,
            enabled=enabled,
            visible=width > 0 and height > 0,
            interactive=interactive,
            automation_id=automation_id,
            value=value,
            handle=handle,
        )
        if handle:
            if not hasattr(self, "_uia_live_elements"):
                self._uia_live_elements = {}
            self._uia_live_elements[handle] = raw
        return element

    # ---- windows ----
    def focus_window(self, title: str) -> bool:
        """platform/base.py's contract, via EnumWindows + SetForegroundWindow.

        Two Windows behaviours make this more than one API call:

        * **Foreground lock.** Windows refuses `SetForegroundWindow` from a process that
          doesn't already own the foreground (it flashes the taskbar button instead, and
          returns 0 — observed here). The documented way through is to attach this
          thread's input queue to the current foreground thread's for the duration of the
          call, which is what the second attempt does. It is a real Windows mechanism,
          not a hack around one, and it is confined to this file like every other Win32
          detail.
        * **It can simply be refused.** So the return value is read from
          `GetForegroundWindow` afterwards, not from `SetForegroundWindow`'s own result —
          the caller needs to know whether the window IS in front, not whether we asked.

        Title matching prefers an exact case-insensitive match, then the shortest
        substring match. Both WhatsApp Desktop (titled exactly "WhatsApp") and a Chrome
        window showing WhatsApp Web (titled "(27) WhatsApp") are open on this machine,
        and typing a message into the wrong one is exactly the class of mistake this
        whole feature is built to avoid.
        """
        wanted = title.strip().lower()
        if not wanted:
            return False
        matches = [
            (handle, found_title)
            for handle, found_title in _visible_windows()
            if wanted in found_title.lower()
        ]
        if not matches:
            log.info("focus_window(%r): no visible window matches", title)
            return False
        matches.sort(key=lambda m: (m[1].strip().lower() != wanted, len(m[1])))
        hwnd, matched_title = matches[0]

        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, _SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        if _wait_for_foreground(hwnd):
            log.info("focused window %r", matched_title)
            return True

        foreground = user32.GetForegroundWindow()
        target_thread = user32.GetWindowThreadProcessId(foreground, None)
        this_thread = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = bool(user32.AttachThreadInput(target_thread, this_thread, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(target_thread, this_thread, False)
        if _wait_for_foreground(hwnd):
            log.info("focused window %r (after attaching input queues)", matched_title)
            return True
        log.warning("focus_window(%r): couldn't bring %r to the front (Windows refused "
                    "the foreground change); %r still has it",
                    title, matched_title, self.foreground_window_title())
        return False

    def click_element_at(self, element: ScreenElement) -> bool:
        """platform/base.py's contract, preferring the element's OWN control pattern.

        A coordinate click at the centre of a rectangle is a bet that nothing has moved
        on top of it since enumeration — a tooltip, a dropdown, a notification toast. The
        element's own invoke/toggle/select pattern has no such failure mode: it activates
        that control regardless of what is painted above it, and regardless of whether
        the window is even frontmost.

        Falls back to the base class's coordinate click when the element exposes no such
        pattern (plain text, custom-drawn controls) or when the cached pointer has gone
        stale, which is a normal outcome — the element may simply no longer exist.
        """
        raw = getattr(self, "_uia_live_elements", {}).get(element.handle)
        if raw is not None and self._invoke_pattern(raw, element):
            return True
        return super().click_element_at(element)

    def focus_element(self, element: ScreenElement) -> bool:
        """platform/base.py's contract: UIA `SetFocus`, VERIFIED, then a coordinate click.

        Two mechanisms, and the ordering was settled by measurement rather than taste.
        UIA's `SetFocus` is the accessibility layer's way of saying "put the caret here",
        and where it works it is better than a click. But it can also **succeed and do
        nothing**: it moves the caret in the Windows file picker's edit and does NOT move
        it into WhatsApp's WebView2 search box, where it reported success while the next
        `type_text` went into the open conversation's message composer — stray text in the
        worst possible place.

        So a plain coordinate click comes FIRST — it is what a person does, and it worked
        in both places — and `SetFocus` is the fallback for the case a click cannot express
        (a degenerate or off-screen rectangle). The `SetFocus` result is still CHECKED
        against UIA's own focused element rather than trusted, because "reported success,
        moved nothing" is precisely its failure mode.

        Note this is the opposite ordering to `click_element_at`, which prefers the
        element's pattern. That is deliberate: activating a control and putting a caret in
        it are different jobs, and the reliable mechanism differs for each.
        """
        if self.click_element_at_coordinates(element):
            return True

        raw = getattr(self, "_uia_live_elements", {}).get(element.handle)
        if raw is None:
            return False
        try:
            raw.SetFocus()
        except Exception:
            log.debug("UIA SetFocus failed for %r", element.name, exc_info=True)
            return False
        if self._focused_handle() == element.handle:
            log.debug("focused %r via UIA SetFocus", element.name)
            return True
        log.debug("SetFocus(%r) reported success but focus is elsewhere", element.name)
        return False

    def _focused_handle(self) -> tuple[int, ...]:
        """The RuntimeId of whatever currently has keyboard focus, or `()`."""
        try:
            client, module = _uia_context()
            focused = client.GetFocusedElement()
            if focused is None:
                return ()
            runtime_id = focused.GetCurrentPropertyValue(_uia_props(module).runtime_id)
            return tuple(int(v) for v in runtime_id) if runtime_id else ()
        except Exception:
            log.debug("couldn't read the focused element", exc_info=True)
            return ()

    def _invoke_pattern(self, raw, element: ScreenElement) -> bool:
        """Tries the element's activation patterns in order of specificity. Returns
        False (never raises) so the caller can fall back to a coordinate click."""
        try:
            _client, module = _uia_context()
        except Exception:
            log.debug("UI Automation unavailable for pattern invocation", exc_info=True)
            return False

        attempts = (
            (module.UIA_InvokePatternId, module.IUIAutomationInvokePattern, "Invoke"),
            (module.UIA_TogglePatternId, module.IUIAutomationTogglePattern, "Toggle"),
            (module.UIA_SelectionItemPatternId,
             module.IUIAutomationSelectionItemPattern, "Select"),
            (module.UIA_ExpandCollapsePatternId,
             module.IUIAutomationExpandCollapsePattern, "Expand"),
        )
        for pattern_id, interface, method_name in attempts:
            try:
                pattern = raw.GetCurrentPattern(pattern_id)
                if not pattern:
                    continue
                typed = pattern.QueryInterface(interface)
                getattr(typed, method_name)()
            except Exception:
                # A pattern that isn't really available, or an element that has gone
                # away since enumeration. Both are ordinary, and both mean "try the next
                # pattern"; the coordinate-click fallback catches the case where none
                # works.
                log.debug(
                    "UIA %s pattern unavailable for %r", method_name, element.name,
                    exc_info=True,
                )
                continue
            log.info("clicked %r via UIA %s pattern", element.name, method_name)
            return True
        return False

    # ---- semantic GUI via UI Automation (see module docstring) ----
    def click_element(self, description: str) -> bool:
        """platform/base.py's contract: click a control identified semantically.

        Deliberately a THIN wrapper. The decision — which of the things on screen the
        user meant, and whether the evidence is strong enough to act on at all — is made
        by `engine/element_resolver.py`, which is pure, OS-agnostic, and shares
        `engine/matching.py`'s confidence rule with app and file resolution. Reusing it
        here (rather than writing a second matcher inside the Windows controller) is the
        whole reason a near-miss produces a refusal instead of a wrong click, identically
        on every OS. The import is local to the call because it is a decision helper, not
        a platform dependency.

        Returns a plain bool because that is what direct callers (engine/fast_path.py)
        can act on. The richer outcome — ambiguous, with candidates worth asking the user
        about — is available to the engine through `get_screen_elements` +
        `element_resolver.resolve` directly, and that is the path `engine/commands.py`
        takes so it can ASK rather than silently decline.
        """
        from ..engine import element_resolver, screen_context

        elements = self.get_screen_elements()
        if not elements:
            return False
        candidates = screen_context.filter_elements(
            elements, command=description, screen=self.screen_info()
        ).elements
        resolution = element_resolver.resolve(description, candidates)
        if not resolution.resolved or resolution.element is None:
            log.info("click_element(%r) declined: %s", description, resolution.detail)
            return False
        return self.click_element_at(resolution.element)
