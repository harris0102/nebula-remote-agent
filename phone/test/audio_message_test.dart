/// Unit tests for `packAudioMessage` — must match the agent's
/// `pack_audio_message` (shared/protocol/messages.py) byte-for-byte
/// (docs/PROTOCOL.md "Voice audio (binary)").
///
/// Pure byte manipulation only — no real WAV decoding here. The phone only
/// ever packs audio (never unpacks), so there's no round-trip to test; these
/// assert the header layout directly, mirroring binary_frame_test.dart's
/// approach for the binary video frame format.
library;

import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/protocol/messages.dart';

void main() {
  group('packAudioMessage — header layout', () {
    test('header is exactly 8 bytes before the payload', () {
      expect(audioMessageHeaderSize, 8);
    });

    test('writes magic, version, format, sample rate, channels, then payload verbatim', () {
      final audio = List<int>.generate(20, (i) => i);
      final msg = packAudioMessage(sampleRate: 16000, channels: 1, audioBytes: audio);
      final view = ByteData.sublistView(msg);

      expect(view.getUint8(0), audioMessageMagic);
      expect(view.getUint8(1), audioMessageVersion);
      expect(view.getUint8(2), AudioMessageFormat.wavPcm16.code);
      expect(view.getUint32(3, Endian.big), 16000);
      expect(view.getUint8(7), 1);
      expect(msg.sublist(audioMessageHeaderSize), audio);
      expect(msg.length, audioMessageHeaderSize + audio.length);
    });

    test('stereo channel count round-trips', () {
      final msg = packAudioMessage(sampleRate: 44100, channels: 2, audioBytes: const []);
      final view = ByteData.sublistView(msg);
      expect(view.getUint8(7), 2);
      expect(view.getUint32(3, Endian.big), 44100);
    });

    test('empty audio bytes produce a header-only message', () {
      final msg = packAudioMessage(sampleRate: 16000, channels: 1, audioBytes: const []);
      expect(msg.length, audioMessageHeaderSize);
    });

    test('magic byte differs from the binary video frame magic', () {
      // Direction alone (phone->agent for audio, agent->phone for video)
      // already disambiguates on this single connection, but the two
      // formats are still defensively distinct — see the header comment
      // above `audioMessageMagic` in messages.dart.
      expect(audioMessageMagic, isNot(binaryFrameMagic));
    });
  });
}
