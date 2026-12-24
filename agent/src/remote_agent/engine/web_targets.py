"""Known web destinations and browsers — the table that stops "open youtube" from being
treated as an application.

"Open YouTube" and "open Notepad" are the same six words to a pattern matcher, and the
old pipeline routed both to the app launcher. Notepad is an app; YouTube is a website
nobody has installed, so `ShellExecuteEx("youtube")` failed and Windows had nothing to
show for it. The distinction is not something to reason about per-command — a site is a
site — so it lives here as a lookup, checked before app resolution ever runs.

Deliberately a small curated list rather than "anything that isn't an installed app":
falling back to "treat unknown words as websites" would send genuine typos and
mistranscriptions to a browser instead of admitting it didn't understand, which is the
same class of confident-wrong-action this whole change set exists to remove. Anything
not listed here that isn't an app reaches the LLM, which can decide properly.

Browsers are listed separately because "open X **on** Y" needs both halves resolved
independently — Y names a browser, X names a destination — and because "on chrome" must
mean "in the Chrome browser", never "a site called chrome".
"""

from __future__ import annotations

# Spoken name -> URL. Aliases are the forms people actually say, including the ones
# Whisper produces ("you tube", "g mail").
WEB_TARGETS: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "you tube": "https://www.youtube.com",
    "yt": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "g mail": "https://mail.google.com",
    "google mail": "https://mail.google.com",
    "email": "https://mail.google.com",
    "my email": "https://mail.google.com",
    "google": "https://www.google.com",
    "google maps": "https://maps.google.com",
    "maps": "https://maps.google.com",
    "google drive": "https://drive.google.com",
    "drive": "https://drive.google.com",
    "google docs": "https://docs.google.com",
    "docs": "https://docs.google.com",
    "google calendar": "https://calendar.google.com",
    "calendar": "https://calendar.google.com",
    "github": "https://github.com",
    "git hub": "https://github.com",
    "stack overflow": "https://stackoverflow.com",
    "stackoverflow": "https://stackoverflow.com",
    "reddit": "https://www.reddit.com",
    "twitter": "https://twitter.com",
    "x": "https://twitter.com",
    "facebook": "https://www.facebook.com",
    "instagram": "https://www.instagram.com",
    "linkedin": "https://www.linkedin.com",
    "wikipedia": "https://www.wikipedia.org",
    "amazon": "https://www.amazon.com",
    "netflix": "https://www.netflix.com",
    "spotify web": "https://open.spotify.com",
    "chatgpt": "https://chat.openai.com",
    "chat gpt": "https://chat.openai.com",
    "claude": "https://claude.ai",
    "whatsapp web": "https://web.whatsapp.com",
    "outlook": "https://outlook.office.com",
    "teams web": "https://teams.microsoft.com",
    "twitch": "https://www.twitch.tv",
    "hacker news": "https://news.ycombinator.com",
    "bbc": "https://www.bbc.co.uk",
    "bbc news": "https://www.bbc.co.uk/news",
    "news": "https://news.google.com",
    "weather": "https://weather.com",
}

# Spoken browser name -> the app name to resolve through the normal app catalog. The
# VALUE is an app name, not an executable: resolving it goes through the same catalog
# and confidence rule as any other app (engine/app_resolver.py), so a browser that isn't
# installed fails honestly instead of being launched blind.
BROWSERS: dict[str, str] = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "microsoft edge": "Microsoft Edge",
    "msedge": "Microsoft Edge",
    "firefox": "Firefox",
    "mozilla firefox": "Firefox",
    "brave": "Brave",
    "opera": "Opera",
    "safari": "Safari",
    "default browser": "",  # "" = whatever the OS has registered for http(s)
    "the default browser": "",
    "my browser": "",
    "browser": "",
}


# TLDs a spoken domain is allowed to end in. A shape test alone ("<word>.<2-12 letters>")
# is not enough: "report-final.docx" and "notes.txt" have exactly that shape, and reading
# a filename as a website would open a browser instead of a document. Checking against
# real TLDs is what keeps the two apart, and an unlisted TLD degrades to "not a website",
# which the file and app layers then get a proper look at.
_KNOWN_TLDS = frozenset({
    "com", "org", "net", "edu", "gov", "mil", "int", "io", "ai", "dev", "app", "co",
    "me", "tv", "xyz", "info", "biz", "online", "site", "tech", "cloud", "shop",
    "uk", "us", "ca", "de", "fr", "es", "it", "nl", "se", "no", "fi", "dk", "pl",
    "ru", "jp", "cn", "in", "au", "nz", "br", "mx", "ch", "at", "be", "ie", "pt",
    "gr", "cz", "za", "kr", "sg", "hk", "ae", "il", "tr", "ua",
})


def lookup_web_target(name: str) -> str | None:
    """The URL for a spoken destination, or None if it isn't a known site.

    Also accepts anything that reads as a real domain ("bbc.co.uk", "example.com",
    "example dot com") — a user who says a domain out loud means the website, and there
    is no ambiguity to protect against there, PROVIDED it really is a domain: see
    `_KNOWN_TLDS` for why the check isn't purely structural.
    """
    key = " ".join(name.strip().lower().split()).strip(".,!?")
    if not key:
        return None
    if key in WEB_TARGETS:
        return WEB_TARGETS[key]

    compact = key.replace(" dot ", ".").replace(" ", "")
    if "." in compact and not compact.startswith("."):
        label, _, tld = compact.rpartition(".")
        # A path/query after the TLD is fine ("example.com/foo") — take the TLD itself.
        tld = tld.split("/", 1)[0].split("?", 1)[0]
        if label and tld in _KNOWN_TLDS:
            return f"https://{compact}"
    return None


def lookup_browser(name: str) -> str | None:
    """The app name for a spoken browser, "" for "the default browser", or None if this
    isn't a browser at all. Note the deliberate distinction between `""` (a known
    request for the default) and `None` (not a browser) — callers must not conflate
    them with a falsy check."""
    key = " ".join(name.strip().lower().split()).strip(".,!?")
    if not key:
        return None
    key = key.removesuffix(".exe")
    return BROWSERS.get(key)
