/// The connect screen: three routes in, and one honest way out when a stored address is
/// dead.
///
/// The flow these tests are really about is the one the whole feature exists for:
/// disconnect deliberately, come back an hour later, tap the remembered computer, and be
/// connected without touching the laptop. Each step of it is a separate assertion here,
/// because each has failed on its own before — the list not rendering, the row not being
/// tappable, and above all the dead-address case ending as a spinner rather than a
/// sentence.
library;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/pairing/connection_store.dart';
import 'package:nebula_phone/transport/control_socket.dart';
import 'package:nebula_phone/ui/connect_view.dart';
import 'package:nebula_phone/ui/theme.dart';

SavedConnection _entry({
  String url = 'wss://a-b-c.trycloudflare.com',
  String resume = 'tok',
  String agentName = 'TEST-LAPTOP',
  Duration age = const Duration(minutes: 12),
}) =>
    SavedConnection(
      url: url,
      secret: 's3cret',
      resume: resume,
      agentName: agentName,
      firstSeenAt: DateTime.now().subtract(age),
      lastUsedAt: DateTime.now().subtract(age),
    );

Future<void> _pump(
  WidgetTester tester, {
  List<SavedConnection> entries = const [],
  ConnectFailure? failure,
  ConnectionPhase phase = ConnectionPhase.idle,
  void Function(SavedConnection)? onConnectSaved,
  void Function(String)? onConnectAddress,
  void Function(SavedConnection)? onForget,
  VoidCallback? onScan,
  Size size = const Size(390, 844),
}) async {
  await tester.binding.setSurfaceSize(size);
  addTearDown(() async => tester.binding.setSurfaceSize(null));

  await tester.pumpWidget(
    MaterialApp(
      theme: buildNebulaTheme(),
      home: Scaffold(
        backgroundColor: Colors.transparent,
        body: ConnectView(
          phase: phase,
          entries: entries,
          failure: failure,
          onScan: onScan ?? () {},
          onConnectSaved: onConnectSaved ?? (_) {},
          onConnectAddress: onConnectAddress ?? (_) {},
          onForget: onForget ?? (_) {},
        ),
      ),
    ),
  );
  await tester.pump();
}

void main() {
  group('the URL bar', () {
    testWidgets('is present, so scanning is not the only way in', (tester) async {
      await _pump(tester);
      expect(find.byKey(const Key('connect-url-field')), findsOneWidget);
      expect(find.byKey(const Key('connect-url-go')), findsOneWidget);
      expect(find.byKey(const Key('connect-url-paste')), findsOneWidget);
    });

    testWidgets('a typed address is handed to the caller verbatim', (tester) async {
      final attempts = <String>[];
      await _pump(tester, onConnectAddress: attempts.add);
      await tester.enterText(
          find.byKey(const Key('connect-url-field')), 'a-b-c.trycloudflare.com');
      await tester.tap(find.byKey(const Key('connect-url-go')));
      expect(attempts, ['a-b-c.trycloudflare.com']);
    });

    testWidgets('submitting from the keyboard works too', (tester) async {
      final attempts = <String>[];
      await _pump(tester, onConnectAddress: attempts.add);
      await tester.enterText(
          find.byKey(const Key('connect-url-field')), 'https://x.trycloudflare.com');
      await tester.testTextInput.receiveAction(TextInputAction.go);
      await tester.pump();
      expect(attempts, ['https://x.trycloudflare.com']);
    });

    testWidgets('an empty field connects to nothing', (tester) async {
      final attempts = <String>[];
      await _pump(tester, onConnectAddress: attempts.add);
      await tester.tap(find.byKey(const Key('connect-url-go')));
      expect(attempts, isEmpty);
    });

    testWidgets('paste pulls from the clipboard into the field', (tester) async {
      const channel = SystemChannels.platform;
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(channel,
          (call) async {
        if (call.method == 'Clipboard.getData') {
          return <String, dynamic>{'text': 'https://pasted.trycloudflare.com'};
        }
        return null;
      });
      addTearDown(() => tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(channel, null));

      await _pump(tester);
      await tester.tap(find.byKey(const Key('connect-url-paste')));
      await tester.pumpAndSettle();
      expect(
        tester
            .widget<TextField>(find.byKey(const Key('connect-url-field')))
            .controller!
            .text,
        'https://pasted.trycloudflare.com',
      );
    });
  });

  group('the history', () {
    testWidgets('nothing is shown when there is nothing remembered', (tester) async {
      await _pump(tester);
      expect(find.text('RECENT COMPUTERS'), findsNothing);
    });

    testWidgets('a remembered computer is listed with its name and address',
        (tester) async {
      await _pump(tester, entries: [_entry()]);
      expect(find.text('TEST-LAPTOP'), findsOneWidget);
      expect(find.text('a-b-c.trycloudflare.com'), findsOneWidget);
    });

    testWidgets('each row says when it was last used', (tester) async {
      await _pump(tester, entries: [
        _entry(age: const Duration(minutes: 12)),
      ]);
      expect(find.textContaining('12m ago'), findsOneWidget);
    });

    testWidgets('an entry with no reconnect token says the QR is still needed',
        (tester) async {
      // Migrated from the old single-slot store, or scanned by a build that predates
      // resume tokens. Offering it silently would produce a tap that cannot work.
      await _pump(tester, entries: [_entry(resume: '')]);
      expect(find.textContaining('needs the QR code'), findsOneWidget);
    });

    testWidgets('the order given is the order shown, most recent first', (tester) async {
      await _pump(tester, entries: [
        _entry(url: 'wss://newest.trycloudflare.com', agentName: 'NEWEST'),
        _entry(url: 'wss://older.trycloudflare.com', agentName: 'OLDER'),
      ]);
      final newest = tester.getRect(find.text('NEWEST'));
      final older = tester.getRect(find.text('OLDER'));
      expect(newest.top, lessThan(older.top));
    });

    testWidgets('tapping a row reconnects to THAT computer — the whole flow',
        (tester) async {
      final connected = <String>[];
      await _pump(
        tester,
        entries: [
          _entry(url: 'wss://one.trycloudflare.com', agentName: 'ONE'),
          _entry(url: 'wss://two.trycloudflare.com', agentName: 'TWO'),
        ],
        onConnectSaved: (e) => connected.add(e.url),
      );
      await tester.tap(find.byKey(const Key('saved-wss://two.trycloudflare.com')));
      expect(connected, ['wss://two.trycloudflare.com']);
    });

    testWidgets('each row can be deleted on its own', (tester) async {
      final forgotten = <String>[];
      await _pump(
        tester,
        entries: [
          _entry(url: 'wss://one.trycloudflare.com', agentName: 'ONE'),
          _entry(url: 'wss://two.trycloudflare.com', agentName: 'TWO'),
        ],
        onForget: (e) => forgotten.add(e.url),
      );
      await tester.tap(find.byKey(const Key('forget-wss://one.trycloudflare.com')));
      expect(forgotten, ['wss://one.trycloudflare.com']);
    });

    testWidgets('each address is copyable, so it can be saved elsewhere', (tester) async {
      final copied = <String>[];
      const channel = SystemChannels.platform;
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(channel,
          (call) async {
        if (call.method == 'Clipboard.setData') {
          copied.add((call.arguments as Map)['text'] as String);
        }
        return null;
      });
      addTearDown(() => tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(channel, null));

      await _pump(tester, entries: [_entry()]);
      await tester.tap(find.byKey(const Key('copy-wss://a-b-c.trycloudflare.com')));
      await tester.pump();
      expect(copied, ['wss://a-b-c.trycloudflare.com']);
    });

    testWidgets('rows are not tappable mid-connect', (tester) async {
      final connected = <String>[];
      await _pump(
        tester,
        entries: [_entry()],
        phase: ConnectionPhase.connecting,
        onConnectSaved: (e) => connected.add(e.url),
      );
      await tester.tap(find.byKey(const Key('saved-wss://a-b-c.trycloudflare.com')));
      expect(connected, isEmpty, reason: 'a second connect was started mid-connect');
    });
  });

  group('a dead address', () {
    testWidgets('is reported in words, not left as a spinner', (tester) async {
      await _pump(
        tester,
        entries: [_entry()],
        failure: const ConnectFailure(
          url: 'wss://a-b-c.trycloudflare.com',
          message: 'That address does not exist any more.',
          stale: true,
        ),
      );
      expect(find.byKey(const Key('connect-failure')), findsOneWidget);
      expect(find.text('That address does not exist any more.'), findsOneWidget);
      expect(find.byType(CircularProgressIndicator), findsNothing);
    });

    testWidgets('names the address that failed', (tester) async {
      await _pump(
        tester,
        failure: const ConnectFailure(
          url: 'wss://a-b-c.trycloudflare.com',
          message: 'gone',
          stale: true,
        ),
      );
      expect(find.text('wss://a-b-c.trycloudflare.com'), findsOneWidget);
    });

    testWidgets('offers the only thing that can fix it', (tester) async {
      var scans = 0;
      await _pump(
        tester,
        failure: const ConnectFailure(url: 'wss://x.y', message: 'gone', stale: true),
        onScan: () => scans++,
      );
      await tester.tap(find.text('Scan a new code'));
      expect(scans, 1);
    });

    testWidgets('offers to forget a stale entry it actually holds', (tester) async {
      final forgotten = <String>[];
      await _pump(
        tester,
        entries: [_entry()],
        failure: const ConnectFailure(
          url: 'wss://a-b-c.trycloudflare.com',
          message: 'gone',
          stale: true,
        ),
        onForget: (e) => forgotten.add(e.url),
      );
      await tester.tap(find.byKey(const Key('connect-failure-forget')));
      expect(forgotten, ['wss://a-b-c.trycloudflare.com']);
    });

    testWidgets('does not offer to forget an address it never stored', (tester) async {
      await _pump(
        tester,
        failure: const ConnectFailure(
          url: 'wss://never-stored.trycloudflare.com',
          message: 'gone',
          stale: true,
        ),
      );
      expect(find.byKey(const Key('connect-failure-forget')), findsNothing);
    });

    testWidgets('a transient failure is not offered for deletion', (tester) async {
      // "Try again in a minute" and "this is gone forever" deserve different buttons.
      await _pump(
        tester,
        entries: [_entry()],
        failure: const ConnectFailure(
          url: 'wss://a-b-c.trycloudflare.com',
          message: 'timed out',
        ),
      );
      expect(find.byKey(const Key('connect-failure')), findsOneWidget);
      expect(find.byKey(const Key('connect-failure-forget')), findsNothing);
    });

    testWidgets('a rejected code explains that the computer restarted', (tester) async {
      await _pump(tester, phase: ConnectionPhase.rejected);
      expect(find.textContaining('has restarted'), findsOneWidget);
    });
  });

  group('scanning is still there for a computer never seen before', () {
    testWidgets('the scan button is present and reachable', (tester) async {
      var scans = 0;
      await _pump(tester, entries: [_entry()], onScan: () => scans++);
      await tester.scrollUntilVisible(
        find.byKey(const Key('connect-scan')),
        200,
        scrollable: find.byType(Scrollable).first,
      );
      await tester.tap(find.byKey(const Key('connect-scan')));
      expect(scans, 1);
    });

    testWidgets('the screen scrolls, so a full history never buries it', (tester) async {
      await _pump(
        tester,
        size: const Size(320, 560),
        entries: [
          for (var i = 0; i < 8; i++)
            _entry(url: 'wss://n$i.trycloudflare.com', agentName: 'PC$i'),
        ],
      );
      expect(tester.takeException(), isNull);
      // A ListView builds lazily, so the scan button genuinely is not in the tree until
      // it is scrolled to — which is the behaviour being asserted.
      await tester.scrollUntilVisible(
        find.byKey(const Key('connect-scan')),
        200,
        scrollable: find.byType(Scrollable).first,
      );
      expect(find.byKey(const Key('connect-scan')), findsOneWidget);
    });
  });
}
