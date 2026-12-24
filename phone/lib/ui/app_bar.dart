/// The portrait app bar, and the reason it is a separate widget.
///
/// It lives here rather than as a private method on `_HomePageState` for one practical
/// reason: its actions only exist while paired, and a test cannot pair a `HomePage`
/// without a real agent on the other end of a real socket. The controls this bar carries
/// — the keyboard toggle, the Windows key, Alt+Tab, STOP — are exactly the ones that have
/// gone missing before, so "we cannot test that" was not an acceptable answer.
///
/// **Why the title is allowed to disappear.** Seven actions on a 320dp-wide phone leave
/// almost nothing for a title, and an `AppBar` gives its actions their intrinsic width
/// first. So every part of the title is `Flexible` and ellipsised: the name shrinks before
/// anything overflows. A truncated "Nebul…" is a cosmetic loss; a yellow-and-black overflow
/// stripe across the top of the screen is a bug, and this layout has produced them before.
///
/// **What is here and what is not.** Keyboard, Windows and Alt+Tab are the three controls
/// that must be reachable WITHOUT opening something else first — the whole point of the
/// Start key is to get somewhere from wherever you are, and needing to open a keyboard
/// panel over the video to reach it is backwards. The pointer-mode toggle and the refresh
/// join them for the same reason: the mode is switched several times in a session, and a
/// refresh is what you reach for when something is already wrong, which is the worst
/// moment to be hunting through a settings sheet. STOP keeps the far end, on its own,
/// where a panic button belongs and where a mis-tap on a neighbouring control cannot land.
///
/// **What was moved out to make room.** The fit toggle. Seven 38dp actions plus a title
/// is what a 320dp phone holds; eight is not, and something had to give. Fit is a
/// once-a-session decision about how the picture is framed, which is exactly what a
/// settings sheet is for — it lives there now, with its description next to it, and it
/// keeps its dedicated button in the landscape rail where there is room to spare. The
/// controls that are used mid-action stayed on the bar.
library;

import 'package:flutter/material.dart';

import '../input/pointer_settings.dart';
import 'theme.dart';

class NebulaAppBar extends StatelessWidget implements PreferredSizeWidget {
  const NebulaAppBar({
    super.key,
    required this.paired,
    required this.activity,
    required this.detail,
    required this.keyboardVisible,
    required this.pointerMode,
    required this.onToggleKeyboard,
    required this.onTogglePointerMode,
    required this.onRefresh,
    required this.onWindowsKey,
    required this.onAltTab,
    required this.onOpenSettings,
    required this.onStop,
    this.refreshing = false,
  });

  final bool paired;
  final AgentActivity activity;
  final String detail;
  final bool keyboardVisible;

  /// Which way a touch on the video is interpreted right now. The bar shows it as a
  /// distinct icon rather than a state on a shared one, because "which mode am I in" has
  /// to be answerable at a glance, without tapping anything to find out.
  final PointerMode pointerMode;

  /// True while a soft refresh is in flight, so the control can say it is working. A
  /// refresh that looks identical to a no-op invites a second tap, and a second tap
  /// restarts the stream again just as the first one was about to deliver a frame.
  final bool refreshing;

  final VoidCallback onToggleKeyboard;
  final VoidCallback onTogglePointerMode;
  final VoidCallback onRefresh;
  final VoidCallback onWindowsKey;
  final VoidCallback onAltTab;
  final VoidCallback onOpenSettings;
  final VoidCallback onStop;

  @override
  Size get preferredSize => const Size.fromHeight(kToolbarHeight);

  @override
  Widget build(BuildContext context) {
    return AppBar(
      titleSpacing: 8,
      title: Row(
        children: [
          const Flexible(
            child: Text(appName,
                overflow: TextOverflow.ellipsis,
                style: TextStyle(fontWeight: FontWeight.w600)),
          ),
          const SizedBox(width: 8),
          Container(
            width: 8,
            height: 8,
            decoration: BoxDecoration(color: activity.color, shape: BoxShape.circle),
          ),
          const SizedBox(width: 6),
          Flexible(
            child: Text(
              detail,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(fontSize: 12, color: NebulaColors.muted),
            ),
          ),
        ],
      ),
      actions: paired
          ? [
              BarButton(
                buttonKey: const Key('bar-windows-key'),
                icon: Icons.window,
                tooltip: 'Windows key — open the Start menu',
                onPressed: onWindowsKey,
              ),
              BarButton(
                buttonKey: const Key('bar-alt-tab'),
                icon: Icons.switch_access_shortcut,
                tooltip: 'Alt+Tab — switch window',
                onPressed: onAltTab,
              ),
              BarButton(
                buttonKey: const Key('bar-keyboard-toggle'),
                icon: keyboardVisible ? Icons.keyboard_hide : Icons.keyboard,
                tooltip: keyboardVisible ? 'Hide keyboard' : 'Show keyboard',
                active: keyboardVisible,
                onPressed: onToggleKeyboard,
              ),
              BarButton(
                buttonKey: const Key('bar-pointer-mode'),
                icon: pointerMode == PointerMode.direct
                    ? Icons.touch_app
                    : Icons.ads_click,
                tooltip: '${pointerMode.label} — ${pointerMode.switchTo}',
                active: pointerMode == PointerMode.direct,
                onPressed: onTogglePointerMode,
              ),
              BarButton(
                buttonKey: const Key('bar-refresh'),
                icon: Icons.refresh,
                tooltip: 'Refresh the screen — a soft reset that keeps this connection',
                active: refreshing,
                onPressed: onRefresh,
              ),
              BarButton(
                buttonKey: const Key('bar-settings'),
                icon: Icons.tune,
                tooltip: 'Settings',
                onPressed: onOpenSettings,
              ),
              BarButton(
                buttonKey: const Key('bar-stop'),
                icon: Icons.pan_tool,
                tooltip: 'STOP everything',
                color: NebulaColors.bad,
                onPressed: onStop,
              ),
              const SizedBox(width: 2),
            ]
          : null,
    );
  }
}

/// One app-bar action, compact enough that SEVEN of them fit beside a title on a 320dp
/// phone. `IconButton`'s default 48dp minimum times seven is far wider than such a screen;
/// these are 38dp, and the title gives way before anything overflows. The height stays at
/// 40dp — narrowing a touch target horizontally between neighbours is a mis-tap risk;
/// shortening it against nothing is not.
class BarButton extends StatelessWidget {
  const BarButton({
    super.key,
    required this.buttonKey,
    required this.icon,
    required this.tooltip,
    required this.onPressed,
    this.color,
    this.active = false,
  });

  final Key buttonKey;
  final IconData icon;
  final String tooltip;
  final VoidCallback onPressed;
  final Color? color;
  final bool active;

  @override
  Widget build(BuildContext context) {
    return IconButton(
      key: buttonKey,
      icon: Icon(icon, size: 20),
      tooltip: tooltip,
      color: color ?? (active ? NebulaColors.accent : null),
      visualDensity: VisualDensity.compact,
      padding: EdgeInsets.zero,
      constraints: const BoxConstraints(minWidth: 38, minHeight: 40),
      onPressed: onPressed,
    );
  }
}
