/// Nebula's home screen: pair, then drive the laptop.
///
/// This file owns state and lifecycle; the layout lives in `paired_view.dart` and the
/// look in `theme.dart` / `starfield.dart`. The split is deliberate — the layout is what
/// kept going wrong, and it is easier to reason about when it isn't tangled with socket
/// callbacks and permission prompts.
///
/// Three behaviours here are worth knowing before reading the code:
///
///   * **The connection is meant to survive.** Screen-off and app-switching no longer
///     disconnect: a foreground service keeps the process alive
///     (`service/connection_service.dart`) and a backoff policy reconnects through
///     network changes (`transport/reconnect.dart`). The last pairing is remembered so
///     returning resumes instead of re-pairing. What that CANNOT survive is documented in
///     the service file, and the UI says so rather than spinning forever.
///   * **Idle mode.** When the app stops being visible, Nebula asks the agent to stop
///     sending video and keeps only the control channel. A JPEG stream at 15fps is by far
///     the most expensive thing here; the control channel is nearly free.
///   * **Cancel is not Stop.** `control.cancel` aborts the command in flight and leaves
///     the session alone; the red STOP is the panic button that halts everything.
///   * **Addresses are remembered, and failures are said out loud.** Every address this
///     phone connects to is kept (`pairing/connection_store.dart`) with the rotating
///     reconnect token the agent issues, so returning later is a tap rather than a walk to
///     the laptop. When a stored address is dead — the agent restarted, so the tunnel
///     hostname and the token both went with it — that is reported as exactly that, on
///     screen, with the fix. See [_describeFailure].
library;

import 'dart:async';
import 'dart:developer' as developer;
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:permission_handler/permission_handler.dart';

import '../input/keys.dart';
import '../input/pointer_mode_store.dart';
import '../input/pointer_settings.dart';
import '../pairing/connection_store.dart';
import '../pairing/qr_scan.dart';
import '../protocol/messages.dart';
import '../service/connection_service.dart';
import '../transport/control_socket.dart';
import '../transport/reconnect.dart';
import '../voice/recorder.dart';
import '../voice/tts.dart';
import 'app_bar.dart';
import 'connect_view.dart';
import 'notification_banner.dart';
import 'paired_view.dart';
import 'refresh_signal.dart';
import 'screen_fit.dart';
import 'starfield.dart';
import 'theme.dart';

const _logName = 'ui.home';

class HomePage extends StatefulWidget {
  const HomePage({super.key});

  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> with WidgetsBindingObserver {
  final ControlSocket _socket = ControlSocket();
  final ConnectionStore _connections = ConnectionStore();
  final PointerModeStore _pointerModes = PointerModeStore();
  final ReconnectPolicy _reconnect = const ReconnectPolicy();
  final GlobalKey<NebulaBackgroundState> _backgroundKey = GlobalKey();

  /// Fired by the soft refresh; listened to by the touch surface and the screen view.
  /// See `ui/refresh_signal.dart`.
  final RefreshSignal _refreshSignal = RefreshSignal();

  /// The pixel size of the frames arriving. Written by [ScreenView] as it decodes, read
  /// by [Touchpad] to map a touch onto the laptop's screen in direct mode — the two
  /// widgets never meet, so the value lives here.
  final ValueNotifier<Size?> _videoSize = ValueNotifier(null);

  ControlConnectionState _connState = ControlConnectionState.idle;
  AgentActivity _activity = AgentActivity.disconnected;
  String? _agentName;
  String? _statusLine;

  final VoiceRecorder _voiceRecorder = VoiceRecorder();
  final TtsSpeaker _ttsSpeaker = TtsSpeaker();
  String? _transcript;
  bool _isRecording = false;

  bool _keyboardVisible = false;
  ScreenFit _fit = ScreenFit.contain;
  PointerSettings _pointerSettings = const PointerSettings();
  bool _reducedMotion = false;

  final List<AgentNotify> _notifications = [];

  PairingQrResult? _lastPairing;
  List<SavedConnection> _history = const [];
  ConnectFailure? _failure;
  Timer? _reconnectTimer;
  int _reconnectAttempt = 0;
  bool _reconnecting = false;
  bool _videoPaused = false;

  // ---- soft refresh ----
  /// True from the moment a refresh is asked for until a frame proves it worked or
  /// [_refreshWatchdog] decides it didn't.
  bool _refreshing = false;

  /// Set when the refresh gave up. Rendered over the video with a Reconnect button —
  /// see [_softRefresh] for the distinction the wording has to carry.
  String? _refreshFailure;
  Timer? _refreshWatchdog;
  StreamSubscription<UnpackedBinaryFrame>? _frameWatch;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    ConnectionService.init();

    _socket.stateStream.listen(_onConnectionState);
    _socket.messages.listen(_onMessage);
    // A frame arriving is the ONLY honest proof that a refresh worked. The agent
    // acknowledging `input.reset` says it heard us; a picture says the stream is running
    // again, which is the thing the user actually asked for.
    _frameWatch = _socket.binaryFrames.listen(_onFrameArrived);
    unawaited(_loadPointerMode());
    unawaited(_loadHistoryAndResume());
  }

  /// The stored pointer mode, applied before the first frame can be touched.
  ///
  /// Failing to read it is not an error worth showing anyone — [PointerModeStore.load]
  /// answers with the default — but it IS worth doing early: a user who left the app in
  /// direct mode and comes back to trackpad will tap where they want to click and watch
  /// the cursor go somewhere else.
  Future<void> _loadPointerMode() async {
    final mode = await _pointerModes.load();
    if (!mounted || mode == _pointerSettings.mode) return;
    setState(() => _pointerSettings = _pointerSettings.copyWith(mode: mode));
  }

  // ---- connection lifecycle -------------------------------------------------

  /// Load the address book, and resume the most recent entry if it is fresh enough to be
  /// worth trying with nobody watching.
  ///
  /// The list is loaded either way — a stale entry is still perfectly good to TAP; it just
  /// should not produce an unexplained spinner at launch (see [SavedConnection.worthTrying]).
  Future<void> _loadHistoryAndResume() async {
    final entries = await _connections.history();
    if (!mounted) return;
    setState(() => _history = entries);

    if (entries.isEmpty) return;
    final stored = entries.first;
    if (!stored.worthTrying) {
      developer.log('the last address is ${stored.age.inHours}h old — not auto-resuming',
          name: _logName);
      return;
    }
    developer.log('resuming ${stored.url} (${stored.age.inMinutes}m old)', name: _logName);
    await _connect(stored.pairing, announceFailure: false);
  }

  Future<void> _refreshHistory() async {
    final entries = await _connections.history();
    if (mounted) setState(() => _history = entries);
  }

  void _onConnectionState(ControlConnectionState state) {
    if (!mounted) return;
    setState(() {
      _connState = state;
      _activity = switch (state.phase) {
        ConnectionPhase.paired => AgentActivity.idle,
        ConnectionPhase.connecting || ConnectionPhase.pairing => AgentActivity.connecting,
        _ => AgentActivity.disconnected,
      };
    });

    if (state.phase == ConnectionPhase.paired) {
      _reconnectAttempt = 0;
      _reconnecting = false;
      _agentName = state.detail;
      _failure = null;
      // Write the rotated reconnect token back FIRST. It rotates on every use, so the one
      // we just spent is dead; not storing the replacement would quietly make this the
      // last reconnect this phone gets for free.
      unawaited(_rememberCurrent());
      unawaited(_startPersistence());
      return;
    }
    if (state.phase == ConnectionPhase.disconnected ||
        state.phase == ConnectionPhase.error) {
      _scheduleReconnect();
    }
    if (state.phase == ConnectionPhase.rejected) {
      // The agent refused BOTH credentials — it has restarted, so its tunnel hostname and
      // every reconnect token it ever issued are gone. Retrying cannot help. Say so, and
      // drop only the entry that failed rather than the whole address book: the user may
      // well have another computer in there that is perfectly alive.
      _cancelReconnect();
      final dead = _lastPairing;
      if (dead != null) {
        _failure = ConnectFailure(
          url: dead.url,
          message: 'That computer has restarted, so this address no longer works. '
              'Scan the new code Nebula is showing on it.',
          stale: true,
        );
        unawaited(_connections.remove(dead.url).then((_) => _refreshHistory()));
      }
      unawaited(ConnectionService.stop());
    }
    unawaited(_updateServiceNotification());
  }

  /// Reconnect with exponential backoff — but only while there is something to reconnect
  /// TO. See `transport/reconnect.dart` for why a stored pairing goes stale.
  void _scheduleReconnect() {
    final pairing = _lastPairing;
    if (pairing == null || _reconnecting) return;
    _reconnecting = true;
    _reconnectAttempt++;
    final delay = _reconnect.delayFor(_reconnectAttempt);
    developer.log('reconnect attempt $_reconnectAttempt in ${delay.inMilliseconds}ms',
        name: _logName);
    _reconnectTimer?.cancel();
    _reconnectTimer = Timer(delay, () async {
      _reconnecting = false;
      if (!mounted) return;
      try {
        await _socket.connectAndPair(pairing, deviceName: await _deviceName());
      } catch (e) {
        developer.log('reconnect failed: $e', name: _logName, level: 900);
        _scheduleReconnect();
      }
    });
  }

  void _cancelReconnect() {
    _reconnectTimer?.cancel();
    _reconnectTimer = null;
    _reconnecting = false;
    _reconnectAttempt = 0;
  }

  Future<void> _startPersistence() async {
    if (!await ConnectionService.ensurePermissions()) {
      _showSnack(
        'Without notification permission Nebula will disconnect when the screen turns off.',
      );
      return;
    }
    await ConnectionService.start(text: _serviceText());
  }

  String _serviceText() => ConnectionService.describe(
        connected: _connState.phase == ConnectionPhase.paired,
        agentName: _agentName ?? '',
        videoPaused: _videoPaused,
      );

  Future<void> _updateServiceNotification() =>
      ConnectionService.update(text: _serviceText());

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // Idle mode: the video stream is the expensive part, so it stops when nobody is
    // looking. The control channel stays up, which is what makes coming back instant.
    final visible = state == AppLifecycleState.resumed;
    if (visible == !_videoPaused) return;
    setState(() => _videoPaused = !visible);
    _socket.setVideoPaused(!visible);
    unawaited(_updateServiceNotification());
  }

  // ---- messages -------------------------------------------------------------

  void _onMessage(Envelope env) {
    switch (env.type) {
      case MsgType.agentStatus:
        final status = AgentStatus.fromJson(env.data);
        if (!mounted) return;
        setState(() {
          _activity = AgentActivity.fromStatus(status.state);
          _statusLine = status.state == 'done'
              ? null
              : '${status.state}${status.message.isNotEmpty ? ': ${status.message}' : ''}';
        });
        _backgroundKey.currentState?.nudge(0.3);
        break;
      case MsgType.agentTranscript:
        final transcript = AgentTranscript.fromJson(env.data);
        if (mounted) setState(() => _transcript = transcript.text);
        break;
      case MsgType.agentSay:
        _ttsSpeaker.speak(AgentSay.fromJson(env.data).text);
        break;
      case MsgType.agentConfirm:
        _showConfirmDialog(AgentConfirm.fromJson(env.data));
        break;
      case MsgType.agentNotify:
        _onNotify(AgentNotify.fromJson(env.data));
        break;
      case MsgType.sessionRevoke:
        _showSnack('Nebula revoked this session — scan a new code to pair again.');
        // The agent tore up this pairing, so its reconnect token is dead too. Forget the
        // entry rather than leaving a row that can only ever fail.
        final revoked = _lastPairing;
        if (revoked != null) {
          unawaited(_connections.remove(revoked.url).then((_) => _refreshHistory()));
        }
        break;
      case MsgType.error:
        final err = ErrorMsg.fromJson(env.data);
        _showSnack('Agent error: ${err.code} ${err.message}');
        break;
    }
  }

  void _onNotify(AgentNotify notification) {
    developer.log('notify: event=${notification.event} queued=${notification.queued}',
        name: _logName);
    if (!mounted) return;
    setState(() => _notifications.insert(0, notification));
    final age = notification.age;
    _ttsSpeaker.speak(notification.queued && age.isNotEmpty
        ? '${notification.title}, $age'
        : notification.title);
    _backgroundKey.currentState?.nudge(0.9);
  }

  void _dismissNotification(AgentNotify notification) {
    if (mounted) setState(() => _notifications.remove(notification));
  }

  void _showSnack(String message) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(message)));
  }

  /// Renders a sensitive-action confirmation (docs/SECURITY.md §3). The phone decides
  /// nothing here — it shows exactly what the agent says it is about to do and relays the
  /// answer. `details` are rendered as labelled rows rather than folded into the
  /// sentence, because for a message send the contact and the file path ARE the decision.
  void _showConfirmDialog(AgentConfirm confirm) {
    if (!mounted) return;
    showDialog<void>(
      context: context,
      barrierDismissible: false,
      builder: (dialogContext) => PopScope(
        canPop: false,
        child: AlertDialog(
          title: const Text('Confirm action'),
          content: SingleChildScrollView(
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(confirm.prompt,
                    style: const TextStyle(fontSize: 16, fontWeight: FontWeight.w500)),
                if (confirm.details.isNotEmpty) ...[
                  const SizedBox(height: 16),
                  for (final entry in confirm.details.entries)
                    Padding(
                      padding: const EdgeInsets.only(bottom: 8),
                      child: Row(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          SizedBox(
                            width: 96,
                            child: Text('${entry.key}:',
                                style: const TextStyle(fontWeight: FontWeight.bold)),
                          ),
                          Expanded(child: SelectableText(entry.value)),
                        ],
                      ),
                    ),
                ],
              ],
            ),
          ),
          actions: [
            TextButton(
              onPressed: () {
                Navigator.of(dialogContext).pop();
                _sendConfirmReply(confirm.requestId, false);
              },
              child: const Text('Deny'),
            ),
            FilledButton(
              onPressed: () {
                Navigator.of(dialogContext).pop();
                _sendConfirmReply(confirm.requestId, true);
              },
              child: const Text('Approve'),
            ),
          ],
        ),
      ),
    );
  }

  void _sendConfirmReply(String requestId, bool approved) {
    developer.log('confirm reply: $requestId approved=$approved', name: _logName);
    _socket.send(MsgType.agentConfirmReply,
        AgentConfirmReply(requestId: requestId, approved: approved).toJson());
  }

  // ---- voice ----------------------------------------------------------------

  Future<bool> _ensurePermission(Permission permission, String why) async {
    var status = await permission.status;
    if (status.isGranted) return true;
    status = await permission.request();
    if (status.isGranted) return true;
    developer.log('$permission denied: $status', name: _logName, level: 900);
    _showSnack(why);
    return false;
  }

  Future<void> _startRecording() async {
    if (_isRecording) return;
    if (!await _ensurePermission(Permission.microphone,
        'Microphone permission is required for voice commands.')) {
      return;
    }
    if (!await _voiceRecorder.hasPermission()) return;
    setState(() {
      _isRecording = true;
      _transcript = null;
      _activity = AgentActivity.listening;
    });
    _backgroundKey.currentState?.nudge(0.8);
    await _voiceRecorder.start();
  }

  Future<void> _stopRecording() async {
    if (!_isRecording) return;
    setState(() {
      _isRecording = false;
      _activity = AgentActivity.thinking;
    });
    final bytes = await _voiceRecorder.stop();
    if (bytes == null || bytes.isEmpty) {
      if (mounted) setState(() => _activity = AgentActivity.idle);
      return;
    }
    _socket.sendBinary(packAudioMessage(
      sampleRate: voiceSampleRate,
      channels: voiceChannels,
      audioBytes: bytes,
    ));
  }

  Future<void> _cancelRecording() async {
    if (!_isRecording) return;
    setState(() {
      _isRecording = false;
      _activity = AgentActivity.idle;
    });
    await _voiceRecorder.cancel();
  }

  // ---- actions --------------------------------------------------------------

  Future<void> _startScan() async {
    if (!await _ensurePermission(Permission.camera,
        'Camera permission is required to scan the pairing code.')) {
      return;
    }
    if (!mounted) return;
    final result = await Navigator.of(context)
        .push<PairingQrResult>(MaterialPageRoute(builder: (_) => const QrScanPage()));
    if (result == null) return;
    // Recorded before the attempt, not after: a QR is the only way to learn an address at
    // all, and losing it because the first connect happened to fail is the one case where
    // the user really would have to walk back to the laptop.
    await _connections.remember(result);
    await _refreshHistory();
    await _connect(result);
  }

  /// Connect using a remembered address. This is the whole point of the address book: no
  /// laptop, no camera, one tap.
  Future<void> _connectSaved(SavedConnection entry) async {
    await _connect(entry.pairing);
  }

  /// Connect to a pasted address.
  ///
  /// A bare address carries no credential, so it can only work for a computer this phone
  /// has already paired with — the stored entry supplies the reconnect token. Saying that
  /// plainly beats opening a socket that is certain to be rejected.
  Future<void> _connectAddress(String raw) async {
    final uri = parsePastedAddress(raw);
    if (uri == null) {
      _showSnack("That doesn't look like an address. It should look like "
          'name.trycloudflare.com');
      return;
    }
    final url = uri.toString();
    final known = _history.where((e) => e.url == url);

    // A pasted `url|secret` payload is a complete credential in itself — treat it exactly
    // like a scan.
    final pasted = PairingQrResult.tryParse(raw.trim());

    if (known.isEmpty && pasted == null) {
      setState(() => _failure = ConnectFailure(
            url: url,
            message: 'This phone has never paired with that computer, so the address '
                'alone is not enough. Scan its code once — after that the address works '
                'on its own.',
          ));
      return;
    }
    final target = known.isNotEmpty
        ? known.first.pairing.copyWith(
            secret: pasted?.secret,
          )
        : pasted!;
    if (known.isEmpty) {
      await _connections.remember(target);
      await _refreshHistory();
    }
    await _connect(target);
  }

  Future<void> _forget(SavedConnection entry) async {
    await _connections.remove(entry.url);
    await _refreshHistory();
    if (mounted && _failure?.url == entry.url) setState(() => _failure = null);
    _showSnack('Forgot ${entry.displayUrl}.');
  }

  Future<void> _connect(PairingQrResult qr, {bool announceFailure = true}) async {
    developer.log('connecting to ${qr.url}', name: _logName);
    _lastPairing = qr;
    _cancelReconnect();
    if (mounted) setState(() => _failure = null);
    try {
      await _socket.connectAndPair(qr, deviceName: await _deviceName());
      _agentName = _socket.state.detail;
      await _rememberCurrent();
    } catch (e) {
      developer.log('pairing failed: $e', name: _logName, level: 1000);
      if (!announceFailure || !mounted) return;
      setState(() => _failure = _describeFailure(qr.url, e));
    }
  }

  /// Store (or refresh) the address we are connected to, including the freshly-rotated
  /// reconnect token and the laptop's name.
  Future<void> _rememberCurrent() async {
    final qr = _lastPairing;
    if (qr == null) return;
    final rotated = _socket.resumeToken;
    // The IN-MEMORY pairing has to be updated too, not just the stored one. The token
    // rotates on every use, so `_lastPairing` is now holding a spent credential — and
    // `_scheduleReconnect` reconnects from exactly that object. Leaving it stale meant a
    // background reconnect replayed a burnt token, got `pair.reject`, and told the user to
    // scan a new QR for an agent that was alive and reachable the whole time.
    if (rotated.isNotEmpty) {
      _lastPairing = qr.copyWith(resume: rotated);
    }
    await _connections.remember(
      qr,
      resume: rotated,
      agentName: _socket.state.detail ?? _agentName ?? '',
    );
    await _refreshHistory();
  }

  /// Turn a connect exception into something the user can act on.
  ///
  /// The distinction that matters is "this address is dead" versus "something went wrong
  /// this time". A dead hostname is the expected end of a stored address's life — the
  /// agent restarted — and the only fix is a new QR, so it says that and offers to forget
  /// the entry. Everything else is worth retrying, and is not.
  ConnectFailure _describeFailure(String url, Object error) {
    if (looksLikeHostLookupFailure(error)) {
      return ConnectFailure(
        url: url,
        message: "That address doesn't exist any more, which means Nebula has restarted "
            'on that computer. Scan the new code it is showing.',
        stale: true,
      );
    }
    if (error is TimeoutException) {
      return ConnectFailure(
        url: url,
        message: 'That address answered but never finished pairing. If the computer is '
            'awake, try again; otherwise scan a new code.',
      );
    }
    return ConnectFailure(url: url, message: "Couldn't connect: $error");
  }

  Future<String> _deviceName() async {
    try {
      return '${Platform.operatingSystem}-${Platform.localHostname}';
    } catch (_) {
      return 'android-phone';
    }
  }

  void _sendStop() {
    developer.log('STOP pressed', name: _logName, level: 900);
    _socket.sendStop();
    setState(() => _activity = AgentActivity.stopped);
    _showSnack('Stop sent.');
  }

  void _toggleKeyboard() {
    // Hidden by default and an overlay when shown (see paired_view.dart), so hiding it
    // gives every pixel straight back to the video rather than leaving a gap.
    setState(() => _keyboardVisible = !_keyboardVisible);
  }

  // ---- pointer mode ---------------------------------------------------------

  /// Trackpad <-> direct touch, and remember it.
  ///
  /// The write is deliberately not awaited: the mode has to take effect on this frame,
  /// and whether the preference reached the disk is not something the user should wait
  /// on. See [PointerModeStore] for why it is stored at all.
  void _togglePointerMode() {
    final next = _pointerSettings.mode.toggled;
    developer.log('pointer mode -> ${next.name}', name: _logName);
    setState(() => _pointerSettings = _pointerSettings.copyWith(mode: next));
    unawaited(_pointerModes.save(next));
    HapticFeedback.selectionClick();
    _showSnack('${next.label} — ${next.description}.');
  }

  // ---- the soft refresh -----------------------------------------------------

  /// Put the input and the picture back, WITHOUT touching the session.
  ///
  /// Three things get into a bad state independently, and this is the one control that
  /// addresses all three because from the outside they look identical — "it stopped
  /// responding":
  ///
  ///   1. **The desktop is holding something.** A drag whose `mouse_up` was lost, a
  ///      modifier from an interrupted chord. `input.reset` releases every button and
  ///      modifier at the far end; nothing else in the protocol can, because every other
  ///      input message adds state rather than clearing it.
  ///   2. **This phone thinks a gesture is still in flight.** The touch surface drops it
  ///      on [_refreshSignal] — see `Touchpad._handleRefresh` for why it does not send a
  ///      matching mouse-up of its own.
  ///   3. **The stream has stalled.** Pausing and resuming restarts the agent's frame and
  ///      cursor pumps, which is exactly what idle mode already does every time the app is
  ///      backgrounded — a well-travelled path, not a new one.
  ///
  /// It is emphatically NOT a reconnect. The socket, the session token and anything the
  /// agent is working on all survive, which is the entire reason it is worth having: the
  /// alternative people reach for is re-pairing, and re-pairing means walking to the
  /// laptop for a QR when the agent has restarted. If this cannot fix it, [_failRefresh]
  /// says so and offers the path that can.
  Future<void> _softRefresh() async {
    if (_connState.phase != ConnectionPhase.paired) {
      _showSnack('Not connected, so there is nothing to refresh yet.');
      return;
    }
    developer.log('soft refresh requested', name: _logName);
    setState(() {
      _refreshing = true;
      _refreshFailure = null;
      _statusLine = 'refreshing the screen…';
    });

    // Local state first, then the far end: if the socket is the thing that is broken, the
    // phone should at least stop believing it is mid-drag.
    _refreshSignal.fire();
    _socket.send(MsgType.inputReset, const {});
    _socket.setVideoPaused(true);

    // Long enough for the agent to actually finish cancelling its pump tasks before being
    // told to start them again — the two messages are handled in order on one event loop,
    // but stopping awaits task cancellation and starting does not, so a resume that
    // arrives too early can be answered by a pump that is still shutting down.
    await Future<void>.delayed(const Duration(milliseconds: 300));
    if (!mounted || !_refreshing) return;
    _socket.setVideoPaused(false);
    // Through setState: the animated background reads this, and leaving it stale would
    // mean a refreshed session that still looks idle until something else rebuilds.
    setState(() => _videoPaused = false);
    unawaited(_updateServiceNotification());

    _refreshWatchdog?.cancel();
    _refreshWatchdog = Timer(const Duration(seconds: 8), _failRefresh);
  }

  /// A frame arrived. If a refresh was in flight, that is the proof it worked.
  void _onFrameArrived(UnpackedBinaryFrame frame) {
    if (!_refreshing) return;
    _refreshWatchdog?.cancel();
    _refreshWatchdog = null;
    if (!mounted) return;
    developer.log('refresh confirmed by a new frame', name: _logName);
    setState(() {
      _refreshing = false;
      _refreshFailure = null;
      _statusLine = null;
    });
  }

  /// The refresh did not bring the picture back.
  ///
  /// The wording matters more than the mechanism here. A soft reset restarts a stream on
  /// an agent that is still there; it cannot help if the tunnel is gone or Nebula has
  /// stopped on the laptop, and those need a reconnect (and, if the agent restarted, a
  /// new QR — its hostname went with it). Saying "refreshing…" indefinitely would leave
  /// the user tapping a button that was never going to work.
  void _failRefresh() {
    if (!mounted || !_refreshing) return;
    developer.log('refresh watchdog fired — no frame came back', name: _logName, level: 900);
    setState(() {
      _refreshing = false;
      _statusLine = null;
      _refreshFailure = 'The screen did not come back. A refresh only restarts the '
          'stream — if Nebula has stopped or its address has changed, this needs a '
          'reconnect instead.';
    });
  }

  /// A real reconnect: a new socket and a new pairing handshake, not a soft reset.
  Future<void> _reconnectNow() async {
    final pairing = _lastPairing;
    if (pairing == null) {
      _showSnack('There is no address to reconnect to — scan the code on the laptop.');
      return;
    }
    setState(() {
      _refreshFailure = null;
      _refreshing = false;
    });
    _refreshWatchdog?.cancel();
    await _connect(pairing);
  }

  void _sendKey(String key, {List<String> mods = const []}) {
    developer.log('key $key mods=$mods', name: _logName);
    _socket.send(MsgType.inputKey, KeyPress(key: key, mods: mods).toJson());
  }

  /// The Windows / Start key.
  ///
  /// Sent as `cmd`, which is pynput's cross-platform name for it and therefore what the
  /// agent's key vocabulary calls it (`shared/protocol/messages.py`). Sending "win" would
  /// also work — the agent aliases it — but the canonical name is what belongs on the
  /// wire. Verified end to end against a real desktop: it opens the Start menu.
  void _sendWindowsKey() => _sendKey(NebulaKeys.windows);

  /// Alt+Tab. One press-and-release of Tab while Alt is held, which is the "switch to the
  /// last window" gesture rather than the hold-and-cycle one — the right default for a
  /// single button on a phone.
  void _sendAltTab() => _sendKey(NebulaKeys.tab, mods: const [NebulaKeys.alt]);

  void _cancelCommand() {
    developer.log('cancelling the command in flight', name: _logName);
    _socket.send(MsgType.controlCancel, const {});
    // Immediate feedback: the user asked for this to stop, so the UI stops looking busy
    // now rather than when the agent gets around to confirming.
    setState(() {
      _activity = AgentActivity.idle;
      _statusLine = null;
    });
  }

  Future<void> _openPointerSettings() async {
    await showModalBottomSheet<void>(
      context: context,
      backgroundColor: NebulaColors.panel,
      builder: (_) => _SettingsSheet(
        initial: _pointerSettings,
        reducedMotion: _reducedMotion,
        fit: _fit,
        connectedUrl: _lastPairing?.url ?? '',
        onChanged: (updated) {
          if (mounted) setState(() => _pointerSettings = updated);
        },
        onReducedMotionChanged: (value) {
          if (mounted) setState(() => _reducedMotion = value);
        },
        onToggleFit: () {
          if (mounted) setState(() => _fit = _fit.toggled);
        },
      ),
    );
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _reconnectTimer?.cancel();
    _refreshWatchdog?.cancel();
    unawaited(_frameWatch?.cancel());
    _refreshSignal.dispose();
    _videoSize.dispose();
    _socket.dispose();
    _voiceRecorder.dispose();
    _ttsSpeaker.dispose();
    unawaited(ConnectionService.stop());
    super.dispose();
  }

  // ---- build ----------------------------------------------------------------

  @override
  Widget build(BuildContext context) {
    final paired = _connState.phase == ConnectionPhase.paired;
    final landscape = MediaQuery.orientationOf(context) == Orientation.landscape;

    return NebulaBackground(
      key: _backgroundKey,
      activity: _activity,
      reducedMotion: _reducedMotion,
      // The background is decoration; when the video is paused because nobody is
      // looking, it should not be animating either.
      paused: _videoPaused,
      child: Scaffold(
        backgroundColor: Colors.transparent,
        // In landscape the rail carries every control, so an app bar would only take
        // height the video needs — exactly the mistake this layout exists to undo.
        appBar: (paired && landscape) ? null : _appBar(paired),
        body: SafeArea(
          top: !(paired && landscape),
          bottom: false,
          child: _body(paired),
        ),
      ),
    );
  }

  PreferredSizeWidget _appBar(bool paired) => NebulaAppBar(
        paired: paired,
        activity: _activity,
        detail: _titleDetail(),
        keyboardVisible: _keyboardVisible,
        pointerMode: _pointerSettings.mode,
        refreshing: _refreshing,
        onToggleKeyboard: _toggleKeyboard,
        onTogglePointerMode: _togglePointerMode,
        onRefresh: () => unawaited(_softRefresh()),
        onWindowsKey: _sendWindowsKey,
        onAltTab: _sendAltTab,
        onOpenSettings: _openPointerSettings,
        onStop: _sendStop,
      );

  String _titleDetail() => switch (_connState.phase) {
        ConnectionPhase.idle => 'not paired',
        ConnectionPhase.connecting => 'connecting…',
        ConnectionPhase.pairing => 'pairing…',
        ConnectionPhase.paired => _agentName ?? 'paired',
        ConnectionPhase.rejected => 'code rejected',
        ConnectionPhase.disconnected =>
          _reconnectAttempt > 0 ? 'reconnecting (try $_reconnectAttempt)' : 'disconnected',
        ConnectionPhase.error => 'connection error',
      };

  Widget _body(bool paired) {
    if (paired) {
      return PairedView(
        socket: _socket,
        pointerSettings: _pointerSettings,
        activity: _activity,
        keyboardVisible: _keyboardVisible,
        fit: _fit,
        statusLine: _statusLine,
        transcript: _transcript,
        isRecording: _isRecording,
        notifications: _notifications,
        videoSize: _videoSize,
        refreshSignal: _refreshSignal,
        refreshing: _refreshing,
        refreshFailure: _refreshFailure,
        onReconnect: () => unawaited(_reconnectNow()),
        onTogglePointerMode: _togglePointerMode,
        onRefresh: () => unawaited(_softRefresh()),
        onHoldStart: _startRecording,
        onHoldEnd: _stopRecording,
        onHoldCancel: _cancelRecording,
        onToggleKeyboard: _toggleKeyboard,
        onToggleFit: () => setState(() => _fit = _fit.toggled),
        onCancelCommand: _cancelCommand,
        onStop: _sendStop,
        onWindowsKey: _sendWindowsKey,
        onAltTab: _sendAltTab,
        onOpenSettings: _openPointerSettings,
        onDismissNotification: _dismissNotification,
      );
    }

    return Stack(
      children: [
        ConnectView(
          phase: _connState.phase,
          detail: _connState.detail,
          reconnectAttempt: _reconnectAttempt,
          entries: _history,
          failure: _failure,
          onScan: _startScan,
          onConnectSaved: _connectSaved,
          onConnectAddress: _connectAddress,
          onForget: _forget,
        ),
        if (_notifications.isNotEmpty)
          Positioned(
            top: 0,
            left: 0,
            right: 0,
            child: NotificationStack(
              notifications: _notifications,
              onDismiss: _dismissNotification,
            ),
          ),
      ],
    );
  }
}

/// Trackpad feel and motion, in one sheet.
class _SettingsSheet extends StatefulWidget {
  const _SettingsSheet({
    required this.initial,
    required this.reducedMotion,
    required this.fit,
    required this.connectedUrl,
    required this.onChanged,
    required this.onReducedMotionChanged,
    required this.onToggleFit,
  });

  final PointerSettings initial;
  final bool reducedMotion;

  /// How the desktop is framed. It moved here from the portrait app bar when the pointer
  /// mode and refresh controls arrived: seven 38dp actions plus a title is what a 320dp
  /// phone holds, and of the eight candidates this is the one that is decided once and
  /// then left alone. It keeps its own button in the landscape rail, where there is room.
  final ScreenFit fit;

  /// The address currently in use, '' when not connected. Shown here because this is the
  /// only screen reachable WHILE paired, and "what address am I on" is a question with a
  /// practical answer: copy it, put it somewhere, use it to come back later.
  final String connectedUrl;
  final ValueChanged<PointerSettings> onChanged;
  final ValueChanged<bool> onReducedMotionChanged;
  final VoidCallback onToggleFit;

  @override
  State<_SettingsSheet> createState() => _SettingsSheetState();
}

class _SettingsSheetState extends State<_SettingsSheet> {
  late PointerSettings _settings = widget.initial;
  late bool _reduced = widget.reducedMotion;
  late ScreenFit _fit = widget.fit;

  @override
  Widget build(BuildContext context) {
    return SafeArea(
      child: Padding(
        padding: const EdgeInsets.fromLTRB(20, 16, 20, 24),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Text('Settings',
                style: TextStyle(
                    fontSize: 18,
                    fontWeight: FontWeight.w600,
                    color: NebulaColors.text)),
            const SizedBox(height: 18),
            if (widget.connectedUrl.isNotEmpty) ...[
              const Text('This computer’s address',
                  style: TextStyle(color: NebulaColors.muted)),
              const SizedBox(height: 4),
              Row(
                children: [
                  Expanded(
                    child: SelectableText(
                      widget.connectedUrl,
                      key: const Key('settings-current-url'),
                      maxLines: 1,
                      style: const TextStyle(
                          color: NebulaColors.text, fontSize: 12),
                    ),
                  ),
                  IconButton(
                    key: const Key('settings-copy-url'),
                    icon: const Icon(Icons.copy, size: 18),
                    tooltip: 'Copy address',
                    onPressed: () {
                      Clipboard.setData(ClipboardData(text: widget.connectedUrl));
                      ScaffoldMessenger.of(context).showSnackBar(
                        const SnackBar(content: Text('Address copied.')),
                      );
                    },
                  ),
                ],
              ),
              const Text(
                'Good until Nebula restarts on that computer. Paste it on the connect '
                'screen to come back without scanning.',
                style: TextStyle(color: NebulaColors.faint, fontSize: 11),
              ),
              const SizedBox(height: 18),
            ],
            const Text('Screen fit', style: TextStyle(color: NebulaColors.muted)),
            const SizedBox(height: 6),
            OutlinedButton.icon(
              key: const Key('settings-fit'),
              onPressed: () {
                setState(() => _fit = _fit.toggled);
                widget.onToggleFit();
              },
              icon: Icon(
                _fit == ScreenFit.contain
                    ? Icons.fit_screen_outlined
                    : Icons.crop_free,
                size: 18,
              ),
              label: Text('${_fit.label} — ${_fit.description}',
                  style: const TextStyle(fontSize: 12)),
            ),
            const SizedBox(height: 18),
            const Text('Pointer speed', style: TextStyle(color: NebulaColors.muted)),
            Slider(
              value: _settings.sensitivity,
              min: 0.4,
              max: 3.0,
              divisions: 26,
              label: _settings.sensitivity.toStringAsFixed(1),
              onChanged: (value) {
                setState(() => _settings = _settings.copyWith(sensitivity: value));
                widget.onChanged(_settings);
              },
            ),
            const SizedBox(height: 8),
            SwitchListTile(
              contentPadding: EdgeInsets.zero,
              title:
                  const Text('Reduced motion', style: TextStyle(color: NebulaColors.text)),
              subtitle: const Text('Still background — saves a little battery',
                  style: TextStyle(color: NebulaColors.faint, fontSize: 12)),
              value: _reduced,
              onChanged: (value) {
                setState(() => _reduced = value);
                widget.onReducedMotionChanged(value);
              },
            ),
          ],
        ),
      ),
    );
  }
}
