"""browser_open / browser_navigate / browser_search / browser_click / browser_read_text
— Playwright (async API), per docs/COMPONENTS.md's pinned `playwright>=1.47`.

One `BrowserTool` instance is shared for the life of the agent process and lazily starts
Chromium on first use (so agent startup never pays Playwright's launch cost until voice
control actually opens a browser). Runs headed (`headless=False`) deliberately — this is
a screen-shared remote-control session (docs/ARCHITECTURE.md: the user watches the live
screen stream), so the whole point is that the user SEES the browser open and navigate,
not that it runs invisibly in the background.

Async end-to-end (agent/CLAUDE.md: never block the event loop) — Playwright's async API
runs on the same asyncio loop as everything else, no executor needed.

Shutdown is best-effort by design (`close()`). Real-device testing ended every run with
`Browser.close: Connection closed while reading from the driver` as an unhandled
traceback: at process exit the Playwright driver subprocess can already be gone — killed
by the same Ctrl-C or shutdown that is unwinding the agent — so the close RPC has nothing
left to talk to. That is a *normal* teardown race, not a fault: there is no browser left
to leak because the thing that owned it has already exited. Reporting it as a traceback
made a clean exit look like a crash, so it is caught, logged at debug, and the local
state is dropped either way — `close()` must always leave the tool reusable, since a
half-closed BrowserTool that refuses to start again would turn one shutdown race into a
dead browser tool for the rest of the session.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote_plus, urlparse

from playwright.async_api import Browser, Page, Playwright, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from .base import ToolResult

log = logging.getLogger(__name__)

_MAX_READ_CHARS = 4000
_CLICK_TIMEOUT_MS = 5000
_RESULT_TIMEOUT_MS = 10000
# Search results render after the initial document; a short settle beats a brittle
# engine-specific selector wait, and it is only paid on "open the Nth result".
_RESULTS_SETTLE_S = 1.5

# Search engine used by `browser_search` and by "open the first result".
#
# **DuckDuckGo, not Google** — and this is a functional requirement, not a preference.
# Live testing here got Google's "Our systems have detected unusual traffic from your
# computer network" interstitial instead of results: an automated browser, on a VPN or
# shared IP, is exactly what that check exists to stop. The page loads, the search
# "succeeds", and there are no results to open. DuckDuckGo serves ordinary result pages
# to the same browser, with real outbound links in the markup. Bing was also tried and
# is unusable for this: every result link is routed through a bing.com redirector, so
# "the first result" cannot be resolved to a destination without following one.
SEARCH_URL = "https://duckduckgo.com/?q={query}"

# Hosts that belong to the search page itself rather than to a result. A results page is
# mostly links to its own operator (settings, feedback, related searches, the privacy
# policy), so treating the literal first `<a href>` as "the first result" would reliably
# open the search engine's own settings page instead of what the user searched for.
_SEARCH_CHROME_HOSTS = (
    "duckduckgo.com", "duck.com", "spreadprivacy.com",
    "google.", "googleusercontent.com", "gstatic.com", "youtube.com/redirect",
    "accounts.google", "support.google", "policies.google", "maps.google",
    "bing.com", "microsoft.com/en-us/bing",
)


def _normalize_url(url: str) -> str:
    if "://" not in url:
        return f"https://{url}"
    return url


# How long to let Playwright's driver subprocess finish exiting after `stop()`. Short
# enough not to be felt at shutdown, long enough to stop the loop closing underneath it.
_DRIVER_EXIT_GRACE_S = 0.25


class BrowserTool:
    def __init__(self, headless: bool = False) -> None:
        self._headless = headless
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._page: Page | None = None

    async def _ensure_page(self) -> Page:
        if self._page is None:
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=self._headless)
            self._page = await self._browser.new_page()
        return self._page

    async def close(self) -> None:
        """Tears down the browser. Never raises — see the module docstring on why a
        failed close at shutdown is a race rather than a fault. Local state is cleared
        whatever happens, so the tool stays reusable."""
        for label, closer in (
            ("browser", self._browser.close if self._browser is not None else None),
            ("playwright", self._playwright.stop if self._playwright is not None else None),
        ):
            if closer is None:
                continue
            try:
                await closer()
            except (PlaywrightError, PlaywrightTimeoutError, RuntimeError, OSError) as e:
                # "Connection closed while reading from the driver" lands here: the
                # driver process is already gone, which means there is nothing left to
                # close and nothing leaked.
                log.debug("browser %s close raced with shutdown: %s", label, e)
            except Exception:
                log.debug("unexpected error closing browser %s", label, exc_info=True)
        self._browser = None
        self._playwright = None
        self._page = None

        # Give Playwright's driver subprocess a moment to actually exit before the caller
        # tears the event loop down. Without it, `asyncio.run` closes the loop while the
        # driver's transport is still finishing, and Python prints an unhandled
        # "Event loop is closed" from `BaseSubprocessTransport.__del__` during interpreter
        # shutdown — after the agent has said goodbye, with a traceback, and nothing
        # wrong. Two scheduling turns plus a short sleep is enough for the transport's
        # close callbacks to run.
        await asyncio.sleep(0)
        await asyncio.sleep(_DRIVER_EXIT_GRACE_S)

    # ---- tools (dispatched from engine/loop.py by name) ----

    async def open(self, args: dict) -> ToolResult:
        url = _normalize_url(args["url"])
        page = await self._ensure_page()
        try:
            await page.goto(url)
        except (PlaywrightError, PlaywrightTimeoutError) as e:
            return ToolResult(success=False, message=f"Couldn't open {url}: {e}")
        return ToolResult(success=True, message=f"Opened {url}.")

    async def navigate(self, args: dict) -> ToolResult:
        return await self.open(args)

    async def search(self, args: dict) -> ToolResult:
        query = args["query"]
        page = await self._ensure_page()
        try:
            await page.goto(SEARCH_URL.format(query=quote_plus(query)))
        except (PlaywrightError, PlaywrightTimeoutError) as e:
            return ToolResult(success=False, message=f"Couldn't search for {query}: {e}")
        return ToolResult(success=True, message=f"Searched for {query}.")

    async def click(self, args: dict) -> ToolResult:
        description = args["description"]
        page = await self._ensure_page()
        try:
            await page.get_by_text(description, exact=False).first.click(
                timeout=_CLICK_TIMEOUT_MS
            )
        except (PlaywrightError, PlaywrightTimeoutError) as e:
            return ToolResult(success=False, message=f"Couldn't click '{description}': {e}")
        return ToolResult(success=True, message=f"Clicked '{description}'.")

    async def open_result(self, args: dict) -> ToolResult:
        """Opens the Nth organic result on the current search page.

        This is what "open the first URL" actually means, and it had nowhere to go
        before — the phrase reached the app launcher as a literal app name. Doing it by
        navigating to the resolved href rather than clicking the link avoids the whole
        class of overlay/consent/interstitial problems that make clicking a search result
        flaky, and it means the agent can report the URL it opened.

        `index` is 1-based, matching how it is spoken; -1 means "the last one".
        """
        index = int(args.get("index", 1))
        page = await self._ensure_page()
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=_RESULT_TIMEOUT_MS)
            await asyncio.sleep(_RESULTS_SETTLE_S)  # results arrive after the document
            hrefs = await page.eval_on_selector_all(
                "a[href]", "els => els.map(e => e.href)"
            )
        except (PlaywrightError, PlaywrightTimeoutError) as e:
            return ToolResult(success=False, message=f"Couldn't read the results: {e}")

        results = _organic_results(hrefs)
        if not results:
            return ToolResult(
                success=False,
                message="I couldn't find any results on this page to open.",
            )
        if index == -1:
            chosen = results[-1]
        elif 1 <= index <= len(results):
            chosen = results[index - 1]
        else:
            return ToolResult(
                success=False,
                message=f"There are only {len(results)} results — I can't open number {index}.",
            )

        try:
            await page.goto(chosen)
        except (PlaywrightError, PlaywrightTimeoutError) as e:
            return ToolResult(success=False, message=f"Couldn't open {chosen}: {e}")
        host = urlparse(chosen).netloc or chosen
        return ToolResult(success=True, message=f"Opened {host}.", data={"url": chosen})

    async def read_text(self, args: dict) -> ToolResult:
        page = await self._ensure_page()
        try:
            text = await page.inner_text("body")
        except (PlaywrightError, PlaywrightTimeoutError) as e:
            return ToolResult(success=False, message=f"Couldn't read the page: {e}")
        text = text.strip()[:_MAX_READ_CHARS]
        return ToolResult(success=True, message="Read the page.", data={"text": text})


def _organic_results(hrefs: list[str]) -> list[str]:
    """Filters a page's raw hrefs down to distinct external results, in page order.

    Deliberately conservative about what counts: search pages are mostly links to
    themselves (navigation, account menus, "tools", related searches), and treating the
    literal first `<a href>` as "the first result" would reliably open Google's own
    settings page instead of what the user searched for.
    """
    seen: set[str] = set()
    results: list[str] = []
    for href in hrefs:
        if not href or not href.startswith(("http://", "https://")):
            continue
        host = urlparse(href).netloc.lower()
        if not host or any(chrome in href.lower() for chrome in _SEARCH_CHROME_HOSTS):
            continue
        # Collapse repeats of the same destination (title link + sitelinks + image).
        key = href.split("#", 1)[0].rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        results.append(href)
    return results
