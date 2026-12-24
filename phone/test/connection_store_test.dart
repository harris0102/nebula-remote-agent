/// The address book: what it keeps, what it refuses to keep, and what it does with a
/// stored entry that has gone bad.
///
/// The behaviour worth guarding hardest is the resume token. It rotates on every use
/// (docs/SECURITY.md §2.2a), so "remember this address again" must never be allowed to
/// overwrite a live token with an empty string — doing so silently spends the phone's
/// last free reconnect and the only symptom is a `pair.reject` an hour later, by which
/// time nothing points at this file.
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/pairing/connection_store.dart';
import 'package:nebula_phone/pairing/qr_scan.dart';
import 'package:shared_preferences/shared_preferences.dart';

const _a = PairingQrResult(url: 'wss://a-b-c.trycloudflare.com', secret: 's3cret');
const _b = PairingQrResult(url: 'wss://d-e-f.trycloudflare.com', secret: 'other');

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  group('remembering', () {
    test('an address survives being stored and read back', () async {
      final store = ConnectionStore();
      await store.remember(_a, resume: 'tok-1', agentName: 'TEST-LAPTOP');

      final entries = await ConnectionStore().history();
      expect(entries, hasLength(1));
      expect(entries.single.url, _a.url);
      expect(entries.single.secret, 's3cret');
      expect(entries.single.resume, 'tok-1');
      expect(entries.single.agentName, 'TEST-LAPTOP');
    });

    test('the history is most-recent-first', () async {
      final store = ConnectionStore();
      await store.remember(_a);
      await Future<void>.delayed(const Duration(milliseconds: 5));
      await store.remember(_b);

      final entries = await store.history();
      expect(entries.map((e) => e.url), [_b.url, _a.url]);
    });

    test('re-using an address moves it to the front rather than duplicating it', () async {
      final store = ConnectionStore();
      await store.remember(_a);
      await Future<void>.delayed(const Duration(milliseconds: 5));
      await store.remember(_b);
      await Future<void>.delayed(const Duration(milliseconds: 5));
      await store.remember(_a);

      final entries = await store.history();
      expect(entries, hasLength(2));
      expect(entries.first.url, _a.url);
    });

    test('a rotated token replaces the one it was issued for', () async {
      final store = ConnectionStore();
      await store.remember(_a, resume: 'tok-1');
      await store.remember(_a, resume: 'tok-2');
      expect((await store.current())!.resume, 'tok-2');
    });

    test('remembering without a token does NOT wipe the one already stored', () async {
      // The whole reconnect story hangs off this: a bare "try this again" must not spend
      // the credential that makes trying it work.
      final store = ConnectionStore();
      await store.remember(_a, resume: 'tok-1');
      await store.remember(_a);
      expect((await store.current())!.resume, 'tok-1');
    });

    test('the agent name is filled in once known and not blanked afterwards', () async {
      final store = ConnectionStore();
      await store.remember(_a);
      expect((await store.current())!.agentName, '');
      await store.remember(_a, agentName: 'TEST-LAPTOP');
      await store.remember(_a);
      expect((await store.current())!.agentName, 'TEST-LAPTOP');
    });

    test('the list is capped', () async {
      final store = ConnectionStore();
      for (var i = 0; i < ConnectionStore.maxEntries + 4; i++) {
        await store.remember(PairingQrResult(url: 'wss://n$i.trycloudflare.com', secret: 's'));
        await Future<void>.delayed(const Duration(milliseconds: 2));
      }
      expect((await store.history()).length, ConnectionStore.maxEntries);
    });
  });

  group('forgetting', () {
    test('one address can be deleted without touching the others', () async {
      final store = ConnectionStore();
      await store.remember(_a);
      await store.remember(_b);
      await store.remove(_a.url);

      final entries = await store.history();
      expect(entries.map((e) => e.url), [_b.url]);
    });

    test('clearing forgets everything', () async {
      final store = ConnectionStore();
      await store.remember(_a);
      await store.clear();
      expect(await store.history(), isEmpty);
      expect(await store.current(), isNull);
    });

    test('removing something that was never there is not an error', () async {
      final store = ConnectionStore();
      await store.remember(_a);
      await store.remove('wss://never-seen.trycloudflare.com');
      expect(await store.history(), hasLength(1));
    });
  });

  group('freshness', () {
    test('a just-used address is worth auto-resuming', () async {
      final store = ConnectionStore();
      await store.remember(_a);
      final entry = (await store.current())!;
      expect(entry.worthTrying, isTrue);
      expect(entry.lastUsedLabel, 'just now');
    });

    test('a days-old address is offered but not auto-resumed', () async {
      // Tapping it deliberately is fine. Spinning on it at launch, with no explanation,
      // is what made a dead address feel like a broken app.
      final old = DateTime.now().subtract(const Duration(days: 3));
      SharedPreferences.setMockInitialValues({
        ConnectionStore.key:
            '[{"url":"wss://x.trycloudflare.com","secret":"s","resume":"t",'
                '"saved_at":${old.millisecondsSinceEpoch}}]',
      });
      final entry = (await ConnectionStore().current())!;
      expect(entry.worthTrying, isFalse);
      expect(entry.lastUsedLabel, '3d ago');
    });

    test('the age label reads sensibly across the ranges', () async {
      SavedConnection at(Duration ago) => SavedConnection(
            url: 'wss://x.y',
            secret: '',
            resume: '',
            agentName: '',
            firstSeenAt: DateTime.now(),
            lastUsedAt: DateTime.now().subtract(ago),
          );
      expect(at(const Duration(seconds: 20)).lastUsedLabel, 'just now');
      expect(at(const Duration(minutes: 23)).lastUsedLabel, '23m ago');
      expect(at(const Duration(hours: 5)).lastUsedLabel, '5h ago');
      expect(at(const Duration(days: 2)).lastUsedLabel, '2d ago');
    });
  });

  group('bad data', () {
    test('a corrupt list is discarded rather than crashing the launch', () async {
      SharedPreferences.setMockInitialValues({ConnectionStore.key: 'not json at all'});
      final store = ConnectionStore();
      expect(await store.history(), isEmpty);
      // ...and it cleaned up after itself, so it cannot fail twice.
      expect(await store.history(), isEmpty);
    });

    test('an entry with no url is dropped, and the rest survive', () async {
      SharedPreferences.setMockInitialValues({
        ConnectionStore.key:
            '[{"secret":"s"},{"url":"wss://good.trycloudflare.com","secret":"s"}]',
      });
      final entries = await ConnectionStore().history();
      expect(entries.map((e) => e.url), ['wss://good.trycloudflare.com']);
    });
  });

  group('migration from the single-slot store', () {
    test('the pairing someone is mid-way through using is not thrown away', () async {
      SharedPreferences.setMockInitialValues({
        ConnectionStore.legacyKey:
            '{"url":"wss://old.trycloudflare.com","secret":"s","saved_at":'
                '${DateTime.now().millisecondsSinceEpoch}}',
      });
      final store = ConnectionStore();
      final entries = await store.history();
      expect(entries, hasLength(1));
      expect(entries.single.url, 'wss://old.trycloudflare.com');
      // It has no reconnect token — it predates them — so the UI must say the QR is needed.
      expect(entries.single.resume, isEmpty);
    });

    test('a corrupt legacy entry migrates to nothing rather than failing', () async {
      SharedPreferences.setMockInitialValues({
        ConnectionStore.legacyKey: 'not json at all',
      });
      expect(await ConnectionStore().history(), isEmpty);
    });

    test('the legacy key is consumed once and not read again', () async {
      SharedPreferences.setMockInitialValues({
        ConnectionStore.legacyKey:
            '{"url":"wss://old.trycloudflare.com","secret":"s","saved_at":1}',
      });
      final store = ConnectionStore();
      await store.history();
      await store.remove('wss://old.trycloudflare.com');
      expect(await store.history(), isEmpty,
          reason: 'a consumed legacy entry came back after being deleted');
    });
  });

  group('display', () {
    test('the scheme is dropped so the address fits a phone-width line', () {
      final entry = SavedConnection(
        url: 'wss://example-host-xyz.trycloudflare.com',
        secret: '',
        resume: '',
        agentName: '',
        firstSeenAt: _epoch,
        lastUsedAt: _epoch,
      );
      expect(entry.displayUrl, 'example-host-xyz.trycloudflare.com');
    });
  });

  group('pasted addresses', () {
    test('a bare host is accepted and normalized to a websocket URL', () {
      expect(parsePastedAddress('example-host-xyz.trycloudflare.com').toString(),
          'wss://example-host-xyz.trycloudflare.com');
    });

    test('an https URL copied off the laptop is accepted', () {
      expect(parsePastedAddress('https://a-b-c.trycloudflare.com').toString(),
          'wss://a-b-c.trycloudflare.com');
    });

    test('a whole QR payload is tolerated — people paste the lot', () {
      expect(parsePastedAddress('https://a-b-c.trycloudflare.com|s3cret').toString(),
          'wss://a-b-c.trycloudflare.com');
    });

    test('surrounding whitespace is forgiven', () {
      expect(parsePastedAddress('  https://a-b-c.trycloudflare.com \n').toString(),
          'wss://a-b-c.trycloudflare.com');
    });

    test('nonsense is refused rather than dialled', () {
      // A slow DNS failure is a much worse answer than an immediate "that is not an
      // address".
      expect(parsePastedAddress(''), isNull);
      expect(parsePastedAddress('   '), isNull);
      expect(parsePastedAddress('hello world'), isNull);
      expect(parsePastedAddress('localhost'), isNull);
      expect(parsePastedAddress('ftp://a.b.com'), isNull);
    });
  });
}

final _epoch = DateTime.fromMillisecondsSinceEpoch(0);
