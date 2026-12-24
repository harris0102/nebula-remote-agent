/// Every address this phone has connected to, so coming back does not mean walking to
/// the laptop.
///
/// **The fact this is built on.** A Cloudflare Quick Tunnel keeps its hostname for as
/// long as the agent process lives (docs/ARCHITECTURE.md §3b-ii). It changes when the
/// agent restarts or the tunnel dies — not when the *phone* disconnects. So an address
/// scanned this morning is very often still the right address this afternoon, and making
/// the user re-scan a QR to use it was solving the wrong problem.
///
/// **What could not be stored before, and now can.** The QR's pairing secret is
/// single-use: the agent burns it the moment it is accepted (`security/pairing.py`), so a
/// stored `url|secret` could never be replayed and the address alone was not enough to
/// get back in. The agent now also issues a **resume token** on every successful pairing
/// (docs/SECURITY.md §2.2a) — never displayed, rotated on every use, and dead when the
/// agent stops. That token is what makes a stored address usable, and it is why this file
/// exists at all rather than just remembering a string.
///
/// **What is deliberately NOT promised.** A stored address is a good guess, not a
/// guarantee. When the agent has restarted, the hostname is gone and the resume token
/// with it; the connect attempt then fails and the UI has to say *that*, not spin. See
/// `ui/connect_view.dart` for the wording and `transport/control_socket.dart` for how a
/// dead hostname is told apart from a live one that refused us.
library;

import 'dart:convert';

import 'package:shared_preferences/shared_preferences.dart';

import 'qr_scan.dart';

/// One remembered address.
class SavedConnection {
  const SavedConnection({
    required this.url,
    required this.secret,
    required this.resume,
    required this.agentName,
    required this.firstSeenAt,
    required this.lastUsedAt,
  });

  final String url;

  /// The QR secret this address was first paired with. Kept because it is the only thing
  /// that works on the *first* connect to a given agent; after that [resume] takes over
  /// and this is almost certainly spent.
  final String secret;

  /// The rolling reconnect token, or '' if this phone has never completed a pairing here.
  final String resume;

  /// The laptop's name, once the agent has told us. '' until then.
  final String agentName;

  final DateTime firstSeenAt;
  final DateTime lastUsedAt;

  /// What to hand `ControlSocket.connectAndPair`.
  PairingQrResult get pairing =>
      PairingQrResult(url: url, secret: secret, resume: resume);

  Duration get age => DateTime.now().difference(lastUsedAt);

  /// Whether this is worth trying automatically, on launch, with nobody watching.
  ///
  /// Not a security expiry — the agent enforces that itself and fails closed. It is a UX
  /// judgement, and it is deliberately NOT the same question as "should this be offered
  /// in the list": a day-old address is very likely dead and should not silently produce
  /// a spinner at launch, but it costs nothing to leave it on screen as something the
  /// user can tap on purpose.
  bool get worthTrying => age < const Duration(hours: 12);

  /// Short human phrasing of [age] — "just now", "23m ago", "3d ago".
  String get lastUsedLabel {
    final d = age;
    if (d.inMinutes < 1) return 'just now';
    if (d.inMinutes < 60) return '${d.inMinutes}m ago';
    if (d.inHours < 24) return '${d.inHours}h ago';
    return '${d.inDays}d ago';
  }

  /// The address without its scheme — what fits on a phone-width line.
  String get displayUrl {
    final uri = Uri.tryParse(url);
    if (uri == null || !uri.hasAuthority) return url;
    final path = uri.path;
    return uri.host + (path.isEmpty || path == '/' ? '' : path);
  }

  SavedConnection copyWith({
    String? secret,
    String? resume,
    String? agentName,
    DateTime? lastUsedAt,
  }) =>
      SavedConnection(
        url: url,
        secret: secret ?? this.secret,
        resume: resume ?? this.resume,
        agentName: agentName ?? this.agentName,
        firstSeenAt: firstSeenAt,
        lastUsedAt: lastUsedAt ?? this.lastUsedAt,
      );

  Map<String, dynamic> toJson() => {
        'url': url,
        'secret': secret,
        'resume': resume,
        'agent_name': agentName,
        'first_seen_at': firstSeenAt.millisecondsSinceEpoch,
        'saved_at': lastUsedAt.millisecondsSinceEpoch,
      };

  /// Null for anything that is not a usable entry — a half-written record is worse than
  /// no record, because it produces a tappable row that can never connect.
  static SavedConnection? fromJson(Map<String, dynamic> map) {
    final url = map['url'];
    if (url is! String || url.isEmpty) return null;
    final savedAt = (map['saved_at'] as num?)?.toInt() ?? 0;
    return SavedConnection(
      url: url,
      secret: map['secret'] as String? ?? '',
      resume: map['resume'] as String? ?? '',
      agentName: map['agent_name'] as String? ?? '',
      firstSeenAt: DateTime.fromMillisecondsSinceEpoch(
          (map['first_seen_at'] as num?)?.toInt() ?? savedAt),
      lastUsedAt: DateTime.fromMillisecondsSinceEpoch(savedAt),
    );
  }
}

/// The address book, most-recently-used first.
///
/// Backed by `shared_preferences` — a handful of short strings, read once at launch. The
/// list is capped ([maxEntries]) because a history nobody can scan is not a history, and
/// because every entry holds a credential that should not outlive its usefulness.
class ConnectionStore {
  ConnectionStore({SharedPreferences? preferences}) : _prefs = preferences;

  static const String key = 'nebula.connections';

  /// The single-entry key this store replaced. Still READ, once, so upgrading the app
  /// does not throw away the pairing someone is in the middle of using.
  static const String legacyKey = 'nebula.last_pairing';

  static const int maxEntries = 8;

  SharedPreferences? _prefs;

  Future<SharedPreferences> get _preferences async =>
      _prefs ??= await SharedPreferences.getInstance();

  /// Every remembered address, most recent first.
  ///
  /// Always a GROWABLE list, including on the empty and error paths: [remember] inserts
  /// into what this returns and [remove] filters it, so a `const []` here is an
  /// "Unsupported operation: Cannot add to an unmodifiable list" the first time someone
  /// pairs on a fresh install.
  Future<List<SavedConnection>> history() async {
    final prefs = await _preferences;
    final raw = prefs.getString(key);
    if (raw == null) return _migrateLegacy(prefs);
    try {
      final list = jsonDecode(raw) as List<dynamic>;
      final entries = <SavedConnection>[];
      for (final item in list) {
        if (item is! Map) continue;
        final entry = SavedConnection.fromJson(Map<String, dynamic>.from(item));
        if (entry != null) entries.add(entry);
      }
      entries.sort((a, b) => b.lastUsedAt.compareTo(a.lastUsedAt));
      return entries;
    } catch (_) {
      // A corrupt list is not worth failing a launch over; forget it and start clean.
      await prefs.remove(key);
      return <SavedConnection>[];
    }
  }

  /// The most recently used address, or null.
  Future<SavedConnection?> current() async {
    final entries = await history();
    return entries.isEmpty ? null : entries.first;
  }

  /// Record an address, or refresh the one already stored for the same URL.
  ///
  /// `resume` and `agentName` are only overwritten when a non-empty value is supplied: a
  /// plain "we are about to try this again" must not wipe the token that makes trying it
  /// work.
  Future<SavedConnection> remember(
    PairingQrResult pairing, {
    String? resume,
    String? agentName,
    bool touch = true,
  }) async {
    final prefs = await _preferences;
    final entries = await history();
    final now = DateTime.now();
    final index = entries.indexWhere((e) => e.url == pairing.url);

    final SavedConnection entry;
    if (index >= 0) {
      final existing = entries.removeAt(index);
      entry = existing.copyWith(
        secret: pairing.secret.isNotEmpty ? pairing.secret : null,
        resume: (resume != null && resume.isNotEmpty)
            ? resume
            : (pairing.resume.isNotEmpty ? pairing.resume : null),
        agentName: (agentName != null && agentName.isNotEmpty) ? agentName : null,
        lastUsedAt: touch ? now : existing.lastUsedAt,
      );
    } else {
      entry = SavedConnection(
        url: pairing.url,
        secret: pairing.secret,
        resume: resume ?? pairing.resume,
        agentName: agentName ?? '',
        firstSeenAt: now,
        lastUsedAt: now,
      );
    }

    entries.insert(0, entry);
    await _write(prefs, entries.take(maxEntries).toList());
    return entry;
  }

  /// Forget one address. Its resume token goes with it, which is the point — this is how
  /// a user un-remembers a computer.
  Future<void> remove(String url) async {
    final prefs = await _preferences;
    final entries = await history();
    entries.removeWhere((e) => e.url == url);
    await _write(prefs, entries);
  }

  Future<void> clear() async {
    final prefs = await _preferences;
    await prefs.remove(key);
    await prefs.remove(legacyKey);
  }

  Future<void> _write(SharedPreferences prefs, List<SavedConnection> entries) async {
    await prefs.setString(
      key,
      jsonEncode([for (final e in entries) e.toJson()]),
    );
    // The migration source is consumed once and never read again.
    await prefs.remove(legacyKey);
  }

  Future<List<SavedConnection>> _migrateLegacy(SharedPreferences prefs) async {
    final raw = prefs.getString(legacyKey);
    if (raw == null) return <SavedConnection>[];
    try {
      final map = jsonDecode(raw) as Map<String, dynamic>;
      final url = map['url'] as String?;
      final secret = map['secret'] as String?;
      if (url == null || secret == null) {
        await prefs.remove(legacyKey);
        return <SavedConnection>[];
      }
      final savedAt =
          DateTime.fromMillisecondsSinceEpoch((map['saved_at'] as num?)?.toInt() ?? 0);
      final entry = SavedConnection(
        url: url,
        secret: secret,
        resume: '',
        agentName: '',
        firstSeenAt: savedAt,
        lastUsedAt: savedAt,
      );
      await _write(prefs, [entry]);
      return [entry];
    } catch (_) {
      await prefs.remove(legacyKey);
      return <SavedConnection>[];
    }
  }
}
