import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/pairing/qr_scan.dart';

void main() {
  group('normalizeToWebSocketUri', () {
    test('maps https to wss', () {
      final result = normalizeToWebSocketUri(Uri.parse('https://x.trycloudflare.com'));
      expect(result.toString(), 'wss://x.trycloudflare.com');
    });

    test('maps http to ws', () {
      final result = normalizeToWebSocketUri(Uri.parse('http://localhost:8080'));
      expect(result.toString(), 'ws://localhost:8080');
    });

    test('leaves an already-wss URL unchanged', () {
      final result = normalizeToWebSocketUri(Uri.parse('wss://x.trycloudflare.com'));
      expect(result.toString(), 'wss://x.trycloudflare.com');
    });

    test('leaves an already-ws URL unchanged', () {
      final result = normalizeToWebSocketUri(Uri.parse('ws://localhost:8080'));
      expect(result.toString(), 'ws://localhost:8080');
    });

    test('preserves path, port, and query exactly', () {
      // Use a non-default port — Uri.toString() omits a port that matches
      // the scheme's default (443 for wss), which would make this test
      // pass without actually exercising port preservation.
      final result =
          normalizeToWebSocketUri(Uri.parse('https://x.trycloudflare.com:8443/ctrl?v=1'));
      expect(result.toString(), 'wss://x.trycloudflare.com:8443/ctrl?v=1');
    });
  });

  group('PairingQrResult.tryParse', () {
    test('normalizes an https QR payload to wss', () {
      final result = PairingQrResult.tryParse('https://x.trycloudflare.com|s3cr3t');
      expect(result, isNotNull);
      expect(result!.url, 'wss://x.trycloudflare.com');
      expect(result.secret, 's3cr3t');
    });

    test('normalizes an http QR payload to ws', () {
      final result = PairingQrResult.tryParse('http://localhost:8080|s3cr3t');
      expect(result, isNotNull);
      expect(result!.url, 'ws://localhost:8080');
    });

    test('passes an already-wss QR payload through unchanged', () {
      final result = PairingQrResult.tryParse('wss://x.trycloudflare.com|s3cr3t');
      expect(result, isNotNull);
      expect(result!.url, 'wss://x.trycloudflare.com');
    });

    test('rejects a payload with no separator', () {
      expect(PairingQrResult.tryParse('https://x.trycloudflare.com'), isNull);
    });

    test('rejects an unsupported scheme', () {
      expect(PairingQrResult.tryParse('ftp://x.trycloudflare.com|s3cr3t'), isNull);
    });
  });
}
