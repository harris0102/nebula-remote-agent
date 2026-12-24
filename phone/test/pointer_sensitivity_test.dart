/// Unit tests for the relative-movement math: sensitivity scaling and the
/// mild speed-based acceleration curve, pure and widget-free.
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/input/pointer_settings.dart';
import 'package:nebula_phone/input/touchpad.dart';

void main() {
  group('applyPointerSensitivity — flat sensitivity (acceleration off)', () {
    test('1.0x sensitivity leaves the raw delta unchanged', () {
      const settings = PointerSettings(sensitivity: 1.0, accelerationEnabled: false);
      final result = applyPointerSensitivity(
        const Offset(10, -6),
        const Duration(milliseconds: 16),
        settings,
      );
      expect(result.dx, closeTo(10, 1e-9));
      expect(result.dy, closeTo(-6, 1e-9));
    });

    test('2.0x sensitivity exactly doubles the delta', () {
      const settings = PointerSettings(sensitivity: 2.0, accelerationEnabled: false);
      final result = applyPointerSensitivity(
        const Offset(10, -6),
        const Duration(milliseconds: 16),
        settings,
      );
      expect(result.dx, closeTo(20, 1e-9));
      expect(result.dy, closeTo(-12, 1e-9));
    });

    test('0.5x sensitivity halves the delta', () {
      const settings = PointerSettings(sensitivity: 0.5, accelerationEnabled: false);
      final result = applyPointerSensitivity(
        const Offset(10, 10),
        const Duration(milliseconds: 16),
        settings,
      );
      expect(result.dx, closeTo(5, 1e-9));
      expect(result.dy, closeTo(5, 1e-9));
    });

    test('acceleration disabled ignores speed entirely — same result at any dt', () {
      const settings = PointerSettings(sensitivity: 1.5, accelerationEnabled: false);
      final slow = applyPointerSensitivity(
        const Offset(10, 0),
        const Duration(milliseconds: 200), // slow
        settings,
      );
      final fast = applyPointerSensitivity(
        const Offset(10, 0),
        const Duration(milliseconds: 2), // fast
        settings,
      );
      expect(slow.dx, closeTo(fast.dx, 1e-9));
    });
  });

  group('applyPointerSensitivity — mild acceleration', () {
    test('a fast swipe travels further than a slow one for the same raw delta', () {
      const settings = PointerSettings(sensitivity: 1.0, accelerationEnabled: true);
      // Same 50px raw delta, very different elapsed time -> very different speed.
      final slow = applyPointerSensitivity(
        const Offset(50, 0),
        const Duration(milliseconds: 500), // 100 px/s
        settings,
      );
      final fast = applyPointerSensitivity(
        const Offset(50, 0),
        const Duration(milliseconds: 5), // 10,000 px/s
        settings,
      );
      expect(fast.dx, greaterThan(slow.dx));
    });

    test('acceleration is subtle: even a very fast swipe caps around +60%', () {
      const settings = PointerSettings(sensitivity: 1.0, accelerationEnabled: true);
      final result = applyPointerSensitivity(
        const Offset(1000, 0),
        const Duration(milliseconds: 1), // absurdly fast
        settings,
      );
      // Base delta is 1000; the documented cap is +60% (i.e. at most 1600).
      expect(result.dx, lessThanOrEqualTo(1600.5));
      expect(result.dx, greaterThan(1000)); // but it IS boosted at high speed
    });

    test('slow deliberate movement gets negligible acceleration boost', () {
      const settings = PointerSettings(sensitivity: 1.0, accelerationEnabled: true);
      final result = applyPointerSensitivity(
        const Offset(10, 0),
        const Duration(milliseconds: 200), // 50 px/s — well below the curve's range
        settings,
      );
      expect(result.dx, closeTo(10, 0.5));
    });

    test('zero elapsed time does not divide by zero or throw — acceleration just skips', () {
      const settings = PointerSettings(sensitivity: 1.0, accelerationEnabled: true);
      final result = applyPointerSensitivity(const Offset(10, 10), Duration.zero, settings);
      expect(result.dx, closeTo(10, 1e-9));
      expect(result.dy, closeTo(10, 1e-9));
    });
  });
}
