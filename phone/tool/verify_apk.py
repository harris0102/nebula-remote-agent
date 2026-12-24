"""Smoke-tests the BUILT APK, from the outside, before it reaches a phone.

    python phone\\tool\\verify_apk.py [--apk build\\app\\outputs\\flutter-apk\\app-release.apk]

**Why this exists.** The same mistake that produced `installer/verify_build.py` for the
agent happened to the phone, in a worse form: a feature was reported as implemented, the
source contained it, the tests passed — and it was not in the app that got installed. When
"is it in the build?" can only be answered by installing the build and looking, a stale or
partial APK costs a whole test cycle before anyone suspects the artifact rather than the
code.

**How it can check anything at all.** A Flutter release build is AOT-compiled machine code,
so there is no Dart source to grep. But every string literal the compiled code can produce
is stored verbatim in `lib/<abi>/libapp.so`'s data, so a tooltip, a hint or a key that
exists in the built app is findable there — and one that was dropped is not.

One trap, and it is the reason a naive version of this reports false failures: **Dart
stores a string as Latin-1 bytes only if every character fits in one byte; a single
non-ASCII character promotes the WHOLE string to UTF-16.** So `"Show keyboard"` is
ASCII in the binary while `"Type to send to the laptop…"` — one ellipsis — is UTF-16LE
and invisible to an ASCII search. Every probe below is therefore tried in both encodings.

**What it deliberately does NOT prove.** That a control is reachable, laid out correctly,
or wired to anything. That is what `test/keyboard_test.dart` and `test/connect_view_test.dart`
are for, and they run against the same source. This answers only the question those cannot:
*did the thing that was built contain it?*
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_APK = ROOT / "build" / "app" / "outputs" / "flutter-apk" / "app-release.apk"

#: (feature, [probe, ...]) — every probe must be present for the feature to pass.
#:
#: Probes are string literals the compiled Dart can emit: tooltips, hints, and the
#: canonical key names sent on the wire. Key NAMES are checked as well as labels, because
#: a button whose label survived but whose key name regressed ("escape" for "esc") is a
#: control that exists and does nothing — the exact failure this project already shipped.
CHECKS: list[tuple[str, list[str]]] = [
    (
        "the keyboard toggle",
        ["Show keyboard", "Hide keyboard"],
    ),
    (
        "the keyboard panel and its text field",
        ["Type to send to the laptop", "Send text"],
    ),
    (
        "the dedicated keys",
        ["Ctrl+C", "Ctrl+V", "Ctrl+A", "Ctrl+Z", "Backspace", "Left arrow", "Right arrow"],
    ),
    (
        "the Windows/Start key button",
        ["Windows key", "Start menu"],
    ),
    (
        "the Alt+Tab control",
        ["Alt+Tab", "switch window"],
    ),
    (
        "the key names those buttons actually send",
        # Not labels — the wire values. "esc" is checked as a whole word because it is a
        # substring of far too much else.
        ["backspace", "esc"],
    ),
    (
        # Added after "the mode toggle is in the source, the tests are green, and it is
        # not in the app on my phone" became a live possibility for a second feature.
        # Probed three ways on purpose: the two labels (what the chip and the tooltip
        # say), the two descriptions (which only the toggle can produce), and the
        # storage key — because a build that kept the button and dropped the persistence
        # is a build that forgets the mode on every launch, which is the failure the
        # user would report as "it doesn't remember".
        "the pointer mode toggle (trackpad vs direct touch)",
        [
            "Trackpad",
            "Direct",
            "Drag anywhere to move the cursor",
            "Tap the screen where you want to click",
            "Switch to direct touch",
            "Switch to trackpad",
            "nebula.pointer_mode",
        ],
    ),
    (
        # The wire values direct mode sends. A toggle whose LABEL survived but whose
        # absolute message types did not is a mode that switches and then does nothing —
        # the same class of failure as `escape` vs `esc`, one layer over.
        "the absolute pointer messages direct mode sends",
        ["input.mouse_move", "input.mouse_click"],
    ),
    (
        "the refresh control and its soft reset",
        [
            "input.reset",
            "Refresh the screen",
            "soft reset",
            "keeps this connection",
        ],
    ),
    (
        # The honest end of the refresh path. If this is missing, a refresh that cannot
        # work spins instead of sending the user to the one thing that can.
        "the refresh giving up, and offering a reconnect",
        [
            "The screen did not come back",
            "only restarts the stream",
            "reconnect instead",
            "Reconnect",
        ],
    ),
    (
        # The one-tap symbols, and the reason they exist: an IME must not get to rewrite
        # an address or a command on its way to the laptop.
        "the keyboard's symbol row",
        ["Show symbols", "Hide symbols"],
    ),
    (
        "the connect screen's URL bar",
        ["name.trycloudflare.com", "Connect to an address"],
    ),
    (
        "the address book",
        ["Recent computers", "last used ", "Forget this computer", "Copy address"],
    ),
    (
        "dead-address handling",
        ["Scan a new code", "has restarted"],
    ),
    (
        "the in-flight command cancel",
        ["Cancel this command"],
    ),
    (
        "the STOP kill switch",
        ["STOP everything"],
    ),
    (
        "scanning still works for a new computer",
        ["Scan the pairing code"],
    ),
]

#: Checked with a word boundary rather than as a plain substring.
#:
#: `esc` is a substring of far too much else. `Direct` and `Trackpad` are shorter and more
#: generic than the rest of the probes here and would be satisfied by an unrelated
#: occurrence, which for a control this check exists to guarantee is not good enough.
WORD_PROBES = {"esc", "Trackpad", "Direct"}


def libapp_blobs(apk: Path) -> dict[str, bytes]:
    """Every ABI's compiled Dart, by ABI name."""
    blobs: dict[str, bytes] = {}
    with zipfile.ZipFile(apk) as zf:
        for name in zf.namelist():
            match = re.fullmatch(r"lib/([^/]+)/libapp\.so", name)
            if match:
                blobs[match.group(1)] = zf.read(name)
    return blobs


def present(blob: bytes, probe: str) -> bool:
    """Whether `probe` appears in `blob` in either of Dart's two string encodings.

    A Dart string is stored one-byte-per-character only when every character fits; one
    non-Latin-1 character (an ellipsis, an arrow) promotes the whole string to UTF-16.
    Searching only for ASCII therefore reports perfectly-present strings as missing.
    """
    if probe in WORD_PROBES:
        # A real word boundary on both sides, in BOTH cases. `Direct` as a plain substring
        # matches "DirectX" and any number of other things a 66 MB binary happens to
        # contain, which would let this check pass on a build that dropped the control —
        # the one outcome it exists to prevent.
        pattern = re.escape(probe).encode("ascii")
        if re.search(rb"(?<![A-Za-z0-9_])" + pattern + rb"(?![A-Za-z0-9_])", blob):
            return True
        wide = re.escape(probe).encode("utf-16-le")
        return re.search(rb"\x00\x00" + wide, blob) is not None
    return probe.encode("utf-8") in blob or probe.encode("utf-16-le") in blob


def verify(apk: Path) -> int:
    if not apk.exists():
        print(f"No APK at {apk}.")
        print("Build it first: flutter build apk --release")
        return 1

    size_mb = apk.stat().st_size / 1_000_000
    print(f"Verifying {apk}  ({size_mb:.1f} MB)\n")

    blobs = libapp_blobs(apk)
    if not blobs:
        print("  [FAIL] no lib/<abi>/libapp.so inside the APK — this is not a Flutter "
              "release build (a debug APK ships the Dart kernel instead).")
        return 1
    print(f"Compiled Dart found for: {', '.join(sorted(blobs))}\n")

    # Check the primary ABI in full; the others must simply agree, since one ABI having a
    # control and another not would be a far stranger problem than a missing feature.
    primary = "arm64-v8a" if "arm64-v8a" in blobs else sorted(blobs)[0]
    blob = blobs[primary]

    failures: list[str] = []
    print(f"Features, as found in lib/{primary}/libapp.so:")
    for feature, probes in CHECKS:
        missing = [p for p in probes if not present(blob, p)]
        ok = not missing
        print(f"  [{'ok' if ok else 'MISSING'}] {feature}")
        if missing:
            for probe in missing:
                print(f"        not in the build: {probe!r}")
            failures.append(feature)

    # A control present in one ABI and absent in another means a partial/corrupt archive.
    disagreements: list[str] = []
    for abi, other in sorted(blobs.items()):
        if abi == primary:
            continue
        for feature, probes in CHECKS:
            if any(present(blob, p) != present(other, p) for p in probes):
                disagreements.append(f"{feature} differs between {primary} and {abi}")
    if disagreements:
        print("\nABIs disagree — this archive is not internally consistent:")
        for line in disagreements:
            print(f"  [FAIL] {line}")
        failures.extend(disagreements)

    print()
    if failures:
        print(f"{len(failures)} problem(s). Do not ship this APK.")
        print("If the source has the feature, the APK is STALE — rebuild with "
              "`flutter build apk --release` and run this again.")
        return 1
    print("The built APK contains every control this checks for.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apk", type=Path, default=DEFAULT_APK,
                        help="the release APK to verify")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    return verify(args.apk)


if __name__ == "__main__":
    raise SystemExit(main())
