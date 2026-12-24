/// The paired screen: the laptop's display, the controls, and nothing wasted.
///
/// Split out of `home.dart` because it is the layout that kept going wrong and it
/// deserves to be readable on its own.
///
/// **Why the layout is orientation-aware.** The previous version stacked everything in a
/// `Column` — status bar, video, voice bar, keyboard — in both orientations. In portrait
/// that is right. In landscape it is the source of the "clearly unused room": a phone
/// held sideways is about 20:9, the laptop is 16:10, and stacking a status bar and a
/// voice bar above and below the video takes the height that the video needs in exactly
/// the orientation where height is scarce. The video ends up small and centred with wide
/// empty margins beside it.
///
/// So landscape puts the controls in a narrow RAIL down the side and overlays the status
/// on the video instead of above it. The video then gets the full height of the window
/// and, with [ScreenFit.cover], the full width too. Portrait keeps the stack, because
/// there the width is the scarce axis and a side rail would eat it.
///
/// The keyboard is an OVERLAY in both orientations rather than another row. Making it a
/// row was what let it compete with the video for space; as an overlay it covers the
/// bottom of the screen while it is open and gives every pixel back when it closes.
library;

import 'package:flutter/material.dart';

import '../input/keyboard.dart';
import '../input/pointer_settings.dart';
import '../input/touchpad.dart';
import '../media/screen_view.dart';
import '../protocol/messages.dart';
import '../transport/control_socket.dart';
import 'notification_banner.dart';
import 'refresh_signal.dart';
import 'screen_fit.dart';
import 'theme.dart';
import 'voice_bar.dart';

/// Width of the landscape control rail. Wide enough for a comfortable 56px touch target
/// plus padding, narrow enough that the video keeps the rest.
const double railWidth = 88;

class PairedView extends StatelessWidget {
  const PairedView({
    super.key,
    required this.socket,
    required this.pointerSettings,
    required this.activity,
    required this.keyboardVisible,
    required this.fit,
    required this.onHoldStart,
    required this.onHoldEnd,
    required this.onHoldCancel,
    required this.onToggleKeyboard,
    required this.onToggleFit,
    required this.onCancelCommand,
    required this.onStop,
    required this.onWindowsKey,
    required this.onAltTab,
    required this.onOpenSettings,
    required this.onDismissNotification,
    required this.onTogglePointerMode,
    required this.onRefresh,
    this.videoSize,
    this.refreshSignal,
    this.statusLine,
    this.transcript,
    this.isRecording = false,
    this.refreshing = false,
    this.refreshFailure,
    this.onReconnect,
    this.notifications = const [],
  });

  final ControlSocket socket;
  final PointerSettings pointerSettings;
  final AgentActivity activity;
  final bool keyboardVisible;
  final ScreenFit fit;
  final String? statusLine;
  final String? transcript;
  final bool isRecording;
  final List<AgentNotify> notifications;

  /// The pixel size of the frames arriving, published by [ScreenView] and read by
  /// [Touchpad] to map a touch onto the laptop's screen in direct mode.
  final ValueNotifier<Size?>? videoSize;

  /// The soft-refresh pulse. Both the touch surface and the screen view listen; see
  /// `ui/refresh_signal.dart` for why this is an event rather than a piece of state.
  final RefreshSignal? refreshSignal;

  /// True while a refresh is in flight — the control says so rather than looking inert.
  final bool refreshing;

  /// Set when a soft refresh has been tried and the picture did not come back. This is
  /// the honest end of the refresh path: a soft reset cannot fix a dead tunnel or a
  /// stopped agent, so rather than spinning it says so and offers the thing that can.
  final String? refreshFailure;

  /// Reconnect properly — a new socket and a new pairing handshake, not a soft reset.
  final VoidCallback? onReconnect;

  final VoidCallback onHoldStart;
  final VoidCallback onHoldEnd;
  final VoidCallback onHoldCancel;
  final VoidCallback onToggleKeyboard;
  final VoidCallback onToggleFit;
  final VoidCallback onCancelCommand;
  final VoidCallback onStop;

  /// The two keys that get you somewhere ELSE. They are deliberately not inside the
  /// keyboard panel: needing to open a panel over the video before you can press Start is
  /// backwards, and Alt+Tab is the same argument. See `input/keyboard.dart`.
  final VoidCallback onWindowsKey;
  final VoidCallback onAltTab;

  final VoidCallback onOpenSettings;
  final void Function(AgentNotify) onDismissNotification;

  /// Trackpad <-> direct touch. Reachable in one tap in both orientations and from the
  /// chip on the video itself, because which one is right changes several times in a
  /// session — see [PointerMode].
  final VoidCallback onTogglePointerMode;

  /// The soft reset: release whatever the desktop is holding and restart the stream,
  /// keeping this session. Not a reconnect — see [onReconnect].
  final VoidCallback onRefresh;

  @override
  Widget build(BuildContext context) {
    final landscape = MediaQuery.orientationOf(context) == Orientation.landscape;
    return Stack(
      children: [
        Positioned.fill(child: landscape ? _landscape(context) : _portrait(context)),
        // Alerts float over everything: a trigger fires when nobody asked, so its message
        // must not depend on the user already looking at a particular panel.
        Positioned(
          top: 0,
          left: 0,
          right: landscape ? railWidth : 0,
          child: NotificationStack(
            notifications: notifications,
            onDismiss: onDismissNotification,
          ),
        ),
        if (keyboardVisible)
          Positioned(
            left: 0,
            right: landscape ? railWidth : 0,
            bottom: 0,
            child: _KeyboardSheet(socket: socket, onClose: onToggleKeyboard),
          ),
      ],
    );
  }

  // ---- portrait: width is scarce, so controls stack ------------------------

  Widget _portrait(BuildContext context) {
    return Column(
      children: [
        if (statusLine != null) _StatusStrip(text: statusLine!, activity: activity),
        Expanded(child: _screen()),
        VoiceBar(
          activity: activity,
          transcript: transcript,
          isRecording: isRecording,
          onHoldStart: onHoldStart,
          onHoldEnd: onHoldEnd,
          onHoldCancel: onHoldCancel,
          onCancelCommand: onCancelCommand,
        ),
      ],
    );
  }

  // ---- landscape: height is scarce, so controls go beside ------------------

  Widget _landscape(BuildContext context) {
    return Row(
      children: [
        Expanded(
          child: Stack(
            children: [
              Positioned.fill(child: _screen()),
              // Status is overlaid rather than stacked — in landscape it would otherwise
              // cost the video a row of height it cannot spare.
              if (statusLine != null)
                Positioned(
                  left: 0,
                  right: 0,
                  bottom: 0,
                  child: _StatusStrip(
                    text: statusLine!, activity: activity, translucent: true,
                  ),
                ),
              if (transcript != null && transcript!.isNotEmpty)
                Positioned(
                  left: 12,
                  right: 12,
                  // Below the pointer-mode chip, not over it. In landscape both want the
                  // top of the video, and the chip is the one that must stay legible: a
                  // transcript is transient and can be read a second later, while "what
                  // will my finger do" is the question you check *before* touching.
                  top: 44,
                  child: TranscriptBubble(text: transcript!),
                ),
            ],
          ),
        ),
        _ControlRail(
          activity: activity,
          isRecording: isRecording,
          keyboardVisible: keyboardVisible,
          fit: fit,
          pointerMode: pointerSettings.mode,
          refreshing: refreshing,
          onHoldStart: onHoldStart,
          onHoldEnd: onHoldEnd,
          onHoldCancel: onHoldCancel,
          onToggleKeyboard: onToggleKeyboard,
          onToggleFit: onToggleFit,
          onCancelCommand: onCancelCommand,
          onStop: onStop,
          onWindowsKey: onWindowsKey,
          onAltTab: onAltTab,
          onOpenSettings: onOpenSettings,
          onTogglePointerMode: onTogglePointerMode,
          onRefresh: onRefresh,
        ),
      ],
    );
  }

  /// The video, the touch surface over it, and the two things that must be legible
  /// without tapping anything: which pointer mode is active, and whether a refresh has
  /// given up.
  Widget _screen() {
    return Stack(
      children: [
        Positioned.fill(child: _touchSurface()),
        // Top-LEFT, deliberately: the notification stack and the transcript bubble both
        // claim the top-centre, and the one thing that must never be covered is the
        // answer to "what will my finger do".
        Positioned(
          left: 8,
          top: 8,
          child: PointerModeChip(mode: pointerSettings.mode, onTap: onTogglePointerMode),
        ),
        if (refreshFailure != null)
          Positioned(
            left: 12,
            right: 12,
            top: 48,
            child: _RefreshFailureBanner(
              message: refreshFailure!,
              onReconnect: onReconnect,
            ),
          ),
      ],
    );
  }

  Widget _touchSurface() {
    return Touchpad(
      settings: pointerSettings,
      fit: fit,
      videoSize: videoSize,
      refreshSignal: refreshSignal,
      // --- trackpad mode: relative deltas; clicks land wherever the cursor already is ---
      onMoveRelative: (dx, dy) =>
          socket.send(MsgType.inputMouseMoveRel, MouseMoveRel(dx: dx, dy: dy).toJson()),
      onLeftClick: () {
        socket.send(MsgType.inputMouseDown, const MouseDown(button: 'left').toJson());
        socket.send(MsgType.inputMouseUp, const MouseUp(button: 'left').toJson());
      },
      onRightClick: () {
        socket.send(MsgType.inputMouseDown, const MouseDown(button: 'right').toJson());
        socket.send(MsgType.inputMouseUp, const MouseUp(button: 'right').toJson());
      },
      // --- direct mode: absolute, normalized 0..1 against the laptop's own screen ---
      onMoveAbsolute: (x, y) =>
          socket.send(MsgType.inputMouseMove, MouseMove(x: x, y: y).toJson()),
      onClickAbsolute: (button, x, y) => socket.send(
          MsgType.inputMouseClick, MouseClick(button: button, x: x, y: y).toJson()),
      // --- shared: a double click, a drag and a scroll all act where the pointer IS, and
      // in direct mode the pointer was just put there by an absolute move ---
      onDoubleClick: () => socket.send(
          MsgType.inputMouseDoubleClick, const MouseDoubleClick(button: 'left').toJson()),
      onDragStart: () =>
          socket.send(MsgType.inputMouseDown, const MouseDown(button: 'left').toJson()),
      onDragEnd: () =>
          socket.send(MsgType.inputMouseUp, const MouseUp(button: 'left').toJson()),
      onScroll: (dx, dy) => socket.send(MsgType.inputScroll, Scroll(dx: dx, dy: dy).toJson()),
      child: ScreenView(
        messages: socket.messages,
        binaryFrames: socket.binaryFrames,
        fit: fit,
        videoSize: videoSize,
        refreshSignal: refreshSignal,
      ),
    );
  }
}

/// The always-visible answer to "what will my finger do".
///
/// A mode with no persistent indicator is a mode people get wrong: the two behave
/// completely differently under the same gesture, and discovering which one you are in by
/// tapping is exactly the mistake — in direct mode that tap clicks something. So it is
/// shown, small and translucent, in the corner of the picture, and it is also a button,
/// because the place you look to check is the place you want to change it.
class PointerModeChip extends StatelessWidget {
  const PointerModeChip({super.key, required this.mode, required this.onTap});

  final PointerMode mode;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final direct = mode == PointerMode.direct;
    return Tooltip(
      message: mode.switchTo,
      child: Material(
        key: const Key('pointer-mode-chip'),
        color: NebulaColors.void_.withValues(alpha: 0.66),
        borderRadius: BorderRadius.circular(14),
        child: InkWell(
          borderRadius: BorderRadius.circular(14),
          onTap: onTap,
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                Icon(
                  direct ? Icons.touch_app : Icons.ads_click,
                  size: 14,
                  color: direct ? NebulaColors.accent : NebulaColors.muted,
                ),
                const SizedBox(width: 6),
                Text(
                  mode.label,
                  style: TextStyle(
                    fontSize: 11,
                    fontWeight: FontWeight.w600,
                    color: direct ? NebulaColors.accent : NebulaColors.muted,
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

/// Shown when a soft refresh did not bring the picture back.
///
/// The distinction it draws is the whole point of having two recovery paths. A refresh
/// restarts the stream and unsticks the input on an agent that is still there; nothing it
/// can do will help if the tunnel is gone or the agent has stopped. Leaving "refreshing…"
/// on screen forever would hide that. Saying it plainly, with the button that actually
/// helps, is the same rule the connect screen already follows for a dead address.
class _RefreshFailureBanner extends StatelessWidget {
  const _RefreshFailureBanner({required this.message, this.onReconnect});

  final String message;
  final VoidCallback? onReconnect;

  @override
  Widget build(BuildContext context) {
    return Material(
      key: const Key('refresh-failure-banner'),
      color: NebulaColors.panel.withValues(alpha: 0.96),
      borderRadius: BorderRadius.circular(10),
      child: Padding(
        padding: const EdgeInsets.fromLTRB(12, 10, 8, 8),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Icon(Icons.error_outline, size: 16, color: NebulaColors.warn),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(
                    message,
                    style: const TextStyle(color: NebulaColors.text, fontSize: 12),
                  ),
                ),
              ],
            ),
            if (onReconnect != null)
              Align(
                alignment: Alignment.centerRight,
                child: TextButton(
                  key: const Key('refresh-failure-reconnect'),
                  onPressed: onReconnect,
                  child: const Text('Reconnect'),
                ),
              ),
          ],
        ),
      ),
    );
  }
}

class _StatusStrip extends StatelessWidget {
  const _StatusStrip({
    required this.text,
    required this.activity,
    this.translucent = false,
  });

  final String text;
  final AgentActivity activity;
  final bool translucent;

  @override
  Widget build(BuildContext context) {
    return Container(
      width: double.infinity,
      color: translucent
          ? NebulaColors.void_.withValues(alpha: 0.72)
          : NebulaColors.deep,
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 5),
      child: Row(
        children: [
          Container(
            width: 8,
            height: 8,
            decoration: BoxDecoration(color: activity.color, shape: BoxShape.circle),
          ),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
              text,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(color: NebulaColors.muted, fontSize: 12),
            ),
          ),
        ],
      ),
    );
  }
}

/// The landscape control column. Everything the AppBar used to hold, plus the mic, in
/// the axis that has room to spare.
class _ControlRail extends StatelessWidget {
  const _ControlRail({
    required this.activity,
    required this.isRecording,
    required this.keyboardVisible,
    required this.fit,
    required this.pointerMode,
    required this.refreshing,
    required this.onHoldStart,
    required this.onHoldEnd,
    required this.onHoldCancel,
    required this.onToggleKeyboard,
    required this.onToggleFit,
    required this.onCancelCommand,
    required this.onStop,
    required this.onWindowsKey,
    required this.onAltTab,
    required this.onOpenSettings,
    required this.onTogglePointerMode,
    required this.onRefresh,
  });

  final AgentActivity activity;
  final bool isRecording;
  final bool keyboardVisible;
  final ScreenFit fit;
  final PointerMode pointerMode;
  final bool refreshing;
  final VoidCallback onHoldStart;
  final VoidCallback onHoldEnd;
  final VoidCallback onHoldCancel;
  final VoidCallback onToggleKeyboard;
  final VoidCallback onToggleFit;
  final VoidCallback onCancelCommand;
  final VoidCallback onStop;
  final VoidCallback onWindowsKey;
  final VoidCallback onAltTab;
  final VoidCallback onOpenSettings;
  final VoidCallback onTogglePointerMode;
  final VoidCallback onRefresh;

  @override
  Widget build(BuildContext context) {
    return Container(
      width: railWidth,
      color: NebulaColors.deep.withValues(alpha: 0.9),
      child: SafeArea(
        left: false,
        // Fill the height when there is room, scroll when there isn't. A very short
        // landscape window (a foldable's cover screen, a split-screen pane) otherwise
        // overflows the rail by exactly the amount it is short — caught by
        // test/paired_view_layout_test.dart's 960x340 case.
        child: LayoutBuilder(
          builder: (context, constraints) => SingleChildScrollView(
            child: ConstrainedBox(
              constraints: BoxConstraints(minHeight: constraints.maxHeight),
              child: IntrinsicHeight(
                child: Column(
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: [
            Column(
              children: [
                const SizedBox(height: 8),
                _RailButton(
                  buttonKey: const Key('rail-windows-key'),
                  icon: Icons.window,
                  tooltip: 'Windows key — open the Start menu',
                  onPressed: onWindowsKey,
                ),
                _RailButton(
                  buttonKey: const Key('rail-alt-tab'),
                  icon: Icons.switch_access_shortcut,
                  tooltip: 'Alt+Tab — switch window',
                  onPressed: onAltTab,
                ),
                _RailButton(
                  buttonKey: const Key('rail-keyboard-toggle'),
                  icon: keyboardVisible ? Icons.keyboard_hide : Icons.keyboard,
                  tooltip: keyboardVisible ? 'Hide keyboard' : 'Show keyboard',
                  onPressed: onToggleKeyboard,
                  active: keyboardVisible,
                ),
                // The mode toggle sits with the other things you reach for mid-action
                // rather than in the settings sheet, for the reason the whole feature
                // exists: which mode is right changes several times in a session.
                _RailButton(
                  buttonKey: const Key('rail-pointer-mode'),
                  icon: pointerMode == PointerMode.direct
                      ? Icons.touch_app
                      : Icons.ads_click,
                  tooltip: '${pointerMode.label} — ${pointerMode.switchTo}',
                  onPressed: onTogglePointerMode,
                  active: pointerMode == PointerMode.direct,
                ),
                _RailButton(
                  buttonKey: const Key('rail-refresh'),
                  icon: Icons.refresh,
                  tooltip:
                      'Refresh the screen — a soft reset that keeps this connection',
                  onPressed: onRefresh,
                  active: refreshing,
                ),
                _RailButton(
                  buttonKey: const Key('rail-fit'),
                  icon: fit == ScreenFit.contain
                      ? Icons.fit_screen_outlined
                      : Icons.crop_free,
                  tooltip: '${fit.label} — ${fit.description}',
                  onPressed: onToggleFit,
                ),
                _RailButton(
                  buttonKey: const Key('rail-settings'),
                  icon: Icons.tune,
                  tooltip: 'Trackpad sensitivity',
                  onPressed: onOpenSettings,
                ),
              ],
            ),
            MicButton(
              isRecording: isRecording,
              activity: activity,
              onHoldStart: onHoldStart,
              onHoldEnd: onHoldEnd,
              onHoldCancel: onHoldCancel,
              compact: true,
            ),
            Column(
              children: [
                // Only while there is something to cancel. A permanently-visible cancel
                // is noise; one that appears exactly when Nebula is busy is an answer.
                if (activity.isBusy)
                  _RailButton(
                    icon: Icons.stop_circle_outlined,
                    tooltip: 'Cancel this command',
                    onPressed: onCancelCommand,
                    color: NebulaColors.warn,
                  ),
                _RailButton(
                  icon: Icons.pan_tool,
                  tooltip: 'STOP everything',
                  onPressed: onStop,
                  color: NebulaColors.bad,
                ),
                const SizedBox(height: 8),
              ],
            ),
          ],
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }
}

class _RailButton extends StatelessWidget {
  const _RailButton({
    required this.icon,
    required this.tooltip,
    required this.onPressed,
    this.buttonKey,
    this.color,
    this.active = false,
  });

  final Key? buttonKey;
  final IconData icon;
  final String tooltip;
  final VoidCallback onPressed;
  final Color? color;
  final bool active;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 2),
      child: IconButton(
        key: buttonKey,
        icon: Icon(icon),
        tooltip: tooltip,
        color: color ?? (active ? NebulaColors.accent : NebulaColors.text),
        onPressed: onPressed,
      ),
    );
  }
}

/// The keyboard, as an overlay sheet.
class _KeyboardSheet extends StatelessWidget {
  const _KeyboardSheet({required this.socket, required this.onClose});

  final ControlSocket socket;
  final VoidCallback onClose;

  @override
  Widget build(BuildContext context) {
    return Material(
      color: NebulaColors.panel.withValues(alpha: 0.97),
      child: SafeArea(
        top: false,
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Row(
              children: [
                const SizedBox(width: 12),
                const Text('Keyboard',
                    style: TextStyle(color: NebulaColors.muted, fontSize: 12)),
                const Spacer(),
                IconButton(
                  icon: const Icon(Icons.close, size: 18),
                  tooltip: 'Hide keyboard',
                  onPressed: onClose,
                ),
              ],
            ),
            // Scrollable as a guard against a short landscape window with the system
            // keyboard also up — the panel shrinks rather than overflowing.
            Flexible(
              child: SingleChildScrollView(
                child: KeyboardPanel(
                  onText: (text) =>
                      socket.send(MsgType.inputText, TextInput(text: text).toJson()),
                  onKey: (key, {mods = const []}) => socket.send(
                      MsgType.inputKey, KeyPress(key: key, mods: mods).toJson()),
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }
}
