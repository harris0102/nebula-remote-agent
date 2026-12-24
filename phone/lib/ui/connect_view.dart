/// The unpaired screen: three ways in, and the truth about each of them.
///
/// This used to be one button ("Scan the pairing code"), which was right when the QR was
/// the only credential that worked. It is no longer: the agent now issues a rotating
/// reconnect token (docs/SECURITY.md §2.2a), and a Quick Tunnel keeps its hostname for as
/// long as the agent runs, so an address this phone has used before is usually still the
/// right address. Making someone walk to the laptop to re-scan a code for a computer they
/// connected to an hour ago was solving a problem that no longer existed.
///
/// So there are three routes, in the order they are worth trying:
///
///   1. **Tap a remembered computer.** One tap, no laptop involved. Each row says when it
///      was last used, because a row from four days ago and a row from four minutes ago
///      deserve very different confidence and the list should not flatten them.
///   2. **Paste an address.** For the address copied off the laptop's Pairing tab into a
///      note, a chat, wherever. Accepts a bare host, an `https://` URL, or a whole
///      `url|secret` payload, because that is what people actually paste.
///   3. **Scan the QR.** Always works, and is the ONLY thing that works for a computer
///      this phone has never paired with, or one whose agent has restarted.
///
/// **Failure has to be loud here.** The one genuinely bad outcome is a stored address
/// whose agent has restarted: the hostname is gone, the token with it, and the honest
/// answer is "scan a new code" — not a spinner. [ConnectView] therefore renders a
/// failure banner that names the address that failed and offers to forget it, rather than
/// leaving the user to guess from a stalled progress indicator.
library;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../pairing/connection_store.dart';
import '../transport/control_socket.dart';
import 'theme.dart';

/// Why a connect attempt ended, in words the user can act on.
class ConnectFailure {
  const ConnectFailure({required this.url, required this.message, this.stale = false});

  final String url;
  final String message;

  /// True when the address itself is dead — the tunnel hostname no longer resolves, or
  /// the agent refused a credential it has no record of. Both mean the same thing to the
  /// user (that computer has restarted; scan a new code) and both make the stored entry
  /// worth deleting.
  final bool stale;
}

class ConnectView extends StatefulWidget {
  const ConnectView({
    super.key,
    required this.phase,
    required this.entries,
    required this.onScan,
    required this.onConnectSaved,
    required this.onConnectAddress,
    required this.onForget,
    this.detail,
    this.reconnectAttempt = 0,
    this.failure,
  });

  final ConnectionPhase phase;
  final String? detail;
  final int reconnectAttempt;

  /// Most recent first.
  final List<SavedConnection> entries;

  final VoidCallback onScan;
  final void Function(SavedConnection) onConnectSaved;

  /// The URL bar. Given the raw text; the caller parses it, because the caller is also
  /// what knows whether this phone holds a credential for the resulting address.
  final void Function(String raw) onConnectAddress;

  final void Function(SavedConnection) onForget;

  final ConnectFailure? failure;

  @override
  State<ConnectView> createState() => _ConnectViewState();
}

class _ConnectViewState extends State<ConnectView> {
  final TextEditingController _address = TextEditingController();

  @override
  void dispose() {
    _address.dispose();
    super.dispose();
  }

  Future<void> _pasteFromClipboard() async {
    final data = await Clipboard.getData(Clipboard.kTextPlain);
    final text = data?.text?.trim();
    if (text == null || text.isEmpty) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(const SnackBar(content: Text('Nothing to paste.')));
      }
      return;
    }
    _address.text = text;
  }

  void _submitAddress() {
    final raw = _address.text.trim();
    if (raw.isEmpty) return;
    widget.onConnectAddress(raw);
  }

  @override
  Widget build(BuildContext context) {
    final busy = widget.phase == ConnectionPhase.connecting ||
        widget.phase == ConnectionPhase.pairing;

    return SafeArea(
      child: ListView(
        padding: const EdgeInsets.fromLTRB(20, 24, 20, 32),
        children: [
          const Center(
            child: Text(appName,
                style: TextStyle(
                    fontSize: 38,
                    fontWeight: FontWeight.w200,
                    letterSpacing: 6,
                    color: NebulaColors.text)),
          ),
          const SizedBox(height: 4),
          const Center(
              child: Text(tagline, style: TextStyle(color: NebulaColors.muted))),
          const SizedBox(height: 22),

          if (widget.failure != null) ...[
            _FailureBanner(
              failure: widget.failure!,
              onScan: widget.onScan,
              onForget: () {
                final url = widget.failure!.url;
                final match = widget.entries.where((e) => e.url == url);
                if (match.isNotEmpty) widget.onForget(match.first);
              },
              forgettable:
                  widget.entries.any((e) => e.url == widget.failure!.url),
            ),
            const SizedBox(height: 18),
          ],

          if (busy) ...[
            const Center(child: CircularProgressIndicator(color: NebulaColors.accent)),
            const SizedBox(height: 12),
            Center(
              child: Text(widget.detail ?? 'connecting…',
                  textAlign: TextAlign.center,
                  style: const TextStyle(color: NebulaColors.muted)),
            ),
            const SizedBox(height: 20),
          ],

          // ---- 1. remembered computers ----
          if (widget.entries.isNotEmpty) ...[
            const _SectionLabel('Recent computers'),
            const SizedBox(height: 8),
            for (final entry in widget.entries)
              _SavedRow(
                entry: entry,
                onTap: busy ? null : () => widget.onConnectSaved(entry),
                onForget: () => widget.onForget(entry),
              ),
            const SizedBox(height: 8),
            const Text(
              'These stay usable until that computer restarts Nebula — then the address '
              'changes and you need a new code.',
              style: TextStyle(color: NebulaColors.faint, fontSize: 12),
            ),
            const SizedBox(height: 24),
          ],

          // ---- 2. paste an address ----
          const _SectionLabel('Connect to an address'),
          const SizedBox(height: 8),
          TextField(
            key: const Key('connect-url-field'),
            controller: _address,
            autocorrect: false,
            enableSuggestions: false,
            keyboardType: TextInputType.url,
            textInputAction: TextInputAction.go,
            onSubmitted: (_) => _submitAddress(),
            style: const TextStyle(color: NebulaColors.text, fontSize: 14),
            decoration: InputDecoration(
              isDense: true,
              border: const OutlineInputBorder(),
              hintText: 'name.trycloudflare.com',
              hintStyle: const TextStyle(color: NebulaColors.faint),
              suffixIcon: IconButton(
                key: const Key('connect-url-paste'),
                icon: const Icon(Icons.content_paste, size: 18),
                tooltip: 'Paste',
                onPressed: _pasteFromClipboard,
              ),
            ),
          ),
          const SizedBox(height: 10),
          FilledButton.icon(
            key: const Key('connect-url-go'),
            onPressed: busy ? null : _submitAddress,
            icon: const Icon(Icons.link),
            label: const Text('Connect'),
          ),
          const SizedBox(height: 6),
          const Text(
            'Copy this from the Pairing tab of Nebula on your computer. An address alone '
            'only works for a computer this phone has already paired with.',
            style: TextStyle(color: NebulaColors.faint, fontSize: 12),
          ),
          const SizedBox(height: 24),

          // ---- 3. the QR, which always works ----
          const _SectionLabel('New computer'),
          const SizedBox(height: 8),
          OutlinedButton.icon(
            key: const Key('connect-scan'),
            onPressed: widget.onScan,
            icon: const Icon(Icons.qr_code_scanner),
            label: const Text('Scan the pairing code'),
            style: OutlinedButton.styleFrom(
              padding: const EdgeInsets.symmetric(horizontal: 22, vertical: 14),
            ),
          ),
          const SizedBox(height: 14),
          Text(
            _explain(widget.phase, widget.detail, widget.reconnectAttempt),
            style: const TextStyle(color: NebulaColors.faint, fontSize: 13),
          ),
        ],
      ),
    );
  }

  static String _explain(ConnectionPhase phase, String? detail, int attempt) {
    return switch (phase) {
      ConnectionPhase.rejected =>
        'That code was rejected — your computer has restarted since it was made. '
            'Open Nebula on the computer and scan the new code.',
      ConnectionPhase.disconnected when attempt > 0 =>
        'Lost the connection. Retrying in the background (attempt $attempt). '
            'If your computer restarted, the address has changed — scan a new code.',
      ConnectionPhase.error => detail ?? 'Something went wrong connecting.',
      _ => 'Open Nebula on your computer and scan the code it shows.',
    };
  }
}

class _SectionLabel extends StatelessWidget {
  const _SectionLabel(this.text);

  final String text;

  @override
  Widget build(BuildContext context) => Text(
        text.toUpperCase(),
        style: const TextStyle(
          color: NebulaColors.muted,
          fontSize: 11,
          letterSpacing: 1.4,
          fontWeight: FontWeight.w600,
        ),
      );
}

/// One remembered address: tap the row to reconnect, copy the address, or forget it.
class _SavedRow extends StatelessWidget {
  const _SavedRow({required this.entry, required this.onTap, required this.onForget});

  final SavedConnection entry;
  final VoidCallback? onTap;
  final VoidCallback onForget;

  @override
  Widget build(BuildContext context) {
    return Card(
      margin: const EdgeInsets.only(bottom: 8),
      color: NebulaColors.panel,
      child: ListTile(
        key: Key('saved-${entry.url}'),
        onTap: onTap,
        contentPadding: const EdgeInsets.fromLTRB(14, 4, 4, 4),
        title: Text(
          entry.agentName.isNotEmpty ? entry.agentName : entry.displayUrl,
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: const TextStyle(color: NebulaColors.text, fontSize: 15),
        ),
        subtitle: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            // Plain Text, NOT SelectableText. A selectable subtitle sits in the middle
            // of the row and eats the tap gesture, so tapping the address — the most
            // natural place to tap — did nothing at all. Copying is the copy button's
            // job; being tappable everywhere is the row's.
            Text(
              entry.displayUrl,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(color: NebulaColors.muted, fontSize: 12),
            ),
            Text(
              entry.resume.isEmpty
                  ? 'last used ${entry.lastUsedLabel} · needs the QR code'
                  : 'last used ${entry.lastUsedLabel}',
              style: const TextStyle(color: NebulaColors.faint, fontSize: 11),
            ),
          ],
        ),
        trailing: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            IconButton(
              key: Key('copy-${entry.url}'),
              icon: const Icon(Icons.copy, size: 18),
              tooltip: 'Copy address',
              color: NebulaColors.muted,
              onPressed: () {
                Clipboard.setData(ClipboardData(text: entry.url));
                ScaffoldMessenger.of(context).showSnackBar(
                  const SnackBar(content: Text('Address copied.')),
                );
              },
            ),
            IconButton(
              key: Key('forget-${entry.url}'),
              icon: const Icon(Icons.delete_outline, size: 18),
              tooltip: 'Forget this computer',
              color: NebulaColors.muted,
              onPressed: onForget,
            ),
          ],
        ),
      ),
    );
  }
}

/// A failed connect, said out loud. The alternative — a spinner that stops — is what made
/// a dead address feel like a broken app.
class _FailureBanner extends StatelessWidget {
  const _FailureBanner({
    required this.failure,
    required this.onScan,
    required this.onForget,
    required this.forgettable,
  });

  final ConnectFailure failure;
  final VoidCallback onScan;
  final VoidCallback onForget;
  final bool forgettable;

  @override
  Widget build(BuildContext context) {
    return Container(
      key: const Key('connect-failure'),
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: NebulaColors.bad.withValues(alpha: 0.12),
        border: Border.all(color: NebulaColors.bad.withValues(alpha: 0.5)),
        borderRadius: BorderRadius.circular(10),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              const Icon(Icons.link_off, size: 18, color: NebulaColors.bad),
              const SizedBox(width: 8),
              Expanded(
                child: Text(
                  failure.message,
                  style: const TextStyle(color: NebulaColors.text, fontSize: 13),
                ),
              ),
            ],
          ),
          const SizedBox(height: 8),
          Text(
            failure.url,
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            style: const TextStyle(color: NebulaColors.faint, fontSize: 11),
          ),
          const SizedBox(height: 10),
          Wrap(
            spacing: 8,
            children: [
              FilledButton.icon(
                onPressed: onScan,
                icon: const Icon(Icons.qr_code_scanner, size: 18),
                label: const Text('Scan a new code'),
              ),
              if (forgettable && failure.stale)
                TextButton(
                  key: const Key('connect-failure-forget'),
                  onPressed: onForget,
                  child: const Text('Forget it'),
                ),
            ],
          ),
        ],
      ),
    );
  }
}
