"""Tests for sending files and messages (messaging/).

The property under test throughout is not "does it send" — it is "can it possibly send
something the user didn't approve", and the answer has to be no along every path. So the
gate gets more tests than the happy path: no confirmation channel, a declined
confirmation, an ambiguous contact, a missing file, a failed step, and an unverifiable
send are each their own case, because each is a different way the same mistake could get
made.

The WhatsApp driver's UI-walking is exercised through its pure parsing functions against
element trees copied from the real application (see `whatsapp.py`'s docstring); the
decision logic is exercised through a fake `MessagingApp`, which is the whole reason the
app/flow split exists.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from remote_agent.messaging import registry
from remote_agent.messaging.base import (
    AppState,
    Availability,
    Contact,
    MessagingApp,
    StepResult,
)
from remote_agent.messaging.flow import MessagingFlow, resolve_contact
from remote_agent.messaging.whatsapp import (
    WhatsAppDesktop,
    _contact_name,
    _parse_results,
    _same_conversation,
)
from remote_agent.platform.base import ScreenElement
from remote_agent.security import tiers
from remote_agent.security.tiers import Tier

# ---------------------------------------------------------------------------
# A fake messaging app: records what it was asked to do, never touches a desktop.
# ---------------------------------------------------------------------------


class FakeMessagingApp(MessagingApp):
    display_name = "FakeChat"

    def __init__(self, contacts: list[str] | None = None) -> None:
        self.state = AppState(Availability.READY)
        self._contacts = [Contact(name=name, element=_row(name)) for name in (contacts or [])]
        self.opened = 0
        self.searches: list[str] = []
        self.conversations: list[str] = []
        self.sent_text: list[str] = []
        self.sent_files: list[Path] = []
        self.cleaned_up = 0
        # Per-step overrides, so a test can fail exactly one step.
        self.open_result = StepResult(True, "open")
        self.conversation_result: StepResult | None = None
        self.send_result: StepResult | None = None
        self.verify_result = True

    def check(self) -> AppState:
        return self.state

    def open(self) -> StepResult:
        self.opened += 1
        return self.open_result

    def find_contacts(self, query: str, *, limit: int = 8) -> list[Contact]:
        self.searches.append(query)
        return list(self._contacts[:limit])

    def open_conversation(self, contact: Contact) -> StepResult:
        if self.conversation_result is not None:
            return self.conversation_result
        self.conversations.append(contact.name)
        return StepResult(True, "open_conversation")

    def send_text(self, text: str) -> StepResult:
        if self.send_result is not None:
            return self.send_result
        self.sent_text.append(text)
        return StepResult(True, "send_text")

    def send_file(self, path: Path) -> StepResult:
        if self.send_result is not None:
            return self.send_result
        self.sent_files.append(path)
        return StepResult(True, "attach_preview")

    def verify_sent(self, needle: str) -> bool:
        return self.verify_result

    def close_transient_ui(self) -> None:
        self.cleaned_up += 1

    @property
    def anything_sent(self) -> bool:
        return bool(self.sent_text or self.sent_files)


def _row(name: str, control_type: str = "data item") -> ScreenElement:
    return ScreenElement(
        name=name, control_type=control_type, left=0, top=0, right=200, bottom=40,
        interactive=True, handle=(abs(hash(name)) % 100000,),
    )


class Approvals:
    """Records confirmation requests and answers them with a fixed verdict."""

    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    async def __call__(self, action: str, prompt: str, details: dict[str, str]) -> bool:
        self.calls.append((action, prompt, details))
        return self.approve


@pytest.fixture
def downloads(tmp_path, controller):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    for name in (
        "Software Engineering Assignment 2.pdf",
        "holiday photo.jpg",
        "invoice-2026-03.pdf",
    ):
        (folder / name).write_text("x", encoding="utf-8")
    controller.known_folders = {"downloads": str(folder), "download": str(folder)}
    return folder


def make_flow(controller, store, app, confirm=None):
    return MessagingFlow(
        controller=controller,
        store=store,
        loop=asyncio.get_event_loop(),
        confirm=confirm,
        app_builder=lambda key, ctrl: app,
    )


# ---------------------------------------------------------------------------
# Contact resolution — the confidence rule, where it matters most
# ---------------------------------------------------------------------------


class TestContactResolution:
    def test_a_clear_winner_resolves(self):
        contacts = [Contact("Connor Allan"), Contact("Mum"), Contact("Test Contact")]
        contact, question = resolve_contact("Connor Allan", contacts)
        assert question is None
        assert contact.name == "Connor Allan"

    def test_the_ambiguous_case_asks_and_never_guesses(self):
        # The requirement, verbatim: "Connor Allan" vs "Conor Allen" must ask.
        contacts = [Contact("Connor Allan"), Contact("Conor Allen")]
        contact, question = resolve_contact("Connor", contacts)
        assert contact is None
        assert question is not None
        assert "Connor Allan" in question and "Conor Allen" in question

    def test_the_question_names_the_real_alternatives(self):
        contacts = [Contact("Connor Allan"), Contact("Conor Allen"), Contact("Connor Mate")]
        _contact, question = resolve_contact("Connor", contacts)
        for name in ("Connor Allan", "Conor Allen", "Connor Mate"):
            assert name in question

    def test_an_exact_full_name_wins_even_beside_a_near_twin(self):
        # The exact-match short-circuit: saying precisely what someone is called leaves
        # nothing to be uncertain about.
        contacts = [Contact("Connor Allan"), Contact("Conor Allen")]
        contact, _q = resolve_contact("Conor Allen", contacts)
        assert contact.name == "Conor Allen"

    def test_a_near_miss_with_no_competition_still_asks(self):
        # The measured danger: "Connor Allan" scores 90.0 against "Conor Allen", and
        # alone in the list the shared rule would RESOLVE it. A private file would go to
        # a different person, silently.
        contacts = [Contact("Conor Allen"), Contact("Mum")]
        contact, question = resolve_contact("Connor Allan", contacts)
        assert contact is None
        assert "Conor Allen" in question

    def test_a_partial_name_that_is_only_similar_still_asks(self):
        # "Connor Allan" scores 85.5 against "Connor Mate IT Grp" — strong, uncontested,
        # and the wrong person.
        contacts = [Contact("Connor Mate IT Grp")]
        contact, question = resolve_contact("Connor Allan", contacts)
        assert contact is None
        assert "Connor Mate IT Grp" in question

    def test_saying_fewer_words_than_the_contact_has_is_fine(self):
        contacts = [Contact("Connor Mate IT Grp"), Contact("Mum")]
        contact, question = resolve_contact("Connor Mate", contacts)
        assert question is None
        assert contact.name == "Connor Mate IT Grp"

    def test_a_self_chat_suffix_does_not_block_resolution(self):
        contacts = [Contact("Jotter (You)"), Contact("Mum")]
        contact, question = resolve_contact("Jotter", contacts)
        assert question is None
        assert contact.name == "Jotter (You)"

    def test_nothing_close_refuses_and_says_who_was_offered(self):
        contacts = [Contact("Mum"), Contact("Test Contact")]
        contact, question = resolve_contact("Bartholomew", contacts, "WhatsApp")
        assert contact is None
        assert "Bartholomew" in question

    def test_no_contacts_at_all_is_an_honest_refusal(self):
        contact, question = resolve_contact("Connor", [], "WhatsApp")
        assert contact is None
        assert "WhatsApp" in question

    def test_a_case_difference_is_not_ambiguity(self):
        contacts = [Contact("connor allan"), Contact("Mum")]
        contact, question = resolve_contact("Connor Allan", contacts)
        assert question is None
        assert contact.name == "connor allan"


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


class TestSendIsClassifiedSensitive:
    def test_send_message_is_sensitive(self):
        assert tiers.classify_action("send_message") is Tier.SENSITIVE

    def test_an_unknown_action_fails_closed(self):
        assert tiers.classify_action("exfiltrate_everything") is Tier.SENSITIVE

    def test_ordinary_router_actions_stay_safe(self):
        assert tiers.classify_action("open_app") is Tier.SAFE


class TestConfirmationGate:
    async def test_nothing_is_sent_without_an_approval(self, controller, store, downloads):
        app = FakeMessagingApp(["Connor Allan"])
        approvals = Approvals(approve=False)
        flow = make_flow(controller, store, app, approvals)

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )

        assert approvals.calls, "the user was never asked"
        assert not outcome.success
        assert not app.anything_sent
        assert app.conversations == []

    async def test_a_send_is_impossible_with_no_confirmation_channel(
        self, controller, store, downloads
    ):
        # confirm=None means this session CANNOT ask. That is not implied consent.
        app = FakeMessagingApp(["Connor Allan"])
        flow = make_flow(controller, store, app, confirm=None)

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )

        assert not outcome.success
        assert not app.anything_sent
        assert "confirm" in outcome.message.lower()

    async def test_the_confirmation_shows_the_contact_and_the_full_path(
        self, controller, store, downloads
    ):
        app = FakeMessagingApp(["Connor Allan"])
        approvals = Approvals(approve=True)
        flow = make_flow(controller, store, app, approvals)

        await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )

        action, prompt, details = approvals.calls[0]
        assert action == "send_message"
        assert "Connor Allan" in prompt
        assert details["Send to"] == "Connor Allan"
        assert details["File"] == "Software Engineering Assignment 2.pdf"
        assert details["Full path"] == str(downloads / "Software Engineering Assignment 2.pdf")

    async def test_a_text_message_shows_the_message_itself(self, controller, store):
        app = FakeMessagingApp(["Connor Allan"])
        approvals = Approvals(approve=True)
        flow = make_flow(controller, store, app, approvals)

        await flow.send(contact_query="Connor Allan", text="running ten minutes late")

        _action, _prompt, details = approvals.calls[0]
        assert details["Message"] == "running ten minutes late"

    async def test_an_ambiguous_contact_never_reaches_the_confirmation(
        self, controller, store, downloads
    ):
        # The gate must not be the place ambiguity gets resolved: a confirmation naming
        # ONE of two plausible people invites approving the wrong one.
        app = FakeMessagingApp(["Connor Allan", "Conor Allen"])
        approvals = Approvals(approve=True)
        flow = make_flow(controller, store, app, approvals)

        outcome = await flow.send(
            contact_query="Connor", file_query="assignment 2", file_folder="downloads"
        )

        assert approvals.calls == []
        assert not outcome.success
        assert not app.anything_sent

    async def test_the_app_is_never_opened_when_the_file_cannot_be_resolved(
        self, controller, store, downloads
    ):
        app = FakeMessagingApp(["Connor Allan"])
        approvals = Approvals(approve=True)
        flow = make_flow(controller, store, app, approvals)

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="quarterly revenue deck",
            file_folder="downloads",
        )

        assert not outcome.success
        assert app.opened == 0, "WhatsApp was opened for a send that could never happen"
        assert approvals.calls == []


# ---------------------------------------------------------------------------
# File resolution: tag -> literal path -> fuzzy name
# ---------------------------------------------------------------------------


class TestFileResolutionChain:
    async def test_a_tag_resolves_before_any_fuzzy_matching(
        self, controller, store, downloads
    ):
        target = downloads / "invoice-2026-03.pdf"
        await store.set_tag("tonight's assignment", str(target))

        app = FakeMessagingApp(["Connor Allan"])
        approvals = Approvals(approve=True)
        flow = make_flow(controller, store, app, approvals)

        await flow.send(contact_query="Connor Allan", file_query="tonight's assignment")

        assert app.sent_files == [target]

    async def test_a_tag_whose_file_is_gone_is_terminal(self, controller, store, tmp_path):
        missing = tmp_path / "gone.pdf"
        missing.write_text("x", encoding="utf-8")
        await store.set_tag("tonight's assignment", str(missing))
        missing.unlink()

        app = FakeMessagingApp(["Connor Allan"])
        approvals = Approvals(approve=True)
        flow = make_flow(controller, store, app, approvals)

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="tonight's assignment"
        )

        assert not outcome.success
        assert "isn't there any more" in outcome.message
        assert approvals.calls == []
        assert not app.anything_sent

    async def test_a_literal_path_is_used_as_given(self, controller, store, downloads):
        target = downloads / "holiday photo.jpg"
        app = FakeMessagingApp(["Connor Allan"])
        flow = make_flow(controller, store, app, Approvals(approve=True))

        await flow.send(contact_query="Connor Allan", file_query=str(target))

        assert app.sent_files == [target.resolve()]

    async def test_a_partial_name_resolves_under_the_confidence_rule(
        self, controller, store, downloads
    ):
        app = FakeMessagingApp(["Connor Allan"])
        flow = make_flow(controller, store, app, Approvals(approve=True))

        await flow.send(
            contact_query="Connor Allan",
            file_query="software engineering assignment 2",
            file_folder="downloads",
        )

        assert app.sent_files == [downloads / "Software Engineering Assignment 2.pdf"]


# ---------------------------------------------------------------------------
# Verification and honest failure
# ---------------------------------------------------------------------------


class TestVerification:
    async def test_a_verified_send_reports_success(self, controller, store, downloads):
        app = FakeMessagingApp(["Connor Allan"])
        flow = make_flow(controller, store, app, Approvals(approve=True))

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )

        assert outcome.success
        assert outcome.data["verified"] is True
        assert "Sent" in outcome.message

    async def test_an_unverifiable_send_is_not_reported_as_success(
        self, controller, store, downloads
    ):
        app = FakeMessagingApp(["Connor Allan"])
        app.verify_result = False
        flow = make_flow(controller, store, app, Approvals(approve=True))

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )

        assert not outcome.success
        assert outcome.data["verified"] is False
        assert "couldn't see it" in outcome.message
        # ...but it also must not claim nothing happened, because it may well have sent.
        assert "sent" in outcome.message.lower()

    async def test_a_failed_send_step_says_nothing_was_sent(
        self, controller, store, downloads
    ):
        app = FakeMessagingApp(["Connor Allan"])
        app.send_result = StepResult(False, "attach", "WhatsApp refused the file.")
        flow = make_flow(controller, store, app, Approvals(approve=True))

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )

        assert not outcome.success
        assert "Nothing was sent" in outcome.message
        assert outcome.data["failed_step"] == "attach"
        assert app.cleaned_up == 1

    async def test_opening_the_wrong_conversation_aborts_before_sending(
        self, controller, store, downloads
    ):
        app = FakeMessagingApp(["Connor Allan"])
        app.conversation_result = StepResult(
            False, "open_conversation", "WhatsApp opened Conor Allen instead."
        )
        flow = make_flow(controller, store, app, Approvals(approve=True))

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )

        assert not outcome.success
        assert not app.anything_sent
        assert outcome.data["failed_step"] == "open_conversation"


class TestAppAvailability:
    async def test_not_installed_is_said_plainly_and_early(self, controller, store, downloads):
        app = FakeMessagingApp(["Connor Allan"])
        app.state = AppState(Availability.NOT_INSTALLED, "I can't find WhatsApp on this computer.")
        approvals = Approvals(approve=True)
        flow = make_flow(controller, store, app, approvals)

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )

        assert not outcome.success
        assert "can't find WhatsApp" in outcome.message
        assert app.opened == 0
        assert approvals.calls == []

    async def test_not_signed_in_is_a_different_message(self, controller, store, downloads):
        app = FakeMessagingApp(["Connor Allan"])
        app.state = AppState(Availability.NOT_SIGNED_IN, "WhatsApp is open but not signed in.")
        flow = make_flow(controller, store, app, Approvals(approve=True))

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )
        assert "not signed in" in outcome.message

    async def test_a_window_that_never_focuses_fails_before_typing(
        self, controller, store, downloads
    ):
        app = FakeMessagingApp(["Connor Allan"])
        app.open_result = StepResult(
            False, "open", "WhatsApp started but I couldn't bring its window to the front."
        )
        flow = make_flow(controller, store, app, Approvals(approve=True))

        outcome = await flow.send(
            contact_query="Connor Allan", file_query="assignment 2", file_folder="downloads"
        )

        assert not outcome.success
        assert not app.anything_sent
        assert app.searches == []


class TestUnknownApp:
    async def test_an_unknown_app_is_refused_not_silently_defaulted(
        self, controller, store, downloads
    ):
        app = FakeMessagingApp(["Connor Allan"])
        flow = make_flow(controller, store, app, Approvals(approve=True))

        outcome = await flow.send(
            contact_query="Connor Allan", text="hello", app_name="Signal"
        )

        assert not outcome.success
        assert "Signal" in outcome.message
        assert not app.anything_sent


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------


class TestRegistry:
    @pytest.mark.parametrize(
        "spoken", ["whatsapp", "WhatsApp", "whats app", "what's app", "WhatsApp Desktop"]
    )
    def test_spellings_of_whatsapp_resolve(self, spoken):
        assert registry.resolve(spoken) == "whatsapp"

    def test_no_app_named_means_the_default(self):
        assert registry.resolve(None) == registry.DEFAULT_APP

    @pytest.mark.parametrize("spoken", ["signal", "telegram", "discord"])
    def test_an_app_we_cannot_drive_resolves_to_nothing(self, spoken):
        assert registry.resolve(spoken) is None

    def test_build_returns_the_whatsapp_driver(self, controller):
        app = registry.build("whatsapp", controller)
        assert isinstance(app, WhatsAppDesktop)
        assert app.display_name == "WhatsApp"


# ---------------------------------------------------------------------------
# WhatsApp result parsing — against rows copied from the real application
# ---------------------------------------------------------------------------


class TestWhatsAppRowParsing:
    @pytest.mark.parametrize(
        "row,expected",
        [
            ("Connor Mate IT Grp 03/09/2024 Hi there. Ohh i didn't know that",
             "Connor Mate IT Grp"),
            ("Jotter (You) 1:49 pm", "Jotter (You)"),
            ("Sample Person Yesterday Connor", "Sample Person"),
            ("Test Contact 17/08/2026 see you at the meeting", "Test Contact"),
            ("Study Group 2:00 pm 2 unread messages General Chat", "Study Group"),
            ("Mum", "Mum"),
        ],
    )
    def test_the_name_is_cut_at_the_timestamp(self, row, expected):
        assert _contact_name(row) == expected

    def test_message_results_are_never_treated_as_contacts(self):
        # The safety-critical one. Rows under the "Messages" header are conversations
        # whose TEXT matched — opening one opens a stranger's chat.
        rows = tuple(
            _row(name)
            for name in (
                "Chats",
                "Connor Mate IT Grp 03/09/2024 Hi there.",
                "Messages",
                "Sample Person Yesterday Connor",
                "Test Contact 17/08/2026 meeting Connor Allan",
            )
        )
        contacts = _parse_results(rows, limit=8)
        names = [c.name for c in contacts]
        assert names == ["Connor Mate IT Grp"]
        assert "Sample Person" not in names
        assert "Test Contact" not in names

    def test_the_contacts_section_is_included(self):
        rows = tuple(
            _row(name)
            for name in ("Chats", "Connor Mate IT Grp 03/09/2024", "Contacts",
                         "Connor Allan", "Messages", "Someone Else Yesterday Connor")
        )
        names = [c.name for c in _parse_results(rows, limit=8)]
        assert names == ["Connor Mate IT Grp", "Connor Allan"]

    def test_duplicate_rows_collapse_to_one_candidate(self):
        # WhatsApp lists the same chat up to three times; three near-identical candidates
        # would make every match look ambiguous.
        rows = tuple(
            _row(name)
            for name in (
                "Connor Mate IT Grp 03/09/2024 Hi there. Ohh i didn't know",
                "Connor Mate IT Grp 03/09/2024 Hi there. Ohh i didn't know",
                "Connor Mate IT Grp 03/09/2024",
            )
        )
        assert len(_parse_results(rows, limit=8)) == 1

    def test_empty_rows_are_ignored(self):
        rows = (_row(""), _row("Mum"), _row("   "))
        assert [c.name for c in _parse_results(rows, limit=8)] == ["Mum"]

    def test_the_limit_is_respected(self):
        rows = tuple(_row(f"Person {i}") for i in range(20))
        assert len(_parse_results(rows, limit=3)) == 3


class TestConversationVerification:
    @pytest.mark.parametrize(
        "opened,wanted",
        [
            ("Connor Allan", "Connor Allan"),
            ("Ma'am Sample Teacher CT", "Maam Sample Teacher CT"),
            ("Connor Mate IT Grp", "Connor Mate"),
        ],
    )
    def test_the_same_conversation_is_recognized(self, opened, wanted):
        assert _same_conversation(opened, wanted)

    @pytest.mark.parametrize(
        "opened,wanted",
        [("Conor Allen", "Connor Allan"), ("Mum", "Dad"), ("", "Connor Allan")],
    )
    def test_a_different_conversation_is_rejected(self, opened, wanted):
        assert not _same_conversation(opened, wanted)


class TestSearchBoxIdentification:
    """The driver must never type a contact's name into a message composer.

    Both of these are regressions from live testing, and both were the same class of
    mistake: an edit box identified by assumption rather than evidence. In one, the
    composer's label turned out to be plain "Type a message" (no "to <contact>"), so a
    guard keyed on the longer form let it through; in the other the composer was simply
    first in tree order. Either way a search query was typed in front of the person being
    messaged.
    """

    def _edit(self, name, left, top, value=""):
        return ScreenElement(
            name=name, control_type="edit", left=left, top=top,
            right=left + 300, bottom=top + 30, interactive=True, value=value,
            handle=(abs(hash((name, left, top))) % 100000,),
        )

    def test_the_named_search_box_is_found(self, controller):
        box = self._edit("Search or start a new chat", 179, 154)
        controller.screen_elements = [box]
        found = WhatsAppDesktop(controller)._find_search_box()
        assert found is not None and found.name.startswith("Search")

    def test_an_unnamed_search_box_is_identified_by_position(self, controller):
        # After any earlier search the field holds text and loses its name entirely.
        box = self._edit("", 179, 154, value="Connor")
        controller.screen_elements = [box]
        found = WhatsAppDesktop(controller)._find_search_box()
        assert found is not None and found.value == "Connor"

    def test_the_composer_is_never_returned_short_name(self, controller):
        # The exact live regression: the self-chat composer reads "Type a message".
        controller.screen_elements = [self._edit("Type a message", 843, 1001)]
        assert WhatsAppDesktop(controller)._find_search_box() is None

    def test_the_composer_is_never_returned_long_name(self, controller):
        controller.screen_elements = [self._edit("Type a message to Connor", 843, 1001)]
        assert WhatsAppDesktop(controller)._find_search_box() is None

    def test_an_edit_outside_the_search_panel_is_refused(self, controller):
        # Unnamed, not the composer, but nowhere near where the search box lives.
        controller.screen_elements = [self._edit("", 1400, 900)]
        assert WhatsAppDesktop(controller)._find_search_box() is None

    def test_the_composer_first_still_finds_a_named_search_box(self, controller):
        # Tree order varies; a composer in front must not hide the real field.
        controller.screen_elements = [
            self._edit("Type a message to Connor", 843, 1001),
            self._edit("Search or start a new chat", 179, 154),
        ]
        found = WhatsAppDesktop(controller)._find_search_box()
        assert found is not None and found.name.startswith("Search")

    async def test_a_search_with_no_identifiable_field_types_nothing(self, controller):
        controller.screen_elements = [self._edit("Type a message", 843, 1001)]
        app = WhatsAppDesktop(controller)
        assert app.find_contacts("Connor") == []
        assert controller.focused_elements == [], "it focused a field it couldn't identify"


class TestWhatsAppAvailability:
    def test_not_installed_when_the_catalog_has_no_whatsapp(self, controller):
        controller.apps = ()
        state = WhatsAppDesktop(controller).check()
        assert state.availability is Availability.NOT_INSTALLED

    def test_ready_when_the_catalog_has_it(self, controller):
        from remote_agent.platform.base import AppEntry

        controller.apps = (AppEntry(name="WhatsApp", target="shell:AppsFolder\\x!App"),)
        assert WhatsAppDesktop(controller).check().ready

    def test_a_signed_out_window_is_reported_as_such(self, controller):
        from remote_agent.platform.base import AppEntry

        controller.apps = (AppEntry(name="WhatsApp", target="shell:AppsFolder\\x!App"),)
        controller.window_title = "WhatsApp"
        controller.screen_elements = [_row("Steps to log in", "text")]
        state = WhatsAppDesktop(controller).check()
        assert state.availability is Availability.NOT_SIGNED_IN
