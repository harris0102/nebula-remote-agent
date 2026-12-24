/// Unprompted alerts from Nebula, and how long ago they actually happened.
///
/// A trigger fires when nobody asked — including while the app was closed — so its
/// message reaches the phone at whatever moment the app next connects. That makes the
/// TIMESTAMP the important part: "your computer started", delivered the instant you open
/// the app, reads as a live intrusion warning unless the banner can say it was raised
/// four hours ago and had been waiting. For the security-awareness case this feature
/// exists to serve, that misreading is the one that matters.
///
/// Banners stay until dismissed rather than sliding away, for the same reason: a queued
/// backlog can be delivered all at once at pairing, and a stack of snackbars would push
/// each other off screen before anyone read them.
library;

import 'package:flutter/material.dart';

import '../protocol/messages.dart';
import 'theme.dart';

/// How many banners are shown at once. A backlog of twenty startup alerts is a list, not
/// a set of banners — beyond this the rest are summarised on one line.
const int maxVisibleBanners = 3;

class NotificationStack extends StatelessWidget {
  const NotificationStack({
    super.key,
    required this.notifications,
    required this.onDismiss,
  });

  final List<AgentNotify> notifications;
  final void Function(AgentNotify) onDismiss;

  @override
  Widget build(BuildContext context) {
    if (notifications.isEmpty) return const SizedBox.shrink();
    final visible = notifications.take(maxVisibleBanners).toList();
    final hidden = notifications.length - visible.length;

    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        for (final notification in visible)
          NotificationBanner(
            notification: notification,
            onDismiss: () => onDismiss(notification),
          ),
        if (hidden > 0)
          Container(
            width: double.infinity,
            color: NebulaColors.accentDim,
            padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 6),
            child: Text(
              '$hidden more alert${hidden == 1 ? '' : 's'} waiting',
              style: const TextStyle(color: Colors.white70, fontSize: 12),
            ),
          ),
      ],
    );
  }
}

class NotificationBanner extends StatelessWidget {
  const NotificationBanner({
    super.key,
    required this.notification,
    required this.onDismiss,
  });

  final AgentNotify notification;
  final VoidCallback onDismiss;

  @override
  Widget build(BuildContext context) {
    final age = notification.age;
    final subtitle = [
      if (notification.body.isNotEmpty) notification.body,
      if (notification.queued)
        age.isNotEmpty
            ? 'Raised $age, while your phone was offline.'
            : 'Delivered from the queue.',
    ].join('\n');

    return Material(
      color: notification.queued
          ? NebulaColors.accentDim
          : NebulaColors.accent.withValues(alpha: 0.92),
      child: SafeArea(
        bottom: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(14, 10, 4, 10),
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Padding(
                padding: const EdgeInsets.only(top: 2, right: 10),
                child: Icon(
                  notification.queued
                      ? Icons.history_toggle_off
                      : Icons.notifications_active,
                  color: Colors.white,
                  size: 20,
                ),
              ),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      notification.title,
                      style: const TextStyle(
                        color: Colors.white,
                        fontWeight: FontWeight.bold,
                        fontSize: 15,
                      ),
                    ),
                    if (subtitle.isNotEmpty)
                      Padding(
                        padding: const EdgeInsets.only(top: 3),
                        child: Text(
                          subtitle,
                          style: TextStyle(
                            color: Colors.white.withValues(alpha: 0.88),
                            fontSize: 12,
                          ),
                        ),
                      ),
                  ],
                ),
              ),
              IconButton(
                icon: const Icon(Icons.close, color: Colors.white70, size: 20),
                tooltip: 'Dismiss',
                onPressed: onDismiss,
              ),
            ],
          ),
        ),
      ),
    );
  }
}
