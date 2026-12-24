/// Hold-to-talk, the transcript, and the cancel affordance.
///
/// Voice is the primary interface (root CLAUDE.md §1), so the mic is never toggled away
/// and never competes for space with anything else — it has its own row in portrait and
/// its own place in the landscape rail.
///
/// The cancel button is the other half of this file and is new. `control.stop` already
/// existed, but it is the panic button: it halts everything AND tears down the screen
/// stream. Changing your mind about one command — a plan that is taking 30 seconds, a
/// misheard request already being acted on — is a much smaller thing to want, and making
/// people use the panic button for it means they either wait it out or lose their video.
/// So a cancel appears exactly while Nebula is busy, sends `control.cancel`, and says so
/// immediately rather than waiting for the agent to confirm.
library;

import 'package:flutter/material.dart';

import 'theme.dart';

class VoiceBar extends StatelessWidget {
  const VoiceBar({
    super.key,
    required this.activity,
    required this.onHoldStart,
    required this.onHoldEnd,
    required this.onHoldCancel,
    required this.onCancelCommand,
    this.transcript,
    this.isRecording = false,
  });

  final AgentActivity activity;
  final String? transcript;
  final bool isRecording;
  final VoidCallback onHoldStart;
  final VoidCallback onHoldEnd;
  final VoidCallback onHoldCancel;
  final VoidCallback onCancelCommand;

  @override
  Widget build(BuildContext context) {
    return Container(
      color: NebulaColors.deep.withValues(alpha: 0.92),
      padding: const EdgeInsets.fromLTRB(12, 8, 12, 8),
      child: SafeArea(
        top: false,
        child: Row(
          children: [
            MicButton(
              isRecording: isRecording,
              activity: activity,
              onHoldStart: onHoldStart,
              onHoldEnd: onHoldEnd,
              onHoldCancel: onHoldCancel,
            ),
            const SizedBox(width: 12),
            Expanded(
              child: _Caption(
                activity: activity,
                transcript: transcript,
                isRecording: isRecording,
              ),
            ),
            // Present only while there is a command to cancel — see the library comment.
            if (activity.isBusy)
              Padding(
                padding: const EdgeInsets.only(left: 8),
                child: TextButton.icon(
                  onPressed: onCancelCommand,
                  icon: const Icon(Icons.stop_circle_outlined, size: 18),
                  label: const Text('Cancel'),
                  style: TextButton.styleFrom(foregroundColor: NebulaColors.warn),
                ),
              ),
          ],
        ),
      ),
    );
  }
}

class _Caption extends StatelessWidget {
  const _Caption({
    required this.activity,
    required this.transcript,
    required this.isRecording,
  });

  final AgentActivity activity;
  final String? transcript;
  final bool isRecording;

  @override
  Widget build(BuildContext context) {
    final heard = transcript;
    if (isRecording) {
      return const Text('Listening…',
          style: TextStyle(color: NebulaColors.accent, fontWeight: FontWeight.w600));
    }
    if (activity.isBusy) {
      return Row(
        children: [
          const SizedBox(
            width: 12, height: 12,
            child: CircularProgressIndicator(strokeWidth: 2, color: NebulaColors.cyan),
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Text(
              heard?.isNotEmpty == true ? heard! : activity.label,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(color: NebulaColors.muted),
            ),
          ),
        ],
      );
    }
    if (heard != null && heard.isNotEmpty) {
      return Text(heard,
          maxLines: 2,
          overflow: TextOverflow.ellipsis,
          style: const TextStyle(color: NebulaColors.text));
    }
    return const Text('Hold to talk',
        style: TextStyle(color: NebulaColors.faint));
  }
}

/// The hold-to-talk button. Shared by the portrait bar and the landscape rail so the
/// gesture behaves identically in both.
class MicButton extends StatelessWidget {
  const MicButton({
    super.key,
    required this.isRecording,
    required this.activity,
    required this.onHoldStart,
    required this.onHoldEnd,
    required this.onHoldCancel,
    this.compact = false,
  });

  final bool isRecording;
  final AgentActivity activity;
  final VoidCallback onHoldStart;
  final VoidCallback onHoldEnd;
  final VoidCallback onHoldCancel;
  final bool compact;

  @override
  Widget build(BuildContext context) {
    final size = compact ? 60.0 : 64.0;
    return GestureDetector(
      onTapDown: (_) => onHoldStart(),
      onTapUp: (_) => onHoldEnd(),
      onTapCancel: onHoldCancel,
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 180),
        width: size,
        height: size,
        decoration: BoxDecoration(
          shape: BoxShape.circle,
          color: isRecording ? NebulaColors.accent : NebulaColors.raised,
          boxShadow: isRecording
              ? [
                  BoxShadow(
                    color: NebulaColors.accent.withValues(alpha: 0.55),
                    blurRadius: 22,
                    spreadRadius: 3,
                  ),
                ]
              : null,
          border: Border.all(
            color: isRecording ? NebulaColors.accent : NebulaColors.border,
            width: 1.5,
          ),
        ),
        child: Icon(
          isRecording ? Icons.mic : Icons.mic_none,
          color: isRecording ? Colors.white : NebulaColors.text,
          size: compact ? 26 : 28,
        ),
      ),
    );
  }
}

/// The last thing Nebula heard, floated over the video in landscape where there is no
/// row to put it in.
class TranscriptBubble extends StatelessWidget {
  const TranscriptBubble({super.key, required this.text});

  final String text;

  @override
  Widget build(BuildContext context) {
    return Align(
      alignment: Alignment.topCenter,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
        decoration: BoxDecoration(
          color: NebulaColors.void_.withValues(alpha: 0.8),
          borderRadius: BorderRadius.circular(18),
          border: Border.all(color: NebulaColors.border),
        ),
        child: Text(
          text,
          maxLines: 2,
          overflow: TextOverflow.ellipsis,
          style: const TextStyle(color: NebulaColors.text, fontSize: 13),
        ),
      ),
    );
  }
}
