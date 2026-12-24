/// Unit tests for UnpackedBinaryFrame.parse — the phone-side mirror of the
/// agent's pack_binary_frame (shared/protocol/messages.py), which this must
/// match byte-for-byte (docs/PROTOCOL.md "Screen video (binary)").
///
/// Pure byte manipulation only — `imageBytes` here are opaque payload bytes,
/// never actually decoded as an image. That's deliberate: this machine's
/// headless `flutter test` runner has no working image codec (confirmed by
/// direct experiment — `ui.instantiateImageCodec` and even codec-free
/// `ui.decodeImageFromPixels` both hang indefinitely). Real JPEG/PNG
/// decoding is verified on-device, not here — don't add an image-decode
/// test to this file; it will hang the test run.
library;

import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/protocol/messages.dart';

import 'support/binary_frame_builder.dart';

void main() {
  group('UnpackedBinaryFrame.parse — round trip', () {
    test('extracts all fields exactly', () {
      final image = List<int>.generate(50, (i) => i % 256);
      final data = buildFrame(
        seq: 42,
        tsMs: 1734200000123,
        width: 1280,
        height: 720,
        format: 1,
        imageBytes: image,
      );

      final frame = UnpackedBinaryFrame.parse(data);

      expect(frame.seq, 42);
      expect(frame.tsMs, 1734200000123);
      expect(frame.width, 1280);
      expect(frame.height, 720);
      expect(frame.format, BinaryFrameFormat.jpeg);
      expect(frame.imageBytes, image);
    });

    test('header is exactly 19 bytes', () {
      expect(binaryFrameHeaderSize, 19);
    });

    test('webp format code round-trips', () {
      final data = buildFrame(seq: 1, tsMs: 0, width: 2, height: 2, format: 2, imageBytes: const []);
      expect(UnpackedBinaryFrame.parse(data).format, BinaryFrameFormat.webp);
    });

    test('empty image bytes round-trip', () {
      final data = buildFrame(seq: 1, tsMs: 0, width: 1, height: 1, format: 1, imageBytes: const []);
      expect(UnpackedBinaryFrame.parse(data).imageBytes, isEmpty);
    });

    test('large seq/ts values (near uint32/uint64 range) round-trip', () {
      final data = buildFrame(
        seq: 4294967295, // max uint32
        tsMs: 1999999999999,
        width: 65535,
        height: 65535,
        format: 1,
        imageBytes: const [1, 2, 3],
      );
      final frame = UnpackedBinaryFrame.parse(data);
      expect(frame.seq, 4294967295);
      expect(frame.width, 65535);
      expect(frame.height, 65535);
    });
  });

  group('UnpackedBinaryFrame.parse — validation', () {
    test('rejects a too-short buffer', () {
      expect(
        () => UnpackedBinaryFrame.parse(Uint8List(5)),
        throwsA(isA<FormatException>().having((e) => e.message, 'message', contains('too short'))),
      );
    });

    test('rejects bad magic', () {
      final data = buildFrame(magic: 0x00, seq: 1, tsMs: 0, width: 1, height: 1, imageBytes: const []);
      expect(
        () => UnpackedBinaryFrame.parse(data),
        throwsA(isA<FormatException>().having((e) => e.message, 'message', contains('magic'))),
      );
    });

    test('rejects unsupported version', () {
      final data = buildFrame(version: 99, seq: 1, tsMs: 0, width: 1, height: 1, imageBytes: const []);
      expect(
        () => UnpackedBinaryFrame.parse(data),
        throwsA(isA<FormatException>().having((e) => e.message, 'message', contains('version'))),
      );
    });

    test('rejects unknown format code', () {
      final data = buildFrame(format: 99, seq: 1, tsMs: 0, width: 1, height: 1, imageBytes: const []);
      expect(() => UnpackedBinaryFrame.parse(data), throwsA(isA<FormatException>()));
    });

    test('exactly-header-sized buffer with no image is valid', () {
      final data = buildFrame(seq: 1, tsMs: 0, width: 1, height: 1, imageBytes: const []);
      expect(data.length, binaryFrameHeaderSize);
      expect(UnpackedBinaryFrame.parse(data).imageBytes, isEmpty);
    });
  });
}
