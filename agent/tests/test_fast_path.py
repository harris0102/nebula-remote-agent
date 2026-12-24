"""Tests for engine/fast_path.py — pattern matching and execution against a fake
PlatformController (see conftest.py). Covers every recognized command plus explicit
no-match cases, per the Phase 3 spec."""

from __future__ import annotations

from remote_agent.engine import fast_path
from tests.conftest import FakeController


class TestMatching:
    def test_scroll_up(self, controller):
        result = fast_path.match("scroll up")
        assert result.matched
        assert result.action.name == "scroll_up"
        assert fast_path.execute_sync(controller, result.action) is True
        assert controller.scrolls == [(0, -3)]

    def test_scroll_down(self, controller):
        result = fast_path.match("scroll down")
        assert fast_path.execute_sync(controller, result.action) is True
        assert controller.scrolls == [(0, 3)]

    def test_go_back(self, controller):
        result = fast_path.match("go back")
        assert result.matched
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("left", ["alt"])]

    def test_back_without_go_prefix(self, controller):
        result = fast_path.match("back")
        assert result.matched
        assert result.action.name == "go_back"

    def test_go_forward(self, controller):
        result = fast_path.match("go forward")
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("right", ["alt"])]

    def test_close_this(self, controller):
        result = fast_path.match("close this")
        assert result.matched
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("f4", ["alt"])]

    def test_close_window(self, controller):
        assert fast_path.match("close window").matched

    def test_close_bare(self, controller):
        assert fast_path.match("close").matched

    def test_minimize(self, controller):
        result = fast_path.match("minimize this")
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("down", ["cmd"])]

    def test_maximize(self, controller):
        result = fast_path.match("maximize")
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("up", ["cmd"])]

    def test_open_app(self, controller):
        # Matching is done against the lowercased-normalized text (see
        # fast_path._normalize), so the captured app name comes out lowercase too.
        result = fast_path.match("open Chrome")
        assert result.matched
        assert result.action.name == "open_app"
        assert fast_path.execute_sync(controller, result.action) is True
        assert controller.launched_apps == ["chrome"]

    def test_open_app_failure_propagates(self, controller):
        controller.launch_app_result = False
        result = fast_path.match("open Nonexistent")
        assert fast_path.execute_sync(controller, result.action) is False

    def test_click_element(self, controller):
        result = fast_path.match("click the download button")
        assert result.matched
        assert result.action.name == "click_element"
        assert fast_path.execute_sync(controller, result.action) is True
        assert controller.clicked_elements == ["the download button"]

    def test_volume_up(self, controller):
        result = fast_path.match("volume up")
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("media_volume_up", [])]

    def test_volume_down(self, controller):
        result = fast_path.match("volume down")
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("media_volume_down", [])]

    def test_play(self, controller):
        result = fast_path.match("play")
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("media_play_pause", [])]

    def test_pause(self, controller):
        assert fast_path.match("pause").matched

    def test_play_pause_combined(self, controller):
        assert fast_path.match("play/pause").matched

    def test_next_track(self, controller):
        result = fast_path.match("next")
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("media_next", [])]

    def test_skip(self, controller):
        assert fast_path.match("skip").matched

    def test_previous_track(self, controller):
        result = fast_path.match("previous")
        fast_path.execute_sync(controller, result.action)
        assert controller.keys == [("media_previous", [])]

    def test_prev_abbreviation(self, controller):
        assert fast_path.match("prev").matched


class TestNormalization:
    def test_case_insensitive(self):
        assert fast_path.match("SCROLL DOWN").matched

    def test_trailing_punctuation_stripped(self):
        assert fast_path.match("scroll down.").matched

    def test_extra_whitespace_collapsed(self):
        assert fast_path.match("scroll   down").matched


class TestNoMatch:
    def test_empty_string(self):
        assert fast_path.match("").matched is False

    def test_whitespace_only(self):
        assert fast_path.match("   ").matched is False

    def test_freeform_question_does_not_match(self):
        result = fast_path.match("what is the weather like today")
        assert result.matched is False
        assert result.action is None

    def test_unrelated_sentence_does_not_match(self):
        assert fast_path.match("tell me a joke").matched is False

    def test_a_command_buried_in_an_unrelated_sentence_is_not_a_match(self):
        # Patterns are anchored: a fast-path verb appearing inside a sentence that is
        # ABOUT something else must not fire. "Tell me how to scroll down" is a question.
        assert fast_path.match("tell me how to scroll down").matched is False

    def test_a_qualified_target_is_still_not_a_bare_command(self):
        # "minimize the settings window" names a SPECIFIC window, which the fast path
        # can't target — only the foreground one. It must decline rather than minimize
        # the wrong thing. (Contrast `minimize this window`, which is the plain command
        # with filler attached and now matches — see TestTolerantPhrasing.)
        assert fast_path.match("minimize the settings window").matched is False


class TestMultiStepOpenDeclines:
    """The Phase 4 engine loop needs multi-step/conjunction "open ..."/"click ..."
    commands to fall through to it, not get misread as a literal app launch/click by
    fast_path's otherwise-unbounded ".+" capture — see fast_path.py's _MULTI_STEP_RE."""

    def test_roadmap_golden_path_example_is_not_swallowed_by_open_app(self, controller):
        result = fast_path.match("open my downloads folder and tell me the newest file")
        assert result.matched is False
        assert controller.launched_apps == []

    def test_open_with_then_declines(self):
        assert fast_path.match("open chrome then search for cats").matched is False

    def test_plain_open_app_still_matches(self):
        # The guard must not become so broad it breaks the ordinary Phase 3 case.
        result = fast_path.match("open Chrome")
        assert result.matched
        assert result.action.name == "open_app"

    def test_click_with_and_declines(self):
        assert fast_path.match("click the download button and wait").matched is False

    def test_plain_click_still_matches(self):
        assert fast_path.match("click the download button").matched is True


class TestVolumeAbsolute:
    """Real-device testing found "volume up to 80" reaching the reasoning engine (no
    fast-path pattern claimed it) with no volume-setting tool available, and the model
    hallucinated `open_app(name="volume")`. This is the fix: a real supported pattern,
    tested here to make sure it now matches — and specifically that its ACTION is
    "set_volume", never "open_app" (the exact regression)."""

    def test_volume_up_to_n_matches_set_volume_not_open_app(self, controller):
        result = fast_path.match("volume up to 80")
        assert result.matched
        assert result.action.name == "set_volume"

        assert fast_path.execute_sync(controller, result.action) is True
        assert controller.volume_calls == [80]
        assert controller.launched_apps == []  # the exact original bug

    def test_set_volume_to_n_matches(self, controller):
        result = fast_path.match("set volume to 55")
        assert result.matched
        assert result.action.name == "set_volume"
        fast_path.execute_sync(controller, result.action)
        assert controller.volume_calls == [55]

    def test_volume_down_to_n_matches(self, controller):
        result = fast_path.match("volume down to 10")
        assert result.matched
        fast_path.execute_sync(controller, result.action)
        assert controller.volume_calls == [10]

    def test_bare_volume_to_n_matches(self, controller):
        result = fast_path.match("volume to 30")
        assert result.matched
        fast_path.execute_sync(controller, result.action)
        assert controller.volume_calls == [30]

    def test_percent_sign_is_accepted(self, controller):
        assert fast_path.match("volume up to 80%").matched

    def test_out_of_range_declines(self):
        assert fast_path.match("volume up to 150").matched is False

    def test_plain_volume_up_still_matches_relative_pattern(self, controller):
        # Must not regress the existing relative volume_up/volume_down commands.
        result = fast_path.match("volume up")
        assert result.matched
        assert result.action.name == "volume_up"

    def test_controller_that_cannot_set_absolute_volume_declines_cleanly_at_execution(
        self,
    ):
        # A controller without absolute volume support (the PlatformController
        # default) must report honest failure, never silently mis-target something
        # else — this is the "if it can't, decline cleanly" half of the fix.
        class NoVolumeController(FakeController):
            def set_volume(self, percent: float) -> bool:
                return False

        result = fast_path.match("volume up to 80")
        assert fast_path.execute_sync(NoVolumeController(), result.action) is False


class TestOpenFolderResolvesBeforeAppLaunch:
    """Real-device testing found "open my downloads folder" / "open file explorer" /
    "open my pc" launching literally-named apps that don't exist (Windows "cannot find"
    dialogs). Folder-shaped targets must resolve via resolve_known_folder and open
    THAT real path — never the literal phrase — before ever calling launch_app with
    the phrase itself."""

    def test_known_folder_alias_opens_the_resolved_path_not_the_literal_phrase(
        self, controller
    ):
        # fast_path's `_open_app` captures the FULL "open X" remainder verbatim
        # ("my downloads folder", not a pre-normalized "downloads folder") — the real
        # WindowsController normalizes that itself; FakeController is a dumb
        # stand-in, so the test configures the exact key that will be looked up.
        controller.known_folders["my downloads folder"] = "C:\\Users\\test\\Downloads"
        result = fast_path.match("open my downloads folder")
        assert result.matched

        fast_path.execute_sync(controller, result.action)

        assert controller.launched_apps == ["C:\\Users\\test\\Downloads"]

    def test_non_folder_app_name_is_unaffected(self, controller):
        # controller.known_folders is empty -> resolve_known_folder returns None for
        # "chrome" -> falls through to launch_app("chrome") exactly as before.
        result = fast_path.match("open Chrome")
        fast_path.execute_sync(controller, result.action)
        assert controller.launched_apps == ["chrome"]

    def test_unresolvable_folder_phrase_falls_back_to_literal_launch_app(self, controller):
        # controller.known_folders doesn't have an entry for this phrase -> treated as
        # a literal app name, same honest-failure path as any unresolvable app.
        controller.launch_app_result = False
        result = fast_path.match("open some totally unknown thing")
        success = fast_path.execute_sync(controller, result.action)
        assert success is False
        assert controller.launched_apps == ["some totally unknown thing"]
