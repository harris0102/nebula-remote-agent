/// The control channel: one WebSocket to the agent, carrying pairing, input,
/// status, cursor position, and binary screen frames (docs/ARCHITECTURE.md
/// §2 — no WebRTC, everything rides this single socket).
library;

import 'dart:async';
import 'dart:developer' as developer;
import 'dart:io';
import 'dart:typed_data';

import 'package:web_socket_channel/web_socket_channel.dart';

import '../pairing/qr_scan.dart';
import '../protocol/messages.dart';

const _logName = 'transport.control_socket';

/// True if `error` looks like a DNS/host-lookup failure rather than some
/// other connect problem (refused, timeout, TLS, ...).
///
/// dart:io reports this as `SocketException: Failed host lookup: '<host>' ...`
/// (web_socket_channel wraps it as `WebSocketChannelException`, but keeps
/// that text in its `.toString()`) — matching on that phrase is precise and
/// holds across Android/desktop wording variants we've seen.
bool looksLikeHostLookupFailure(Object error) {
  final text = error.toString().toLowerCase();
  return text.contains('failed host lookup') ||
      text.contains('no address associated with hostname');
}

enum ConnectionPhase {
  idle,
  connecting,
  pairing,
  paired,
  rejected,
  disconnected,
  error,
}

/// Named `ControlConnectionState` (not `ConnectionState`) to avoid colliding
/// with `package:flutter/widgets.dart`'s own `ConnectionState` enum, which
/// `material.dart` also exports.
class ControlConnectionState {
  final ConnectionPhase phase;
  final String? detail;

  const ControlConnectionState(this.phase, {this.detail});

  static const idle = ControlConnectionState(ConnectionPhase.idle);

  @override
  String toString() => 'ControlConnectionState($phase${detail != null ? ', $detail' : ''})';
}

/// Owns the WebSocket to the agent: pairing handshake, outbound seq
/// numbering, keepalive pings, and fan-out of inbound envelopes.
class ControlSocket {
  WebSocketChannel? _channel;
  StreamSubscription? _sub;
  Timer? _pingTimer;
  Timer? _frameRateTimer;

  final SeqCounter _seq = SeqCounter();
  String? _sessionToken;
  String _resumeToken = '';
  Map<String, dynamic> _capabilities = const {};

  int _videoFrameCountSinceLog = 0;

  final _stateController = StreamController<ControlConnectionState>.broadcast();
  ControlConnectionState _state = ControlConnectionState.idle;
  Stream<ControlConnectionState> get stateStream => _stateController.stream;
  ControlConnectionState get state => _state;

  /// Every inbound JSON envelope after pairing succeeds (status, confirms,
  /// errors, pongs, cursor.position, ...). Consumers filter by `type`. Binary
  /// video frames do NOT come through here — see [binaryFrames] below.
  final _messageController = StreamController<Envelope>.broadcast();
  Stream<Envelope> get messages => _messageController.stream;

  /// Binary screen frames (docs/PROTOCOL.md "Screen video (binary)") — a raw
  /// WebSocket binary message per frame, not wrapped in the JSON envelope, so
  /// they're routed on their own stream rather than mixed into [messages].
  final _binaryFrameController = StreamController<UnpackedBinaryFrame>.broadcast();
  Stream<UnpackedBinaryFrame> get binaryFrames => _binaryFrameController.stream;

  String? get sessionToken => _sessionToken;

  /// The reconnect token the agent minted during the last successful pairing, or '' if it
  /// did not offer one (an older agent). It ROTATES on every use, so this must be written
  /// back to `ConnectionStore` after every `pair.ok` — keeping the previous one would
  /// spend the phone's last free reconnect. See docs/SECURITY.md §2.2a.
  String get resumeToken => _resumeToken;
  Map<String, dynamic> get capabilities => _capabilities;
  bool get isPaired => _state.phase == ConnectionPhase.paired;

  void _setState(ConnectionPhase phase, {String? detail}) {
    _state = ControlConnectionState(phase, detail: detail);
    developer.log('state -> $_state', name: _logName);
    _stateController.add(_state);
  }

  /// Connects to [qr.url], sends `pair.hello`, and waits for `pair.ok` /
  /// `pair.reject`. Throws on hard connect failure (host unreachable, etc).
  Future<void> connectAndPair(
    PairingQrResult qr, {
    required String deviceName,
    Duration pairTimeout = const Duration(seconds: 15),
    int maxHostLookupRetries = 2,
    Duration hostLookupRetryBackoff = const Duration(seconds: 2),
  }) async {
    await disconnect();

    _setState(ConnectionPhase.connecting, detail: qr.url);
    developer.log('opening websocket to ${qr.url}', name: _logName);

    final uri = Uri.parse(qr.url);
    final channel = await _connectWithHostLookupRetry(
      uri,
      maxRetries: maxHostLookupRetries,
      backoff: hostLookupRetryBackoff,
    );
    _channel = channel;

    final pairCompleter = Completer<void>();
    _setState(ConnectionPhase.pairing);

    _sub = channel.stream.listen(
      (raw) => _onRawMessage(raw, pairCompleter),
      onDone: () {
        developer.log('socket closed (code=${channel.closeCode} reason=${channel.closeReason})',
            name: _logName);
        _pingTimer?.cancel();
        _frameRateTimer?.cancel();
        if (!pairCompleter.isCompleted) {
          pairCompleter.completeError(StateError('socket closed before pair.ok'));
        }
        if (_state.phase != ConnectionPhase.rejected) {
          _setState(ConnectionPhase.disconnected, detail: 'socket closed');
        }
      },
      onError: (e) {
        developer.log('socket error: $e', name: _logName, level: 1000);
        if (!pairCompleter.isCompleted) {
          pairCompleter.completeError(e);
        }
        _setState(ConnectionPhase.error, detail: _describeConnectError(e));
      },
      cancelOnError: false,
    );

    final hello = buildEnvelope(
      type: MsgType.pairHello,
      seqCounter: _seq,
      session: null,
      data: PairHello(
        secret: qr.secret,
        deviceName: deviceName,
        pubkey: 'unset', // placeholder pubkey — no phone-side keypair yet (Phase 1/2 scope)
        // Present when this phone has paired with THIS agent process before. The agent
        // tries it first and falls back to the QR secret, so sending both is right: the
        // secret is what works the first time, the token every time after.
        resume: qr.resume,
      ).toJson(),
    );
    developer.log('sending pair.hello (device_name=$deviceName)', name: _logName);
    _send(hello);

    try {
      await pairCompleter.future.timeout(pairTimeout);
    } on TimeoutException {
      developer.log('pairing timed out after ${pairTimeout.inSeconds}s', name: _logName, level: 1000);
      _setState(ConnectionPhase.error, detail: 'pairing timed out — is the agent running?');
      await disconnect();
      rethrow;
    }
  }

  /// Connects to [uri], retrying a couple of times with a short backoff if
  /// (and only if) the failure looks like a host-lookup/DNS error.
  ///
  /// A freshly-restarted agent hands out a brand-new Cloudflare Quick Tunnel
  /// hostname that can take a few seconds to become DNS-resolvable (see
  /// agent/src/remote_agent/transport/tunnel.py's own wait-for-resolvable
  /// step) — and if the phone scans an *old* QR after the agent restarted,
  /// the hostname is gone for good. This retries the brief-propagation case
  /// automatically; if it's still failing after retries, [connectAndPair]
  /// surfaces a message telling the user to re-scan rather than a raw
  /// "Failed host lookup" exception.
  Future<WebSocketChannel> _connectWithHostLookupRetry(
    Uri uri, {
    required int maxRetries,
    required Duration backoff,
  }) async {
    var attempt = 0;
    while (true) {
      attempt++;
      try {
        final channel = WebSocketChannel.connect(uri);
        await channel.ready;
        return channel;
      } catch (e) {
        final hostLookupFailure = looksLikeHostLookupFailure(e);
        if (hostLookupFailure && attempt <= maxRetries) {
          developer.log(
              'connect attempt $attempt failed with a host-lookup error ($e) — '
              'tunnel hostname may not have propagated yet, retrying in '
              '${backoff.inSeconds}s',
              name: _logName, level: 900);
          await Future.delayed(backoff);
          continue;
        }
        developer.log('connect failed after $attempt attempt(s): $e', name: _logName, level: 1000);
        _setState(ConnectionPhase.error, detail: _describeConnectError(e));
        rethrow;
      }
    }
  }

  String _describeConnectError(Object e) {
    if (looksLikeHostLookupFailure(e)) {
      return "Couldn't resolve the tunnel address — it may be stale. "
          're-scan a fresh QR from the laptop.';
    }
    return 'connect failed: $e';
  }

  void _onRawMessage(dynamic raw, Completer<void> pairCompleter) {
    // The WebSocket carries two kinds of messages on the same connection: JSON text
    // frames (the envelope — pairing, status, cursor.position, ...) and raw binary
    // frames (screen video — docs/PROTOCOL.md "Screen video (binary)"). web_socket_channel
    // delivers text as String and binary as a byte list; branch on that, not on content.
    if (raw is! String) {
      _onBinaryMessage(raw as List<int>);
      return;
    }

    Envelope env;
    try {
      env = Envelope.decode(raw);
    } catch (e) {
      developer.log('failed to decode message: $e', name: _logName, level: 1000);
      return;
    }

    if (env.type == MsgType.pairOk) {
      final ok = PairOk.fromJson(env.data);
      _sessionToken = ok.session;
      _capabilities = ok.capabilities;
      _resumeToken = ok.resume;
      developer.log(
          'pair.ok — agent="${ok.agentName}" capabilities=${ok.capabilities}',
          name: _logName);
      _setState(ConnectionPhase.paired, detail: ok.agentName);
      _startPingTimer();
      _startFrameRateLogger();
      if (!pairCompleter.isCompleted) pairCompleter.complete();
      return;
    }

    if (env.type == MsgType.pairReject) {
      final reject = PairReject.fromJson(env.data);
      developer.log('pair.reject — reason=${reject.reason}', name: _logName, level: 900);
      _setState(ConnectionPhase.rejected, detail: reject.reason);
      if (!pairCompleter.isCompleted) {
        pairCompleter.completeError(StateError('pair.reject: ${reject.reason}'));
      }
      unawaited(disconnect(alreadyRejected: true));
      return;
    }

    // Post-pairing traffic.
    if (env.type == MsgType.sessionRevoke) {
      developer.log('session.revoke received — agent unpaired this phone', name: _logName, level: 900);
    } else if (env.type == MsgType.error) {
      final err = ErrorMsg.fromJson(env.data);
      developer.log('error from agent: ${err.code} ${err.message}', name: _logName, level: 900);
    } else if (env.type != MsgType.sessionPong && env.type != MsgType.cursorPosition) {
      developer.log('recv ${env.type}', name: _logName);
    }

    _messageController.add(env);
  }

  void _onBinaryMessage(List<int> raw) {
    _videoFrameCountSinceLog++;
    final UnpackedBinaryFrame frame;
    try {
      frame = UnpackedBinaryFrame.parse(
        raw is Uint8List ? raw : Uint8List.fromList(raw),
      );
    } catch (e) {
      developer.log('failed to parse binary frame (${raw.length} bytes): $e',
          name: _logName, level: 1000);
      return;
    }
    _binaryFrameController.add(frame);
  }

  void _startPingTimer() {
    _pingTimer?.cancel();
    _pingTimer = Timer.periodic(const Duration(seconds: 15), (_) {
      send(MsgType.sessionPing, const {});
    });
  }

  void _startFrameRateLogger() {
    _frameRateTimer?.cancel();
    _frameRateTimer = Timer.periodic(const Duration(seconds: 5), (_) {
      final rate = _videoFrameCountSinceLog / 5.0;
      developer.log('video.frame receipt rate: ${rate.toStringAsFixed(1)} fps '
          '($_videoFrameCountSinceLog frames / 5s)', name: _logName);
      _videoFrameCountSinceLog = 0;
    });
  }

  /// Sends `type`/`data` as a properly-sequenced, session-stamped envelope.
  /// No-op (logged) if not currently paired.
  void send(String type, Map<String, dynamic> data) {
    if (_channel == null || _sessionToken == null) {
      developer.log('dropped send($type) — not paired', name: _logName, level: 900);
      return;
    }
    final env = buildEnvelope(
      type: type,
      seqCounter: _seq,
      session: _sessionToken,
      data: data,
    );
    _send(env);
  }

  /// Idle mode: stop or resume the screen stream while keeping the control channel.
  ///
  /// Sent when the app stops being visible. The socket itself stays open — that is what
  /// the foreground service is for — so coming back is instant, but the expensive half
  /// of the link is off while nobody is looking at it.
  void setVideoPaused(bool paused) {
    if (!isPaired) return;
    send(MsgType.videoSetPaused, {'paused': paused});
  }

  void sendStop() => send(MsgType.controlStop, const {});

  void _send(Envelope env) {
    try {
      _channel?.sink.add(env.encode());
    } on SocketException catch (e) {
      developer.log('send failed: $e', name: _logName, level: 1000);
    }
  }

  /// Sends a pre-packed binary payload (currently just voice utterances — see
  /// `packAudioMessage` in protocol/messages.dart) directly as a binary
  /// WebSocket message, bypassing the JSON envelope entirely — matching how
  /// the agent sends binary video frames the other direction. No-op (logged)
  /// if not currently paired, same as [send].
  void sendBinary(List<int> data) {
    if (_channel == null || _sessionToken == null) {
      developer.log('dropped binary send (${data.length} bytes) — not paired',
          name: _logName, level: 900);
      return;
    }
    try {
      _channel?.sink.add(Uint8List.fromList(data));
    } on SocketException catch (e) {
      developer.log('binary send failed: $e', name: _logName, level: 1000);
    }
  }

  Future<void> disconnect({bool alreadyRejected = false}) async {
    _pingTimer?.cancel();
    _pingTimer = null;
    _frameRateTimer?.cancel();
    _frameRateTimer = null;
    await _sub?.cancel();
    _sub = null;
    await _channel?.sink.close();
    _channel = null;
    _sessionToken = null;
    _capabilities = const {};
    // `_resumeToken` deliberately survives: it is what the NEXT connect needs, and this
    // method runs at the start of every connect attempt.
    if (!alreadyRejected && _state.phase != ConnectionPhase.idle) {
      developer.log('disconnected', name: _logName);
    }
  }

  Future<void> dispose() async {
    await disconnect();
    await _stateController.close();
    await _messageController.close();
    await _binaryFrameController.close();
  }
}
