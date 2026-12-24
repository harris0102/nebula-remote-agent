/// Unit tests for the sensitive-action confirmation round-trip
/// (docs/PROTOCOL.md "Voice & agent", docs/SECURITY.md §3): `agent.confirm` in,
/// `agent.confirm_reply` out. The phone only renders/relays — it never decides tier.
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/protocol/messages.dart';

void main() {
  group('MsgType — confirm types', () {
    test('dotted type strings match the wire protocol exactly', () {
      expect(MsgType.agentConfirm, 'agent.confirm');
      expect(MsgType.agentConfirmReply, 'agent.confirm_reply');
    });
  });

  group('AgentConfirm.fromJson', () {
    test('parses action/prompt/request_id from the agent', () {
      final confirm = AgentConfirm.fromJson({
        'action': 'fs_open',
        'prompt': "Open 'C:\\risky.exe'?",
        'request_id': 'req-123',
      });
      expect(confirm.action, 'fs_open');
      expect(confirm.prompt, "Open 'C:\\risky.exe'?");
      expect(confirm.requestId, 'req-123');
    });

    test('missing fields default to empty strings rather than throwing', () {
      final confirm = AgentConfirm.fromJson(const {});
      expect(confirm.action, '');
      expect(confirm.prompt, '');
      expect(confirm.requestId, '');
    });
  });

  group('AgentConfirmReply', () {
    test('serializes request_id and approved', () {
      const reply = AgentConfirmReply(requestId: 'req-123', approved: true);
      expect(reply.toJson(), {'request_id': 'req-123', 'approved': true});
    });

    test('declined reply carries approved: false', () {
      const reply = AgentConfirmReply(requestId: 'req-456', approved: false);
      expect(reply.toJson(), {'request_id': 'req-456', 'approved': false});
    });
  });

  group('buildEnvelope with agent.confirm_reply round-trips through the wire format', () {
    test('confirm_reply envelope encodes and decodes losslessly', () {
      final seq = SeqCounter();
      final env = buildEnvelope(
        type: MsgType.agentConfirmReply,
        seqCounter: seq,
        session: 'tok',
        data: const AgentConfirmReply(requestId: 'req-789', approved: true).toJson(),
      );
      final decoded = Envelope.decode(env.encode());
      expect(decoded.type, MsgType.agentConfirmReply);
      expect(decoded.data['request_id'], 'req-789');
      expect(decoded.data['approved'], true);
      expect(decoded.session, 'tok');
    });
  });
}
