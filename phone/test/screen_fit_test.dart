/// Tests for how the laptop's screen is fitted into the phone's viewport.
///
/// The maths here is what "there is clearly unused room" turns into once you accept that
/// a 16:10 desktop and a 20:9 phone cannot both be filled and undistorted. `contain`
/// keeps everything and shows bars; `cover` fills and crops. These pin both, and pin the
/// cursor overlay following the frame under either — which is the part that would break
/// silently and look like a tracking bug rather than a layout one.
library;

import 'dart:ui';

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/ui/screen_fit.dart';

const laptop = 1920 / 1200; // 1.6 — the machine this was built against
const phoneLandscape = Size(2400, 1080); // ~2.22
const phonePortrait = Size(1080, 2400);

void main() {
  group('contain — the whole desktop, letterboxed', () {
    test('a wider viewport gets vertical bars at the sides', () {
      final rect = imageRect(phoneLandscape, laptop, ScreenFit.contain);
      expect(rect.height, phoneLandscape.height, reason: 'height should be filled');
      expect(rect.width, lessThan(phoneLandscape.width));
      expect(rect.width / rect.height, closeTo(laptop, 0.001));
      // Centred.
      expect(rect.left, closeTo((phoneLandscape.width - rect.width) / 2, 0.001));
    });

    test('a taller viewport gets bars above and below', () {
      final rect = imageRect(phonePortrait, laptop, ScreenFit.contain);
      expect(rect.width, phonePortrait.width);
      expect(rect.height, lessThan(phonePortrait.height));
      expect(rect.width / rect.height, closeTo(laptop, 0.001));
    });

    test('nothing is ever cropped', () {
      for (final viewport in [phoneLandscape, phonePortrait, const Size(800, 800)]) {
        final rect = imageRect(viewport, laptop, ScreenFit.contain);
        expect(rect.left, greaterThanOrEqualTo(-0.001));
        expect(rect.top, greaterThanOrEqualTo(-0.001));
        expect(rect.right, lessThanOrEqualTo(viewport.width + 0.001));
        expect(rect.bottom, lessThanOrEqualTo(viewport.height + 0.001));
      }
    });
  });

  group('cover — fills the viewport, crops the edges', () {
    test('a wider viewport crops top and bottom', () {
      final rect = imageRect(phoneLandscape, laptop, ScreenFit.cover);
      expect(rect.width, phoneLandscape.width, reason: 'width should be filled');
      expect(rect.height, greaterThan(phoneLandscape.height));
      expect(rect.width / rect.height, closeTo(laptop, 0.001));
    });

    test('a taller viewport crops the sides', () {
      final rect = imageRect(phonePortrait, laptop, ScreenFit.cover);
      expect(rect.height, phonePortrait.height);
      expect(rect.width, greaterThan(phonePortrait.width));
    });

    test('the viewport is always fully covered', () {
      for (final viewport in [phoneLandscape, phonePortrait, const Size(800, 800)]) {
        final rect = imageRect(viewport, laptop, ScreenFit.cover);
        expect(rect.left, lessThanOrEqualTo(0.001));
        expect(rect.top, lessThanOrEqualTo(0.001));
        expect(rect.right, greaterThanOrEqualTo(viewport.width - 0.001));
        expect(rect.bottom, greaterThanOrEqualTo(viewport.height - 0.001));
      }
    });

    test('a matching aspect ratio needs no crop at all', () {
      final rect = imageRect(const Size(1600, 1000), laptop, ScreenFit.cover);
      expect(rect.width, closeTo(1600, 0.001));
      expect(rect.height, closeTo(1000, 0.001));
    });
  });

  group('degenerate inputs return something drawable rather than NaN', () {
    test('zero viewport', () {
      expect(imageRect(Size.zero, laptop, ScreenFit.contain), Offset.zero & Size.zero);
    });

    test('zero aspect ratio', () {
      final rect = imageRect(phoneLandscape, 0, ScreenFit.contain);
      expect(rect.width.isFinite, isTrue);
      expect(rect.height.isFinite, isTrue);
    });
  });

  group('the cursor follows the frame, not the viewport', () {
    test('contain: the centre of the desktop is the centre of the painted frame', () {
      final rect = imageRect(phoneLandscape, laptop, ScreenFit.contain);
      final at = cursorOffsetIn(rect, 0.5, 0.5);
      expect(at.dx, closeTo(phoneLandscape.width / 2, 0.001));
      expect(at.dy, closeTo(phoneLandscape.height / 2, 0.001));
    });

    test('contain: the desktop origin is inside the letterbox, not at 0,0', () {
      final rect = imageRect(phoneLandscape, laptop, ScreenFit.contain);
      final at = cursorOffsetIn(rect, 0, 0);
      expect(at.dx, greaterThan(0),
          reason: 'the frame starts after the left bar — a cursor at the desktop origin '
              'must not be drawn in the bar');
      expect(at.dy, closeTo(0, 0.001));
    });

    test('cover: a cursor near the top of the desktop is off-screen, correctly', () {
      // With the top cropped, the desktop's own top edge is above the viewport. The
      // overlay must report that honestly rather than clamping the cursor into view and
      // pointing at the wrong pixel.
      final rect = imageRect(phoneLandscape, laptop, ScreenFit.cover);
      final at = cursorOffsetIn(rect, 0.5, 0.0);
      expect(at.dy, lessThan(0));
    });

    test('cover: the centre is still the centre', () {
      final rect = imageRect(phoneLandscape, laptop, ScreenFit.cover);
      final at = cursorOffsetIn(rect, 0.5, 0.5);
      expect(at.dx, closeTo(phoneLandscape.width / 2, 0.001));
      expect(at.dy, closeTo(phoneLandscape.height / 2, 0.001));
    });
  });

  group('the toggle', () {
    test('flips and flips back', () {
      expect(ScreenFit.contain.toggled, ScreenFit.cover);
      expect(ScreenFit.cover.toggled, ScreenFit.contain);
    });

    test('each mode says what it does', () {
      for (final fit in ScreenFit.values) {
        expect(fit.label, isNotEmpty);
        expect(fit.description, isNotEmpty);
      }
    });
  });
}
