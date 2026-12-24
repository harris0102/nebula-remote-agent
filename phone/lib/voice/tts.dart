/// Speaks `agent.say` confirmations via the phone's native TTS
/// (docs/PROTOCOL.md "Voice & agent" — Part 5's spoken replies).
library;

import 'dart:developer' as developer;

import 'package:flutter_tts/flutter_tts.dart';

const _logName = 'voice.tts';

class TtsSpeaker {
  final FlutterTts _tts = FlutterTts();
  bool _initialized = false;

  Future<void> _ensureInit() async {
    if (_initialized) return;
    await _tts.setLanguage('en-US');
    await _tts.setSpeechRate(0.5); // flutter_tts rate is 0.0-1.0 on Android; 0.5 reads naturally
    _initialized = true;
  }

  Future<void> speak(String text) async {
    final trimmed = text.trim();
    if (trimmed.isEmpty) return;
    await _ensureInit();
    // A confirmation always describes the LATEST action — stop any still-speaking
    // prior line rather than queuing, so replies never pile up behind each other.
    await _tts.stop();
    developer.log('speaking: $trimmed', name: _logName);
    await _tts.speak(trimmed);
  }

  Future<void> dispose() async {
    await _tts.stop();
  }
}
