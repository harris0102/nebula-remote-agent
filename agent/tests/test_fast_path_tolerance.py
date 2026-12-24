"""The commands that were falling through to the LLM, and the phrasings that caused it.

Every case here comes from real session logs where a command the fast path already knew
how to execute was classified `intent=other rule=no_rule` and handed to a 2-5s model
round trip instead. "Close." was said five times in one session and matched zero times.

These are separated from tests/test_fast_path.py deliberately: that file tests that the
command map WORKS, this one tests that it is REACHABLE from the way people actually
speak. They fail for different reasons and should be read separately.
"""

from __future__ import annotations

import pytest

from remote_agent.engine import fast_path, utterance


def action_name(text: str) -> str | None:
    result = fast_path.match(text)
    return result.action.name if result.matched else None


class TestCloseWasSaidFiveWaysAndMatchedNone:
    @pytest.mark.parametrize(
        "said",
        [
            "close",
            "Close.",
            "Close!",
            "closing",
            "Closing.",
            "close it",
            "close this",
            "close the window",
            "close this window",
            "close that window",
            "Close, please",
            "please close the window",
            "can you close the window",
            "close the app",
            "shut the window",
            "exit this window",
        ],
    )
    def test_every_spoken_form_of_close_reaches_the_close_action(self, said):
        assert action_name(said) == "close_window"

    def test_close_tab_is_still_a_different_command(self):
        # ctrl+W and alt+F4 do different things; the general close pattern's optional
        # object must not absorb the word "tab".
        assert action_name("close the tab") == "close_tab"

    def test_closing_a_named_window_is_declined(self):
        # The fast path can only close the FOREGROUND window. A command naming a
        # specific one has to decline rather than close whatever happens to be in front.
        assert action_name("close the settings window") is None


class TestBareClick:
    @pytest.mark.parametrize("said", ["click", "Click.", "clicking", "click it", "click that"])
    def test_a_click_with_no_target_clicks_where_the_pointer_is(self, said):
        assert action_name(said) == "click_left"

    def test_a_click_with_a_target_is_still_an_element_click(self):
        assert action_name("click the download button") == "click_element"

    def test_right_and_double_click(self):
        assert action_name("right click") == "click_right"
        assert action_name("double click") == "double_click"
        assert action_name("double-click") == "double_click"

    def test_bare_click_presses_and_releases_at_the_current_position(self, controller):
        result = fast_path.match("click")
        fast_path.execute_sync(controller, result.action)
        # No coordinates: a relative-mode click at wherever the pointer already is,
        # which is what the user is looking at on the screen stream.
        assert controller.mouse_downs == ["left"]
        assert controller.mouse_ups == ["left"]
        assert controller.moves == []


class TestGerunds:
    @pytest.mark.parametrize(
        ("said", "expected"),
        [
            ("closing", "close_window"),
            ("scrolling down", "scroll_down"),
            ("minimizing", "minimize_window"),
            ("maximizing", "maximize_window"),
            ("refreshing", "refresh"),
            ("clicking", "click_left"),
            ("pausing", "play_pause"),
        ],
    )
    def test_gerunds_map_to_their_verb(self, said, expected):
        assert action_name(said) == expected

    def test_a_noun_ending_in_ing_is_not_a_gerund(self):
        # The reason the map is a fixed table and not an "-ing" rule: "settings" is a
        # real word in a real command, and stripping it would produce "sett".
        assert utterance.normalize("open settings") == "open settings"

    def test_only_the_leading_word_is_de_gerunded(self):
        assert utterance.normalize("open the running app") == "open the running app"


class TestNewlyReachableCommands:
    """One keystroke each. Every one of these was reaching the reasoning engine, which
    had no tool that could serve it — paying seconds to decide to press ctrl+C."""

    @pytest.mark.parametrize(
        ("said", "expected"),
        [
            ("refresh", "refresh"),
            ("reload the page", "refresh"),
            ("new tab", "new_tab"),
            ("close the tab", "close_tab"),
            ("reopen the last tab", "reopen_tab"),
            ("copy", "copy"),
            ("paste", "paste"),
            ("cut", "cut"),
            ("select all", "select_all"),
            ("save", "save"),
            ("save it", "save"),
            ("redo", "redo"),
            ("press enter", "press_enter"),
            ("escape", "press_esc"),
            ("hit tab", "press_tab"),
            ("zoom in", "zoom_in"),
            ("zoom out", "zoom_out"),
            ("reset the zoom", "zoom_reset"),
            ("switch window", "switch_window"),
            ("show the desktop", "show_desktop"),
            ("full screen", "fullscreen"),
            ("page down", "page_down"),
            ("page up", "page_up"),
            ("scroll to the top", "scroll_top"),
            ("scroll to the bottom", "scroll_bottom"),
        ],
    )
    def test_command_is_claimed_by_the_fast_path(self, said, expected):
        assert action_name(said) == expected

    def test_copy_sends_ctrl_c(self, controller):
        fast_path.execute_sync(controller, fast_path.match("copy").action)
        assert controller.keys == [("c", ["ctrl"])]

    def test_zoom_in_uses_ctrl_equals_not_ctrl_plus(self, controller):
        # "+" is a shifted key on most layouts; synthesizing it under a held ctrl is
        # unreliable. Every browser accepts ctrl+= as zoom-in.
        fast_path.execute_sync(controller, fast_path.match("zoom in").action)
        assert controller.keys == [("=", ["ctrl"])]


class TestStillDeclinesWhatItShould:
    @pytest.mark.parametrize(
        "said",
        [
            "what is the weather like today",
            "tell me a joke",
            "tell me how to scroll down",
            "open my downloads folder and tell me the newest file",
            "close chrome then open spotify",
            "up",
            "down",
        ],
    )
    def test_no_match(self, said):
        assert action_name(said) is None

    def test_a_bare_direction_is_not_a_scroll(self):
        # A bare "up"/"down" in a voice session is far more likely to be an answer to a
        # question the agent just asked than a scroll request. The verb is required.
        assert action_name("up") is None
        assert action_name("scroll up") == "scroll_up"


class TestNormalizationIsShared:
    def test_intent_and_fast_path_see_the_same_string(self):
        from remote_agent.engine import intent

        # The two layers used to carry separate copies of this logic and drifted, which
        # is how a gerund could be tolerated by one and not the other.
        for said in ("Closing.", "please open chrome", "SCROLL DOWN!"):
            assert intent.normalize(said) == fast_path._normalize(said)
