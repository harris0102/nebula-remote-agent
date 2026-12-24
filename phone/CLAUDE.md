# CLAUDE.md — Phone (Android, Flutter)

> Rules specific to the phone app. Inherits everything in the root `../CLAUDE.md`.

## Golden rules

1. **Android only.** No iOS-specific code paths. Don't add iOS setup, Podfile tweaks, or
   Cupertino-only widgets that assume iOS.
2. **Thin client.** The phone captures (mic, touch), renders (screen, TTS), and speaks the
   protocol. It holds no agent logic and makes no security decisions — it only *renders*
   confirmation prompts the agent sends.
3. **Pinned deps only.** Versions from `../docs/COMPONENTS.md`.
4. **Protocol parity.** Message models mirror `../docs/PROTOCOL.md`. Keep them in sync with
   `../shared/protocol/`.
5. **Key names are validated agent-side.** `input.key` carries a name from a fixed
   vocabulary; an unknown one comes back as an `error` and presses nothing. Use the
   constants in `input/keys.dart` rather than string literals — the escape key is `esc`
   (pynput has no `escape`) and the Windows key is `cmd`, and both spellings look wrong
   until you know why.
6. **Characters go through `input.text`; named keys go through `input.key`.** Never the
   other way round. One character DOES survive `input.key` (it is how `ctrl+c` names its
   `c`), which is what makes the wrong routing look like it works — until someone tries to
   send a whole string that way and widens the vocabulary to fit, at which point the check
   `PlatformController.key` depends on is gone. `symbolCharacters` in `input/keys.dart` is
   the list of one-tap symbols, and every one of them calls `onText`.
7. **The phone's keyboard is not ours.** Anything a user types passes through an Android
   IME that autocorrects, predicts and substitutes, and the text most worth sending to a
   laptop — an address, a path, a command — is the text it is worst at leaving alone.
   `input/keyboard.dart`'s field turns all of that off explicitly; do not "tidy up" those
   flags. Nothing downstream can tell that a `@` was rewritten before Nebula saw it.

## Android config (must-do before release)

- `minSdk 24` in `android/app/build.gradle.kts`. Declared 23 originally; the merged manifest comes out at 24 because a dependency requires it, so 24 is what is declared — the APK's real floor and its stated one should match.
- **R8 keep rules** in `android/app/proguard-rules.pro` for plugins reached reflectively (debug hides these bugs).
- Manifest permissions: `INTERNET`, `CAMERA` (QR), `RECORD_AUDIO` (voice).
- Runtime-request `CAMERA` + `RECORD_AUDIO` via `permission_handler`.

## Layout (suggested)

```
lib/
  main.dart
  pairing/     qr_scan.dart · connection_store.dart (the address book)
  transport/   control_socket.dart (web_socket_channel) · reconnect.dart (backoff)
  media/       screen_view.dart · cursor_painter.dart
  input/       touchpad.dart (touch → normalized coords) · keyboard.dart · keys.dart
  voice/       recorder.dart (record) · tts.dart (flutter_tts)
  protocol/    messages.dart (envelope + types)
  ui/          home.dart (state + lifecycle) · app_bar.dart · paired_view.dart
               connect_view.dart (scan / paste / reconnect) · voice_bar.dart
```

## Packaging

Any change under `lib/` invalidates the APK, and the APK is what gets installed. After
`flutter build apk --release`, run:

```powershell
python phone/tool/verify_apk.py
```

It reads the built archive and asserts the keyboard toggle, the Windows button, the URL
bar, the pointer-mode toggle, the refresh control and the rest are actually in it. This
exists because "reported as implemented, present in source, tests green, absent from the
APK" has already happened here once — and the only way it was noticed was by installing
the build and looking for a button that was not there.

Add a probe for every control you add, and probe it in more than one way where you can:
the mode toggle is checked by its labels, by the sentences only it can produce, AND by its
storage key, because a build that keeps the button and drops the persistence is a build
that forgets the mode on every launch — which reaches the user as "it doesn't remember",
not as a missing button.

## Don'ts

- Don't send raw pixel coordinates — normalize touch to 0..1 (agent maps to resolution).
- Don't test only debug builds — R8 bugs appear only in release; test a release APK.
- **Do** store the tunnel URL — that rule was inverted. It used to say not to, because the
  URL changes on every agent restart. It does; but it does NOT change while the agent runs,
  and the thing that actually blocked reconnecting was the single-use QR secret, not the
  address. The agent now issues a rotating reconnect token (`docs/SECURITY.md §2.2a`), so
  `pairing/connection_store.dart` keeps an address book and returning is a tap. What must
  NOT happen is pretending a stored address always works: when the agent has restarted,
  say so and send the user to the QR — never spin.
- Don't block the UI thread on audio/video — use the plugins' async APIs.
