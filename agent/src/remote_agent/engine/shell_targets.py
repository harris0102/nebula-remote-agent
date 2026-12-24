"""System locations and drives — the things people open that are not applications.

This layer exists because of a specific, repeated, and embarrassing class of failure in
real logs. Every one of these went to the installed-app resolver, which is a fuzzy
matcher over software names, and answered accordingly:

    "this pc"          -> ambiguous question about installed applications
    "my pc"            -> same
    "local disk f"     -> matched **Local Security Policy** (85.5)
    "all the local deaths" -> matched **MiniTool Partition Wizard** (85.5)

None of those are app-name problems. "This PC" is a shell namespace object; "local disk
F" is a volume that the OS can simply be ASKED about. Both have exactly one right answer
and no need for similarity scoring at all — so they get a deterministic layer of their
own, consulted BEFORE anything fuzzy runs. A category the agent can answer exactly must
never be routed through a matcher that can only answer approximately.

The split across the portability boundary is deliberate:

  * **here** — what the user meant, as a stable identifier ("this_pc", "recycle_bin",
    "settings_bluetooth") plus the spoken vocabulary that maps onto it, and all the
    drive-phrase parsing. Pure, OS-agnostic, testable with no desktop.
  * **`PlatformController.open_shell_location` / `list_drives`** — what that means on
    THIS operating system. Only `platform/windows.py` knows that This PC is
    `explorer.exe shell:MyComputerFolder`.

**Drives are enumerated live, never tabulated.** Letters and labels are the most
machine-specific thing anyone says out loud. On this development machine C: is "OS", D:
and E: are BOTH "New Volume", and F: is "T&Op" — which is also why a bare "open new
volume" is a genuine question here and answering it by picking one would be a coin flip
dressed as a resolution.

One more wrinkle worth naming: **"Local Disk" is not a label.** It is what Explorer
*displays* for a volume that has no name, so users say "local disk E" meaning "drive E"
even on machines where no volume is called that. `parse_drive_phrase` therefore treats
the generic display words as noise and lets the LETTER decide, which is the only part of
that phrase carrying information.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from enum import Enum

from ..platform.base import DriveInfo, PlatformController

log = logging.getLogger(__name__)


class Location(str, Enum):
    """A system location, by stable id. The value is what crosses the portability
    boundary into `PlatformController.open_shell_location`."""

    THIS_PC = "this_pc"
    RECYCLE_BIN = "recycle_bin"
    NETWORK = "network"
    CONTROL_PANEL = "control_panel"
    TASK_MANAGER = "task_manager"
    DEVICE_MANAGER = "device_manager"
    DISK_MANAGEMENT = "disk_management"
    SERVICES = "services"
    EVENT_VIEWER = "event_viewer"
    REGISTRY_EDITOR = "registry_editor"
    SYSTEM_INFO = "system_info"
    SETTINGS = "settings"
    SETTINGS_DISPLAY = "settings_display"
    SETTINGS_SOUND = "settings_sound"
    SETTINGS_BLUETOOTH = "settings_bluetooth"
    SETTINGS_NETWORK = "settings_network"
    SETTINGS_WIFI = "settings_wifi"
    SETTINGS_UPDATE = "settings_update"
    SETTINGS_APPS = "settings_apps"
    SETTINGS_POWER = "settings_power"
    SETTINGS_STORAGE = "settings_storage"
    SETTINGS_PRIVACY = "settings_privacy"
    SETTINGS_PERSONALIZATION = "settings_personalization"
    SETTINGS_PRINTERS = "settings_printers"
    SETTINGS_ABOUT = "settings_about"


#: Spoken phrase -> location. Exact (normalized) match only: this table is the
#: deterministic layer, and a fuzzy entry here would reintroduce exactly the failure the
#: module exists to prevent. Phrases are listed generously instead — cheap, and the
#: alternative is guessing.
_PHRASES: dict[str, Location] = {
    # This PC
    "this pc": Location.THIS_PC,
    "my pc": Location.THIS_PC,
    "my computer": Location.THIS_PC,
    "this computer": Location.THIS_PC,
    "the computer": Location.THIS_PC,
    "computer": Location.THIS_PC,
    "my drives": Location.THIS_PC,
    "all my drives": Location.THIS_PC,
    "drives": Location.THIS_PC,
    "this pc folder": Location.THIS_PC,
    # Recycle bin
    "recycle bin": Location.RECYCLE_BIN,
    "the recycle bin": Location.RECYCLE_BIN,
    "trash": Location.RECYCLE_BIN,
    "the trash": Location.RECYCLE_BIN,
    "bin": Location.RECYCLE_BIN,
    "deleted files": Location.RECYCLE_BIN,
    # Network
    "network": Location.NETWORK,
    "my network": Location.NETWORK,
    "network places": Location.NETWORK,
    "network neighbourhood": Location.NETWORK,
    "network neighborhood": Location.NETWORK,
    # Control panel and friends
    "control panel": Location.CONTROL_PANEL,
    "the control panel": Location.CONTROL_PANEL,
    "task manager": Location.TASK_MANAGER,
    "the task manager": Location.TASK_MANAGER,
    "processes": Location.TASK_MANAGER,
    "device manager": Location.DEVICE_MANAGER,
    "devices": Location.DEVICE_MANAGER,
    "disk management": Location.DISK_MANAGEMENT,
    "disk manager": Location.DISK_MANAGEMENT,
    "manage disks": Location.DISK_MANAGEMENT,
    "partitions": Location.DISK_MANAGEMENT,
    "services": Location.SERVICES,
    "windows services": Location.SERVICES,
    "event viewer": Location.EVENT_VIEWER,
    "event log": Location.EVENT_VIEWER,
    "registry editor": Location.REGISTRY_EDITOR,
    "the registry": Location.REGISTRY_EDITOR,
    "regedit": Location.REGISTRY_EDITOR,
    "system information": Location.SYSTEM_INFO,
    "system info": Location.SYSTEM_INFO,
    # Settings
    "settings": Location.SETTINGS,
    "windows settings": Location.SETTINGS,
    "system settings": Location.SETTINGS,
    "the settings": Location.SETTINGS,
    "display settings": Location.SETTINGS_DISPLAY,
    "screen settings": Location.SETTINGS_DISPLAY,
    "display": Location.SETTINGS_DISPLAY,
    "resolution settings": Location.SETTINGS_DISPLAY,
    "sound settings": Location.SETTINGS_SOUND,
    "audio settings": Location.SETTINGS_SOUND,
    "volume settings": Location.SETTINGS_SOUND,
    "bluetooth": Location.SETTINGS_BLUETOOTH,
    "bluetooth settings": Location.SETTINGS_BLUETOOTH,
    "bluetooth and devices": Location.SETTINGS_BLUETOOTH,
    "network settings": Location.SETTINGS_NETWORK,
    "internet settings": Location.SETTINGS_NETWORK,
    "wifi": Location.SETTINGS_WIFI,
    "wi fi": Location.SETTINGS_WIFI,
    "wifi settings": Location.SETTINGS_WIFI,
    "wi fi settings": Location.SETTINGS_WIFI,
    "windows update": Location.SETTINGS_UPDATE,
    "updates": Location.SETTINGS_UPDATE,
    "update settings": Location.SETTINGS_UPDATE,
    "check for updates": Location.SETTINGS_UPDATE,
    "apps and features": Location.SETTINGS_APPS,
    "installed apps": Location.SETTINGS_APPS,
    "add or remove programs": Location.SETTINGS_APPS,
    "uninstall a program": Location.SETTINGS_APPS,
    "power settings": Location.SETTINGS_POWER,
    "power and sleep": Location.SETTINGS_POWER,
    "battery settings": Location.SETTINGS_POWER,
    "storage settings": Location.SETTINGS_STORAGE,
    "disk space": Location.SETTINGS_STORAGE,
    "privacy settings": Location.SETTINGS_PRIVACY,
    "personalization": Location.SETTINGS_PERSONALIZATION,
    "personalisation": Location.SETTINGS_PERSONALIZATION,
    "theme settings": Location.SETTINGS_PERSONALIZATION,
    "wallpaper settings": Location.SETTINGS_PERSONALIZATION,
    "printers": Location.SETTINGS_PRINTERS,
    "printer settings": Location.SETTINGS_PRINTERS,
    "printers and scanners": Location.SETTINGS_PRINTERS,
    "about this pc": Location.SETTINGS_ABOUT,
    "system information settings": Location.SETTINGS_ABOUT,
    "pc specs": Location.SETTINGS_ABOUT,
}

#: How to name each location when speaking back.
_DISPLAY: dict[Location, str] = {
    Location.THIS_PC: "This PC",
    Location.RECYCLE_BIN: "the Recycle Bin",
    Location.NETWORK: "Network",
    Location.CONTROL_PANEL: "Control Panel",
    Location.TASK_MANAGER: "Task Manager",
    Location.DEVICE_MANAGER: "Device Manager",
    Location.DISK_MANAGEMENT: "Disk Management",
    Location.SERVICES: "Services",
    Location.EVENT_VIEWER: "Event Viewer",
    Location.REGISTRY_EDITOR: "Registry Editor",
    Location.SYSTEM_INFO: "System Information",
    Location.SETTINGS: "Settings",
    Location.SETTINGS_DISPLAY: "display settings",
    Location.SETTINGS_SOUND: "sound settings",
    Location.SETTINGS_BLUETOOTH: "Bluetooth settings",
    Location.SETTINGS_NETWORK: "network settings",
    Location.SETTINGS_WIFI: "Wi-Fi settings",
    Location.SETTINGS_UPDATE: "Windows Update",
    Location.SETTINGS_APPS: "installed apps",
    Location.SETTINGS_POWER: "power settings",
    Location.SETTINGS_STORAGE: "storage settings",
    Location.SETTINGS_PRIVACY: "privacy settings",
    Location.SETTINGS_PERSONALIZATION: "personalization settings",
    Location.SETTINGS_PRINTERS: "printers and scanners",
    Location.SETTINGS_ABOUT: "About this PC",
}

# Filler that wraps a location phrase without changing it.
_LEAD_FILLER_RE = re.compile(r"^(?:the|my|a|an)\s+", re.IGNORECASE)
_TRAIL_FILLER_RE = re.compile(r"\s+(?:folder|window|page|screen|panel)$", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[^\w\s]+")

# Words Explorer DISPLAYS for a volume rather than words anyone named it — see the module
# docstring. Stripped before a label comparison so "local disk e" is understood as
# "drive E" on a machine where no volume is called "Local Disk".
_GENERIC_VOLUME_WORDS = frozenset({
    "local", "disk", "disc", "drive", "volume", "hard", "hdd", "ssd", "partition",
    "the", "my", "a", "an",
})

# "drive E", "E drive", "local disk E", "new volume E", "E:", "the E drive".
_LETTER_RE = re.compile(
    r"(?:^|\s)(?:drive\s+)?([a-z])(?::|\s+drive|\s*$)", re.IGNORECASE
)


def _plain(phrase: str) -> str:
    """Lowercased, punctuation-free, whitespace-collapsed — and NOTHING else."""
    return " ".join(_PUNCT_RE.sub(" ", phrase.strip().lower()).split())


def normalize(phrase: str) -> str:
    """The lookup form: `_plain`, then leading/trailing filler stripped."""
    text = _plain(phrase)
    previous = None
    while text != previous:  # "the recycle bin folder" needs both ends stripped
        previous = text
        text = _LEAD_FILLER_RE.sub("", text)
        text = _TRAIL_FILLER_RE.sub("", text)
    return text.strip()


def classify(phrase: str) -> Location | None:
    """Which system location `phrase` names, or None.

    Exact lookup — no scoring. See the module docstring: the entire value of this layer
    is that it is right or silent, never approximately right.

    The UNSTRIPPED form is tried first, because "my" and "this" are filler in most
    phrases and load-bearing in these ones: "my pc" and "this pc" ARE the names of the
    thing, and stripping the possessive first leaves a bare "pc". `platform/windows.py`'s
    alias map learned the same lesson the hard way — "my pc" fell through to a fuzzy
    catalog match on an unrelated "...PC App" shortcut — and the ordering is the fix in
    both places.
    """
    if not phrase or not phrase.strip():
        return None
    return _PHRASES.get(_plain(phrase)) or _PHRASES.get(normalize(phrase))


def display_name(location: Location) -> str:
    return _DISPLAY.get(location, location.value.replace("_", " "))


def known_phrases() -> tuple[str, ...]:
    """Every phrase this layer recognizes — for the desktop UI and for tests that assert
    the table hasn't silently lost an entry."""
    return tuple(sorted(_PHRASES))


# ---------------------------------------------------------------------------
# Drives
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DriveQuery:
    """What a spoken drive phrase asked for. Either half may be absent."""

    letter: str = ""  # "E" — uppercase, no colon
    label_words: tuple[str, ...] = ()  # meaningful words that could be a volume label

    @property
    def empty(self) -> bool:
        return not self.letter and not self.label_words


def label_key(label: str) -> str:
    """A volume label reduced to its distinctive words.

    The SAME reduction the spoken phrase gets, so the two are compared on equal terms.
    Without it, a volume genuinely named "New Volume" could never be matched by someone
    saying "new volume": the query drops "volume" as a generic display word (it usually
    is one — see the module docstring) while the label kept it, and the two halves stop
    lining up. Reducing both sides is what makes "local disk" noise and "new" signal,
    consistently.
    """
    return " ".join(w for w in _plain(label).split() if w not in _GENERIC_VOLUME_WORDS)


def looks_like_drive_phrase(phrase: str) -> bool:
    """Whether `phrase` is talking about a drive at all.

    Requires one of the volume words ("drive", "disk", "volume", ...) to be present.
    A bare letter is deliberately NOT enough: "open e" is far more likely to be a
    mistranscription than a request to open drive E, and this layer's job is to be
    exactly right rather than eager.
    """
    words = set(normalize(phrase).split())
    return bool(words & {"drive", "disk", "disc", "volume", "partition"})


def parse_drive_phrase(phrase: str) -> DriveQuery:
    """"local disk E" -> letter E; "new volume" -> label words ("new", "volume")."""
    text = normalize(phrase)
    if not text:
        return DriveQuery()

    letter = ""
    match = _LETTER_RE.search(text)
    if match:
        letter = match.group(1).upper()
        text = (text[: match.start()] + " " + text[match.end():]).strip()

    words = tuple(w for w in text.split() if w not in _GENERIC_VOLUME_WORDS)
    return DriveQuery(letter=letter, label_words=words)


class DriveOutcome(str, Enum):
    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"  # several drives fit — ask, never pick
    NONE = "none"


@dataclass(frozen=True)
class DriveResolution:
    outcome: DriveOutcome
    drive: DriveInfo | None = None
    candidates: tuple[DriveInfo, ...] = ()
    detail: str = ""

    @property
    def resolved(self) -> bool:
        return self.outcome is DriveOutcome.RESOLVED


def resolve_drive(phrase: str, drives: tuple[DriveInfo, ...]) -> DriveResolution:
    """Which mounted volume `phrase` names. Pure — `drives` comes from the controller.

    The letter wins whenever one is present, because it is the unambiguous half of the
    phrase and the label half is frequently a generic display word. "local disk E" is
    drive E even if E's label is "New Volume", and "new volume E" is drive E rather than
    a coin flip between the two volumes on this machine that share that label.

    With no letter, a label must identify exactly ONE drive. Two volumes called "New
    Volume" is not a resolution, it is a question — and this machine really does have
    that, which is why it is handled rather than assumed away.
    """
    if not drives:
        return DriveResolution(DriveOutcome.NONE, detail="no drives were enumerated")

    query = parse_drive_phrase(phrase)
    if query.empty:
        return DriveResolution(DriveOutcome.NONE, candidates=drives, detail="no drive named")

    if query.letter:
        for drive in drives:
            if drive.letter.upper() == query.letter:
                return DriveResolution(
                    DriveOutcome.RESOLVED, drive, (drive,), f"drive letter {query.letter}"
                )
        return DriveResolution(
            DriveOutcome.NONE, candidates=drives,
            detail=f"there is no drive {query.letter} on this machine",
        )

    wanted = " ".join(query.label_words)
    matches = tuple(
        drive for drive in drives if wanted and label_key(drive.label) == wanted
    )
    if len(matches) == 1:
        return DriveResolution(DriveOutcome.RESOLVED, matches[0], matches, "unique label")
    if len(matches) > 1:
        return DriveResolution(
            DriveOutcome.AMBIGUOUS, None, matches,
            f"{len(matches)} drives are called {wanted!r}",
        )
    return DriveResolution(
        DriveOutcome.NONE, candidates=drives, detail=f"no drive is called {wanted!r}"
    )


def drive_question(resolution: DriveResolution) -> str:
    """What to ask when a drive phrase can't be resolved. Names the real drives — the
    user can answer "E" instantly, and cannot answer "I'm not sure"."""
    if resolution.outcome is DriveOutcome.AMBIGUOUS:
        listed = ", ".join(drive.display() for drive in resolution.candidates)
        return f"I have more than one drive by that name: {listed}. Which letter?"
    if resolution.candidates:
        listed = ", ".join(drive.display() for drive in resolution.candidates)
        return f"I couldn't find that drive. This machine has: {listed}."
    return "I couldn't see any drives on this machine."


# ---------------------------------------------------------------------------
# The one entry point the router uses
# ---------------------------------------------------------------------------


class Outcome(str, Enum):
    OPENED = "opened"
    FAILED = "failed"
    QUESTION = "question"
    NOT_MINE = "not_mine"  # this phrase is not a system location or a drive


@dataclass(frozen=True)
class ShellResult:
    outcome: Outcome
    message: str = ""
    target: str = ""  # what was opened, for the action log

    @property
    def handled(self) -> bool:
        return self.outcome is not Outcome.NOT_MINE


def resolve(phrase: str) -> Location | None:
    """Alias for `classify`, named for symmetry with the other resolvers."""
    return classify(phrase)


def is_shell_target(phrase: str) -> bool:
    """Whether the router should claim `phrase` at all — a known location, or something
    that is clearly talking about a drive. Pure and cheap; the actual opening needs a
    controller."""
    return classify(phrase) is not None or looks_like_drive_phrase(phrase)


def open_target(controller: PlatformController, phrase: str) -> ShellResult:
    """Open the system location or drive `phrase` names. SYNC — call in executor.

    Order matters: the named-location table is checked before the drive parser, because
    "disk management" contains the word "disk" and is emphatically not a volume.
    """
    location = classify(phrase)
    if location is not None:
        name = display_name(location)
        if location.value not in controller.supported_shell_locations():
            log.info("no shell location %r on this platform", location.value)
            return ShellResult(
                Outcome.FAILED, f"I can't open {name} on this machine.", location.value
            )
        if controller.open_shell_location(location.value):
            return ShellResult(Outcome.OPENED, f"Opening {name}.", location.value)
        return ShellResult(Outcome.FAILED, f"I couldn't open {name}.", location.value)

    if not looks_like_drive_phrase(phrase):
        return ShellResult(Outcome.NOT_MINE)

    drives = controller.list_drives()
    resolution = resolve_drive(phrase, drives)
    if resolution.resolved and resolution.drive is not None:
        drive = resolution.drive
        if controller.launch_app_target(drive.path):
            return ShellResult(Outcome.OPENED, f"Opening {drive.display()}.", drive.path)
        return ShellResult(Outcome.FAILED, f"I couldn't open {drive.display()}.", drive.path)

    return ShellResult(Outcome.QUESTION, drive_question(resolution))
