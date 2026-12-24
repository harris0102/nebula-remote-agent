/// Coverage for the hold-to-talk voice bar embedded in PairedView (Part 7).
/// Pure widget/gesture logic only — VoiceRecorder/TtsSpeaker are never
/// constructed here, only the callbacks _VoiceBar/PairedView expose, so this
/// needs no real microphone or audio codec (see binary_frame_test.dart's
/// header comment for why this machine's flutter_tester avoids real
/// decode paths).
library;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/input/pointer_settings.dart';
import 'package:nebula_phone/transport/control_socket.dart';
import 'package:nebula_phone/ui/paired_view.dart';
import 'package:nebula_phone/ui/screen_fit.dart';
import 'package:nebula_phone/ui/theme.dart';

void main() {
  Future<void> pumpPairedView(
    WidgetTester tester,
    Size size, {
    required VoidCallback onHoldStart,
    required VoidCallback onHoldEnd,
    required VoidCallback onHoldCancel,
    String? transcript,
    bool isRecording = false,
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

    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: PairedView(
            socket: socket,
            keyboardVisible: false,
            pointerSettings: const PointerSettings(),
            transcript: transcript,
            isRecording: isRecording,
            onHoldStart: onHoldStart,
            onHoldEnd: onHoldEnd,
            onHoldCancel: onHoldCancel,
            activity: AgentActivity.idle,
            fit: ScreenFit.contain,
            onToggleKeyboard: () {},
            onToggleFit: () {},
            onCancelCommand: () {},
            onStop: () {},
            onWindowsKey: () {},
            onAltTab: () {},
            onOpenSettings: () {},
            onTogglePointerMode: () {},
            onRefresh: () {},
            onDismissNotification: (_) {},
          ),
        ),
      ),
    );
    await tester.pump();
  }

  testWidgets('mic button present in portrait, no overflow', (tester) async {
    await pumpPairedView(
      tester,
      const Size(400, 800),
      onHoldStart: () {},
      onHoldEnd: () {},
      onHoldCancel: () {},
    );
    expect(tester.takeException(), isNull);
    expect(find.byIcon(Icons.mic_none), findsOneWidget);
  });

  testWidgets('mic button present in landscape, no overflow', (tester) async {
    await pumpPairedView(
      tester,
      const Size(800, 360),
      onHoldStart: () {},
      onHoldEnd: () {},
      onHoldCancel: () {},
    );
    expect(tester.takeException(), isNull);
    expect(find.byIcon(Icons.mic_none), findsOneWidget);
  });

  testWidgets('very short landscape window with voice bar: no overflow', (tester) async {
    await pumpPairedView(
      tester,
      const Size(800, 280),
      onHoldStart: () {},
      onHoldEnd: () {},
      onHoldCancel: () {},
    );
    expect(tester.takeException(), isNull);
  });

  testWidgets('holding the mic button fires start then end', (tester) async {
    var started = false;
    var ended = false;
    await pumpPairedView(
      tester,
      const Size(400, 800),
      onHoldStart: () => started = true,
      onHoldEnd: () => ended = true,
      onHoldCancel: () {},
    );

    final gesture = await tester.startGesture(tester.getCenter(find.byIcon(Icons.mic_none)));
    await tester.pump();
    expect(started, isTrue);
    expect(ended, isFalse);

    await gesture.up();
    await tester.pump();
    expect(ended, isTrue);
  });

  testWidgets('recording state shows the red mic icon and "Listening…"', (tester) async {
    await pumpPairedView(
      tester,
      const Size(400, 800),
      onHoldStart: () {},
      onHoldEnd: () {},
      onHoldCancel: () {},
      isRecording: true,
    );
    expect(find.byIcon(Icons.mic), findsOneWidget);
    expect(find.byIcon(Icons.mic_none), findsNothing);
    expect(find.text('Listening…'), findsOneWidget);
  });

  testWidgets('shows the latest transcript when idle', (tester) async {
    await pumpPairedView(
      tester,
      const Size(400, 800),
      onHoldStart: () {},
      onHoldEnd: () {},
      onHoldCancel: () {},
      transcript: 'Nebula, open Chrome',
    );
    expect(find.text('Nebula, open Chrome'), findsOneWidget);
  });

  testWidgets('shows hint text when idle with no transcript yet', (tester) async {
    await pumpPairedView(
      tester,
      const Size(400, 800),
      onHoldStart: () {},
      onHoldEnd: () {},
      onHoldCancel: () {},
    );
    expect(find.text('Hold to talk'), findsOneWidget);
  });
}
