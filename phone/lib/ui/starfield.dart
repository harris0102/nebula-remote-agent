/// The animated cosmic background.
///
/// Depth layers of stars drifting at different speeds over soft nebula clouds, reacting
/// to what the agent is doing: nearly still when idle, quickening while Nebula is
/// listening or thinking, rippling when you touch it. The same behaviour and palette as
/// the desktop window's version, so the two look like one product.
///
/// **Performance is a correctness property here, not polish.** This app is decoding a
/// JPEG frame up to 15 times a second and rendering it; an animated background that
/// competes with that makes the actual product worse, and one that spins the GPU for
/// hours flattens the battery. Four things keep it cheap, and each is load-bearing:
///
///   * **One `CustomPainter`, one repaint driver.** The painter is fed by an
///     [AnimationController] through `repaint:`, so it repaints WITHOUT rebuilding any
///     widget — no `setState`, no element tree walk, nothing above it in the tree marked
///     dirty. This is the single biggest difference between a background that costs ~1%
///     of a frame and one that costs a rebuild of the whole screen every tick.
///   * **The nebula clouds are painted once into a picture** and replayed. They are the
///     expensive part (large blurred circles) and the part that needs to move least, so
///     they are rasterised on first layout and thereafter only translated.
///   * **It stops when it cannot be seen.** Backgrounded, or with the app hidden, the
///     controller is stopped — see [NebulaBackground]'s lifecycle handling. A background
///     animating behind a locked screen is pure battery cost.
///   * **`reducedMotion` turns it off entirely**, painting one static field. Offered as
///     a setting, and also what a user who finds motion unpleasant should get.
library;

import 'dart:math' as math;
import 'dart:ui' as ui;

import 'package:flutter/material.dart';

import 'theme.dart';

/// Depth layers, far to near: how many, how big, what colour, how fast they drift, and
/// how much they twinkle. Far stars are many, small and nearly still; near stars are few,
/// bright, and move enough to read as parallax.
const List<(int, double, Color, double, double)> _layers = [
  (90, 0.7, NebulaColors.starFar, 0.10, 0.15),
  (50, 1.1, NebulaColors.starMid, 0.28, 0.35),
  (18, 1.7, NebulaColors.starNear, 0.60, 0.55),
];

const int _cloudBlobs = 14;

class _Star {
  _Star(this.x, this.y, this.radius, this.speed, this.twinkle, this.phase, this.color);

  double x;
  double y;
  final double radius;
  final double speed;
  final double twinkle;
  final double phase;
  final Color color;
}

/// A full-bleed animated background. Put it at the bottom of a [Stack].
class NebulaBackground extends StatefulWidget {
  const NebulaBackground({
    super.key,
    this.activity = AgentActivity.idle,
    this.reducedMotion = false,
    this.paused = false,
    this.child,
  });

  final AgentActivity activity;

  /// Paint a still field and never animate. A setting, and the right default for anyone
  /// who has motion sensitivity or wants the battery back.
  final bool reducedMotion;

  /// Stop animating without rebuilding — used when the app is not visible.
  final bool paused;

  final Widget? child;

  @override
  State<NebulaBackground> createState() => NebulaBackgroundState();
}

class NebulaBackgroundState extends State<NebulaBackground>
    with SingleTickerProviderStateMixin, WidgetsBindingObserver {
  late final AnimationController _controller;
  late final _StarfieldPainter _painter;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    // `unbounded` + `repeat` gives a monotonic clock the painter can read; the painter
    // itself listens to it via `repaint:`, so ticking never rebuilds a widget.
    _controller = AnimationController(
      vsync: this,
      duration: const Duration(seconds: 60),
      upperBound: double.infinity,
    );
    _painter = _StarfieldPainter(repaint: _controller);
    _painter.targetEnergy = widget.activity.energy;
    _syncAnimation();
  }

  @override
  void didUpdateWidget(NebulaBackground oldWidget) {
    super.didUpdateWidget(oldWidget);
    _painter.targetEnergy = widget.activity.energy;
    if (widget.reducedMotion != oldWidget.reducedMotion ||
        widget.paused != oldWidget.paused) {
      _syncAnimation();
    }
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // Not visible means not animating. The control channel keeps running (that is the
    // foreground service's job); the pretty background does not need to.
    _syncAnimation();
  }

  bool get _shouldAnimate {
    if (widget.reducedMotion || widget.paused) return false;
    final lifecycle = WidgetsBinding.instance.lifecycleState;
    return lifecycle == null || lifecycle == AppLifecycleState.resumed;
  }

  void _syncAnimation() {
    if (_shouldAnimate) {
      if (!_controller.isAnimating) {
        _controller.repeat(min: 0, max: 1000, period: const Duration(seconds: 1000));
      }
    } else if (_controller.isAnimating) {
      _controller.stop();
    }
  }

  /// A one-off ripple — a tap, an arriving command. Cheap and self-decaying.
  void nudge([double amount = 0.5]) => _painter.nudge(amount);

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return RepaintBoundary(
      child: CustomPaint(
        painter: _painter,
        isComplex: true,
        willChange: _shouldAnimate,
        child: widget.child ?? const SizedBox.expand(),
      ),
    );
  }
}

class _StarfieldPainter extends CustomPainter {
  _StarfieldPainter({required Listenable repaint})
      : _clock = repaint as AnimationController,
        super(repaint: repaint);

  final AnimationController _clock;
  final math.Random _rng = math.Random(7);

  List<_Star> _stars = const [];
  ui.Picture? _clouds;
  Size _size = Size.zero;
  double _energy = 0;
  double targetEnergy = 0.2;
  double _lastTick = 0;
  double _drift = 0;

  void nudge(double amount) => _energy = math.min(1.6, _energy + amount);

  void _rebuild(Size size) {
    _size = size;
    _stars = [];
    for (final (count, radius, color, speed, twinkle) in _layers) {
      for (var i = 0; i < count; i++) {
        _stars.add(_Star(
          _rng.nextDouble() * size.width,
          _rng.nextDouble() * size.height,
          radius,
          speed,
          twinkle,
          _rng.nextDouble() * math.pi * 2,
          color,
        ));
      }
    }
    _clouds = _paintClouds(size);
  }

  /// Rasterise the nebula clouds ONCE. They are large, blurred and expensive; they are
  /// also the part that needs to move least, so every later frame just replays this
  /// picture at an offset instead of re-blurring.
  ui.Picture _paintClouds(Size size) {
    final recorder = ui.PictureRecorder();
    final canvas = Canvas(recorder);
    final rng = math.Random(11);
    const colors = [NebulaColors.nebulaA, NebulaColors.nebulaB, NebulaColors.nebulaC];
    for (var i = 0; i < _cloudBlobs; i++) {
      final center = Offset(
        (rng.nextDouble() * 1.2 - 0.1) * size.width,
        (rng.nextDouble() * 1.2 - 0.1) * size.height,
      );
      final radius = (0.16 + rng.nextDouble() * 0.26) * size.longestSide;
      final paint = Paint()
        ..color = colors[i % colors.length].withValues(alpha: 0.16)
        ..maskFilter = MaskFilter.blur(BlurStyle.normal, radius * 0.55);
      canvas.drawCircle(center, radius, paint);
    }
    return recorder.endRecording();
  }

  @override
  void paint(Canvas canvas, Size size) {
    if (size != _size || _stars.isEmpty) _rebuild(size);

    canvas.drawRect(Offset.zero & size, Paint()..color = NebulaColors.void_);

    final now = _clock.value;
    // Real elapsed time, clamped: a frame that arrives after the app was backgrounded
    // must not advance the field by ten seconds in one step.
    final delta = (now - _lastTick).clamp(0.0, 0.05);
    _lastTick = now;
    _energy += (targetEnergy - _energy) * (delta * 3.0).clamp(0.0, 1.0);
    _drift += delta * (12 + _energy * 90);

    final clouds = _clouds;
    if (clouds != null) {
      canvas.save();
      // The clouds are one slow parallax plane — translated, never repainted.
      canvas.translate(
        math.sin(_drift * 0.004) * 14,
        math.cos(_drift * 0.003) * 9,
      );
      canvas.drawPicture(clouds);
      canvas.restore();
    }

    final paint = Paint();
    for (final star in _stars) {
      star.x -= star.speed * delta * (18 + _energy * 70);
      if (star.x < -4) {
        star.x = size.width + 4;
        star.y = _rng.nextDouble() * size.height;
      }
      final twinkle = math.sin(_drift * 0.06 + star.phase);
      final radius =
          math.max(0.3, star.radius * (1 + twinkle * star.twinkle * (0.4 + _energy)));
      paint.color = star.color.withValues(
        alpha: (0.55 + 0.45 * (0.5 + 0.5 * twinkle)).clamp(0.0, 1.0),
      );
      canvas.drawCircle(Offset(star.x, star.y), radius, paint);
    }
  }

  @override
  bool shouldRepaint(covariant _StarfieldPainter oldDelegate) => false;
}

/// A still version for previews, tests and reduced motion — no controller, no ticking.
class StaticStarfield extends StatelessWidget {
  const StaticStarfield({super.key, this.child});

  final Widget? child;

  @override
  Widget build(BuildContext context) {
    return ColoredBox(
      color: NebulaColors.void_,
      child: child ?? const SizedBox.expand(),
    );
  }
}
