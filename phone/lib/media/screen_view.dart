/// Renders incoming binary screen frames (docs/PROTOCOL.md "Screen video
/// (binary)" — compressed frame bytes as a raw WebSocket binary message, no
/// JSON/base64, no WebRTC) and overlays the laptop's cursor position on top
/// (Fix 2 — DirectX Desktop Duplication never captures the cursor, so the
/// agent sends it separately; drawn here, never composited into frame pixels
/// agent-side).
///
/// Decodes off the UI thread and always shows only the latest frame: if a
/// decode is still in flight when a newer frame arrives, the newer frame
/// replaces the pending one rather than queuing, so a slow link degrades
/// framerate instead of building up latency.
library;

import 'dart:async';
import 'dart:developer' as developer;
import 'dart:ui' as ui;

import 'package:flutter/material.dart';

import '../protocol/messages.dart';
import '../ui/screen_fit.dart';
import 'cursor_painter.dart';

const _logName = 'media.screen_view';

// The cursor glyph's own bounding box. "arrow" is anchored at its tip (local
// origin); "text" (and anything else) is anchored at its center — see
// cursorAnchorOffset below.
const double cursorGlyphSize = 22.0;

/// How much to shift the glyph's top-left so it's anchored at the right point
/// relative to the reported position: the arrow's hotspot is its tip (painted
/// at local origin, so no shift), everything else (currently just "text") is
/// anchored at its visual center.
Offset cursorAnchorOffset(String shape) {
  if (shape == 'arrow') return Offset.zero;
  return const Offset(cursorGlyphSize / 2, cursorGlyphSize / 2);
}

/// The `Positioned` top-left for the cursor glyph within a box of [boxSize] that the
/// frame exactly fills.
///
/// Still the right answer when the painted frame and its box are the same rect — which
/// is what `ui/screen_fit.dart`'s [imageRect] returns for a viewport of the video's own
/// shape. `ScreenView` now composes the two (rect first, then this offset within it) so
/// the overlay follows the frame under letterboxing AND cropping. Kept as a pure
/// function so it stays unit-testable at arbitrary sizes — see
/// test/cursor_overlay_test.dart.
Offset cursorTopLeft(CursorPosition cursor, Size boxSize) {
  final anchor = cursorAnchorOffset(cursor.shape);
  return Offset(
    cursor.x * boxSize.width - anchor.dx,
    cursor.y * boxSize.height - anchor.dy,
  );
}

class ScreenView extends StatefulWidget {
  final Stream<Envelope> messages;
  final Stream<UnpackedBinaryFrame> binaryFrames;

  /// Whether to letterbox the desktop or crop it to fill — see `ui/screen_fit.dart`
  /// for why this is a user choice rather than a fixed answer.
  final ScreenFit fit;

  /// Published here rather than kept private because direct-touch pointer mode needs it:
  /// mapping a finger to a pixel of the laptop's screen requires knowing the shape of
  /// the picture, and this widget is the only thing that ever learns it (it comes off
  /// the decoded frame, not from any message). Written on every resolution change, which
  /// is a real event — plugging in a monitor changes it mid-session.
  final ValueNotifier<Size?>? videoSize;

  /// The soft refresh. Drops the frame on screen so the view goes back to "Waiting for
  /// screen…" until a genuinely new one arrives — which is the whole point: a stalled
  /// stream and a working one look identical while the last frame is still painted, so
  /// "did that fix it?" has no answer until the picture is cleared.
  final Listenable? refreshSignal;

  const ScreenView({
    super.key,
    required this.messages,
    required this.binaryFrames,
    this.fit = ScreenFit.contain,
    this.videoSize,
    this.refreshSignal,
  });

  @override
  State<ScreenView> createState() => _ScreenViewState();
}

class _ScreenViewState extends State<ScreenView> {
  StreamSubscription<UnpackedBinaryFrame>? _frameSub;
  StreamSubscription<Envelope>? _cursorSub;

  ui.Image? _currentImage;
  UnpackedBinaryFrame? _pending;
  bool _decoding = false;
  int _framesRendered = 0;
  int _framesDropped = 0;

  CursorPosition? _cursor;

  @override
  void initState() {
    super.initState();
    _frameSub = widget.binaryFrames.listen(_onFrame);
    _cursorSub = widget.messages
        .where((e) => e.type == MsgType.cursorPosition)
        .listen(_onCursorEnvelope);
    widget.refreshSignal?.addListener(_onRefresh);
  }

  @override
  void didUpdateWidget(covariant ScreenView oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.refreshSignal != widget.refreshSignal) {
      oldWidget.refreshSignal?.removeListener(_onRefresh);
      widget.refreshSignal?.addListener(_onRefresh);
    }
  }

  /// Clears the picture and the cursor, so the next thing shown is either a fresh frame
  /// or the placeholder. Deliberately does NOT clear `videoSize`: the laptop's resolution
  /// has not changed just because the stream was restarted, and dropping it would leave
  /// direct-touch mode mapping against the phone's aspect ratio until the first new frame
  /// lands — turning a refresh into a brief period of clicking the wrong place.
  void _onRefresh() {
    if (!mounted) return;
    developer.log('soft refresh — clearing the frame on screen', name: _logName);
    final old = _currentImage;
    setState(() {
      _currentImage = null;
      _cursor = null;
      _pending = null;
    });
    old?.dispose();
  }

  void _onCursorEnvelope(Envelope env) {
    if (!mounted) return;
    setState(() => _cursor = CursorPosition.fromJson(env.data));
  }

  void _onFrame(UnpackedBinaryFrame frame) {
    if (_decoding) {
      if (_pending != null) _framesDropped++;
      _pending = frame;
      return;
    }
    _decodeAndShow(frame);
  }

  Future<void> _decodeAndShow(UnpackedBinaryFrame frame) async {
    _decoding = true;
    final sw = Stopwatch()..start();
    try {
      // No base64 step anymore — frame.imageBytes are the raw compressed
      // image bytes straight off the wire (Fix 3): one less async hop and
      // one less full-buffer copy+decode than the old base64-in-JSON path.
      final codec = await ui.instantiateImageCodec(frame.imageBytes);
      final decoded = await codec.getNextFrame();
      sw.stop();

      final old = _currentImage;
      _currentImage = decoded.image;
      old?.dispose();
      _framesRendered++;

      final size = Size(decoded.image.width.toDouble(), decoded.image.height.toDouble());
      final published = widget.videoSize;
      if (published != null && published.value != size) published.value = size;

      if (_framesRendered % 30 == 0) {
        developer.log(
            'decoded frame seq=${frame.seq} format=${frame.format.name} '
            '${frame.width}x${frame.height} in ${sw.elapsedMilliseconds}ms '
            '(rendered=$_framesRendered dropped=$_framesDropped)',
            name: _logName);
      }

      if (mounted) setState(() {});
    } catch (e, st) {
      developer.log('frame decode failed (format=${frame.format.name}): $e',
          name: _logName, level: 1000, error: e, stackTrace: st);
    } finally {
      _decoding = false;
      final next = _pending;
      _pending = null;
      if (next != null) {
        unawaited(_decodeAndShow(next));
      }
    }
  }

  @override
  void dispose() {
    widget.refreshSignal?.removeListener(_onRefresh);
    _frameSub?.cancel();
    _cursorSub?.cancel();
    _currentImage?.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final image = _currentImage;
    if (image == null) {
      // Fill whatever bounded space the caller gives us (see home.dart's
      // Expanded(child: Center(...)) wrapper) rather than shrink-wrapping to
      // the text — keeps the placeholder a full black panel, not a tiny box.
      return const SizedBox.expand(
        child: ColoredBox(
          color: Colors.black,
          child: Center(
            child: Text(
              'Waiting for screen…',
              style: TextStyle(color: Colors.white70),
            ),
          ),
        ),
      );
    }
    // Fills whatever box it is given, and positions the frame INSIDE that box according
    // to the chosen fit. The previous version wrapped itself in an `AspectRatio`, which
    // meant the widget shrank to the video's shape and left the surrounding space empty
    // and unusable — the "unused room" this fixes. Now the widget always occupies the
    // whole area (so the touchpad gets the full surface to swipe on) and only the PAINTED
    // frame is letterboxed or cropped.
    final aspect = image.width / image.height;
    return ColoredBox(
      color: Colors.black,
      child: LayoutBuilder(
        builder: (context, constraints) {
          final viewport = Size(constraints.maxWidth, constraints.maxHeight);
          final rect = imageRect(viewport, aspect, widget.fit);
          final cursor = _cursor;
          return ClipRect(
            child: Stack(
              fit: StackFit.expand,
              children: [
                Positioned(
                  left: rect.left,
                  top: rect.top,
                  width: rect.width,
                  height: rect.height,
                  child: RawImage(image: image, fit: BoxFit.fill),
                ),
                if (cursor != null)
                  Builder(builder: (context) {
                    // The cursor is positioned against the PAINTED rect, not the
                    // viewport, so it stays glued to the pixel it points at under either
                    // fit — including when the frame is cropped and its origin is
                    // off-screen.
                    final at = cursorOffsetIn(rect, cursor.x, cursor.y);
                    final anchor = cursorAnchorOffset(cursor.shape);
                    return Positioned(
                      left: at.dx - anchor.dx,
                      top: at.dy - anchor.dy,
                      child: IgnorePointer(
                        child: CustomPaint(
                          size: const Size(cursorGlyphSize, cursorGlyphSize),
                          painter: CursorPainter(shape: cursor.shape),
                        ),
                      ),
                    );
                  }),
              ],
            ),
          );
        },
      ),
    );
  }
}
