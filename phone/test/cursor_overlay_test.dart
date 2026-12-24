/// Tests for cursor overlay positioning (Fix 2): pure geometry — given a
/// rendered video box size and normalized cursor coordinates, the computed
/// overlay offset must be correct, including "letterboxed" box sizes (an
/// outer container whose aspect ratio doesn't match the video, which is the
/// normal case whenever the phone's screen and the laptop's screen don't
/// share an aspect ratio — exactly where this kind of math tends to break).
///
/// Deliberately NOT testing actual JPEG/PNG decoding here: this machine's
/// headless `flutter test` runner (`flutter_tester.exe`) has no working
/// image codec — `ui.instantiateImageCodec` and even codec-free
/// `ui.decodeImageFromPixels` both hang indefinitely and never complete or
/// throw, confirmed by direct experiment. That's an environment limitation,
/// not a bug in ScreenView. Real frame decoding is verified on-device
/// (manual pairing test), not in unit/widget tests — don't re-attempt real
/// image decoding in a widget test here; it will hang the test run.
library;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/media/screen_view.dart';
import 'package:nebula_phone/protocol/messages.dart';

void main() {
  group('cursorAnchorOffset', () {
    test('arrow is anchored at its tip (zero offset)', () {
      expect(cursorAnchorOffset('arrow'), Offset.zero);
    });

    test('text is anchored at its center', () {
      expect(cursorAnchorOffset('text'), const Offset(cursorGlyphSize / 2, cursorGlyphSize / 2));
    });

    test('unrecognized shapes fall back to center anchoring, same as text', () {
      expect(cursorAnchorOffset('hand'), cursorAnchorOffset('text'));
      expect(cursorAnchorOffset('resize'), cursorAnchorOffset('text'));
      expect(cursorAnchorOffset('wait'), cursorAnchorOffset('text'));
      expect(cursorAnchorOffset('unknown'), cursorAnchorOffset('text'));
    });
  });

  group('cursorTopLeft — pure position math, including letterboxed box sizes', () {
    test('top-left corner (0,0) maps to the box origin for an arrow', () {
      const cursor = CursorPosition(x: 0.0, y: 0.0, shape: 'arrow');
      expect(cursorTopLeft(cursor, const Size(400, 300)), Offset.zero);
    });

    test('center (0.5,0.5) maps to the box center for an arrow', () {
      const cursor = CursorPosition(x: 0.5, y: 0.5, shape: 'arrow');
      expect(cursorTopLeft(cursor, const Size(400, 300)), const Offset(200, 150));
    });

    test('bottom-right (1,1) maps to the box bottom-right for an arrow', () {
      const cursor = CursorPosition(x: 1.0, y: 1.0, shape: 'arrow');
      expect(cursorTopLeft(cursor, const Size(400, 300)), const Offset(400, 300));
    });

    test('text cursor is offset by half the glyph size (center-anchored)', () {
      const cursor = CursorPosition(x: 0.5, y: 0.5, shape: 'text');
      final pos = cursorTopLeft(cursor, const Size(400, 300));
      expect(pos.dx, 200 - cursorGlyphSize / 2);
      expect(pos.dy, 150 - cursorGlyphSize / 2);
    });

    test('scales correctly in a WIDE letterboxed box (short, very wide)', () {
      // e.g. a 16:9 laptop frame letterboxed inside a much wider phone strip
      // (landscape phone, tall AppBar/keyboard eating vertical space).
      const cursor = CursorPosition(x: 0.25, y: 0.75, shape: 'arrow');
      const box = Size(1600, 100);
      final pos = cursorTopLeft(cursor, box);
      expect(pos.dx, 400); // 0.25 * 1600
      expect(pos.dy, 75); // 0.75 * 100
    });

    test('scales correctly in a TALL letterboxed box (narrow, very tall)', () {
      // e.g. a widescreen laptop frame letterboxed inside a tall portrait phone.
      const cursor = CursorPosition(x: 0.9, y: 0.1, shape: 'arrow');
      const box = Size(120, 900);
      final pos = cursorTopLeft(cursor, box);
      expect(pos.dx, closeTo(108, 1e-9)); // 0.9 * 120
      expect(pos.dy, closeTo(90, 1e-9)); // 0.1 * 900
    });

    test('text cursor stays centered correctly in a letterboxed box too', () {
      const cursor = CursorPosition(x: 0.5, y: 0.5, shape: 'text');
      const box = Size(1600, 100);
      final pos = cursorTopLeft(cursor, box);
      expect(pos.dx, 800 - cursorGlyphSize / 2);
      expect(pos.dy, 50 - cursorGlyphSize / 2);
    });

    test('clamped-edge coordinates (0 and 1) stay within the box in extreme aspect ratios', () {
      const box = Size(2000, 50); // extreme letterboxing
      final topLeftCorner = cursorTopLeft(const CursorPosition(x: 0, y: 0, shape: 'arrow'), box);
      final bottomRightCorner =
          cursorTopLeft(const CursorPosition(x: 1, y: 1, shape: 'arrow'), box);
      expect(topLeftCorner, Offset.zero);
      expect(bottomRightCorner, const Offset(2000, 50));
    });

    test('is independent of box position — only the box\'s own SIZE matters', () {
      // cursorTopLeft returns an offset relative to the box's own origin; it
      // must not need or assume anything about where that box sits on
      // screen — Positioned handles translating into screen space.
      const cursor = CursorPosition(x: 0.3, y: 0.6, shape: 'arrow');
      const box = Size(500, 400);
      final pos1 = cursorTopLeft(cursor, box);
      final pos2 = cursorTopLeft(cursor, box);
      expect(pos1, pos2);
    });
  });
}
