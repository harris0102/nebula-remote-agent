/// How the pointer behaves: which MODE the touch surface is in, plus the trackpad's
/// feel (sensitivity and an optional mild acceleration curve).
///
/// Owned by [ui/home.dart] and threaded down into [Touchpad].
///
/// **What persists and what doesn't, and why they differ.** [mode] is written to disk
/// (`PointerModeStore`); [sensitivity] and [accelerationEnabled] are not. That is not an
/// oversight. The mode is a decision about how the app WORKS — someone who wants direct
/// touch wants it every time they open Nebula, and having to re-pick it is the kind of
/// small friction that makes a feature feel unfinished. Sensitivity is a dial you nudge
/// while you are using it, and its default is deliberately a reasonable one.
library;

/// The two ways a finger can drive the laptop's pointer.
///
/// Both exist because neither is right for every moment, and the trade between them is
/// real rather than a preference:
///
///   * [trackpad] moves the cursor by RELATIVE deltas, exactly like a laptop's own
///     trackpad. Nothing is hidden — your finger is never on top of the thing you are
///     aiming at — and it is precise, because a small movement can be scaled. It costs
///     you a swipe to get across the screen.
///   * [direct] is absolute: you touch a point on the video and the cursor goes there.
///     One tap crosses the whole desktop, which is far quicker for "click that button
///     over there" — and the price is exactly the thing trackpad mode avoids, that your
///     fingertip covers a target roughly a centimetre wide on a screen showing a desktop
///     scaled down by five or more.
///
/// Trackpad stays the default because the failure mode of direct mode (clicking the wrong
/// thing you could not see) is worse than the failure mode of trackpad mode (a second
/// swipe). The toggle is one tap away in both orientations, because which one is right
/// changes several times in a session.
enum PointerMode {
  trackpad,
  direct;

  PointerMode get toggled =>
      this == PointerMode.trackpad ? PointerMode.direct : PointerMode.trackpad;

  /// Short enough for a status chip over the video.
  String get label => this == PointerMode.trackpad ? 'Trackpad' : 'Direct';

  /// The one sentence that says what a touch will do.
  String get description => this == PointerMode.trackpad
      ? 'Drag anywhere to move the cursor'
      : 'Tap the screen where you want to click';

  /// What tapping the toggle would switch TO — the tooltip on the button, so the control
  /// says what it does rather than what is already true.
  String get switchTo => this == PointerMode.trackpad
      ? 'Switch to direct touch — tap where you want to click'
      : 'Switch to trackpad — drag to move the cursor';

  /// The value written to disk. A NAME, not an index: adding a third mode later must not
  /// silently reinterpret everyone's stored setting.
  String get storageValue => name;

  static PointerMode fromStorage(String? raw) => PointerMode.values.firstWhere(
        (mode) => mode.storageValue == raw,
        orElse: () => PointerMode.trackpad,
      );
}

class PointerSettings {
  /// Which mode the touch surface is in. See [PointerMode].
  final PointerMode mode;

  /// Multiplies every raw movement delta before it's converted to a
  /// normalized dx/dy and sent. 1.0 = raw finger movement 1:1 (in logical
  /// pixels) with the laptop screen fraction moved; most people want more
  /// than that on a phone-sized touch surface, hence the default > 1.0.
  ///
  /// Trackpad mode only — direct mode maps a touch to a position, so there is no delta
  /// to scale and no sensitivity to apply.
  final double sensitivity;

  /// Mild acceleration: a fast swipe travels further than a slow one, on
  /// top of the flat sensitivity multiplier. Subtle by design — see
  /// [applyPointerSensitivity] for the exact curve — and toggleable
  /// because acceleration is a "love it or hate it" trackpad preference.
  ///
  /// Trackpad mode only, for the same reason as [sensitivity].
  final bool accelerationEnabled;

  const PointerSettings({
    this.mode = PointerMode.trackpad,
    this.sensitivity = 1.5,
    this.accelerationEnabled = true,
  });

  static const double minSensitivity = 0.5;
  static const double maxSensitivity = 3.0;

  bool get isDirect => mode == PointerMode.direct;

  PointerSettings copyWith({
    PointerMode? mode,
    double? sensitivity,
    bool? accelerationEnabled,
  }) {
    return PointerSettings(
      mode: mode ?? this.mode,
      sensitivity: sensitivity ?? this.sensitivity,
      accelerationEnabled: accelerationEnabled ?? this.accelerationEnabled,
    );
  }
}
