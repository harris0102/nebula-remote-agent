/// Scans the pairing QR and parses `url|secret` (tunnel URL + pairing
/// secret) per docs/ARCHITECTURE.md §5 ("Agent generates a session pairing
/// secret → renders QR = {url, secret}").
library;

import 'dart:developer' as developer;

import 'package:flutter/material.dart';
import 'package:mobile_scanner/mobile_scanner.dart';

/// Maps `https`/`http` to `wss`/`ws` (Cloudflare Quick Tunnel URLs are
/// handed out as https://, but `WebSocketChannel.connect` requires a ws/wss
/// scheme). Already-ws/wss URLs pass through unchanged. Host, port, path,
/// query, and fragment are preserved exactly — only the scheme changes.
Uri normalizeToWebSocketUri(Uri uri) {
  switch (uri.scheme) {
    case 'https':
      return uri.replace(scheme: 'wss');
    case 'http':
      return uri.replace(scheme: 'ws');
    default:
      return uri;
  }
}

/// Normalizes a URL a human typed or pasted into something [PairingQrResult] can use.
///
/// Accepts what people actually paste: a bare host (`abc-def.trycloudflare.com`), an
/// `https://` URL copied off the laptop's Pairing tab, or an already-`wss://` one. Returns
/// null for anything that isn't a plausible address, so the URL bar can say so instead of
/// opening a socket to nonsense.
Uri? parsePastedAddress(String raw) {
  var text = raw.trim();
  if (text.isEmpty) return null;
  // Tolerate a pasted full QR payload — people copy the whole thing.
  final bar = text.indexOf('|');
  if (bar > 0) text = text.substring(0, bar).trim();
  if (!text.contains('://')) text = 'https://$text';

  final uri = Uri.tryParse(text);
  if (uri == null) return null;
  if (!const {'ws', 'wss', 'http', 'https'}.contains(uri.scheme)) return null;
  // A host with no dot is not an address someone meant to type; it is a typo, and
  // connecting to it produces a slow DNS failure instead of a fast, clear message.
  if (!uri.hasAuthority || !uri.host.contains('.')) return null;
  return normalizeToWebSocketUri(uri);
}

/// Result of a successful QR scan: the tunnel URL and pairing secret.
class PairingQrResult {
  final String url;
  final String secret;

  /// A reconnect token from a previous successful pairing with the SAME running agent
  /// (docs/SECURITY.md §2.2a). Empty until one has been earned. When present it is what
  /// actually gets the phone back in — the QR `secret` beside it has already been burned,
  /// because the agent consumes it on first use.
  final String resume;

  const PairingQrResult({
    required this.url,
    required this.secret,
    this.resume = '',
  });

  PairingQrResult copyWith({String? secret, String? resume}) => PairingQrResult(
        url: url,
        secret: secret ?? this.secret,
        resume: resume ?? this.resume,
      );

  /// Parses `url|secret`. Returns null if the payload doesn't match.
  ///
  /// The URL is normalized to a ws/wss scheme here (see
  /// [normalizeToWebSocketUri]) so every downstream consumer — the socket
  /// connect call, logging, and UI — sees a URL it can actually use.
  static PairingQrResult? tryParse(String raw) {
    final trimmed = raw.trim();
    final sep = trimmed.indexOf('|');
    if (sep <= 0 || sep == trimmed.length - 1) return null;
    final rawUrl = trimmed.substring(0, sep).trim();
    final secret = trimmed.substring(sep + 1).trim();
    if (rawUrl.isEmpty || secret.isEmpty) return null;

    final uri = Uri.tryParse(rawUrl);
    if (uri == null) return null;
    if (!const {'ws', 'wss', 'http', 'https'}.contains(uri.scheme)) {
      return null;
    }

    return PairingQrResult(
      url: normalizeToWebSocketUri(uri).toString(),
      secret: secret,
    );
  }
}

/// Full-screen QR scanner. Pops with a [PairingQrResult] on success.
class QrScanPage extends StatefulWidget {
  const QrScanPage({super.key});

  @override
  State<QrScanPage> createState() => _QrScanPageState();
}

class _QrScanPageState extends State<QrScanPage> {
  final MobileScannerController _controller = MobileScannerController(
    detectionSpeed: DetectionSpeed.noDuplicates,
  );
  bool _handled = false;
  String? _lastError;

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  void _onDetect(BarcodeCapture capture) {
    if (_handled) return;
    for (final barcode in capture.barcodes) {
      final raw = barcode.rawValue;
      if (raw == null) continue;
      final parsed = PairingQrResult.tryParse(raw);
      if (parsed != null) {
        _handled = true;
        developer.log('QR parsed: url=${parsed.url}', name: 'pairing.qr');
        Navigator.of(context).pop(parsed);
        return;
      } else {
        developer.log('QR payload did not match url|secret: $raw',
            name: 'pairing.qr');
        setState(() => _lastError = 'Unrecognized QR code — expected url|secret');
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('Scan pairing QR')),
      body: Stack(
        fit: StackFit.expand,
        children: [
          MobileScanner(controller: _controller, onDetect: _onDetect),
          _buildOverlay(),
          if (_lastError != null)
            Positioned(
              bottom: 32,
              left: 16,
              right: 16,
              child: Material(
                color: Colors.transparent,
                child: Container(
                  padding: const EdgeInsets.all(12),
                  decoration: BoxDecoration(
                    color: Colors.black87,
                    borderRadius: BorderRadius.circular(8),
                  ),
                  child: Text(
                    _lastError!,
                    style: const TextStyle(color: Colors.white),
                    textAlign: TextAlign.center,
                  ),
                ),
              ),
            ),
        ],
      ),
    );
  }

  Widget _buildOverlay() {
    return IgnorePointer(
      child: Center(
        child: Container(
          width: 260,
          height: 260,
          decoration: BoxDecoration(
            border: Border.all(color: Colors.white70, width: 2),
            borderRadius: BorderRadius.circular(16),
          ),
        ),
      ),
    );
  }
}
