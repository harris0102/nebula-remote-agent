"""Tests for engine/commands.py — the router, end to end from a transcript to an action.

Where test_intent.py proves a command is CLASSIFIED correctly, this proves it is then
DONE correctly: the right subsystem is called, the right thing is said back, and — the
recurring theme — nothing is launched when the router should have asked instead.

Every command listed as previously-failing has a test here.
"""

from __future__ import annotations

import asyncio

import pytest

from remote_agent.engine.commands import CommandRouter
from remote_agent.engine.session import SessionContext
from remote_agent.platform.base import AppEntry
from remote_agent.tools.base import ToolResult

CATALOG = (
    AppEntry("Microsoft Teams", "aumid:teams", "apps_folder"),
    AppEntry("Steam", "C:/steam.exe", "start_menu"),
    AppEntry("WhatsApp", "aumid:whatsapp", "apps_folder"),
    AppEntry("Google Chrome", "aumid:chrome", "apps_folder", exec_target="C:/chrome.exe"),
    AppEntry("Microsoft Edge", "aumid:edge", "apps_folder", exec_target="C:/msedge.exe"),
    AppEntry("Spotify", "C:/spotify.exe", "app_paths"),
)


class FakeBrowser:
    def __init__(self) -> None:
        self.searches: list[str] = []
        self.opened_results: list[int] = []
        self.search_result = ToolResult(True, "Searched for x.")
        self.open_result_result = ToolResult(True, "Opened portswigger.net.")

    async def search(self, args):
        self.searches.append(args["query"])
        return self.search_result

    async def open_result(self, args):
        self.opened_results.append(args["index"])
        return self.open_result_result


@pytest.fixture
def router_parts(controller, store):
    controller.apps = CATALOG
    browser = FakeBrowser()
    session = SessionContext()
    return controller, browser, session, store


@pytest.fixture
def router(router_parts):
    controller, browser, session, store = router_parts
    return CommandRouter(
        controller=controller, browser=browser, store=store,
        session_context=session, loop=asyncio.get_event_loop(),
    )


def _make_router(router_parts, **overrides):
    controller, browser, session, store = router_parts
    kwargs = {
        "controller": controller, "browser": browser, "store": store,
        "session_context": session, "loop": asyncio.get_event_loop(),
    }
    kwargs.update(overrides)
    return CommandRouter(**kwargs)


# ---------------------------------------------------------------------------
# Previously-failing commands
# ---------------------------------------------------------------------------


class TestPreviouslyFailingCommands:
    async def test_open_whatsapp_launches_the_store_app(self, router, router_parts):
        controller = router_parts[0]
        handled = await router.try_handle("open whatsapp")
        assert handled.success is True
        assert controller.launched_targets == ["aumid:whatsapp"]

    async def test_open_whazzap_still_finds_whatsapp(self, router, router_parts):
        controller = router_parts[0]
        handled = await router.try_handle("open whazzap")
        assert handled.success is True
        assert controller.launched_targets == ["aumid:whatsapp"]

    async def test_open_youtube_never_reaches_the_app_launcher(self, router, router_parts):
        controller = router_parts[0]
        handled = await router.try_handle("open youtube")
        assert handled.success is True
        assert handled.action == "browser_open"
        # The URL went to the OS's default handler, not to launch_app with "youtube".
        assert controller.launched_targets == ["https://www.youtube.com"]
        assert controller.launched_apps == ["https://www.youtube.com"]

    async def test_open_youtube_on_chrome_uses_chromes_executable(self, router, router_parts):
        controller = router_parts[0]
        handled = await router.try_handle("open youtube on chrome")
        assert handled.success is True
        # A URL must be passed as an ARGUMENT to a real executable — handing it to an
        # AppUserModelID opens the browser on a blank tab and drops the URL.
        assert controller.launched_with_args == [("C:/chrome.exe", "https://www.youtube.com")]

    async def test_volume_200_clamps_and_says_so(self, router, router_parts):
        controller = router_parts[0]
        handled = await router.try_handle("volume 200")
        assert handled.success is True
        assert controller.volume_calls == [100]
        assert "100" in handled.message
        assert controller.launched_targets == [], "reached the app launcher"

    async def test_volume_down_to_20_sets_the_level(self, router, router_parts):
        controller = router_parts[0]
        handled = await router.try_handle("volume down to 20")
        assert handled.success is True
        assert controller.volume_calls == [20]

    async def test_search_and_open_the_first_url(self, router, router_parts):
        browser = router_parts[1]
        handled = await router.try_handle("search for burpsuite and open the first URL")
        assert handled.success is True
        assert browser.searches == ["burpsuite"]
        assert browser.opened_results == [1]

    async def test_open_the_first_url_alone_goes_to_the_browser(self, router, router_parts):
        controller, browser = router_parts[0], router_parts[1]
        handled = await router.try_handle("open the first URL")
        assert handled.success is True
        assert browser.opened_results == [1]
        assert controller.launched_targets == []

    async def test_the_spoken_pdf_filename_opens_the_real_file(
        self, router_parts, tmp_path
    ):
        controller = router_parts[0]
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        target = downloads / "yum_brands_ESG_sources_validated.pdf"
        target.write_text("x", encoding="utf-8")
        controller.known_folders = {"downloads": str(downloads)}

        router = _make_router(router_parts)
        handled = await router.try_handle(
            "Open yum underscore brands underscore ESG underscore sources underscore "
            "validated dot PDF in downloads"
        )
        assert handled.success is True
        assert controller.launched_targets == [str(target)]


# ---------------------------------------------------------------------------
# Refusing to guess
# ---------------------------------------------------------------------------


class TestRefusesToGuess:
    async def test_teams_opens_teams_not_steam(self, router, router_parts):
        controller = router_parts[0]
        handled = await router.try_handle("open teams")
        assert handled.success is True
        assert controller.launched_targets == ["aumid:teams"]

    async def test_an_ambiguous_app_asks_and_launches_nothing(self, router, router_parts):
        controller = router_parts[0]
        handled = await router.try_handle("open team")
        assert handled.success is False
        assert controller.launched_targets == []
        assert "Steam" in handled.message and "Microsoft Teams" in handled.message

    async def test_an_uninstalled_named_browser_is_reported_not_substituted(
        self, router_parts
    ):
        controller = router_parts[0]
        controller.apps = (AppEntry("Microsoft Edge", "aumid:edge", "apps_folder"),)
        router = _make_router(router_parts)
        handled = await router.try_handle("open youtube on firefox")
        assert handled.success is False
        assert "firefox" in handled.message.lower()
        assert controller.launched_with_args == []
        assert controller.launched_targets == []

    async def test_an_ambiguous_file_asks(self, router_parts, tmp_path):
        controller = router_parts[0]
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        for name in ("assignment 1.pdf", "assignment 2.pdf"):
            (downloads / name).write_text("x", encoding="utf-8")
        controller.known_folders = {"downloads": str(downloads)}

        router = _make_router(router_parts)
        handled = await router.try_handle("open the assignment PDF in downloads")
        assert handled.success is False
        assert controller.launched_targets == []
        assert "assignment 1.pdf" in handled.message


# ---------------------------------------------------------------------------
# Tagging, end to end
# ---------------------------------------------------------------------------


@pytest.fixture
def downloads_with_file(router_parts, tmp_path):
    controller = router_parts[0]
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    target = downloads / "Software Engineering Assignment 2.pdf"
    target.write_text("x", encoding="utf-8")
    controller.known_folders = {"downloads": str(downloads)}
    return target


class TestTagging:
    async def test_tag_a_named_file_then_open_it_by_tag(self, router_parts, downloads_with_file):
        controller = router_parts[0]
        router = _make_router(router_parts)

        tagged = await router.try_handle(
            "tag the software engineering assignment 2 as tonight's assignment"
        )
        assert tagged.success is True

        opened = await router.try_handle("open tonight's assignment")
        assert opened.success is True
        assert controller.launched_targets == [str(downloads_with_file)]

    async def test_tag_this_after_opening_a_file(self, router_parts, downloads_with_file):
        controller = router_parts[0]
        router = _make_router(router_parts)

        await router.try_handle("open the software engineering assignment 2 PDF in downloads")
        assert controller.launched_targets == [str(downloads_with_file)]

        tagged = await router.try_handle("tag this as tonight's assignment")
        assert tagged.success is True

        opened = await router.try_handle("open tonight's assignment")
        assert opened.success is True
        assert controller.launched_targets[-1] == str(downloads_with_file)

    async def test_tag_this_with_nothing_open_asks_rather_than_guessing(self, router):
        handled = await router.try_handle("tag this as tonight's assignment")
        assert handled.success is False
        assert "open it first" in handled.message

    async def test_a_tag_beats_fuzzy_search(self, router_parts, tmp_path):
        # Tags are an exact statement of intent; they must not lose to a similarity
        # score against a same-named file elsewhere.
        controller = router_parts[0]
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        decoy = downloads / "tonights assignment.pdf"
        decoy.write_text("x", encoding="utf-8")
        real = tmp_path / "real.pdf"
        real.write_text("x", encoding="utf-8")
        controller.known_folders = {"downloads": str(downloads)}

        store = router_parts[3]
        await store.set_tag("tonight's assignment", str(real))

        router = _make_router(router_parts)
        handled = await router.try_handle("open tonight's assignment")
        assert handled.success is True
        assert controller.launched_targets == [str(real)]

    async def test_a_tag_whose_file_vanished_says_so_plainly(self, router_parts, tmp_path):
        controller = router_parts[0]
        gone = tmp_path / "gone.pdf"
        gone.write_text("x", encoding="utf-8")
        store = router_parts[3]
        await store.set_tag("tonight's assignment", str(gone))
        gone.unlink()

        router = _make_router(router_parts)
        handled = await router.try_handle("open tonight's assignment")
        assert handled.success is False
        assert "gone.pdf" in handled.message
        assert "moved or deleted" in handled.message
        assert controller.launched_targets == []

    async def test_list_and_remove_tags(self, router_parts, downloads_with_file):
        router = _make_router(router_parts)
        await router.try_handle(
            "tag the software engineering assignment 2 as tonight's assignment"
        )

        listed = await router.try_handle("list my tags")
        assert "tonight's assignment" in listed.message

        removed = await router.try_handle("untag tonight's assignment")
        assert removed.success is True

        listed_again = await router.try_handle("list my tags")
        assert "haven't tagged" in listed_again.message


# ---------------------------------------------------------------------------
# Fall-through
# ---------------------------------------------------------------------------


class TestFallThrough:
    @pytest.mark.parametrize(
        "command",
        [
            "what is the weather like today",
            "scroll down",
            "open chrome and search for cats",
            "do something about my browser",
        ],
    )
    async def test_unclaimed_commands_return_none(self, router, command):
        # None is the signal that the fast path / reasoning engine should handle it —
        # the router must not swallow commands it has no handler for.
        assert await router.try_handle(command) is None

    async def test_nothing_is_launched_for_an_unclaimed_command(self, router, router_parts):
        controller = router_parts[0]
        await router.try_handle("what is the weather like today")
        assert controller.launched_targets == []
        assert controller.launched_apps == []
