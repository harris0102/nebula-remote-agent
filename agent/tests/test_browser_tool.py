"""Tests for tools/browser.py's non-Playwright logic: clean shutdown (FIX 7a) and
search-result filtering.

Playwright itself isn't launched here — these cover the parts that broke without it: a
`close()` that raced process teardown and produced an unhandled traceback on every exit,
and picking "the first result" out of a page full of the search engine's own links.
"""

from __future__ import annotations

import pytest
from playwright.async_api import Error as PlaywrightError

from remote_agent.tools.browser import SEARCH_URL, BrowserTool, _organic_results


class _Boom:
    """A stand-in browser/playwright handle whose close raises what the real driver
    raises when the process it talks to has already exited."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.called = False

    async def close(self):
        self.called = True
        raise self._exc

    async def stop(self):
        self.called = True
        raise self._exc


class TestCloseNeverRaises:
    async def test_the_observed_shutdown_race_is_swallowed(self):
        # The exact real-device traceback: "Browser.close: Connection closed while
        # reading from the driver" at process exit.
        tool = BrowserTool()
        tool._browser = _Boom(
            PlaywrightError("Browser.close: Connection closed while reading from the driver")
        )
        tool._page = object()
        await tool.close()  # must not raise
        assert tool._browser is None
        assert tool._page is None

    async def test_a_playwright_stop_failure_is_also_swallowed(self):
        tool = BrowserTool()
        tool._playwright = _Boom(RuntimeError("Event loop is closed"))
        await tool.close()
        assert tool._playwright is None

    async def test_an_unexpected_error_still_does_not_escape_teardown(self):
        tool = BrowserTool()
        tool._browser = _Boom(ValueError("something else entirely"))
        await tool.close()
        assert tool._browser is None

    async def test_close_on_a_never_started_tool_is_a_no_op(self):
        await BrowserTool().close()

    async def test_close_is_idempotent(self):
        tool = BrowserTool()
        tool._browser = _Boom(PlaywrightError("gone"))
        await tool.close()
        await tool.close()

    async def test_the_tool_stays_reusable_after_a_failed_close(self):
        # A half-closed BrowserTool that refuses to start again would turn one shutdown
        # race into a dead browser for the rest of the session.
        tool = BrowserTool()
        tool._browser = _Boom(PlaywrightError("gone"))
        tool._playwright = _Boom(PlaywrightError("gone"))
        await tool.close()
        assert tool._browser is None and tool._playwright is None and tool._page is None


class TestSearchEngineChoice:
    def test_search_does_not_use_google(self):
        # Not a preference — a requirement. Live testing got Google's "unusual traffic"
        # interstitial instead of results (an automated browser on a shared IP is
        # exactly what that check exists to stop), so the search "succeeded" with
        # nothing to open. See tools/browser.py's SEARCH_URL note.
        assert "google.com/search" not in SEARCH_URL
        assert "duckduckgo.com" in SEARCH_URL

    def test_search_url_has_a_query_placeholder(self):
        assert "{query}" in SEARCH_URL


class TestOrganicResults:
    def test_search_engine_chrome_is_filtered_out(self):
        # "the first result" means the first place the search would send you — not the
        # engine's own settings page, which is genuinely the first <a href>.
        hrefs = [
            "https://duckduckgo.com/settings",
            "https://duckduckgo.com/privacy",
            "https://portswigger.net/burp",
            "https://en.wikipedia.org/wiki/Burp_Suite",
        ]
        assert _organic_results(hrefs)[0] == "https://portswigger.net/burp"

    def test_google_chrome_links_are_filtered_too(self):
        # The filter covers the other engines as well, so switching SEARCH_URL back
        # doesn't quietly reintroduce "opens the settings page".
        hrefs = ["https://www.google.com/preferences", "https://portswigger.net/burp"]
        assert _organic_results(hrefs) == ["https://portswigger.net/burp"]

    def test_duplicate_destinations_collapse(self):
        hrefs = [
            "https://portswigger.net/burp",
            "https://portswigger.net/burp/",
            "https://portswigger.net/burp#pricing",
            "https://example.com",
        ]
        assert _organic_results(hrefs) == [
            "https://portswigger.net/burp",
            "https://example.com",
        ]

    def test_page_order_is_preserved(self):
        hrefs = ["https://b.com", "https://a.com", "https://c.com"]
        assert _organic_results(hrefs) == hrefs

    @pytest.mark.parametrize(
        "href", ["", "#", "javascript:void(0)", "/relative/path", "mailto:x@y.com"]
    )
    def test_non_http_hrefs_are_ignored(self, href):
        assert _organic_results([href]) == []

    def test_no_results_yields_an_empty_list(self):
        assert _organic_results([]) == []
