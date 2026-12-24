"""Generates Nebula's launcher icon and the splash background.

Run from `phone/`:  python tool/make_icons.py

The mark is drawn rather than shipped as a binary blob so it can be regenerated at any
size and reviewed as code: a violet nebula disc with a dark core and one bright star,
matching `lib/ui/theme.dart`'s palette and the desktop tray icon. Pillow only (already a
dependency of the agent's toolchain); nothing is added to the app's own dependencies.
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "android" / "app" / "src" / "main" / "res"

# Matches lib/ui/theme.dart / the desktop theme.
VOID = (5, 6, 15, 255)
ACCENT = (124, 92, 255, 255)
CYAN = (79, 214, 224, 255)
MAGENTA = (255, 92, 138, 255)
STAR = (223, 228, 255, 255)

#: Android's launcher densities and their pixel sizes.
DENSITIES = {
    "mipmap-mdpi": 48,
    "mipmap-hdpi": 72,
    "mipmap-xhdpi": 96,
    "mipmap-xxhdpi": 144,
    "mipmap-xxxhdpi": 192,
}

#: Drawn large and downsampled — the cheapest way to get clean edges without antialiasing
#: every primitive by hand.
SUPERSAMPLE = 8


def draw_mark(size: int) -> Image.Image:
    canvas = size * SUPERSAMPLE
    image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    # The dark disc the whole mark sits on.
    draw.ellipse((0, 0, canvas, canvas), fill=VOID)

    # Nebula clouds: small, tight, and NOT very opaque. The first attempt blurred wide
    # blobs at high alpha and the result was a pale eye — the glow swamped the dark disc
    # the mark is supposed to sit on. Emission nebulae read as colour against black, so
    # the black has to win by area.
    clouds = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    cloud_draw = ImageDraw.Draw(clouds)
    for cx, cy, radius, color, alpha in (
        (0.36, 0.40, 0.20, ACCENT, 165),
        (0.60, 0.60, 0.17, MAGENTA, 120),
        (0.58, 0.36, 0.14, CYAN, 105),
    ):
        box = (
            (cx - radius) * canvas, (cy - radius) * canvas,
            (cx + radius) * canvas, (cy + radius) * canvas,
        )
        cloud_draw.ellipse(box, fill=color[:3] + (alpha,))
    clouds = clouds.filter(ImageFilter.GaussianBlur(canvas * 0.045))

    # Composited through a mask slightly SMALLER than the disc, so the glow fades out
    # before the rim instead of bleeding over the edge and softening the silhouette.
    mask = Image.new("L", (canvas, canvas), 0)
    inset = canvas * 0.06
    ImageDraw.Draw(mask).ellipse(
        (inset, inset, canvas - inset, canvas - inset), fill=255
    )
    mask = mask.filter(ImageFilter.GaussianBlur(canvas * 0.03))
    image = Image.alpha_composite(image, Image.composite(
        clouds, Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0)), mask
    ))

    draw = ImageDraw.Draw(image)

    # A thin violet rim, so the mark still has a silhouette on a light launcher wallpaper
    # — a dark disc on a white background otherwise reads as a hole.
    rim = canvas * 0.018
    draw.ellipse(
        (rim / 2, rim / 2, canvas - rim / 2, canvas - rim / 2),
        outline=ACCENT[:3] + (190,), width=int(rim),
    )

    # The core: a dark eye that makes the disc read as a nebula rather than a blob.
    core = 0.115
    draw.ellipse(
        ((0.45 - core) * canvas, (0.47 - core) * canvas,
         (0.45 + core) * canvas, (0.47 + core) * canvas),
        fill=VOID,
    )

    # One bright star, off-centre, with a soft cross-flare.
    star_x, star_y = 0.72 * canvas, 0.28 * canvas
    star_r = canvas * 0.045
    draw.ellipse(
        (star_x - star_r, star_y - star_r, star_x + star_r, star_y + star_r), fill=STAR
    )
    flare = canvas * 0.13
    for dx, dy in ((1, 0), (0, 1)):
        draw.line(
            (star_x - dx * flare, star_y - dy * flare,
             star_x + dx * flare, star_y + dy * flare),
            fill=STAR[:3] + (150,), width=int(canvas * 0.012),
        )

    return image.resize((size, size), Image.LANCZOS)


def main() -> int:
    for folder, size in DENSITIES.items():
        target = RES / folder
        target.mkdir(parents=True, exist_ok=True)
        icon = draw_mark(size)
        icon.save(target / "ic_launcher.png")
        print(f"wrote {target / 'ic_launcher.png'} ({size}x{size})")

    # A 512px mark for the store listing / README.
    draw_mark(512).save(ROOT / "nebula_icon.png")
    print(f"wrote {ROOT / 'nebula_icon.png'} (512x512)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
