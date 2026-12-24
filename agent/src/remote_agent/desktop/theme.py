"""Nebula's visual identity, on the desktop side.

The same palette the phone uses, so the two halves of one product look like one product.
Deep space rather than "dark mode grey": the background is nearly black with a blue-violet
cast, the accents are the colours of an emission nebula, and text sits at three
deliberate weights so a dense panel still has a reading order.

Kept as plain data with no Tk import, so it can be used by the starfield painter, the
widgets, and a test that checks contrast, without any of them depending on each other.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The product name, in one place. Used in the window title, the tray tooltip, the
#: installer, and the pairing QR's caption.
APP_NAME = "Nebula"
TAGLINE = "voice control for this computer"


@dataclass(frozen=True)
class Palette:
    # Backgrounds, darkest first. `void` is what the starfield paints onto.
    void: str = "#05060f"
    deep: str = "#0a0d1c"
    panel: str = "#111527"
    raised: str = "#1a1f36"
    border: str = "#252b47"

    # Text, in the three weights a dense panel needs.
    text: str = "#e8eaf6"
    muted: str = "#9aa0c0"
    faint: str = "#5d6485"

    # Accents — an emission nebula's own colours.
    accent: str = "#7c5cff"  # violet: primary actions, the "live" state
    accent_dim: str = "#4a3a99"
    cyan: str = "#4fd6e0"  # secondary: links, highlights
    magenta: str = "#ff5c8a"  # warnings that are not errors
    good: str = "#4ade80"
    warn: str = "#fbbf24"
    bad: str = "#f87171"

    # The starfield's own layers, far to near. Nearer stars are brighter and move more.
    star_far: str = "#3a4270"
    star_mid: str = "#7a86c8"
    star_near: str = "#dfe4ff"
    nebula_a: str = "#3a1d6e"
    nebula_b: str = "#0e3b5c"
    nebula_c: str = "#5c1d47"


PALETTE = Palette()

#: Font stack. Segoe UI is present on every supported Windows; the fallbacks matter only
#: if this is ever run elsewhere.
FONT_FAMILY = "Segoe UI"
MONO_FAMILY = "Cascadia Mono"

FONT_TITLE = (FONT_FAMILY, 20, "bold")
FONT_HEADING = (FONT_FAMILY, 12, "bold")
FONT_BODY = (FONT_FAMILY, 10)
FONT_SMALL = (FONT_FAMILY, 9)
FONT_MONO = (MONO_FAMILY, 9)


#: Agent states, and the colour each one gets. One mapping, so the status dot, the tray
#: icon and the log all agree about what "live" looks like.
STATE_COLORS: dict[str, str] = {
    "starting": PALETTE.warn,
    "waiting": PALETTE.cyan,
    "paired": PALETTE.good,
    "live": PALETTE.good,
    "idle": PALETTE.muted,
    "listening": PALETTE.accent,
    "thinking": PALETTE.accent,
    "running_tool": PALETTE.cyan,
    "stopped": PALETTE.bad,
    "error": PALETTE.bad,
}


def state_color(state: str) -> str:
    return STATE_COLORS.get(state, PALETTE.muted)
