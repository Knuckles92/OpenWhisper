# OpenWhisper

A desktop app for dictation, audio-file transcription, and meeting notes on Windows, macOS, and Linux. Transcribe with local speech models, a speech server you run, or a cloud API, then optionally use AI, including models you run yourself, to clean up the text.

[Website](https://openwhisper.app/) · [Docs](https://openwhisper.app/docs/) · [Download](https://github.com/Knuckles92/OpenWhisper/releases/latest) · [Run&nbsp;from&nbsp;source](#run-from-source) · [Install](#install) · [Watch walkthrough](https://openwhisper.app/#walkthroughs) · [Changelog](CHANGELOG.md)

Use a [packaged release](#install) with bundled Python and dependencies, or [run from source](#run-from-source) with uv.

**Feedback:** If you’re unhappy with any part of the app, please [open a GitHub issue](https://github.com/Knuckles92/OpenWhisper/issues) and I’ll do my best to make it right ASAP.

<p align="center">
  <img width="724" alt="OpenWhisper Quick Record with Parakeet Unified, transcribe.cpp, AI cleanup, live preview, and audio upload" src="docs/screenshots/01-quick-record-idle.png" />
</p>

<p align="center">
  <img width="360" alt="Waveform overlay showing recording, live streaming preview, transcription, AI cleanup, and copied states" src="docs/screenshots/overlay-states.gif" />
</p>

<p align="center">
  <img width="880" alt="OpenWhisper | Remote Engine — One GPU host. Every computer you own.: Quick Record on a laptop using a desktop's Parakeet engine, and the desktop's Host Mode Signal flow view showing paired computers, live decoding waveform, and stats" src="docs/screenshots/remote-engine-divider.png" />
</p>

## What it does

- **Dictation:** Record from any app with a global hotkey, see a live preview on supported engines, and paste the result into the active window (with optional start/stop sounds in **Settings → Dictation → Recording**).
- **Walkthroughs:** Mark up screenshots as you explain a bug or task, review the transcript alongside each screenshot, and press `Ctrl+Shift+F12` to paste the latest PDF and instructions into your coding agent’s chat (also saves Word and Markdown copies). Available on Windows, macOS, and Linux (X11 and Hyprland). See the [Walkthrough guide](docs/walkthrough.md).
- **Audio files:** Transcribe one file or a queue, keep results separate or combine them, and copy the output when ready.
- **Meetings:** Capture microphone and system audio with live transcripts, AI insights, timestamped notes, and private screenshots, then search, play back, or export from **Past Meetings**. Available on Windows and macOS 13+; Linux system audio is a [preview](docs/linux-system-audio.md). See the [Meeting Mode guide](docs/meetings.md).
- **AI cleanup:** Choose Light, Medium, or High cleanup for spoken corrections and lists, plus spelling/style rules and reusable [cleanup profiles](docs/cleanup-profiles.md) that activate automatically by app or site. Dictation and meetings use separate text-model settings.
- **Personalize:** A [dictionary](docs/personalize.md#dictionary) that steers recognition and learns from corrections, spoken [snippets](docs/personalize.md#snippets), per-app tones, and [Command Mode](docs/personalize.md#command-mode-and-transforms) to rewrite selected text by voice.
- **History & exports:** Search, play back, retranscribe, and export transcripts as Markdown, plain text, or JSON, or toggle between original and AI-cleaned text ([export format support](docs/export-support.md)).
- **Automation, API & MCP:** Send dictation directly to Claude, ChatGPT, your coding agent, webhooks, or scripts ([automation guide](docs/automation.md)); search transcripts and meeting notes over a local [Agent API](docs/agent-api.md) or [MCP](docs/mcp.md); or customize behavior with [Plugins (beta)](docs/plugins.md).
- **Extras:** Hands-free double-tap recording, mouse side-button shortcuts, ranked microphones with automatic fallback, overlay language switcher, floating Scratchpad, Stats, system tray, and dark/light/system themes.
- **Settings:** Opens on **Home** for everyday controls, with full settings search (`Ctrl+K`) and an optional guided setup (**File → Guided setup…**).

<p align="center">
  <a href="https://openwhisper.app/#walkthroughs">
    <img width="560" alt="An arrow points to the wrong print size in a shopping cart" src="docs/screenshots/walkthrough-promo-poster.jpg" />
    <br />
    <strong>▶ Watch how to share a bug report (0:40)</strong>
  </a>
</p>

## Install

Download a package from [Releases](https://github.com/Knuckles92/OpenWhisper/releases/latest). Native packages bundle Python, app dependencies, and (on Windows x64 and Linux x86_64) the `transcribe.cpp` speech runtime. Choose the **All-in-One** (`OpenWhisper-AllInOne-*`) installer on Windows or Linux to also include the compact English **Parakeet TDT-CTC 110M** model (~135 MB) for offline dictation and meetings out of the box. See the [code signing policy](#code-signing-policy) for release signing details.

| Platform | Install |
| --- | --- |
| Windows | Run `OpenWhisper-Setup-<version>.exe` (slim; downloads your speech model on first use) or `OpenWhisper-AllInOne-Setup-<version>.exe` (ready offline out of the box). Installs per-user without admin rights and upgrades in place. |
| macOS | Open the `.dmg` and drag OpenWhisper into Applications. Requires Apple Silicon and macOS 14+. Both the full app and Client are signed with Developer ID and notarized by Apple. Intel Macs run [from source](#run-from-source). |
| Linux | Install the `.deb` on Debian 12+ / Ubuntu 22.04+, or `.pkg.tar.zst` on Arch-compatible distributions (`OpenWhisper-*` slim or `OpenWhisper-AllInOne-*`). Requires x86_64. |

On Linux, install with your package manager (replacing `<version>` with your download):

```bash
sudo apt install "./OpenWhisper-<version>-linux-amd64.deb"
# or
sudo pacman -U "./OpenWhisper-<version>-linux-x86_64.pkg.tar.zst"
```

Launch from your app menu (Linux packages also provide `ow` and `openwhisper`).

Verify downloads against `SHA256SUMS.txt` using `Get-FileHash` (PowerShell), `shasum -a 256` (macOS), or `sha256sum` (Linux). Windows installers are currently unsigned (`BUILD-METADATA.json` shows `"windows_signed": true` once signed); verify the hash before choosing **More info → Run anyway** in SmartScreen.

### macOS permissions

In **System Settings → Privacy & Security**, grant:

- **Microphone:** Required for dictation and meetings.
- **Screen & System Audio Recording:** Needed for meeting audio and walkthrough screenshots (macOS 14.2+ needs only **System Audio Recording Only** for meetings).
- **Accessibility:** Optional; needed for auto-paste and **Read text near the cursor** (clipboard copy works without it).

If recording works but words only reach the clipboard—or macOS prompts again after upgrading from an older build—use **Settings → Home → Set up auto-paste…** or see [macOS auto-paste setup and recovery](docs/macos-accessibility.md). Keychain prompts (**Allow** / **Always Allow**) for saved credentials are separate from Accessibility.

## Run from source

Use **Git** and **uv** on Windows, Apple Silicon Macs (macOS 14+), and Linux. On Intel Macs and older macOS versions, follow [setup with pip](CONTRIBUTING.md#setup-with-pip).

### One-time setup

[Install uv](https://docs.astral.sh/uv/getting-started/installation/), then open a new terminal and run:

```bash
git clone https://github.com/Knuckles92/OpenWhisper
cd OpenWhisper
uv sync --locked
```

`uv` manages Python 3.12 and installs locked dependencies into `.venv/`. On Linux, the launcher checks required audio and Qt system libraries and prints the package-manager command for anything missing; meeting capture also needs [PulseAudio or PipeWire-Pulse](docs/linux-system-audio.md). See [development with uv](CONTRIBUTING.md#development-with-uv) for tests and editor setup.

### Launch the app

From your `OpenWhisper` checkout folder:

**Windows (PowerShell):**

```powershell
uv run --locked python main.py
```

**macOS / Linux:**

```bash
./scripts/openwhisper
```

For macOS auto-paste from source, see [the framework Python setup](CONTRIBUTING.md#development-with-uv). Then follow [Get started](#get-started).

### Optional: launch from any terminal

Run `.\install.cmd` (PowerShell on Windows) or `./install.sh` (macOS/Linux) once from your checkout folder to register `ow` and `openwhisper` globally. See [source launchers](CONTRIBUTING.md#source-launchers).

## GPU acceleration

- **Windows & Linux (Vulkan):** Parakeet Unified, Cohere Transcribe, and Qwen3-ASR share the bundled `transcribe.cpp` runtime, which uses Vulkan for GPU acceleration (NVIDIA, AMD, Intel).
- **Windows & Linux (NVIDIA CUDA):** For Local Whisper, install **GPU Acceleration** under **Settings → Models & storage → Models & engines → Components** (requires an NVIDIA driver with CUDA 12 / 525+; the CUDA Toolkit is not needed).
- **Apple Silicon (macOS):** **Auto** uses the Apple GPU via MLX (Parakeet MLX), Metal (**NVIDIA Speech GPU** runtime for Parakeet and Nemotron), or PyTorch MPS (Qwen3-ASR). Local Whisper runs on CPU.
- **From source:** Use `uv sync --locked --extra gpu` for CUDA wheels on Windows or Linux x86_64, and launch with `uv run --locked --extra gpu python main.py` (Windows) or `./scripts/openwhisper` (Linux).

## Updates

Packaged installs check GitHub Releases on launch and every 4 hours (sending only the app version) and show an **Update to x.y.z** button when a newer build is available. Check manually via **OpenWhisper → Check for Updates** (macOS) or **Help → Check for Updates** (Windows/Linux), or turn off automatic checks in **Settings → App → General → Updates**. Opt into prereleases with **Get beta updates** in the same section (see [Beta releases](docs/beta-releases.md)).

- **Windows:** Apply the in-app update or follow the setup prompt.
- **macOS:** Verified updates install and restart automatically (or open the verified DMG if self-replacement isn't possible).
- **Linux:** Install the new package using the same command as initial installation.
- **From source:** Run `git pull --ff-only && uv sync --locked` (add `--extra gpu` if using CUDA wheels).

When an upgrade replaces the app while it's running, OpenWhisper offers **Restart now** once nothing is recording or transcribing.

## Get started

1. **Choose a speech backend** in **Settings → Dictation → Voice model**. Windows x64 and Linux x86_64 default to **Parakeet Unified** (English); Apple Silicon Macs on macOS 14+ default to **Parakeet MLX**; other platforms default to **Local Whisper**. For other languages, switch to **Parakeet TDT v3**, **Local Whisper**, or **Qwen3-ASR** from Guided Setup or **Voice model → Languages I dictate in**.
2. **Download your model** (and any optional runtime) via Guided Setup or **Settings → Models & storage → Models & engines**, or add an API key in **Settings → App → API keys** for [cloud transcription](docs/speech-models.md#api-transcription-servers).
3. **Select your microphone** in **Settings → Dictation → Recording** (and grant [macOS permissions](#macos-permissions) if on Mac).
4. **Start dictating** with **Quick Record** or your hotkey, or drop existing recordings onto **Drop audio, or browse**. Interrupted dictations retry automatically and fall back to [**History → Needs retry**](docs/reliability.md#recover-a-failed-dictation) so audio isn't lost.

### Meeting Mode

Open **Meeting Mode** to record microphone and system audio with live transcripts, AI insights, and timestamped quick notes inside the app.

- **First-time check:** **Meeting setup…** verifies speech models, live speaker labels, microphone input, and system audio before your first call (compatible computers reuse your selected native Parakeet model by default).
- **Brief, browser sharing & background reports:** Add an editable meeting brief to guide AI notes and the live copilot, choose **Share in browser** for a browser dashboard and guest link, and use **Continue in the background** to start another meeting while reports finish.
- **Private screenshots:** Choose **Snap screenshot** during a call to capture and mark up a region on the timeline. Images save locally as PNGs alongside the recording and stay out of the browser dashboard, guest links, AI notes, and transcript exports.
- **Long-meeting check-ins:** Enable periodic reminders under **Settings → Meeting Mode → Call detection → Meeting check-in** (off by default; paused time doesn't count).
- **Quick Record during meetings:** Use your normal dictation shortcut mid-call without stopping the meeting. Choose **Private** (default; silences your mic in the meeting transcript while dictating) or **Shared** in **Settings → Meeting Mode → Voice & speakers**. Mute yourself in your call app separately if needed.
- **Review & edit:** Open **Past Meetings → Edit meeting** to change titles, edit notes and minutes, label speakers, or reassign transcript rows. Optional [insight review](docs/meeting-insight-review.md) and [Fast judgments](docs/typesafe-fast-judgments.md) add commitment checks, semantic history search, and live cues (fully offline with a local text model).

See the [Meeting Mode guide](docs/meetings.md) for setup checks, screenshot workflows, and full details.

### Hotkeys

Customize shortcuts and switch between **Toggle** and **Push and hold** in **Settings → App → Hotkeys**.

| Action | Windows / Linux | macOS |
| --- | --- | --- |
| Start/stop recording | Numpad `*` | `Control+Option+R` |
| Cancel | Numpad `-` | `Control+Option+Escape` |
| Enable/disable program | `Ctrl+Alt+Numpad *` | `Control+Option+Shift+R` |
| Minimize to tray | `Ctrl+Alt+M` | `Control+Option+M` |
| Paste latest walkthrough | `Ctrl+Shift+F12` | `Ctrl+Shift+F12` |

- **Hands-free & optional shortcuts:** In push-and-hold mode, double-tap the record key to record hands-free. Optional unbound shortcuts are available for Command Mode, Scratchpad, switching languages, and pasting the original transcript; Windows and X11 also support Mouse 4 / Mouse 5.
- **Windows:** Reinstalls the global keyboard hook after sleep and every five minutes to recover lost shortcuts.
- **Linux & macOS:** On X11, hotkeys also reach the focused app. Omarchy supports desktop shortcuts and auto-paste; other native Wayland desktops use focused-window shortcuts and manual paste. On macOS, global hotkeys work without Accessibility permission (auto-paste requires it).

### Omarchy / Hyprland

OpenWhisper adapts to Omarchy 3 and 4 with a compact layout, desktop colors (**Settings → App → Appearance → Theme → Omarchy desktop**), and desktop shortcuts/auto-paste on Hyprland 0.55+. An optional [Omarchy 4 bar widget](integrations/omarchy) adds recording controls, status, and live text.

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
| [Cloud API](docs/speech-models.md#api-transcription-servers) | Gemini Transcribe 1, Gemini 4, OpenAI GPT-Transcribe & GPT-6.3 Astra, Groq Whisper Large v3 / Turbo, AssemblyAI Dictation, Cohere Transcribe 2 / Nano | Google Gemini, OpenAI, Groq, AssemblyAI, Cohere (API key), or your own OpenAI-compatible server (Speaches, LocalAI, vLLM, whisper.cpp, custom) | Dictation, uploads |
| Remote computer | Whichever engine the paired computer has selected | Another computer running OpenWhisper on your network | Dictation with that engine's preview, uploads, meetings with a supported host model |

- **Models & engines:** Install models and required runtimes in **Settings → Models & storage → Models & engines** (switch between **By Model** and **By Engine**; each entry shows size, publisher, license, and verification).
- **Languages & style:** Choose a supported language or **Auto** (transcribes only; does not translate). Cohere Transcribe defaults to **Clean** (removes filler words) and offers **Verbatim**.
- **Custom models:** Add local CTranslate2 Whisper folders or Hugging Face repos via **Add custom models…**, or bring your own `.gguf`, `.ort`, or Safetensors files for other engines via **Add custom… → Local speech model**.

See [speech model details](docs/speech-models.md) for language coverage, platform requirements, custom model formats, and community model licenses.

### Remote engine

Share one computer's OpenWhisper engine (for example, a desktop with a GPU) with your other computers for dictation, uploads, or meetings:

1. **On the host:** Open **Settings → Dictation → Remote engine**, choose **Share this computer**, and turn on **Share this computer's engine** (allow through Windows Firewall if prompted).
2. **On the client:** Open the same page, choose **Use another computer**, find the host on your network or tailnet, and click **Connect**. Verify the six-digit code on both screens, then click **Allow** on the host. (Or pair directly from Quick Record by selecting **Remote computer**.)
3. **Start using it:** Switch **Dictation** to the host under **Which computer does each job?**, or pick **Remote computer** as your recording engine.

Traffic is encrypted and restricted to paired computers (manage access under **Paired computers**).

- **Host Mode:** Open **View → Host Mode** for a dedicated host dashboard with **Signal flow**, **Bento deck**, and **Constellation** views.
- **Client edition & invite links:** Computers that always use a host can install the lightweight `OpenWhisper-Client-*` build (no local models). Generate a 15-minute download-and-pair link from **Share Client Invite Link** on the host.
- **Meetings & shared AI:** Choose **Remote computer** under **Settings → Meeting Mode → Voice & speakers** to transcribe meetings on the host (recordings and transcripts stay local). Hosts can also share AI cleanup, Fast judgments, walkthrough write-ups, and meeting AI under **Share this computer**.
- **Remote model management & history:** Turn on **Manage models** on the host so clients can update runtimes or switch host models, or enable **Share this computer's history through the paired host's MCP** on a client for [MCP queries](docs/mcp.md#query-paired-clients-directly).
- **Away from home:** Install [Tailscale](https://tailscale.com/download) on both computers to discover and connect to hosts over your tailnet.

See the [Remote engine guide](docs/remote-engine.md) for manual address pairing, connection retries, host reservations, Omarchy unattended updates, and macOS Keychain troubleshooting.

## AI cleanup and meeting intelligence

AI cleanup polishes dictation, and meeting intelligence generates notes and insights. Each has its own text-model settings.

- **Dictation:** Click **Standard cleanup** on Quick Record, or turn on **Settings → Dictation → AI cleanup** to use it for every dictation. On that page, pick a cleanup level and choose a text model or an installed Claude Code, Codex, or OpenCode CLI. Customize with **Dictionary**, **Apps & styles**, **Learned rules**, or [Profiles](docs/cleanup-profiles.md) (see [Personalize dictation](docs/personalize.md)).
- **Providers:** Supports OpenAI, OpenRouter, Ollama, LM Studio, vLLM, llama.cpp, LocalAI, Groq, OpenCode Go/Zen, and custom OpenAI-compatible endpoints. Add keys in **Settings → App → API keys**; local servers are preconfigured and need no key.
- **Meetings:** Choose an engine in **Settings → Meeting Mode → Intelligence**:

| Meeting engine | Setup |
| --- | --- |
| Pi (default) | Uses your selected text endpoint and API key. Install from **Models & storage → Models & engines → Components** where available. |
| Claude Code, Codex, or OpenCode | Select an installed agent's tile to use its sign-in, providers, and models. Install, update, and sign in to the agent yourself. |
| OpenCode SDK | Install from **Models & storage → Models & engines → Components** where available, then select it under **Agent core**. |
| External MCP agent | Use **My own agent → Copy prompt** in Meeting Mode to let an agent connected over [MCP](docs/mcp.md) write the insights. Needs **Act as Meeting Intelligence** (off by default) in **Settings → Automate → API & MCP**. |

Installed agents count toward their own account/API usage and refresh live insights less often. If an engine is unavailable, switch engines or continue recording without AI insights.

See [AI and meeting setup](docs/meeting-intelligence.md) for local server presets, OpenAI cleanup defaults, custom endpoints, agent behavior, and privacy details.

## Offline use

Downloaded speech models load locally without network checks (install any required runtime before going offline). Control missing-model downloads under **Settings → Models & storage → Models & engines → When a model is missing from this computer**, or set `HF_HUB_OFFLINE=1` before launch to block downloads completely.

Local speech and text servers need no internet connection. Only the GitHub update check (launch + every 4 hours) is enabled by default, and there is no telemetry. See [Network and privacy](docs/network-and-privacy.md) for every connection the app can make.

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
