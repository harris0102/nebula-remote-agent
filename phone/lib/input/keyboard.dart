/// The keyboard panel: a text field, a symbol row, and the keys a phone's own soft
/// keyboard cannot send (docs/PROTOCOL.md §2, "Input" — `input.text` and `input.key`).
///
/// ## The one rule this file exists to enforce
///
/// **A character goes out as `input.text`. A named key goes out as `input.key`.** Never
/// the other way round. `input.key` carries a NAME the agent checks against a fixed
/// vocabulary before pressing anything, because `PlatformController.key` types an
/// unrecognised name as a literal string — so an unvalidated key field would turn "press
/// one key" into "type anything". A single character does pass that check (it is how
/// `ctrl+c` names its `c`), which makes the wrong routing look like it works right up
/// until someone widens the vocabulary to make a symbol fit. Every button below that
/// produces a character calls [onText]; every button that produces a key calls [onKey];
/// `test/keyboard_test.dart` asserts both directions.
///
/// ## Why there is a text field AND buttons AND a symbol row
///
/// Android's soft keyboard gives us characters, and characters are what `input.text` is
/// for — one message per sentence beats one per keystroke over a tunnel. What it does not
/// give us is Escape, Tab, the arrow keys, or any chord: those have no representation in a
/// text field's value, so they are buttons that send `input.key` directly.
///
/// The symbol row answers a third problem, and it is the one that produced a bug report.
/// The phone's keyboard is not ours: between the key a person presses and the string this
/// widget reads sits an IME that autocorrects, predicts, composes and substitutes. The
/// text most worth sending to a laptop — an email address, a path, a command — is exactly
/// the text an IME is worst at leaving alone, and when it rewrites `test.user.60@example.com`
/// there is nothing downstream that can tell. So this field turns every one of those
/// behaviours off ([_field]), and the symbol row is the belt to that braces: one tap, one
/// character, no IME anywhere in the path.
///
/// **Why the Windows key and Alt+Tab are NOT here.** They are the two keys you press to
/// get somewhere else — open the Start menu, switch window — and needing to open a
/// keyboard panel over the video first is backwards. They live in the app bar and the
/// landscape rail instead; see `ui/home.dart` and `ui/paired_view.dart`.
///
/// The panel is laid out to survive a short window: every row wraps rather than overflows,
/// so a landscape phone with the system keyboard also up shrinks the panel instead of
/// painting a yellow-and-black overflow stripe over the video.
library;

import 'package:flutter/material.dart';

import 'keys.dart';

class KeyboardPanel extends StatefulWidget {
  /// Characters. Everything the user types, and every symbol button.
  final void Function(String text) onText;

  /// Named keys and chords. Never characters on their own.
  final KeySender onKey;

  const KeyboardPanel({
    super.key,
    required this.onText,
    required this.onKey,
  });

  @override
  State<KeyboardPanel> createState() => _KeyboardPanelState();
}

class _KeyboardPanelState extends State<KeyboardPanel> {
  final _controller = TextEditingController();
  final _focus = FocusNode();

  /// Whether the symbol row is showing. Collapsed by default: thirty buttons above the
  /// video is a lot to pay for permanently, and the row is reached in one tap.
  bool _symbolsOpen = false;

  void _sendAndClear() {
    final text = _controller.text;
    if (text.isEmpty) return;
    widget.onText(text);
    _controller.clear();
    // Keep the caret where it was: typing a second line should not need another tap.
    _focus.requestFocus();
  }

  /// One symbol, as one `input.text` message.
  ///
  /// Sent immediately rather than inserted into the field, because the reason to reach
  /// for this row is that the character needs to arrive at the laptop now — usually into
  /// a field on the laptop that already has the rest of the text in it.
  void _sendCharacter(String character) {
    widget.onText(character);
  }

  @override
  void dispose() {
    _controller.dispose();
    _focus.dispose();
    super.dispose();
  }

  /// The text field, with every IME transformation explicitly disabled.
  ///
  /// Each of these is off for the same reason: this field's contents are not prose. They
  /// are an address, a path, a command or a password destined for another machine, and a
  /// keyboard that "helps" by capitalising, correcting, predicting or swapping quotes is
  /// silently changing a message the user believes they wrote. There is no layer after
  /// this one that could notice — the agent types faithfully whatever it is given.
  Widget _field() => TextField(
        key: const Key('keyboard-text-field'),
        controller: _controller,
        focusNode: _focus,
        keyboardType: TextInputType.text,
        autocorrect: false,
        enableSuggestions: false,
        smartDashesType: SmartDashesType.disabled,
        smartQuotesType: SmartQuotesType.disabled,
        textCapitalization: TextCapitalization.none,
        decoration: const InputDecoration(
          isDense: true,
          border: OutlineInputBorder(),
          hintText: 'Type to send to the laptop',
        ),
        textInputAction: TextInputAction.send,
        onSubmitted: (_) => _sendAndClear(),
      );

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(8, 6, 8, 8),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Expanded(child: _field()),
              const SizedBox(width: 4),
              IconButton(
                key: const Key('keyboard-symbols-toggle'),
                icon: const Icon(Icons.emoji_symbols),
                tooltip: _symbolsOpen ? 'Hide symbols' : 'Show symbols',
                color: _symbolsOpen ? Theme.of(context).colorScheme.primary : null,
                onPressed: () => setState(() => _symbolsOpen = !_symbolsOpen),
              ),
              IconButton(
                key: const Key('keyboard-send'),
                icon: const Icon(Icons.send),
                tooltip: 'Send text',
                onPressed: _sendAndClear,
              ),
            ],
          ),
          if (_symbolsOpen) ...[
            const SizedBox(height: 6),
            // Every one of these is a CHARACTER and goes out as `input.text`. See the
            // library comment; this is the routing rule, not a formatting choice.
            Wrap(
              spacing: 4,
              runSpacing: 4,
              children: [
                for (final character in symbolCharacters)
                  _SymbolButton(
                    character: character,
                    onTap: () => _sendCharacter(character),
                  ),
              ],
            ),
          ],
          const SizedBox(height: 6),
          // Wrap, not Row: seven-plus keys on a 320dp-wide phone do not fit on one line,
          // and a Row would overflow rather than reflow.
          Wrap(
            spacing: 6,
            runSpacing: 6,
            children: [
              _KeyButton(
                label: 'Esc',
                tooltip: 'Escape',
                onTap: () => widget.onKey(NebulaKeys.esc),
              ),
              _KeyButton(
                label: 'Tab',
                onTap: () => widget.onKey(NebulaKeys.tab),
              ),
              _KeyButton(
                label: '⌫',
                tooltip: 'Backspace',
                onTap: () => widget.onKey(NebulaKeys.backspace),
              ),
              _KeyButton(
                label: '↵',
                tooltip: 'Enter',
                onTap: () => widget.onKey(NebulaKeys.enter),
              ),
              _KeyButton(
                label: '←',
                tooltip: 'Left arrow',
                onTap: () => widget.onKey(NebulaKeys.left),
              ),
              _KeyButton(
                label: '↑',
                tooltip: 'Up arrow',
                onTap: () => widget.onKey(NebulaKeys.up),
              ),
              _KeyButton(
                label: '↓',
                tooltip: 'Down arrow',
                onTap: () => widget.onKey(NebulaKeys.down),
              ),
              _KeyButton(
                label: '→',
                tooltip: 'Right arrow',
                onTap: () => widget.onKey(NebulaKeys.right),
              ),
            ],
          ),
          const SizedBox(height: 6),
          Wrap(
            spacing: 6,
            runSpacing: 6,
            children: [
              _KeyButton(
                label: 'Ctrl+C',
                tooltip: 'Copy',
                onTap: () => widget.onKey('c', mods: const [NebulaKeys.ctrl]),
              ),
              _KeyButton(
                label: 'Ctrl+V',
                tooltip: 'Paste',
                onTap: () => widget.onKey('v', mods: const [NebulaKeys.ctrl]),
              ),
              _KeyButton(
                label: 'Ctrl+A',
                tooltip: 'Select all',
                onTap: () => widget.onKey('a', mods: const [NebulaKeys.ctrl]),
              ),
              _KeyButton(
                label: 'Ctrl+Z',
                tooltip: 'Undo on the laptop',
                onTap: () => widget.onKey('z', mods: const [NebulaKeys.ctrl]),
              ),
            ],
          ),
        ],
      ),
    );
  }
}

/// One symbol. Keyed by the character itself so a test can find `symbol-@` and assert
/// which channel it went out on — the routing is the thing worth pinning, not the layout.
class _SymbolButton extends StatelessWidget {
  const _SymbolButton({required this.character, required this.onTap});

  final String character;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    return OutlinedButton(
      key: Key('symbol-$character'),
      onPressed: onTap,
      style: OutlinedButton.styleFrom(
        padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 6),
        minimumSize: const Size(38, 34),
        tapTargetSize: MaterialTapTargetSize.shrinkWrap,
      ),
      child: Text(character,
          style: const TextStyle(fontSize: 15, fontWeight: FontWeight.w600)),
    );
  }
}

class _KeyButton extends StatelessWidget {
  final String label;
  final String? tooltip;
  final VoidCallback onTap;

  const _KeyButton({required this.label, required this.onTap, this.tooltip});

  @override
  Widget build(BuildContext context) {
    final button = OutlinedButton(
      key: Key('key-$label'),
      onPressed: onTap,
      style: OutlinedButton.styleFrom(
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
        minimumSize: const Size(44, 36),
        tapTargetSize: MaterialTapTargetSize.shrinkWrap,
      ),
      child: Text(label),
    );
    final label_ = tooltip;
    return label_ == null ? button : Tooltip(message: label_, child: button);
  }
}
