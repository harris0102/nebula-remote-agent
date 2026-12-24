/// A one-way "drop whatever you are holding and start again" pulse.
///
/// The soft refresh (`ui/home.dart`'s refresh control) has to reach two widgets that are
/// otherwise none of each other's business: [Touchpad], which may be part-way through a
/// gesture and believe a mouse button is held, and [ScreenView], which may be showing a
/// frame from before the stream stalled. Neither is a piece of state `home.dart` owns, so
/// neither can be reset by rebuilding with a different value.
///
/// A [Listenable] is the smallest thing that works and the honest shape for it: this is
/// an EVENT, not a value. Modelling it as a value ("refreshing: true") would immediately
/// raise the question of when it goes false again, and every answer to that is a timer
/// pretending to be state.
library;

import 'package:flutter/foundation.dart';

class RefreshSignal extends ChangeNotifier {
  int _fired = 0;

  /// How many times this has been fired. Exposed for tests, which otherwise have no way
  /// to distinguish "the widget listened and did nothing" from "the pulse never arrived".
  int get fired => _fired;

  void fire() {
    _fired++;
    notifyListeners();
  }
}
