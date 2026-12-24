/// Remembers which pointer mode the user chose, across launches.
///
/// Small enough to look like overkill for one enum, and it is not. The mode is the
/// setting that decides what a tap on the video DOES; a user who has switched to direct
/// touch and comes back to find the app silently in trackpad mode will tap where they
/// want to click and watch the cursor drift somewhere else. That is worse than a setting
/// that was never offered, because it looks like the feature is broken rather than off.
///
/// Deliberately tolerant of a missing or unreadable store: [load] answers with the
/// default rather than throwing, because failing to read a preference must never be the
/// reason the app cannot pair. And [save] is fire-and-forget for the same reason — the
/// user's choice takes effect in the UI immediately whether or not the write lands.
library;

import 'dart:developer' as developer;

import 'package:shared_preferences/shared_preferences.dart';

import 'pointer_settings.dart';

const _logName = 'input.pointer_mode_store';

/// The preferences key. Namespaced like the connection store's, and versioned by NAME
/// rather than position — see [PointerMode.storageValue].
const String pointerModeKey = 'nebula.pointer_mode';

class PointerModeStore {
  /// Injectable for tests (`SharedPreferences.setMockInitialValues` plus a real instance
  /// works too, but passing one in keeps a widget test from needing the plugin at all).
  PointerModeStore({SharedPreferences? preferences}) : _prefs = preferences;

  SharedPreferences? _prefs;

  Future<SharedPreferences> get _preferences async =>
      _prefs ??= await SharedPreferences.getInstance();

  /// The stored mode, or [PointerMode.trackpad] if there isn't one (or it can't be read).
  Future<PointerMode> load() async {
    try {
      final prefs = await _preferences;
      return PointerMode.fromStorage(prefs.getString(pointerModeKey));
    } catch (e) {
      developer.log('could not read the stored pointer mode: $e',
          name: _logName, level: 900);
      return PointerMode.trackpad;
    }
  }

  Future<void> save(PointerMode mode) async {
    try {
      final prefs = await _preferences;
      await prefs.setString(pointerModeKey, mode.storageValue);
    } catch (e) {
      developer.log('could not store the pointer mode: $e', name: _logName, level: 900);
    }
  }
}
