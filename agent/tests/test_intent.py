"""Tests for engine/intent.py — the classification layer whose absence sent every
"open ..." command to the app launcher.

Each of the four real-device failures named in the fix list gets a test asserting it now
reaches the RIGHT intent, plus tests that rule ORDER holds (a browser action must be
claimed before the generic "open <x>" rules can take it) and that ordinary commands still
fall through to the reasoning engine untouched.
"""

from __future__ import annotations

import pytest

from remote_agent.engine.intent import (
    BrowserAction,
    Intent,
    MemoryAction,
    TagAction,
    classify,
)

SPOKEN_PDF = (
    "Open yum underscore brands underscore ESG underscore sources underscore "
    "validated dot PDF in downloads"
)


class TestPreviouslyFailingCommands:
    """The exact utterances that reached ShellExecuteEx verbatim."""

    def test_open_the_first_url_is_a_browser_action(self):
        c = classify("open the first URL")
        assert c.intent is Intent.BROWSER_ACTION
        assert c.get("action") is BrowserAction.OPEN_RESULT
        assert c.get("index") == 1

    def test_open_youtube_on_edge_exe_splits_destination_from_browser(self):
        c = classify("open youtube on edge.exe")
        assert c.intent is Intent.WEB_DESTINATION
        assert c.get("url") == "https://www.youtube.com"
        assert c.get("browser") == "edge.exe"

    def test_volume_200_is_a_volume_command(self):
        c = classify("volume 200")
        assert c.intent is Intent.VOLUME
        assert c.get("mode") == "absolute"
        # The classifier reports what was SAID; clamping is the handler's decision.
        assert c.get("percent") == 200

    def test_spoken_pdf_filename_is_a_file_open(self):
        c = classify(SPOKEN_PDF)
        assert c.intent is Intent.FILE_OPEN
        assert c.get("name") == "yum_brands_esg_sources_validated.pdf"
        assert c.get("folder") == "downloads"

    def test_search_and_open_first_result_is_one_browser_action(self):
        c = classify("search for burpsuite and open the first URL")
        assert c.intent is Intent.BROWSER_ACTION
        assert c.get("action") is BrowserAction.SEARCH_AND_OPEN
        assert c.get("query") == "burpsuite"
        assert c.get("index") == 1


class TestWebDestinations:
    @pytest.mark.parametrize(
        "text,url",
        [
            ("open youtube", "https://www.youtube.com"),
            ("open gmail", "https://mail.google.com"),
            ("go to maps", "https://maps.google.com"),
            ("open github", "https://github.com"),
        ],
    )
    def test_known_sites_never_reach_the_app_launcher(self, text, url):
        c = classify(text)
        assert c.intent is Intent.WEB_DESTINATION
        assert c.get("url") == url

    def test_a_spoken_domain_is_a_web_destination(self):
        c = classify("open example.com")
        assert c.intent is Intent.WEB_DESTINATION
        assert c.get("url") == "https://example.com"

    def test_open_x_on_browser_carries_the_browser(self):
        c = classify("open youtube on chrome")
        assert c.intent is Intent.WEB_DESTINATION
        assert c.get("browser") == "chrome"

    def test_on_something_that_isnt_a_browser_does_not_split(self):
        # "the report on climate change" must not be read as "the report" + a browser
        # called "climate change" — the split consults the browser table for exactly
        # this reason.
        c = classify("open the report on climate change")
        assert c.intent is Intent.LAUNCH_APP
        assert c.get("name") == "the report on climate change"


class TestVolume:
    @pytest.mark.parametrize(
        "text,percent",
        [
            ("volume down to 20", 20),
            ("set the volume to 80", 80),
            ("set the volume to eighty", 80),
            ("volume up to 100", 100),
            ("volume 50", 50),
            ("turn the volume to max", 100),
        ],
    )
    def test_absolute_levels(self, text, percent):
        c = classify(text)
        assert c.intent is Intent.VOLUME
        assert c.get("mode") == "absolute"
        assert c.get("percent") == percent

    @pytest.mark.parametrize("text,direction", [("volume up", "up"), ("volume down", "down")])
    def test_relative_levels(self, text, direction):
        c = classify(text)
        assert c.intent is Intent.VOLUME
        assert c.get("mode") == "relative"
        assert c.get("direction") == direction

    def test_mute_is_zero(self):
        c = classify("mute")
        assert c.intent is Intent.VOLUME
        assert c.get("percent") == 0


class TestBrowserActions:
    def test_plain_search(self):
        c = classify("search for cats")
        assert c.intent is Intent.BROWSER_ACTION
        assert c.get("action") is BrowserAction.SEARCH
        assert c.get("query") == "cats"

    def test_google_verb_is_a_search(self):
        assert classify("google burp suite").get("action") is BrowserAction.SEARCH

    @pytest.mark.parametrize(
        "text,index",
        [
            ("open the second link", 2),
            ("open the third result", 3),
            ("click the first link", 1),
            ("open the last url", -1),
        ],
    )
    def test_ordinals(self, text, index):
        c = classify(text)
        assert c.intent is Intent.BROWSER_ACTION
        assert c.get("index") == index

    def test_search_on_a_site_separates_the_site_from_the_query(self):
        c = classify("search for lofi on youtube")
        assert c.get("query") == "lofi"
        assert c.get("site") == "youtube"


class TestFilesAndFolders:
    def test_trailing_type_word_marks_a_file_without_a_spoken_extension(self):
        c = classify("open the software engineering assignment 2 PDF in downloads")
        assert c.intent is Intent.FILE_OPEN
        assert c.get("folder") == "downloads"
        assert "assignment 2" in c.get("name")

    def test_in_a_known_folder_marks_a_file(self):
        c = classify("open the budget spreadsheet in documents")
        assert c.intent is Intent.FILE_OPEN
        assert c.get("folder") == "documents"

    def test_a_bare_folder_is_a_folder_open_not_an_app(self):
        c = classify("open my downloads folder")
        assert c.intent is Intent.FOLDER_OPEN
        assert c.get("folder") == "downloads"

    def test_spoken_punctuation_is_normalized(self):
        c = classify("open report dash final dot docx")
        assert c.intent is Intent.FILE_OPEN
        assert c.get("name") == "report-final.docx"


class TestTags:
    def test_tag_this_as(self):
        c = classify("tag this as tonight's assignment")
        assert c.intent is Intent.TAG
        assert c.get("action") is TagAction.SET
        assert c.get("target") is None
        assert c.get("tag") == "tonight's assignment"

    def test_tag_a_named_file_as(self):
        c = classify("tag the budget spreadsheet as quarterly numbers")
        assert c.get("action") is TagAction.SET
        assert c.get("target") == "the budget spreadsheet"
        assert c.get("tag") == "quarterly numbers"

    def test_list_tags(self):
        assert classify("list my tags").get("action") is TagAction.LIST

    def test_untag(self):
        c = classify("untag tonight's assignment")
        assert c.get("action") is TagAction.REMOVE
        assert c.get("tag") == "tonight's assignment"

    def test_opening_a_tag_looks_like_an_app_and_that_is_fine(self):
        # There is no syntactic difference between a tag name and an app name, so the
        # classifier can't tell them apart — the ROUTER tries tags first
        # (engine/commands.py). This test pins that the classifier doesn't try to guess.
        c = classify("open tonight's assignment")
        assert c.intent is Intent.LAUNCH_APP
        assert c.get("name") == "tonight's assignment"


class TestAppsAndFallthrough:
    @pytest.mark.parametrize("text,name", [
        ("open whatsapp", "whatsapp"),
        ("open whazzap", "whazzap"),
        ("open chrome", "chrome"),
        ("launch spotify", "spotify"),
    ])
    def test_plain_app_launches(self, text, name):
        c = classify(text)
        assert c.intent is Intent.LAUNCH_APP
        assert c.get("name") == name

    @pytest.mark.parametrize("text", [
        "what is the weather like today",
        "do something about my browser",
        "open chrome and search for cats",
        "open my downloads folder and tell me the newest file",
        "scroll down",
        "",
    ])
    def test_unknown_shapes_fall_through_to_the_engine(self, text):
        assert classify(text).intent is Intent.OTHER

    def test_a_multi_step_open_is_not_claimed_as_an_app(self):
        # The original bug's mildest form: launching an app named "chrome and search
        # for cats". Declining is what sends it to the planner instead.
        assert classify("open chrome and search for cats").intent is Intent.OTHER


class TestRuleOrder:
    """Order is load-bearing: the browser rules must see a command before the generic
    'open <x>' rules can claim it as an app or a file."""

    def test_open_the_first_url_beats_the_generic_open_rule(self):
        assert classify("open the first url").intent is Intent.BROWSER_ACTION

    def test_search_and_open_beats_the_multi_step_guard(self):
        # It contains "and", which normally sends a command to the planner — but this
        # is one recognized browser action, not two steps.
        assert classify("search for x and open the first result").intent is Intent.BROWSER_ACTION

    def test_volume_beats_the_generic_open_rule(self):
        assert classify("set the volume to 30").intent is Intent.VOLUME


class TestDeterminism:
    def test_repeated_classification_is_identical(self):
        for text in ("open youtube", "volume 200", SPOKEN_PDF, "open the first url"):
            first, second = classify(text), classify(text)
            assert first.intent is second.intent
            assert first.slots == second.slots
            assert first.matched_rule == second.matched_rule


class TestMisheardPreposition:
    """Whisper hears the short unstressed "in" as "and" — live testing produced
    "...assignment 2 PDF **and** downloads" for a spoken "in downloads". That one word
    tripped the multi-step guard, so a plain file-open was handed to the planner model
    instead (90s, no answer)."""

    def test_the_exact_live_mishearing_still_classifies_as_a_file_open(self):
        c = classify("Open the software engineering assignment 2 PDF and downloads.")
        assert c.intent is Intent.FILE_OPEN
        assert c.get("folder") == "downloads"
        assert "assignment 2" in c.get("name")

    @pytest.mark.parametrize(
        "text,folder",
        [
            ("open notes.txt and documents", "documents"),
            ("open the budget spreadsheet an desktop", "desktop"),
            ("open the invoice pdf and my downloads folder", "downloads"),
        ],
    )
    def test_other_mishearings_of_in(self, text, folder):
        c = classify(text)
        assert c.intent is Intent.FILE_OPEN
        assert c.get("folder") == folder

    @pytest.mark.parametrize(
        "text",
        [
            "open chrome and search for cats",
            "open my downloads folder and tell me the newest file",
            "open spotify and play music",
        ],
    )
    def test_a_real_second_step_is_still_not_a_folder(self, text):
        # The repair is anchored to the end of the utterance and to known folder words,
        # so an "and" with a verb after it keeps going to the planner.
        assert classify(text).intent is Intent.OTHER


class TestScreenIntents:
    """"What's on my screen" and "click the settings button" are claimed
    deterministically. Both are high-frequency for a screen-sharing assistant, and both
    have answers the agent can simply read — routing them to the planner would spend
    seconds deciding to call a tool whose output is already the whole answer."""

    @pytest.mark.parametrize(
        "said",
        [
            "what's on my screen",
            "what is on my screen",
            "what's on the screen",
            "what's on screen",
            "what do you see",
            "what can you see",
            "what am I looking at",
            "read the screen",
            "describe my screen",
            "what's showing",
            "what's displayed",
        ],
    )
    def test_screen_read_phrasings(self, said):
        assert classify(said).intent is Intent.SCREEN_READ

    @pytest.mark.parametrize(
        ("said", "description"),
        [
            ("click the settings button", "the settings button"),
            ("press the save button", "the save button"),
            ("tap sign in", "sign in"),
            ("click on the download link", "the download link"),
        ],
    )
    def test_click_element_captures_the_target(self, said, description):
        classification = classify(said)
        assert classification.intent is Intent.CLICK_ELEMENT
        assert classification.get("description") == description

    def test_an_ordinal_click_is_still_a_browser_action(self):
        # Ordering guard: "the second link" is an index into search results, not a
        # control labelled "the second link".
        assert classify("click the second link").intent is Intent.BROWSER_ACTION

    def test_a_control_name_is_not_treated_as_an_app_name(self):
        # The other ordering guard: without CLICK_ELEMENT sitting above `open.app`, a
        # control name reaches ShellExecuteEx as an application.
        assert classify("click the settings button").intent is not Intent.LAUNCH_APP

    def test_a_multi_step_click_falls_through_to_the_planner(self):
        assert classify("click the download button and then close it").intent is Intent.OTHER

    def test_a_bare_click_is_left_to_the_fast_path(self):
        # "click" with no target means "click where the pointer is" — one action with
        # nothing to resolve. It belongs to fast_path, not to element resolution.
        assert classify("click").intent is Intent.OTHER


class TestMemoryIntents:
    @pytest.mark.parametrize(
        "said",
        [
            "what have you learned",
            "what did you learn",
            "what do you know",
            "what do you remember",
            "list your memory",
            "show me what you've learned",
        ],
    )
    def test_listing_phrasings(self, said):
        classification = classify(said)
        assert classification.intent is Intent.MEMORY
        assert classification.get("action") is MemoryAction.LIST

    def test_listing_can_be_scoped(self):
        classification = classify("what have you learned about whazzap")
        assert classification.get("about") == "whazzap"

    @pytest.mark.parametrize(
        "said",
        ["forget everything", "forget everything you've learned", "clear your memory"],
    )
    def test_forget_all(self, said):
        assert classify(said).get("action") is MemoryAction.FORGET_ALL

    def test_forget_a_specific_fact(self):
        classification = classify("forget that whazzap means WhatsApp")
        assert classification.intent is Intent.MEMORY
        assert classification.get("action") is MemoryAction.FORGET

    def test_a_bare_forget_is_still_a_tag_removal(self):
        # Tag vocabulary owns "forget <x>". Memory only claims the explicit phrasings,
        # so an existing tag is never shadowed by an inference about the same words.
        assert classify("forget tonight's assignment").intent is Intent.TAG

    @pytest.mark.parametrize(
        "said", ["no, I meant WhatsApp", "I meant WhatsApp", "actually, I meant WhatsApp"]
    )
    def test_corrections(self, said):
        classification = classify(said)
        assert classification.intent is Intent.MEMORY
        assert classification.get("action") is MemoryAction.CORRECT
        assert classification.get("correction").lower() == "whatsapp"


class TestPolitenessNoLongerBlocksClassification:
    """"please open chrome" used to reach neither the intent rules nor the fast path,
    and paid a 2-5s model round trip for a plain app launch. One word."""

    @pytest.mark.parametrize(
        "said",
        [
            "please open chrome",
            "can you open chrome",
            "could you please open chrome",
            "open chrome please",
            "open chrome, thanks",
        ],
    )
    def test_politeness_is_stripped_before_classification(self, said):
        classification = classify(said)
        assert classification.intent is Intent.LAUNCH_APP
        assert classification.get("name") == "chrome"

    def test_a_gerund_still_classifies(self):
        assert classify("opening chrome").get("name") == "chrome"
