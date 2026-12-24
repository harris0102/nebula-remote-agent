/// The key vocabulary, mirrored from `shared/protocol/messages.py`.
///
/// `input.key` carries a NAME, not a scancode (docs/PROTOCOL.md "Input"), and the agent
/// validates that name against a fixed list before pressing anything — an unknown name
/// comes back as an `error`, not as a keystroke. So these constants are not decoration:
/// a typo here is a button that silently does nothing on the laptop, which is exactly
/// the failure this file exists to make impossible.
///
/// The names are pynput's, because pynput is already the cross-platform layer every
/// `PlatformController` uses. That is why the Windows key is `cmd` and not `win`: pynput
/// calls the Windows / Command / Super key `cmd` on every OS. (The agent does accept
/// `win` as an alias, but the canonical name is what we send.)
library;

/// A sink for a key press. Matches `KeyboardPanel.onKey` and the socket wiring in
/// `ui/home.dart`, so the same callback can be handed to a panel, a rail button or a
/// test double.
typedef KeySender = void Function(String key, {List<String> mods});

class NebulaKeys {
  const NebulaKeys._();

  // modifiers
  static const String ctrl = 'ctrl';
  static const String alt = 'alt';
  static const String shift = 'shift';

  /// The Windows / Start key. pynput's cross-platform name for it — see the library
  /// comment before renaming this to something that reads better.
  static const String windows = 'cmd';

  // named keys
  /// pynput calls the escape key `esc`, not `escape` — and the agent validates the
  /// name it is given, so the shorter spelling is not optional. A canonical
  /// "escape" reached the desktop as a ValueError instead of a keystroke.
  static const String esc = 'esc';
  static const String tab = 'tab';
  static const String enter = 'enter';
  static const String backspace = 'backspace';
  static const String delete = 'delete';
  static const String up = 'up';
  static const String down = 'down';
  static const String left = 'left';
  static const String right = 'right';
}

/// The symbols the keyboard panel offers as one-tap buttons.
///
/// **These are CHARACTERS, and they are sent with `input.text` — never `input.key`.**
/// That is the entire reason this list is here rather than beside the named keys above.
/// `input.key` carries a key NAME the agent checks against a fixed vocabulary before
/// pressing anything; a character has no name, it has a value, and the channel for values
/// is `input.text` (docs/PROTOCOL.md, "Input"). A single character does happen to survive
/// `input.key` — that is how `ctrl+c` names its `c` — but routing typing through it is
/// how a validated "press one key" quietly becomes an unvalidated "type anything".
///
/// **Why buttons at all, when the phone has a keyboard.** Because the phone's keyboard is
/// not ours. Between the key a person presses and the string Nebula reads sits an IME
/// that autocorrects, predicts, composes and substitutes — and the text most worth sending
/// to a laptop (an email address, a path, a command, a password) is exactly the text an
/// IME is worst at leaving alone. The field below has every one of those behaviours turned
/// off, and these buttons are the belt to that braces: one tap, one character, nothing in
/// between.
///
/// Ordered by how often you actually reach for them rather than by ASCII value.
const List<String> symbolCharacters = [
  '@', '#', r'$', '%', '&', '*',
  '(', ')', '[', ']', '{', '}',
  '-', '_', '+', '=', '/', '\\',
  ':', ';', "'", '"', '|', '~',
  '<', '>', '?', '!', '^', '`',
];
