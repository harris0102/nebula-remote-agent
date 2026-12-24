/// Records a hold-to-talk utterance as a complete 16kHz mono WAV file —
/// faster-whisper's native rate, no server-side resampling needed, and a
/// self-describing container so the agent needs no extra format hints to
/// decode it (docs/PROTOCOL.md "Voice audio (binary)").
///
/// Deliberately file-based (not `record`'s raw-PCM stream API): `record`'s
/// own WAV encoder writes a correct RIFF/WAVE header, which is far less
/// error-prone than hand-rolling one on the Dart side. Uses `dart:io`'s
/// `Directory.systemTemp` for the recording path — no extra `path_provider`
/// dependency needed for a file we read back and delete within seconds.
library;

import 'dart:developer' as developer;
import 'dart:io';

import 'package:record/record.dart';

const _logName = 'voice.recorder';

const int voiceSampleRate = 16000;
const int voiceChannels = 1;

class VoiceRecorder {
  final AudioRecorder _recorder = AudioRecorder();
  bool _recording = false;

  Future<bool> hasPermission() => _recorder.hasPermission();

  bool get isRecording => _recording;

  Future<void> start() async {
    if (_recording) return;
    final path =
        '${Directory.systemTemp.path}${Platform.pathSeparator}nebula_utterance_'
        '${DateTime.now().millisecondsSinceEpoch}.wav';
    await _recorder.start(
      const RecordConfig(
        encoder: AudioEncoder.wav,
        sampleRate: voiceSampleRate,
        numChannels: voiceChannels,
      ),
      path: path,
    );
    _recording = true;
    developer.log('recording started -> $path', name: _logName);
  }

  /// Stops recording and returns the complete WAV file bytes (header
  /// included), or null if nothing usable was recorded.
  Future<List<int>?> stop() async {
    if (!_recording) return null;
    _recording = false;
    final path = await _recorder.stop();
    developer.log('recording stopped -> $path', name: _logName);
    if (path == null) return null;

    final file = File(path);
    if (!await file.exists()) return null;
    final bytes = await file.readAsBytes();
    try {
      await file.delete();
    } catch (_) {
      // Best-effort cleanup — a leftover temp file is harmless.
    }
    if (bytes.isEmpty) return null;
    developer.log('captured ${bytes.length} bytes', name: _logName);
    return bytes;
  }

  /// Aborts an in-progress recording without returning audio — used when a
  /// hold-to-talk gesture is interrupted (e.g. the app backgrounds mid-hold).
  Future<void> cancel() async {
    if (!_recording) return;
    _recording = false;
    try {
      await _recorder.cancel();
    } catch (e) {
      developer.log('cancel failed: $e', name: _logName, level: 900);
    }
  }

  Future<void> dispose() async {
    await _recorder.dispose();
  }
}
