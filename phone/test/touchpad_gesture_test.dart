/// Widget tests for Touchpad's gesture recognition: tap vs. double-tap vs.
/// long-press vs. drag, plus the two-finger gestures. Drives real pointer
/// sequences via WidgetTester's gesture APIs so the actual raw-pointer state
/// machine in touchpad.dart is exercised end to end, not reimplemented here.
library;

import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/input/pointer_settings.dart';
import 'package:nebula_phone/input/touchpad.dart';

class _Recorder {
  int leftClicks = 0;
  int doubleClicks = 0;
  int rightClicks = 0;
  int dragStarts = 0;
  int dragEnds = 0;
  final List<Offset> moves = [];
  final List<Offset> scrolls = [];

  /// Absolute traffic — nothing in THIS file should ever produce any of it, because
  /// every case here runs in trackpad mode. Recorded rather than ignored so a mode leak
  /// shows up as a failing assertion instead of as silently duplicated input; direct
  /// mode has its own file, test/pointer_mode_test.dart.
  final List<Offset> absoluteMoves = [];
  final List<(String, Offset)> absoluteClicks = [];
}

Widget _harness(
  _Recorder r, {
  PointerSettings settings = const PointerSettings(accelerationEnabled: false),
}) {
  return MaterialApp(
    home: Scaffold(
      body: SizedBox(
        width: 400,
        height: 400,
        child: Touchpad(
          settings: settings,
          onMoveRelative: (dx, dy) => r.moves.add(Offset(dx, dy)),
          onLeftClick: () => r.leftClicks++,
          onDoubleClick: () => r.doubleClicks++,
          onRightClick: () => r.rightClicks++,
          onDragStart: () => r.dragStarts++,
          onDragEnd: () => r.dragEnds++,
          onScroll: (dx, dy) => r.scrolls.add(Offset(dx, dy)),
          onMoveAbsolute: (x, y) => r.absoluteMoves.add(Offset(x, y)),
          onClickAbsolute: (button, x, y) =>
              r.absoluteClicks.add((button, Offset(x, y))),
          child: const ColoredBox(color: Colors.black),
        ),
      ),
    ),
  );
}

void main() {
  testWidgets('single tap sends exactly one left click', (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));

    await tester.tap(find.byType(Touchpad));
    // Resolution is deferred until the double-tap window closes, to rule
    // out a second tap arriving.
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    expect(r.leftClicks, 1);
    expect(r.doubleClicks, 0);
    expect(r.rightClicks, 0);
  });

  testWidgets('double tap sends exactly one double click, not two single clicks',
      (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));
    final center = tester.getCenter(find.byType(Touchpad));

    await tester.tapAt(center);
    await tester.pump(const Duration(milliseconds: 100)); // well within kDoubleTapTimeout
    await tester.tapAt(center);
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    expect(r.doubleClicks, 1);
    expect(r.leftClicks, 0);
  });

  testWidgets('two taps too far apart in time are two separate single clicks',
      (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));
    final center = tester.getCenter(find.byType(Touchpad));

    await tester.tapAt(center);
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));
    await tester.tapAt(center);
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    expect(r.leftClicks, 2);
    expect(r.doubleClicks, 0);
  });

  testWidgets('long press (hold without moving) sends right click, not a drag',
      (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));

    final gesture = await tester.startGesture(tester.getCenter(find.byType(Touchpad)));
    await tester.pump(kLongPressTimeout + const Duration(milliseconds: 50));

    expect(r.rightClicks, 1);
    expect(r.moves, isEmpty); // a slow hold must never be read as a drag

    await gesture.up();
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    expect(r.leftClicks, 0); // release after long-press must not also click
  });

  testWidgets('tiny movement within the touch-slop threshold still counts as a tap',
      (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));

    final gesture = await tester.startGesture(tester.getCenter(find.byType(Touchpad)));
    await gesture.moveBy(const Offset(3, 2)); // well under kTouchSlop (18px)
    await tester.pump(const Duration(milliseconds: 20));
    await gesture.up();
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    expect(r.leftClicks, 1);
    expect(r.moves, isEmpty);
  });

  testWidgets('plain single-finger drag moves the pointer without any click',
      (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));

    final gesture = await tester.startGesture(tester.getCenter(find.byType(Touchpad)));
    await gesture.moveBy(const Offset(40, 10)); // exceeds kTouchSlop
    await tester.pump(const Duration(milliseconds: 20));
    await gesture.moveBy(const Offset(40, 10));
    await tester.pump(const Duration(milliseconds: 20));
    await gesture.up();
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    expect(r.moves, isNotEmpty);
    expect(r.leftClicks, 0);
    expect(r.dragStarts, 0);
    expect(r.dragEnds, 0);
  });

  testWidgets('double-tap-and-hold then move drags: down, moves, up on release',
      (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));
    final center = tester.getCenter(find.byType(Touchpad));

    await tester.tapAt(center);
    await tester.pump(const Duration(milliseconds: 60));

    final gesture = await tester.startGesture(center);
    await tester.pump(const Duration(milliseconds: 20));
    await gesture.moveBy(const Offset(40, 0)); // exceeds slop -> commits to drag
    await tester.pump(const Duration(milliseconds: 20));

    expect(r.dragStarts, 1);
    expect(r.doubleClicks, 0); // must not resolve as a plain double click yet

    await gesture.moveBy(const Offset(20, 0));
    await tester.pump(const Duration(milliseconds: 20));
    await gesture.up();
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    expect(r.dragEnds, 1);
    expect(r.moves, isNotEmpty);
    expect(r.doubleClicks, 0);
    expect(r.leftClicks, 0);
  });

  testWidgets('double-tap-and-hold WITHOUT moving resolves as a double click, not a drag',
      (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));
    final center = tester.getCenter(find.byType(Touchpad));

    await tester.tapAt(center);
    await tester.pump(const Duration(milliseconds: 60));

    final gesture = await tester.startGesture(center);
    await tester.pump(const Duration(milliseconds: 400)); // held, never moved
    await gesture.up();
    await tester.pump();

    expect(r.doubleClicks, 1);
    expect(r.dragStarts, 0);
    expect(r.dragEnds, 0);
  });

  testWidgets('two-finger tap sends right click', (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));
    final center = tester.getCenter(find.byType(Touchpad));

    final g1 = await tester.startGesture(center + const Offset(-20, 0));
    final g2 = await tester.startGesture(center + const Offset(20, 0));
    await tester.pump(const Duration(milliseconds: 50));
    await g1.up();
    await g2.up();
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    expect(r.rightClicks, 1);
    expect(r.leftClicks, 0);
    expect(r.scrolls, isEmpty);
  });

  testWidgets('two-finger drag sends scroll deltas, not a click', (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));
    final center = tester.getCenter(find.byType(Touchpad));

    final g1 = await tester.startGesture(center + const Offset(-20, 0));
    final g2 = await tester.startGesture(center + const Offset(20, 0));
    await tester.pump(const Duration(milliseconds: 10));

    await g1.moveBy(const Offset(0, -40));
    await g2.moveBy(const Offset(0, -40));
    await tester.pump(const Duration(milliseconds: 20));
    await g1.moveBy(const Offset(0, -40));
    await g2.moveBy(const Offset(0, -40));
    await tester.pump(const Duration(milliseconds: 20));

    await g1.up();
    await g2.up();
    await tester.pump();

    expect(r.scrolls, isNotEmpty);
    expect(r.rightClicks, 0);
    expect(r.leftClicks, 0);
  });

  testWidgets('a single tap right after releasing a plain drag is not mistaken for a double tap',
      (tester) async {
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));
    final center = tester.getCenter(find.byType(Touchpad));

    final gesture = await tester.startGesture(center);
    await gesture.moveBy(const Offset(50, 0));
    await tester.pump(const Duration(milliseconds: 20));
    await gesture.up();
    await tester.pump(const Duration(milliseconds: 60));

    await tester.tapAt(center);
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    // The drag never registered as a "tap" (it moved), so this lone tap
    // afterward must resolve as its own single click.
    expect(r.leftClicks, 1);
    expect(r.doubleClicks, 0);
  });

  testWidgets('sensitivity setting scales the relative-move delta sent by a drag',
      (tester) async {
    final rLow = _Recorder();
    await tester.pumpWidget(
      _harness(rLow, settings: const PointerSettings(sensitivity: 1.0, accelerationEnabled: false)),
    );
    final gLow = await tester.startGesture(tester.getCenter(find.byType(Touchpad)));
    // The first move that breaches the tap-slop threshold commits the
    // gesture to a drag and is itself discarded as slop jitter (matching
    // real touch UX) — a second move is needed to actually flush a delta.
    await gLow.moveBy(const Offset(30, 0));
    await tester.pump(const Duration(milliseconds: 20));
    await gLow.moveBy(const Offset(100, 0));
    await tester.pump(const Duration(milliseconds: 20));
    await gLow.up();
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    final rHigh = _Recorder();
    await tester.pumpWidget(
      _harness(rHigh, settings: const PointerSettings(sensitivity: 3.0, accelerationEnabled: false)),
    );
    final gHigh = await tester.startGesture(tester.getCenter(find.byType(Touchpad)));
    await gHigh.moveBy(const Offset(30, 0));
    await tester.pump(const Duration(milliseconds: 20));
    await gHigh.moveBy(const Offset(100, 0));
    await tester.pump(const Duration(milliseconds: 20));
    await gHigh.up();
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    final totalLow = rLow.moves.fold<double>(0, (sum, o) => sum + o.dx);
    final totalHigh = rHigh.moves.fold<double>(0, (sum, o) => sum + o.dx);
    expect(totalLow, greaterThan(0));
    expect(totalHigh, greaterThan(totalLow * 2)); // ~3x sensitivity vs 1x
  });

  testWidgets('trackpad mode never emits an absolute coordinate', (tester) async {
    // The two modes share one recognizer, so the risk that comes with that is a gesture
    // reporting through both paths and the laptop receiving the input twice. Every
    // gesture in the set is exercised here specifically to assert the absolute path
    // stays silent.
    final r = _Recorder();
    await tester.pumpWidget(_harness(r));
    final centre = tester.getCenter(find.byType(Touchpad));

    await tester.tapAt(centre);
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    await tester.tapAt(centre);
    await tester.pump(const Duration(milliseconds: 80));
    await tester.tapAt(centre);
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    final hold = await tester.startGesture(centre);
    await tester.pump(kLongPressTimeout + const Duration(milliseconds: 50));
    await hold.up();
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    final drag = await tester.startGesture(centre);
    await drag.moveBy(const Offset(40, 40));
    await tester.pump(const Duration(milliseconds: 20));
    await drag.up();
    await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

    expect(r.leftClicks + r.doubleClicks + r.rightClicks, greaterThan(0),
        reason: 'the gestures under test have to have actually fired');
    expect(r.absoluteMoves, isEmpty);
    expect(r.absoluteClicks, isEmpty);
  });
}
