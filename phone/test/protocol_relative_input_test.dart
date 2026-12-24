/// Unit tests for the new relative-pointer protocol message payloads
/// (docs/PROTOCOL.md "Relative pointer (trackpad-style)").
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:nebula_phone/protocol/messages.dart';

void main() {
  group('MsgType — new relative input types', () {
    test('dotted type strings match the wire protocol exactly', () {
      expect(MsgType.inputMouseMoveRel, 'input.mouse_move_rel');
      expect(MsgType.inputMouseDown, 'input.mouse_down');
      expect(MsgType.inputMouseUp, 'input.mouse_up');
      expect(MsgType.inputMouseDoubleClick, 'input.mouse_double_click');
      expect(MsgType.inputScroll, 'input.scroll');
    });
  });

  group('MouseMoveRel', () {
    test('serializes dx/dy as normalized (fraction of screen) deltas', () {
      const payload = MouseMoveRel(dx: 0.02, dy: -0.015);
      expect(payload.toJson(), {'dx': 0.02, 'dy': -0.015});
    });

    test('deltas outside -1..1 are representable — deliberately unbounded on the wire', () {
      const payload = MouseMoveRel(dx: 1.5, dy: -2.3);
      expect(payload.toJson(), {'dx': 1.5, 'dy': -2.3});
    });
  });

  group('MouseDown / MouseUp', () {
    test('default to the left button', () {
      expect(const MouseDown().toJson(), {'button': 'left'});
      expect(const MouseUp().toJson(), {'button': 'left'});
    });

    test('carry the given button and no position — that is the point of relative mode', () {
      final down = const MouseDown(button: 'right').toJson();
      final up = const MouseUp(button: 'right').toJson();
      expect(down, {'button': 'right'});
      expect(up, {'button': 'right'});
      expect(down.containsKey('x'), isFalse);
      expect(down.containsKey('y'), isFalse);
    });

    test('middle button is representable', () {
      expect(const MouseDown(button: 'middle').toJson(), {'button': 'middle'});
    });
  });

  group('MouseDoubleClick', () {
    test('defaults to the left button, no position', () {
      final json = const MouseDoubleClick().toJson();
      expect(json, {'button': 'left'});
      expect(json.containsKey('x'), isFalse);
    });
  });

  group('Scroll', () {
    test('defaults dx/dy to 0.0', () {
      expect(const Scroll().toJson(), {'dx': 0.0, 'dy': 0.0});
    });

    test('carries fractional wheel-step deltas for both axes', () {
      expect(const Scroll(dx: 0.5, dy: -2.25).toJson(), {'dx': 0.5, 'dy': -2.25});
    });
  });

  group('buildEnvelope with relative input types round-trips through the wire format', () {
    test('mouse_move_rel envelope encodes and decodes losslessly', () {
      final seq = SeqCounter();
      final env = buildEnvelope(
        type: MsgType.inputMouseMoveRel,
        seqCounter: seq,
        session: 'tok',
        data: const MouseMoveRel(dx: 0.03, dy: -0.02).toJson(),
      );
      final decoded = Envelope.decode(env.encode());
      expect(decoded.type, MsgType.inputMouseMoveRel);
      expect(decoded.data['dx'], 0.03);
      expect(decoded.data['dy'], -0.02);
      expect(decoded.session, 'tok');
    });
  });
}
