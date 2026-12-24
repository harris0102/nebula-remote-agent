"""Tests for engine/screen_context.py — the filtering layers, one at a time.

Every one of these is a policy decision that costs tokens (and therefore seconds of
prompt eval) if it is wrong in one direction, and a control the user can plainly see
going missing if it is wrong in the other. They are tested per LAYER rather than only
end-to-end so a future tuning change tells you which layer moved.
"""

from __future__ import annotations

from remote_agent.engine import screen_context
from remote_agent.platform.base import ScreenElement, ScreenInfo, ScreenSnapshot

SCREEN = ScreenInfo(width=1920, height=1080)


def element(
    name: str,
    control_type: str = "button",
    *,
    rect: tuple[int, int, int, int] = (100, 100, 200, 140),
    enabled: bool = True,
    visible: bool = True,
    interactive: bool = True,
    value: str = "",
) -> ScreenElement:
    left, top, right, bottom = rect
    return ScreenElement(
        name=name, control_type=control_type,
        left=left, top=top, right=right, bottom=bottom,
        enabled=enabled, visible=visible, interactive=interactive, value=value,
    )


def labels(result) -> list[str]:
    return [e.label() for e in result.elements]


class TestLayer1Structural:
    def test_invisible_elements_are_dropped(self):
        result = screen_context.filter_elements(
            (element("Ghost", visible=False), element("Save")), screen=SCREEN
        )
        assert labels(result) == ["Save"]
        assert result.stats.dropped_invisible == 1

    def test_zero_area_elements_are_dropped(self):
        result = screen_context.filter_elements(
            (element("Collapsed", rect=(10, 10, 10, 10)), element("Save")), screen=SCREEN
        )
        assert labels(result) == ["Save"]

    def test_disabled_elements_are_dropped(self):
        result = screen_context.filter_elements(
            (element("Paste", enabled=False), element("Copy")), screen=SCREEN
        )
        assert labels(result) == ["Copy"]
        assert result.stats.dropped_disabled == 1

    def test_elements_entirely_off_the_screen_are_dropped(self):
        result = screen_context.filter_elements(
            (element("Below the fold", rect=(0, 4000, 300, 4040)), element("Save")),
            screen=SCREEN,
        )
        assert labels(result) == ["Save"]
        assert result.stats.dropped_offscreen == 1

    def test_full_screen_containers_are_dropped_even_when_interactive(self):
        # A document root or web page body is technically focusable/invokable. It is
        # still a container, and offering it as something to click is meaningless.
        page = element("Some Page", "document", rect=(0, 0, 1920, 1080))
        result = screen_context.filter_elements((page, element("Save")), screen=SCREEN)
        assert labels(result) == ["Save"]

    def test_decorative_types_are_dropped(self):
        result = screen_context.filter_elements(
            (
                element("", "pane", interactive=False),
                element("", "separator", interactive=False),
                element("Save"),
            ),
            screen=SCREEN,
        )
        assert labels(result) == ["Save"]

    def test_a_named_interactive_group_survives_the_decorative_filter(self):
        # Chromium/Electron publish real clickable cards as "group". Dropping every
        # group by type would make whole applications invisible.
        card = element("Open recent project", "group")
        result = screen_context.filter_elements((card,), screen=SCREEN)
        assert labels(result) == ["Open recent project"]

    def test_unnamed_non_interactive_elements_are_dropped(self):
        # Unaddressable by voice: there is no word the user could say to pick it.
        result = screen_context.filter_elements(
            (element("", "text", interactive=False), element("Save")), screen=SCREEN
        )
        assert labels(result) == ["Save"]
        assert result.stats.dropped_unnamed == 1

    def test_exact_duplicates_are_collapsed(self):
        dupe = element("Save")
        result = screen_context.filter_elements((dupe, dupe, dupe), screen=SCREEN)
        assert labels(result) == ["Save"]
        assert result.stats.dropped_duplicate == 2

    def test_wrapper_duplicates_keep_the_interactive_one(self):
        # Button wrapping Text wrapping Image, all named "Settings" — one thing, and
        # three rows would look to the confidence rule like three candidates.
        button = element("Settings", "button", rect=(0, 0, 120, 40))
        text = element("Settings", "text", rect=(10, 10, 110, 30), interactive=False)
        image = element("Settings", "image", rect=(12, 12, 28, 28), interactive=False)
        result = screen_context.filter_elements((text, image, button), screen=SCREEN)
        assert labels(result) == ["Settings"]
        assert result.elements[0].control_type == "button"


class TestLayer2Prioritization:
    def test_interactive_controls_come_before_static_text(self):
        result = screen_context.filter_elements(
            (
                element("Some paragraph of text", "text", interactive=False),
                element("Submit"),
            ),
            screen=SCREEN,
        )
        assert labels(result)[0] == "Submit"

    def test_a_button_outranks_static_text_with_the_same_words(self):
        result = screen_context.filter_elements(
            (
                element("Settings", "text", rect=(0, 0, 100, 20), interactive=False),
                element("Settings", "button", rect=(0, 200, 100, 240)),
            ),
            command="click settings",
            screen=SCREEN,
        )
        assert result.elements[0].control_type == "button"


class TestLayer3Relevance:
    def test_a_synonym_counts_as_a_near_miss(self):
        # The headline case: the user says "settings", the button says "Preferences".
        # They score ~28 against each other textually — no fuzzy threshold can rescue
        # this, which is exactly why the synonym table exists.
        preferences = element("Preferences")
        assert screen_context.relevance(preferences, "settings") >= screen_context.PLAUSIBLE_SCORE

    def test_a_synonym_survives_truncation(self):
        noise = [element(f"Unrelated control {i}", rect=(0, i * 50, 100, i * 50 + 40))
                 for i in range(40)]
        result = screen_context.filter_elements(
            (*noise, element("Preferences", rect=(0, 900, 100, 940))),
            command="click the settings button",
            screen=SCREEN,
            max_elements=10,
        )
        assert "Preferences" in labels(result)

    def test_relevance_ranks_the_target_first(self):
        result = screen_context.filter_elements(
            (element("Cancel"), element("Download", rect=(0, 300, 100, 340)), element("Help")),
            command="click download",
            screen=SCREEN,
        )
        assert labels(result)[0] == "Download"

    def test_a_single_word_of_a_long_command_still_matches(self):
        # "click the big blue download button now" — the whole-string score against
        # "Download" is diluted by six words that appear on no control.
        target = element("Download")
        assert screen_context.relevance(target, "big blue download") >= screen_context.PLAUSIBLE_SCORE


class TestLayer4Cap:
    def test_the_list_is_capped(self):
        many = [element(f"Button {i}", rect=(0, i * 20, 100, i * 20 + 15)) for i in range(60)]
        result = screen_context.filter_elements(tuple(many), screen=SCREEN, max_elements=20)
        assert len(result.elements) == 20

    def test_truncation_keeps_interactive_elements_over_static_text(self):
        buttons = [element(f"Button {i}", rect=(0, i * 20, 100, i * 20 + 15)) for i in range(10)]
        texts = [
            element(f"Paragraph {i}", "text", rect=(200, i * 20, 400, i * 20 + 15),
                    interactive=False)
            for i in range(40)
        ]
        result = screen_context.filter_elements(
            tuple(texts + buttons), screen=SCREEN, max_elements=10
        )
        assert all(e.interactive for e in result.elements)
        assert result.stats.kept_static == 0

    def test_static_text_fills_the_remaining_room(self):
        result = screen_context.filter_elements(
            (element("Only button"), element("Some text", "text", interactive=False)),
            screen=SCREEN,
            max_elements=20,
        )
        assert labels(result) == ["Only button", "Some text"]


class TestLayer5Widening:
    def test_nothing_plausible_widens_instead_of_guessing(self):
        # The only thing resembling the command is DISABLED — strictly filtered out.
        # Widening is what turns "here are five things you didn't ask about" into
        # "here is the greyed-out Save button you probably meant".
        elements = (
            element("Save", enabled=False, rect=(0, 0, 100, 40)),
            element("Aardvark", rect=(0, 100, 100, 140)),
            element("Bicycle", rect=(0, 200, 100, 240)),
        )
        result = screen_context.filter_elements(
            elements, command="click save", screen=SCREEN
        )
        assert result.widened
        assert "Save" in labels(result)

    def test_a_plausible_match_does_not_widen(self):
        result = screen_context.filter_elements(
            (element("Save"), element("Cancel")), command="click save", screen=SCREEN
        )
        assert result.widened is False

    def test_no_command_never_widens(self):
        # With no target there is nothing to be implausible about; re-running the whole
        # filter in relaxed mode would only add noise to "what's on my screen".
        result = screen_context.filter_elements((element("Save"),), screen=SCREEN)
        assert result.widened is False


class TestRendering:
    def test_model_block_lists_type_and_label(self):
        block = screen_context.render_for_model(
            (element("Settings"), element("Search", "edit")), "Some App"
        )
        assert 'button "Settings"' in block
        assert 'edit "Search"' in block
        assert "Some App" in block

    def test_model_block_is_empty_for_no_elements(self):
        assert screen_context.render_for_model(()) == ""

    def test_a_twenty_element_screen_stays_within_the_token_budget(self):
        # The whole justification for filtering: 400 tokens costs ~9s of prompt eval on
        # the 3B before a single output token. Twenty filtered elements must cost far
        # less than that, and this is the assertion that keeps it true.
        elements = tuple(
            element(f"Some Control Number {i}", rect=(0, i * 20, 200, i * 20 + 15))
            for i in range(20)
        )
        block = screen_context.render_for_model(elements, "A Fairly Long Window Title")
        assert screen_context.estimate_tokens(block) < 250

    def test_very_long_labels_are_truncated(self):
        block = screen_context.render_for_model((element("x" * 400),))
        assert len(block) < 200

    def test_spoken_description_names_the_window_and_some_controls(self):
        snapshot = ScreenSnapshot(window_title="Settings", elements=())
        spoken = screen_context.describe_for_user(
            snapshot, (element("Bluetooth"), element("Network", rect=(0, 300, 100, 340)))
        )
        assert "Settings" in spoken
        assert "Bluetooth" in spoken

    def test_spoken_description_admits_when_it_can_see_nothing(self):
        snapshot = ScreenSnapshot(window_title="Some App", elements=())
        spoken = screen_context.describe_for_user(snapshot, ())
        assert "can't read" in spoken


class TestNormalizeTarget:
    def test_the_verb_and_filler_are_stripped(self):
        assert screen_context.normalize_target("click on the settings button please") == "settings"

    def test_a_bare_label_is_unchanged(self):
        assert screen_context.normalize_target("Download") == "download"
