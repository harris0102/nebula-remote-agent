/// How the laptop's screen is fitted into the phone's viewport.
///
/// This exists because "make the video fill the space" is not a bug fix, it is a choice
/// with a cost, and the previous layout quietly made it one way. The laptop is 16:10; a
/// phone in landscape is roughly 20:9. Those cannot both be filled and undistorted:
///
///   * **contain** — the whole desktop, letterboxed. Nothing is hidden, and on a wide
///     phone that means visible bars at the sides. This is the honest default: a remote
///     screen you cannot see all of is worse than one with margins.
///   * **cover** — fills the viewport by cropping the edges of the desktop. No wasted
///     space, but the taskbar or a window edge may be off-screen.
///
/// Offering both, with a visible toggle, is the actual answer to "there is clearly unused
/// room": the room is the shape mismatch, and only the user knows which trade they want
/// right now.
///
/// Cropping is safe for input, and that is worth stating: the phone drives the pointer
/// with RELATIVE deltas (`input.mouse_move_rel`), scaled by the viewport, so a cropped
/// view moves the cursor exactly as far per swipe as an uncropped one. Only absolute
/// coordinates would break, and none are sent. The cursor OVERLAY does have to follow the
/// crop, which is what [imageRect] is for.
library;

import 'dart:ui';

enum ScreenFit {
  contain,
  cover;

  ScreenFit get toggled => this == ScreenFit.contain ? ScreenFit.cover : ScreenFit.contain;

  String get label => this == ScreenFit.contain ? 'Fit' : 'Fill';

  String get description => this == ScreenFit.contain
      ? 'Whole screen, with bars at the sides'
      : 'Fills the display, edges cropped';
}

/// Where the laptop's screen is actually painted inside a [viewport] of this shape.
///
/// Returns a rect that may extend OUTSIDE the viewport when the fit is [ScreenFit.cover]
/// — that is what cropping means, and the caller clips. Pure, so the cursor overlay's
/// mapping is testable at arbitrary sizes without decoding an image.
Rect imageRect(Size viewport, double imageAspect, ScreenFit fit) {
  if (viewport.width <= 0 || viewport.height <= 0 || imageAspect <= 0) {
    return Offset.zero & viewport;
  }
  final viewportAspect = viewport.width / viewport.height;
  final matchWidth =
      fit == ScreenFit.contain ? imageAspect > viewportAspect : imageAspect < viewportAspect;

  final double width;
  final double height;
  if (matchWidth) {
    width = viewport.width;
    height = width / imageAspect;
  } else {
    height = viewport.height;
    width = height * imageAspect;
  }
  return Rect.fromLTWH(
    (viewport.width - width) / 2,
    (viewport.height - height) / 2,
    width,
    height,
  );
}

/// Where to draw the cursor glyph, given its normalized position on the laptop's screen.
///
/// Maps through [imageRect] rather than the viewport, so the overlay stays glued to the
/// pixel it points at whether the view is letterboxed or cropped.
Offset cursorOffsetIn(Rect image, double normalizedX, double normalizedY) =>
    Offset(image.left + normalizedX * image.width, image.top + normalizedY * image.height);
