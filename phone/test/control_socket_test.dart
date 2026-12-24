/// Regression coverage for a real device bug: pairing failed with
/// "Failed host lookup" for a tunnel hostname. Fresh Cloudflare Quick Tunnel
/// hostnames can take a few seconds to become DNS-resolvable, and scanning a
/// QR from a since-restarted agent means the hostname is gone for good — the
/// phone should retry the former briefly and give a clear "re-scan" message
/// for the latter, rather than surfacing a raw exception either way.
library;

import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/pairing/qr_scan.dart';
import 'package:nebula_phone/protocol/messages.dart';
import 'package:nebula_phone/transport/control_socket.dart';

import 'support/binary_frame_builder.dart';

/// Starts a real local WebSocket server standing in for the agent, upgrades
/// the first connection, and replies `pair.ok` to any `pair.hello` it sees.
/// Returns the server (close it in a tearDown) and a Future that resolves to
/// the server-side WebSocket once a phone connects, so the test can then
/// push arbitrary binary/text frames at it.
Future<(HttpServer, Future<WebSocket>)> _startFakeAgentServer() async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  final serverWs = Completer<WebSocket>();
  server.listen((request) async {
    final ws = await WebSocketTransformer.upgrade(request);
    serverWs.complete(ws);
    ws.listen((msg) {
      if (msg is! String) return;
      final decoded = jsonDecode(msg) as Map<String, dynamic>;
      if (decoded['type'] == 'pair.hello') {
        ws.add(jsonEncode({
          'v': 1,
          'type': 'pair.ok',
          'id': 'srv-pairok',
          'seq': 0,
          'ts': 0,
          'session': null,
          'data': {
            'session': 'tok123',
            'agent_name': 'test-agent',
            'capabilities': <String, dynamic>{},
          },
        }));
      }
    });
  });
  return (server, serverWs.future);
}

void main() {
  group('looksLikeHostLookupFailure', () {
    test('matches the real dart:io "Failed host lookup" wording', () {
      expect(
        looksLikeHostLookupFailure(
          Exception("SocketException: Failed host lookup: 'x.trycloudflare.com' "
              '(OS Error: No address associated with hostname, errno = 7)'),
        ),
        isTrue,
      );
    });

    test('matches when wrapped as WebSocketChannelException (web_socket_channel behavior)', () {
      expect(
        looksLikeHostLookupFailure(
          Exception("WebSocketChannelException: SocketException: Failed host lookup: "
              "'x.trycloudflare.com'"),
        ),
        isTrue,
      );
    });

    test('is case-insensitive', () {
      expect(looksLikeHostLookupFailure(Exception('FAILED HOST LOOKUP: x')), isTrue);
    });

    test('does not match unrelated connect/pairing errors', () {
      expect(looksLikeHostLookupFailure(Exception('Connection refused')), isFalse);
      expect(looksLikeHostLookupFailure(Exception('TimeoutException')), isFalse);
      expect(
        looksLikeHostLookupFailure(Exception('WebSocketChannelException: pair.reject: bad secret')),
        isFalse,
      );
    });
  });

  group('ControlSocket.connectAndPair host-lookup retry', () {
    test(
      'retries a genuinely unresolvable host and surfaces a re-scan message after exhausting retries',
      () async {
        final socket = ControlSocket();
        addTearDown(socket.dispose);

        final phases = <ConnectionPhase>[];
        socket.stateStream.listen((s) => phases.add(s.phase));

        // .invalid is reserved by RFC 2606 and guaranteed to never resolve —
        // a real, deterministic host-lookup failure without depending on any
        // specific network condition.
        const qr = PairingQrResult(
          url: 'wss://this-host-does-not-exist-remote-agent-test.invalid',
          secret: 'irrelevant',
        );

        await expectLater(
          socket.connectAndPair(
            qr,
            deviceName: 'test-device',
            maxHostLookupRetries: 1,
            hostLookupRetryBackoff: const Duration(milliseconds: 10),
            pairTimeout: const Duration(seconds: 2),
          ),
          throwsA(anything),
        );

        // The state field is updated synchronously before the throw; the
        // broadcast stream's listener callback fires on a later microtask,
        // so give it a turn before asserting on the recorded phase history.
        await Future<void>.delayed(Duration.zero);

        expect(socket.state.phase, ConnectionPhase.error);
        expect(socket.state.detail, contains('re-scan'));
        expect(phases, contains(ConnectionPhase.connecting));
        expect(phases, contains(ConnectionPhase.error));
      },
      timeout: const Timeout(Duration(seconds: 30)),
    );
  });

  group('binary vs text message routing (Fix 3 — real local WebSocket)', () {
    // The WebSocket carries two message kinds on one connection: JSON
    // envelopes (text frames) and binary video frames. These tests exercise
    // the ACTUAL routing in _onRawMessage/_onBinaryMessage against a real
    // local socket — not just the pure UnpackedBinaryFrame.parse logic
    // (covered separately in binary_frame_test.dart).

    test('binary frames route to binaryFrames; JSON envelopes route to messages', () async {
      final (server, serverWsFuture) = await _startFakeAgentServer();
      addTearDown(() => server.close(force: true));

      final socket = ControlSocket();
      addTearDown(socket.dispose);

      final qr = PairingQrResult(url: 'ws://127.0.0.1:${server.port}', secret: 's3cr3t');
      await socket.connectAndPair(qr, deviceName: 'test-phone');
      final serverWs = await serverWsFuture;

      final receivedFrames = <UnpackedBinaryFrame>[];
      final receivedMessages = <Envelope>[];
      socket.binaryFrames.listen(receivedFrames.add);
      socket.messages.listen(receivedMessages.add);

      final frameBytes =
          buildFrame(seq: 7, tsMs: 123456, width: 10, height: 5, imageBytes: const [9, 8, 7]);
      serverWs.add(frameBytes);
      serverWs.add(jsonEncode({
        'v': 1,
        'type': 'agent.status',
        'id': 'srv-status',
        'seq': 1,
        'ts': 0,
        'session': null,
        'data': {'state': 'thinking', 'message': ''},
      }));

      await Future<void>.delayed(const Duration(milliseconds: 200));

      expect(receivedFrames, hasLength(1));
      expect(receivedFrames.first.seq, 7);
      expect(receivedFrames.first.width, 10);
      expect(receivedFrames.first.height, 5);
      expect(receivedFrames.first.imageBytes, const [9, 8, 7]);

      expect(receivedMessages.any((e) => e.type == MsgType.agentStatus), isTrue);
      // Binary frames must never leak into the JSON messages stream, and
      // JSON messages must never appear on binaryFrames.
      expect(receivedMessages.any((e) => e.type == MsgType.videoFrame), isFalse);
    }, timeout: const Timeout(Duration(seconds: 15)));

    test('malformed binary data is dropped without crashing the connection', () async {
      final (server, serverWsFuture) = await _startFakeAgentServer();
      addTearDown(() => server.close(force: true));

      final socket = ControlSocket();
      addTearDown(socket.dispose);

      final qr = PairingQrResult(url: 'ws://127.0.0.1:${server.port}', secret: 's3cr3t');
      await socket.connectAndPair(qr, deviceName: 'test-phone');
      final serverWs = await serverWsFuture;

      final receivedFrames = <UnpackedBinaryFrame>[];
      final receivedMessages = <Envelope>[];
      socket.binaryFrames.listen(receivedFrames.add);
      socket.messages.listen(receivedMessages.add);

      // Too short to even contain a header, and separately a well-formed-
      // length buffer with a bad magic byte — both must be dropped silently
      // rather than crashing the connection.
      serverWs.add(<int>[1, 2, 3]);
      serverWs.add(buildFrame(magic: 0x00, seq: 1, tsMs: 0, width: 1, height: 1, imageBytes: const []));

      // The connection must still be alive afterward — prove it with a
      // normal JSON message that arrives just fine.
      serverWs.add(jsonEncode({
        'v': 1,
        'type': 'agent.status',
        'id': 'srv-status2',
        'seq': 1,
        'ts': 0,
        'session': null,
        'data': {'state': 'done', 'message': ''},
      }));

      await Future<void>.delayed(const Duration(milliseconds: 200));

      expect(receivedFrames, isEmpty);
      expect(receivedMessages.any((e) => e.type == MsgType.agentStatus), isTrue);
      expect(socket.state.phase, ConnectionPhase.paired); // never dropped/errored
    }, timeout: const Timeout(Duration(seconds: 15)));
  });
}
