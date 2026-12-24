/// The gesture surface over the screen-view image, in both of its modes.
///
/// ## Two modes, one recognizer
///
/// The gesture state machine below is mode-independent on purpose: a tap is a tap, a
/// long press is a right click, and two fingers scroll, whichever mode you are in. What
/// the mode changes is only what a recognized gesture *reports*:
///
/// | gesture | trackpad (default) | direct touch |
/// |---|---|---|
/// | move | `input.mouse_move_rel` by the scaled delta | `input.mouse_move` to the touched point |
/// | tap | click at the cursor's current position | `input.mouse_click` at the touched point |
/// | double tap | double click where the cursor is | move there, then double click |
/// | long press | right click where the cursor is | right click at the touched point |
/// | two-finger tap | right click | right click at the two fingers' centre |
/// | two-finger drag | scroll | move to the fingers' centre, then scroll |
/// | double-tap-hold + move | button held, relative moves | button held, absolute moves |
///
/// Keeping ONE recognizer for both is what stops the modes drifting apart. The
/// alternative — a second widget for direct mode — would have meant two long-press
/// timeouts, two double-tap windows and two definitions of "moved far enough to not be a
/// tap", and the second copy would have been the one nobody noticed was wrong.
///
/// ## Why trackpad exists at all, and why it is still the default
///
/// Touching the screen and jumping the cursor to that exact spot is the obvious design
/// and it has a real cost on a phone: your finger covers the very thing you are aiming
/// at, on a view where the whole desktop has been scaled down by a factor of five or
/// more. Relative movement avoids that entirely and lets a small movement be scaled for
/// precision. Direct touch buys something trackpad mode cannot — crossing the desktop in
/// one tap — which is worth having when you know exactly where you are going and can see
/// it. Neither is right for every moment, which is why the toggle is one tap away rather
/// than in a settings screen.
///
/// ## Mapping a touch to the laptop's screen
///
/// Direct mode has to answer a question trackpad mode never asks: which pixel of the
/// LAPTOP is under this finger? The touch surface is not the picture — the picture is
/// letterboxed or cropped inside it according to [ScreenFit] — so the mapping goes
/// through `ui/screen_fit.dart`'s [imageRect], the same function that keeps the cursor
/// overlay glued to the right pixel. Without that, every touch in `contain` mode would be
/// offset by the letterbox bars, and every touch in `cover` mode by the crop.
///
/// Built on the raw pointer API ([Listener]) rather than [GestureDetector] because
/// reliably telling these apart — especially disambiguating single-finger vs. two-finger,
/// and tap vs. drag vs. long-press — needs custom multi-pointer bookkeeping that
/// Flutter's built-in recognizers don't cleanly provide together.
///
/// Pinch-to-zoom is intentionally NOT implemented: reliably telling a two-finger PINCH
/// apart from a two-finger DRAG (scroll) and a two-finger TAP (right click) in the same
/// raw-pointer recognizer meaningfully raises the risk of misfires across all three — and
/// misfiring the common ones to add an exotic one is the wrong trade for a remote-control
/// tool. Skipped, not attempted.
library;

import 'dart:async';
import 'dart:developer' as developer;

import 'package:flutter/foundation.dart';
import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../ui/screen_fit.dart';
import 'pointer_settings.dart';

const _logName = 'input.touchpad';

enum _SingleKind { none, plain, secondOfDoubleTap }

/// Scales a raw pixel movement delta by [settings]'s sensitivity multiplier
/// and, if enabled, a subtle speed-based acceleration curve: up to +60%
/// extra at high swipe speed (~2500 logical px/s and above), negligible for
/// slow, deliberate movement. Kept mild deliberately — real trackpads that
/// over-accelerate feel unusable, and acceleration is toggleable for anyone
/// who'd rather have flat, predictable sensitivity-only scaling.
///
/// Trackpad mode only: direct mode reports a position, and a position has no delta to
/// scale. Applying sensitivity there would mean the cursor landing somewhere other than
/// where the finger is, which is the one thing direct mode promises not to do.
///
/// A standalone pure function (not a method) specifically so the math is
/// unit-testable without pumping a widget — see test/touchpad_gesture_test.dart.
Offset applyPointerSensitivity(Offset rawPxDelta, Duration dt, PointerSettings settings) {
  var mult = settings.sensitivity;
  if (settings.accelerationEnabled && dt > Duration.zero) {
    final speed = rawPxDelta.distance / (dt.inMicroseconds / 1e6);
    final accel = (speed / 2500.0).clamp(0.0, 1.0) * 0.6;
    mult *= 1.0 + accel;
  }
  return rawPxDelta * mult;
}

/// Where a touch at [local] inside a [viewport] lands on the laptop's screen, as
/// normalized 0..1 coordinates — or null if the geometry isn't known yet.
///
/// [imageAspect] is the aspect ratio of the frames actually arriving, which is what makes
/// this correct rather than approximately correct: the touch surface fills its box, the
/// picture does not, and the difference is exactly the letterbox bars (under
/// [ScreenFit.contain]) or the cropped-off edges (under [ScreenFit.cover]).
///
/// Clamped, because under `cover` a touch on a cropped-away edge maps outside 0..1 and
/// the honest answer there is "the nearest point that is on the screen" — the protocol
/// bounds absolute coordinates to 0..1 and the agent would reject anything else.
///
/// Pure, so the whole mapping is testable at arbitrary sizes and both fits with no
/// widget, no frames and no socket — see test/pointer_mode_test.dart.
Offset? normalizedTouchPoint(
  Offset local,
  Size viewport,
  double? imageAspect,
  ScreenFit fit,
) {
  if (viewport.width <= 0 || viewport.height <= 0) return null;
  // No frame has arrived yet, so the only aspect we know is the box's own. That maps the
  // touch surface 1:1, which is the best available guess and never worse than refusing to
  // move at all.
  final aspect = (imageAspect == null || imageAspect <= 0)
      ? viewport.width / viewport.height
      : imageAspect;
  final rect = imageRect(viewport, aspect, fit);
  if (rect.width <= 0 || rect.height <= 0) return null;
  return Offset(
    ((local.dx - rect.left) / rect.width).clamp(0.0, 1.0),
    ((local.dy - rect.top) / rect.height).clamp(0.0, 1.0),
  );
}

class Touchpad extends StatefulWidget {
  final Widget child;
  final PointerSettings settings;

  /// How the picture is fitted inside this surface. Needed only by direct mode, and only
  /// to map a touch — see [normalizedTouchPoint].
  final ScreenFit fit;

  /// The pixel size of the frames currently arriving, published by [ScreenView]. Null
  /// until the first frame decodes. A [ValueListenable] rather than a plain field so a
  /// resolution change (the laptop's display switching, a second monitor) is picked up
  /// without threading a rebuild through every widget in between.
  final ValueListenable<Size?>? videoSize;

  /// Fired by the soft refresh. Drops any gesture in flight, including a held drag —
  /// see [_handleRefresh] for why it does NOT send a matching mouse-up.
  final Listenable? refreshSignal;

  // ---- trackpad mode ----
  final void Function(double dx, double dy) onMoveRelative;
  final VoidCallback onLeftClick;
  final VoidCallback onRightClick;

  // ---- direct mode ----
  final void Function(double x, double y) onMoveAbsolute;
  final void Function(String button, double x, double y) onClickAbsolute;

  // ---- both ----
  final VoidCallback onDoubleClick;
  final VoidCallback onDragStart;
  final VoidCallback onDragEnd;
  final void Function(double dx, double dy) onScroll;

  const Touchpad({
    super.key,
    required this.child,
    required this.settings,
    required this.onMoveRelative,
    required this.onLeftClick,
    required this.onDoubleClick,
    required this.onRightClick,
    required this.onDragStart,
    required this.onDragEnd,
    required this.onScroll,
    required this.onMoveAbsolute,
    required this.onClickAbsolute,
    this.fit = ScreenFit.contain,
    this.videoSize,
    this.refreshSignal,
  });

  @override
  State<Touchpad> createState() => TouchpadState();
}

@visibleForTesting
class TouchpadState extends State<Touchpad> {
  final GlobalKey boxKey = GlobalKey();

  // Every currently-down pointer's latest global position.
  final Map<int, Offset> _pointers = {};

  // ---- single-finger state ----
  int? _singlePointerId;
  _SingleKind _singleKind = _SingleKind.none;
  Offset _singleDownPos = Offset.zero;

  /// The down position already mapped to the laptop's screen. Captured at touch-down
  /// rather than recomputed at tap-resolution time because a tap is only RESOLVED up to
  /// [kDoubleTapTimeout] later — by which point the finger is long gone and, under
  /// `cover`, the geometry may have changed with a rotation.
  Offset? _singleDownNormalized;

  bool _singleMoved = false;
  bool _dragButtonHeld = false;
  Timer? _longPressTimer;

  // Pending "was that a single tap, or the first half of a double-tap?"
  // window — spans a full down→up→(timeout or second-down) cycle, so it
  // outlives the pointer that started it.
  bool _awaitingSecondTap = false;
  Offset _firstTapPos = Offset.zero;
  Duration _firstTapUpAt = Duration.zero;
  Timer? _doubleTapTimer;

  // Once a second finger touches during a gesture "session" (first finger
  // down → all fingers up), single-finger interpretation is fully disabled
  // until every finger lifts — a second touch changes what's happening.
  bool _multiTouchConsumed = false;

  // ---- two-finger state ----
  bool _twoFingerActive = false;
  bool _twoFingerMoved = false;
  List<int> _twoFingerIds = const [];
  Map<int, Offset> _twoFingerDownPos = const {};
  Offset? _twoFingerLastAvg;

  // ---- shared movement accumulation + throttling ----
  // Trackpad mode accumulates raw pixel DELTAS between flushes so throttling never loses
  // distance. Direct mode keeps only the latest POSITION, because an intermediate
  // position that is never sent is not lost information — the next one supersedes it.
  //
  // That difference is why the two modes need the throttle to be clocked correctly rather
  // than approximately. Coalescing costs trackpad mode nothing (the accumulated delta
  // arrives in the next message either way), so a throttle that fires too rarely is
  // invisible there. In direct mode a suppressed position is simply never sent, and the
  // cursor sits where it was until the next flush — so "how often does this actually
  // flush" is a question with a visible answer, and it has to be measurable.
  Offset _moveAccum = Offset.zero;
  Offset? _absPending;
  Offset _scrollAccum = Offset.zero;

  /// When the last flush happened, in POINTER-EVENT time rather than wall-clock time.
  ///
  /// `PointerEvent.timeStamp` is when the platform says the touch happened, which is the
  /// right clock for pacing input for two reasons. On a device it is steadier than
  /// `DateTime.now()`: a GC pause or a slow frame shifts wall-clock relative to the input
  /// stream, and pacing against the drifted clock either drops a position or sends a
  /// burst. And in a widget test it is the ONLY clock that exists — `tester.pump(...)`
  /// advances Flutter's clock, not the wall, so a wall-clock throttle sees every
  /// synthesised move as simultaneous and coalesces the whole gesture into one flush.
  /// That is not a testing detail: it meant "does the cursor track continuously during a
  /// drag?" was a question no test could ask.
  Duration _lastFlushAt = Duration.zero;

  static const _flushInterval = Duration(milliseconds: 16); // ~60/s
  static const double _pixelsPerScrollStep = 40.0;

  bool get _direct => widget.settings.isDirect;

  @override
  void initState() {
    super.initState();
    widget.refreshSignal?.addListener(_handleRefresh);
  }

  @override
  void didUpdateWidget(covariant Touchpad oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.refreshSignal != widget.refreshSignal) {
      oldWidget.refreshSignal?.removeListener(_handleRefresh);
      widget.refreshSignal?.addListener(_handleRefresh);
    }
    if (oldWidget.settings.mode != widget.settings.mode) {
      // Switching mode mid-gesture would otherwise finish a trackpad drag as a direct-mode
      // one (or vice versa) and leave a button held with nothing tracking it.
      _abandonGesture(releaseDrag: true);
    }
  }

  Size? _boxSize() {
    final box = boxKey.currentContext?.findRenderObject() as RenderBox?;
    if (box == null || !box.hasSize) return null;
    final size = box.size;
    if (size.width <= 0 || size.height <= 0) return null;
    return size;
  }

  Offset? _normalizeDelta(Offset pxDelta) {
    final size = _boxSize();
    if (size == null) return null;
    return Offset(pxDelta.dx / size.width, pxDelta.dy / size.height);
  }

  double? _videoAspect() {
    final size = widget.videoSize?.value;
    if (size == null || size.width <= 0 || size.height <= 0) return null;
    return size.width / size.height;
  }

  /// A global touch position, as a point on the laptop's screen (0..1), or null if this
  /// surface has no geometry yet.
  Offset? _normalize(Offset globalPos) {
    final box = boxKey.currentContext?.findRenderObject() as RenderBox?;
    if (box == null || !box.hasSize) return null;
    return normalizedTouchPoint(
      box.globalToLocal(globalPos),
      box.size,
      _videoAspect(),
      widget.fit,
    );
  }

  Offset _averageOf(List<int> ids) {
    final pts = ids.map((id) => _pointers[id]).whereType<Offset>().toList();
    if (pts.isEmpty) return Offset.zero;
    var sum = Offset.zero;
    for (final p in pts) {
      sum += p;
    }
    return sum / pts.length.toDouble();
  }

  // ---------------------------------------------------------------------
  // The soft refresh
  // ---------------------------------------------------------------------

  /// Drops every gesture in flight, WITHOUT emitting the mouse-up a held drag would
  /// normally end with.
  ///
  /// That asymmetry is deliberate and is the whole reason this exists. A refresh is what
  /// the user reaches for when the laptop is already in a state the phone cannot explain
  /// — the button is stuck down and this widget may or may not be the reason. The fix for
  /// that is `input.reset`, which releases every button and modifier at the far end
  /// unconditionally. Sending a mouse-up from here as well would be a second, weaker
  /// attempt at the same thing, and one that is wrong exactly when the phone's idea of
  /// what is held has already diverged from the desktop's.
  void _handleRefresh() {
    developer.log('soft refresh — dropping any gesture in flight', name: _logName);
    _abandonGesture(releaseDrag: false);
  }

  void _abandonGesture({required bool releaseDrag}) {
    _longPressTimer?.cancel();
    _doubleTapTimer?.cancel();
    if (releaseDrag && _dragButtonHeld) widget.onDragEnd();
    _pointers.clear();
    _singlePointerId = null;
    _singleKind = _SingleKind.none;
    _singleDownNormalized = null;
    _singleMoved = false;
    _dragButtonHeld = false;
    _awaitingSecondTap = false;
    _moveAccum = Offset.zero;
    _absPending = null;
    _scrollAccum = Offset.zero;
    _resetTwoFingerState();
  }

  // ---------------------------------------------------------------------
  // Pointer down: start single-finger tracking, or promote to two-finger.
  // ---------------------------------------------------------------------

  void _onPointerDown(PointerDownEvent event) {
    _pointers[event.pointer] = event.position;

    if (_pointers.length == 1 && !_multiTouchConsumed) {
      _startSingleSequence(event.pointer, event.position, event.timeStamp);
    } else if (_pointers.length == 2) {
      _promoteToTwoFinger(event.timeStamp);
    }
    // 3rd+ simultaneous pointer: ignored: whichever gesture (single/two-
    // finger) is already in flight keeps using its original pointer id(s).
  }

  void _startSingleSequence(int pointerId, Offset pos, Duration at) {
    _singlePointerId = pointerId;
    _singleDownPos = pos;
    _singleDownNormalized = _direct ? _normalize(pos) : null;
    _singleMoved = false;
    _dragButtonHeld = false;
    _moveAccum = Offset.zero;
    _absPending = null;

    // Direct mode moves the cursor the moment the finger lands, before anything is
    // clicked. That is what makes a fingertip-sized target workable: the cursor overlay
    // shows where the click is going to go while the finger is still down, so a
    // misjudged tap can be corrected by sliding rather than undone afterwards.
    final normalized = _singleDownNormalized;
    if (normalized != null) widget.onMoveAbsolute(normalized.dx, normalized.dy);

    // Same clock as the flush throttle, for the same reason — see [_lastFlushAt].
    // This is a second guard rather than the mechanism: `_doubleTapTimer` is what
    // actually closes the window, and this catches a second tap that arrives in the same
    // frame the timer was due to fire in.
    final isSecondTap = _awaitingSecondTap &&
        (pos - _firstTapPos).distance <= kDoubleTapSlop &&
        at - _firstTapUpAt <= kDoubleTapTimeout;

    _doubleTapTimer?.cancel();
    _awaitingSecondTap = false;

    if (isSecondTap) {
      _singleKind = _SingleKind.secondOfDoubleTap;
      // No long-press timer here: a held-without-moving second tap resolves
      // as a double click on release, not a right click (see spec).
    } else {
      _singleKind = _SingleKind.plain;
      _armLongPressTimer();
    }
  }

  void _armLongPressTimer() {
    _longPressTimer?.cancel();
    _longPressTimer = Timer(kLongPressTimeout, () {
      if (_singleKind == _SingleKind.plain && !_singleMoved && _pointers.length == 1) {
        developer.log('long press -> right click', name: _logName);
        HapticFeedback.mediumImpact();
        _rightClickAt(_singleDownNormalized);
        _singleKind = _SingleKind.none; // consumed: pointer-up does nothing further
      }
    });
  }

  /// Right click, at a point in direct mode and wherever the cursor already is otherwise.
  ///
  /// A null [at] in direct mode means the geometry could not be read — degrading to a
  /// click at the cursor's current position is strictly better than swallowing the
  /// gesture, and the cursor is already at the touched point because touch-down moved it.
  void _rightClickAt(Offset? at) {
    if (_direct && at != null) {
      widget.onClickAbsolute('right', at.dx, at.dy);
    } else {
      widget.onRightClick();
    }
  }

  void _promoteToTwoFinger(Duration at) {
    // Abandon any single-finger interpretation in progress.
    _longPressTimer?.cancel();
    _doubleTapTimer?.cancel();
    _awaitingSecondTap = false;
    _singleKind = _SingleKind.none;
    _singlePointerId = null;
    _singleDownNormalized = null;

    _multiTouchConsumed = true;
    _twoFingerActive = true;
    _twoFingerMoved = false;
    _twoFingerIds = _pointers.keys.take(2).toList(growable: false);
    _twoFingerDownPos = {for (final id in _twoFingerIds) id: _pointers[id]!};
    _twoFingerLastAvg = _averageOf(_twoFingerIds);
    _scrollAccum = Offset.zero;
    _lastFlushAt = at;

    // Direct mode scrolls what is UNDER the fingers, which means putting the cursor
    // there first: a wheel event goes to whatever the pointer is over, so without this a
    // two-finger drag would scroll whichever window the cursor happened to be left on.
    if (_direct) {
      final at = _normalize(_averageOf(_twoFingerIds));
      if (at != null) widget.onMoveAbsolute(at.dx, at.dy);
    }
  }

  // ---------------------------------------------------------------------
  // Pointer move
  // ---------------------------------------------------------------------

  void _onPointerMove(PointerMoveEvent event) {
    if (!_pointers.containsKey(event.pointer)) return;
    _pointers[event.pointer] = event.position;

    if (_twoFingerActive) {
      _handleTwoFingerMove(event.timeStamp);
      return;
    }

    if (_singleKind == _SingleKind.none || event.pointer != _singlePointerId) return;

    if (!_singleMoved) {
      final totalDelta = event.position - _singleDownPos;
      if (totalDelta.distance <= kTouchSlop) return; // still within the tap dead-zone

      _singleMoved = true;
      _longPressTimer?.cancel();
      _moveAccum = Offset.zero; // discard the slop-region jitter itself
      _absPending = null;
      _lastFlushAt = event.timeStamp;

      if (_singleKind == _SingleKind.secondOfDoubleTap) {
        _dragButtonHeld = true;
        developer.log('double-tap-hold + move -> drag start', name: _logName);
        HapticFeedback.selectionClick();
        // In direct mode the button must press where the finger IS, not where the cursor
        // was left by the previous gesture — so the move goes first.
        if (_direct) {
          final at = _normalize(event.position);
          if (at != null) widget.onMoveAbsolute(at.dx, at.dy);
        }
        widget.onDragStart();
        return;
      }

      // Direct mode reports this event's POSITION rather than discarding it.
      //
      // Discarding is right for trackpad mode: what was accumulated inside the slop
      // radius is jitter, and every later `event.delta` still carries the real movement,
      // so nothing is lost by throwing it away and starting clean. Direct mode has no
      // accumulation to start — the finger is already a full `kTouchSlop` (18 logical
      // pixels) away from where it went down, and skipping this event means the cursor
      // stays at the touch-down point for one more frame at the exact moment the user is
      // watching it to aim. That position is never recovered afterwards; the next event
      // supersedes it.
      if (_direct) {
        final at = _normalize(event.position);
        if (at != null) widget.onMoveAbsolute(at.dx, at.dy);
      }
      return; // next move event starts real accumulation
    }

    if (_direct) {
      _absPending = _normalize(event.position);
    } else {
      _moveAccum += event.delta;
    }
    if (event.timeStamp - _lastFlushAt < _flushInterval) return;
    _flushMove(event.timeStamp);
  }

  void _flushMove(Duration at) {
    if (_direct) {
      final pending = _absPending;
      _absPending = null;
      _lastFlushAt = at;
      if (pending != null) widget.onMoveAbsolute(pending.dx, pending.dy);
      return;
    }
    if (_moveAccum == Offset.zero) {
      _lastFlushAt = at;
      return;
    }
    final dt = at - _lastFlushAt;
    final scaled = applyPointerSensitivity(_moveAccum, dt, widget.settings);
    final n = _normalizeDelta(scaled);
    _moveAccum = Offset.zero;
    _lastFlushAt = at;
    if (n != null) widget.onMoveRelative(n.dx, n.dy);
  }

  void _handleTwoFingerMove(Duration at) {
    final avg = _averageOf(_twoFingerIds);
    final last = _twoFingerLastAvg;
    _twoFingerLastAvg = avg;

    if (!_twoFingerMoved) {
      final moved = _twoFingerIds.any((id) {
        final down = _twoFingerDownPos[id];
        final cur = _pointers[id];
        if (down == null || cur == null) return false;
        return (cur - down).distance > kTouchSlop;
      });
      if (!moved) return;
      _twoFingerMoved = true;
      _scrollAccum = Offset.zero;
      _lastFlushAt = at;
    }

    if (last == null) return;
    _scrollAccum += avg - last;
    if (at - _lastFlushAt < _flushInterval) return;
    _flushScroll(at);
  }

  void _flushScroll(Duration at) {
    if (_scrollAccum == Offset.zero) {
      _lastFlushAt = at;
      return;
    }
    final steps = _scrollAccum / _pixelsPerScrollStep;
    _scrollAccum = Offset.zero;
    _lastFlushAt = at;
    widget.onScroll(steps.dx, steps.dy);
  }

  // ---------------------------------------------------------------------
  // Pointer up / cancel
  // ---------------------------------------------------------------------

  void _onPointerUp(PointerUpEvent event) {
    _pointers.remove(event.pointer);

    if (_twoFingerActive) {
      _handleTwoFingerPointerUp(event.position, event.timeStamp);
      return;
    }

    if (_singleKind != _SingleKind.none && event.pointer == _singlePointerId) {
      _finishSingleSequence(event.timeStamp);
    }
  }

  void _onPointerCancel(PointerCancelEvent event) {
    _pointers.remove(event.pointer);

    if (event.pointer == _singlePointerId) {
      _longPressTimer?.cancel();
      if (_dragButtonHeld) {
        // Never leave the laptop's mouse button stuck down because the
        // gesture that was holding it got interrupted.
        developer.log('gesture cancelled mid-drag -> releasing button',
            name: _logName, level: 900);
        widget.onDragEnd();
      }
      _singleKind = _SingleKind.none;
      _singlePointerId = null;
      _singleDownNormalized = null;
      _singleMoved = false;
      _dragButtonHeld = false;
    }

    if (_twoFingerActive && _pointers.isEmpty) {
      _resetTwoFingerState();
    }
  }

  void _handleTwoFingerPointerUp(Offset lastPosition, Duration at) {
    if (_pointers.isNotEmpty) return; // wait for the true last-finger-up
    if (!_twoFingerMoved) {
      developer.log('two-finger tap -> right click', name: _logName);
      HapticFeedback.mediumImpact();
      // The centre of the two fingers, not the one that happened to lift last — a
      // two-finger tap means "here", and "here" is between them.
      _rightClickAt(_direct ? _normalize(_twoFingerCentre(lastPosition)) : null);
    } else {
      _flushScroll(at); // send the tail
    }
    _resetTwoFingerState();
  }

  Offset _twoFingerCentre(Offset fallback) {
    final downs = _twoFingerDownPos.values.toList();
    if (downs.length != 2) return fallback;
    return (downs[0] + downs[1]) / 2.0;
  }

  void _resetTwoFingerState() {
    _twoFingerActive = false;
    _twoFingerMoved = false;
    _twoFingerIds = const [];
    _twoFingerDownPos = const {};
    _twoFingerLastAvg = null;
    _multiTouchConsumed = false; // the whole gesture session has ended
  }

  void _finishSingleSequence(Duration at) {
    _longPressTimer?.cancel();
    final downNormalized = _singleDownNormalized;

    switch (_singleKind) {
      case _SingleKind.none:
        break; // already consumed (long-press already fired)
      case _SingleKind.plain:
        if (_singleMoved) {
          _flushMove(at);
        } else {
          _awaitingSecondTap = true;
          _firstTapPos = _singleDownPos;
          _firstTapUpAt = at;
          _doubleTapTimer?.cancel();
          _doubleTapTimer = Timer(kDoubleTapTimeout, () {
            if (_awaitingSecondTap) {
              _awaitingSecondTap = false;
              developer.log('tap -> left click', name: _logName);
              HapticFeedback.selectionClick();
              if (_direct && downNormalized != null) {
                widget.onClickAbsolute('left', downNormalized.dx, downNormalized.dy);
              } else {
                widget.onLeftClick();
              }
            }
          });
        }
      case _SingleKind.secondOfDoubleTap:
        if (_dragButtonHeld) {
          _flushMove(at);
          developer.log('drag release -> mouse up', name: _logName);
          widget.onDragEnd();
        } else {
          developer.log('double tap -> double click', name: _logName);
          HapticFeedback.selectionClick();
          // `input.mouse_double_click` carries no coordinates by design (it acts where
          // the pointer is), so direct mode puts the pointer there first. Touch-down
          // already did that; this repeats it only if the second tap landed elsewhere.
          if (_direct && downNormalized != null) {
            widget.onMoveAbsolute(downNormalized.dx, downNormalized.dy);
          }
          widget.onDoubleClick();
        }
    }

    _singleKind = _SingleKind.none;
    _singlePointerId = null;
    _singleDownNormalized = null;
    _singleMoved = false;
    _dragButtonHeld = false;
  }

  @override
  void dispose() {
    widget.refreshSignal?.removeListener(_handleRefresh);
    _longPressTimer?.cancel();
    _doubleTapTimer?.cancel();
    if (_dragButtonHeld) {
      widget.onDragEnd(); // never tear down mid-drag with the button stuck
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Listener(
      key: boxKey,
      behavior: HitTestBehavior.opaque,
      onPointerDown: _onPointerDown,
      onPointerMove: _onPointerMove,
      onPointerUp: _onPointerUp,
      onPointerCancel: _onPointerCancel,
      child: widget.child,
    );
  }
}
