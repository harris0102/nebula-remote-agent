"""PlatformController — the portability boundary.

The agent engine, tools, transport, and media layers talk ONLY to this interface.
Nothing OS-specific leaks past it. To support a new OS, implement this contract in a new
module (e.g. `linux.py`) — nothing else in the codebase changes.

Chosen so each concrete controller reimplements as little as possible:
  * screenshots use `mss` (cross-platform) — the base offers a default
  * mouse/keyboard use `pynput` (cross-platform) — the base offers a default
  * only truly OS-specific behavior (semantic GUI automation, app launching) is abstract

Coordinates crossing the wire are normalized 0..1; concrete controllers map to pixels.
All potentially-blocking calls here are SYNC by design and MUST be invoked by callers via
`loop.run_in_executor(...)` (see agent/CLAUDE.md). Keeping them sync keeps the controllers
simple; the async discipline lives at the call sites.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class ScreenInfo:
    width: int
    height: int


@dataclass(frozen=True)
class Frame:
    """A single captured screen frame.

    `data` is raw BGRA bytes (as produced by mss); the media layer converts to VP8/YUV.
    """
    width: int
    height: int
    data: bytes


@dataclass(frozen=True)
class AppEntry:
    """One launchable application, as discovered by a concrete controller.

    `name` is the human/spoken name to match against ("WhatsApp", "Google Chrome");
    `target` is whatever that OS needs to actually launch it, and is deliberately
    OPAQUE above the portability boundary — on Windows it may be an .exe path, a .lnk
    path, or a `shell:AppsFolder` + AppUserModelID string for a Microsoft Store app,
    and nothing outside `platform/` is allowed to care which. `source` is for logging
    and diagnostics only ("app_paths", "start_menu", "apps_folder", ...).
    """

    name: str
    target: str
    source: str = ""
    # A real executable for the same app, where the OS has one, for the cases that need
    # to pass an ARGUMENT (a browser + a URL). Some targets can be activated but cannot
    # be given arguments — a Microsoft Store AppUserModelID is the concrete case:
    # launching `shell:AppsFolder\...MSEdge` with a URL opens Edge on a new tab and
    # silently drops the URL (verified on this machine). Empty when the OS has no
    # separate executable, which callers must treat as "can't pass arguments to this".
    exec_target: str = ""


@dataclass(frozen=True)
class DriveInfo:
    """One mounted volume, as the OS reports it RIGHT NOW.

    Enumerated live rather than assumed, because drive letters and labels are the most
    machine-specific thing a user says out loud. On this development machine C: is "OS",
    D: and E: are BOTH "New Volume", and F: is "T&Op" — a hardcoded table would be wrong
    on every other computer, and a label-only match would be ambiguous on this one.

    `label` is the volume name the user sees in Explorer and says out loud ("" when the
    volume has none — Explorer then displays "Local Disk", which is a *display* string
    rather than a name, and `engine/shell_targets.py` treats it as such). `path` is the
    root a caller can open; `kind` is coarse ("fixed" | "removable" | "network" |
    "optical" | "ram" | "unknown") and exists so a future "open my USB stick" has
    something to filter on.
    """

    letter: str  # "C" — no colon, no separator
    path: str  # the root path to open, e.g. "C:\\"
    label: str = ""
    kind: str = "unknown"

    def display(self) -> str:
        """How to name this drive back to the user: "OS (C:)", or "F:" when unlabelled."""
        return f"{self.label} ({self.letter}:)" if self.label else f"{self.letter}:"


@dataclass(frozen=True)
class CursorInfo:
    """Pointer position + shape, normalized 0..1 against the screen (same convention as
    move_mouse's nx/ny). DirectX Desktop Duplication captures the cursor as a hardware
    overlay — it never appears in `capture()`'s pixels — so this is how the phone learns
    where the pointer is at all, sent as its own message decoupled from video frames
    (docs/PROTOCOL.md "Cursor position")."""

    x: float
    y: float
    shape: str  # "arrow" | "text" | "hand" | "resize" | "wait" | "unknown"


@dataclass(frozen=True)
class ScreenElement:
    """One thing that is actually on screen, as the OS's own accessibility layer
    describes it — not as pixels.

    This is what makes the agent stop being blind. A coordinate click is a guess about
    what lives at (x, y); a `ScreenElement` is the OS stating that there is a control
    named "Settings", it is a button, it is here, and it can be activated. Everything
    above the portability boundary reasons about these, never about UI Automation, AT-SPI
    or the Accessibility API that produced them.

    Geometry is in PHYSICAL SCREEN PIXELS, the same space `screen_info()` reports and
    `move_mouse`'s normalized coordinates map into — so `center_normalized()` is always
    a valid argument to `click()`.

    `handle` is an OPAQUE, controller-private identity for this element (Windows uses the
    UIA RuntimeId), used only to hand the element back to `click_element_at` on the same
    controller. Nothing above `platform/` may interpret it, and it is deliberately not
    assumed to stay valid: an element can vanish between being listed and being clicked,
    which the controller reports as a failed click rather than pretending otherwise.
    """

    name: str  # the label a human reads ("Settings", "Save as...") — "" if unlabelled
    control_type: str  # normalized lowercase kind: "button", "edit", "menu item", ...
    left: int
    top: int
    right: int
    bottom: int
    enabled: bool = True
    visible: bool = True
    interactive: bool = False  # can be activated (invoked/toggled/selected/typed into)
    automation_id: str = ""  # stable programmatic id where the OS has one
    value: str = ""  # current text/value of an editable control, "" otherwise
    depth: int = 0  # nesting depth under the window root, for container heuristics
    handle: tuple[int, ...] = ()  # opaque controller-private identity (see docstring)

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)

    def center_normalized(self, screen: ScreenInfo) -> tuple[float, float]:
        """Center as 0..1 coordinates — directly usable with `click`/`move_mouse`."""
        cx, cy = self.center
        nx = 0.0 if screen.width <= 0 else min(1.0, max(0.0, cx / screen.width))
        ny = 0.0 if screen.height <= 0 else min(1.0, max(0.0, cy / screen.height))
        return nx, ny

    def label(self) -> str:
        """What to call this element when speaking or scoring it. Falls back to the
        control's own value, then its automation id — an unlabelled edit box holding
        "harry@example.com" is still identifiable, just not by a name."""
        return self.name or self.value or self.automation_id


@dataclass(frozen=True)
class ScreenSnapshot:
    """What `read_screen()` returns: the focused window plus its elements.

    Deliberately the FOREGROUND window rather than every window on the desktop. "What's
    on my screen" means the thing the user is looking at, and enumerating every top-level
    window costs multiples of the time while burying the answer — see
    `get_screen_elements`.
    """

    window_title: str
    elements: tuple[ScreenElement, ...]
    captured_at: float = 0.0
    truncated: bool = False  # enumeration hit its own hard cap; more elements existed


class PlatformController(ABC):
    """The contract every OS backend implements."""

    # ---- capability advertisement (feeds `pair.ok.capabilities`) ----
    @property
    @abstractmethod
    def os_name(self) -> str:
        """e.g. 'windows', 'linux', 'macos'."""

    # ---- screen ----
    @abstractmethod
    def screen_info(self) -> ScreenInfo:
        """Primary display resolution in pixels."""

    @abstractmethod
    def capture(self) -> Frame:
        """Grab one frame of the primary display (BGRA). SYNC — call in executor."""

    # ---- pointer ----
    @abstractmethod
    def move_mouse(self, nx: float, ny: float) -> None:
        """Move pointer to normalized (0..1) absolute position. SYNC — call in executor."""

    @abstractmethod
    def click(self, button: str, nx: float, ny: float) -> None:
        """Click at normalized position. button in {'left','right','middle'}."""

    @abstractmethod
    def get_cursor_position(self) -> CursorInfo:
        """Current pointer position (normalized 0..1) and shape. SYNC — call in executor.

        Needed because DirectX Desktop Duplication's captured frames never contain the
        cursor (hardware overlay) — the phone draws it as a separate overlay from this,
        never composited into frame pixels agent-side.
        """

    @abstractmethod
    def move_mouse_relative(self, dx: float, dy: float) -> None:
        """Move the pointer BY (dx, dy) from wherever it currently is — trackpad-style.

        `dx` is a fraction of screen WIDTH, `dy` a fraction of screen HEIGHT (same
        normalization convention as `move_mouse`'s nx/ny, applied to a delta). Unbounded
        input: implementations clamp the resulting *position* to the screen, never the
        delta itself. SYNC — call in executor.
        """

    @abstractmethod
    def mouse_down(self, button: str) -> None:
        """Press (and hold) a button at the pointer's current position."""

    @abstractmethod
    def mouse_up(self, button: str) -> None:
        """Release a button at the pointer's current position."""

    @abstractmethod
    def double_click(self, button: str) -> None:
        """Double-click at the pointer's current position."""

    @abstractmethod
    def scroll(self, dx: int, dy: int) -> None:
        """Scroll by wheel steps. Positive dy = content follows the finger toward later
        content (natural/touch-style scrolling) — see docs/PROTOCOL.md."""

    # ---- keyboard ----
    @abstractmethod
    def key(self, key: str, mods: list[str] | None = None) -> None:
        """Press a single key with optional modifiers (['ctrl','shift',...])."""

    @abstractmethod
    def type_text(self, text: str) -> None:
        """Type a unicode string, CHARACTER BY CHARACTER, verbatim.

        This is the channel for characters — every printable one, `@` and `€` included.
        It never consults a key vocabulary, because a character is not a key name; see
        `TextInput` in shared/protocol/messages.py for why the two are separate channels
        and what goes wrong when they are conflated.
        """

    # ---- releasing what is held ----
    def reset_input(self) -> None:
        """Release every button and modifier this controller may still be holding.

        Every other input primitive here ADDS state to the desktop: a press, a hold, a
        chord. Nothing takes it away if the message that would have — the `mouse_up`
        closing a drag, the release ending a chord — never arrives, which is exactly what
        a dropped socket or a phone put down mid-gesture produces. The symptom is a
        desktop that no longer responds sanely to anything: a held left button turns every
        later tap into a rubber-band selection, a held Ctrl turns every later letter into
        a shortcut. No amount of further input explains it, and until now the only way out
        was to touch the laptop.

        So this is idempotent and safe to call at any time: releasing a button that is not
        down is a no-op on every backend worth supporting. The portable part — the three
        mouse buttons — lives here so a future controller inherits it for free; anything
        OS-specific (which modifier keys exist, and how to release them) belongs in the
        override. SYNC — call in executor.
        """
        for button in ("left", "right", "middle"):
            self.mouse_up(button)

    # ---- apps (OS-specific) ----
    @abstractmethod
    def launch_app(self, name: str) -> bool:
        """Launch/focus an application by human name. Returns success.

        This is the OS's own best-effort resolution (aliases, then whatever catalog it
        keeps, then the literal string). The engine normally resolves a spoken name to
        a concrete `AppEntry` FIRST — see `app_catalog`/`launch_app_target` and
        engine/app_resolver.py — and only falls back to this when it has nothing better.
        """

    def app_catalog(self) -> tuple[AppEntry, ...]:
        """Every application this OS can launch, for fuzzy matching a spoken name
        against real installed software rather than guessing.

        Default: empty — a controller that can't enumerate installed apps degrades to
        `launch_app`'s own resolution, which is exactly what happened before this
        existed. Windows overrides it (App Paths registry + Start Menu shortcuts +
        `shell:AppsFolder`, the last of which is the only place Microsoft Store/UWP apps
        appear at all). SYNC and potentially slow — call in executor; implementations
        should cache.
        """
        return ()

    def launch_app_with_args(self, entry: AppEntry, arguments: str) -> bool:
        """Launch `entry` passing `arguments` to it — a browser and a URL, in practice.

        Takes the whole `AppEntry` rather than a bare target because whether a given
        target can accept arguments at all is a property of how it was discovered (see
        `AppEntry.exec_target`), and only the controller that produced it knows that.
        Returns False when this app can't be given arguments, so the caller can say so
        instead of launching it argument-less and reporting success for something that
        didn't happen.

        Default: pass the target straight through to `launch_app_target`, correct for
        any controller whose targets are plain executables.
        """
        return self.launch_app_target(entry.exec_target or entry.target)

    def launch_app_target(self, target: str) -> bool:
        """Launch a resolved `AppEntry.target` (see `app_catalog`). Returns success.

        Default: treat the target as a name and go through `launch_app`, which is
        correct for any controller whose targets are just paths/names. Windows overrides
        it because a Store app's target is an AppUserModelID that needs launching
        through the shell's apps namespace, not as a file.
        """
        return self.launch_app(target)

    # ---- screen understanding (OS accessibility layer) ----
    def get_screen_elements(self, *, max_elements: int = 400) -> tuple[ScreenElement, ...]:
        """Everything the OS's accessibility layer reports for the FOREGROUND window.

        This is raw enumeration, NOT a curated answer: it returns containers, decorative
        panes, duplicates and static text alongside the handful of controls anyone cares
        about, because deciding which of those matter is a policy question that belongs
        above the portability boundary (engine/screen_context.py) and must be identical
        on every OS. The controller's only job is to report faithfully and quickly.

        `max_elements` is a hard safety cap on a pathological tree (a spreadsheet with
        50,000 cells), not the filtering cap — see engine/screen_context.py for that.

        Default: empty, meaning "this OS backend can't see the screen semantically".
        Callers must treat that as "no information", never as "the screen is empty".
        SYNC and slow-ish (~100-300ms on Windows) — call in executor.
        """
        return ()

    def foreground_window_title(self) -> str:
        """Title of the window that currently has focus, or "" if unavailable."""
        return ""

    def read_screen(self, *, max_elements: int = 400) -> ScreenSnapshot:
        """The focused window's title plus its elements, in one call.

        Concrete (not abstract) and composed from the two methods above, so any
        controller that can enumerate elements gets `read_screen` for free and there is
        exactly one definition of what a snapshot is.
        """
        import time as _time

        elements = self.get_screen_elements(max_elements=max_elements)
        return ScreenSnapshot(
            window_title=self.foreground_window_title(),
            elements=elements,
            captured_at=_time.time(),
            truncated=len(elements) >= max_elements,
        )

    # ---- targeted lookup (the same accessibility layer, asked a narrower question) ----
    def find_elements(
        self,
        *,
        control_types: tuple[str, ...] = (),
        name_contains: str = "",
        within: ScreenElement | None = None,
        limit: int = 50,
    ) -> tuple[ScreenElement, ...]:
        """The elements matching a NARROW description, without enumerating the window.

        This exists because `get_screen_elements` is the wrong tool for driving a
        specific application, and the measurement is not close. WhatsApp Desktop is a
        WebView2 hosting web.whatsapp.com, and its accessibility tree — the whole chat
        list, every loaded message — is **14,065 elements**: one full enumeration takes
        **~21 seconds** on this machine, against ~0.12s for an ordinary window. Three of
        those per send is a minute of the user waiting, and no amount of filtering above
        the boundary helps, because the cost is the tree walk itself, before anything is
        filtered.

        The same UI Automation layer answers a targeted question in **0.07s**, and a
        scoped one ("the items inside this search-results container") in **0.11s**,
        because it stops at the first match / never leaves the subtree. So a GUI driver
        asks for what it needs (`messaging/whatsapp.py`) instead of asking for everything
        and picking.

        `within` scopes the search to that element's subtree — it must be an element this
        same controller returned recently, exactly like `click_element_at`'s contract,
        and a stale one yields no matches rather than an error. `control_types` are the
        normalized lowercase names `ScreenElement.control_type` uses; `name_contains` is
        a case-insensitive substring. Both empty means "everything in scope", which is
        only sensible together with `within`.

        Default: empty — a controller with no accessibility layer finds nothing, which
        callers must treat as "no information", never as "it isn't there".
        SYNC — call in executor.
        """
        return ()

    def find_element(
        self,
        *,
        control_types: tuple[str, ...] = (),
        name_contains: str = "",
        within: ScreenElement | None = None,
    ) -> ScreenElement | None:
        """The FIRST element matching `find_elements`' description, or None.

        Separate from `find_elements` because the underlying accessibility APIs can stop
        walking at the first hit, which is where the 0.07s above comes from — asking for
        one thing and taking `[0]` of everything are not the same operation.
        """
        found = self.find_elements(
            control_types=control_types, name_contains=name_contains, within=within, limit=1
        )
        return found[0] if found else None

    def focus_element(self, element: ScreenElement) -> bool:
        """Give `element` KEYBOARD focus, so the next keystrokes go into it.

        Distinct from `click_element_at`, and the distinction is not academic: that method
        prefers the element's own invoke/toggle pattern precisely because it is immune to
        what is painted on top — but invoking a text field is not the same as putting the
        caret in it. Measured failure: the Windows file picker's "File name:" edit accepted
        a pattern invocation, reported success, and kept focus in the file LIST, so a typed
        path went into the list's type-ahead search and the dialog never accepted the file.

        Anything that is about to TYPE calls this; anything that is about to ACTIVATE calls
        `click_element_at`. Default: a coordinate click at the element's centre, which is
        how a person would focus it. SYNC — call in executor.
        """
        return self.click_element_at_coordinates(element)

    def click_element_at_coordinates(self, element: ScreenElement) -> bool:
        """A plain coordinate click at `element`'s centre, with no pattern shortcut.

        Separated out so `focus_element` and `click_element_at`'s fallback share one
        definition, and so a controller that overrides the pattern-preferring click can
        still reach the unadorned one.
        """
        if element.width <= 0 or element.height <= 0:
            return False
        screen = self.screen_info()
        cx, cy = element.center
        if not (0 <= cx < screen.width and 0 <= cy < screen.height):
            return False
        self.click("left", *element.center_normalized(screen))
        return True

    # ---- windows ----
    def focus_window(self, title: str) -> bool:
        """Bring the window whose title matches `title` to the foreground, restoring it
        if minimized. Returns whether it is ACTUALLY foreground afterwards.

        Needed because launching an app is not the same as being able to drive it.
        Measured on this machine: activating WhatsApp's AppUserModelID reports success
        and the window really does exist — and it stays behind the browser, so every
        subsequent keystroke would have gone to Chrome. Anything that types into an
        application has to be able to say "this window is in front" as a fact rather
        than an assumption, and to fail honestly when it can't get it there (Windows
        refuses foreground changes to a process that doesn't own the foreground).

        An exact (case-insensitive) title match is preferred over a substring one, which
        is what keeps "WhatsApp" the desktop app from resolving to a browser window that
        happens to be showing WhatsApp Web — both are open on this machine.

        Default: not supported. SYNC — call in executor.
        """
        return False

    def click_element_at(self, element: ScreenElement) -> bool:
        """Click/activate a SPECIFIC element previously returned by
        `get_screen_elements`. Returns whether it actually happened.

        Default: a plain coordinate click at the element's center, which is correct for
        any controller whose enumeration reports real screen geometry — the caller has
        already done the hard part (deciding WHICH element), so no OS-specific machinery
        is required to carry it out. Windows overrides this to prefer the element's own
        UI Automation invoke/toggle/select pattern, which is immune to a popup or overlay
        having moved on top of those coordinates in the meantime, and falls back to this
        same coordinate click when no such pattern exists.

        A degenerate/offscreen rectangle is refused rather than clamped into a click
        somewhere arbitrary.

        To put the CARET in a text field, use `focus_element` instead — invoking a field
        is not the same as focusing it, and the difference has bitten (see that method).
        """
        return self.click_element_at_coordinates(element)

    # ---- semantic GUI (OS-specific; may be a no-op fallback on some OSes) ----
    def click_element(self, description: str) -> bool:
        """Best-effort click on a UI element identified semantically (e.g. a button
        labelled 'Download'). Default: not supported → return False so the engine can
        fall back to coordinate/vision clicking. Windows overrides this via UI Automation.
        """
        return False

    # ---- folders vs. apps (Phase 4 fix — see windows.py's module docstring) ----
    def resolve_known_folder(self, name: str) -> str | None:
        """Resolves a common folder alias (e.g. 'downloads', 'my documents', 'the
        desktop folder') to its REAL filesystem path on this OS/user account, or
        `None` if `name` isn't a recognized alias.

        This exists so a spoken "open my downloads folder" never has to be guessed at
        as an app name (there is no app called "downloads folder") or as a hardcoded
        path (which is wrong on this very machine — OneDrive redirects Documents/
        Desktop/Pictures away from the classic `C:\\Users\\<user>\\Documents`-style
        path). Callers (engine/fast_path.py, tools/filesystem.py) try this BEFORE
        treating a string as either an app name or a literal path. Default: not
        supported. Windows overrides this via `SHGetKnownFolderPath`.
        """
        return None

    # ---- run at login (OS-specific; how autostart is registered varies wildly) ----
    def set_run_at_startup(self, enabled: bool, command: str = "") -> bool:
        """Register (or remove) `command` to run when this user logs in. Returns success.

        Here because of `engine/triggers.py`: "message me when my computer starts" cannot
        fire at all unless the agent is running when the computer starts, and an agent
        that quietly never fires is worse than one that says it isn't set up. Every OS
        does this differently (a registry key, a .desktop file, a launch agent), which is
        exactly the kind of thing this boundary exists for.

        Default: not supported — a controller that can't register autostart says so, and
        the entrypoint tells the user what to do by hand instead of implying it worked.
        """
        return False

    def runs_at_startup(self) -> bool:
        """Whether this agent is currently registered to run at login. Default: False,
        which on a controller without support means "not registered", not "unknown" —
        callers pair it with `set_run_at_startup`'s return value to tell those apart."""
        return False

    def resolve_app_alias(self, name: str) -> str | None:
        """An EXACT curated alias for a spoken app phrase -> a launch target, or None.

        Curated shell aliases ("file explorer", "command prompt", "calculator") are things
        this OS can launch that are not necessarily in any installed-app catalog. They are
        exact, so they belong ABOVE fuzzy matching in the ladder — and the bug that
        motivated exposing them separately is an ordering one: `tools/apps.py` only ever
        consulted the controller's own resolution when the catalog matched NOTHING, so a
        phrase that fuzzy-matched something irrelevant became an ambiguous question and
        the exact answer sitting in the alias table was never reached.

        Returns a target for `launch_app_target`. Default: no aliases.
        """
        return None

    # ---- system locations and drives (see engine/shell_targets.py for the policy) ----
    def list_drives(self) -> tuple[DriveInfo, ...]:
        """Every mounted volume, enumerated live. SYNC — call in executor.

        Live enumeration is the whole point: "open local disk E" can only be answered
        correctly by asking the OS which letters exist and what they are called. Default:
        empty, which callers must treat as "this backend can't enumerate drives", never
        as "there are no drives".
        """
        return ()

    def open_shell_location(self, location_id: str) -> bool:
        """Open a named SYSTEM location — This PC, the Recycle Bin, a Settings page.

        `location_id` is one of `engine/shell_targets.py`'s stable identifiers
        ("this_pc", "recycle_bin", "settings_bluetooth", ...), NOT an OS-specific target.
        That split is the portability boundary doing its job: the engine decides the user
        asked for This PC, and only this layer knows that means
        `explorer.exe shell:MyComputerFolder` on Windows and something else elsewhere.

        These are not applications and must never be resolved as if they were — a
        fuzzy match against the installed-app catalog is what turned "this pc" into an
        ambiguous question and "local disk f" into "Local Security Policy". Returns
        whether it actually opened. Default: not supported.
        """
        return False

    def supported_shell_locations(self) -> frozenset[str]:
        """Which `open_shell_location` ids this controller can actually open.

        Lets the engine say "I can't open Disk Management on this machine" instead of
        trying and reporting a generic failure. Default: none.
        """
        return frozenset()

    # ---- volume (OS-specific; absolute level is not universally available) ----
    def set_volume(self, percent: float) -> bool:
        """Sets system output volume to an absolute level, 0-100. Returns False if
        absolute volume control isn't available on this OS/backend — callers must not
        assume this always succeeds, and must decline/report failure honestly rather
        than falling back to something that mis-targets the request (e.g. never treat
        "80" as part of an app name). Default: not supported. Windows overrides this
        via the Core Audio `IAudioEndpointVolume` COM interface.
        """
        return False
