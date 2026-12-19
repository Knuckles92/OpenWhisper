# OpenWhisper

A desktop app for dictation, audio-file transcription, and meeting notes on Windows, macOS, and Linux. Transcribe with local speech models, a speech server you run, or a cloud API, then optionally use AI, including models you run yourself, to clean up the text.

[Website](https://openwhisper.app/) · [Docs](https://openwhisper.app/docs/) · [Download](https://github.com/Knuckles92/OpenWhisper/releases/latest) · [Run&nbsp;from&nbsp;source](#run-from-source) · [Install](#install) · [Watch walkthrough](https://openwhisper.app/#walkthroughs) · [Changelog](CHANGELOG.md)

Use a [packaged release](#install) with bundled Python and dependencies, or [run from source](#run-from-source) with uv.

**Feedback:** If you’re unhappy with any part of the app, please [open a GitHub issue](https://github.com/Knuckles92/OpenWhisper/issues) and I’ll do my best to make it right ASAP.

<p align="center">
  <img width="724" alt="OpenWhisper Quick Record with Parakeet Unified, transcribe.cpp, AI cleanup, live preview, and Upload audio" src="docs/screenshots/01-quick-record-idle.png" />
</p>

<p align="center">
  <img width="360" alt="Waveform overlay showing recording, live streaming preview, transcription, AI cleanup, and copied states" src="docs/screenshots/overlay-states.gif" />
</p>

<p align="center">
  <img width="880" alt="OpenWhisper | Remote Engine — One GPU host. Every computer you own.: Quick Record on a laptop using a desktop's Parakeet engine, and the desktop's Host Mode Signal flow view showing paired computers, live decoding waveform, and stats" src="docs/screenshots/remote-engine-divider.png" />
</p>

## What it does

- **Dictation:** Record from any app with a global hotkey, see a live preview on supported engines, and paste the result into the active window.
  Short sounds tell you when the microphone opens, when your transcript is ready, and when you cancel. They stay silent during meetings. Turn them off in **Settings → Dictation → Recording → Recording sounds**.
- **Walkthroughs:** Mark up screenshots as you explain a bug or task. Review the transcript alongside each screenshot, then press `Ctrl+Shift+F12` to paste the latest PDF and instructions into your coding agent’s chat. You choose when to send. OpenWhisper also saves Word and Markdown copies. Available on Windows, macOS, and Linux (X11 and Hyprland). See the [Walkthrough guide](docs/walkthrough.md).
- **Audio files:** Transcribe one file or a queue, keep results separate or combine them, and copy the output when ready.
- **Meetings:** Capture microphone and system audio, follow the live transcript and notes in the app or in an optional browser dashboard, review searchable transcripts and AI insights, play recordings, and export. Available on Windows and macOS 13+; Linux system audio is a [preview](docs/linux-system-audio.md).
- **AI cleanup:** Choose Light, Medium, or High cleanup, which handles spoken corrections and lists, then apply spelling and style rules or reusable [cleanup profiles](docs/cleanup-profiles.md) that can activate automatically by app or site. Dictation and meetings have separate text-model choices.
- **Personalize:** A [dictionary](docs/personalize.md#dictionary) that steers recognition and learns from your corrections, spoken [snippets](docs/personalize.md#snippets), a tone for each kind of app, and [Command Mode](docs/personalize.md#command-mode-and-transforms) to rewrite selected text by voice or with saved transforms.
- **Extras:** Hands-free recording by double-tapping the record key, mouse side buttons as shortcuts, ranked microphones with automatic fallback, an overlay language switcher, a floating Scratchpad, and Stats for dictation, meetings, files and the rest.
- **Settings:** Opens on **Home**, with where your words go, the everyday controls, and what's downloaded. Everything else is in six sidebar sections (Dictation, Personalize, Automate, Meeting Mode, Models & storage, App), and the header search (Ctrl+K) finds any setting. New installs get an optional guided setup, which **File → Guided setup…** reopens.
- **History:** Search, play back, retranscribe, and export transcripts as Markdown, plain text, or JSON, and switch an entry between its original and AI-cleaned versions. See [export format support](docs/export-support.md) for what each format includes.
- **Agent history API (preview):** Search saved transcripts and meeting notes through an opt-in, authenticated local API. See [API setup](docs/agent-api.md).
- **MCP:** Enable **Settings → Automate → API & MCP** to connect an agent to history, transcripts, and meeting insights. Optionally allow retitling and choose which settings agents may change. See [MCP setup](docs/mcp.md).
- **[Plugins (beta)](docs/plugins.md)** let you change dictation or respond to events. Add a Python file or a GitHub URL in **Settings → Automate → Plugins (beta)**. Try the [line break plugin](docs/plugins.md#try-separate-paragraphs) or [write your own](docs/plugins.md#write-a-plugin).
- **Actions and automation:** Send what you say to a new Claude or ChatGPT chat, your coding agent, a running Claude Code session, a webhook or a program, with a shortcut or by naming it ("Claude, …"). Follow live events, run actions and change dictated text from your own tools over a local API, webhooks and MCP. See [Actions, live events and hooks](docs/automation.md).

The app also includes microphone selection, a system tray where available, and dark, light, or system-matched themes.

<p align="center">
  <a href="https://openwhisper.app/#walkthroughs">
    <img width="560" alt="An arrow points to the wrong print size in a shopping cart" src="docs/screenshots/walkthrough-promo-poster.jpg" />
    <br />
    <strong>▶ Watch how to share a bug report (0:40)</strong>
  </a>
</p>

## Install

Download the package for your platform from [Releases](https://github.com/Knuckles92/OpenWhisper/releases/latest). Native packages include Python, the app dependencies, and (on Windows x64 and Linux x86_64) the `transcribe.cpp` speech runtime. Choose the **All-in-One** (`OpenWhisper-AllInOne-*`) installer on Windows or Linux to also bundle the compact English **Parakeet TDT-CTC 110M** model (~135 MB) so offline dictation, live preview, and meetings work right out of the box with no extra download.

See the [code signing policy](#code-signing-policy) for how releases are built and signed.

| Platform | Install |
| --- | --- |
| Windows | Run `OpenWhisper-Setup-<version>.exe` (slim; downloads your speech model on first use) or `OpenWhisper-AllInOne-Setup-<version>.exe` (ready offline out of the box). Both install per-user without admin rights and upgrade in place. |
| macOS | Open the `.dmg` and drag OpenWhisper into Applications. Requires Apple Silicon and macOS 14+. Starting with 2.9.11, both the full app and the Client are signed with Developer ID and notarized by Apple. Intel Macs run [from source](#run-from-source). |
| Linux | Install the `.deb` on Debian 12+ / Ubuntu 22.04+, or `.pkg.tar.zst` on Arch-compatible distributions (`OpenWhisper-*` slim or `OpenWhisper-AllInOne-*` with the bundled English model). Both packages require x86_64. |

On Linux, use the matching command, replacing `<version>` with your download's version:

```bash
sudo apt install "./OpenWhisper-<version>-linux-amd64.deb"
# or
sudo pacman -U "./OpenWhisper-<version>-linux-x86_64.pkg.tar.zst"
```

Launch from your app menu; Linux packages also provide `ow` and `openwhisper` commands. Opening the app again on Linux brings the existing window forward.

Downloads include `SHA256SUMS.txt` for verification. Compare your file's hash using `Get-FileHash` in PowerShell, `shasum -a 256` on macOS, or `sha256sum` on Linux. Unless a release says its Windows build is signed (its `BUILD-METADATA.json` then has `"windows_signed": true`), the installer is unsigned; if SmartScreen blocks it, verify the download before choosing **More info → Run anyway**.

### macOS permissions

If you upgraded from an older build, macOS may ask for permissions again when it first sees the new signature. If recording and auto-paste work, no action is needed. Future updates signed by the same developer should retain your permissions.

In **System Settings → Privacy & Security**, allow **Microphone** for recording, **Screen & System Audio Recording** for meeting audio and walkthrough screenshots, and **Accessibility** for auto-paste and the optional **Read text near the cursor**. On macOS 14.2 or later, meeting audio needs only **System Audio Recording Only**. You can copy transcripts without Accessibility.

**Recording works but your words only reach the clipboard?** Check **Settings → Home → Paste text automatically**. In Guided setup, choose **Enable Accessibility**, or go to **Settings → Home → Set up auto-paste…**. Allow the running copy of OpenWhisper. If its switch is already on but setup still reports missing access, expand **Already enabled or missing from the list?** and choose **Repair old Accessibility entry…**. Enable the current app again, then try dictating into TextEdit. See [macOS auto-paste setup and recovery](docs/macos-accessibility.md).

If the app you installed asks to read a saved credential from your **login** Keychain, **Allow** grants access once and **Always Allow** remembers your choice for that item. You may see this prompt again when moving to the new signing identity. Keychain access is separate from Accessibility.

## Run from source

Use **Git** and **uv** for the default source setup on Windows, Apple Silicon Macs running macOS 14 or later, and Linux. On Intel Macs and older macOS versions, follow [setup with pip](CONTRIBUTING.md#setup-with-pip) so pip can select compatible dependency versions.

### One-time setup

You can open the GitHub repository at [openwhisper.dev](https://openwhisper.dev/).

[Install uv](https://docs.astral.sh/uv/getting-started/installation/), then open a new terminal and run these commands:

```bash
git clone https://github.com/Knuckles92/OpenWhisper
cd OpenWhisper
uv sync --locked
```

uv uses Python 3.12, downloads it if needed, and installs the versions in `uv.lock` into `.venv/`. You can run the app without activating the environment. See [development with uv](CONTRIBUTING.md#development-with-uv) for tests and editor setup.

On Linux, some dependencies may require a C compiler and development headers. The launcher checks audio and Qt system libraries and prints the package-manager command for any missing dependencies. Meeting capture also needs [PulseAudio or PipeWire-Pulse](docs/linux-system-audio.md).

### Launch the app

Run these commands from your `OpenWhisper` checkout folder:

**Windows (PowerShell):**

```powershell
uv run --locked python main.py
```

**macOS / Linux:**

```bash
./scripts/openwhisper
```

The macOS/Linux launcher uses `.venv/` and handles macOS app-bundle identification when Python provides a framework bundle. For macOS auto-paste, see [the framework Python setup](CONTRIBUTING.md#development-with-uv). Then follow [Get started](#get-started).

### Optional: launch from any terminal

To register `ow` and `openwhisper`, run `.\install.cmd` in PowerShell on Windows or `./install.sh` on macOS/Linux once from your checkout folder. Open a new terminal, then use `ow` or `openwhisper` from any folder without activating the virtual environment. See [source launchers](CONTRIBUTING.md#source-launchers) for details.

## GPU acceleration

For Local Whisper on Windows or Linux x86_64, install **GPU Acceleration** from **Settings → Models & storage → Models & engines → Components**, or choose **Use this GPU** when prompted. Requires an NVIDIA driver providing CUDA 12 (525+); the CUDA Toolkit is not needed. macOS uses CPU.

Source installs can also use `uv sync --locked --extra gpu` to install CUDA wheels on Windows or Linux x86_64. On Windows, launch with `uv run --locked --extra gpu python main.py`. On Linux, use `./scripts/openwhisper`. **Auto** selects a compatible compute type. **Models & engines** shows GPU memory estimates.

On Windows x64 and Linux x86_64, Parakeet Unified, Cohere Transcribe and Qwen3-ASR share the bundled transcribe.cpp runtime, which uses Vulkan for GPU acceleration. Other speech runtimes are available in Models & engines. On Apple Silicon Macs, **Auto** runs Parakeet MLX on the Apple GPU through MLX, Parakeet and Nemotron through the **NVIDIA Speech GPU (Metal)** runtime, and Qwen3-ASR through PyTorch MPS. The Pi and OpenCode SDK meeting agents are also separate components, available on Windows, Linux and macOS.

## Updates

OpenWhisper asks GitHub for the latest release when it starts and every 4 hours while it runs, sending only the app version. A newer release shows as an **Update to x.y.z** button in the title bar and the tray menu until you update. To check yourself, use **OpenWhisper → Check for Updates** on macOS or **Help → Check for Updates** on Windows and Linux. Turn automatic checks off in **Settings → App → General → Updates**. Git checkouts don't check on their own.

To try releases a few days early, turn on **Get beta updates** in the same group: OpenWhisper then also offers GitHub prereleases, whichever of the newest beta and the newest regular release has the higher version. Betas are verified exactly like regular releases. Turning it off never downgrades: you keep the beta you have and get the next regular release that is newer (often the same build, once it is promoted). While GitHub's API is rate-limited, beta copies are offered only regular releases until it answers again.

- **Windows:** Apply the in-app update or follow the setup prompt.
- **macOS:** The verified update installs and restarts the app, restoring the previous version if startup fails. If the app cannot replace itself, it opens the verified DMG for replacement in Applications.
- **Linux:** Install the new package with the same command used for installation.
- **From source:** Run `git pull --ff-only` and `uv sync --locked`. Include `--extra gpu` if you installed CUDA wheels with uv.

When a package upgrade or pull replaces the app while it runs, OpenWhisper offers **Restart now** once nothing is recording or transcribing.

## Get started

1. Open **Settings → Dictation → Voice model** and choose a speech backend. New Windows x64 and Linux x86_64 installs default to **Parakeet Unified** (English, with its `transcribe.cpp` CPU/Vulkan runtime bundled in the installer), and Apple Silicon Macs on macOS 14 or later default to **Parakeet MLX**; other platforms default to Local Whisper. Dictating in another language? Switch to **Parakeet TDT v3**, **Local Whisper**, or **Qwen3-ASR** from Guided Setup or **Voice model → Languages I dictate in**. Existing installs keep the engine they use.
2. Download the model (and any optional runtime for other engines) through Guided Setup or **Settings → Models & storage → Models & engines**, or add your provider's key in **Settings → App → API keys** for [cloud transcription](docs/speech-models.md#api-transcription-servers).
3. Choose your microphone in **Settings → Dictation → Recording**. On macOS, grant the [required permissions](#macos-permissions).
4. Use **Quick Record** or the recording hotkey. Stop recording to transcribe. Dictation follows your clipboard and auto-paste settings. If transcription is interrupted, Quick Record retries the saved audio up to three times, waiting 1, 2, then 4 seconds. The overlay shows each retry. You can cancel during the wait. If transcription still fails, open [**History → Needs retry**](docs/reliability.md#recover-a-failed-dictation) to play a recording, retry it individually or choose **Retry all**. To transcribe recordings you already have, drop them onto **Upload audio** on the same tab. Recovered transcripts and file results are ready to copy in the app.

For meetings, open **Meeting Mode**. Add an optional brief to guide AI notes and the live copilot; you can edit it during the meeting. The meeting runs inside the app, with a live transcript, AI insights, and timestamped quick notes; turn on **Web UI** on the Meeting Mode tab, or **Settings → Meeting Mode → Dashboard → Launch Web UI with meetings**, for the browser dashboard and guest link. After transcription, **Continue in the background** lets you start another meeting while reports finish. Find results in **Past Meetings**. Select a saved meeting and choose **Edit meeting** to change its title, add personal notes, edit or remove notes and minutes, and label speakers. In the **Transcript** tab, select one or more rows and choose **Assign speaker** to correct their attribution. Changes are applied together when you select **Save changes**.

During a meeting, choose **Snap screenshot**, drag a region and optionally mark it up. Press Enter to keep it or Esc to cancel. **View** opens screenshots by recording time. Later, right-click a local recording in **Past Meetings**, choose **Read meeting…** and open **Screenshots** to review, copy or save an image. Screenshots are PNGs stored with the recording, including recording backups and configured paired record storage. They stay out of the browser dashboard, guest links, AI notes and transcript exports.

To get a reminder during long meetings, choose an interval under **Settings → Meeting Mode → Call detection → Meeting check-in**. It's off by default and works even when you start recording manually. Paused time doesn't count. Choose **Keep recording** or close the reminder to be asked again after another interval. **End meeting** asks for confirmation. Ignoring the reminder leaves the recording running.

Before the first meeting, setup checks speech transcription and live speaker labels. For local speech, it checks the model files and offers to download missing ones. For remote speech, it contacts the paired host and checks that its active model supports meetings. If the host is unavailable, choose **Recheck speech and speakers** once it is ready.

Choose **Check audio** and say a few words. OpenWhisper then plays a short tone through your default speakers or headphones to check system audio. Setup reports the microphone and system audio results separately and discards the test audio. A host recheck keeps your audio results. If you start with a warning, the start button describes the limitation. On macOS before 14.2, denied system-audio permission offers a microphone-only start. Reopen these checks with **Meeting setup…**. Linux preview hosts include the same setup. Unless you save a meeting-specific model, compatible computers reuse your selected native Parakeet model.

Optional [insight review](docs/meeting-insight-review.md) helps clarify uncertain decisions and commitments. [Fast judgments](docs/typesafe-fast-judgments.md) add citation checks, meaning-based history search, and live meeting cues; enable them under **Meeting Mode → Fast judgments**, with a TypeSafe key, the OpenRouter key you already use, an OpenAI key for OpenAI Decisions, or your own text model. With a model on this computer they send nothing, and live cues and history search work even with AI insights off.

### Quick Record during meetings

Use the usual recording shortcut or open **Quick Record** during a meeting. Wait for the recording overlay, dictate, then stop as usual. Quick Record takes only the meeting microphone. When both speech engines are local, dictation uses the meeting's loaded model. The dictation transcript appears after you stop.

Choose **Settings → Meeting Mode → Voice & speakers → Quick Record during meetings**. Changes apply to the next dictation.

- **Private** (default) replaces your mic with silence in the meeting recording, live preview and transcript while you dictate.
- **Shared** keeps your mic in the meeting too. Canceling Quick Record leaves that meeting audio intact.

System audio continues in both modes. **Mute yourself in the call app separately** if other participants should not hear you. Your usual dictation history, cloud processing and paste settings still apply.

### Hotkeys

Change shortcuts and choose **Toggle** or **Push and hold** in **Settings → App → Hotkeys**. Toggle starts and stops recording with successive presses; push-and-hold records until you release the shortcut.

| Action | Windows / Linux | macOS |
| --- | --- | --- |
| Start/stop recording | Numpad `*` | `Control+Option+R` |
| Cancel | Numpad `-` | `Control+Option+Escape` |
| Enable/disable program | `Ctrl+Alt+Numpad *` | `Control+Option+Shift+R` |
| Minimize to tray | `Ctrl+Alt+M` | `Control+Option+M` |
| Paste latest walkthrough | `Ctrl+Shift+F12` | `Control+Shift+F12` |

In push-and-hold mode, double-tap the record shortcut to keep recording hands-free, then press it again to stop. Command Mode, the Scratchpad, switching dictation language, and pasting the original of your last dictation have optional shortcuts with no default. On Windows and X11, mouse side buttons (Mouse 4 and Mouse 5) can be shortcuts too.

On Windows, OpenWhisper reinstalls the global keyboard hook after sleep and every five minutes to recover lost shortcuts.

On X11 Linux, hotkeys also reach the focused app. Omarchy supports desktop shortcuts and auto-paste; other native Wayland desktops use focused-window shortcuts and manual paste. macOS auto-paste requires Accessibility permission; global hotkeys do not.

### Omarchy / Hyprland

OpenWhisper adapts to Omarchy 3 and 4 with a compact interface and desktop colors. Hyprland manages window placement and sizing; Omarchy mode supports desktop shortcuts and auto-paste on Hyprland 0.55+.

Choose **Settings → App → Appearance → Theme → Omarchy desktop** to follow your desktop palette. An optional [Omarchy 4 bar widget](integrations/omarchy) provides recording controls, status, and live text.

## Speech models

| Backend | Models | Platform / device | Workflows |
| --- | --- | --- | --- |
| Local Whisper | Standard Whisper sizes, turbo, Distil-Whisper | All platforms, CPU; NVIDIA CUDA on Windows/Linux | Dictation with preview, uploads, meetings |
| Parakeet | TDT 0.6B v3; Orukeet TDT 0.6B community adaptation | Windows x64 and Linux x86_64 CPU / NVIDIA GPU; Apple Silicon CPU / Apple GPU (Metal); Intel Mac CPU | Dictation with preview, uploads, meeting chunks |
| Parakeet MLX | TDT 0.6B v3, MLX Community weights | Apple Silicon, macOS 14+: Apple GPU through Metal or CPU | Dictation with preview, uploads, meeting chunks |
| Parakeet Unified | Unified EN 0.6B (native dictation preview); TDT-CTC 110M (compact, included in All-in-One installers), English | Windows x64 and Linux x86_64 CPU / GPU through Vulkan (NVIDIA, AMD, Intel) | Dictation with preview, uploads, meeting chunks |
| Cohere Transcribe | Transcribe 2 Nano (450M; dictation preview); Transcribe 2 (2B). 14 languages, verbatim or clean text | Windows x64 and Linux x86_64 CPU / GPU through Vulkan (NVIDIA, AMD, Intel) | Dictation (preview on Nano), uploads, meeting chunks |
| Qwen3-ASR | 0.6B, 1.7B; Fourier 2B (English, noncommercial, Windows/Linux) | Windows x64 / Linux x86_64 CPU or Vulkan GPU; Apple Silicon CPU or Apple GPU (MPS) for 0.6B / 1.7B | Dictation, uploads |
| Nemotron Streaming | 3.5 ASR Streaming 0.6B | Windows x64 and Linux x86_64 CPU / NVIDIA GPU; Apple Silicon CPU / Apple GPU (Metal); Intel Mac CPU | Dictation with preview, uploads, meetings with native preview |
| Moonshine | Streaming Small / Medium, English | Windows x64 CPU; Apple Silicon CPU, macOS 15+ | Dictation, uploads, meetings with native preview |
| [Cloud API](docs/speech-models.md#api-transcription-servers) | Gemini Transcribe 1, Gemini 4, OpenAI GPT-Transcribe and GPT-6.3 Astra, Groq Whisper Large v3 / Turbo, AssemblyAI Dictation, Cohere Transcribe 2 / Nano. OpenAI also offers GPT-4o Transcribe, GPT-4o Mini Transcribe and Whisper until February 26, 2027. | Google Gemini, OpenAI, Groq, AssemblyAI or Cohere in the cloud (API key required), or your own OpenAI-compatible speech server (Speaches, LocalAI, vLLM, whisper.cpp or custom) | Dictation, uploads |
| Remote computer | Whichever engine the paired computer has selected | Another computer running OpenWhisper on your network | Dictation with that engine's preview, uploads, meetings with a supported host model |

- **Models & engines** — Install both the model and its required runtime in **Settings → Models & storage → Models & engines**. Switch between **By Model** and **By Engine** and drag the sidebar's right edge to resize it. Each entry shows its size, publisher, license, and download checks.
- **Languages:** Choose a supported language or **Auto** for detection. Coverage varies by engine; Moonshine and Parakeet Unified are English-only, and Cohere Transcribe lists its 14. Language selection controls transcription, not translation.
- **Style** defaults to **Clean** for Cohere Transcribe, locally and through Cohere's API. Choose **Verbatim** to keep filler words and repetitions.
- **Apple Silicon:** Choose **Auto** to use the Apple GPU where supported. See [GPU acceleration](#gpu-acceleration) for engine-specific support.

See [speech model details](docs/speech-models.md) for language coverage, platform requirements, download verification, and Orukeet and Fourier 2B's license and validation status.

### Custom Whisper models

Choose **Add custom models…** in **Settings → Models & storage → Models & engines**, **Dictation → Voice model**, or **Meeting Mode → Voice & speakers**.

- **Local files:** Choose a model folder or a parent folder containing several models. OpenWhisper lists complete model folders for you to select.
- **Hugging Face:** Enter an `owner/model` repository and, optionally, a subfolder such as `ct2_int8_float16`. **Find on Hugging Face** lists compatible model folders without downloading weights. You can also discover models already in the local Hugging Face cache.

Click **Add selected**, then choose a model in **Voice model** or **Voice & speakers** to load it.

- **Format:** CTranslate2 Whisper folders with `model.bin`, a valid `config.json`, and `tokenizer.json`. Convert original PyTorch weights before use.
- **Storage:** Downloads follow your Hugging Face policy; cached models load offline. Removing a custom entry keeps its source files.

### Custom models for other engines

Choose **Add custom… → Local speech model (GGUF / ORT / Safetensors)…** in **Settings → Models & storage → Models & engines** to use your own model file with Parakeet, Nemotron Streaming, Parakeet Unified, Cohere Transcribe, Qwen3-ASR, Moonshine or Parakeet MLX. **Runtime format** lists the formats with a runtime on this computer. Then choose the model for that engine in **Voice model** or **Voice & speakers**.

- **Format:** the same kind of file the engine's own models use. Parakeet, Nemotron, Parakeet Unified and Cohere Transcribe load a `.gguf` file, as does Qwen3-ASR on Windows and Linux. Qwen3-ASR on a Mac loads a Safetensors model folder, Moonshine a folder of `.ort` files (choose Small or Medium), and Parakeet MLX a folder with `config.json` and Safetensors weights. OpenWhisper checks the format when you add it. A model the engine can't run fails when it loads, with the engine's message.
- **Storage:** the model is used from where it is, without copying, and nothing is downloaded. Removing it keeps its files. If you move the file, add it again.
- **Paired computers:** a host never offers its custom models to paired computers, and a paired computer can't switch the host to one.

### Remote engine

Use another computer's OpenWhisper engine for dictation, uploads, or meetings:

1. On the computer with the engine, open **Settings → Dictation → Remote engine**, choose **Share this computer**, and turn on **Share this computer's engine**. Allow OpenWhisper through the firewall if Windows asks.
2. On the other computer, open the same page, choose **Use another computer**, find the host on your network or tailnet, and click **Connect**. Compare the six-digit number on both screens, then click **Allow** on the host only if they match. If the host isn't listed, use **Enter an address** on the client and **Show a pairing code** on the host. You can also find and pair a host without leaving Quick Record: choose **Remote computer** before you've paired.
3. Click **Use for dictation**, or choose **Remote computer** as the recording engine.

**View → Host Mode** turns a computer that mostly serves others into a host dashboard: sharing status and address, the engine served, who's connected and what they asked for. Pick its look at the top of the page or under **View → Host View**: **Signal flow** (paired computers, the engine, what went back), **Bento deck** (everything in tiles), or **Constellation** (paired computers around this one, by how they reach it).

The host's selected engine handles transcription. Traffic is encrypted and limited to paired computers; remove access under **Paired computers**.

A computer that always works through a host can install the lighter **Client** edition (`OpenWhisper-Client-*`), which downloads no local speech models. On the host, **Generate invite link** under **Share Client Invite Link** creates a 15-minute link that downloads the Client and pairs it. A host can also share its AI cleanup, Fast judgments, walkthrough write-ups, and meeting AI with paired computers; each is off until you turn it on under **Share this computer**.

While the host is loading its speech engine, it tells paired clients to retry audio requests that have yet to start. If the connection drops before or during transcription, Quick Record keeps the recording on the client and tries to reconnect up to three times within 12 seconds. If the connection stays down, the recording is available in History.

Quick Record opens the microphone while it asks the host to reserve the engine. Audio stays local until the host accepts. If the host declines or times out, finish recording and choose **Retry transcription** in **History**. Once accepted, the reservation lasts through saving, even with live preview off. On Omarchy, an unattended updater can [reserve the idle host for a restart](docs/host-updates.md) without using a fixed maintenance window.

If macOS Keychain refuses to save the connection key, click **Retry Keychain access** and choose **Allow** or **Always Allow** when macOS asks. If no prompt appears, use **Open Keychain Access**, unlock the **login** keychain and check the **OpenWhisper** item's **Access Control**, then retry. The approved connection stays in memory while OpenWhisper is running, so retrying does not need another pairing code or approval from the host. The connection key is only saved in the OS credential store.

- **Meetings:** Select **Remote computer** in **Settings → Meeting Mode → Voice & speakers → Speech engine**. Audio goes to the host for transcription; capture, recordings, and transcripts stay on the computer running the meeting.
- **Host models** — Once the host enables **Allow paired computers to manage models**, open **Manage host models** or choose the host in **Settings → Models & storage → Models & engines**. Browse **By Model** or **By Engine**, choose a device, and install or update the host's runtime. If a model needs a newer runtime, choose **Update engine** first. If the selected model couldn't load because its runtime was missing or outdated, the host retries it automatically once the runtime is ready. To switch models for everyone connected, choose **Use on host** and confirm.
- **Shared history:** Enable **Allow the paired host to query this computer's history** on the client so agents on the host can search it while the client is online. See [MCP setup](docs/mcp.md#query-paired-clients-directly) for queries and offline copies.
- **Away from home:** Install [Tailscale](https://tailscale.com/download) on both computers. Hosts on your tailnet appear in the app; computers on the same Tailscale account can connect without a pairing code when the host allows it.

## AI cleanup and meeting intelligence

Use AI cleanup to polish dictation and meeting intelligence to generate notes and insights. Each has its own text-model settings.

- **Dictation:** Enable **Settings → Dictation → AI cleanup**, choose a cleanup level, and choose who runs it: an installed Claude Code, Codex, or OpenCode with its own sign-in, or a text model below. The **Thinking level** lists only the levels the chosen model accepts. Add words to the **Dictionary**, pick a tone per kind of app in **Styles**, teach other behaviour in **Learned rules**, or use [Profiles](docs/cleanup-profiles.md) for reusable formats. See [Personalize dictation](docs/personalize.md).
- **Providers:** OpenAI, OpenRouter, Ollama, LM Studio, vLLM, llama.cpp, LocalAI, Groq, OpenCode Go/Zen, and custom OpenAI-compatible endpoints. Add keys in **Settings → App → API keys**; the local servers are preconfigured with their standard local addresses and need no key — just run the server. **Edit** changes its address or sets an optional API key variable. The picker marks local servers that are running, reads each model's context and thinking support from the server, and lists only models that generate text.
- **OpenAI cleanup:** The suggested model is `gpt-6-luna`. Saved OpenAI cleanup assignments using the old `gpt-4o-mini` default resolve to Luna; other models, providers, and saved meeting assignments are kept. Thinking **Off** explicitly requests `reasoning.effort: none` through the Responses API. Cleanup remains off by default, and fresh text-model assignments still use OpenRouter Free. The first time cleanup is on with no model chosen, a signed-in Claude Code or Codex found on this computer is offered instead, once; it is used only if you say yes.
- **Meetings:** Choose an engine in **Settings → Meeting Mode → Intelligence** using the options below.

| Meeting engine | Setup |
| --- | --- |
| Pi (default) | Uses your selected text endpoint and API key. Install from **Models & storage → Models & engines → Components** where available. |
| Claude Code, Codex, or OpenCode | Select an installed agent's tile to use its sign-in, providers, and models. Install, update, and sign in to the agent yourself. |
| OpenCode SDK | Install from **Models & storage → Models & engines → Components** where available, then select it under **Agent core**. |
| External MCP agent | Use **Copy agent prompt** in Meeting Mode to let an agent connected over [MCP](docs/mcp.md) write the insights. Needs **Act as Meeting Intelligence** (off by default) in **Settings → Automate → API & MCP**. |

Meeting passes count toward the installed agent's account or API usage. These agents refresh live insights less often. If an engine is unavailable, select another or continue recording without AI insights.

See [AI and meeting setup](docs/meeting-intelligence.md) for custom endpoints, environment variables, agent behavior, and compatibility with older settings.

## Offline use

Downloaded speech models load from the local cache without network metadata checks. Install any required runtime before going offline.

Choose whether to ask, allow, or block missing-model downloads in **Settings → Models & storage → Models & engines → When a model is missing from this computer**. Set `HF_HUB_OFFLINE=1` before launch to block model downloads entirely. Cloud transcription and remote text providers still need a network connection; speech and text servers on this computer do not. See [Network and privacy](docs/network-and-privacy.md) for every connection the app can make. Only the update check (at launch and every 4 hours) is on by default, and there is no telemetry.

<details>
<summary>More screenshots</summary>

<p align="center">
  <img width="880" alt="Settings Home: where your words go, everyday controls, and the six sidebar sections" src="docs/screenshots/01-settings-home.png" />
</p>

<p align="center">
  <img width="760" alt="Meeting Mode after a call: two-pane studio view with finalization steps complete and the report ready" src="docs/screenshots/02-meeting-mode-ready.png" />
</p>

<p align="center">
  <img width="880" alt="Settings → Dictation → AI cleanup: cleanup level, who runs cleanup, and the cleanup model" src="docs/screenshots/03-settings-ai-cleanup.png" />
</p>

<p align="center">
  <img width="880" alt="Settings → Models & storage → Models & engines: speech model catalog with By Model and By Engine views" src="docs/screenshots/06-downloads.png" />
</p>

</details>

## Code signing policy

Windows installers are not signed yet. We are applying for free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

- **Builds:** Every release is built from this repository's source by the [Build installers](.github/workflows/build-installers.yml) GitHub Actions workflow. Only those builds are signed.
- **Committers and reviewers:** [Knuckles92](https://github.com/Knuckles92). Changes from other contributors arrive as pull requests and are reviewed before merging.
- **Approvers:** [Knuckles92](https://github.com/Knuckles92) approves each release for signing.
- **Privacy policy:** OpenWhisper has no telemetry. The only connection it makes without being asked is the update check, which you can turn off. [Network and privacy](docs/network-and-privacy.md) lists every connection the app can make.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, validation, pull requests, and adding a provider or engine. Release history lives in [CHANGELOG.md](CHANGELOG.md). Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md). Participation follows the [code of conduct](CODE_OF_CONDUCT.md).

OpenWhisper builds on OpenAI Whisper, faster-whisper, NVIDIA NeMo-Speech.cpp, transcribe.cpp, Qwen3-ASR, Cohere Transcribe, and Moonshine, with converted Whisper weights from Systran and Mobius Labs. The app source is [MIT licensed](LICENSE); model weights and dependencies retain their own licenses. See [Third-party notices](THIRD_PARTY_NOTICES.md).
