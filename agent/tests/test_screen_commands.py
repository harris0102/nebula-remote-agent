"""Screen understanding end to end through engine/commands.py.

Where test_screen_context.py tests the filtering and test_element_resolver.py tests the
decision, this proves the two are wired together correctly behind a spoken command:
"what's on my screen" answers from the accessibility tree with no model involved, and
"click the settings button" either clicks the real element or asks — never guesses.
"""

from __future__ import annotations

import asyncio

import pytest

from remote_agent.engine.commands import CommandRouter
from remote_agent.engine.session import SessionContext
from remote_agent.platform.base import ScreenElement


def element(
    name: str,
    control_type: str = "button",
    *,
    rect: tuple[int, int, int, int] = (100, 100, 260, 140),
    interactive: bool = True,
    enabled: bool = True,
) -> ScreenElement:
    left, top, right, bottom = rect
    return ScreenElement(
        name=name, control_type=control_type,
        left=left, top=top, right=right, bottom=bottom,
        interactive=interactive, enabled=enabled,
    )


class FakeBrowser:
    async def search(self, args):
        raise AssertionError("the browser must not be involved in a screen command")


@pytest.fixture
def router(controller, store):
    return CommandRouter(
        controller=controller,
        browser=FakeBrowser(),
        store=store,
        session_context=SessionContext(),
        loop=asyncio.get_event_loop(),
    )


class TestWhatsOnMyScreen:
    async def test_it_describes_the_window_and_controls(self, router, controller):
        controller.window_title = "Settings"
        controller.screen_elements = [
            element("Bluetooth & devices"),
            element("Network & internet", rect=(100, 200, 260, 240)),
            element("", "pane", rect=(0, 0, 1920, 1080), interactive=False),
        ]

        handled = await router.try_handle("what's on my screen")

        assert handled is not None
        assert handled.action == "read_screen"
        assert handled.success
        assert "Settings" in handled.message
        assert "Bluetooth" in handled.message

    async def test_a_blind_controller_says_so_rather_than_inventing(self, router, controller):
        # The PlatformController default is an empty tuple — "this backend can't see the
        # screen". That must read as "no information", never as "the screen is empty".
        controller.window_title = ""
        controller.screen_elements = []

        handled = await router.try_handle("what do you see")

        assert handled is not None
        assert handled.success is False
        assert "can't" in handled.message.lower()

    async def test_it_never_reaches_the_reasoning_engine(self, router, controller):
        # Claimed deterministically: the answer is a fact the agent can read, and
        # routing it to the planner would spend seconds deciding to call a tool whose
        # output is already the whole answer.
        controller.screen_elements = [element("Save")]
        assert await router.try_handle("what is on my screen") is not None


class TestClickTheSettingsButton:
    async def test_a_clear_match_clicks_the_real_element(self, router, controller):
        controller.window_title = "Some App"
        controller.screen_elements = [
            element("Settings"),
            element("Downloads", rect=(100, 200, 260, 240)),
            element("History", rect=(100, 300, 260, 340)),
        ]

        handled = await router.try_handle("click the settings button")

        assert handled is not None
        assert handled.success
        assert controller.clicked_element_labels == ["Settings"]
        assert "Settings" in handled.message

    async def test_a_synonym_still_finds_the_control(self, router, controller):
        # The headline case: the user says "settings", the button says "Preferences".
        controller.screen_elements = [
            element("Preferences"),
            element("Aardvark", rect=(100, 200, 260, 240)),
        ]

        handled = await router.try_handle("click settings")

        assert handled.success
        assert controller.clicked_element_labels == ["Preferences"]

    async def test_an_ambiguous_target_asks_and_clicks_nothing(self, router, controller):
        controller.screen_elements = [
            element("Sign in"),
            element("Sign up", rect=(100, 200, 260, 240)),
        ]

        handled = await router.try_handle("click sign")

        assert handled.success is False
        assert controller.clicked_element_labels == []
        assert "Sign in" in handled.message and "Sign up" in handled.message
        assert handled.message.endswith("?")

    async def test_a_target_that_isnt_there_is_reported_honestly(self, router, controller):
        controller.window_title = "Notepad"
        controller.screen_elements = [element("Save"), element("Cancel", rect=(100, 200, 260, 240))]

        handled = await router.try_handle("click the xylophone button")

        assert handled.success is False
        assert controller.clicked_element_labels == []
        assert "xylophone" in handled.message

    async def test_a_failed_click_is_reported_as_a_failure(self, router, controller):
        controller.screen_elements = [element("Settings")]
        controller.click_element_at_result = False

        handled = await router.try_handle("click the settings button")

        assert handled.success is False
        assert "couldn't click" in handled.message

    async def test_an_unreadable_screen_does_not_fall_back_to_a_blind_click(
        self, router, controller
    ):
        controller.screen_elements = []
        handled = await router.try_handle("click the settings button")
        assert handled.success is False
        assert controller.clicked_element_labels == []

    async def test_click_the_second_link_is_still_a_browser_action(self, router, controller):
        # Ordering guard: an ordinal into search results is not a control labelled "the
        # second link", and the browser rules must keep claiming it. Asserted on the
        # classification rather than by running it — the point is which rule wins, and
        # executing it would only exercise the browser tool this test doesn't have.
        from remote_agent.engine import intent

        assert intent.classify("click the second link").intent is intent.Intent.BROWSER_ACTION
        assert intent.classify("click the settings button").intent is intent.Intent.CLICK_ELEMENT


class TestScreenToolsForThePlanner:
    """tools/screen.py — the same capability reached from a validated tool call rather
    than a spoken command. It exists for the multi-step case where the screen is an
    OBSERVATION between steps, not the whole request."""

    async def test_screen_read_returns_both_a_spoken_line_and_structured_elements(
        self, controller
    ):
        from remote_agent.tools import screen as screen_tools

        controller.window_title = "Settings"
        controller.screen_elements = [element("Bluetooth"), element("Network", rect=(100, 200, 260, 240))]

        result = await screen_tools.screen_read(asyncio.get_event_loop(), controller)

        assert result.success
        assert "Bluetooth" in result.message
        assert {"name": "Bluetooth", "type": "button"} in result.data["elements"]

    async def test_screen_click_names_the_candidates_when_ambiguous(self, controller):
        # The tool result becomes an observation in the NEXT model call, so naming the
        # real labels is what lets the planner choose from things that exist instead of
        # re-guessing from the original wording.
        from remote_agent.tools import screen as screen_tools

        controller.screen_elements = [
            element("Sign in"),
            element("Sign up", rect=(100, 200, 260, 240)),
        ]

        result = await screen_tools.screen_click(
            asyncio.get_event_loop(), controller, {"description": "sign"}
        )

        assert result.success is False
        assert controller.clicked_element_labels == []
        assert "Sign in" in result.message and "Sign up" in result.message
        assert result.data["ambiguous"] is True
