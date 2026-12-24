/// Tests for staying connected, and for the honesty about when that is impossible.
///
/// The backoff is easy to get subtly wrong in ways that only show up as either a
/// hammered agent or a phone that takes a minute to notice the network came back, so the
/// shape is pinned: growing, capped, jittered, and reset on success.
///
/// The address book that used to live here moved to `pairing/connection_store.dart` when
/// it grew a history and a reconnect credential; its tests moved with it, to
/// `connection_store_test.dart`.
library;

import 'dart:math';

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/service/connection_service.dart';
import 'package:nebula_phone/transport/reconnect.dart';

void main() {
  group('ReconnectPolicy', () {
    const policy = ReconnectPolicy(
      initial: Duration(seconds: 1),
      maximum: Duration(seconds: 30),
      factor: 2.0,
      jitter: 0.0, // deterministic for the shape assertions
    );

    test('the first attempt waits about the initial delay', () {
      expect(policy.delayFor(1).inMilliseconds, 1000);
    });

    test('it grows exponentially', () {
      expect(policy.delayFor(2).inMilliseconds, 2000);
      expect(policy.delayFor(3).inMilliseconds, 4000);
      expect(policy.delayFor(4).inMilliseconds, 8000);
    });

    test('it is capped, so a long outage does not become a half-hour wait', () {
      for (final attempt in [8, 12, 40, 500]) {
        expect(policy.delayFor(attempt).inSeconds, lessThanOrEqualTo(30));
      }
    });

    test('attempt zero is immediate', () {
      expect(policy.delayFor(0), Duration.zero);
    });

    test('jitter spreads the retries', () {
      // Without jitter a phone waking from doze retries on exactly the same schedule
      // every time, which turns one agent-side hiccup into synchronised hammering.
      const jittered = ReconnectPolicy(jitter: 0.5);
      final random = Random(1);
      final delays = {
        for (var i = 0; i < 20; i++) jittered.delayFor(3, random: random).inMilliseconds,
      };
      expect(delays.length, greaterThan(1), reason: 'every retry waited the same time');
    });

    test('jitter never exceeds the cap', () {
      const jittered = ReconnectPolicy(jitter: 0.9, maximum: Duration(seconds: 10));
      final random = Random(7);
      for (var i = 0; i < 200; i++) {
        expect(jittered.delayFor(10, random: random).inMilliseconds,
            lessThanOrEqualTo(10000));
      }
    });
  });

  group('the service notification says something useful', () {
    test('connected names the computer', () {
      final text = ConnectionService.describe(
          connected: true, agentName: 'TEST-LAPTOP', videoPaused: false);
      expect(text, contains('TEST-LAPTOP'));
    });

    test('idle mode is visible, so the paused screen is not a mystery', () {
      final text = ConnectionService.describe(
          connected: true, agentName: 'TEST-LAPTOP', videoPaused: true);
      expect(text, contains('paused'));
      expect(text.toLowerCase(), contains('battery'));
    });

    test('disconnected says what it is doing about it', () {
      final text =
          ConnectionService.describe(connected: false, agentName: '', videoPaused: false);
      expect(text.toLowerCase(), contains('reconnecting'));
    });

    test('an unnamed agent still reads as a sentence', () {
      final text =
          ConnectionService.describe(connected: true, agentName: '', videoPaused: false);
      expect(text, contains('your computer'));
    });
  });
}
