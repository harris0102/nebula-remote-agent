/// Nebula's visual identity on the phone.
///
/// The same palette the desktop window uses (`agent/src/remote_agent/desktop/theme.py`),
/// so the two halves of one product look like one product: deep space rather than
/// "dark mode grey", accents borrowed from an emission nebula, and text at three
/// deliberate weights so a dense panel still has a reading order.
///
/// Kept as plain constants plus one `ThemeData` builder — no widgets — so the starfield
/// painter, the panels and the tests can all use it without depending on each other.
library;

import 'package:flutter/material.dart';

/// The product name. One definition, used in the app bar, the pairing prompt and the
/// foreground-service notification.
const String appName = 'Nebula';
const String tagline = 'voice control for your computer';

class NebulaColors {
  // Backgrounds, darkest first. [void_] is what the starfield paints onto.
  static const Color void_ = Color(0xFF05060F);
  static const Color deep = Color(0xFF0A0D1C);
  static const Color panel = Color(0xFF111527);
  static const Color raised = Color(0xFF1A1F36);
  static const Color border = Color(0xFF252B47);

  // Text, in the three weights a dense panel needs.
  static const Color text = Color(0xFFE8EAF6);
  static const Color muted = Color(0xFF9AA0C0);
  static const Color faint = Color(0xFF5D6485);

  // Accents — an emission nebula's own colours.
  static const Color accent = Color(0xFF7C5CFF);
  static const Color accentDim = Color(0xFF4A3A99);
  static const Color cyan = Color(0xFF4FD6E0);
  static const Color magenta = Color(0xFFFF5C8A);
  static const Color good = Color(0xFF4ADE80);
  static const Color warn = Color(0xFFFBBF24);
  static const Color bad = Color(0xFFF87171);

  // Starfield layers, far to near, and the nebula clouds behind them.
  static const Color starFar = Color(0xFF3A4270);
  static const Color starMid = Color(0xFF7A86C8);
  static const Color starNear = Color(0xFFDFE4FF);
  static const Color nebulaA = Color(0xFF3A1D6E);
  static const Color nebulaB = Color(0xFF0E3B5C);
  static const Color nebulaC = Color(0xFF5C1D47);
}

/// What the agent is doing, as one value the whole UI agrees about.
///
/// The starfield reads it to decide how energetic to be, the status pill reads it for a
/// colour, and the voice bar reads it to decide whether a command can be cancelled. One
/// enum rather than three booleans, because they were never independent.
enum AgentActivity {
  disconnected,
  connecting,
  idle,
  listening,
  thinking,
  working,
  stopped;

  /// Whether a command is in flight and therefore cancellable — the condition the
  /// cancel affordance appears under (docs/PROTOCOL.md `control.cancel`).
  bool get isBusy => this == AgentActivity.thinking || this == AgentActivity.working;

  Color get color => switch (this) {
        AgentActivity.disconnected => NebulaColors.faint,
        AgentActivity.connecting => NebulaColors.warn,
        AgentActivity.idle => NebulaColors.good,
        AgentActivity.listening => NebulaColors.accent,
        AgentActivity.thinking => NebulaColors.accent,
        AgentActivity.working => NebulaColors.cyan,
        AgentActivity.stopped => NebulaColors.bad,
      };

  String get label => switch (this) {
        AgentActivity.disconnected => 'disconnected',
        AgentActivity.connecting => 'connecting',
        AgentActivity.idle => 'ready',
        AgentActivity.listening => 'listening',
        AgentActivity.thinking => 'thinking',
        AgentActivity.working => 'working',
        AgentActivity.stopped => 'stopped',
      };

  /// How lively the background should be. The starfield eases toward this rather than
  /// snapping, so a state change reads as the sky picking up rather than a jump cut.
  double get energy => switch (this) {
        AgentActivity.disconnected => 0.05,
        AgentActivity.connecting => 0.35,
        AgentActivity.idle => 0.18,
        AgentActivity.listening => 1.0,
        AgentActivity.thinking => 0.85,
        AgentActivity.working => 0.6,
        AgentActivity.stopped => 0.0,
      };

  /// Maps an `agent.status` state string onto an activity. Unknown states become
  /// [idle] rather than throwing — the agent may learn new states before the app does.
  static AgentActivity fromStatus(String state) => switch (state) {
        'thinking' => AgentActivity.thinking,
        'running_tool' => AgentActivity.working,
        'stopped' => AgentActivity.stopped,
        _ => AgentActivity.idle,
      };
}

ThemeData buildNebulaTheme() {
  const scheme = ColorScheme.dark(
    primary: NebulaColors.accent,
    secondary: NebulaColors.cyan,
    surface: NebulaColors.panel,
    error: NebulaColors.bad,
    onPrimary: Colors.white,
    onSecondary: NebulaColors.void_,
    onSurface: NebulaColors.text,
  );

  return ThemeData(
    useMaterial3: true,
    colorScheme: scheme,
    // Transparent scaffolds so the starfield behind everything is genuinely visible
    // rather than being covered by an opaque surface one layer up.
    scaffoldBackgroundColor: Colors.transparent,
    canvasColor: Colors.transparent,
    appBarTheme: const AppBarTheme(
      backgroundColor: Colors.transparent,
      surfaceTintColor: Colors.transparent,
      elevation: 0,
      foregroundColor: NebulaColors.text,
      centerTitle: false,
    ),
    textTheme: const TextTheme(
      titleLarge: TextStyle(color: NebulaColors.text, fontWeight: FontWeight.w600),
      bodyMedium: TextStyle(color: NebulaColors.text),
      bodySmall: TextStyle(color: NebulaColors.muted),
      labelSmall: TextStyle(color: NebulaColors.faint),
    ),
    iconTheme: const IconThemeData(color: NebulaColors.text),
    dividerColor: NebulaColors.border,
    filledButtonTheme: FilledButtonThemeData(
      style: FilledButton.styleFrom(
        backgroundColor: NebulaColors.accent,
        foregroundColor: Colors.white,
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
      ),
    ),
    textButtonTheme: TextButtonThemeData(
      style: TextButton.styleFrom(foregroundColor: NebulaColors.cyan),
    ),
    dialogTheme: const DialogThemeData(
      backgroundColor: NebulaColors.panel,
      surfaceTintColor: Colors.transparent,
    ),
    snackBarTheme: const SnackBarThemeData(
      backgroundColor: NebulaColors.raised,
      contentTextStyle: TextStyle(color: NebulaColors.text),
    ),
  );
}
