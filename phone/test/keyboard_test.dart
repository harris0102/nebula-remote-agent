/// The keyboard, the two system keys, and the layouts they have to survive.
///
/// This file exists because the keyboard has gone missing before and nothing caught it.
/// The controls were reported as present, the source contained them, and they still were
/// not usable — so these tests deliberately assert three separate things rather than one:
///
///   1. **The controls exist** in both orientations, hidden and shown.
///   2. **They send the right protocol values.** `input.key` carries a NAME the agent
///      validates against a fixed vocabulary, so "the button is there" and "the button
///      does something" are genuinely different claims. `escape` versus `esc` is the case
///      that shipped: pynput has no `escape`, and the key raised inside an executor.
///   3. **Nothing overflows.** The panel is an overlay over the video in both
///      orientations, at the narrow and short sizes where a `Row` of eight keys or six
///      app-bar actions runs out of room.
library;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/input/keyboard.dart';
import 'package:nebula_phone/input/keys.dart';
import 'package:nebula_phone/input/pointer_settings.dart';
import 'package:nebula_phone/transport/control_socket.dart';
import 'package:nebula_phone/ui/app_bar.dart';
import 'package:nebula_phone/ui/paired_view.dart';
import 'package:nebula_phone/ui/screen_fit.dart';
import 'package:nebula_phone/ui/theme.dart';

/// One recorded `input.key`.
typedef _Key = ({String key, List<String> mods});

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

/// Fails if any widget in the tree reported a layout overflow.
void _expectNoOverflow(WidgetTester tester) {
  expect(tester.takeException(), isNull);
}

Future<void> _pumpPaired(
  WidgetTester tester, {
  required Size size,
  required bool keyboardVisible,
  VoidCallback? onWindowsKey,
  VoidCallback? onAltTab,
  VoidCallback? onToggleKeyboard,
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
          keyboardVisible: keyboardVisible,
          fit: ScreenFit.contain,
          onHoldStart: noop,
          onHoldEnd: noop,
          onHoldCancel: noop,
          onToggleKeyboard: onToggleKeyboard ?? noop,
          onToggleFit: noop,
          onCancelCommand: noop,
          onStop: noop,
          onWindowsKey: onWindowsKey ?? noop,
          onAltTab: onAltTab ?? noop,
          onOpenSettings: noop,
          onDismissNotification: (_) {},
          onTogglePointerMode: noop,
          onRefresh: noop,
        ),
      ),
    ),
  );
  await tester.pump();
}

Future<void> _pumpBar(
  WidgetTester tester, {
  required Size size,
  bool keyboardVisible = false,
  VoidCallback? onToggleKeyboard,
  VoidCallback? onWindowsKey,
  VoidCallback? onAltTab,
  VoidCallback? onStop,
}) async {
  await _sized(tester, size);
  void noop() {}
  await tester.pumpWidget(
    MaterialApp(
      theme: buildNebulaTheme(),
      home: Scaffold(
        appBar: NebulaAppBar(
          paired: true,
          activity: AgentActivity.idle,
          detail: 'TEST-LAPTOP',
          keyboardVisible: keyboardVisible,
          pointerMode: PointerMode.trackpad,
          onToggleKeyboard: onToggleKeyboard ?? noop,
          onTogglePointerMode: noop,
          onRefresh: noop,
          onWindowsKey: onWindowsKey ?? noop,
          onAltTab: onAltTab ?? noop,
          onOpenSettings: noop,
          onStop: onStop ?? noop,
        ),
        body: const SizedBox.expand(),
      ),
    ),
  );
  await tester.pump();
}

const _portrait = Size(390, 844);
const _narrowPortrait = Size(320, 640);
const _landscape = Size(844, 390);
const _shortLandscape = Size(960, 340);

void main() {
  group('the keyboard panel sends the right protocol values', () {
    late List<_Key> keys;
    late List<String> texts;

    Future<void> pump(WidgetTester tester) async {
      keys = [];
      texts = [];
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: KeyboardPanel(
              onText: texts.add,
              onKey: (key, {mods = const []}) => keys.add((key: key, mods: mods)),
            ),
          ),
        ),
      );
    }

    testWidgets('escape sends "esc", not "escape"', (tester) async {
      // The regression that shipped. pynput's enum has no `escape` member, so the agent
      // resolved the name to nothing and raised inside an executor — a button that looked
      // right at every layer and did nothing on the laptop.
      await pump(tester);
      await tester.tap(find.byKey(const Key('key-Esc')));
      expect(keys.single.key, NebulaKeys.esc);
      expect(keys.single.key, 'esc');
    });

    testWidgets('every dedicated key is present and sends its canonical name',
        (tester) async {
      await pump(tester);
      const expected = <String, String>{
        'key-Esc': 'esc',
        'key-Tab': 'tab',
        'key-⌫': 'backspace',
        'key-↵': 'enter',
        'key-←': 'left',
        'key-↑': 'up',
        'key-↓': 'down',
        'key-→': 'right',
      };
      for (final entry in expected.entries) {
        keys.clear();
        expect(find.byKey(Key(entry.key)), findsOneWidget,
            reason: '${entry.key} is missing from the panel');
        await tester.tap(find.byKey(Key(entry.key)));
        expect(keys.single.key, entry.value);
        expect(keys.single.mods, isEmpty);
      }
    });

    testWidgets('the four chords send ctrl plus a letter', (tester) async {
      await pump(tester);
      const expected = <String, String>{
        'key-Ctrl+C': 'c',
        'key-Ctrl+V': 'v',
        'key-Ctrl+A': 'a',
        'key-Ctrl+Z': 'z',
      };
      for (final entry in expected.entries) {
        keys.clear();
        expect(find.byKey(Key(entry.key)), findsOneWidget,
            reason: '${entry.key} is missing from the panel');
        await tester.tap(find.byKey(Key(entry.key)));
        expect(keys.single.key, entry.value);
        expect(keys.single.mods, [NebulaKeys.ctrl]);
      }
    });

    testWidgets('typing and sending clears the field', (tester) async {
      await pump(tester);
      await tester.enterText(
          find.byKey(const Key('keyboard-text-field')), 'hello laptop');
      await tester.tap(find.byKey(const Key('keyboard-send')));
      await tester.pump();
      expect(texts, ['hello laptop']);
      expect(
          tester.widget<TextField>(find.byKey(const Key('keyboard-text-field')))
              .controller!
              .text,
          isEmpty);
    });

    testWidgets('sending an empty field is a no-op, not an empty input.text',
        (tester) async {
      await pump(tester);
      await tester.tap(find.byKey(const Key('keyboard-send')));
      expect(texts, isEmpty);
    });

    testWidgets('the Windows key is deliberately NOT in the panel', (tester) async {
      // Its whole purpose is to get somewhere from wherever you are; requiring the
      // keyboard panel to be open first defeats it.
      await pump(tester);
      expect(find.byKey(const Key('key-Win')), findsNothing);
      expect(find.byIcon(Icons.window), findsNothing);
    });
  });

  group('characters go through input.text, and only through input.text', () {
    // The reported failure was "typing @ does nothing". The agent side of that is
    // measured in `agent/tests/test_input_characters.py` and, on a real desktop, in
    // `agent/scripts/live_text_check.py`; what is asserted here is the part only the
    // phone can get wrong — which channel a character leaves on.
    late List<_Key> keys;
    late List<String> texts;

    Future<void> pump(WidgetTester tester) async {
      keys = [];
      texts = [];
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: SingleChildScrollView(
              child: KeyboardPanel(
                onText: texts.add,
                onKey: (key, {mods = const []}) => keys.add((key: key, mods: mods)),
              ),
            ),
          ),
        ),
      );
      // The symbol row is collapsed by default — thirty buttons above the video is a lot
      // to pay for permanently — so open it.
      await tester.tap(find.byKey(const Key('keyboard-symbols-toggle')));
      await tester.pumpAndSettle();
    }

    testWidgets('every symbol button sends its character as text, never as a key name',
        (tester) async {
      await pump(tester);
      for (final character in symbolCharacters) {
        texts.clear();
        keys.clear();
        final button = find.byKey(Key('symbol-$character'));
        expect(button, findsOneWidget, reason: '$character is missing from the panel');
        await tester.ensureVisible(button);
        await tester.tap(button, warnIfMissed: false);
        await tester.pump();
        expect(texts, [character], reason: '$character did not go out as input.text');
        expect(keys, isEmpty,
            reason: '$character went out as a key name — see input/keyboard.dart');
      }
    });

    testWidgets('the at sign specifically — the character from the bug report',
        (tester) async {
      await pump(tester);
      await tester.ensureVisible(find.byKey(const Key('symbol-@')));
      await tester.tap(find.byKey(const Key('symbol-@')), warnIfMissed: false);
      await tester.pump();
      expect(texts, ['@']);
      expect(keys, isEmpty);
    });

    testWidgets('a typed email address goes out whole, at sign included', (tester) async {
      await pump(tester);
      await tester.enterText(
          find.byKey(const Key('keyboard-text-field')), 'test.user.60@example.com');
      await tester.tap(find.byKey(const Key('keyboard-send')));
      await tester.pump();
      expect(texts, ['test.user.60@example.com']);
      expect(keys, isEmpty);
    });

    testWidgets('a mixed blob of symbols survives the field verbatim', (tester) async {
      await pump(tester);
      const blob = r'''@#$%&*()_-+=[]{};:'"\|/<>?~` 0123456789''';
      await tester.enterText(find.byKey(const Key('keyboard-text-field')), blob);
      await tester.tap(find.byKey(const Key('keyboard-send')));
      await tester.pump();
      expect(texts, [blob]);
    });

    testWidgets('the field lets the phone keyboard transform nothing', (tester) async {
      // Every one of these is off for the same reason: this field's contents are an
      // address, a path or a command destined for another machine, and an IME that
      // "helps" by correcting, predicting, capitalising or swapping quotes is silently
      // editing a message the user believes they wrote. Nothing downstream could notice
      // — the agent types faithfully whatever it is handed.
      await pump(tester);
      final field = tester.widget<TextField>(find.byKey(const Key('keyboard-text-field')));
      expect(field.autocorrect, isFalse);
      expect(field.enableSuggestions, isFalse);
      expect(field.smartDashesType, SmartDashesType.disabled);
      expect(field.smartQuotesType, SmartQuotesType.disabled);
      expect(field.textCapitalization, TextCapitalization.none);
    });

    testWidgets('the chord buttons still send a LETTER as a key name', (tester) async {
      // The line that must not move in either direction. One character through
      // `input.key` is how a chord names its letter and stays legal; typing must not use
      // that channel, and this asserts the split holds from both sides.
      await pump(tester);
      await tester.tap(find.byKey(const Key('key-Ctrl+C')));
      await tester.pump();
      expect(keys.single.key, 'c');
      expect(texts, isEmpty);
    });

    testWidgets('the symbol row is collapsed until asked for', (tester) async {
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: SingleChildScrollView(
              child: KeyboardPanel(onText: (_) {}, onKey: (_, {mods = const []}) {}),
            ),
          ),
        ),
      );
      expect(find.byKey(const Key('symbol-@')), findsNothing);
      await tester.tap(find.byKey(const Key('keyboard-symbols-toggle')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('symbol-@')), findsOneWidget);
    });
  });

  group('the keyboard toggle — portrait', () {
    testWidgets('hidden by default, so it takes no space from the video',
        (tester) async {
      await _pumpPaired(tester, size: _portrait, keyboardVisible: false);
      expect(find.byType(KeyboardPanel), findsNothing);
      _expectNoOverflow(tester);
    });

    testWidgets('shown when toggled on, without overflowing', (tester) async {
      await _pumpPaired(tester, size: _portrait, keyboardVisible: true);
      expect(find.byType(KeyboardPanel), findsOneWidget);
      _expectNoOverflow(tester);
    });

    testWidgets('the toggle is in the app bar and reports its state', (tester) async {
      var toggled = 0;
      await _pumpBar(tester, size: _portrait, onToggleKeyboard: () => toggled++);
      final toggle = find.byKey(const Key('bar-keyboard-toggle'));
      expect(toggle, findsOneWidget);
      expect(find.byIcon(Icons.keyboard), findsOneWidget);
      await tester.tap(toggle);
      expect(toggled, 1);

      await _pumpBar(tester, size: _portrait, keyboardVisible: true);
      expect(find.byIcon(Icons.keyboard_hide), findsOneWidget,
          reason: 'the toggle should show it can be turned back off');
    });

    testWidgets('the panel does not cover the STOP button', (tester) async {
      // STOP is in the app bar, at the top; the panel is an overlay at the bottom. If
      // they ever end up in the same place, the panic button becomes untappable.
      await _pumpBar(tester, size: _portrait, keyboardVisible: true);
      final stop = tester.getRect(find.byKey(const Key('bar-stop')));
      expect(stop.top, lessThan(kToolbarHeight));
      _expectNoOverflow(tester);
    });

    testWidgets('seven actions and a title fit on a 320dp phone', (tester) async {
      // Was six. The pointer-mode toggle and the refresh joined the bar and the fit
      // toggle moved into the settings sheet to pay for them — see `ui/app_bar.dart` for
      // why fit was the one that gave way. Kept as a hard assertion because a bar that
      // overflows paints a yellow-and-black stripe across the top of the video.
      await _pumpBar(tester, size: _narrowPortrait);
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
      expect(find.byKey(const Key('bar-fit')), findsNothing,
          reason: 'fit moved to the settings sheet; the rail keeps its own button');
      _expectNoOverflow(tester);
    });
  });

  group('the keyboard toggle — landscape', () {
    testWidgets('hidden by default', (tester) async {
      await _pumpPaired(tester, size: _landscape, keyboardVisible: false);
      expect(find.byType(KeyboardPanel), findsNothing);
      _expectNoOverflow(tester);
    });

    testWidgets('shown when toggled on, without overflowing', (tester) async {
      await _pumpPaired(tester, size: _landscape, keyboardVisible: true);
      expect(find.byType(KeyboardPanel), findsOneWidget);
      _expectNoOverflow(tester);
    });

    testWidgets('the rail carries the toggle, since there is no app bar', (tester) async {
      var toggled = 0;
      await _pumpPaired(
        tester,
        size: _landscape,
        keyboardVisible: false,
        onToggleKeyboard: () => toggled++,
      );
      final toggle = find.byKey(const Key('rail-keyboard-toggle'));
      expect(toggle, findsOneWidget);
      await tester.tap(toggle);
      expect(toggled, 1);
    });

    testWidgets('the open panel stops short of the rail, so STOP stays tappable',
        (tester) async {
      await _pumpPaired(tester, size: _landscape, keyboardVisible: true);
      final panel = tester.getRect(find.byType(KeyboardPanel));
      final rail = tester.getRect(find.byType(PairedView));
      expect(panel.right, lessThanOrEqualTo(rail.right - railWidth + 1),
          reason: 'the keyboard overlapped the control rail');
      _expectNoOverflow(tester);
    });

    testWidgets('a short landscape window fits the rail and the open keyboard',
        (tester) async {
      // 960x340 is the case that overflowed the rail before it was made scrollable, and
      // the rail is two buttons taller now.
      await _pumpPaired(tester, size: _shortLandscape, keyboardVisible: true);
      _expectNoOverflow(tester);
      expect(find.byType(KeyboardPanel), findsOneWidget);
      expect(find.byKey(const Key('rail-windows-key')), findsOneWidget);
    });
  });

  group('the Windows key and Alt+Tab are independently reachable', () {
    testWidgets('both are in the portrait app bar', (tester) async {
      var windows = 0;
      var altTab = 0;
      await _pumpBar(
        tester,
        size: _portrait,
        onWindowsKey: () => windows++,
        onAltTab: () => altTab++,
      );
      await tester.tap(find.byKey(const Key('bar-windows-key')));
      await tester.tap(find.byKey(const Key('bar-alt-tab')));
      expect(windows, 1);
      expect(altTab, 1);
    });

    testWidgets('both are in the landscape rail', (tester) async {
      var windows = 0;
      var altTab = 0;
      await _pumpPaired(
        tester,
        size: _landscape,
        keyboardVisible: false,
        onWindowsKey: () => windows++,
        onAltTab: () => altTab++,
      );
      await tester.tap(find.byKey(const Key('rail-windows-key')));
      await tester.tap(find.byKey(const Key('rail-alt-tab')));
      expect(windows, 1);
      expect(altTab, 1);
    });

    testWidgets('they work with the keyboard CLOSED — the whole point', (tester) async {
      var windows = 0;
      await _pumpBar(
        tester,
        size: _portrait,
        keyboardVisible: false,
        onWindowsKey: () => windows++,
      );
      await tester.tap(find.byKey(const Key('bar-windows-key')));
      expect(windows, 1);
    });
  });

  group('the key names these buttons stand for', () {
    test('the Windows key is pynput\'s "cmd"', () {
      // Not "win". pynput calls the Windows/Command/Super key `cmd` on every OS, and the
      // agent resolves names by attribute lookup on that enum.
      expect(NebulaKeys.windows, 'cmd');
    });

    test('Alt+Tab is tab with an alt modifier', () {
      expect(NebulaKeys.tab, 'tab');
      expect(NebulaKeys.alt, 'alt');
    });
  });
}
