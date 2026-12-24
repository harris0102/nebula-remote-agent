# Changelog

This project uses [semantic versioning](https://semver.org).

## [1.0.0] - 2026-12-24

First public release.

### Phone app (Android)

- Live laptop screen with a separate, faster cursor overlay
- Trackpad and direct-touch pointer modes
- Keyboard with special keys, shortcuts, a symbol row, the Windows key and Alt+Tab
- Hold-to-talk voice commands with spoken replies
- Pairing by QR code or pasted address, and one-tap reconnect while the agent keeps running
- Refresh control that releases stuck buttons and keys without disconnecting

### Windows agent

- Desktop window with status, pairing, memory, activity and settings, plus a tray icon
- Speech recognition on the laptop with faster-whisper
- Rule-based command router, with a local Ollama model for everything else
- App, file, folder and drive matching that asks when a match is not clear
- Reading the screen and clicking named controls through Windows UI Automation
- WhatsApp messages and files, always behind an approval on the phone
- File tags, workflows, startup alerts, and memory that can be inspected and corrected
- Automatic restart of a dropped Cloudflare Quick Tunnel

### Security

- Single-use pairing secret, rotating reconnect token, and replay protection
- Safe and sensitive action tiers, with unknown actions treated as sensitive

### Known limitations

- No end-to-end encryption between phone and laptop
- The control port listens on all network interfaces
- The Windows and Android builds are not signed with a release certificate

[1.0.0]: https://github.com/harris0102/nebula-remote-agent/releases/tag/v1.0.0
