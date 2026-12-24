/// Direct-touch pointer mode: the mapping, the gestures, the toggle, and the memory.
///
/// Four separate claims, deliberately kept apart, because three of them have failed
/// independently on this project before:
///
///   1. **The mapping is right.** A touch has to land on the pixel of the LAPTOP that is
///      under the finger, which is not the same as the fraction across the touch surface:
///      the picture is letterboxed (`contain`) or cropped (`cover`) inside that surface.
///      Getting this wrong is not a crash, it is a cursor that lands consistently near
///      but not on the target — the hardest kind of bug to be sure about by eye, and the
///      easiest to pin down with arithmetic.
///   2. **Every gesture still works, and reports absolutely.** Both modes share one
///      recognizer; the failure mode of that choice is a gesture that reports through
///      both paths (double input) or neither (dead gesture).
///   3. **The toggle exists in both orientations**, since portrait and landscape carry
///      completely different control sets — an app bar and a rail — and a control added
///      to one has silently missed the other here before.
///   4. **The choice survives a restart.** A remembered mode that quietly reverts is
///      worse than one that was never offered: the user taps where they want to click and
///      the cursor goes somewhere else, which reads as broken rather than as off.
library;

import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/input/pointer_mode_store.dart';
import 'package:nebula_phone/input/pointer_settings.dart';
import 'package:nebula_phone/input/touchpad.dart';
import 'package:nebula_phone/transport/control_socket.dart';
import 'package:nebula_phone/ui/app_bar.dart';
import 'package:nebula_phone/ui/paired_view.dart';
import 'package:nebula_phone/ui/refresh_signal.dart';
import 'package:nebula_phone/ui/screen_fit.dart';
import 'package:nebula_phone/ui/theme.dart';
import 'package:nebula_phone/ui/voice_bar.dart';
import 'package:shared_preferences/shared_preferences.dart';

class _Recorder {
  final List<Offset> absoluteMoves = [];
  final List<(String, Offset)> absoluteClicks = [];
  final List<Offset> relativeMoves = [];
  final List<Offset> scrolls = [];
  int leftClicks = 0;
  int rightClicks = 0;
  int doubleClicks = 0;
  int dragStarts = 0;
  int dragEnds = 0;
}

/// A 400x400 touch surface showing a 16:10 "desktop", which is the shape of the laptop
/// this is built for. A square surface and a non-square picture is exactly the case that
/// makes the letterbox bars real rather than zero-width.
const Size _surface = Size(400, 400);
const Size _desktop = Size(1920, 1200);

Widget _harness(
  _Recorder r, {
  PointerMode mode = PointerMode.direct,
  ScreenFit fit = ScreenFit.contain,
  Size? videoSize = _desktop,
  Listenable? refreshSignal,
  Size surface = _surface,
}) {
  return MaterialApp(
    home: Scaffold(
      body: Center(
        child: SizedBox(
          width: surface.width,
          height: surface.height,
          child: Touchpad(
            settings: PointerSettings(mode: mode, accelerationEnabled: false),
            fit: fit,
            videoSize: ValueNotifier<Size?>(videoSize),
            refreshSignal: refreshSignal,
            onMoveRelative: (dx, dy) => r.relativeMoves.add(Offset(dx, dy)),
            onLeftClick: () => r.leftClicks++,
            onRightClick: () => r.rightClicks++,
            onDoubleClick: () => r.doubleClicks++,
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
    ),
  );
}

Future<void> _sized(WidgetTester tester, Size size) async {
  await tester.binding.setSurfaceSize(size);
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1.0;
  addTearDown(() async {
    await tester.binding.setSurfaceSize(null);
    tester.view.resetPhysicalSize();
    tester.view.resetDevicePixelRatio();
  });
}

Future<void> _pumpPaired(
  WidgetTester tester, {
  required Size size,
  PointerMode mode = PointerMode.trackpad,
  VoidCallback? onTogglePointerMode,
  VoidCallback? onRefresh,
  String? refreshFailure,
  VoidCallback? onReconnect,
  String? transcript,
}) async {
  await _sized(tester, size);
  final socket = ControlSocket();
  addTearDown(socket.dispose);
  void noop() {}

  await tester.pumpWidget(
    MaterialApp(
      theme: buildNebulaTheme(),
      home: Scaffold(
        backgroundColor: Colors.transparent,
        body: PairedView(
          socket: socket,
          pointerSettings: PointerSettings(mode: mode),
          activity: AgentActivity.idle,
          keyboardVisible: false,
          fit: ScreenFit.contain,
          refreshSignal: RefreshSignal(),
          videoSize: ValueNotifier<Size?>(null),
          refreshFailure: refreshFailure,
          onReconnect: onReconnect,
          transcript: transcript,
          onHoldStart: noop,
          onHoldEnd: noop,
          onHoldCancel: noop,
          onToggleKeyboard: noop,
          onToggleFit: noop,
          onCancelCommand: noop,
          onStop: noop,
          onWindowsKey: noop,
          onAltTab: noop,
          onOpenSettings: noop,
          onDismissNotification: (_) {},
          onTogglePointerMode: onTogglePointerMode ?? noop,
          onRefresh: onRefresh ?? noop,
        ),
      ),
    ),
  );
  await tester.pump();
}

const _portrait = Size(390, 844);
const _narrowPortrait = Size(320, 640);
const _landscape = Size(844, 390);

void main() {
  // The persistence group mocks a platform channel, which needs a binding. The
  // widget groups install one themselves, but relying on declaration order for that
  // is the kind of dependency that breaks when someone reorders the file.
  TestWidgetsFlutterBinding.ensureInitialized();

  group('mapping a touch onto the laptop screen', () {
    // Pure-function tests: no widget, no frames, no socket. The arithmetic is the part
    // that has to be exactly right, and it is checkable exactly.

    test('contain — the centre of the surface is the centre of the desktop', () {
      final at = normalizedTouchPoint(
          const Offset(200, 200), _surface, 1920 / 1200, ScreenFit.contain);
      expect(at!.dx, closeTo(0.5, 1e-9));
      expect(at.dy, closeTo(0.5, 1e-9));
    });

    test('contain — the letterbox bars are accounted for, not ignored', () {
      // A 16:10 picture in a 400x400 box is 400 wide and 250 tall, so it starts 75px
      // down. Touching y=75 is therefore the TOP of the desktop, not 18.75% down it —
      // which is precisely the error you get by dividing by the box instead of the
      // picture.
      final top = normalizedTouchPoint(
          const Offset(200, 75), _surface, 1920 / 1200, ScreenFit.contain);
      expect(top!.dy, closeTo(0.0, 1e-9));

      final bottom = normalizedTouchPoint(
          const Offset(200, 325), _surface, 1920 / 1200, ScreenFit.contain);
      expect(bottom!.dy, closeTo(1.0, 1e-9));

      final quarter = normalizedTouchPoint(
          const Offset(100, 75 + 62.5), _surface, 1920 / 1200, ScreenFit.contain);
      expect(quarter!.dx, closeTo(0.25, 1e-9));
      expect(quarter.dy, closeTo(0.25, 1e-9));
    });

    test('cover — the cropped-off edges are accounted for too', () {
      // Filling a 400x400 box with a 16:10 picture makes it 640 wide, so 120px of desktop
      // hangs off each side. The left edge of the BOX is therefore 120/640 = 18.75% into
      // the desktop, not 0%.
      final left = normalizedTouchPoint(
          const Offset(0, 200), _surface, 1920 / 1200, ScreenFit.cover);
      expect(left!.dx, closeTo(0.1875, 1e-9));
      expect(left.dy, closeTo(0.5, 1e-9));
    });

    test('a touch outside the picture clamps rather than escaping 0..1', () {
      // Under `contain` the bars are touchable surface that is not desktop. The protocol
      // bounds absolute coordinates to 0..1 and the agent rejects anything else, so the
      // honest answer is the nearest point that IS on the screen.
      final above = normalizedTouchPoint(
          const Offset(200, 4), _surface, 1920 / 1200, ScreenFit.contain);
      expect(above!.dy, 0.0);
      final below = normalizedTouchPoint(
          const Offset(200, 396), _surface, 1920 / 1200, ScreenFit.contain);
      expect(below!.dy, 1.0);
    });

    test('with no frame yet, the surface maps to itself instead of refusing', () {
      // Better than doing nothing: the first touch after connecting should still move the
      // cursor roughly where the user pointed, and it is corrected the moment a frame
      // arrives and publishes the real aspect.
      final at = normalizedTouchPoint(
          const Offset(100, 300), _surface, null, ScreenFit.contain);
      expect(at!.dx, closeTo(0.25, 1e-9));
      expect(at.dy, closeTo(0.75, 1e-9));
    });

    test('a zero-sized surface has no answer, and says so', () {
      expect(normalizedTouchPoint(Offset.zero, Size.zero, 1.6, ScreenFit.contain), isNull);
    });
  });

  group('direct mode — the gesture set', () {
    testWidgets('a tap clicks where the finger touched, not where the cursor was',
        (tester) async {
      final r = _Recorder();
      await tester.pumpWidget(_harness(r));
      final topLeft = tester.getTopLeft(find.byType(Touchpad));

      // 100px across and 75+62.5px down = a quarter into the desktop, both axes.
      await tester.tapAt(topLeft + const Offset(100, 137.5));
      await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

      expect(r.absoluteClicks.length, 1);
      final (button, at) = r.absoluteClicks.single;
      expect(button, 'left');
      expect(at.dx, closeTo(0.25, 1e-6));
      expect(at.dy, closeTo(0.25, 1e-6));
      // The relative path must stay silent — a click through both would be two clicks.
      expect(r.leftClicks, 0);
      expect(r.relativeMoves, isEmpty);
    });

    testWidgets('touching down moves the cursor before anything is clicked',
        (tester) async {
      // The answer to direct mode's one real drawback: a fingertip covers a target on a
      // desktop scaled down five times. Moving on touch-down means the cursor overlay
      // shows where the click is going while the finger is still down, so a misjudged
      // tap can be slid into place instead of undone.
      final r = _Recorder();
      await tester.pumpWidget(_harness(r));
      final topLeft = tester.getTopLeft(find.byType(Touchpad));

      final gesture = await tester.startGesture(topLeft + const Offset(300, 200));
      await tester.pump(const Duration(milliseconds: 10));
      expect(r.absoluteMoves, isNotEmpty,
          reason: 'the cursor should follow the finger down, before the tap resolves');
      expect(r.absoluteClicks, isEmpty, reason: 'nothing is clicked until the finger lifts');
      await gesture.up();
      await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));
      expect(r.absoluteClicks.length, 1);
    });

    testWidgets('a long press right-clicks at the touched point', (tester) async {
      final r = _Recorder();
      await tester.pumpWidget(_harness(r));
      final topLeft = tester.getTopLeft(find.byType(Touchpad));

      final gesture = await tester.startGesture(topLeft + const Offset(300, 200));
      await tester.pump(kLongPressTimeout + const Duration(milliseconds: 50));
      await gesture.up();
      await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

      expect(r.absoluteClicks.length, 1);
      expect(r.absoluteClicks.single.$1, 'right');
      expect(r.rightClicks, 0);
    });

    testWidgets('a double tap moves there, then double-clicks', (tester) async {
      // `input.mouse_double_click` carries no coordinates by design — it acts where the
      // pointer is — so direct mode has to put the pointer there first.
      final r = _Recorder();
      await tester.pumpWidget(_harness(r));
      final at = tester.getTopLeft(find.byType(Touchpad)) + const Offset(200, 200);

      await tester.tapAt(at);
      await tester.pump(const Duration(milliseconds: 80));
      await tester.tapAt(at);
      await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

      expect(r.doubleClicks, 1);
      expect(r.absoluteClicks, isEmpty, reason: 'a double tap is not two clicks');
      expect(r.absoluteMoves, isNotEmpty);
      expect(r.absoluteMoves.last.dx, closeTo(0.5, 1e-6));
      expect(r.absoluteMoves.last.dy, closeTo(0.5, 1e-6));
    });

    testWidgets('a single finger dragging keeps the cursor under it', (tester) async {
      final r = _Recorder();
      await tester.pumpWidget(_harness(r));
      final topLeft = tester.getTopLeft(find.byType(Touchpad));

      // The moves carry TIMESTAMPS, and they have to: the flush throttle paces itself by
      // pointer-event time (see `Touchpad._lastFlushAt`), so a gesture synthesised with
      // the default `Duration.zero` on every event looks to it like one instantaneous
      // flick and is correctly coalesced into a single flush. `tester.pump(...)` advances
      // Flutter's clock, not the pointer stream's. 20ms apart is a realistic touch rate
      // and comfortably clear of the 16ms interval.
      final gesture = await tester.startGesture(topLeft + const Offset(100, 137.5));
      for (var i = 1; i <= 5; i++) {
        await gesture.moveBy(
          const Offset(40, 0),
          timeStamp: Duration(milliseconds: 20 * i),
        );
        await tester.pump(const Duration(milliseconds: 20));
      }
      await gesture.up();
      await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

      expect(r.relativeMoves, isEmpty, reason: 'direct mode never sends a delta');
      expect(r.absoluteMoves.length, greaterThan(2));
      // Moving right must increase x monotonically — the sanity check that catches a
      // mapping that is inverted or stuck.
      final xs = r.absoluteMoves.map((o) => o.dx).toList();
      expect(xs.last, greaterThan(xs.first));
      expect(r.absoluteClicks, isEmpty, reason: 'a drag is not a tap');
    });

    testWidgets('double-tap-and-hold still drags, with the button held', (tester) async {
      final r = _Recorder();
      await tester.pumpWidget(_harness(r));
      final at = tester.getTopLeft(find.byType(Touchpad)) + const Offset(200, 200);

      await tester.tapAt(at);
      await tester.pump(const Duration(milliseconds: 80));
      final gesture = await tester.startGesture(at);
      await gesture.moveBy(const Offset(50, 0));
      await tester.pump(const Duration(milliseconds: 20));
      await gesture.moveBy(const Offset(50, 0));
      await tester.pump(const Duration(milliseconds: 20));
      await gesture.up();
      await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

      expect(r.dragStarts, 1);
      expect(r.dragEnds, 1);
      expect(r.absoluteMoves, isNotEmpty);
    });

    testWidgets('two fingers scroll, after moving the cursor between them',
        (tester) async {
      // A wheel event goes to whatever the pointer is over, so without the move a
      // two-finger drag would scroll whichever window the cursor was last left on.
      final r = _Recorder();
      await tester.pumpWidget(_harness(r));
      final topLeft = tester.getTopLeft(find.byType(Touchpad));

      final a = await tester.startGesture(topLeft + const Offset(180, 200));
      final b = await tester.startGesture(topLeft + const Offset(220, 200));
      expect(r.absoluteMoves, isNotEmpty,
          reason: 'the pointer should be put between the fingers before scrolling');
      for (var i = 0; i < 5; i++) {
        await a.moveBy(const Offset(0, -20));
        await b.moveBy(const Offset(0, -20));
        await tester.pump(const Duration(milliseconds: 20));
      }
      await a.up();
      await b.up();
      await tester.pump();

      expect(r.scrolls, isNotEmpty);
      expect(r.absoluteClicks, isEmpty);
    });

    testWidgets('a two-finger tap right-clicks between the fingers', (tester) async {
      final r = _Recorder();
      await tester.pumpWidget(_harness(r));
      final topLeft = tester.getTopLeft(find.byType(Touchpad));

      // Centred on x=200 (the middle of the desktop), at y=137.5 (a quarter down it).
      final a = await tester.startGesture(topLeft + const Offset(150, 137.5));
      final b = await tester.startGesture(topLeft + const Offset(250, 137.5));
      await tester.pump(const Duration(milliseconds: 40));
      await a.up();
      await b.up();
      await tester.pump();

      expect(r.absoluteClicks.length, 1);
      final (button, at) = r.absoluteClicks.single;
      expect(button, 'right');
      expect(at.dx, closeTo(0.5, 1e-6));
      expect(at.dy, closeTo(0.25, 1e-6));
    });

    testWidgets('cover changes where a touch lands, and the touch surface knows',
        (tester) async {
      final r = _Recorder();
      await tester.pumpWidget(_harness(r, fit: ScreenFit.cover));
      final topLeft = tester.getTopLeft(find.byType(Touchpad));

      await tester.tapAt(topLeft + const Offset(0, 200));
      await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

      // Same touch that was x=0.0 under `contain` is x=0.1875 under `cover`, because
      // 120px of desktop is cropped off each side.
      expect(r.absoluteClicks.single.$2.dx, closeTo(0.1875, 1e-6));
    });
  });

  group('the toggle is reachable and legible', () {
    testWidgets('portrait: it is in the app bar and says which mode it would switch to',
        (tester) async {
      var toggled = 0;
      await _sized(tester, _portrait);
      void noop() {}
      await tester.pumpWidget(
        MaterialApp(
          theme: buildNebulaTheme(),
          home: Scaffold(
            appBar: NebulaAppBar(
              paired: true,
              activity: AgentActivity.idle,
              detail: 'TEST-LAPTOP',
              keyboardVisible: false,
              pointerMode: PointerMode.trackpad,
              onToggleKeyboard: noop,
              onTogglePointerMode: () => toggled++,
              onRefresh: noop,
              onWindowsKey: noop,
              onAltTab: noop,
              onOpenSettings: noop,
              onStop: noop,
            ),
            body: const SizedBox.expand(),
          ),
        ),
      );
      await tester.pump();

      final toggle = find.byKey(const Key('bar-pointer-mode'));
      expect(toggle, findsOneWidget);
      await tester.tap(toggle);
      expect(toggled, 1);
      expect(tester.takeException(), isNull);
    });

    testWidgets('portrait: seven actions and a title still fit a 320dp phone',
        (tester) async {
      // The constraint that decided which controls live on the bar at all — see
      // `ui/app_bar.dart`. Adding two controls to a bar that was already full is exactly
      // how a yellow-and-black overflow stripe gets shipped.
      await _sized(tester, _narrowPortrait);
      void noop() {}
      await tester.pumpWidget(
        MaterialApp(
          theme: buildNebulaTheme(),
          home: Scaffold(
            appBar: NebulaAppBar(
              paired: true,
              activity: AgentActivity.idle,
              detail: 'TEST-LAPTOP',
              keyboardVisible: false,
              pointerMode: PointerMode.direct,
              onToggleKeyboard: noop,
              onTogglePointerMode: noop,
              onRefresh: noop,
              onWindowsKey: noop,
              onAltTab: noop,
              onOpenSettings: noop,
              onStop: noop,
            ),
            body: const SizedBox.expand(),
          ),
        ),
      );
      await tester.pump();

      for (final key in [
        'bar-windows-key',
        'bar-alt-tab',
        'bar-keyboard-toggle',
        'bar-pointer-mode',
        'bar-refresh',
        'bar-settings',
        'bar-stop',
      ]) {
        expect(find.byKey(Key(key)), findsOneWidget, reason: '$key fell off the bar');
      }
      expect(tester.takeException(), isNull);
    });

    testWidgets('landscape: it is in the rail, where there is no app bar', (tester) async {
      var toggled = 0;
      await _pumpPaired(tester, size: _landscape, onTogglePointerMode: () => toggled++);
      final toggle = find.byKey(const Key('rail-pointer-mode'));
      expect(toggle, findsOneWidget);
      await tester.tap(toggle);
      expect(toggled, 1);
      expect(tester.takeException(), isNull);
    });

    testWidgets('the current mode is on screen in both orientations, without tapping',
        (tester) async {
      for (final size in [_portrait, _landscape]) {
        await _pumpPaired(tester, size: size, mode: PointerMode.direct);
        expect(find.byKey(const Key('pointer-mode-chip')), findsOneWidget,
            reason: 'no mode indicator at ${size.width}x${size.height}');
        expect(find.text('Direct'), findsWidgets);
      }
    });

    testWidgets('the chip is itself the toggle — you change it where you check it',
        (tester) async {
      var toggled = 0;
      await _pumpPaired(tester, size: _portrait, onTogglePointerMode: () => toggled++);
      expect(find.text('Trackpad'), findsWidgets);
      await tester.tap(find.byKey(const Key('pointer-mode-chip')));
      expect(toggled, 1);
    });

    testWidgets('a transcript does not cover the chip in landscape', (tester) async {
      // Both want the top of the video in landscape, and the transcript is drawn later in
      // the stack — so without the offset it lands squarely on top of the mode indicator,
      // hiding the answer to "what will my finger do" exactly while Nebula is being
      // spoken to.
      await _pumpPaired(tester, size: _landscape, transcript: 'open chrome');
      final chip = tester.getRect(find.byKey(const Key('pointer-mode-chip')));
      final bubble = tester.getRect(find.byType(TranscriptBubble));
      expect(bubble.top, greaterThanOrEqualTo(chip.bottom),
          reason: 'the transcript bubble overlaps the pointer-mode chip');
    });
  });

  group('the choice is remembered', () {
    test('the default is trackpad when nothing has been stored', () async {
      SharedPreferences.setMockInitialValues({});
      final store = PointerModeStore(preferences: await SharedPreferences.getInstance());
      expect(await store.load(), PointerMode.trackpad);
    });

    test('a saved mode comes back', () async {
      SharedPreferences.setMockInitialValues({});
      final prefs = await SharedPreferences.getInstance();
      await PointerModeStore(preferences: prefs).save(PointerMode.direct);
      // A SEPARATE store instance, reading the same storage — the point is surviving a
      // restart, not surviving a method call.
      expect(await PointerModeStore(preferences: prefs).load(), PointerMode.direct);
    });

    test('it is stored by name, so a future third mode cannot shift the meaning',
        () async {
      SharedPreferences.setMockInitialValues({});
      final prefs = await SharedPreferences.getInstance();
      await PointerModeStore(preferences: prefs).save(PointerMode.direct);
      expect(prefs.getString(pointerModeKey), 'direct');
    });

    test('an unrecognised stored value falls back rather than throwing', () async {
      SharedPreferences.setMockInitialValues({pointerModeKey: 'gyroscope'});
      final store = PointerModeStore(preferences: await SharedPreferences.getInstance());
      expect(await store.load(), PointerMode.trackpad);
    });
  });
}
