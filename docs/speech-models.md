# Speech model details

See the [speech model comparison](../README.md#speech-models) for supported backends, platforms, and workflows. Choose models and install their required runtimes in **Settings → Downloads**.

## Languages

Optional local engines offer English, Russian, Spanish, French, Portuguese, Mandarin, and **Auto** where supported. Parakeet and Orukeet omit Mandarin; Moonshine, Parakeet Unified, and Fourier 2B are English-only. Qwen3-ASR 0.6B and 1.7B support all the listed presets. Nemotron includes Mandarin in its broader coverage tier, though accuracy may vary. Cohere Transcribe lists its own 14 languages instead (see [Cohere Transcribe](#cohere-transcribe)). **Auto** detects other languages supported by the selected model. Language selection transcribes speech; it does not translate it. Paired computers show the choices supported by the host engine.

## Downloads and platform notes

Model weights and optional runtimes are separate downloads. **Settings → Downloads** shows each model's details and required components and verifies component archives before installation.

On Apple Silicon, **Parakeet MLX** needs its runtime and roughly 2.5 GB of model weights. Choose **Auto** for the Apple GPU through Metal or **CPU** for the processor. Parakeet, Nemotron, Qwen3-ASR, and Moonshine also run on Apple Silicon; **Auto** uses the Apple GPU where supported. Moonshine requires macOS 15. Local Whisper uses the CPU on macOS; see [GPU acceleration](../README.md#gpu-acceleration) for Windows and Linux. Intel Macs running from source can use Parakeet and Nemotron on the CPU.

## Parakeet Unified

Parakeet Unified is the default dictation engine on new Windows x64 and Linux x86_64 installs. OpenWhisper runs it on [transcribe.cpp](https://github.com/handy-computer/transcribe.cpp), which ships bundled inside the packaged Windows and Linux installers (source checkouts download it from **Downloads** as the transcribe.cpp runtime, about 30 MB). Non-English users can switch to a multilingual engine (**Parakeet TDT v3**, **Local Whisper**, or **Qwen3-ASR**) directly from Guided Setup or **Settings → Dictation → Voice model → Languages I dictate in**.

Two English models run on this engine:

- **Parakeet Unified EN 0.6B (731 MB Q8)** — default on standard installers; NVIDIA's unified streaming + offline model from [handy-computer's GGUF conversion](https://huggingface.co/handy-computer/parakeet-unified-en-0.6b-gguf). Licensed under the [NVIDIA Open Model License](https://www.nvidia.com/en-us/agreements/enterprise-software/nvidia-open-model-license/), with its text and NVIDIA's notice saved beside the weights.
- **Parakeet TDT-CTC 110M (135 MB Q8)** — compact CC-BY-4.0 model from [handy-computer's GGUF conversion](https://huggingface.co/handy-computer/parakeet-tdt_ctc-110m-gguf). Included inside the optional `OpenWhisper-AllInOne` Windows and Linux installers so dictation, live preview, uploads, and meetings work completely offline on first launch with no model download. On an all-in-one install, OpenWhisper selects it automatically until you pick another model (such as upgrading to Parakeet Unified EN 0.6B).

- **Device:** **Auto** uses a dedicated GPU from any vendor through Vulkan, else the CPU. Choosing the GPU also accepts an integrated one.
- **Live preview:** On **Parakeet Unified EN 0.6B**, live preview follows the model's own stream instead of re-decoding 3-second windows. Words appear about 2 seconds into speaking, short dictations included. In a 2026-10-31 test on a GTX 1050 Ti, 16% of the words in its live text were wrong, against 55% for Parakeet v3's preview. On **Parakeet TDT-CTC 110M**, live preview re-decodes short windows with the same loaded model (no extra download).
- **Final text:** The saved recording is decoded at the end, as with Parakeet v3. On Parakeet Unified EN 0.6B, a dictation of 30 seconds or more pastes the stream's own final text instead, if the stream heard all of the recording (ready about 0.3 seconds after you stop).
- **Validated:** Windows x64 on the CPU and on an RTX 2060 through Vulkan, and Linux x86_64 on the CPU. A Linux GPU through Vulkan has not been validated with the release libraries. Both Parakeet Unified EN 0.6B and Parakeet TDT-CTC 110M support Meeting Mode chunks and windowed live preview (meetings use windowed preview rather than native streaming because transcribe.cpp allows one active stream per loaded model).

## Cohere Transcribe

Cohere's Transcribe 2 models (released 2026-12-07, Apache-2.0) run on the same transcribe.cpp runtime as Parakeet Unified, on Windows x64 and Linux x86_64. They are not available as local models on macOS; [Cohere's API](#api-transcription-servers) runs the same models from any platform.

- **Cohere Transcribe 2 Nano (528 MB Q8, 456M parameters)** — the engine's default: about 15x real time on a 4-core CPU, with live preview. From [handy-computer's GGUF conversion](https://huggingface.co/handy-computer/cohere-transcribe-2.0-nano-gguf) of [Cohere's model](https://huggingface.co/CohereLabs/cohere-transcribe-2.0-nano).
- **Cohere Transcribe 2 (2.35 GB Q8, 2.1B parameters)** — the most accurate open model on the Open ASR Leaderboard at release (4.97% mean WER over its nine English sets, as Cohere reports; Nano 5.77%). About 4x real time on a 4-core CPU, so it is best suited to a GPU. From [handy-computer's GGUF conversion](https://huggingface.co/handy-computer/cohere-transcribe-2.0-gguf) of [Cohere's model](https://huggingface.co/CohereLabs/cohere-transcribe-2.0).

- **Languages:** Arabic, Chinese, Dutch, English, French, German, Greek, Italian, Japanese, Korean, Polish, Portuguese, Spanish and Vietnamese, or **Auto** to detect which. Detection is less reliable on clips under about four seconds, so choose the language when you dictate in one. The model refuses any other language, so a request for one (a meeting set to Russian, for example) is detected instead.
- **Style** defaults to **Clean** in OpenWhisper. It leaves out filler words and repetitions, so "So, um, I I think we should, uh, ship it on Monday" becomes "So, I think we should ship it on Monday." Choose **Verbatim** to keep every word as spoken. OpenWhisper remembers your choice for dictation, uploads, meetings and Cohere's API. Changing it does not reload the model.
- **Remote computer:** In Quick Record or Upload File, choose **Remote computer** and look beside **Language** for **Style**. Changing it affects the host and everyone using that host. If the field says **Update host**, change the style on the host itself under **Settings → Dictation → Voice model** or update OpenWhisper there.
- **Meetings:** the models time every word, so meeting chunks get sentence-level segments. There is no live meeting preview.
- **Live preview:** on Nano, live preview re-decodes short windows with the loaded model. Transcribe 2 has none: a 3-second window took 0.8 seconds on a 4-core CPU against 0.23 seconds for Nano, and it has not been measured on a GPU.
- **Device:** **Auto** uses a dedicated GPU from any vendor through Vulkan, else the CPU.
- **Runtime:** needs transcribe.cpp 0.6.0, which the Windows and Linux installers include. A runtime downloaded by an earlier OpenWhisper shows **Update available** in **Downloads**; until it is updated, choosing a Cohere model asks for that update and Parakeet and Qwen3-ASR keep working as before.
- **Not supported by the models:** translation, speaker labels, custom vocabulary (dictionary words still apply after recognition), and streaming.
- **Other quantizations:** add another `.gguf` from the same repositories (Q4_K_M to F16) with **Add custom… → Local speech model** and the **Cohere Transcribe GGUF** format.
- **Validated:** Linux x86_64 on the CPU, with the release libraries (2026-12-08): both models through dictation-style decodes, file decodes, meeting segments, both styles, and English, German, Japanese, Chinese, Korean and Arabic samples. Windows and Vulkan GPUs have not been validated with these models.

## Qwen3-ASR

Windows x64 and Linux x86_64 use the same bundled transcribe.cpp runtime as Parakeet Unified. **Auto** uses a dedicated GPU through Vulkan when available and falls back to CPU. The Q8 GGUF weights are separate downloads of about 850 MB for 0.6B and 2.19 GB for 1.7B.

If you used Qwen3-ASR on Windows before this change, your model selection is kept. Open **Downloads** to get the GGUF weights for that model. You can also remove the old Qwen3-ASR PyTorch runtime there. On Apple Silicon, Qwen3-ASR uses the Safetensors weights and the optional PyTorch runtime for CPU or Apple GPU.

### Fourier 2B

Fourier 2B is an optional English fine-tune of Qwen3-ASR 1.7B by Oruk AI. Its pinned 8-bit GGUF weights (2.19 GB) run on the bundled transcribe.cpp runtime on Windows x64 and Linux x86_64 only, and its model card (`README.md`) downloads alongside the weights. Fourier 2B is a community model, so evaluate it on your recordings.

Fourier 2B by Oruk is licensed under CC BY-NC 4.0. Oruk permits personal, noncommercial use in OpenWhisper across devices you own, including Host Mode. Commercial use, commercial integration, and serving it to others require a separate license from Oruk; see the [publisher's model card and license](https://huggingface.co/oruk/oruk-fourier-2b/blob/8bcce21695e4ba13569c48de6cedffcb8a7576f5/README.md#license).

## Orukeet

Orukeet is an optional 25-language adaptation of NVIDIA Parakeet by Oruk AI, including Russian and English. Its r3 native Q8 weights are 714 MB and use the existing NVIDIA Speech runtime. It has been tested with the pinned Windows and Linux CPU/CUDA runtimes; Apple Silicon validation is pending. Orukeet is a community model, so evaluate it on your recordings. Its weights are licensed under CC BY-SA 4.0, including attribution and applicable ShareAlike terms; see the [publisher's notice](https://huggingface.co/oruk/orukeet/blob/main/NOTICE.md).

## Sources and integrity

**Downloads** displays the publisher, source host, license, selected version, and download checks. Optional speech weights and runtime archives are pinned by version, size, and SHA-256. Built-in Whisper aliases use pinned Hugging Face commits; custom sources retain the publisher-selected version. Integrity checks do not guarantee model or runtime security. Keep OpenWhisper and its runtimes updated, and review important transcripts for errors.

After installation, local transcription runs on this computer. Downloading connects to the listed source host. API transcription (below), remote engines, and AI cleanup have their own network behavior; see [Network and privacy](network-and-privacy.md).

## API transcription servers

Add your provider's key in **Settings → App → API keys**. Choose **Cloud API** in the main window or **API** on **Dictation → Voice model**, then pick a **Server** and **Model**. OpenWhisper remembers each server's model. OpenAI's `gpt-transcribe` remains the default.

For dedicated speech recognition from Google, choose **Google Gemini → Gemini Transcribe 1**. It uses verbatim mode with automatic language detection unless you choose a language. OpenWhisper sends your language and dictionary hints as structured settings through Google's Interactions API.

Gemini 4 and OpenAI GPT-6.3 Astra are labeled **multimodal**. OpenWhisper asks them to transcribe the recording verbatim in its original language and includes your language and spelling hints when available. Check important transcripts because a generative model can paraphrase, omit words or add text.

Google Gemini and Astra receive audio only after you stop recording or start a file transcription. OpenWhisper converts audio to mono 16 kHz WAV, splits it into clips of up to five minutes and joins the results in order. Builds without PyAV decode WAV locally and need a paired host to decode compressed files. If a request fails, OpenWhisper reports the error without resending that clip or switching models.

| Server | Preset address | Key | Models listed |
| --- | --- | --- | --- |
| OpenAI | `api.openai.com` | `OPENAI_API_KEY` | OpenAI's speech models with their retirement dates, plus `gpt-6.3-astra` |
| Groq | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` | `whisper-large-v3-turbo` (default) and `whisper-large-v3` |
| AssemblyAI | `https://dictation.assemblyai.com/v1` | `ASSEMBLYAI_API_KEY` | `Cleaned (default)` (`llm_response`, falling back to `text`) and `Verbatim` (`text`) |
| Cohere | `https://api.cohere.com/v2` | `COHERE_API_KEY` | `Transcribe 2` (`cohere-transcribe-2.0`, default) and `Transcribe 2 Nano` (`cohere-transcribe-2.0-nano`) |
| Google Gemini | `https://generativelanguage.googleapis.com/v1beta` | `GEMINI_API_KEY` | `gemini-4-hydrogen` (default), `gemini-4-neon`, `gemini-4-argon`, `gemini-4-carbon` and `gemini-transcribe-1` |
| Speaches | `http://127.0.0.1:8000/v1` | none | The speech models the server has downloaded |
| LocalAI | `http://127.0.0.1:8080/v1` | none | Installed models with the transcript capability |
| vLLM | `http://127.0.0.1:8000/v1` | none | The models `vllm serve` is running, for example `openai/whisper-large-v3-turbo` |
| whisper.cpp | `http://127.0.0.1:8080/v1` | none | None; the server ignores the model id |
| Custom server | your address | optional | What its `/models` route returns |

- **Edit server…** changes a self-hosted preset's or the Custom slot's address, API key variable and model id. An address without a path gets `/v1`; addresses with credentials or query parameters are refused. Speaches and vLLM share port 8000, and LocalAI and whisper.cpp share 8080, so change one when you run both.
- whisper.cpp's `whisper-server` answers on `/inference` unless it is started with `--inference-path /v1/audio/transcriptions`, so start it with that flag. It assumes English when no language is sent, so OpenWhisper sends `language: auto` when you have not chosen one.
- OpenAI-compatible `/audio/transcriptions` requests use `prompt` and `language` for dictionary and language hints. OpenAI's `gpt-transcribe` uses `keywords` and `languages`. AssemblyAI's Dictation API uses `keyterms_prompt` and `language_codes` in the JSON `config` part. These servers get one retry without hints if they reject a request with HTTP 400 or 422.
- Cohere takes no dictionary words. Every request names a language, which Cohere requires: one of the models' 14, or `auto` to detect it (also for a language the models don't cover). The **Style** field beside Model sends `transcript_mode=clean` when set to **Clean**. Cohere accepts FLAC, MP3, MPEG, MPGA, OGG and WAV files; any other type, such as M4A, is decoded on this computer and uploaded as WAV.
- OpenWhisper splits recordings over 23 MB for multipart uploads. Gemini and Astra use the five-minute limit described above.
- Each upload waits up to 120 seconds for an answer from a hosted service (OpenAI, Google Gemini, Groq, AssemblyAI, Cohere or a remote Custom server), and up to 600 seconds from a server you run (any self-hosted preset, or any address on this computer), which may load the model on the first request or run on a CPU. Cancel stops an upload at once.
- Audio sent to a server on `localhost` or `127.0.0.1` stays on this computer; anything else is uploaded to that host. The Server field and **Settings → App → API keys** name the destination and which key goes where.

Meeting speaker identification is separate: on-device labels (WeSpeaker) are the default, and the optional cloud pass always uses OpenAI's diarization model with the OpenAI key, whichever server dictation uses.

## Custom models

### Custom Whisper models

Choose **Add custom models…** in **Settings → Models & storage → Models & engines**, **Dictation → Voice model**, or **Meeting Mode → Voice & speakers**:

- **Local files:** Choose a model folder or a parent folder containing several models. OpenWhisper lists complete model folders for you to select.
- **Hugging Face:** Enter an `owner/model` repository and, optionally, a subfolder such as `ct2_int8_float16`. **Find on Hugging Face** lists compatible model folders without downloading weights. You can also discover models already in the local Hugging Face cache.
- **Format:** CTranslate2 Whisper folders with `model.bin`, a valid `config.json`, and `tokenizer.json`. Convert original PyTorch weights before use.
- **Storage:** Downloads follow your Hugging Face policy; cached models load offline. Removing a custom entry keeps its source files.

Click **Add selected**, then choose the model in **Voice model** or **Voice & speakers** to load it.

### Custom models for other engines

Choose **Add custom… → Local speech model (GGUF / ORT / Safetensors)…** in **Settings → Models & storage → Models & engines** to use your own model file with Parakeet, Nemotron Streaming, Parakeet Unified, Cohere Transcribe, Qwen3-ASR, Moonshine, or Parakeet MLX. **Runtime format** lists formats that have a runtime on this computer. Then select the model in **Voice model** or **Voice & speakers**.

- **Format:** Use the same format as the engine's built-in models. Parakeet, Nemotron, Parakeet Unified, and Cohere Transcribe load a `.gguf` file, as does Qwen3-ASR on Windows and Linux. On macOS, Qwen3-ASR loads a Safetensors model folder, Moonshine loads a folder of `.ort` files (choose Small or Medium), and Parakeet MLX loads a folder with `config.json` and Safetensors weights. OpenWhisper checks the format when adding; a model the engine can't run fails on load with the engine's message.
- **Storage:** The model runs in place without copying or downloading. Removing it keeps its files; if you move the file, add it again.
- **Paired computers:** A host never offers its custom models to paired computers, and a paired computer cannot switch the host to one.
