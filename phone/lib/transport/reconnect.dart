/// Staying connected — and being honest about when that is impossible.
///
/// The control channel is one WebSocket, and a phone drops it constantly: the screen
/// turns off, the app is switched away from, Wi-Fi hands over to cellular, a tunnel
/// hiccups. Before this, every one of those meant "disconnected, go and scan a QR again",
/// which is the wrong answer to almost all of them.
///
/// Two pieces, and the split matters because only one of them can always work:
///
///   * **[ReconnectPolicy]** — when to try again and how long to wait. Exponential
///     backoff with jitter, capped, and reset on a successful pairing. Pure and
///     testable; it holds no socket.
///   * **`pairing/connection_store.dart`** — remembering WHICH agents this phone has
///     talked to, so a reconnect does not need the user. It used to live here as a
///     single-slot `PairingStore`; it moved next to the QR parsing when it grew a history
///     and a reconnect credential, because that is what it is about. The honesty it
///     carries is unchanged and still load-bearing: a stored address is only good while
///     the same agent process keeps running, and the UI says so rather than retrying
///     forever against a hostname that no longer exists.
library;

import 'dart:math';

/// How long to wait before reconnect attempt [attempt] (1-based).
///
/// Exponential with a cap and ±20% jitter. The jitter is not decoration: without it a
/// phone that wakes from doze retries on exactly the same schedule every time, which
/// turns a transient agent-side problem into a synchronised hammering.
class ReconnectPolicy {
  const ReconnectPolicy({
    this.initial = const Duration(seconds: 1),
    this.maximum = const Duration(seconds: 30),
    this.factor = 2.0,
    this.jitter = 0.2,
  });

  final Duration initial;
  final Duration maximum;
  final double factor;
  final double jitter;

  Duration delayFor(int attempt, {Random? random}) {
    if (attempt < 1) return Duration.zero;
    final raw = initial.inMilliseconds * pow(factor, attempt - 1);
    final capped = min(raw.toDouble(), maximum.inMilliseconds.toDouble());
    final rng = random ?? Random();
    final spread = capped * jitter;
    final jittered = capped - spread + rng.nextDouble() * spread * 2;
    return Duration(milliseconds: jittered.round().clamp(0, maximum.inMilliseconds));
  }
}
