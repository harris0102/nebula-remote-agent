/// The soft refresh: the control, what it clears, and what it refuses to pretend.
///
/// The thing being tested is a distinction, not a feature. Three unrelated failures look
/// identical from the sofa — the desktop is holding a mouse button, this phone thinks a
/// gesture is still in flight, or the frame stream has stalled — and all three used to
/// have the same remedy: re-pair, which on a restarted agent means walking to the laptop
/// for a new QR. A refresh fixes all three without touching the session, and when it
/// cannot fix something it has to say so rather than spin, because the fix for what is
/// left really is a reconnect.
///
/// So the assertions here are: the control exists in both orientations; the pulse
/// actually clears local state (including a held drag); and the failure path says what it
/// is and offers the other path.
library;

import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/input/pointer_settings.dart';
import 'package:nebula_phone/input/touchpad.dart';
import 'package:nebula_phone/protocol/messages.dart';
import 'package:nebula_phone/transport/control_socket.dart';
import 'package:nebula_phone/ui/app_bar.dart';
import 'package:nebula_phone/ui/paired_view.dart';
import 'package:nebula_phone/ui/refresh_signal.dart';
import 'package:nebula_phone/ui/screen_fit.dart';
import 'package:nebula_phone/ui/theme.dart';

const _portrait = Size(390, 844);
const _landscape = Size(844, 390);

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
  VoidCallback? onRefresh,
  String? refreshFailure,
  VoidCallback? onReconnect,
  RefreshSignal? signal,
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
          pointerSettings: const PointerSettings(),
          activity: AgentActivity.idle,
          keyboardVisible: false,
          fit: ScreenFit.contain,
          refreshSignal: signal ?? RefreshSignal(),
          videoSize: ValueNotifier<Size?>(null),
          refreshFailure: refreshFailure,
          onReconnect: onReconnect,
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
          onTogglePointerMode: noop,
          onRefresh: onRefresh ?? noop,
        ),
      ),
    ),
  );
  await tester.pump();
}

void main() {
  group('the refresh control is reachable', () {
    testWidgets('portrait: in the app bar, and distinct from STOP', (tester) async {
      var refreshed = 0;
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
              onTogglePointerMode: noop,
              onRefresh: () => refreshed++,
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

      final refresh = find.byKey(const Key('bar-refresh'));
      expect(refresh, findsOneWidget);
      await tester.tap(refresh);
      expect(refreshed, 1);
      // Two controls that both mean "something is wrong" must not be adjacent enough to
      // confuse: STOP tears the session down, refresh keeps it.
      expect(find.byKey(const Key('bar-stop')), findsOneWidget);
    });

    testWidgets('landscape: in the rail', (tester) async {
      var refreshed = 0;
      await _pumpPaired(tester, size: _landscape, onRefresh: () => refreshed++);
      final refresh = find.byKey(const Key('rail-refresh'));
      expect(refresh, findsOneWidget);
      await tester.tap(refresh);
      expect(refreshed, 1);
      expect(tester.takeException(), isNull);
    });

    testWidgets('its tooltip says it keeps the connection', (tester) async {
      // The whole point of the control is that it is NOT a reconnect, and a control whose
      // only description is an icon of a circular arrow does not say that.
      await _pumpPaired(tester, size: _landscape);
      final button = tester.widget<IconButton>(find.byKey(const Key('rail-refresh')));
      expect(button.tooltip, contains('soft reset'));
      expect(button.tooltip, contains('keeps this connection'));
    });
  });

  group('the pulse clears local state', () {
    testWidgets('a gesture in flight is dropped', (tester) async {
      final signal = RefreshSignal();
      var leftClicks = 0;
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: SizedBox(
              width: 400,
              height: 400,
              child: Touchpad(
                settings: const PointerSettings(),
                refreshSignal: signal,
                onMoveRelative: (_, __) {},
                onLeftClick: () => leftClicks++,
                onRightClick: () {},
                onDoubleClick: () {},
                onDragStart: () {},
                onDragEnd: () {},
                onScroll: (_, __) {},
                onMoveAbsolute: (_, __) {},
                onClickAbsolute: (_, __, ___) {},
                child: const ColoredBox(color: Colors.black),
              ),
            ),
          ),
        ),
      );

      // A tap whose resolution is still pending in the double-tap window. Refresh means
      // "forget what you were doing" — including this.
      await tester.tap(find.byType(Touchpad));
      await tester.pump(const Duration(milliseconds: 50));
      signal.fire();
      await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));

      expect(leftClicks, 0, reason: 'a dropped gesture should not still resolve');
    });

    testWidgets('a held drag is forgotten WITHOUT a second mouse-up', (tester) async {
      // The asymmetry that matters. `input.reset` releases every button at the far end
      // unconditionally; a mouse-up from here as well would be a weaker second attempt at
      // the same thing, and wrong exactly when the phone's idea of what is held has
      // already diverged from the desktop's.
      final signal = RefreshSignal();
      var dragStarts = 0;
      var dragEnds = 0;
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: SizedBox(
              width: 400,
              height: 400,
              child: Touchpad(
                settings: const PointerSettings(),
                refreshSignal: signal,
                onMoveRelative: (_, __) {},
                onLeftClick: () {},
                onRightClick: () {},
                onDoubleClick: () {},
                onDragStart: () => dragStarts++,
                onDragEnd: () => dragEnds++,
                onScroll: (_, __) {},
                onMoveAbsolute: (_, __) {},
                onClickAbsolute: (_, __, ___) {},
                child: const ColoredBox(color: Colors.black),
              ),
            ),
          ),
        ),
      );

      final centre = tester.getCenter(find.byType(Touchpad));
      await tester.tapAt(centre);
      await tester.pump(const Duration(milliseconds: 80));
      final gesture = await tester.startGesture(centre);
      await gesture.moveBy(const Offset(60, 0));
      await tester.pump(const Duration(milliseconds: 20));
      expect(dragStarts, 1, reason: 'the drag has to be in flight for this to mean anything');

      signal.fire();
      await tester.pump();
      expect(dragEnds, 0, reason: 'the release is input.reset’s job, not the widget’s');

      // And the abandoned finger lifting must not resurrect the drag either.
      await gesture.up();
      await tester.pump(kDoubleTapTimeout + const Duration(milliseconds: 50));
      expect(dragEnds, 0);
    });

    testWidgets('the pulse is counted, so "nothing happened" is distinguishable',
        (tester) async {
      final signal = RefreshSignal();
      expect(signal.fired, 0);
      signal.fire();
      expect(signal.fired, 1);
    });
  });

  group('when a refresh cannot fix it', () {
    testWidgets('the banner names the limit and offers a reconnect', (tester) async {
      var reconnects = 0;
      await _pumpPaired(
        tester,
        size: _portrait,
        refreshFailure: 'The screen did not come back. A refresh only restarts the '
            'stream — if Nebula has stopped or its address has changed, this needs a '
            'reconnect instead.',
        onReconnect: () => reconnects++,
      );

      expect(find.byKey(const Key('refresh-failure-banner')), findsOneWidget);
      expect(find.textContaining('only restarts the stream'), findsOneWidget);
      await tester.tap(find.byKey(const Key('refresh-failure-reconnect')));
      expect(reconnects, 1);
    });

    testWidgets('nothing is shown while things are fine', (tester) async {
      await _pumpPaired(tester, size: _portrait);
      expect(find.byKey(const Key('refresh-failure-banner')), findsNothing);
    });

    testWidgets('it appears in landscape too, clear of the rail', (tester) async {
      await _pumpPaired(
        tester,
        size: _landscape,
        refreshFailure: 'The screen did not come back.',
        onReconnect: () {},
      );
      expect(find.byKey(const Key('refresh-failure-banner')), findsOneWidget);
      expect(tester.takeException(), isNull);
    });
  });

  group('the protocol message it sends', () {
    test('input.reset is its own type, not a repurposed stop', () {
      // `control.stop` halts the engine and tears the stream down; this keeps both. They
      // are different messages because they are different promises.
      expect(MsgType.inputReset, 'input.reset');
      expect(MsgType.inputReset, isNot(MsgType.controlStop));
    });
  });
}
