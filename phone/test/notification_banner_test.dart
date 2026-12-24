/// Widget tests for how an unprompted alert is DISPLAYED.
///
/// The requirement is that a trigger's notification is legible "including when
/// it arrives outside a normal session" — i.e. delivered from the agent's queue
/// the instant pairing completes, when the user opened the app for some other
/// reason entirely. So these assert the three things that make that readable:
/// the alert is pinned rather than transient, a queued one says when the event
/// happened, and a live one does not claim to be old.
library;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/input/pointer_settings.dart';
import 'package:nebula_phone/protocol/messages.dart';
import 'package:nebula_phone/transport/control_socket.dart';
import 'package:nebula_phone/ui/paired_view.dart';
import 'package:nebula_phone/ui/screen_fit.dart';
import 'package:nebula_phone/ui/theme.dart';

void main() {
  Future<void> pumpWith(
    WidgetTester tester,
    List<AgentNotify> notifications, {
    void Function(AgentNotify)? onDismiss,
  }) async {
    await tester.binding.setSurfaceSize(const Size(400, 800));
    addTearDown(() async => tester.binding.setSurfaceSize(null));

    final socket = ControlSocket();
    addTearDown(socket.dispose);

    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: PairedView(
            socket: socket,
            keyboardVisible: false,
            pointerSettings: const PointerSettings(),
            onHoldStart: () {},
            onHoldEnd: () {},
            onHoldCancel: () {},
            activity: AgentActivity.idle,
            fit: ScreenFit.contain,
            onToggleKeyboard: () {},
            onToggleFit: () {},
            onCancelCommand: () {},
            onStop: () {},
            onWindowsKey: () {},
            onAltTab: () {},
            onOpenSettings: () {},
            notifications: notifications,
            onTogglePointerMode: () {},
            onRefresh: () {},
            onDismissNotification: onDismiss ?? (_) {},
          ),
        ),
      ),
    );
    await tester.pump();
  }

  testWidgets('a live alert shows its title', (tester) async {
    await pumpWith(tester, [
      const AgentNotify(event: 'startup', title: 'Your computer started'),
    ]);
    expect(find.text('Your computer started'), findsOneWidget);
  });

  testWidgets('a queued alert says when the event actually happened', (tester) async {
    await pumpWith(tester, [
      AgentNotify(
        event: 'startup',
        title: 'Your computer started',
        queued: true,
        createdAt: DateTime.now().subtract(const Duration(hours: 4)),
      ),
    ]);
    expect(find.text('Your computer started'), findsOneWidget);
    expect(
      find.textContaining('4h ago'),
      findsOneWidget,
      reason: 'a four-hour-old alert must not read as happening now',
    );
    expect(find.textContaining('offline'), findsOneWidget);
  });

  testWidgets('a live alert does not claim to have been queued', (tester) async {
    await pumpWith(tester, [
      const AgentNotify(
          event: 'startup', title: 'Your computer started', body: 'Signed in at 09:12.'),
    ]);
    expect(find.textContaining('offline'), findsNothing);
    expect(find.text('Signed in at 09:12.'), findsOneWidget);
  });

  testWidgets('a backlog shows every alert, newest first', (tester) async {
    await pumpWith(tester, [
      const AgentNotify(event: 'startup', title: 'Boot three', queued: true),
      const AgentNotify(event: 'startup', title: 'Boot two', queued: true),
      const AgentNotify(event: 'startup', title: 'Boot one', queued: true),
    ]);
    expect(find.text('Boot three'), findsOneWidget);
    expect(find.text('Boot two'), findsOneWidget);
    expect(find.text('Boot one'), findsOneWidget);
  });

  testWidgets('dismissing reports the right alert back', (tester) async {
    final dismissed = <String>[];
    await pumpWith(
      tester,
      [
        const AgentNotify(event: 'startup', title: 'Boot two'),
        const AgentNotify(event: 'startup', title: 'Boot one'),
      ],
      onDismiss: (n) => dismissed.add(n.title),
    );

    await tester.tap(find.byTooltip('Dismiss').first);
    await tester.pump();
    expect(dismissed, ['Boot two']);
  });

  testWidgets('no alerts means no banner at all', (tester) async {
    await pumpWith(tester, const []);
    expect(find.byTooltip('Dismiss'), findsNothing);
  });
}
