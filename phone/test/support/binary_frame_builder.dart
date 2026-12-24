/// Test-only helper: builds a binary frame buffer matching the exact wire
/// format (mirrors the agent's pack_binary_frame in
/// shared/protocol/messages.py) — the phone itself never packs frames, only
/// parses them, so there's no production equivalent to reuse here. Shared by
/// binary_frame_test.dart and cursor_overlay_test.dart.
library;

import 'dart:typed_data';

import 'package:nebula_phone/protocol/messages.dart';

Uint8List buildFrame({
  int magic = binaryFrameMagic,
  int version = binaryFrameVersion,
  int format = 1,
  required int seq,
  required int tsMs,
  required int width,
  required int height,
  required List<int> imageBytes,
}) {
  final buf = ByteData(binaryFrameHeaderSize + imageBytes.length);
  buf.setUint8(0, magic);
  buf.setUint8(1, version);
  buf.setUint8(2, format);
  buf.setUint32(3, seq, Endian.big);
  buf.setUint64(7, tsMs, Endian.big);
  buf.setUint16(15, width, Endian.big);
  buf.setUint16(17, height, Endian.big);
  final bytes = buf.buffer.asUint8List();
  bytes.setRange(binaryFrameHeaderSize, bytes.length, imageBytes);
  return bytes;
}
