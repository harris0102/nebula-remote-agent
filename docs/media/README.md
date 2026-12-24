# Demo media

Everything here is captured from the running software. Nothing is mocked up.

| File | What it is |
|---|---|
| `desktop-status.png` | The Status tab, waiting for a phone |
| `desktop-pairing.png` | The Pairing tab |
| `desktop-activity.png` | The Activity tab after startup |
| `terminal-demo.txt` | Spoken commands resolved by the real server, Whisper and router. Launches, browsing and input were recorded instead of performed. |

The QR code and tunnel address are painted over in the screenshots.

## Still missing: the phone

These need a real Android phone. Before you start:

- Turn on **Do Not Disturb** on the phone, so no notifications appear.
- On the laptop, close everything private and use a plain wallpaper. The stream shows the
  whole laptop screen.
- Connect the phone by USB with USB debugging on. `adb devices` must list it.
- Pair the phone with Nebula.

Run these from this folder. Use Command Prompt or Git Bash for the first three, because
Windows PowerShell corrupts redirected images.

1. **Connected view:** `adb exec-out screencap -p > phone-connected.png`
2. **Keyboard:** open the keyboard panel, then
   `adb exec-out screencap -p > phone-keyboard.png`
3. **Voice:** hold **Hold to talk** on the phone, and meanwhile run
   `adb exec-out screencap -p > phone-voice.png`
4. **Clip (15 to 25 seconds):** start the recording, then say "open Notepad", type a few words
   and scroll.

   ```
   adb shell screenrecord --time-limit 20 --bit-rate 6000000 /sdcard/nebula-demo.mp4
   adb pull /sdcard/nebula-demo.mp4 demo.mp4
   adb shell rm /sdcard/nebula-demo.mp4
   ffmpeg -i demo.mp4 -vf "fps=10,scale=360:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=96[p];[b][p]paletteuse=dither=bayer" demo.gif
   ```

   Keep the GIF under 8 MB. If it is larger, lower `fps` or `scale`.

Look at every image, and every few frames of the clip, for contacts, notifications, chat names
and addresses before you commit it. Then replace the "coming soon" line in the main README with
`![Nebula on the phone](docs/media/demo.gif)`. Do not commit `demo.mp4`.
