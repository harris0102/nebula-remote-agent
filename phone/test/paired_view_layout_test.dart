/// Layout tests for the paired view, in both orientations, keyboard shown and hidden.
///
/// This is the third attempt at the landscape layout, so the tests are about the property
/// that kept being wrong rather than about pixel positions: **the video gets the space**.
///
/// The failure was structural, not cosmetic. Everything was stacked in a `Column` — status
/// strip, video, voice bar, keyboard — in both orientations. In portrait that is right; in
/// landscape, where height is the scarce axis, it spent that height on chrome and left the
/// video small with wide empty margins beside it. The fix is a side rail in landscape and
/// an overlay keyboard in both, and these tests pin the consequences: in landscape there
/// is no app bar and no voice-bar row, the rail is exactly [railWidth] wide, and the video
/// occupies essentially all of the remaining area.
library;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/input/pointer_settings.dart';
import 'package:nebula_phone/media/screen_view.dart';
import 'package:nebula_phone/transport/control_socket.dart';
import 'package:nebula_phone/ui/paired_view.dart';
import 'package:nebula_phone/ui/screen_fit.dart';
import 'package:nebula_phone/ui/theme.dart';
import 'package:nebula_phone/ui/voice_bar.dart';

const Size portrait = Size(400, 860);
const Size landscape = Size(860, 400);

Future<void> pumpPairedView(
  WidgetTester tester,
  Size size, {
  bool keyboardVisible = false,
  ScreenFit fit = ScreenFit.contain,
  AgentActivity activity = AgentActivity.idle,
  String? statusLine = 'thinking: test status',
  String? transcript,
  List<VoidCallback>? sink,
}) async {
  await tester.binding.setSurfaceSize(size);
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1.0;
  addTearDown(() async {
    await tester.binding.setSurfaceSize(null);
    tester.view.resetPhysicalSize();
    tester.view.resetDevicePixelRatio();
  });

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
          activity: activity,
          keyboardVisible: keyboardVisible,
          fit: fit,
          statusLine: statusLine,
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
          onTogglePointerMode: () {},
          onRefresh: () {},
          onDismissNotification: (_) {},
        ),
      ),
    ),
  );
  await tester.pump();
}

Rect rectOf(WidgetTester tester, Finder finder) {
  final box = tester.renderObject<RenderBox>(finder);
  final topLeft = box.localToGlobal(Offset.zero);
  return topLeft & box.size;
}

void main() {
  group('the video gets the space', () {
    testWidgets('portrait: full width, and most of the height', (tester) async {
      await pumpPairedView(tester, portrait);

      final video = rectOf(tester, find.byType(ScreenView));
      expect(video.width, portrait.width,
          reason: 'the screen view should span the full width in portrait');
      // The voice bar and status strip are the only other rows; between them they must
      // not take more than a third of the height.
      expect(video.height, greaterThan(portrait.height * 0.6),
          reason: 'chrome is eating the video\'s height');
    });

    testWidgets('landscape: full height, and everything except the rail', (tester) async {
      await pumpPairedView(tester, landscape);

      final video = rectOf(tester, find.byType(ScreenView));
      expect(video.height, landscape.height,
          reason: 'the screen view should span the full height in landscape — this is '
              'the bug: chrome above and below used to steal it');
      expect(video.width, closeTo(landscape.width - railWidth, 1.0),
          reason: 'the video should take everything the rail does not');
    });

    testWidgets('landscape has no voice-bar ROW — the mic is in the rail', (tester) async {
      await pumpPairedView(tester, landscape);
      expect(find.byType(VoiceBar), findsNothing);
      expect(find.byType(MicButton), findsOneWidget);
    });

    testWidgets('portrait has the voice bar as its own row', (tester) async {
      await pumpPairedView(tester, portrait);
      expect(find.byType(VoiceBar), findsOneWidget);
      expect(find.byType(MicButton), findsOneWidget);
    });
  });

  group('the keyboard is an overlay, not another row', () {
    testWidgets('showing it does not shrink the video in portrait', (tester) async {
      await pumpPairedView(tester, portrait);
      final without = rectOf(tester, find.byType(ScreenView));

      await pumpPairedView(tester, portrait, keyboardVisible: true);
      final with_ = rectOf(tester, find.byType(ScreenView));

      expect(with_.height, without.height,
          reason: 'the keyboard should cover the video, not compete with it for space');
    });

    testWidgets('showing it does not shrink the video in landscape', (tester) async {
      await pumpPairedView(tester, landscape);
      final without = rectOf(tester, find.byType(ScreenView));

      await pumpPairedView(tester, landscape, keyboardVisible: true);
      final with_ = rectOf(tester, find.byType(ScreenView));

      expect(with_.height, without.height);
      expect(with_.width, without.width);
    });

    testWidgets('the keyboard is reachable in both orientations', (tester) async {
      for (final size in [portrait, landscape]) {
        await pumpPairedView(tester, size, keyboardVisible: true);
        expect(find.text('Keyboard'), findsOneWidget,
            reason: 'the keyboard panel is missing at $size');
      }
    });

    testWidgets('hidden by default — it was a regression that it vanished entirely',
        (tester) async {
      await pumpPairedView(tester, portrait);
      expect(find.text('Keyboard'), findsNothing);
    });
  });

  group('no overflow', () {
    for (final size in [portrait, landscape, const Size(320, 640), const Size(960, 340)]) {
      for (final keyboard in [false, true]) {
        testWidgets('$size keyboard=$keyboard lays out without overflow', (tester) async {
          await pumpPairedView(tester, size, keyboardVisible: keyboard);
          expect(tester.takeException(), isNull);
        });
      }
    }
  });

  group('cancel appears only while there is something to cancel', () {
    testWidgets('idle: no cancel', (tester) async {
      await pumpPairedView(tester, portrait, activity: AgentActivity.idle);
      expect(find.text('Cancel'), findsNothing);
    });

    testWidgets('thinking: cancel is offered', (tester) async {
      await pumpPairedView(tester, portrait, activity: AgentActivity.thinking);
      expect(find.text('Cancel'), findsOneWidget);
    });

    testWidgets('landscape busy: the rail offers it', (tester) async {
      await pumpPairedView(tester, landscape, activity: AgentActivity.working);
      expect(find.byTooltip('Cancel this command'), findsOneWidget);
    });

    testWidgets('landscape idle: the rail does not', (tester) async {
      await pumpPairedView(tester, landscape, activity: AgentActivity.idle);
      expect(find.byTooltip('Cancel this command'), findsNothing);
    });
  });

  group('the rail carries the controls landscape has no app bar for', () {
    testWidgets('keyboard, fit, settings and stop are all reachable', (tester) async {
      await pumpPairedView(tester, landscape);
      expect(find.byTooltip('Show keyboard'), findsOneWidget);
      expect(find.byTooltip('STOP everything'), findsOneWidget);
      expect(find.byTooltip('Trackpad sensitivity'), findsOneWidget);
      // The fit toggle's tooltip carries its current meaning rather than a bare label.
      expect(find.byWidgetPredicate((w) => w is Tooltip && (w.message ?? '').startsWith('Fit')),
          findsOneWidget);
    });
  });

  group('the transcript is shown without costing the video height', () {
    testWidgets('landscape floats it over the video', (tester) async {
      await pumpPairedView(tester, landscape, transcript: 'open chrome');
      expect(find.byType(TranscriptBubble), findsOneWidget);
      final video = rectOf(tester, find.byType(ScreenView));
      expect(video.height, landscape.height);
    });
  });
}
