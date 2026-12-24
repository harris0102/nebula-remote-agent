/// Draws the laptop's mouse cursor as an overlay glyph (Fix 2 — DirectX Desktop
/// Duplication never captures the cursor, so the agent sends its position
/// separately and the phone renders it on top of the video, never composited
/// into frame pixels agent-side).
///
/// Two distinct glyphs: a classic white-fill/black-outline arrow (the good
/// generic default, used for "arrow" and any unrecognized shape) and an
/// I-beam for "text" — the two cursor shapes a user actually needs to tell
/// apart at a glance (pointing vs. typing). "hand"/"resize"/"wait" currently
/// fall back to the arrow glyph rather than each getting a bespoke shape —
/// the wire already carries the distinction (see docs/PROTOCOL.md "Cursor
/// position") for whenever that's worth adding.
library;

import 'package:flutter/material.dart';

class CursorPainter extends CustomPainter {
  final String shape;

  const CursorPainter({required this.shape});

  @override
  void paint(Canvas canvas, Size size) {
    if (shape == 'text') {
      _paintIBeam(canvas, size);
    } else {
      _paintArrow(canvas, size);
    }
  }

  void _paintArrow(Canvas canvas, Size size) {
    final s = size.shortestSide;
    // Classic pointer-arrow silhouette, tip at the local origin (0,0) — the
    // caller positions this painter so (0,0) lands exactly on the reported
    // cursor position, matching a real OS cursor's hotspot-at-the-tip.
    final path = Path()
      ..moveTo(0, 0)
      ..lineTo(0, s * 0.75)
      ..lineTo(s * 0.22, s * 0.58)
      ..lineTo(s * 0.38, s * 0.95)
      ..lineTo(s * 0.5, s * 0.88)
      ..lineTo(s * 0.34, s * 0.52)
      ..lineTo(s * 0.62, s * 0.52)
      ..close();

    canvas.drawShadow(path, Colors.black54, 1.5, false);
    canvas.drawPath(path, Paint()..color = Colors.white);
    canvas.drawPath(
      path,
      Paint()
        ..color = Colors.black
        ..style = PaintingStyle.stroke
        ..strokeWidth = s * 0.07
        ..strokeJoin = StrokeJoin.round,
    );
  }

  void _paintIBeam(Canvas canvas, Size size) {
    final w = size.width;
    final h = size.height;
    final barX = w / 2;
    final serifHalf = w * 0.32;

    final outline = Paint()
      ..color = Colors.black
      ..strokeWidth = 3.5
      ..strokeCap = StrokeCap.round;
    final fill = Paint()
      ..color = Colors.white
      ..strokeWidth = 1.8
      ..strokeCap = StrokeCap.round;

    void beam(Paint paint) {
      canvas.drawLine(Offset(barX, 1), Offset(barX, h - 1), paint);
      canvas.drawLine(Offset(barX - serifHalf, 1), Offset(barX + serifHalf, 1), paint);
      canvas.drawLine(Offset(barX - serifHalf, h - 1), Offset(barX + serifHalf, h - 1), paint);
    }

    beam(outline); // black outline first, for contrast against any background
    beam(fill); // white fill on top — matches real OS cursor styling
  }

  @override
  bool shouldRepaint(covariant CursorPainter oldDelegate) => oldDelegate.shape != shape;
}
