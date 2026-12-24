/// Dart mirror of `shared/protocol/messages.py` — the phone↔agent contract.
///
/// Keep this in sync with `shared/protocol/messages.py` and `docs/PROTOCOL.md`.
/// Change the Python source first, then mirror here.
library;

import 'dart:convert';
import 'dart:typed_data';

import 'package:uuid/uuid.dart';

const int protocolVersion = 1;

const _uuid = Uuid();

/// Dotted message types. Mirrors `MsgType` in messages.py.
abstract final class MsgType {
  // pairing
  static const pairHello = 'pair.hello';
  static const pairOk = 'pair.ok';
  static const pairReject = 'pair.reject';

  // session
  static const sessionPing = 'session.ping';
  static const sessionPong = 'session.pong';
  static const sessionEnd = 'session.end';
  static const sessionRevoke = 'session.revoke';

  // input — ABSOLUTE: "put the pointer exactly here", normalized 0..1 against the
  // laptop's screen. What DIRECT-TOUCH pointer mode sends (input/touchpad.dart).
  static const inputMouseMove = 'input.mouse_move';
  static const inputMouseClick = 'input.mouse_click';
  // input — RELATIVE/trackpad-style: "move the pointer BY this much". What TRACKPAD
  // mode sends, which is still the default — on a phone a finger covers the very
  // target it is aiming at.
  static const inputMouseMoveRel = 'input.mouse_move_rel';
  static const inputMouseDown = 'input.mouse_down';
  static const inputMouseUp = 'input.mouse_up';
  static const inputMouseDoubleClick = 'input.mouse_double_click';
  static const inputScroll = 'input.scroll';
  /// A key NAME from a fixed vocabulary (`input/keys.dart`), never a string of text.
  static const inputKey = 'input.key';

  /// CHARACTERS. Everything a person types, symbols included — see
  /// `input/keyboard.dart` for why the split with [inputKey] is a rule and not a habit.
  static const inputText = 'input.text';

  /// The soft reset: "let go of everything you are holding". Releases any stuck mouse
  /// button or modifier on the laptop and leaves the session, the engine and the screen
  /// stream running — the opposite trade from [controlStop], which halts everything and
  /// takes the picture away. Sent by the refresh control; see `ui/home.dart`.
  static const inputReset = 'input.reset';

  // voice & agent
  static const voiceAudio = 'voice.audio';
  static const voiceFinal = 'voice.final';
  static const agentTranscript = 'agent.transcript';
  static const agentStatus = 'agent.status';
  static const agentSay = 'agent.say';
  static const agentConfirm = 'agent.confirm';
  static const agentConfirmReply = 'agent.confirm_reply';
  // agent -> phone, UNPROMPTED: something the agent decided to tell the user
  // about (a trigger fired), rather than an answer to something they said.
  // May arrive the instant a session is established, carrying events that
  // happened while the phone was offline — see [AgentNotify].
  static const agentNotify = 'agent.notify';

  // screen video — SUPERSEDED by the binary frame format (see UnpackedBinaryFrame
  // below and docs/PROTOCOL.md); kept defined for reference, no longer sent.
  static const videoFrame = 'video.frame';

  // cursor position — agent -> phone, own higher-rate schedule, decoupled from
  // video (docs/PROTOCOL.md "Cursor position")
  static const cursorPosition = 'cursor.position';

  // safety
  static const controlStop = 'control.stop';

  /// Cancel the command Nebula is working on, without tearing the session down.
  /// [controlStop] is the panic button — it halts everything AND stops the screen
  /// stream. Changing your mind about one command is a much smaller thing to want.
  static const controlCancel = 'control.cancel';

  /// Ask the agent to stop or resume sending screen frames. The control channel stays
  /// up either way — see the idle-mode note in `ui/home.dart`. A 15fps JPEG stream is
  /// by far the most expensive thing on this link; the control channel is nearly free.
  static const videoSetPaused = 'video.set_paused';
  static const error = 'error';
}

/// The common envelope wrapping every message. Mirrors `Envelope` in messages.py.
class Envelope {
  final int v;
  final String type;
  final String id;
  final int seq;
  final int ts;
  final String? session;
  final Map<String, dynamic> data;

  Envelope({
    this.v = protocolVersion,
    required this.type,
    required this.id,
    required this.seq,
    required this.ts,
    this.session,
    Map<String, dynamic>? data,
  }) : data = data ?? const {};

  Map<String, dynamic> toJson() => {
        'v': v,
        'type': type,
        'id': id,
        'seq': seq,
        'ts': ts,
        if (session != null) 'session': session,
        'data': data,
      };

  String encode() => jsonEncode(toJson());

  factory Envelope.fromJson(Map<String, dynamic> json) => Envelope(
        v: json['v'] as int? ?? protocolVersion,
        type: json['type'] as String,
        id: json['id'] as String,
        seq: json['seq'] as int? ?? 0,
        ts: json['ts'] as int? ?? 0,
        session: json['session'] as String?,
        data: (json['data'] as Map<String, dynamic>?) ?? const {},
      );

  factory Envelope.decode(String raw) =>
      Envelope.fromJson(jsonDecode(raw) as Map<String, dynamic>);
}

/// Strictly-increasing per-session sequence generator. The agent rejects
/// out-of-order/replayed `seq`, so every outbound envelope must go through
/// one of these per connection.
class SeqCounter {
  int _next = 0;
  int nextSeq() => _next++;
}

String newMsgId() => _uuid.v4();

int nowMs() => DateTime.now().millisecondsSinceEpoch;

/// Builds an outbound envelope with a fresh id/ts and the next seq.
Envelope buildEnvelope({
  required String type,
  required SeqCounter seqCounter,
  String? session,
  Map<String, dynamic>? data,
}) {
  return Envelope(
    type: type,
    id: newMsgId(),
    seq: seqCounter.nextSeq(),
    ts: nowMs(),
    session: session,
    data: data ?? const {},
  );
}

// ---- selected payload models (mirrors messages.py) ----

class PairHello {
  final String secret;
  final String deviceName;
  final String pubkey;

  /// A reconnect token from a previous successful pairing with the same running agent
  /// (docs/SECURITY.md §2.2a). Empty on a first pairing, when [secret] off the QR is the
  /// only credential there is. The agent tries this first and falls back to [secret].
  final String resume;

  const PairHello({
    required this.secret,
    required this.deviceName,
    required this.pubkey,
    this.resume = '',
  });

  Map<String, dynamic> toJson() => {
        'secret': secret,
        'device_name': deviceName,
        'pubkey': pubkey,
        'resume': resume,
      };
}

class PairOk {
  final String session;
  final String agentName;
  final Map<String, dynamic> capabilities;

  /// The token to present NEXT time. Rotates on every use, so it must be stored over the
  /// one that was just spent. '' from an agent too old to issue them, which is not an
  /// error — it just means this phone can only reconnect by QR.
  final String resume;

  const PairOk({
    required this.session,
    required this.agentName,
    required this.capabilities,
    this.resume = '',
  });

  factory PairOk.fromJson(Map<String, dynamic> json) => PairOk(
        session: json['session'] as String,
        agentName: json['agent_name'] as String? ?? '',
        capabilities:
            (json['capabilities'] as Map<String, dynamic>?) ?? const {},
        resume: json['resume'] as String? ?? '',
      );
}

class PairReject {
  final String reason;

  const PairReject({required this.reason});

  factory PairReject.fromJson(Map<String, dynamic> json) =>
      PairReject(reason: json['reason'] as String? ?? 'unknown');
}

class MouseMove {
  final double x;
  final double y;

  const MouseMove({required this.x, required this.y});

  Map<String, dynamic> toJson() => {'x': x, 'y': y};
}

/// Click at an absolute, normalized position — direct-touch mode's tap.
///
/// Deliberately ONE message rather than a move followed by a down/up pair: the pointer is
/// a single piece of shared OS state, so those three can interleave with anything else in
/// flight, and a click landing a few pixels from where the user touched is worse than one
/// that is slightly late.
class MouseClick {
  final String button;
  final double x;
  final double y;

  const MouseClick({this.button = 'left', required this.x, required this.y});

  Map<String, dynamic> toJson() => {'button': button, 'x': x, 'y': y};
}

/// Relative pointer movement — trackpad-style: moves the cursor BY this much
/// from wherever it currently is, rather than jumping to an absolute
/// position. `dx` is a fraction of the laptop's screen WIDTH, `dy` a
/// fraction of its HEIGHT — same normalization convention as [MouseMove]'s
/// x/y, just applied to a delta. Deliberately unbounded: a fast swipe can
/// exceed 1.0 in a single delta; the agent clamps the resulting cursor
/// position, never the delta. See docs/PROTOCOL.md.
class MouseMoveRel {
  final double dx;
  final double dy;

  const MouseMoveRel({required this.dx, required this.dy});

  Map<String, dynamic> toJson() => {'dx': dx, 'dy': dy};
}

/// Presses/releases a button at the pointer's CURRENT position — no x/y,
/// that's the point of relative mode. A down/up pair expresses a drag.
class MouseDown {
  final String button;

  const MouseDown({this.button = 'left'});

  Map<String, dynamic> toJson() => {'button': button};
}

class MouseUp {
  final String button;

  const MouseUp({this.button = 'left'});

  Map<String, dynamic> toJson() => {'button': button};
}

/// Double-click at the current position — a distinct message (not two
/// MouseDown/MouseUp pairs) so the agent's native double-click synthesis
/// handles it, since the phone's gesture recognizer already knows it saw a
/// double-tap.
class MouseDoubleClick {
  final String button;

  const MouseDoubleClick({this.button = 'left'});

  Map<String, dynamic> toJson() => {'button': button};
}

/// Wheel-step units, fractional on the wire. Positive `dy` = content
/// follows the finger toward later content (natural/touch-style
/// scrolling); positive `dx` = content follows the finger rightward.
class Scroll {
  final double dx;
  final double dy;

  const Scroll({this.dx = 0.0, this.dy = 0.0});

  Map<String, dynamic> toJson() => {'dx': dx, 'dy': dy};
}

class KeyPress {
  final String key;
  final List<String> mods;

  const KeyPress({required this.key, this.mods = const []});

  Map<String, dynamic> toJson() => {'key': key, 'mods': mods};
}

class TextInput {
  final String text;

  const TextInput({required this.text});

  Map<String, dynamic> toJson() => {'text': text};
}

class AgentStatus {
  final String state; // "thinking" | "running_tool" | "done" | "stopped" | ...
  final String message;

  const AgentStatus({required this.state, this.message = ''});

  factory AgentStatus.fromJson(Map<String, dynamic> json) => AgentStatus(
        state: json['state'] as String? ?? '',
        message: json['message'] as String? ?? '',
      );
}

/// What Whisper heard, BEFORE wake-word stripping — show verbatim
/// (docs/PROTOCOL.md "Voice & agent").
class AgentTranscript {
  final String text;

  const AgentTranscript({required this.text});

  factory AgentTranscript.fromJson(Map<String, dynamic> json) =>
      AgentTranscript(text: json['text'] as String? ?? '');
}

/// A short spoken confirmation for the phone to speak via TTS — e.g.
/// "Opening Chrome", "Scrolled down", "I didn't catch that".
class AgentSay {
  final String text;

  const AgentSay({required this.text});

  factory AgentSay.fromJson(Map<String, dynamic> json) =>
      AgentSay(text: json['text'] as String? ?? '');
}

/// A sensitive action the agent will not take without an explicit answer.
///
/// [details] carries the same facts as [prompt] but as separate labelled
/// entries — "Send to": "Connor Allan", "Full path": "C:\\...\\a.pdf". The UI
/// renders them as rows rather than folding them into the sentence, because
/// for a message send those two values are the whole decision, and a wrong
/// name is far easier to catch on its own line than inside a paragraph.
///
/// The phone still decides nothing (phone/CLAUDE.md): this is display data.
class AgentConfirm {
  final String action;
  final String prompt;
  final String requestId;
  final Map<String, String> details;

  const AgentConfirm({
    required this.action,
    required this.prompt,
    required this.requestId,
    this.details = const {},
  });

  factory AgentConfirm.fromJson(Map<String, dynamic> json) => AgentConfirm(
        action: json['action'] as String? ?? '',
        prompt: json['prompt'] as String? ?? '',
        requestId: json['request_id'] as String? ?? '',
        details: (json['details'] as Map?)?.map(
              (key, value) => MapEntry('$key', '$value'),
            ) ??
            const {},
      );
}

/// An unprompted alert from the agent — `agent.notify`.
///
/// Everything else the agent sends answers something the user did. This one
/// does not, so it carries the provenance needed to judge it: which [event]
/// raised it, when the event actually HAPPENED ([createdAt], not when it was
/// delivered), and whether it waited in the agent's queue for this phone to
/// connect ([queued]).
///
/// That timestamp is not decoration. A "your computer started" alert delivered
/// the moment you open the app, hours after the fact, reads as a live intrusion
/// warning unless the UI can say when it was raised — so the UI shows it.
class AgentNotify {
  final String event;
  final String title;
  final String body;
  final DateTime? createdAt;
  final bool queued;

  const AgentNotify({
    required this.event,
    required this.title,
    this.body = '',
    this.createdAt,
    this.queued = false,
  });

  factory AgentNotify.fromJson(Map<String, dynamic> json) {
    final ms = (json['created_at'] as num?)?.toInt() ?? 0;
    return AgentNotify(
      event: json['event'] as String? ?? '',
      title: json['title'] as String? ?? '',
      body: json['body'] as String? ?? '',
      createdAt: ms > 0 ? DateTime.fromMillisecondsSinceEpoch(ms) : null,
      queued: json['queued'] as bool? ?? false,
    );
  }

  /// How long ago the EVENT happened, phrased for a one-line subtitle.
  String get age {
    final at = createdAt;
    if (at == null) return '';
    final delta = DateTime.now().difference(at);
    if (delta.inMinutes < 1) return 'just now';
    if (delta.inMinutes < 60) return '${delta.inMinutes} min ago';
    if (delta.inHours < 24) return '${delta.inHours}h ago';
    return '${delta.inDays}d ago';
  }
}

/// The user's answer to an [AgentConfirm] — approve or deny a sensitive action.
/// The phone never decides tier; it only renders the prompt and relays the answer
/// (phone/CLAUDE.md: "it holds no agent logic and makes no security decisions").
class AgentConfirmReply {
  final String requestId;
  final bool approved;

  const AgentConfirmReply({required this.requestId, required this.approved});

  Map<String, dynamic> toJson() => {'request_id': requestId, 'approved': approved};
}

class ErrorMsg {
  final String code;
  final String message;

  const ErrorMsg({required this.code, this.message = ''});

  factory ErrorMsg.fromJson(Map<String, dynamic> json) => ErrorMsg(
        code: json['code'] as String? ?? 'unknown',
        message: json['message'] as String? ?? '',
      );
}

/// Payload for `video.frame` — one compressed screen frame, agent -> phone.
///
/// `seq`/`ts` here are video-stream-specific (independent of the envelope's
/// own `seq`, which covers replay protection for the whole connection).
class VideoFramePayload {
  final int seq;
  final int ts;
  final String format; // "webp" | "jpeg"
  final int width;
  final int height;
  final String data; // base64-encoded compressed image bytes

  const VideoFramePayload({
    required this.seq,
    required this.ts,
    required this.format,
    required this.width,
    required this.height,
    required this.data,
  });

  factory VideoFramePayload.fromJson(Map<String, dynamic> json) =>
      VideoFramePayload(
        seq: json['seq'] as int? ?? 0,
        ts: json['ts'] as int? ?? 0,
        format: json['format'] as String? ?? 'jpeg',
        width: json['width'] as int? ?? 0,
        height: json['height'] as int? ?? 0,
        data: json['data'] as String? ?? '',
      );
}

/// Payload for `cursor.position` — agent -> phone, sent on its own higher-rate
/// schedule, decoupled from video frames (docs/PROTOCOL.md "Cursor position").
/// DirectX Desktop Duplication never captures the cursor (hardware overlay),
/// so this is the ONLY way the phone learns where the pointer is — drawn as
/// an overlay, never composited into frame pixels agent-side.
class CursorPosition {
  final double x; // normalized 0..1 against the laptop's screen
  final double y;
  final String shape; // "arrow" | "text" | "hand" | "resize" | "wait" | "unknown"

  const CursorPosition({required this.x, required this.y, this.shape = 'arrow'});

  factory CursorPosition.fromJson(Map<String, dynamic> json) => CursorPosition(
        x: (json['x'] as num?)?.toDouble() ?? 0.0,
        y: (json['y'] as num?)?.toDouble() ?? 0.0,
        shape: json['shape'] as String? ?? 'arrow',
      );
}

// ---------------------------------------------------------------------------
// Binary video frame — agent -> phone, raw *binary* WebSocket message (NOT the
// JSON envelope above). Replaces `video.frame`/VideoFramePayload as the actual
// delivery mechanism — see docs/PROTOCOL.md "Screen video (binary)" and
// shared/protocol/messages.py's `pack_binary_frame`/`unpack_binary_frame`, the
// source of truth this mirrors exactly.
//
// Layout — network byte order, 19-byte fixed header + raw image bytes:
//   offset 0  (1 byte)  magic    always 0xF1
//   offset 1  (1 byte)  version  currently 1
//   offset 2  (1 byte)  format   1=jpeg, 2=webp
//   offset 3  (4 bytes) seq      uint32
//   offset 7  (8 bytes) tsMs     uint64
//   offset 15 (2 bytes) width    uint16
//   offset 17 (2 bytes) height   uint16
//   offset 19 (...)     image bytes, raw JPEG/WebP, verbatim
// ---------------------------------------------------------------------------

const int binaryFrameMagic = 0xF1;
const int binaryFrameVersion = 1;
const int binaryFrameHeaderSize = 19;

enum BinaryFrameFormat {
  jpeg(1),
  webp(2);

  final int code;
  const BinaryFrameFormat(this.code);

  static BinaryFrameFormat fromCode(int code) => switch (code) {
        1 => BinaryFrameFormat.jpeg,
        2 => BinaryFrameFormat.webp,
        _ => throw FormatException('unknown binary frame format code: $code'),
      };
}

class UnpackedBinaryFrame {
  final int seq;
  final int tsMs;
  final int width;
  final int height;
  final BinaryFrameFormat format;
  final Uint8List imageBytes;

  const UnpackedBinaryFrame({
    required this.seq,
    required this.tsMs,
    required this.width,
    required this.height,
    required this.format,
    required this.imageBytes,
  });

  /// Inverse of the agent's `pack_binary_frame`. Throws [FormatException] on a
  /// too-short buffer, bad magic, unsupported version, or unknown format code
  /// — never returns a half-parsed result.
  factory UnpackedBinaryFrame.parse(Uint8List data) {
    if (data.lengthInBytes < binaryFrameHeaderSize) {
      throw FormatException(
          'binary frame too short: ${data.lengthInBytes} bytes (need >= $binaryFrameHeaderSize)');
    }
    final view = ByteData.sublistView(data);

    final magic = view.getUint8(0);
    if (magic != binaryFrameMagic) {
      throw FormatException(
          'bad binary frame magic: 0x${magic.toRadixString(16)} (expected 0x${binaryFrameMagic.toRadixString(16)})');
    }
    final version = view.getUint8(1);
    if (version != binaryFrameVersion) {
      throw FormatException('unsupported binary frame version: $version');
    }
    final format = BinaryFrameFormat.fromCode(view.getUint8(2));
    final seq = view.getUint32(3, Endian.big);
    final tsMs = view.getUint64(7, Endian.big);
    final width = view.getUint16(15, Endian.big);
    final height = view.getUint16(17, Endian.big);
    final imageBytes = data.sublist(binaryFrameHeaderSize);

    return UnpackedBinaryFrame(
      seq: seq,
      tsMs: tsMs,
      width: width,
      height: height,
      format: format,
      imageBytes: imageBytes,
    );
  }
}

// ---------------------------------------------------------------------------
// Voice audio — phone -> agent, raw *binary* WebSocket message (NOT the JSON
// envelope). Mirrors shared/protocol/messages.py's `pack_audio_message`
// exactly — see docs/PROTOCOL.md "Voice audio (binary)" for the full layout
// rationale (hold-to-talk = one complete, bounded utterance per message,
// never a chunk stream).
//
// Layout — network byte order, 8-byte fixed header + complete WAV file bytes:
//   offset 0 (1 byte)  magic        always 0xA1
//   offset 1 (1 byte)  version      currently 1
//   offset 2 (1 byte)  format       1 = WAV (16-bit PCM)
//   offset 3 (4 bytes) sampleRate   uint32, Hz (informational)
//   offset 7 (1 byte)  channels     uint8 (informational)
//   offset 8 (...)     audio bytes, raw WAV container, verbatim
// ---------------------------------------------------------------------------

const int audioMessageMagic = 0xA1;
const int audioMessageVersion = 1;
const int audioMessageHeaderSize = 8;

enum AudioMessageFormat {
  wavPcm16(1);

  final int code;
  const AudioMessageFormat(this.code);
}

/// Builds one voice audio message: header + complete WAV file bytes, ready to
/// send as a binary WebSocket message. The phone only ever PACKS audio (it
/// never receives any) — there is no corresponding parse function here,
/// mirroring how the agent only ever packs binary video frames.
Uint8List packAudioMessage({
  required int sampleRate,
  required int channels,
  required List<int> audioBytes,
  AudioMessageFormat format = AudioMessageFormat.wavPcm16,
}) {
  final header = ByteData(audioMessageHeaderSize);
  header.setUint8(0, audioMessageMagic);
  header.setUint8(1, audioMessageVersion);
  header.setUint8(2, format.code);
  header.setUint32(3, sampleRate, Endian.big);
  header.setUint8(7, channels);

  final result = Uint8List(audioMessageHeaderSize + audioBytes.length);
  result.setRange(0, audioMessageHeaderSize, header.buffer.asUint8List());
  result.setRange(audioMessageHeaderSize, result.length, audioBytes);
  return result;
}
