# SETUP.md — Dev environment bootstrap

> One-time setup for developing this project. Windows for the agent, any OS for the
> Flutter phone build (Android SDK required).

---

## Antivirus and VPN — read this first

Three separate days were lost to these on this project, and every one of them presented
as something else entirely. If a step below fails in a way that makes no sense, come back
here before debugging the tool.

**Antivirus HTTPS scanning breaks Gradle.** Avast, AVG, Kaspersky, ESET, Bitdefender and
friends man-in-the-middle outbound TLS and re-sign it with a root certificate of their
own. That root goes into the *Windows* certificate store, so browsers are fine — but the
JDK ships its own truststore and has never heard of it, so every Gradle dependency
download dies with:

```
PKIX path validation failed: ... Path does not chain with any of the trust anchors
```

which reads like a repository outage and is not one. The fix is in-tree and needs no
administrator rights and no disabling of anything:

```powershell
cd phone
powershell -ExecutionPolicy Bypass -File tool/make_truststore.ps1
```

It copies the JDK's own `cacerts`, adds the interception roots from the Windows store,
and writes `android/nebula-cacerts.jks`. It then prints one line to add to your own
`%USERPROFILE%\.gradle\gradle.properties`, which points Gradle at it. Re-run it if the antivirus regenerates its root. (`Windows-ROOT` as a
truststore *type* is the tidier fix and does not work — Gradle's HTTP client reports
"Windows-ROOT not found" on the Android Studio JDK.)

**Antivirus also quarantines `cloudflared.exe`.** During development Avast truncated it to
**0 bytes**, which the agent then reported as a tunnel failure. If the tunnel will not
start, check the file's size first:

```powershell
Get-Item agent\bin\cloudflared.exe | Select-Object Length
```

Add an exclusion for `agent\bin\` (and for the project folder generally) rather than
re-downloading it repeatedly.

**Smart App Control blocks the packaged .exe.** Windows 11 enables Smart App Control on
clean installs, and it refuses to run unsigned executables that its cloud reputation
service does not recognise — which every freshly built `Nebula.exe` is, by definition.
It presents as:

```
OSError: [WinError 4551] An Application Control policy has blocked this file
```

or, from Explorer, as nothing happening at all. Check whether it is on:

```powershell
Get-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy |
    Select-Object VerifiedAndReputablePolicyState
```

`1` is enforcing, `2` is evaluation, `0` is off. There is deliberately no exclusion list
and no "run anyway" — the only real fixes are a code-signing certificate from a CA
(which costs money annually, so it is not free, and this project's budget rule is about
recurring cost) or turning Smart App Control off.

**Turning it off is one-way.** Windows cannot re-enable Smart App Control afterwards
except by resetting the PC. Do not do it casually, and do not do it on someone else's
machine. Developing from source is unaffected — this only applies to the frozen build,
so the practical answer during development is to test with `python -m remote_agent` and
accept that `installer/verify_build.py` cannot run while SAC is enforcing.

**A VPN's DNS resolver may not resolve fresh tunnel hostnames.** With ProtonVPN
connected, `nslookup` succeeded while the agent timed out waiting for the same name:
the OS resolver was the VPN's (10.2.0.1) and it would not answer for a
just-created `trycloudflare.com` host. The agent now queries 1.1.1.1 and 8.8.8.8
directly and only falls back to the system resolver
(`transport/tunnel.py`), so this should no longer bite — but if a tunnel URL never
becomes resolvable, test it by hand:

```powershell
nslookup <the-hostname> 1.1.1.1
```

If that works and the agent still fails, the VPN is blocking outbound UDP 53 as well;
disconnect it or allow that traffic.

---

## Agent (Windows)

### 1. Python
Install **Python 3.12.x** (not 3.13/3.14/3.15 for now — 3.12 has the widest wheel
coverage for our deps). During install, check "Add Python to PATH".

```powershell
python --version   # expect 3.12.x
```

### 2. Virtual environment + deps
```powershell
cd agent
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[windows,dev]"   # agent, Windows-only extras, and test tools
playwright install chromium # one-time browser download for the browser tool
```

### 3. cloudflared
Download the Windows `cloudflared.exe` from Cloudflare's official releases and place it in
`agent/bin/cloudflared.exe` (git-ignored). That is the path `config.toml` points at, and
the installer bundles it from there.

Quick manual test:
```powershell
.\bin\cloudflared.exe tunnel --url http://localhost:8080
# → prints https://<random-words>.trycloudflare.com
```

### 4. FFmpeg
faster-whisper needs FFmpeg for audio decoding. Download a static `ffmpeg.exe`, place it
in `agent/bin/ffmpeg.exe`, and ensure the agent adds `bin/` to PATH at startup.

### 5. Ollama
Install Ollama for Windows from its official site. It runs a local server on
`127.0.0.1:11434`. Pull the two models `agent/config.toml` names by default:

```powershell
ollama pull llama3.2:3b    # model_fast: single-step commands
ollama pull qwen3:8b       # model_planner: multi-step commands
```

Those were benchmarked on an i7-1265U with 32 GB of RAM and no GPU. On other hardware:
| Usable VRAM / RAM | Suggested model class |
|---|---|
| ≤ 8 GB, CPU-bound | a small 3–4B instruct model |
| ~8–16 GB | a 7–8B instruct model (good default) |
| ≥ 16 GB VRAM | a larger 12–14B model for better agentic reasoning |

Set your choice in `agent/config.local.toml` under `[ollama]`.

### 6. faster-whisper device and models
Default to **CPU int8** on modest hardware so it doesn't contend with Ollama for VRAM.
Set the device in `agent/config.toml` (`stt.device = "cpu"` / `"cuda"`).

Two models are configured, not one, and the agent picks per utterance by audio length:

```toml
[stt]
model = "tiny"             # short commands
long_model = "base"        # long, multi-clause sentences
long_utterance_s = 4.0     # the switchover point
```

`tiny` is the better model for "scroll down" and measurably worse for "send the file
tagged tonight's assignment to Connor Allan on WhatsApp" — it drops from 97.75% word
accuracy on short commands to 91.36% on long ones, where `base` holds 94.28%. Routing at
4.0s scored better than either model used alone (96.77% vs 96.33%/96.31%) at a mean
latency much nearer tiny's. Re-run `scripts/bench_whisper.py` on your own hardware and
voice; set `long_model = ""` to disable the split.

---

### 7. The desktop window

`python -m remote_agent` opens Nebula's window (status, pairing QR, memory, activity,
settings) and runs the agent behind it. Useful flags:

```
python -m remote_agent                 # window + agent
python -m remote_agent --minimized     # start in the tray (what autostart uses)
python -m remote_agent --no-gui        # the old console behaviour, for headless use
```

Closing the window hides it to the tray; quitting is on the tray menu, deliberately.

### 8. `nebula_facts.txt`

Created on first run: in `%LOCALAPPDATA%\Nebula\` when installed, or the folder you run
from in development. [`personal-setup.example.txt`](personal-setup.example.txt) shows the
format. Anything you write there outranks everything
Nebula works out for itself, permanently — a guess can never overwrite a line in that
file. Contact nicknames, what your drive letters mean, where projects live, spellings
Whisper mangles. The file is re-read at every start, and deleting a line genuinely
forgets it. The Memory tab has a button that opens it.

### 9. Start the agent at login (only needed for triggers)

A startup trigger ("message me on my phone whenever my computer starts") cannot fire
unless the agent is running when you log in. From the `agent/` folder:

```
.venv\Scripts\python.exe -m remote_agent --install-startup     # register
.venv\Scripts\python.exe -m remote_agent --startup-status      # check
.venv\Scripts\python.exe -m remote_agent --uninstall-startup   # remove
```

This writes one value to the per-user `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
key — no administrator rights, and removable from any autostart tool or `regedit` if you
prefer. The registered command `cd`s into the agent folder first, because the agent reads
`config.toml` and `bin/cloudflared.exe` relative to the working directory.

Note what this does and does not buy you: the agent will run at login and QUEUE the
notification, but it can only reach the phone when the phone next pairs — there is no
push. `docs/PROTOCOL.md`'s Notifications section explains why, and what would be needed
to change it.

## Phone (Flutter / Android)

### 1. Flutter
Install **Flutter 3.44.x stable** + the Android SDK (via Android Studio is simplest).
```bash
flutter --version    # expect 3.44.x
flutter doctor       # resolve any Android toolchain issues
```

### 2. Project deps
```bash
cd phone
flutter pub get
```

### 3. Android build notes
- `minSdk` is 24, because a dependency requires it.
- Release builds run R8. A new plugin that is reached reflectively needs a keep rule in
  `android/app/proguard-rules.pro`.
- Release builds are signed with your local **debug** key. Set up a real keystore before
  distributing your own builds.

### 4. Run on a device
Use a **real phone on a different network** for realistic testing (the whole point is
cross-network). Cellular is the strictest case to prove out; a separate Wi-Fi also works.
Always test a **release APK** before calling anything done: R8 problems only appear there.

---

## Sanity check

- [ ] Agent venv activates, and `import faster_whisper` and `import playwright` succeed.
- [ ] `cloudflared tunnel --url` prints a public URL.
- [ ] Ollama responds: `ollama run <model> "hello"`.
- [ ] `flutter doctor` is green for Android.
- [ ] A real phone can install and launch the debug app.
