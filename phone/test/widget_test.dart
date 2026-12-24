import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:nebula_phone/main.dart';

void main() {
  testWidgets('home screen shows the scan-to-pair entry point', (tester) async {
    await tester.pumpWidget(const NebulaApp());
    await tester.pump();

    expect(find.text('Scan the pairing code'), findsOneWidget);
    expect(find.byIcon(Icons.qr_code_scanner), findsWidgets);
    // STOP only shows once paired (an AppBar action, not a floating button —
    // see ui/home.dart). Confirming no FloatingActionButton exists at all is
    // also a regression guard for the old centerFloat FAB that used to
    // overlap the keyboard panel's Tab/Enter keys in landscape.
    expect(find.byType(FloatingActionButton), findsNothing);
  });
}
