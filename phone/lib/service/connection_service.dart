/// Keeping the connection alive when the screen goes off — and being honest about the
/// limits of that.
///
/// **The problem.** Android suspends an app's process shortly after it stops being
/// visible. A WebSocket held by an ordinary Dart isolate dies with it, which is why the
/// app used to disconnect every time the screen turned off or the user switched away for
/// ten seconds.
///
/// **The only supported fix** is a foreground service: a component the system agrees to
/// keep running, in exchange for a permanently visible notification. That notification is
/// not a nuisance to be minimised — it is the trade the platform offers, and hiding it is
/// not an option Android provides. So Nebula makes it *useful*: it shows the connection
/// state, and tapping it opens the app.
///
/// **What this genuinely fixes:** screen-off, app-switching, and short backgrounding. The
/// socket survives all three, and with `transport/reconnect.dart`'s backoff it also
/// survives Wi-Fi/cellular handover and a brief tunnel hiccup.
///
/// **What it cannot fix, and why:**
///
///   * **Swiping the app away, or Force Stop.** Android treats both as the user saying
///     "stop this", and it kills the service with the task. There is no flag that
///     overrides that, and an app that tried to come back from a force-stop would be
///     malware behaviour. Nebula does not try.
///   * **A restarted agent.** The laptop mints a new pairing secret and Cloudflare hands
///     out a NEW tunnel hostname at every agent start, so the stored address is dead and
///     no amount of reconnecting will reach it. Re-scanning the QR is unavoidable — the
///     UI says so instead of retrying into a void.
///   * **Aggressive vendor battery managers.** Xiaomi, Huawei, Samsung and others kill
///     foreground services that ordinary Android keeps. Nothing an app can do about that
///     except tell the user where the setting is.
///
/// **Idle mode** is the battery half. A control channel costs almost nothing; a 15fps
/// JPEG stream costs a great deal. When the app stops being visible, Nebula asks the
/// agent to stop the video and keeps the control channel — so a session left connected
/// all afternoon is cheap, and the screen comes back the moment you look at it.
library;

import 'dart:developer' as developer;

import 'package:flutter_foreground_task/flutter_foreground_task.dart';

import '../ui/theme.dart';

const _logName = 'service.connection';

/// The notification channel the service runs under. One channel, named for what it is,
/// so it can be silenced independently of Nebula's alerts.
const String channelId = 'nebula_connection';
const String channelName = 'Nebula connection';

class ConnectionService {
  ConnectionService._();

  static bool _initialised = false;

  /// Configure the service. Safe to call more than once.
  static void init() {
    if (_initialised) return;
    _initialised = true;
    FlutterForegroundTask.initCommunicationPort();
    FlutterForegroundTask.init(
      androidNotificationOptions: AndroidNotificationOptions(
        channelId: channelId,
        channelName: channelName,
        channelDescription:
            'Keeps $appName connected to your computer while the screen is off.',
        // LOW: persistent but silent. The channel has to exist and be visible; it does
        // not have to make a sound every time the connection state changes.
        channelImportance: NotificationChannelImportance.LOW,
        priority: NotificationPriority.LOW,
      ),
      iosNotificationOptions: const IOSNotificationOptions(),
      foregroundTaskOptions: ForegroundTaskOptions(
        // The service exists to hold a socket open, not to do periodic work. A long
        // interval keeps it from waking the CPU for nothing; the socket's own traffic is
        // what actually keeps the process alive.
        eventAction: ForegroundTaskEventAction.repeat(60000),
        autoRunOnBoot: false,
        allowWakeLock: true,
        allowWifiLock: true,
      ),
    );
  }

  /// Ask for the permissions the service needs. Returns whether it can run.
  ///
  /// Android 13+ requires POST_NOTIFICATIONS before a foreground service notification can
  /// be shown at all. Denied is a real answer — the caller degrades to a
  /// foreground-only session rather than pretending persistence works.
  static Future<bool> ensurePermissions() async {
    if (!await FlutterForegroundTask.checkNotificationPermission()
        .then((status) => status == NotificationPermission.granted)) {
      final result = await FlutterForegroundTask.requestNotificationPermission();
      if (result != NotificationPermission.granted) {
        developer.log('notification permission denied — no background persistence',
            name: _logName, level: 900);
        return false;
      }
    }
    return true;
  }

  static Future<void> start({required String text}) async {
    if (await FlutterForegroundTask.isRunningService) {
      await update(text: text);
      return;
    }
    developer.log('starting the foreground service', name: _logName);
    await FlutterForegroundTask.startService(
      notificationTitle: appName,
      notificationText: text,
      callback: _serviceEntryPoint,
    );
  }

  static Future<void> update({required String text}) async {
    if (!await FlutterForegroundTask.isRunningService) return;
    await FlutterForegroundTask.updateService(
      notificationTitle: appName,
      notificationText: text,
    );
  }

  static Future<void> stop() async {
    if (!await FlutterForegroundTask.isRunningService) return;
    developer.log('stopping the foreground service', name: _logName);
    await FlutterForegroundTask.stopService();
  }

  /// What the notification says, given the connection state. Pure so it can be tested,
  /// and short because a notification line is short.
  static String describe({
    required bool connected,
    required String agentName,
    required bool videoPaused,
  }) {
    if (!connected) return 'Reconnecting to your computer…';
    final where = agentName.isEmpty ? 'your computer' : agentName;
    return videoPaused
        ? 'Connected to $where · screen paused to save battery'
        : 'Connected to $where';
  }
}

/// The service's own isolate entry point.
///
/// Deliberately almost empty. The socket lives in the UI isolate; this task's only job is
/// to BE a foreground service, which is what stops Android suspending the process the
/// socket is in. Doing real work here would mean running a second connection in a second
/// isolate and reconciling them, which is a great deal of complexity for no benefit.
@pragma('vm:entry-point')
void _serviceEntryPoint() {
  FlutterForegroundTask.setTaskHandler(_KeepAliveHandler());
}

class _KeepAliveHandler extends TaskHandler {
  @override
  Future<void> onStart(DateTime timestamp, TaskStarter starter) async {
    developer.log('foreground service started', name: _logName);
  }

  @override
  void onRepeatEvent(DateTime timestamp) {
    // Nothing to do: existing is the job.
  }

  @override
  Future<void> onDestroy(DateTime timestamp) async {
    developer.log('foreground service stopped', name: _logName);
  }

  @override
  void onNotificationPressed() {
    FlutterForegroundTask.launchApp();
  }
}
