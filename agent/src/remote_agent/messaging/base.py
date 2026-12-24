"""The contract a messaging app implements — no app, OS, or UI vocabulary in here.

Every method is a STEP, and every step reports whether it actually happened rather than
whether it was attempted. That shape is deliberate and is what the rest of the feature is
built on:

  * `flow.py` can name the step that failed ("I found the contact but couldn't open the
    conversation") instead of a generic failure, which is the difference between a user
    knowing to retry and a user not knowing what the agent did;
  * a workflow containing a send can report which step of which command stopped it;
  * and `verify_sent` exists as its own step because "we clicked Send" is not evidence
    that a message was sent. The launch_app lesson (`platform/windows.py`: a
    fire-and-forget `start` that reported success while Windows popped its own error
    dialog) applies with much higher stakes here.

All methods are SYNC — they drive the OS through `PlatformController`, whose calls are
sync by contract — and MUST be invoked through `loop.run_in_executor` (agent/CLAUDE.md).
`flow.py` is the async half and does exactly that.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from ..platform.base import ScreenElement


class Availability(str, Enum):
    """Why an app can or cannot be driven right now. Four distinct answers because they
    need four different things from the user, and collapsing them into "it didn't work"
    is what makes an assistant feel broken rather than honest."""

    READY = "ready"
    NOT_INSTALLED = "not_installed"  # nothing to launch — the user must install it
    NOT_RUNNING = "not_running"  # installed, but no window we could bring up
    NOT_SIGNED_IN = "not_signed_in"  # a window, showing a login/QR screen
    UNKNOWN = "unknown"  # we couldn't tell — never treated as READY


@dataclass(frozen=True)
class AppState:
    availability: Availability
    detail: str = ""  # a sentence the user can act on, already phrased for speaking

    @property
    def ready(self) -> bool:
        return self.availability is Availability.READY


@dataclass(frozen=True)
class Contact:
    """One person/chat the app offered as a match.

    `name` is what gets scored and what the confirmation shows. `detail` is whatever the
    app displays alongside it (a phone number, a group description) — never scored, but
    shown in the confirmation, because two contacts with the same name are distinguished
    by exactly that and by nothing else.

    `element` is the on-screen row to activate to open the conversation. It is opaque
    above `messaging/` and may be `None` for an app that opens a conversation some other
    way, which is why `open_conversation` takes the whole `Contact` rather than the
    element.
    """

    name: str
    detail: str = ""
    element: ScreenElement | None = None

    def described(self) -> str:
        return f"{self.name} ({self.detail})" if self.detail else self.name


@dataclass(frozen=True)
class StepResult:
    """One step's honest outcome. `detail` is written to be spoken, not logged."""

    ok: bool
    step: str  # short stable id: "focus", "search", "open_conversation", "attach", ...
    detail: str = ""

    def __bool__(self) -> bool:
        return self.ok


@dataclass(frozen=True)
class SendOutcome:
    """What a whole send did.

    `sent` and `verified` are separate on purpose. `sent` means every step through
    clicking Send reported success; `verified` means the message was afterwards FOUND in
    the conversation. A send that is `sent=True, verified=False` is a real state — the
    click worked and the confirmation could not be read back — and saying so is the only
    honest option. It must never be reported as a clean success, and it must never be
    reported as a failure either, since the message may well have gone.
    """

    sent: bool
    verified: bool
    detail: str
    failed_step: str = ""
    completed_steps: tuple[str, ...] = ()


class MessagingApp(ABC):
    """One messaging application, driven through the accessibility layer.

    Implementations hold a `PlatformController` and nothing else stateful beyond what
    they need to walk their own UI. They are constructed per command (cheap) rather than
    kept alive, because the UI they describe is not theirs to cache — a window can be
    closed, moved, or logged out between two commands.
    """

    #: What to call this app when speaking to the user ("WhatsApp").
    display_name: str = ""

    @abstractmethod
    def check(self) -> AppState:
        """Is this app installed and usable? Must not launch anything — this is the
        question `flow.py` asks BEFORE deciding whether a send is possible at all, so
        that "WhatsApp isn't installed" is said before a file is resolved and a
        confirmation is put in front of the user."""

    @abstractmethod
    def open(self) -> StepResult:
        """Bring the app up and give it focus. `ok` means the window is FOREGROUND — not
        that a launch was requested — because every later step types into whatever
        happens to be in front."""

    @abstractmethod
    def find_contacts(self, query: str, *, limit: int = 8) -> list[Contact]:
        """Contacts/chats the app itself offers for `query`, best-first as the app
        ordered them.

        Deliberately returns CANDIDATES and does no deciding: which one the user meant is
        `flow.py`'s call, under `engine/matching.py`'s confidence rule — the same rule
        that refuses to choose between Teams and Steam. An implementation that picked one
        here would be a second, unaudited matcher inside the most dangerous action in the
        system.
        """

    @abstractmethod
    def open_conversation(self, contact: Contact) -> StepResult:
        """Open `contact`'s conversation. `ok` means the app is showing THAT
        conversation, verified against the app's own UI, not that a row was clicked."""

    @abstractmethod
    def send_text(self, text: str) -> StepResult:
        """Type `text` into the open conversation and send it."""

    @abstractmethod
    def send_file(self, path: Path) -> StepResult:
        """Attach `path` to the open conversation and send it."""

    @abstractmethod
    def verify_sent(self, needle: str) -> bool:
        """Is `needle` (the message text, or the attached file's name) now visible in the
        open conversation? Read back from the app's own UI, after the send."""

    def close_transient_ui(self) -> None:
        """Best-effort cleanup after a failure — dismiss a menu or dialog this driver
        opened, so a failed send doesn't leave the user's app in a half-driven state.
        Default: nothing to clean up."""
        return
