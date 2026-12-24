/// Tests for the cosmic background — mostly about it being CHEAP.
///
/// A background that looks good and costs 15% of every frame makes the actual product
/// (a live screen stream at up to 15fps) worse. The properties that keep it affordable
/// are invisible on screen and easy to regress, so they are pinned here:
///
///   * ticking must not rebuild widgets — the painter is driven by `repaint:`, not by
///     `setState`, so an animating background does not mark the whole screen dirty;
///   * it must stop when it cannot be seen;
///   * reduced motion must schedule nothing at all.
library;

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/ui/starfield.dart';
import 'package:nebula_phone/ui/theme.dart';

class _RebuildCounter extends StatefulWidget {
  const _RebuildCounter({required this.onBuild});

  final VoidCallback onBuild;

  @override
  State<_RebuildCounter> createState() => _RebuildCounterState();
}

class _RebuildCounterState extends State<_RebuildCounter> {
  @override
  Widget build(BuildContext context) {
    widget.onBuild();
    return const SizedBox.expand();
  }
}

void main() {
  group('the animation does not rebuild the widget tree', () {
    testWidgets('a child builds once, however many frames pass', (tester) async {
      var builds = 0;
      await tester.pumpWidget(MaterialApp(
        home: NebulaBackground(
          activity: AgentActivity.thinking,
          child: _RebuildCounter(onBuild: () => builds++),
        ),
      ));
      final afterFirstFrame = builds;

      for (var i = 0; i < 20; i++) {
        await tester.pump(const Duration(milliseconds: 16));
      }

      expect(builds, afterFirstFrame,
          reason: 'the starfield is rebuilding its subtree every frame — it should be '
              'repainting through `repaint:` instead');
    });

    testWidgets('the painter sits behind a RepaintBoundary', (tester) async {
      // Without one, its repaints dirty whatever it shares a layer with — including the
      // video.
      await tester.pumpWidget(const MaterialApp(home: NebulaBackground()));
      expect(find.byType(RepaintBoundary), findsWidgets);
    });
  });

  group('it stops when it cannot be seen', () {
    testWidgets('paused schedules no animation', (tester) async {
      await tester.pumpWidget(const MaterialApp(
        home: NebulaBackground(paused: true, child: SizedBox.expand()),
      ));
      // `pumpAndSettle` completes only if nothing is scheduling further frames.
      await tester.pumpAndSettle(const Duration(milliseconds: 100));
    });

    testWidgets('reduced motion schedules no animation', (tester) async {
      await tester.pumpWidget(const MaterialApp(
        home: NebulaBackground(reducedMotion: true, child: SizedBox.expand()),
      ));
      await tester.pumpAndSettle(const Duration(milliseconds: 100));
    });

    testWidgets('reduced motion still paints a sky', (tester) async {
      await tester.pumpWidget(const MaterialApp(
        home: NebulaBackground(reducedMotion: true, child: SizedBox.expand()),
      ));
      expect(find.byType(CustomPaint), findsWidgets);
      expect(tester.takeException(), isNull);
    });
  });

  group('it reacts to what the agent is doing', () {
    test('each activity has its own energy, and listening is the liveliest', () {
      expect(AgentActivity.listening.energy, greaterThan(AgentActivity.idle.energy));
      expect(AgentActivity.thinking.energy, greaterThan(AgentActivity.idle.energy));
      expect(AgentActivity.stopped.energy, lessThan(AgentActivity.idle.energy));
      expect(AgentActivity.listening.energy,
          greaterThanOrEqualTo(AgentActivity.thinking.energy));
    });

    test('every activity has a colour and a label', () {
      for (final activity in AgentActivity.values) {
        expect(activity.label, isNotEmpty);
        expect(activity.color, isNotNull);
      }
    });

    test('only a command in flight counts as busy', () {
      expect(AgentActivity.thinking.isBusy, isTrue);
      expect(AgentActivity.working.isBusy, isTrue);
      expect(AgentActivity.idle.isBusy, isFalse);
      expect(AgentActivity.listening.isBusy, isFalse,
          reason: 'recording is not a command to cancel — releasing the mic is');
    });

    test('agent status strings map onto activities', () {
      expect(AgentActivity.fromStatus('thinking'), AgentActivity.thinking);
      expect(AgentActivity.fromStatus('running_tool'), AgentActivity.working);
      expect(AgentActivity.fromStatus('stopped'), AgentActivity.stopped);
      // An unknown state must not throw — the agent may learn new ones first.
      expect(AgentActivity.fromStatus('something-new'), AgentActivity.idle);
    });

    testWidgets('a nudge is survivable at any time', (tester) async {
      final key = GlobalKey<NebulaBackgroundState>();
      await tester.pumpWidget(MaterialApp(
        home: NebulaBackground(key: key, child: const SizedBox.expand()),
      ));
      key.currentState!.nudge();
      key.currentState!.nudge(1.5);
      await tester.pump(const Duration(milliseconds: 32));
      expect(tester.takeException(), isNull);
    });

    testWidgets('changing activity mid-flight does not throw', (tester) async {
      for (final activity in AgentActivity.values) {
        await tester.pumpWidget(MaterialApp(
          home: NebulaBackground(activity: activity, child: const SizedBox.expand()),
        ));
        await tester.pump(const Duration(milliseconds: 16));
      }
      expect(tester.takeException(), isNull);
    });
  });

  group('it survives being resized', () {
    testWidgets('a rotation rebuilds the field without error', (tester) async {
      await tester.binding.setSurfaceSize(const Size(400, 800));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      await tester.pumpWidget(const MaterialApp(
        home: NebulaBackground(child: SizedBox.expand()),
      ));
      await tester.pump(const Duration(milliseconds: 16));

      await tester.binding.setSurfaceSize(const Size(800, 400));
      await tester.pumpWidget(const MaterialApp(
        home: NebulaBackground(child: SizedBox.expand()),
      ));
      await tester.pump(const Duration(milliseconds: 16));
      expect(tester.takeException(), isNull);
    });
  });
}
