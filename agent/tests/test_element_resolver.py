"""Tests for engine/element_resolver.py — the confidence rule applied to the screen.

The three outcomes are the whole contract, and the middle one is the one worth having:
a close call must become a QUESTION, not a click. Clicking the wrong control is silent
and sometimes destructive ("Delete" and "Details" are adjacent in real context menus),
which is why the same thresholds that govern app resolution govern this.
"""

from __future__ import annotations

from remote_agent.engine import element_resolver
from remote_agent.engine.element_resolver import Outcome
from remote_agent.platform.base import ScreenElement


def element(
    name: str,
    control_type: str = "button",
    *,
    rect: tuple[int, int, int, int] = (0, 0, 100, 40),
    interactive: bool = True,
) -> ScreenElement:
    left, top, right, bottom = rect
    return ScreenElement(
        name=name, control_type=control_type,
        left=left, top=top, right=right, bottom=bottom, interactive=interactive,
    )


class TestResolved:
    def test_an_exact_label_resolves(self):
        result = element_resolver.resolve(
            "the settings button", (element("Settings"), element("Downloads"))
        )
        assert result.outcome is Outcome.RESOLVED
        assert result.element.name == "Settings"

    def test_a_synonym_resolves_when_it_stands_alone(self):
        # "settings" against a button labelled "Preferences" — no textual similarity at
        # all, and nothing else on screen competing.
        result = element_resolver.resolve(
            "settings", (element("Preferences"), element("Aardvark"))
        )
        assert result.outcome is Outcome.RESOLVED
        assert result.element.name == "Preferences"

    def test_a_named_control_type_filters_out_matching_static_text(self):
        # "the settings BUTTON" is a claim about the kind of control. Without the type
        # filter, the identically-named Text sits in the runner-up slot and the
        # confidence rule reads it as genuine ambiguity.
        result = element_resolver.resolve(
            "the settings button",
            (
                element("Settings", "text", rect=(0, 0, 80, 20), interactive=False),
                element("Settings", "button", rect=(0, 100, 80, 140)),
            ),
        )
        assert result.outcome is Outcome.RESOLVED
        assert result.element.control_type == "button"

    def test_an_interactive_control_wins_over_a_static_label_of_the_same_name(self):
        result = element_resolver.resolve(
            "download",
            (
                element("Download", "text", rect=(0, 0, 80, 20), interactive=False),
                element("Download", "button", rect=(0, 100, 80, 140)),
            ),
        )
        assert result.resolved
        assert result.element.interactive


class TestAmbiguous:
    """The case the whole module exists for. A screen routinely shows two controls whose
    labels are near-identical and whose consequences are not — "Sign in" and "Sign up"
    score exactly 90 apiece against a spoken "sign", and picking the higher one is
    picking at random."""

    def test_two_equally_close_labels_ask_instead_of_clicking(self):
        result = element_resolver.resolve(
            "sign", (element("Sign in"), element("Sign up", rect=(0, 50, 100, 90)))
        )
        assert result.outcome is Outcome.AMBIGUOUS
        assert result.element is None

    def test_the_ambiguous_question_names_the_real_alternatives(self):
        result = element_resolver.resolve(
            "sign", (element("Sign in"), element("Sign up", rect=(0, 50, 100, 90)))
        )
        question = element_resolver.clarifying_question("sign", result)
        assert "Sign in" in question
        assert "Sign up" in question
        assert question.endswith("?")

    def test_an_exact_label_still_wins_over_close_neighbours(self):
        # The other half of the rule, and the reason it isn't simply "ask whenever
        # anything is close": if the user said precisely what a control is called, there
        # is nothing to be uncertain about. "Save as"/"Save all" score 90 to "Save"'s
        # 100, which is real clearance rather than a coin flip.
        result = element_resolver.resolve(
            "save",
            (
                element("Save"),
                element("Save as", rect=(0, 50, 100, 90)),
                element("Save all", rect=(0, 100, 100, 140)),
            ),
        )
        assert result.outcome is Outcome.RESOLVED
        assert result.element.name == "Save"


class TestNone:
    def test_nothing_close_never_clicks(self):
        # "Save" scores 60 against "xylophone" on phonetic noise alone, which is over
        # `FLOOR_SCORE`, so the raw outcome is AMBIGUOUS rather than NONE. What matters
        # is what the user gets: nothing is clicked, and the question filters to STRONG
        # candidates so the answer is honest rather than a list of things they never
        # said. Same design as engine/app_resolver.py's "open steam" case.
        result = element_resolver.resolve(
            "xylophone", (element("Save"), element("Cancel", rect=(0, 50, 100, 90)))
        )
        assert result.element is None
        assert "can't see" in element_resolver.clarifying_question("xylophone", result)

    def test_an_empty_screen_resolves_to_nothing(self):
        assert element_resolver.resolve("settings", ()).outcome is Outcome.NONE

    def test_an_empty_description_resolves_to_nothing(self):
        assert element_resolver.resolve("", (element("Save"),)).outcome is Outcome.NONE

    def test_the_not_found_message_names_the_window(self):
        message = element_resolver.not_found_message("settings", "Notepad")
        assert "settings" in message
        assert "Notepad" in message

    def test_a_none_outcome_never_offers_the_leftovers_as_a_question(self):
        # A NONE resolution carries no candidates worth reading back; asking "did you
        # mean Save, or Cancel?" for "xylophone" would be noise dressed up as a question.
        result = element_resolver.resolve(
            "xylophone", (element("Save"), element("Cancel", rect=(0, 50, 100, 90)))
        )
        question = element_resolver.clarifying_question("xylophone", result)
        assert "can't see" in question


class TestSpokenControlType:
    def test_the_head_noun_wins_over_a_modifier(self):
        # "the button in the options menu" — the thing being named is a menu, and
        # matching the first type word would filter to buttons on a modifier.
        types = element_resolver.spoken_control_type("the button in the options menu")
        assert "menu item" in types

    def test_no_type_word_means_no_filter(self):
        assert element_resolver.spoken_control_type("settings") is None

    def test_the_type_filter_is_skipped_when_nothing_matches_it(self):
        # "the settings button" on a screen whose Settings is a menu item must still
        # resolve — the type is a preference, and applying it to an empty set would turn
        # a findable control into a false "not found".
        result = element_resolver.resolve(
            "the settings button", (element("Settings", "menu item"),)
        )
        assert result.resolved
