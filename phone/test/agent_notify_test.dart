/// Tests for `agent.notify` — the one message the agent sends unprompted
/// (docs/PROTOCOL.md "Notifications"), and for the labelled detail rows that
/// `agent.confirm` grew for message sends.
///
/// The parsing tests care most about PROVENANCE. A "your computer started"
/// alert that arrives the moment the app opens, hours after the fact, reads as
/// a live intrusion warning unless the payload can say when the event actually
/// happened and that it had been waiting — so `queued` and `createdAt` are
/// asserted as carefully as the title is.
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/protocol/messages.dart';

void main() {
  group('MsgType', () {
    test('agent.notify matches the wire protocol exactly', () {
      expect(MsgType.agentNotify, 'agent.notify');
    });
  });

  group('AgentNotify.fromJson', () {
    test('parses a live alert', () {
      final notify = AgentNotify.fromJson({
        'event': 'startup',
        'title': 'Your computer started',
        'body': 'The agent started at 09:12 on 27 Aug.',
        'created_at': 1756000000000,
        'queued': false,
      });
      expect(notify.event, 'startup');
      expect(notify.title, 'Your computer started');
      expect(notify.body, contains('09:12'));
      expect(notify.queued, isFalse);
      expect(notify.createdAt, DateTime.fromMillisecondsSinceEpoch(1756000000000));
    });

    test('a queued alert says so', () {
      final notify = AgentNotify.fromJson({
        'event': 'startup',
        'title': 'Your computer started',
        'queued': true,
        'created_at': 1756000000000,
      });
      expect(notify.queued, isTrue);
    });

    test('missing fields default rather than throwing', () {
      final notify = AgentNotify.fromJson(const {});
      expect(notify.event, '');
      expect(notify.title, '');
      expect(notify.body, '');
      expect(notify.queued, isFalse);
      expect(notify.createdAt, isNull);
    });

    test('a zero timestamp is absent, not 1970', () {
      final notify = AgentNotify.fromJson(const {'created_at': 0});
      expect(notify.createdAt, isNull);
      expect(notify.age, '');
    });
  });

  group('AgentNotify.age', () {
    AgentNotify at(Duration ago) => AgentNotify(
          event: 'startup',
          title: 'Your computer started',
          createdAt: DateTime.now().subtract(ago),
        );

    test('seconds read as "just now"', () {
      expect(at(const Duration(seconds: 20)).age, 'just now');
    });

    test('minutes', () {
      expect(at(const Duration(minutes: 14)).age, '14 min ago');
    });

    test('hours', () {
      expect(at(const Duration(hours: 4)).age, '4h ago');
    });

    test('days', () {
      expect(at(const Duration(days: 2)).age, '2d ago');
    });
  });

  group('AgentNotify through the envelope', () {
    test('an agent.notify envelope decodes losslessly', () {
      final env = Envelope.fromJson({
        'v': 1,
        'type': MsgType.agentNotify,
        'id': 'n1',
        'seq': 7,
        'ts': 1756000000000,
        'session': 'tok',
        'data': {
          'event': 'startup',
          'title': 'Your computer started',
          'body': 'body text',
          'created_at': 1756000000000,
          'queued': true,
        },
      });
      expect(env.type, MsgType.agentNotify);
      final notify = AgentNotify.fromJson(env.data);
      expect(notify.title, 'Your computer started');
      expect(notify.queued, isTrue);
    });
  });

  group('AgentConfirm details', () {
    test('labelled rows are parsed for a message send', () {
      final confirm = AgentConfirm.fromJson({
        'action': 'send_message',
        'prompt': 'Send the file assignment.pdf to Connor Allan on WhatsApp?',
        'request_id': 'req-1',
        'details': {
          'Send to': 'Connor Allan',
          'Via': 'WhatsApp',
          'File': 'assignment.pdf',
          'Full path': r'C:\Users\<user>\Downloads\assignment.pdf',
        },
      });
      expect(confirm.action, 'send_message');
      expect(confirm.details['Send to'], 'Connor Allan');
      expect(confirm.details['Full path'], r'C:\Users\<user>\Downloads\assignment.pdf');
    });

    test('non-string detail values are coerced, not dropped', () {
      final confirm = AgentConfirm.fromJson({
        'action': 'fs_open',
        'prompt': 'Open it?',
        'request_id': 'req-2',
        'details': {'Steps': 3},
      });
      expect(confirm.details['Steps'], '3');
    });

    test('a confirm with no details still parses (older agent, other actions)', () {
      final confirm = AgentConfirm.fromJson({
        'action': 'fs_open',
        'prompt': "Open 'C:\\risky.exe'?",
        'request_id': 'req-3',
      });
      expect(confirm.details, isEmpty);
      expect(confirm.prompt, "Open 'C:\\risky.exe'?");
    });
  });
}
