"""WhatsApp Desktop, driven through the accessibility layer.

Everything here was written against the real application on this machine rather than
guessed, because every guess in a GUI driver is a click somewhere the developer never
looked. What the probing found, and what each finding forced:

**It is a WebView2 around web.whatsapp.com.** The window is titled exactly `WhatsApp`,
and its accessibility tree is the entire web app: **14,065 elements** — every chat in the
list, every loaded message. A single full `get_screen_elements()` enumeration measured
**~21 seconds**. So this driver never enumerates: every lookup is a targeted
`find_element`/`find_elements` (`PlatformController`, added for exactly this), which the
same UI Automation layer answers in **0.07-0.25s**. The one cost that survives is a MISS:
a targeted lookup that matches nothing still walks the whole tree, ~9s. That is why the
lookups below are ordered cheapest-and-most-likely first, and why `_find_search_box`
prefers "the first edit control" over a name match when the name is unavailable.

**Launching it does not focus it.** Activating its AppUserModelID honestly reports
success and the window really appears — behind the browser. Every keystroke would have
gone to Chrome. Hence `PlatformController.focus_window`, and hence `_ensure_focus()`
being re-checked before every step that types, not once at the start.

**Focus can be taken away mid-sequence.** Observed live: Chrome pulled itself in front
between enumerating and clicking. A driver that assumed its window stayed in front would
have typed a contact's name into a web page — and, in the worst ordering, a message into
the wrong window. So focus is re-asserted and re-verified between steps, and a step that
cannot get focus back fails instead of continuing blind.

**A browser window titled "WhatsApp" is also open here.** `focus_window` prefers an exact
title match, which is what distinguishes the desktop app from a tab showing WhatsApp Web.

**Search returns messages as well as chats.** The results list is sectioned — a row named
`Chats`, then chats; `Contacts`, then contacts; `Messages`, then messages whose BODY
matched. A row under `Messages` is not a person named after the query ("Sample Person
Yesterday Connor" is Sample Person, who once wrote the word Connor), and opening it would
open the wrong conversation entirely. `_parse_results` stops at the `Messages` header —
this is the single most consequential line in the file.

**Rows repeat and carry noise.** The same chat appears up to three times, and its name
arrives as `"Connor Mate IT Grp 03/09/2024 Hi there. Ohh i didn't know..."` — name, then
timestamp, then a message preview. `_contact_name` cuts at the first timestamp and
`_parse_results` de-duplicates, so the confidence rule sees one candidate per person
rather than three near-identical ones that would make every match look ambiguous.

The composer's own label is the verification for "am I in the right conversation": it
reads `Type a message to <contact>`. That is the app stating which chat is open, which
is far stronger evidence than "we clicked a row that said that name".
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path

from ..platform.base import PlatformController, ScreenElement
from .base import AppState, Availability, Contact, MessagingApp, StepResult

log = logging.getLogger(__name__)

WINDOW_TITLE = "WhatsApp"
CATALOG_NAMES = ("whatsapp",)  # how the app appears in PlatformController.app_catalog()

# --- UI labels, as this build of WhatsApp actually reports them -------------------
_SEARCH_PLACEHOLDER = "Search or start"  # "Search or start a new chat"
_RESULTS_CONTAINER = "Search results"  # reported as "Search results."
# The composer is named "Type a message to <contact>" — EXCEPT that the "to <contact>"
# half is not always present (measured: the self-chat's composer reads plain "Type a
# message" once it has been interacted with). So there are two constants, used for two
# different jobs, and conflating them was a real bug: the guard that stops this driver
# typing into the message box missed the short form and put a contact's name in front of
# the person being messaged.
_COMPOSER_NAME = "Type a message"  # identifies the composer — used to AVOID it
_COMPOSER_PREFIX = "Type a message to"  # names the open chat — used to VERIFY it
# Where WhatsApp's chat search lives, as a fraction of the screen: the left panel, near
# the top. Used to identify the field when its placeholder name is unavailable.
_SEARCH_PANEL_MAX_X = 0.5
_SEARCH_PANEL_MAX_Y = 0.4
_ATTACH_BUTTON = "Attach"
_DOCUMENT_MENU_ITEM = "Document"
_SEND_BUTTON = "Send"
_ROW_TYPES = ("data item", "list item")
_FILE_DIALOG_TITLE = "Open"
_FILE_NAME_FIELD = "File name"
_FILE_DIALOG_ACCEPT = "Open"

# Result-list section headers. Rows are collected under the first two and ABANDONED at
# "Messages" — a message whose text contains the query is not a contact (docstring).
_CONTACT_SECTIONS = frozenset({"chats", "contacts", "groups", "channels"})
_STOP_SECTIONS = frozenset({"messages", "status", "updates"})

# Signs the app is showing a login screen rather than a signed-in session.
_SIGNED_OUT_MARKERS = ("Steps to log in", "Log in with phone number", "Link a device")

# --- timings ---------------------------------------------------------------------
# Generous rather than tight: these are one-off costs inside a command the user has
# already been told is running, and a too-short wait here doesn't fail fast, it clicks
# something that hasn't finished rendering.
_FOCUS_SETTLE_S = 0.4
_SEARCH_DEBOUNCE_S = 1.0  # WhatsApp debounces its own search-as-you-type
_SEARCH_RESULTS_TIMEOUT_S = 8.0  # then POLL for the results — see `find_contacts`
_SEARCH_SETTLE_S = 0.5
_CONVERSATION_OPEN_S = 1.2
_CONVERSATION_VERIFY_S = 6.0
_MENU_OPEN_S = 1.0
_DIALOG_TIMEOUT_S = 8.0
_ATTACH_PREVIEW_TIMEOUT_S = 15.0
_SEND_SETTLE_S = 2.0
_POLL_INTERVAL_S = 0.3

# A timestamp/date is where a chat row's NAME ends and its metadata begins.
_TIMESTAMP_RE = re.compile(
    r"\s+(?:"
    r"\d{1,2}:\d{2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?"  # 1:49 pm
    r"|\d{1,2}/\d{1,2}/\d{2,4}"  # 03/09/2024
    r"|\d{1,2}\s+\w{3,9}\s+\d{4}"  # 3 September 2024
    r"|yesterday|today"
    r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday"
    r")\b",
    re.IGNORECASE,
)
# Trailing badges WhatsApp appends to a row's name.
_ROW_NOISE_RE = re.compile(
    r"\s*(?:\d+\s+unread\s+messages?|unread\s+message|pinned\s+chat|muted\s+chat|"
    r"archived|draft)\s*$",
    re.IGNORECASE,
)


class WhatsAppDesktop(MessagingApp):
    """`MessagingApp` for the WhatsApp Desktop application on this machine."""

    display_name = "WhatsApp"

    def __init__(self, controller: PlatformController) -> None:
        self._controller = controller

    # ---- availability --------------------------------------------------------

    def check(self) -> AppState:
        """Installed? Signed in? Answered without launching anything.

        A window that is already open is the strongest evidence available, so it is
        checked first and also lets the sign-in check run. With no window, the app
        catalog answers "installed" — which is genuinely all that is knowable without
        starting it, and is reported as such rather than as READY.
        """
        title = self._controller.foreground_window_title()
        if WINDOW_TITLE.lower() in title.lower() and self._looks_signed_out():
            return AppState(
                Availability.NOT_SIGNED_IN,
                "WhatsApp is open but not signed in — it's showing the link-a-device "
                "screen, so I can't send anything from it.",
            )

        if not self._installed():
            return AppState(
                Availability.NOT_INSTALLED,
                "I can't find WhatsApp on this computer.",
            )
        return AppState(Availability.READY)

    def _installed(self) -> bool:
        catalog = self._controller.app_catalog()
        return any(entry.name.strip().lower() in CATALOG_NAMES for entry in catalog)

    def _looks_signed_out(self) -> bool:
        for marker in _SIGNED_OUT_MARKERS:
            if self._controller.find_element(name_contains=marker) is not None:
                return True
        return False

    # ---- opening -------------------------------------------------------------

    def open(self) -> StepResult:
        """Focus an existing window, launching the app first only if there isn't one.

        Launch-then-focus rather than launch-and-hope: the launch reports success while
        the window stays behind the browser (module docstring), so the focus check is
        what actually decides whether this step succeeded.
        """
        if self._controller.focus_window(WINDOW_TITLE):
            time.sleep(_FOCUS_SETTLE_S)
            return self._after_focus()

        entry = next(
            (e for e in self._controller.app_catalog()
             if e.name.strip().lower() in CATALOG_NAMES),
            None,
        )
        if entry is None:
            return StepResult(False, "open", "I can't find WhatsApp on this computer.")

        if not self._controller.launch_app_target(entry.target):
            return StepResult(False, "open", "WhatsApp wouldn't start.")

        deadline = time.monotonic() + _DIALOG_TIMEOUT_S
        while time.monotonic() < deadline:
            if self._controller.focus_window(WINDOW_TITLE):
                time.sleep(_FOCUS_SETTLE_S)
                return self._after_focus()
            time.sleep(_POLL_INTERVAL_S)
        return StepResult(
            False, "open",
            "WhatsApp started but I couldn't bring its window to the front, so I stopped "
            "rather than typing into whatever was there instead.",
        )

    def _after_focus(self) -> StepResult:
        if self._looks_signed_out():
            return StepResult(
                False, "open",
                "WhatsApp is open but not signed in, so I can't send anything from it.",
            )
        return StepResult(True, "open")

    def _ensure_focus(self, step: str) -> StepResult:
        """Re-assert focus before a step that types. See the module docstring: focus was
        observed being taken away mid-sequence by another application."""
        title = self._controller.foreground_window_title()
        if WINDOW_TITLE.lower() == title.strip().lower():
            return StepResult(True, step)
        if self._controller.focus_window(WINDOW_TITLE):
            time.sleep(_FOCUS_SETTLE_S)
            return StepResult(True, step)
        return StepResult(
            False, step,
            f"WhatsApp lost focus to '{title}' and I couldn't get it back, so I stopped.",
        )

    # ---- contact search ------------------------------------------------------

    def find_contacts(self, query: str, *, limit: int = 8) -> list[Contact]:
        focused = self._ensure_focus("search")
        if not focused:
            log.info("contact search abandoned: %s", focused.detail)
            return []

        box = self._find_search_box()
        if box is None:
            log.info("contact search abandoned: no search field found")
            return []

        if not self._controller.focus_element(box):
            log.info("contact search abandoned: couldn't focus the search field")
            return []
        time.sleep(_FOCUS_SETTLE_S)

        # Select-all then type: the field may hold a previous query, and WhatsApp does
        # not clear it on its own. Verified: with text in it the field loses its NAME
        # entirely, which is also why `_find_search_box` can't rely on the placeholder.
        self._controller.key("a", ["ctrl"])
        self._controller.type_text(query)
        time.sleep(_SEARCH_DEBOUNCE_S)

        rows = self._poll_for_results(query)
        if rows is None:
            return []
        contacts = _parse_results(rows, limit=limit)
        log.info("whatsapp search %r -> %d contact(s): %s",
                 query, len(contacts), [c.name for c in contacts])
        return contacts

    def _poll_for_results(self, query: str) -> tuple[ScreenElement, ...] | None:
        """Wait for the results list to actually contain something, then read it.

        A single fixed sleep was not enough, and the failure was silent rather than
        loud: live testing produced a search that returned zero candidates 2.0s after
        typing and the full list moments later, because WhatsApp had spent the window
        re-rendering after being brought to the front (11.9s to focus on that run). Zero
        candidates then reads as "you have no contact by that name" — a confident wrong
        answer about somebody's contact list.

        So the container and its rows are polled until both exist, and a short settle
        follows so a half-rendered list isn't read as the whole one. A genuine no-match
        still ends here, just after the timeout rather than before the render.
        """
        deadline = time.monotonic() + _SEARCH_RESULTS_TIMEOUT_S
        while time.monotonic() < deadline:
            container = self._controller.find_element(name_contains=_RESULTS_CONTAINER)
            if container is not None:
                rows = self._controller.find_elements(
                    control_types=_ROW_TYPES, within=container, limit=60
                )
                if rows:
                    time.sleep(_SEARCH_SETTLE_S)
                    container = (
                        self._controller.find_element(name_contains=_RESULTS_CONTAINER)
                        or container
                    )
                    return self._controller.find_elements(
                        control_types=_ROW_TYPES, within=container, limit=60
                    )
            time.sleep(_POLL_INTERVAL_S)

        log.info("contact search: no results rendered for %r within %.0fs",
                 query, _SEARCH_RESULTS_TIMEOUT_S)
        return None

    def _find_search_box(self) -> ScreenElement | None:
        """The chat search field, identified positively or not at all.

        Two lookups, cheapest first — see the comments below for why that order is a
        latency decision rather than a stylistic one. Neither is a guess: this returns a
        field it can argue IS the search box, or None. There is deliberately no "use
        whatever edit box is around" path, because the thing on the other side of that
        mistake is the message composer of an open conversation.
        """
        # Cheapest first, and here that is also the most general. "The first edit control"
        # costs 0.06s whether it matches or not; a NAME lookup that misses costs ~5.8s,
        # because a miss walks the whole 14,000-element tree (module docstring). The
        # placeholder name is also absent exactly when the field holds a previous query,
        # which is the common state after any earlier search — so paying for the name
        # lookup first would mean paying 5.8s in the ordinary case.
        box = self._identify_search_box_by_position()
        if box is not None:
            return box

        # The first edit was the composer, so the search box is elsewhere in tree order.
        # Now the name lookup is worth its cost, because it is the only thing left.
        box = self._controller.find_element(
            control_types=("edit",), name_contains=_SEARCH_PLACEHOLDER
        )
        if box is not None:
            return box

        log.info("search field could not be identified — declining to type anywhere")
        return None

    def _identify_search_box_by_position(self) -> ScreenElement | None:
        """The first edit control, if it really is the chat search field.

        The placeholder is the field's name, and it disappears the moment the field holds
        text — which it does after any previous search. So the field is identified by
        WHERE it is instead: first edit in tree order, not the composer, and sitting in
        the top-left panel where WhatsApp's chat search lives.

        Positive identification rather than a fallback guess, and the distinction matters:
        with a conversation open the first edit in tree order is sometimes the message
        COMPOSER (measured at 843,1001 against the search box's 179,154), and typing a
        contact's name into it puts a search query in front of the person being messaged.
        Both tests have to pass; if they don't, this returns None.
        """
        first_edit = self._controller.find_element(control_types=("edit",))
        if first_edit is None:
            log.info("search field not found: no edit control at all")
            return None
        if first_edit.name.startswith(_COMPOSER_NAME):
            log.info("search field not found: the only edit found is the composer")
            return None

        screen = self._controller.screen_info()
        in_left_panel = first_edit.left < screen.width * _SEARCH_PANEL_MAX_X
        near_the_top = first_edit.top < screen.height * _SEARCH_PANEL_MAX_Y
        if not (in_left_panel and near_the_top):
            log.info("search field not found: the first edit is at (%d, %d), outside the "
                     "search panel", first_edit.left, first_edit.top)
            return None
        log.info("search field identified by position (%d, %d), value=%r",
                 first_edit.left, first_edit.top, first_edit.value)
        return first_edit

    # ---- conversation --------------------------------------------------------

    def open_conversation(self, contact: Contact) -> StepResult:
        """Open `contact`'s chat and CONFIRM the app agrees which chat is open.

        The confirmation is the composer's own label ("Type a message to <name>"). Without
        it this step could only report that a row was clicked, which is not the same
        claim — a mis-click, a shifted list, or a row that vanished while the results
        re-rendered all produce a successful click on the wrong conversation.
        """
        if contact.element is None:
            return StepResult(False, "open_conversation",
                              f"I couldn't work out how to open the chat with {contact.name}.")

        focused = self._ensure_focus("open_conversation")
        if not focused:
            return focused

        if not self._controller.click_element_at(contact.element):
            return StepResult(False, "open_conversation",
                              f"I couldn't open the chat with {contact.name}.")
        time.sleep(_CONVERSATION_OPEN_S)

        # Wait for the NAMED form specifically. The composer can appear before its label
        # says which chat it belongs to, and an unnamed composer is not evidence about
        # which conversation is open — which is the only thing this step is here to
        # establish.
        composer = self._wait_for(
            lambda: self._named_composer(), timeout=_CONVERSATION_VERIFY_S
        )
        if composer is None:
            if self._composer() is None:
                return StepResult(
                    False, "open_conversation",
                    f"I clicked {contact.name} but WhatsApp didn't open a conversation I "
                    f"could type into.",
                )
            return StepResult(
                False, "open_conversation",
                f"WhatsApp opened a conversation but wouldn't tell me whose it is, so I "
                f"stopped rather than sending to a chat I couldn't confirm was "
                f"{contact.name}'s.",
            )
        opened = composer.name[len(_COMPOSER_PREFIX):].strip()
        if not _same_conversation(opened, contact.name):
            return StepResult(
                False, "open_conversation",
                f"I meant to open {contact.name} but WhatsApp opened {opened or 'something else'} "
                f"— stopping rather than sending to the wrong chat.",
            )
        return StepResult(True, "open_conversation", opened)

    def _named_composer(self) -> ScreenElement | None:
        """The composer, only if its label names the chat ("Type a message to X")."""
        composer = self._controller.find_element(
            control_types=("edit",), name_contains=_COMPOSER_PREFIX
        )
        return composer if composer is not None else None

    def _composer(self) -> ScreenElement | None:
        """The message box of the open conversation, in either of its naming states."""
        return self._controller.find_element(
            control_types=("edit",), name_contains=_COMPOSER_NAME
        )

    # ---- sending -------------------------------------------------------------

    def send_text(self, text: str) -> StepResult:
        focused = self._ensure_focus("send_text")
        if not focused:
            return focused

        composer = self._composer()
        if composer is None:
            return StepResult(False, "send_text", "I couldn't find the message box.")
        if not self._controller.focus_element(composer):
            return StepResult(False, "send_text", "I couldn't focus the message box.")
        time.sleep(_FOCUS_SETTLE_S)

        # Focus is re-checked between focusing the box and typing into it, because this
        # is the exact window where losing it means typing a message into another app.
        focused = self._ensure_focus("send_text")
        if not focused:
            return focused

        self._controller.type_text(text)
        time.sleep(_FOCUS_SETTLE_S)
        self._controller.key("enter")
        time.sleep(_SEND_SETTLE_S)
        return StepResult(True, "send_text")

    def send_file(self, path: Path) -> StepResult:
        """Attach → Document → the Windows file dialog → Send.

        Four separate UI surfaces, each of which can fail on its own, so each is checked
        rather than assumed. The file dialog is a different WINDOW, which is why focus is
        tracked by title through this sequence instead of being taken for granted.
        """
        focused = self._ensure_focus("attach")
        if not focused:
            return focused

        attach = self._controller.find_element(
            control_types=("button",), name_contains=_ATTACH_BUTTON
        )
        if attach is None:
            return StepResult(False, "attach", "I couldn't find WhatsApp's attach button.")
        if not self._controller.click_element_at(attach):
            return StepResult(False, "attach", "I couldn't open the attach menu.")
        time.sleep(_MENU_OPEN_S)

        document = self._controller.find_element(
            control_types=("menu item",), name_contains=_DOCUMENT_MENU_ITEM
        )
        if document is None:
            return StepResult(False, "attach",
                              "WhatsApp's attach menu didn't offer a Document option.")
        if not self._controller.click_element_at(document):
            return StepResult(False, "attach", "I couldn't choose Document from the menu.")

        picked = self._pick_file_in_dialog(path)
        if not picked:
            return picked

        return self._confirm_attachment(path)

    def _pick_file_in_dialog(self, path: Path) -> StepResult:
        """Type the absolute path into the file dialog's name field and accept it.

        Typing the full path rather than navigating the folder tree: the path is already
        resolved (`engine/file_resolver.py` did that under the confidence rule), and
        navigating would be a second, weaker resolution of the same question.
        """
        deadline = time.monotonic() + _DIALOG_TIMEOUT_S
        while time.monotonic() < deadline:
            title = self._controller.foreground_window_title().strip().lower()
            if title == _FILE_DIALOG_TITLE.lower():
                break
            time.sleep(_POLL_INTERVAL_S)
        else:
            return StepResult(False, "file_dialog",
                              "WhatsApp's file picker didn't open, so nothing was attached.")

        # The dialog's TITLE appears before its contents do — live testing found it
        # reporting three elements at the moment it became foreground and 104 a beat
        # later, so a lookup fired on the title alone misses the field and then pays a
        # full-tree walk to discover that. Poll for the field itself.
        field = self._wait_for(
            lambda: self._controller.find_element(
                control_types=("edit",), name_contains=_FILE_NAME_FIELD
            )
        )
        if field is None:
            return StepResult(False, "file_dialog",
                              "I couldn't find the file name box in the file picker.")
        # `focus_element`, NOT `click_element_at`. Live testing: the pattern-preferring
        # click reported success on this very field while keyboard focus stayed in the
        # file list, so the typed path went into the list's type-ahead search and the
        # dialog sat there — reported downstream as "WhatsApp never showed a preview",
        # which was true and completely misleading about the cause.
        if not self._controller.focus_element(field):
            return StepResult(False, "file_dialog",
                              "I couldn't type into the file picker's file name box.")
        time.sleep(_FOCUS_SETTLE_S)
        self._controller.key("a", ["ctrl"])
        self._controller.type_text(str(path))
        time.sleep(_FOCUS_SETTLE_S)

        # Enter submits the field the caret is in — one action, and it cannot be
        # mis-aimed the way clicking a button beside the wrong field can.
        self._controller.key("enter")

        # And verify the dialog actually went away. Without this the failure surfaces
        # much later as "no preview appeared", pointing at the wrong step.
        if self._wait_for_dialog_to_close():
            return StepResult(True, "file_dialog")

        accept = self._controller.find_element(
            control_types=("button",), name_contains=_FILE_DIALOG_ACCEPT
        )
        if accept is not None:
            self._controller.click_element_at(accept)
            if self._wait_for_dialog_to_close():
                return StepResult(True, "file_dialog")
        return StepResult(
            False, "file_dialog",
            f"The file picker wouldn't accept {path.name} — it stayed open, so nothing "
            f"was attached.",
        )

    def _wait_for_dialog_to_close(self, timeout: float = _DIALOG_TIMEOUT_S) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._controller.foreground_window_title().strip().lower() !=                     _FILE_DIALOG_TITLE.lower():
                return True
            time.sleep(_POLL_INTERVAL_S)
        return False

    def _wait_for(self, finder, timeout: float = _DIALOG_TIMEOUT_S):
        """Poll `finder` until it returns something, or give up.

        A window existing is not the same as its controls existing, and on Windows the
        gap is visible: the file picker becomes foreground with a title and almost no
        tree, then fills in. Everything in this driver that reaches into a window that
        just appeared goes through here rather than looking once and concluding it isn't
        there.
        """
        deadline = time.monotonic() + timeout
        while True:
            found = finder()
            if found is not None:
                return found
            if time.monotonic() >= deadline:
                return None
            time.sleep(_POLL_INTERVAL_S)

    def _confirm_attachment(self, path: Path) -> StepResult:
        """Wait for WhatsApp's attachment preview, then press its Send button.

        The preview's Send button is the only "Send" in this UI (the composer has none
        until there is something to send), so finding it is also the evidence that the
        attachment was accepted at all — a rejected file (too large, unsupported) never
        produces one, and this reports that rather than clicking blindly.
        """
        deadline = time.monotonic() + _ATTACH_PREVIEW_TIMEOUT_S
        send_button = None
        while time.monotonic() < deadline:
            if WINDOW_TITLE.lower() in self._controller.foreground_window_title().lower():
                send_button = self._controller.find_element(
                    control_types=("button",), name_contains=_SEND_BUTTON
                )
                if send_button is not None:
                    break
            time.sleep(_POLL_INTERVAL_S)

        if send_button is None:
            return StepResult(
                False, "attach_preview",
                f"WhatsApp never showed a send preview for {path.name}, so I didn't send "
                f"it. It may have refused the file.",
            )
        if not self._controller.click_element_at(send_button):
            return StepResult(False, "attach_preview",
                              f"I couldn't press Send for {path.name}.")
        time.sleep(_SEND_SETTLE_S)
        return StepResult(True, "attach_preview")

    # ---- verification --------------------------------------------------------

    def verify_sent(self, needle: str) -> bool:
        """Is `needle` visible in the conversation now?

        Read back from WhatsApp's own tree after the send, because clicking Send is an
        action and this is evidence. A miss is genuinely expensive here (~9s, a full-tree
        walk), and that cost is accepted: it is paid once, only after a send, and only to
        answer the one question the user most needs answered honestly.
        """
        if not needle.strip():
            return False
        found = self._controller.find_element(name_contains=needle.strip()[:60])
        if found is None:
            log.info("send verification: %r not visible in the conversation", needle)
            return False
        return True

    def close_transient_ui(self) -> None:
        """Dismiss whatever this driver may have opened (attach menu, file dialog,
        attachment preview) so a failed send doesn't leave the app half-driven."""
        try:
            for _ in range(2):
                self._controller.key("esc")
                time.sleep(0.2)
        except Exception:  # cleanup must never mask the real failure
            log.debug("couldn't dismiss WhatsApp's transient UI", exc_info=True)


# ---------------------------------------------------------------------------
# Result parsing — pure functions, tested without a desktop (tests/test_messaging.py)
# ---------------------------------------------------------------------------


def _contact_name(row_name: str) -> str:
    """The person's name out of a chat row's accessible name.

    Rows arrive as `"<name> <timestamp> <preview>"` plus badges, so the name is
    everything before the first timestamp. Falling back to the whole string when there is
    no timestamp is the safe direction: a slightly-too-long candidate scores worse and
    gets asked about, whereas a too-aggressive cut could turn two different people into
    the same name.
    """
    text = " ".join(row_name.split())
    if not text:
        return ""
    match = _TIMESTAMP_RE.search(text)
    if match:
        text = text[: match.start()]
    return _ROW_NOISE_RE.sub("", text).strip()


def _same_conversation(opened: str, wanted: str) -> bool:
    """Whether the composer's "Type a message to X" names the contact we chose.

    Compared loosely (case, punctuation, and one being a prefix of the other) because the
    composer sometimes shortens a long name, and a mismatch here aborts a send the user
    already approved. Loose enough not to fail on formatting, strict enough that a
    different person never passes.
    """
    a = re.sub(r"[^a-z0-9 ]+", "", opened.lower()).strip()
    b = re.sub(r"[^a-z0-9 ]+", "", wanted.lower()).strip()
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def _parse_results(rows: tuple[ScreenElement, ...], *, limit: int) -> list[Contact]:
    """Search-result rows -> contacts, section-aware and de-duplicated.

    The section walk is the safety-critical part (module docstring): rows under the
    `Messages` header are conversations whose TEXT matched, not people whose NAME matched,
    and treating one as a contact opens a stranger's chat. Everything from that header on
    is dropped, including anything after it.
    """
    contacts: list[Contact] = []
    seen: set[str] = set()
    section = "chats"  # results start in the chats section, header or not

    for row in rows:
        raw = " ".join(row.name.split())
        if not raw:
            continue

        header = raw.strip().lower().rstrip(".")
        if header in _STOP_SECTIONS:
            break
        if header in _CONTACT_SECTIONS:
            section = header
            continue
        if section not in _CONTACT_SECTIONS:
            continue

        name = _contact_name(raw)
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        contacts.append(Contact(name=name, element=row))
        if len(contacts) >= limit:
            break
    return contacts
